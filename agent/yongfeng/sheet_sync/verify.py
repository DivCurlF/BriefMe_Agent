"""仅从当前白名单文档验收。任何无法读取的单元格都不能视为空白。"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import period, reader, speed
from .browser import is_login_required, wait_for_sheet_ready
from .config import PERIOD_SHEETS, READONLY_SHEETS, SHEET_MAPPINGS, validate_doc_url
from .models import SinterRow
from .prepare import extract_sinter_rows, matches_expected_row
from .xlsx_reader import read_xlsx_sheets

EXPECTED_TABS = READONLY_SHEETS | {m.target_sheet for m in SHEET_MAPPINGS}


def check_document(page):
    validate_doc_url(page.url)
    if is_login_required(page):
        raise RuntimeError("登录失效，请重新登录后预演")
    names = [t["name"] for t in reader.list_sheet_tabs(page)]
    if (len(names) != len(EXPECTED_TABS) or set(names) != EXPECTED_TABS) and (
        set(names) < EXPECTED_TABS and callable(getattr(page, "wait_for_timeout", None))
    ):
        for _ in range(10):
            page.wait_for_timeout(200)
            names = [t["name"] for t in reader.list_sheet_tabs(page)]
            if len(names) == len(EXPECTED_TABS) and set(names) == EXPECTED_TABS:
                return
            if not (set(names) < EXPECTED_TABS):
                break
    if len(names) != len(EXPECTED_TABS) or set(names) != EXPECTED_TABS:
        raise RuntimeError("五张工作表名称与正式文档不符")


@speed.timed("save_wait")
def wait_saved(page, sheet, *, timeout=reader.SYNC_TIMEOUT_S, guard=None):
    """自动保存说明不是提交回执；还需刷新和导出复核。"""
    deadline = time.monotonic() + timeout
    since = None
    hold = 0.45 if speed.fast() else 0.8
    poll = 0.12 if speed.fast() else 0.15
    while time.monotonic() < deadline:
        (guard or reader.require_active)(page, sheet)
        if is_login_required(page):
            raise RuntimeError("登录失效，写入状态待确认")
        errors = page.get_by_text(re.compile("保存失败|同步失败|网络已断开|离线编辑"))
        if any(item.is_visible() for item in errors.all()):
            raise RuntimeError("云端保存异常，请核对线上状态")
        busy = page.get_by_text(re.compile("正在同步内容|公式计算中|正在保存"))
        if any(item.is_visible() for item in busy.all()):
            since = None
        elif since is None:
            since = time.monotonic()
        elif time.monotonic() - since >= hold:
            return
        time.sleep(poll)
    raise TimeoutError(f"{sheet} 云端同步状态在 {timeout:g} 秒内未稳定，禁止自动重试")


def read_block(page, sheet, start, count):
    reader.require_unblocked(page)
    reader.require_active(page, sheet)
    reader._wait_sheet_idle(page)
    if speed.fast():
        from . import bulk
        try:
            return bulk.copy(page, sheet, start, count)
        except bulk.Unavailable:
            # 复制失败只回退读取，不允许据此改写或判断为空。
            speed.count("read_fallback")
            reader.require_active(page, sheet)
    read = reader.read_cells_individually if speed.fast() else reader.read_cells
    block = [read(page, n) for n in range(start, start + count)]
    reader.require_active(page, sheet)
    return block


def require_empty(page, sheet, start, count, *, for_write=False):
    if for_write and speed.fast():
        from . import bulk
        block = bulk.copy(page, sheet, start, count, for_write=True)
    else:
        block = read_block(page, sheet, start, count)
    for n, cells in enumerate(block, start):
        if any(cells):
            raise RuntimeError(f"{sheet} R{n} 目标区域非空，禁止覆盖")


def match_block(block, start, rows):
    if len(rows) != len(block):
        raise RuntimeError("回读行数不符")
    for n, (cells, row) in enumerate(zip(block, rows), start):
        if not reader.matches_expected_row(cells, row):
            raise RuntimeError(f"R{n} 回读不一致或仅部分写入，禁止自动重试")


def verify_rows(page, sheet, start, rows):
    # 首次跳到远行区块时先等首格云端懒加载完成，避免误判为空白导致不符
    if rows:
        reader.read_cell_via_formula_bar(page, f"A{start}", wait_nonempty_s=10.0)
    match_block(read_block(page, sheet, start, len(rows)), start, rows)


def refresh_and_verify(page, sheet, start, rows):
    reader.require_active(page, sheet)
    page.reload(wait_until="domcontentloaded", timeout=60000)
    validate_doc_url(page.url)
    wait_for_sheet_ready(page)
    check_document(page)
    reader.activate(page, sheet)
    verify_rows(page, sheet, start, rows[:1])
    if len(rows) > 1:
        verify_rows(page, sheet, start + len(rows) - 1, rows[-1:])
    require_empty(page, sheet, start + len(rows), 1)


@speed.timed("export")
def snapshot(page, directory: Path):
    """只重试未取得文件的导出，不重放任何编辑，也不重试文档或 XML 校验失败。"""
    for attempt in range(3):
        reader.require_unblocked(page)
        if attempt:
            validate_doc_url(page.url)
            page.keyboard.press("Escape")
            page.wait_for_timeout(1500)
        check_document(page)
        reader._wait_sheet_idle(page)
        dest = directory if not attempt else directory / f"retry_{attempt}"
        try:
            path = reader.export_sheet_xlsx(page, dest)
        except TimeoutError:
            path = None
        if path is not None:
            break
    else:
        raise RuntimeError("连续 3 次未取得当前在线导出快照，禁止继续写入")
    check_document(page)
    sheets = read_xlsx_sheets(path)
    if set(sheets) != EXPECTED_TABS:
        raise RuntimeError("导出快照工作表不符")
    return sheets


def checked_history(raw, number: int, live: SinterRow, count: int):
    """二分只能找出连续区域边界；用全量在线快照排除空洞、公式及远处残留。"""
    history, last = extract_sinter_rows(raw)
    # 早期历史表可能存在少量空行/说明行，允许 len(history) <= last - 2，但绝不允许末行后有任何 A–S 非空格
    if (not history or last != number or history[-1].source_row_num != last
            or any(r > last and c < 19 for r, c in raw.cells)):
        raise ValueError(f"{raw.name} 末行变化、历史空洞或残缺（页面 R{number}，导出 R{last}）")
    for address in raw.merges:
        start, end = address.split(":") if ":" in address else (address, address)
        r1, r2 = (int(re.search(r"\d+$", ref)[0]) for ref in (start, end))
        if r1 <= last + count and r2 > last:
            raise ValueError("目标区域含合并单元格")
    if not raw.rows[last][0] and not any(
        re.fullmatch(r"A\d+:A\d+", ref)
        and int(ref.split(":")[0][1:]) < last <= int(ref.split(":")[1][1:])
        for ref in raw.merges
    ):
        raise ValueError("末行日期为空且未合并")
    if live.key != history[-1].key:
        raise ValueError("实时末行与新导出时间不一致")
    return history


def repair_ranges(raw, source):
    """两表均须唯一匹配全部来源明细。非连续行拆段，禁止跨过不相关记录。"""
    history, _ = extract_sinter_rows(raw)
    by_key = {}
    for row in history:
        by_key.setdefault(row.key, []).append(row.source_row_num)
    if not source or any(a.key >= b.key for a, b in zip(source, source[1:])):
        raise ValueError(f"{raw.name} 来源为空、乱序或重复")
    result = []
    for row in source:
        numbers = by_key.get(row.key, [])
        if len(numbers) != 1:
            raise ValueError(f"{raw.name} {row.key} 未找到唯一记录")
        n = numbers[0]
        if not matches_expected_row(raw.rows[n], row, date1904=raw.date1904, tolerance=1e-6):
            raise ValueError(f"{raw.name} R{n} 与来源 19 列不一致")
        if any(raw.cells.get((n, c), (None, None, None))[2] is not None for c in range(19)):
            raise ValueError(f"{raw.name} R{n} 包含公式")
        if result and result[-1][0] + len(result[-1][1]) == n:
            result[-1][1].append(row)
        else:
            result.append((n, [row]))
    for ref in raw.merges:
        first, _, last = ref.partition(":")
        if re.fullmatch(r"[A-S]\d+", first):
            r1, r2 = (int(re.search(r"\d+$", a)[0]) for a in (first, last or first))
            if any(start <= r2 and start + len(rows) > r1 for start, rows in result):
                raise ValueError(f"{raw.name} 样式区含合并单元格 {ref}")
    return result


def outside(block, end):
    return {key: value for key, value in block.items() if not (3 <= key[0] <= end and key[1] < 19)}


def verify_border_changes(old, new, ranges, *, summary_row=None):
    """仅放行指定的 A:S 区域、汇总 A:L 及邻格朝向这些区域的边。"""
    if old.borders == new.borders:
        return
    areas = [(start, end, 19) for start, end in ranges]
    if summary_row is not None:
        areas.append((summary_row, summary_row, 12))
    if not areas or old.borders is None or new.borders is None:
        raise RuntimeError(f"{old.name} 计划外框线发生变化")
    for r, c in old.borders.keys() | new.borders.keys():
        before = old.borders.get((r, c), {})
        after = new.borders.get((r, c), {})
        if before == after or any(c < width and start <= r <= end for start, end, width in areas):
            continue
        for edge in before.keys() | after.keys():
            if before.get(edge) == after.get(edge):
                continue
            if any((c < width and r == start - 1 and edge == "bottom")
                   or (c < width and r == end + 1 and edge == "top")
                   or (c == width and start <= r <= end and edge == "left")
                   for start, end, width in areas):
                continue
            raise RuntimeError(f"{old.name} R{r}C{c + 1} {edge} 计划外框线发生变化")


def verify_snapshots(before, after, appended, replaced=None, *, styled=None):
    """只允许预期新增单元格改变；比较其余所有列的值、类型、公式和合并区。"""
    if set(before) != EXPECTED_TABS or list(before) != list(after):
        raise RuntimeError("工作表集合或顺序发生变化")
    replaced = replaced or {}
    styled = styled or {}
    if (set(replaced) - set(PERIOD_SHEETS.values())
            or (set(appended) | set(styled)) - {m.target_sheet for m in SHEET_MAPPINGS}):
        raise RuntimeError("只读表或非法工作表出现写入计划")
    for name, old in before.items():
        new = after[name]
        if new.merges != old.merges or new.date1904 != old.date1904:
            raise RuntimeError(f"{name} 合并区域或日期系统改变")
        if name in replaced:
            plan = replaced[name]
            if (plan.sheet != name or period.old_summary_row(old) != plan.old_end
                    or outside(old.cells, plan.clear_end) != outside(new.cells, plan.clear_end)
                    or not period.data_matches(new, plan)):
                raise RuntimeError(f"{name} 副表明细、汇总、空行或计划外单元格发生变化")
            if not period.grid_matches(new, plan):
                raise RuntimeError(f"{name} 细灰框线或空白区框线验收失败")
            if plan.summary_only(old):
                if old.cells != new.cells:
                    raise RuntimeError(f"{name} 修复汇总框线时内容发生变化")
                verify_border_changes(old, new, [], summary_row=plan.end)
            elif plan.needs_border_clear(old):
                verify_border_changes(old, new, [(3, plan.clear_end)])
            else:
                verify_border_changes(old, new, [(3, plan.end - 3)], summary_row=plan.end)
            continue
        ranges = list(styled.get(name, []))
        if name in appended:
            start, rows = appended[name]
            ranges.append((start, start + len(rows) - 1))
        verify_border_changes(old, new, ranges)
        remaining = new.cells.copy()
        if name in appended:
            if name in READONLY_SHEETS:
                raise RuntimeError("只读表出现写入计划")
            start, rows = appended[name]
            for number, row in enumerate(rows, start):
                cells = new.rows.get(number, [])
                if not reader.matches_expected_row(cells, row, date1904=new.date1904):
                    raise RuntimeError(f"{name} R{number} 云端导出值不符")
                for c in range(19):
                    entry = remaining.pop((number, c), None)
                    if entry is None:
                        continue
                    kind, _, formula = entry
                    if formula is not None or (c != 2 and kind != "n"):
                        raise RuntimeError(f"{name} R{number} 日期、时间或数值未保存为数字")
        if old.cells != remaining:
            raise RuntimeError(f"{name} 计划外单元格发生变化")
