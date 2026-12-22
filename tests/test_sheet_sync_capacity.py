"""模拟名称框越界拒跳和行号区右键菜单，不启动浏览器。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import capacity, formatting, reader, verify
from agent.yongfeng.sheet_sync.config import SHEET_MAPPINGS, DOC_URL

SHEET = SHEET_MAPPINGS[0].target_sheet


@pytest.fixture
def grid(monkeypatch):
    state = SimpleNamespace(max_row=1579, selected="A3", probes=[], inserted=[], grow=True)
    page = Mock(url=DOC_URL)
    del page.reload
    state.page = page

    def submit(p, address):
        assert p is page
        if ":" in address:
            first, last = map(int, address.split(":"))
            assert 1 <= first <= last == state.max_row
            assert state.selected == f"B{last}"
            state.selected = address
        else:
            number = int(address[1:])
            state.probes.append(number)
            if number <= state.max_row:
                state.selected = address
        return state.selected

    def insert(p, selector):
        assert selector == ".contextmenu-item-insert-row-below"
        first, last = map(int, state.selected.split(":"))
        count = last - first + 1
        assert last == state.max_row and 1 <= count <= 50
        state.inserted.append(state.selected)
        if state.grow:
            state.max_row += count

    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: SHEET)
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(formatting, "submit_address", submit)
    monkeypatch.setattr(formatting, "current_selection", lambda p: state.selected)
    monkeypatch.setattr(formatting, "_click_in_viewport", insert)
    monkeypatch.setattr(verify, "wait_saved", Mock())
    return state


@pytest.mark.parametrize("limit,hint", [(1579, 100), (1579, 1516), (1579, 1579), (46, 100), (3, 999)])
def test_exact_boundary_after_rejected_jump(grid, limit, hint):
    grid.max_row = limit
    assert capacity.detect_max_physical_row(grid.page, SHEET, hint) == limit
    assert grid.selected == f"B{limit}"
    assert limit + 1 in grid.probes and len(grid.probes) < 22
    assert not grid.inserted


def test_skip_if_exact_fit(grid):
    assert capacity.ensure_row_capacity(grid.page, SHEET, 1579) == {
        "expanded": False, "before_max": 1579, "after_max": 1579, "added": 0}
    grid.page.mouse.click.assert_not_called()


def test_expand_shortage_plus_reserve_in_batches(grid):
    assert capacity.ensure_row_capacity(grid.page, SHEET, 1582) == {
        "expanded": True, "before_max": 1579, "after_max": 1682, "added": 103}
    assert grid.inserted == ["1530:1579", "1580:1629", "1677:1679"]
    assert verify.wait_saved.call_count == 3
    grid.page.mouse.click.assert_called_with(20, 646, button="right")


def test_one_row_no_reserve(grid):
    info = capacity.ensure_row_capacity(grid.page, SHEET, 1580, reserve_rows=0)
    assert info["added"] == 1 and grid.inserted == ["1579:1579"]


def test_no_growth_stops_after_one_attempt(grid):
    grid.grow = False
    with pytest.raises(RuntimeError, match="增长异常"):
        capacity.ensure_row_capacity(grid.page, SHEET, 1610)
    assert len(grid.inserted) == 1


def test_header_outside_viewport_blocks_before_right_click(grid):
    grid.page.viewport_size = {"width": 800, "height": 600}
    with pytest.raises(RuntimeError, match="超出视口"):
        capacity.ensure_row_capacity(grid.page, SHEET, 1580)
    grid.page.mouse.click.assert_not_called()
    assert not grid.inserted


def test_wrong_selection_stops_before_insert(grid):
    grid.page.mouse.click.side_effect = lambda *a, **kw: setattr(grid, "selected", "1510:1510")
    with pytest.raises(RuntimeError, match="选区改变"):
        capacity.ensure_row_capacity(grid.page, SHEET, 1585)
    assert not grid.inserted


def test_one_row_insert_rejects_previous_row(grid):
    grid.page.mouse.click.side_effect = lambda *a, **kw: setattr(grid, "selected", "A1578")
    with pytest.raises(RuntimeError, match="选区改变"):
        capacity.ensure_row_capacity(grid.page, SHEET, 1580, reserve_rows=0)
    assert not grid.inserted


def test_small_sheet_never_selects_headers(grid, monkeypatch):
    grid.max_row = 6
    monkeypatch.setattr(capacity.time, "sleep", lambda _: None)
    capacity.ensure_row_capacity(grid.page, SHEET, 15, reserve_rows=0)
    assert grid.inserted == ["3:6", "6:10"]


def test_invalid_batch_or_concurrent_resize(grid):
    for batch in (0, 51):
        with pytest.raises(ValueError):
            capacity.ensure_row_capacity(grid.page, SHEET, 1585, max_batch_insert=batch)
    with pytest.raises(RuntimeError, match="物理行数已变化"):
        capacity.ensure_row_capacity(grid.page, SHEET, 1585, expected_max=1578)
    with pytest.raises(ValueError, match="非白名单"):
        capacity.ensure_row_capacity(grid.page, SHEET + "(副本)", 1585)
    assert not grid.inserted


def test_find_live_row_on_full_sheet(grid, monkeypatch):
    def read(p, ref, **kw):
        assert int(ref[1:]) <= 1579
        return "06:08"

    monkeypatch.setattr(reader, "read_cell_via_formula_bar", read)
    monkeypatch.setattr(reader, "live_row", lambda p, n: SimpleNamespace(key=n))
    monkeypatch.setattr(reader, "read_cells", Mock(side_effect=AssertionError("越界读取")))
    for hint in (1516, 1579, 1800):
        assert reader.find_live_last_row(grid.page, SHEET, hint, physical_max=1579)[0] == 1579

def test_exact_export_hint_still_probes_online_boundary(grid):
    assert capacity.detect_max_physical_row(grid.page, SHEET, grid.max_row) == grid.max_row
    assert grid.probes == [1, 3, 1579, 1580, 1580]


def test_expand_via_board_adds_all_rows_in_one_shot_without_reload(monkeypatch):
    state = SimpleNamespace(max_row=20, input_val="", clicks=0, reloads=0)
    page = Mock(url=DOC_URL, viewport_size={"width": 1280, "height": 720})
    page.reload.side_effect = lambda **kw: setattr(state, "reloads", state.reloads + 1)

    inp = Mock()
    inp.fill.side_effect = lambda val, **kw: setattr(state, "input_val", val)
    inp.input_value.side_effect = lambda **kw: state.input_val

    def click_add(**kw):
        state.clicks += 1
        state.max_row += int(state.input_val)

    btn = Mock()
    btn.click.side_effect = click_add

    def locator(sel):
        loc = Mock()
        if sel == capacity._EXPAND_BOARD:
            loc.count.return_value = 1
        elif sel == capacity._EXPAND_ERROR:
            loc.count.return_value = 0
        else:
            loc.count.return_value = 0
        return loc

    page.locator.side_effect = locator

    def submit(p, addr):
        num = int(addr[1:])
        return addr if num <= state.max_row else f"B{state.max_row}"

    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: SHEET)
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(formatting, "submit_address", submit)
    monkeypatch.setattr(formatting, "_visible_item", lambda p, sel: {
        capacity._EXPAND_INPUT: inp,
        capacity._EXPAND_BUTTON: btn,
    }.get(sel))
    monkeypatch.setattr(verify, "wait_saved", Mock())

    # 即使起始行数很少（6行 -> 需要30行），也能一次性添加 24 行，不刷新页面
    state.max_row = 6
    info = capacity.ensure_row_capacity(page, SHEET, 30, reserve_rows=0, expected_max=6)
    assert info == {"expanded": True, "before_max": 6, "after_max": 30, "added": 24}
    assert state.clicks == 1
    assert state.reloads == 0
    assert state.input_val == "24"


def test_expand_via_board_rejects_partial_one_row_growth(monkeypatch):
    state = SimpleNamespace(max_row=20, input_val="", reloads=0, selected="B1")
    page = Mock(url=DOC_URL, viewport_size={"width": 1280, "height": 720})
    page.reload.side_effect = lambda **kw: setattr(state, "reloads", state.reloads + 1)

    inp = Mock()
    inp.fill.side_effect = lambda val, **kw: setattr(state, "input_val", val)
    inp.input_value.side_effect = lambda **kw: state.input_val

    btn = Mock()
    # 模拟腾讯文档只增加了 1 行而非请求的 10 行
    btn.click.side_effect = lambda **kw: setattr(state, "max_row", state.max_row + 1)

    def locator(sel):
        loc = Mock()
        loc.count.return_value = 1 if sel == capacity._EXPAND_BOARD else 0
        return loc

    def submit(p, addr):
        if int(addr[1:]) <= state.max_row:
            state.selected = addr
        return state.selected

    page.locator.side_effect = locator
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: SHEET)
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(reader.time, "sleep", lambda _: None)
    monkeypatch.setattr(capacity.time, "sleep", lambda _: None)
    monkeypatch.setattr(formatting, "submit_address", submit)
    monkeypatch.setattr(formatting, "_visible_item", lambda p, sel: {
        capacity._EXPAND_INPUT: inp,
        capacity._EXPAND_BUTTON: btn,
    }.get(sel))
    monkeypatch.setattr(verify, "wait_saved", Mock())

    with pytest.raises(RuntimeError, match="预期 30 行，实际 21 行"):
        capacity.ensure_row_capacity(page, SHEET, 30, reserve_rows=0, expected_max=20)
    assert state.reloads == 0


def test_ensure_row_capacity_never_reloads_on_fallback(grid, monkeypatch):
    grid.page.reload = Mock(side_effect=AssertionError("扩容不得刷新页面"))
    monkeypatch.setattr(capacity.time, "sleep", lambda _: None)
    grid.max_row = 20
    info = capacity.ensure_row_capacity(grid.page, SHEET, 30, reserve_rows=0, expected_max=20)
    assert info == {"expanded": True, "before_max": 20, "after_max": 30, "added": 10}
    grid.page.reload.assert_not_called()


def test_insert_bottom_fills_context_menu_input_when_present(grid, monkeypatch):
    inp = Mock()
    inp.is_visible.return_value = True
    inp.input_value.return_value = "10"

    def locator(sel):
        loc = Mock()
        if sel == capacity._INSERT_BELOW_INPUT:
            loc.count.return_value = 1
            loc.first = inp
        else:
            loc.count.return_value = 0
        return loc

    grid.page.locator.side_effect = locator
    monkeypatch.setattr(capacity.time, "sleep", lambda _: None)
    grid.max_row = 20
    info = capacity.ensure_row_capacity(grid.page, SHEET, 30, reserve_rows=0, expected_max=20)
    assert info["added"] == 10
    inp.fill.assert_called_once_with("10", timeout=2000)
