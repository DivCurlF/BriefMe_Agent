"""离线验证镔鑫同步。使用当前任务的临时附件，不打开 Edge。"""
from dataclasses import replace
from pathlib import Path
import re
import sys
from unittest.mock import MagicMock, Mock

import pytest

from agent import artifacts
from agent.scrap.sheet_sync import capture, config, html_writer, reader, service, ui_bridge as ui
from agent.scrap.sheet_sync.models import Verification
from agent.yongfeng.sheet_sync import progress, speed, ui_bridge as yf

PROMPT = "生成并上传 2026-12-14 到 2026-12-16 的【镔鑫】废钢检判统计表+周报"


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", tmp_path / "history.json")
    forbidden = Mock(side_effect=AssertionError("禁止真实浏览器"))
    monkeypatch.setattr(service.session, "execute", forbidden)
    yield
    forbidden.assert_not_called()


@pytest.fixture
def report(tmp_path):
    shots = []
    for name, count in zip(config.CAPTURE_SPECS, (34, 23, 6, 3, 2)):
        path = tmp_path / f"镔鑫废钢检判_{name}.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n")
        shots.append(dict(name=name, path=str(path), count=count, width=7093, height=2876))
    return dict(status="verified", append_rows=17, skipped_rows=17, append_seq=64,
                start_date="2026-12-14", end_date="2026-12-16",
                weekly_report=dict(text='周报 <废钢>\n"原文" & 100%', captures=shots))


@pytest.fixture
def bar(monkeypatch):
    gr = MagicMock()
    gr.update.side_effect = lambda **kw: kw
    gr.Button.side_effect = lambda *a, **kw: MagicMock()
    monkeypatch.setitem(sys.modules, "gradio", gr)
    return yf.ChatUploadBar(show_progress=True, register_file=Mock(side_effect=lambda path: Path(path).stem))


def turn(bar, local, message=PROMPT, reason="", tool=ui.TOOL):
    run = artifacts.new_run("镔鑫钢铁", "废钢检判", message)
    artifacts.register_artifacts_from_result(run, tool, dict(
        xlsx_path=str(local.path), txt_path=str(local.txt), upload_blocked_reason=reason))
    artifacts.finalize_run(run, "success")
    session = {"chat_tasks": {run.run_id: {"user_message": message}}}
    artifacts.sync_current_run(session, artifacts.run_from_dict(run.to_dict()))
    state = {}
    bar.begin(state, run.run_id)
    return session, [{"role": "user", "content": message}], state


def test_sources_are_exact_current_pair(local, bar, tmp_path):
    session, _, _ = turn(bar, local)
    run = session["current_run"]
    assert ui.generated_scrap_artifacts(session) == (str(local.path), str(local.txt))
    assert all(a["source_tool"] == ui.TOOL for a in run["artifacts"])
    other = tmp_path / "elsewhere" / "周报.txt"
    other.parent.mkdir()
    other.write_text("old")
    run["artifacts"][-1]["path"] = str(other)
    run["artifacts"].append(dict(source_tool="output_scan", path=str(local.txt)))
    assert ui.generated_scrap_artifacts(session) == (str(local.path), None)
    run["status"] = "running"
    assert ui.generated_scrap_artifacts(session) is None
    run["status"] = "success"
    run["artifacts"][0]["source_tool"] = "other"
    assert ui.generated_scrap_artifacts(session) is None


def test_card_five_shots_and_tokens(local, report):
    tokens = {}

    def register(path):
        token = f"t{len(tokens)}"
        tokens[token] = path
        return token

    html = ui.result_card(report, local.path, local.txt, register)
    assert html.count('class="sinter-card ') == 1
    assert "同步完成" in html and "第 64 期" in html and "2026-12-14 至 2026-12-16" in html
    for label in ("打开腾讯文档", "定位 Excel", "定位周报.txt", "查看同步详情", "废钢检判周报文案",
                  "复制文案", "周报高清截图 · 共 5 张", "34 车", "23 车"):
        assert label in html
    assert "7093×2876" not in html and "sinter-shot-meta" not in html
    assert 'data-briefme-copy-text="周报 &lt;废钢&gt;&#10;&quot;原文&quot; &amp; 100%"' in html
    assert '<pre class="sinter-weekly-text">' in html and "<废钢>" not in html
    assert html.count("scrap-shot-all") == 1 and html.count("sinter-shot-card") == 5
    assert html.count("scrap-shot-frame") == 5
    assert html.index("scrap-shot-all") < html.index("全量") < html.index("精炉料一")
    assert html.count('loading="lazy"') == 5 and html.count("查看原图") == 5
    for index, item in enumerate(report["weekly_report"]["captures"], 2):
        token = f"t{index}"
        assert item["name"].split("_")[1] in html and tokens[token] == item["path"]
        assert html.count(f'/briefme/file?token={token}"') == 3
        assert f'data-briefme-copy-image-token="{token}"' in html
        assert f'data-briefme-file-token="{token}"' in html
    assert not any(label in html for label in ("检查续传", "检查恢复", "TSV", "确认执行"))
    assert "新增 17 车，跳过 17 车" in ui.chat_summary_text(report)


