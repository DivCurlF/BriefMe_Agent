"""受控的小批追加。提交事件后遇到异常绝不重放。"""
from __future__ import annotations

import math
from typing import Sequence

from . import bulk, reader, speed, verify
from .browser import wait_for_sheet_ready
from .config import validate_doc_url
from .models import SinterRow
from .prepare import build_tsv_block, normalize_date, normalize_time
from .xlsx_reader import index_to_col_letters


def check_options(method, batch_size):
    if method not in ("turbo", "auto", "paste", "cell") or not 1 <= batch_size <= 100:
        raise ValueError("method 必须为 turbo/auto/paste/cell，批次为 1～100 行")


def _check_focus(page, sheet, address, target):
    reader.require_active(page, sheet)
    if not target.evaluate("""(el, ref) => {
        const box = document.querySelector('input.bar-label');
        return box && box.value.trim().replaceAll('$','').toUpperCase() === ref
            && (el === document.activeElement || el.contains(document.activeElement));
    }""", address):
        raise RuntimeError(f"{address} 焦点或选区未确认")


def _focus(page, sheet, address, selector):
    reader.require_active(page, sheet)
    reader.select_address(page, address)
    target = page.locator(selector)
    target.focus(timeout=3000)
    _check_focus(page, sheet, address, target)
    return target


def _paste(page, sheet, start, rows, diagnostics):
    if speed.fast():
        text, _ = build_tsv_block(rows)
        bulk.paste(page, sheet, f"A{start}", text)
        diagnostics["native_paste"] = True
        return _confirm_paste(page, sheet, start, rows, diagnostics)
    # 用私有 DataTransfer 避免把系统剪贴板中其他程序的内容误贴到文档。
    target = _focus(page, sheet, f"A{start}", "#CopyPasteDiv")
    text, _ = build_tsv_block(rows)
    prevented = target.evaluate("""(el, text) => {
        if (!el.contains(document.activeElement)) throw Error('paste focus lost');
        const data = new DataTransfer();
        data.setData('text/plain', text);
        return !el.dispatchEvent(new ClipboardEvent('paste', {
            clipboardData: data, bubbles: true, cancelable: true, composed: true
        }));
    }""", text)
    # preventDefault 仅用于诊断。先保持焦点不动，让网页处理异步粘贴，再操作名称框。
    diagnostics["paste_default_prevented"] = bool(prevented)
    return _confirm_paste(page, sheet, start, rows, diagnostics)


def _confirm_paste(page, sheet, start, rows, diagnostics):
    reader.require_unblocked(page)
    verify.wait_saved(page, sheet)
    reader.require_unblocked(page)
    first = reader.read_cell_via_formula_bar(page, f"A{start}", wait_nonempty_s=4.0)
    if first == "" and speed.fast():
        # 切换标签或大块粘贴后公式栏可能滞后一拍，移开再回选 A{start} 复读一次。
        reader.read_cell_via_formula_bar(page, f"B{start}", wait_nonempty_s=1.0)
        first = reader.read_cell_via_formula_bar(page, f"A{start}", wait_nonempty_s=2.5)
    if first is None or (first and normalize_date(first) != rows[0].date_str):
        raise RuntimeError("粘贴首格读值异常，请人工核查")
    block = verify.read_block(page, sheet, start, len(rows))
    if first or any(any(line) for line in block):
        verify.match_block(block, start, rows)
        return True
    if not _confirmed_blank(block, len(rows)):
        raise RuntimeError("粘贴后未读取完整矩形，禁止回退")
    # 空回读仍可能是延迟同步。刷新后重新检查整个矩形；混合结果禁止回退。
    verify.wait_saved(page, sheet)
    validate_doc_url(page.url)
    page.reload(wait_until="domcontentloaded", timeout=60000)
    validate_doc_url(page.url)
    wait_for_sheet_ready(page)
    verify.check_document(page)
    reader.activate(page, sheet)
    verify.wait_saved(page, sheet)
    first = reader.read_cell_via_formula_bar(page, f"A{start}", wait_nonempty_s=5.0)
    if first is None:
        raise RuntimeError("刷新后首格不可读，禁止回退")
    block = verify.read_block(page, sheet, start, len(rows))
    if first or any(any(line) for line in block):
        verify.match_block(block, start, rows)
        diagnostics["paste_after_reload"] = True
        return True
    if not _confirmed_blank(block, len(rows)):
        raise RuntimeError("刷新后未读取完整矩形，禁止回退")
    diagnostics["paste_result"] = "empty_before_and_after_reload"
    return False


