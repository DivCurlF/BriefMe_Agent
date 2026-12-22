"""副表按连续变更行提交。在线旧值、整块回读和最终导出分别校验。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from itertools import groupby

from . import bulk, formatting, period, reader, speed, verify, writer
from .config import PERIOD_SHEETS, SHEET_MAPPINGS
from .prepare import normalize_date, normalize_time
from .xlsx_reader import index_to_col_letters

EMPTY = ("",) * 19


def _number(value):
    try:
        n = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError("数值单元格无法识别") from None
    if not n.is_finite():
        raise ValueError("数值单元格非有限值")
    return n


def matches(values, expected):
    """允许日期、时间与数字的显示格式不同，保留空值与零的区别。"""
    if len(values) != 19 or len(expected) != 19:
        return False
    summary = expected[0] == period.LABELS[0]
    for c, (actual, text) in enumerate(zip(values, expected)):
        actual = "" if actual is None else str(actual).strip()
        if actual == text:
            continue
        if not actual or not text:
            return False
        if not summary and c < 2:
            convert = normalize_time if c else normalize_date
            if not convert(actual) or convert(actual) != convert(text):
                return False
        elif (summary and c % 2 == 0) or (not summary and c == 2):
            return False
        else:
            expected_num = _number(text)
            try:
                actual_num = _number(actual)
            except ValueError:
                return False
            if actual_num != expected_num:
                return False
    return True


def line(raw, n):
    """只接受允许回填的业务常量，绝不把线上任意文字或公式送入剪贴板。"""
    values = raw.rows.get(n, EMPTY)
    summary = values[0] == period.LABELS[0]
    result = []
    for c in range(19):
        entry = raw.cells.get((n, c))
        if entry is None:
            result.append("")
            continue
        kind, value, formula = entry
        if formula is not None or value in (None, "") or value != values[c]:
            raise ValueError(f"{raw.name} R{n}C{c+1} 不是可回填常量")
        if summary and c % 2 == 0:
            if c >= 12 or kind != "text" or value != period.LABELS[c // 2]:
                raise ValueError("汇总标签不符")
            text = value
        elif not summary and c == 2:
            if kind != "text" or value != "自产烧结矿":
                raise ValueError("物料类别不符")
            text = value
        elif not summary and c < 2:
            if kind != "n":
                raise ValueError(f"{raw.name} R{n} 日期或时间不是数值")
            text = normalize_time(value) if c else normalize_date(value, date1904=raw.date1904)
            if not text:
                raise ValueError("日期或时间不符")
            # 报表精度为天和分钟，不能把更细粒度的原值舍入后当成可无损恢复的值。
            if "/" not in value and ":" not in value:
                number = _number(value)
                units = number * 1440 if c else number
                if (c and not 0 <= number < 1) or abs(units - units.to_integral_value()) > Decimal("1e-7"):
                    raise ValueError(f"{raw.name} R{n} 日期或时间含不可恢复的精度")
        else:
            if kind != "n" or len(value) > 64 or abs(_number(value).adjusted()) > 60:
                raise ValueError("业务单元格类型不符")
            text = format(_number(value), "f")
        result.append(text)
    return tuple(result)


def period_lines(plan):
    lines = {n: tuple(row.to_tsv_cells()) for n, row in enumerate(plan.rows, 3)}
    lines[plan.end] = (*plan.summary, *(("",) * 7))
    return {n: lines.get(n, EMPTY) for n in range(3, plan.clear_end + 1)}


@dataclass(frozen=True)
class Batch:
    start: int
    before: tuple
    after: tuple

    @property
    def end(self):
        return self.start + len(self.after) - 1

    @property
    def ref(self):
        return f"A{self.start}:S{self.end}"


def batches(old, desired, size):
    if not 1 <= size <= 100:
        raise ValueError("批次超出 1～100 行")
    pending = []
    for n, target in sorted(desired.items()):
        if n < 3 or len(target) != 19:
            raise ValueError("变更范围超出明细区")
        current = line(old, n)
        if not matches(current, target):
            pending.append((n, current, target))

    # 不跨越未变更行，汇总与清空分别执行，最后才清理过期行。
    def group(item):
        i, (n, _, row) = item
        return (n - i, row == EMPTY, row[0] == period.LABELS[0])

    work = []
    for _, group_rows in groupby(enumerate(pending), group):
        values = [v for _, v in group_rows]
        for pos in range(0, len(values), size):
            block = values[pos:pos + size]
            work.append(Batch(block[0][0], tuple(v[1] for v in block), tuple(v[2] for v in block)))
    return sorted(work, key=lambda b: b.after[0] == EMPTY)


def _equal(block, expected):
    return len(block) == len(expected) and all(matches(a, b) for a, b in zip(block, expected))


def _cells(page, sheet, batch):
    for n, (before, after) in enumerate(zip(batch.before, batch.after), batch.start):
        for c, (old, text) in enumerate(zip(before, after)):
            if old == text:
                continue
            ref = f"{index_to_col_letters(c)}{n}"
            editor = writer._focus(page, sheet, ref, "#alloy-simple-text-editor")
            current = list(before)
            current[c] = editor.inner_text(timeout=2000).strip()
            if not matches(current, before):
                raise RuntimeError(f"{sheet} {ref} 旧值变化")
            reader.require_unblocked(page)
            editor.fill(text, timeout=3000)
            writer._check_focus(page, sheet, ref, editor)
            editor.press("Enter", timeout=3000)
            page.wait_for_timeout(50)
        verify.wait_saved(page, sheet)


def _submit(page, sheet, batch):
    reader.require_unblocked(page)
    if batch.after[0] == EMPTY:
        # copy 已验证完整矩形且保留选区。Delete 不得落在公式栏或正在编辑的输入框。
        formatting._guard(page, sheet, batch.ref)
        if not page.evaluate("""() => document.activeElement?.id === 'alloy-rich-text-editor'
                && !Array.from(document.querySelectorAll('[role=dialog]')).some(d => d.getClientRects().length)"""):
            raise bulk.Unavailable("无法确认清理焦点")
        page.keyboard.press("Delete")
    else:
        reader.select_address(page, f"B{batch.start}")
        text = "\n".join("\t".join(row) for row in batch.after)
        bulk.paste(page, sheet, f"A{batch.start}", text)


def _set_cell_number_format(page, sheet, ref, label, *, fallback=None):
    reader.select_address(page, ref)
    if formatting._optional_menu(page, sheet, ref, "#toolbar-button-number-format", label):
        return True
    if fallback:
        return formatting._optional_menu(page, sheet, ref, "#toolbar-button-number-format", fallback)
    return False


def _format_time_or_summary(page, sheet, batch):
    # 先核对旧值并提交。提前设置数值格式会把旧时间显示成两位小数，导致旧值校验失败。
    for n, (old, new) in enumerate(zip(batch.before, batch.after), batch.start):
        old_is_summary = old[0] == period.LABELS[0]
        new_is_summary = new[0] == period.LABELS[0]
        if not (old_is_summary or new_is_summary):
            continue
        verify.wait_saved(page, sheet)
        if new_is_summary:
            # 汇总行 B 列原格可能是时间格式（H:MM），必须切为数值（或常规），避免 2.31 显示成 7:26。
            _set_cell_number_format(page, sheet, f"B{n}", formatting.NUMERIC_FORMAT_LABEL,
                                    fallback=formatting.GENERAL_FORMAT_LABEL)
        elif new[0]:
            formatting.set_period_time(page, sheet, n, new[1])
        else:
            # 清空旧汇总行时把 B 列恢复为常规，避免残留 0.00 影响后续写入的时间。
            _set_cell_number_format(page, sheet, f"B{n}", formatting.GENERAL_FORMAT_LABEL)


def _repair_b_column_format(page, sheet, batch, actual):
    """仅当某行其余 18 列已匹配、唯独 B 列显示格式冲突（时间/小数互串）时修复 B 列格式，绝不重写值。"""
    if len(actual) != len(batch.after):
        return False
    repaired = False
    for n, (got, exp) in enumerate(zip(actual, batch.after), batch.start):
        if len(got) != 19 or not exp[0] or matches(got, exp):
            continue
        if not matches([got[0], exp[1], *got[2:]], exp):
            continue
        b_val = "" if got[1] is None else str(got[1]).strip()
        if not b_val:
            continue
        if exp[0] == period.LABELS[0] and ":" in b_val:
            if _set_cell_number_format(
                page, sheet, f"B{n}",
                formatting.NUMERIC_FORMAT_LABEL,
                fallback=formatting.GENERAL_FORMAT_LABEL,
            ):
                repaired = True
        elif exp[0] != period.LABELS[0] and ":" not in b_val:
            try:
                _number(b_val)
            except ValueError:
                continue
            if sheet in PERIOD_SHEETS.values():
                formatting.set_period_time(page, sheet, n, exp[1])
                repaired = True
            elif _set_cell_number_format(
                page, sheet, f"B{n}",
                formatting.TIME_FORMAT_LABEL,
                fallback=formatting.GENERAL_FORMAT_LABEL,
            ):
                repaired = True
    return repaired


@speed.timed("delta")
def apply(page, sheet, work, record):
    if sheet not in {*PERIOD_SHEETS.values(), *(m.target_sheet for m in SHEET_MAPPINGS)}:
        raise ValueError("非业务表")
    for i, batch in enumerate(work, 1):
        info = dict(start=batch.start, end=batch.end, index=i, total=len(work))
        speed.progress(f"{sheet} · 核对 {batch.ref} 旧值 · 第 {i}/{len(work)} 批")
        while True:
            reader.require_active(page, sheet)
            try:
                current = (bulk.copy(page, sheet, batch.start, len(batch.before), for_write=True) if speed.fast()
                           else verify.read_block(page, sheet, batch.start, len(batch.before)))
                if not _equal(current, batch.before):
                    raise RuntimeError(f"{batch.ref} 在线旧值不符，停止")
                record("delta", batch=info)
                if speed.fast():
                    _submit(page, sheet, batch)
                else:
                    _cells(page, sheet, batch)
            except bulk.Unavailable as exc:
                if not speed.fast():
                    raise
                speed.choose(page, sheet, f"{batch.ref} · {exc}")
                continue
            reader.require_unblocked(page)
            _format_time_or_summary(page, sheet, batch)
            verify.wait_saved(page, sheet)
            actual = verify.read_block(page, sheet, batch.start, len(batch.after))
            if not _equal(actual, batch.after) and _repair_b_column_format(page, sheet, batch, actual):
                verify.wait_saved(page, sheet)
                actual = verify.read_block(page, sheet, batch.start, len(batch.after))
            if _equal(actual, batch.after):
                break
            if not speed.fast() or not _equal(actual, batch.before):
                raise RuntimeError(f"{batch.ref} 部分写入或结果未知，禁止重放")
            # 排除本地状态滞后。仅原值仍完整时提供人工选择。
            from .browser import wait_for_sheet_ready
            reader.require_active(page, sheet)
            page.reload(wait_until="domcontentloaded", timeout=60000)
            reader.validate_doc_url(page.url)
            wait_for_sheet_ready(page)
            verify.check_document(page)
            reader.activate(page, sheet)
            actual = verify.read_block(page, sheet, batch.start, len(batch.after))
            if _equal(actual, batch.after):
                break
            if not _equal(actual, batch.before):
                raise RuntimeError(f"{batch.ref} 刷新后内容异常，禁止重放")
            speed.choose(page, sheet, f"{batch.ref} · 刷新后旧值仍完整，本批未生效")
        record("delta_verified", batch=info)


def update_period(page, plan, before, directory, size, record, *, always_style=False):
    sheet = plan.sheet
    old = before[sheet]
    work = batches(old, period_lines(plan), size)
    reader.activate(page, sheet)
    apply(page, sheet, work, record)
    if not always_style and period.grid_matches(old, plan):
        return {"borders": True, "unchanged": True}
    reader.activate(page, sheet)
    record("style")
    if not always_style and period.detail_layout_matches(old, plan.end, plan.clear_end):
        return formatting.summary_borders(page, sheet, plan.end)
    if always_style or plan.needs_border_clear(old):
        ref = f"A3:S{plan.clear_end}"
        reader.select_address(page, f"B{plan.clear_end}")
        formatting.select_range(page, ref)
        formatting.clear_period_borders(page, sheet, ref)
    return formatting.apply_period_style(page, sheet, plan.end)
