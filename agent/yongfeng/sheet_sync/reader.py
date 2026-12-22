"""腾讯文档只读探路模块（Phase 2：绝不执行任何写入或粘贴操作）。

职责：
1. 识别当前文档全部工作表 tab 名称与激活状态；
2. 按完整名称精确切换到目标主表（绝不误选 `(副本)`）；
3. 通过「名称框」定位单元格/区域并经剪贴板只读回读（Ctrl+C）；
4. 可选触发「导出本地 Excel (.xlsx)」用于全量历史 XML 解析；
5. 输出结构化 ProbeReport 供人工审核 Phase 2 Go/No-Go。
"""
from __future__ import annotations

import logging
import math
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import speed
from .config import EXPECTED_COL_COUNT, PERIOD_SHEETS, SHEET_MAPPINGS, DOC_URL, validate_doc_url
from .models import ProbeReport, ProbeSheetReport, SinterRow
from .prepare import matches_expected_row, normalize_date, normalize_time
from .xlsx_reader import index_to_col_letters

logger = logging.getLogger(__name__)

# 工作表标签候选选择器（优先腾讯文档实测 DOM，保留兼容回退）
_TAB_ITEM_SELECTORS = (
    ".docs-tab-bar .tab-bar-item",
    ".sheet-tab-bar [role='tab']",
    "[class*='sheet-tab'] [class*='tab-item']",
    "[class*='tab-bar'] [class*='tab-name']",
    "[class*='sheet-tab-item']",
    "[data-tab-id]",
)

# 名称框候选选择器（腾讯文档实测为 input.bar-label，位于公式栏左侧）
_NAME_BOX_SELECTORS = (
    "input.bar-label",
    "input[class*='name-box']",
    "input[class*='namebox']",
    "input[aria-label*='名称框']",
    "[class*='name-box'] input",
    "[class*='namebox'] input",
    "[data-testid*='name-box'] input",
)

_FORMULA_BAR_SELECTORS = (
    "#alloy-simple-text-editor",
    ".formula-input",
)

_ACTIVE_CLASS_HINTS = ("active", "selected", "current", "checked")


