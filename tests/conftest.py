"""Глобальные фикстуры для тестов orchestra.

Основные unit-тесты не должны зависеть от внешних интеграций (Telegram, сеть).
Здесь — общие autouse-моки, которые отрезают такие пути по умолчанию.

Интеграционные тесты (если появятся) пусть включают реальный bridge явно
через свою фикстуру или маркер.
"""

import os
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import unquote, urlsplit

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "needs_two_users: file ownership checks need passwordless sudo and two real users",
    )
    config.addinivalue_line(
        "markers",
        "needs_model: embedding tests need the optional orchestra[rag] dependencies",
    )
    config.addinivalue_line(
        "markers",
        "browser: uses real Playwright Chromium and is run outside the merge gate",
    )
    config.addinivalue_line(
        "markers",
        "live_probe: spends a real provider turn and runs only when explicitly requested",
    )

# MCP proofs in tests must never depend on a developer's or runner's secret.
os.environ["INTERNAL_TOKEN"] = "orchestra-pytest-only-token"

# Снимается ДО импорта app: `app.quota_gate` читает эти переменные на уровне модуля
# (`HARD_STOP_PCT`, `_startup_quota_env`), поэтому monkeypatch внутри фикстуры уже опаздывает.
# Квотные переменные — настройка ЖИВОГО процесса, а не ожидание тестов; гейт мержа наследует
# окружение сервера, и разовая правка `.env` красила 16 тестов и отбивала чужие мержи
# (11.09.2026, `QUOTA_GATED_LANES=`). Тест, которому нужен нестандартный набор, ставит его сам.
for _quota_var in (
    "QUOTA_GATED_LANES", "QUOTA_CURVED_LANES", "QUOTA_HARD_STOP_PCT",
    "QUOTA_LANE_HARD_STOP_PCT", "QUOTA_TOLERANCE_START_PP",
    "QUOTA_TOLERANCE_END_PP", "QUOTA_CURVE_EXPONENT",
):
    os.environ.pop(_quota_var, None)

# Either helper enables the read registry. Tests opt in with synthetic
# commands and topic bindings after collection.
for _tg_read_var in (
    "ORCHESTRA_TG_READ_POLL_CMD", "ORCHESTRA_TG_READ_SYNC_CMD", "ORCHESTRA_TG_READ_SYNC_TOPICS",
):
    os.environ.pop(_tg_read_var, None)

# Боевые пути снимаются ТОЖЕ до импорта app и до любой фикстуры. Пофикстурная изоляция
# опаздывает: приложение поднимается и из module/session-фикстур, и из кода, который
# выполняется на сборе тестов. 22.09.2026 это стоило боевого хранилища задач — тест вошёл
# в `lifespan`, тот позвал `load_dotenv()`, `.env` чекаута вернул
# `ORCHESTRA_TASK_REPOSITORY=<боевое>` поверх изоляции, и стартовая миграция переписала
# 1863 живые записи. Тест, которому нужен конкретный путь, задаёт его сам.
_PRODUCTION_PATH_VARS = ("ORCHESTRA_DB_PATH", "ORCHESTRA_TASK_REPOSITORY")
for _path_var in _PRODUCTION_PATH_VARS:
    os.environ.pop(_path_var, None)

# Каталог проектов уводится в песочницу тоже до любой фикстуры: сервер, поднятый
# module-фикстурой ОТДЕЛЬНЫМ процессом, наследует окружение раньше пофикстурной изоляции.
# 24.09.2026 такой uvicorn из worktree выполнил `migrate_v621()` над настоящими путями:
# закоммитил каталог в ветку воркера и файл каталога в /opt/project/other-repo.
_CATALOG_SANDBOX = Path(tempfile.mkdtemp(prefix="orchestra-test-catalog-"))
(_CATALOG_SANDBOX / "scopes").mkdir()
(_CATALOG_SANDBOX / "projects.yaml").write_text("version: 1\nprojects: []\n", encoding="utf-8")
os.environ["ORCHESTRA_PROJECT_CATALOG"] = str(_CATALOG_SANDBOX / "projects.yaml")
os.environ["ORCHESTRA_PROJECT_CATALOG_ROOT"] = str(_CATALOG_SANDBOX / "scopes")

