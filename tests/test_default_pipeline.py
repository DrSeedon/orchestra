"""Тесты дефолтного пайплайна ``.orchestra/pipelines/default/``.

Проверяют реальный локальный манифест на базе mccalpink/orchestra v2.18:
4 роли (orchestrator/sub-orchestrator/worker/full-cycle), локальные модели,
fail-open валидацию, сборку промпта без слоя ``_pipeline.md`` и инлайн ``modules``
после слоёв роли.

В отличие от test_pipeline.py (tmp-фикстуры), здесь тесты идут по РЕАЛЬНОМУ
``.orchestra/pipelines/default/`` на диске. Уровень loader'а: БД/manager НЕ задействованы.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

import app.pipeline as P

PIPELINE = "default"


@pytest.fixture(autouse=True)
def _clear_cache():
    """lru_cache load_pipeline чистится до/после, чтобы реальный default читался
    с диска (а не из кэша, который мог оставить tmp-фикстуры других тестов)."""
    P.load_pipeline.cache_clear()
    yield
    P.load_pipeline.cache_clear()


# ── Манифест: загрузка и состав ролей ──────────────────────────────────────

class TestDefaultManifestLoads:
    def test_load_pipeline_default_is_valid(self):
        """Манифест проходит pydantic-валидацию loader'а без ошибок."""
        cfg = P.load_pipeline(PIPELINE)
        assert cfg.name == "default"
        assert cfg.validation == "fail-open"  # дух апстрима — мягкая валидация

    def test_role_set_is_exactly_this(self):
        """4 active roles in default pipeline after V-1439 retired dead roles
        (`reducer`, `implementer`, `reviewer`) and V-1468 retired `specialist`.

        Набор ТОЧНЫЙ, а не «не меньше»: тест затем и существует, чтобы роль нельзя
        было добавить незаметно. Обновляется РУКАМИ вместе с каждой сменой состава;
        ослаблять до `>=` нельзя.
        """
        cfg = P.load_pipeline(PIPELINE)
        assert set(cfg.roles) == {
            "orchestrator", "sub-orchestrator", "worker", "full-cycle"}

    def test_kinds_match_upstream(self):
        """orchestrator и sub-orchestrator — kind:orchestrator; worker/full-cycle — kind:worker."""
        cfg = P.load_pipeline(PIPELINE)
        assert cfg.roles["orchestrator"].kind == "orchestrator"
        assert cfg.roles["sub-orchestrator"].kind == "orchestrator"
        assert cfg.roles["worker"].kind == "worker"
        assert cfg.roles["full-cycle"].kind == "worker"

    def test_defaults_reproduce_upstream(self):
        """Worker defaults follow Sol-only policy; other upstream defaults stay intact:
        base_branch_strategy main, docs_scaffold off, слои БЕЗ _pipeline.md."""
        cfg = P.load_pipeline(PIPELINE)
        d = cfg.defaults
        assert d.model == "hubsol"
        assert d.skills
        assert d.mcp_servers == []  # апстрим не прокидывает user-MCP
        assert d.base_branch_strategy == "main"  # все worktree от main
        assert d.docs_scaffold is False  # апстрим не скаффолдит doc-папки
        assert d.inherit_claude_md is True  # CLAUDE.md проекта копируется в worktree

    def test_prompt_layers_have_no_pipeline_layer(self):
        """У апстрима НЕТ _pipeline.md — только base + роль."""
        cfg = P.load_pipeline(PIPELINE)
        assert cfg.defaults.prompt_layers.orchestrator == ["base.md", "roles/{role}.md"]
        assert cfg.defaults.prompt_layers.worker == ["base.md", "roles/{role}.md"]
        assert "_pipeline.md" not in cfg.defaults.prompt_layers.orchestrator
        assert "_pipeline.md" not in cfg.defaults.prompt_layers.worker

    def test_worktree_copies_match_upstream_project_files(self):
        """worktree.copies = его PROJECT_FILES (workspace.py:14), симлинков нет."""
        cfg = P.load_pipeline(PIPELINE)
        assert cfg.defaults.worktree.copies == [
            "CLAUDE.md", ".mcp.json", ".env", ".worktreeinclude"]
        assert cfg.defaults.worktree.symlinks == []

    def test_listed_as_valid(self):
        """list_pipelines() видит default и помечает valid=True."""
        entries = {p["name"]: p for p in P.list_pipelines()}
        assert PIPELINE in entries
        assert entries[PIPELINE]["valid"] is True


# ── resolve_role: локальные модели и kind ──────────────────────────────────

def _manifest_model(role: str) -> str:
    """Модель роли прямо из pipeline.yaml: тест проверяет, что resolve отдаёт значение манифеста,
    а не конкретный литерал, который устаревает с каждой сменой модели."""
    raw = yaml.safe_load((Path(__file__).parents[1] / ".orchestra/pipelines/default/pipeline.yaml").read_text())
    return raw["roles"][role]["model"]


