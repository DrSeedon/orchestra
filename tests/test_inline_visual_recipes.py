"""Contract, budget, safety, and offline ECharts geometry tests for inline visual recipes."""
from __future__ import annotations

import json
import re
import runpy
import subprocess
from pathlib import Path

import pytest

import app.pipeline as P
from app import mcp_skills, prompting
from scripts import check_pipeline_manifest, prompt_audit

PIPELINE = "default"
REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_NAME = "inline-visuals"
SKILL_PATH = P.PIPELINES_DIR / PIPELINE / "prompts" / "skills" / f"{SKILL_NAME}.md"
ORCH_ROLE_PATH = P.PIPELINES_DIR / PIPELINE / "prompts" / "roles" / "orchestrator.md"
VENDOR_ECHARTS = REPO_ROOT / "app" / "static" / "css" / "vendor" / "echarts.min.js"

_FENCE_RE = re.compile(r"^```(chart|echarts)([^\n]*)\n(.*?)\n```$", re.M | re.S)
_FORBIDDEN_KEYS = frozenset({
    "formatter",
    "itemNameFormatter",
    "toolbox",
    "graphic",
    "renderItem",
    "link",
    "sublink",
    "extraCssText",
    "className",
    "appendTo",
    "__proto__",
    "constructor",
    "prototype",
})
_JS_OR_URL_RE = re.compile(r"(?:^|\b)function\s*\(|=>|https?://|javascript:", re.I)
_HEX_OR_RGB_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\s*\(", re.I)


@pytest.fixture(autouse=True)
def _clear_pipeline_cache():
    P.load_pipeline.cache_clear()
    yield
    P.load_pipeline.cache_clear()


def _extract_recipes() -> list[dict]:
    text = SKILL_PATH.read_text(encoding="utf-8")
    recipes: list[dict] = []
    for match in _FENCE_RE.finditer(text):
        lang, meta, body = match.group(1), match.group(2).strip(), match.group(3)
        title_m = re.search(r'title="([^"]+)"', meta)
        desc_m = re.search(r'desc="([^"]+)"', meta)
        height_m = re.search(r"height=(\d+)", meta)
        recipes.append({
            "lang": lang,
            "meta": meta,
            "title": title_m.group(1) if title_m else "",
            "desc": desc_m.group(1) if desc_m else "",
            "height": int(height_m.group(1)) if height_m else None,
            "raw": body,
            "spec": json.loads(body),
        })
    return recipes


def _walk_json(node, path: str = "$"):
    if isinstance(node, dict):
        for key, value in node.items():
            yield f"{path}.{key}", key, value
            yield from _walk_json(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _walk_json(item, f"{path}[{index}]")


def _count_data_points(spec: dict) -> int:
    total = 0
    for ds in spec.get("dataset") or []:
        source = ds.get("source")
        if isinstance(source, list):
            for row in source:
                total += len(row) if isinstance(row, list) else 1
    for series in spec.get("series") or []:
        data = series.get("data")
        if isinstance(data, list):
            total += len(data)
    return total


class TestInlineVisualsDeliveryAndBudget:
    def test_skill_registered_discoverable_and_progressive(self, tmp_path):
        raw = SKILL_PATH.read_text(encoding="utf-8")
        fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", raw, re.S)
        assert fm_match, "inline-visuals.md must start with YAML frontmatter"
        fm_lines = fm_match.group(1).splitlines()
        body = fm_match.group(2).strip()
        body_anchor = next(line.strip() for line in body.splitlines() if line.strip())

        desc_idx = next(i for i, line in enumerate(fm_lines) if line.startswith("description:"))
        desc_val = fm_lines[desc_idx].split(":", 1)[1].strip()
        assert desc_val and desc_val not in (">-", ">", "|", "|-")
        if desc_idx + 1 < len(fm_lines):
            assert not fm_lines[desc_idx + 1].startswith((" ", "\t"))

        cfg = P.load_pipeline(PIPELINE)
        assert SKILL_NAME in cfg.defaults.skills
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        for role in cfg.roles:
            role_skills = P.get_role(PIPELINE, role).skills
            assert SKILL_NAME in role_skills
            assembled = P.build_system_prompt(PIPELINE, role)
            assert body not in assembled
            assert body_anchor not in assembled
            index = prompting.build_codex_skills_index(PIPELINE, role_skills, str(tmp_path))
            assert f"- `{SKILL_NAME}` — " in index
            assert body not in index

        prompting.inject_skills_to_worktree(P.get_role(PIPELINE, "orchestrator").skills, str(tmp_path))
        installed = tmp_path / ".claude" / "skills" / SKILL_NAME / "SKILL.md"
        assert installed.read_bytes() == SKILL_PATH.read_bytes()

        skill = mcp_skills.get(str(tmp_path), SKILL_NAME)
        assert skill.name == SKILL_NAME
        assert len(skill.description) <= 240
        assert "\n" not in skill.description
        assert re.search(r"(?m)^##\s+Gotchas\b", skill.text)
        for query in ("inline-visuals", "echarts", "boxplot", "heatmap", "katex", "dataZoom"):
            hits = {item["name"] for item in mcp_skills.search(str(tmp_path), query)}
            assert SKILL_NAME in hits, f"expected {SKILL_NAME} match for {query!r}"

    def test_skill_passes_auditor_and_byte_line_budgets(self):
        audit = runpy.run_path(str(SKILL_PATH.parent / "skill-craft/scripts/audit_skills.py"))
        report = audit["scan_roots"]([SKILL_PATH.parent], strict_triggers=True)
        skill, = [item for item in report["skills"] if item["name"] == SKILL_NAME]
        assert not skill["errors"], skill["errors"]
        assert not skill["warnings"], skill["warnings"]
        assert skill["size_bytes"] < audit["MONOLITH_BYTES"]

        for path in (SKILL_PATH, ORCH_ROLE_PATH):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                assert len(line.encode("utf-8")) <= prompt_audit.LINE_BYTES, (
                    f"{path.name}:{lineno} exceeds {prompt_audit.LINE_BYTES} UTF-8 bytes"
                )

        assert check_pipeline_manifest.disagreements(P.PIPELINES_DIR / PIPELINE / "pipeline.yaml") == []

    def test_orchestrator_inline_visuals_rule_scope_and_pr_b_boundaries(self):
        orch_text = ORCH_ROLE_PATH.read_text(encoding="utf-8")
        start = orch_text.find("<inline-visuals>")
        end = orch_text.find("</inline-visuals>", start)
        assert start != -1 and end != -1
        block = orch_text[start:end + len("</inline-visuals>")]

        # Delivered to top-level orchestrator only.
        assert block in P.build_system_prompt(PIPELINE, "orchestrator")
        for role in ("sub-orchestrator", "worker", "full-cycle"):
            assert "<inline-visuals>" not in P.build_system_prompt(PIPELINE, role)

        # Required PR B contracts: chart/echarts, skill pointer, KaTeX delimiters, phone PNG fallback.
        for anchor in ("chart", "echarts", "inline-visuals", "$$...$$", r"\(x_i\)", "tg-metrics-charts", "[HH:MM TG]"):
            assert anchor in block, f"missing anchor {anchor!r} in <inline-visuals>"

        # No widget prompting until PR C, no private identifiers or task IDs.
        skill_text = SKILL_PATH.read_text(encoding="utf-8")
        for combined in (block, skill_text):
            assert not re.search(r"\b(?:html-widget|widget)\b", combined, re.I)
            assert not re.search(r"\bV-\d+\b", combined)
            assert ".orchestra/private" not in combined


class TestInlineVisualRecipesStructure:
    def test_seven_plus_clean_pure_json_recipes(self):
        recipes = _extract_recipes()
        assert len(recipes) >= 7

        for idx, rec in enumerate(recipes, 1):
            assert rec["lang"] in ("chart", "echarts")
            assert rec["title"], f"recipe {idx} missing title metadata"
            assert rec["desc"], f"recipe {idx} missing desc metadata"
            assert "synthetic" in rec["title"].lower() or "synthetic" in rec["desc"].lower(), (
                f"recipe {idx} must explicitly label synthetic example data"
            )
            assert rec["height"] is not None and 80 <= rec["height"] <= 1200
            assert len(rec["raw"].encode("utf-8")) < 256 * 1024
            assert _count_data_points(rec["spec"]) <= 10_000

            for path, key, val in _walk_json(rec["spec"]):
                assert key not in _FORBIDDEN_KEYS, f"recipe {idx} forbidden key at {path}"
                if isinstance(val, str):
                    assert not _JS_OR_URL_RE.search(val), f"recipe {idx} JS/URL string at {path}: {val!r}"
                    assert not _HEX_OR_RGB_RE.search(val), f"recipe {idx} hard-coded color at {path}: {val!r}"

    def test_required_seven_archetypes_present_with_geometry_contracts(self):
        recipes = _extract_recipes()
        specs = [rec["spec"] for rec in recipes]

        # 1. Native transform boxplot with numeric datasetIndex + outlier scatter, no mismatched xAxis.data.
        boxplot_transform = [
            s for s in specs
            if any(isinstance(ds.get("transform"), dict) and ds["transform"].get("type") == "boxplot"
                   for ds in s.get("dataset") or [])
        ]
        assert len(boxplot_transform) == 1
        bp = boxplot_transform[0]
        assert "data" not in bp["xAxis"], "native boxplot transform emits '0','1',...; omit xAxis.data"
        bp_series = {sr["type"]: sr for sr in bp["series"]}
        assert isinstance(bp_series["boxplot"]["datasetIndex"], int)
        assert isinstance(bp_series["scatter"]["datasetIndex"], int)

        # 2. Capped CI via horizontal boxplot [low, low, est, high, high], boxWidth [2, 2], scatter, markLine x=0.
        ci_specs = [
            s for s in specs
            if any(sr.get("type") == "boxplot" and sr.get("boxWidth") == [2, 2] for sr in s.get("series") or [])
        ]
        assert len(ci_specs) == 1
        ci = ci_specs[0]
        ci_box = next(sr for sr in ci["series"] if sr["type"] == "boxplot")
        ci_scatter = next(sr for sr in ci["series"] if sr["type"] == "scatter")
        assert ci_box.get("orient") == "horizontal"
        assert len(ci_box["data"]) >= 3
        for row in ci_box["data"]:
            assert len(row) == 5
            lo, q1, est, q3, hi = row
            assert lo == q1 <= est <= q3 == hi and lo < hi
        assert any(d.get("xAxis") == 0 for d in ci_scatter["markLine"]["data"])

        # 3. Normal Q-Q plot: scatter + 45-degree coord markLine inside explicit axis bounds.
        qq_specs = [
            s for s in specs
            if any(
                sr.get("type") == "scatter"
                and any(isinstance(item, list) and len(item) == 2 and "coord" in item[0]
                        for item in (sr.get("markLine") or {}).get("data") or [])
                for sr in s.get("series") or []
            )
        ]
        assert len(qq_specs) == 1
        qq = qq_specs[0]
        assert qq["xAxis"]["axisLine"]["onZero"] is False
        assert qq["yAxis"]["axisLine"]["onZero"] is False
        p0, p1 = qq["series"][0]["markLine"]["data"][0]
        assert qq["xAxis"]["min"] <= p0["coord"][0] < p1["coord"][0] <= qq["xAxis"]["max"]
        assert qq["yAxis"]["min"] <= p0["coord"][1] < p1["coord"][1] <= qq["yAxis"]["max"]

        # 4. Residual plot with ±2σ markArea and zero/±2 markLine.
        resid_specs = [
            s for s in specs
            if any(sr.get("markArea") for sr in s.get("series") or [])
        ]
        assert len(resid_specs) == 1
        resid_sr = resid_specs[0]["series"][0]
        band = resid_sr["markArea"]["data"][0]
        assert {band[0]["yAxis"], band[1]["yAxis"]} == {-2, 2}
        assert {d["yAxis"] for d in resid_sr["markLine"]["data"]} >= {-2, 0, 2}

        # 5. Dual-axis time series + dataZoom (inside + slider) + safe grid margins.
        dz_specs = [s for s in specs if s.get("dataZoom")]
        assert len(dz_specs) == 1
        dz = dz_specs[0]
        assert isinstance(dz["yAxis"], list) and len(dz["yAxis"]) == 2
        assert {sr.get("yAxisIndex") for sr in dz["series"]} == {0, 1}
        assert {item["type"] for item in dz["dataZoom"]} == {"inside", "slider"}
        assert dz["grid"]["containLabel"] is True
        assert dz["grid"]["top"] >= 40 and dz["grid"]["bottom"] >= 55

        # 6. Heatmap with visualMap and visible labels.
        hm_specs = [
            s for s in specs
            if any(sr.get("type") == "heatmap" for sr in s.get("series") or [])
        ]
        assert len(hm_specs) == 1
        assert "visualMap" in hm_specs[0]
        assert hm_specs[0]["series"][0]["label"]["show"] is True
        assert hm_specs[0]["grid"]["bottom"] >= 55

        # 7. Grouped bar comparison.
        bar_specs = [
            s for s in specs
            if len([sr for sr in s.get("series") or [] if sr.get("type") == "bar"]) >= 2
        ]
        assert len(bar_specs) == 1
        assert bar_specs[0]["tooltip"]["trigger"] == "axis"


@pytest.mark.browser
def test_recipes_render_real_geometry_offline_with_vendored_echarts(browser):
    """Verify every recipe renders non-empty, error-free geometry in offline Chromium."""
    assert VENDOR_ECHARTS.is_file(), f"missing vendored ECharts bundle at {VENDOR_ECHARTS}"
    recipes = _extract_recipes()
    echarts_src = VENDOR_ECHARTS.read_text(encoding="utf-8")
    errors: list[str] = []

    context = browser.new_context(viewport={"width": 760, "height": 480})
    try:
        page = context.new_page()

        def block_external(route):
            if route.request.url.startswith(("data:", "blob:", "about:")):
                route.continue_()
            else:
                errors.append(f"network:{route.request.url}")
                route.abort()

        page.route("**/*", block_external)
        page.on("pageerror", lambda err: errors.append(f"pageerror:{err}"))
        page.on("console", lambda msg: errors.append(f"console:{msg.text}") if msg.type == "error" else None)

        page.set_content('<!doctype html><html><body><div id="stage" style="width:700px"></div></body></html>')
        page.add_script_tag(content=echarts_src)

        geometry = []
        for rec in recipes:
            info = page.evaluate(
                """(item) => {
                    const stage = document.getElementById('stage');
                    if (window._c) { window._c.dispose(); window._c = null; }
                    stage.style.height = item.height + 'px';
                    const opt = JSON.parse(JSON.stringify(item.spec));
                    opt.animation = false;
                    const chart = window.echarts.init(stage, 'dark', { renderer: 'canvas' });
                    window._c = chart;
                    chart.setOption(opt);
                    const canvas = stage.querySelector('canvas');
                    const data = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data;
                    let nonEmpty = 0;
                    for (let i = 3; i < data.length; i += 4) if (data[i] > 10) nonEmpty++;
                    const shapes = {};
                    const ecLines = [];
                    chart.getZr().storage.getDisplayList().forEach((el) => {
                        shapes[el.type] = (shapes[el.type] || 0) + 1;
                        if (el.type === 'ec-line' && el.shape) {
                            ecLines.push([el.shape.x1, el.shape.y1, el.shape.x2, el.shape.y2]);
                        }
                    });
                    const seriesLayouts = [];
                    chart.getModel().eachSeries((s) => {
                        const d = s.getData();
                        const pts = d.getLayout('points');
                        let finiteCount = 0;
                        if (pts && pts.length >= d.count() * 2) {
                            for (let i = 0; i < d.count(); i++) {
                                if (Number.isFinite(pts[i * 2]) && Number.isFinite(pts[i * 2 + 1])) finiteCount++;
                            }
                        } else {
                            for (let i = 0; i < d.count(); i++) {
                                const lay = d.getItemLayout(i);
                                if (lay && Array.isArray(lay.ends)) {
                                    if (lay.ends.flat().every(Number.isFinite)) finiteCount++;
                                } else if (Array.isArray(lay) || ArrayBuffer.isView(lay)) {
                                    const arr = Array.from(lay);
                                    if (arr.length > 0 && arr.every(Number.isFinite)) finiteCount++;
                                } else if (lay && typeof lay === 'object') {
                                    const nums = Object.values(lay).filter((v) => typeof v === 'number');
                                    if (nums.length > 0 && nums.every(Number.isFinite)) finiteCount++;
                                } else {
                                    const el = d.getItemGraphicEl(i);
                                    const sh = el && el.shape;
                                    if (sh && typeof sh === 'object') {
                                        const nums = Object.values(sh).filter((v) => typeof v === 'number');
                                        if (nums.length > 0 && nums.every(Number.isFinite)) finiteCount++;
                                    }
                                }
                            }
                        }
                        seriesLayouts.push({ subType: s.subType, count: d.count(), finiteCount });
                    });
                    return { nonEmpty, shapes, ecLines, seriesLayouts };
                }""",
                {"height": rec["height"], "spec": rec["spec"]},
            )
            assert info["nonEmpty"] > 2000, f"recipe {rec['title']!r} rendered blank"
            for sl in info["seriesLayouts"]:
                assert sl["count"] > 0 and sl["finiteCount"] == sl["count"], (
                    f"recipe {rec['title']!r} non-finite layout in {sl}"
                )
            geometry.append(info)
    finally:
        context.close()

    assert not errors, f"offline Chromium errors: {errors}"
    # 1. Native transform boxplot draws 3 boxes.
    assert geometry[0]["shapes"].get("boxplotBoxPath", 0) == 3
    # 2. Capped CI draws 3 horizontal boxes + vertical zero markLine (x1 == x2).
    assert geometry[1]["shapes"].get("boxplotBoxPath", 0) == 3
    assert len(geometry[1]["ecLines"]) == 1
    x1, y1, x2, y2 = geometry[1]["ecLines"][0]
    assert abs(x1 - x2) < 1.0 and abs(y1 - y2) > 80
    # 3. Q-Q plot draws diagonal markLine (both x and y span).
    assert len(geometry[2]["ecLines"]) == 1
    x1, y1, x2, y2 = geometry[2]["ecLines"][0]
    assert abs(x2 - x1) > 200 and abs(y2 - y1) > 100
    # 4. Residual plot draws ±2σ markArea polygon + 3 horizontal markLines.
    assert geometry[3]["shapes"].get("polygon", 0) >= 1
    assert len(geometry[3]["ecLines"]) == 3
    assert all(abs(line[1] - line[3]) < 1.0 for line in geometry[3]["ecLines"])
    # 5. Dual-axis + dataZoom draws bars + polyline.
    assert geometry[4]["shapes"].get("ec-polyline", 0) >= 1
    assert geometry[4]["shapes"].get("rect", 0) >= 12
    # 6. Heatmap draws 16+ cells.
    assert geometry[5]["shapes"].get("rect", 0) >= 16
    # 7. Grouped bar draws 8+ bar rects.
    assert geometry[6]["shapes"].get("rect", 0) >= 8
