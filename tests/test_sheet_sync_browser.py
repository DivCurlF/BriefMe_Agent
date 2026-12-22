"""Phase 2 单元测试：独立 Edge 会话锁、白名单校验与登录等待状态机。"""
from __future__ import annotations

from pathlib import Path

import pytest

from agent.yongfeng.sheet_sync.browser import (
    LoginTimeoutError,
    ProfileLockError,
    acquire_profile_lock,
    is_login_required,
    open_tencent_docs_page,
    wait_for_sheet_ready,
)
from agent.yongfeng.sheet_sync.config import get_profile_dir


class _FakeLocator:
    def __init__(self, visible: bool):
        self._visible = visible

    def count(self) -> int:
        return 1 if self._visible else 0

    @property
    def first(self):
        return self

    def is_visible(self) -> bool:
        return self._visible


class _FakePage:
    def __init__(self, url: str, visible_selectors: set[str]):
        self.url = url
        self.visible_selectors = visible_selectors

    def locator(self, selector: str):
        return _FakeLocator(selector in self.visible_selectors)


def test_profile_dir_is_outside_repo(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("BRIEFME_TENCENT_DOCS_PROFILE_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    p = get_profile_dir()
    assert p == tmp_path / "BriefMe" / "profiles" / "tencent_docs"


def test_profile_lock_prevents_concurrent_access_and_recovers_stale(tmp_path: Path):
    profile = tmp_path / "profile"
    with acquire_profile_lock(profile) as lock_path:
        assert lock_path.exists()
        with pytest.raises(ProfileLockError):
            with acquire_profile_lock(profile):
                pass
        assert lock_path.is_file()
        with pytest.raises(ProfileLockError):
            with acquire_profile_lock(profile):
                pytest.fail("竞争者误删锁")
    assert not lock_path.exists()

    # 模拟残留的无效 PID 锁文件应自动回收
    stale_lock = profile / ".briefme_tencent_docs.lock"
    stale_lock.write_text("99999999\n0\n", encoding="utf-8")
    with acquire_profile_lock(profile) as lock_path:
        assert lock_path.exists()


def test_open_tencent_docs_page_rejects_non_whitelist_before_playwright(tmp_path: Path):
    with pytest.raises(ValueError):
        with open_tencent_docs_page(
            "https://docs.qq.com/sheet/NOT_ALLOWED_DOC",
            profile_dir=tmp_path,
        ):
            pass


def test_wait_for_sheet_ready_handles_login_then_ready(monkeypatch):
    page = _FakePage("https://docs.qq.com/sheet/DOfflineSheetFixture", {"text=扫码登录"})
    assert is_login_required(page) is True

    calls = {"n": 0}
    notices: list[str] = []

    def fake_sleep(_sec: float):
        calls["n"] += 1
        if calls["n"] >= 2:
            page.visible_selectors = {"canvas"}

    monkeypatch.setattr("agent.yongfeng.sheet_sync.browser.time.sleep", fake_sleep)
    assert wait_for_sheet_ready(page, timeout_s=10.0, poll_interval_s=0.1, on_login_wait=notices.append) is True
    assert len(notices) == 1


def test_wait_for_sheet_ready_times_out(monkeypatch):
    page = _FakePage("https://docs.qq.com/login", {"text=扫码登录"})
    monkeypatch.setattr("agent.yongfeng.sheet_sync.browser.time.sleep", lambda _s: None)
    with pytest.raises(LoginTimeoutError):
        wait_for_sheet_ready(page, timeout_s=0.0, poll_interval_s=0.0)
