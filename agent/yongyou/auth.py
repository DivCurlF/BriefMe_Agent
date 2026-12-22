"""Playwright 登录与 storage_state 缓存。"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import BrowserContext, Page

logger = logging.getLogger(__name__)

USER_SELECTOR = '#admin_id'
PASS_SELECTOR = '#admin_pass'
SUBMIT_SELECTOR = 'button:has-text("登录")'

_ERROR_SELECTORS = (
    ".ant-message-error",
    ".ant-notification-notice-error",
    ".el-message--error",
    ".ant-form-item-explain-error",
    "[role='alert']",
)
_ERROR_KEYWORDS = (
    "密码错误",
    "用户名或密码",
    "账号或密码",
    "账号不存在",
    "用户不存在",
    "密码已过期",
    "密码过期",
    "登录失败",
    "账户被锁定",
    "账号被锁定",
    "认证失败",
)


class YongyouAuthError(RuntimeError):
    """用友系统登录认证失败（账号密码错误或已过期）。"""


def _extract_login_error(page: Page) -> str:
    """从用友登录页抓取可见的错误提示文案（toast/alert）。"""
    for sel in _ERROR_SELECTORS:
        try:
            nodes = page.query_selector_all(sel)
            for node in nodes:
                if not node.is_visible():
                    continue
                txt = (node.inner_text() or "").strip()
                if txt:
                    return txt[:160]
        except Exception:
            continue
    try:
        body = page.inner_text("body")[:800]
        for line in body.splitlines():
            line_s = line.strip()
            if line_s and any(kw in line_s for kw in _ERROR_KEYWORDS):
                return line_s[:160]
    except Exception:
        pass
    return ""


def _dump_page_info(page: Page, label: str = ""):
    logger.info("=== DEBUG PAGE: %s ===", label)
    logger.info("  URL: %s", page.url)
    try:
        body = page.inner_text('body')[:300]
        logger.info("  body (300): %s", body)
    except Exception:
        pass


def _try_fill_login_form(page: Page, username: str, password: str) -> bool:
    for attempt in range(2):
        user_input = page.query_selector(USER_SELECTOR)
        pass_input = page.query_selector(PASS_SELECTOR)

        if not user_input or not pass_input:
            logger.warning("未找到登录表单 (#admin_id=%s, #admin_pass=%s)",
                           bool(user_input), bool(pass_input))
            return False

        if not user_input.is_visible() or not pass_input.is_visible():
            logger.warning("登录表单不可见")
            return False

        try:
            user_loc = page.locator(USER_SELECTOR).first
            pass_loc = page.locator(PASS_SELECTOR).first
            logger.info("填写账号: %s", username)
            user_loc.click(timeout=5000)
            time.sleep(0.3)
            user_loc.fill('', timeout=5000)
            user_loc.press_sequentially(username, delay=60)

            logger.info("填写密码")
            pass_loc.click(timeout=5000)
            time.sleep(0.3)
            pass_loc.fill('', timeout=5000)
            pass_loc.press_sequentially(password, delay=60)

            btn_loc = page.locator(SUBMIT_SELECTOR).first
            if btn_loc.count() > 0 and btn_loc.is_visible():
                btn_loc.click(timeout=5000)
                logger.info("已点击登录按钮")
                return True

            logger.info("未找到登录按钮，按 Enter 提交...")
            pass_loc.press("Enter")
            return True
        except Exception as exc:
            if attempt == 0:
                logger.warning("填写登录表单时页面重绘，1 秒后重试: %s", exc)
                time.sleep(1.0)
                continue
            raise
    return False


_AUTH_KEYWORDS = (
    "今日作业",
    "进场车次",
    "判级车次",
    "废钢重量",
    "历史作业",
    "我的常用",
    "扣杂率",
    "历史数据",
    "车牌号",
    "智能级别",
    "人工级别",
    "智能扣杂",
)
_RECORD_READY_SELECTORS = (
    "#fromDate",
    "#toDate",
    ".wui-table",
    ".wui-table-thead-th",
)


def _clear_storage_state(storage_state_file: Optional[Path]) -> None:
    if storage_state_file is not None and storage_state_file.exists():
        try:
            storage_state_file.unlink()
        except OSError:
            pass


def _clear_browser_session(context: BrowserContext, page: Page) -> None:
    try:
        context.clear_cookies()
    except Exception:
        pass
    try:
        page.evaluate(
            "() => { try { window.localStorage.clear(); window.sessionStorage.clear(); } catch (e) {} }"
        )
    except Exception:
        pass


def _is_login_page(page: Page) -> bool:
    try:
        body = (page.inner_text('body') or '')[:500]
        dashboard_keywords = ['今日作业', '进场车次', '判级车次', '废钢重量',
                              '历史作业', '我的常用', '扣杂率']
        if any(kw in body for kw in dashboard_keywords):
            return False
    except Exception:
        pass

    url_now = (page.url or "").lower()
    if "login" in url_now:
        return True

    try:
        if page.locator('#admin_id').count() > 0 and page.locator('#admin_pass').count() > 0:
            return True
    except Exception:
        pass

    return False


def _is_authenticated_page(page: Page) -> bool:
    """正向校验页面已渲染出真实业务内容，避免 SPA 空白加载页被误判为已登录。"""
    url_now = (page.url or "").lower()
    if "login" in url_now:
        return False
    try:
        if page.locator(USER_SELECTOR).count() > 0 and page.locator(PASS_SELECTOR).count() > 0:
            return False
    except Exception:
        pass

    for sel in _RECORD_READY_SELECTORS:
        try:
            if page.query_selector(sel) is not None:
                return True
        except Exception:
            continue

    try:
        body = (page.inner_text("body") or "").strip()[:800]
    except Exception:
        body = ""
    if not body:
        return False
    return any(kw in body for kw in _AUTH_KEYWORDS)


def _wait_auth_state(page: Page, timeout: float = 25.0) -> str:
    """轮询等待 SPA 完成路由/鉴权判定，返回 'authenticated' / 'login' / 'unknown'。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _is_authenticated_page(page):
            return "authenticated"
        if _is_login_page(page):
            return "login"
        time.sleep(0.5)
    if _is_authenticated_page(page):
        return "authenticated"
    if _is_login_page(page):
        return "login"
    return "unknown"


