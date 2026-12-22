"""顶部网络状态自动检测与「刷新状态」按钮动效回归测试（离线 mock）。"""
from __future__ import annotations

import threading
import time

import app as briefme_app


def _reset_status_state() -> None:
    with briefme_app._status_lock:
        briefme_app._status_cache["expires_at"] = 0.0
        briefme_app._status_cache["checks"] = {}
        briefme_app._status_future = None


def test_build_ui_initial_status_is_checking_without_network_probe(monkeypatch):
    _reset_status_state()
    calls = {"n": 0}

    def fake_probe():
        calls["n"] += 1
        return {
            "packing": True,
            "scrap": True,
            "shenglong": True,
            "yongyou": True,
        }

    monkeypatch.setattr(briefme_app, "_run_status_checks", fake_probe)
    demo = briefme_app.build_ui()

    assert calls["n"] == 0

    cfg = demo.get_config_file()

    status_comps = [
        c
        for c in cfg["components"]
        if c["type"] == "html" and "status-html" in str(c["props"].get("elem_classes"))
    ]
    assert len(status_comps) == 1
    status_comp = status_comps[0]
    assert "检测中" in str(status_comp["props"].get("value"))
    assert "已连接" not in str(status_comp["props"].get("value"))

    refresh_btns = [
        c
        for c in cfg["components"]
        if c["type"] == "button"
        and "status-refresh-btn" in str(c["props"].get("elem_classes"))
    ]
    assert len(refresh_btns) == 1
    refresh_btn_id = refresh_btns[0]["id"]
    status_id = status_comp["id"]

    # 页面初次进入与刷新都会触发绑定在 demo.load 的自动检测
    load_status_deps = [
        d
        for d in cfg["dependencies"]
        if any(t[1] == "load" for t in d["targets"]) and status_id in d["outputs"]
    ]
    assert len(load_status_deps) == 1
    load_dep = load_status_deps[0]
    assert load_dep["queue"] is False
    assert load_dep["show_progress"] == "minimal"
    assert load_dep["js"] == briefme_app.REFRESH_STATUS_JS

    # 页面加载时不应往对话框自动注入未发送过的回复或加载占位
    chatbot_ids = {c["id"] for c in cfg["components"] if c["type"] == "chatbot"}
    load_chatbot_deps = [
        d
        for d in cfg["dependencies"]
        if any(t[1] == "load" for t in d["targets"])
        and any(out_id in chatbot_ids for out_id in d["outputs"])
    ]
    assert load_chatbot_deps == []

    # 点击右上角「刷新状态」触发实测并开启非 hidden 的进度状态与前端动效 JS
    click_deps = [
        d
        for d in cfg["dependencies"]
        if any(t[0] == refresh_btn_id and t[1] == "click" for t in d["targets"])
    ]
    assert len(click_deps) == 1
    click_dep = click_deps[0]
    assert status_id in click_dep["outputs"]
    assert click_dep["queue"] is False
    assert click_dep["show_progress"] == "minimal"
    assert click_dep["js"] == briefme_app.REFRESH_STATUS_JS


def test_refresh_status_html_waits_and_forces_fresh_probe(monkeypatch):
    _reset_status_state()
    results = [
        {"packing": False, "scrap": False, "shenglong": True, "yongyou": False},
        {"packing": True, "scrap": True, "shenglong": True, "yongyou": True},
    ]
    calls = {"n": 0}

    def fake_probe():
        idx = min(calls["n"], len(results) - 1)
        calls["n"] += 1
        time.sleep(0.05)
        return dict(results[idx])

    monkeypatch.setattr(briefme_app, "_run_status_checks", fake_probe)

    html1 = briefme_app._refresh_status_html()
    assert calls["n"] == 1
    assert "检测中" not in html1
    assert "永锋 VPN<b>未连接</b>" in html1
    assert "盛隆 VPN<b>已连接</b>" in html1

    # 即使在 10s 缓存 TTL 内再次刷新网页或点击「刷新状态」，也必须强制重测
    html2 = briefme_app._refresh_status_html()
    assert calls["n"] == 2
    assert "永锋 VPN<b>已连接</b>" in html2
    assert "镔鑫 VPN<b>已连接</b>" in html2
    assert "用友 VPN<b>已连接</b>" in html2


def test_refresh_status_html_deduplicates_concurrent_inflight_probe(monkeypatch):
    _reset_status_state()
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def slow_probe():
        calls["n"] += 1
        started.set()
        release.wait(timeout=2.0)
        return {"packing": True, "scrap": False, "shenglong": False, "yongyou": True}

    monkeypatch.setattr(briefme_app, "_run_status_checks", slow_probe)

    outputs: list[str] = []
    t1 = threading.Thread(target=lambda: outputs.append(briefme_app._refresh_status_html()))
    t2 = threading.Thread(target=lambda: outputs.append(briefme_app._refresh_status_html()))
    t1.start()
    assert started.wait(timeout=1.0)
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert calls["n"] == 1
    assert len(outputs) == 2
    assert all("永锋 VPN<b>已连接</b>" in item for item in outputs)
    assert all("用友 VPN<b>已连接</b>" in item for item in outputs)


def test_refresh_status_html_handles_probe_exception_gracefully(monkeypatch):
    _reset_status_state()

    def boom():
        raise RuntimeError("probe boom")

    monkeypatch.setattr(briefme_app, "_run_status_checks", boom)
    html_out = briefme_app._refresh_status_html()
    assert "status-bar" in html_out
    assert "检测中" in html_out


def test_refresh_status_animation_css_and_js_present():
    css = briefme_app.CUSTOM_CSS
    assert ".ghost-btn.refresh-btn.status-refresh-btn.is-refreshing" in css
    assert ".ghost-btn.refresh-btn.status-refresh-btn.is-refreshing::before" in css
    assert (
        ".status-row:has(.status-html .html-container.pending)"
        " .ghost-btn.refresh-btn::before"
    ) in css
    assert "from { transform: rotate(0deg); }" in css
    assert "to { transform: rotate(360deg); }" in css

    js = briefme_app.REFRESH_STATUS_JS
    assert ".status-refresh-btn" in js
    assert "is-refreshing" in js
