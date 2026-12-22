"""镔鑫赛迪 + 用友 inlet / outlet。

严格对齐《废钢检判统计表格.xlsx》（每日项目群发送表格 3973 行起 &
10月份统计表格镔鑫格式）以及 VBA.xlsm 的 outlet 口径：
  - inlet：两行合并表头（A..U 21 列，无隐藏结论列），数据从第 3 行起；
    序号留空；人工料型（E）始终浅蓝 #8CDDFA，赛迪（G）/ 用友（J）
    与人工归类一致时填浅蓝 #8CDDFA，不一致为白底。
  - 中废、杂摸：均不写入 inlet；在 outlet 对应行仅写入 F 列车数（G–N 留空）；
    全量计入「整体」（F–N），不计入「整体（不含中废、杂模）」。
  - outlet：每周期 9 行（赛迪 8 行 + 用友 1 行「整体（不含中废、杂模）」）；
    序号列留空，开始日期 / 统计日期固定用用户指令里的起止日期，
    不用实际有车的最早/最晚一天。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.styles.colors import Color
from openpyxl.utils import get_column_letter

from agent.scrap._office_theme import OFFICE_2013_THEME_XML
from agent.scrap.models import TruckStat

DIFF_LIMIT = 0.10
WEIGHT_LIMIT = 100.0
PCT_DIGITS = 4
NUM_DIGITS = 2

CLASS_I = "精炉料I级"
CLASS_II = "精炉料II级"
CLASS_III = "精炉料III级"
CLASS_HEAVY = "重废"
CLASS_MEDIUM = "中废"
CLASS_MISC = "杂摸"
LABEL_OVERALL = "整体"
LABEL_TOTAL = LABEL_OVERALL  # 兼容旧测试/调用别名
LABEL_EXCL = "整体（不含中废、杂模）"

_RANK = {CLASS_I: 4, CLASS_II: 3, CLASS_III: 2, CLASS_HEAVY: 1}
_OUTLET_SAIDI_ROWS = [
    CLASS_I,
    CLASS_II,
    CLASS_III,
    CLASS_HEAVY,
    CLASS_MEDIUM,
    CLASS_MISC,
    LABEL_OVERALL,
    LABEL_EXCL,
]
_DISPLAY = {
    CLASS_I: "精炉料一",
    CLASS_II: "精炉料二",
    CLASS_III: "精炉料三",
    CLASS_HEAVY: "重废",
    CLASS_MEDIUM: "中废",
    CLASS_MISC: "杂摸",
}
_LEVEL_MARK = {
    "一": CLASS_I,
    "1": CLASS_I,
    "i": CLASS_I,
    "ⅰ": CLASS_I,
    "等级一": CLASS_I,
    "一级": CLASS_I,
    "二": CLASS_II,
    "2": CLASS_II,
    "ii": CLASS_II,
    "ⅱ": CLASS_II,
    "等级二": CLASS_II,
    "二级": CLASS_II,
    "三": CLASS_III,
    "3": CLASS_III,
    "iii": CLASS_III,
    "ⅲ": CLASS_III,
    "等级三": CLASS_III,
    "三级": CLASS_III,
}

# ---- 样表样式令牌（与 废钢检判统计表格.xlsx & VBA.xlsm 一致） ----
_TINT_FILL_LIGHT = 0.7999816888943144

FILL_MATCH_BLUE = PatternFill("solid", fgColor="FF8CDDFA")
FILL_WHITE = PatternFill("solid", fgColor="FFFFFFFF")
FILL_OUTLET_WHITE = PatternFill("solid", fgColor=Color(theme=0, tint=0.0))
FILL_SEQ_ORANGE = PatternFill("solid", fgColor=Color(theme=5, tint=_TINT_FILL_LIGHT))
FILL_SAIDI_GREEN = PatternFill("solid", fgColor=Color(theme=9, tint=_TINT_FILL_LIGHT))
FILL_SAIDI_ACC_GREEN = PatternFill("solid", fgColor="FF92D050")
FILL_YY_BLUE = PatternFill("solid", fgColor=Color(theme=4, tint=_TINT_FILL_LIGHT))
FILL_YY_ACC_BLUE = PatternFill("solid", fgColor="FF99DDFF")

THIN = Side(border_style="thin", color="FF000000")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
CENTER_NOWRAP = Alignment(horizontal="center", vertical="center", wrap_text=False)

FONT_INLET = Font(name="等线", size=10, bold=False, color="FF000000")
FONT_OUTLET_HEADER = Font(name="等线", size=11, bold=True, color="FF000000")
FONT_OUTLET_BODY = Font(name="等线", size=11, bold=False, color="FF000000")
FONT_OUTLET_ACC = Font(name="等线", size=14, bold=False, color="FF000000")

# VBA.xlsm outlet（配合 OFFICE_2013_THEME_XML）：
# theme1=tx1 黑细线 #000000；theme3=dk2(#44546A)+0.40 灰蓝 #8497B0（中/粗）；
# theme4=accent1(#5B9BD5)-0.50 深蓝 #1F4E79（粗外框）
_TINT_GRAY = 0.3999450666829432
_TINT_GRAY_SEP = 0.3999145481734672  # 杂摸行底部分隔，Excel 记录的 tint 略不同
_TINT_NAVY = -0.499984740745262


def _theme_side(style: str, theme: int, tint: float = 0.0) -> Side:
    return Side(style=style, color=Color(theme=theme, tint=tint))


_OUTLET_THIN_BLACK = Side(style="thin", color="FF000000")
_OUTLET_THIN_TX = _theme_side("thin", 1, 0.0)
_OUTLET_MED_GRAY = _theme_side("medium", 3, _TINT_GRAY)
_OUTLET_MED_GRAY_SEP = _theme_side("medium", 3, _TINT_GRAY_SEP)
_OUTLET_THICK_GRAY = _theme_side("thick", 3, _TINT_GRAY)
_OUTLET_THICK_NAVY = _theme_side("thick", 4, _TINT_NAVY)


def _round_half_up(value: float, digits: int) -> float:
    """与 Excel Application.Round 一致的四舍五入（避免 Python 银行家舍入误差）。"""
    q = Decimal("1") if digits <= 0 else Decimal("1." + "0" * digits)
    return float(Decimal(str(value)).quantize(q, rounding=ROUND_HALF_UP))


@dataclass
class SourceTruck:
    """赛迪侧一车，用友三列可后补。"""

    date: str
    plate: str
    station: Any = ""
    man_type: str = ""
    man_pct: Optional[float] = None
    sd_type: str = ""
    sd_pct: Optional[float] = None
    man_kg: Optional[float] = None
    sd_kg: Optional[float] = None
    yy_type: str = ""
    yy_pct: Optional[float] = None
    yy_kg: Optional[float] = None
    yy_note: str = ""


@dataclass
class _Bucket:
    count: int = 0
    correct: int = 0
    share_ok: int = 0
    weight_ok: int = 0
    dkg_sum: float = 0.0
    dkg_n: int = 0
    ratio_sum: float = 0.0
    ratio_n: int = 0


@dataclass
class OutletMetrics:
    truck_count: int
    correct: int
    share_ok: int
    weight_ok: int
    accuracy: Optional[float]
    share_accuracy: Optional[float]
    avg_weight_diff: Optional[float]
    weight_accuracy: Optional[float]
    avg_ratio: Optional[float]


@dataclass
class BuiltWorkbook:
    inlet_rows: list[SourceTruck]
    dropped_medium: int
    sd_stats: dict[str, Optional[OutletMetrics]]
    yy_stats: dict[str, Optional[OutletMetrics]]
    start: Optional[date]
    end: Optional[date]
    dropped_misc: int = 0
    notes: list[str] = field(default_factory=list)


def _clean(text: Any) -> str:
    if text is None:
        return ""
    return str(text).strip()


def _norm_token(token: str) -> str:
    text = _clean(token).replace(" ", "")
    if not text:
        return ""
    # 剥离用友智能级别里的占比尾巴，如 "精炉料1:100%" / "精炉料3:100.00%" / "精炉料-等级二-80%"
    text = re.sub(r"[:：\-]?\s*\d+(?:\.\d+)?\s*%$", "", text)
    if not text:
        return ""
    if "重废" in text:
        return CLASS_HEAVY
    if "中废" in text:
        return CLASS_MEDIUM
    if "杂模" in text or "杂摸" in text:
        return CLASS_MISC
    furnace = "精炉料" in text or "精炼料" in text
    compact = (
        text.lower()
        .replace("精炉料", "")
        .replace("精炼料", "")
        .replace("-", "")
        .replace(" ", "")
    )
    return _level_class(compact, furnace)


def _level_class(compact: str, furnace: bool) -> str:
    for mark in sorted(_LEVEL_MARK, key=len, reverse=True):
        if compact == mark or (furnace and compact.endswith(mark)):
            return _LEVEL_MARK[mark]
    stripped = compact.replace("级", "")
    if stripped != compact:
        return _level_class(stripped, furnace)
    return ""


def classify_type(name: Any) -> str:
    """混合料取精炉料 I > II > III > 重废。无法识别时返回空字符串。"""
    text = _clean(name)
    if not text:
        return ""
    parts = [part for part in re.split(r"[/／;；,，]+", text) if part.strip()]
    if not parts:
        parts = [text]
    classes = [item for item in (_norm_token(part) for part in parts) if item]
    ranked = [item for item in classes if item in _RANK]
    if ranked:
        return max(ranked, key=lambda item: _RANK[item])
    return classes[0] if classes else ""


def display_type(name: Any) -> str:
    """inlet 用的料型原文。单一料型写成精炉料一 / 重废；混合料保留原文。"""
    text = _clean(name)
    if not text:
        return ""
    if "/" in text or "／" in text:
        return text
    klass = classify_type(text)
    return _DISPLAY.get(klass, text)


def display_from_codes(steel_type: Optional[int], steel_level: Optional[int], raw: str = "") -> str:
    if "/" in (raw or "") or "／" in (raw or ""):
        cleaned = raw
        for suffix in ("%",):
            cleaned = cleaned.replace(suffix, "")
        return cleaned.strip()
    if steel_type == 1 and steel_level in (1, 2, 3):
        return {1: "精炉料一", 2: "精炉料二", 3: "精炉料三"}[int(steel_level)]
    if steel_type == 3:
        return "重废"
    if steel_type == 4:
        return "中废"
    if steel_type == 2:
        return "杂摸"
    if raw:
        return display_type(raw)
    return ""


def source_from_truck(truck: TruckStat) -> SourceTruck:
    man = truck.manual_main
    ai = truck.ai_main
    return SourceTruck(
        date=truck.date,
        plate=truck.car_number,
        station=truck.station_number,
        man_type=display_from_codes(
            man.steel_type if man else None,
            man.steel_level if man else None,
            man.raw_name if man else "",
        ),
        man_pct=man.rate if man else None,
        sd_type=display_from_codes(
            ai.steel_type if ai else None,
            ai.steel_level if ai else None,
            ai.raw_name if ai else "",
        ),
        sd_pct=ai.rate if ai else None,
        man_kg=truck.manual_deduct_kg,
        sd_kg=truck.ai_deduct_kg,
    )


def _vendor_present(type_name: str, pct: Optional[float], kg: Optional[float]) -> bool:
    return bool(_clean(type_name)) or pct is not None or kg is not None


def _diff_ratio(man_type: str, sys_type: str, man_pct: Optional[float], sys_pct: Optional[float]) -> Any:
    if classify_type(man_type) != classify_type(sys_type) or not classify_type(man_type):
        return "N/A"
    if man_pct in (None, 0) or sys_pct is None:
        return "N/A"
    return _round_half_up(abs(man_pct - sys_pct) / man_pct, PCT_DIGITS)


def _weight_pair(man_kg: Optional[float], sys_kg: Optional[float]) -> tuple[Optional[float], Optional[float]]:
    if man_kg is None or sys_kg is None:
        return None, None
    diff = _round_half_up(abs(man_kg - sys_kg), NUM_DIGITS)
    ratio = None if man_kg == 0 else _round_half_up(sys_kg / man_kg, NUM_DIGITS)
    return diff, ratio


def _round_or_none(value: Optional[float], digits: int) -> Optional[float]:
    if value is None:
        return None
    return _round_half_up(value, digits)


def _metrics(bucket: _Bucket) -> Optional[OutletMetrics]:
    if bucket.count == 0:
        return None
    dkg_n = bucket.dkg_n or None
    ratio_n = bucket.ratio_n or None
    return OutletMetrics(
        truck_count=bucket.count,
        correct=bucket.correct,
        share_ok=bucket.share_ok,
        weight_ok=bucket.weight_ok,
        accuracy=_round_or_none(bucket.correct / bucket.count, PCT_DIGITS),
        share_accuracy=(
            _round_or_none(bucket.share_ok / bucket.correct, PCT_DIGITS)
            if bucket.correct
            else None
        ),
        avg_weight_diff=(
            _round_or_none(bucket.dkg_sum / dkg_n, NUM_DIGITS) if dkg_n else None
        ),
        weight_accuracy=_round_or_none(bucket.weight_ok / bucket.count, PCT_DIGITS),
        avg_ratio=(
            _round_or_none(bucket.ratio_sum / ratio_n, NUM_DIGITS) if ratio_n else None
        ),
    )


def _add(bucket: _Bucket, correct: bool, diff: Any, dkg: Optional[float], ratio: Optional[float]) -> None:
    bucket.count += 1
    if correct:
        bucket.correct += 1
        if isinstance(diff, (int, float)) and not isinstance(diff, bool) and diff <= DIFF_LIMIT:
            bucket.share_ok += 1
    if dkg is not None:
        bucket.dkg_sum += dkg
        bucket.dkg_n += 1
        if dkg <= WEIGHT_LIMIT:
            bucket.weight_ok += 1
    if ratio is not None:
        bucket.ratio_sum += ratio
        bucket.ratio_n += 1


def _aggregate(rows: list[SourceTruck], vendor: str) -> dict[str, Optional[OutletMetrics]]:
    by_type: dict[str, _Bucket] = defaultdict(_Bucket)
    overall = _Bucket()
    excl = _Bucket()
    for row in rows:
        if vendor == "sd":
            present = _vendor_present(row.sd_type, row.sd_pct, row.sd_kg)
            sys_type, sys_pct, sys_kg = row.sd_type, row.sd_pct, row.sd_kg
        else:
            present = _vendor_present(row.yy_type, row.yy_pct, row.yy_kg)
            sys_type, sys_pct, sys_kg = row.yy_type, row.yy_pct, row.yy_kg
        if not present:
            continue
        man_class = classify_type(row.man_type)
        correct = bool(man_class) and man_class == classify_type(sys_type)
        diff = _diff_ratio(row.man_type, sys_type, row.man_pct, sys_pct)
        dkg, ratio = _weight_pair(row.man_kg, sys_kg)
        # 整体：中废、杂摸与其他料型均全量计入（F–N）
        _add(overall, correct, diff, dkg, ratio)
        # 整体（不含中废、杂模）：中废与杂摸均不计入
        if man_class not in {CLASS_MEDIUM, CLASS_MISC}:
            _add(excl, correct, diff, dkg, ratio)
        if man_class:
            _add(by_type[man_class], correct, diff, dkg, ratio)
    stats: dict[str, Optional[OutletMetrics]] = {
        name: _metrics(by_type[name]) for name in _OUTLET_SAIDI_ROWS if name in by_type
    }
    stats[LABEL_OVERALL] = _metrics(overall)
    stats[LABEL_EXCL] = _metrics(excl)
    for name in _OUTLET_SAIDI_ROWS:
        stats.setdefault(name, None)
    return stats


def _parse_day(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _clean(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def daily_accuracy(rows: list[SourceTruck], vendor: str) -> dict[str, Optional[float]]:
    """当天该供应商有数据的车里，料型判对的比例。键是日期字符串。"""
    grouped: dict[str, list[SourceTruck]] = defaultdict(list)
    for row in rows:
        grouped[row.date].append(row)
    out: dict[str, Optional[float]] = {}
    for day, items in grouped.items():
        usable = []
        correct = 0
        for row in items:
            if vendor == "sd":
                present = _vendor_present(row.sd_type, row.sd_pct, row.sd_kg)
                sys_type = row.sd_type
            else:
                present = _vendor_present(row.yy_type, row.yy_pct, row.yy_kg)
                sys_type = row.yy_type
            if not present:
                continue
            usable.append(row)
            man_class = classify_type(row.man_type)
            if man_class and man_class == classify_type(sys_type):
                correct += 1
        if not usable:
            out[day] = None
        else:
            out[day] = _round_half_up(correct / len(usable), PCT_DIGITS)
    return out


def build_tables(
    rows: list[SourceTruck],
    *,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
) -> BuiltWorkbook:
    ordered = sorted(rows, key=lambda row: (row.date, row.plate))
    dates = [item for item in (_parse_day(row.date) for row in ordered) if item]
    dropped_medium = [row for row in ordered if classify_type(row.man_type) == CLASS_MEDIUM]
    dropped_misc = [row for row in ordered if classify_type(row.man_type) == CLASS_MISC]
    inlet = [
        row
        for row in ordered
        if classify_type(row.man_type) not in {CLASS_MEDIUM, CLASS_MISC}
    ]
    req_start = _parse_day(start_date) if start_date is not None else None
    req_end = _parse_day(end_date) if end_date is not None else None
    return BuiltWorkbook(
        inlet_rows=inlet,
        dropped_medium=len(dropped_medium),
        dropped_misc=len(dropped_misc),
        sd_stats=_aggregate(ordered, "sd"),
        yy_stats=_aggregate(ordered, "yy"),
        start=req_start or (min(dates) if dates else None),
        end=req_end or (max(dates) if dates else None),
    )


def _style_cell(
    cell,
    value,
    *,
    fmt: Optional[str] = None,
    fill=None,
    font=FONT_INLET,
    alignment=CENTER,
) -> None:
    cell.value = value
    cell.font = font
    cell.alignment = alignment
    cell.border = BORDER
    if fmt and value not in (None, "N/A"):
        cell.number_format = fmt
    if fill is not None:
        cell.fill = fill


def write_workbook(built: BuiltWorkbook, path: Path) -> Path:
    wb = Workbook()
    wb.loaded_theme = OFFICE_2013_THEME_XML
    if wb._fonts:
        wb._fonts[0] = Font(name="等线", size=11)
    _write_inlet(wb.active, built)
    wb.active.title = "inlet"
    _write_outlet(wb.create_sheet("outlet"), built)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        wb.save(path)
        return path
    except PermissionError:
        alt = path.with_name(f"{path.stem}_新{path.suffix}")
        logger.warning("原文件被占用，改写到 %s", alt)
        wb.save(alt)
        return alt


def _write_inlet(ws, built: BuiltWorkbook) -> None:
    ws.title = "inlet"

    # 两行合并表头（与 每日项目群发送表格 & VBA.xlsm inlet A..U 21 列完全对齐）
    for col in range(1, 22):
        _style_cell(ws.cell(1, col), None, font=FONT_INLET, alignment=CENTER)
        _style_cell(ws.cell(2, col), None, font=FONT_INLET, alignment=CENTER)

    row1 = {
        1: "序号",
        2: "日期",
        3: "车牌",
        4: "工位",
        5: "主料型对比",
        15: "扣杂结果",
    }
    for col, text in row1.items():
        ws.cell(1, col).value = text

    row2 = {
        5: "人工/%",
        7: "赛迪/%",
        9: "赛迪准确率/%",
        10: "用友/%",
        12: "用友准确率/%",
        13: "赛迪废钢判级差异率统计/%",
        14: "用友废钢判级差异率统计/%",
        15: "人工/kg",
        16: "赛迪/kg",
        17: "用友/kg",
        18: "赛迪扣重扣杂质量差异/kg",
        19: "用友扣重扣杂质量差异/kg",
        20: "赛迪扣重占比值",
        21: "用友扣重占比值",
    }
    for col, text in row2.items():
        ws.cell(2, col).value = text

    for rng in (
        "A1:A2", "B1:B2", "C1:C2", "D1:D2",
        "E1:N1", "O1:U1",
        "E2:F2", "G2:H2", "J2:K2",
    ):
        ws.merge_cells(rng)

    ws.row_dimensions[1].height = 20
    ws.row_dimensions[2].height = 36
    ws.freeze_panes = "A3"

    sd_acc = daily_accuracy(built.inlet_rows, "sd")
    yy_acc = daily_accuracy(built.inlet_rows, "yy")
    day_spans: dict[str, list[int]] = defaultdict(list)

    for offset, row in enumerate(built.inlet_rows):
        excel_row = offset + 3
        day_spans[row.date].append(excel_row)
        day = _parse_day(row.date)
        sd_on = _vendor_present(row.sd_type, row.sd_pct, row.sd_kg)
        yy_on = _vendor_present(row.yy_type, row.yy_pct, row.yy_kg)
        sd_diff = _diff_ratio(row.man_type, row.sd_type, row.man_pct, row.sd_pct) if sd_on else None
        yy_diff = _diff_ratio(row.man_type, row.yy_type, row.man_pct, row.yy_pct) if yy_on else None
        sd_dkg, sd_ratio = _weight_pair(row.man_kg, row.sd_kg)
        yy_dkg, yy_ratio = _weight_pair(row.man_kg, row.yy_kg)

        man_class = classify_type(row.man_type)
        # 样表着色规则：人工料型恒浅蓝 #8CDDFA；赛迪/用友与人工一致（判对）填浅蓝 #8CDDFA，不一致为白底
        man_fill = FILL_MATCH_BLUE if _clean(row.man_type) else None
        sd_fill = (
            FILL_MATCH_BLUE
            if row.sd_type and man_class and man_class == classify_type(row.sd_type)
            else FILL_WHITE
        )
        yy_fill = (
            FILL_MATCH_BLUE
            if row.yy_type and man_class and man_class == classify_type(row.yy_type)
            else (FILL_WHITE if row.yy_type else None)
        )

        values = [
            (1, None, None, None),
            (2, datetime(day.year, day.month, day.day) if day else row.date, "yyyy/m/d;@", None),
            (3, row.plate, None, None),
            (4, row.station, None, None),
            (5, row.man_type, None, man_fill),
            (6, row.man_pct, None, None),
            (7, row.sd_type, None, sd_fill),
            (8, row.sd_pct, None, None),
            (9, sd_acc.get(row.date), "0.00%", None),
            (10, row.yy_type or None, None, yy_fill),
            (11, row.yy_pct, None, None),
            (12, yy_acc.get(row.date), "0.00%", None),
            (13, sd_diff, "0.00%", None),
            (14, yy_diff, "0.00%", None),
            (15, row.man_kg, None, None),
            (16, row.sd_kg, None, None),
            (17, row.yy_kg, None, None),
            (18, sd_dkg, None, None),
            (19, yy_dkg, None, None),
            (20, sd_ratio, "0.00", None),
            (21, yy_ratio, "0.00", None),
        ]
        for col, value, fmt, fill in values:
            _style_cell(
                ws.cell(excel_row, col),
                value,
                fmt=fmt,
                fill=fill,
                font=FONT_INLET,
                alignment=CENTER,
            )
        ws.row_dimensions[excel_row].height = 18

    for rows in day_spans.values():
        if len(rows) < 2:
            continue
        ws.merge_cells(start_row=rows[0], start_column=2, end_row=rows[-1], end_column=2)
        ws.merge_cells(start_row=rows[0], start_column=9, end_row=rows[-1], end_column=9)
        ws.merge_cells(start_row=rows[0], start_column=12, end_row=rows[-1], end_column=12)

    widths = [
        6, 14, 13, 8,
        14, 10, 14, 10, 13, 14, 10, 13,
        14, 14,
        11, 11, 11, 14, 14, 14, 14,
    ]
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width


def _write_outlet_metrics_row(
    ws,
    excel_row: int,
    metrics: Optional[OutletMetrics],
    *,
    row_fill=FILL_OUTLET_WHITE,
    acc_fill=None,
    count_only: bool = False,
) -> None:
    def _cell_font(col: int):
        return FONT_OUTLET_ACC if col == 10 else FONT_OUTLET_BODY

    def _cell_align(col: int):
        return CENTER_NOWRAP if col == 10 else CENTER

    if metrics is None:
        for col in range(6, 15):
            _style_cell(
                ws.cell(excel_row, col),
                None,
                fill=acc_fill if (col == 10 and acc_fill is not None) else row_fill,
                font=_cell_font(col),
                alignment=_cell_align(col),
            )
        return

    if count_only:
        _style_cell(
            ws.cell(excel_row, 6),
            metrics.truck_count,
            fill=row_fill,
            font=FONT_OUTLET_BODY,
            alignment=CENTER,
        )
        for col in range(7, 15):
            _style_cell(
                ws.cell(excel_row, col),
                None,
                fill=acc_fill if (col == 10 and acc_fill is not None) else row_fill,
                font=_cell_font(col),
                alignment=_cell_align(col),
            )
        return

    cells = [
        (6, metrics.truck_count, None, row_fill),
        (7, metrics.correct, None, row_fill),
        (8, metrics.share_ok, None, row_fill),
        (9, metrics.weight_ok, None, row_fill),
        (10, metrics.accuracy, "0.00%", acc_fill or row_fill),
        (11, metrics.share_accuracy, "0.00%", row_fill),
        (12, metrics.avg_weight_diff, "0.00", row_fill),
        (13, metrics.weight_accuracy, "0.00%", row_fill),
        (14, metrics.avg_ratio, "0.00", row_fill),
    ]
    for col, val, fmt, fill in cells:
        _style_cell(
            ws.cell(excel_row, col),
            val,
            fmt=fmt,
            fill=fill,
            font=_cell_font(col),
            alignment=_cell_align(col),
        )


def _vba_outlet_border(row: int, col: int) -> Border:
    """逐格还原 VBA.xlsm outlet A1:N10 的边框粗细与主题色。"""
    if row == 1:
        if col == 2:
            return Border(right=_OUTLET_THIN_BLACK, top=_OUTLET_THIN_BLACK)
        return Border(left=_OUTLET_THIN_BLACK, right=_OUTLET_THIN_BLACK, top=_OUTLET_THIN_BLACK)

    left = right = top = bottom = None
    if col == 1:
        left = _OUTLET_THICK_NAVY
        if row == 2:
            top = bottom = _OUTLET_THICK_NAVY
        elif row == 10:
            bottom = _OUTLET_THICK_NAVY
    elif col == 2:
        left = right = _OUTLET_THICK_GRAY
        if row == 2:
            top = _OUTLET_THICK_NAVY
            bottom = _OUTLET_THICK_GRAY
        elif row == 9:
            bottom = _OUTLET_THICK_GRAY
        elif row == 10:
            top = _OUTLET_THICK_GRAY
            bottom = _OUTLET_THICK_NAVY
    elif col == 3:
        right = _OUTLET_THIN_TX
        if row == 2:
            top = bottom = _OUTLET_THICK_NAVY
        elif row == 10:
            bottom = _OUTLET_THICK_NAVY
    elif col == 4:
        left = _OUTLET_THIN_TX
        if row == 2:
            top = bottom = _OUTLET_THICK_NAVY
        elif row == 10:
            bottom = _OUTLET_THICK_NAVY
    else:
        if col == 5:
            left = _OUTLET_MED_GRAY
            right = _OUTLET_THIN_TX
        elif col == 14:
            left = _OUTLET_THIN_TX
            right = _OUTLET_THICK_NAVY
        else:
            left = right = _OUTLET_THIN_TX
        if row == 2:
            top = _OUTLET_THICK_NAVY
            bottom = _OUTLET_THIN_TX
        elif row in (3, 4, 5, 6):
            top = bottom = _OUTLET_THIN_TX
        elif row == 7:
            top = _OUTLET_THIN_TX
            bottom = _OUTLET_MED_GRAY_SEP
        elif row == 8:
            bottom = _OUTLET_THIN_TX
        elif row == 9:
            top = _OUTLET_THIN_TX
            bottom = _OUTLET_THICK_GRAY
        elif row == 10:
            top = _OUTLET_THICK_GRAY
            bottom = _OUTLET_THICK_NAVY
    return Border(left=left, right=right, top=top, bottom=bottom)


def _apply_outlet_vba_borders(ws) -> None:
    """覆盖 _style_cell 的统一细黑框，还原 VBA.xlsm 的粗细/主题色。"""
    for row in range(1, 11):
        for col in range(1, 15):
            ws.cell(row, col).border = _vba_outlet_border(row, col)


def _write_outlet(ws, built: BuiltWorkbook) -> None:
    # 完全对齐 10月份统计表格镔鑫格式 & VBA.xlsm outlet 的 9 行结构
    headers = {
        1: "序号",
        3: "开始日期",
        4: "统计日期",
        5: "主料型",
        6: "车数",
        7: "主料型准确数量",
        8: "主料型占比差异（<10%)数量",
        9: "扣重误差±100KG数量",
        10: "主料型准确率",
        11: "主料型占比准确率\n（误差≤10%）",
        12: "平均扣重误差KG\n（误差≤100KG）",
        13: "扣杂误差±100KG准确率",
        14: "扣杂误差占比0.5~1.5",
    }
    for col in range(1, 15):
        _style_cell(
            ws.cell(1, col),
            headers.get(col),
            font=FONT_OUTLET_HEADER,
            alignment=CENTER,
        )
    ws.merge_cells("A1:B1")
    ws.row_dimensions[1].height = 56.5
    ws.freeze_panes = "A2"

    start_value = (
        datetime(built.start.year, built.start.month, built.start.day)
        if built.start
        else None
    )
    end_value = (
        datetime(built.end.year, built.end.month, built.end.day)
        if built.end
        else None
    )

    # 行 2..9：赛迪 8 行；行 10：用友 1 行「整体（不含中废、杂模）」
    for idx, name in enumerate(_OUTLET_SAIDI_ROWS):
        excel_row = 2 + idx
        is_overall = name == LABEL_OVERALL
        is_excl = name == LABEL_EXCL
        row_fill = FILL_SAIDI_GREEN if (is_overall or is_excl) else FILL_OUTLET_WHITE
        acc_fill = FILL_SAIDI_ACC_GREEN if is_excl else row_fill

        _style_cell(
            ws.cell(excel_row, 1),
            None,
            fill=FILL_SEQ_ORANGE,
            font=FONT_OUTLET_BODY,
            alignment=CENTER_NOWRAP,
        )
        _style_cell(ws.cell(excel_row, 2), "赛迪" if excel_row == 2 else None, fill=FILL_SAIDI_GREEN, font=FONT_OUTLET_BODY)
        _style_cell(ws.cell(excel_row, 3), start_value if excel_row == 2 else None, fmt="yyyy/m/d;@", fill=FILL_OUTLET_WHITE, font=FONT_OUTLET_BODY)
        _style_cell(ws.cell(excel_row, 4), end_value if excel_row == 2 else None, fmt="yyyy/m/d;@", fill=FILL_OUTLET_WHITE, font=FONT_OUTLET_BODY)
        _style_cell(ws.cell(excel_row, 5), name, fill=row_fill, font=FONT_OUTLET_BODY)

        metrics = built.sd_stats.get(name)
        _write_outlet_metrics_row(
            ws,
            excel_row,
            metrics,
            row_fill=row_fill,
            acc_fill=acc_fill,
            count_only=(name in (CLASS_MEDIUM, CLASS_MISC)),
        )
        ws.row_dimensions[excel_row].height = 20.0

    # 第 10 行：用友 整体（不含中废、杂模）
    yy_row = 10
    _style_cell(
        ws.cell(yy_row, 1),
        None,
        fill=FILL_SEQ_ORANGE,
        font=FONT_OUTLET_BODY,
        alignment=CENTER_NOWRAP,
    )
    _style_cell(
        ws.cell(yy_row, 2),
        "用友",
        fill=FILL_YY_BLUE,
        font=FONT_OUTLET_BODY,
        alignment=CENTER_NOWRAP,
    )
    _style_cell(ws.cell(yy_row, 3), None, fmt="yyyy/m/d;@", fill=FILL_OUTLET_WHITE, font=FONT_OUTLET_BODY)
    _style_cell(ws.cell(yy_row, 4), None, fmt="yyyy/m/d;@", fill=FILL_OUTLET_WHITE, font=FONT_OUTLET_BODY)
    _style_cell(ws.cell(yy_row, 5), LABEL_EXCL, fill=FILL_YY_BLUE, font=FONT_OUTLET_BODY)
    _write_outlet_metrics_row(
        ws,
        yy_row,
        built.yy_stats.get(LABEL_EXCL),
        row_fill=FILL_YY_BLUE,
        acc_fill=FILL_YY_ACC_BLUE,
    )
    ws.row_dimensions[yy_row].height = 20.0

    # 合并：A/C/D 跨全周期 9 行（2..10），B 赛迪跨 8 行（2..9）
    ws.merge_cells("A2:A10")
    ws.merge_cells("B2:B9")
    ws.merge_cells("C2:C10")
    ws.merge_cells("D2:D10")
    # 合并后再写一次，避免中间行清空把指令日期冲掉
    ws["C2"].value = start_value
    ws["D2"].value = end_value
    if start_value is not None:
        ws["C2"].number_format = "yyyy/m/d;@"
    if end_value is not None:
        ws["D2"].number_format = "yyyy/m/d;@"

    _apply_outlet_vba_borders(ws)
    # 列宽对齐 VBA.xlsm outlet（A/B=13，C/D & F..N=10.58203125，E=24.5）
    widths = [
        13, 13, 10.58203125, 10.58203125, 24.5,
        10.58203125, 10.58203125, 10.58203125, 10.58203125,
        10.58203125, 10.58203125, 10.58203125, 10.58203125, 10.58203125,
    ]
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width


def summary_text(built: BuiltWorkbook, path: Path, weekly_txt_path: Optional[Path] = None) -> str:
    lines = [
        f"已生成镔鑫废钢检判统计表：{path}",
        (
            f"inlet {len(built.inlet_rows)} 车，"
            f"中废 {built.dropped_medium} 车、杂摸 {built.dropped_misc} 车不写入 inlet，"
            f"计入 outlet 对应行车数及「整体」汇总。"
        ),
    ]
    if built.start and built.end:
        lines.append(f"日期 {built.start.isoformat()} ~ {built.end.isoformat()}")
    if weekly_txt_path:
        lines.append(f"周报：{weekly_txt_path}")
    lines.extend(built.notes)
    return "\n".join(lines)
