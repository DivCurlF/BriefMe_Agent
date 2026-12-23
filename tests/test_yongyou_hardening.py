from hashlib import sha256
from unittest.mock import MagicMock, Mock

import pytest

from agent.yongyou import grade_lookup as lookup


@pytest.mark.parametrize("ext,mime", [("js", "application/javascript"), ("css", "text/css")])
def test_asset_cache_by_path_and_query(tmp_path, ext, mime):
    page = Mock()
    lookup._install_static_asset_cache(page, tmp_path)
    pattern, handle = page.route.call_args.args
    assert pattern == "**/imp-ib-iv-igs-fe/**"
    path = f"/imp-ib-iv-igs-fe/index.{ext}?version=1"
    full_url = "https://offline.invalid" + path
    route = Mock()
    route.request.method = "GET"
    route.request.url = full_url
    response = route.fetch.return_value
    response.status = 200
    response.headers = {"content-type": mime}
    response.body.return_value = b"bundle"
    handle(route)
    route.fulfill.assert_called_once_with(response=response)
    assert (tmp_path / sha256(full_url.encode()).hexdigest()).read_bytes() == b"bundle"
    handle(route)
    route.fetch.assert_called_once()
    route.fulfill.assert_called_with(body=b"bundle", content_type=mime)
    # 不同查询参数和不同源（origin）都不得复用缓存
    route.request.url += "2"
    handle(route)
    route.request.url = "https://other.invalid" + path
    handle(route)
    assert route.fetch.call_count == 3 and len(list(tmp_path.iterdir())) == 3


def test_asset_cache_skips_html_login_or_wrong_mime(tmp_path):
    page = Mock()
    lookup._install_static_asset_cache(page, tmp_path)
    handle = page.route.call_args.args[1]
    for name, headers, body in (
        ("app.js", {"content-type": "text/html; charset=utf-8"}, b"<!DOCTYPE html><html>login</html>"),
        ("app.js", {"content-type": "application/javascript"}, b"\xef\xbb\xbf<!DOCTYPE html><html>login</html>"),
        ("app.js", {}, b"console.log(1)"),
        ("app.js", {"content-type": "text/plain"}, b"console.log(1)"),
        ("app.js", {"content-type": "text/plain; name=app.js"}, b"console.log(1)"),
        ("app.css", {"content-type": "text/plain; name=app.css"}, b"body{}"),
    ):
        route = Mock()
        route.request.method = "GET"
        route.request.url = f"https://offline.invalid/imp-ib-iv-igs-fe/{name}"
        route.fetch.return_value.status = 200
        route.fetch.return_value.headers = headers
        route.fetch.return_value.body.return_value = body
        handle(route)
        route.fulfill.assert_called_once()
    assert not list(tmp_path.iterdir())


def test_apply_date_filter_requires_dom_change_when_meta_missing(monkeypatch):
    from agent.yongyou import page_actions as actions

    page = Mock(spec=["keyboard", "query_selector", "query_selector_all", "evaluate", "wait_for_selector"])
    monkeypatch.setattr(actions, "wait_spinner_gone", Mock())
    monkeypatch.setattr(actions, "_fill_date_inputs", Mock())
    monkeypatch.setattr(actions, "_click_search_button", Mock(return_value=True))
    monkeypatch.setattr(actions, "get_table_signature", Mock(return_value=("苏OLD1",)))
    monkeypatch.setattr(actions, "get_pagination_info", Mock(return_value={"present": False}))
    monkeypatch.setattr(actions.time, "sleep", Mock())
    captured = {}

    def fake_settle(_page, **kw):
        captured.update(kw)
        return False

    monkeypatch.setattr(actions, "_wait_table_settled", fake_settle)
    res = actions.apply_date_filter(page, "2026-12-16", "2026-12-16")
    assert captured["require_change"] is True
    assert res == {"settled": False}


@pytest.mark.parametrize("method,path,status,body", [
    ("POST", "a.js", 200, b"x"), ("GET", "api?q=.css", 200, b"x"),
    ("GET", "a.js", 503, b"x"), ("GET", "a.css", 200, b""), ("GET", "a.js", None, b""),
])
def test_asset_cache_bypass_or_failure(tmp_path, method, path, status, body):
    page, route = Mock(), Mock()
    lookup._install_static_asset_cache(page, tmp_path)
    route.request.method = method
    route.request.url = "https://offline.invalid/imp-ib-iv-igs-fe/" + path
    route.fetch.return_value.status = status
    route.fetch.return_value.headers = {}
    route.fetch.return_value.body.return_value = body
    if status is None:
        route.fetch.side_effect = RuntimeError()
    page.route.call_args.args[1](route)
    assert not list(tmp_path.iterdir())
    if method == "POST" or "api" in path or status is None:
        route.continue_.assert_called_once()
        assert route.fetch.called == (status is None)
    else:
        route.fulfill.assert_called_once()
    page.route.side_effect = RuntimeError()
    lookup._install_static_asset_cache(page, tmp_path)


