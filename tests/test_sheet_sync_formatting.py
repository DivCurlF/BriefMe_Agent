"""名称框与双工具栏的离线页面模拟。"""
from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import formatting, reader, verify
from agent.yongfeng.sheet_sync.config import PERIOD_SHEETS, SHEET_MAPPINGS, DOC_URL

SHEET = SHEET_MAPPINGS[0].target_sheet


@pytest.mark.parametrize("scenario", ["ok", "slow_menu", "lost_selection", "single_row", "wrong_tab"])
def test_auto_fit_requires_all_rows_and_only_clicks_height(monkeypatch, scenario):
    sheet = PERIOD_SHEETS["203a_2"]
    page = Mock(url=DOC_URL)
    board, cell, menu, header, auto = [Mock() for _ in range(5)]
    board.bounding_box.return_value = dict(x=4, y=180)
    cell.first.bounding_box.return_value = dict(x=54, y=204, width=128, height=42)
    header.is_visible.return_value = scenario != "single_row"
    auto.is_visible.return_value = scenario != "slow_menu"

    def locate(sel):
        if sel == ".excel-container:visible":
            return board
        if sel == ".single-selection:visible":
            return cell
        if 'text-is("行高列宽")' in sel:
            return menu
        if "header-for-select-all" in sel:
            return header
        assert ".contextmenu-item-resize-row-auto" in sel and 'text-is("自动设置行高")' in sel
        return auto

    page.locator.side_effect = locate
    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: SHEET if scenario == "wrong_tab" else sheet)
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(verify, "wait_saved", Mock())
    selected = Mock(return_value="A1")
    if scenario == "lost_selection":
        selected.side_effect = ["A1", "A1", "B3"]
    monkeypatch.setattr(formatting, "current_selection", selected)
    with pytest.raises(ValueError):
        formatting.auto_fit_period_rows(page, SHEET)
    with reader.period_scope(page, sheet):
        if scenario in {"ok", "slow_menu"}:
            formatting.auto_fit_period_rows(page, sheet)
            assert page.mouse.click.call_args_list[0].args == (29, 192)
            page.mouse.click.assert_called_with(118, 225, button="right")
            assert menu.hover.call_count == (2 if scenario == "slow_menu" else 1)
            auto.click.assert_called_once()
            verify.wait_saved.assert_called_once_with(page, sheet)
        else:
            with pytest.raises(RuntimeError):
                formatting.auto_fit_period_rows(page, sheet)
            auto.click.assert_not_called()
            verify.wait_saved.assert_not_called()


@pytest.fixture
def page(monkeypatch):
    page = Mock(url=DOC_URL, viewport_size={"width": 1280, "height": 720})
    page.selected = "A1"
    page.log = []
    page.menus = True
    page.items = {}
    box = Mock()
    box.fill.side_effect = lambda ref, **kw: setattr(page, "typed", ref)
    box.press.side_effect = lambda key, **kw: setattr(page, "selected", page.typed)
    box.input_value.side_effect = lambda **kw: page.selected
    page.wait_for_function.return_value.json_value.side_effect = lambda: page.selected

    def locator(selector):
        if selector == "input.bar-label":
            return Mock(first=box)
        if selector not in page.items:
            matches = []
            if page.menus or not selector.startswith(":is("):
                for x, visible in [(-9980, True), (10, False), (30, True)]:
                    item = Mock()
                    item.is_visible.return_value = visible
                    item.bounding_box.return_value = {"x": x, "y": 50}
                    item.click.side_effect = lambda **kw: page.log.append((selector, page.selected))
                    matches.append(item)
            page.items[selector] = matches
        items = Mock()
        items.count.return_value = len(page.items[selector])
        items.nth.side_effect = page.items[selector].__getitem__
        return items

    page.locator.side_effect = locator
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: SHEET)
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(verify, "wait_saved", Mock())
    return page


