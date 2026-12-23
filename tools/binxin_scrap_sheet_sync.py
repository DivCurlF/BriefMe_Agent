"""默认仅预演。--probe-only 只读探测，--apply 才会追加和截图。"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.scrap.sheet_sync import config
from agent.scrap.sheet_sync.checkpoint import atomic_json
from agent.scrap.sheet_sync.service import review_pending, sync


def _reject_audit_destination(path: Path):
    resolved = path.resolve()
    parts_lower = {p.lower() for p in resolved.parts}
    if resolved.name.lower() == "audit.json" or "snapshots" in parts_lower:
        return True
    try:
        if config.DOC_ID and resolved.is_relative_to(config.sync_root().resolve()):
            return True
    except ValueError:
        pass
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--txt", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", action="store_true")
    modes.add_argument("--probe-only", action="store_true")
    modes.add_argument("--review-pending", action="store_true", help="只读核查上次未完成的操作，不重放或修改审计记录")
    parser.add_argument("--out-json", type=Path)
    args = parser.parse_args()
    if args.out_json:
        if args.out_json.suffix.lower() != ".json":
            parser.error("--out-json 需要 .json 文件名")
        if _reject_audit_destination(args.out_json):
            parser.error("--out-json 禁止写入审计目录、audit.json 或快照目录")
    try:
        if args.review_pending:
            report = review_pending()
        else:
            report = sync(args.source, args.txt, apply=args.apply, probe_only=args.probe_only)
    except Exception as exc:
        report = {"status": "failed", "errors": [str(exc)]}
    if args.out_json:
        atomic_json(args.out_json, report)
    print(json.dumps(report, ensure_ascii=False, default=str, indent=2))
    return int(report["status"] in {"failed", "needs_review", "blocked"} or "capture_error" in report)


if __name__ == "__main__":
    raise SystemExit(main())
