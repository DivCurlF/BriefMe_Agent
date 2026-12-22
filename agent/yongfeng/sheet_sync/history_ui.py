"""同步记录中心与耗时分析。查看历史和筛选均只读取本地记录。"""
from __future__ import annotations

from datetime import datetime
from html import escape
from statistics import median

from .records import OK, STATUS, elapsed, history, seconds
from .messages import human_error

LABELS = {
    "browser": "打开浏览器和加载文档", "export": "下载和解析表格", "export_dialog": "等待导出确认",
    "capacity": "检查容量", "copy": "复制回读", "locate_tail": "定位末行", "plan": "比对主表",
    "period_plan": "比对副表", "backup": "保存备份", "paste": "批量粘贴", "save_wait": "等待保存",
    "style": "设置格式", "delta": "按差异更新", "clear": "清理旧行", "pause": "等待用户选择",
    "other": "其他操作", "switch_sheet": "切换工作表",
    "read_tail": "读取主表末尾", "read_period": "读取当期副表", "capture_screenshot": "截取副表图片",
}


def _safe(value):
    return escape(str(value))


def _bars(entries, maximum):
    lines = []
    for name, value in entries:
        ratio = min(100, value * 100 / maximum) if maximum else 0
        lines.append(f'<div class="sync-stat"><span>{_safe(name)}</span><b>{value:.1f} 秒</b>'
                     f'<div><i style="width:{ratio:.2f}%"></i></div></div>')
    return "".join(lines)


def performance(report):
    total = elapsed(report)
    if not total:
        return '<div class="sync-note">这条记录没有完整计时。</div>'
    exclusive = report.get("exclusive_seconds")
    values = dict(exclusive or report.get("timings", {}))
    values.pop("total", None)
    if report.get("browser_seconds"):
        values["browser"] = report["browser_seconds"]
    parts = sorted(((k, seconds(v)) for k, v in values.items() if seconds(v)), key=lambda x: -x[1])
    if report.get("browser_reused"):
        browser = "复用浏览器和检查页面"
    else:
        browser = LABELS["browser"]
    labels = {**LABELS, "browser": browser}
    items = [(labels.get(k, k), v) for k, v in parts]
    rows = [f'<header><strong>耗时分析</strong><b>{total:.1f} 秒</b></header>']
    if exclusive and items:
        label, duration = items[0]
        rows.append(f'<div class="sync-note">最耗时的是{_safe(label)}，占 {duration/total:.0%}。</div>')
    elif not exclusive:
        rows.append('<div class="sync-note">旧版各项用时有重叠，合计以总用时为准。</div>')
    rows.append(_bars(items[:4], total))
    if len(items) > 4:
        rows.append(f'<details><summary>其余 {len(items)-4} 项</summary>{_bars(items[4:], total)}</details>')
    counts = report.get("operation_counts", {})
    rows.append('<div class="sync-counts">' + "".join(
        f'<span class="sync-count-chip">{label} <b>{int(seconds(counts.get(k)))}</b> 次</span>' for k, label in
        [("export", "导出"), ("copy", "回读"), ("paste", "粘贴")]) + '</div>')
    stages = report.get("stage_seconds", {})
    if len(stages) > 1:
        bars = _bars([(k, seconds(v)) for k, v in stages.items()], total)
        rows.append(f'<details><summary>按阶段查看</summary>{bars}</details>')
    return '<section class="sync-analysis">' + "".join(rows) + '</section>'


