"""Loader пайплайнов: схема манифеста (pydantic) + резолв ролей/промптов/спавна.

Источник истины о ролях — единый манифест ``.orchestra/pipelines/<name>/pipeline.yaml``
(вместо frontmatter+glob апстрима). ВСЁ берётся только из ``.orchestra/pipelines/<name>/``.
``app/prompts/`` удалён — единственный источник промптов = pipelines.

Наследование defaults→roles выполняется на РЕЗОЛВЕ (:func:`resolve_role`), не на
загрузке: ``load_pipeline`` валидирует и кэширует сырой манифест, ``resolve_role``
сливает роль с defaults в :class:`ResolvedRole`.
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models import (
    ALIASES, HUB_ASTRA_MODEL, HUB_DEFAULT_EFFORT, HUB_OPUS_MODELS, MODELS,
    backend_for_model, validate_model_effort,
)
from app.tool_scoping import parse_disabled_tools

logger = logging.getLogger(__name__)

# Корень с пайплайнами: <repo>/.orchestra/pipelines/. В гите только default.
PIPELINES_DIR = Path(__file__).parent.parent / ".orchestra" / "pipelines"
DEFAULT_PIPELINE = "default"

# Спецзначение "all" для skills/mcp_servers (строка) vs явный список.
AllOrList = Union[Literal["all"], list[str]]

# Эффорт роли: скаляр (одно значение на всех) либо карта «ключ → ступень», где ключ —
# id модели, имя рантайма или "default". Модель, а не рантайм, потому что Sol и Luna
# живут в одном рантайме codex и требуют разных ступеней (#213).
EffortSpec = Union[str, dict[str, str]]

Kind = Literal["orchestrator", "worker"]
ValidationMode = Literal["fail-closed", "fail-open"]
BranchStrategy = Literal["parent", "main"]


def _model_is_known(model: str) -> bool:
    """Модель валидна, если её ID или alias явно присутствует в реестре."""
    normalized = model.lower().strip()
    return normalized in ALIASES or normalized in MODELS


def _canon_model(model: str) -> str:
    """Alias → canonical id. Незнакомое возвращаем как есть (валидация — отдельно)."""
    key = model.lower().strip()
    return ALIASES.get(key, key)


def _is_runtime(name: str) -> bool:
    """True, если ``name`` — зарегистрированный рантайм (claude/codex/grok/...)."""
    from app.runtime_registry import get_runtime  # локально: тяжёлый импорт бэкендов
    try:
        get_runtime(name)
        return True
    except ValueError:
        return False


def _is_safe_rel(p: str) -> bool:
    """True если ``p`` — безопасный относительный путь (без абсолютного и '..').

    Защита изоляции: слои промпта/шаблоны не должны выходить за .orchestra/pipelines/<name>/.
    """
    from pathlib import PurePosixPath
    if not p or p.startswith("/"):
        return False
    return ".." not in PurePosixPath(p).parts


def _is_safe_component(value: str) -> bool:
    """True for one portable path component (pipeline/skill identifiers)."""
    return bool(
        value
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and "\x00" not in value
    )


def _validate_skill_names(value: AllOrList | None) -> AllOrList | None:
    if value is None or value == "all":
        return value
    for name in value:
        if not _is_safe_component(name):
            raise ValueError(f"unsafe skill name '{name}'")
    return value


# ── Pydantic-схема манифеста ───────────────────────────────────────────────

class Symlink(BaseModel):
    """Симлинк в worktree: source (относительно repo) → target (внутри worktree)."""
    model_config = ConfigDict(extra="forbid")
    source: str
    target: str

    @field_validator("source", "target")
    @classmethod
    def _safe_rel(cls, v: str) -> str:
        # B2: source резолвится от repo, target — внутри worktree; ни один не должен
        # выходить за свою границу (abs или '..'). Та же защита, что у docs_dir.
        if not _is_safe_rel(v):
            raise ValueError(f"unsafe symlink path '{v}' (abs или '..')")
        return v


class SparseProject(BaseModel):
    """Переопределение sparse-правила для репозиториев, чей корень подходит под glob-ключ."""
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    exclude: list[str] | None = None
    include: list[str] = Field(default_factory=list)
    own: list[str] | None = None
    reference_scan: list[str] = Field(default_factory=list)

    @field_validator("exclude", "include", "own", "reference_scan")
    @classmethod
    def _safe_paths(cls, v: list[str] | None) -> list[str] | None:
        for name in v or []:
            if not _is_safe_rel(name):
                raise ValueError(f"unsafe sparse path '{name}' (abs или '..')")
        return v


class Sparse(BaseModel):
    """Частичная копия worktree воркера: что не класть в неё и что догружать сразу.

    exclude — каталоги репозитория, которых нет в копии; own — шаблоны каталогов самой задачи
    (`{id}` = номер задачи); include — каталоги, которые нужны всегда; reference_scan — каталоги
    исходников, где ищутся ссылки на исключённые каталоги (их тоже кладём в копию).
    Ключи `projects` — glob по корню репозитория. enabled=False → полная копия.
    """
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    exclude: list[str] = Field(default_factory=list)
    own: list[str] = Field(default_factory=list)
    include: list[str] = Field(default_factory=list)
    reference_scan: list[str] = Field(default_factory=list)
    projects: dict[str, SparseProject] = Field(default_factory=dict)

    @field_validator("exclude", "include", "own", "reference_scan")
    @classmethod
    def _safe_paths(cls, v: list[str]) -> list[str]:
        for name in v:
            if not _is_safe_rel(name):
                raise ValueError(f"unsafe sparse path '{name}' (abs или '..')")
        return v


class Worktree(BaseModel):
    """Настройка worktree роли: симлинки и копируемые файлы (= PROJECT_FILES)."""
    model_config = ConfigDict(extra="forbid")
    symlinks: list[Symlink] = Field(default_factory=list)
    copies: list[str] = Field(default_factory=list)
    sparse: Sparse = Field(default_factory=Sparse)

    @field_validator("copies")
    @classmethod
    def _safe_copies(cls, v: list[str]) -> list[str]:
        # B2: copies резолвятся как repo/<name> и пишутся как wt_path/<name>;
        # abs или '..' позволили бы чтение/запись вне repo/worktree. Та же защита,
        # что у symlinks (симметрично — иначе copies остаётся дырой).
        for name in v:
            if not _is_safe_rel(name):
                raise ValueError(f"unsafe copy path '{name}' (abs или '..')")
        return v


class DocsDir(BaseModel):
    """Скаффолдинг doc-папки роли в docs_work/.

    ``requires='feature'`` → плейсхолдер ``{feature}`` обязателен в path; если фича
    не передана при спавне — скаффолд пропускается.
    """
    model_config = ConfigDict(extra="forbid")
    path: str
    template: str | None = None
    requires: Literal["feature"] | None = None

    @field_validator("path", "template")
    @classmethod
    def _safe_rel(cls, v: str | None) -> str | None:
        # B2: путь/шаблон не должны выходить за .orchestra/pipelines/<name>/ (abs или '..').
        # {feature} подставляется в рантайме — containment проверяет B3.
        if v is not None and not _is_safe_rel(v):
            raise ValueError(f"unsafe docs_dir path '{v}' (abs или '..')")
        return v


class Tg(BaseModel):
    """Параметры Telegram-топика роли (emoji + шаблон topic)."""
    model_config = ConfigDict(extra="forbid")
    emoji: str = ""
    topic: str = ""


class PromptLayers(BaseModel):
    """Порядок слоёв промпта по kind. ``{role}`` подставляется на резолве.

    Пути относительны ``.orchestra/pipelines/<name>/prompts/``.
    """
    model_config = ConfigDict(extra="forbid")
    orchestrator: list[str] = Field(
        default_factory=lambda: ["base.md", "roles/{role}.md", "_pipeline.md"])
    worker: list[str] = Field(
        default_factory=lambda: ["base.md", "roles/{role}.md"])

    @field_validator("orchestrator", "worker")
    @classmethod
    def _safe_layers(cls, v: list[str]) -> list[str]:
        # B2: слои не должны выходить за .orchestra/pipelines/<name>/prompts/. Плейсхолдер
        # {role} безопасен (_is_safe_rel("roles/{role}.md") True).
        for layer in v:
            if not _is_safe_rel(layer):
                raise ValueError(f"unsafe prompt layer '{layer}' (abs или '..')")
        return v



class Defaults(BaseModel):
    """Дефолты пайплайна. Роль переопределяет: скаляр — replace, список — union."""
    model_config = ConfigDict(extra="forbid")
    model: str = "opus"
    skills: AllOrList = "all"
    # Fail-CLOSED (#224): `"all"` в `_merge_list` ПОГЛОЩАЕТ любой список, поэтому пайплайн,
    # забывший строку `mcp_servers:`, раздавал бы каждой роли все user-level MCP-серверы
    # вместе с их секретами. Раздача остаётся возможной — но только когда её попросили явно.
    mcp_servers: AllOrList = []
    inherit_claude_md: bool = True
    prompt_layers: PromptLayers = Field(default_factory=PromptLayers)
    worktree: Worktree = Field(default_factory=Worktree)
    base_branch_strategy: BranchStrategy = "parent"
    docs_scaffold: bool = True

    @field_validator("model")
    @classmethod
    def _model_known(cls, v: str) -> str:
        if not _model_is_known(v):
            # #366: the registry can now hold 400+ catalog models — don't dump
            # them all into the error, list aliases plus a bounded id sample.
            ids = sorted(MODELS)
            sample = ids[:20]
            suffix = f" … (+{len(ids) - 20} more)" if len(ids) > 20 else ""
            raise ValueError(
                f"unknown model '{v}'. aliases={sorted(ALIASES)} "
                f"ids={sample}{suffix}")
        return v

    @field_validator("skills")
    @classmethod
    def _safe_skills(cls, v: AllOrList) -> AllOrList:
        return _validate_skill_names(v)


class RoleSpec(BaseModel):
    """Сырая роль из манифеста. Опциональные поля (model/skills/...) = None →
    наследуются из defaults на резолве. kind/label — обязательны для контракта.
    """
    model_config = ConfigDict(extra="forbid")
    kind: Kind
    label: str
    order: int = 100
    disabled_tools: list[str] = Field(default_factory=list)
    _disabled_tools_valid = field_validator("disabled_tools", mode="before")(parse_disabled_tools)
    can_spawn: list[str] = Field(default_factory=list)  # "*" = любая роль; [] = терминал
    allow_unrouted_workers: bool = False
    # Модули — переиспользуемые блоки промпта (prompts/modules/{m}.md), инлайнятся
    # в system_prompt после слоёв роли. Пусто → ничего не добавляется.
    modules: list[str] = Field(default_factory=list)
    # Переопределения defaults (None → наследуем):
    model: str | None = None
    effort: EffortSpec | None = None
    skills: AllOrList | None = None
    mcp_servers: AllOrList | None = None
    base_branch_strategy: BranchStrategy | None = None
    inherit_claude_md: bool | None = None
    docs_scaffold: bool | None = None
    # Роле-специфика:
    docs_dir: DocsDir | None = None
    tg: Tg | None = None
    when: str | None = None
    not_for: str | None = None
    description: str | None = None

    @field_validator("model")
    @classmethod
    def _model_known(cls, v: str | None) -> str | None:
        if v is not None and not _model_is_known(v):
            raise ValueError(f"unknown model '{v}'")
        return v

    @field_validator("effort")
    @classmethod
    def _effort_keys(cls, v: EffortSpec | None) -> EffortSpec | None:
        """Карта эффорта: нормализовать ключи-модели; неизвестная СТУПЕНЬ — отказ.

        Два разных исхода у двух разных ошибок, и разница не косметическая:

        * **Неизвестная ступень → `ValueError`** (манифест не грузится). Пропуск такой
          строки не «оставляет как было», а ТИХО МЕНЯЕТ МАРШРУТ: опечатка в ключе Sol
          роняет его на `default`, то есть с `xhigh` на `high`, — и с перечитыванием на
          границе хода это уезжает живым агентам само. Список ступеней замкнут и известен
          на момент загрузки, гонки инициализации здесь нет, поэтому опечатка однозначна.
          Цена принята осознанно: спавн новых агентов падает, пока не починят; живые при
          этом работают — `AgentSession._apply_manifest_effort` на сбой резолва оставляет
          текущее значение и НЕ пересобирает бэкенды.
        * **Неизвестный ключ модели → warning, ключ сохраняем.** Реестр моделей
          досоздаётся на старте (`models.fetch_models_from_proxy`), манифест мог быть
          разобран раньше него — отказ или выброс потеряли бы валидную строку из-за
          порядка инициализации.

        Скаляр сохраняем для обратной совместимости, кроме ограниченного по модели persistent.
        """
        if v == "persistent":
            raise ValueError("persistent must be scoped to the exact Hub Astra model")
        if not isinstance(v, dict):
            return v
        from app.backend_codex import CODEX_REASONING_EFFORTS  # владелец набора ступеней
        out: dict[str, str] = {}
        for key, val in v.items():
            if val == "persistent" and _canon_model(key) != HUB_ASTRA_MODEL:
                raise ValueError(f"persistent effort requires {HUB_ASTRA_MODEL}")
            if val not in CODEX_REASONING_EFFORTS:
                raise ValueError(
                    f"effort['{key}']: unknown level '{val}'; "
                    f"known={sorted(CODEX_REASONING_EFFORTS)}")
            # Порядок проверок: рантайм раньше модели, иначе ключи "codex"/"grok" (они же
            # алиасы моделей gpt-6.1-sol и grok-4.6) читались бы как модель — и ключ
            # "codex" не покрывал бы Luna. Имена рантаймов здесь ЗАРЕЗЕРВИРОВАНЫ: выбрать
            # ими конкретную модель нельзя, для этого есть полный id.
            if key == "default" or _is_runtime(key):
                out[key] = val
            elif _model_is_known(key):
                validate_model_effort(_canon_model(key), val)
                out[_canon_model(key)] = val
            else:
                # Незнакомый ключ НЕ выбрасываем: реестр моделей досоздаётся на старте
                # (`fetch_models_from_proxy`), и манифест мог быть разобран раньше него —
                # выброс сделал бы валидную строку невосстановимо потерянной. Ключ просто
                # не совпадёт ни с одной моделью, пока она не появится.
                logger.warning(
                    f"effort: key '{key}' — не известная модель и не рантайм; "
                    f"сработает только если такая модель появится в реестре")
                out[key] = val
        return out

    @model_validator(mode="after")
    def _persistent_worker_only(self):
        if self.kind != "worker" and isinstance(self.effort, dict) and "persistent" in self.effort.values():
            raise ValueError("persistent effort requires a worker")
        return self

    @field_validator("modules")
    @classmethod
    def _safe_modules(cls, v: list[str]) -> list[str]:
        # B2: имя модуля → prompts/modules/{m}.md; не должно выходить за изоляцию
        # (abs или '..'). Та же защита, что у docs_dir/prompt_layers.
        for m in v:
            if not _is_safe_rel(m):
                raise ValueError(f"unsafe module name '{m}' (abs или '..')")
        return v

    @field_validator("skills")
    @classmethod
    def _safe_skills(cls, v: AllOrList | None) -> AllOrList | None:
        return _validate_skill_names(v)


class PipelineConfig(BaseModel):
    """Сырой манифест пайплайна (роли с None-полями, до наследования)."""
    model_config = ConfigDict(extra="forbid")
    name: str
    description: str = ""
    validation: ValidationMode = "fail-closed"
    defaults: Defaults = Field(default_factory=Defaults)
    roles: dict[str, RoleSpec]

    @model_validator(mode="after")
    def _check_graph(self) -> "PipelineConfig":
        """can_spawn ⊆ roles (кроме '*'): ссылка на несуществующую роль → ошибка."""
        known = set(self.roles)
        for rname, r in self.roles.items():
            if rname != "worker" and isinstance(r.effort, dict) and "persistent" in r.effort.values():
                raise ValueError("persistent is only available to the worker role")
            for child in r.can_spawn:
                if child != "*" and child not in known:
                    raise ValueError(
                        f"pipeline '{self.name}': role '{rname}' can_spawn references "
                        f"unknown role '{child}'. known={sorted(known)}")
        return self


class ResolvedRole(BaseModel):
    """RoleSpec после слияния defaults→role. Все поля заполнены, None нет.

    То, что отдаётся наружу (manager/workspace/tg).
    """
    model_config = ConfigDict(extra="forbid")
    name: str
    pipeline: str
    kind: Kind
    label: str
    order: int
    can_spawn: list[str]
    disabled_tools: list[str] = Field(default_factory=list)
    allow_unrouted_workers: bool
    modules: list[str]
    model: str
    effort: EffortSpec | None
    skills: AllOrList
    mcp_servers: AllOrList
    base_branch_strategy: BranchStrategy
    inherit_claude_md: bool
    docs_scaffold: bool
    docs_dir: DocsDir | None
    tg: Tg | None
    when: str | None
    not_for: str | None
    description: str | None
    prompt_layers: list[str]  # выбранный (orchestrator|worker) список с подставленным {role}

    @property
    def is_orchestrator(self) -> bool:
        return self.kind == "orchestrator"


# ── Загрузка манифеста ─────────────────────────────────────────────────────

class _ManifestUnstable(OSError):
    """Файл сменился между stat и чтением — прочитанное невалидно, нужен повтор."""


@lru_cache(maxsize=64)
def _load_pipeline_cached(name: str, path: Path, stamp: tuple[int, int]) -> PipelineConfig:
    """Разбор манифеста. Ключ кэша включает (mtime_ns, размер) — правка даёт промах.

    Размер в ключе не избыточен: пара «та же секунда + тот же размер» уже давала
    ложное попадание в кеше байткода CPython, и стоила полутора часов отладки (#214).
    """
    text = path.read_text()
    after = path.stat()
    if (after.st_mtime_ns, after.st_size) != stamp:
        # Файл писали, пока мы читали. Проверки схемы тут не защищают: НЕДОПИСАННЫЙ YAML
        # бывает синтаксически валидным, и роль молча получила бы неполную карту эффорта —
        # а с #214 такая карта уезжает живым агентам на их следующем ходе.
        # lru_cache исключения не кеширует, поэтому отравленной записи не остаётся.
        raise _ManifestUnstable(f"pipeline '{name}' changed while being read")
    data = yaml.safe_load(text) or {}
    cfg = PipelineConfig(**data)  # pydantic: схема + граф can_spawn
    if cfg.name != name:
        raise ValueError(f"pipeline name '{cfg.name}' != dir '{name}'")
    return cfg


def _resolve_pipeline_manifest(name: str) -> Path | None:
    """Resolve ``pipeline.yaml`` with private overlay pipelines layered over public pipelines."""
    from app.overlay import OverlayValidationError, overlay_pipelines_dir, safe_overlay_subpath

    overlay_pdir = overlay_pipelines_dir()
    if overlay_pdir is not None:
        try:
            candidate = safe_overlay_subpath(overlay_pdir, name, "pipeline.yaml")
            if candidate.is_file():
                return candidate
        except OverlayValidationError as exc:
            logger.warning("Ignoring unsafe overlay pipeline '%s': %s", name, exc)
    public_path = PIPELINES_DIR / name / "pipeline.yaml"
    if public_path.is_file():
        return public_path
    return None


def _has_overlay_pipeline(name: str) -> bool:
    from app.overlay import OverlayValidationError, overlay_pipelines_dir, safe_overlay_subpath

    overlay_pdir = overlay_pipelines_dir()
    if overlay_pdir is None or not _is_safe_component(name):
        return False
    try:
        return safe_overlay_subpath(overlay_pdir, name, "pipeline.yaml").is_file()
    except OverlayValidationError:
        return False


def load_pipeline(name: str) -> PipelineConfig:
    """Прочитать ``.orchestra/pipelines/<name>/pipeline.yaml``, провалидировать, кэшировать.

    Кэш инвалидируется по (mtime_ns, размер): правка манифеста при живом сервере видна
    сразу, без рестарта (#214 — эффорт перечитывается на границе каждого хода).
    Один ``stat`` на вызов, разбор — только на изменившемся файле.

    Чтение стабильное: если файл сменился ПОКА мы его читали, разбор отбрасывается и
    попытка повторяется (до трёх раз). Неатомарная запись извне — редактором, `sed -i`,
    деплоем — иначе отдала бы недописанный YAML, который бывает синтаксически валидным.

    :raises FileNotFoundError: если папки/файла нет.
    :raises pydantic.ValidationError: если схема битая (extra-поле, неверный kind/model).
    :raises ValueError: если ``name`` в файле не совпадает с именем папки, либо битый
        граф can_spawn.
    :raises OSError: если файл менялся в течение всех трёх попыток чтения.
    """
    # Empty name = legacy/ad-hoc session with no pipeline → treat as "not found"
    # so callers' FileNotFoundError branch handles it (role=None), not a crash.
    if not name:
        raise FileNotFoundError("pipeline name is empty")
    if not _is_safe_component(name):
        raise ValueError(f"unsafe pipeline name '{name}'")
    path = _resolve_pipeline_manifest(name)
    if path is None:
        raise FileNotFoundError(f"pipeline '{name}' not found at {PIPELINES_DIR / name / 'pipeline.yaml'}")
    unstable: _ManifestUnstable | None = None
    for _ in range(3):
        st = path.stat()
        try:
            return _load_pipeline_cached(name, path, (st.st_mtime_ns, st.st_size))
        except _ManifestUnstable as e:
            unstable = e
    raise unstable


# Вызывающие (и ~23 теста) чистят кэш через load_pipeline.cache_clear() — адрес
# сохраняем, чтобы разбиение на «stat + разбор» не расползлось по коду.
load_pipeline.cache_clear = _load_pipeline_cached.cache_clear
load_pipeline.cache_info = _load_pipeline_cached.cache_info


def get_worktree_config(pipeline_name: str) -> Worktree:
    """Вернуть worktree-конфиг пайплайна (``defaults.worktree``).

    Это pipeline-level настройка (симлинки + copies), общая для всех ролей —
    в :class:`ResolvedRole` её нет.

    :raises FileNotFoundError: если манифест отсутствует (пробрасываем, чтобы
        вызывающий в manager сделал fallback на upstream-поведение).
    """
    return load_pipeline(pipeline_name).defaults.worktree


def list_pipelines() -> list[dict]:
    """Скан ``.orchestra/pipelines/`` и overlay ``$ORCHESTRA_OVERLAY_DIR/pipelines/``. Для UI-дропдауна.

    Возвращает ``[{name, description, roles:[...], valid:bool, error:str|None}]``.
    Битый манифест НЕ роняет список — помечается ``valid=False`` с текстом ошибки.
    """
    from app.overlay import overlay_pipelines_dir

    names: set[str] = set()
    for base in (PIPELINES_DIR, overlay_pipelines_dir()):
        if base is None or not base.is_dir():
            continue
        for d in base.iterdir():
            if d.is_dir() and _is_safe_component(d.name) and (d / "pipeline.yaml").is_file():
                names.add(d.name)
    out: list[dict] = []
    for name in sorted(names):
        try:
            cfg = load_pipeline(name)
            out.append({"name": cfg.name, "description": cfg.description,
                        "roles": sorted(cfg.roles), "valid": True, "error": None})
        except Exception as e:  # noqa: BLE001 — намеренно глотаем, чтобы список не падал
            out.append({"name": name, "description": "", "roles": [],
                        "valid": False, "error": str(e)})
    return out


# ── Резолв роли: наследование defaults→roles ──────────────────────────────

def _merge_scalar(default_val, role_val):
    """Скаляр: роль переопределяет, если задала (не None); иначе наследуем."""
    return default_val if role_val is None else role_val


def _merge_list(default_val: AllOrList, role_val: AllOrList | None) -> AllOrList:
    """Список: union(defaults ∪ role). ``"all"`` в любом из двух → ``"all"`` (поглощает)."""
    if role_val is None:
        return default_val
    if default_val == "all" or role_val == "all":
        return "all"
    return sorted(set(default_val) | set(role_val))


# Retired roles mapped to their active replacement for read/resume/prompt/effort/skill
# backward compatibility of existing persisted sessions (e.g. live/archived role='specialist'
# rows in data/orchestra.db). Spawn validation (`validate_spawn`) still checks `pipeline.roles`
# directly and rejects creating new sessions with any retired role.
RETIRED_ROLE_FALLBACKS: dict[str, str] = {
    "specialist": "worker",
}


def _effective_role_name(pipeline: PipelineConfig, role: str) -> str:
    """Resolve an active role name, falling back for retired roles in `RETIRED_ROLE_FALLBACKS`."""
    if role in pipeline.roles:
        return role
    fallback = RETIRED_ROLE_FALLBACKS.get(role)
    if fallback and fallback in pipeline.roles:
        return fallback
    return role


def resolve_role(pipeline: PipelineConfig, role: str) -> ResolvedRole:
    """Слить роль с defaults в :class:`ResolvedRole` (все поля заполнены).

    Скаляр — роль переопределяет если задан, иначе defaults. Список (skills/
    mcp_servers) — union с поглощением ``"all"``. ``prompt_layers`` — по kind роли
    с подстановкой ``{role}``.

    :raises KeyError: если ``role`` нет в ``pipeline.roles`` (и нет fallback-замены).
    """
    effective = _effective_role_name(pipeline, role)
    spec = pipeline.roles[effective]
    d = pipeline.defaults
    layers_tmpl = (d.prompt_layers.orchestrator if spec.kind == "orchestrator"
                   else d.prompt_layers.worker)
    return ResolvedRole(
        name=effective, pipeline=pipeline.name, kind=spec.kind, label=spec.label,
        order=spec.order, can_spawn=spec.can_spawn,
        allow_unrouted_workers=spec.allow_unrouted_workers,
        modules=spec.modules, disabled_tools=spec.disabled_tools,
        model=_merge_scalar(d.model, spec.model),
        effort=spec.effort,
        skills=_merge_list(d.skills, spec.skills),
        mcp_servers=_merge_list(d.mcp_servers, spec.mcp_servers),
        base_branch_strategy=_merge_scalar(d.base_branch_strategy, spec.base_branch_strategy),
        inherit_claude_md=_merge_scalar(d.inherit_claude_md, spec.inherit_claude_md),
        docs_scaffold=_merge_scalar(d.docs_scaffold, spec.docs_scaffold),
        docs_dir=spec.docs_dir, tg=spec.tg,
        when=spec.when, not_for=spec.not_for, description=spec.description,
        prompt_layers=[p.replace("{role}", effective) for p in layers_tmpl],
    )


def default_codex_effort(model: str, *, role: str = "", is_orchestrator: bool = False) -> str:
    """Fallback only: explicit effort and exact manifest model keys take priority."""
    if _canon_model(model) == "gpt-6.2-sol":
        return "high" if is_orchestrator or role in {"orchestrator", "sub-orchestrator", "reviewer"} else "medium"
    return "high"


def resolve_effort(effort: EffortSpec | None, model: str, runtime: str, *,
                   at_spawn: bool = False) -> str | None:
    """Resolve the effort for a canonical model ID or alias.

    Maps resolve by exact model, runtime, then ``default``. Hub Opus falls back to high.
    """
    canonical = _canon_model(model)
    fallback = HUB_DEFAULT_EFFORT if canonical in HUB_OPUS_MODELS else None
    if isinstance(effort, str):
        if effort == "persistent":
            raise ValueError("persistent requires an exact model binding")
        validate_model_effort(canonical, effort)
        return effort or None
    if not isinstance(effort, dict):
        return fallback
    if effort.get(canonical):
        if effort[canonical] == "persistent":
            if canonical != HUB_ASTRA_MODEL:
                raise ValueError(f"persistent effort requires {HUB_ASTRA_MODEL}")
            # A reload or model switch cannot grant a new admission.
            if not at_spawn:
                return None
        validate_model_effort(canonical, effort[canonical])
        return effort[canonical]
    if canonical in {
        "antigravity/gemini-pro-orchestrator-g1-pro",
        "antigravity/gemini-pro-orchestrator-argon",
        "antigravity/gemini-pro-orchestrator-neon",
    }:
        # Fixed offered ID: generic role defaults must not invent an effort
        # suffix. Explicit scalar/model-specific effort still requires native ACK.
        return None
    # A general role/runtime default cannot overwrite an explicit model variant.
    suffix = re.search(r"-(xhigh|high|medium|low)$", canonical)
    if suffix:
        return suffix.group(1)
    for key in (runtime, "default"):
        val = effort.get(key)
        if val == "persistent":
            raise ValueError("persistent requires an exact model binding")
        if val:
            validate_model_effort(canonical, val)
            return val
    return fallback


class SpawnEffortError(ValueError):
    """The requested high alias does not match the effective role's default."""


def require_high_default(role: ResolvedRole | None, model: str) -> str:
    default = resolve_effort(role.effort, model, backend_for_model(model), at_spawn=True) if role else None
    if default != "high":
        raise SpawnEffortError("effort='high' requires a high pipeline default. Omit effort to inherit the default.")
    return default


def get_role(pipeline_name: str, role: str) -> ResolvedRole | None:
    """Загрузить пайплайн и резолвнуть роль. None, если роли (и fallback-замены) нет в манифесте."""
    cfg = load_pipeline(pipeline_name)
    effective = _effective_role_name(cfg, role)
    return resolve_role(cfg, effective) if effective in cfg.roles else None


def known_roles(pipeline_name: str) -> list[str]:
    """Отсортированный список имён ролей пайплайна."""
    return sorted(load_pipeline(pipeline_name).roles)


# ── Резолв путей промпта (полная изоляция: только .orchestra/pipelines/<name>/prompts/) ─

def prompt_path(pipeline_name: str, rel: str) -> Path:
    """Путь к слою промпта. При наличии overlay-пайплайна слой сначала ищется в
    ``$ORCHESTRA_OVERLAY_DIR/pipelines/<name>/prompts/``, затем в ``.orchestra/pipelines/<name>/prompts/``.

    ``rel`` — элемент prompt_layers (``base.md``, ``roles/coder.md``, ``_pipeline.md``).
    """
    from app.overlay import OverlayValidationError, overlay_pipelines_dir, safe_overlay_subpath

    overlay_pdir = overlay_pipelines_dir()
    if overlay_pdir is not None and _is_safe_component(pipeline_name) and _is_safe_rel(rel):
        try:
            candidate = safe_overlay_subpath(overlay_pdir, pipeline_name, "prompts", rel)
            if candidate.is_file():
                return candidate
        except OverlayValidationError as exc:
            logger.warning("Ignoring unsafe overlay prompt path '%s/%s': %s", pipeline_name, rel, exc)
    public_path = PIPELINES_DIR / pipeline_name / "prompts" / rel
    if public_path.is_file():
        return public_path
    if pipeline_name != DEFAULT_PIPELINE and _has_overlay_pipeline(pipeline_name):
        fallback = PIPELINES_DIR / DEFAULT_PIPELINE / "prompts" / rel
        if fallback.is_file():
            return fallback
    return public_path


def template_path(pipeline_name: str, template: str) -> Path:
    """Путь к шаблону doc-папки (overlay ``$ORCHESTRA_OVERLAY_DIR/pipelines/<name>/templates/`` → public)."""
    from app.overlay import OverlayValidationError, overlay_pipelines_dir, safe_overlay_subpath

    overlay_pdir = overlay_pipelines_dir()
    if overlay_pdir is not None and _is_safe_component(pipeline_name) and _is_safe_rel(template):
        try:
            candidate = safe_overlay_subpath(overlay_pdir, pipeline_name, "templates", template)
            if candidate.is_file():
                return candidate
        except OverlayValidationError as exc:
            logger.warning("Ignoring unsafe overlay template '%s/%s': %s", pipeline_name, template, exc)
    public_path = PIPELINES_DIR / pipeline_name / "templates" / template
    if public_path.is_file():
        return public_path
    if pipeline_name != DEFAULT_PIPELINE and _has_overlay_pipeline(pipeline_name):
        fallback = PIPELINES_DIR / DEFAULT_PIPELINE / "templates" / template
        if fallback.is_file():
            return fallback
    return public_path


def build_prompt_modules(pipeline_name: str, modules: list[str] | tuple[str, ...]) -> str:
    """Assemble named modules from the canonical pipeline prompt library."""
    parts: list[str] = []
    for module in modules:
        if not _is_safe_rel(module):
            raise ValueError(f"unsafe module name '{module}' (abs или '..')")
        path = prompt_path(pipeline_name, f"modules/{module}.md")
        if not path.is_file():
            raise FileNotFoundError(
                f"pipeline '{pipeline_name}' module '{module}' not found at {path}"
            )
        parts.append(path.read_text().strip())
    return "\n\n".join(parts)


def provider_prompt_overlay(runtime: str) -> str:
    """Canonical provider contract, independent of role/custom overlays."""
    if runtime != "antigravity":
        return ""
    return prompt_path(DEFAULT_PIPELINE, "providers/antigravity.md").read_text().strip()


def build_system_prompt(
    pipeline_name: str,
    role: str,
    scope: str = "",
    *,
    allow_overlay_context: bool = False,
) -> str:
    """Собрать system_prompt из prompt_layers резолвнутой роли.

    Каждый слой читается из ``.orchestra/pipelines/<name>/prompts/<layer>`` (или
    оверлейного пайплайна) через :func:`prompt_path`. Отсутствующий слой-файл
    пропускается. Конкатенация через ``\\n\\n``. Динамика (каталог ролей, блоки других
    оркестраторов/воркеров) добавляется вызывающим в manager — здесь только статика из
    файлов и провалидированные слои overlay (`global/` → `projects/<id>/`).

    После слоёв роли инлайнятся ``modules`` — переиспользуемые блоки промпта из
    ``prompts/modules/{m}.md`` (та же изоляция). Отсутствующий модуль пропускается с
    warning (роль не должна падать из-за недостающего блока).

    :raises FileNotFoundError: если манифест пайплайна отсутствует (на Этапе 3 manager
        ловит и делегирует в legacy-путь апстрима).
    """
    from app.prompting import build_overlay_prompt_block

    rr = resolve_role(load_pipeline(pipeline_name), role)
    parts: list[str] = []
    for layer in rr.prompt_layers:
        p = prompt_path(pipeline_name, layer)
        if p.is_file():
            parts.append(p.read_text())
    module_text = build_prompt_modules(pipeline_name, rr.modules)
    if module_text:
        parts.append(module_text)
    overlay_block = build_overlay_prompt_block(
        scope,
        role=rr.name,
        is_orchestrator=rr.is_orchestrator,
        allow_overlay_context=allow_overlay_context,
    )
    if overlay_block:
        parts.append(overlay_block)
    return "\n\n".join(parts)


# ── Активный пайплайн ──────────────────────────────────────────────────────

def get_active_pipeline(scope: str = "", parent_pipeline: str = "") -> str:
    """Определить активный пайплайн для НОВОЙ сессии.

    1) ``parent_pipeline`` (от родителя при спавне) — главный источник: дети
       наследуют пайплайн родителя.
    2) пусто/корневой оркестратор → :data:`DEFAULT_PIPELINE`.

    Один пайплайн на дерево агентов — в середине цепочки сменить нельзя. Полная
    логика (чтение колонки sessions.pipeline) — Этап 7; здесь зафиксирована
    сигнатура и базовое поведение наследования.
    """
    if parent_pipeline:
        return parent_pipeline
    return DEFAULT_PIPELINE


# ── Валидация спавна (fail-closed / fail-open) ────────────────────────────

def validate_spawn(pipeline_name: str, parent_role: str | None, child_role: str) -> None:
    """Проверить допустимость спавна ``child_role`` родителем ``parent_role``.

    Неизвестная роль родителя или ребёнка — всегда ``ValueError``, в том числе
    при ``validation: fail-open``. Иначе whitelist ``can_spawn`` действует
    только на роли из манифеста, а любая чужая строка обходит его целиком (#36).

    ``can_spawn: ['*']`` значит любую *известную* роль, не любую строку.
    Корень (parent пуст/None) — спавн от юзера/UI, всегда разрешён. Пустой
    ``child_role`` (генерик-воркер) разрешён только если ``allow_unrouted_workers``.

    :raises ValueError: при запрещённом спавне.
    :raises FileNotFoundError: если манифест отсутствует (manager ловит → fallback).
    """
    cfg = load_pipeline(pipeline_name)

    if not parent_role:  # корень — спавн от юзера/UI
        return
    parent = cfg.roles.get(parent_role)
    if parent is None:
        raise ValueError(
            f"unknown parent role '{parent_role}' in pipeline '{pipeline_name}'. "
            f"known={known_roles(pipeline_name)}")
    if not child_role:  # генерик-воркер (роль не указана)
        if not parent.allow_unrouted_workers:
            raise ValueError(
                f"role '{parent_role}' must specify child role. "
                f"allowed: {parent.can_spawn or '(none)'}")
        return
    if child_role not in cfg.roles:
        raise ValueError(
            f"unknown role '{child_role}' in pipeline '{pipeline_name}'. "
            f"known={known_roles(pipeline_name)}. Use a listed pipeline role "
            "(e.g. worker or full-cycle if allowed) and put specialties in task.")
    if "*" in parent.can_spawn:
        return
    if child_role not in parent.can_spawn:
        raise ValueError(
            f"role '{parent_role}' cannot spawn '{child_role}'. "
            f"allowed: {parent.can_spawn or '(none — terminal)'}")
