"""仅合成报表、内存页面和离线组件构建。"""
import hashlib
import sys
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from agent.yongfeng.sheet_sync import config, service, ui_bridge as ui
from agent.yongfeng.sheet_sync.xlsx_reader import RawSheet
from test_sheet_sync_prepare import _make_data_cells, _write_synthetic_xlsx

HIDDEN_BUTTON = {"elem_classes": ["sinter-upload-btn", "is-hidden"], "interactive": False}
ACTIVE_BUTTON = {"elem_classes": ["sinter-upload-btn"], "interactive": True}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    launch = Mock(side_effect=AssertionError("不得启动真实浏览器"))
    monkeypatch.setattr(ui, "open_tencent_docs_page", launch)
    return launch


@pytest.fixture
def source(tmp_path):
    cells = _make_data_cells("2026/12/11", "06:08:00", [1.5] * 16)
    return _write_synthetic_xlsx(tmp_path / "sample.xlsx", {
        m.source_sheet: [(3, cells)] for m in config.SHEET_MAPPINGS
    })


@pytest.fixture
def online(source, monkeypatch, offline):
    page = SimpleNamespace(url=config.DOC_URL)
    offline.side_effect = None
    offline.return_value = nullcontext(page)
    report = {
        "doc_id": config.DOC_ID, "apply": False, "status": "preview",
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "total_new": 1, "total_duplicates": 1, "checkpoint": "test/audit.json",
        "period_sheets": [dict(sheet=name, action="unchanged", start_date="2026/12/11",
                               end_date="2026/12/11", count=1, summary_row=6, needs_expansion=False)
                          for name in config.PERIOD_SHEETS.values()],
        "sheets": [{"sheet": m.target_sheet, "new": i, "duplicates": 1-i, "conflicts": 0,
                    "needs_expansion": bool(i), "blockers": []}
                   for i, m in enumerate(config.SHEET_MAPPINGS)],
    }
    run = Mock(return_value=report)
    monkeypatch.setattr(ui, "run_sync", run)
    return SimpleNamespace(run=run, report=report, launch=offline, page=page)


def test_preview_summary_and_confirm(source, online):
    text, ticket = ui.check_sync(source)
    assert ui.can_confirm(ticket)
    for i, m in enumerate(config.SHEET_MAPPINGS, 1):
        assert f"{i}# {m.target_sheet}" in text
    for label in ("计划新增 1 行", "重复跳过 1 行", "历史冲突 0 行", "需自动扩容", "容量足够"):
        assert label in text
    online.launch.assert_called_once_with(url="https://docs.qq.com/sheet/DOfflineSheetFixture?tab=hsdg47")
    online.run.assert_called_once_with(online.page, source.resolve(), apply=False, skip_existing=True)
    online.run.return_value = dict(
        online.report, status="verified", apply=True, verified_rows=1,
        styles=[{"sheet": config.SHEET_MAPPINGS[1].target_sheet, "range": "A4:S4", "status": "applied"}])
    text, state = ui.confirm_sync(source, ticket)
    assert state is None and "写入 1 行" in text and "样式已应用" in text
    assert "记录编号：test" in text and "audit.json" not in text
    online.run.assert_called_with(online.page, source.resolve(), apply=True, skip_existing=True,
                                  expected_preview=ticket)


@pytest.mark.parametrize("case", [
    "missing", "changed", "different_path", "conflicts", "blockers", "history_duplicates",
    "backfills", "source_duplicates", "zero", "blocked", "other_doc", "other_sheet",
])
def test_confirm_guards_before_browser(case, source, online):
    _, ticket = ui.check_sync(source)
    if case == "missing":
        ticket = None
    elif case == "changed":
        source.write_bytes(b"changed")
    elif case == "different_path":
        source = source.rename(source.with_name("another.xlsx"))
    elif case == "zero":
        ticket["total_new"] = ticket["sheets"][1]["new"] = 0
    elif case == "blocked":
        ticket["status"] = "blocked"
    elif case == "other_doc":
        ticket["doc_id"] = "OTHER"
    elif case == "other_sheet":
        ticket["sheets"][0]["sheet"] += "(副本)"
    else:
        ticket["sheets"][0][case] = ["冲突"] if case == "blockers" else 1
    assert ui.confirm_sync(source, ticket)[1] is None
    assert online.launch.call_count == online.run.call_count == 1


@pytest.mark.parametrize("status,expected", [
    ("blocked", "拦截"), ("needs_review", "待核查"),
    ("data_verified_style_pending", "样式待修复"), ("unchanged", "无需同步"),
])
def test_apply_outcomes_consumed_once(status, expected, online, source):
    online.report["total_duplicates"] = online.report["sheets"][0]["duplicates"] = 0
    _, ticket = ui.check_sync(source)
    online.run.return_value = dict(online.report, status=status, apply=True)
    text, state = ui.confirm_sync(source, ticket)
    assert expected in text and state is None
    assert online.run.call_count == 2 and online.run.call_args.kwargs["skip_existing"] is False


@pytest.mark.parametrize("exc,hint", [(ui.ProfileLockError, "占用"), (ui.LoginTimeoutError, "登录超时"),
                                      (RuntimeError, "勿直接重试")])
def test_browser_errors_no_retry(source, online, exc, hint):
    _, ticket = ui.check_sync(source)
    online.launch.side_effect = exc("internal details")
    text, state = ui.confirm_sync(source, ticket)
    assert hint in text and "internal details" not in text and state is None
    assert online.launch.call_count == 2 and online.run.call_count == 1


def test_locked_test_url(source, online, monkeypatch):
    assert config.DOC_ID == "DOfflineSheetFixture"
    assert config.ALLOWED_DOC_IDS == {config.DOC_ID}
    online.page.url = "https://docs.qq.com/sheet/OTHER"
    assert ui.check_sync(source)[1] is None
    online.run.assert_not_called()
    monkeypatch.setattr(config, "DOC_URL", online.page.url)
    assert ui.check_sync(source)[1] is None
    assert online.launch.call_count == 1


