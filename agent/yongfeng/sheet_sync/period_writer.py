"""整期替换。先验证清框线与清内容的实际范围，再写明细、汇总。"""
from __future__ import annotations

import math
from dataclasses import replace
from itertools import groupby

from . import bulk, formatting, reader, speed, verify, writer
from uuid import uuid4
from .config import PERIOD_SHEETS
from .period import LABELS, data_matches, old_summary_row, summary_cells
from .prepare import normalize_date, normalize_time
from .xlsx_reader import index_to_col_letters


def _select(page, plan):
    reader.require_active(page, plan.sheet)
    # 先离开 A3，避免越界拒跳后仍误认左上角选中。
    reader.select_address(page, f"B{plan.clear_end}")
    ref = f"A3:S{plan.clear_end}"
    formatting.select_range(page, ref)
    formatting._guard(page, plan.sheet, ref)
    return ref


def _check_cleared(before, current, plan, *, contents):
    old = before[plan.sheet]
    new = current[plan.sheet]
    if new.borders is None or any(3 <= r <= plan.clear_end and c < 19 for r, c in new.borders):
        raise RuntimeError(f"{plan.sheet} 清理区仍有框线或缺少边框信息")
    # 只在清框线时允许共享边迁移。后续清值使用 no_lines 快照严格比对。
    clearing = not contents and plan.needs_border_clear(old)
    verify.verify_border_changes(old, new, [(3, plan.clear_end)] if clearing else [])
    blank = replace(old, borders=new.borders,
                    cells=verify.outside(old.cells, plan.clear_end) if contents else old.cells)
    verify.verify_snapshots({**before, plan.sheet: blank}, current, appended={})


def _same_value(old, row, col, text):
    kind, value, formula = old.cells[row, col]
    if formula is not None or value in (None, ""):
        return False
    if text == value:
        return True
    if old.rows[row][0] != LABELS[0]:
        if col == 0:
            day = normalize_date(value, date1904=old.date1904)
            return day is not None and day == normalize_date(text, date1904=old.date1904)
        if col == 1:
            clock = normalize_time(value)
            return clock is not None and clock == normalize_time(text)
    if kind != "n":
        return False
    try:
        return math.isclose(float(value), float(text), rel_tol=0, abs_tol=1e-6)
    except ValueError:
        return False


def _clear_remaining(page, old, plan, remaining, record):
    """仅处理导出确认仍为原值的残留格，提交前再次核对实时公式栏。"""
    sheet = plan.sheet
    reader.activate(page, sheet)
    for row, positions in groupby(sorted(remaining), key=lambda pos: pos[0]):
        record("clear_row", row=row)
        for _, col in positions:
            if sheet not in PERIOD_SHEETS.values() or not (3 <= row <= plan.clear_end and 0 <= col < 19):
                raise ValueError("禁止清理副表计划外单元格")
            address = f"{index_to_col_letters(col)}{row}"
            editor = writer._focus(page, sheet, address, "#alloy-simple-text-editor")
            text = editor.inner_text(timeout=2000).strip()
            if not text:
                continue  # Delete 延迟生效，最终仍需导出确认全空
            if not _same_value(old, row, col, text):
                raise RuntimeError(f"{sheet} {address} 实时内容已变化，停止清理")
            editor.fill("", timeout=3000)
            writer._check_focus(page, sheet, address, editor)
            editor.press("Enter", timeout=3000)
            page.wait_for_timeout(50)
        verify.wait_saved(page, sheet)


def _finish_delete(page, before, plan, directory, record):
    sheet = plan.sheet
    old = before[sheet]
    candidates = {(r, c): cell for (r, c), cell in old.cells.items()
                  if 3 <= r <= plan.clear_end and 0 <= c < 19 and cell[1] not in (None, "")}
    if not candidates:
        raise RuntimeError("未找到可确认的旧数据")
    r, c = min(candidates)
    address = f"{index_to_col_letters(c)}{r}"
    reader.require_active(page, sheet)
    probe = reader.read_cell_via_formula_bar(page, address)
    if probe is None:
        raise RuntimeError(f"{sheet} {address} 删除后无法回读")
    # 首格为空仍可能只删了一部分。导出只允许原值消失，禁止把并发编辑当作残留。
    current = verify.snapshot(page, directory / ("after_delete" if probe else "cleared"))
    remaining = {pos: cell for pos, cell in candidates.items() if pos in current[sheet].cells}
    if remaining:
        expected = replace(old, cells={**verify.outside(old.cells, plan.clear_end), **remaining})
        verify.verify_snapshots({**before, sheet: expected}, current, appended={})
        record("clear_fallback", probe=address, probe_empty=not probe, count=len(remaining))
        _clear_remaining(page, old, plan, remaining, record)
        current = verify.snapshot(page, directory / ("cleared" if probe else "cleared_after_fallback"))
    _check_cleared(before, current, plan, contents=True)


@speed.timed("clear")
def _clear_fast(page, before, plan, directory, record):
    """提交一个与旧区域等大的空 TSV，绝不对仅显示左上角的选区盲发 Delete。"""
    sheet = plan.sheet
    old = before[sheet]
    rows = plan.clear_end - 2
    positions = {pos for pos, cell in old.cells.items()
                 if 3 <= pos[0] <= plan.clear_end and pos[1] < 19 and cell[1] not in (None, "")}
    while speed.fast():
        try:
            block = bulk.copy(page, sheet, 3, rows, for_write=True)
            for r, line in enumerate(block, 3):
                for c, value in enumerate(line):
                    if (r, c) in positions:
                        if not _same_value(old, r, c, value.strip()):
                            raise RuntimeError(f"副表 R{r}C{c+1} 实时值发生变化，停止清理")
                    elif value:
                        raise RuntimeError("副表出现额外内容，停止清理")
            bulk.paste(page, sheet, "A3", "\n".join(["\t" * 18] * rows))
        except bulk.Unavailable as exc:
            reason = str(exc)
        else:
            verify.wait_saved(page, sheet)
            current = verify.snapshot(page, directory / ("clear_" + uuid4().hex))
            if current[sheet].cells != old.cells:
                _check_cleared(before, current, plan, contents=True)
                return
            verify.verify_snapshots(before, current, appended={})
            reader.activate(page, sheet)
            reason = "整块清空未生效，导出确认旧数据未变"
        speed.choose(page, sheet, f"A3:S{plan.clear_end} · {reason}", baseline=before)
    _clear_remaining(page, old, plan, positions, record)
    current = verify.snapshot(page, directory / "cleared_by_cell")
    _check_cleared(before, current, plan, contents=True)