class TestDefaultRolesResolve:
    def test_worker_model_resolves_to_opus5(self):
        rr = P.get_role(PIPELINE, "worker")
        assert rr is not None
        assert rr.model == _manifest_model("worker")

    def test_orchestrator_is_orchestrator(self):
        rr = P.get_role(PIPELINE, "orchestrator")
        assert rr is not None
        assert rr.is_orchestrator is True
        assert rr.model == _manifest_model("orchestrator")

    def test_worker_and_full_cycle_are_not_orchestrators(self):
        """worker И full-cycle — воркеры (оркестратор спавнит их как исполнителей)."""
        assert P.get_role(PIPELINE, "worker").is_orchestrator is False
        assert P.get_role(PIPELINE, "full-cycle").is_orchestrator is False
        assert P.get_role(PIPELINE, "worker").can_spawn == []
        assert "sub-orchestrator" not in P.get_role(PIPELINE, "full-cycle").can_spawn

    def test_full_cycle_model_opus5(self):
        rr = P.get_role(PIPELINE, "full-cycle")
        assert rr is not None
        assert rr.model == _manifest_model("full-cycle")

    def test_sub_orchestrator_is_orchestrator_opus5(self):
        """sub-orchestrator — kind:orchestrator, Opus 5, can_spawn=['*']."""
        rr = P.get_role(PIPELINE, "sub-orchestrator")
        assert rr is not None
        assert rr.is_orchestrator is True
        assert rr.model == _manifest_model("sub-orchestrator")
        assert "sub-orchestrator" not in rr.can_spawn
        assert rr.allow_unrouted_workers is True

    def test_every_role_has_an_effort_policy(self):
        """У каждой роли есть карта модель→ступень с default. Содержимое и равенство карт
        между ролями НЕ фиксируем: с 29.09 оркестраторы и воркеры намеренно на разных
        ступенях Opus (решение владельца, V-670), а значения меняются по замерам.
        Ловится потеря карты или default."""
        cfg = P.load_pipeline(PIPELINE)
        for name, spec in cfg.roles.items():
            assert isinstance(spec.effort, dict) and spec.effort, name
            assert "default" in spec.effort, f"{name}: без default новая модель останется без ступени"

    def test_modules_resolve_from_manifest(self):
        import yaml

        manifest = yaml.safe_load((P.PIPELINES_DIR / PIPELINE / "pipeline.yaml").read_text())
        for role, spec in manifest["roles"].items():
            assert P.get_role(PIPELINE, role).modules == spec.get("modules", [])

    def test_shared_conduct_modules_reach_every_role(self):
        """#490: блоки из base.md стали модулями — роль без них теряет действующие правила."""
        shared = {"safety", "knowledge"}
        for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
            assert shared <= set(P.get_role(PIPELINE, role).modules), role

    @pytest.mark.parametrize("module_name,readers", [
        ("safety", {"orchestrator", "sub-orchestrator", "worker", "full-cycle"}),
        ("code-quality", {"orchestrator", "sub-orchestrator", "worker", "full-cycle"}),
    ])
    def test_shared_project_rules_are_delivered_once_to_their_readers(self, module_name, readers):
        """Missing routing leaves a role without filesystem or maintenance rules."""
        module = P.prompt_path(PIPELINE, f"modules/{module_name}.md").read_text().strip()
        assert module
        for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
            out = P.build_system_prompt(PIPELINE, role)
            assert out.count(module) == int(role in readers), (module_name, role)

    def test_git_workflow_module_reaches_agents_that_edit_repositories(self):
        module = P.prompt_path(PIPELINE, "modules/code-quality.md").read_text().strip()
        assert "### Worktree & Git mechanics" in module
        for role in ("worker", "full-cycle", "orchestrator", "sub-orchestrator"):
            assert P.build_system_prompt(PIPELINE, role).count(module) == 1, role

    def test_code_quality_has_one_owner_and_reaches_implementation_roles(self):
        """#prompt-cleanup: блок жил ДВУМЯ дословными копиями в roles/worker.md и
        roles/full-cycle.md. Копия расходится молча, поэтому владелец теперь модуль.

        Проверяются обе стороны: текст доезжает до рабочих ролей ровно один раз И его
        больше нет в файлах ролей. Без второй половины тест зелёный и на возвращённой копии.
        """
        module = P.prompt_path(PIPELINE, "modules/code-quality.md").read_text().strip()
        for role in ("worker", "full-cycle", "orchestrator", "sub-orchestrator"):
            out = P.build_system_prompt(PIPELINE, role)
            assert out.count(module) == 1, f"{role}: code-quality должен прийти ровно из модуля"
            src = P.prompt_path(PIPELINE, f"roles/{role}.md").read_text()
            assert "<code-quality>" not in src, (
                f"roles/{role}.md: копия блока вернулась в файл роли"
            )

    def test_model_routing_reaches_only_spawn_capable_roles(self):
        """The canonical module reaches spawning roles once and not terminal workers."""
        module = P.prompt_path(PIPELINE, "modules/model-routing.md").read_text().strip()
        for role in ("orchestrator", "sub-orchestrator", "full-cycle"):
            spec = P.get_role(PIPELINE, role)
            assert spec.can_spawn
            assert "model-routing" in spec.modules
            assert P.build_system_prompt(PIPELINE, role).count(module) == 1
        worker = P.get_role(PIPELINE, "worker")
        assert worker.can_spawn == []
        assert "model-routing" not in worker.modules
        assert module not in P.build_system_prompt(PIPELINE, "worker")

    def test_tg_emoji_for_v216_roles(self):
        assert P.get_role(PIPELINE, "sub-orchestrator").tg.emoji == "🎯"

    def test_orchestrator_skills_from_manifest(self):
        rr = P.get_role(PIPELINE, "orchestrator")
        manifest = yaml.safe_load((P.PIPELINES_DIR / PIPELINE / "pipeline.yaml").read_text())
        expected = set(manifest["defaults"]["skills"]) | set(
            manifest["roles"]["orchestrator"]["skills"]
        )
        assert set(rr.skills) == expected

    def test_orchestrator_can_spawn_wildcard_and_unrouted(self):
        """Апстрим не ограничивает оркестратора: can_spawn=['*'], дефолтный
        role='worker'/пустая роль допустима."""
        rr = P.get_role(PIPELINE, "orchestrator")
        assert "worker" in rr.can_spawn
        assert rr.allow_unrouted_workers is True

    def test_orchestrator_layers_substituted_no_pipeline(self):
        """Резолвнутые слои оркестратора: base + roles/orchestrator.md, БЕЗ _pipeline.md."""
        rr = P.get_role(PIPELINE, "orchestrator")
        assert rr.prompt_layers == ["base.md", "roles/orchestrator.md"]

    def test_worker_layers_substituted(self):
        rr = P.get_role(PIPELINE, "worker")
        assert rr.prompt_layers == ["base.md", "roles/worker.md"]