def test_partial_and_failed_capture(local, report, bar):
    shots = report["weekly_report"]["captures"]
    shots.pop(2)
    shots[-1]["count"] = 0
    html = ui.result_card(report, local.path, local.txt, bar.register_file)
    assert "共 3 张" in html and "精炉料二" not in html and "重废" not in html
    report["capture_error"] = "render timeout"
    for remaining in (3, 0):
        if not remaining:
            report["weekly_report"] = {}
        html = ui.result_card(report, local.path, local.txt, bar.register_file)
        assert "同步完成" in html and "双表已验收" in html and "复制文案" in html
        assert "sinter-weekly-warn" in html and "响应超时" in html
        assert html.count("复制图片") == remaining
    report.update(status="unchanged", append_rows=0, skipped_rows=34, append_seq=None, period_seq=63, last_seq=64)
    text = ui.chat_summary_text(report)
    assert "已一致" in text and "跳过 34 车" in text and "第 63 期" in text


def test_dispatch_registers_only_this_run_once(local, bar, report, monkeypatch):
    session, history, state = turn(bar, local)
    sync = Mock(return_value=report)
    monkeypatch.setattr(service, "sync", sync)
    monkeypatch.setattr(yf, "_chat_sync", Mock(side_effect=AssertionError))
    assert bar.outputs[-3:] == (bar.no, bar.yes, bar.token)
    action = bar.auto_upload(session, history, state)
    first = next(action)
    sync.assert_not_called()
    assert "Edge" in first[0][-1]["content"]
    final = next(action)
    sync.assert_called_once_with(str(local.path), str(local.txt), apply=True)
    assert len(final) == 1 + len(bar.outputs) and "同步完成" in final[1]
    assert final[2:4] == (None, "") and final[-1] == ""
    assert all(not button["interactive"] and "is-hidden" in button["elem_classes"] for button in final[4:-1])
    assert bar.register_file.call_count == 7
    assert session["current_run"] == artifacts.load_artifact_history()[0] == session["recent_runs"][0]
    images = [a for a in session["current_run"]["artifacts"] if a["kind"] == "image"]
    assert [a["path"] for a in images] == [s["path"] for s in report["weekly_report"]["captures"]]
    assert all(a["source_tool"] == ui.TOOL for a in images)
    assert list(bar.auto_upload(session, history, state)) == [bar.gr.skip.return_value]
    sync.assert_called_once()


@pytest.mark.parametrize("when", ["before_sync", "during_sync"])
def test_switched_run_cannot_receive_old_reply_or_png(local, bar, report, monkeypatch, when):
    session, history, state = turn(bar, local)
    newer = {"run_id": "second", "status": "success", "artifacts": []}

    def switch(*args):
        bar.begin(state, "second")
        session.update(current_run=newer, messages=[])
        return report

    sync = Mock(side_effect=switch)
    monkeypatch.setattr(ui, "run_chat_sync", sync)
    action = bar.auto_upload(session, history, state)
    next(action)
    if when == "before_sync":
        switch()
    assert not list(action)
    assert sync.call_count == int(when == "during_sync")
    assert session["current_run"] == newer and not newer["artifacts"] and session["messages"] == []
    assert artifacts.load_artifact_history() == []
    bar.register_file.assert_not_called()


