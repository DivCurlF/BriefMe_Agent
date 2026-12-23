"""构建标准 HTML 表格和同尺寸、合并区域用空字符串占位的 TSV。"""
from datetime import date
from decimal import Decimal
from html import escape

from agent.scrap.inlet_outlet import classify_type
from .config import LOCAL_TO_REMOTE
from .source import DAILY

BLUE = "#8cddfa"
THIN = ".5pt solid #000000"
OUTER = "1.5pt solid #1f4e78"
DIVIDER = "1.5pt solid #8497b0"
MEDIUM = "1.0pt solid #8497b0"
INLET_FORMATS = {1: "yyyy/m/d", 8: "0.00%", 11: "0.00%", 13: "0.00%", 14: "0.00%",
                 21: "0.00", 22: "0.00"}
OUTLET_FORMATS = {2: "yyyy/m/d", 3: "yyyy/m/d", 9: "0.00%", 10: "0.00%", 11: "0.00",
                  12: "0.00%", 13: "0.00"}


def batches(days, limit=50):
    batch, count = [], 0
    for day in days:
        if batch and count + len(day.rows) > limit:
            yield tuple(batch)
            batch, count = [], 0
        batch.append(day)
        count += len(day.rows)
    if batch:
        yield tuple(batch)


def inlet_color(col, values):
    if col == 4 or (col in (6, 9) and classify_type(values[col]) == classify_type(values[4])):
        return BLUE
    return "#ffffff"


def outlet_color(i, c):
    if c == 0:
        return "#fce4d6"
    if i == 8:
        return "#99ddff" if c == 9 else "#ddebf7"
    if c == 9 and i == 7:
        return "#92d050"
    if c == 1 or i in (6, 7):
        return "#e2efda"
    return "#ffffff"


def _borders(i, c, span):
    end = i + span
    top = OUTER if i == 0 else DIVIDER if i == 8 else MEDIUM if i == 6 else THIN
    bottom = OUTER if end == 9 else DIVIDER if end == 8 else MEDIUM if end == 6 else THIN
    left = OUTER if c == 0 else DIVIDER if c in (1, 2) else MEDIUM if c == 4 else THIN
    right = OUTER if c == 13 else DIVIDER if c in (0, 1) else MEDIUM if c == 3 else THIN
    return f"border-top:{top};border-bottom:{bottom};border-left:{left};border-right:{right}"


def _text(value, fmt):
    if value is None:
        return ""
    if isinstance(value, date):
        return f"{value.year}/{value.month}/{value.day}"
    if isinstance(value, Decimal):
        if fmt == "0.00%":
            return f"{value:.2%}"
        if fmt == "0.00":
            return f"{value:.2f}"
        return format(value, "f")
    return str(value)


def _cell(value, span, size, color, borders, fmt, *, font=""):
    text = _text(value, fmt)
    style = (f"{font}font-size:{size}pt;text-align:center;vertical-align:middle;"
             f"background-color:{color};{borders}")
    if fmt and value != "N/A":
        style += f";mso-number-format:'{fmt}'"
    attr = f' rowspan="{span}"' if span > 1 else ""
    return f'<td{attr} style="{style}">{escape(text)}</td>', text


def _finish(rows, lines):
    return '<table style="border-collapse:collapse">' + "".join(rows) + "</table>", "\n".join(lines)


def build_inlet(days):
    rows, lines = [], []
    for day in days:
        for offset, truck in enumerate(day.rows):
            cells, fields = ["<td></td>"] * 23, [""] * 23
            for local, col in enumerate(LOCAL_TO_REMOTE):
                if offset and local in DAILY:
                    cells[col] = ""
                    continue
                span = len(day.rows) if local in DAILY else 1
                value = f"=A{day.first_row + offset - 1}+1" if col == 0 else truck.values[local]
                cells[col], fields[col] = _cell(value, span, 10, inlet_color(col, truck.values),
                                                 f"border:{THIN}", INLET_FORMATS.get(col))
            rows.append("<tr>" + "".join(cells) + "</tr>")
            lines.append("\t".join(fields))
    return _finish(rows, lines)


def build_outlet(period):
    rows, lines = [], []
    for i, row in enumerate(period.rows):
        values = (period.seq, "用友" if i == 8 else "赛迪", period.start, period.end, *row)
        cells, fields = [], [""] * 14
        for c, value in enumerate(values):
            if i and (c in (0, 2, 3) or (c == 1 and i < 8)):
                continue
            span = 9 if c in (0, 2, 3) else 8 if c == 1 and i == 0 else 1
            td, fields[c] = _cell(value, span, 14 if c == 9 else 11, outlet_color(i, c),
                                  _borders(i, c, span), OUTLET_FORMATS.get(c), font="font-family:等线;")
            cells.append(td)
        rows.append('<tr style="height:27px">' + "".join(cells) + "</tr>")
        lines.append("\t".join(fields))
    return _finish(rows, lines)
