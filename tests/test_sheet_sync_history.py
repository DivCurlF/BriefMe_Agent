"""同步记录、动态预估和真实耗时口径的离线回归。"""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import config, estimates, history_ui, progress, reader, records, speed


def report(**kw):
    r = dict(doc_id=config.DOC_ID, method="turbo", apply=True, four_sheets=True, status="verified",
             source_name="报表.xlsx", source_sha256="test", finished_at="2026-12-21",
             batch_size=10, sheets=[{"new": 11}], total_new=11, verified_rows=11,
             period_sheets=[{"action": "replace", "changed_rows": 42, "change_batches": 8}],
             timings={"total": 120}, operation_counts={"export": 4}, browser_seconds=10,
             exclusive_seconds={"copy": 10, "plan": 60, "export": 50},
             stage_seconds={"检查": 15, "主表": 40, "副表": 60, "验收": 5})
    return {**r, **kw}


def save(folder, payload):
    folder.mkdir(exist_ok=True, parents=True)
    (folder / "audit.json").write_text(json.dumps(payload), encoding="utf-8")


def test_local_history_filters_recovery_and_malformed_files(tmp_path):
    root = tmp_path
    run = root / ("a" * 32)
    save(run, report(backup_sha256="digest"))
    (run / "backup.json.gz").write_bytes(b"backup")
    save(run / "recovery" / ("d"*32), report(action="resume", source_sha256="digest"))
    save(run / "recovery" / ("e"*32), report(action="restore", source_sha256="wrong"))
    save(root / ("b"*32), report(doc_id="not-our-doc"))
    save(root / ("c"*32), report(status="blocked", apply=False, error="<script>alert(1)</script>"))
    save(root / "outside", report())
    save(root / ("f"*32), report(stage_seconds=[]))
    (root / ("1"*32)).mkdir()
    (root / ("1"*32) / "audit.json").write_bytes(b"{")
    items = records.history(root)
    assert len(items) == 3
    parent, = [i for i in items if i.matches("带备份")]
    child, = [i for i in items if i.matches("续传与恢复")]
    blocked, = [i for i in items if i.matches("需关注")]
    assert parent.latest and child.report["parent_run"] == run.name and blocked.matches("预检")
    register = Mock(return_value="token")
    html = history_ui._details(parent, register)
    assert "定位备份" in html and "定位记录" in html
    assert register.call_args.args[0] == str(run / "backup.json.gz")
    html = history_ui._details(blocked)
    assert "script" not in html and "请核对同步记录" in html
    assert "130.0 秒" in history_ui.overview(items)


def test_timing_double_count_and_browser(monkeypatch):
    now = [0]
    monkeypatch.setattr(speed, "time", SimpleNamespace(monotonic=lambda: now[0]))

    @speed.timed("copy")
    def copy():
        now[0] += 4

    @speed.timed("plan")
    def plan():
        now[0] += 1
        copy()
        now[0] += 2

    token = speed.connection.set(dict(browser_seconds=3, browser_reused=True))
    try:
        data = {"method": "turbo"}
        run = speed.Run(data, "test.xlsx", Mock()).start_run()
        plan()
        speed.progress("核对", stage="验收")
        now[0] += 1
        run.finish()
    finally:
        speed.connection.reset(token)
    assert data["timings"] == {"plan": 7, "copy": 4, "total": 8}
    assert data["exclusive_seconds"] == {"plan": 3, "copy": 4, "other": 1}
    assert data["stage_seconds"] == {"检查": 7, "验收": 1}
    assert records.elapsed(data) == 11
    output = history_ui.performance(data)
    assert "复用浏览器" in output and "复制回读，占 36%" in output
    assert "重叠" in history_ui.performance({"timings": {"total": 3, "plan": 3, "copy": 2}})


def test_budget_excludes_paused_and_preview_and_scales_by_work(monkeypatch):
    rows = [records.Record(str(i), i, r) for i, r in enumerate([
        report(), report(), report(status="preview", apply=False), report(decisions=[{"choice": "cell"}]),
        report(status="needs_review"), report(method="cell"), report(four_sheets=False)])]
    assert len(estimates.samples(rows)) == 2
    times, learned = estimates.budget(report(), rows)
    assert learned and times == pytest.approx({"主表": 40, "副表": 60, "验收": 5})
    larger, _ = estimates.budget(report(sheets=[{"new": 60}]), rows)
    assert larger["主表"] > times["主表"]
    fast, trained = estimates.budget(report(), [])
    slow, _ = estimates.budget(report(timings={"export": 180}), [])
    assert not trained and slow["验收"] > fast["验收"]
    monkeypatch.setattr(estimates, "history", lambda: rows)
    assert "上次" in estimates.notice("missing.xlsx", "test")
    assert "几分钟" in estimates.notice("missing.xlsx", "other")


