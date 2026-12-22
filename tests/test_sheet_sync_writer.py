from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import reader, verify, writer
from agent.yongfeng.sheet_sync.config import SHEET_MAPPINGS, DOC_URL
from agent.yongfeng.sheet_sync.models import SinterRow

SHEET = SHEET_MAPPINGS[0].target_sheet
ROW = SinterRow("2026/12/11", "06:08", "自产烧结矿", (1.0,) * 16)
FULL = ROW.to_tsv_cells()
EMPTY = [""] * 19


@pytest.fixture
def page(monkeypatch):
    fake = Mock(url=DOC_URL)
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: SHEET)
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", Mock(return_value=""))
    monkeypatch.setattr(verify, "wait_saved", Mock())
    monkeypatch.setattr(verify, "check_document", Mock())
    monkeypatch.setattr(verify, "require_empty", Mock())
    monkeypatch.setattr(verify, "read_block", Mock())
    monkeypatch.setattr(writer, "wait_for_sheet_ready", Mock())
    monkeypatch.setattr(writer, "_write_cells", Mock())
    return fake


def test_empty_only_fallback(page):
    verify.read_block.side_effect = [[EMPTY], [EMPTY]]
    audit = {}
    assert writer.write_batch(page, SHEET, 4, [ROW], diagnostics=audit) == "cell"
    assert audit["paste_result"] == "empty_before_and_after_reload"
    assert audit["method"] == "cell" and "paste_default_prevented" in audit
    page.reload.assert_called_once()
    writer._write_cells.assert_called_once()


@pytest.mark.parametrize("blocks", [[[FULL]], [[EMPTY], [FULL]]])
def test_paste_or_delayed_save_never_replayed(page, blocks):
    verify.read_block.side_effect = blocks
    assert writer.write_batch(page, SHEET, 4, [ROW]) == "paste"
    writer._write_cells.assert_not_called()


@pytest.mark.parametrize("blocks", [
    [[FULL[:3]+EMPTY[3:]]], [[EMPTY], [EMPTY[:5]+FULL[5:]]], [TimeoutError()],
])
def test_partial_or_uncertain_never_falls_back(page, blocks):
    verify.read_block.side_effect = blocks
    with pytest.raises((RuntimeError, TimeoutError)):
        writer.write_batch(page, SHEET, 4, [ROW])
    writer._write_cells.assert_not_called()


@pytest.mark.parametrize("incomplete", [[], [EMPTY[:-1]], [[None] * 19]])
def test_incomplete_blank_never_enables_fallback(page, incomplete):
    verify.read_block.side_effect = [[EMPTY], incomplete]
    with pytest.raises(RuntimeError, match="禁止回退"):
        writer.write_batch(page, SHEET, 4, [ROW])
    writer._write_cells.assert_not_called()


def test_paste_keeps_focus_until_settled(page):
    order = []
    verify.wait_saved.side_effect = lambda *args: order.append("settled")
    reader.read_cell_via_formula_bar.side_effect = lambda *a, **kw: order.append("read") or ROW.date_str
    verify.read_block.return_value = [FULL]
    assert writer.write_batch(page, SHEET, 4, [ROW]) == "paste"
    assert order[:2] == ["settled", "read"]
    page.reload.assert_not_called()


def test_first_cell_or_sync_failure_stops(page):
    reader.read_cell_via_formula_bar.return_value = "bad"
    with pytest.raises(RuntimeError):
        writer.write_batch(page, SHEET, 4, [ROW])
    reader.read_cell_via_formula_bar.return_value = FULL[0]
    verify.wait_saved.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        writer.write_batch(page, SHEET, 4, [ROW])
    writer._write_cells.assert_not_called()


def test_refuse_out_of_scope(page):
    for sheet in (SHEET + "(副本)", "统计方法说明", SHEET_MAPPINGS[1].target_sheet):
        with pytest.raises((ValueError, RuntimeError)):
            writer.write_batch(page, sheet, 4, [ROW])
    with pytest.raises(ValueError):
        writer.write_batch(page, SHEET, 4, [ROW] * 11, batch_size=10)
    with pytest.raises(ValueError):
        writer.write_batch(page, SHEET, 4, [ROW] * 101, batch_size=101)
    page.url = "https://docs.qq.com/sheet/OTHER"
    with pytest.raises(ValueError):
        writer.write_batch(page, SHEET, 4, [ROW])
    reader.select_address.assert_not_called()


def test_real_cell_path_skips_blanks(monkeypatch):
    page = Mock(url=DOC_URL)
    editor = page.locator.return_value
    editor.inner_text.return_value = ""
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: SHEET)
    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    for name in ("check_document", "require_empty", "wait_saved", "verify_rows"):
        monkeypatch.setattr(verify, name, Mock())
    sparse = SinterRow(ROW.date_str, ROW.time_str, ROW.material, (None,) * 15 + (1.0,))
    writer.write_batch(page, SHEET, 4, [sparse], method="cell")
    assert [c.args[1] for c in reader.select_address.call_args_list] == ["A4", "B4", "C4", "S4"]
    assert editor.press.call_count == 4
    reader._wait_sheet_idle.assert_not_called()
    verify.wait_saved.assert_called_once_with(page, SHEET)
    verify.verify_rows.assert_called_once()


def test_cell_save_timeout_stops_at_row_boundary(monkeypatch):
    page = Mock(url=DOC_URL)
    editor = page.locator.return_value
    editor.inner_text.return_value = ""
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: SHEET)
    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock(side_effect=AssertionError("单格不等待云端")))
    for name in ("check_document", "require_empty", "verify_rows"):
        monkeypatch.setattr(verify, name, Mock())
    monkeypatch.setattr(verify, "wait_saved", Mock(side_effect=[None, TimeoutError("云端")]))
    audit = {}
    with pytest.raises(TimeoutError, match="云端"):
        writer.write_batch(page, SHEET, 1785, [ROW] * 3, method="cell", diagnostics=audit)
    assert editor.press.call_count == 38 and verify.wait_saved.call_count == 2
    assert reader.select_address.call_args.args[1] == "S1786"
    assert audit == {"method": "cell", "last_verified_row": 1785, "current_row": 1786}
    verify.verify_rows.assert_called_once_with(page, SHEET, 1785, [ROW])


def test_focus_change_before_enter_stops_without_replaying(page):
    editor = page.locator.return_value
    editor.inner_text.return_value = ""
    editor.evaluate.side_effect = [True, False]
    with pytest.raises(RuntimeError, match="G1785"):
        writer._write_cell(page, SHEET, "G1785", "2.50")
    editor.press.assert_not_called()