# ── build_system_prompt: композиция base + роль (без _pipeline.md) ──────────

class TestDefaultBuildSystemPrompt:
    def test_orchestrator_prompt_is_base_plus_role(self):
        """Сборка orchestrator = base.md + тело orchestrator.md (2 слоя), непустая."""
        out = P.build_system_prompt(PIPELINE, "orchestrator")
        assert out
        # base.md идёт первым слоем — начинается с его <platform>
        assert out.startswith("<platform>")
        # тело роли подклеено вторым слоем
        assert "## Role: Orchestrator" in out

    def test_orchestrator_prompt_has_no_pipeline_layer_content(self):
        """В default НЕТ _pipeline.md — слой не существует и не подмешивается."""
        # файла нет физически
        assert not P.prompt_path(PIPELINE, "_pipeline.md").is_file()
        out = P.build_system_prompt(PIPELINE, "orchestrator")
        # маркеров нашего сквозного слоя быть не должно (его в default нет вовсе)
        assert "_pipeline" not in out




    def test_orchestrator_prompt_contains_role_body_markers(self):
        """Характеризация: ключевые XML-секции тела orchestrator.md на месте."""
        out = P.build_system_prompt(PIPELINE, "orchestrator")
        # v2.16 upstream убрал секцию <parallel-tasks> из тела orchestrator —
        # её содержимое переехало в "Merge & kill safety"/правила.
        for marker in ("<decision-tree>", "<tools>", "<worker-management>",
                       "<task-workflow>"):
            assert marker in out, f"missing orchestrator marker {marker}"

    def test_worker_prompt_is_base_plus_role(self):
        """Сборка worker = base.md + тело worker.md; identity-плейсхолдеры сохранены."""
        out = P.build_system_prompt(PIPELINE, "worker")
        assert out.startswith("<platform>")
        assert "## Role: Worker" in out
        assert "<identity>" in out
        # manager подставит плейсхолдеры при спавне — на уровне loader они сырые
        assert "{worker_name}" in out
        assert "{orchestrator_name}" in out


    def test_orchestrator_prompt_excludes_other_roles_bodies(self):
        """ИЗОЛЯЦИЯ слоёв: в промпте orchestrator НЕ должно быть тел worker/full-cycle
        (каталог ролей добавляет manager динамически, не build_system_prompt)."""
        out = P.build_system_prompt(PIPELINE, "orchestrator")
        assert "## Role: Worker" not in out
        assert "## Role: Full-Cycle Worker" not in out


class TestTelegramFormattingOwnership:
    """#221: Telegram presentation rules belong only to the user-facing role."""

    OPEN = "<telegram-formatting>"
    CLOSE = "</telegram-formatting>"
    USER_ROLE = "orchestrator"
    OTHER_ROLES = ("sub-orchestrator", "worker", "full-cycle")

    def _source_block(self) -> tuple[str, list[str]]:
        source = P.prompt_path(PIPELINE, "roles/orchestrator.md").read_text(encoding="utf-8")
        start = source.find(self.OPEN)
        end = source.find(self.CLOSE, start)
        assert start != -1 and end != -1, "Telegram formatting section is missing from its owner"
        block = source[start:end + len(self.CLOSE)]
        clauses = [line.strip() for line in block.splitlines() if line.strip()]
        assert len(clauses) >= 10, "Telegram formatting section is unexpectedly short"
        return block, clauses

    def test_every_source_clause_reaches_the_assembled_user_prompt(self):
        """The source file, not hand-written test phrases, supplies the delivery anchors."""
        _block, clauses = self._source_block()
        assembled = P.build_system_prompt(PIPELINE, self.USER_ROLE)
        for clause in clauses:
            assert clause in assembled, f"Telegram formatting clause did not assemble: {clause!r}"

    def test_telegram_formatting_does_not_leak_to_non_user_roles(self):
        block, _clauses = self._source_block()
        assert self.OPEN in P.build_system_prompt(PIPELINE, self.USER_ROLE)
        for role in self.OTHER_ROLES:
            assembled = P.build_system_prompt(PIPELINE, role)
            assert self.OPEN not in assembled, f"Telegram rules leaked into {role}"
            assert block not in assembled, f"Telegram rules leaked into {role}"


