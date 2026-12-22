"""合成五表快照与离线整期替换测试。"""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import config, period, period_writer, prepare, reader, service, verify
from agent.yongfeng.sheet_sync.models import SinterRow
from agent.yongfeng.sheet_sync.xlsx_reader import RawSheet, index_to_col_letters
from test_sheet_sync_prepare import _write_synthetic_xlsx

FIRST, SECOND = config.SHEET_MAPPINGS
P1, P2 = config.PERIOD_SHEETS.values()
NOTE = "统计方法说明"


def records(count=2, day=11, values=(1.5,) * 5):
    return [SinterRow(f"2026/12/{day}", f"06:{i:02}", "自产烧结矿", (1.5,) * 11 + values, i + 3)
            for i in range(count)]


def raw_sheet(name, rows, *, summary=True):
    raw = RawSheet(name, {}, borders={}, merges=frozenset({"T1:T2"}) if name == P2 else frozenset())
    raw.rows.update({1: period.HEADER.copy(), 2: period.SUBHEADER.copy()})
    for n, row in enumerate(rows, 3):
        raw.rows[n] = row.to_tsv_cells()
        for c in range(19):
            raw.borders[n, c] = dict.fromkeys(("top", "left", "right", "bottom"), ("thin", "7F7F7F"))
    if summary:
        raw.rows[len(rows)+5] = [*period.summary_cells(rows), *([None]*7)]
        for c in range(12):
            raw.borders[len(rows)+5, c] = dict.fromkeys(("top", "left", "right", "bottom"), ("thin", "7F7F7F"))
    for n, cells in raw.rows.items():
        for c, val in enumerate(cells):
            if val is not None and val != "":
                text = n <= 2 or (c % 2 == 0 if n == len(rows)+5 else c == 2)
                raw.cells[n, c] = ("text" if text else "n", val, None)
    if name == P2:
        raw.cells[1, 19] = ("text", "备注", None)
        raw.cells[8, 19] = ("text", "本列不得清空", None)
    return raw


def make_source(path, sources):
    sheets = {}
    for m in config.SHEET_MAPPINGS:
        raw = raw_sheet(m.source_sheet, sources[m.key])
        sheets[m.source_sheet] = [
            (n, [(index_to_col_letters(c), "inlineStr" if n < 3 or c < 3 and n < max(raw.rows)
                  or n == max(raw.rows) and not c % 2 else "", value)
                 for c, value in enumerate(cells) if value])
            for n, cells in raw.rows.items()]
    return _write_synthetic_xlsx(path, sheets)


@pytest.mark.parametrize("expected", [
    ("2.35", "0.18", "3.01", "2.79", "2.70", "3.08"),
    ("1.59", "0.36", "1.45", "2.42", "2.20", "1.53"),
])
def test_static_baseline_1204_1210(expected):
    rows = records(41, values=tuple(map(float, expected[1:])))
    for i, row in enumerate(rows):
        delta = ((i % 2) * 2 - 1) * 0.10 if i < 40 else 0
        rows[i] = replace(row, values=row.values[:11] + tuple(round(v + delta, 2) for v in row.values[11:]))
    assert period.summary_cells(rows)[1::2] == expected


def test_ignore_blanks_include_zero_and_round_after_overall_average():
    rows = [records(1, values=(0, 1, 1, 1, 1))[0], records(1, values=(0.01, None, 1.01, 1.01, 1.01))[0]]
    assert period.summary_cells(rows)[1::2] == ("0.80", "0.01", "1.00", "1.01", "1.01", "1.01")
    with pytest.raises(ValueError, match="没有有效"):
        period.summary_cells(rows[1:])


def test_source_rejects_unknown_formula():
    rows = records()
    raw = raw_sheet(FIRST.source_sheet, rows)
    raw.cells[7, 3] = ("n", None, ("AVERAGE(O:O)", ()))
    period.check_source_layout(raw, rows)
    raw.cells[7, 3] = ("n", None, ("SUM(O:O)", ()))
    with pytest.raises(ValueError, match="公式"):
        period.check_source_layout(raw, rows)


