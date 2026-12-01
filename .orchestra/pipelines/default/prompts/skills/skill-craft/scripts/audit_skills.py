#!/usr/bin/env python3
"""Anthropic-standard skill library auditor.

Checks every skill in one or more directories for:
  1. Valid YAML frontmatter with single-line `name` and trigger-oriented `description` (no `>-` / `|`).
  2. Dedicated `## Gotchas` (or `## Грабли` / `## Pitfalls`) section.
  3. Progressive disclosure: no monolith SKILL.md >= 15 KiB without companion `references/` or `scripts/`.
  4. No retired models referenced (`GPT-5.5`, `GPT-5.6`, `Gemini 4 Argon`).
  5. Cross-directory drift detection (same skill name with different SHA-256 hashes).

Exit code 0 = PASS (0 errors), 1 = FAIL (errors found).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

MONOLITH_BYTES = 15 * 1024
GOTCHA_RE = re.compile(r"(?m)^#{2,3}\s+.*(gotcha|грабл|подводн|ловушк|pitfall|частые\s+ошибк)", re.I)
RETIRED_RE = re.compile(r"\b(gpt-5\.5|gpt-5\.6|gemini[\s-]+4[\s-]+argon)\b", re.I)
TRIGGER_HINT_RE = re.compile(
    r"(use\s+when|when\s+the\s+user|whenever|trigger|использ|триггер|когда|перед\s+|для\s+«|при\s+запрос|после\s+|before\s+|for\s+direct|always\s+use|invoke)",
    re.I,
)


def parse_frontmatter(text: str) -> tuple[dict[str, str], list[str]]:
    errors: list[str] = []
    m = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.S)
    if not m:
        return {}, ["missing YAML frontmatter"]
    fm_text = m.group(1)
    data: dict[str, str] = {}
    for line in fm_text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip()
            if k == "description" and v in (">-", ">", "|", "|-"):
                errors.append("multiline YAML description (`>-` / `|`) breaks single-line skill parsers")
            data[k] = v.strip('"').strip("'")
    if not data.get("name"):
        errors.append("missing `name` in frontmatter")
    if not data.get("description"):
        errors.append("missing `description` in frontmatter")
    return data, errors


def scan_roots(roots: list[Path], strict_triggers: bool = False) -> dict:
    findings = []
    by_name: dict[str, list[dict]] = defaultdict(list)

    for root in roots:
        if not root.exists():
            continue
        for entry in sorted(root.iterdir()):
            if entry.name.startswith(".") or entry.name in ("synced", "archive") or "archive" in entry.name:
                continue
            md: Path | None = None
            subfiles = 0
            if entry.is_dir():
                cand = entry / "SKILL.md"
                if not cand.exists():
                    continue
                md = cand
                subfiles = sum(1 for p in entry.rglob("*") if p.is_file() and p.name != "SKILL.md")
            elif entry.suffix == ".md":
                if entry.name.upper() in ("README.MD", "MANIFEST.MD") or entry.name.isupper() or entry.stem.isupper():
                    continue
                md = entry
                sibling_dir = root / entry.stem
                if sibling_dir.is_dir():
                    subfiles = sum(1 for p in sibling_dir.rglob("*") if p.is_file())
            else:
                continue

            raw = md.read_bytes()
            text = raw.decode("utf-8", errors="replace")
            size = len(raw)
            lines = len(text.splitlines())
            sha = hashlib.sha256(raw).hexdigest()[:10]
            name = entry.stem if entry.is_file() else entry.name

            fm, errs = parse_frontmatter(text)
            warns: list[str] = []

            has_gotcha = bool(GOTCHA_RE.search(text))
            if not has_gotcha:
                errs.append("missing dedicated `## Gotchas` section")

            is_monolith = size >= MONOLITH_BYTES and subfiles == 0
            if is_monolith:
                errs.append(f"monolith SKILL.md ({size/1024:.1f} KiB, {lines} lines) with 0 files in references/ or scripts/")

            retired = sorted(set(m.group(0) for m in RETIRED_RE.finditer(text)))
            if retired:
                errs.append(f"references retired model(s): {', '.join(retired)}")

            desc = fm.get("description", "")
            if desc and not TRIGGER_HINT_RE.search(desc):
                msg = "description lacks explicit trigger/when-to-use phrasing"
                if strict_triggers:
                    errs.append(msg)
                else:
                    warns.append(msg)

            rec = {
                "name": name,
                "root": str(root),
                "path": str(md),
                "size_bytes": size,
                "lines": lines,
                "subfiles": subfiles,
                "has_gotcha": has_gotcha,
                "is_monolith": is_monolith,
                "sha": sha,
                "errors": errs,
                "warnings": warns,
            }
            findings.append(rec)
            by_name[name].append(rec)

    drifts = []
    for name, items in sorted(by_name.items()):
        shas = sorted(set(i["sha"] for i in items))
        if len(shas) > 1:
            drifts.append({
                "name": name,
                "versions": len(shas),
                "copies": [{"root": i["root"], "size_bytes": i["size_bytes"], "sha": i["sha"]} for i in items],
            })

    total_errors = sum(len(r["errors"]) for r in findings) + len(drifts)
    return {
        "ok": total_errors == 0,
        "unique_skills": len(by_name),
        "total_instances": len(findings),
        "errors_count": total_errors,
        "warnings_count": sum(len(r["warnings"]) for r in findings),
        "gotcha_pct": round(100.0 * sum(1 for r in findings if r["has_gotcha"]) / max(1, len(findings)), 1),
        "monoliths_count": sum(1 for r in findings if r["is_monolith"]),
        "drifts": drifts,
        "skills": findings,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Audit agent skills against Anthropic best practices.")
    ap.add_argument("--dir", action="append", required=True, help="Skill directory to scan (repeatable)")
    ap.add_argument("--json", action="store_true", help="Output JSON report")
    ap.add_argument("--strict-triggers", action="store_true", help="Treat missing trigger hints in description as error")
    args = ap.parse_args()

    roots = [Path(d).expanduser().resolve() for d in args.dir]
    rep = scan_roots(roots, strict_triggers=args.strict_triggers)

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if rep["ok"] else "FAIL"
        print(
            f"[{status}] unique={rep['unique_skills']} instances={rep['total_instances']} "
            f"gotchas={rep['gotcha_pct']}% monoliths={rep['monoliths_count']} "
            f"drifts={len(rep['drifts'])} errors={rep['errors_count']} warnings={rep['warnings_count']}"
        )
        for d in rep["drifts"]:
            copies = ", ".join(f"{Path(c['root']).parent.name}/{Path(c['root']).name}:{c['size_bytes']}B" for c in d["copies"])
            print(f"  [DRIFT] {d['name']} ({d['versions']} versions): {copies}")
        for s in rep["skills"]:
            if s["errors"] or s["warnings"]:
                print(f"  - {s['name']} ({s['size_bytes']/1024:.1f}KB, sub={s['subfiles']}):")
                for e in s["errors"]:
                    print(f"      ERROR: {e}")
                for w in s["warnings"]:
                    print(f"      WARN:  {w}")

    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
