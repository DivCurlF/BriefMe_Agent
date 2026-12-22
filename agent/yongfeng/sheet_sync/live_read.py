"""免下载在线读取：只读主表末尾窗口和副表实际区域，避免每次导出整份大工作簿。"""
from __future__ import annotations

import json
import math
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from . import bulk, capacity, config, formatting, period, reader, speed, verify
from .config import EXPECTED_COL_COUNT, PERIOD_SHEETS, SHEET_MAPPINGS
from .models import SinterRow
from .prepare import _is_summary_or_header_row, matches_expected_row, normalize_date, normalize_time
from .xlsx_reader import RawSheet

_DEFAULT_MAIN_HINTS = {
    SHEET_MAPPINGS[0].target_sheet: 1508,
    SHEET_MAPPINGS[1].target_sheet: 1784,
}
_DEFAULT_PERIOD_HINTS = {
    PERIOD_SHEETS[SHEET_MAPPINGS[0].key]: 25,
    PERIOD_SHEETS[SHEET_MAPPINGS[1].key]: 60,
}


def _hints_path() -> Path:
    return config.sync_root() / "tail_hints.json"


def load_tail_hints(path: Path | None = None) -> dict[str, dict[str, int]]:
    target = path or _hints_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                str(k): {
                    "last_row": int(v["last_row"]),
                    "physical_max": int(v.get("physical_max", v["last_row"])),
                }
                for k, v in data.items()
                if isinstance(v, dict) and isinstance(v.get("last_row"), int)
            }
    except Exception:
        pass
    return {}


