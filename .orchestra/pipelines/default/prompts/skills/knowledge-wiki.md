---
name: knowledge-wiki
description: Compile large multi-document bundles (tenders, due diligence, legal/product docs, client KBs) into a read-only Markdown wiki with source citations, preserved conflicts, superseded history, and ranked red flags using Orchestra wf_run on zero-API-cost models.
---

# Knowledge Wiki Compiler (`wf_run`)

Use this 4-phase pattern when working with a **large, mostly static document set** (`>= 5` files or `>= 500 KB` of PDF/DOCX/XLSX/PPTX/EML) that will be queried repeatedly or audited for cross-document contradictions (e.g., Seedon tender packages, client due diligence, product/legal knowledge bases).

Skip it for small or one-off document reads where direct inspection is faster.

## Non-Negotiable Fact Integrity Rules
1. **Exact provenance:** every fact carries `[doc_id §section/page]`.
2. **Supersede, never erase:** when a newer document updates a value, keep the old entry marked `superseded (YYYY-MM-DD → <new_ref>)`.
3. **Preserve conflicts:** when two authoritative documents disagree (e.g., contract vs. specification, report vs. table), record **both** versions side by side with exact citations—never average figures or pick one silently.
4. **Read-only query layer:** once compiled, answer questions from the Markdown wiki (`README.md` + topic files + `RED-FLAGS.md`) using cheap/fast models (`gpt-6-luna` / `free` / `hubhydrogen`), dropping back to raw docs only for unindexed edge cases.

## Pipeline (Zero-API-Cost Orchestra Stack)

### Stage 0 — Deterministic Conversion (0 LLM tokens)
Convert raw PDF, DOCX, XLSX, PPTX, EML into UTF-8 Markdown/text shards under `<work_dir>/raw_text/` with deterministic `doc_id` filenames and page/sheet markers (`unpack_tender_docs.py`, `pdftotext`, `openpyxl`, `python-docx`). Split into balanced batches (`batches.json`).

### Stage 1 — Extractors (`wf_run` parallel `items` batch · `gpt-6-luna` or `free`)
- One batch per parallel task.
- Extract structured atomic facts (`claim`, `value`, `date`, `source_ref`), `open_questions[]`, and candidate `red_flags[]` into `<work_dir>/shards/<batch_id>.md`.

### Stage 2 — Resolver (`1` focused stage · `gpt-6.2-sol` or `hubsol`)
- Read aggregated `open_questions[]`, select the **top 10** highest-impact ambiguities, inspect the exact referenced raw excerpts, and write `<work_dir>/resolved.md`.

### Stage 3 — Analyzers (`wf_run` parallel `items` batch · `gpt-6-luna` or `free`)
- One batch per parallel task.
- Cross-check Stage 1 shards against the original converted texts: verify numbers/dates/obligations, fill missed requirements, and explicitly flag any contradictions (`CONFLICT: docA says X vs docB says Y`).

### Stage 4 — Organizer (`1` pass · `gpt-6.2-sol` or `hubsol`)
- Merge duplicates into clean topic files under `<wiki_dir>/topics/*.md`.
- Mark outdated facts `superseded` (never delete).
- Keep all unresolved conflicts side by side with citations.
- Generate `<wiki_dir>/README.md` (compact topic index with search terms) and `<wiki_dir>/RED-FLAGS.md` (ranked P0/P1/P2 risks with citations).

## `wf_run` Skeleton
```json
{
  "workflow": "knowledge_wiki_build",
  "stages": [
    {
      "id": "extractors",
      "mode": "items",
      "model": "gpt-6-luna",
      "items_from": "batches.json",
      "prompt": "Extract atomic facts with [doc_id §page], open_questions, and candidate red_flags. Never average conflicting values."
    },
    {
      "id": "resolver",
      "depends_on": ["extractors"],
      "model": "gpt-6.2-sol",
      "prompt": "Resolve the top 10 highest-impact open_questions against raw_text excerpts; preserve unresolved conflicts verbatim."
    },
    {
      "id": "analyzers",
      "depends_on": ["resolver"],
      "mode": "items",
      "model": "gpt-6-luna",
      "items_from": "batches.json",
      "prompt": "Verify extracted shards against raw_text originals, fill gaps, and tag contradictions without choosing a side."
    },
    {
      "id": "organizer",
      "depends_on": ["analyzers"],
      "model": "gpt-6.2-sol",
      "prompt": "Deduplicate into topics/*.md, mark superseded values with dates, preserve conflicts side by side, write README.md index and ranked RED-FLAGS.md."
    }
  ]
}
```
