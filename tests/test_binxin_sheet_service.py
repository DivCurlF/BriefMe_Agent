from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.scrap.sheet_sync import config, reader, service
from agent.scrap.sheet_sync.models import Verification


@pytest.fixture
def offline(local, history, tmp_path, monkeypatch):
    root = tmp_path / "audit"
    grid = Mock()
    report = Mock(return_value={"text": local.text})
    monkeypatch.setattr(config, "sync_root", lambda: root)
    monkeypatch.setattr(reader, "check_document", Mock())
    monkeypatch.setattr(reader, "read_history", Mock(return_value=history))
    monkeypatch.setattr(reader, "grid", grid)
    monkeypatch.setattr(reader, "require_blank", Mock())
    monkeypatch.setattr(service.capture, "weekly_report", report)
    monkeypatch.setattr(service, "ensure_row_capacity", Mock())
    monkeypatch.setattr(service.verify, "verify_inlet", Mock(return_value=Verification(config.INLET_SHEET, 101, 104)))
    monkeypatch.setattr(service.verify, "verify_outlet", Mock(return_value=Verification(config.OUTLET_SHEET, 609, 617)))
    return SimpleNamespace(grid=grid, root=root, report=report, audit=root / "audit.json")


@pytest.mark.parametrize("side", ["inlet", "outlet"])
def test_joint_block(local, history, offline, side):
    if side == "inlet":
        history = replace(history, days=(local.days[-1],))
    else:
        history = replace(history, periods=(replace(history.periods[0], complete=False),))
    reader.read_history.return_value = history
    result = service.run_on_page(None, local, apply=True)
    assert result["status"] == "blocked"
    service.ensure_row_capacity.assert_not_called()
    offline.grid.paste_html.assert_not_called()
    offline.report.assert_not_called()
    assert not offline.audit.exists()


def test_unchanged_capture(local, history, offline):
    reader.read_history.return_value = replace(history, days=local.days, periods=(local.period,))
    result = service.run_on_page(None, local, apply=True)
    assert result["status"] == "unchanged"
    offline.report.assert_called_once_with(None, local, local.days)
    offline.grid.paste_html.assert_not_called()
    assert not offline.audit.exists()


def test_pending_before_paste_and_capture_error(local, history, offline):
    def paste(page, ref, html, tsv, *, expected_sheet):
        audit = json.loads(offline.audit.read_text(encoding="utf8"))
        assert audit["status"] == "pending"
        assert audit["operations"][-1]["first"] == int(ref[1:])
        assert audit["operations"][-1]["sheet"] == expected_sheet
        assert audit["operations"][-1]["status"] == "pending"
        assert config.Path(audit["snapshot"]).is_file()
        assert html and tsv

    offline.grid.paste_html.side_effect = paste
    offline.report.side_effect = RuntimeError("截图失败")
    result = service.run_on_page(None, local, apply=True)
    assert result["status"] == "verified" and result["capture_error"] == "截图失败"
    assert result["weekly_report"]["text"] == local.text
    assert len(result["verified"]) == 2
    assert [x.args[1] for x in offline.grid.paste_html.call_args_list] == ["A101", "A609"]
    assert json.loads(offline.audit.read_text(encoding="utf8"))["status"] == "verified"


def test_pending_no_replay(local, offline):
    service.verify.verify_outlet.side_effect = RuntimeError("保存中断")
    result = service.run_on_page(None, local, apply=True)
    assert result["status"] == "needs_review" and len(result["verified"]) == 1
    assert json.loads(offline.audit.read_text(encoding="utf8"))["status"] == "pending"
    second = service.run_on_page(None, local, apply=True)
    assert second["status"] == "needs_review" and "禁止自动重放" in second["errors"][0]
    assert offline.grid.paste_html.call_count == 2
    offline.report.assert_not_called()


def test_capacity_failure_before_writes(local, history, offline):
    reader.read_history.return_value = replace(history, inlet_max=101, outlet_max=610)

    def expand(page, sheet, end, **kw):
        kw["before_expand"](kw["expected_max"], 3)
        assert json.loads(offline.audit.read_text(encoding="utf8"))["status"] == "pending"
        if sheet == config.OUTLET_SHEET:
            raise RuntimeError("控件异常")

    service.ensure_row_capacity.side_effect = expand
    result = service.run_on_page(None, local, apply=True)
    assert result["status"] == "needs_review"
    assert [x.kwargs["probe_col"] for x in service.ensure_row_capacity.call_args_list] == ["C", "E"]
    offline.grid.paste_html.assert_not_called()


def test_mixed_capture_includes_skipped(local, history, offline):
    first = replace(local.days[0], first_row=98)
    first = replace(first, rows=tuple(replace(r, values=(i, *r.values[1:]))
                                      for i, r in enumerate(first.rows, start=86)))
    reader.read_history.return_value = replace(history, days=(first,))
    result = service.run_on_page(None, local, apply=True)
    assert result["append_rows"] == 1
    assert [d.first_row for d in offline.report.call_args.args[2]] == [98, 101]


