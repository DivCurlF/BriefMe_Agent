"""通过名称框测量当前主表物理边界，仅在末行下方扩容。"""
from __future__ import annotations

import re
import time

from . import formatting, reader, speed, verify

_MAX_ROWS = 1_048_576
_INSERT_BELOW = ".contextmenu-item-insert-row-below"
_INSERT_BELOW_INPUT = ".contextmenu-item-insert-row-below input.context-menu-insert-input"
_EXPAND_BOARD = ".expand-row-board"
_EXPAND_INPUT = ".expand-row-board input.expand-row-input"
_EXPAND_BUTTON = ".expand-row-board button.expand-row-button"
_EXPAND_ERROR = ".expand-row-board .expand-row-error"


@speed.timed("capacity")
def detect_max_physical_row(page, target_sheet, hint_row=100, *, probe_col="B", grid=None) -> int:
    if not re.fullmatch("[A-W]", probe_col):
        raise ValueError("非法探测列")
    guard = grid or reader
    submit = (grid or formatting).submit_address
    guard.activate(page, target_sheet)
    last = submit(page, f"{probe_col}1")
    if last != f"{probe_col}1":
        raise RuntimeError("无法确认名称框锚点")

    def accepts(n):
        nonlocal last
        address = f"{probe_col}{n}"
        actual = submit(page, address)
        if actual == address:
            last = actual
            return True
        if actual != last:
            raise RuntimeError(f"探测 {address} 时选区意外变化为 {actual}")
        return False

    # 只有几行的副表也不能用可能合并至 B1 的 B2 做二分边界。
    if not accepts(3):
        raise RuntimeError("工作表无可确认的明细区")
    lo, hi = 3, min(_MAX_ROWS, max(4, hint_row))
    if hi < _MAX_ROWS and accepts(hi) and not accepts(hi + 1) and not accepts(hi + 1):
        guard.require_active(page, target_sheet)
        return hi
    while accepts(hi):
        lo = hi
        if lo == _MAX_ROWS:
            break
        hi = min(_MAX_ROWS, hi * 2)
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if accepts(mid):
            lo = mid
        else:
            hi = mid
    # 再确认一次临界拒跳，避免瞬时未响应被误认为越界。
    if lo < _MAX_ROWS and accepts(lo + 1):
        raise RuntimeError("物理行边界不稳定")
    guard.require_active(page, target_sheet)
    return lo


def _has_expand_board(page) -> bool:
    try:
        cnt = page.locator(_EXPAND_BOARD).count()
        return isinstance(cnt, int) and cnt > 0
    except Exception:
        return False


def _expand_via_board(page, sheet, bottom, step, probe_col="B", grid=None):
    guard = grid or reader
    submit = (grid or formatting).submit_address
    guard.require_active(page, sheet)
    try:
        page.bring_to_front()
    except Exception:
        pass
    if submit(page, f"{probe_col}{bottom}") != f"{probe_col}{bottom}":
        raise RuntimeError(f"未能定位至底部行 {probe_col}{bottom}")
    button_el = formatting._visible_item(page, _EXPAND_BUTTON)
    input_el = formatting._visible_item(page, _EXPAND_INPUT)
    if button_el is None or input_el is None:
        cx, cy = 400, 400
        try:
            cont = page.locator(".excel-container").first
            rect = cont.bounding_box(timeout=1500)
            if (isinstance(rect, dict)
                    and isinstance(rect.get("x"), (int, float))
                    and isinstance(rect.get("y"), (int, float))
                    and isinstance(rect.get("width"), (int, float))
                    and isinstance(rect.get("height"), (int, float))):
                cx = rect["x"] + rect["width"] / 2
                cy = rect["y"] + rect["height"] / 2
        except Exception:
            pass
        for _ in range(4):
            page.mouse.move(cx, cy)
            page.mouse.wheel(0, 800)
            time.sleep(0.15)
            button_el = formatting._visible_item(page, _EXPAND_BUTTON)
            input_el = formatting._visible_item(page, _EXPAND_INPUT)
            if button_el is not None and input_el is not None:
                break
    if button_el is None or input_el is None:
        raise RuntimeError("未在底部找到添加行控件")
    input_el.click(timeout=3000)
    input_el.fill(str(step), timeout=3000)
    if input_el.input_value(timeout=2000).strip() != str(step):
        page.keyboard.press("Control+a")
        page.keyboard.type(str(step))
    if input_el.input_value(timeout=2000).strip() != str(step):
        raise RuntimeError(f"底部添加行输入框未能写入 {step}")
    guard.require_active(page, sheet)
    button_el.click(timeout=3000)
    try:
        err_el = formatting._visible_item(page, _EXPAND_ERROR)
        if err_el is not None:
            err_text = (err_el.inner_text(timeout=1000) or "").strip()
            if err_text:
                raise RuntimeError(f"底部添加行失败: {err_text}")
    except RuntimeError:
        raise
    except Exception:
        pass
    (grid or verify).wait_saved(page, sheet)
    target_addr = f"{probe_col}{bottom + step}"
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if submit(page, target_addr) == target_addr:
            return
        time.sleep(0.2)


