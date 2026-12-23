"""按物理坐标读云端，过滤或分片状态不确定时禁止视为空表。"""
import re

from agent.tencent_docs import Grid, detect_max_physical_row
from .config import EXPECTED_TABS, INLET_SHEET, LOCAL_TO_REMOTE, OUTLET_SHEET, validate_doc_url
from .models import DayBlock, History, Period
from .source import DAILY, LABELS, as_day, integer, metrics, truck
from .table import parse_copy_html

grid = Grid(validate_doc_url, EXPECTED_TABS)
copy_html = grid.copy_html
check_document = grid.check_document


def read_range(page, sheet, first, last, *, header=False):
    grid.require_active(page, sheet)
    inlet = sheet == INLET_SHEET
    ref = f"A{first}:{'W' if inlet else 'N'}{last}"
    raw = copy_html(page, ref)
    grid.require_active(page, sheet)
    return parse_copy_html(raw, last - first + 1, inlet=inlet, header=header)


def require_blank(page, sheet, first, last):
    for start in range(first, last + 1, 100):
        block = read_range(page, sheet, start, min(start + 99, last))
        if any(not c.empty or c.width != 1 or c.height != 1 for row in block.cells for c in row):
            raise ValueError(f"{sheet} 从第 {start} 行起有残留内容、公式或合并格")


def read_days(cells, first):
    days = []
    i = 0
    while i < len(cells):
        h = cells[i][1].height
        day = as_day(cells[i][1].value)
        if i + h > len(cells) or (days and day <= days[-1].day):
            raise ValueError("日期倒序、重复或日块不完整")
        rows = []
        for row in cells[i:i+h]:
            for j, cell in enumerate(row):
                if cell.width != 1 or cell.height != (h if j in DAILY else 1):
                    raise ValueError(f"第 {first + i} 行合并结构不符")
            values = [row[j].value for j in LOCAL_TO_REMOTE]
            values[0] = integer(row[0].text)
            rows.append(truck(values))
        days.append(DayBlock(day, tuple(rows), first + i))
        i += h
    return tuple(days)


def _period_shape(rows):
    if len(rows) != 9 or tuple(r[4].text.strip() for r in rows) != LABELS:
        return False
    if rows[0][1].text.strip() != "赛迪" or rows[8][1].text.strip() != "用友":
        return False
    for i, row in enumerate(rows):
        for j, cell in enumerate(row):
            height = 9 if j in (0, 2, 3) else 8 if j == 1 and i < 8 else 1
            if cell.height != height or cell.width != 1:
                return False
    return True


def read_periods(cells, first=2):
    """用 C/D 锚点为旧版周期建索引。仅允许完整新版末期作为追加基准。"""
    periods = []
    for i, row in enumerate(cells):
        if i and row[2] is cells[i-1][2]:
            continue
        if row[2].empty and row[3].empty:
            continue
        try:
            start, end = as_day(row[2].value), as_day(row[3].value)
        except ValueError:
            # 早期旧表汇总行在 C/D 列写有「统计时间周期」等说明文字，跳过非日期锚点。
            continue
        rows = cells[i:i+9]
        complete = _period_shape(rows)
        seq = integer(row[0].text) if complete else 0
        values = tuple(metrics([c.value for c in r[4:]]) for r in rows) if complete else ()
        periods.append(Period(start, end, values, seq, first+i, complete))
    if (not periods or not periods[-1].complete
            or periods[-1].first_row + 9 != first + len(cells)):
        raise ValueError("outlet 末期结构不完整")
    return tuple(periods)


