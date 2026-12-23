"""按项目生成器的两表结构读取同一份字节快照，统一 Excel 和腾讯原始值。"""
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re

from openpyxl import load_workbook

from agent.scrap import inlet_outlet as io
from .config import TYPES
from .models import DayBlock, Period, Source, TruckRow

LABELS = (*io._OUTLET_SAIDI_ROWS, io.LABEL_EXCL)
DAILY = (1, 8, 11)


def as_day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if re.fullmatch(r"\d{5}(?:\.0+)?", text):
        return date(1899, 12, 30) + timedelta(days=int(Decimal(text)))
    return datetime.strptime(text.replace("/", "-"), "%Y-%m-%d").date()


def number(value):
    if value in ("", None):
        return None
    text = str(value).strip()
    if "," in text:
        if not re.fullmatch(r"-?(?:\d{1,3}(?:,\d{3})+)(?:\.\d+)?%?", text):
            raise ValueError(f"非法数值 {value!r}")
        text = text.replace(",", "")
    try:
        n = Decimal(text.removesuffix("%"))
    except InvalidOperation as exc:
        raise ValueError(f"非法数值 {value!r}") from exc
    if not n.is_finite() or abs(n) > 10**15:
        raise ValueError("数值超出范围")
    if text.endswith("%"):
        n /= 100
    return Decimal(format(n, ".15g")).normalize()


def integer(value):
    n = number(value)
    if n is None or n <= 0 or int(n) != n:
        raise ValueError("序号必须是正整数")
    return int(n)


def truck(values, *, local=False):
    if len(values) != 21:
        raise ValueError("inlet 列数错误")
    v = list(values)
    v[1] = as_day(v[1])
    for i in (2, 3, 4, 6, 9):
        v[i] = str(v[i]).strip() if v[i] is not None else ""
        if re.search(r"[\r\n\t]", v[i]) or v[i].startswith(("=", "+", "-", "@")):
            raise ValueError("文本字段包含公式或分隔符")
    if not v[2] or not v[3] or (local and v[4] not in TYPES):
        raise ValueError("车牌、工位缺失或人工料型不规范")
    if re.fullmatch(r"\d+\.0+", v[3]):
        v[3] = v[3].split(".")[0]
    for i in range(5, 21):
        if i not in (6, 9) and not (i in (12, 13) and v[i] == "N/A"):
            v[i] = number(v[i])
    return TruckRow(tuple(v))


def metrics(values):
    return (values[0], *(number(x) for x in values[1:]))


def _check_merges(ws, start, count, indices):
    ranges = {str(r) for r in ws.merged_cells.ranges}
    for index in indices:
        col = chr(65 + index)
        if count > 1 and f"{col}{start}:{col}{start + count - 1}" not in ranges:
            raise ValueError(f"{ws.title} {col}{start} 日/周期合并不完整")


def _parse(wb):
    if not {"inlet", "outlet"} <= set(wb.sheetnames):
        raise ValueError("缺少 inlet/outlet 工作表")
    a, b = wb["inlet"], wb["outlet"]
    if (a.max_column != 21 or b.max_column != 14 or b.max_row != 10
            or any(a[k].value != v for k, v in {
                "B1": "日期", "C1": "车牌", "D1": "工位", "E2": "人工/%",
                "G2": "赛迪/%", "I2": "赛迪准确率/%", "J2": "用友/%", "L2": "用友准确率/%",
                "M2": "赛迪废钢判级差异率统计/%", "N2": "用友废钢判级差异率统计/%",
                "O2": "人工/kg", "P2": "赛迪/kg", "Q2": "用友/kg",
                "R2": "赛迪扣重扣杂质量差异/kg", "S2": "用友扣重扣杂质量差异/kg",
                "T2": "赛迪扣重占比值", "U2": "用友扣重占比值"
            }.items()) or any(b[k].value != v for k, v in {
                "C1": "开始日期", "D1": "统计日期", "E1": "主料型", "F1": "车数",
                "G1": "主料型准确数量", "H1": "主料型占比差异（<10%)数量",
                "I1": "扣重误差±100KG数量", "J1": "主料型准确率",
                "K1": "主料型占比准确率\n（误差≤10%）", "L1": "平均扣重误差KG\n（误差≤100KG）",
                "M1": "扣杂误差±100KG准确率", "N1": "扣杂误差占比0.5~1.5"
            }.items())):
        raise ValueError("统计表缺失列、列错位或周期行数错误")
    _check_merges(b, 2, 9, (0, 2, 3))
    _check_merges(b, 2, 8, (1,))
    start, end = as_day(b["C2"].value), as_day(b["D2"].value)
    rows = tuple(metrics(r) for r in b.iter_rows(min_row=2, min_col=5, values_only=True))
    if (start > end or tuple(r[0] for r in rows) != LABELS
            or b["B2"].value != "赛迪" or b["B10"].value != "用友"):
        raise ValueError("outlet 周期或行顺序不合法")
    days = []
    row = 3
    while row <= a.max_row:
        first = row
        base = [c.value for c in a[row]]
        day = as_day(base[1])
        if not start <= day <= end or (days and days[-1].day >= day):
            raise ValueError("inlet 日期超出周期、倒序或重复")
        group = []
        while row <= a.max_row and (row == first or a.cell(row, 2).value is None):
            values = [c.value for c in a[row]]
            for i in DAILY:
                values[i] = base[i]
            group.append(truck(values, local=True))
            row += 1
        _check_merges(a, first, len(group), DAILY)
        days.append(DayBlock(day, tuple(group), first))
    if not days:
        raise ValueError("inlet 无车次")
    return tuple(days), Period(start, end, rows)


def read_source(source, txt=None):
    path = Path(source).resolve()
    if not path.match("镔鑫料型_inlet_outlet_*.xlsx"):
        raise ValueError("请选择镔鑫料型_inlet_outlet_*.xlsx")
    if txt is None:
        names = ["周报.txt", "周报_新.txt"]
        if path.stem.endswith("_新"):
            names.reverse()
        txt = next((path.with_name(n) for n in names if path.with_name(n).is_file()), path.with_name(names[0]))
    txt = Path(txt).resolve()
    if txt.parent != path.parent or txt.suffix.lower() != ".txt":
        raise ValueError("周报必须是同目录 TXT")
    data, report = path.read_bytes(), txt.read_bytes()
    text = report.decode("utf-8-sig")
    wb = load_workbook(BytesIO(data), keep_links=False)
    try:
        days, period = _parse(wb)
    finally:
        wb.close()
    start, end = period.key
    dates = re.findall(r"\d{4}-\d\d-\d\d", path.stem)
    if dates and (dates[0], dates[-1]) != (start.isoformat(), end.isoformat()):
        raise ValueError("文件名与表中日期不一致")
    match = re.match(r"\s*(\d+)\.(\d+)\s*[-~～]\s*(\d+)\.(\d+)", text)
    if not match or tuple(map(int, match.groups())) != (start.month, start.day, end.month, end.day):
        raise ValueError("周报日期与表中周期不一致")
    return Source(path, txt, text, sha256(data).hexdigest(), sha256(report).hexdigest(), days, period)