# Keep operator Hub credentials and project grants out of test collection and child processes.
for _key in tuple(os.environ):
    if _key.startswith(("ORCHESTRA_HUB_", "HUB_RELAY", "T3_VPS_RELAY_", "ORCHESTRA_STUDIO_")):
        os.environ.pop(_key)
os.environ["ORCHESTRA_HUB_PROJECTS_FILE"] = str(_CATALOG_SANDBOX / "hub-projects.json")

# Isolated Claude profiles are untracked operator config (`data/claude_profiles.json`),
# registered into the model registry at import time. A test run must never pick up the
# operator's real profiles; tests opt in with their own synthetic file. Missing = 0 profiles.
os.environ["ORCHESTRA_CLAUDE_PROFILES_FILE"] = str(_CATALOG_SANDBOX / "claude_profiles.json")
os.environ.pop("ORCHESTRA_DISABLED_CLAUDE_PROFILES", None)
# Same for the unified isolated provider-account registry (`data/provider_accounts.json`).
os.environ["ORCHESTRA_PROVIDER_ACCOUNTS_FILE"] = str(_CATALOG_SANDBOX / "provider_accounts.json")
os.environ.pop("ORCHESTRA_DISABLED_PROVIDER_ACCOUNTS", None)

# 2026-12-12: pytest inherited ORCHESTRA_RUNNER_RUNTIMES from live orchestra.service,
# dialed /run/orchestra-runner/runner.sock, and preempted live controller_generation
# (breaking bg_create/bg_status across all projects). Strip runner/ACP mux flags and
# redirect sockets into the sandbox before `app` is imported.
for _runner_var in (
    "ORCHESTRA_RUNNER_RUNTIMES",
    "ORCHESTRA_RUNNER_BG_RUN",
    "ORCHESTRA_EXTERNAL_ACP_MUX",
    "ORCHESTRA_HUB_ACP_MUX",
    "ORCHESTRA_ACP_MUX_SOCKET",
):
    os.environ.pop(_runner_var, None)
os.environ["ORCHESTRA_RUNNER_SOCKET"] = str(_CATALOG_SANDBOX / "runner.sock")
os.environ["ORCHESTRA_ACP_MUX_SOCKET"] = str(_CATALOG_SANDBOX / "acp-mux.sock")


def _sqlite_file_path(database, *, uri=False):
    try:
        raw = os.fsdecode(os.fspath(database))
    except TypeError:
        return None
    if uri and raw.startswith("file:"):
        parsed = urlsplit(raw)
        if parsed.netloc and parsed.hostname != "localhost":
            return None
        raw = unquote(parsed.path)
    if raw == ":memory:":
        return None
    return Path(raw).resolve()


def _guard_sqlite_connect(connect, production_path):
    production_path = production_path.resolve()

    def guarded(database, *args, **kwargs):
        uri = kwargs.get("uri", args[6] if len(args) > 6 else False)
        if _sqlite_file_path(database, uri=uri) == production_path:
            raise AssertionError(
                f"test attempted to open production database: {production_path}"
            )
        return connect(database, *args, **kwargs)

    guarded._orchestra_production_db_guard = production_path
    return guarded


@pytest.fixture(autouse=True)
def _isolate_production_db(tmp_path):
    """A missing local patch must fail before SQLite can touch the production DB."""
    from app import db

    production_path = db._DEFAULT_DB_PATH.resolve()
    isolated_path = tmp_path / "orchestra.db"
    with pytest.MonkeyPatch.context() as guard_patch:
        guard_patch.setattr(db, "DB_PATH", isolated_path)
        guard_patch.setenv("ORCHESTRA_DB_PATH", str(isolated_path))
        # Tests opt into VPS task refs explicitly; a shell-level prefix must not
        # turn legacy numeric fixtures into unresolved V-prefixed tasks.
        guard_patch.delenv("ORCHESTRA_TASK_PREFIX", raising=False)
        # 11.09.2026: живой `ORCHESTRA_TASK_REPOSITORY` протёк в прогон тестов, и
        # фикстура записала в БОЕВОЕ хранилище задачу «upper» с ключом `seed:`
        # (`tests/task_seeds.py`). Она столкнулась по ссылке (project, origin, number=1)
        # с настоящей задачей seedon от 08.08 — и ВСЕ мержи во всех проектах встали с
        # `task repository contains a duplicate identity/reference/request`. Тест обязан
        # работать в своём каталоге; тот, кому нужно боевое, задаёт путь явно.
        guard_patch.setenv("ORCHESTRA_TASK_REPOSITORY", str(tmp_path / "tasks"))
        guard_patch.delenv("ORCHESTRA_RUNNER_RUNTIMES", raising=False)
        guard_patch.delenv("ORCHESTRA_RUNNER_BG_RUN", raising=False)
        guard_patch.delenv("ORCHESTRA_EXTERNAL_ACP_MUX", raising=False)
        guard_patch.delenv("ORCHESTRA_HUB_ACP_MUX", raising=False)
        guard_patch.setenv("ORCHESTRA_RUNNER_SOCKET", str(_CATALOG_SANDBOX / "runner.sock"))
        guard_patch.setenv("ORCHESTRA_ACP_MUX_SOCKET", str(_CATALOG_SANDBOX / "acp-mux.sock"))
        guard_patch.setattr(
            sqlite3,
            "connect",
            _guard_sqlite_connect(sqlite3.connect, production_path),
        )
        yield


