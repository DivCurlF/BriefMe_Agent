"""腾讯文档独立 Edge 持久化会话管理（Phase 2 只读探路用）。

- 绝不复用用友登录态或用户日常 Edge 配置目录；
- 强制校验文档白名单，禁止打开非正式文档；
- 同配置目录单实例文件锁，防止并发冲突。
"""
from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from .config import DOC_URL, get_profile_dir, validate_doc_url

logger = logging.getLogger(__name__)

_LOCK_FILE_NAME = ".briefme_tencent_docs.lock"

# 腾讯文档未登录或登录弹窗特征选择器
_LOGIN_SELECTORS = (
    "button:has-text('登录')",
    "a:has-text('登录')",
    ".login-btn",
    "#login-btn",
    "iframe[src*='login']",
    "iframe[src*='xui.ptlogin2']",
    "text=扫码登录",
    "text=微信登录",
    "text=QQ登录",
)

# 腾讯文档表格主界面就绪特征选择器（优先等底部工作表标签栏挂载完成）
_SHEET_READY_SELECTORS = (
    ".docs-tab-bar .tab-bar-item",
    ".sheet-tab-bar",
    "[class*='sheet-tab']",
    "input.bar-label",
    "[class*='formula-bar']",
    "canvas",
)


class ProfileLockError(RuntimeError):
    """同一 Edge 持久化目录已被其他进程占用。"""


class LoginTimeoutError(TimeoutError):
    """等待用户完成腾讯文档扫码登录超时。"""


@contextmanager
def acquire_profile_lock(profile_dir: Path) -> Iterator[Path]:
    """用随进程释放的系统锁保护 PID 标记，仅持锁者可替换或清理标记。"""
    profile_dir.mkdir(parents=True, exist_ok=True)
    marker = profile_dir / _LOCK_FILE_NAME
    # 保留 guard 文件，避免两个进程锁定不同的 inode。
    with (profile_dir / (_LOCK_FILE_NAME + ".guard")).open("a+b") as guard:
        try:
            if os.name == "nt":
                import msvcrt
                guard.seek(0)
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ProfileLockError("腾讯文档独立会话正在使用中") from exc
        marker.unlink(missing_ok=True)
        with marker.open("x", encoding="utf-8") as stream:
            stream.write(f"{os.getpid()}\n")
        try:
            yield marker
        finally:
            marker.unlink(missing_ok=True)


def is_login_required(page: Any) -> bool:
    """判断当前页面是否处于需要扫码/登录的状态。"""
    url = str(getattr(page, "url", "") or "").lower()
    if any(tok in url for tok in ("login", "ptlogin", "oauth", "passport")):
        return True
    if callable(getattr(page, "evaluate", None)):
        try:
            detected = page.evaluate("""() => {
                const isVis = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const st = getComputedStyle(el);
                    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
                };
                const css = [".login-btn", "#login-btn", "iframe[src*='login']", "iframe[src*='xui.ptlogin2']"];
                for (const sel of css) {
                    const el = document.querySelector(sel);
                    if (el && isVis(el)) return true;
                }
                for (const el of document.querySelectorAll('button, a')) {
                    if ((el.innerText || '').includes('登录') && isVis(el)) return true;
                }
                const bodyText = document.body ? (document.body.innerText || '') : '';
                if (/扫码登录|微信登录|QQ登录/.test(bodyText)) {
                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                    let node;
                    while ((node = walker.nextNode())) {
                        if (/扫码登录|微信登录|QQ登录/.test(node.nodeValue || '') && isVis(node.parentElement)) {
                            return true;
                        }
                    }
                }
                return false;
            }""")
            if isinstance(detected, bool):
                return detected
        except Exception:
            pass
    for sel in _LOGIN_SELECTORS:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return True
        except Exception:
            continue
    return False