def _last(page, col, lower, maximum):
    """从底部按 100 行块倒序复制未合并列定位末行，并主动探测跨分片边界（如 4096→4097）防懒加载截断。"""
    if maximum < lower:
        raise ValueError("未定位到历史数据")
    for end in range(maximum, lower - 1, -100):
        start = max(lower, end - 99)
        last = None
        for attempt in range(4):
            raw = copy_html(page, f"{col}{start}:{col}{end}")
            column = parse_copy_html(raw, end - start + 1, inlet=False, column_only=True,
                                     allow_trailing_trim=True)
            last = next((start + i for i in reversed(range(len(column.cells)))
                         if not column.cells[i][0].empty), None)
            if last == end:
                break
            # 若整块为空，或 last 之后仍有物理行（尤其是刚落在 4096/8192 等分片末尾时后半片尚未水合），
            # 主动定位到下一行等待公式栏水合；若发现非空则重读该块，消除分片竞态。
            probe_row = start if last is None else last + 1
            wait_s = 6.0 if probe_row % 512 == 1 else 2.0
            if attempt < 3 and grid.formula_bar(page, f"{col}{probe_row}", wait=wait_s):
                continue
            break
        if last is not None:
            grid.formula_bar(page, f"{col}{last}", required=True)
            return last
    raise ValueError("未定位到历史数据")


def _inlet(page, start):
    maximum = detect_max_physical_row(page, INLET_SHEET, 4102, probe_col="C", grid=grid)
    last = _last(page, "C", 3, maximum)
    # C 无合并，B 跳转到当日合并锚点。对不回显锚点的版本扩窗重读。
    first = last
    while True:
        guess = max(3, first - 64)
        address = grid.submit_address(page, f"B{guess}")
        if not re.fullmatch(r"B[1-9]\d*", address) or not 3 <= int(address[1:]) <= guess:
            raise ValueError("无法定位日块起点")
        first = int(address[1:])
        grid.formula_bar(page, f"C{first}", required=True)
        block = read_range(page, INLET_SHEET, first, last)
        top = block.cells[0][1]
        if first == 3 or (top.value and as_day(top.value) < start and top.height < len(block.cells)):
            break
    # 窗口首日可能被截断；仅当它严格早于请求且后面仍有完整日时才丢弃。
    if first > 3:
        offset = block.cells[0][1].height
        days = read_days(block.cells[offset:], first + offset)
    else:
        days = read_days(block.cells, first)
    require_blank(page, INLET_SHEET, last+1, maximum)
    return days, maximum


def _outlet(page):
    maximum = detect_max_physical_row(page, OUTLET_SHEET, 662, probe_col="E", grid=grid)
    # 旧版周期和空行会破坏二分的单调性。从底部回扫未合并的 E 列；
    # 腾讯文档复制含尾部全空行的混合区间时会自动裁掉末尾空行，因此放行尾部裁剪并在下方用 require_blank 严查；
    # 冷切到 Tab 2 时数据与合并元数据可能尚未水合，若块全空先用块顶公式栏唤醒后再重读。
    last = None
    for end in range(maximum, 1, -100):
        start = max(2, end - 99)
        for attempt in range(3):
            raw = copy_html(page, f"E{start}:E{end}")
            column = parse_copy_html(raw, end - start + 1, inlet=False, column_only=True,
                                     allow_trailing_trim=True)
            last = next((start + i for i in reversed(range(len(column.cells)))
                         if not column.cells[i][0].empty), None)
            if last is not None:
                break
            if attempt < 2 and grid.formula_bar(page, f"E{start}", wait=4.0):
                continue
            break
        if last is not None:
            break
    if last is None:
        raise ValueError("outlet 未找到历史周期")
    grid.formula_bar(page, f"E{last}", required=True)
    if last < maximum:
        require_blank(page, OUTLET_SHEET, last + 1, maximum)
    cells = read_range(page, OUTLET_SHEET, 2, last).cells
    periods = read_periods(cells)
    if periods[-1].first_row + 8 != last:
        raise ValueError("outlet 末行两次探测不一致")
    return periods, maximum


def read_history(page, start):
    check_document(page)
    days, inlet_max = _inlet(page, start)
    periods, outlet_max = _outlet(page)
    return History(days, periods, inlet_max, outlet_max)