def test_local_pending_and_blocked_never_sync(local, bar, monkeypatch):
    sync = Mock(side_effect=AssertionError)
    monkeypatch.setattr(ui, "run_chat_sync", sync)
    session, _, state = turn(bar, local, PROMPT.replace("并上传", ""))
    assert list(bar.auto_upload(session, [{"role": "user", "content": PROMPT}], state)) == [bar.gr.skip.return_value]
    session, history, state = turn(bar, local, reason="用友取数失败，暂停自动上传。")
    session["pending_auth"] = {"tool_name": ui.TOOL}
    assert list(bar.auto_upload(session, history, state)) == [bar.gr.skip.return_value]
    session.pop("pending_auth")
    final, = bar.auto_upload(session, history, state)
    assert "已拦截" in final[1] and "用友取数失败" in final[0][-1]["content"]
    session, history, state = turn(bar, local)
    session["current_run"]["artifacts"].pop()
    final, = bar.auto_upload(session, history, state)
    assert "未找到本轮" in final[1]
    sync.assert_not_called()


def test_yongfeng_dispatch_unchanged(local, bar, monkeypatch):
    session, history, state = turn(bar, local, "生成并上传永锋烧结矿准确率报表", tool="yongfeng_export_report")
    sync = Mock(return_value="永锋完成")
    monkeypatch.setattr(yf, "_chat_sync", sync)
    monkeypatch.setattr(yf.estimates, "notice", lambda *a: "")
    monkeypatch.setattr(ui, "run_chat_sync", Mock(side_effect=AssertionError))
    frames = list(bar.auto_upload(session, history, state))
    assert frames[-1][0][-1]["content"] == "永锋完成"
    sync.assert_called_once()
    html = progress.progress_card("正在写入", "主表", 1, False)
    assert "第 2/4 步" in html and "副表" in html and "扩容" not in html


def test_resume_and_stream_stages(local, report, bar, monkeypatch):
    from agent import core

    session, history, state = turn(bar, local)
    run = session["current_run"]
    run.update(status="running", artifacts=[])
    session["pending_auth"] = dict(tool_name=ui.TOOL, tool_args={}, user_message=PROMPT)
    agent = object.__new__(core.SteelCoilAgent)
    agent._tool_scrap_inlet_outlet = Mock(return_value=dict(
        xlsx_path=str(local.path), txt_path=str(local.txt), summary_text="已生成"))
    monkeypatch.setattr(core.credential_store, "missing_systems", lambda _: [])
    reply, session = agent.resume_pending_auth(session)
    assert "回复后自动上传" in reply and not session.get("pending_auth")
    session["current_run"]["status"] = "success"

    def sync(*args):
        for stage in ui.STAGES:
            speed.progress("处理" + stage, stage=stage)
        return report

    monkeypatch.setattr(ui, "run_chat_sync", sync)
    submit, resume = Mock(), Mock()
    bar.bind([submit, resume], object(), object())
    handler = resume.then.call_args.args[0]
    assert handler is submit.then.call_args.args[0]
    frames = list(handler(session, history, state))
    cards = [f[0] for f in frames if f[0]]
    assert all(len(f) == len(bar.outputs) + len(bar.progress.outputs) + 1 for f in frames)
    assert all(any(f"第 {i}/6 步" in card and "处理" + stage in card for card in cards)
               for i, stage in enumerate(ui.STAGES, 1))
    percents = [int(re.search(r"(\d+)%", card)[1]) for card in cards]
    assert percents == sorted(percents) and percents[-1] > percents[0]
    assert "同步完成" in frames[-2][len(bar.progress.outputs) + 1]


@pytest.mark.parametrize("exc,hint", [
    (ui.ProfileLockError, "占用"), (ui.LoginTimeoutError, "登录超时"), (RuntimeError, "切勿直接重试"),
])
def test_chat_sync_human_errors(monkeypatch, local, exc, hint):
    monkeypatch.setattr(service, "sync", Mock(side_effect=exc("internal error")))
    summary = ui.chat_summary_text(ui.run_chat_sync(local.path, local.txt))
    assert hint in summary and "internal error" not in summary


def test_pending_audit_error_is_clear_in_chat(local, bar):
    report = {
        "status": "needs_review",
        "errors": [r"上次操作待核查，禁止自动重放。请核查并归档 C:\Users\demo\audit.json"],
    }
    text = ui.chat_summary_text(report)
    assert "上次同步记录待核查" in text and "audit.json" not in text and "切勿直接重试" in text
    card = ui.result_card(report, local.path, local.txt, bar.register_file)
    assert "停止原因：上次同步记录待核查" in card
    assert "本次同步未完成，写入状态待核查" in card and "本次未上传" not in card