def _has_record_filter(page: Page) -> bool:
    try:
        return page.query_selector("#fromDate") is not None
    except Exception:
        return False


def _wait_for_login_form(page: Page, timeout: float = 60.0):
    logger.info("等待登录表单渲染 (最多 %.0fs)...", timeout)
    deadline = time.time() + timeout
    while time.time() < deadline:
        user_el = page.query_selector('#admin_id')
        pass_el = page.query_selector('#admin_pass')
        if user_el and pass_el:
            if user_el.is_visible() and pass_el.is_visible():
                logger.info("登录表单已就绪 (%s)", time.strftime("%H:%M:%S"))
                return True
            logger.debug("表单 DOM 存在但不可见，继续等待...")
        else:
            all_inputs = page.query_selector_all('input')
            if all_inputs:
                logger.debug("页面有 %d 个 input，但不是 #admin_id / #admin_pass", len(all_inputs))
        time.sleep(2)

    logger.warning("等待登录表单超时 (%.0fs)", timeout)
    return False


def _open_login_page(page: Page, login_url: str, timeout_s: float) -> None:
    """可靠打开用友登录页：同文档 hash 切换先经 about:blank 重置，并使用 commit 等待避免 domcontentloaded 卡死。"""
    cur_base = (page.url or "").split("#", 1)[0]
    target_base = login_url.split("#", 1)[0]
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        if attempt > 0 or (cur_base and cur_base == target_base):
            try:
                page.goto("about:blank", wait_until="commit", timeout=5000)
            except Exception:
                pass
        try:
            page.goto(login_url, wait_until="commit", timeout=int(max(5.0, timeout_s) * 1000))
            return
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                logger.warning("打开用友登录页超时/失败，1 秒后重试一次: %s", exc)
                time.sleep(1.0)
                continue
            raise
    if last_exc is not None:
        raise last_exc