@pytest.mark.parametrize("mode", ["short", "missing", "repeat", "zero", "empty", "unsettled"])
def test_partial_pagination_retains_local_hits_and_blocks_upload(monkeypatch, tmp_path, mode):
    from agent.yongyou import auth, config, page_actions as actions

    monkeypatch.setattr("playwright.sync_api.sync_playwright", MagicMock())
    monkeypatch.setattr(config, "STORAGE_STATE_FILE", tmp_path / "unused")
    monkeypatch.setattr(config, "DEFAULT_CACHE_DIR", tmp_path)
    monkeypatch.setattr(config, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(auth, "_is_login_page", lambda _: False)
    for name in ("ensure_logged_in", "ensure_record_page_ready"):
        monkeypatch.setattr(auth, name, Mock())
    for name in ("wait_spinner_gone", "wait_for_table"):
        monkeypatch.setattr(actions, name, Mock())
    if mode == "empty":
        meta = {}
    elif mode == "unsettled":
        meta = {"total_elements": 2, "settled": False}
    else:
        meta = {"total_elements": 0 if mode == "zero" else 2}
    monkeypatch.setattr(actions, "apply_date_filter", Mock(return_value=meta))
    monkeypatch.setattr(actions, "query_result_state", lambda _: "empty" if mode == "empty" else "ready")
    monkeypatch.setattr(actions, "get_row_cell_data", lambda _: [{"carNumber": "苏A1"}])
    monkeypatch.setattr(actions, "get_pagination_info", Mock(side_effect=[
        {"current_page": n} for n in (1, 2, 1, 2)]))
    monkeypatch.setattr(actions, "go_to_next_page", Mock(return_value=mode != "short"))
    monkeypatch.setattr(lookup, "_wait_rows_ready", Mock(side_effect=[True, mode != "missing"] * 2))
    monkeypatch.setattr(lookup, "time", Mock(time=Mock(side_effect=[0, 7, 8, 15])))
    failed = []
    day = "2026-12-15"
    if mode == "unsettled":
        with pytest.raises(RuntimeError, match=day):
            lookup.collect_grade_hits("u", "p", day, day, failed_days=failed)
        assert failed == [day] and actions.apply_date_filter.call_count == 2
        # 多日查询中若仅第二天刷新超时，保留第一天数据且只把第二天记入 failed_days（不误采第一天旧行）
        actions.apply_date_filter.reset_mock()
        actions.apply_date_filter.side_effect = [
            {"total_elements": 1, "settled": True},
            {"total_elements": 2, "settled": False},
            {"total_elements": 2, "settled": False},
        ]
        actions.get_pagination_info.side_effect = [{"current_page": 1, "total_count": 1}]
        actions.go_to_next_page.return_value = False
        lookup._wait_rows_ready.side_effect = [True]
        failed2 = []
        hits2 = lookup.collect_grade_hits("u", "p", "2026-12-15", "2026-12-16", failed_days=failed2)
        assert [(h.day, h.plate) for h in hits2] == [("2026-12-15", "苏A1")]
        assert failed2 == ["2026-12-16"]
        return
    hits = lookup.collect_grade_hits("u", "p", day, day, failed_days=failed)
    if mode in ("empty", "zero"):
        assert hits == failed == []
    else:
        assert [h.plate for h in hits] == ["苏A1"] and failed == [day]
        assert actions.apply_date_filter.call_count == 2


@pytest.mark.parametrize("forced,limit,expected", [(False, None, 60), (True, None, 30), (False, 10, 10)])
def test_vpn_login_budgets(monkeypatch, tmp_path, forced, limit, expected):
    from agent.yongyou import auth

    page = Mock(url="about:blank")
    state = tmp_path / "storage.json"
    state.touch()
    monkeypatch.setattr(auth, "time", Mock(monotonic=lambda: 0))
    monkeypatch.setattr(auth, "_wait_auth_state", Mock(return_value="authenticated"))
    monkeypatch.setattr(auth, "_open_login_page", Mock())
    monkeypatch.setattr(auth, "_clear_browser_session", Mock())
    monkeypatch.setattr(auth, "_wait_for_login_form", Mock(side_effect=RuntimeError("stop")))
    args = (Mock(), page, "u", "p", "record", "base")
    if not forced:
        auth.ensure_logged_in(*args, state, timeout=limit)
        auth._wait_auth_state.assert_called_once_with(page, timeout=limit or 45)
        assert state.exists()
    with pytest.raises(RuntimeError, match="stop"):
        auth.ensure_logged_in(*args, force_fresh_login=forced, timeout=limit)
    auth._wait_for_login_form.assert_called_once_with(page, timeout=expected)