class TestUserAnswerFormatOwnership:
    """#346: формат ответа ЮЗЕРУ доезжает до роли, которая говорит с ним, и только до неё."""

    OPEN = "<user-answer-format>"
    CLOSE = "</user-answer-format>"
    USER_ROLE = "orchestrator"
    OTHER_ROLES = ("sub-orchestrator", "worker", "full-cycle")
    # Разметочный шум (заборы, разделители таблиц) якорем быть не может: он есть в любом промпте.
    NOISE = ("```", "|---|--:|--:|")

    def _source_block(self) -> tuple[str, list[str]]:
        source = P.prompt_path(PIPELINE, "roles/orchestrator.md").read_text(encoding="utf-8")
        start = source.find(self.OPEN)
        end = source.find(self.CLOSE, start)
        assert start != -1 and end != -1, "User answer format section is missing from its owner"
        block = source[start:end + len(self.CLOSE)]
        clauses = [
            line.strip() for line in block.splitlines()
            if line.strip() and line.strip() not in self.NOISE
        ]
        assert len(clauses) >= 20, "User answer format section is unexpectedly short"
        return block, clauses

    def test_every_source_clause_reaches_the_assembled_user_prompt(self):
        """Якоря даёт файл-источник, а не выписанные руками фразы."""
        _block, clauses = self._source_block()
        assembled = P.build_system_prompt(PIPELINE, self.USER_ROLE)
        for clause in clauses:
            assert clause in assembled, f"User answer format clause did not assemble: {clause!r}"

    def test_user_answer_format_does_not_leak_to_non_user_roles(self):
        block, _clauses = self._source_block()
        assert self.OPEN in P.build_system_prompt(PIPELINE, self.USER_ROLE)
        for role in self.OTHER_ROLES:
            assembled = P.build_system_prompt(PIPELINE, role)
            assert self.OPEN not in assembled, f"User answer format leaked into {role}"
            assert block not in assembled, f"User answer format leaked into {role}"



# ── modules: инлайн переиспользуемых блоков после слоёв роли ────────────────

class TestDefaultModulesInline:
    GIT_MARKER = "Each worker runs in an isolated"
    ORCH_MARKER = "## Role: Orchestrator"
    REPORT_MARKER = "## Report format"

    def test_worker_prompt_inlines_modules(self):
        out = P.build_system_prompt(PIPELINE, "worker")
        assert self.GIT_MARKER in out
        assert self.REPORT_MARKER in out

    def test_full_cycle_prompt_inlines_modules(self):
        out = P.build_system_prompt(PIPELINE, "full-cycle")
        assert self.GIT_MARKER in out
        assert self.REPORT_MARKER in out

    def test_orchestrator_inlines_git_and_orchestration(self):
        out = P.build_system_prompt(PIPELINE, "orchestrator")
        assert self.GIT_MARKER in out
        assert "orchestration" in out.lower() or "<decision-tree>" in out
        assert self.REPORT_MARKER not in out


    def test_modules_appended_after_role_layers(self):
        """Модули идут ПОСЛЕ тела роли: маркер роли встречается раньше git-блока."""
        out = P.build_system_prompt(PIPELINE, "worker")
        assert out.index("## Role: Worker") < out.index(self.GIT_MARKER)

    def test_unsafe_module_name_rejected(self):
        """Безопасность изоляции: modules с '..' → ValidationError на загрузке."""
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            P.RoleSpec(kind="worker", label="X", modules=["../escape"])
        with pytest.raises(ValidationError):
            P.RoleSpec(kind="worker", label="X", modules=["/abs/path"])


# ── Характеризация 1:1 с апстримом: содержимое слоёв = его файлы ───────────

class TestUpstreamCharacterization:
    def test_base_layer_file_starts_at_platform(self):
        """base.md starts with <platform> and closes with </rules>, using calm
        imperative prose without ALL-CAPS boosters (V-1439)."""
        base = P.prompt_path(PIPELINE, "base.md").read_text()
        assert base.startswith("<platform>")
        assert "<rules>" in base
        assert "</rules>" in base
        rules_block = base[base.index("<rules>"):base.index("</rules>")]
        assert rules_block.count("\n- ") >= 5
        assert "- NEVER " not in rules_block

    def test_role_files_have_frontmatter_stripped(self):
        """У ролей frontmatter срезан — тело начинается с <role>, без YAML '---'/'name:'."""
        for role in ("orchestrator", "sub-orchestrator", "worker",
                     "full-cycle"):
            body = P.prompt_path(PIPELINE, f"roles/{role}.md").read_text()
            assert body.startswith("<role>"), f"{role}.md must start with <role>"
            # метаданные переехали в yaml — в теле их быть не должно как frontmatter
            assert not body.lstrip().startswith("---")
            assert "\nname:" not in body[:200]

    def test_every_resolved_skill_has_native_frontmatter(self):
        """Pipeline skill references resolve to the native files copied to CLI worktrees."""
        skills = set(P.load_pipeline(PIPELINE).defaults.skills)
        for spec in P.load_pipeline(PIPELINE).roles.values():
            if isinstance(spec.skills, list):
                skills.update(spec.skills)
        for skill in skills:
            text = P.prompt_path(PIPELINE, f"skills/{skill}.md").read_text()
            assert text.lstrip().startswith("---"), f"{skill}.md must keep frontmatter"
            assert f"name: {skill}" in text

    def test_vps_deploy_skill_routes_only_to_orchestrators(self):
        expected = {"orchestrator", "sub-orchestrator"}
        for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
            assert ("vps-deploy" in P.get_role(PIPELINE, role).skills) == (role in expected)

    def test_build_prompt_matches_concatenation_of_layers(self):
        """build_system_prompt(orchestrator) = base.md + role + modules."""
        base = P.prompt_path(PIPELINE, "base.md").read_text()
        role = P.prompt_path(PIPELINE, "roles/orchestrator.md").read_text()
        modules = [
            P.prompt_path(PIPELINE, f"modules/{name}.md").read_text().strip()
            for name in P.get_role(PIPELINE, "orchestrator").modules
        ]
        expected = "\n\n".join([base, role, *modules])
        assert P.build_system_prompt(PIPELINE, "orchestrator") == expected


