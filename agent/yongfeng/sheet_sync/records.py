"""从本地同步审计生成只读索引。界面只选择编号，不接收文件路径。"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from . import config

RUN = re.compile("[a-f0-9]{32}")
STATUS = {
    "verified": "验收通过", "unchanged": "无需变更", "preview": "检查通过", "blocked": "已拦截",
    "needs_review": "待核查", "failed": "失败", "data_verified_style_pending": "样式待修复",
    "pilot_verified": "首行已验收", "style_repaired": "样式已修复", "expanded": "已扩容",
    "paused": "等待选择", "replacing": "副表未验收", "recovering": "恢复未验收",
}
OK = {"verified", "unchanged", "preview", "pilot_verified", "style_repaired", "expanded"}


def seconds(value):
    if isinstance(value, (int, float)) and 0 <= value <= 1e12 and math.isfinite(value):
        return value
    return 0


def elapsed(report):
    return seconds(report.get("browser_seconds")) + seconds(report.get("timings", {}).get("total"))


@dataclass(frozen=True)
class Record:
    key: str
    modified: float
    report: dict
    backup: bool = False
    latest: bool = False
    audit_path: Path | None = None

    @property
    def kind(self):
        r = self.report
        if r.get("action") in ("resume", "restore"):
            return "续传" if r["action"] == "resume" else "恢复"
        if r.get("pilot"):
            return "首行测试"
        if r.get("repair_style"):
            return "样式修复"
        if r.get("test_expand"):
            return "扩容"
        return "同步" if r.get("apply") else "预检"

    @property
    def label(self):
        stamp = datetime.fromtimestamp(self.modified).strftime("%m-%d %H:%M:%S")
        status = STATUS.get(self.report.get("status"), "未完成")
        return f"{stamp} · {self.kind} · {status}"

    def matches(self, group):
        if group == "需关注":
            return self.report.get("status") not in OK
        if group == "带备份":
            return self.backup
        if group == "续传与恢复":
            return self.kind in ("续传", "恢复")
        return group == "全部" or group == self.kind


def _read(path, root):
    try:
        if not path.resolve().is_relative_to(root) or path.stat().st_size > 16 * 1024 * 1024:
            return None
        report = json.loads(path.read_bytes())
        if not isinstance(report, dict) or not isinstance(report.get("status"), str):
            return None
        for field in ("timings", "operation_counts", "exclusive_seconds", "stage_seconds"):
            if field in report and not isinstance(report[field], dict):
                return None
        for field in ("sheets", "period_sheets"):
            rows = report.get(field, [])
            if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
                return None
        if any(not isinstance(s.get("action", ""), str) for s in report.get("period_sheets", [])):
            return None
        return report
    except (OSError, ValueError, RecursionError):
        return None


def history(root=None):
    root = (root or config.sync_root()).resolve()
    candidates = []
    try:
        if not root.is_dir():
            return []
        folders = list(root.iterdir())
    except OSError:
        return []
    for folder in folders:
        try:
            if not folder.is_dir() or folder.resolve().parent != root:
                continue
            manual = re.fullmatch(r"restore_[a-zA-Z0-9_]+", folder.name)
            if not manual and not RUN.fullmatch(folder.name):
                continue
            audit = folder / ("recovery.json" if manual else "audit.json")
            report = _read(audit, root)
            if not report or report.get("doc_id") != config.DOC_ID:
                continue
            if manual:
                report["action"] = "restore"
                if all(report.get(k) is True for k in ("other_sheets_unchanged", "values_and_types_match",
                                                       "merges_and_formulas_match")):
                    report["status"] = "verified"
            backup = folder / "backup.json.gz"
            exists = (backup.is_file() and backup.resolve().parent == folder and not backup.is_symlink()
                      and bool(report.get("backup_sha256")))
            item = Record(folder.name, audit.stat().st_mtime, report, exists, audit_path=audit)
            candidates.append((item, backup.stat().st_mtime_ns if exists else 0))
            for sub in (folder / "recovery").glob("*/audit.json"):
                if not RUN.fullmatch(sub.parent.name):
                    continue
                child = _read(sub, root)
                if (not child or child.get("action") not in ("resume", "restore")
                        or child.get("doc_id", config.DOC_ID) != config.DOC_ID
                        or not exists or child.get("source_sha256") != report["backup_sha256"]):
                    continue
                child.setdefault("parent_run", folder.name)
                child.setdefault("source_name", report.get("source_name"))
                key = f"{folder.name}/{sub.parent.name}"
                candidates.append((Record(key, sub.stat().st_mtime, child, audit_path=sub), 0))
        except OSError:
            continue
    newest = max((stamp for _, stamp in candidates), default=0)
    return sorted((replace(r, latest=bool(t and t == newest))
                   for r, t in candidates), key=lambda r: r.modified, reverse=True)
