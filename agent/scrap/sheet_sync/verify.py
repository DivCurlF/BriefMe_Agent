"""只验收原生复制的结果。任一缺项均不自动重放。"""
import re

from . import reader
from .config import INLET_SHEET, LOCAL_TO_REMOTE, OUTLET_SHEET
from .html_writer import INLET_FORMATS, OUTLET_FORMATS, inlet_color, outlet_color
from .models import Verification
from .source import integer


def _color(cell):
    value = cell.style.get("background-color", cell.style.get("background", cell.attrs.get("bgcolor", "")))
    m = re.fullmatch(r"rgb\(\s*(\d+),\s*(\d+),\s*(\d+)\s*\)", value, re.I)
    if m:
        return "#" + "".join(f"{int(n):02x}" for n in m.groups())
    return value.lower()


def _style(cell, size, color, fmt):
    css = cell.style
    font = css.get("font-size", "")
    if not re.fullmatch(fr"{size}(?:\.0+)?pt", font):
        raise ValueError(f"字号不符，期望 {size}pt，实际 {font}")
    if color:
        actual_color = _color(cell)
        if color == "#ffffff":
            if actual_color not in ("", "#ffffff", "#fff", "white", "transparent"):
                raise ValueError(f"底色不符，期望 {color}，实际 {actual_color}")
        elif actual_color != color:
            raise ValueError(f"底色不符，期望 {color}，实际 {actual_color}")
    if size == 10:
        if (css.get("text-align", cell.attrs.get("align")) != "center"
                or css.get("vertical-align", cell.attrs.get("valign")) != "middle"):
            raise ValueError("明细居中格式不符")
        for side in ("left", "right", "top", "bottom"):
            border = css.get("border-" + side, css.get("border", "")).lower()
            if not re.fullmatch(r"0?\.5pt\s+solid\s+(?:#000(?:000)?|black|rgb\(0,\s*0,\s*0\))", border):
                raise ValueError(f"明细细黑边框不符 {border}")
    if fmt and not cell.empty and cell.text.strip() != "N/A":
        code = css.get("mso-number-format", cell.attrs.get("data-online-number-format", ""))
        code = code.replace("\\", "").strip("'\"").split(";")[0].strip().lower()
        text = cell.text.strip()
        display = {"yyyy/m/d": r"\d{4}/\d{1,2}/\d{1,2}",
                   "0.00%": r"-?(?:\d+|\d{1,3}(?:,\d{3})+)\.\d{2}%",
                   "0.00": r"-?(?:\d+|\d{1,3}(?:,\d{3})+)\.\d{2}"}[fmt]
        allowed_codes = {fmt} if fmt != "0.00" else {"0.00", "#,##0.00_", "#,##0.00"}
        if (code and code not in allowed_codes) or not re.fullmatch(display, text):
            raise ValueError(f"数字格式应为 {fmt}，实际 {text} ({code})")


_PASTE_VERIFY_ATTEMPTS = 25
_PASTE_VERIFY_INTERVAL_MS = 400


def _inlet_ready(cells):
    return all(
        re.fullmatch(r"[1-9]\d*", row[0].text.strip()) and not row[2].empty
        for row in cells
    )


def _outlet_ready(cells):
    return (
        len(cells) == 9
        and cells[0][0].height == 9
        and bool(re.fullmatch(r"[1-9]\d*", cells[0][0].text.strip()))
        and bool(cells[0][4].text.strip())
        and bool(cells[8][4].text.strip())
    )


def _wait_block(page, sheet, first, last, ready_fn, wake_ref):
    reader.grid.wait_saved(page, sheet)
    has_wait = callable(getattr(page, "wait_for_timeout", None))
    max_attempts = _PASTE_VERIFY_ATTEMPTS if has_wait else 1
    block = None
    settled_attempt = 0
    for attempt in range(max_attempts):
        settled_attempt = attempt
        try:
            block = reader.read_range(page, sheet, first, last)
        except ValueError:
            if attempt + 1 >= max_attempts:
                raise
            block = None
        if block is not None and ready_fn(block.cells):
            break
        if attempt + 1 < max_attempts:
            if attempt in (6, 14):
                reader.grid.wait_saved(page, sheet)
                reader.grid.formula_bar(page, wake_ref, required=False, wait=0.9)
            page.wait_for_timeout(_PASTE_VERIFY_INTERVAL_MS)
    if settled_attempt > 0:
        reader.grid.wait_saved(page, sheet)
    return block


def verify_inlet(page, days, previous_seq):
    first, last = days[0].first_row, days[-1].last_row
    block = _wait_block(page, INLET_SHEET, first, last, _inlet_ready, f"A{last}")
    for i, row in enumerate(block.cells):
        text = row[0].text.strip()
        if not re.fullmatch(r"[1-9]\d*", text):
            raise ValueError(
                f"A{first + i} 序号尚未计算完成或异常（实际：{text or '空'}），请核对云端表"
            )
    actual = reader.read_days(block.cells, first)
    if [(d.day, len(d.rows)) for d in days] != [(d.day, len(d.rows)) for d in actual]:
        raise ValueError("inlet 日期或合并行数不符")
    visible = block.visible.grid(21)
    expected = [r.values for day in days for r in day.rows]
    received = [r.values for day in actual for r in day.rows]
    for i, row in enumerate(block.cells):
        seq = previous_seq + i + 1
        if (row[0].formula != "=R[-1]C[0]+1" or received[i][0] != seq
                or integer(visible[i][0].text) != seq):
            raise ValueError(f"A{first+i} 公式或序号不符")
        if received[i][1:] != expected[i][1:]:
            raise ValueError(f"inlet 第 {first+i} 行内容不符")
        for col in LOCAL_TO_REMOTE:
            cell = row[col]
            if col and cell.formula:
                raise ValueError(f"第 {first+i} 行存在意外公式")
            color = inlet_color(col, expected[i]) if col in (4, 6, 9) else None
            _style(cell, 10, color, INLET_FORMATS.get(col))
    for r in sorted({first, last}):
        value = reader.grid.formula_bar(page, f"A{r}", required=True)
        if value.replace(" ", "") != f"=A{r-1}+1":
            raise ValueError(f"A{r} 公式栏抽检失败")
    return Verification(INLET_SHEET, first, last)


def verify_outlet(page, period):
    first = period.first_row
    block = _wait_block(page, OUTLET_SHEET, first, first + 8, _outlet_ready, f"E{first + 8}")
    seq_text = block.cells[0][0].text.strip()
    if not re.fullmatch(r"[1-9]\d*", seq_text):
        raise ValueError(
            f"A{first} 期号尚未落表或异常（实际：{seq_text or '空'}），请核对云端表"
        )
    if reader.read_periods(block.cells, first) != (period,):
        raise ValueError("outlet 周期、序号或数值验收失败")
    for i, row in enumerate(block.cells):
        for c, cell in enumerate(row):
            if cell.formula:
                raise ValueError("outlet 应全部为静态值")
            # 合并格以锚点行样式为准。
            if i and cell is block.cells[i-1][c]:
                continue
            _style(cell, 14 if c == 9 else 11, outlet_color(i, c), OUTLET_FORMATS.get(c))
    return Verification(OUTLET_SHEET, first, first+8)
