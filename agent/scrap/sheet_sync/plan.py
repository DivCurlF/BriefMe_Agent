"""纯函数。任一侧有冲突时计划中不保留任何写操作。"""
from collections import Counter
from dataclasses import replace
from decimal import Decimal
import re
import unicodedata

from .config import LOCAL_TO_REMOTE
from .models import History, Source, SyncPlan
from .source import DAILY

_FIELDS = ("序号", "日期", "车牌", "工位", "人工料型", "人工占比", "赛迪料型", "赛迪占比",
           "赛迪准确率", "用友料型", "用友占比", "用友准确率", "赛迪判级差异率", "用友判级差异率",
           "人工扣杂", "赛迪扣杂", "用友扣杂", "赛迪扣重差异", "用友扣重差异", "赛迪扣重占比", "用友扣重占比")
_METRICS = ("主料型", "车数", "主料型准确数量", "主料型占比差异小于10%数量", "扣重误差±100KG数量",
            "主料型准确率", "主料型占比准确率", "平均扣重误差KG", "扣杂误差±100KG准确率", "扣杂误差占比")


def _key(day, row):
    v = row.values
    plate = re.sub(r"[\s·•.-]", "", unicodedata.normalize("NFKC", v[2]).upper())
    return day.day, plate, v[3], v[4:]


def fingerprint(day):
    return Counter(_key(day, row) for row in day.rows)


def _display(value):
    if value in (None, ""):
        return "空"
    return format(value, "f") if isinstance(value, Decimal) else str(value)


def _difference(name, col, row, remote, local):
    return (f"{name}不一致（腾讯文档 {chr(65 + col)}{row} 为 {_display(remote)}，"
            f"本地 {_display(local)}）")


def _inlet_conflict(remote, local):
    # 先抵消完全相同的车次，避免重排或同牌多车造成错配。
    remaining = list(fingerprint(local).elements())
    unmatched = []
    for index, row in enumerate(remote.rows, remote.first_row):
        key = _key(remote, row)
        if key in remaining:
            remaining.remove(key)
        else:
            unmatched.append((index, key))
    diffs = []
    daily = set()
    for index, (_, plate, station, fields) in unmatched:
        candidates = [k for k in remaining if k[1] == plate]
        if not candidates:
            diffs.append(_difference(f"{plate} 车次", 2, index, plate, None))
            continue
        match = min(candidates, key=lambda k: (k[2] != station, sum(a != b for a, b in zip(fields, k[3]))))
        remaining.remove(match)
        for col, (a, b) in enumerate(zip((station, *fields), (match[2], *match[3])), 3):
            if a == b or col in daily:
                continue
            if col in DAILY:
                daily.add(col)
            anchor = remote.first_row if col in DAILY else index
            diffs.append(_difference(f"{plate} {_FIELDS[col]}", LOCAL_TO_REMOTE[col], anchor, a, b))
    for _, plate, station, _ in remaining:
        diffs.append(f"{plate} 工位 {station} 车次不一致（腾讯文档缺失，本地有车）")
    return f"{local.day} 存在 {len(diffs)} 处冲突：" + "；".join(diffs[:3])


def plan_inlet(source, days):
    if not days or any(a.day >= b.day or a.last_row + 1 != b.first_row for a, b in zip(days, days[1:])):
        raise ValueError("明细表末日缺失或历史不连续")
    remote = {x.day: x for x in days if source.period.start <= x.day <= source.period.end}
    result = []
    first = days[-1].last_row + 1
    for day in source.days:
        existing = remote.pop(day.day, None)
        if existing:
            if fingerprint(existing) != fingerprint(day):
                raise ValueError(_inlet_conflict(existing, day))
        elif day.day <= days[-1].day:
            raise ValueError(f"{day.day} 早于或等于云端末日 {days[-1].day}，禁止补插历史空缺")
        else:
            result.append(replace(day, first_row=first))
            first += len(day.rows)
    if remote:
        raise ValueError(f"{min(remote)} 线上有车、本地缺失")
    return tuple(result)


def plan_outlet(period, history):
    if not history or not history[-1].complete or len(history[-1].rows) != 9:
        raise ValueError("周期表末期不完整")
    seen = set()
    prev_complete = None
    same = None
    for entry in history:
        if entry.key in seen:
            raise ValueError(f"周期表存在重复周期（{entry.start} 至 {entry.end}）")
        if entry.start > entry.end:
            raise ValueError(f"历史周期起止日期倒序（{entry.start} 至 {entry.end}）")
        # 仅对新版完整 9 行周期强约束递增顺序（历史旧表夹有月度汇总块，complete=False）。
        if entry.complete:
            if prev_complete and (
                entry.start <= prev_complete.start or entry.end <= prev_complete.end
                or (entry.seq and prev_complete.seq and entry.seq <= prev_complete.seq)
            ):
                raise ValueError(
                    f"历史周期顺序异常（第 {prev_complete.seq} 期 {prev_complete.start} 至 {prev_complete.end} "
                    f"后出现 {entry.start} 至 {entry.end}）"
                )
            prev_complete = entry
        seen.add(entry.key)
        if entry.key == period.key:
            same = entry
    previous = history[-1]
    if same:
        if not same.complete or len(same.rows) != len(period.rows):
            raise ValueError("同周期旧格式无法核实")
        for index, (remote, local) in enumerate(zip(same.rows, period.rows), same.first_row):
            if len(remote) != len(local):
                raise ValueError("同周期指标列数不一致")
            for col, (a, b) in enumerate(zip(remote, local)):
                if a != b:
                    diff = _difference(f"{local[0]} {_METRICS[col]}", col + 4, index, a, b)
                    raise ValueError(f"{period.start} 至 {period.end} 周期内容冲突：{diff}")
        return None
    if period.start > period.end:
        raise ValueError(f"本次周期起止日期倒序（{period.start} 至 {period.end}）")
    if period.start == previous.start:
        raise ValueError(
            f"周期表同起点（云端末期第 {previous.seq} 期为 {previous.start} 至 {previous.end}，"
            f"本次为 {period.start} 至 {period.end}）"
        )
    if period.start < previous.start:
        raise ValueError(
            f"周期表开始日期早于云端末期（云端末期第 {previous.seq} 期为 {previous.start} 至 {previous.end}，"
            f"本次为 {period.start} 至 {period.end}）"
        )
    if period.end <= previous.end:
        raise ValueError(
            f"周期表截止日期未推进（云端末期第 {previous.seq} 期为 {previous.start} 至 {previous.end}，"
            f"本次为 {period.start} 至 {period.end}）"
        )
    return replace(period, first_row=previous.first_row + 9, seq=previous.seq + 1)


def build_plan(source: Source, history: History) -> SyncPlan:
    errors = []
    try:
        days = plan_inlet(source, history.days)
    except ValueError as exc:
        errors.append(str(exc))
    try:
        period = plan_outlet(source.period, history.periods)
    except ValueError as exc:
        errors.append(str(exc))
    return SyncPlan(errors=tuple(errors)) if errors else SyncPlan(days, period)
