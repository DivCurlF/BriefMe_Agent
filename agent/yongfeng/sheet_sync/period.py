"""当期副表纯数据计划。汇总只按固定的六条公式计算，不执行文件中的公式。"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction

from .config import PERIOD_SHEETS
from .models import SinterRow
from .prepare import extract_sinter_rows, matches_expected_row
from .xlsx_reader import col_letters_to_index

BINS = ("0-5mm", "5-10mm", "10-25mm", "25-40mm", ">40mm")
LABELS = ("五区间平均误差（不包含异常数据）", *(f"{b}平均误差值（不包含异常数据）" for b in BINS))
HEADER = ["日期", "时间", "烧结类别", "筛分系统数据", *([None] * 4), "视觉系统数据",
          *([None] * 4), "每行误差值", "各区间误差值", *([None] * 4)]
SUBHEADER = [None] * 3 + [b + "%" for b in BINS] * 2 + [None] + [b + "%误差值" for b in BINS]
GREYS = {"808080", "7F7F7F", "7B7B7B"}


def summary_cells(rows):
    """O:S 分列忽略空值、保留零值。先求未舍入的五列均值，再算 B 列。"""
    averages = []
    for i in range(11, 16):
        values = [Fraction(str(row.values[i])) for row in rows if row.values[i] is not None]
        if not values:
            raise ValueError(f"{BINS[i-11]} 没有有效误差值，无法计算汇总")
        averages.append(sum(values) / len(values))
    cells = []
    for label, avg in zip(LABELS, [sum(averages) / 5, *averages]):
        value = Decimal(avg.numerator) / Decimal(avg.denominator)
        cells.extend((label, str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))))
    return tuple(cells)


def check_source_layout(raw, rows):
    n = len(rows) + 5
    if raw.rows.get(1) != HEADER or raw.rows.get(2) != SUBHEADER:
        raise ValueError(f"{raw.name} 来源表头不匹配")
    if [r.source_row_num for r in rows] != list(range(3, n - 2)):
        raise ValueError(f"{raw.name} 来源明细不连续")
    if tuple(raw.rows.get(n, [])[:12:2]) != LABELS:
        raise ValueError(f"{raw.name} 汇总标签或行号不符")
    if any(c < 19 and r >= n - 2 and (r != n or c >= 12) for r, c in raw.cells):
        raise ValueError(f"{raw.name} 来源汇总附近存在额外内容")
    formulas = [f"ROUND(AVERAGE(D{n},F{n},H{n},J{n},L{n}),2)", *(f"AVERAGE({c}:{c})" for c in "OPQRS")]
    expected = summary_cells(rows)
    for col in range(12):
        kind, value, formula = raw.cells.get((n, col), (None, None, None))
        if formula is not None:
            expr = re.sub(r"[\s$]", "", formula[0]).upper().lstrip("=")
            if col % 2 == 0 or expr != formulas[col // 2]:
                raise ValueError(f"{raw.name} 非预期汇总公式")
        elif col % 2 and (kind != "n" or not value or Decimal(value) != Decimal(expected[col])):
            raise ValueError(f"{raw.name} 来源静态汇总与复算值不一致")


@dataclass(frozen=True)
class PeriodPlan:
    sheet: str
    rows: tuple[SinterRow, ...]
    summary: tuple[str, ...]
    old_end: int
    limit: int
    fingerprint: str
    action: str

    @property
    def end(self):
        return len(self.rows) + 5

    @property
    def clear_end(self):
        return max(self.end, self.old_end)

    def needs_border_clear(self, raw):
        return any(3 <= r <= self.clear_end and c < 19 for r, c in (raw.borders or {}))

    def summary_only(self, raw):
        return self.action == "style" and detail_layout_matches(raw, self.end, self.clear_end)

    def describe(self):
        return dict(sheet=self.sheet, action=self.action, count=len(self.rows),
                    start_date=self.rows[0].date_str, end_date=self.rows[-1].date_str,
                    old_end=self.old_end, summary_row=self.end, clear_range=f"A3:S{self.clear_end}",
                    physical_max=self.limit, needs_expansion=self.end > self.limit,
                    fingerprint=self.fingerprint, totals=self.summary[1::2])


def old_summary_row(raw):
    """校验副表原结构，返回旧汇总行。无汇总时以 A:S 末条有效明细为界，空表返回 2。"""
    if raw.name not in PERIOD_SHEETS.values() or raw.rows.get(1) != HEADER or raw.rows.get(2) != SUBHEADER:
        raise ValueError(f"{raw.name} 不是已识别的当期副表")
    ends = [n for n, cells in raw.rows.items() if cells[0] == LABELS[0]]
    if len(ends) > 1:
        raise ValueError(f"{raw.name} 旧汇总不唯一")
    end = ends[0] if ends else None
    if end is not None and (end < 6 or tuple(raw.rows[end][:12:2]) != LABELS):
        raise ValueError(f"{raw.name} 旧汇总行位置或标签异常")
    used = {n for n, row in raw.rows.items() if n >= 3 and any(v not in (None, "") for v in row[:19])}
    for (n, c), (kind, value, formula) in raw.cells.items():
        if n < 3 or c >= 19:
            continue
        if formula is not None or (end is not None and n > end - 3 and (n != end or c >= 12)):
            raise ValueError(f"{raw.name} R{n} 有未知公式或额外内容")
        if n == end and c % 2 and kind != "n":
            raise ValueError(f"{raw.name} 汇总应为静态数值")
        if value not in (None, ""):
            used.add(n)
    history, last = extract_sinter_rows(raw)
    if any(not matches_expected_row(raw.rows[row.source_row_num], row, date1904=raw.date1904)
           for row in history):
        raise ValueError(f"{raw.name} 原明细存在残缺，禁止清除")
    if end is None:
        # 提取器会跳过无法识别的行，不能把备注或残缺的旧汇总误判成空白。
        if used != {row.source_row_num for row in history} or any(row.material != "自产烧结矿" for row in history):
            raise ValueError(f"{raw.name} 无旧汇总且含未知内容，禁止清除")
        _check_merges(raw)
        return last
    if len(history) != end - 5 or any(raw.rows[end][c] is None for c in range(12)):
        raise ValueError(f"{raw.name} 原明细或汇总存在残缺，禁止清除")
    return end


def data_matches(raw, plan):
    expected = {}
    for n, row in enumerate(plan.rows, 3):
        if not matches_expected_row(raw.rows.get(n, []), row, date1904=raw.date1904, tolerance=1e-6):
            return False
        for c, value in enumerate(row.to_tsv_cells()):
            if value:
                expected[n, c] = "text" if c == 2 else "n"
    for c, value in enumerate(plan.summary):
        entry = raw.cells.get((plan.end, c))
        if not entry or entry[1] is None or entry[0] != ("n" if c % 2 else "text"):
            return False
        same = Decimal(entry[1]) == Decimal(value) if c % 2 else entry[1] == value
        if not same:
            return False
        expected[plan.end, c] = "n" if c % 2 else "text"
    for pos, (kind, value, formula) in raw.cells.items():
        n, c = pos
        if 3 <= n <= plan.clear_end and c < 19:
            if (formula is not None or expected.pop(pos, None) != kind or value is None
                    or n not in raw.rows or raw.rows[n][c] != value):
                return False
    return not expected


def detail_grid_matches(raw, start, end, *, columns=19):
    """校验从 A 列开始的细灰线，共享边线可记在相邻格任一侧。"""
    if raw.borders is None:
        return False
    edges = raw.borders
    for n in range(start, end + 1):
        for c in range(columns):
            cell = edges.get((n, c), {})
            sides = [cell.get("bottom") or edges.get((n + 1, c), {}).get("top"),
                     cell.get("right") or edges.get((n, c + 1), {}).get("left")]
            if c == 0:
                sides.append(cell.get("left"))
            if n == start:
                sides.append(cell.get("top") or edges.get((start - 1, c), {}).get("bottom"))
            if any(not edge or edge[0] != "thin" or edge[1] not in GREYS for edge in sides):
                return False
    return True


def summary_grid_matches(raw, row):
    return detail_grid_matches(raw, row, row, columns=12)


def detail_layout_matches(raw, end, clear_end):
    """检查明细和留白。允许相邻单元格持有汇总 A:L 的外边线。"""
    if not detail_grid_matches(raw, 3, end - 3):
        return False
    for (n, c), sides in raw.borders.items():
        if c >= 19 or not end - 2 <= n <= clear_end or (n == end and c < 12):
            continue
        if n == end - 2 and set(sides) == {"top"}:
            continue
        if c < 12 and ((n == end - 1 and set(sides) == {"bottom"})
                       or (n == end + 1 and set(sides) == {"top"})):
            continue
        if n == end and c == 12 and set(sides) == {"left"}:
            continue
        return False
    return True


def grid_matches(raw, plan):
    return (detail_layout_matches(raw, plan.end, plan.clear_end)
            and summary_grid_matches(raw, plan.end))


def _check_merges(raw, end=None):
    for ref in raw.merges:
        start, _, stop = ref.partition(":")
        col, first = re.fullmatch(r"([A-Z]+)(\d+)", start).groups()
        last = int(re.search(r"\d+$", stop or start)[0])
        if col_letters_to_index(col) < 19 and (end is None or int(first) <= end) and last >= 3:
            raise ValueError(f"{raw.name} 目标区含合并单元格 {ref}")


def plan_period(raw, rows, limit):
    old = old_summary_row(raw)
    _check_merges(raw, max(old, len(rows) + 5))
    if old > limit or raw.borders is None:
        raise ValueError(f"{raw.name} 物理行数或边框信息异常")
    borders = sorted((key, sorted(edges.items())) for key, edges in raw.borders.items())
    fingerprint = hashlib.sha256(repr((sorted(raw.cells.items()), sorted(raw.merges), borders)).encode()).hexdigest()
    plan = PeriodPlan(raw.name, tuple(rows), summary_cells(rows), old, limit, fingerprint, "replace")
    if data_matches(raw, plan):
        return replace(plan, action="unchanged" if grid_matches(raw, plan) else "style")
    return plan