def test_offline_tsv_and_linked_export(offline, source, tmp_path):
    msg, first, second = ui.offline_tsv(source)
    assert "1# 1 行" in msg and "2# 1 行" in msg and "未在线去重" in msg
    for block in (first, second):
        assert block.split("\t") == ["2026/12/11", "06:08", "自产烧结矿"] + ["1.50"] * 16
    assert ui.offline_tsv("https://example.invalid/report.xlsx")[1:] == ("", "")
    assert ui.report_choices(tmp_path) == [str(source)]
    artifact = {"source_tool": "yongfeng_export_accuracy_report", "path": str(source)}
    run = {"status": "success", "artifacts": [artifact]}
    assert ui.generated_report({"current_run": run}) == str(source)
    artifact["source_tool"] = "other"
    assert ui.generated_report({"current_run": run}) is None
    offline.assert_not_called()


def test_service_rechecks_digest_and_plan_before_capacity_or_write(source, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(service.verify, "check_document", Mock())
    monkeypatch.setattr(service.verify, "snapshot", Mock(return_value={}))
    ensure = Mock()
    monkeypatch.setattr(service.capacity, "ensure_row_capacity", ensure)
    write = Mock()
    monkeypatch.setattr(service.writer, "write_batch", write)
    expected = {"source_sha256": "old"}
    result = service.run_sync(None, source, apply=True, expected_preview=expected)
    assert result["status"] == "blocked"
    service.verify.snapshot.assert_not_called()
    expected = {"source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "sheets": [{"last_row": 7}]}
    plan = SimpleNamespace(sheets=[], total_new=1, total_duplicates=0, has_conflicts=False, summary_text=lambda: "")
    monkeypatch.setattr(service, "_plan", Mock(return_value=(plan, {}, {})))
    result = service.run_sync(None, source, apply=True, expected_preview=deepcopy(expected),
                              four_sheets=False, use_export=True)
    assert result["status"] == "blocked" and "线上" in result["message"]
    ensure.assert_not_called()
    write.assert_not_called()


def test_panel_callbacks_and_regeneration(monkeypatch, tmp_path, source, online):
    gr = MagicMock()
    gr.update.side_effect = lambda **kw: kw
    monkeypatch.setitem(sys.modules, "gradio", gr)
    events = [Mock(), Mock()]
    ui.build_sync_panel(tmp_path)(events, object())
    assert all(event.then.called for event in events)
    exported = events[0].then.call_args.args[0]
    report = {"source_tool": "yongfeng_export_report", "path": str(source)}
    session = {"current_run": {"status": "success", "artifacts": [report]}}
    assert exported({}) == gr.skip.return_value
    file, message, state, button, first, second = exported(session)
    assert file["value"] == str(source) and not message and state is None and not button["interactive"]
    assert not first["visible"] and not second["visible"]
    assert config.DOC_URL in gr.Markdown.call_args.args[0]
    handlers = {c.args[0].__name__: c.args[0] for c in gr.Button.return_value.click.call_args_list}
    values = handlers["on_tsv"](str(source))
    assert values[3]["visible"] and values[4]["visible"] and not values[2]["interactive"]
    online.launch.assert_not_called()
    _, ticket, button, *_ = handlers["on_check"](str(source))
    assert button["interactive"] and ticket
    assert exported(session)[2] is None
    assert gr.Dropdown.return_value.change.call_args.args[0]()[1] is None
    assert online.run.call_count == 1


@pytest.fixture
def bar(monkeypatch):
    gr = MagicMock()
    gr.update.side_effect = lambda **kw: kw
    gr.Button.side_effect = [MagicMock(name="decline"), MagicMock(name="proceed")]
    monkeypatch.setitem(sys.modules, "gradio", gr)
    return ui.ChatUploadBar()


def _turn(bar, source, *, run_id="report-1",
          user_message="生成并上传 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表"):
    artifact = {"source_tool": "yongfeng_export_accuracy_report", "path": str(source)}
    session = {
        "current_run": {"status": "success", "run_id": run_id, "artifacts": [artifact]},
        "chat_tasks": {run_id: {"turn_index": 0, "user_message": user_message}},
    }
    history = [{"role": "user", "content": user_message}, {"role": "assistant", "content": "已生成"}]
    state = {}
    bar.begin(state, run_id)
    return session, history, state


def test_confirmation_chain_updates_buttons_only(bar, source, offline):
    bar.gr.Row.assert_called_once_with(elem_classes="sinter-upload-bar", visible=True)
    buttons = bar.gr.Button.call_args_list
    assert [call.args[0] for call in buttons] == ["不了", "继续"]
    for button in buttons:
        assert button.kwargs["visible"] is True
        assert button.kwargs["elem_classes"] == HIDDEN_BUTTON["elem_classes"]
        assert button.kwargs["interactive"] is False
    event, chatbot = Mock(), object()
    bar.bind([event], object(), chatbot)
    expected = [chatbot, bar.no, bar.yes, bar.token]
    assert event.then.call_args.args[2] == expected
    assert bar.no.click.call_args.args[2] == bar.yes.click.call_args.args[2] == expected
    assert event.then.call_args.kwargs["queue"] is False
    offline.assert_not_called()


def test_first_and_subsequent_offers_keep_buttons_mounted(bar, source, offline):
    # 同一会话的 RUN_0 必须和后两轮一样，不依赖上一轮的显示更新。
    state = {}
    session, history, _ = _turn(bar, source)
    for run_id in ("RUN_0", "RUN_1", "RUN_2"):
        assert bar.reset(state) == (HIDDEN_BUTTON, HIDDEN_BUTTON, "")
        session["current_run"]["run_id"] = run_id
        session["chat_tasks"][run_id] = session["chat_tasks"]["report-1"]
        bar.begin(state, run_id)
        messages, no, yes, token = bar.ask(session, history, state)
        assert no == yes == ACTIVE_BUTTON, run_id
        assert token and token == state["ticket"]["token"]
        assert bar.decline(session, messages, state, token)[1:] == (HIDDEN_BUTTON, HIDDEN_BUTTON, "")
    assert all("visible" not in call.kwargs for call in bar.gr.update.call_args_list)
    offline.assert_not_called()


def test_offer_after_export_and_cancel(bar, source, online, monkeypatch):
    monkeypatch.chdir(source.parent)
    directory = Path("downloads/yongfeng")
    directory.mkdir(parents=True)
    source = source.rename(directory / source.name)
    session, history, state = _turn(bar, source)
    messages, no, yes, token = bar.ask(session, history, state)
    assert no == yes == ACTIVE_BUTTON and token
    assert messages[-1]["content"].startswith("已生成")
    assert f"要把这份报表同步到[腾讯文档正式表]({config.DOC_URL})吗？" in messages[-1]["content"]
    assert "覆盖两张当期副表" in messages[-1]["content"]
    assert state["ticket"]["path"] == str(source.resolve())
    assert bar.ask(session, messages, state) is bar.gr.skip.return_value
    result, no, yes, empty = bar.decline(session, messages, state, token)
    assert result[:-2] == messages and result[-2] == {"role": "user", "content": "不了"}
    assert result[-1]["role"] == "assistant" and "不上传" in result[-1]["content"]
    assert "downloads/yongfeng" in result[-1]["content"]
    assert session["messages"] == result[-2:]
    assert no == yes == HIDDEN_BUTTON and empty == "" and "ticket" not in state
    list(bar.proceed(session, messages, state, token))
    online.launch.assert_not_called()
    online.run.assert_not_called()


def test_other_turn_or_pending_login_does_not_offer(bar, source, offline):
    session, history, state = _turn(bar, source)
    session["pending_auth"] = {"pending": True}
    assert bar.ask(session, history, state) is bar.gr.skip.return_value
    session.pop("pending_auth")
    history[-1]["content"] = [{"type": "text", "text": "报表下载链接"}]
    messages, _, _, _ = bar.ask(session, history, state)
    assert messages[-1]["content"][0]["text"] == "报表下载链接"
    assert config.DOC_ID in messages[-1]["content"][-1]["text"]
    assert bar.reset(state) == (HIDDEN_BUTTON, HIDDEN_BUTTON, "")
    assert not state
    bar.begin(state, "other")
    assert bar.ask(session, history, state) is bar.gr.skip.return_value
    session["current_run"].update(run_id="other", artifacts=[])
    assert bar.ask(session, history, state) is bar.gr.skip.return_value
    assert "ticket" not in state
    offline.assert_not_called()


@pytest.mark.parametrize("status,expected", [
    ("verified", "写入 1 行"), ("unchanged", "无需同步"), ("blocked", "已拦截"),
    ("data_verified_style_pending", "样式待修复"), ("needs_review", "生成 TSV"), ("failed", "生成 TSV"),
])
def test_continue_once_only_test_doc(bar, source, online, status, expected):
    session, history, state = _turn(bar, source)
    history, _, _, token = bar.ask(session, history, state)
    online.run.return_value = dict(online.report, status=status, apply=True, verified_rows=int(status == "verified"))
    action = bar.proceed(session, history, state, token)
    notice, *controls = next(action)
    assert tuple(controls) == (HIDDEN_BUTTON, HIDDEN_BUTTON, "")
    assert notice[:-2] == history and notice[-2] == {"role": "user", "content": "继续"}
    assert notice[-1]["role"] == "assistant"
    assert all(t in notice[-1]["content"] for t in ("Edge", "后台", "分钟", "扫码", "完成后"))
    assert session["messages"] == notice[-2:]
    assert "ticket" not in state
    list(bar.proceed(session, history, state, token))
    assert bar.decline(session, history, state, token) is bar.gr.skip.return_value
    online.launch.assert_not_called()
    messages, no, yes, token_update = next(action)
    assert no is yes is token_update is bar.gr.skip.return_value
    assert messages[:-1] == notice and expected in messages[-1]["content"]
    assert session["messages"] == messages[-3:]
    if status != "verified":
        assert "同步完成" not in messages[-1]["content"]
    online.launch.assert_called_once_with(url=config.DOC_URL)
    online.run.assert_called_once_with(online.page, source.resolve(), apply=True, skip_existing=True,
                                       expected_source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())


def test_old_button_new_run_and_overwritten_file(bar, source, online):
    session, history, state = _turn(bar, source)
    old_token = bar.ask(session, history, state)[-1]
    bar.reset(state)
    list(bar.proceed(session, history, state, old_token))
    session["current_run"]["run_id"] = "report-2"
    bar.begin(state, "report-2")
    token = bar.ask(session, history, state)[-1]
    list(bar.proceed(session, history, state, old_token))
    assert state["ticket"]["token"] == token
    source.write_bytes(b"replaced")
    result = list(bar.proceed(session, history, state, token))
    assert "替换" in result[-1][0][-1]["content"]
    online.launch.assert_not_called()
    online.run.assert_not_called()


def test_new_chat_during_upload_preserves_new_history(bar, source, online):
    session, history, state = _turn(bar, source)
    token = bar.ask(session, history, state)[-1]
    online.run.return_value = dict(online.report, status="unchanged", apply=True)
    action = bar.proceed(session, history, state, token)
    next(action)
    bar.begin(state, "next")
    assert not list(action)
    online.launch.assert_not_called()
    assert state == {"run_id": "next"}


@pytest.mark.parametrize("conflict", [False, True])
def test_real_chat_preflight_stops_before_mutations(bar, source, tmp_path, offline, monkeypatch, conflict):
    from test_sheet_sync_period import make_source, raw_sheet

    rows = ui.load_checked_source(source)
    make_source(source, rows)
    session, history, state = _turn(bar, source)
    token = bar.ask(session, history, state)[-1]
    offline.side_effect = None
    offline.return_value = nullcontext(SimpleNamespace(url=config.DOC_URL))
    rows = ui.load_checked_source(source)
    first, second = config.SHEET_MAPPINGS
    remote = {m.target_sheet: rows[m.key][0] for m in config.SHEET_MAPPINGS}
    if conflict:
        # 1# 可以追加，2# 同一时刻的数值冲突。两张主表必须一起停止。
        remote[first.target_sheet] = replace(remote[first.target_sheet], date_str="2026/12/10")
        remote[second.target_sheet] = replace(remote[second.target_sheet], values=(2.0,) * 16)
    sheets = {name: RawSheet(name, {3: row.to_tsv_cells()}) for name, row in remote.items()}
    for key, name in config.PERIOD_SHEETS.items():
        sheets[name] = raw_sheet(name, rows[key])
    snapshot = Mock(return_value=sheets)
    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(service.verify, "check_document", Mock())
    monkeypatch.setattr(service.verify, "snapshot", snapshot)
    monkeypatch.setattr(service.reader, "activate", Mock())
    monkeypatch.setattr(service.capacity, "detect_max_physical_row", lambda *a, **kw: 6)
    monkeypatch.setattr(service.capacity, "ensure_row_capacity", Mock())
    monkeypatch.setattr(service.writer, "write_batch", Mock())
    result = list(bar.proceed(session, history, state, token))[-1][0][-1]["content"]
    assert ("已拦截" if conflict else "无需同步") in result
    snapshot.assert_called_once()
    service.capacity.ensure_row_capacity.assert_not_called()
    service.writer.write_batch.assert_not_called()


@pytest.mark.parametrize("failure", ["redirect", "login", "invalid_config"])
def test_chat_automation_errors_and_whitelist(bar, source, online, failure, monkeypatch):
    session, history, state = _turn(bar, source)
    token = bar.ask(session, history, state)[-1]
    if failure == "redirect":
        online.page.url = "https://docs.qq.com/sheet/OTHER"
    elif failure == "login":
        online.launch.side_effect = ui.LoginTimeoutError("internal error")
    else:
        monkeypatch.setattr(config, "DOC_URL", "https://docs.qq.com/sheet/OTHER")
    frames = list(bar.proceed(session, history, state, token))
    text = frames[-1][0][-1]["content"]
    assert "生成 TSV" in text and "internal error" not in text
    assert online.launch.call_count == int(failure != "invalid_config")
    online.run.assert_not_called()


def test_changed_during_login_rejected_by_service(bar, source, tmp_path, monkeypatch, offline):
    session, history, state = _turn(bar, source)
    token = bar.ask(session, history, state)[-1]
    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(service.verify, "snapshot", Mock())

    def replace_at_login(**kwargs):
        source.write_bytes(b"changed while waiting")
        return nullcontext(SimpleNamespace(url=config.DOC_URL))

    offline.side_effect = replace_at_login
    frames = list(bar.proceed(session, history, state, token))
    assert "来源报表已变化" in frames[-1][0][-1]["content"]
    service.verify.snapshot.assert_not_called()


def test_period_only_preview_and_completion(source, online):
    report = online.report
    report["total_new"] = report["sheets"][1]["new"] = 0
    report["total_duplicates"] = 2
    report["sheets"][1]["duplicates"] = 1
    for entry in report["period_sheets"]:
        entry["action"] = "replace"
    text, ticket = ui.check_sync(source)
    assert ui.can_confirm(ticket) and text.count("待整期替换") == 2
    assert all(s in text for s in config.PERIOD_SHEETS.values())
    online.run.return_value = dict(report, apply=True, status="verified",
                                   period_sheets=[dict(s, status="verified") for s in report["period_sheets"]])
    message, state = ui.confirm_sync(source, ticket)
    assert state is None and message.count("已整期替换") == 2 and "主表已回读验证写入 0 行" in message
    assert not ui.can_confirm(dict(ticket, period_sheets=[]))
    ticket["period_sheets"][1]["action"] = "blocked"
    assert not ui.can_confirm(ticket)


def test_build_ui_smoke(monkeypatch, tmp_path, offline):
    monkeypatch.setenv("GRADIO_ANALYTICS_ENABLED", "False")
    is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda p: p.name != ".env" and is_file(p))
    import app

    monkeypatch.setattr(app, "YONGFENG_ROOT", tmp_path)
    monkeypatch.setattr(app, "reconcile_stale_running_runs", lambda _: [])
    monkeypatch.setattr(app, "_legacy_run_from_scan", lambda: None)
    monkeypatch.setattr(app, "_load_download_dir_preference", lambda: "")
    demo = app.build_ui()
    components = demo.get_config_file()["components"]
    values = [c["props"].get("value") for c in components]
    # 外围侧栏不再常驻永锋专属腾讯文档同步手风琴，仅保留通用快捷指令/路径等外围窗口
    assert not any(c["type"] == "accordion" and "腾讯文档同步" in str(c["props"].get("label", "")) for c in components)
    assert all(label not in values for label in ("检查腾讯文档同步", "确认自动同步", "生成 TSV（半自动兜底）"))
    # 快捷指令中包含通用入口「同步续传与恢复」，按需在聊天框内弹出续传/恢复/记录/TSV
    catalog = app._quick_prompt_catalog()
    assert "同步续传与恢复" in catalog["永锋钢铁"]["烧结矿颗粒度"]
    # 聊天框内常驻但默认隐藏的上传确认条与上下文续传/恢复/TSV 操作条
    row = next(c for c in components if "sinter-upload-bar" in str(c["props"].get("elem_classes")))
    assert row["type"] == "row" and row["props"].get("visible", True) is True
    rec_row = next(c for c in components if "sinter-recovery-bar" in str(c["props"].get("elem_classes")))
    assert rec_row["type"] == "row" and rec_row["props"].get("visible", True) is True
    rec_buttons = [
        c for c in components
        if c["type"] == "button" and c["props"].get("value") in ("检查续传", "检查恢复", "确认执行", "生成 TSV 兜底", "收起")
    ]
    assert len(rec_buttons) == 5
    for btn in rec_buttons:
        assert btn["props"]["interactive"] is False
        assert "is-hidden" in btn["props"]["elem_classes"]
    buttons = [c for c in components if c["type"] == "button" and c["props"].get("value") in ("不了", "继续")]
    assert [c["props"]["value"] for c in buttons] == ["不了", "继续"]
    assert buttons[1]["props"]["elem_id"] == "sinter-confirm"
    for button in buttons:
        props = button["props"]
        assert props["min_width"] == 88
        assert props.get("visible", True) is True
        assert props["interactive"] is False
        assert props["elem_classes"] == HIDDEN_BUTTON["elem_classes"]
    assert ".sinter-upload-bar .sinter-upload-btn.is-hidden" in app.CUSTOM_CSS
    assert ".sinter-upload-bar:not(:has(.sinter-upload-btn:not(.is-hidden)))" in app.CUSTOM_CSS
    assert ".sinter-recovery-bar:not(:has(.sinter-rec-btn:not(.is-hidden)))" in app.CUSTOM_CSS
    assert "box-shadow: inset 3px 0 0" not in app.CUSTOM_CSS
    assert ".sinter-progress-slot > *" not in app.CUSTOM_CSS
    assert ".sinter-result-slot > *" not in app.CUSTOM_CSS
    assert ".gradio-container .prose .sinter-card button" in app.CUSTOM_CSS
    assert "a.sinter-shot-btn:visited" in app.CUSTOM_CSS
    assert "border: 2px solid #74b48f;" in app.CUSTOM_CSS
    assert "border: 2px solid #7ea9dc;" in app.CUSTOM_CSS
    for dep in demo.fns.values():
        if getattr(dep.fn, "__name__", "") in {"_sync_append", "_clear_with_upload", "ask", "decline", "proceed"}:
            ids = [component._id for component in dep.outputs]
            assert row["id"] not in ids
            assert ids[-3:-1] == [c["id"] for c in buttons]
    handlers = {getattr(dep.fn, "__name__", "") for dep in demo.fns.values()}
    assert {"ask", "decline", "proceed", "on_check_resume", "on_check_restore",
            "on_confirm_recovery", "on_tsv", "on_cancel_recovery"} <= handlers
    offline.assert_not_called()

def test_new_chat_after_notice_does_not_receive_old_result(bar, source, online):
    session, history, state = _turn(bar, source)
    token = bar.ask(session, history, state)[-1]

    def finish(*args, **kwargs):
        bar.begin(state, "next")
        return dict(online.report, status="unchanged", apply=True)

    online.run.side_effect = finish
    action = bar.proceed(session, history, state, token)
    next(action)
    assert not list(action)
    assert "无需同步" in bar.gr.Info.call_args.args[0]
    assert len(session["messages"]) == 2


def test_auto_upload_runs_when_prompt_includes_upload(bar, source, online):
    session, history, state = _turn(bar, source)
    online.run.return_value = dict(online.report, status="verified", apply=True, verified_rows=1)
    action = bar.auto_upload(session, history, state)
    notice, *controls = next(action)
    assert tuple(controls) == (HIDDEN_BUTTON, HIDDEN_BUTTON, "")
    assert "自动上传" in notice[-1]["content"]
    assert config.DOC_URL in notice[-1]["content"]
    messages, no, yes, token_update = next(action)
    assert no is yes is token_update is bar.gr.skip.return_value
    assert "写入 1 行" in messages[-1]["content"]
    online.launch.assert_called_once_with(url=config.DOC_URL)
    online.run.assert_called_once()


@pytest.mark.parametrize("msg", [
    "生成 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表",
    "生成 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表",
    "生成 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表，不要上传",
])
def test_auto_upload_skips_when_upload_phrase_removed_or_negated(bar, source, online, msg):
    session, history, state = _turn(bar, source, user_message=msg)
    assert list(bar.auto_upload(session, history, state)) == [bar.gr.skip.return_value]
    assert bar.ask(session, history, state) is bar.gr.skip.return_value
    online.launch.assert_not_called()
    online.run.assert_not_called()


def test_clear_chat_during_upload_does_not_crash(bar, source, online):
    session, history, state = _turn(bar, source)

    def clear_chat(*args, **kwargs):
        session["current_run"] = None
        return dict(online.report, status="verified", apply=True, verified_rows=1)

    online.run.side_effect = clear_chat
    action = bar.auto_upload(session, history, state)
    next(action)
    assert not list(action)
    assert "写入 1 行" in bar.gr.Info.call_args.args[0]


def test_yongfeng_tool_result_announces_auto_upload_or_local_only():
    from agent.core import SteelCoilAgent

    base = {"xlsx_path": "downloads/yongfeng/test.xlsx", "summary_text": "✅ 报表已生成"}
    up = SteelCoilAgent._attach_yongfeng_upload_note(
        base, "生成并上传 2026-12-16 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表"
    )
    assert up["tencent_docs_auto_upload"] is True
    assert "自动同步到腾讯文档" in up["summary_text"]

    local_only = SteelCoilAgent._attach_yongfeng_upload_note(
        base, "生成 2026-12-16 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表"
    )
    assert local_only["tencent_docs_auto_upload"] is False
    assert "未包含「并上传」" in local_only["summary_text"]


def test_redesigned_progress_and_result_cards_match_briefme_classes():
    from agent.yongfeng.sheet_sync import progress

    running = progress.progress_card("正在核对主表", "主表", 24, False, (9999999999, False))
    assert "sinter-bar-track" in running and "sinter-status-pill is-running" in running
    assert 'class="current">主表' in running and "第 2/4 步" in running and "00:24" in running

    paused = progress.progress_card("已暂停等待确认", "副表", 125, True)
    assert "sinter-progress paused" in paused and "is-paused" in paused and "等待选择" in paused

    ticket = {
        "path": "downloads/yongfeng/r.xlsx",
        "report": {"status": "verified", "verified_rows": 57, "backup": "x.gz", "timings": {"total": 46.7}},
    }
    card = ui.result_card(ticket, lambda p: "tok-1")
    assert "sinter-result is-ok" in card and "同步完成" in card and "主表 57 行" in card and "已备份" in card
    assert "sinter-summary-text" in card


def test_progress_percent_never_regresses_across_sheets_batches_and_pauses():
    import time
    from agent.yongfeng.sheet_sync import progress

    eta = (time.monotonic() + 15.0, True)
    sequence = [
        ("检查", "同步前导出整份表格保存备份，并核对四张工作表", 0, 0, None),
        ("检查", "同步前导出整份表格保存备份，并核对四张工作表", 15, 15, None),
        ("检查", "已保存同步前备份，准备写入变更", 20, 20, eta),
        ("主表", "准备追加主表", 21, 0, eta),
        ("主表", "永锋烧结矿统计表成3皮带_1#烧结 · 追加第 1–20 行，共 40 行", 25, 4, eta),
        ("主表", "永锋烧结矿统计表成3皮带_1#烧结 · 追加第 21–40 行，共 40 行", 32, 11, eta),
        ("主表", "永锋烧结矿统计表203A皮带_2#烧结 · 追加第 1–20 行，共 40 行", 40, 19, eta),
        ("主表", "永锋烧结矿统计表203A皮带_2#烧结 · 追加第 21–40 行，共 40 行", 47, 26, eta),
        ("副表", "正在核对当期副表，跳过未变化的行", 55, 0, eta),
        ("副表", "永锋烧结矿统计表成3皮带_1#烧结(副本) · 更新 R3–R25 · 第 1/2 批", 56, 1, eta),
        ("副表", "永锋烧结矿统计表成3皮带_1#烧结(副本) · 已核对 R3–R25 · 第 1/2 批", 60, 5, eta),
        ("副表", "永锋烧结矿统计表成3皮带_1#烧结(副本) · 更新 R26–R42 · 第 2/2 批", 63, 8, eta),
        ("副表", "永锋烧结矿统计表成3皮带_1#烧结(副本) · 写入汇总", 67, 12, eta),
        ("副表", "永锋烧结矿统计表成3皮带_1#烧结(副本) · 设置格式", 69, 14, eta),
        ("副表", "永锋烧结矿统计表203A皮带_2#烧结(副本) · 更新 R3–R25 · 第 1/2 批", 72, 17, eta),
        ("副表", "同步已暂停 · 等待用户确认", 74, 19, None),
        ("副表", "永锋烧结矿统计表203A皮带_2#烧结(副本) · 更新 R26–R42 · 第 2/2 批", 78, 23, eta),
        ("副表", "永锋烧结矿统计表203A皮带_2#烧结(副本) · 已设置格式", 82, 27, eta),
        ("验收", "已完成全部实时回读核对，正在收尾确认", 84, 0, eta),
        ("验收", "正在检查成203A（2#副表）汇总行换行…", 85, 1, eta),
        ("验收", "正在截取成203A（2#副表）高清图片…", 87, 3, eta),
        ("验收", "正在自动设置成3（1#副表）行高…", 89, 5, eta),
        ("验收", "正在截取成3（1#副表）高清图片…", 91, 7, eta),
    ]
    labels = ("检查", "主表", "副表", "验收")
    # 1) 不带 floor 时，正常全流程本身也应单调不倒退（除显式暂停文案外）
    natural_percents = []
    floor = 0
    guarded_percents = []
    for stage, text, total_s, stage_s, cur_eta in sequence:
        idx = labels.index(stage)
        raw = progress._compute_percent(idx, total_s, text, eta=cur_eta, stage_elapsed=stage_s, floor=0)
        if "已暂停" not in text:
            natural_percents.append((stage, text, raw))
        guarded = progress._compute_percent(idx, total_s, text, eta=cur_eta, stage_elapsed=stage_s, floor=floor)
        assert guarded >= floor, f"进度倒退: {stage} / {text}: {guarded} < {floor}"
        floor = guarded
        guarded_percents.append(guarded)
    for prev, nxt in zip(natural_percents, natural_percents[1:]):
        assert nxt[2] >= prev[2], f"自然进度出现回退: {prev} -> {nxt}"
    assert guarded_percents[0] == 5 and guarded_percents[-1] == 95


def test_sync_console_intent_matcher():
    from agent.intent_policy import requested_yongfeng_sinter_sync_console

    for msg in (
        "检查永锋烧结矿腾讯文档同步状态（续传、恢复与记录）",
        "烧结矿续传与恢复",
        "查看烧结矿同步记录",
        "腾讯文档恢复到同步前",
        "生成烧结矿 TSV 兜底",
    ):
        assert requested_yongfeng_sinter_sync_console(msg) is True, msg

    for msg in (
        "生成并上传 2026-12-16 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表",
        "生成 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表",
        "发昨天的废钢检判情况",
        "查昨日打包带情况",
        "你好",
    ):
        assert requested_yongfeng_sinter_sync_console(msg) is False, msg


def test_in_chat_contextual_recovery_console_and_tsv_flow(source, online, monkeypatch, tmp_path):
    gr = MagicMock()
    gr.update.side_effect = lambda **kw: kw
    monkeypatch.setitem(sys.modules, "gradio", gr)
    bar = ui.ChatUploadBar(show_progress=True, register_file=lambda p: "tok-x", report_root=source.parent)

    # 1. 上传成功（verified）：展示结果卡片，但续传/恢复/TSV 按钮全部保持隐藏
    session, history, state = _turn(bar, source)
    online.run.return_value = dict(online.report, status="verified", apply=True, verified_rows=1)
    frames = list(bar.auto_upload(session, history, state))
    _, card, rec_state, rec_tok, b_res, b_rst, b_cfm, b_tsv, b_can, *_ = frames[-1]
    assert "同步完成" in card
    assert rec_state is None and rec_tok == ""
    assert all("is-hidden" in btn["elem_classes"] for btn in (b_res, b_rst, b_cfm, b_tsv, b_can))

    # 2. 上传中断待核查（needs_review + backup）：在聊天框内自动展开「检查续传」「检查恢复」「生成 TSV 兜底」
    session, history, state = _turn(bar, source, run_id="run-nr")
    online.run.return_value = dict(online.report, status="needs_review", apply=True, backup="backup.json.gz")
    frames = list(bar.auto_upload(session, history, state))
    _, card, rec_state, _, b_res, b_rst, b_cfm, b_tsv, b_can, *_ = frames[-1]
    assert "待核查" in card
    assert rec_state["has_backup"] is True
    assert "is-hidden" not in b_res["elem_classes"]
    assert "is-hidden" not in b_rst["elem_classes"]
    assert "is-hidden" in b_cfm["elem_classes"]
    assert "is-hidden" not in b_tsv["elem_classes"]
    assert "is-hidden" not in b_can["elem_classes"]

    # 3. 对话内点击「检查续传」-> 返回确认按钮；点击「确认续传」-> 完成后收起按钮
    ticket = {"action": "resume", "plan": {}}
    rec_mock = Mock(side_effect=[("续传检查通过 · 剩余 2 行", ticket), ("续传完成 · 已核对 2 行", None)])
    monkeypatch.setattr(ui, "_recover", rec_mock)
    hist_after_check, check_card, next_state, nonce, b_res, b_rst, b_cfm, b_tsv, b_can, *_ = (
        bar._check_recovery("resume", session, history, rec_state)
    )
    assert "续传待确认" in check_card and nonce and next_state["nonce"] == nonce
    assert b_cfm["value"] == "确认续传" and "is-hidden" not in b_cfm["elem_classes"]
    assert "is-hidden" in b_res["elem_classes"]

    confirm_frames = list(bar._confirm_recovery(session, hist_after_check, next_state, nonce))
    done_hist, done_card, done_state, done_tok, *done_btns = confirm_frames[-1]
    assert "续传完成" in done_hist[-1]["content"] and "续传完成" in done_card
    assert done_state is None and done_tok == ""
    assert all("is-hidden" in btn["elem_classes"] for btn in done_btns[:5])

    # 4. 对话内点击「生成 TSV 兜底」-> 渲染内联可复制 1#/2# TSV 卡片
    tsv_hist, tsv_card, *_ = bar._generate_tsv(session, history, {"path": str(source), "has_backup": False})
    assert "1# 1 行" in tsv_hist[-1]["content"]
    assert "复制 1# TSV" in tsv_card and "复制 2# TSV" in tsv_card

    # 5. 按需指令触发同步管理（不启动 Edge）
    monkeypatch.setattr(ui.history_ui, "history", lambda: [])
    monkeypatch.setattr(ui.recovery, "latest", Mock(side_effect=ValueError("no backup")))
    c_session = {
        "current_run": {"status": "success", "run_id": "console-1", "artifacts": []},
        "sinter_console_run_id": "console-1",
    }
    c_state = {}
    bar.begin(c_state, "console-1")
    c_frames = list(bar.auto_upload(c_session, [{"role": "user", "content": "烧结矿续传与恢复"}], c_state))
    assert len(c_frames) == 1
    assert "同步管理" in c_frames[0][1]
    assert online.launch.call_count == 2  # 未新增浏览器启动


def test_concise_chat_summary_no_performance_chart_and_readable_errors():
    from agent.yongfeng.sheet_sync import history_ui, reader

    report = {
        "status": "needs_review",
        "verified_rows": 0,
        "checkpoint": r"C:\Users\demo\audit.json",
        "timings": {"total": 28.7, "export": 10.8},
        "operation_counts": {"paste": 1},
        "sheets": [
            {"sheet": config.SHEET_MAPPINGS[0].target_sheet, "new": 0, "duplicates": 28, "conflicts": 0},
            {"sheet": config.SHEET_MAPPINGS[1].target_sheet, "new": 29, "duplicates": 0, "conflicts": 0},
        ],
        "period_sheets": [
            {"sheet": config.PERIOD_SHEETS["cheng3_1"], "action": "replace", "count": 28},
            {"sheet": config.PERIOD_SHEETS["203a_2"], "action": "unchanged", "count": 29},
        ],
        "error": 'Locator.click: Timeout 3000ms exceeded.\n<div class="dui-modal-mask dui-modal-mask-visible"> intercepts pointer events',
    }
    short = ui.chat_summary_text(report)
    assert len(short.splitlines()) <= 5
    assert "腾讯文档弹窗挡住了操作" in short
    assert "Locator.click" not in short
    assert "audit.json" not in short

    card = ui.result_card({"path": "downloads/yongfeng/r.xlsx", "report": report}, lambda p: "tok")
    assert "耗时分析" not in card
    assert ui._short_checkpoint_ref("/tmp/demo/audit.json") == "demo"
    assert "记录编号：demo" in card and r"C:\Users\demo\audit.json" not in card

    # 验证 ensure_cell_editable 遇到未加载分片会等待并唤醒，遇到模态遮罩立即报中文原因
    states = iter([
        {"has_editor": True, "cur_ref": "A1785", "fb_editable": "false", "bold_disabled": "true"},
        {"has_editor": True, "cur_ref": "A1785", "fb_editable": "true", "bold_disabled": "false"},
    ])
    fake_page = SimpleNamespace(
        url=config.DOC_URL,
        evaluate=lambda script: next(states) if "fb_editable" in script else "",
    )
    orig_req = reader.require_active
    reader.require_active = lambda p, s: None
    try:
        assert reader.ensure_cell_editable(fake_page, config.SHEET_MAPPINGS[1].target_sheet, "A1785", timeout_s=2.0) is False
    finally:
        reader.require_active = orig_req

    blocked_page = SimpleNamespace(
        url=config.DOC_URL,
        evaluate=lambda script: (
            {"has_editor": True, "cur_ref": "A1785", "fb_editable": "false", "bold_disabled": "true"}
            if "fb_editable" in script
            else "数据加载中，请稍后重试"
        ),
    )
    reader.require_active = lambda p, s: None
    try:
        with pytest.raises(RuntimeError, match="数据加载中"):
            reader.ensure_cell_editable(blocked_page, config.SHEET_MAPPINGS[1].target_sheet, "A1785", timeout_s=1.0)
    finally:
        reader.require_active = orig_req
    assert "耗时分析" not in history_ui._details(
        SimpleNamespace(kind="同步", modified=1700000000, key="a" * 32, backup=False, latest=True,
                        audit_path=None, report=report)
    )


@pytest.mark.parametrize("style_only,cancel", [(False, False), (True, False), (False, True)])
def test_review_actions_are_single_use_and_chat_bound(source, online, monkeypatch, style_only, cancel):
    gr = MagicMock()
    gr.update.side_effect = lambda **kw: kw
    monkeypatch.setitem(sys.modules, "gradio", gr)
    bar = ui.ChatUploadBar(show_progress=True, register_file=lambda p: "token", report_root=source.parent)
    session, history, state = _turn(bar, source)
    remaining = [dict(sheet=config.PERIOD_SHEETS["cheng3_1"], count=int(not style_only),
                      details=0, summary=int(not style_only), clear=0, style=style_only)]
    token = dict(action="resume", remaining=remaining)
    review = dict(state="remaining", ticket=token, remaining=remaining)
    online.run.return_value = dict(online.report, status="needs_review", apply=True, backup="backup.json.gz",
                                   backup_sha256="digest", review=review)
    hist, card, rec, nonce, _, restore, confirm, _, no, *_ = list(bar.auto_upload(session, history, state))[-1]
    assert nonce and no["value"] == "不了" and restore["value"] == "恢复同步前数据"
    assert confirm["value"] == ("修复格式" if style_only else "继续续传")
    assert ("需修复格式" if style_only else "需更新汇总") in hist[-1]["content"]
    run = Mock(return_value=("续传完成", None))
    monkeypatch.setattr(ui, "_recover", run)
    if cancel:
        close = Mock()
        monkeypatch.setattr(ui.edge, "release_idle", close)
        messages = bar._dismiss_recovery(session, hist, rec, nonce)[0]
        assert messages[-2]["content"] == "不了" and "已取消" in messages[-1]["content"]
        close.assert_called_once()
    else:
        notice, done = list(bar._confirm_recovery(session, hist, rec, nonce))
        assert notice[0][-2]["content"] == confirm["value"] and "分钟" in notice[0][-1]["content"]
        assert "续传完成" in done[0][-1]["content"]
    list(bar._confirm_recovery(session, hist, rec, nonce))
    assert run.call_count == int(not cancel)


def test_partial_summary_uses_per_sheet_batches_and_changed_rows(online):
    r = dict(online.report, status="needs_review", verified_rows=1, batches=[
        dict(sheet=config.SHEET_MAPPINGS[0].target_sheet, start=5, end=5)])
    r["sheets"][0]["new"] = 1
    r["period_sheets"][0].update(action="replace", count=28, changed_rows=1)
    short = ui.chat_summary_text(r)
    assert "1# 已验证 1 行" in short and "2# 1 行待核查" in short
    assert "待更新 1 行" in short and "28 行" not in short


def test_console_shows_latest_outcome_for_same_backup_only(monkeypatch):
    key = "b" * 32
    path = ui.Path(key) / "backup.json.gz"
    original = dict(status="needs_review", checkpoint=str(path.with_name("audit.json")),
                    backup_sha256="digest", source_sha256="source")
    monkeypatch.setattr(ui.recovery, "latest", lambda: (path, original, {}))
    from agent.yongfeng.sheet_sync.records import Record
    child = dict(status="verified", parent_run=key, source_sha256="digest", action="resume")
    unrelated = dict(child, source_sha256="different", action="restore")
    monkeypatch.setattr(ui.history_ui, "history", lambda: [Record("c", 2, unrelated), Record("d", 1, child)])
    _, meta = ui.sync_console_card(None)
    assert "续传已验收" in meta["chat_summary"] and "待核查" not in meta["chat_summary"]
    assert original["status"] == "needs_review"


@pytest.mark.parametrize("error", ["net::ERR_CONNECTION_RESET", "TargetClosedError", "Timeout 3000ms exceeded",
                                   r"文件异常 C:\Users\demo\audit.json"])
def test_recovery_errors_do_not_leak_details(error, monkeypatch):
    monkeypatch.setattr(ui.recovery, "bound_backup", Mock(side_effect=RuntimeError(error)))
    message, ticket = ui._recover("resume")
    assert ticket is None and error not in message and "已停止" in message


def test_production_target_does_not_accept_test_uploads():
    from agent.intent_policy import requested_yongfeng_sinter_upload as upload
    assert upload("生成烧结矿报表并同步到正式表")
    assert not upload("生成烧结矿报表并上传到腾讯文档测试表")
    assert not upload("同步测试表")


def test_unconfigured_target_disables_upload(monkeypatch):
    from agent.core import SteelCoilAgent
    monkeypatch.setattr(config, "DOC_URL", "")
    result = SteelCoilAgent._attach_yongfeng_upload_note({"summary_text": "已生成"}, "生成烧结矿报表并上传")
    assert result["tencent_docs_auto_upload"] is False
    assert "YONGFENG_SHEET_ID" in result["summary_text"]