def _details(item, register_file=None):
    r = item.report
    ok = r["status"] in OK
    stamp = datetime.fromtimestamp(item.modified).strftime("%Y-%m-%d %H:%M:%S")
    text = [f'<header><strong>{item.kind}</strong><b class="{"ok" if ok else "attention"}">'
            f'{STATUS.get(r["status"], "未完成")}</b></header>',
            f'<div class="sync-note">{stamp} · 记录 {_safe(item.key.split("/")[-1][:8])}</div>']
    if r.get("source_name"):
        text.append(f'<div>{_safe(r["source_name"])}</div>')
    if r.get("parent_run"):
        text.append(f'<div>原同步记录 · {_safe(str(r["parent_run"])[:8])}</div>')
    if item.backup:
        text.append('<div>已保存备份 · 可在「续传与恢复」中检查</div>' if item.latest
                    else '<div>历史备份 · 仅供核对</div>')
    elif r.get("backup_sha256"):
        text.append('<div class="attention">本地备份缺失</div>')
    if "restored_cells" in r:
        text.append(f'<div>已恢复 {_safe(r["restored_cells"])} 个单元格</div>')
    if r.get("action") in ("resume", "restore") and "verified_rows" in r:
        text.append(f'<div>已核对 {_safe(r["verified_rows"])} 行变更</div>')
    if r.get("sheets"):
        added = "已核对新增" if r.get("apply") else "计划新增"
        count = r.get("verified_rows" if r.get("apply") else "total_new", 0)
        text.append(f'<div>主表{added} {_safe(count)} 行 · 跳过 {_safe(r.get("total_duplicates", 0))} 行</div>')
        for n, sheet in enumerate(r["sheets"], 1):
            if sheet.get("backfills") or sheet.get("conflicts"):
                text.append(f'<div class="attention">{n}# 主表 · 历史补录 {_safe(sheet.get("backfills", 0))} 行'
                            f' · 冲突 {_safe(sheet.get("conflicts", 0))} 行</div>')
    for n, sheet in enumerate(r.get("period_sheets", []), 1):
        action = {"unchanged": "已一致", "style": "修复框线", "replace": "更新本期", "blocked": "已拦截"}
        detail = action.get(sheet.get("action"), "待核查")
        if "changed_rows" in sheet:
            verb = "已变更" if sheet.get("status") == "verified" else "计划变更"
            detail = f'{verb} {_safe(sheet["changed_rows"])} 行（含清理）'
        if sheet.get("status") == "verified":
            detail += " · 已验收"
        text.append(f'<div>{n}# 副表 · {detail}</div>')
    if not ok:
        error = str(r.get("error") or r.get("message") or "本次操作没有完成验收，请先检查线上状态。")
        text.append(f'<div class="sync-error">{_safe(human_error(error))}</div>')
    if register_file and item.audit_path:
        files = [(item.audit_path, "定位记录")]
        if item.backup:
            files.append((item.audit_path.with_name("backup.json.gz"), "定位备份"))
        actions = "".join(f'<button type="button" data-briefme-file-token="{_safe(register_file(str(path)))}">'
                          f'{title}</button>' for path, title in files)
        text.append(f'<div class="sync-files">{actions}</div>')
    return '<section class="sinter-card sync-history">' + "".join(text) + '</section>'


def overview(records):
    completed = [elapsed(i.report) for i in records if i.kind == "同步"
                 and i.report["status"] == "verified" and i.report.get("four_sheets")
                 and "browser_seconds" in i.report and elapsed(i.report)]
    review = sum(i.matches("需关注") for i in records)
    note = f"最近 {min(10, len(completed))} 次四表同步中位用时 {median(completed[:10]):.1f} 秒" if completed else (
        "四表同步完成后会显示近期用时中位数。")
    return (f'<section class="sync-overview"><strong>{len(records)} 条记录</strong>'
            f'<span>{review} 条需关注</span><div>{note}</div></section>')


def build_history(gr, register_file=None):
    with gr.Accordion("同步记录中心", open=False) as panel:
        stats = gr.HTML()
        group = gr.Dropdown(["全部", "同步", "预检", "需关注", "带备份", "续传与恢复"],
                            value="全部", label="筛选", interactive=True)
        pick = gr.Dropdown([], label="本地记录", interactive=True)
        refresh = gr.Button("刷新记录", size="sm")
        detail = gr.HTML()

    def refresh_history(category):
        records = history()
        filtered = [i for i in records if i.matches(category)]
        choices = [(i.label, i.key) for i in filtered]
        newest = filtered[0] if filtered else None
        return (overview(records), gr.update(choices=choices, value=newest.key if newest else None),
                _details(newest, register_file) if newest else "暂无符合条件的记录。")

    def inspect_record(key):
        item = next((i for i in history() if i.key == key), None)
        return _details(item, register_file) if item else "记录已变更，请刷新。"

    private = dict(api_visibility="private", queue=False, show_progress="hidden")
    for trigger in (panel.expand, group.input, refresh.click):
        trigger(refresh_history, group, [stats, pick, detail], **private)
    pick.input(inspect_record, pick, detail, **private)