@pytest.fixture(autouse=True)
def _isolate_forbidden_strings(tmp_path, monkeypatch):
    """Publish guards must never load the operator's live forbidden-string lists.

    Tests of the guard opt in by setting ENV_VAR / PUBLIC_ENV_VAR / OVERLAY_ENV_VAR
    to their own synthetic fixtures. Explicit overrides fail closed when missing or
    empty, so each sandbox file holds one synthetic sentinel token, including in
    child processes.
    """
    from app import forbidden_strings

    layer1 = tmp_path / "forbidden-strings.txt"
    layer1.write_text("# pytest sandbox layer 1\n__orchestra_pytest_layer1_sentinel__\n", encoding="utf-8")
    layer2 = tmp_path / "public-forbidden-strings.txt"
    layer2.write_text("# pytest sandbox layer 2\n__orchestra_pytest_layer2_sentinel__\n", encoding="utf-8")
    monkeypatch.setenv(forbidden_strings.ENV_VAR, str(layer1))
    monkeypatch.setenv(forbidden_strings.PUBLIC_ENV_VAR, str(layer2))
    monkeypatch.delenv(forbidden_strings.OVERLAY_ENV_VAR, raising=False)


@pytest.fixture(autouse=True)
def _isolate_publication_secrets(tmp_path, monkeypatch):
    """Publication tests must never inventory the operator's .env or secret files."""
    from app import publication_secrets

    monkeypatch.setattr(publication_secrets, "PLATFORM_ROOT", tmp_path / "publication-platform")


@pytest.fixture(autouse=True)
def _isolate_temp_rules():
    """Prompt assembly must not read the live `.orchestra/temp-rules.yaml` (V-936).

    The file is committed in this repository, so any test that builds a prompt for a project
    inside it would otherwise receive the live `<temporary-rules>` block. Tests of the rules
    themselves restore the real name in their own fixture.
    """
    from app import temp_rules

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(temp_rules, "RULES_FILE", temp_rules.Path(".orchestra") / "temp-rules.isolated-in-tests.yaml")
        yield


@pytest.fixture(autouse=True)
def _isolate_project_catalog(tmp_path):
    """Каталог проектов — тоже боевые данные: тест не должен видеть живые теги.

    Без изоляции `resolve_project_selector('orchestra')` в тесте попадал бы в настоящий
    тег и заводил строку соответствия живого пространства номеров. Тест, которому нужен
    каталог, пишет свой файл и выставляет `ORCHESTRA_PROJECT_CATALOG` сам.

    V-621: `own_catalog(scope)` больше не читает `<scope>/.orchestra/projects.yaml` с
    настоящего диска — `ORCHESTRA_PROJECT_CATALOG_ROOT` уводит его в пустую песочницу,
    так что случайный вызов с боевым scope громко падает, а не видит чужие файлы.
    """
    from app import project_catalog

    path = tmp_path / "projects.yaml"
    path.write_text("version: 1\nprojects: []\n", encoding="utf-8")
    scope_root = tmp_path / "scopes"
    scope_root.mkdir()
    with pytest.MonkeyPatch.context() as guard_patch:
        guard_patch.setenv("ORCHESTRA_PROJECT_CATALOG", str(path))
        guard_patch.setenv("ORCHESTRA_PROJECT_CATALOG_ROOT", str(scope_root))
        project_catalog.reset_cache()
        yield path
    project_catalog.reset_cache()