# ── validate_spawn: fail-open + can_spawn=['*'] + allow_unrouted_workers ────

class TestDefaultValidateSpawn:
    def test_orchestrator_spawns_worker_ok(self):
        """orchestrator can_spawn=['*'] → спавн worker разрешён."""
        assert P.validate_spawn(PIPELINE, "orchestrator", "worker") is None

    def test_orchestrator_spawns_full_cycle_ok(self):
        assert P.validate_spawn(PIPELINE, "orchestrator", "full-cycle") is None

    def test_orchestrator_spawns_v216_roles_ok(self):
        for child in ("worker", "full-cycle"):
            assert P.validate_spawn(PIPELINE, "orchestrator", child) is None

    @pytest.mark.parametrize("retired", ("reducer", "implementer", "reviewer", "specialist"))
    def test_retired_dead_roles_are_rejected(self, retired):
        """V-1439 / V-1468: retired roles are absent from default pipeline and rejected on spawn."""
        assert retired not in P.load_pipeline(PIPELINE).roles
        assert not P.prompt_path(PIPELINE, f"roles/{retired}.md").exists()
        with pytest.raises(ValueError, match="unknown role"):
            P.validate_spawn(PIPELINE, "orchestrator", retired)

    def test_orchestrator_can_delegate_to_sub_orchestrator(self):
        assert P.validate_spawn(PIPELINE, "orchestrator", "sub-orchestrator") is None

    def test_sub_orchestrator_spawns_worker_ok(self):
        """sub-orchestrator тоже can_spawn=['*'] — делегирует вниз."""
        assert P.validate_spawn(PIPELINE, "sub-orchestrator", "worker") is None

    def test_orchestrator_unrouted_worker_ok(self):
        """allow_unrouted_workers=true → пустая роль (генерик-воркер) допустима."""
        assert P.validate_spawn(PIPELINE, "orchestrator", "") is None

    def test_root_spawn_allowed(self):
        """Корневой спавн (нет родителя) — от юзера/UI, всегда ок."""
        assert P.validate_spawn(PIPELINE, "", "orchestrator") is None
        assert P.validate_spawn(PIPELINE, None, "orchestrator") is None

    def test_fail_open_unknown_child_raises(self):
        """#36: '*' — любая известная роль, не любая строка."""
        with pytest.raises(ValueError, match="unknown role"):
            P.validate_spawn(PIPELINE, "orchestrator", "nonexistent-role")

    def test_fail_open_unknown_parent_raises(self):
        """#36: неизвестный parent не обходит whitelist."""
        with pytest.raises(ValueError, match="unknown parent"):
            P.validate_spawn(PIPELINE, "phantom", "worker")


class TestSubOrchestratorGetsKnowledgeModule:
    """#137: sub-orchestrators work in worktrees and search the same project memory.

    Проверяется ДОСТАВКА модуля целиком, а не его формулировки: текст правил переписывается
    владельцем, и тест на цитату краснел бы от каждой такой правки (решение 06.09.2026).
    """

    def test_module_text_reaches_the_assembled_prompt(self):
        from app.manager import ROLE_SYSTEM_PROMPT
        from app import pipeline as P

        module = P.prompt_path(PIPELINE, "modules/knowledge.md").read_text().strip()
        prompt = ROLE_SYSTEM_PROMPT(PIPELINE, "sub-orchestrator", "/tmp")
        assert prompt.count(module) == 1, (
            "listing the module in pipeline.yaml is not enough — its whole text must assemble in "
            "exactly once"
        )


class TestPremortemReachesWorkingRolesOnly:
    """#198 T1: шаг премортема доставляется РАБОЧИМ ролям и не течёт к оркестраторам.

    Инвариант структурный (кто получает шаг), а не текстовый (как он сформулирован):
    переписывать формулировку шага можно свободно, тест это переживёт.
    """

    # Якорь намеренно короткий и устойчивый — заголовок шага, не предложение.
    # Меняешь заголовок в roles/full-cycle.md и roles/worker.md — меняй и здесь.
    ANCHOR = "Pre-mortem"

    WORKING_ROLES = ("worker", "full-cycle")
    ORCHESTRATOR_ROLES = ("orchestrator", "sub-orchestrator")

    def test_step_is_owned_by_the_working_role_files(self):
        """Якорь общий, поэтому одной проверки собранного промпта мало: она прошла бы
        и в случае, когда шаг из роли исчез, а слово приехало из base.md или модуля.
        Поэтому источник проверяется отдельно от доставки."""
        for role in self.WORKING_ROLES:
            src = P.prompt_path(PIPELINE, f"roles/{role}.md").read_text(encoding="utf-8")
            assert self.ANCHOR in src, (
                f"roles/{role}.md: шаг должен жить в файле САМОЙ роли, а не приезжать "
                "из общего слоя — иначе роль потеряет его при перекомпоновке слоёв"
            )

    def test_working_roles_receive_the_step(self):
        for role in self.WORKING_ROLES:
            out = P.build_system_prompt(PIPELINE, role)
            assert self.ANCHOR in out, (
                f"{role}: премортем должен доехать до СОБРАННОГО промпта; "
                "наличия строки в roles/*.md недостаточно"
            )

    def test_orchestrator_roles_do_not_receive_the_step(self):
        """Односторонняя проверка «есть» пропустила бы утечку в промпты
        оркестраторов, а она опаснее пропажи: премортем — шаг исполнителя.

        Побочный эффект: пока якорь общий, это ещё и запрет слова в промптах
        оркестраторов. Если оркестратору однажды понадобится говорить о премортеме
        законно — не ослаблять проверку, а сделать якорь уникальным (свой тег/ID)
        в обоих рабочих файлах и здесь."""
        for role in self.ORCHESTRATOR_ROLES:
            out = P.build_system_prompt(PIPELINE, role)
            assert self.ANCHOR not in out, (
                f"{role}: шаг исполнителя протёк в промпт оркестратора"
            )


