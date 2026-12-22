from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import reader, verify
from agent.yongfeng.sheet_sync.config import SHEET_MAPPINGS
from agent.yongfeng.sheet_sync.models import SinterRow
from agent.yongfeng.sheet_sync.xlsx_reader import RawSheet

ROW = SinterRow("2026/12/11", "06:08", "自产烧结矿", (1.0,) * 16, 3)
SHEET = SHEET_MAPPINGS[0].target_sheet


@pytest.mark.parametrize("value,expected", [
    ("1.015", True), ("1.0151", False), ("NaN", False), ("", False),
])
def test_whole_row_match(value, expected):
    cells = ["2026-12-11", "06:08:00"] + ROW.to_tsv_cells()[2:]
    cells[-1] = value
    assert reader.matches_expected_row(cells, ROW) is expected
    assert not reader.matches_expected_row(cells[:-1], ROW)


def test_empty_guard_includes_unprobed_columns(monkeypatch):
    monkeypatch.setattr(verify, "read_block", lambda *a: [[""]*7 + ["1"] + [""]*11])
    with pytest.raises(RuntimeError):
        verify.require_empty(None, SHEET, 3, 1)


def test_snapshot_protects_other_sheets():
    before = {n: RawSheet(n, {}) for n in verify.EXPECTED_TABS}
    after = {n: RawSheet(n, {}) for n in verify.EXPECTED_TABS}
    after[SHEET].rows[3] = ROW.to_tsv_cells()
    after[SHEET].cells[3, 0] = ("n", "46367", None)
    additions = {SHEET: (3, [ROW])}
    verify.verify_snapshots(before, after, additions)
    for sheet in verify.READONLY_SHEETS:
        after[sheet].cells[2, 25] = ("n", None, "A1")
        with pytest.raises(RuntimeError):
            verify.verify_snapshots(before, after, additions)
        after[sheet].cells.clear()
    after[SHEET].cells[3, 0] = ("text", ROW.date_str, None)
    with pytest.raises(RuntimeError):
        verify.verify_snapshots(before, after, additions)


def test_checked_history_rejects_merges_and_remote_holes():
    raw = RawSheet(SHEET, {3: ROW.to_tsv_cells()})
    assert verify.checked_history(raw, 3, ROW, 1) == [ROW]
    with pytest.raises(ValueError):
        verify.checked_history(RawSheet(SHEET, raw.rows, merges={"A4:A5"}), 3, ROW, 1)
    raw.cells[99, 0] = ("n", None, "B99")
    with pytest.raises(ValueError):
        verify.checked_history(raw, 3, ROW, 1)


def test_save_timeout_and_refresh_checks(monkeypatch):
    with pytest.raises(TimeoutError):
        verify.wait_saved(None, SHEET, timeout=0)
    page = Mock(url=reader.DOC_URL)
    for name in ("require_active", "activate"):
        monkeypatch.setattr(reader, name, Mock())
    for name in ("wait_for_sheet_ready", "check_document", "verify_rows", "require_empty"):
        monkeypatch.setattr(verify, name, Mock())
    verify.refresh_and_verify(page, SHEET, 4, [ROW]*10)
    assert [c.args[2] for c in verify.verify_rows.call_args_list] == [4, 13]
    verify.require_empty.assert_called_with(page, SHEET, 14, 1)


def test_save_reports_offline_or_login_failure(monkeypatch):
    monkeypatch.setattr(reader, "require_active", Mock())
    page = Mock()
    monkeypatch.setattr(verify, "is_login_required", lambda p: True)
    with pytest.raises(RuntimeError, match="登录"):
        verify.wait_saved(page, SHEET)
    monkeypatch.setattr(verify, "is_login_required", lambda p: False)
    page.get_by_text.return_value.all.return_value = [Mock(is_visible=lambda: False), Mock(is_visible=lambda: True)]
    with pytest.raises(RuntimeError, match="云端"):
        verify.wait_saved(page, SHEET)


def test_busy_for_35_seconds_then_stable(monkeypatch):
    clock = Mock()
    clock.monotonic.side_effect = range(200)
    monkeypatch.setattr(verify, "time", clock)
    monkeypatch.setattr(reader, "require_active", Mock())
    monkeypatch.setattr(verify, "is_login_required", lambda p: False)
    busy = Mock()
    busy.is_visible.side_effect = [True] * 35 + [False, False]
    page = Mock()
    page.get_by_text.side_effect = lambda regex: Mock(all=lambda: [busy] if "正在保存" in regex.pattern else [])
    verify.wait_saved(page, SHEET)
    assert busy.is_visible.call_count == 37


