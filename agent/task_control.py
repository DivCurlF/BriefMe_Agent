"""单次任务的协作式取消；不保存跨会话业务状态。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import threading
from typing import Iterator, Optional


class TaskCancelled(RuntimeError):
    """用户请求停止后，在下一个安全检查点终止任务。"""


_CANCEL_EVENT: ContextVar[Optional[threading.Event]] = ContextVar(
    "briefme_cancel_event", default=None
)


@contextmanager
def cancellation_scope(event: threading.Event) -> Iterator[None]:
    token = _CANCEL_EVENT.set(event)
    try:
        check_cancelled()
        yield
    finally:
        _CANCEL_EVENT.reset(token)


def check_cancelled() -> None:
    event = _CANCEL_EVENT.get()
    if event is not None and event.is_set():
        raise TaskCancelled("任务已由用户停止")


def current_cancel_event() -> Optional[threading.Event]:
    return _CANCEL_EVENT.get()