class TestWorkerAutonomy:
    """Delivery checks, not a claim that keyword presence measures model quality."""


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator"])
@pytest.mark.parametrize("module_name", [
    "orchestration", "worker-lifecycle", "safety",
])
def test_research_closure_modules_reach_orchestrator_prompts(role, module_name, tmp_path):
    """V-1256: required delivery policies survive manifest and runtime assembly.

    Compare entire canonical modules, not policy wording or section order. Removing a
    required module from either role must fail even if the loader still accepts the manifest.
    The owner-facing answer template stays owned by the top-level role; sub-orchestrators
    receive the shared closure and handoff policy without a second template.
    """
    from app.manager import ROLE_SYSTEM_PROMPT

    assert module_name in P.get_role(PIPELINE, role).modules
    module = P.prompt_path(PIPELINE, f"modules/{module_name}.md").read_text().strip()
    assert module
    assert P.build_system_prompt(PIPELINE, role).count(module) == 1
    assert ROLE_SYSTEM_PROMPT(PIPELINE, role, str(tmp_path)).count(module) == 1





def test_retired_turn_suppression_is_absent():
    repo = Path(__file__).resolve().parents[1]
    app = repo / "app"
    assert not (app / "turn_markers.py").exists()

    for relative in (
        "tg_bridge.py", "tg_project_channels.py", "session_turns.py",
        "fan_barrier.py", "routes/sessions.py", "static/js/chat.js",
    ):
        source = (app / relative).read_text(encoding="utf-8").lower()
        for retired in ("silent_turn", "silentturnmarker", "turn_markers"):
            assert retired not in source, (relative, retired)

    prompts = repo / ".orchestra" / "pipelines" / "default" / "prompts"
    for prompt in prompts.rglob("*.md"):
        assert "[[ORCHESTRA:SILENT_TURN]]" not in prompt.read_text(encoding="utf-8"), prompt


def test_telegram_infographics_is_a_default_skill():
    assert "tg-metrics-charts" in P.load_pipeline(PIPELINE).defaults.skills
    for role in ("orchestrator", "worker"):
        assert "tg-metrics-charts" in P.get_role(PIPELINE, role).skills


def test_pragmatic_audit_is_an_on_demand_default_skill(tmp_path):
    import re
    from app import mcp_skills, prompting

    raw = P.prompt_path(PIPELINE, "skills/pragmatic-audit.md").read_text(encoding="utf-8")
    fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", raw, re.S)
    assert fm_match, "pragmatic-audit.md must have YAML frontmatter"
    fm_lines = fm_match.group(1).splitlines()
    body = fm_match.group(2).strip()
    body_anchor = next(line.strip() for line in body.splitlines() if line.strip())

    # Raw YAML description must be a single line (no >- / | folded/literal block).
    desc_idx = next(i for i, line in enumerate(fm_lines) if line.startswith("description:"))
    desc_val = fm_lines[desc_idx].split(":", 1)[1].strip()
    assert desc_val and desc_val not in (">-", ">", "|", "|-")
    if desc_idx + 1 < len(fm_lines):
        assert not fm_lines[desc_idx + 1].startswith((" ", "\t")), "multiline YAML description"

    assert "pragmatic-audit" in P.load_pipeline(PIPELINE).defaults.skills
    for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
        assert "pragmatic-audit" in P.get_role(PIPELINE, role).skills
        # On-demand only: skill body is never injected into assembled system prompts.
        assembled = P.build_system_prompt(PIPELINE, role)
        assert body not in assembled
        assert body_anchor not in assembled

    index = prompting.build_codex_skills_index(
        PIPELINE, P.get_role(PIPELINE, "worker").skills, str(tmp_path),
    )
    assert "- `pragmatic-audit` — " in index
    assert body not in index
    assert body_anchor not in index

    skill = mcp_skills.get(str(tmp_path), "pragmatic-audit")
    assert skill.name == "pragmatic-audit"
    assert len(skill.description) <= 250
    assert "\n" not in skill.description
    assert re.search(r"(?m)^##\s+Gotchas\b", skill.text)

    for query in (
        "проведи аудит",
        "прагматичный аудит",
        "что чинить / что не трогать",
        "code/security audit",
    ):
        hits = {item["name"] for item in mcp_skills.search(str(tmp_path), query)}
        assert "pragmatic-audit" in hits, f"expected pragmatic-audit match for {query!r}"
    pr_hits = {item["name"] for item in mcp_skills.search(str(tmp_path), "проверь PR")}
    assert "pragmatic-audit" not in pr_hits


