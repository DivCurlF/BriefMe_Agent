"""四表同步的本地恢复记录。只处理同一文档最近一次已登记的变更。"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from . import capacity, config, delta, formatting, period, reader, speed, verify
from .messages import permission_denied, remaining_text
from .xlsx_reader import RawSheet

MASTER = {m.target_sheet for m in config.SHEET_MAPPINGS}
PERIOD = set(config.PERIOD_SHEETS.values())


def _dump(book):
    return {k: dict(cells=sorted(v.cells.items()), merges=sorted(v.merges),
                    borders=sorted(v.borders.items()) if v.borders is not None else None,
                    date1904=v.date1904) for k, v in book.items()}


def _encode(data):
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()


def _hash(content):
    return hashlib.sha256(content).hexdigest()


def _load(data):
    result = {}
    for name, entry in data.items():
        rows, cells = {}, {}
        for (r, c), (kind, value, formula) in entry["cells"]:
            if formula is not None:
                formula = formula[0], tuple(map(tuple, formula[1]))
            cells[r, c] = kind, value, formula
            if c < 19 and value is not None:
                rows.setdefault(r, [None] * 19)[c] = value
        borders = entry["borders"]
        if borders is not None:
            borders = {tuple(pos): {edge: tuple(value) for edge, value in edges.items()}
                       for pos, edges in borders}
        result[name] = RawSheet(name, rows, entry["date1904"], cells, frozenset(entry["merges"]), borders)
    return result


@speed.timed("backup")
def backup(directory, report, source, before, plan, periods):
    """保存常量计划和全表快照，恢复时无需重新生成或重新读取来源报表。"""
    directory.mkdir(parents=True, exist_ok=True)
    targets = {}
    for diff in plan.sheets:
        if diff.target_sheet not in MASTER:
            raise ValueError("主表备份目标异常")
        if diff.new_rows:
            targets[diff.target_sheet] = dict(start=diff.target_start_row,
                                              lines=[r.to_tsv_cells() for r in diff.new_rows])
    for p in periods:
        if p.action != "unchanged":
            rows = delta.period_lines(p)
            if p.action == "style":
                rows = {n: delta.line(before[p.sheet], n) for n in rows}
            targets[p.sheet] = dict(start=3, lines=list(rows.values()), end=p.end)
            if p.summary_only(before[p.sheet]):
                targets[p.sheet]["summary_only"] = True
    payload = dict(doc_id=config.DOC_ID, original=_dump(before), targets=targets,
                   source=Path(source).name, source_sha256=report["source_sha256"])
    path = directory / "backup.json.gz"
    content = gzip.compress(_encode(payload))
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(content)
    tmp.replace(path)
    report.update(backup=str(path), backup_sha256=_hash(content))
    speed.progress("已保存同步前备份，准备写入变更")


def latest(root=None):
    root = root or config.sync_root()
    paths = [p for p in root.glob("*/backup.json.gz") if re.fullmatch("[a-f0-9]{32}", p.parent.name)]
    if not paths:
        raise ValueError("还没有可用的四表同步备份。")
    path = max(paths, key=lambda p: p.stat().st_mtime_ns)
    report = json.loads((path.parent / "audit.json").read_bytes())
    content = path.read_bytes()
    if (path.resolve().parent.parent != root.resolve() or not report.get("apply")
            or report.get("doc_id") != config.DOC_ID or _hash(content) != report.get("backup_sha256")):
        raise ValueError("备份与原同步记录不一致")
    data = json.loads(gzip.decompress(content))
    if data["doc_id"] != config.DOC_ID or data["source_sha256"] != report["source_sha256"]:
        raise ValueError("备份来源或目标不符")
    return path, report, data


def binding(report):
    return dict(run=Path(report["checkpoint"]).parent.name, digest=report["backup_sha256"],
                source_sha256=report["source_sha256"])


def bound_backup(expected, root=None):
    path, audit, data = latest(root)
    if (path.parent.name != binding(audit)["run"] or
            (expected is not None and binding(audit) != expected)):
        raise ValueError("备份已变更，请重新检查本次同步记录")
    return path, audit, data


def _attempted(path, audit, completed_styles=None):
    """已提交或已登记为即将提交的区间。未触及的行即使恰好等于目标值也不接管。"""
    allowed = {}

    def add(name, batch):
        if "start" in batch and "end" in batch:
            allowed.setdefault(name, []).append((batch["start"], batch["end"]))

    for entry in [*audit["batches"], audit.get("pending") or {}, audit.get("interrupted_at") or {}]:
        add(entry.get("sheet"), entry)
    for entry in audit["period_sheets"]:
        for step in entry.get("steps", []):
            if step["stage"] == "delta":
                add(entry["sheet"], step["batch"])
    for log in (path.parent / "recovery").glob("*/audit.json"):
        record = json.loads(log.read_bytes())
        if record["source_sha256"] != audit["backup_sha256"]:
            raise ValueError("续传记录与备份不匹配")
        for step in record["steps"]:
            if step["stage"] == "delta":
                add(step["sheet"], step["batch"])
            elif completed_styles is not None and step["stage"] == "style_verified":
                completed_styles.add(step["sheet"])
    return allowed


def _validated(data, live, undo, allowed):
    """只允许完整的原行或目标行。半行、公式、新增备注及计划外修改都阻断。"""
    original = _load(data["original"])
    if not set(data["targets"]) <= MASTER | PERIOD:
        raise ValueError("备份中出现未授权工作表")
    checked = original.copy()
    ops = {}
    for sheet, spec in data["targets"].items():
        start = spec["start"]
        old, raw = original[sheet], live[sheet]
        stop = start + len(spec["lines"]) - 1
        if not 3 <= start <= stop <= 1048576 or (sheet in PERIOD and start != 3):
            raise ValueError("超出备份地址范围")
        if sheet in PERIOD:
            period.old_summary_row(old)
            period._check_merges(old, stop)
            if not 6 <= spec["end"] <= stop:
                raise ValueError("备份汇总位置异常")
        elif any(r >= start and c < 19 for r, c in old.cells):
            raise ValueError("备份主表区域原先非空")
        targets = {}
        gap = False
        for n, row in enumerate(spec["lines"], start):
            if len(row) != 19 or any(not isinstance(v, str) or any(k in v for k in "\t\r\n") for v in row):
                raise ValueError("备份行格式异常")
            if any(row):
                if sheet in PERIOD and n == spec["end"]:
                    if tuple(row[:12:2]) != period.LABELS or any(row[12:]):
                        raise ValueError("备份汇总异常")
                    numbers = row[1:12:2]
                else:
                    if (not re.fullmatch(r"\d{4}/\d{2}/\d{2}", row[0])
                            or not re.fullmatch(r"\d{2}:\d{2}", row[1]) or row[2] != "自产烧结矿"):
                        raise ValueError("备份明细异常")
                    numbers = row[3:]
                if any(v and not re.fullmatch(r"-?\d+(?:\.\d+)?", v) for v in numbers):
                    raise ValueError("备份含非法数值")
            was, now = delta.line(old, n), delta.line(raw, n)
            if not delta.matches(now, was):
                if not delta.matches(now, row):
                    raise ValueError(f"{sheet} R{n} 与原值及计划均不符，禁止覆盖")
                if not any(lo <= n <= hi for lo, hi in allowed.get(sheet, ())):
                    raise ValueError(f"{sheet} R{n} 无对应写入记录，禁止覆盖")
            if sheet in MASTER:
                if gap and any(now):
                    raise ValueError("主表追加区出现断行")
                gap |= not any(now)
            targets[n] = was if undo else tuple(row)

        def outside(cells):
            return {k: v for k, v in cells.items() if not (start <= k[0] <= stop and k[1] < 19)}
        if outside(old.cells) != outside(raw.cells):
            raise ValueError(f"{sheet} 存在计划外变化，禁止覆盖")
        if sheet in PERIOD and spec.get("summary_only"):
            if old.cells != raw.cells:
                raise ValueError(f"{sheet} 修复汇总框线时内容发生变化")
            verify.verify_border_changes(old, raw, [], summary_row=spec["end"])
        else:
            verify.verify_border_changes(old, raw, [(start, stop)])
        checked[sheet] = replace(old, cells=raw.cells, borders=raw.borders)
        ops[sheet] = targets
    verify.verify_snapshots(checked, live, {})
    return original, ops


@dataclass(frozen=True)
class GridChange:
    detail_end: int
    summary: int | None = None
    summary_only: bool = False
    clear_summary: bool = False


def _grid_change(old, spec, undo, raw):
    start, stop = spec["start"], spec["start"] + len(spec["lines"]) - 1
    if old.name in MASTER:
        # 主表仅撤销追加的数据，不删除扩容行或改动原有格式。
        return None if undo or period.detail_grid_matches(raw, start, stop) else GridChange(stop)
    if not undo:
        end = spec["end"]
        details_ok = period.detail_layout_matches(raw, end, stop)
        if details_ok and period.summary_grid_matches(raw, end):
            return None
        return GridChange(end - 3, end, summary_only=details_ok)

    # 历史备份可能没有汇总框线。只还原备份中真实存在的区域。
    if old.borders == raw.borders:
        return None
    end = period.old_summary_row(old)
    if old.rows.get(end, [None])[0] == period.LABELS[0]:
        if period.summary_grid_matches(old, end):
            if not period.detail_layout_matches(old, end, stop):
                raise ValueError("原有框线不规则，请对照备份核查格式")
            details_ok = period.detail_layout_matches(raw, end, stop)
            if details_ok and period.summary_grid_matches(raw, end):
                return None
            return GridChange(end - 3, end, summary_only=details_ok)
        if any(n == end and c < 19 for n, c in old.borders):
            raise ValueError("原汇总框线不规则，请对照备份核查格式")
        if spec.get("summary_only"):
            return GridChange(end - 3, end, summary_only=True, clear_summary=True)
    grid_end = max((n for n, c in old.borders if start <= n <= stop and c < 19
                    and set(old.borders[n, c]) != {"top"}), default=start - 1)
    if grid_end >= start and not period.detail_grid_matches(old, start, grid_end):
        raise ValueError("原有框线不规则，请对照备份核查格式")
    if period.detail_grid_matches(raw, start, grid_end) and not any(
            grid_end < n <= stop and c < 19 and (n != grid_end + 1 or set(v) != {"top"})
            for (n, c), v in raw.borders.items()):
        return None
    return GridChange(grid_end)


def _draw(page, name, start, stop, change, undo):
    grid_end = change.detail_end
    if change.summary_only:
        formatting.summary_borders(page, name, change.summary, clear=change.clear_summary)
        return
    if name in PERIOD:
        ref = f"A3:S{stop}"
        reader.select_address(page, f"B{stop}")
        formatting.select_range(page, ref)
        formatting.clear_period_borders(page, name, ref)
    if grid_end >= start:
        if undo:
            ref = f"A{start}:S{grid_end}"
            reader.select_address(page, f"B{grid_end}")
            formatting.select_range(page, ref)
            formatting._apply_grey_borders(page, name, ref)
            verify.wait_saved(page, name)
        else:
            formatting.apply_row_style(page, name, start, grid_end)
    if change.summary is not None:
        formatting.summary_borders(page, name, change.summary)


class ReviewConflict(ValueError):
    """在线数据不满足恢复前提，不能继续写入。"""


def _remaining(name, batches, style):
    rows = [line for batch in batches for line in batch.after]
    summary = sum(row[0] == period.LABELS[0] for row in rows)
    clear = rows.count(delta.EMPTY)
    return dict(sheet=name, count=len(rows), details=len(rows) - summary - clear,
                summary=summary, clear=clear, style=style is not None)


@contextmanager
def _review_page(page, review):
    # 原页有遮罩时不向弹窗发送任何按键，在同一受限会话的新标签页核查云端。
    modal = reader.visible_modal_text(page)
    if not modal:
        yield page
        return
    review["modal"] = modal
    from .browser import wait_for_sheet_ready
    config.validate_doc_url(page.url)
    probe = page.context.new_page()
    try:
        probe.goto(config.DOC_URL, wait_until="domcontentloaded", timeout=30000)
        wait_for_sheet_ready(probe, timeout_s=15)
        verify.check_document(probe)
        reader.require_unblocked(probe)
        yield probe
    finally:
        probe.close()


def review_interruption(page, report, root, source, save, *, capture_screenshots=True, parent=None):
    """核查阶段永远不传执行票据。不覆盖原错误、已验证批次或中断位置。"""
    from .service import _attach_weekly_captures
    origin = parent or report
    review = report["review"] = {"state": "checking"}
    try:
        save()
        speed.progress("同步中断，正在只读核查线上数据和本次备份", stage="验收")
        with _review_page(page, review) as probe:
            denied = permission_denied(report.get("error")) or permission_denied(review.get("modal"))
            _, ticket = recover(probe, "resume", root=root, expected=binding(origin), outcome=review,
                                inspect_only=denied)
            if denied and any(r["count"] or r["style"] for r in review["remaining"]):
                review["state"] = "protected"
                return
            if ticket:
                review.update(state="remaining", ticket=ticket)
                return
            review["state"] = "complete"
            count = sum(report["changed_rows"].values()) if parent else report["total_new"]
            if parent:
                report["period_sheets"] = [dict(i) for i in parent["period_sheets"]]
            report.update(status="verified", verified_rows=count,
                          interrupted_at=report.get("pending"), pending=None)
            for entry in report.get("period_sheets", []):
                if entry.get("action") != "unchanged":
                    entry["status"] = "verified"
            for entry in report.get("styles", []):
                entry["status"] = "applied"
            _attach_weekly_captures(probe, source, report, save, capture_screenshots=capture_screenshots)
    except ReviewConflict as exc:
        review.update(state="conflict", error=str(exc))
    except Exception as exc:
        if review["state"] == "complete":
            report["capture_error"] = str(exc)
        else:
            review.update(state="failed", error=str(exc) or type(exc).__name__)


def recover(page, action, ticket=None, *, root=None, expected=None, outcome=None, inspect_only=False):
    """预检和执行分别导出。比对原任务、备份、计划及线上状态，执行权由会话一次性确认控制。"""
    from .service import _save, _ensure_checked
    if action not in ("resume", "restore"):
        raise ValueError("未知恢复操作")
    started = time.monotonic()
    undo = action == "restore"
    path, audit, data = bound_backup(expected, root)
    if ticket is not None and (ticket.get("action") != action or
                               any(ticket.get(k) != v for k, v in binding(audit).items())):
        raise ValueError("检查后备份或操作有变化，请重新检查")
    sub = path.parent / "recovery" / uuid4().hex
    speed.progress("正在比对同步前备份、写入记录和最新导出")
    fresh = verify.snapshot(page, sub / "before")
    try:
        completed_styles = set()
        original, ops = _validated(data, fresh, undo, _attempted(path, audit, completed_styles))
    except (ValueError, RuntimeError) as exc:
        raise ReviewConflict(str(exc)) from exc
    styles = {k: _grid_change(original[k], data["targets"][k], undo, fresh[k]) for k in ops}
    if not undo:
        # 框线可能已完成，但居中/数值格式的操作中途被打断。
        for item in audit.get("styles", []):
            name = item["sheet"]
            if (name in ops and name in MASTER and item.get("status") in ("planned", "pending")
                    and name not in completed_styles):
                styles[name] = GridChange(max(ops[name]))
    batches = {name: delta.batches(fresh[name], lines, 50) for name, lines in ops.items()}
    changed = {name: sum(len(b.after) for b in work) for name, work in batches.items()}
    remaining = [_remaining(name, batches[name], styles[name]) for name in ops]
    if outcome is not None:
        outcome["remaining"] = remaining
        outcome["binding"] = binding(audit)
    if inspect_only:
        return remaining_text(remaining, restore=undo), None
    limits = {}
    for name, targets in ops.items():
        if not changed[name] and styles[name] is None:
            continue
        with reader.period_scope(page, name) if name in PERIOD else nullcontext():
            limit = capacity.detect_max_physical_row(page, name, fresh[name].physical_hint or max(targets))
        required = max(b.end for b in batches[name]) if batches[name] else 0
        if styles[name] is not None:
            required = max(required, max(targets))
        if undo and limit < required:
            raise ValueError(f"{name} 容量已缩减，无法按原范围恢复")
        limits[name] = (limit, required)
    token = dict(action=action, **binding(audit), remaining=remaining,
                 current=_hash(_encode(_dump(fresh))), limits=limits)
    if ticket is None:
        if not any(changed.values()) and all(end is None for end in styles.values()):
            return "当前文档已经符合目标，无需写入。", None
        label = "将还原同步前的数据，保留已扩容的空行和主表格式。" if undo else "已核对备份和在线数据。"
        extra = sum(max(0, required - limit) for limit, required in limits.values())
        return (label + "\n" + remaining_text(remaining, restore=undo)
                + (f"\n需扩容 {extra} 行。" if extra else "")
                + "\n确认后将再次检查，再执行变更。", token)
    if json.dumps(token, sort_keys=True) != json.dumps(ticket, sort_keys=True):
        raise ValueError("检查后备份或在线文档有变化，请重新检查")
    checkpoint = sub / "audit.json"
    status = dict(method="turbo", action=action, status="recovering", checkpoint=str(checkpoint),
                  source_sha256=token["digest"], verified_rows=0, steps=[])

    def save():
        _save(checkpoint, status)

    run = speed.Run(status, path, save, start=started)
    status.update(source_name=data["source"], doc_id=config.DOC_ID, apply=True,
                  parent_run=token["run"], changed_rows=changed)
    run.start_run()
    try:
        run.estimate()
        save()
        touched = []
        for name, targets in ops.items():
            work = batches[name]
            if not work and styles[name] is None:
                continue
            if undo and name in MASTER:
                work.reverse()  # 倒序撤回，意外中断仍保持追加区连续。
            scope = reader.period_scope(page, name) if name in PERIOD else nullcontext()
            with scope:
                start, end = min(targets), max(targets)
                reader.activate(page, name)
                limit, required = limits[name]
                speed.progress(f"{name} · 核对剩余变更", stage="副表" if name in PERIOD else "主表")
                if required > limit:
                    _ensure_checked(page, name, limit, required, fresh, sub / f"expanded_{len(status['steps'])}",
                                    status, save, reserve=0, verify_after=False)
                    status["status"] = "recovering"
                    reader.activate(page, name)

                def record(stage, **details):
                    status["steps"].append(dict(sheet=name, stage=stage, **details))
                    save()
                    speed.progress(f"{name} · {speed.stage_label(stage, details)}",
                                   stage="副表" if name in PERIOD else "主表")

                delta.apply(page, name, work, record)
                if styles[name] is not None:
                    record("style")
                    _draw(page, name, start, end, styles[name], undo)
                    if not undo:
                        record("style_verified")
                touched.append((name, targets))
                save()
        if touched:
            status["steps"].append(dict(sheet=touched[-1][0], stage="verify_export"))
            save()
            speed.progress("正在导出并核对全部变更", stage="验收")
            after = verify.snapshot(page, sub / "after")
            _validated(data, after, undo, _attempted(path, audit))
            merged = dict(fresh)
            for name, _ in touched:
                merged[name] = after[name]
            verify.verify_snapshots(merged, after, {})
            for name, targets in touched:
                if delta.batches(after[name], targets, 50):
                    raise RuntimeError("导出结果与恢复目标不符")
                if _grid_change(original[name], data["targets"][name], undo, after[name]) is not None:
                    raise RuntimeError("数据完成，框线仍需核查")
                if undo and name in MASTER and after[name].borders != original[name].borders:
                    status["style_pending"] = True
                status["verified_rows"] += changed[name]
            save()
        status["status"] = "verified"
        if not undo:
            from .service import _attach_weekly_captures
            status["period_sheets"] = [dict(item, status="verified") for item in audit["period_sheets"]]
            try:
                _attach_weekly_captures(page, sub / Path(data["source"]).name, status, save)
            except Exception as exc:
                status["capture_error"] = str(exc)
            if outcome is not None:
                outcome["report"] = status
        label = "已恢复同步前的数据" if undo else "续传完成"
        suffix = " 主表新增空行的格式已保留。" if status.get("style_pending") else ""
        return f"{label}，已导出核对 {sum(changed.values())} 行变更。{suffix}", None
    except Exception as exc:
        status.update(status="needs_review", error=str(exc))
        if not undo and outcome is not None and not (
                status.get("decisions") and status["decisions"][-1]["choice"] not in ("batch", "cell")):
            review_interruption(page, status, path.parent.parent, sub / Path(data["source"]).name,
                                save, parent=audit)
            outcome["report"] = status
            if status["status"] == "verified":
                return "续传完成，已重新导出核对全部变更。", None
            return "续传中断，已停止写入。", status["review"].get("ticket")
        raise
    finally:
        run.finish()
