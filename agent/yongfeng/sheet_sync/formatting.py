"""腾讯文档名称框选区与主表样式。所有工具栏操作都排除视口外的副本。"""
from __future__ import annotations

import re

from . import reader, verify
from .config import PERIOD_SHEETS, validate_doc_url
from .period import LABELS


def current_selection(page):
    validate_doc_url(page.url)
    return page.locator("input.bar-label").first.input_value(
        timeout=3000).strip().replace("$", "").upper()


def submit_address(page, ref, *, validate_url=validate_doc_url):
    """等焦点离开输入框并连续两帧稳定，返回实际选区（越界时仍为原地址）。"""
    validate_url(page.url)
    reader.require_unblocked(page)
    box = page.locator("input.bar-label").first
    try:
        box.click(timeout=3000)
    except Exception as exc:
        modal = reader.visible_modal_text(page)
        if modal:
            raise RuntimeError(f"腾讯文档弹窗遮罩阻塞操作：{modal}") from exc
        raise
    box.fill(ref, timeout=3000)
    box.press("Enter", timeout=3000)
    handle = page.wait_for_function("""async () => {
        const read = () => {
            const box = document.querySelector('input.bar-label');
            return box && document.activeElement !== box && box.value.trim();
        };
        const first = read();
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        return first && first === read() && first;
    }""", timeout=4000)
    try:
        selected = handle.json_value().replace("$", "").upper()
    finally:
        handle.dispose()
    validate_url(page.url)
    return selected


def matches_selection(actual: str, expected_ref: str) -> bool:
    """兼容腾讯文档选中矩形/整行后，名称框仅显示左上角锚点单元格的行为。"""
    norm = actual.strip().replace("$", "").upper()
    exp = expected_ref.strip().replace("$", "").upper()
    if norm == exp:
        return True
    if ":" in exp:
        left = exp.split(":", 1)[0]
        anchor = f"A{left}" if left.isdigit() else left
        if norm == anchor:
            return True
    return False


def select_range(page, range_ref):
    match = re.fullmatch(r"([A-S])([1-9]\d*):([A-S])([1-9]\d*)", range_ref)
    if not match or match[1] > match[3] or int(match[2]) > int(match[4]):
        raise ValueError("非法 A–S 矩形选区")
    if not matches_selection(submit_address(page, range_ref), range_ref):
        raise RuntimeError(f"名称框未选中 {range_ref}")


def _visible_item(page, selector):
    items = page.locator(selector)
    viewport = page.viewport_size
    for i in range(items.count()):
        item = items.nth(i)
        if not item.is_visible():
            continue
        rect = item.bounding_box(timeout=2000)
        if not rect or rect["x"] < 0 or rect["y"] < 0:
            continue
        if viewport and (rect["x"] >= viewport["width"] or rect["y"] >= viewport["height"]):
            continue
        return item
    return None


def _click_in_viewport(page, selector):
    validate_doc_url(page.url)
    item = _visible_item(page, selector)
    if item is None:
        raise RuntimeError(f"视口内未找到 {selector}")
    item.click(timeout=3000)


def _guard(page, sheet, ref):
    reader.require_unblocked(page)
    reader.require_active(page, sheet)
    if not matches_selection(current_selection(page), ref):
        raise RuntimeError(f"选区已变化，预期 {ref}")


def _optional_menu(page, sheet, ref, button, label):
    _guard(page, sheet, ref)
    if _visible_item(page, button) is None:
        return False
    _click_in_viewport(page, button)
    # 仅点击精确匹配的菜单项，尤其不能将百分比或日期示例当作数值格式。
    selector = (
        ':is([role="menuitem"],[role="option"],[class*="menu-item"],[class*="menuitem"])'
        f':text-matches("{label}")'
    )
    for _ in range(10):
        page.wait_for_timeout(80)
        if _visible_item(page, selector) is not None:
            _guard(page, sheet, ref)
            _click_in_viewport(page, selector)
            return True
    reader.require_active(page, sheet)
    page.keyboard.press("Escape")
    return False