def test_raw_value_error_sanitized_and_markdown_tilde_escaped(monkeypatch, local):
    for raw in (
        r"time data 'bad' does not match",
        r"读取失败 C:\secret\file.xlsx",
        "读取失败 C:/secret/report.txt",
        "读取失败 /etc/secret/report.txt",
        "读取失败 a.csv",
    ):
        monkeypatch.setattr(service, "sync", Mock(side_effect=ValueError(raw)))
        report = ui.run_chat_sync(local.path, local.txt)
        summary = ui.chat_summary_text(report)
        assert "time data" not in summary and "secret" not in summary and "a.csv" not in summary
    tilde_report = {"status": "blocked", "errors": ["2026-12-19 冲突：~abc~ 值异常"]}
    summary = ui.chat_summary_text(tilde_report)
    assert "~" not in summary and "～abc～" in summary


def test_auto_upload_passes_recorded_hashes_and_blocks_overwritten_files(local, bar, monkeypatch):
    session, history, state = turn(bar, local)
    run = session["current_run"]
    run["artifacts"][0]["metadata"]["sha256"] = "expected_xlsx_hash"
    run["artifacts"][1]["metadata"]["sha256"] = "expected_txt_hash"
    sync = Mock(side_effect=ValueError("本地统计表文件已发生变化，请重新生成后再上传"))
    monkeypatch.setattr(service, "sync", sync)
    frames = list(bar.auto_upload(session, history, state))
    sync.assert_called_once_with(
        str(local.path), str(local.txt), apply=True,
        expected_sha256="expected_xlsx_hash", expected_txt_sha256="expected_txt_hash",
    )
    assert "已拦截" in frames[-1][1] and "本地统计表文件已发生变化" in frames[-1][0][-1]["content"]


@pytest.mark.parametrize("err_msg,expected", [
    ("Target page, context or browser has been closed", "浏览器窗口已关闭"),
    ("等待腾讯文档登录超时", "登录已失效"),
    ("工作表数量或名称不匹配", "工作表数量或名称不匹配"),
])
def test_chat_sync_surfaces_concise_stop_reason(monkeypatch, local, err_msg, expected):
    monkeypatch.setattr(service, "sync", Mock(side_effect=RuntimeError(err_msg)))
    report = ui.run_chat_sync(local.path, local.txt)
    summary = ui.chat_summary_text(report)
    assert expected in summary and "切勿直接重试" in summary


def test_service_stages_and_partial_render(local, history, monkeypatch, tmp_path):
    assert "font-family:" not in html_writer.build_inlet(local.days)[0]
    assert "font-family:等线;" in html_writer.build_outlet(local.period)[0]
    monkeypatch.setattr(config, "sync_root", lambda: tmp_path / "audit")
    monkeypatch.setattr(reader, "grid", Mock())
    monkeypatch.setattr(reader, "check_document", Mock())
    monkeypatch.setattr(reader, "read_history", Mock(return_value=replace(history, inlet_max=101, outlet_max=610)))
    monkeypatch.setattr(reader, "read_range", Mock())
    monkeypatch.setattr(reader, "read_days", Mock(return_value=local.days))
    monkeypatch.setattr(service, "ensure_row_capacity", Mock())
    monkeypatch.setattr(service, "_paste", Mock())
    monkeypatch.setattr(service.verify, "verify_inlet", Mock(return_value=Verification(config.INLET_SHEET, 101, 104)))
    monkeypatch.setattr(service.verify, "verify_outlet", Mock(return_value=Verification(config.OUTLET_SHEET, 609, 617)))
    monkeypatch.setattr(capture, "build_tables", Mock(return_value={
        "01_全量": ("table", 4), "02_精炉料一": ("table", 2), "05_重废": ("table", 2)}))
    size = {"width": 800, "height": 400}
    monkeypatch.setattr(capture, "render_table_html_to_png", Mock(side_effect=[size, ValueError("超时"), size]))
    monkeypatch.setattr(service, "session", Mock(execute=lambda opener, callback, **kwargs: callback(Mock())))
    events = Mock()
    monkeypatch.setattr(speed, "progress", events)
    report = service.sync(local.path, local.txt, apply=True)
    stages = [c.kwargs["stage"] for c in events.call_args_list]
    assert tuple(dict.fromkeys(stages)) == ui.STAGES and stages.count("扩容") == 2
    assert report["status"] == "verified" and report["period_seq"] == 64
    assert "精炉料一" in report["capture_error"] and report["weekly_report"]["text"] == local.text
    assert [s["name"] for s in report["weekly_report"]["captures"]] == ["01_全量", "05_重废"]


