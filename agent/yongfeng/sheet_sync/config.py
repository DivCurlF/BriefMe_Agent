"""腾讯文档烧结矿同步配置与安全白名单。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple
from urllib.parse import urlparse

from config.settings import settings

DOC_ID = settings.yongfeng.sheet_id
ALLOWED_DOC_IDS = frozenset({DOC_ID}) if re.fullmatch(r"[A-Za-z0-9_-]+", DOC_ID) else frozenset()
DOC_URL = f"https://docs.qq.com/sheet/{DOC_ID}?tab=hsdg47" if ALLOWED_DOC_IDS else ""

ALLOWED_HOSTS = frozenset({"docs.qq.com"})

_DOC_PATH_RE = re.compile(r"/sheet/([A-Za-z0-9_-]+)/?")


@dataclass(frozen=True)
class SheetMapping:
    """BriefMe 源工作表与腾讯文档目标主表的固定映射。"""

    key: str
    source_sheet: str
    target_sheet: str


SHEET_MAPPINGS: Tuple[SheetMapping, ...] = (
    SheetMapping(
        key="cheng3_1",
        source_sheet="成3#烧结矿",
        target_sheet="永锋烧结矿统计表成3皮带_1#烧结",
    ),
    SheetMapping(
        key="203a_2",
        source_sheet="203#烧结矿",
        target_sheet="永锋烧结矿统计表203A皮带_2#烧结",
    ),
)

PERIOD_SHEETS = {m.key: m.target_sheet + "(副本)" for m in SHEET_MAPPINGS}
# 普通追加和维护入口不可改动副表。整期替换另有独立的精确授权。
READONLY_SHEETS = frozenset({"统计方法说明", *PERIOD_SHEETS.values()})

EXPECTED_COL_COUNT = 19
CONFIRM_IDLE_SECONDS = 120


def validate_doc_id(doc_id: str) -> str:
    """校验文档 ID 必须在本机白名单内。"""
    cleaned = str(doc_id or "").strip()
    if cleaned not in ALLOWED_DOC_IDS:
        raise ValueError(
            "拒绝访问非白名单腾讯文档，检查本机 YONGFENG_SHEET_ID 配置"
        )
    return cleaned


def validate_doc_url(url: str) -> str:
    """校验腾讯文档 URL 域名与文档 ID 白名单，返回合法 doc_id。"""
    raw = str(url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme != "https" or parsed.params or parsed.netloc.lower() not in ALLOWED_HOSTS:
        raise ValueError(f"非法的腾讯文档链接协议: {raw!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError(
            f"拒绝访问非白名单域名: {host!r}（仅允许 {', '.join(sorted(ALLOWED_HOSTS))}）"
        )
    m = _DOC_PATH_RE.fullmatch(parsed.path or "")
    if not m:
        raise ValueError(f"无法从链接解析腾讯文档表格 ID: {raw!r}")
    return validate_doc_id(m.group(1))


def sync_root(profile_dir: Path | None = None) -> Path:
    """按目标文档隔离备份、续传记录及尾行缓存，沿用原有登录会话。"""
    root = (profile_dir or get_profile_dir()).parents[1] / "sheet_sync"
    return root / (DOC_ID if ALLOWED_DOC_IDS else "_unconfigured")


def get_profile_dir() -> Path:
    """返回独立的 Edge 持久化配置目录（绝不放在项目目录内，也不复用用友会话）。"""
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "BriefMe" / "profiles" / "tencent_docs"
    return Path.home() / ".briefme" / "profiles" / "tencent_docs"