@pytest.mark.parametrize("name,count", [(P1, 37), (P2, 36)])
def test_period_plan_and_joint_audit(name, count):
    old = raw_sheet(name, records(41, day=10))
    rows = records(count)
    plan = period.plan_period(old, rows, 46)
    assert plan.end == count + 5 and plan.describe()["clear_range"] == "A3:S46"
    before = {s: RawSheet(s, {}) for s in verify.EXPECTED_TABS}
    before[name] = old
    after = deepcopy(before)
    after[name] = raw_sheet(name, rows)
    after[FIRST.target_sheet] = raw_sheet(FIRST.target_sheet, rows, summary=False)
    before[FIRST.target_sheet] = raw_sheet(FIRST.target_sheet, [], summary=False)
    appended = {FIRST.target_sheet: (3, rows)}
    verify.verify_snapshots(before, after, appended, replaced={name: plan})
    assert period.plan_period(after[name], rows, 46).action == "unchanged"
    for sheet, pos in [(name, (1, 0)), (name, (7, 19)), (name, (46, 0)), (name, (plan.end-1, 1)), (name, (4, 4)),
                       (name, (plan.end, 1)), (NOTE, (5, 1)), (SECOND.target_sheet, (4, 1))]:
        changed = deepcopy(after)
        changed[sheet].cells[pos] = ("n", "99", None)
        with pytest.raises(RuntimeError):
            verify.verify_snapshots(before, changed, appended, replaced={name: plan})
    after[name].borders[46, 2] = {"right": ("thin", "808080")}
    with pytest.raises(RuntimeError, match="框线"):
        verify.verify_snapshots(before, after, appended, replaced={name: plan})


@pytest.mark.parametrize("count,old_end,clear_end", [(0, 2, 7), (2, 4, 7), (10, 12, 12)])
def test_missing_summary_uses_only_nonempty_business_rows(count, old_end, clear_end):
    raw = raw_sheet(P2, records(count), summary=False)
    raw.cells[100, 19] = ("text", "备注", None)
    raw.borders[80, 18] = {"right": ("thin", "808080")}
    raw.rows[90] = [None] * 19
    plan = period.plan_period(raw, records(), 100)
    assert plan.action == "replace" and plan.old_end == old_end
    assert plan.describe()["clear_range"] == f"A3:S{clear_end}"
    assert verify.outside(raw.cells, plan.clear_end)[100, 19] == raw.cells[100, 19]


@pytest.mark.parametrize("issue", ["header", "formula", "merge", "note", "partial", "multiple"])
def test_rebuild_refuses_unrecognized_structure(issue):
    raw = raw_sheet(P1, records(), summary=issue == "multiple")
    if issue == "header":
        raw.rows[2][3] = "未知"
    elif issue == "formula":
        raw.cells[50, 18] = ("n", None, ("SUM(D3:D4)", ()))
    elif issue == "merge":
        raw = replace(raw, merges=frozenset({"S50:T50"}))
    elif issue == "note":
        raw.cells[20, 18] = ("text", "手工备注", None)
    elif issue == "partial":
        raw.rows[7] = [None, "1.50", *([None] * 17)]
    else:
        raw.rows[9] = raw.rows[7].copy()
    with pytest.raises(ValueError, match="旧汇总不唯一" if issue == "multiple" else None):
        period.plan_period(raw, records(), 100)