def _clean_text(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def list_sheet_tabs(page: Any) -> List[Dict[str, Any]]:
    """读取页面底部所有工作表标签，返回 [{name, active, selector, index}]。"""
    for sel in _TAB_ITEM_SELECTORS:
        try:
            loc = page.locator(sel)
            count = loc.count()
        except Exception:
            continue
        if count <= 0:
            continue

        tabs: List[Dict[str, Any]] = []
        seen_names = set()
        if speed.fast():
            items = loc.evaluate_all("""els => els.map(el =>
                [el.innerText, el.getAttribute('aria-selected'), el.className])""")
            for idx, (label, aria, css) in enumerate(items):
                name = _clean_text(label)
                if name:
                    classes = set(re.split("[^a-z]+", str(css).lower()))
                    active = aria == "true" or bool(classes & set(_ACTIVE_CLASS_HINTS))
                    tabs.append(dict(name=name, active=active, selector=sel, index=idx))
            if tabs:
                return tabs
            continue
        for idx in range(count):
            item = loc.nth(idx)
            try:
                name = _clean_text(item.inner_text(timeout=2000))
            except Exception:
                continue
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            active = _is_tab_element_active(item)
            tabs.append({"name": name, "active": active, "selector": sel, "index": idx})
        if tabs:
            return tabs
    return []


def _is_tab_element_active(locator: Any) -> bool:
    try:
        aria = str(locator.get_attribute("aria-selected") or "").lower()
        if aria == "true":
            return True
    except Exception:
        pass
    try:
        cls = str(locator.get_attribute("class") or "").lower()
        if any(h in re.split(r"[^a-z]+", cls) for h in _ACTIVE_CLASS_HINTS):
            return True
    except Exception:
        pass
    return False


def get_active_tab_name(page: Any) -> str:
    tabs = list_sheet_tabs(page)
    names = [t["name"] for t in tabs if t["active"]]
    return names[0] if len(names) == 1 else ""


SYNC_TIMEOUT_S = 60.0


def _wait_sheet_idle(page: Any, *, timeout_s: float = SYNC_TIMEOUT_S, poll_s: float = 0.4) -> None:
    """等待腾讯文档「正在同步内容...」与「公式计算中...」加载态消失。"""
    busy_selectors = ("text=正在同步内容", "text=公式计算中", "text=正在保存")
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        busy = False
        for sel in busy_selectors:
            try:
                loc = page.locator(sel)
                if any(loc.nth(i).is_visible() for i in range(loc.count())):
                    busy = True
                    break
            except Exception as exc:
                raise RuntimeError("无法确认文档同步状态") from exc
        if not busy:
            return
        time.sleep(poll_s)
    raise TimeoutError("腾讯文档仍在同步或计算")


@speed.timed("switch_sheet")
def switch_to_sheet_tab(page: Any, target_name: str, *, settle_s: float = 25.0) -> Tuple[bool, str]:
    """按完整工作表名精确切换 tab（绝不模糊匹配 `(副本)`）。返回 (switched, active_name)。"""
    _wait_sheet_idle(page)
    tabs = list_sheet_tabs(page)
    matched = [t for t in tabs if t["name"] == target_name]
    if not matched:
        return False, get_active_tab_name(page)

    require_unblocked(page)
    if speed.fast() and page.evaluate("() => document.activeElement?.id === 'alloy-rich-text-editor'"):
        page.keyboard.press("Escape")
    entry = matched[0]
    loc = page.locator(entry["selector"]).nth(entry["index"])
    try:
        loc.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    loc.click(timeout=5000)
    deadline = time.monotonic() + settle_s
    notified = False
    while time.monotonic() < deadline and get_active_tab_name(page) != target_name:
        if not notified and deadline - time.monotonic() < settle_s - 5:
            speed.progress(f"正在等待腾讯文档切换到 {target_name}")
            notified = True
        time.sleep(0.2 if notified else 0.05)
    _wait_sheet_idle(page)
    active = get_active_tab_name(page)
    return (active == target_name), active


def locate_name_box(page: Any) -> Optional[Any]:
    """查找腾讯文档左上角名称框输入框。"""
    for sel in _NAME_BOX_SELECTORS:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    return None


def _locate_formula_bar(page: Any) -> Optional[Any]:
    for sel in _FORMULA_BAR_SELECTORS:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    return None


def read_cell_via_formula_bar(
    page: Any,
    cell_ref: str,
    *,
    wait_nonempty_s: float = 0.0,
) -> Optional[str]:
    """通过名称框跳到单格并读取顶部公式栏文本（不依赖系统剪贴板，零干扰）。"""
    box = locate_name_box(page)
    fb = _locate_formula_bar(page)
    if box is None or fb is None:
        return None
    select_address(page, cell_ref)
    if wait_nonempty_s > 0:
        deadline = time.monotonic() + wait_nonempty_s
        while time.monotonic() < deadline:
            text = _clean_text(fb.inner_text(timeout=2000))
            if text:
                return text
            time.sleep(0.3)
    return _clean_text(fb.inner_text(timeout=2000))


def read_row_via_formula_bar(
    page: Any,
    row_num: int,
    *,
    col_count: int = EXPECTED_COL_COUNT,
    wait_first_nonempty_s: float = 10.0,
) -> Optional[List[str]]:
    """逐列通过名称框+公式栏读取一整行（首格可等待云端懒加载完成）。"""
    values: List[str] = []
    for col_idx in range(col_count):
        ref = f"{index_to_col_letters(col_idx)}{row_num}"
        val = read_cell_via_formula_bar(
            page,
            ref,
            wait_nonempty_s=wait_first_nonempty_s if col_idx == 0 else 0.0,
        )
        if val is None:
            return None
        values.append(val)
    return values


def read_range_via_clipboard(
    page: Any,
    cell_range: str,
    *,
    settle_s: float = 0.4,
) -> Optional[List[List[str]]]:
    """通过名称框定位区域并 Ctrl+C 只读回读剪贴板内容。

    返回二维字符串数组；若无法定位名称框或剪贴板不可读，返回 None（不误判为空白）。
    """
    box = locate_name_box(page)
    if box is None:
        return None

    sentinel = f"__BRIEFME_READ_SENTINEL_{int(time.time() * 1000)}__"
    try:
        page.evaluate("async (s) => { await navigator.clipboard.writeText(s); }", sentinel)
    except Exception as exc:
        logger.warning("写入剪贴板哨兵失败: %s", exc)
        return None

    try:
        page.bring_to_front()
    except Exception:
        pass

    box.click(timeout=3000)
    box.fill(cell_range, timeout=3000)
    box.press("Enter", timeout=3000)
    time.sleep(settle_s)
    _wait_sheet_idle(page)
    time.sleep(settle_s)

    page.keyboard.press("Control+c")
    time.sleep(settle_s)

    try:
        copied = page.evaluate("async () => await navigator.clipboard.readText()")
    except Exception as exc:
        logger.warning("读取剪贴板失败: %s", exc)
        return None

    if copied == sentinel:
        # 剪贴板未被复制动作更新：说明选区复制未生效，不能误判为空白区域
        return None

    text = str(copied or "").replace("\r\n", "\n").replace("\r", "\n")
    if text == "":
        return [[""]]
    lines = text.split("\n")
    if len(lines) > 1 and lines[-1] == "":
        lines = lines[:-1]
    return [line.split("\t") for line in lines]


def is_copied_matrix_empty(matrix: Optional[List[List[str]]]) -> Optional[bool]:
    """判断回读的矩阵是否全空；matrix 为 None（读取失败）时返回 None，绝不误判为空。"""
    if matrix is None:
        return None
    for row in matrix:
        for cell in row:
            if str(cell or "").strip() != "":
                return False
    return True


def _wait_menu(page, selector, timeout):
    try:
        page.locator(selector).first.wait_for(state="visible", timeout=timeout)
    except Exception:
        pass  # 继续尝试其他语言或版本的菜单项


@speed.timed("export_dialog")
def _confirm_document_only(page, download):
    """只在当前下载尚未开始时处理附件提示。整体超时由 expect_download 控制。"""
    button = page.get_by_text("仅导出文档", exact=True).filter(visible=True)
    while not download.is_done():
        validate_doc_url(page.url)
        if button.count() == 1 and not download.is_done():
            button.click(timeout=3000)
            return
        page.wait_for_timeout(180)


def export_sheet_xlsx(page: Any, export_dir: Path, *, timeout_ms: int = 60000) -> Optional[Path]:
    """尝试通过腾讯文档网页菜单「文件 → 导出为 → 本地 Excel」下载副本到独立目录。"""
    validate_doc_url(page.url)
    export_dir.mkdir(parents=True, exist_ok=True)
    menu_triggers = (
        "#main-menu-file",
        ".menu-button-file",
        "button:has-text('文件')",
        "[aria-label*='更多']",
    )
    export_triggers = (
        ".mainmenu-submenu-exportAs",
        "text=导出为",
        "text=下载",
    )
    xlsx_triggers = (
        ".mainmenu-item-export-local",
        "text=本地Excel表格",
        "text=本地 Excel 表格",
        "text=Microsoft Excel",
        "text=Excel 工作簿 (.xlsx)",
    )

    # 新版文档不一定显示自动保存说明。以文件菜单可用为准，保存和下载仍独立验收。
    opened = False
    for sel in menu_triggers:
        try:
            loc = page.locator(sel)
            if sel == "#main-menu-file":
                try:
                    loc.first.wait_for(state="visible", timeout=20000)
                except Exception:
                    pass
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=3000)
                _wait_menu(page, export_triggers[0], 800)
                opened = True
                break
        except Exception:
            continue
    if not opened:
        return None

    for sel in export_triggers:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.hover(timeout=3000)
                _wait_menu(page, xlsx_triggers[0], 1000)
                break
        except Exception:
            continue

    for sel in xlsx_triggers:
        validate_doc_url(page.url)
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                with page.expect_download(timeout=timeout_ms) as dl_info:
                    loc.first.click(timeout=3000)
                    _confirm_document_only(page, dl_info)
                dl = dl_info.value
                validate_doc_url(page.url)
                out_path = export_dir / "tencent_docs_export.xlsx"
                if out_path.exists():
                    raise FileExistsError(out_path)
                dl.save_as(str(out_path))
                return out_path
        except (ValueError, FileExistsError):
            raise
        except Exception:
            continue
    return None


