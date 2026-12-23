"""共用持久会话。每项业务单独绑定网址和标签校验。"""
from agent.yongfeng.sheet_sync.browser import open_tencent_docs_page
from agent.yongfeng.sheet_sync.capacity import detect_max_physical_row, ensure_row_capacity
from agent.yongfeng.sheet_sync.session_pool import BrowserSession, session
from .grid import Grid

__all__ = ["BrowserSession", "session", "open_tencent_docs_page", "Grid",
           "detect_max_physical_row", "ensure_row_capacity"]
