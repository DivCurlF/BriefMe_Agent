"""永锋烧结矿腾讯文档同步：Phase 1 离线核对 & Phase 2 只读探路 CLI。

示例：
  1) Phase 1 纯离线核对（不启动浏览器、不导入 Playwright）：
     python tools/yongfeng_sheet_probe.py --offline-check \
       --baseline downloads/TEST烧结矿颗粒度/TEST烧结矿颗粒度.xlsx \
       --source downloads/yongfeng/烧结矿颗粒度准确率统计_2026-12-13_2026-12-13.xlsx

  2) Phase 2 正式表只读探路（打开独立 Edge，绝不写入任何单元格）：
     python tools/yongfeng_sheet_probe.py --probe \
       --baseline downloads/TEST烧结矿颗粒度/TEST烧结矿颗粒度.xlsx \
       --source downloads/yongfeng/烧结矿颗粒度准确率统计_2026-12-13_2026-12-13.xlsx
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.yongfeng.sheet_sync.compare import build_sync_plan_from_files
from agent.yongfeng.sheet_sync.config import SHEET_MAPPINGS, DOC_URL, validate_doc_url
from agent.yongfeng.sheet_sync.models import SinterRow
from agent.yongfeng.sheet_sync.prepare import load_remote_baseline_workbook


def _run_offline_check(baseline: Path, source: Path, as_json: bool) -> int:
    plan = build_sync_plan_from_files(baseline, source)
    if as_json:
        payload = {
            "doc_id": plan.doc_id,
            "has_conflicts": plan.has_conflicts,
            "total_new": plan.total_new,
            "total_duplicates": plan.total_duplicates,
            "sheets": [
                {
                    "key": s.key,
                    "source_sheet": s.source_sheet,
                    "target_sheet": s.target_sheet,
                    "remote_last_row": s.remote_last_row,
                    "remote_last_key": list(s.remote_last_key) if s.remote_last_key else None,
                    "target_start_row": s.target_start_row,
                    "target_range": s.target_range,
                    "new_count": len(s.new_rows),
                    "duplicate_count": len(s.duplicate_rows),
                    "conflict_count": len(s.conflicts),
                    "history_duplicate_count": len(s.history_duplicates),
                    "source_duplicate_count": len(s.source_duplicates),
                    "backfill_count": len(s.backfill_rows),
                    "content_hash": s.content_hash,
                }
                for s in plan.sheets
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(plan.summary_text())
    return 1 if plan.has_conflicts else 0


def _run_browser_probe(
    url: str,
    baseline: Optional[Path],
    source: Optional[Path],
    export_dir: Optional[Path],
    login_timeout: float,
    out_json: Optional[Path],
) -> int:
    validate_doc_url(url)
    expected_map: Dict[str, Tuple[int, SinterRow, int]] = {}
    if baseline is not None:
        remote_map = load_remote_baseline_workbook(baseline)
        plan = build_sync_plan_from_files(baseline, source) if source is not None else None
        plan_by_key = {s.key: s for s in plan.sheets} if plan is not None else {}
        for mapping in SHEET_MAPPINGS:
            rows, last_row = remote_map[mapping.key]
            if rows:
                empty_count = len(plan_by_key[mapping.key].new_rows) if mapping.key in plan_by_key else 5
                expected_map[mapping.target_sheet] = (last_row, rows[-1], max(empty_count, 1))

    # 仅在 --probe 模式下延迟导入 Playwright 模块
    from agent.yongfeng.sheet_sync.browser import open_tencent_docs_page
    from agent.yongfeng.sheet_sync.reader import probe_document

    with open_tencent_docs_page(
        url,
        headless=False,
        login_timeout_s=login_timeout,
        on_login_wait=lambda msg: print(msg, flush=True),
    ) as page:
        report = probe_document(
            page,
            doc_url=url,
            expected_last_rows=expected_map,
            export_dir=export_dir,
        )

    text = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(text, encoding="utf-8")
    print(text)
    return 0 if report.ok else 2


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="永锋烧结矿腾讯文档 Phase 1/2 离线核对与只读探路工具")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline-check", action="store_true", help="纯离线跑 Phase 1 对比计划（不启浏览器）")
    mode.add_argument("--probe", action="store_true", help="启动 Edge 对正式文档执行只读探路（不写入）")

    parser.add_argument("--url", default=DOC_URL, help="腾讯文档正式链接（受白名单约束）")
    parser.add_argument("--baseline", type=Path, default=None, help="腾讯文档导出的基线 .xlsx 路径")
    parser.add_argument("--source", type=Path, default=None, help="BriefMe 生成的永锋烧结矿 .xlsx 路径")
    parser.add_argument("--export-dir", type=Path, default=None, help="只读探路时尝试导出 .xlsx 的临时目录")
    parser.add_argument("--login-timeout", type=float, default=180.0, help="等待扫码登录超时（秒）")
    parser.add_argument("--json", action="store_true", help="离线核对以 JSON 输出")
    parser.add_argument("--out-json", type=Path, default=None, help="将探路报告保存为 JSON 文件")

    args = parser.parse_args(argv)
    if args.offline_check:
        if args.baseline is None or args.source is None:
            parser.error("--offline-check 需要同时指定 --baseline 和 --source")
        return _run_offline_check(args.baseline, args.source, as_json=args.json)

    return _run_browser_probe(
        url=args.url,
        baseline=args.baseline,
        source=args.source,
        export_dir=args.export_dir,
        login_timeout=args.login_timeout,
        out_json=args.out_json,
    )


if __name__ == "__main__":
    raise SystemExit(main())