@pytest.fixture(autouse=True)
def _reset_live_broker():
    """Tests exercising restart shutdown must not leave the global SSE broker closed."""
    from app.live_broker import broker

    broker.reopen()
    yield
    broker.reopen()


@pytest.fixture(autouse=True)
def _forbid_restart_guard_on_test_runner(monkeypatch):
    """Настоящий страж рестарта, взведённый на pid самого pytest, убивает весь прогон.

    V-624: тесты рестарта глушили `os.kill`, но не `_arm_supervisor_exit_guard`, и тот
    поднимал настоящего помощника `app.restart_guard` с целью `os.getpid()`. Помощник
    оставался взведённым; первый же позднейший `TestClient` в teardown сообщал
    `application_teardown_complete`, и через 5 с помощник слал SIGKILL процессу pytest:
    прогон умирал без сводки с rc=137 около 35–38 %. Тест, которому нужен настоящий
    помощник, взводит его на свой дочерний процесс.
    """
    from app import restart_guard

    real_arm = restart_guard.arm_guard

    def guarded(**kwargs):
        if kwargs.get("target_pid") == os.getpid():
            raise AssertionError(
                "test armed the real restart guard on the pytest process; "
                "stub app.routes.system._arm_supervisor_exit_guard"
            )
        return real_arm(**kwargs)

    monkeypatch.setattr(restart_guard, "arm_guard", guarded)


@pytest.fixture
def no_real_exit_guard(monkeypatch):
    """Для тестов пути рестарта: `os.kill` они глушат, а помощник стража шлёт SIGKILL сам, по pidfd."""
    from app.routes import system

    monkeypatch.setattr(system, "_arm_supervisor_exit_guard", lambda **_kw: None)


@pytest.fixture(autouse=True)
def _offline_hub_pool_fetch(monkeypatch):
    """Every test starts with fake hub capacity; relay parser tests opt in with a fake transport."""
    from app import hub_pool

    async def available():
        return {"available": True, "reason": None, "providers": {
            provider: {"accounts": 1, "usable": 1, "unknown": 0, "threshold_pct": 100}
            for provider in hub_pool.PROVIDERS}}

    monkeypatch.setattr(hub_pool, "_cache", {"payload": None, "ts": 0.0, "ttl": 0.0})
    monkeypatch.setattr(hub_pool, "_lock", None)
    monkeypatch.setattr(hub_pool, "_fetch_relay_limits", available)


