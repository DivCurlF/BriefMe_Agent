"""在线预演与受控追加。审计记录不替代下一次运行的实时比对。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from . import speed, capacity, formatting, live_read, period, period_capture, period_writer, reader, verify, writer

logger = logging.getLogger(__name__)
from .compare import compare_live_rows
from .config import PERIOD_SHEETS, SHEET_MAPPINGS, DOC_ID, get_profile_dir, sync_root
from .models import SyncPlan
from .prepare import (build_tsv_block, extract_sinter_rows, load_checked_source,
                      load_remote_baseline_workbook, matches_expected_row)
from .xlsx_reader import read_xlsx_sheets


def _live_history(page, number, last, source):
    """预演不要求导出。仅在时间重叠时向前查到最早来源键。"""
    earliest = min(row.key for row in source)
    reverse = [last]
    while number > 3 and reverse[-1].key >= earliest:
        number -= 1
        reverse.append(reader.live_row(page, number))
    return reverse[::-1]


@speed.timed("plan")
def _plan(page, sources, baseline, before, skip_existing):
    hints = load_remote_baseline_workbook(baseline) if baseline else {}
    plan = SyncPlan(DOC_ID)
    tails, limits = {}, {}
    for m in SHEET_MAPPINGS:
        source = sources[m.key]
        if before is not None:
            raw = before[m.target_sheet]
            extracted, number = extract_sinter_rows(raw)
            if not extracted:
                raise ValueError(f"{m.target_sheet} 导出中缺少有效明细")
            last = extracted[-1]
            tails[m.key] = last
            history = verify.checked_history(raw, number, last, len(source))
            edge = raw.physical_hint
            limit = edge if edge is not None else capacity.detect_max_physical_row(
                page, m.target_sheet, number or 100)
            limits[m.key] = limit
            diff = compare_live_rows(
                m, source, number, last, history=history, skip_existing=skip_existing,
            )
            plan.sheets.append(diff)
            continue
        hint = hints[m.key][1] if hints else None
        limit = capacity.detect_max_physical_row(page, m.target_sheet, hint or 100)
        limits[m.key] = limit
        number, last = reader.find_live_last_row(
            page, m.target_sheet, hint, physical_max=limit, require_hint=False)
        tails[m.key] = last
        history = _live_history(page, number, last, source)
        diff = compare_live_rows(
            m, source, number, last, history=history, skip_existing=skip_existing,
        )
        if diff.new_rows and not diff.has_blocking_issues:
            count = min(len(diff.new_rows), 3, limit - number)
            if count:
                verify.require_empty(page, m.target_sheet, number + 1, count)
        plan.sheets.append(diff)
    return plan, tails, limits


def _summary(diff, limit, *, pilot):
    count = min(1, len(diff.new_rows)) if pilot else len(diff.new_rows)
    if pilot and (diff.key != SHEET_MAPPINGS[0].key or diff.duplicate_rows):
        count = 0
    required = diff.remote_last_row + count + 1 if count else None
    return {
        "sheet": diff.target_sheet,
        "physical_max": limit, "required_with_check_row": required,
        "needs_expansion": required is not None and required > limit,
        "last_row": diff.remote_last_row, "last_key": diff.remote_last_key,
        "target_range": diff.target_range, "new": len(diff.new_rows),
        "duplicates": len(diff.duplicate_rows), "conflicts": len(diff.conflicts),
        "backfills": len(diff.backfill_rows), "blockers": diff.blockers,
        "source_duplicates": len(diff.source_duplicates),
        "history_duplicates": len(diff.history_duplicates),
        "conflict_cells": [
            {"source_row": c.source_row_num, "remote_row": c.remote_row_num, "columns": c.diff_columns}
            for c in diff.conflicts
        ],
        "content_hash": diff.content_hash,
    }


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


@speed.timed("style")
def _style(page, ranges, before, run_dir, report, save):
    entries = [
        {"sheet": sheet, "range": f"A{start}:S{start + len(rows) - 1}", "status": "planned"}
        for sheet, start, rows in ranges
    ]
    report.setdefault("styles", []).extend(entries)
    if not report["apply"]:
        report["status"] = "preview"
        return
    report["status"] = "styling"
    report["style_data_unchanged"] = False
    for entry, (sheet, start, rows) in zip(entries, ranges):
        report["pending"] = entry
        save()
        try:
            reader.activate(page, sheet)
            if report["repair_style"] and rows:
                reader.read_cell_via_formula_bar(page, f"A{start}", wait_nonempty_s=10.0)
                anchors = [(start, rows[0])]
                if len(rows) > 1:
                    anchors.append((start + len(rows) - 1, rows[-1]))
                for row_num, expected_row in anchors:
                    block = verify.read_block(page, sheet, row_num, 1)
                    if len(block) != 1 or not matches_expected_row(
                            block[0], expected_row, tolerance=1e-6):
                        raise RuntimeError(f"{sheet} 样式修复前实时数据不符")
            entry["applied"] = formatting.apply_row_style(page, sheet, start, start + len(rows) - 1)
            entry["status"] = "checking"
        except Exception as exc:
            entry.update(status="pending", error=str(exc))
            report["error"] = str(exc)
            save()
            break
    # 即便工具栏中途失败，仍核对全部数据。数据异常优先于样式待处理。
    after = verify.snapshot(page, run_dir / "styled")
    styled = {}
    for entry, (sheet, start, rows) in zip(entries, ranges):
        if entry["status"] != "planned":
            styled.setdefault(sheet, []).append((start, start + len(rows) - 1))
    verify.verify_snapshots(before, after, appended={}, styled=styled)
    for entry, (sheet, start, rows) in zip(entries, ranges):
        if entry["status"] != "checking":
            continue
        if period.detail_grid_matches(after[sheet], start, start + len(rows) - 1):
            entry["status"] = "applied"
        else:
            error = f"{sheet} {entry['range']} 导出未确认完整细灰框线"
            entry.update(status="pending", error=error)
            report["error"] = error
    report.update(style_data_unchanged=True, pending=None)
    report["status"] = "verifying"
    if report["repair_style"]:
        report["status"] = ("style_repaired" if all(item["status"] == "applied" for item in entries)
                            else "data_verified_style_pending")
    save()
    return after


def _ensure_checked(page, sheet, current, required, before, directory, report, save, *,
                    reserve=100, verify_after=False, check_on_error=True):
    """即使只成功插入部分批次，也尝试核对所有工作表，禁止异常后进入追加。"""
    expanding = required > current
    if not expanding:
        return {"expanded": False, "before_max": current, "after_max": current, "added": 0}
    report.update(status="expanding", pending={
        "sheet": sheet, "before_max": current, "required": required, "reserve": reserve})
    save()
    try:
        info = capacity.ensure_row_capacity(
            page, sheet, required, reserve_rows=reserve, expected_max=current)
    except BaseException:
        if check_on_error and before is not None:
            try:
                after = verify.snapshot(page, directory)
                verify.verify_snapshots(before, after, appended={})
                report["expansion_data_unchanged"] = True
            except Exception as check_error:
                report["expansion_check_error"] = str(check_error)
        raise
    if verify_after and before is not None:
        after = verify.snapshot(page, directory)
        verify.verify_snapshots(before, after, appended={})
        report["expansion_data_unchanged"] = True
    report["pending"] = None
    return info


def _test_expand(page, count, run_dir, report, save):
    sheet = SHEET_MAPPINGS[0].target_sheet
    current = capacity.detect_max_physical_row(page, sheet)
    report.update(status="preview", sheet=sheet, before_max=current, requested=count)
    if not report["apply"]:
        return
    before = verify.snapshot(page, run_dir / "before")
    report["capacity"] = _ensure_checked(
        page, sheet, current, current + count, before, run_dir / "expanded", report, save,
        reserve=0, verify_after=True)
    report["status"] = "expanded"


@speed.timed("period_plan")
def _period_plans(page, source, sources, before, report, batch_size=50):
    raw = read_xlsx_sheets(source)
    if hashlib.sha256(source.read_bytes()).hexdigest() != report["source_sha256"]:
        raise ValueError("来源文件已变化")
    plans = []
    report["period_sheets"] = []
    for m in SHEET_MAPPINGS:
        name = PERIOD_SHEETS[m.key]
        rows = sources[m.key]
        try:
            period.check_source_layout(raw[m.source_sheet], rows)
            old = before[name]
            # 空副表的 B2 可能合并至 B1，从明细区开始探测。
            hint = max(3, period.old_summary_row(old))
            if old.physical_hint is not None:
                limit = old.physical_hint
            else:
                with reader.period_scope(page, name):
                    limit = capacity.detect_max_physical_row(page, name, hint)
            plan = period.plan_period(old, rows, limit)
            entry = plan.describe()
            if plan.summary_only(old):
                entry["style_range"] = f"A{plan.end}:L{plan.end}"
            if plan.action == "replace":
                from .delta import batches, period_lines
                work = batches(old, period_lines(plan), batch_size)
                entry["changed_rows"] = sum(len(batch.after) for batch in work)
                entry["change_batches"] = len(work)
            plans.append(plan)
        except (ValueError, ArithmeticError, KeyError) as exc:
            entry = dict(sheet=name, action="blocked", count=len(rows), reason=str(exc))
        report["period_sheets"].append(entry)
    report["period_changes"] = sum(p.action != "unchanged" for p in plans)
    return plans


@speed.timed("plan")
def _plan_live(page, sources, baseline, hints, skip_existing):
    baseline_hints = load_remote_baseline_workbook(baseline) if baseline else {}
    plan = SyncPlan(DOC_ID)
    tails, limits = {}, {}
    for m in SHEET_MAPPINGS:
        source = sources[m.key]
        hint = (baseline_hints[m.key][1] if baseline_hints else None) or live_read.default_main_hint(m.target_sheet, hints)
        cached_max = (hints.get(m.target_sheet) or {}).get("physical_max")
        reader.activate(page, m.target_sheet)
        limit = live_read.check_capacity_fast(page, m.target_sheet, hint, cached_max=cached_max)
        limits[m.key] = limit
        number, last = reader.find_live_last_row(
            page, m.target_sheet, hint, physical_max=limit, require_hint=False)
        tails[m.key] = last
        history = live_read.read_main_tail_history(page, m.target_sheet, number, last, source)
        diff = compare_live_rows(
            m, source, number, last, history=history, skip_existing=skip_existing,
        )
        if diff.new_rows and not diff.has_blocking_issues:
            count = min(len(diff.new_rows), 3, max(0, limit - number))
            if count:
                verify.require_empty(page, m.target_sheet, number + 1, count)
        plan.sheets.append(diff)
    return plan, tails, limits


@speed.timed("period_plan")
def _period_plans_live(page, source, sources, hints, report, batch_size=50):
    raw_src = read_xlsx_sheets(source)
    if hashlib.sha256(source.read_bytes()).hexdigest() != report["source_sha256"]:
        raise ValueError("来源文件已变化")
    plans = []
    live_books = {}
    report["period_sheets"] = []
    for m in SHEET_MAPPINGS:
        name = PERIOD_SHEETS[m.key]
        rows = sources[m.key]
        try:
            period.check_source_layout(raw_src[m.source_sheet], rows)
            cached_max = live_read.default_period_hint(name, hints)
            with reader.period_scope(page, name):
                old, limit = live_read.read_period_live(page, name, cached_max=cached_max)
            live_books[name] = old
            plan = period.plan_period(old, rows, limit)
            if period.data_matches(old, plan):
                plan = replace(plan, action="unchanged")
            entry = plan.describe()
            if plan.action == "replace":
                from .delta import batches, period_lines
                work = batches(old, period_lines(plan), batch_size)
                entry["changed_rows"] = sum(len(batch.after) for batch in work)
                entry["change_batches"] = len(work)
            plans.append(plan)
        except (ValueError, ArithmeticError, KeyError) as exc:
            entry = dict(sheet=name, action="blocked", count=len(rows), reason=str(exc))
        report["period_sheets"].append(entry)
    report["period_changes"] = sum(p.action != "unchanged" for p in plans)
    return plans, live_books


def _replace_periods(page, plans, before, appended, report, run_dir, save, method, batch_size, *,
                     use_export=True, has_backup_snapshot=None, on_done=None):
    replaced = {}
    entries = []
    if has_backup_snapshot is None:
        has_backup_snapshot = use_export
    for i, plan in enumerate(plans):
        if plan.action == "unchanged":
            continue
        name = plan.sheet
        directory = run_dir / f"period_{i+1}"
        entry = report["period_sheets"][i]
        with reader.period_scope(page, name):
            info = _ensure_checked(page, name, plan.limit, plan.end, before,
                                   directory / "expanded", report, save, reserve=0,
                                   verify_after=False, check_on_error=use_export)
            report["capacity"][name] = info
            entry["status"] = "pending"
            report.update(status="replacing", pending={"sheet": name, "range": entry.get("style_range", entry["clear_range"])})
            entry["before_dir"] = str(run_dir / "before") if has_backup_snapshot else ""
            save()

            def checkpoint(stage, **details):
                speed.progress(f"{name} · {speed.stage_label(stage, details)}")
                report["pending"].update(stage=stage, details=details)
                entry.setdefault("steps", []).append({"stage": stage, **details})
                save()

            entry["style"] = period_writer.replace_period(
                page, plan, before, directory, method=method, batch_size=batch_size,
                checkpoint=checkpoint, always_style=not has_backup_snapshot)
        replaced[name] = plan
        entry["status"] = "checking" if use_export else "verified"
        entries.append(entry)
        report.update(pending=None, status="verifying")
        save()
        if on_done is not None:
            on_done(plan, info)
    return replaced, entries


def _attach_weekly_captures(page, source, report, save, *, capture_screenshots=True):
    """仅在上传流程完成后执行：截取两张当期副表高清 PNG 并生成周报准确率文案。"""
    captures = {}
    if capture_screenshots and period_capture.can_capture(page):
        try:
            captures = period_capture.capture_period_screenshots(
                page, source, report.get("period_sheets") or [],
                fit_rows=bool(report.get("apply") and report.get("status") in ("verified", "unchanged")
                              and not report.get("review")),
            )
        except Exception as exc:
            logger.warning("上传后自动截取副表图片失败（不影响已验收的同步结果）: %s", exc)
            report["capture_error"] = str(exc)
    weekly = period_capture.build_weekly_report(report.get("period_sheets"), captures=captures)
    if weekly is not None:
        report["weekly_report"] = weekly
    if captures:
        report["period_captures"] = captures
    save()


def run_sync(page, source=None, *, baseline=None, apply=False, pilot=False,
             skip_existing=False, method="turbo", batch_size=50, out_json=None,
             repair_style=False, test_expand=None, expected_preview=None, expected_source_sha256=None,
             four_sheets=True, use_export=False, backup_before=None, capture_screenshots=True):
    """一份检查点对应一次执行，异常时保留最后验证成功的批次及不确定区域。"""
    writer.check_options(method, batch_size)
    four_sheets = four_sheets and not (pilot or repair_style or test_expand is not None)
    if test_expand is not None and (type(test_expand) is not int or not 1 <= test_expand <= 100):
        raise ValueError("测试扩容只允许 1–100 行")
    if (repair_style and test_expand is not None) or (
            (repair_style or test_expand is not None) and (pilot or skip_existing)):
        raise ValueError("样式修复、测试扩容和追加选项不可混用")
    if test_expand is None and not source:
        raise ValueError("需要来源报表")
    run_dir = sync_root(get_profile_dir()) / uuid4().hex
    checkpoint = run_dir / "audit.json"
    output = Path(out_json) if out_json else checkpoint
    if output.suffix.lower() != ".json":
        raise ValueError("审计报告必须使用 .json 后缀")
    if output.resolve().is_relative_to(get_profile_dir().resolve()):
        raise ValueError("禁止将报告写入浏览器会话目录")
    report = {
        "doc_id": DOC_ID, "apply": apply, "pilot": pilot, "method": method,
        "status": "checking", "checkpoint": str(checkpoint), "batch_size": batch_size,
        "batches": [], "pending": None, "verified_rows": 0,
        "repair_style": repair_style, "test_expand": test_expand, "four_sheets": four_sheets,
    }

    def save():
        _save(checkpoint, report)
        if output != checkpoint:
            _save(output, report)

    run = speed.Run(report, source, save)
    run.start_run()
    try:
        if test_expand is not None:
            verify.check_document(page)
            _test_expand(page, test_expand, run_dir, report, save)
            return report
        source = Path(source)
        report["source_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
        if ((expected_source_sha256 is not None and report["source_sha256"] != expected_source_sha256)
                or (expected_preview is not None and report["source_sha256"] != expected_preview["source_sha256"])):
            report.update(status="blocked", message="来源报表已变化，请重新检查。")
            return report
        sources = load_checked_source(source)
        if hashlib.sha256(source.read_bytes()).hexdigest() != report["source_sha256"]:
            raise RuntimeError("来源报表在读取期间发生变化")
        verify.check_document(page)
        post_export = bool(use_export or repair_style or test_expand is not None)
        pre_backup = bool((apply and four_sheets) if backup_before is None else backup_before)
        pre_export = bool(post_export or (pre_backup and (
            expected_preview is None or expected_preview.get("use_export"))))
        report["use_export"] = post_export
        report["backup_before"] = pre_backup
        hints_file = run_dir.parent / "tail_hints.json"
        hints = live_read.load_tail_hints(hints_file) if not post_export else {}
        if pre_export:
            speed.progress("同步前导出整份表格保存备份，并核对四张工作表"
                           if (apply and four_sheets and not post_export)
                           else "导出当前文档，核对来源报表和四张工作表")
            before = verify.snapshot(page, run_dir / "before") if apply or repair_style or four_sheets else None
        else:
            speed.progress("在线核对主表与副表（免下载整份表格）")
            before = None
        if pre_export and four_sheets:
            # 中断清理可能留下半行或残缺汇总。先从本轮导出识别，不进入页面写入阶段。
            for name in PERIOD_SHEETS.values():
                try:
                    period.old_summary_row(before[name])
                except ValueError as exc:
                    report.update(status="blocked", message=f"{exc}。四表均未写入。请先对照上次清理前的备份核查。")
                    return report
        if repair_style:
            ranges = [(m.target_sheet, start, rows) for m in SHEET_MAPPINGS
                      for start, rows in verify.repair_ranges(before[m.target_sheet], sources[m.key])]
            report.update(total_new=0, matched_rows=sum(len(rows) for _, _, rows in ranges))
            _style(page, ranges, before, run_dir, report, save)
            return report
        try:
            if pre_export:
                plan, tails, limits = _plan(page, sources, baseline, before, skip_existing or four_sheets)
            else:
                plan, tails, limits = _plan_live(page, sources, baseline, hints, skip_existing or four_sheets)
        except ValueError as exc:
            if not four_sheets:
                raise
            report.update(status="blocked", message=f"主表预检未通过，四表均未写入。{exc}")
            return report
        if not post_export:
            for diff in plan.sheets:
                hints[diff.target_sheet] = {
                    "last_row": diff.remote_last_row,
                    "physical_max": limits[diff.key],
                }
            live_read.save_tail_hints(hints, hints_file)
        report.update(summary=plan.summary_text(), total_new=plan.total_new,
                      total_duplicates=plan.total_duplicates,
                      sheets=[_summary(diff, limits[diff.key], pilot=pilot) for diff in plan.sheets])
        if four_sheets:
            if pre_export:
                periods = _period_plans(page, source, sources, before, report, batch_size=batch_size)
                period_before = before
            else:
                periods, period_before = _period_plans_live(page, source, sources, hints, report, batch_size=batch_size)
            if not post_export and periods:
                for p in periods:
                    hints[p.sheet] = {
                        "last_row": max(3, p.old_end),
                        "physical_max": p.limit,
                    }
                live_read.save_tail_hints(hints, hints_file)
        else:
            periods, period_before = [], before
        for entry in report.get("period_sheets", []):
            action = {"replace": "按差异更新", "style": "仅修复框线", "unchanged": "无需变更",
                      "blocked": "已拦截"}[entry["action"]]
            report["summary"] += f"\n{entry['sheet']} · {action} · {entry['count']} 行"
        if plan.has_conflicts or (four_sheets and len(periods) != len(PERIOD_SHEETS)):
            report["status"] = "blocked"
            if four_sheets:
                report["message"] = "四表联动预检未通过，本次未写入任何工作表。"
            return report
        # Gradio / 审计记录往返 JSON 后，末行键和汇总元组会变为数组。
        if expected_preview is not None and any(
                json.dumps(report.get(key), sort_keys=True) != json.dumps(expected_preview.get(key), sort_keys=True)
                for key in ("sheets", "period_sheets")):
            report.update(status="blocked", message="线上明细或容量已变化，请重新检查。")
            return report
        if not plan.total_new and not report.get("period_changes"):
            report.update(status="unchanged", message="数据已全部存在，无需重复上传")
            if apply and four_sheets:
                _attach_weekly_captures(page, source, report, save, capture_screenshots=capture_screenshots)
            return report
        if not apply:
            report["status"] = "preview"
            return report

        appended = {}
        styled_checks = []
        replaced = {}
        period_entries = []
        report["capacity"] = {}
        if four_sheets:
            run.estimate()
            if pre_backup and before is None:
                speed.progress("同步前导出整份表格保存完整备份")
                before = verify.snapshot(page, run_dir / "before")
                for m, diff in zip(SHEET_MAPPINGS, plan.sheets):
                    verify.checked_history(before[m.target_sheet], diff.remote_last_row,
                                           tails[m.key], len(diff.new_rows))
                for p in periods:
                    if period.old_summary_row(before[p.sheet]) != p.old_end:
                        raise RuntimeError(f"{p.sheet} 同步前备份与检查结果不一致，请重新检查")
                    period._check_merges(before[p.sheet], p.clear_end)
                period_before = before
            if pre_backup and before is not None:
                from .recovery import backup
                backup(run_dir, report, source, before, plan, periods)
            save()
        if four_sheets:
            speed.progress("准备追加主表" if plan.total_new else "两张主表已一致，无需追加", stage="主表")
        for diff in plan.sheets[:1] if pilot else plan.sheets:
            sheet = diff.target_sheet
            rows = diff.new_rows
            if pilot:
                # 重跑 pilot 绝不把第二条当作新的首行。
                if diff.duplicate_rows or not rows:
                    report.update(status="unchanged", message="1# 首行已存在")
                    return report
                rows = rows[:1]
            if not rows:
                continue
            start = diff.target_start_row
            # 验收预留 1 行检查余量。
            required = start + len(rows)
            reader.activate(page, sheet)
            # 先唤醒上一行所属的远行数据分片，并确认目标行已真正进入可编辑态，防止刚切表直接粘贴触发异常弹窗。
            if start > 3:
                reader.ensure_row_loaded(page, sheet, start - 1)
            info = _ensure_checked(page, sheet, limits[diff.key], required, before,
                                   run_dir / f"expanded_{diff.key}", report, save,
                                   verify_after=False, check_on_error=post_export)
            report["capacity"][sheet] = info
            reader.ensure_cell_editable(page, sheet, f"A{start}", timeout_s=12.0)
            offset = 0
            strategy = method
            while offset < len(rows):
                batch = rows[offset:offset + batch_size]
                first = start + offset
                speed.progress(f"{sheet} · 追加第 {offset + 1}–{offset + len(batch)} 行，共 {len(rows)} 行", stage="主表")
                entry = {
                    "sheet": sheet, "start": first, "end": first + len(batch) - 1,
                    "sha256": build_tsv_block(batch)[1],
                }
                report.update(status="pending", pending=entry)
                save()
                used = writer.write_batch(page, sheet, first, batch, method=strategy,
                                          batch_size=batch_size, diagnostics=entry)
                if strategy == "auto" and used == "cell":
                    strategy = "cell"
                if not entry.get("readback_verified"):
                    verify.verify_rows(page, sheet, first, batch)
                offset += len(batch)
                report["batches"].append(dict(entry, method=used))
                report["verified_rows"] += len(batch)
                report.update(status="verifying", pending=None)
                if not post_export:
                    hints[sheet] = {
                        "last_row": first + len(batch) - 1,
                        "physical_max": max(info["after_max"], first + len(batch)),
                    }
                    live_read.save_tail_hints(hints, hints_file)
                save()
            appended[sheet] = (start, rows)

            # 主表数据写入后直接设置样式。
            style_entry = {"sheet": sheet, "range": f"A{start}:S{start + len(rows) - 1}", "status": "planned"}
            report.setdefault("styles", []).append(style_entry)
            report.update(status="styling", pending=style_entry)
            save()
            try:
                style_entry["applied"] = formatting.apply_row_style(page, sheet, start, start + len(rows) - 1)
                style_entry["status"] = "checking" if post_export else "applied"
            except Exception as exc:
                style_entry.update(status="pending", error=str(exc))
                report["error"] = str(exc)
                if report.get("backup"):
                    raise
            report["pending"] = None
            save()
            styled_checks.append((style_entry, sheet, start, rows))

        if report.get("period_changes"):
            speed.progress("正在核对当期副表，跳过未变化的行", stage="副表")

            def _record_period_hint(p, cap_info):
                if not post_export:
                    hints[p.sheet] = {
                        "last_row": p.end,
                        "physical_max": max((cap_info or {}).get("after_max", p.limit), p.end),
                    }
                    live_read.save_tail_hints(hints, hints_file)

            replaced, period_entries = _replace_periods(
                page, periods, period_before, appended, report, run_dir, save, method, batch_size,
                use_export=post_export, has_backup_snapshot=before is not None,
                on_done=_record_period_hint)

        if post_export:
            speed.progress("正在导出验收，核对四张工作表和说明页", stage="验收")
            after = verify.snapshot(page, run_dir / "after")
            styled_map = {}
            for style_entry, sheet, start, rows in styled_checks:
                if style_entry["status"] != "planned":
                    styled_map.setdefault(sheet, []).append((start, start + len(rows) - 1))
            verify.verify_snapshots(before, after, appended, replaced=replaced, styled=styled_map)
            for style_entry, sheet, start, rows in styled_checks:
                if style_entry["status"] != "checking":
                    continue
                if period.detail_grid_matches(after[sheet], start, start + len(rows) - 1):
                    style_entry["status"] = "applied"
                else:
                    error = f"{sheet} {style_entry['range']} 导出未确认完整细灰框线"
                    style_entry.update(status="pending", error=error)
                    report["error"] = error
            if styled_checks:
                report["style_data_unchanged"] = True
            for p_entry in period_entries:
                p_entry["status"] = "verified"
        else:
            speed.progress("已完成全部实时回读核对，正在收尾确认", stage="验收")
            verify.check_document(page)
            if styled_checks:
                report["style_data_unchanged"] = True
            live_read.save_tail_hints(hints, hints_file)
        report["status"] = "pilot_verified" if pilot else "verified"
        if any(item["status"] != "applied" for item in report.get("styles", [])):
            report["status"] = "data_verified_style_pending"
            if report.get("backup"):
                from .recovery import review_interruption
                review_interruption(page, report, run_dir.parent, source, save,
                                    capture_screenshots=capture_screenshots)
                return report
        if apply and four_sheets and report["status"] == "verified":
            _attach_weekly_captures(page, source, report, save, capture_screenshots=capture_screenshots)
        save()
        return report
    except (Exception, KeyboardInterrupt) as exc:
        touched = report["pending"] or report["batches"] or report.get("expansion_data_unchanged") or any(
            s.get("status") for s in report.get("period_sheets", []))
        report["status"] = "needs_review" if touched else "failed"
        report["error"] = str(exc) or type(exc).__name__
        if report.get("backup") and not isinstance(exc, KeyboardInterrupt) and not (
            report["decisions"] and report["decisions"][-1]["choice"] not in ("batch", "cell")
        ):
            from .recovery import review_interruption
            report["status"] = "needs_review"
            review_interruption(page, report, run_dir.parent, source, save,
                                capture_screenshots=capture_screenshots)
        return report
    finally:
        run.finish()
