"""单次同步的计时、进度与人工选择。仅允许在确认本次操作无效时申请继续。"""
from __future__ import annotations

import hashlib
import time
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from pathlib import Path
from uuid import uuid4

_run = ContextVar("sheet_sync_run", default=None)
connection = ContextVar("sheet_sync_connection", default=None)
events = ContextVar("sheet_sync_events", default=None)
# 只使用事件流的业务无需启用永锋 Run 的快速写入模式。
_event_phase = ContextVar("sheet_sync_event_phase", default="检查")


def active():
    return _run.get() is not None


def fast():
    run = _run.get()
    return run is not None and not run.cell


def count(name):
    run = _run.get()
    if run:
        counts = run.report["operation_counts"]
        counts[name] = counts.get(name, 0) + 1


def stage_label(stage, details):
    if stage in ("delta", "delta_verified"):
        batch = details["batch"]
        state = "已核对" if stage == "delta_verified" else "更新"
        return f"{state} R{batch['start']}–R{batch['end']} · 第 {batch['index']}/{batch['total']} 批"
    if stage == "details":
        batch = details["batch"]
        return f"写入明细 R{batch['start']}–R{batch['end']}"
    if stage == "clear_row":
        return f"逐格清理 R{details['row']}"
    return {"clear_borders": "清理框线", "clear_contents": "清空旧数据",
            "summary": "写入汇总", "verify_data": "核对明细与汇总",
            "style": "设置格式", "style_verified": "已设置格式", "verify_export": "导出验收"}.get(stage, stage)


def phase():
    run = _run.get()
    return run.phase if run else _event_phase.get()


def deadline():
    run = _run.get()
    return run.eta if run else None


def progress(text, *, stage=None):
    if stage and _run.get():
        _run.get().switch(stage)
    sink = events.get()
    if sink:
        if stage and not _run.get():
            _event_phase.set(stage)
        sink(text, False)


def timed(name):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            run = _run.get()
            if run is None:
                return fn(*args, **kwargs)
            start = time.monotonic()
            parent = run.operation
            run.enter(name, start)
            try:
                return fn(*args, **kwargs)
            finally:
                end = time.monotonic()
                run.enter(parent, end)
                count(name)
                stats = run.report["timings"]
                stats[name] = round(stats.get(name, 0) + end - start, 3)
        return wrapped
    return decorate


class Run:
    def __init__(self, report, source, save, *, start=None):
        self.report = report
        self.phase = "检查"
        self.source = source
        self.save = save
        self.cell = report["method"] == "cell"
        self.start = time.monotonic() if start is None else start
        self.phase_start = self.operation_start = self.start
        self.operation = "other"
        self.exclusive = {}
        self.stages = {}
        self.eta = None
        self.budget = {}
        report.update(timings={}, operation_counts={}, decisions=[], source_name=Path(source).name if source else "",
                      started_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        if connection.get():
            report.update(connection.get())

    def enter(self, operation, now):
        # 嵌套操作只归入最内层，导出、定位和回读不会重复计入计划耗时。
        name = self.operation
        self.exclusive[name] = self.exclusive.get(name, 0) + now - self.operation_start
        self.operation, self.operation_start = operation, now

    def switch(self, stage, now=None):
        now = time.monotonic() if now is None else now
        self.stages[self.phase] = self.stages.get(self.phase, 0) + now - self.phase_start
        if stage != self.phase and self.budget:
            self.budget.pop(self.phase, None)
            self.eta = (now + sum(self.budget.values()), self.learned) if self.budget else None
        self.phase, self.phase_start = stage, now

    def estimate(self):
        from . import estimates
        from .records import history

        if self.cell or not self.report.get("apply"):
            return
        self.budget, self.learned = estimates.budget(self.report, history())
        if self.budget:
            remaining = sum(self.budget.values())
            self.report.update(estimated_work_seconds=round(remaining), learned_estimate=self.learned)
            self.eta = time.monotonic() + remaining, self.learned

    def start_run(self):
        self.token = _run.set(self)
        return self

    def finish(self):
        _run.reset(self.token)
        now = time.monotonic()
        self.enter("other", now)
        self.switch(self.phase, now)
        self.report["timings"]["total"] = round(now - self.start, 3)
        self.report.update(exclusive_seconds={k: round(v, 3) for k, v in self.exclusive.items()},
                           stage_seconds={k: round(v, 3) for k, v in self.stages.items()},
                           finished_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        self.save()


@timed("pause")
def _wait_for_choice(sink, text):
    return sink(text, True)


def choose(page, sheet, reason, *, baseline=None):
    """暂停期间不跨线程操作 Page。恢复前逐表比较两次导出及来源文件。"""
    from . import reader, verify
    from .browser import wait_for_sheet_ready

    run = _run.get()
    if run is None:
        raise RuntimeError(reason)
    report = run.report
    report["fallback_reason"] = reason
    run.save()
    sink = events.get()
    if not sink or report["method"] == "paste":
        raise RuntimeError(reason + "，已停止。请核对审计记录。")
    folder = Path(report["checkpoint"]).parent / "pause" / uuid4().hex
    reader.require_active(page, sheet)
    verify.wait_saved(page, sheet)
    if baseline is None:
        baseline = verify.snapshot(page, folder / "before")
    stage = report["status"]
    report["status"] = "paused"
    run.save()
    completed = "已验收变更" if report.get("action") else "已验收主表"
    paused_at = time.monotonic()
    choice = _wait_for_choice(sink, f"同步已暂停 · {sheet}\n{reason}\n{completed} {report['verified_rows']} 行。"
                              "请在 2 分钟内选择，超时将停止本次操作。")
    report["decisions"].append({"sheet": sheet, "reason": reason, "choice": choice})
    run.save()
    if choice not in ("batch", "cell"):
        raise RuntimeError("同步已终止，已完成的操作未撤销，请核对审计记录")
    if hashlib.sha256(Path(run.source).read_bytes()).hexdigest() != report["source_sha256"]:
        raise RuntimeError("暂停期间来源文件已变化")
    verify.check_document(page)
    page.reload(wait_until="domcontentloaded", timeout=60000)
    reader.validate_doc_url(page.url)
    wait_for_sheet_ready(page)
    current = verify.snapshot(page, folder / "resume")
    verify.verify_snapshots(baseline, current, appended={})
    reader.activate(page, sheet)
    verify.wait_saved(page, sheet)
    run.cell = choice == "cell"
    if run.cell:
        run.budget.clear()
        run.eta = None
    elif run.eta:
        run.eta = (run.eta[0] + time.monotonic() - paused_at, run.learned)
    report["status"] = stage
    run.save()
    progress("已复核在线数据，继续" + ("逐格处理" if run.cell else "批量处理"))