_BORDER_MORE_SELECTOR = "[aria-label='边框 更多选项']"
_BORDER_COLOR_MENU_SELECTOR = ".cell-border-color-menu .cell-border-menu-text"
# 历史行（如 R1479 / R1756）使用 #808080 细灰框线；同时兼容腾讯文档新旧两套色板：
# 10 列色板 (dui-colorpicker-item) 为 rgb(127, 127, 127) (#7F7F7F)，
# 9 列色板 (colorpicker_box) 为 rgb(123, 123, 123) (#7B7B7B)。
_BORDER_GREY_SWATCH_SELECTOR = (
    "div.dui-colorpicker-item[style*='rgb(127, 127, 127)'], "
    "div[class*='colorpicker_box'][style*='rgb(123, 123, 123)']"
)
_BORDER_ALL_SELECTOR = ".icon-svg-toolbar_cell_border_all"

# 腾讯文档实测下拉菜单项文案（避免反斜杠被 CSS :text-matches 字符串转义吞掉）：
# - 数字格式：常规 / 数值\n0.95 / 时间\n14:30:30（必须排除百分比、日期、货币、科学记数）
# - 垂直对齐：顶端对齐 / 居中对齐 / 底端对齐
NUMERIC_FORMAT_LABEL = r"^(数值([ \t\r\n]*[/／]?[ \t\r\n]*[0-9]+[.][0-9]+)?|0[.]00)$"
GENERAL_FORMAT_LABEL = r"^常规$"
TIME_FORMAT_LABEL = r"^时间([ \t\r\n]*[0-9]{1,2}:[0-9]{2}(:[0-9]{2})?)?$"
VERTICAL_CENTER_LABEL = r"^(垂直居中|中部对齐|居中对齐|居中)$"


def _wait_visible_item(page, selector, attempts=10, interval_ms=80):
    for _ in range(attempts):
        item = _visible_item(page, selector)
        if item is not None:
            return item
        page.wait_for_timeout(interval_ms)
    return None


def _apply_grey_borders(page, sheet, ref):
    """按历史最近日期行的细灰格线样式（~#808080）应用所有框线，而非默认纯黑框线。"""
    _guard(page, sheet, ref)
    _click_in_viewport(page, _BORDER_MORE_SELECTOR)
    color_menu = _wait_visible_item(page, _BORDER_COLOR_MENU_SELECTOR)
    if color_menu is None:
        raise RuntimeError("视口内未找到边框颜色菜单")
    # 等待边框面板展开动画结束后再悬停，否则子色板不会弹出
    page.wait_for_timeout(450)
    color_menu.hover(timeout=3000)
    swatch = _wait_visible_item(page, _BORDER_GREY_SWATCH_SELECTOR, attempts=10, interval_ms=100)
    if swatch is None:
        page.wait_for_timeout(250)
        color_menu.hover(timeout=3000)
        swatch = _wait_visible_item(page, _BORDER_GREY_SWATCH_SELECTOR, attempts=10, interval_ms=100)
    if swatch is None:
        raise RuntimeError("视口内未找到灰色边框色块")
    _guard(page, sheet, ref)
    swatch.click(timeout=3000)
    page.wait_for_timeout(150)
    all_btn = _wait_visible_item(page, _BORDER_ALL_SELECTOR, attempts=3, interval_ms=60)
    if all_btn is None:
        _guard(page, sheet, ref)
        _click_in_viewport(page, _BORDER_MORE_SELECTOR)
        all_btn = _wait_visible_item(page, _BORDER_ALL_SELECTOR)
    if all_btn is None:
        raise RuntimeError("视口内未找到所有框线按钮")
    _guard(page, sheet, ref)
    all_btn.click(timeout=3000)


def clear_period_borders(page, sheet, ref):
    """仅识别明确的无框线控件，不按菜单坐标猜测。"""
    summary = re.fullmatch(r"A([1-9]\d*):L\1", ref)
    if sheet not in PERIOD_SHEETS.values() or not (
            re.fullmatch(r"A3:S[1-9]\d*", ref) or (summary and int(summary[1]) >= 6)):
        raise ValueError("仅允许清理副表框线")
    _guard(page, sheet, ref)
    _click_in_viewport(page, _BORDER_MORE_SELECTOR)
    item = _wait_visible_item(page, (
        ".icon-svg-toolbar_cell_border_none, .icon-svg-toolbar_cell_border_clear, "
        "[aria-label='无边框'], [title='无边框'], "
        "[aria-label='无框线'], [title='无框线'], [aria-label='清除边框'], [title='清除边框']"
    ))
    if item is None:
        page.keyboard.press("Escape")
        raise RuntimeError("未识别无框线菜单，已停止，未清除副表内容")
    _guard(page, sheet, ref)
    item.click(timeout=3000)
    verify.wait_saved(page, sheet)


