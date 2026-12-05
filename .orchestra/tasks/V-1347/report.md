# V-1347 — incremental AX snapshot benchmark

Synthetic offline replay of a tender dashboard, not a live site capture: 24 initial
rows with stable button refs, a region dropdown (selecting North removes two rows),
a review dialog, and a submit confirmation. The five workflow snapshots are followed
by one unchanged poll. Default tracker limits: 6,000 Unicode characters total,
200 per line. All measurements use the actual compressor output.

## Reproduction

From the checkout root, after the pinned uv setup, run the Python block below
with `UV_OFFLINE=1 uv run --frozen python -`. Estimated tokens are
`ceil(UTF-8 bytes / 4)` per response, summed across responses for the total;
this is a heuristic, not model/tokenizer billing. Savings in the table are based
on UTF-8 bytes; the API's `savings_pct` instead uses Unicode characters.

```python
import re
import runpy

from app.browser_snapshot_delta import BrowserSnapshotTracker

fixture = runpy.run_path("tests/test_browser_snapshot_delta_v1347.py")
snapshots, _ = fixture["_workflow"]()
tracker = BrowserSnapshotTracker()
steps = ("Load dashboard", "Open filter", "Select North", "Open review",
         "Submit bid", "Unchanged poll")
expected = (
    {"e1", "e2", "e3", "e4"} | {f"e{i}" for i in range(20, 44)},
    {"e4", "e5", "e6", "e7"}, {"e4"}, {"e50", "e51", "e52"}, set(), set(),
)

def refs(text):
    return set(re.findall(r"(?:\[ref=|@)(e\d+)\b", text))

total_raw = total_out = total_raw_tokens = total_out_tokens = 0
for step, snapshot, wanted in zip(steps, snapshots, expected, strict=True):
    result = tracker.update(snapshot, url=fixture["_TENDER_URL"])
    if result.mode == "full":
        live = result.text
    else:
        live = "\n".join(line for line in result.text.splitlines()
                         if line.startswith(("+ ", "> ")))
    assert refs(live) == wanted
    assert result.preserved_refs_count == len(wanted)
    assert not result.truncated
    assert result.output_chars <= 6000
    assert all(len(line) <= 200 for line in result.text.splitlines())
    raw, out = len(snapshot.encode("utf-8")), len(result.text.encode("utf-8"))
    raw_tokens, out_tokens = (raw + 3) // 4, (out + 3) // 4
    total_raw += raw
    total_out += out
    total_raw_tokens += raw_tokens
    total_out_tokens += out_tokens
    print(f"| {step} | {result.mode} | {raw:,} → {out:,} | "
          f"{raw_tokens:,} → {out_tokens:,} | {100 * (1 - out / raw):.2f}% | "
          f"{len(wanted)}/{len(wanted)} ({len(refs(snapshot))} live on page) |")

print(f"| **Total** | — | **{total_raw:,} → {total_out:,}** | "
      f"**{total_raw_tokens:,} → {total_out_tokens:,}** | "
      f"**{100 * (1 - total_out / total_raw):.2f}%** | — |")
```

## Measured output

Live ref counts are shown as retained / expected for the **emitted current
lines**, not as a fraction of the full current page. Unchanged refs already in
the reader's history and old refs on deletion lines are not counted.

| Step | Mode | UTF-8 bytes | Estimated tokens | Byte savings | Current refs |
|---|---|---:|---:|---:|---|
| Load dashboard | full | 4,234 → 4,234 | 1,059 → 1,059 | 0.00% | 28/28 (28 live on page) |
| Open filter | delta | 4,350 → 272 | 1,088 → 68 | 93.75% | 4/4 (31 live on page) |
| Select North | delta | 3,914 → 702 | 979 → 176 | 82.06% | 1/1 (26 live on page) |
| Open review | delta | 4,076 → 189 | 1,019 → 48 | 95.36% | 3/3 (29 live on page) |
| Submit bid | delta | 3,950 → 227 | 988 → 57 | 94.25% | 0/0 (26 live on page) |
| Unchanged poll | unchanged | 3,950 → 11 | 988 → 3 | 99.72% | 0/0 (26 live on page) |
| **Total** | — | **24,474 → 5,635** | **6,121 → 1,411** | **76.98%** | — |

After the initial load, savings were **93.08%** (20,240 → 1,401 bytes).
No ref expected in the current output was lost. The fixture did not require
truncation; tests separately cover leading/trailing refs under clipping, a new
ref beyond a previous full-output cutoff, and exact omission counts.

## Verification and limits

- Broker `uv 0.11.28`; `uv sync --frozen --group dev` installed the locked
  environment in the worker's default `.venv`.
- `UV_OFFLINE=1 uv run --frozen python -m pytest tests/test_browser_snapshot_delta_v1347.py -q`:
  `18 passed in 0.02s`; no skips.
- Bare `.venv/bin/pytest tests/test_browser_snapshot_delta_v1347.py -q` in
  the sparse checkout initially failed collection with
  `ModuleNotFoundError: No module named 'app'`. With the checkout root added
  via `PYTHONPATH="$PWD"`, the same executable reported `18 passed in 0.03s`.
  No import workarounds were added to the test or module.
- A separate seeded smoke run passed 3,000 randomized checks of both budgets,
  output length metadata, and the absence of invented current-side refs.
- Imported module:
  `/home/<hub-user>/orchestra-ws/vmi3407579/hub-d45cf60853164746/app/browser_snapshot_delta.py`.
- Ref IDs are browser-issued and may expire; the helper does not promise that
  a ref from an earlier output is still valid. Each tracker is for one tab.
  Pass the URL or `url_changed=True` on navigation (including known same-URL
  reloads). Reset when history is lost. No browser callers were changed or
  exercised. If the full cap cuts off a whole line, its refs are omitted with
  that line; an emitted ref token is never partially cut. Output limits count
  Unicode characters, not bytes, and do not bound input size or diff runtime.