def test_unhobbling_pr3_clean_prompts_no_ghosts_or_duplicates():
    """V-1439: verify retired ghosts, SkillCache deduplication, calm boosters, and CTO small-edit rule."""
    import re

    pipeline_root = P.PIPELINES_DIR / PIPELINE
    manifest_text = (pipeline_root / "pipeline.yaml").read_text(encoding="utf-8")
    assert "Argon" not in manifest_text
    assert "specialist" not in manifest_text

    # No stale wf_run / dynamic_workflow / codex_review / Argon across default prompts/skills
    for md in (pipeline_root / "prompts").rglob("*.md"):
        text = md.read_text(encoding="utf-8")
        for ghost in ("wf_run", "dynamic_workflow", "codex_review", "Argon"):
            assert ghost not in text, f"{md}: stale ghost {ghost!r} remained"

    # No ALL-CAPS boosters in core prompts (base, modules, roles, hub)
    booster_re = re.compile(r"\b(NEVER|STRICTLY|ALWAYS|MUST|CRITICAL|IMPORTANT)\b")
    core_files = [
        pipeline_root / "prompts/base.md",
        pipeline_root / "prompts/hub/worker.md",
        *(pipeline_root / "prompts/modules").glob("*.md"),
        *(pipeline_root / "prompts/roles").glob("*.md"),
    ]
    for path in core_files:
        assert not booster_re.search(path.read_text(encoding="utf-8")), (
            f"{path}: ALL-CAPS booster remained"
        )

    # SkillCache default advertising removed (PR 3 sunset)
    for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
        assembled = P.build_system_prompt(PIPELINE, role)
        assert "<skillcache>" not in assembled, role
        assert "<skillcache-governance>" not in assembled, role

    # No banned local sol worker recommendation in orchestrator / model-routing
    orch = P.prompt_path(PIPELINE, "roles/orchestrator.md").read_text(encoding="utf-8")
    assert "`hubsol` / `sol`" not in orch
    routing = P.prompt_path(PIPELINE, "modules/model-routing.md").read_text(encoding="utf-8")
    assert "`gpt-6-luna`/`gpt-6.2-sol`" not in routing

    # CTO / sub-orchestrator explicitly permitted 1-2 file surgical prompt/config/doc edits
    sub_orch = P.prompt_path(PIPELINE, "roles/sub-orchestrator.md").read_text(encoding="utf-8")
    assert "1–2 file" in sub_orch or "1-2 file" in sub_orch

    # Global orchestrator prompt must stay project-agnostic (no Orchestra-only orchestra-cto hardcode)
    assert "orchestra-cto" not in orch
    assert "orchestra-cto" not in P.build_system_prompt(PIPELINE, "orchestrator")

    # Default orchestrator/sub-orchestrator models must not point to manual-only retired worker models
    from app.models import MANUAL_ONLY_MODEL_IDS
    for orch_role in ("orchestrator", "sub-orchestrator"):
        assert P.get_role(PIPELINE, orch_role).model not in MANUAL_ONLY_MODEL_IDS


@pytest.mark.asyncio
async def test_retired_specialist_role_compat_fallback_and_spawn_rejection(tmp_path):
    """V-1468: specialist is retired from active default pipeline & spawning, while persisted
    role='specialist' sessions continue resolving prompts, effort, hub preamble and non-spawning
    tool scoping cleanly as worker."""
    from app import backend_hub, db
    from app.manager import ROLE_SYSTEM_PROMPT, SessionManager
    from app.session import AgentSession
    from app.tool_scoping import _ORCHESTRATOR_ONLY_TOOLS, role_tool_names

    cfg = P.load_pipeline(PIPELINE)
    assert "specialist" not in cfg.roles
    assert not P.prompt_path(PIPELINE, "roles/specialist.md").exists()

    # Spawning NEW role='specialist' is rejected for all spawning roles.
    for parent in ("orchestrator", "sub-orchestrator", "full-cycle"):
        assert "specialist" not in cfg.roles[parent].can_spawn
        with pytest.raises(ValueError, match="unknown role"):
            P.validate_spawn(PIPELINE, parent, "specialist")

    # Persisted/existing role='specialist' resolves cleanly as non-spawning worker.
    resolved = P.resolve_role(cfg, "specialist")
    assert resolved == P.resolve_role(cfg, "worker")
    assert P.get_role(PIPELINE, "specialist") == P.get_role(PIPELINE, "worker")
    assert resolved.kind == "worker"
    assert resolved.is_orchestrator is False
    assert resolved.can_spawn == []
    assert P.resolve_effort(resolved.effort, "hub-gemini-4-neon", "hub") == "high"
    assert P.build_system_prompt(PIPELINE, "specialist") == P.build_system_prompt(PIPELINE, "worker")
    assert ROLE_SYSTEM_PROMPT(PIPELINE, "specialist", str(tmp_path)) == ROLE_SYSTEM_PROMPT(
        PIPELINE, "worker", str(tmp_path)
    )

    # Tool scoping keeps specialist non-spawning (no orchestrator-only tools).
    base_tools = {"read", "send_message", "update_progress", "task_get"}
    scoped = role_tool_names(base_tools | set(_ORCHESTRATOR_ONLY_TOOLS), "specialist")
    assert scoped == base_tools
    assert scoped.isdisjoint(_ORCHESTRATOR_ONLY_TOOLS)

    # HubBackend preamble / resumed turn do not crash when roles/specialist.md is absent.
    hb = backend_hub.HubBackend(
        "hub-gemini-4-neon", str(tmp_path), scope=str(tmp_path), role="specialist", pipeline=PIPELINE,
    )
    assert backend_hub._specialist_instructions(hb._worker_context()) == ""
    assert "Task:\n" in hb._prompt("continue persisted task", first=True)
    assert "continue persisted task" in hb._prompt("continue persisted task", first=False)

    # Persisted role='specialist' DB row reloads cleanly via SessionManager._load_from_db.
    db.init_db()
    persisted = AgentSession(
        id="legacy-specialist-1", name="legacy-specialist", scope=str(tmp_path), cwd=str(tmp_path),
        model="hub-gemini-4-neon", role="specialist", pipeline=PIPELINE, backend_type="hub",
    )
    db.save_session(persisted._to_db_dict())
    manager = SessionManager()
    restored = await manager._load_from_db(db.get_session(persisted.id))
    assert restored.role == "specialist"
    assert restored.is_orchestrator is False
    assert "<role>" in restored.system_prompt
    assert restored.mcp_servers["orchestra"]["env"]["ORCHESTRA_ROLE"] == "specialist"