def set_period_time(page, sheet, row, expected):
    """副表单格使用「时间 → 14:30」。工具栏快捷项「时间」会额外显示秒。"""
    if (sheet not in PERIOD_SHEETS.values() or not 3 <= row <= 1048576
            or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", expected)):
        raise ValueError("副表明细时间或行号异常")
    ref = f"B{row}"
    reader.require_active(page, sheet)
    reader.select_address(page, ref)
    _guard(page, sheet, ref)
    _click_in_viewport(page, "#toolbar-button-number-format")
    page.locator('[role=menuitem]:visible:text-is("更多格式")').click(timeout=3000)
    dialog = page.locator(".dui-modal-visible:visible").filter(has_text="设置单元格格式")
    dialog.get_by_text("时间", exact=True).click(timeout=3000)
    dialog.get_by_text("14:30", exact=True).click(timeout=3000)
    dialog.locator('li.ac-list-content-item-selected:text-is("14:30")').wait_for(timeout=2500)
    # 预览不补小时的前导零，例如 06:06 显示为 6:06。
    preview = dialog.locator(".ac-examplebox-content").inner_text(timeout=2500).strip()
    reader.require_active(page, sheet)
    if current_selection(page) != ref or preview not in (expected, expected.removeprefix("0")):
        raise RuntimeError(f"{ref} 选区或时间预览不符，未确认格式")
    dialog.get_by_text("确定", exact=True).click(timeout=3000)
    dialog.wait_for(state="hidden", timeout=3000)
    # 对话框关闭后遮罩还有退场动画，待遮罩消失再进行批次回读。
    page.locator(".dui-modal-mask:visible").first.wait_for(state="hidden", timeout=3000)
    _guard(page, sheet, ref)


def auto_fit_period_rows(page, sheet):
    """选中整张副表，仅自动调整行高。右键点行号会破坏全选。"""
    if sheet not in PERIOD_SHEETS.values():
        raise ValueError("仅允许调整当期副表行高")
    reader.require_active(page, sheet)
    reader.select_address(page, "A1")
    # 从工作区和 A1 的相对位置找全选角，兼容不同工具栏高度和缩放。
    board = page.locator(".excel-container:visible").bounding_box(timeout=3000)
    cell = page.locator(".single-selection:visible").first.bounding_box(timeout=3000)
    if not board or not cell:
        raise RuntimeError("无法定位副表全选按钮")
    dx, dy = cell["x"] - board["x"], cell["y"] - board["y"]
    if not (12 <= dx <= 120 and 10 <= dy <= 60 and cell["width"] > 10 and cell["height"] > 10):
        raise RuntimeError("副表全选按钮位置异常")
    _guard(page, sheet, "A1")
    page.mouse.click(board["x"] + dx / 2, board["y"] + dy / 2)
    _guard(page, sheet, "A1")
    x, y = cell["x"] + cell["width"] / 2, cell["y"] + cell["height"] / 2
    page.mouse.click(x, y, button="right")
    menu = page.locator('[role="menuitem"]:visible:text-is("行高列宽")')
    # 名称框在单格和全选时都显示 A1，必须同时确认全选专用菜单。
    header = page.locator('.contextmenu-item-set-row-height-header-for-select-all:visible:text-is("设置行高")')
    auto = page.locator('.contextmenu-item-resize-row-auto[aria-disabled="false"]:visible:text-is("自动设置行高")')
    menu.wait_for(state="visible", timeout=3000)
    # 切表后的首帧菜单可能还在定位。仅重试悬停，不重复点击行高命令。
    page.wait_for_timeout(200)
    menu.hover(timeout=5000)
    for _ in range(10):
        if auto.is_visible():
            break
        page.wait_for_timeout(80)
    else:
        _guard(page, sheet, "A1")
        page.mouse.move(x, y)
        page.wait_for_timeout(180)
        menu.hover(timeout=5000)
    auto.wait_for(state="visible", timeout=2500)
    _guard(page, sheet, "A1")
    if not header.is_visible():
        raise RuntimeError("未确认副表已全选，已停止调整行高")
    auto.click(timeout=4000)
    auto.wait_for(state="hidden", timeout=3000)
    verify.wait_saved(page, sheet)
    reader.require_unblocked(page)
    reader._wait_sheet_idle(page)


def _select_summary(page, sheet, row, *, check_label=False):
    if sheet not in PERIOD_SHEETS.values() or type(row) is not int or row < 6:
        raise ValueError("非法副表汇总范围")
    reader.require_active(page, sheet)
    reader._wait_sheet_idle(page)
    if check_label and reader.read_cell_via_formula_bar(page, f"A{row}", wait_nonempty_s=2) != LABELS[0]:
        raise RuntimeError("汇总行位置已变化，停止设置换行")
    reader.select_address(page, f"B{row}")
    ref = f"A{row}:L{row}"
    select_range(page, ref)
    return ref


def ensure_summary_wrap(page, sheet, row):
    """在自动行高前确认当期汇总 A:L 已换行。换行按钮是开关，不能重复点击。"""
    ref = _select_summary(page, sheet, row, check_label=True)
    button = _wait_visible_item(page, '#toolbar-button-auto-wrap[aria-label="换行"]')
    _guard(page, sheet, ref)
    if button is None:
        raise RuntimeError("未找到副表换行按钮")
    state = button.get_attribute("aria-pressed", timeout=2000)
    if state == "true":
        return "already_enabled"
    if state != "false" or button.get_attribute("aria-disabled", timeout=2000) != "false":
        raise RuntimeError("无法确认副表换行按钮状态")
    button.click(timeout=3000)
    verify.wait_saved(page, sheet)
    _guard(page, sheet, ref)
    if button.get_attribute("aria-pressed", timeout=2000) != "true":
        raise RuntimeError("副表汇总行换行未生效")
    return "enabled"


def summary_borders(page, sheet, row, *, clear=False):
    """仅处理副表六组标签和数值的框线，不改变对齐、数字格式或留白。"""
    ref = _select_summary(page, sheet, row)
    if clear:
        clear_period_borders(page, sheet, ref)
    else:
        _apply_grey_borders(page, sheet, ref)
        verify.wait_saved(page, sheet)
    return {"summary_borders": not clear, "summary_range": ref}


def apply_period_style(page, sheet, end):
    style = apply_row_style(page, sheet, 3, end - 3)
    style.update(summary_borders(page, sheet, end))
    return style


def apply_row_style(page, target_sheet, start_row, end_row):
    """仅补已授权工作表的明细区。"""
    if not 3 <= start_row <= end_row:
        raise ValueError("样式范围必须位于明细行")
    reader.require_active(page, target_sheet)
    reader._wait_sheet_idle(page)
    full = f"A{start_row}:S{end_row}"
    # 名称框可能只回显左上角。先离开同名锚点，避免拒跳时仅给单格画线。
    if current_selection(page) == f"A{start_row}":
        reader.select_address(page, f"B{end_row}")
    select_range(page, full)
    _apply_grey_borders(page, target_sheet, full)
    _guard(page, target_sheet, full)
    _click_in_viewport(page, "#toolbar-button-horizontal-align-center")
    vertical = _optional_menu(page, target_sheet, full, "#toolbar-button-vertical-align",
                              VERTICAL_CENTER_LABEL)
    reader.require_active(page, target_sheet)
    numeric = f"D{start_row}:S{end_row}"
    select_range(page, numeric)
    decimals = _optional_menu(page, target_sheet, numeric, "#toolbar-button-number-format",
                              NUMERIC_FORMAT_LABEL)
    verify.wait_saved(page, target_sheet)
    return {"borders": True, "border_color": "#7F7F7F", "horizontal_center": True,
            "vertical_center": vertical, "two_decimals": decimals}
