"""界面短时保留已检查的独立 Edge。所有 Playwright 操作都归同一个线程。"""
from __future__ import annotations

import atexit
import logging
import threading
import time
from concurrent.futures import Future
from contextlib import ExitStack
from contextvars import copy_context
from queue import Empty, Queue

from . import browser, config, speed

logger = logging.getLogger(__name__)
_RELEASE = object()


class BrowserSession:
    def __init__(self, idle=config.CONFIRM_IDLE_SECONDS):
        self.idle = idle
        self.lock = threading.Lock()
        self.jobs = Queue()
        self.thread = None

    def execute(self, opener, callback, *, keep=lambda result: False, target=None):
        if not self.lock.acquire(blocking=False):
            raise browser.ProfileLockError("腾讯文档正在处理另一项任务")
        try:
            if self.thread is None or not self.thread.is_alive():
                self.jobs = Queue()
                self.thread = threading.Thread(target=self._worker, daemon=True, name="sinter-edge")
                self.thread.start()
            result = Future()
            self.jobs.put((copy_context(), opener, callback, keep, target, result))
            return result.result()
        finally:
            self.lock.release()

    def close(self):
        with self.lock:
            if self.thread is not None:
                self.jobs.put(None)
                self.thread.join(timeout=3)
                self.thread = None

    def release_idle(self):
        """在拥有 Playwright 的线程上关窗，保留工作线程供下一项任务使用。"""
        with self.lock:
            if self.thread and self.thread.is_alive():
                self.jobs.put(_RELEASE)

    def _worker(self):
        stack = ExitStack()
        page = owner = None

        def release():
            nonlocal page, owner
            page = owner = None
            try:
                stack.close()
            except Exception:
                logger.exception("关闭独立 Edge 时发生异常")

        def invoke(opener, callback, keep, target):
            nonlocal page, owner
            start = time.monotonic()
            doc_id, url, validate = (config.DOC_ID, config.DOC_URL, config.validate_doc_url) if target is None else target
            if validate(url) != doc_id:
                raise ValueError("目标文档 ID 与网址不一致")
            identity = (opener, doc_id, validate)
            if page is not None:
                try:
                    if owner != identity or page.is_closed() or validate(page.url) != doc_id:
                        release()
                    else:
                        browser.wait_for_sheet_ready(page, timeout_s=4)
                except Exception:
                    release()
            reused = page is not None
            if page is None:
                speed.progress("正在打开独立 Edge 窗口，如需登录请扫码")
                options = {} if target is None else {"validate_url": validate}
                page = stack.enter_context(opener(url=url, **options))
                owner = identity
            else:
                speed.progress("已连接刚才的 Edge 窗口，正在重新核对文档")
            if validate(page.url) != doc_id:
                raise ValueError("打开的文档与目标不一致")
            connection = speed.connection.set(dict(browser_seconds=round(time.monotonic() - start, 3),
                                                   browser_reused=reused))
            try:
                value = callback(page)
            finally:
                speed.connection.reset(connection)
            if not keep(value) or not callable(getattr(page, "is_closed", None)):
                release()
            return value

        while True:
            try:
                job = self.jobs.get(timeout=self.idle if page is not None else None)
            except Empty:
                release()
                continue
            if job is None:
                release()
                return
            if job is _RELEASE:
                release()
                continue
            context, opener, callback, keep, target, future = job
            try:
                future.set_result(context.run(invoke, opener, callback, keep, target))
            except BaseException as exc:
                release()
                future.set_exception(exc)
            finally:
                # 空闲期间不持有聊天历史和回调闭包。
                del job, context, opener, callback, keep, target, future


session = BrowserSession()
atexit.register(session.close)