def test_dynamic_forecast_tracks_stage_and_handles_overrun(monkeypatch):
    monkeypatch.setattr(records, "history", lambda: [])
    data = report()
    runner = speed.Run(data, "sample.xlsx", Mock()).start_run()
    try:
        runner.estimate()
        initial, learned = speed.deadline()
        speed.progress("开始", stage="主表")
        speed.progress("更新", stage="副表")
        assert speed.deadline()[0] < initial and not learned
        assert "初估还需" in progress.progress_card("工作中", "副表", 1, False, speed.deadline())
        assert "超出预估" in progress.progress_card("工作中", "副表", 1, False, (0, False))
        assert "还需" not in progress.progress_card("等待", "副表", 1, True, speed.deadline())
    finally:
        runner.finish()
    assert speed.deadline() is None


@pytest.mark.parametrize("late", [True, False])
def test_export_confirm_follows_download_instead_of_fixed_timeout(late):
    page = Mock(url=config.DOC_URL)
    download = Mock()
    button = page.get_by_text.return_value.filter.return_value
    if late:
        download.is_done.return_value = False
        button.count.side_effect = [0] * 70 + [1]
    else:
        download.is_done.return_value = True
    reader._confirm_document_only(page, download)
    if late:
        button.click.assert_called_once()
        assert page.wait_for_timeout.call_count == 70
    else:
        button.click.assert_not_called()
        page.wait_for_timeout.assert_not_called()


def test_live_tail_reselects_slow_hint_and_still_checks_rows(monkeypatch):
    from agent.yongfeng.sheet_sync import bulk
    from test_sheet_sync_period import records as source_rows
    page = Mock(url=config.DOC_URL)
    sheet = config.SHEET_MAPPINGS[0].target_sheet
    monkeypatch.setattr(reader, "activate", Mock())
    monkeypatch.setattr(reader, "require_active", Mock())
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(reader.time, "sleep", Mock())
    monkeypatch.setattr(speed, "fast", lambda: True)
    read = Mock(side_effect=["", "", "自产烧结矿", "06:01"])
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", read)
    block = [r.to_tsv_cells() for r in source_rows(2)] + [[""] * 19 for _ in range(4)]
    copy = Mock(return_value=block)
    monkeypatch.setattr(bulk, "copy", copy)
    assert reader.find_live_last_row(page, sheet, 4, physical_max=10)[0] == 4
    assert [c.args[1] for c in read.call_args_list] == ["B4", "B4", "C4", "B4"]
    copy.assert_called_once_with(page, sheet, 3, 6)


def test_exported_tail_never_falls_back_to_earlier_unloaded_row(monkeypatch):
    page = Mock(url=config.DOC_URL)
    sheet = config.SHEET_MAPPINGS[1].target_sheet
    monkeypatch.setattr(reader, "activate", Mock())
    monkeypatch.setattr(reader, "require_active", Mock())
    monkeypatch.setattr(reader, "_wait_sheet_idle", Mock())
    monkeypatch.setattr(reader.time, "sleep", Mock())
    monkeypatch.setattr(speed, "fast", lambda: True)
    read = Mock(return_value="")
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", read)
    with pytest.raises(ValueError, match="无法确认末行"):
        reader.find_live_last_row(page, sheet, 1795, physical_max=2441, require_hint=True)
    assert {c.args[1] for c in read.call_args_list} == {"B1795", "C1795"}


def test_preview_separates_execution_from_recheck(monkeypatch):
    monkeypatch.setattr(estimates, "history", lambda: [])
    assert "另需重新检查" in estimates.preview_text(report())
    assert estimates.preview_text(report(sheets=[], period_sheets=[])) == ""


def test_budget_isolates_export_and_live_verify_samples():
    old_export_rows = [
        records.Record("1", 1, report(use_export=True, stage_seconds={"检查": 40, "主表": 30, "副表": 40, "验收": 35})),
        records.Record("2", 2, report(use_export=True, stage_seconds={"检查": 42, "主表": 30, "副表": 40, "验收": 37})),
    ]
    live_times, learned = estimates.budget(report(use_export=False, backup_before=True), old_export_rows)
    # 不得拿旧版 35s 整表导出验收样本去污染免导出验收（初估 2s）
    assert not learned
    assert live_times["验收"] == 2
    export_times, learned_exp = estimates.budget(report(use_export=True), old_export_rows)
    assert learned_exp and export_times["验收"] == pytest.approx(36.0)
