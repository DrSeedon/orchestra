---
name: knowledge-wiki
description: Compile large multi-document bundles (tenders, due diligence, legal/product docs, client KBs) into a read-only Markdown wiki with source citations, preserved conflicts, superseded history, and ranked red flags using Orchestra worker fan-out on Hub / zero-API-cost models.
---

# Knowledge Wiki Compiler

Use this 4-phase pattern when working with a **large, mostly static document set** (`>= 5` files or `>= 500 KB` of PDF/DOCX/XLSX/PPTX/EML) that will be queried repeatedly or audited for cross-document contradictions (e.g., Seedon tender packages, client due diligence, product/legal knowledge bases).

Skip it for small or one-off document reads where direct inspection is faster.

## Non-Negotiable Fact Integrity Rules
1. **Exact provenance:** every fact carries `[doc_id §section/page]`.
2. **Supersede, never erase:** when a newer document updates a value, keep the old entry marked `superseded (YYYY-MM-DD → <new_ref>)`.
3. **Preserve conflicts:** when two authoritative documents disagree (e.g., contract vs. specification, report vs. table), record **both** versions side by side with exact citations—never average figures or pick one silently.
4. **Read-only query layer:** once compiled, answer questions from the Markdown wiki (`README.md` + topic files + `RED-FLAGS.md`) using cheap/fast models (`hubhydrogen` / `free`), dropping back to raw docs only for unindexed edge cases.

## Pipeline (Zero-API-Cost Orchestra Stack)

### Stage 0 — Deterministic Conversion (0 LLM tokens)
Convert raw PDF, DOCX, XLSX, PPTX, EML into UTF-8 Markdown/text shards under `<work_dir>/raw_text/` with deterministic `doc_id` filenames and page/sheet markers (`unpack_tender_docs.py`, `pdftotext`, `openpyxl`, `python-docx`). Split into balanced batches (`batches.json`).

### Stage 1 — Extractors (`spawn_worker` parallel batch · `hubhydrogen` or `free`)
- One batch per parallel worker.
- Extract structured atomic facts (`claim`, `value`, `date`, `source_ref`), `open_questions[]`, and candidate `red_flags[]` into `<work_dir>/shards/<batch_id>.md`.

### Stage 2 — Resolver (`1` focused worker · `hubsol` or `hubneon`)
- Read aggregated `open_questions[]`, select the **top 10** highest-impact ambiguities, inspect the exact referenced raw excerpts, and write `<work_dir>/resolved.md`.

### Stage 3 — Analyzers (`spawn_worker` parallel batch · `hubhydrogen` or `free`)
- One batch per parallel worker.
- Cross-check Stage 1 shards against the original converted texts: verify numbers/dates/obligations, fill missed requirements, and explicitly flag any contradictions (`CONFLICT: docA says X vs docB says Y`).

### Stage 4 — Organizer (`1` pass · `hubsol` or `hubneon`)
- Merge duplicates into clean topic files under `<wiki_dir>/topics/*.md`.
- Mark outdated facts `superseded` (never delete).
- Keep all unresolved conflicts side by side with citations.
- Generate `<wiki_dir>/README.md` (compact topic index with search terms) and `<wiki_dir>/RED-FLAGS.md` (ranked P0/P1/P2 risks with citations).

## Stage Orchestration Plan
1. Run Stage 0 locally (`0` LLM tokens) to generate `<work_dir>/raw_text/` and `batches.json`.
2. Dispatch Stage 1 extractors via `spawn_worker` (`hubhydrogen` or `free`) over `batches.json` to emit `<work_dir>/shards/<batch_id>.md` ("Extract atomic facts with `[doc_id §page]`, `open_questions`, and candidate `red_flags`. Never average conflicting values.").
3. Dispatch Stage 2 resolver (`hubsol` or `hubneon`) to resolve the top 10 highest-impact `open_questions` against `raw_text` excerpts, preserving unresolved conflicts verbatim.
4. Dispatch Stage 3 analyzers (`hubhydrogen` or `free`) to verify extracted shards against `raw_text` originals, fill gaps, and tag contradictions without choosing a side.
5. Dispatch Stage 4 organizer (`hubsol` or `hubneon`) to deduplicate into `topics/*.md`, mark superseded values with dates, preserve conflicts side by side, and write `README.md` index and ranked `RED-FLAGS.md`.