def test_gradio_submission_and_registered_png_routes(local, report, monkeypatch, tmp_path):
    """走真实 Gradio 绑定及内存 ASGI 路由，替换模型、浏览器和桌面操作。"""
    monkeypatch.setenv("GRADIO_ANALYTICS_ENABLED", "False")
    import app
    from agent.yongfeng.sheet_sync import period_capture
    from starlette.testclient import TestClient

    def chat(message, session, **kwargs):
        assert message == PROMPT
        run = artifacts.run_from_dict(session["current_run"])
        artifacts.register_artifacts_from_result(run, ui.TOOL, dict(xlsx_path=local.path, txt_path=local.txt))
        artifacts.sync_current_run(session, run)
        return "报表已生成", session

    monkeypatch.setattr(app, "SteelCoilAgent", Mock(return_value=Mock(chat=chat)))
    monkeypatch.setattr(app, "_save_download_dir_preference", lambda _: None)
    monkeypatch.setattr(app, "_load_download_dir_preference", lambda: "")
    monkeypatch.setattr(app, "_legacy_run_from_scan", lambda: None)
    monkeypatch.setattr(app, "_scan_latest_artifacts", lambda: (None, None, []))
    monkeypatch.setattr(app, "_FILE_SELECTION_TARGETS", {})
    monkeypatch.setattr(app, "_reveal_file_in_folder", Mock())
    monkeypatch.setattr(period_capture, "copy_png_to_windows_clipboard", Mock())
    monkeypatch.setattr(service, "sync", Mock(return_value=report))
    demo = app.build_ui()
    handlers = {getattr(dep.fn, "__name__", ""): dep for dep in demo.fns.values()}
    state = {}
    first = handlers["_sync_append"].fn(PROMPT, [], state)
    assert len(first) == len(handlers["_sync_append"].outputs)
    route = handlers["_cancelled_route_handler"].fn
    frames = list(route("", first[1], {}, "", None, "镔鑫钢铁", "废钢检判", "", state))
    history, _, session = frames[-1][:3]
    assert session["current_run"]["status"] == "success"
    result = list(handlers["ask"].fn(session, history, state))
    service.sync.assert_called_once_with(str(local.path), str(local.txt), apply=True)
    card = next(value for frame in result for value in frame
                if isinstance(value, str) and "scrap-weekly-shots" in value)
    assert ".scrap-weekly-shots .scrap-shot-all" in app.CUSTOM_CSS
    assert "grid-column: 1 / -1" in app.CUSTOM_CSS
    tokens = re.findall(r'data-briefme-copy-image-token="([^"]+)"', card)
    assert len(tokens) == 5
    client = TestClient(demo.app)
    for token, shot in zip(tokens, report["weekly_report"]["captures"]):
        path = Path(shot["path"])
        assert client.get(f"/briefme/file?token={token}").content == path.read_bytes()
        assert client.post(f"/briefme/copy-image?token={token}").json() == {"ok": True}
        period_capture.copy_png_to_windows_clipboard.assert_called_with(path)
        assert client.get(f"/briefme/open-file?token={token}").json() == {"ok": True}
        app._reveal_file_in_folder.assert_called_with(path)
    img_summary, gallery_items, _ = handlers["_refresh_upload_outputs"].fn(session)
    assert "5 张周报截图" in img_summary and "错判图" not in img_summary
    assert [p for p, _ in gallery_items] == [s["path"] for s in report["weekly_report"]["captures"]]