def probe_document(
    page: Any,
    *,
    doc_url: str = DOC_URL,
    expected_last_rows: Optional[Dict[str, Tuple[int, SinterRow, int]]] = None,
    export_dir: Optional[Path] = None,
) -> ProbeReport:
    """对正式文档执行完整的 Phase 2 只读探路，不修改任何单元格。

    expected_last_rows: {target_sheet_name: (last_row_num, expected_last_row, check_empty_count)}
    """
    doc_id = validate_doc_url(doc_url)
    report = ProbeReport(doc_id=doc_id, doc_url=doc_url, logged_in=True)

    tabs = list_sheet_tabs(page)
    report.all_tabs = [t["name"] for t in tabs]
    if not report.all_tabs:
        report.errors.append("未能识别腾讯文档底部工作表标签列表")

    if export_dir is not None:
        exported = export_sheet_xlsx(page, export_dir)
        if exported is not None:
            report.exported_xlsx = str(exported)

    end_col = index_to_col_letters(EXPECTED_COL_COUNT - 1)
    expected_map = expected_last_rows or {}

    for mapping in SHEET_MAPPINGS:
        sr = ProbeSheetReport(target_sheet=mapping.target_sheet)
        sr.found_tab = mapping.target_sheet in report.all_tabs
        if not sr.found_tab:
            sr.error = f"未找到目标主表标签: {mapping.target_sheet}"
            report.sheets.append(sr)
            continue

        switched, active_name = switch_to_sheet_tab(page, mapping.target_sheet)
        sr.activated = switched
        sr.active_tab_text = active_name
        if not switched:
            sr.error = f"切换工作表失败，当前激活为 {active_name!r}"
            report.sheets.append(sr)
            continue

        if mapping.target_sheet in expected_map:
            last_row_num, exp_row, empty_count = expected_map[mapping.target_sheet]
            sr.last_row_checked = last_row_num
            last_range = f"A{last_row_num}:{end_col}{last_row_num}"
            copied_last = read_range_via_clipboard(page, last_range)
            if copied_last is not None and copied_last:
                row_vals = copied_last[0]
            else:
                row_vals = read_row_via_formula_bar(
                    page, last_row_num, col_count=EXPECTED_COL_COUNT, wait_first_nonempty_s=12.0
                )
            if not row_vals:
                sr.last_row_matched = False
                sr.error = f"无法通过名称框回读末行 {last_range}"
            else:
                sr.last_row_values = row_vals
                sr.last_row_matched = matches_expected_row(row_vals, exp_row)
                if not sr.last_row_matched:
                    sr.error = f"末行 {last_range} 回读内容与离线基线不一致"

            if empty_count > 0:
                start_r = last_row_num + 1
                end_r = start_r + empty_count - 1
                sr.target_empty_range = f"A{start_r}:{end_col}{end_r}"
                copied_empty = read_range_via_clipboard(page, sr.target_empty_range)
                if (copied_empty is None or len(copied_empty) != empty_count
                        or any(len(r) != EXPECTED_COL_COUNT for r in copied_empty)):
                    # 单格回读时同样检查完整的 A:S。
                    probe_cols = range(EXPECTED_COL_COUNT)
                    matrix: List[List[str]] = []
                    read_failed = False
                    for r in range(start_r, end_r + 1):
                        r_vals: List[str] = []
                        for c_idx in probe_cols:
                            v = read_cell_via_formula_bar(page, f"{index_to_col_letters(c_idx)}{r}")
                            if v is None:
                                read_failed = True
                                break
                            r_vals.append(v)
                        if read_failed:
                            break
                        matrix.append(r_vals)
                    copied_empty = None if read_failed else matrix
                if copied_empty is None:
                    sr.target_area_is_empty = False
                    if not sr.error:
                        sr.error = f"无法回读待写空区 {sr.target_empty_range}"
                else:
                    sr.target_empty_values = copied_empty
                    sr.target_area_is_empty = is_copied_matrix_empty(copied_empty)
                    if sr.target_area_is_empty is False and not sr.error:
                        sr.error = f"待写区域 {sr.target_empty_range} 非空，禁止写入"

        report.sheets.append(sr)

    return report