def _confirmed_blank(block, count):
    return len(block) == count and all(len(line) == 19 and all(v == "" for v in line) for line in block)


def _write_cell(page, sheet, address, text):
    # 行内仅检查本地选区、空值和提交焦点。云端保存由明细行或汇总行统一等待。
    editor = _focus(page, sheet, address, "#alloy-simple-text-editor")
    if editor.inner_text(timeout=2000).strip():
        raise RuntimeError(f"{address} 非空，停止")
    reader.require_unblocked(page)
    editor.fill(text, timeout=3000)
    _check_focus(page, sheet, address, editor)
    editor.press("Enter", timeout=3000)
    # 给前端一个渲染周期处理 Enter，避免下一次名称框跳转抢走编辑焦点。
    page.wait_for_timeout(50)


def _write_cells(page, sheet, start, rows, diagnostics):
    for number, row in enumerate(rows, start):
        diagnostics["current_row"] = number
        verify.require_empty(page, sheet, number, 1)
        for col, text in enumerate(row.to_tsv_cells()):
            if not text:
                continue
            address = f"{index_to_col_letters(col)}{number}"
            try:
                _write_cell(page, sheet, address, text)
            except Exception as exc:
                raise RuntimeError(f"{sheet} {address} 提交状态待核对，禁止重放。{exc}") from exc
        verify.wait_saved(page, sheet)
        verify.verify_rows(page, sheet, number, [row])
        diagnostics["last_verified_row"] = number
        diagnostics.pop("current_row")


def write_batch(page, sheet: str, start: int, rows: Sequence[SinterRow], *,
                method="auto", batch_size=50, diagnostics=None) -> str:
    check_options(method, batch_size)
    if start < 3 or not 1 <= len(rows) <= batch_size:
        raise ValueError("写入区域超出限制")
    for row in rows:
        if (normalize_date(row.date_str) != row.date_str
                or normalize_time(row.time_str) != row.time_str
                or row.material != "自产烧结矿" or len(row.values) != 16
                or not any(v is not None for v in row.values)
                or any(v is not None and not math.isfinite(v) for v in row.values)):
            raise ValueError("明细不符合 19 列纯值格式")
    verify.check_document(page)
    reader.require_active(page, sheet)
    if diagnostics is None:
        diagnostics = {}
    if not speed.fast() or method == "cell":
        verify.require_empty(page, sheet, start, len(rows))
    if speed.active():
        while speed.fast() and method != "cell":
            diagnostics["method"] = "turbo"
            try:
                verify.require_empty(page, sheet, start, len(rows), for_write=True)
                ok = _paste(page, sheet, start, rows, diagnostics)
            except bulk.Unavailable as exc:
                reason = str(exc)
            else:
                if ok:
                    diagnostics["readback_verified"] = True
                    return "turbo"
                reason = "粘贴后及刷新后均确认整个区域为空"
            speed.choose(page, sheet, f"A{start}:S{start+len(rows)-1} · {reason}")
            if not speed.fast():
                verify.require_empty(page, sheet, start, len(rows))
        method = "cell"
    if method != "cell":
        diagnostics["method"] = "paste"
        if _paste(page, sheet, start, rows, diagnostics):
            return "paste"
        if method == "paste":
            raise RuntimeError("粘贴无效，未启用逐格回退")
        verify.require_empty(page, sheet, start, len(rows))
    diagnostics["method"] = "cell"
    _write_cells(page, sheet, start, rows, diagnostics)
    return "cell"