def _insert_bottom(page, sheet, bottom, step):
    reader.require_active(page, sheet)
    if bottom < 3:
        raise RuntimeError("无法确认主表明细区，禁止扩容")
    ref = f"{bottom - step + 1}:{bottom}"
    try:
        page.bring_to_front()
    except Exception:
        pass
    if not formatting.matches_selection(formatting.submit_address(page, ref), ref):
        raise RuntimeError(f"未能选中底部整行 {ref}")
    reader.require_active(page, sheet)
    # 3.1A 实测行号区坐标。不同布局若导致选区跳出底部区间或菜单不符，禁止插入。
    viewport = page.viewport_size
    if isinstance(viewport, dict) and (viewport["width"] <= 20 or viewport["height"] <= 646):
        raise RuntimeError("实测行号区坐标超出视口，禁止扩容")
    click_y = 646
    try:
        sel_loc = page.locator(".single-selection")
        sel_cnt = sel_loc.count()
        if isinstance(sel_cnt, int) and sel_cnt > 0:
            for i in range(sel_cnt):
                rect = sel_loc.nth(i).bounding_box(timeout=1000)
                if (isinstance(rect, dict)
                        and isinstance(rect.get("y"), (int, float))
                        and isinstance(rect.get("height"), (int, float))
                        and rect["height"] > 0):
                    mid_y = rect["y"] + rect["height"] / 2
                    if (not isinstance(viewport, dict)
                            or 0 < mid_y < viewport["height"]):
                        click_y = int(round(mid_y))
                        break
    except Exception:
        pass
    time.sleep(0.3)
    page.mouse.click(20, click_y, button="right")
    page.locator(_INSERT_BELOW).first.wait_for(state="visible", timeout=5000)
    reader.require_active(page, sheet)
    sel_after = formatting.current_selection(page)
    m = re.fullmatch(r"A(\d+)", sel_after)
    in_selected_block = bool(m and bottom - step < int(m.group(1)) <= bottom)
    if not formatting.matches_selection(sel_after, ref) and not in_selected_block:
        raise RuntimeError("右键后底部整行选区改变，禁止扩容")
    try:
        inp_loc = page.locator(_INSERT_BELOW_INPUT)
        inp_cnt = inp_loc.count()
        if isinstance(inp_cnt, int) and inp_cnt > 0 and inp_loc.first.is_visible():
            inp_el = inp_loc.first
            inp_el.click(timeout=2000)
            inp_el.fill(str(step), timeout=2000)
            if inp_el.input_value(timeout=1500).strip() != str(step):
                page.keyboard.press("Control+a")
                page.keyboard.type(str(step))
    except Exception:
        pass
    formatting._click_in_viewport(page, _INSERT_BELOW)
    verify.wait_saved(page, sheet)


def ensure_row_capacity(page, target_sheet, required_end_row, *, reserve_rows=100,
                        max_batch_insert=50, expected_max=None, probe_col="B", grid=None,
                        before_expand=None) -> dict:
    if (not all(type(n) is int for n in (required_end_row, reserve_rows, max_batch_insert))
            or not 1 <= required_end_row <= _MAX_ROWS or reserve_rows < 0
            or not 1 <= max_batch_insert <= 50):
        raise ValueError("扩容参数无效，每批仅可插入 1–50 行")
    def measure(hint):
        return detect_max_physical_row(page, target_sheet, hint_row=hint, probe_col=probe_col, grid=grid)

    before = current = measure(expected_max or 100)
    if expected_max is not None and current != expected_max:
        raise RuntimeError("扩容前物理行数已变化，请重新预演")
    if current < required_end_row:
        goal = required_end_row + reserve_rows
        if goal > _MAX_ROWS:
            raise ValueError("扩容超出工作表行数上限")
        while current < goal:
            if grid is not None or _has_expand_board(page):
                step = min(max_batch_insert, goal - current)
                if before_expand:
                    before_expand(current, step)
                _expand_via_board(page, target_sheet, current, step, probe_col, grid)
            else:
                if current < 3:
                    raise RuntimeError("未确认明细区域，禁止选择表头扩容")
                step = min(max_batch_insert, goal - current, current - 2)
                _insert_bottom(page, target_sheet, current, step)
            actual = measure(current + step)
            if actual != current + step:
                raise RuntimeError(f"扩容增长异常，预期 {current + step} 行，实际 {actual} 行，停止操作")
            current = actual
    return {"expanded": current > before, "before_max": before,
            "after_max": current, "added": current - before}
