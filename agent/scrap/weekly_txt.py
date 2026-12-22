"""按历史 0_周报.txt 口径生成周报文本。

与 outlet 不是同一套公式：
  - 主料型准确率：该供应商有数据的车里，判对辆数 / 车数。目标 ≥95%
  - 料型占比误差率：只对判对的车平均判级差异率；没有判对车时写 100%。目标 <10%
  - 扣重重量差值：全部有扣重差的车取平均 |误差|。目标 ≤100kg
  - 扣重占比值：全部有占比的车取平均。目标 0.5～1.5

总览含赛迪/用友（不计入中废）；分料型块只写赛迪、只写本周有车的
精炉料一 / 精炉料二 / 精炉料三级 / 重废（不写中废）。
日期标题用指令起止，不用实际有车的最早最晚一天。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Optional, Sequence

from agent.scrap.inlet_outlet import (
    CLASS_HEAVY,
    CLASS_I,
    CLASS_II,
    CLASS_III,
    CLASS_MEDIUM,
    SourceTruck,
    _diff_ratio,
    _parse_day,
    _vendor_present,
    _weight_pair,
    classify_type,
)

TYPE_LABELS = (
    (CLASS_I, "精炉料一"),
    (CLASS_II, "精炉料二"),
    (CLASS_III, "精炉料三级"),
    (CLASS_HEAVY, "重废"),
)


def _round_half_up(value: Any, places: int = 2) -> Decimal:
    quant = Decimal("1").scaleb(-places)
    return Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP)


def _pct_text(value: Optional[float]) -> str:
    if value is None:
        return "N/A"
    return f"{_round_half_up(Decimal(str(value)) * 100)}%"


def _num_text(value: Optional[float]) -> str:
    if value is None:
        return "N/A"
    return f"{_round_half_up(value)}"


def _as_day(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return _parse_day(value)


def _sys_fields(row: SourceTruck, vendor: str) -> tuple[str, Optional[float], Optional[float]]:
    if vendor == "sd":
        return row.sd_type, row.sd_pct, row.sd_kg
    return row.yy_type, row.yy_pct, row.yy_kg


def _pack(rows: Sequence[SourceTruck], vendor: str) -> dict[str, Any]:
    trucks: list[SourceTruck] = []
    correct: list[SourceTruck] = []
    for row in rows:
        sys_type, sys_pct, sys_kg = _sys_fields(row, vendor)
        if not _vendor_present(sys_type, sys_pct, sys_kg):
            continue
        trucks.append(row)
        man_class = classify_type(row.man_type)
        if man_class and man_class == classify_type(sys_type):
            correct.append(row)

    diffs: list[float] = []
    for row in correct:
        sys_type, sys_pct, _sys_kg = _sys_fields(row, vendor)
        diff = _diff_ratio(row.man_type, sys_type, row.man_pct, sys_pct)
        if isinstance(diff, (int, float)) and not isinstance(diff, bool):
            diffs.append(float(diff))

    dkgs: list[float] = []
    ratios: list[float] = []
    for row in trucks:
        _sys_type, _sys_pct, sys_kg = _sys_fields(row, vendor)
        dkg, ratio = _weight_pair(row.man_kg, sys_kg)
        if dkg is not None:
            dkgs.append(dkg)
        if ratio is not None:
            ratios.append(ratio)

    count = len(trucks)
    return {
        "n": count,
        "g": len(correct),
        "acc": (len(correct) / count) if count else 0.0,
        "err": (sum(diffs) / len(diffs)) if diffs else 1.0,
        "dkg": (sum(dkgs) / len(dkgs)) if dkgs else None,
        "ratio": (sum(ratios) / len(ratios)) if ratios else None,
    }


def _both_verdict(left_ok: bool, right_ok: bool) -> str:
    if left_ok and right_ok:
        return "均达标"
    if not left_ok and not right_ok:
        return "均未达标"
    if left_ok:
        return "赛迪达标，用友未达标"
    return "赛迪未达标，用友达标"


def _one_verdict(ok: bool) -> str:
    return "达标" if ok else "未达标"


def _ok_acc(value: Optional[float]) -> bool:
    return value is not None and value >= 0.95


def _ok_err(value: Optional[float]) -> bool:
    return value is not None and value < 0.10


def _ok_dkg(value: Optional[float]) -> bool:
    return value is not None and value <= 100


def _ok_ratio(value: Optional[float]) -> bool:
    return value is not None and 0.5 <= value <= 1.5


def build_weekly_txt(
    rows: Sequence[SourceTruck],
    start: str | date,
    end: str | date,
) -> str:
    start_day = _as_day(start)
    end_day = _as_day(end)
    if start_day is None or end_day is None:
        raise ValueError(f"周报日期无效：{start!r} ~ {end!r}")

    window: list[SourceTruck] = []
    for row in rows:
        day = _as_day(row.date)
        if day is None or day < start_day or day > end_day:
            continue
        if classify_type(row.man_type) == CLASS_MEDIUM:
            continue
        window.append(row)

    sd = _pack(window, "sd")
    yy = _pack(window, "yy")
    lines = [
        (
            f"{start_day.month}.{start_day.day}-{end_day.month}.{end_day.day}"
            f"赛迪共检判{sd['n']}车；用友{yy['n']}车"
        ),
        (
            f"1，主料型准确率：赛迪{_pct_text(sd['acc'])}（正确{sd['g']}辆）；"
            f"用友{_pct_text(yy['acc'])}（正确{yy['g']}辆）；（目标值95%）- "
            f"{_both_verdict(_ok_acc(sd['acc']), _ok_acc(yy['acc']))}；"
        ),
        (
            f"2，料型占比误差率：赛迪平均误差率{_pct_text(sd['err'])}；"
            f"用友平均误差率{_pct_text(yy['err'])}（目标值小于10%）- "
            f"{_both_verdict(_ok_err(sd['err']), _ok_err(yy['err']))}；"
        ),
        (
            f"3，扣重重量差值：赛迪{_num_text(sd['dkg'])}Kg；"
            f"用友{_num_text(yy['dkg'])}kg（目标值±100Kg）- "
            f"{_both_verdict(_ok_dkg(sd['dkg']), _ok_dkg(yy['dkg']))}；"
        ),
        (
            f"4，扣重占比值：赛迪{_num_text(sd['ratio'])}；"
            f"用友{_num_text(yy['ratio'])}（目标值0.5~1.5）- "
            f"{_both_verdict(_ok_ratio(sd['ratio']), _ok_ratio(yy['ratio']))}；"
        ),
    ]

    for class_key, label in TYPE_LABELS:
        subset = [row for row in window if classify_type(row.man_type) == class_key]
        stats = _pack(subset, "sd")
        if stats["n"] == 0:
            continue
        err_text = "100%" if stats["g"] == 0 else _pct_text(stats["err"])
        lines.extend(
            [
                "",
                f"{label}赛迪检判{stats['n']}车",
                (
                    f"主料型准确率：{_pct_text(stats['acc'])}，（目标值95%）- "
                    f"{_one_verdict(_ok_acc(stats['acc']))}"
                ),
                (
                    f"料型占比误差率：{err_text}，（目标值小于10%）- "
                    f"{_one_verdict(_ok_err(stats['err']))}"
                ),
                (
                    f"扣重重量差值：{_num_text(stats['dkg'])}kg，（目标值±100Kg）- "
                    f"{_one_verdict(_ok_dkg(stats['dkg']))}"
                ),
                (
                    f"扣重占比值：{_num_text(stats['ratio'])}，（目标值0.5~1.5）- "
                    f"{_one_verdict(_ok_ratio(stats['ratio']))}"
                ),
            ]
        )
    return "\n".join(lines) + "\n"


def write_weekly_txt(
    rows: Sequence[SourceTruck],
    start: str | date,
    end: str | date,
    path: str | Path,
) -> Path:
    text = build_weekly_txt(rows, start, end)
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8-sig", newline="\n")
    return out
