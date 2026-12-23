"""只从 21 列可见表重建周报。所有原始标签和非白名单 CSS 均丢弃。"""
from dataclasses import asdict
from html import escape
import re

from agent.yongfeng.sheet_sync import speed
from agent.yongfeng.sheet_sync.period_capture import render_table_html_to_png
from . import reader
from .config import CAPTURE_SPECS, INLET_SHEET, TYPES
from .models import Capture
from .plan import fingerprint
from .source import DAILY, as_day
from .table import css


class CloudDataDivergenceError(RuntimeError):
    pass


_MIN_COL_WIDTHS = {0: 48, 1: 88, 2: 96}


def _style(attrs, style=None):
    values = dict(style if style is not None else css(attrs.get("style", "")))
    for name in ("height", "width"):
        v = attrs.get(name, "")
        if v.isdigit():
            values.setdefault(name, v + "px")
    result = []
    for key, value in values.items():
        if not re.fullmatch(r"(?:border(?:-(?:left|right|bottom|top|collapse|style|width|color))?"
                            r"|background(?:-color)?|color|font-(?:family|size|weight|style)"
                            r"|(?:vertical|text)-align|width|height|white-space|line-height|padding)", key):
            continue
        if (not re.fullmatch(r"""[\w\s.,#%'"()-]+""", value)
                or ("(" in value and not re.fullmatch(r"rgba?\([\d.,\s]+\)", value))):
            continue
        result.append(f"{key}:{value}")
    return escape(";".join(result), quote=True)


def _col_style(index, attrs):
    values = css(attrs.get("style", ""))
    attr_w = attrs.get("width", "").strip()
    if attr_w.isdigit():
        values.setdefault("width", attr_w + "px")
    raw = values.get("width", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:px)?", raw.strip(), re.I)
    minimum = _MIN_COL_WIDTHS.get(index)
    if minimum is not None and (not m or float(m[1]) < minimum):
        values["width"] = f"{minimum}px"
    return _style({}, values)


def _body_row_style(attrs):
    values = css(attrs.get("style", ""))
    attr_h = attrs.get("height", "").strip()
    if attr_h.isdigit():
        values.setdefault("height", attr_h + "px")
    raw = values.get("height", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:px)?", raw.strip(), re.I)
    if not m or float(m[1]) < 24:
        values["height"] = "24px"
    return _style({}, values)


def _td(cell, span, *, body=False):
    style = dict(cell.style)
    attrs = cell.attrs
    if body:
        style.pop("width", None)
        # 腾讯文档原生导出 white-space:no-wrap（非标准 CSS），浏览器会忽略导致宽车牌折行撑高行高。
        style["white-space"] = "nowrap"
        style["padding"] = "2px 4px"
        attrs = {k: v for k, v in attrs.items() if k != "width"}
    elif style.get("white-space", "").lower() in ("no-wrap", "nowrap"):
        style["white-space"] = "normal"
    text = escape(cell.text).replace("\n", "<br>")
    return (f'<td style="{_style(attrs, style)}" rowspan="{span}" '
            f'colspan="{cell.width}">{text}</td>')


def build_tables(header, body, start, end):
    if len(header.rows) != 2:
        raise ValueError("表头行数不符")
    header.grid(21)
    rows = body.grid(21)
    dates = [as_day(r[1].text) for r in rows]
    if any(not start <= d <= end for d in dates) or dates != sorted(dates):
        raise ValueError("截图日期超出请求范围或倒序")
    groups = [list(range(len(rows)))]
    groups.extend([i for i, r in enumerate(rows) if r[4].text.strip() == kind] for kind in TYPES)
    if sum(map(len, groups[1:])) != len(rows):
        raise ValueError("四类车数之和与全量不符")
    cols = header.cols or body.cols
    if cols and len(cols) != 21:
        raise ValueError("可见列宽信息不完整")
    prefix = ['<table style="border-collapse:collapse;table-layout:fixed"><colgroup>']
    prefix.extend(f'<col style="{_col_style(idx, a)}">' for idx, a in enumerate(cols))
    prefix.append("</colgroup>")
    for attrs, row in zip(header.row_attrs, header.rows):
        prefix.append(f'<tr style="{_style(attrs)}">')
        prefix.extend(_td(c, c.height, body=False) for c in row)
        prefix.append("</tr>")
    tables = {}
    for name, indices in zip(CAPTURE_SPECS, groups):
        if not indices:
            continue
        parts = prefix.copy()
        pos = 0
        while pos < len(indices):
            stop = pos + 1
            while stop < len(indices) and dates[indices[stop]] == dates[indices[pos]]:
                stop += 1
            for j in range(pos, stop):
                i = indices[j]
                parts.append(f'<tr style="{_body_row_style(body.row_attrs[i])}">')
                for c, cell in enumerate(rows[i]):
                    if c in DAILY and j != pos:
                        continue
                    parts.append(_td(cell, stop-pos if c in DAILY else 1, body=True))
                parts.append("</tr>")
            pos = stop
        parts.append("</table>")
        tables[name] = ("".join(parts), len(indices))
    return tables


def weekly_report(page, source, days):
    start, end = source.period.key
    selected = [d for d in days if start <= d.day <= end]
    first, last = selected[0].first_row, selected[-1].last_row
    reader.grid.activate(page, INLET_SHEET)
    try:
        header = reader.read_range(page, INLET_SHEET, 1, 2, header=True)
        data = reader.read_range(page, INLET_SHEET, first, last)
        actual = reader.read_days(data.cells, first)
        if [(d.day, fingerprint(d)) for d in actual] != [(d.day, fingerprint(d)) for d in source.days]:
            raise CloudDataDivergenceError("截图时云端车次与预检不一致")
        tables = build_tables(header.visible, data.visible, start, end)
    except CloudDataDivergenceError:
        raise
    except ValueError as exc:
        raise CloudDataDivergenceError(f"截图回读云端数据异常：{exc}") from exc
    skipped = [kind for kind, name in zip(TYPES, CAPTURE_SPECS[1:]) if name not in tables]
    captures, errors = [], []
    speed.progress(f"正在生成周报高清截图（共 {len(tables)} 张）…", stage="截图")
    for index, (name, (html, count)) in enumerate(tables.items(), 1):
        speed.progress(f"正在截取{name.split('_', 1)[-1]}（第 {index}/{len(tables)} 张）…", stage="截图")
        path = source.path.with_name(f"镔鑫废钢检判_{name}.png")
        try:
            info = render_table_html_to_png(page.context, html, path, scale=2,
                                             require_scale=True, normalize_dpr=True)
            captures.append(asdict(Capture(name, str(path), count, info["width"], info["height"])))
        except Exception as exc:
            errors.append(f"{name}：{exc}")
    return {"text": source.text, "first_row": first, "last_row": last, "captures": captures,
            "capture_errors": errors, "skipped_types": skipped}