def test_preview_and_probe(local, offline):
    assert service.run_on_page(None, local)["status"] == "preview"
    assert service.run_on_page(None, None, probe_only=True)["status"] == "probed"
    offline.report.assert_not_called()
    offline.grid.paste_html.assert_not_called()
    assert not offline.audit.exists()


def test_reverse_scan_and_trailing_nonempty(monkeypatch):
    def fake_copy(page, ref, cutoff=4092):
        start, end = (int(x[1:]) for x in ref.split(":"))
        return "<table>" + "".join(
            f"<tr><td>{'车' if r <= cutoff else ''}</td></tr>" for r in range(start, end + 1)
        ) + "</table>"

    grid = Mock()
    grid.formula_bar.side_effect = lambda p, ref, **k: "车" if int(ref[1:]) <= 4092 else ""
    monkeypatch.setattr(reader, "grid", grid)
    monkeypatch.setattr(reader, "copy_html", Mock(side_effect=lambda p, ref: fake_copy(p, ref, 4092)))
    # 尾部有 10 行空白（4093..4102）：一次倒序整列复制即可定位到 4092，并二次探测 C4093 确认非分片截断
    assert reader._last(None, "C", 3, 4102) == 4092
    assert reader.copy_html.call_count == 1
    assert [c.args[1] for c in grid.formula_bar.call_args_list] == ["C4093", "C4092"]

    # 跨 4096 分片边界竞态：首读 4097..4107 未水合导致截断在 4096，探测 C4097（wait=6.0）唤醒后重读准确定位到 4104
    grid.formula_bar.reset_mock()
    grid.formula_bar.side_effect = lambda p, ref, **k: "车" if int(ref[1:]) <= 4104 else ""
    monkeypatch.setattr(reader, "copy_html", Mock(side_effect=[
        fake_copy(None, "C4008:C4107", cutoff=4096),
        fake_copy(None, "C4008:C4107", cutoff=4104),
    ]))
    assert reader._last(None, "C", 3, 4107) == 4104
    assert reader.copy_html.call_count == 2
    assert grid.formula_bar.call_args_list[0].args == (None, "C4097")
    assert grid.formula_bar.call_args_list[0].kwargs == {"wait": 6.0}
    assert grid.formula_bar.call_args_list[-1].args == (None, "C4104")

    # 尾部有超过 100 行空白且跨块未水合时，块顶 formula_bar 唤醒后再重读仍能准确定位
    grid.formula_bar.reset_mock()
    grid.formula_bar.side_effect = lambda p, ref, **k: "车" if int(ref[1:]) <= 4092 else ""
    blank_100 = "<table>" + "<tr><td></td></tr>" * 100 + "</table>"
    hydrated = fake_copy(None, "C4003:C4102", cutoff=4092)
    monkeypatch.setattr(reader, "copy_html", Mock(side_effect=[blank_100, blank_100, hydrated]))
    assert reader._last(None, "C", 3, 4202) == 4092
    assert reader.copy_html.call_count == 3

    monkeypatch.setattr(reader, "read_range", Mock(return_value=SimpleNamespace(cells=[[Mock(empty=False)]])))
    with pytest.raises(ValueError, match="残留"):
        reader.require_blank(None, config.INLET_SHEET, 4093, 4102)


@pytest.mark.parametrize("changed", [True, False])
def test_divergence_requires_review(local, history, offline, changed):
    if not changed:
        reader.read_history.return_value = replace(history, days=local.days, periods=(local.period,))
    offline.report.side_effect = service.capture.CloudDataDivergenceError("云端车次不一致")
    result = service.run_on_page(None, local, apply=True)
    assert result["status"] == "needs_review" and result["errors"] == ["云端车次不一致"]
    assert "capture_error" not in result


def test_review_clean_never_connects(offline, monkeypatch):
    monkeypatch.setattr(service, "session", Mock())
    assert service.review_pending()["status"] == "clean"
    offline.root.mkdir()
    offline.audit.write_text('{"status": "verified"}')
    assert service.review_pending()["status"] == "clean"
    service.session.execute.assert_not_called()