@pytest.mark.parametrize("preview,selected", [
    ("14:04", "B17"), ("14:04:00", "B17"), ("14:05", "B17"), ("14:04", "B18"), ("6:06", "B17"),
])
def test_period_time_confirms_only_exact_cell_and_minute_preview(monkeypatch, preview, selected):
    sheet = PERIOD_SHEETS["203a_2"]
    page = Mock(url=DOC_URL)
    dialog = page.locator.return_value.filter.return_value
    buttons = {label: Mock() for label in ["时间", "14:30", "确定"]}
    dialog.get_by_text.side_effect = lambda label, *, exact: buttons[label] if exact else None
    dialog.locator.return_value.inner_text.return_value = preview
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: sheet)
    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(formatting, "_click_in_viewport", Mock())
    monkeypatch.setattr(formatting, "current_selection", Mock(side_effect=["B17", selected, "B17"]))
    with pytest.raises(ValueError):
        formatting.set_period_time(page, SHEET, 17, "14:04")
    with reader.period_scope(page, sheet):
        if preview in ("14:04", "6:06") and selected == "B17":
            formatting.set_period_time(page, sheet, 17, "06:06" if preview == "6:06" else "14:04")
            buttons["确定"].click.assert_called_once()
        else:
            with pytest.raises(RuntimeError, match="未确认格式"):
                formatting.set_period_time(page, sheet, 17, "14:04")
            buttons["确定"].click.assert_not_called()
    buttons["时间"].click.assert_called_once()
    buttons["14:30"].click.assert_called_once()
    reader.select_address.assert_called_once_with(page, "B17")


@pytest.mark.parametrize("row,state", [(6, "false"), (40, "true"), (17, "mixed"), (22, "failed")])
def test_summary_wrap_checks_current_row_and_never_toggles_off(page, monkeypatch, row, state):
    sheet = PERIOD_SHEETS["203a_2"]
    button = Mock()
    button.get_attribute.side_effect = {
        "false": ["false", "false", "true"], "true": ["true"],
        "mixed": ["mixed"], "failed": ["false", "false", "false"],
    }[state]
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: sheet)
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", Mock(return_value=formatting.LABELS[0]))
    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(formatting, "_wait_visible_item", Mock(return_value=button))
    with reader.period_scope(page, sheet):
        if state in ("mixed", "failed"):
            with pytest.raises(RuntimeError, match="换行"):
                formatting.ensure_summary_wrap(page, sheet, row)
        else:
            result = formatting.ensure_summary_wrap(page, sheet, row)
            assert result == ("enabled" if state == "false" else "already_enabled")
    reader.read_cell_via_formula_bar.assert_called_once_with(page, f"A{row}", wait_nonempty_s=2)
    assert page.selected == f"A{row}:L{row}"
    assert button.click.call_count == verify.wait_saved.call_count == int(state in ("false", "failed"))


def test_summary_wrap_refuses_master_and_stale_position(page, monkeypatch):
    sheet = PERIOD_SHEETS["203a_2"]
    with pytest.raises(ValueError):
        formatting.ensure_summary_wrap(page, SHEET, 6)
    monkeypatch.setattr(reader, "get_active_tab_name", lambda p: sheet)
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", Mock(return_value="2026/12/22"))
    with reader.period_scope(page, sheet), pytest.raises(RuntimeError, match="汇总行位置"):
        formatting.ensure_summary_wrap(page, sheet, 6)
    assert not page.log


def test_rectangular_selection_must_be_committed(page):
    formatting.select_range(page, "A1480:S1516")
    assert page.selected == "A1480:S1516"
    page.wait_for_function.return_value.json_value.side_effect = lambda: "A1479"
    with pytest.raises(RuntimeError, match="未选中"):
        formatting.select_range(page, "D1480:S1516")
    for invalid in ("D4:A5", "A4:S3", "A4:T5", "A0:S5", "4:5"):
        with pytest.raises(ValueError):
            formatting.select_range(page, invalid)