@pytest.fixture
def isolated_hub_env(monkeypatch, tmp_path):
    """Keep local relay tests independent of all inherited Hub routing/settings."""
    for key in list(os.environ):
        if key.startswith(("ORCHESTRA_HUB_", "HUB_RELAY", "T3_VPS_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))


@pytest.fixture
def configured_hub(tmp_path, monkeypatch):
    """Supply synthetic settings while keeping hub configuration admission real."""
    monkeypatch.setenv("ORCHESTRA_HUB_MCP_BASE", "http://hub.invalid")
    monkeypatch.setenv("ORCHESTRA_HUB_MCP_TOKEN", "orchestra-test-only-token")
    monkeypatch.delenv("ORCHESTRA_HUB_MCP_TOKEN_FILE", raising=False)
    monkeypatch.setenv("ORCHESTRA_HUB_SSH", "test@hub.invalid")
    monkeypatch.setenv("ORCHESTRA_HUB_SSH_KEY", str(tmp_path / "unused-hub-key"))


@pytest.fixture(autouse=True)
def _stable_worker_quota(request, monkeypatch):
    """Ordinary tests never read live subscription telemetry."""
    if request.node.path.name in {
        "test_quota_gate.py", "test_usage_readiness.py", "test_claude_api_credits.py",
    }:
        return
    from app import quota_gate

    def _window(window_id, minutes):
        # Начало окна и нулевой расход: любая полоса заведомо под линией (#343).
        return {
            "id": window_id, "window_minutes": minutes, "utilization": 0,
            "resets_at": datetime.fromtimestamp(
                time.time() + minutes * 60, timezone.utc,
            ).isoformat(),
        }

    async def available(model: str, observation_loader=None):
        return quota_gate.evaluate_worker_admission(
            model,
            {
                "anthropic": {"label": "Claude", "windows": [_window("seven_day", 10080)]},
                "codex": {"label": "Codex", "windows": [_window("primary", 300)]},
                "codex_spark": {
                    "label": "Codex Spark", "windows": [_window("primary", 300)],
                },
            },
            {
                "anthropic": time.time(),
                "codex": time.time(),
                "codex_spark": time.time(),
            },
        )

    monkeypatch.setattr(quota_gate, "get_worker_admission", available)


async def _empty_events():
    """Async iterator для мока backend.events(): ждёт cancellation, не yield'ит.

    Просто ``if False: yield`` создаёт пустой генератор — он завершается мгновенно,
    и внешний ``while True`` цикл в ``_persistent_event_loop`` крутится в hot-loop,
    не давая ``cancel()`` шанса сработать. Поэтому мы ждём вечно и завершаемся
    по CancelledError, имитируя живой backend, который просто молчит.
    """
    import asyncio
    try:
        await asyncio.Event().wait()  # ждём вечно
    except asyncio.CancelledError:
        return
    if False:
        yield  # never reached — нужно только чтобы это был async generator


def make_backend_mock() -> AsyncMock:
    """Стандартный мок для AgentSession._make_backend().

    Включает все методы текущего интерфейса backend (connect/send/disconnect/
    interrupt/reconnect) и корректный async iterator events().
    """
    m = AsyncMock(
        connect=AsyncMock(), send=AsyncMock(), disconnect=AsyncMock(),
        interrupt=AsyncMock(), reconnect=AsyncMock(),
    )
    m.events = MagicMock(side_effect=lambda: _empty_events())
    return m


@pytest.fixture(autouse=True)
def _hermetic_dashboard_env(monkeypatch):
    """Тест не должен зависеть от того, на чьей машине он запущен.

    Источника протечки два, и гасить надо оба:
    1) systemd-юнит Orchestra подаёт ``EnvironmentFile=.env``, поэтому у агента
       ``DASHBOARD_USER`` уже лежит в ``os.environ`` — файла в чекауте при этом нет
       (проверено: чистый клон main без .env всё равно давал 401);
    2) ``lifespan`` зовёт ``load_dotenv()``, который затянет ``.env`` обратно уже
       после любой предварительной очистки.

    С включённым auth все запросы к ``/api/`` получают 401 вместо ожидаемого кода:
    на CI такие тесты зелёные, у владельца красные. Тест, зависящий от чужого
    окружения, хуже красного — он не воспроизводится.

    Нужен включённый auth внутри теста — выставь переменные своим ``monkeypatch.setenv``.
    """
    import dotenv
    import app.quota_gate as quota_gate

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    # Keep ordinary tests independent from an operator's checkout-level `.env`;
    # tests that exercise live loading replace this path explicitly.
    monkeypatch.setattr(
        quota_gate,
        "_DOTENV_PATH",
        quota_gate.Path(__file__).with_name(".missing-quota-dotenv"),
    )
    quota_gate._dotenv_loaded = False
    for key in (
        "DASHBOARD_USER",
        "DASHBOARD_PASSWORD",
        "OWNER_MODE",
        "ARTIFACT_PUBLIC_LINKS_ENABLED",
        "PUBLIC_BASE_URL",
        "ARTIFACT_LINK_SECRET",
        "ARTIFACT_DEFAULT_TTL_SECONDS",
        "ARTIFACT_MAX_TTL_SECONDS",
        "ARTIFACT_MAX_BYTES",
        "STATE_DIRECTORY",
        "XDG_STATE_HOME",
        "QUOTA_HARD_STOP_PCT",
        "QUOTA_LANE_HARD_STOP_PCT",
        "QUOTA_TOLERANCE_START_PP",
        "QUOTA_TOLERANCE_END_PP",
        "QUOTA_CURVE_EXPONENT",
        "QUOTA_GATED_LANES",
        "QUOTA_CURVED_LANES",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _no_agentic_compact(monkeypatch):
    """Агентный аудит компакта (V-643) запускает настоящий CLI провайдера — в обычных
    тестах он выключен; тесты механики включают его сами и подменяют запуск прохода."""
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "0")


@pytest.fixture(autouse=True)
def _no_tg_bridge(monkeypatch):
    """Не зовём реальный Telegram Bot API в обычных тестах.

    Без этого ``TestClient(app)`` через lifespan() запускает aiogram-polling,
    который ждёт ответ от TG и блокирует тесты на минуты.
    """
    import app.tg_bridge as tb
    monkeypatch.setattr(tb, "start_bridge", AsyncMock())
    monkeypatch.setattr(tb, "stop_bridge", AsyncMock())


# Маркер → (заголовок, чем объяснить пропуск). Такие тесты проверяют то, что заглушками не
# проверяется, а молчаливый `skipped` даёт ту же зелёную сводку, что и пройденный тест.
_LOUD_SKIPS = {
    "needs_two_users": (
        "ПРОПУЩЕНЫ ПРОВЕРКИ ВЛАДЕНИЯ ФАЙЛАМИ",
        "нет беспарольного sudo. Владение файлами нельзя проверить заглушками — "
        "нужны два реальных владельца.",
    ),
    "needs_model": (
        "ПРОПУЩЕН РЕАЛЬНЫЙ СЛОЙ RAG",
        "в этом окружении нет эмбеддера. Индексация, чанкинг и поиск заглушками не "
        "моделируются — правка RAG этим прогоном НЕ проверена. Ставить deps в worktree НЕ "
        "надо, прогнать интерпретатором сервера:\n"
        "  $HOME/orchestra/.venv/bin/python -m pytest tests/test_rag.py",
    ),
}


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """Кричать о пропущенных тестах, чей пропуск неотличим от успеха.

    Печатаем отдельной строкой, сколько именно проверок НЕ выполнялось и почему.
    """
    for marker, (headline, why) in _LOUD_SKIPS.items():
        skipped = [
            report for report in terminalreporter.stats.get("skipped", [])
            if marker in getattr(report, "keywords", {})
        ]
        if not skipped:
            continue
        names = ", ".join(sorted(report.nodeid.split("::")[-1] for report in skipped))
        terminalreporter.write_sep("=", headline, red=True, bold=True)
        terminalreporter.write_line(f"{len(skipped)} теста(ов) не выполнялись: {why}", red=True)
        terminalreporter.write_line(f"  {names}", red=True)


@pytest.fixture(autouse=True)
def _isolate_worktree_root(tmp_path, monkeypatch):
    """Никакой тест не должен видеть НАСТОЯЩИЙ каталог worktrees.

    Страховка после #62: `TestClient(app)` поднимает lifespan, а тот запускал уборку
    рабочих копий. Тест с временной БД и настоящим WORKTREE_ROOT удалял чистые worktree'ы
    всех проектов — воспроизведено, зелёный `pytest tests/test_build_signal.py` стирал
    приманки. Первичная защита — уборка не стартует под pytest (`app/manager.py`), эта
    фикстура прикрывает следующий тест, который забудет про изоляцию.

    Тестам, которым нужен свой корень, ничего не мешает переопределить его своим
    monkeypatch — он ляжет поверх.
    """
    root = tmp_path / "_isolated_worktrees"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr("app.workspace.WORKTREE_ROOT", root)


# ── sync-Playwright и pytest-asyncio в одном процессе ────────────────────────
# Сессионная фикстура pytest-playwright зовёт `sync_playwright().start()` и
# останавливает её только в конце СЕССИИ. Пока она жива, в главном потоке висит
# запущенный event loop, и любой последующий `@pytest.mark.asyncio` падает
# `RuntimeError: Runner.run() cannot be called from a running event loop`.
# Замер (#318): после `tests/test_t314_analytics_browser.py` проба видит
# `<_UnixSelectorEventLoop running=True closed=False>`, после файла со своей
# закрытой сессией — `None`; тест-гейт собирает мапнутые тесты в ОДИН прогон,
# поэтому договорённость «гонять браузерные отдельным вызовом» не исполняется.
# Ниже — та же цепочка фикстур pytest-playwright, но с модульной областью:
# каждый браузерный файл закрывает свою сессию за собой.
@pytest.fixture(scope="module")
def playwright():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as instance:
        yield instance


@pytest.fixture(scope="module")
def browser_type(playwright, browser_name):
    return getattr(playwright, browser_name)


@pytest.fixture(scope="module")
def launch_browser(browser_type_launch_args, browser_type, connect_options):
    if connect_options:
        # Удалённый браузер — этот путь не покрыт: fail loud вместо тихого расхождения
        # с поведением pytest-playwright.
        raise NotImplementedError(
            "connect_options не поддержан модульной фикстурой browser (tests/conftest.py)"
        )

    def launch(**kwargs):
        return browser_type.launch(**{**browser_type_launch_args, **kwargs})

    return launch


@pytest.fixture(scope="module")
def browser(launch_browser):
    instance = launch_browser()
    yield instance
    instance.close()


@pytest.fixture
def codex_bin_stub(tmp_path, monkeypatch):
    """Исполняемый файл-заглушка вместо настоящего Codex CLI.

    Тесты, которым нужен ПУТЬ к codex (сборка shell-команды, опознание чужого процесса
    по argv), на машине без Codex падали не по своему предмету: `codex не найден: ни
    CODEX_BIN в окружении, ни codex в PATH` и `FileNotFoundError: configured executable
    was not found`. На GitHub-раннере это 13 падений из 57 — там проприетарного бинаря
    нет и быть не может. Заглушка — настоящий исполняемый файл, поэтому проверяется
    ВЕСЬ путь разрешения (`shutil.which`, `_normalise_executable`, `Path.resolve`), а не
    обходится монкипатчем самой функции разрешения.
    """
    stub = tmp_path / "codex"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(stub))
    import app.backend_codex as backend_codex

    monkeypatch.setattr(backend_codex, "CODEX_BIN", str(stub))
    return stub


@pytest.fixture(autouse=True)
def _isolated_managed_cli_home(tmp_path, monkeypatch):
    """Session removal must never touch the running agents' CLI homes in tests."""
    monkeypatch.setattr("app.backend_codex._CODEX_HOME_ROOT", tmp_path / "codex-home")


# Браузерные тесты снимаются с БЛОКИРУЮЩЕГО набора merge-гейта, но продолжают гоняться.
# Основание — замер оркестратора 07.09: их 95 из 2410 (4% сьюта), файл `test_frontend.py`
# правился 146 раз и лишь в 24 случаях вместе с настоящим фиксом фронта, то есть в пяти
# случаях из шести чинили сам тест. При этом ловят они ровно те дефекты, на которые
# владелец жалуется лично (метка полосы, сырая карточка ревью, телеметрия в чате), —
# поэтому удалять нельзя. А держать в гейте нельзя тем более: два мержа подряд встали с
# `TEST_GATE_INCONCLUSIVE`, оба раза бюджет кончился внутри `test_frontend.py` при НУЛЕ
# красных тестов.
# Маркер ставится по ФАКТУ запроса браузерной фикстуры, а не списком файлов: список
# устаревает молча, а фикстура — то самое, что делает тест браузерным.
# Набор СУЖЕН до двух однозначных имён, и это замер, а не осторожность: `page` и
# `browser_context` дают РОВНО 0 узлов сверх них (проверено подстановкой каждого имени
# по отдельности), а имена общие — любой небраузерный тест, объявивший свою фикстуру
# `page`, молча уехал бы из блокирующего набора. `context` не входит по той же причине и
# уже ловил ложно: параметризованный `context`-строка в
# `test_codex_review_rejects_missing_project_context_before_any_api_call` уносил два
# небраузерных узла. Оба оставшихся имени в этом репозитории однозначны: `browser` —
# фикстура Playwright, `dashboard_browser` определена только в браузерных файлах.
# Вторая линия обороны — `test_browser_inventory_is_explicit`: любое случайное срабатывание
# меняет раскладку по файлам и краснеет с именем файла, то есть «молча» не бывает.
_BROWSER_FIXTURES = frozenset({"browser", "dashboard_browser"})


def pytest_collection_modifyitems(config, items):
    for item in items:
        if _BROWSER_FIXTURES & set(getattr(item, "fixturenames", ())):
            item.add_marker("browser")


_AGENT_CGROUP_VARS = (
    "ORCHESTRA_AGENT_CGROUP", "ORCHESTRA_AGENT_ROOT",
    "ORCHESTRA_AGENT_CGROUP_REQUIRED", "ORCHESTRA_AGENT_JOB_CGROUP",
)


@pytest.fixture(autouse=True)
def _restore_agent_cgroup_env():
    """Tests own their cgroup setup, never inherited live-service admission state.

    Restoring alone retains a required-but-missing group inherited by the runner.
    Clear it for each test, then restore the caller's environment, including direct
    writes by initialize_agent_cgroup that monkeypatch cannot track.
    """
    saved = {name: os.environ.pop(name, None) for name in _AGENT_CGROUP_VARS}
    yield
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture(autouse=True)
def _isolated_git_task_owner(tmp_path, monkeypatch):
    """Task API tests use real private Git; SQL-only tests need no repository setup."""
    import subprocess
    from app import db, tm, task_runtime
    from app.task_store import TaskStore
    from app.task_refs import new_task_prefix
    runtimes = {}

    def runtime():
        if task_runtime._ACTIVE is not None:
            return task_runtime._ACTIVE
        path = Path(db.DB_PATH).resolve()
        if path not in runtimes:
            root = tmp_path / f'git-tasks-{len(runtimes)}'
            subprocess.run(['git', 'init', '--initial-branch=main', str(root)], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(root), 'config', 'user.name', 'Task Test'], check=True)
            subprocess.run(['git', '-C', str(root), 'config', 'user.email', 'test@example.invalid'], check=True)
            store = TaskStore(root, origin=new_task_prefix())
            store.initialize()
            runtimes[path] = task_runtime.TaskRuntime(store, path)
        runtimes[path].store.origin = new_task_prefix()
        return runtimes[path]

    monkeypatch.setattr(tm, 'active_runtime', runtime)
    monkeypatch.setattr(task_runtime, 'active_runtime', runtime)


