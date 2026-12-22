"""19 列烧结矿数据标准化、明细提取与 TSV 序列化。"""
from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .config import EXPECTED_COL_COUNT, SHEET_MAPPINGS
from .models import SinterRow
from .xlsx_reader import RawSheet, read_xlsx_sheets

_DATE_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?$")
_SUMMARY_MARKERS = ("平均误差", "不包含异常数据", "汇总", "合计")


def normalize_date(raw: Optional[str], *, date1904: bool = False) -> Optional[str]:
    """将文本日期或 Excel 序列号规范为 YYYY/MM/DD。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None

    m = _DATE_RE.match(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            dt = datetime(y, mo, d)
            return dt.strftime("%Y/%m/%d")
        except ValueError:
            return None

    try:
        num = float(s)
    except ValueError:
        return None

    # 合理 Excel 日期序列范围（2000 ~ 2100 年）
    if not (35000.0 <= num <= 80000.0):
        return None
    base = datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)
    dt = base + timedelta(days=int(round(num)))
    return dt.strftime("%Y/%m/%d")


def normalize_time(raw: Optional[str]) -> Optional[str]:
    """将文本时间或 Excel 小数时间序列规范为 HH:MM（四舍五入到分钟精度）。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None

    m = _TIME_RE.match(s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        ss = int(m.group(3)) if m.group(3) is not None else 0
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            return None
        total_min = hh * 60 + mm + (1 if ss >= 30 else 0)
        total_min %= 24 * 60
        return f"{total_min // 60:02d}:{total_min % 60:02d}"

    try:
        num = float(s)
    except ValueError:
        return None

    if num < 0:
        return None
    frac = num - int(num) if num >= 1.0 else num
    total_min = int(round(frac * 24.0 * 60.0)) % (24 * 60)
    return f"{total_min // 60:02d}:{total_min % 60:02d}"


def _parse_float(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _is_summary_or_header_row(cells: Sequence[Optional[str]]) -> bool:
    a = str(cells[0] or "").strip()
    b = str(cells[1] or "").strip()
    c = str(cells[2] or "").strip()
    if a == "日期" or b == "时间" or c == "烧结类别":
        return True
    if any(marker in a for marker in _SUMMARY_MARKERS):
        return True
    if any(marker in c for marker in _SUMMARY_MARKERS):
        return True
    # R2 二级表头（D 列是 0-5mm%）
    d = str(cells[3] or "").strip()
    if not a and not b and "mm%" in d:
        return True
    return False


def extract_sinter_rows(raw_sheet: RawSheet) -> Tuple[List[SinterRow], int]:
    """从原始工作表提取标准 19 列明细行（支持历史表中合并日期单元格的向下继承）。

    返回: (rows, last_business_row_num)
    """
    rows: List[SinterRow] = []
    last_date: Optional[str] = None
    last_row_num = 2  # 表头占 1-2 行

    for rnum in sorted(raw_sheet.rows.keys()):
        if rnum <= 2:
            continue
        cells = raw_sheet.rows[rnum]
        if len(cells) < EXPECTED_COL_COUNT:
            cells = list(cells) + [None] * (EXPECTED_COL_COUNT - len(cells))

        if _is_summary_or_header_row(cells):
            continue

        date_val = normalize_date(cells[0], date1904=raw_sheet.date1904)
        time_val = normalize_time(cells[1])
        material = str(cells[2] or "").strip()

        if date_val is not None:
            last_date = date_val
        elif time_val is not None and last_date is not None:
            # 早期历史表存在按天合并日期单元格（如 A3:A8），A4..A8 为空但 B 列有时间
            date_val = last_date

        if date_val is None or time_val is None:
            continue

        numeric_vals = tuple(_parse_float(cells[idx]) for idx in range(3, EXPECTED_COL_COUNT))
        if all(v is None for v in numeric_vals):
            continue

        rows.append(
            SinterRow(
                date_str=date_val,
                time_str=time_val,
                material=material or "自产烧结矿",
                values=numeric_vals,
                source_row_num=rnum,
            )
        )
        last_row_num = rnum

    return rows, last_row_num


def load_source_workbook(path: Path | str) -> Dict[str, List[SinterRow]]:
    """读取 BriefMe 导出的永锋烧结矿 Excel，返回 {mapping.key: rows}。"""
    sheets = read_xlsx_sheets(path, max_cols=EXPECTED_COL_COUNT)
    out: Dict[str, List[SinterRow]] = {}
    for mapping in SHEET_MAPPINGS:
        if mapping.source_sheet not in sheets:
            raise ValueError(
                f"来源 Excel 缺少工作表 {mapping.source_sheet!r}（实际包含: {list(sheets.keys())}）"
            )
        rows, _ = extract_sinter_rows(sheets[mapping.source_sheet])
        out[mapping.key] = rows
    return out


def load_remote_baseline_workbook(path: Path | str) -> Dict[str, Tuple[List[SinterRow], int]]:
    """读取腾讯文档导出的正式表副本，返回 {mapping.key: (rows, last_row_num)}。"""
    sheets = read_xlsx_sheets(path, max_cols=EXPECTED_COL_COUNT)
    out: Dict[str, Tuple[List[SinterRow], int]] = {}
    for mapping in SHEET_MAPPINGS:
        if mapping.target_sheet not in sheets:
            raise ValueError(
                f"腾讯文档导出文件缺少目标主表 {mapping.target_sheet!r}（实际包含: {list(sheets.keys())}）"
            )
        out[mapping.key] = extract_sinter_rows(sheets[mapping.target_sheet])
    return out


def build_tsv_block(rows: Sequence[SinterRow]) -> Tuple[str, str]:
    """生成 19 列 TSV 文本块及其 SHA-256 摘要。"""
    if not rows:
        return "", ""
    tsv = "\n".join(r.to_tsv_line() for r in rows)
    digest = hashlib.sha256(tsv.encode("utf-8")).hexdigest()
    return tsv, digest


def load_checked_source(path: Path | str) -> Dict[str, List[SinterRow]]:
    """正式同步不得静默忽略损坏行，禁止将任意公式或控制字符交给编辑器。"""
    sheets = read_xlsx_sheets(path)
    dates = re.findall(r"\d{4}-\d{2}-\d{2}", Path(path).stem)
    bounds = [normalize_date(s) for s in dates]
    if dates and (len(dates) != 2 or not all(bounds) or bounds[0] > bounds[1]):
        raise ValueError("文件名日期区间无效")
    result = {}
    for mapping in SHEET_MAPPINGS:
        sheet = sheets[mapping.source_sheet]
        rows, last = extract_sinter_rows(sheet)
        if not rows:
            raise ValueError(f"{sheet.name} 无有效明细")
        by_number = {r.source_row_num: r for r in rows}
        for number, cells in sheet.rows.items():
            if number <= 2 or (number > last and _is_summary_or_header_row(cells)):
                continue
            row = by_number.get(number)
            if (not row or not normalize_date(cells[0], date1904=sheet.date1904)
                    or cells[2] != "自产烧结矿"):
                raise ValueError(f"{sheet.name} R{number} 日期、时间或类别无效")
            if bounds and not bounds[0] <= row.date_str <= bounds[1]:
                raise ValueError(f"{sheet.name} R{number} 超出文件名日期区间")
            for raw, value in zip(cells[3:], row.values):
                if raw is not None and (value is None or not math.isfinite(value)):
                    raise ValueError(f"{sheet.name} R{number} 数值异常")
        if any(3 <= r <= last and expr is not None
               for (r, _), (_, _, expr) in sheet.cells.items()):
            raise ValueError(f"{sheet.name} 明细含公式")
        result[mapping.key] = rows
    return result


def matches_expected_row(copied_row: Sequence[Optional[str]], expected: SinterRow, *,
                         date1904=False, tolerance=0.015) -> bool:
    """比对网页或导出回读的单行与基线 SinterRow 是否一致（兼容日期/时间显示格式）。"""
    if len(copied_row) != EXPECTED_COL_COUNT or len(expected.values) != 16:
        return False
    d = normalize_date(copied_row[0], date1904=date1904)
    t = normalize_time(copied_row[1])
    if d != expected.date_str or t != expected.time_str:
        return False
    if str(copied_row[2] or "").strip() != expected.material:
        return False

    # 校验数值列（D..S）
    for idx, exp_val in enumerate(expected.values, start=3):
        raw = "" if copied_row[idx] is None else str(copied_row[idx]).strip()
        if exp_val is None:
            if raw != "":
                return False
            continue
        try:
            got = float(raw.rstrip("%").strip())
        except ValueError:
            return False
        if not math.isfinite(got) or not math.isfinite(exp_val) or abs(got - exp_val) > tolerance + 1e-12:
            return False
    return True
