"""永锋烧结矿 CLI。仅操作固定正式文档，未传 --apply 时只读预演。"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.yongfeng.sheet_sync.browser import open_tencent_docs_page
from agent.yongfeng.sheet_sync.service import run_sync


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source", type=Path, help="永锋报表，测试扩容时可省略")
    parser.add_argument("--baseline", type=Path, help="仅用于末行定位提示")
    parser.add_argument("--apply", action="store_true", help="实际执行选定的操作")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--four-sheets", action="store_true", help="联动主表追加及两张当期副表整期替换")
    mode.add_argument("--pilot", action="store_true", help="仅验证 1# 来源首行")
    mode.add_argument("--repair-style", action="store_true", help="仅补齐已匹配明细的样式")
    mode.add_argument("--test-expand", type=int, metavar="N", help="仅预演在 1# 底部增加 1–100 行")
    parser.add_argument("--skip-existing", action="store_true", help="允许过滤已逐项核实的重复记录")
    parser.add_argument("--method", choices=("turbo", "auto", "paste", "cell"), default="turbo", help="极速模式使用系统剪贴板，失败即停。cell 为显式逐格处理")
    parser.add_argument("--batch-size", type=int, choices=range(1, 101), default=50, metavar="1..100")
    parser.add_argument("--export-verify", dest="use_export", action="store_true",
                        help="同步后也导出整表做二次快照验收（默认同步前导出 1 次完整备份，同步后实时回读核对）")
    parser.add_argument("--no-backup", dest="backup_before", action="store_false", default=None,
                        help="跳过同步前整表导出备份（纯免下载模式，无法使用续传与恢复）")
    parser.add_argument("--out-json", type=Path)
    parser.add_argument("--login-timeout", type=float, default=180.0)
    args = vars(parser.parse_args(argv))
    if args["test_expand"] is not None and args["apply"]:
        parser.error("正式表不允许执行测试扩容，请移除 --apply 仅预演")
    if args["test_expand"] is None and not args["source"]:
        parser.error("除测试扩容外必须指定 --source")
    if args["test_expand"] is not None and not 1 <= args["test_expand"] <= 100:
        parser.error("--test-expand 只允许 1–100 行")
    if (args["repair_style"] or args["test_expand"] is not None) and args["skip_existing"]:
        parser.error("修复与扩容模式不能使用 --skip-existing")
    timeout = args.pop("login_timeout")
    if not math.isfinite(timeout) or timeout <= 0:
        parser.error("登录等待时间必须为正数")
    for key in ("source", "baseline"):
        path = args[key]
        if path is not None and (path.suffix.lower() != ".xlsx" or not path.is_file()):
            parser.error(f"{key} 需要有效的本地 xlsx 文件")
    try:
        with open_tencent_docs_page(
            login_timeout_s=timeout, on_login_wait=lambda s: print(s, file=sys.stderr)
        ) as page:
            result = run_sync(page, **args)
    except Exception as exc:
        result = {"status": "failed", "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    success = {"preview", "unchanged", "verified", "pilot_verified", "style_repaired", "expanded"}
    return 0 if result["status"] in success else 2


if __name__ == "__main__":
    raise SystemExit(main())