_period_target = ContextVar("period_target", default=None)


@contextmanager
def period_scope(page, sheet):
    """仅在当前同步上下文内授权一张指定副表，退出时恢复主表限制。"""
    validate_doc_url(page.url)
    if sheet not in PERIOD_SHEETS.values():
        raise ValueError("非白名单副表")
    token = _period_target.set((page, sheet))
    try:
        yield
    finally:
        _period_target.reset(token)


def _check_target(page, target_sheet):
    validate_doc_url(page.url)
    period = _period_target.get()
    if period is not None:
        if page is not period[0] or target_sheet != period[1]:
            raise ValueError("超出副表授权范围")
    elif target_sheet not in {m.target_sheet for m in SHEET_MAPPINGS}:
        raise ValueError("非白名单主表")


def require_active(page, target_sheet: str) -> None:
    _check_target(page, target_sheet)
    if get_active_tab_name(page) != target_sheet:
        raise RuntimeError("激活工作表已改变或不唯一")


def activate(page, target_sheet: str) -> None:
    _check_target(page, target_sheet)
    if get_active_tab_name(page) != target_sheet:
        if not switch_to_sheet_tab(page, target_sheet)[0]:
            raise RuntimeError(f"无法确认已切换到 {target_sheet}，已停止")
    _wait_sheet_idle(page)
    require_active(page, target_sheet)


