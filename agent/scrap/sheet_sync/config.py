import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from config.settings import settings
from agent.yongfeng.sheet_sync.config import get_profile_dir

INLET_SHEET = "每日项目群发送表格"
OUTLET_SHEET = "10月份统计表格镔鑫格式"
EXPECTED_TABS = frozenset({INLET_SHEET, OUTLET_SHEET})
LOCAL_TO_REMOTE = tuple(i for i in range(23) if i not in (12, 18))
TYPES = ("精炉料一", "精炉料二", "精炉料三", "重废")
CAPTURE_SPECS = ("01_全量", "02_精炉料一", "03_精炉料二", "04_精炉料三", "05_重废")
DOC_ID = settings.scrap.sheet_id
DOC_URL = f"https://docs.qq.com/sheet/{DOC_ID}?tab=iedyun"


def validate_doc_id(doc_id: str) -> str:
    forbidden = {settings.yongfeng.sheet_id, os.getenv("YONGFENG_SHEET_ID", "").strip()}
    if (not doc_id or doc_id != DOC_ID or not re.fullmatch("[a-zA-Z0-9_-]+", doc_id)
            or doc_id.casefold() in {s.casefold() for s in forbidden}):
        raise ValueError("拒绝访问，请核对独立的 BINXIN_SCRAP_SHEET_ID 白名单")
    return doc_id


def validate_doc_url(url: str) -> str:
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc.lower() != "docs.qq.com"
            or parts.path != f"/sheet/{DOC_ID}" or re.search(r"[\s\x00-\x1f]", url)):
        raise ValueError("非法镔鑫腾讯文档地址")
    return validate_doc_id(DOC_ID)


def sync_root() -> Path:
    profile = get_profile_dir()
    root = (profile.parents[1] / "sheet_sync" / validate_doc_id(DOC_ID)).resolve()
    if (root.is_relative_to(profile.resolve()) or root.is_relative_to(profile.parent.resolve())
            or root.is_relative_to(Path(__file__).resolve().parents[3])
            or root.parent != profile.parents[1].resolve() / "sheet_sync"):
        raise ValueError("同步目录与项目或浏览器配置目录冲突")
    return root
