"""每次扩容和粘贴均先持久化意图。未验收时保留 pending，需人工核查。"""
from dataclasses import asdict
import json
import os
from pathlib import Path
from uuid import uuid4


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class Checkpoint:
    @staticmethod
    def check_previous(root):
        path = root / "audit.json"
        if path.exists():
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous.get("status") != "verified":
                raise RuntimeError(f"上次操作待核查，禁止自动重放。请核查并归档 {path}")

    def __init__(self, root, source, history, plan):
        self.path = root / "audit.json"
        snapshot = root / "snapshots" / f"{uuid4().hex}.json"
        self.data = dict(snapshot=str(snapshot), source=str(source.path), sha256=source.sha256,
                         txt_sha256=source.txt_sha256, operations=[])
        atomic_json(snapshot, {**self.data, "history": asdict(history), "plan": asdict(plan)})

    def pending(self, action, sheet, first, last):
        self.data["operations"].append(dict(action=action, sheet=sheet, first=first, last=last,
                                            status="pending"))
        self.data["status"] = "pending"
        atomic_json(self.path, self.data)

    def confirmed(self, *, final=False):
        for op in self.data["operations"]:
            if op["status"] == "pending":
                op["status"] = "verified"
        self.data["status"] = "verified" if final else "in_progress"
        atomic_json(self.path, self.data)