class ModalBlocked(RuntimeError):
    """模态框出现后只允许等待或核查，不能假定上一次写入失败。"""


def require_unblocked(page):
    modal = visible_modal_text(page)
    if modal:
        raise ModalBlocked(f"腾讯文档弹窗遮罩阻塞操作：{modal}")


def visible_modal_text(page: Any) -> str:
    """读取当前覆盖页面的腾讯文档模态弹窗文本；无遮罩或非真实页面时返回空字符串。"""
    if not callable(getattr(page, "evaluate", None)):
        return ""
    try:
        res = page.evaluate("""() => {
            const masks = [...document.querySelectorAll(
                '.dui-modal-mask-visible, .dui-modal-mask-display, .dui-modal-mask[aria-hidden="false"], [aria-modal="true"], dialog[open]')];
            const activeMask = masks.some(el => {
                const st = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden';
            });
            if (!activeMask) return '';
            const texts = [...document.querySelectorAll('.dui-modal-visible, [role="dialog"]')]
                .filter(el => {
                    const st = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden';
                })
                .map(el => (el.innerText || '').trim().replace(/\\s+/g, ' '))
                .filter(Boolean);
            return (texts[0] || '检测到未关闭的模态弹窗').slice(0, 140);
        }""")
        return res if isinstance(res, str) else ""
    except Exception as exc:
        raise RuntimeError("无法检查腾讯文档弹窗，已停止操作") from exc


def select_address(page, ref: str) -> None:
    """名称框提交后等待地址及公式栏连续两帧稳定。超时不能当作空值。"""
    validate_doc_url(page.url)
    if not re.fullmatch(r"[A-T][1-9][0-9]*", ref):
        raise ValueError("非法单格地址")
    require_unblocked(page)
    box = page.locator("input.bar-label").first
    try:
        box.click(timeout=3000)
    except Exception as exc:
        modal = visible_modal_text(page)
        if modal:
            raise ModalBlocked(f"腾讯文档弹窗遮罩阻塞操作：{modal}") from exc
        raise
    box.fill(ref, timeout=3000)
    box.press("Enter", timeout=3000)
    stable = page.wait_for_function("""async ref => {
        const sample = () => {
            const box = document.querySelector('input.bar-label');
            const bar = document.querySelector('#alloy-simple-text-editor');
            if (!bar || !box || document.activeElement === box ||
                box.value.trim().replaceAll('$','').toUpperCase() !== ref) return null;
            return bar.innerText;
        };
        const before = sample();
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        return before !== null && before === sample();
    }""", arg=ref, timeout=4000)
    stable.dispose()
    # 防止名称框地址已更新但公式栏文本尚未从上一格清空的 1~2 帧竞态
    time.sleep(0.08)
    validate_doc_url(page.url)