@pytest.mark.parametrize("status", ["已写入且一致", "尚未写入", "部分写入", "内容冲突", "无法确认"])
def test_review_saved_operations_read_only(local, history, offline, monkeypatch, status):
    from binxin_sheet_fixture import inlet_copy
    from agent.scrap.sheet_sync.table import Cell, parse_copy_html

    plan = service.build_plan(local, history)
    audit = service.Checkpoint(offline.root, local, history, plan)
    for sheet, first, last in [(config.INLET_SHEET, 101, 104), (config.OUTLET_SHEET, 609, 617)]:
        audit.pending("expand", sheet, first, last)
        audit.confirmed()
        audit.pending("paste", sheet, first, last)
        if sheet == config.INLET_SHEET or status == "已写入且一致":
            audit.confirmed()
    original = offline.audit.read_bytes()
    blocks = [
        parse_copy_html(inlet_copy(plan.append_days), 4),
        parse_copy_html(service.html_writer.build_outlet(plan.append_period)[0], 9, inlet=False),
    ]
    for block in blocks:
        if status == "尚未写入":
            block.cells = [[Cell({}) for _ in row] for row in block.cells]
        elif status == "部分写入":
            block.cells[-1] = [Cell({}) for _ in block.cells[-1]]
        elif status == "内容冲突":
            block.cells[0][4].text = "错误料型"
    maxima = {"已写入且一致": [104, 617], "尚未写入": [100, 608], "部分写入": [102, 610],
              "内容冲突": [99, 600], "无法确认": RuntimeError("读取失败")}
    monkeypatch.setattr(reader, "detect_max_physical_row", Mock(side_effect=maxima[status]))
    monkeypatch.setattr(reader, "read_range", Mock(side_effect=RuntimeError() if status == "无法确认" else blocks))
    execute = Mock(side_effect=lambda opener, callback, **kw: callback(None))
    monkeypatch.setattr(service, "session", SimpleNamespace(execute=execute))
    result = service.review_pending()
    assert execute.call_args.kwargs["target"] == (config.DOC_ID, config.DOC_URL, config.validate_doc_url)
    reader.check_document.assert_called_once()
    assert result["audit"] == str(offline.audit) and result["snapshot"] == audit.data["snapshot"]
    assert [op["classification"] for op in result["operations"]] == [status] * 4
    assert offline.audit.read_bytes() == original
    offline.grid.paste_html.assert_not_called()
    service.ensure_row_capacity.assert_not_called()
    offline.report.assert_not_called()


def test_multi_step_expand_confirms_each_success(local, history, offline):
    audit = service.Checkpoint(offline.root, local, history, service.build_plan(local, history))

    def expand(*args, before_expand, **kwargs):
        before_expand(100, 50)
        before_expand(150, 10)
        raise RuntimeError("中断")

    service.ensure_row_capacity.side_effect = expand
    with pytest.raises(RuntimeError):
        service._capacity(None, config.INLET_SHEET, 160, 100, audit)
    assert [op["status"] for op in json.loads(offline.audit.read_bytes())["operations"]] == ["verified", "pending"]
    audit.data["operations"][0]["status"] = "historical"
    audit.confirmed()
    assert audit.data["operations"][0]["status"] == "historical"


def test_review_cli(monkeypatch, capsys):
    from tools import binxin_scrap_sheet_sync as cli

    monkeypatch.setattr(cli, "review_pending", Mock(return_value={"status": "clean"}))
    monkeypatch.setattr(cli, "sync", Mock(side_effect=AssertionError))
    monkeypatch.setattr("sys.argv", ["sync", "--review-pending"])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "clean"
    cli.sync.assert_not_called()
    monkeypatch.setattr("sys.argv", ["sync", "--review-pending", "--apply"])
    with pytest.raises(SystemExit):
        cli.main()


@pytest.mark.parametrize("mode", [["--probe-only"], ["--apply"], ["--review-pending"], []])
@pytest.mark.parametrize("dest", ["audit.json", "snapshots/report.json", "sync_root_file"])
def test_cli_rejects_audit_out_json_in_all_modes(monkeypatch, tmp_path, mode, dest):
    from tools import binxin_scrap_sheet_sync as cli

    sync_dir = tmp_path / "sync_root"
    sync_dir.mkdir()
    monkeypatch.setattr(cli.config, "sync_root", lambda: sync_dir)
    monkeypatch.setattr(cli, "review_pending", Mock(side_effect=AssertionError("不应执行")))
    monkeypatch.setattr(cli, "sync", Mock(side_effect=AssertionError("不应执行")))
    target = (sync_dir / "other.json") if dest == "sync_root_file" else (tmp_path / dest)
    monkeypatch.setattr("sys.argv", ["sync", *mode, "--out-json", str(target)])
    with pytest.raises(SystemExit):
        cli.main()


def test_sync_rejects_replaced_source_hash_before_browser(local, monkeypatch):
    monkeypatch.setattr(service, "session", Mock(execute=Mock(side_effect=AssertionError("不应打开浏览器"))))
    with pytest.raises(ValueError, match="本地统计表文件已发生变化"):
        service.sync(local.path, local.txt, apply=True, expected_sha256="0" * 64)
    with pytest.raises(ValueError, match="本地周报文件已发生变化"):
        service.sync(local.path, local.txt, apply=True, expected_txt_sha256="0" * 64)
