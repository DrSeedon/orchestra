"""Read-only, advisory prompt inventory. Run from a trusted Orchestra checkout.

    .venv/bin/python -IB scripts/prompt_audit.py
    .venv/bin/python -IB scripts/prompt_audit.py --format json --root PROJECT

--root selects project data and scope only. The default pipeline and application
come from this script's checkout. ORCHESTRA_OVERLAY_DIR selects the usual
validated overlay. No service, Git checkout operations or live session required.
"""
from __future__ import annotations

import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import tomllib
from datetime import datetime, timezone
from urllib.parse import unquote
import warnings

CORE = Path(__file__).resolve().parents[1]
GUIDES = ("AGENTS.md", "CLAUDE.md")
PUBLIC_ROLES = {"orchestrator", "sub-orchestrator", "worker", "full-cycle"}
LINE_BYTES = 450
# tests/test_workflow_routes.py::test_skill_strict_triggers applies only to this skill.
WORKFLOW_SKILL = "prompts/skills/orchestra-workflow.md"
WORKFLOW_SKILL_LIMIT = 6144


def check_path(path: Path):
    """Check each component before descent. Only the guide alias is handled separately."""
    if ".." in path.parts:
        raise ValueError
    for part in (*reversed(path.parents), path):
        mode = part.lstat().st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise ValueError


def read_only(event, args):
    """Process-local tripwire, including for indirect imports by the assembler."""
    if event.startswith(("sqlite3.connect", "subprocess.", "socket.", "os.system", "os.spawn",
                         "os.exec", "os.mkdir", "os.remove", "os.rename", "os.rmdir",
                         "os.symlink", "os.link", "os.chmod", "os.truncate")):
        raise PermissionError
    if event == "open":
        name, _, flags = args
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise PermissionError
        if not isinstance(name, int):
            path = Path(os.fsdecode(name))
            if path.name.startswith(".env") or path.suffix == ".db":
                raise PermissionError
            # Only permit worktree metadata in the standard layout. A project
            # .git pointer must not turn into an arbitrary external read.
            if path.name in {".git", "commondir"}:
                if path.name == "commondir" and path.parts[-4:-2] != (".git", "worktrees"):
                    raise PermissionError
                try:
                    check_path(path)
                except ValueError:
                    raise PermissionError from None


if __name__ == "__main__":
    sys.addaudithook(read_only)
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    # Missing account files select the built-in catalog. An unreadable file
    # (including a path under /dev/null) would invoke SQLite recovery.
    for key in ("ORCHESTRA_DB_PATH", "ORCHESTRA_CLAUDE_PROFILES_FILE",
                "ORCHESTRA_PROVIDER_ACCOUNTS_FILE"):
        os.environ[key] = str(CORE / (".absent-" + os.urandom(16).hex()) / key)
    os.environ["ORCHESTRA_ACP_OFFLINE"] = "1"
    sys.path.insert(0, str(CORE))

import yaml

from app import kb_index, overlay, pipeline, prompting, temp_rules as rules
from app.manager import ROLE_SYSTEM_PROMPT
from app.models import RETIRED_SELECTABLE_MODEL_IDS, RETIRED_SOL_ASTRA_IDS
from scripts.check_instruction_contract import MAX_INSTRUCTION_BYTES

_RETIRED = re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, sorted(
    RETIRED_SELECTABLE_MODEL_IDS | RETIRED_SOL_ASTRA_IDS | pipeline.RETIRED_ROLE_FALLBACKS.keys()
))) + r")(?![\w.-])", re.I)
_REFERENCE = re.compile(r"\]\(<?([^\s)>]+)|`([\w./-]+\.(?:md|py|ya?ml|json|sh|toml))`")


def tree(path: Path):
    """Reject links, devices and pipes before handing a subtree to canonical readers."""
    try:
        check_path(path)
    except FileNotFoundError:
        return
    if path.is_file():
        yield path
    else:
        for child in sorted(path.iterdir()):
            yield from tree(child)