def read_cells(page, number: int) -> list[str]:
    if speed.fast():
        from . import bulk
        sheet = get_active_tab_name(page)
        try:
            return bulk.copy(page, sheet, number, 1)[0]
        except bulk.Unavailable:
            speed.count("read_fallback")
    return read_cells_individually(page, number)


def read_cells_individually(page, number):
    values = read_row_via_formula_bar(page, number, wait_first_nonempty_s=0)
    if values is None or len(values) != EXPECTED_COL_COUNT:
        raise RuntimeError(f"R{number} 未能读取完整行")
    return values


def live_row(page, number: int) -> SinterRow:
    return _parse_live_row(page, number, read_cells(page, number))


def _parse_live_row(page, number, cells):
    cleaned = [str(v or "").strip() for v in cells]
    date_text = cleaned[0]
    # 合并日期由上一非空 A 格提供，不能跨越空行或吞掉错误日期。
    prev = number
    while not date_text and prev > 3:
        prev -= 1
        date_text = read_cell_via_formula_bar(page, f"A{prev}")
        if date_text is None or not read_cell_via_formula_bar(page, f"B{prev}"):
            raise ValueError(f"R{number} 日期继承遇到断行")
    day, clock = normalize_date(date_text), normalize_time(cleaned[1])
    if not day or not clock or not cleaned[2] or not any(cleaned[3:]):
        raise ValueError(f"R{number} 记录残缺")
    values = tuple(float(v.rstrip("%").strip()) if v else None for v in cleaned[3:])
    if any(v is not None and not math.isfinite(v) for v in values):
        raise ValueError(f"R{number} 数值非法")
    return SinterRow(day, clock, cleaned[2], values, number)


def _editor_state(page):
    try:
        res = page.evaluate("""() => {
            const fb = document.querySelector('#alloy-simple-text-editor');
            if (!fb) return null;
            const box = document.querySelector('input.bar-label');
            const bolds = [...document.querySelectorAll('#toolbar-button-bold')];
            const visBold = bolds.find(el => {
                const r = el.getBoundingClientRect();
                return r.x >= 0 && r.y >= 0 && r.width > 0 && r.height > 0;
            }) || bolds[0];
            return {
                has_editor: true,
                cur_ref: box ? box.value.trim().replaceAll('$', '').toUpperCase() : '',
                fb_editable: fb.getAttribute('contenteditable'),
                bold_disabled: visBold ? visBold.getAttribute('aria-disabled') : null,
            };
        }""")
        return res if isinstance(res, dict) and res.get("has_editor") else None
    except Exception as exc:
        raise RuntimeError("无法确认单元格是否可编辑") from exc


def _editable(state):
    return state["fb_editable"] == "true" and state["bold_disabled"] == "false"


@speed.timed("range_ready")
def wait_range_editable(page, sheet, ref, *, timeout_s=12.0):
    """保留已核对的完整选区，连续三次确认就绪。不能跳到单格规避选区锁定。"""
    deadline = time.monotonic() + timeout_s
    ready = 0
    waited = False
    anchor = ref.split(":")[0]
    while True:
        require_active(page, sheet)
        require_unblocked(page)
        state = _editor_state(page)
        if not state or state["cur_ref"] not in (ref, anchor):
            raise RuntimeError(f"{ref} 选区已变化或无法确认，已停止写入")
        if _editable(state):
            ready += 1
            if ready == 3:
                return waited
        else:
            ready = 0
            if not waited:
                waited = True
                speed.count("range_wait")
                speed.progress(f"正在等待 {ref} 整个区域可编辑，尚未写入本批数据")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"{ref} 整个选区尚未进入可编辑状态，已停止写入")
        time.sleep(min(remaining, .1 if ready else .2))