def _summary(page, plan, directory):
    sheet = plan.sheet
    while speed.fast():
        try:
            bulk.paste(page, sheet, f"A{plan.end}", "\t".join(plan.summary))
        except bulk.Unavailable as exc:
            reason = str(exc)
        else:
            verify.wait_saved(page, sheet)
            current = verify.snapshot(page, directory / ("summary_" + uuid4().hex))
            if data_matches(current[sheet], plan):
                return current
            if any(r == plan.end and c < 19 for r, c in current[sheet].cells):
                raise RuntimeError("副表汇总或明细回读异常，禁止重放")
            reader.activate(page, sheet)
            verify.require_empty(page, sheet, plan.end, 1)
            reason = "副表汇总粘贴后仍为空"
        speed.choose(page, sheet, f"A{plan.end}:L{plan.end} · {reason}")
        verify.require_empty(page, sheet, plan.end - 2, 3)
    for c, value in enumerate(plan.summary):
        cell = f"{index_to_col_letters(c)}{plan.end}"
        try:
            writer._write_cell(page, sheet, cell, value)
        except Exception as exc:
            raise RuntimeError(f"{sheet} 汇总 {cell} 提交状态待核对。{exc}") from exc
    verify.wait_saved(page, sheet)
    return None


def replace_period(page, plan, before, directory, *, method, batch_size, checkpoint=None, always_style=False):
    writer.check_options(method, batch_size)
    sheet = plan.sheet
    if (sheet not in PERIOD_SHEETS.values() or plan.action not in {"replace", "style"}
            or not plan.rows or plan.summary != summary_cells(plan.rows)
            or old_summary_row(before[sheet]) != plan.old_end):
        raise ValueError("非法副表替换范围")

    def record(stage, **details):
        if checkpoint is not None:
            checkpoint(stage, **details)

    if speed.active() and plan.action == "replace":
        from . import delta
        return delta.update_period(page, plan, before, directory, batch_size, record, always_style=always_style)

    reader.activate(page, sheet)
    old = before[sheet]
    if plan.summary_only(old):
        record("style")
        return formatting.summary_borders(page, sheet, plan.end)

    ref = _select(page, plan)
    if plan.needs_border_clear(old):
        record("clear_borders")
        formatting.clear_period_borders(page, sheet, ref)
    if speed.active() and plan.action == "style":
        record("style")
        return formatting.apply_period_style(page, sheet, plan.end)
    no_lines = verify.snapshot(page, directory / "no_lines")
    _check_cleared(before, no_lines, plan, contents=False)
    reader.activate(page, sheet)

    if plan.action == "replace" and any(3 <= r <= plan.clear_end and c < 19 and cell[1] not in (None, "")
                                        for (r, c), cell in old.cells.items()):
        record("clear_contents")
        if speed.active():
            _clear_fast(page, no_lines, plan, directory, record)
        else:
            _select(page, plan)
            if not page.evaluate("""() => {
                const el = document.activeElement;
                return el && !el.closest('input,textarea,#alloy-simple-text-editor,[role=dialog]')
                    && (!el.isContentEditable || !!el.closest('#CopyPasteDiv'));
            }"""):
                raise RuntimeError("副表选区焦点未确认")
            formatting._guard(page, sheet, ref)
            page.keyboard.press("Delete")
            verify.wait_saved(page, sheet)
            _finish_delete(page, no_lines, plan, directory, record)
        reader.activate(page, sheet)

    if plan.action == "replace":
        for offset in range(0, len(plan.rows), batch_size):
            rows = plan.rows[offset:offset + batch_size]
            audit = {"start": 3 + offset, "end": 2 + offset + len(rows)}
            record("details", batch=audit)
            used = writer.write_batch(page, sheet, 3 + offset, rows, method=method,
                                      batch_size=batch_size, diagnostics=audit)
            if method == "auto" and used == "cell":
                method = "cell"
            if not audit.get("readback_verified"):
                verify.verify_rows(page, sheet, 3 + offset, rows)

        record("summary", row=plan.end)
        verify.require_empty(page, sheet, plan.end - 2, 3)
        # 原 B 列可能是时间格式，汇总行 B 需要数值（或常规）格式。
        address = f"B{plan.end}"
        reader.select_address(page, address)
        if not formatting._optional_menu(page, sheet, address, "#toolbar-button-number-format",
                                         formatting.NUMERIC_FORMAT_LABEL):
            formatting._optional_menu(page, sheet, address, "#toolbar-button-number-format",
                                      formatting.GENERAL_FORMAT_LABEL)
        written = _summary(page, plan, directory)
        record("verify_data")
        if written is None:
            written = verify.snapshot(page, directory / "data")
        if not data_matches(written[sheet], plan):
            raise RuntimeError(f"{sheet} 明细、空行或静态汇总导出不一致，禁止继续")
        reader.activate(page, sheet)

    record("style")
    return formatting.apply_period_style(page, sheet, plan.end)