def missing_reference(root, parent, match):
    target = unquote((match[1] or match[2]).split("#")[0].split("?")[0])
    if not target or target.startswith(("/", "~")) or ":" in target:
        return False
    dest = Path(os.path.normpath((parent if match[1] else root) / target))
    if not dest.is_relative_to(root):
        return True
    parts = dest.relative_to(root).parts
    if set(parts) & {"data", ".git", "private", "workers", "tasks", ".env"}:
        return False
    if dest == root / GUIDES[1] and dest.is_symlink() and os.readlink(dest) == GUIDES[0]:
        dest = root / GUIDES[0]
    try:
        check_path(dest)
    except (ValueError, OSError):
        return True
    return False


def size(text):
    return {"bytes": len(text.encode("utf-8")), "chars": len(text)}


class Audit:
    def __init__(self, root):
        self.root = root
        self.now = datetime.now(timezone.utc)
        self.files = {}
        self.alerts = []
        self.budgets = []
        self.digest = hashlib.sha256()

    def warn(self, source, kind, **details):
        self.alerts.append(dict(source=source, kind=kind, **details))

    def budget(self, source, used, limit, unit, *, exclusive=False):
        row = dict(source=source, used=used, limit=limit, unit=unit, exclusive=exclusive)
        self.budgets.append(row)
        if used > limit or (exclusive and used == limit):
            self.warn(source, "budget_exceeded")
        elif used * 5 > 4 * limit:
            self.warn(source, "above_80_percent")

    def read(self, label, path, *, links=None, fingerprint=False, scan=True):
        row = self.files[label] = {}
        try:
            check_path(path)
            raw = path.read_bytes()
            row["bytes"] = len(raw)
            if fingerprint:
                self.digest.update(label.encode() + b"\0" + hashlib.sha256(raw).digest())
            text = raw.decode("utf-8")
        except FileNotFoundError:
            row["status"] = "missing"
            return None
        except (OSError, ValueError):
            row["status"] = "invalid_or_unsafe"
            self.warn(label, row["status"])
            return None
        row.update(status="ok", chars=len(text))
        if not scan:
            return text
        for number, line in enumerate(text.splitlines(), 1):
            length = len(line.encode("utf-8"))
            if length > LINE_BYTES:
                self.warn(label, "long_line", line=number, bytes=length)
            if _RETIRED.search(line):
                self.warn(label, "possibly_stale_identifier", line=number)
            if links and any(missing_reference(links, path.parent, m)
                             for m in _REFERENCE.finditer(line)):
                self.warn(label, "possibly_broken_reference", line=number)
        return text

    def guides(self):
        total = 0
        unique = {}
        for name, counterpart in zip(GUIDES, reversed(GUIDES)):
            path = self.root / name
            alias = path.is_symlink()
            if alias and os.readlink(path) == counterpart:
                path = self.root / counterpart
            text = self.read(name, path, links=self.root, fingerprint=True, scan=path not in unique)
            row = self.files[name]
            row["symlink"] = alias
            if alias:
                row["link_bytes"] = (self.root / name).lstat().st_size
            if text is not None:
                total += row["bytes"]
                unique[path] = row["bytes"]
                if name == GUIDES[0]:
                    self.budget(name, row["bytes"], MAX_INSTRUCTION_BYTES, "bytes", exclusive=True)
            if text is None or not text.strip() or alias != (name == GUIDES[1]):
                self.warn(name, "check_guide_contract")
        return {"logical_bytes": total, "deduplicated_bytes": sum(unique.values())}

    def kb(self):
        directory = self.root / ".orchestra/kb"
        self.read("KB README", directory / "README.md", links=self.root, fingerprint=True)
        try:
            # Topic bodies are never loaded.
            list(tree(directory))
            entries = kb_index.kb_topic_index(self.root)
            missing = kb_index.kb_topic_files(self.root) - entries.keys()
            if missing:
                self.warn("KB README", "unindexed_topics", count=len(missing))
            return {"indexed": len(entries), "unindexed": len(missing)}
        except (OSError, ValueError, RecursionError):
            self.warn("KB README", "invalid_index_or_unsafe_tree")
            return None

    def inventory(self, label, directory, *, snippets=False, public=False):
        if directory is None:
            return
        for i, path in enumerate(tree(directory), 1):
            if path.name.startswith(".") or path.suffix.lower() not in {".md", ".yaml", ".yml", ".py"}:
                continue
            if label.endswith("kb.d") and path.suffix != ".md":
                continue
            if snippets and (path.parent != directory or path.suffix.lower() != ".md"):
                continue
            name = f"{label} {i}"
            if public:
                relative = path.relative_to(directory)
                if relative.as_posix() in PUBLIC_FILES:
                    name = relative.as_posix()
                elif relative.parts[:2] == ("prompts", "skills"):
                    name = f"pipeline skill file {i}"
            self.read(name, path, links=CORE if public else directory, fingerprint=public)
            if name == WORKFLOW_SKILL and "bytes" in self.files[name]:
                self.budget(name, self.files[name]["bytes"], WORKFLOW_SKILL_LIMIT, "bytes", exclusive=True)
            if snippets and "bytes" in self.files[name]:
                self.budget(name, self.files[name]["bytes"], overlay.MAX_OVERLAY_SNIPPET_BYTES, "bytes")

    def layers(self):
        raw = os.getenv(overlay.ENV_VAR, "").strip()
        if raw:
            try:
                base = Path(raw).absolute()
                check_path(base)
                for child in ("global", "projects", "pipelines", "ui", "security", "overlay.yaml",
                              "overlay.json", "projects.yaml", "temp-rules.yaml", "layout.json"):
                    list(tree(base / child))
                for manifest in ("overlay.yaml", "overlay.json"):
                    candidate = base / manifest
                    if candidate.is_file():
                        self.budget("overlay manifest", candidate.stat().st_size,
                                    overlay.MAX_OVERLAY_FILE_BYTES, "bytes")
                        break
            except (ValueError, OSError, RecursionError):
                # Prevent subsequent automatic discovery through the pipeline loader.
                os.environ.pop(overlay.ENV_VAR, None)
                self.warn("overlay", "unsafe_or_missing")
                return {"configured": True, "active": False, "fallback": "base"}
        state = overlay.overlay_status()
        if not state["healthy"]:
            self.warn("overlay", "validation_failed")
        result = {k: state[k] for k in ("configured", "active", "schema_version", "fallback")}
        if state["active"]:
            project = overlay.overlay_project_dirs(str(self.root))
            result["scope_matched"] = project.project_id is not None
            for scope, rd, pd, kd in (
                ("global", overlay.overlay_global_rules_dir(), overlay.overlay_global_prompts_dir(),
                 overlay.overlay_global_kb_dir()),
                ("project", project.rules_dir, project.prompts_dir, project.kb_dir),
            ):
                self.inventory(scope + " rules.d", rd, snippets=True)
                self.inventory(scope + " prompts.d", pd, snippets=True)
                self.inventory(scope + " kb.d", kd)
            self.inventory("overlay pipeline", overlay.overlay_pipelines_dir())
        return result

    def temporary(self):
        active = []
        counts = {"global": 0, "project": 0, "expired": 0, "legacy_permanent": 0,
                  "invalid": 0, "out_of_scope": 0}
        for scope in rules._file_scopes(str(self.root)):
            core = scope == rules.ORCHESTRA_SCOPE
            path = rules._path(scope)
            source = "overlay" if path != Path(scope) / rules.RULES_FILE else "core" if core else "project"
            label = source + " temp-rules.yaml"
            text = self.read(label, path)
            if text is None:
                continue
            try:
                data = yaml.safe_load(text)
                entries = [] if data is None else data.get("rules", [])
                if not isinstance(entries, list):
                    raise ValueError
            except (yaml.YAMLError, AttributeError, ValueError, OverflowError, RecursionError):
                self.files[label]["status"] = "malformed"
                self.warn(label, "malformed")
                continue
            seen = set()
            for index, entry in enumerate(entries, 1):
                try:
                    if rules._validate(entry) or entry["id"] in seen:
                        raise ValueError
                    rules._prompt_line(entry).encode("utf-8")
                except (TypeError, ValueError, OverflowError, RecursionError):
                    counts["invalid"] += 1
                    self.warn(label, "invalid_rule", entry=index)
                    continue
                seen.add(entry["id"])
                kind = entry.get("project", rules.THIS)
                if (kind == rules.GLOBAL and not core) or (kind == rules.THIS and scope != str(self.root)):
                    counts["out_of_scope"] += 1
                    continue
                if not rules._is_active(entry, self.now):
                    counts["expired"] += 1
                    self.warn(label, "expired", entry=index)
                    continue
                if entry["mode"] == "permanent":
                    counts["legacy_permanent"] += 1
                    self.warn(label, "legacy_permanent", entry=index)
                counts["global" if kind == rules.GLOBAL else "project"] += 1
                active.append((scope, {**entry, "project": kind}))
        for label, limit in (("global", rules.MAX_GLOBAL_RULES), ("project", rules.MAX_PROJECT_RULES)):
            self.budget(label + " active rules", counts[label], limit, "rules")
        for field, limit in (("text", rules.MAX_TEXT), ("reason", rules.MAX_REASON)):
            largest = max((len(row[field].strip()) for _, row in active), default=0)
            self.budget(f"longest active rule {field} (authoring)", largest, limit, "chars")
        return counts, rules._sorted_pairs(active)

    def simulate(self, label, role, active):
        # Runtime order matters: a non-matching row consumes a count slot.
        # A long matching row is skipped whole and later rows still get a chance.
        left = {rules.GLOBAL: rules.MAX_GLOBAL_RULES, rules.THIS: rules.MAX_PROJECT_RULES}
        lines = []
        skipped = 0
        block = ""
        for _, row in active:
            kind = row["project"]
            left[kind] -= 1
            if not rules._applies(row, role=role.name, is_orch=role.is_orchestrator, name=""):
                continue
            line = rules._prompt_line(row)
            candidate = rules._OPEN + "\n".join([*lines, line]) + rules._CLOSE
            if left[kind] < 0 or len(candidate) > rules.MAX_BLOCK:
                skipped += 1
                continue
            lines.append(line)
            block = candidate
        if skipped:
            self.warn(label, "rules_skipped", count=skipped)
        self.budget(label + " temporary", len(block), rules.MAX_BLOCK, "chars")
        return dict(**size(block), delivered=len(lines), skipped=skipped)

    def roles(self, active):
        results = {}
        scope = str(self.root)
        try:
            cfg = pipeline.load_pipeline("default")
        except Exception:
            self.warn("default", "manifest_unavailable")
            return results
        for i, name in enumerate(cfg.roles, 1):
            label = name if name in PUBLIC_ROLES else f"role {i}"
            try:
                role = pipeline.resolve_role(cfg, name)
                paths = role.prompt_layers + [f"modules/{m}.md" for m in role.modules]
                for rel in paths:
                    if not pipeline._is_safe_rel(rel):
                        raise ValueError
                    if not pipeline.prompt_path("default", rel).is_file():
                        self.warn(label, "missing_layer_or_module")
                options = dict(role=name, is_orchestrator=role.is_orchestrator)
                layer = prompting.build_overlay_prompt_block(scope, **options)
                self.budget(label + " overlay", len(layer), overlay.MAX_OVERLAY_PROMPT_CHARS, "chars")
                results[label] = dict(
                    assembled=size(ROLE_SYSTEM_PROMPT("default", name, scope)),
                    pipeline=size(pipeline.build_system_prompt("default", name, scope)),
                    kb_index=size(kb_index.kb_index_block(scope, **options)),
                    overlay=size(layer), temporary=self.simulate(label, role, active),
                )
            except Exception:
                self.warn(label, "assembly_unavailable")
        return results

    def run(self):
        check_path(self.root)
        if not self.root.is_dir():
            raise ValueError
        layers = self.layers()
        guides = self.guides()
        kb = self.kb()
        counts, active = self.temporary()
        roles = {}
        try:
            self.inventory("pipeline file", pipeline.PIPELINES_DIR / "default", public=True)
        except (OSError, ValueError, RecursionError):
            self.warn("default", "unsafe_pipeline_tree")
        else:
            if kb is not None:
                roles = self.roles(active)
        return dict(
            version=1,
            provenance=dict(
                as_of_utc=self.now.isoformat(), source="working files", git_revision=None,
                core_version=tomllib.loads((CORE / "pyproject.toml").read_text())["project"]["version"],
                guides_kb_readme_default_pipeline_sha256=self.digest.hexdigest(),
            ),
            scope=SCOPE, guides=guides, kb=kb, overlay=layers, temporary=counts,
            roles=roles, files=self.files, budgets=self.budgets, advisories=self.alerts,
        )


