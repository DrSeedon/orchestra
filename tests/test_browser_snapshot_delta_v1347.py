import re

import pytest

from app.browser_snapshot_delta import BrowserSnapshotTracker, compute_snapshot_delta

_TENDER_URL = "https://tenders.example/dashboard"


def _workflow():
    """Deterministic, synthetic AX output for a tender operations dashboard."""
    table_header = [
        '- table "Active tenders"',
        '  - row "ID Title Region Deadline Status Actions"',
    ]
    rows = []
    trades = ("HVAC maintenance", "Office cleaning", "Roof inspection", "Electrical repairs")
    for row in range(24):
        tender_id = 1042 + row
        trade = trades[row % len(trades)]
        region = "South" if row in (9, 17) else "North"
        rows.append(
            [
                f'  - row "T-{tender_id} {trade}"',
                f'    - cell "T-{tender_id} · {trade}"',
                f'    - cell "{region} district · 2026-12-{row + 6:02d} · Open"',
                f'    - button "Review T-{tender_id}" [ref=e{row + 20}]',
            ]
        )

    def snapshot(*, menu=False, selected=False, modal=False, notes=False, submitted=False):
        lines = [
            '- heading "Tender operations"',
            '- navigation "Workspace"',
            '  - link "Active tenders" [ref=e1]',
            '  - link "Submitted bids" [ref=e2]',
            '- group "Tender filters"',
            '  - searchbox "Search by title or ID" [ref=e3]',
            f'  - button "Region: {"North" if selected else "All"}"'
            f' [expanded={str(menu).lower()}] [ref=e4]',
        ]
        if menu:
            lines.extend(
                [
                    '  - listbox "Region"',
                    '    - option "All regions" [ref=e5]',
                    '    - option "North" [ref=e6]',
                    '    - option "South" [ref=e7]',
                ]
            )
        lines.extend(table_header)
        for index, row_lines in enumerate(rows):
            if not selected or index not in (9, 17):
                lines.extend(row_lines)
        if modal:
            lines.extend(
                [
                    '- dialog "Review tender T-1042"',
                    '  - heading "Confirm bid details"',
                    '  - textbox "Reviewer note" [ref=e50]: '
                    + ('"Legal review complete"' if notes else '""'),
                    '  - button "Cancel" @e51',
                    '  - button "Submit bid" @e52',
                ]
            )
        if submitted:
            lines.append('- status "Bid for T-1042 submitted"')
        return "\n".join(lines)

    submitted = snapshot(selected=True, submitted=True)
    return (
        snapshot(),
        snapshot(menu=True),
        snapshot(selected=True),
        snapshot(selected=True, modal=True),
        submitted,
        submitted,
    ), snapshot(selected=True, modal=True, notes=True)


def test_initial_full_and_metrics():
    raw = '- heading "Заявки"\n- button "Open" [ref=e12]\n- link "Home" @e13'
    result = compute_snapshot_delta(None, raw)
    assert result.mode == "full"
    assert result.text == raw
    assert result.raw_chars == result.output_chars == len(raw)
    assert result.savings_pct == 0
    assert result.preserved_refs_count == 2
    assert not result.truncated


def test_exact_and_normalized_unchanged():
    (raw, *_), _ = _workflow()
    for before in (raw, "\r\n" + "\r\n".join(line + "  " for line in raw.splitlines())):
        result = compute_snapshot_delta(before, raw)
        assert result.mode == "unchanged"
        assert result.text == "[unchanged]"
        assert result.savings_pct > 99
        assert result.preserved_refs_count == 0
        assert not result.truncated