@pytest.mark.parametrize("name,count", [(P1, 28), (P2, 29)])
def test_summary_grid_width_and_spacers(name, count):
    rows = records(count)
    n = count + 5
    raw = raw_sheet(name, rows)
    for c in range(12):
        del raw.borders[n, c]
    plan = period.plan_period(raw, rows, n)
    assert plan.action == "style"
    assert period.detail_layout_matches(raw, n, n)
    before = {s: RawSheet(s, {}) for s in verify.EXPECTED_TABS}
    before[name] = raw
    new = raw_sheet(name, rows)
    new.borders[n, 12] = {"left": new.borders[n, 11].pop("right")}
    new.borders[n - 1, 3] = {"bottom": new.borders[n, 3].pop("top")}
    assert period.plan_period(new, rows, n).action == "unchanged"
    verify.verify_snapshots(before, {**before, name: new}, {}, replaced={name: plan})
    for pos, side in [((n, 4), "right"), ((n, 11), "bottom"), ((n, 12), "right"),
                      ((n - 1, 2), "left"), ((n - 2, 2), "bottom"), ((3, 3), "right")]:
        bad = deepcopy(new)
        bad.borders.setdefault(pos, {})[side] = ("thin", "000000") if pos[0] != 3 else ("thin", "808080")
        with pytest.raises(RuntimeError, match="框线"):
            verify.verify_snapshots(before, {**before, name: bad}, {}, replaced={name: plan})


def test_shared_edges_during_clear_and_period_export():
    old = raw_sheet(P2, records(5, day=10))
    rows = records(10)
    grey = ("thin", "808080")
    for col in range(19):
        old.borders[2, col] = dict.fromkeys(("top", "bottom", "left", "right"), grey)
    old.borders[16, 0] = {"top": grey}
    old.borders[3, 19] = {"left": grey, "right": grey}
    plan = period.plan_period(old, rows, 46)
    before = {s: RawSheet(s, {}) for s in verify.EXPECTED_TABS}
    before[P2] = old
    protected = {(2, col): dict.fromkeys(("top", "left", "right"), grey) for col in range(19)}
    protected[3, 19] = {"right": grey}
    cleared = {**before, P2: replace(old, borders=deepcopy(protected))}
    period_writer._check_cleared(before, cleared, plan, contents=False)
    after = {**before, P2: raw_sheet(P2, rows)}
    after[P2].borders.update(protected)
    # S3.right 迁移到 T3.left，与 R2.bottom 迁移到 R3.top 一起验收。
    del after[P2].borders[3, 18]["right"]
    after[P2].borders[3, 19]["left"] = ("thin", "7F7F7F")
    verify.verify_snapshots(before, after, {}, replaced={P2: plan})
    for pos, side in [((2, 0), "top"), ((2, 8), "right"), ((16, 0), "bottom"),
                      ((3, 19), "right"), ((2, 19), "left"), ((17, 0), "top"), ((4, 20), "left")]:
        for state in (after, cleared):
            changed = deepcopy(state)
            changed[P2].borders.setdefault(pos, {})[side] = ("thick", "000000")
            with pytest.raises(RuntimeError, match="框线"):
                if state is after:
                    verify.verify_snapshots(before, changed, {}, replaced={P2: plan})
                else:
                    period_writer._check_cleared(before, changed, plan, contents=False)
    after[P2].cells[3, 19] = ("text", "篡改", None)
    with pytest.raises(RuntimeError, match="计划外单元格"):
        verify.verify_snapshots(before, after, {}, replaced={P2: plan})