@pytest.fixture
def live_harness_route():
    """Substitute OpenRouter's live catalog for one route and register it.

    Harness admission decides on the provider's record, so a test that needs a usable
    (or deliberately stale) harness model seeds that record instead of a ModelSpec.
    """
    import json as _json

    seeded: list[str] = []

    def seed(model_id, *, tools=True, available=True, context_length=128000,
             parameters=None):
        from app.db import init_db, kv_set
        from app.model_catalog import (
            CATALOG_KV_KEY, apply_model_catalog, cached_catalog,
        )

        init_db()

        params = sorted(parameters) if parameters is not None else (
            ["tool_choice", "tools"] if tools else ["temperature"]
        )
        supports_tools = "tools" in params
        entry = {
            "id": model_id,
            "name": model_id,
            "context_length": context_length,
            "price_prompt": 0.0,
            "price_completion": 0.0,
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "supports_tools": supports_tools,
            "supported_parameters": params,
            "is_free": model_id.endswith(":free"),
            "harness_eligible": supports_tools and model_id.endswith(":free"),
            "available": available,
        }
        models = [row for row in cached_catalog() if row.get("id") != model_id]
        kv_set(CATALOG_KV_KEY, _json.dumps({
            "fetched_at": 1726500000.0, "models": models + [entry],
        }))
        apply_model_catalog()
        seeded.append(model_id)
        return entry

    yield seed

    from app.models import unregister_model

    for model_id in seeded:
        unregister_model(model_id)


@pytest.fixture(autouse=True)
def _reset_owner_activity_restart_gate():
    """Keep owner-activity quiet restart gate state isolated across tests."""
    from app import owner_activity
    from app.routes import system as system_routes

    owner_activity.reset_owner_activity_state()
    system_routes._cancel_deferred_owner_restart()
    yield
    system_routes._cancel_deferred_owner_restart()
    owner_activity.reset_owner_activity_state()


@pytest.fixture(scope="session", autouse=True)
def _bind_real_manager_into_route_modules():
    """Route modules do `from app.deps import manager`, binding the name at first import.

    A test that patches `app.deps.manager` with a fake and is the first to import a route
    module (directly or through `app.main`) leaves that fake bound there for the rest of the
    worker's life — `test_logs_sync` then failed in CI shard 5 only when it ran after
    `test_quota_wait_queue` on the same xdist worker. Import them once, un-patched.
    """
    import app.routes.sessions  # noqa: F401
    import app.main  # noqa: F401