def test_filter_open_select_and_modal_delta():
    (load, open_filter, select, modal, submitted, _), _ = _workflow()
    opened = compute_snapshot_delta(load, open_filter)
    assert opened.mode == "delta"
    assert '> - group "Tender filters"' in opened.text
    assert '-   - button "Region: All" [expanded=false] [ref=e4]' in opened.text
    assert '+     - option "North" [ref=e6]' in opened.text
    assert "Review T-1042" not in opened.text
    assert opened.preserved_refs_count == 4

    selected = compute_snapshot_delta(open_filter, select)
    assert selected.mode == "delta"
    assert '+   - button "Region: North" [expanded=false] [ref=e4]' in selected.text
    assert '-     - option "North" [ref=e6]' in selected.text
    assert '-     - button "Review T-1051" [ref=e29]' in selected.text
    assert "+     - option" not in selected.text
    assert selected.preserved_refs_count == 1

    dialog = compute_snapshot_delta(select, modal)
    assert dialog.mode == "delta"
    assert '+ - dialog "Review tender T-1042"' in dialog.text
    assert '+   - button "Submit bid" @e52' in dialog.text
    assert dialog.preserved_refs_count == 3

    submit = compute_snapshot_delta(modal, submitted)
    assert submit.mode == "delta"
    assert '+ - status "Bid for T-1042 submitted"' in submit.text
    assert '-   - button "Submit bid" @e52' in submit.text
    assert submit.preserved_refs_count == 0


def test_form_value_delta_keeps_parent_and_exact_ref():
    (_, _, _, modal, *_), notes = _workflow()
    result = compute_snapshot_delta(modal, notes)
    assert result.mode == "delta"
    assert '> - dialog "Review tender T-1042"' in result.text
    assert '-   - textbox "Reviewer note" [ref=e50]: ""' in result.text
    assert '+   - textbox "Reviewer note" [ref=e50]: "Legal review complete"' in result.text
    assert "Submit bid" not in result.text
    assert result.preserved_refs_count == 1


def test_removal_context_and_duplicate_lines():
    old = (
        '- group "First"\n  - button "Open" [ref=e1]\n'
        '- group "Second"\n  - button "Open" [ref=e1]\n' + "padding\n" * 50
    )
    new = old.replace('- group "Second"\n  - button "Open" [ref=e1]', '- group "Second"')
    result = compute_snapshot_delta(old, new)
    assert result.mode == "delta"
    assert result.text.startswith('@@ -3,1 +3,0 @@\n< - group "Second"\n- ')
    assert result.preserved_refs_count == 0


def test_navigation_forces_full_even_when_text_is_identical():
    (raw, *_), _ = _workflow()
    result = compute_snapshot_delta(raw, raw, url_changed=True)
    assert result.mode == "full"
    assert result.text == raw


@pytest.mark.parametrize("leading", [False, True])
def test_long_lines_retain_all_refs_in_full_and_delta(leading):
    refs = "@e12 [ref=e1234] [ref=toolbar-submit]"
    label = '- button "' + "Long label " * 50 + '"'
    long_line = f"{refs} {label}" if leading else f"{label} {refs}"
    (raw, *_), _ = _workflow()
    new = raw + "\n" + long_line
    full = compute_snapshot_delta(None, new)
    delta = compute_snapshot_delta(raw, new)
    assert [full.mode, delta.mode] == ["full", "delta"]
    for result, count in ((full, 31), (delta, 3)):
        line = result.text.splitlines()[-1]
        assert len(line) <= 200
        assert all(token in line for token in refs.split())
        assert '- button "Long label' in line
        if leading:
            assert line.removeprefix("+ ").startswith(refs)
        assert result.preserved_refs_count == count
        assert result.truncated


def test_truncation_does_not_invent_ref_from_partial_label():
    result = compute_snapshot_delta(None, "label @e123owner extended", max_line_chars=12)
    assert result.preserved_refs_count == 0
    assert "@e" not in result.text


def test_full_cap_and_exact_omission_count():
    raw = "\n".join(f'- button "Детали {i:03d} {"x" * 64}" [ref=e{i}]' for i in range(150))
    result = compute_snapshot_delta(None, raw)
    rendered = result.text.splitlines()
    kept = rendered[:-1]
    assert result.truncated
    assert 5900 <= result.output_chars == len(result.text) <= 6000
    assert len(result.text.encode()) > 6000  # cap is characters, not bytes
    assert kept == raw.splitlines()[: len(kept)]
    assert rendered[-1] == f"[… {150 - len(kept)} lines omitted]"
    assert result.preserved_refs_count == len(kept)
    unchanged = compute_snapshot_delta(raw, raw, max_chars=1)
    assert unchanged.mode == "unchanged" and unchanged.text == "="