@pytest.mark.parametrize("scenario", ["noop", "partial", "concurrent", "changed_live", "unreadable", "residual"])
def test_delete_fallback_only_clears_verified_old_cells(scenario, tmp_path, monkeypatch):
    page = Mock(url=config.DOC_URL)
    old = raw_sheet(P2, records(41, day=10))
    plan = period.plan_period(old, records(11), 46)
    old.borders.clear()
    old.cells[3, 0] = ("n", "46360", None)
    old.cells[3, 1] = ("n", "0.255555555555556", None)
    before = {name: RawSheet(name, {}) for name in verify.EXPECTED_TABS}
    before[P2] = old
    current = deepcopy(before)
    if scenario == "partial":
        del current[P2].cells[3, 0]
        del current[P2].cells[8, 18]
    if scenario == "concurrent":
        current[P2].cells[43, 18] = ("text", "新增备注", None)
    probe = {"partial": "", "unreadable": None}.get(scenario, "2026/12/04")
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", Mock(return_value=probe))
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: P2)
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(reader, "select_address", Mock(side_effect=lambda p, ref: setattr(p, "selected", ref)))
    monkeypatch.setattr(verify, "wait_saved", Mock())
    monkeypatch.setattr(verify, "snapshot", Mock(side_effect=lambda *a: deepcopy(current)))
    editor = page.locator.return_value
    editor.evaluate.return_value = True
    positions = {f"{index_to_col_letters(c)}{r}": (r, c) for r, c in current[P2].cells if r >= 3 and c < 19}
    submitted = []

    def read(**kwargs):
        if scenario == "changed_live" and page.selected == "A3":
            return "2026/12/05"
        display = {"A3": "2026/12/04", "B3": "06:08:00", "D3": "1.5"}
        return display.get(page.selected, current[P2].cells[positions[page.selected]][1])

    def commit(key, **kwargs):
        assert key == "Enter"
        submitted.append(page.selected)
        if scenario != "residual" or page.selected != "L46":
            del current[P2].cells[positions[page.selected]]

    editor.inner_text.side_effect = read
    editor.press.side_effect = commit
    audit = Mock()
    with reader.period_scope(page, P2):
        if scenario in {"noop", "partial"}:
            period_writer._finish_delete(page, before, plan, tmp_path, audit)
            assert len(submitted) == (791 if scenario == "noop" else 789)
            assert set(submitted) == set(positions)
            assert current[P2].cells == verify.outside(old.cells, 46)
            assert all(c.args == ("",) for c in editor.fill.call_args_list)
            assert editor.fill.call_count == len(submitted)
            assert verify.wait_saved.call_count == 42
            assert audit.call_args_list[0].kwargs["count"] == len(submitted)
        else:
            with pytest.raises(RuntimeError):
                period_writer._finish_delete(page, before, plan, tmp_path, audit)
            if scenario != "residual":
                editor.fill.assert_not_called()
    reader.read_cell_via_formula_bar.assert_called_once_with(page, "A3")
    if submitted or scenario == "changed_live":
        reader._wait_sheet_idle.assert_called_once()
    page.keyboard.press.assert_not_called()


def test_no_wrong_sheet_or_unexpected_merge():
    raw = raw_sheet(P2, records())
    with pytest.raises(ValueError, match="合并"):
        period.plan_period(replace(raw, merges=frozenset({"S4:T4"})), records(), 100)
    with pytest.raises(ValueError):
        with reader.period_scope(SimpleNamespace(url=config.DOC_URL), NOTE):
            pytest.fail("只读表不能被授权")
    raw.cells[8, 18] = ("text", "人工备注", None)
    with pytest.raises(ValueError, match="额外"):
        period.plan_period(raw, records(), 100)