def ensure_cell_editable(page, target_sheet: str, ref: str, *, timeout_s: float = 12.0) -> bool:
    """等待目标单元格所属远行分片真正进入可编辑状态，返回是否执行了跳转唤醒。"""
    if not callable(getattr(page, "evaluate", None)):
        return False
    require_active(page, target_sheet)
    require_unblocked(page)

    probe = _editor_state(page)
    if probe is None:
        if callable(getattr(page, "locator", None)) and callable(getattr(page, "is_closed", None)):
            raise RuntimeError("无法确认单元格是否可编辑")
        return False
    nudged = False
    target_ref = ref.strip().replace("$", "").upper()
    if probe.get("cur_ref") and probe.get("cur_ref") != target_ref:
        select_address(page, target_ref)
        nudged = True
        probe = _editor_state(page)
        if probe is None:
            raise RuntimeError("无法确认单元格是否可编辑")
    if probe.get("cur_ref") == target_ref and _editable(probe):
        require_unblocked(page)
        return nudged

    deadline = time.monotonic() + timeout_s
    retouched = False
    while time.monotonic() < deadline:
        require_active(page, target_sheet)
        require_unblocked(page)
        probe = _editor_state(page)
        if probe and probe.get("cur_ref") == target_ref and _editable(probe):
            return nudged
        # 超过 2.5 秒仍未解锁时，轻触一次表头下方 B3 再跳回目标格，触发远行分片重算可编辑态
        if not retouched and deadline - time.monotonic() < timeout_s - 2.5:
            retouched = True
            nudged = True
            try:
                select_address(page, "B3")
                time.sleep(0.25)
                select_address(page, target_ref)
            except ModalBlocked:
                raise
            except Exception:
                pass
        else:
            time.sleep(0.25)
    modal = visible_modal_text(page)
    if modal:
        raise RuntimeError(f"腾讯文档弹窗遮罩阻塞操作：{modal}")
    raise RuntimeError(f"{target_sheet} {ref} 尚未进入可编辑状态（可能受工作表保护或分片未加载完成），已停止写入")


def ensure_row_loaded(page, target_sheet: str, row_num: int, *, max_attempts: int = 5) -> bool:
    """触发并等待腾讯文档远行分片加载完成，防止刚切表直接读写远行时被视为空白或丢粘贴。"""
    if row_num < 3:
        return True
    require_active(page, target_sheet)
    val = read_cell_via_formula_bar(page, f"B{row_num}", wait_nonempty_s=2.5)
    if val:
        return True
    for _ in range(max_attempts):
        require_active(page, target_sheet)
        c_val = read_cell_via_formula_bar(page, f"C{row_num}", wait_nonempty_s=1.0)
        b_val = read_cell_via_formula_bar(page, f"B{row_num}", wait_nonempty_s=2.5)
        if b_val or c_val:
            return True
    return False