def ensure_logged_in(
    context: BrowserContext,
    page: Page,
    username: str,
    password: str,
    record_url: str,
    base_url: str,
    storage_state_file: Optional[Path] = None,
    *,
    force_fresh_login: bool = False,
    timeout: Optional[float] = None,
) -> None:
    login_url = f"{base_url}/imp-ib-iv-igs-fe/ibd/igs/scheme/#/login"
    total_deadline = (
        time.monotonic() + max(5.0, float(timeout))
        if timeout is not None
        else None
    )

    def _remaining(default_s: float) -> float:
        if total_deadline is None:
            return default_s
        rem = total_deadline - time.monotonic()
        if rem <= 0:
            raise RuntimeError(f"用友登录校验超时（超过 {float(timeout):.0f} 秒），请确认用友 VPN 连接正常。")
        return min(default_s, rem)

    # 若非强制重登且已有缓存会话，直达记录页并正向等待业务 DOM/文本就绪；
    # 绝不把 SPA 空白加载页误判为有效会话。
    if not force_fresh_login and storage_state_file is not None and storage_state_file.exists():
        logger.info("检测到本地用友会话缓存，先尝试直达记录页: %s", record_url)
        state = "unknown"
        try:
            page.goto(record_url, wait_until="commit", timeout=int(_remaining(30.0) * 1000))
            state = _wait_auth_state(page, timeout=_remaining(25.0))
        except Exception as exc:
            logger.warning("用友本地会话直达记录页异常，将清理缓存后重新登录: %s", exc)
            state = "error"
        if state == "authenticated":
            logger.info("用友本地会话仍有效，免重新登录")
            storage_state_file.parent.mkdir(parents=True, exist_ok=True)
            context.storage_state(path=str(storage_state_file))
            return
        logger.info("用友本地会话不可用（state=%s），清理缓存并转入重新登录流程", state)
        _clear_storage_state(storage_state_file)
        _clear_browser_session(context, page)

    if force_fresh_login:
        _clear_browser_session(context, page)

    already_on_login = (
        not force_fresh_login
        and "login" in (page.url or "").lower()
        and _wait_for_login_form(page, timeout=_remaining(3.0))
    )
    if not already_on_login:
        logger.info("打开登录页: %s", login_url)
        _open_login_page(page, login_url, _remaining(30.0))
        time.sleep(0.5)
    else:
        time.sleep(0.5)

    if not _wait_for_login_form(page, timeout=_remaining(30.0 if force_fresh_login else 45.0)):
        if force_fresh_login:
            _dump_page_info(page, "未渲染登录表单")
            raise RuntimeError("未能加载用友登录页面，请确认用友 VPN 连接正常。")
        logger.info("登录表单未出现，检查是否已有有效会话...")
        page.goto(record_url, wait_until="commit", timeout=int(_remaining(30.0) * 1000))
        state = _wait_auth_state(page, timeout=_remaining(20.0))
        if state == "authenticated":
            logger.info("确认无需登录 (已有有效会话)")
            if storage_state_file is not None:
                storage_state_file.parent.mkdir(parents=True, exist_ok=True)
                context.storage_state(path=str(storage_state_file))
            return
        if state == "login":
            _wait_for_login_form(page, timeout=_remaining(20.0))
        else:
            _dump_page_info(page, "用友页面未就绪")
            raise RuntimeError("用友页面加载超时，既未进入登录页也未进入业务页，请检查用友 VPN 连接。")

    logger.info("开始自动登录...")

    if not _try_fill_login_form(page, username, password):
        _dump_page_info(page, "填写失败")
        raise RuntimeError(
            "无法填写登录表单。请检查:\n"
            "  1. 登录页 DOM 是否变更 (查看上方 DEBUG)\n"
            "  2. 网络是否可达"
        )

    logger.info("等待登录跳转...")
    max_wait = _remaining(30.0 if force_fresh_login else 45.0)
    deadline = time.time() + max_wait
    while time.time() < deadline:
        time.sleep(1.0)
        if _is_authenticated_page(page):
            logger.info("登录成功！")
            break
        err_msg = _extract_login_error(page)
        if err_msg:
            _dump_page_info(page, f"登录报错: {err_msg}")
            _clear_storage_state(storage_state_file)
            raise YongyouAuthError(f"{err_msg}（请检查用友账号和密码）")
    else:
        _dump_page_info(page, "登录超时")
        _clear_storage_state(storage_state_file)
        if _is_login_page(page):
            raise YongyouAuthError("提交后仍在登录页，请检查用友账号和密码是否正确或已过期。")
        raise RuntimeError("用友登录后页面未正常渲染，请稍后重试或检查用友系统状态。")

    if storage_state_file is not None:
        storage_state_file.parent.mkdir(parents=True, exist_ok=True)
        context.storage_state(path=str(storage_state_file))
        logger.info("会话已缓存至 %s", storage_state_file)


def ensure_record_page_ready(
    *,
    context: BrowserContext,
    page: Page,
    username: str,
    password: str,
    record_url: str,
    base_url: str,
    storage_state_file: Optional[Path] = None,
    timeout: float = 25.0,
) -> None:
    """确保停留在用友历史数据记录页且 #fromDate 就绪；若被踢回登录页则自动重登一次。"""
    for attempt in range(2):
        need_goto = (
            attempt > 0
            or "#/record" not in (page.url or "").lower()
            or not _has_record_filter(page)
        )
        if need_goto:
            page.goto(record_url, wait_until="commit", timeout=30000)

        deadline = time.time() + timeout
        kicked_to_login = False
        while time.time() < deadline:
            if _has_record_filter(page) and not _is_login_page(page):
                return
            if _is_login_page(page):
                kicked_to_login = True
                break
            time.sleep(0.5)

        if _has_record_filter(page) and not _is_login_page(page):
            return

        if kicked_to_login or _is_login_page(page):
            if attempt == 0:
                logger.warning("进入用友记录页时会话失效被跳转至登录页，清除缓存并自动重新登录")
                _clear_storage_state(storage_state_file)
                ensure_logged_in(
                    context=context,
                    page=page,
                    username=username,
                    password=password,
                    record_url=record_url,
                    base_url=base_url,
                    storage_state_file=storage_state_file,
                    force_fresh_login=True,
                )
                continue
            _clear_storage_state(storage_state_file)
            raise YongyouAuthError("用友重新登录后仍被跳转回登录页，请检查账号密码或访问权限。")

        if attempt == 0:
            logger.warning("用友历史记录页未加载出 #fromDate，尝试重新打开一次: %s", page.url)
            continue

        _dump_page_info(page, "记录页未就绪")
        raise RuntimeError(
            f"用友历史记录页未就绪（未找到日期筛选控件 #fromDate，当前地址：{page.url}）"
        )