@pytest.fixture
def book(tmp_path, monkeypatch):
    sources = {FIRST.key: records(3), SECOND.key: records(2)}
    source = make_source(tmp_path / "source.xlsx", sources)
    page = SimpleNamespace(url=config.DOC_URL)
    remote = {m.target_sheet: raw_sheet(m.target_sheet, sources[m.key], summary=False)
              for m in config.SHEET_MAPPINGS}
    remote.update({s: raw_sheet(s, records(1, day=10)) for s in (P1, P2)})
    remote[NOTE] = RawSheet(NOTE, {})
    limits = {s: 6 for s in remote}
    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(verify, "check_document", lambda p: config.validate_doc_url(p.url))
    monkeypatch.setattr(verify, "snapshot", lambda p, directory: deepcopy(remote))
    monkeypatch.setattr(service.capacity, "detect_max_physical_row", lambda p, sheet, hint: limits[sheet])
    monkeypatch.setattr(verify, "require_empty", Mock())
    monkeypatch.setattr(service.writer, "write_batch", Mock())

    def find(p, sheet, *args, **kwargs):
        rows, last = prepare.extract_sinter_rows(remote[sheet])
        return last, rows[-1]

    def expand(p, sheet, required, **kw):
        old = limits[sheet]
        limits[sheet] = max(required, old)
        return {"after_max": limits[sheet], "expanded": required > old}

    def update(p, plan, before, directory, **kw):
        assert plan.sheet in {P1, P2} and plan.end <= limits[plan.sheet]
        remote[plan.sheet] = raw_sheet(plan.sheet, plan.rows)
        return {"borders": True}

    monkeypatch.setattr(reader, "find_live_last_row", find)
    monkeypatch.setattr(reader, "ensure_row_loaded", Mock(return_value=True))
    monkeypatch.setattr(service.capacity, "ensure_row_capacity", Mock(side_effect=expand))
    monkeypatch.setattr(period_writer, "replace_period", Mock(side_effect=update))
    return SimpleNamespace(remote=remote, sources=sources, limits=limits, update=update,
                           run=lambda **kw: service.run_sync(page, source, use_export=True, **kw))


def test_early_year_typo_does_not_block_four_sheets(book):
    rows = records(32, day=10)
    rows = [replace(row, date_str="2026/01/03") for row in rows]
    rows.extend([replace(rows[0], date_str="2026/01/04", time_str="22:28"),
                 replace(rows[0], date_str="2025/01/05", time_str="02:29")])
    rows.extend(records(8, day=10) + book.sources[SECOND.key])
    book.remote[SECOND.target_sheet] = raw_sheet(SECOND.target_sheet, rows, summary=False)
    book.limits[SECOND.target_sheet] = 100
    preview = book.run()
    assert preview["status"] == "preview" and preview["total_new"] == 0
    assert not preview["sheets"][1]["blockers"]
    # 早期的重复键依然要查，不能截断历史做去重。
    rows[1] = rows[0]
    book.remote[SECOND.target_sheet] = raw_sheet(SECOND.target_sheet, rows, summary=False)
    assert book.run(apply=True)["status"] == "blocked"
    period_writer.replace_period.assert_not_called()


@pytest.mark.parametrize("issue", ["tail", "overlap", "source"])
def test_inversion_still_blocks_all_sheets(book, issue, tmp_path):
    rows = book.sources[SECOND.key]
    if issue == "tail":
        history = records(3, day=10)
        history[0], history[1] = history[1], history[0]  # 末行仍为最大时间
    elif issue == "overlap":
        history = rows[::-1] + records(8, day=12)
    else:
        history = rows.copy()
        rows.reverse()
        make_source(tmp_path / "source.xlsx", book.sources)
    book.remote[SECOND.target_sheet] = raw_sheet(SECOND.target_sheet, history, summary=False)
    book.limits[SECOND.target_sheet] = 100
    result = book.run(apply=True)
    assert result["status"] == "blocked"
    expected = "来源时间倒序" if issue == "source" else "历史时间倒序"
    assert any(expected in reason for reason in result["sheets"][1]["blockers"])
    service.writer.write_batch.assert_not_called()
    period_writer.replace_period.assert_not_called()


def test_empty_and_unsummarized_periods_rebuild_once(book, monkeypatch):
    book.remote[P1] = raw_sheet(P1, [], summary=False)
    book.remote[P2] = raw_sheet(P2, records(8), summary=False)
    book.limits[P2] = 12
    detect = Mock(wraps=service.capacity.detect_max_physical_row)
    monkeypatch.setattr(service.capacity, "detect_max_physical_row", detect)
    preview = book.run()
    assert preview["status"] == "preview"
    assert [entry["clear_range"] for entry in preview["period_sheets"]] == ["A3:S8", "A3:S10"]
    assert any(call.args[1:] == (P1, 3) for call in detect.call_args_list)
    assert book.run(apply=True, expected_preview=preview)["status"] == "verified"
    assert book.run(apply=True)["status"] == "unchanged"
    assert period_writer.replace_period.call_count == 2
    service.writer.write_batch.assert_not_called()