def test_uncached_formula_also_blocks_target():
    sheet = RawSheet(SHEET, {3: ROW.to_tsv_cells()}, cells={(4, 15): ("n", None, ("A1", ()))})
    with pytest.raises(ValueError):
        verify.checked_history(sheet, 3, ROW, 1)


def test_empty_numeric_value_is_not_zero():
    row = SinterRow(ROW.date_str, ROW.time_str, ROW.material, (None,) + (1.0,) * 15)
    cells = row.to_tsv_cells()
    cells[3] = None
    assert reader.matches_expected_row(cells, row)
    cells[3] = "0"
    assert not reader.matches_expected_row(cells, row)


@pytest.fixture
def exporting(monkeypatch):
    page = Mock(url=reader.DOC_URL)
    monkeypatch.setattr(verify, "check_document", Mock(side_effect=lambda p: reader.validate_doc_url(p.url)))
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(reader, "export_sheet_xlsx", Mock())
    monkeypatch.setattr(verify, "read_xlsx_sheets", Mock(return_value=dict.fromkeys(verify.EXPECTED_TABS)))
    return page


def test_snapshot_retries_export_only(exporting, tmp_path):
    path = tmp_path / "retry_2" / "export.xlsx"
    reader.export_sheet_xlsx.side_effect = [None, TimeoutError(), path]
    assert set(verify.snapshot(exporting, tmp_path)) == verify.EXPECTED_TABS
    assert reader._wait_sheet_idle.call_count == 3
    assert [c.args[1] for c in reader.export_sheet_xlsx.call_args_list] == [
        tmp_path, tmp_path / "retry_1", path.parent]
    assert [c.args for c in exporting.keyboard.press.call_args_list] == [("Escape",)] * 2
    assert [c.args for c in exporting.wait_for_timeout.call_args_list] == [(1500,)] * 2
    verify.read_xlsx_sheets.assert_called_once_with(path)


def test_snapshot_stops_after_three_failures(exporting, tmp_path):
    reader.export_sheet_xlsx.return_value = None
    with pytest.raises(RuntimeError, match="禁止继续写入"):
        verify.snapshot(exporting, tmp_path)
    assert reader.export_sheet_xlsx.call_count == 3 and exporting.keyboard.press.call_count == 2
    verify.read_xlsx_sheets.assert_not_called()


def test_snapshot_no_retry_on_unexpected_tabs(exporting, tmp_path):
    verify.read_xlsx_sheets.return_value = {}
    with pytest.raises(RuntimeError, match="工作表不符"):
        verify.snapshot(exporting, tmp_path)
    reader.export_sheet_xlsx.assert_called_once()
    exporting.keyboard.press.assert_not_called()


def test_snapshot_rechecks_url_before_escape(exporting, tmp_path):
    def redirected(*args):
        exporting.url = "https://docs.qq.com/sheet/OTHER"

    reader.export_sheet_xlsx.side_effect = redirected
    with pytest.raises(ValueError):
        verify.snapshot(exporting, tmp_path)
    reader.export_sheet_xlsx.assert_called_once()
    exporting.keyboard.press.assert_not_called()


def test_main_repair_only_relaxes_adjacent_edges_in_each_selected_range():
    book = {s: RawSheet(s, {}, borders={}) for s in verify.EXPECTED_TABS}
    changed = RawSheet(SHEET, {}, borders={(1508, 2): {"bottom": ("thin", "808080")},
                                           (1519, 4): {"top": ("thin", "808080")},
                                           (1516, 19): {"left": ("thin", "808080")}})
    after = {**book, SHEET: changed}
    ranges = {SHEET: [(1509, 1518), (1523, 1525)]}
    verify.verify_snapshots(book, after, {}, styled=ranges)
    with pytest.raises(RuntimeError, match="计划外框线"):
        verify.verify_snapshots(book, after, {})
    changed.borders[1520, 1] = {"left": ("thin", "808080")}
    with pytest.raises(RuntimeError, match="计划外框线"):
        verify.verify_snapshots(book, after, {}, styled=ranges)