def test_indivisible_refs_and_tiny_budgets():
    raw = "long label [ref=unfit]\nbutton @e12"
    result = compute_snapshot_delta(None, raw, max_line_chars=10)
    assert result.text == "butt… @e12\n…1"
    assert result.preserved_refs_count == 1
    assert result.truncated
    tiny = compute_snapshot_delta(None, raw, max_chars=1)
    assert tiny.text == "2"
    assert tiny.truncated and not tiny.preserved_refs_count
    assert compute_snapshot_delta(None, raw, max_chars=0).text == ""
    single = compute_snapshot_delta(None, "label " * 100 + "[ref=e12]", max_chars=20)
    assert single.output_chars == 20 and single.text.endswith("[ref=e12]")
    assert single.truncated and single.preserved_refs_count == 1
    with pytest.raises(ValueError, match="non-negative"):
        compute_snapshot_delta(None, raw, max_line_chars=-1)


def test_high_churn_uses_full_and_drops_stale_refs():
    old = "\n".join(f'- button "Old {i}" [ref=e{i}]' for i in range(80))
    new = "\n".join(f'- link "New {i}" @e{i + 100}' for i in range(80))
    result = compute_snapshot_delta(old, new)
    assert result.mode == "full"
    assert result.text == new
    assert result.preserved_refs_count == 80
    assert not result.truncated


@pytest.mark.parametrize(("base_size", "mode"), [(25, "full"), (26, "full"), (27, "delta")])
def test_delta_must_be_strictly_under_three_quarters_of_full(base_size, mode):
    base = "x" * base_size
    # Insertion delta is 27 chars. At base_size=26 the full is 36 chars.
    result = compute_snapshot_delta(base, base + "\n" + "y" * 9)
    assert result.mode == mode


def test_single_edit_in_repetitive_table():
    body = '  - cell "Pending"\n' * 1000
    old = '- table "Queue"\n' + body + '  - cell "Waiting"\n' + body
    new = old.replace('"Waiting"', '"Ready"')
    result = compute_snapshot_delta(old, new)
    assert result.mode == "delta"
    assert result.text.startswith('@@ -1001,1 +1001,1 @@\n> - table "Queue"')
    assert "Pending" not in result.text


def test_tracker_multistep_navigation_and_reset():
    snapshots, _ = _workflow()
    tracker = BrowserSnapshotTracker()
    results = [tracker.update(text, url=_TENDER_URL) for text in snapshots]
    assert [r.mode for r in results] == [
        "full", "delta", "delta", "delta", "delta", "unchanged",
    ]
    assert tracker.update(snapshots[-1], url=_TENDER_URL + "/archive").mode == "full"
    assert tracker.update(snapshots[-1]).mode == "unchanged"
    assert tracker.update(snapshots[-1], url_changed=True).mode == "full"
    tracker.reset()
    assert tracker.update(snapshots[-1]).mode == "full"


def test_tracker_stores_unabridged_snapshots_and_recovers_new_ref_beyond_cap():
    raw = "\n".join(f'- button "Tender {i}" [ref=e{i}]' for i in range(250))
    tracker = BrowserSnapshotTracker(max_chars=500, max_line_chars=80)
    first = tracker.update(raw)
    assert first.truncated and "[ref=e249]" not in first.text
    changed = raw + '\n- button "New tender" [ref=e290]'
    delta = tracker.update(changed)
    assert delta.mode == "delta" and not delta.truncated
    assert delta.text.endswith('+ - button "New tender" [ref=e290]')
    assert delta.preserved_refs_count == 1
    assert tracker.update(changed).mode == "unchanged"
    assert tracker.update(raw, url_changed=True) == first
    assert re.search(r"\d+ lines omitted", first.text)