def test_zero_main_updates_periods_and_rerun_no_changes(book):
    preview = book.run()
    assert preview["status"] == "preview" and preview["total_new"] == 0 and preview["period_changes"] == 2
    service.capacity.ensure_row_capacity.assert_not_called()
    result = book.run(apply=True, expected_preview=preview)
    assert result["status"] == "verified" and result["verified_rows"] == 0
    assert [entry["status"] for entry in result["period_sheets"]] == ["verified", "verified"]
    assert book.limits[P1] == 8 and book.limits[P2] == 7
    assert book.run(apply=True)["status"] == "unchanged"
    assert period_writer.replace_period.call_count == 2
    service.writer.write_batch.assert_not_called()


@pytest.mark.parametrize("issue", ["conflict", "reverse", "duplicate", "backfill", "period"])
def test_preflight_blocks_all_four(book, issue):
    rows = list(book.sources[SECOND.key])
    if issue == "conflict":
        rows[0] = replace(rows[0], values=(1.1,)*16)
    elif issue == "reverse":
        rows.reverse()
    elif issue == "duplicate":
        rows.insert(0, rows[0])
    elif issue == "backfill":
        rows.pop(0)
    else:
        book.remote[P2].cells[4, 7] = ("text", "人工备注", None)
    book.remote[FIRST.target_sheet] = raw_sheet(FIRST.target_sheet, records(1, day=10), summary=False)
    book.remote[SECOND.target_sheet] = raw_sheet(SECOND.target_sheet, rows, summary=False)
    assert book.run(apply=True)["status"] == "blocked"
    service.capacity.ensure_row_capacity.assert_not_called()
    service.writer.write_batch.assert_not_called()
    period_writer.replace_period.assert_not_called()


def test_truncated_second_master_stops_before_any_period_change(book):
    row = book.sources[SECOND.key][0]
    partial = replace(row, values=row.values[:3] + (None,) * 13)
    book.remote[SECOND.target_sheet] = raw_sheet(SECOND.target_sheet, [partial], summary=False)
    result = book.run(apply=True)
    assert result["status"] == "blocked" and result["period_changes"] == 2
    assert result["sheets"][1]["conflict_cells"][0]["columns"] == tuple("GHIJKLMNOPQRS")
    period_writer.replace_period.assert_not_called()
    service.capacity.ensure_row_capacity.assert_not_called()
    service.writer.write_batch.assert_not_called()


def test_changed_period_since_preview_blocks_all(book):
    preview = book.run()
    book.remote[P2].cells[3, 20] = ("text", "备注变化", None)
    assert book.run(apply=True, expected_preview=preview)["status"] == "blocked"
    period_writer.replace_period.assert_not_called()


def test_partial_period_failure_leaves_audit_and_skips_completed_sheet(book):
    def fail_second(p, plan, *args, **kw):
        if plan.sheet == P2:
            raise RuntimeError("无法确认清理结果")
        return book.update(p, plan, *args, **kw)

    period_writer.replace_period.side_effect = fail_second
    result = book.run(apply=True)
    assert result["status"] == "needs_review" and result["pending"]["sheet"] == P2
    period_writer.replace_period.side_effect = book.update
    result = book.run(apply=True)
    assert result["status"] == "verified" and result["period_sheets"][0]["action"] == "unchanged"


