"""副表自动截图与周报准确率文案测试（完全离线）。"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import config, period_capture, service, ui_bridge as ui
from agent.yongfeng.sheet_sync.xlsx_reader import RawSheet
from test_sheet_sync_period import make_source, raw_sheet, records

P1 = config.PERIOD_SHEETS["cheng3_1"]
P2 = config.PERIOD_SHEETS["203a_2"]
NOTE = "统计方法说明"


def test_compute_accuracy_pct_and_weekly_report_format():
    assert period_capture.compute_accuracy_pct("2.31") == "97.69"
    assert period_capture.compute_accuracy_pct("1.83") == "98.17"
    assert period_capture.compute_accuracy_pct("1.89") == "98.11"
    assert period_capture.compute_accuracy_pct("1.79") == "98.21"
    assert period_capture.compute_accuracy_pct(None) is None
    assert period_capture.compute_accuracy_pct("bad") is None

    period_sheets = [
        dict(sheet=P1, action="unchanged", count=28, start_date="2026/12/16", end_date="2026/12/20",
             summary_row=33, totals=("1.83", "0.26", "2.64", "1.96", "2.20", "2.11")),
        dict(sheet=P2, action="replace", count=29, start_date="2026/12/16", end_date="2026/12/20",
             summary_row=34, totals=("2.31", "0.30", "1.43", "4.76", "3.18", "1.88")),
    ]
    captures = {
        P2: {"path": "downloads/yongfeng/r_成203A_2#副表.png", "width": 4674, "height": 1602, "range": "A1:S34"},
        P1: {"path": "downloads/yongfeng/r_成3_1#副表.png", "width": 4674, "height": 1558, "range": "A1:S33"},
    }
    weekly = period_capture.build_weekly_report(period_sheets, captures=captures)
    assert weekly is not None
    assert weekly["text"] == (
        "【烧结矿粒度识别-第一批】\n"
        "准确率：成203A点位烧结矿识别准确率97.69%；\n"
        "成3点位烧结矿识别准确率98.17%；"
    )
    assert [item["key"] for item in weekly["items"]] == ["203a_2", "cheng3_1"]
    assert weekly["items"][0]["image_name"] == "r_成203A_2#副表.png"
    assert weekly["items"][0]["width"] == 4674
    assert weekly["items"][1]["image_name"] == "r_成3_1#副表.png"
    assert weekly["items"][1]["range"] == "A1:S33"


def test_style_captured_html_preserves_explicit_tdoc_borders_and_can_capture_guard():
    raw = '<html><style>.td1 { border: .5pt solid #808080; }</style><table></table></html>'
    styled = period_capture.style_captured_html(raw)
    assert styled.index("#dfe3ea") < styled.index(".td1 { border: .5pt solid #808080; }")

    plain = "<table><tr><td>x</td></tr></table>"
    assert period_capture.style_captured_html(plain).startswith("<style>")

    assert period_capture.can_capture(None) is False
    assert period_capture.can_capture(SimpleNamespace(url=config.DOC_URL)) is False
    fake_pw_page = SimpleNamespace(
        url=config.DOC_URL,
        evaluate=lambda *a, **kw: None,
        locator=lambda *a, **kw: None,
        wait_for_timeout=lambda *a, **kw: None,
        keyboard=SimpleNamespace(press=lambda *a, **kw: None),
        context=SimpleNamespace(new_page=lambda: None),
    )
    assert period_capture.can_capture(fake_pw_page) is True


@pytest.fixture
def capture_env(tmp_path, monkeypatch):
    sources = {config.SHEET_MAPPINGS[0].key: records(3), config.SHEET_MAPPINGS[1].key: records(2)}
    source = make_source(tmp_path / "烧结矿颗粒度准确率统计_2026-12-11_2026-12-11.xlsx", sources)
    page = SimpleNamespace(
        url=config.DOC_URL,
        evaluate=lambda *a, **kw: None,
        locator=lambda *a, **kw: None,
        wait_for_timeout=lambda *a, **kw: None,
        keyboard=SimpleNamespace(press=lambda *a, **kw: None),
        context=SimpleNamespace(new_page=lambda: None),
    )
    remote = {m.target_sheet: raw_sheet(m.target_sheet, sources[m.key], summary=False)
              for m in config.SHEET_MAPPINGS}
    remote.update({s: raw_sheet(s, records(1, day=10)) for s in (P1, P2)})
    remote[NOTE] = RawSheet(NOTE, {})
    limits = {s: 30 for s in remote}
    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(service.verify, "check_document", lambda p: config.validate_doc_url(p.url))
    monkeypatch.setattr(service.verify, "snapshot", lambda p, directory: deepcopy(remote))
    monkeypatch.setattr(service.capacity, "detect_max_physical_row", lambda p, sheet, hint: limits[sheet])
    monkeypatch.setattr(service.verify, "require_empty", Mock())
    monkeypatch.setattr(service.writer, "write_batch", Mock())
    monkeypatch.setattr(service.reader, "ensure_row_loaded", Mock(return_value=True))
    monkeypatch.setattr(service.capacity, "ensure_row_capacity", Mock(return_value={"after_max": 30, "expanded": False}))

    def update(p, plan, before, directory, **kw):
        remote[plan.sheet] = raw_sheet(plan.sheet, plan.rows)
        return {"borders": True}

    monkeypatch.setattr(service.period_writer, "replace_period", Mock(side_effect=update))
    capture_mock = Mock(side_effect=lambda p, src, period_sheets, *, fit_rows: {
        P2: {"path": str(tmp_path / "shot_2.png"), "width": 4674, "height": 1602, "range": "A1:S7"},
        P1: {"path": str(tmp_path / "shot_1.png"), "width": 4674, "height": 1558, "range": "A1:S8"},
    })
    monkeypatch.setattr(period_capture, "capture_period_screenshots", capture_mock)
    return SimpleNamespace(page=page, source=source, remote=remote, sources=sources, capture=capture_mock)


def test_capture_only_triggers_after_upload_not_preview(capture_env):
    # 1. 预演检查（apply=False）：绝不触发截图，也不生成周报截图卡片
    preview = service.run_sync(capture_env.page, capture_env.source, apply=False, use_export=True)
    assert preview["status"] == "preview", preview.get("error") or preview
    capture_env.capture.assert_not_called()
    assert "weekly_report" not in preview
    assert "period_captures" not in preview

    # 2. 实际上传（apply=True -> verified）：自动截取两张副表 PNG 并附带周报准确率文案
    verified = service.run_sync(capture_env.page, capture_env.source, apply=True, use_export=True)
    assert verified["status"] == "verified"
    assert capture_env.capture.call_count == 1
    assert capture_env.capture.call_args.kwargs["fit_rows"] is True
    assert verified["weekly_report"]["text"].startswith("【烧结矿粒度识别-第一批】\n准确率：成203A点位")
    assert len(verified["period_captures"]) == 2

    # 3. 上传幂等重跑（apply=True -> unchanged）：同样提供截图与周报文案
    unchanged = service.run_sync(capture_env.page, capture_env.source, apply=True, use_export=True)
    assert unchanged["status"] == "unchanged"
    assert capture_env.capture.call_count == 2
    assert capture_env.capture.call_args.kwargs["fit_rows"] is True
    assert unchanged["weekly_report"]["items"][0]["image_name"] == "shot_2.png"


@pytest.mark.parametrize("fit_rows", [True, False])
def test_row_height_precedes_copy_for_each_period(monkeypatch, tmp_path, fit_rows):
    page = SimpleNamespace(url=config.DOC_URL)
    calls = []
    entries = [dict(sheet=P1, summary_row=39), dict(sheet=P2, summary_row=40)]
    monkeypatch.setattr(period_capture.reader, "activate", Mock())
    monkeypatch.setattr(period_capture.reader, "_wait_sheet_idle", Mock())
    def wrap(p, sheet, row):
        assert row == (39 if sheet == P1 else 40)
        calls.append(("wrap", sheet))
        return "enabled"

    monkeypatch.setattr(period_capture.formatting, "ensure_summary_wrap", wrap)
    monkeypatch.setattr(period_capture.formatting, "auto_fit_period_rows",
                        lambda p, s: calls.append(("fit", s)))

    def copy(p, sheet, start, end):
        calls.append(("copy", sheet))
        return "日期 五区间平均误差"

    monkeypatch.setattr(period_capture.bulk, "copy_html", copy)
    monkeypatch.setattr(period_capture, "render_table_html_to_png", Mock(side_effect=lambda *a, **k: {}))
    page.context = Mock()
    period_capture.capture_period_screenshots(page, tmp_path / "local.xlsx", entries, fit_rows=fit_rows)
    assert calls == [(step, sheet) for sheet in (P2, P1)
                     for step in (["wrap", "fit", "copy"] if fit_rows else ["copy"])]
    assert all(e.get("summary_wrap") == ("enabled" if fit_rows else None) for e in entries)
    assert all(e.get("row_height") == ("auto" if fit_rows else None) for e in entries)


@pytest.mark.parametrize("failure", ["wrap", "height"])
def test_unconfirmed_height_does_not_capture_or_rewrite(monkeypatch, tmp_path, failure):
    page = SimpleNamespace(url=config.DOC_URL)
    entries = [dict(sheet=P2, summary_row=40)]
    report = dict(apply=True, status="verified", period_sheets=entries)
    monkeypatch.setattr(period_capture, "can_capture", lambda p: True)
    monkeypatch.setattr(period_capture.reader, "activate", Mock())
    monkeypatch.setattr(period_capture.reader, "_wait_sheet_idle", Mock())
    wrap = Mock(side_effect=TimeoutError("wrap") if failure == "wrap" else None, return_value="already_enabled")
    monkeypatch.setattr(period_capture.formatting, "ensure_summary_wrap", wrap)
    fit = Mock(side_effect=TimeoutError("menu"))
    monkeypatch.setattr(period_capture.formatting, "auto_fit_period_rows", fit)
    monkeypatch.setattr(period_capture.bulk, "copy_html", Mock())
    service._attach_weekly_captures(page, tmp_path / "local.xlsx", report, Mock())
    assert report["status"] == "verified"
    wrap.assert_called_once_with(page, P2, 40)
    if failure == "wrap":
        assert "汇总行换行未确认" in report["capture_error"]
        assert entries[0]["summary_wrap"] == "unconfirmed"
        fit.assert_not_called()
    else:
        assert "自动设置行高未确认" in report["capture_error"]
        assert entries[0]["row_height"] == "unconfirmed"
        fit.assert_called_once_with(page, P2)
    period_capture.bulk.copy_html.assert_not_called()


def test_capture_failure_never_downgrades_verified_sync(capture_env):
    capture_env.capture.side_effect = RuntimeError("canvas timeout")
    result = service.run_sync(capture_env.page, capture_env.source, apply=True, use_export=True)
    assert result["status"] == "verified", result.get("error") or result
    assert "canvas timeout" in result["capture_error"]
    assert result["weekly_report"]["text"].startswith("【烧结矿粒度识别-第一批】")
    assert "period_captures" not in result


def test_blocked_sync_never_triggers_capture(capture_env):
    # 制造主表数值冲突 -> status=blocked，绝不截图也不生成周报截图
    first_sheet = config.SHEET_MAPPINGS[0].target_sheet
    bad_rows = [records(1, day=11)[0]]
    capture_env.remote[first_sheet] = raw_sheet(
        first_sheet,
        [bad_rows[0].__class__(
            date_str=bad_rows[0].date_str,
            time_str=bad_rows[0].time_str,
            material=bad_rows[0].material,
            values=(9.99,) * 16,
            source_row_num=3,
        )],
        summary=False,
    )
    blocked = service.run_sync(capture_env.page, capture_env.source, apply=True, use_export=True)
    assert blocked["status"] == "blocked"
    capture_env.capture.assert_not_called()
    assert "weekly_report" not in blocked
    assert "period_captures" not in blocked


def test_result_card_and_summary_render_weekly_copy_and_shots():
    weekly = {
        "title": "【烧结矿粒度识别-第一批】",
        "text": "【烧结矿粒度识别-第一批】\n准确率：成203A点位烧结矿识别准确率97.69%；\n成3点位烧结矿识别准确率98.17%；",
        "items": [
            {
                "key": "203a_2", "sheet": P2, "point_name": "成203A点位", "short_label": "成203A（2#副表）",
                "avg_error": "2.31", "accuracy_pct": "97.69", "start_date": "2026/12/16", "end_date": "2026/12/20",
                "count": 29, "summary_row": 34, "range": "A1:S34",
                "image_path": "downloads/yongfeng/r_成203A_2#副表.png", "image_name": "r_成203A_2#副表.png",
                "width": 4674, "height": 1602,
            },
            {
                "key": "cheng3_1", "sheet": P1, "point_name": "成3点位", "short_label": "成3（1#副表）",
                "avg_error": "1.83", "accuracy_pct": "98.17", "start_date": "2026/12/16", "end_date": "2026/12/20",
                "count": 28, "summary_row": 33, "range": "A1:S33",
                "image_path": "downloads/yongfeng/r_成3_1#副表.png", "image_name": "r_成3_1#副表.png",
                "width": 4674, "height": 1558,
            },
        ],
    }
    report = {
        "status": "verified", "verified_rows": 57, "backup": "x.gz",
        "timings": {"total": 48.2}, "weekly_report": weekly,
    }
    tokens = {}

    def reg(path):
        tok = f"tok-{len(tokens) + 1}"
        tokens[tok] = path
        return tok

    card = ui.result_card({"path": "downloads/yongfeng/r.xlsx", "report": report}, reg)
    assert "副表截图 2 张" in card
    assert "data-briefme-copy-text=" in card
    assert "复制文案" in card
    assert "成203A（2#副表）" in card and "成3（1#副表）" in card
    assert "准确率 97.69%" in card and "准确率 98.17%" in card
    assert 'data-briefme-copy-image-token="tok-2"' in card
    assert 'src="/briefme/file?token=tok-2"' in card
    assert 'data-briefme-copy-image-token="tok-3"' in card

    text = ui.summary_text(report)
    assert "周报准确率文案：" in text and "97.69%" in text and "r_成203A_2#副表.png" in text

    warn_report = {
        "status": "verified", "verified_rows": 1, "capture_error": "render timeout",
        "weekly_report": {"title": weekly["title"], "text": weekly["text"], "items": []},
    }
    warn_card = ui.result_card({"path": "downloads/yongfeng/r.xlsx", "report": warn_report}, reg)
    assert "sinter-weekly-warn" in warn_card and "响应超时" in warn_card and "复制文案" in warn_card
    assert "render timeout" not in warn_card


def test_app_image_file_and_copy_routes_enforce_token_and_extension(monkeypatch, tmp_path):
    monkeypatch.setenv("GRADIO_ANALYTICS_ENABLED", "False")
    is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda p: p.name != ".env" and is_file(p))
    import app
    from starlette.testclient import TestClient

    monkeypatch.setattr(app, "YONGFENG_ROOT", tmp_path)
    monkeypatch.setattr(app, "reconcile_stale_running_runs", lambda _: [])
    monkeypatch.setattr(app, "_legacy_run_from_scan", lambda: None)
    monkeypatch.setattr(app, "_load_download_dir_preference", lambda: "")
    demo = app.build_ui()

    png_file = tmp_path / "shot.png"
    png_file.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
        b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    xlsx_file = tmp_path / "report.xlsx"
    xlsx_file.write_bytes(b"PK\x03\x04")

    png_tok = app._register_file_selection_target(str(png_file))
    xlsx_tok = app._register_file_selection_target(str(xlsx_file))

    client = TestClient(demo.app)
    ok = client.get(f"/briefme/file?token={png_tok}")
    assert ok.status_code == 200 and ok.headers["content-type"].startswith("image/png")
    assert ok.content == png_file.read_bytes()

    assert client.get(f"/briefme/file?token={xlsx_tok}").status_code == 403
    assert client.get("/briefme/file?token=missing-token").status_code == 404

    assert client.post(f"/briefme/copy-image?token={xlsx_tok}").status_code == 403
    assert client.post("/briefme/copy-image?token=missing-token").status_code == 404
    copied = Mock()
    monkeypatch.setattr(period_capture, "copy_png_to_windows_clipboard", copied)
    cp_ok = client.post(f"/briefme/copy-image?token={png_tok}")
    assert cp_ok.status_code == 200 and cp_ok.json() == {"ok": True}
    copied.assert_called_once_with(png_file.resolve())
