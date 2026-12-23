"""UI 会话、进度与结果的离线回归。"""
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import browser, config, progress, session_pool, speed, ui_bridge as ui


@pytest.fixture
def edge(monkeypatch):
    events = []
    ready = Mock()
    closed = threading.Event()

    @contextmanager
    def opener(url):
        events.append(("open", threading.get_ident()))
        try:
            yield SimpleNamespace(url=url, is_closed=lambda: False)
        finally:
            events.append(("close", threading.get_ident()))
            closed.set()

    monkeypatch.setattr(browser, "wait_for_sheet_ready", ready)
    owner = session_pool.BrowserSession(idle=10)
    yield SimpleNamespace(pool=owner, opener=opener, events=events, closed=closed, ready=ready)
    owner.close()


def test_reuse_only_valid_page_in_same_worker_and_propagate_progress(edge):
    def visit(page):
        edge.events.append(("visit", threading.get_ident()))
        return page

    progress_sink = Mock()
    token = speed.events.set(progress_sink)
    try:
        page = edge.pool.execute(edge.opener, visit, keep=lambda _: True)
        assert edge.pool.execute(edge.opener, visit) is page
    finally:
        speed.events.reset(token)
    assert [op for op, _ in edge.events] == ["open", "visit", "visit", "close"]
    assert len({ident for _, ident in edge.events}) == 1
    assert edge.events[0][1] != threading.get_ident()
    assert progress_sink.call_count == 2
    edge.ready.assert_called_once_with(page, timeout_s=4)


@pytest.mark.parametrize("failure", ["closed", "foreign", "timeout"])
def test_invalid_page_is_discarded_before_second_job(edge, failure):
    page = edge.pool.execute(edge.opener, lambda p: p, keep=lambda _: True)
    if failure == "closed":
        page.is_closed = lambda: True
    elif failure == "foreign":
        page.url = "https://invalid.example/sheet/another"
    else:
        edge.ready.side_effect = browser.LoginTimeoutError()
    fresh = edge.pool.execute(edge.opener, lambda p: p)
    assert fresh is not page and fresh.url == config.DOC_URL
    assert [op for op, _ in edge.events] == ["open", "close"] * 2


def test_busy_and_idle_close(edge):
    def visit(page):
        with pytest.raises(browser.ProfileLockError):
            edge.pool.execute(edge.opener, Mock())

    edge.pool.idle = .05
    edge.pool.execute(edge.opener, visit, keep=lambda _: True)
    assert edge.closed.wait(timeout=2)
    assert len(edge.events) == 2


def test_failure_releases_browser_without_retry(edge):
    failure = Mock(side_effect=RuntimeError("不重放"))
    with pytest.raises(RuntimeError, match="不重放"):
        edge.pool.execute(edge.opener, failure)
    failure.assert_called_once()
    assert edge.closed.is_set()


@pytest.mark.parametrize("stale_reference", [False, True])
def test_reopen_after_close(edge, stale_reference):
    pool = edge.pool
    pool.execute(edge.opener, lambda _: None)
    old, jobs = pool.thread, pool.jobs
    pool.close()
    assert pool.thread is None and not old.is_alive()
    if stale_reference:
        pool.thread = old
    assert pool.execute(edge.opener, lambda _: "new") == "new"
    assert pool.thread is not old and pool.jobs is not jobs


def test_cancel_closes_only_current_window_and_keeps_worker_available(edge):
    first = edge.pool.execute(edge.opener, lambda page: page, keep=lambda _: True)
    edge.pool.release_idle()
    assert edge.closed.wait(timeout=2)
    assert edge.pool.execute(edge.opener, lambda page: page) is not first
    assert [label for label, _ in edge.events] == ["open", "close"] * 2


def test_result_and_progress_escape_text():
    ticket = {"path": "sample.xlsx", "report": {"status": "verified", "checkpoint": "<test>"}}
    register = Mock(return_value="safe")
    card = ui.result_card(ticket, register)
    register.assert_called_once_with("sample.xlsx")
    assert 'data-briefme-file-token="safe"' in card
    assert "查看同步记录" in card and "打开腾讯文档" in card
    assert "&lt;test&gt;" in card and "<test>" not in card
    assert ui.result_card({}, register) == ""
    card = progress.progress_card("<tag>", "副表", 82, True)
    assert 'class="current">副表' in card and "01:22" in card and "等待选择" in card
    assert "&lt;tag&gt;" in card


def test_absent_backup_does_not_open_window(monkeypatch, tmp_path):
    launch = Mock(side_effect=AssertionError("不应打开浏览器"))
    monkeypatch.setattr(ui, "open_tencent_docs_page", launch)
    monkeypatch.setattr(config, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    text, ticket = ui._recover("restore")
    assert ticket is None and "还没有" in text
    launch.assert_not_called()