def test_in_viewport_buttons_and_numeric_only_d_to_s(page):
    style = formatting.apply_row_style(page, SHEET, 1480, 1516)
    assert all(style.values())
    assert style["border_color"] == "#7F7F7F"
    assert [ref for _, ref in page.log] == ["A1480:S1516"] * 6 + ["D1480:S1516"] * 2
    assert [selector for selector, _ in page.log[:3]] == [
        formatting._BORDER_MORE_SELECTOR,
        formatting._BORDER_GREY_SWATCH_SELECTOR,
        formatting._BORDER_ALL_SELECTOR,
    ]
    assert [selector for selector, _ in page.log if selector.startswith("#")] == [
        "#toolbar-button-horizontal-align-center",
        "#toolbar-button-vertical-align", "#toolbar-button-number-format"]
    for selector, (outside, hidden, inside) in page.items.items():
        outside.click.assert_not_called()
        hidden.click.assert_not_called()
        if selector == formatting._BORDER_COLOR_MENU_SELECTOR:
            inside.hover.assert_called_once()
        else:
            inside.click.assert_called_once()
    verify.wait_saved.assert_called_once_with(page, SHEET)


def test_same_anchor_cannot_mask_rejected_range(page, monkeypatch):
    page.selected = "A1509"
    move = Mock(side_effect=lambda p, ref: setattr(p, "selected", ref))
    monkeypatch.setattr(reader, "select_address", move)
    monkeypatch.setattr(formatting, "submit_address", lambda p, ref: page.selected)
    with pytest.raises(RuntimeError, match="未选中"):
        formatting.apply_row_style(page, SHEET, 1509, 1518)
    move.assert_called_once_with(page, "B1518")
    assert not page.log


def test_optional_menus_missing(page):
    page.menus = False
    flags = formatting.apply_row_style(page, SHEET, 1480, 1480)
    assert not flags["vertical_center"] and not flags["two_decimals"]
    assert page.keyboard.press.call_count == 2
    verify.wait_saved.assert_called_once()


def test_no_visible_toolbar_aborts(page):
    page.viewport_size["width"] = 15
    with pytest.raises(RuntimeError, match="视口"):
        formatting.apply_row_style(page, SHEET, 4, 5)
    assert not page.log


def test_style_requires_active_master_and_test_doc(page):
    with pytest.raises(ValueError):
        formatting.apply_row_style(page, SHEET + "(副本)", 3, 3)
    with pytest.raises(RuntimeError):
        formatting.apply_row_style(page, SHEET_MAPPINGS[1].target_sheet, 3, 3)
    with pytest.raises(ValueError):
        formatting.apply_row_style(page, SHEET, 2, 5)
    page.url = "https://docs.qq.com/sheet/OTHER"
    with pytest.raises(ValueError):
        formatting.apply_row_style(page, SHEET, 4, 5)
    assert not page.log


def test_menu_label_regexes_match_live_tencent_docs_items():
    import re
    num_re = re.compile(formatting.NUMERIC_FORMAT_LABEL)
    for ok in ("数值", "数值\n0.95", "数值 0.95", "数值 / 0.00", "0.00"):
        assert num_re.fullmatch(ok), ok
    for bad in ("常规", "文本", "百分比\n90.00%", "分数\n1/2", "科学记数\n9.50E-01",
                "人民币\n￥5.00", "日期\n2018/4/18", "时间\n14:30:30"):
        assert not num_re.fullmatch(bad), bad

    time_re = re.compile(formatting.TIME_FORMAT_LABEL)
    for ok in ("时间", "时间\n14:30:30", "时间 14:30:30", "时间 14:30"):
        assert time_re.fullmatch(ok), ok
    for bad in ("日期\n2018/4/18 14:30", "常规", "数值\n0.95"):
        assert not time_re.fullmatch(bad), bad

    gen_re = re.compile(formatting.GENERAL_FORMAT_LABEL)
    assert gen_re.fullmatch("常规")
    assert not gen_re.fullmatch("数值\n0.95")

    vert_re = re.compile(formatting.VERTICAL_CENTER_LABEL)
    for ok in ("垂直居中", "中部对齐", "居中对齐", "居中"):
        assert vert_re.fullmatch(ok), ok
    for bad in ("顶端对齐", "底端对齐", "左对齐", "右对齐"):
        assert not vert_re.fullmatch(bad), bad