def is_sheet_canvas_ready(page: Any) -> bool:
    """判断腾讯文档表格工作区是否已渲染就绪（需底部标签栏与名称框/公式栏就绪）。"""
    if is_login_required(page):
        return False
    # 实网腾讯文档优先确认底部标签栏、名称框、公式栏与交互工具栏同时可见，避免骨架屏阶段提前操作
    try:
        tab_loc = page.locator(".docs-tab-bar .tab-bar-item")
        box_loc = page.locator("input.bar-label")
        fb_loc = page.locator("#alloy-simple-text-editor")
        tb_loc = page.locator("#toolbar-button-toolbar-insert-group")
        if (
            tab_loc.count() > 0
            and tab_loc.first.is_visible()
            and box_loc.count() > 0
            and box_loc.first.is_visible()
            and fb_loc.count() > 0
            and fb_loc.first.is_visible()
            and tb_loc.count() > 0
            and tb_loc.first.is_visible()
        ):
            return True
    except Exception:
        pass
    # 兼容单测 Mock 页面：无实网组合控件时回退到单选择器探测
    has_real_shell = False
    try:
        has_real_shell = page.locator(".docs-tab-bar").count() > 0
    except Exception:
        pass
    if has_real_shell:
        return False
    for sel in _SHEET_READY_SELECTORS:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return True
        except Exception:
            continue
    return False


def wait_for_sheet_ready(
    page: Any,
    *,
    timeout_s: float = 180.0,
    poll_interval_s: float = 0.3,
    on_login_wait: Optional[Callable[[str], None]] = None,
) -> bool:
    """等待表格加载完成；如检测到未登录则提示用户扫码并持续等待直到超时。"""
    deadline = time.monotonic() + timeout_s
    notified = False
    while time.monotonic() < deadline:
        if is_sheet_canvas_ready(page):
            return True
        if is_login_required(page) and not notified:
            notified = True
            msg = "检测到腾讯文档尚未登录，请在弹出的 Edge 窗口中完成微信/QQ 扫码登录…"
            logger.info(msg)
            if on_login_wait is not None:
                on_login_wait(msg)
        time.sleep(poll_interval_s)
    raise LoginTimeoutError(f"等待腾讯文档登录或页面加载超时（{timeout_s:.0f}s）")


@contextmanager
def open_tencent_docs_page(
    url: str = DOC_URL,
    *,
    profile_dir: Optional[Path] = None,
    validate_url: Callable[[str], str] = validate_doc_url,
    headless: bool = False,
    login_timeout_s: float = 180.0,
    on_login_wait: Optional[Callable[[str], None]] = None,
) -> Iterator[Any]:
    """打开白名单校验通过的腾讯文档页面，返回已就绪的 Playwright Page。"""
    doc_id = validate_url(url)
    target_profile = Path(profile_dir) if profile_dir is not None else get_profile_dir()
    if target_profile.resolve().is_relative_to(Path(__file__).resolve().parents[3]):
        raise ValueError("浏览器会话目录不得位于项目内")

    from playwright.sync_api import sync_playwright

    with acquire_profile_lock(target_profile):
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                user_data_dir=str(target_profile),
                channel="msedge",
                headless=headless,
                accept_downloads=True,
            )
            try:
                if validate_url is validate_doc_url:
                    try:
                        context.grant_permissions(
                            ["clipboard-read", "clipboard-write"],
                            origin="https://docs.qq.com",
                        )
                    except Exception as exc:
                        logger.warning("授予 docs.qq.com 剪贴板权限失败（将继续尝试）: %s", exc)

                def guard_sheet_navigation(route):
                    request = route.request
                    if request.is_navigation_request() and "/sheet/" in request.url:
                        try:
                            if validate_url(request.url) != doc_id:
                                raise ValueError("文档已切换")
                        except ValueError:
                            route.abort()
                            return
                    route.continue_()

                from .bulk import INIT
                context.add_init_script(script=f"({INIT})()")
                context.route("**/sheet/**", guard_sheet_navigation)
                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(30000)
                logger.info("打开腾讯文档正式表 doc_id=%s", doc_id)
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                wait_for_sheet_ready(
                    page,
                    timeout_s=login_timeout_s,
                    on_login_wait=on_login_wait,
                )
                if validate_url(page.url) != doc_id:
                    raise ValueError("文档已切换")
                yield page
            finally:
                context.close()
