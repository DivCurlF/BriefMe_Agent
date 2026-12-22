"""用实际变更批次估计用时。样本不足时只给出宽范围的初估。"""
from __future__ import annotations

from math import ceil
from statistics import median

from .records import history, seconds


def workload(report):
    size = max(1, seconds(report.get("batch_size")) or 50)
    master = period = 0
    for s in report.get("sheets", []):
        count = seconds(s.get("new"))
        if count:
            # 2-export 极速模式：批量粘贴 + 样式设置，无首行拆分与中间导出。
            master += 2 + ceil(count / size)
    for s in report.get("period_sheets", []):
        if s.get("action") in ("replace", "style"):
            count = seconds(s.get("changed_rows", s.get("count"))) if s["action"] == "replace" else 0
            period += 2 + (seconds(s.get("change_batches")) or ceil(count / size))
    if report.get("action") in ("resume", "restore"):
        from .config import PERIOD_SHEETS
        for name, count in report.get("changed_rows", {}).items():
            if count:
                if name in PERIOD_SHEETS.values():
                    period += 2 + ceil(seconds(count) / size)
                else:
                    master += 2 + ceil(seconds(count) / size)
    return {"主表": master, "副表": period, "验收": int(bool(master or period))}


def samples(records, *, use_export=None):
    # 排除预检、暂停、逐格回退、旧版整表覆盖以及中断记录。
    # 传入 use_export 时按同模式隔离，避免旧版导出验收样本污染免导出验收预估。
    return [r.report for r in records if r.report.get("apply") is True
            and r.report.get("four_sheets") is True and r.report.get("status") == "verified"
            and r.report.get("method") == "turbo" and not r.report.get("decisions") and not r.report.get("review")
            and r.report.get("stage_seconds") and r.report.get("finished_at")
            and (use_export is None or bool(r.report.get("use_export", True)) == bool(use_export))][:20]


def budget(report, records):
    units = workload(report)
    times = {}
    learned = True
    post_export = bool(report.get("use_export", True))
    past = samples(records, use_export=post_export)
    export = seconds(report.get("timings", {}).get("export"))
    copies = seconds(report.get("operation_counts", {}).get("export"))
    export_cost = export / copies if copies else 0
    exports = {"主表": 0, "副表": 0, "验收": 1 if post_export else 0}
    for phase, weight in units.items():
        if not weight:
            continue
        rates = []
        for r in past:
            previous = workload(r)[phase]
            duration = seconds(r["stage_seconds"].get(phase))
            if previous and duration:
                rates.append(duration / previous)
        # 启动阶段的经验权重仅用于初估，至少有两次完整实测后使用中位数。
        if len(rates) < 2:
            learned = False
        rate = median(rates) if len(rates) >= 2 else ((12 if exports["验收"] else 2) if phase == "验收" else 4)
        duration = rate * weight
        if len(rates) < 2 and export_cost and exports[phase]:
            # 慢网络下用本次实测的导出时间替换初估中每次导出的 12 秒预算。
            duration += exports[phase] * max(0, export_cost - 12)
        times[phase] = max(1, duration)
    return times, learned


def _range(minutes, learned):
    low = max(1, int(minutes * (.75 if learned else .6)))
    high = max(low + 1, ceil(minutes * (1.35 if learned else 1.7)))
    return f"{low}～{high} 分钟"


def preview_text(plan):
    times, learned = budget(plan, history())
    if not times:
        return ""
    return "确认后写入和验收" + ("预计" if learned else "初估") + _range(sum(times.values()) / 60, learned) + "，另需重新检查。"


def notice(source, digest):
    from .prepare import load_checked_source

    records = history()
    plan = next((r.report for r in records if r.report.get("source_sha256") == digest
                 and r.report.get("four_sheets") and r.report.get("status") in ("preview", "unchanged")
                 and r.report.get("method") == "turbo"), None)
    if plan is None:
        try:
            groups = load_checked_source(source)
        except Exception:
            return "检查结束后，我会根据实际变更量估算还需几分钟。"
        counts = [len(rows) for rows in groups.values()]
        plan = {"use_export": False, "backup_before": True,
                "sheets": [{"new": n} for n in counts],
                "period_sheets": [{"action": "replace", "count": n + 1} for n in counts]}
        basis = f"按报表的 {sum(counts)} 条明细初估"
    else:
        basis = "按这份报表上次的检查结果初估"
    # 耗时基准优先采纳同模式（含/不含导出）且完整走完四表检查的记录。
    all_checks = [i.report for i in records if i.report.get("status") in ("preview", "unchanged", "blocked", "verified")
                  and i.report.get("method") == "turbo" and i.report.get("browser_reused") is False
                  and len(i.report.get("period_sheets", [])) == 2
                  and seconds(i.report.get("stage_seconds", {}).get("检查"))]
    target_pre_export = bool(plan.get("backup_before", plan.get("use_export", True)))
    same_mode_checks = [r for r in all_checks
                        if bool(r.get("backup_before", r.get("use_export", True))) == target_pre_export][:8]
    checks = same_mode_checks or all_checks[:8]
    initial = median(seconds(r["stage_seconds"]["检查"]) + seconds(r.get("browser_seconds"))
                     for r in checks) if checks else (30 if target_pre_export else 18)
    if checks and plan.get("use_export", True):
        export = median(seconds(r.get("timings", {}).get("export")) for r in checks)
        if export > 0:
            plan = dict(plan, timings={"export": export}, operation_counts={"export": 1})
    times, learned = budget(plan, records)
    estimate = _range((sum(times.values()) + initial) / 60, learned)
    return f"{basis}，约需 **{estimate}**。检查后会按实际变更量更新，登录等待另计。"


def remaining_text(remaining, learned):
    if remaining <= 0:
        return "超出预估，仍在处理"
    prefix = "预计还需" if learned else "初估还需"
    if remaining < 60:
        return f"{prefix}约 {max(10, ceil(remaining / 10) * 10)} 秒"
    return f"{prefix}约 {ceil(remaining / 60)} 分钟"