def test_canonical_council_models_reach_spawning_roles_and_workflow_skill():
    """V-1497: canonical Triplet/Quartet council aliases live in model-routing and orchestra-workflow."""
    routing = P.prompt_path(PIPELINE, "modules/model-routing.md").read_text(encoding="utf-8")
    assert "### Triplet & Quartet councils" in routing
    for alias in ("hubastra", "hubopus", "hubneon", "hubgrok"):
        assert alias in routing
    for role in ("orchestrator", "sub-orchestrator", "full-cycle"):
        assembled = P.build_system_prompt(PIPELINE, role)
        assert "### Triplet & Quartet councils" in assembled
        for alias in ("hubastra", "hubopus", "hubneon", "hubgrok"):
            assert alias in assembled
    workflow_skill = P.prompt_path(PIPELINE, "skills/orchestra-workflow.md").read_text(encoding="utf-8")
    assert '["hubastra", "hubopus", "hubneon", "hubgrok"]' in workflow_skill
    assert '["hubastra", "hubopus", "hubneon"]' in workflow_skill


def test_council_workflow_run_and_two_round_protocol_contract():
    """workflow_run(workflow="council") + Mode A/B/C council protocol contract."""
    import ast
    import re

    routing = P.prompt_path(PIPELINE, "modules/model-routing.md").read_text(encoding="utf-8")
    for anchor in (
        "workflow_run",
        'workflow="council"',
        "orchestra-workflow",
        "Mode A",
        "Mode B",
        "Mode C",
        "Anonymous Cross-Critique",
    ):
        assert anchor in routing, f"model-routing.md missing council contract anchor {anchor!r}"

    for role in ("orchestrator", "sub-orchestrator", "full-cycle"):
        assembled = P.build_system_prompt(PIPELINE, role)
        for anchor in ("workflow_run", 'workflow="council"', "Mode A", "Mode B", "Anonymous Cross-Critique"):
            assert anchor in assembled, (role, anchor)
    worker_prompt = P.build_system_prompt(PIPELINE, "worker")
    assert "Anonymous Cross-Critique" not in worker_prompt
    assert 'workflow="council"' not in worker_prompt

    workflow_skill = P.prompt_path(PIPELINE, "skills/orchestra-workflow.md").read_text(encoding="utf-8")
    assert len(workflow_skill.encode("utf-8")) <= 5500
    for anchor in (
        'workflow="council"',
        "script_path",
        "Mode A",
        "Mode B",
        "Mode C",
        "Anonymous Cross-Critique",
        "Response A",
        "Response B",
        "Response C",
        "Response D",
        "repo_path",
        "hybrid",
        "synthesizer_seat",
        "fail_fast=False",
        "coverage_complete",
        "SDK turns failed",
        "WorkflowError",
    ):
        assert anchor in workflow_skill, f"orchestra-workflow.md missing {anchor!r}"

    # Every Python template block in orchestra-workflow.md must be syntactically valid (with top-level await).
    blocks = re.findall(r"```python\n(.*?)```", workflow_skill, re.S)
    assert len(blocks) >= 2
    for idx, block in enumerate(blocks):
        compile(block, f"orchestra-workflow.md#block{idx}", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def test_deep_research_swarm_skill_delivery_and_budget(tmp_path):
    import runpy

    from app import prompting

    name = "deep-research-swarm"
    source = P.prompt_path(PIPELINE, f"skills/{name}.md")
    audit = runpy.run_path(str(source.parent / "skill-craft/scripts/audit_skills.py"))
    report = audit["scan_roots"]([source.parent], strict_triggers=True)
    skill, = [item for item in report["skills"] if item["name"] == name]
    assert not skill["errors"] and not skill["warnings"]
    assert skill["size_bytes"] < 6144
    meta, body = prompting.parse_role_frontmatter(source.read_text(encoding="utf-8"))
    assert len(meta["description"]) <= 240

    config = P.load_pipeline(PIPELINE)
    assert name not in config.defaults.skills
    allowed_roles = {"orchestrator", "sub-orchestrator", "full-cycle"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for role in config.roles:
        skills = P.get_role(PIPELINE, role).skills
        allowed = role in allowed_roles
        assert (name in skills) == allowed
        assembled = P.build_system_prompt(PIPELINE, role)
        assert assembled.count(f"`{name}`") == int(allowed)
        assert body.strip() not in assembled
        index = prompting.build_codex_skills_index(PIPELINE, skills, str(tmp_path))
        assert (f"- `{name}`" in index) == allowed
        assert body.strip() not in index
    prompting.inject_skills_to_worktree(P.get_role(PIPELINE, "worker").skills, str(tmp_path))
    native_skill = tmp_path / ".claude" / "skills" / name / "SKILL.md"
    assert not native_skill.exists()
    prompting.inject_skills_to_worktree(P.get_role(PIPELINE, "full-cycle").skills, str(tmp_path))
    assert native_skill.read_bytes() == source.read_bytes()