def test_four_sheet_abort_keeps_first_grid_and_blocks_partial_retry(book, monkeypatch):
    for m in config.SHEET_MAPPINGS:
        book.remote[m.target_sheet] = raw_sheet(m.target_sheet, records(1, day=10), summary=False)

    def append(p, name, start, rows, **kw):
        history, last = prepare.extract_sinter_rows(book.remote[name])
        assert start == last + 1
        if name == SECOND.target_sheet:
            service.formatting.apply_row_style.assert_called_once_with(p, FIRST.target_sheet, 4, 6)
            partial = replace(rows[0], values=rows[0].values[:3] + (None,) * 13)
            book.remote[name] = raw_sheet(name, history + [partial], summary=False)
            raise RuntimeError("G4 失焦")
        book.remote[name] = raw_sheet(name, history + list(rows), summary=False)
        return "cell"

    service.writer.write_batch.side_effect = append
    monkeypatch.setattr(verify, "refresh_and_verify", Mock())
    monkeypatch.setattr(verify, "verify_rows", Mock())
    monkeypatch.setattr(reader, "activate", Mock())
    monkeypatch.setattr(service.formatting, "apply_row_style", Mock(return_value={"borders": True}))
    result = book.run(apply=True)
    assert result["status"] == "needs_review" and result["error"] == "G4 失焦"
    assert result["styles"][0]["status"] == "checking"
    assert result["pending"]["sheet"] == SECOND.target_sheet
    service.writer.write_batch.reset_mock()
    assert book.run(apply=True)["status"] == "blocked"
    service.writer.write_batch.assert_not_called()
    period_writer.replace_period.assert_not_called()


def test_both_masters_and_periods_written_once_with_partial_overlap(book, monkeypatch):
    for m in config.SHEET_MAPPINGS:
        book.remote[m.target_sheet] = raw_sheet(m.target_sheet, book.sources[m.key][:1], summary=False)

    def append(p, name, start, rows, **kw):
        history, last = prepare.extract_sinter_rows(book.remote[name])
        assert start == last + 1
        book.remote[name] = raw_sheet(name, history + list(rows), summary=False)
        return "cell"

    snap = Mock(wraps=verify.snapshot)
    monkeypatch.setattr(verify, "snapshot", snap)
    service.writer.write_batch.side_effect = append
    monkeypatch.setattr(verify, "refresh_and_verify", Mock())
    monkeypatch.setattr(verify, "verify_rows", Mock())
    monkeypatch.setattr(reader, "activate", Mock())
    monkeypatch.setattr(service.formatting, "apply_row_style", Mock(return_value={"borders": True}))
    result = book.run(apply=True)
    assert result["status"] == "verified", result
    assert result["total_duplicates"] == 2 and result["verified_rows"] == 3
    assert [len(c.args[1].rows) for c in period_writer.replace_period.call_args_list] == [3, 2]
    assert snap.call_count == 2
    verify.refresh_and_verify.assert_not_called()
    assert book.run(apply=True)["status"] == "unchanged"
    assert period_writer.replace_period.call_count == 2