# Only public labels can cross the output boundary. Arbitrary names become ordinals.
PUBLIC_FILES = {
    WORKFLOW_SKILL,
    "pipeline.yaml", "prompts/base.md", "prompts/providers/antigravity.md", "prompts/hub/worker.md",
    *(f"prompts/roles/{name}.md" for name in PUBLIC_ROLES),
    *(f"prompts/modules/{name}.md" for name in (
        "safety", "code-quality", "report-format", "model-routing", "knowledge",
        "orchestration", "worker-lifecycle",
    )),
}
SCOPE = (
    "Default ROLE_SYSTEM_PROMPT includes the scoped KB index and applicable role catalog. "
    "Pipeline includes the overlay block. File inventory includes optional skills. "
    "Do not sum overlapping measurements. Temporary blocks are separate simulations "
    "without named targets or migration. Excludes session substitutions, custom text, "
    "memory, tools, provider additions and client-loaded guides. "
    "Unlisted ceilings and Git revision are unknown. Advisories flag >80% usage, lines >450 UTF-8 bytes, "
    "possible stale identifiers and local references, including examples. "
    "Fingerprint covers readable guides, KB README and core default pipeline files only."
)


def fields(row):
    return ", ".join(f"{key}={value}" for key, value in row.items())


def markdown(report):
    if "error" in report:
        return "# Prompt audit\n\nAudit unavailable."
    lines = ["# Prompt audit", "", report["scope"], "", "## Sources", ""]
    for key in ("provenance", "guides", "kb", "overlay", "temporary"):
        lines.append(f"- **{key}** {fields(report[key]) if report[key] is not None else 'unavailable'}")
    lines += ["", "## Default roles (UTF-8 bytes)", "",
              "| Role | Assembled | Pipeline | KB index | Overlay | Temporary | Delivered | Skipped |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for role, row in report["roles"].items():
        values = [row[k]["bytes"] for k in ("assembled", "pipeline", "kb_index", "overlay", "temporary")]
        lines.append(f"| {role} | " + " | ".join(map(str, values)) +
                     f" | {row['temporary']['delivered']} | {row['temporary']['skipped']} |")
    lines += ["", "## Budgets", ""]
    for row in report["budgets"]:
        sign = "<" if row["exclusive"] else "≤"
        lines.append(f"- {row['source']} {row['used']} / {sign}{row['limit']} {row['unit']}")
    lines += ["", "## Advisories", ""]
    lines.extend("- " + fields(row) for row in report["advisories"])
    lines += ["", "## Files", "", "| Source | Bytes | Chars | Status |", "|---|---:|---:|---|"]
    for label, row in report["files"].items():
        status = row["status"] + (f" (symlink, {row['link_bytes']} bytes)" if row.get("symlink") else "")
        lines.append(f"| {label} | {row.get('bytes', '-')} | {row.get('chars', '-')} | {status} |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=CORE)
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    parser.add_argument("--json", action="store_const", const="json", dest="format")
    args = parser.parse_args()
    try:
        report = Audit(args.root.absolute()).run()
    except Exception:
        # Filesystem and validation exceptions can contain paths and raw input.
        report = {"error": "audit_unavailable"}
    print(json.dumps(report, indent=2) if args.format == "json" else markdown(report))
    return int("error" in report)


if __name__ == "__main__":
    raise SystemExit(main())