def test_blocked_draft_and_skipped_types_card(local, report, bar):
    report["weekly_report"]["skipped_types"] = ["重废"]
    ok_html = ui.result_card(report, local.path, local.txt, bar.register_file)
    assert "本期无「重废」车次，已自动跳过" in ok_html
    assert "data-briefme-copy-text=" in ok_html

    blocked = {"status": "blocked", "errors": ["2026-12-16 存在 1 处冲突：苏A1 用友扣杂不一致（腾讯文档 156，本地 空）"]}
    blocked_html = ui.result_card(blocked, local.path, local.txt, bar.register_file)
    assert "查看本地未核验草稿（本次未上传）" in blocked_html
    assert "data-briefme-copy-text=" not in blocked_html
    assert "苏A1 用友扣杂不一致" in ui.chat_summary_text(blocked)


def test_mixed_business_dispatch_and_yongfeng_stale_guard(local, bar, monkeypatch):
    # 混跑：同时包含镔鑫与永锋产物，但用户明确只上传永锋 -> 走永锋，不走镔鑫
    msg = "生成镔鑫废钢检判统计表和永锋烧结报表，只上传永锋报表"
    session, history, state = turn(bar, local, msg)
    session["current_run"]["artifacts"].append(
        {"source_tool": "yongfeng_export_report", "path": str(local.path), "kind": "xlsx"}
    )
    yf_sync = Mock(return_value="永锋完成")
    bx_sync = Mock(side_effect=AssertionError("不应触发镔鑫上传"))
    monkeypatch.setattr(yf, "_chat_sync", yf_sync)
    monkeypatch.setattr(yf.estimates, "notice", lambda *a: "")
    monkeypatch.setattr(ui, "run_chat_sync", bx_sync)
    frames = list(bar.auto_upload(session, history, state))
    assert frames[-1][0][-1]["content"] == "永锋完成"
    yf_sync.assert_called_once()

    # 歧义：两者皆含正向上传意图 -> 失败关闭
    ambig = "生成并上传镔鑫废钢检判统计表和永锋烧结报表"
    session2, history2, state2 = turn(bar, local, ambig)
    session2["current_run"]["artifacts"].append(
        {"source_tool": "yongfeng_export_report", "path": str(local.path), "kind": "xlsx"}
    )
    yf_sync.reset_mock()
    assert list(bar.auto_upload(session2, history2, state2)) == [bar.gr.skip.return_value]
    yf_sync.assert_not_called()

    # P1-7：永锋执行期间 state 与 session 同时切到新任务 B，旧任务不得覆盖 B
    session3, history3, state3 = turn(bar, local, "生成并上传永锋烧结矿准确率报表", tool="yongfeng_export_report")
    def switch_during_sync(ticket):
        bar.begin(state3, "run-B")
        session3["current_run"] = {"run_id": "run-B", "status": "success", "artifacts": []}
        return "旧永锋完成"
    monkeypatch.setattr(yf, "_chat_sync", switch_during_sync)
    action = bar.auto_upload(session3, history3, state3)
    next(action)
    assert list(action) == []
    bar.gr.Info.assert_called()


def test_normalize_dpr_targets_effective_2x(monkeypatch, tmp_path):
    import base64
    from io import BytesIO
    from PIL import Image
    from agent.yongfeng.sheet_sync import period_capture

    probe_buf = BytesIO()
    Image.new("RGB", (150, 150), "white").save(probe_buf, format="PNG")
    probe_b64 = base64.b64encode(probe_buf.getvalue()).decode("ascii")

    buf = BytesIO()
    Image.new("RGB", (2000, 400), "white").save(buf, format="PNG")
    png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    sent = []
    cdp = Mock()
    def send(method, params):
        sent.append(params)
        return {"data": probe_b64 if params["clip"]["width"] == 100.0 else png_b64}
    cdp.send.side_effect = send

    render_page = MagicMock()
    render_page.locator.return_value.first.bounding_box.return_value = {"x": 0, "y": 0, "width": 1000.0, "height": 200.0}
    render_page.evaluate.side_effect = [1.0, None]
    ctx = MagicMock()
    ctx.new_page.return_value = render_page
    ctx.new_cdp_session.return_value = cdp

    out = tmp_path / "shot.png"
    info = period_capture.render_table_html_to_png(ctx, "<table><tr><td>1</td></tr></table>", out,
                                                   scale=2, require_scale=True, normalize_dpr=True)
    assert len(sent) == 2 and abs(sent[1]["clip"]["scale"] - (2.0 / 1.5)) < 1e-6
    assert info["width"] == 2000 and info["height"] == 400