@pytest.mark.parametrize("scenario", [
    "replace", "empty", "style", "wrong_range", "missing_menu", "bad_focus", "partial_summary", "summary_timeout",
])
def test_real_period_writer_guards_and_bounds(monkeypatch, tmp_path, scenario):
    sheet = P2
    page = Mock(url=config.DOC_URL)
    page.evaluate.return_value = scenario != "bad_focus"
    source = records(2)
    old = raw_sheet(sheet, source if scenario == "style" else records(5, day=10))
    if scenario == "empty":
        old = raw_sheet(sheet, [], summary=False)
    if scenario != "empty":
        old.borders[5, 0] = {"right": ("thin", "808080")}
    plan = period.plan_period(old, source, 46)
    before = {s: RawSheet(s, {}) for s in verify.EXPECTED_TABS}
    before[sheet] = old
    no_lines = {**before, sheet: replace(old, borders={})}
    if scenario == "wrong_range":
        no_lines = deepcopy(no_lines)
        del no_lines[sheet].cells[8, 19]
    blank = replace(old, borders={}, cells=verify.outside(old.cells, plan.clear_end))
    written = raw_sheet(sheet, source)
    if scenario == "partial_summary":
        del written.cells[7, 11]
    snapshots = [no_lines, {**before, sheet: blank}, {**before, sheet: written}]
    if scenario == "empty":
        snapshots.pop(1)
    monkeypatch.setattr(verify, "snapshot", Mock(side_effect=snapshots))
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: sheet)
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", Mock(return_value=""))
    fmt = service.formatting
    monkeypatch.setattr(fmt, "select_range", Mock())
    monkeypatch.setattr(fmt, "current_selection", lambda p: "A3")
    monkeypatch.setattr(fmt, "_click_in_viewport", Mock())
    monkeypatch.setattr(fmt, "_wait_visible_item", Mock(return_value=None if scenario == "missing_menu" else Mock()))
    monkeypatch.setattr(fmt, "_optional_menu", Mock())
    monkeypatch.setattr(fmt, "apply_row_style", Mock())
    monkeypatch.setattr(fmt, "_apply_grey_borders", Mock())
    for method in ("wait_saved", "verify_rows", "require_empty"):
        monkeypatch.setattr(verify, method, Mock())
    monkeypatch.setattr(service.writer, "write_batch", Mock(return_value="cell"))
    monkeypatch.setattr(service.writer, "_write_cell", Mock())
    if scenario == "summary_timeout":
        verify.wait_saved.side_effect = [None, None, TimeoutError("汇总保存超时")]
    steps = []

    def execute():
        with reader.period_scope(page, sheet):
            period_writer.replace_period(page, plan, before, tmp_path, method="auto", batch_size=10,
                                         checkpoint=lambda stage, **kw: steps.append(stage))

    if scenario in {"partial_summary", "summary_timeout"}:
        with pytest.raises((RuntimeError, TimeoutError), match="汇总"):
            execute()
        fmt.apply_row_style.assert_not_called()
        assert service.writer._write_cell.call_count == 12
        page.keyboard.press.assert_called_once_with("Delete")
        assert steps[-1] == ("summary" if scenario == "summary_timeout" else "verify_data")
    elif scenario in {"wrong_range", "missing_menu", "bad_focus"}:
        with pytest.raises(RuntimeError):
            execute()
        assert "Delete" not in [c.args[0] for c in page.keyboard.press.call_args_list]
        service.writer.write_batch.assert_not_called()
    else:
        execute()
        assert all(c.args[1] == f"A3:S{plan.clear_end}" for c in fmt.select_range.call_args_list[:-1])
        assert fmt.select_range.call_args.args == (page, "A7:L7")
        fmt._apply_grey_borders.assert_called_once_with(page, sheet, "A7:L7")
        fmt.apply_row_style.assert_called_once_with(page, sheet, 3, 4)
        if scenario in {"replace", "empty"}:
            cleaning = [] if scenario == "empty" else ["clear_borders", "clear_contents"]
            assert verify.wait_saved.call_count == len(cleaning) + 2  # 每个清理步骤、汇总内容及框线各一次
            assert steps == cleaning + ["details", "summary", "verify_data", "style"]
            assert reader.select_address.call_args_list[0].args == (page, f"B{plan.clear_end}")
            if scenario == "empty":
                page.keyboard.press.assert_not_called()
            else:
                page.keyboard.press.assert_called_once_with("Delete")
            assert service.writer.write_batch.call_args.args[2:] == (3, tuple(source))
            calls = service.writer._write_cell.call_args_list
            assert [c.args[2] for c in calls] == [f"{col}7" for col in "ABCDEFGHIJKL"]
            assert [c.args[3] for c in calls] == list(period.summary_cells(source))
        else:
            page.keyboard.press.assert_not_called()
            service.writer.write_batch.assert_not_called()
    with pytest.raises(ValueError, match="非白名单"):
        reader.require_active(page, sheet)