@speed.timed("locate_tail")
def find_live_last_row(page, target_sheet, hint_row=None, *, physical_max=1048576,
                       require_hint=False) -> tuple[int, SinterRow]:
    """B 列连续区间的指数定界和二分。写入前另以最新全表快照排除远距离空洞。"""
    activate(page, target_sheet)
    limit = physical_max
    if limit < 3:
        raise ValueError("工作表不足三行")

    def occupied(n, *, wait_s: float = 0.0):
        for attempt in range(2):
            value = read_cell_via_formula_bar(
                page,
                f"B{n}",
                wait_nonempty_s=wait_s if attempt == 0 else 0.0,
            )
            if value is None:
                raise RuntimeError(f"B{n} 读取失败")
            if value:
                if not normalize_time(value):
                    raise ValueError(f"B{n} 时间非法")
                return True
            if not attempt:
                time.sleep(0.35)
                _wait_sheet_idle(page)
        return False

    # 同一轮新导出或上批验收给出的末行提示，实时检查前后边界和整行。
    fast_hint = speed.fast() and hint_row and 3 <= hint_row <= limit
    ready = fast_hint and occupied(hint_row, wait_s=2.0)
    if fast_hint and not ready:
        # 远行分片加载后公式栏可能仍停在跳转时的空值。离开再定位，仍须核对完整区块。
        speed.count("tail_recheck")
        speed.progress(f"{target_sheet} · 正在重新读取第 {hint_row} 行")
        for _ in range(15 if require_hint else 3):
            require_active(page, target_sheet)
            read_cell_via_formula_bar(page, f"C{hint_row}", wait_nonempty_s=1.0)
            if occupied(hint_row, wait_s=2.0):
                ready = True
                break
    if require_hint and fast_hint and not ready:
        raise ValueError(f"{target_sheet} 导出的第 {hint_row} 行在网页中仍为空，无法确认末行")
    if ready:
        from . import bulk
        start = max(3, hint_row - 1)
        end = min(limit, hint_row + 4)
        try:
            block = bulk.copy(page, target_sheet, start, end - start + 1)
        except (bulk.Unavailable, RuntimeError) as exc:
            if isinstance(exc, RuntimeError) and not isinstance(exc, bulk.Unavailable) and "名称框未选中" not in str(exc):
                raise
            speed.count("read_fallback")
        else:
            idx = hint_row - start
            if not any(any(line) for line in block[idx + 1:]):
                tail = _parse_live_row(page, hint_row, block[idx])
                if idx and _parse_live_row(page, start, block[0]).key >= tail.key:
                    raise ValueError("末行时间重复或倒序")
                require_active(page, target_sheet)
                return hint_row, tail

    if not occupied(3, wait_s=5.0):
        raise ValueError("主表缺少首条明细")
    lo, step = 3, 1
    # 首次实测的历史位置仅是搜索起点；跳到远行时会触发云端懒加载，需给足等待时间。
    if hint_row is None:
        hint_row = dict(zip((m.target_sheet for m in SHEET_MAPPINGS), (1508, 1784)))[target_sheet]
    if 3 < hint_row <= limit:
        if occupied(hint_row, wait_s=2.0 if fast_hint else 12.0):
            lo = hint_row
        elif fast_hint:
            # 历史提示大于当前末行（例如回滚）时，先尝试向前跨 50 行再二分，避免从第 3 行重新倍增。
            back = max(3, hint_row - 50)
            if back > 3 and occupied(back, wait_s=2.0):
                lo = back
                hi = hint_row
            else:
                hi = hint_row
            if lo < hi:
                while hi > lo + 1:
                    mid = (hi + lo) // 2
                    if occupied(mid):
                        lo = mid
                    else:
                        hi = mid
                _wait_sheet_idle(page)
                tail = live_row(page, lo)
                if lo > 3 and live_row(page, lo - 1).key >= tail.key:
                    raise ValueError("末行时间重复或倒序")
                if hi > lo and (any(read_cells(page, hi)) or any(
                        occupied(n) for n in range(hi + 1, min(limit, hi + 3) + 1))):
                    raise ValueError(f"R{hi} 附近存在空洞或残缺记录")
                require_active(page, target_sheet)
                return lo, tail
    hi = min(limit, lo + step)
    while hi > lo and occupied(hi):
        if hi == limit:
            lo = hi
            break
        step *= 2
        lo, hi = hi, min(limit, hi + step)
    while hi > lo + 1:
        mid = (hi + lo) // 2
        if occupied(mid):
            lo = mid
        else:
            hi = mid
    _wait_sheet_idle(page)
    tail = live_row(page, lo)
    if lo > 3 and live_row(page, lo - 1).key >= tail.key:
        raise ValueError("末行时间重复或倒序")
    if hi > lo and (any(read_cells(page, hi)) or any(
            occupied(n) for n in range(hi + 1, min(limit, hi + 3) + 1))):
        raise ValueError(f"R{hi} 附近存在空洞或残缺记录")
    require_active(page, target_sheet)
    return lo, tail