def save_tail_hints(hints: dict[str, dict[str, int]], path: Path | None = None) -> None:
    target = path or _hints_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        tmp.write_text(json.dumps(hints, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def default_main_hint(sheet: str, hints: dict[str, dict[str, int]]) -> int:
    entry = hints.get(sheet)
    if entry and entry.get("last_row", 0) >= 3:
        return entry["last_row"]
    return _DEFAULT_MAIN_HINTS.get(sheet, 1508)


def default_period_hint(sheet: str, hints: dict[str, dict[str, int]]) -> int:
    entry = hints.get(sheet)
    if entry and entry.get("physical_max", 0) >= 3:
        return entry["physical_max"]
    return _DEFAULT_PERIOD_HINTS.get(sheet, 60)


def check_capacity_fast(page, sheet: str, required_row: int, cached_max: int | None = None) -> int:
    """测量主表精确物理边界；cached_max 准确时仅 3 次名称框跳转即可确认，避免越界超时。"""
    reader.require_active(page, sheet)
    hint = max(4, cached_max or required_row)
    return capacity.detect_max_physical_row(page, sheet, hint_row=hint)


def _copy_rows(page, sheet: str, start: int, count: int) -> list[list[str]]:
    # bulk.copy 使用页面内静默 copy 拦截，不触碰系统剪贴板，任何模式下都可优先加速只读回读。
    try:
        return bulk.copy(page, sheet, start, count)
    except (bulk.Unavailable, RuntimeError) as exc:
        if isinstance(exc, RuntimeError) and not isinstance(exc, bulk.Unavailable) and "名称框未选中" not in str(exc):
            raise
        speed.count("read_fallback")
        reader.require_active(page, sheet)
    return verify.read_block(page, sheet, start, count)


def _parse_block_rows(page, sheet: str, start_row: int, block: list[list[str]]) -> list[SinterRow]:
    rows: list[SinterRow] = []
    last_date: str | None = None
    for offset, raw_cells in enumerate(block):
        row_num = start_row + offset
        cells = [str(v or "").strip() for v in raw_cells[:EXPECTED_COL_COUNT]]
        if len(cells) < EXPECTED_COL_COUNT:
            cells.extend([""] * (EXPECTED_COL_COUNT - len(cells)))
        if not any(cells) or _is_summary_or_header_row(cells):
            continue
        date_val = normalize_date(cells[0])
        time_val = normalize_time(cells[1])
        if date_val is not None:
            last_date = date_val
        elif time_val is not None:
            if last_date is None and row_num > 3:
                prev = row_num - 1
                while prev >= 3:
                    cand = reader.read_cell_via_formula_bar(page, f"A{prev}")
                    d = normalize_date(cand) if cand else None
                    if d:
                        last_date = d
                        break
                    if not reader.read_cell_via_formula_bar(page, f"B{prev}"):
                        break
                    prev -= 1
            date_val = last_date
        if date_val is None or time_val is None or not cells[2]:
            raise ValueError(f"{sheet} R{row_num} 记录残缺")
        values = []
        for raw_val in cells[3:]:
            if not raw_val:
                values.append(None)
                continue
            try:
                num = round(float(raw_val.rstrip("%").strip()), 2)
            except ValueError as exc:
                raise ValueError(f"{sheet} R{row_num} 数值非法: {raw_val!r}") from exc
            if not math.isfinite(num):
                raise ValueError(f"{sheet} R{row_num} 数值非法")
            values.append(num)
        if all(v is None for v in values):
            raise ValueError(f"{sheet} R{row_num} 缺少有效数值")
        rows.append(SinterRow(date_val, time_val, cells[2], tuple(values), row_num))
    return rows


@speed.timed("read_tail")
def read_main_tail_history(
    page,
    sheet: str,
    last_row: int,
    last_sinter: SinterRow,
    source_rows: list[SinterRow],
    *,
    chunk_size: int = 50,
) -> list[SinterRow]:
    """按 50 行分块向前读取主表末尾历史，覆盖来源最早日期及末段排序校验窗口。"""
    earliest_needed = min(r.key for r in source_rows)
    min_window = max(len(source_rows) + 5, 20)
    collected: list[SinterRow] = []
    end = last_row
    while end >= 3:
        span = max(chunk_size, min_window) if end == last_row else chunk_size
        start = max(3, end - span + 1)
        block = _copy_rows(page, sheet, start, end - start + 1)
        parsed = _parse_block_rows(page, sheet, start, block)
        collected = parsed + collected
        if start == 3:
            break
        if collected and collected[0].key < earliest_needed and len(collected) >= min_window:
            break
        end = start - 1
    if not collected or collected[-1].source_row_num != last_row:
        raise ValueError(f"{sheet} 末尾历史回读不一致（预期末行 R{last_row}）")
    if not matches_expected_row(last_sinter.to_tsv_cells(), collected[-1]):
        raise ValueError(f"{sheet} 末行 R{last_row} 实时值与末尾区块不一致")
    return collected


def _clean_number(text: str) -> str | None:
    s = text.strip().rstrip("%").strip()
    if not s:
        return None
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    return format(dec, "f")


def build_live_period_sheet(sheet: str, start_row: int, lines: list[list[str]]) -> RawSheet:
    """将网页复制回读的副表单元格构造成与 xlsx_reader 兼容的 RawSheet。"""
    rows: dict[int, list[str | None]] = {}
    cells: dict[tuple[int, int], tuple[str, str, None]] = {}
    for offset, raw_line in enumerate(lines):
        rnum = start_row + offset
        stripped = [str(v or "").strip() for v in raw_line[:EXPECTED_COL_COUNT]]
        if len(stripped) < EXPECTED_COL_COUNT:
            stripped.extend([""] * (EXPECTED_COL_COUNT - len(stripped)))
        if not any(stripped):
            continue
        if rnum <= 2:
            row_vals = [v if v else None for v in stripped]
            rows[rnum] = row_vals
            for c, v in enumerate(row_vals):
                if v is not None:
                    cells[rnum, c] = ("text", v, None)
            continue

        is_summary = stripped[0] == period.LABELS[0]
        row_vals: list[str | None] = [None] * EXPECTED_COL_COUNT
        for c, raw_val in enumerate(stripped):
            if not raw_val:
                continue
            if is_summary:
                if c < 12 and c % 2 == 0:
                    row_vals[c] = raw_val
                    cells[rnum, c] = ("text", raw_val, None)
                elif c < 12 and c % 2 == 1:
                    num = _clean_number(raw_val)
                    if num is not None:
                        row_vals[c] = num
                        cells[rnum, c] = ("n", num, None)
                    else:
                        row_vals[c] = raw_val
                        cells[rnum, c] = ("text", raw_val, None)
                else:
                    row_vals[c] = raw_val
                    cells[rnum, c] = ("text", raw_val, None)
            else:
                if c == 0:
                    norm = normalize_date(raw_val)
                    if norm is not None:
                        row_vals[c] = norm
                        cells[rnum, c] = ("n", norm, None)
                    else:
                        row_vals[c] = raw_val
                        cells[rnum, c] = ("text", raw_val, None)
                elif c == 1:
                    norm = normalize_time(raw_val)
                    if norm is not None:
                        row_vals[c] = norm
                        cells[rnum, c] = ("n", norm, None)
                    else:
                        row_vals[c] = raw_val
                        cells[rnum, c] = ("text", raw_val, None)
                elif c == 2:
                    row_vals[c] = raw_val
                    cells[rnum, c] = ("text", raw_val, None)
                else:
                    num = _clean_number(raw_val)
                    if num is not None:
                        row_vals[c] = num
                        cells[rnum, c] = ("n", num, None)
                    else:
                        row_vals[c] = raw_val
                        cells[rnum, c] = ("text", raw_val, None)
        rows[rnum] = row_vals
    return RawSheet(sheet, rows, False, cells, frozenset(), {})


@speed.timed("read_period")
def read_period_live(page, sheet: str, cached_max: int | None = None, *, chunk_size: int = 60) -> tuple[RawSheet, int]:
    """免下载直接在线读取副表（表头 + 明细 + 汇总），返回 (RawSheet, physical_max)。"""
    reader.activate(page, sheet)
    limit = capacity.detect_max_physical_row(page, sheet, hint_row=max(4, cached_max or 60))
    all_lines: list[list[str]] = []
    start = 1
    found_summary = False
    trailing_blanks = 0
    while start <= limit:
        count = min(chunk_size, limit - start + 1)
        block = _copy_rows(page, sheet, start, count)
        all_lines.extend(block)
        for offset, line in enumerate(block):
            rnum = start + offset
            if rnum <= 2:
                continue
            first = str(line[0] or "").strip() if line else ""
            if first == period.LABELS[0]:
                found_summary = True
                trailing_blanks = 0
            elif any(str(v or "").strip() for v in line[:EXPECTED_COL_COUNT]):
                trailing_blanks = 0
            else:
                trailing_blanks += 1
        start += count
        if (found_summary and trailing_blanks >= 5) or (not found_summary and trailing_blanks >= 15):
            break
    raw = build_live_period_sheet(sheet, 1, all_lines)
    return raw, limit
