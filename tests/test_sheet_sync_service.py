"""内存中的两张在线主表，真实执行同步编排及计划、快照对比。"""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import capacity, formatting, reader, service, verify, writer
from agent.yongfeng.sheet_sync.config import SHEET_MAPPINGS, DOC_ID, DOC_URL
from agent.yongfeng.sheet_sync.models import SinterRow
from agent.yongfeng.sheet_sync.xlsx_reader import RawSheet

FIRST, SECOND = SHEET_MAPPINGS


def row(day, minute, number):
    return SinterRow(f"2026/12/{day}", f"06:{minute:02}", "自产烧结矿", (1.0,) * 16, number)


@pytest.fixture
def online(tmp_path, monkeypatch):
    source = tmp_path / "test.xlsx"
    source.write_bytes(b"mock-source")
    page = SimpleNamespace(url=DOC_URL)
    remote = {m.target_sheet: [row(10, 8, 3)] for m in SHEET_MAPPINGS}
    sources = {m.key: [row(11, i, i+3) for i in range(count)]
               for m, count in zip(SHEET_MAPPINGS, (37, 36))}
    calls = []

    def snapshot(page, directory):
        sheets = {name: RawSheet(name, {}, borders={}) for name in sorted(verify.EXPECTED_TABS)}
        for name, history in remote.items():
            for item in history:
                num = item.source_row_num
                sheets[name].rows[num] = item.to_tsv_cells()
                for c, v in enumerate(item.to_tsv_cells()):
                    sheets[name].cells[num, c] = ("text" if c == 2 else "n", v, None)
        for call in formatting.apply_row_style.call_args_list:
            _, name, start, end = call.args
            for n in range(start, end + 1):
                for c in range(19):
                    sheets[name].borders[n, c] = dict.fromkeys(("left", "top", "right", "bottom"), ("thin", "7F7F7F"))
        return sheets

    def read(page, sheet, start, count):
        return [remote[sheet][n-3].to_tsv_cells() if n-3 < len(remote[sheet]) else [""]*19
                for n in range(start, start+count)]

    def write(page, sheet, start, rows, **kwargs):
        assert start == remote[sheet][-1].source_row_num + 1
        assert 1 <= len(rows) <= 50
        calls.append((sheet, start, len(rows)))
        remote[sheet].extend(replace(r, source_row_num=start+i) for i, r in enumerate(rows))
        return "paste"

    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(service, "load_checked_source", lambda p: sources)
    monkeypatch.setattr(verify, "check_document", lambda p: reader.validate_doc_url(p.url))
    monkeypatch.setattr(verify, "snapshot", snapshot)
    monkeypatch.setattr(verify, "refresh_and_verify", Mock())
    monkeypatch.setattr(verify, "read_block", read)
    monkeypatch.setattr(capacity, "detect_max_physical_row", Mock(return_value=2000))
    monkeypatch.setattr(capacity, "ensure_row_capacity", Mock(return_value={
        "expanded": False, "before_max": 2000, "after_max": 2000, "added": 0}))
    monkeypatch.setattr(reader, "activate", lambda p, s: setattr(p, "active", s))
    monkeypatch.setattr(formatting, "apply_row_style", Mock(return_value={"borders": True}))

    def find(p, s, hint, **kwargs):
        p.active = s
        return remote[s][-1].source_row_num, remote[s][-1]

    monkeypatch.setattr(reader, "find_live_last_row", find)
    monkeypatch.setattr(reader, "ensure_row_loaded", Mock(return_value=True))
    monkeypatch.setattr(reader, "live_row", lambda p, n: remote[page.active][n-3])
    monkeypatch.setattr(writer, "write_batch", write)
    return SimpleNamespace(
        run=lambda **kw: service.run_sync(page, source, four_sheets=False, use_export=True, **kw),
        page=page, calls=calls, sources=sources, remote=remote, write=write)


def test_default_preview_no_writes(online):
    result = online.run()
    assert result["status"] == "preview" and result["total_new"] == 73
    assert not online.calls
    assert not online.run(pilot=True)["apply"]
    assert not online.calls


def test_pilot_partial_overlap_and_retry(online):
    result = online.run(apply=True, pilot=True)
    assert result["status"] == "pilot_verified"
    assert online.calls == [(FIRST.target_sheet, 4, 1)]
    assert online.run(apply=True)["status"] == "blocked"
    assert online.run(apply=True, pilot=True, skip_existing=True)["status"] == "unchanged"
    assert len(online.calls) == 1
    final = online.run(apply=True, skip_existing=True)
    assert final["status"] == "verified" and final["verified_rows"] == 72
    count = len(online.calls)
    rerun = online.run(apply=True)
    assert rerun["status"] == "unchanged" and rerun["total_duplicates"] == 73
    assert len(online.calls) == count


def test_failure_in_second_sheet_resume(online, monkeypatch, tmp_path):
    path = tmp_path / "result.json"

    def fail(page, sheet, *args, **kwargs):
        if sheet == SECOND.target_sheet:
            formatting.apply_row_style.assert_called_once_with(page, FIRST.target_sheet, 4, 40)
            saved = json.loads(path.read_text(encoding="utf8"))
            assert saved["styles"][0]["status"] == "checking"
            raise TimeoutError("unknown")
        return online.write(page, sheet, *args, **kwargs)

    monkeypatch.setattr(writer, "write_batch", fail)
    result = online.run(apply=True, out_json=path)
    assert result["error"] == "unknown" and result["styles"][0]["status"] == "checking"
    assert result["status"] == "needs_review" and result["verified_rows"] == 37
    assert json.loads(path.read_text(encoding="utf8"))["pending"]["sheet"] == SECOND.target_sheet
    monkeypatch.setattr(writer, "write_batch", online.write)
    online.calls.clear()
    assert online.run(apply=True, skip_existing=True)["verified_rows"] == 36
    assert all(sheet == SECOND.target_sheet for sheet, _, _ in online.calls)


def test_conflict_or_invalid_order_blocks_both(online):
    online.sources[SECOND.key].reverse()
    assert online.run(apply=True)["status"] == "blocked"
    online.sources[SECOND.key].reverse()
    existing = replace(online.sources[SECOND.key][0], source_row_num=4, values=(2.0,) * 16)
    online.remote[SECOND.target_sheet].append(existing)
    assert online.run(apply=True, skip_existing=True)["status"] == "blocked"
    assert not online.calls


def test_doc_switch_or_snapshot_failure(online, monkeypatch):
    online.page.url = "https://docs.qq.com/sheet/OTHER"
    assert online.run(apply=True)["status"] == "failed"
    online.page.url = DOC_URL
    monkeypatch.setattr(verify, "snapshot", Mock(side_effect=RuntimeError("no export")))
    assert online.run(apply=True)["status"] == "failed"
    assert not online.calls


def test_cli_disallows_abbreviated_apply(monkeypatch, tmp_path):
    from tools import yongfeng_sheet_sync as cli
    source = tmp_path / "test.xlsx"
    source.touch()
    launch = Mock()
    monkeypatch.setattr(cli, "open_tencent_docs_page", launch)
    for flag in (["--app"], ["--url", "other"], ["--batch-size", "101"]):
        with pytest.raises(SystemExit):
            cli.main(["--source", str(source), *flag])
    launch.assert_not_called()


def test_live_preview_after_other_user_append(online, monkeypatch):
    # 过期的本地副本只用于定位，实际起始行来自实时工作表。
    monkeypatch.setattr(service, "load_remote_baseline_workbook",
                        lambda p: {m.key: ([], 3) for m in SHEET_MAPPINGS})
    history = online.remote[FIRST.target_sheet]
    history.append(replace(online.sources[FIRST.key][0], source_row_num=4))
    assert online.run(baseline="old")["status"] == "blocked"
    plan = online.run(baseline="old", skip_existing=True)
    assert plan["sheets"][0]["target_range"] == "A5:S40"
    assert plan["total_new"] == 72
    assert not online.calls


def test_first_only_checked_before_further_batches(online, monkeypatch):
    monkeypatch.setattr(verify, "verify_snapshots", Mock(side_effect=RuntimeError("type error")))
    result = online.run(apply=True)
    assert result["status"] == "needs_review"
    assert "type error" in result["error"]
    assert online.calls == [(FIRST.target_sheet, 4, 37), (SECOND.target_sheet, 4, 36)]


def test_concurrent_change_at_commit_blocks(online, monkeypatch):
    # 单人模式直接使用 before 快照，不再在写入前额外探测实时末行；
    # 若最终导出出现计划外数据变动，verify_snapshots 会拦截并标为 needs_review。
    original = verify.snapshot

    def changed(p, directory):
        sheets = original(p, directory)
        if directory.name == "after":
            sheets[FIRST.target_sheet].cells[999, 0] = ("text", "并发改动", None)
        return sheets

    monkeypatch.setattr(verify, "snapshot", changed)
    result = online.run(apply=True)
    assert result["status"] == "needs_review"
    assert "计划外" in result["error"]


def test_73_rows_without_pilot_and_repeated_preview(online, monkeypatch):
    snap = Mock(wraps=verify.snapshot)
    monkeypatch.setattr(verify, "snapshot", snap)
    result = online.run(apply=True)
    assert result["status"] == "verified"
    assert [count for _, _, count in online.calls] == [37, 36]
    assert snap.call_count == 2
    verify.refresh_and_verify.assert_not_called()
    assert online.run()["status"] == "unchanged"
    assert len(online.calls) == 2


def test_cli_default_read_only_and_json(tmp_path, monkeypatch, capsys):
    from tools import yongfeng_sheet_sync as cli
    from contextlib import nullcontext
    source = tmp_path / "source.xlsx"
    source.touch()
    page = object()
    monkeypatch.setattr(cli, "open_tencent_docs_page", lambda **kw: nullcontext(page))
    sync = Mock(return_value={"status": "preview"})
    monkeypatch.setattr(cli, "run_sync", sync)
    assert cli.main(["--source", str(source)]) == 0
    assert sync.call_args.kwargs["apply"] is False
    assert sync.call_args.kwargs["batch_size"] == 50
    assert json.loads(capsys.readouterr().out)["status"] == "preview"


def _uploaded(online):
    for m in SHEET_MAPPINGS:
        online.remote[m.target_sheet].extend(
            replace(r, source_row_num=i) for i, r in enumerate(online.sources[m.key], 4))


def test_repair_preview_and_apply_without_any_append(online, monkeypatch):
    _uploaded(online)
    check = Mock(wraps=verify.verify_snapshots)
    monkeypatch.setattr(verify, "verify_snapshots", check)
    preview = online.run(repair_style=True)
    assert preview["status"] == "preview" and preview["matched_rows"] == 73
    assert [s["range"] for s in preview["styles"]] == ["A4:S40", "A4:S39"]
    formatting.apply_row_style.assert_not_called()
    result = online.run(repair_style=True, apply=True)
    assert result["status"] == "style_repaired" and result["style_data_unchanged"]
    assert result["verified_rows"] == 0 and not online.calls
    assert formatting.apply_row_style.call_count == 2
    check.assert_called_once()
    assert check.call_args.kwargs["appended"] == {}
    capacity.ensure_row_capacity.assert_not_called()


def test_repair_splits_gaps(online):
    _uploaded(online)
    del online.sources[FIRST.key][2]
    result = online.run(repair_style=True, apply=True)
    assert [s["range"] for s in result["styles"]] == ["A4:S5", "A7:S40", "A4:S39"]
    assert not online.calls


@pytest.mark.parametrize("change", ["missing", "duplicate", "different"])
def test_repair_strict_match_before_touching_either_sheet(online, change):
    _uploaded(online)
    rows = online.remote[SECOND.target_sheet]
    if change == "different":
        rows[-1] = replace(rows[-1], values=(1.01,) + (1.0,) * 15)
    elif change == "duplicate":
        rows.append(replace(rows[-1], source_row_num=40))
    else:
        rows.pop()
    assert online.run(repair_style=True, apply=True)["status"] == "failed"
    formatting.apply_row_style.assert_not_called()
    assert not online.calls


def test_silent_border_failure_survives_second_success(online, monkeypatch):
    snapshot = verify.snapshot

    def missing_edge(page, directory):
        book = snapshot(page, directory)
        book[FIRST.target_sheet].borders.pop((4, 0), None)
        return book

    monkeypatch.setattr(verify, "snapshot", missing_edge)
    result = online.run(apply=True)
    assert result["status"] == "data_verified_style_pending"
    assert [item["status"] for item in result["styles"]] == ["pending", "applied"]
    assert result["verified_rows"] == 73 and result["style_data_unchanged"]
    online.calls.clear()
    assert online.run(apply=True)["status"] == "unchanged" and not online.calls


def test_append_verified_style_failure_then_retry_no_rewrite(online):
    formatting.apply_row_style.side_effect = RuntimeError("toolbar missing")
    result = online.run(apply=True)
    assert result["status"] == "data_verified_style_pending"
    assert result["style_data_unchanged"] and result["verified_rows"] == 73
    online.calls.clear()
    assert online.run(apply=True)["status"] == "unchanged"
    formatting.apply_row_style.side_effect = None
    assert online.run(apply=True, repair_style=True)["status"] == "style_repaired"
    assert not online.calls


def test_test_expand_only_first_no_source_and_no_data(online, monkeypatch):
    check = Mock(wraps=verify.verify_snapshots)
    monkeypatch.setattr(verify, "verify_snapshots", check)
    capacity.ensure_row_capacity.return_value = {
        "expanded": True, "added": 75, "before_max": 2000, "after_max": 2075}
    assert service.run_sync(online.page, test_expand=75)["status"] == "preview"
    capacity.ensure_row_capacity.assert_not_called()
    result = service.run_sync(online.page, test_expand=75, apply=True)
    assert result["status"] == "expanded" and result["expansion_data_unchanged"]
    capacity.ensure_row_capacity.assert_called_once_with(
        online.page, FIRST.target_sheet, 2075, reserve_rows=0, expected_max=2000)
    assert check.call_args.kwargs["appended"] == {}
    formatting.apply_row_style.assert_not_called()
    assert not online.calls


@pytest.mark.parametrize("mode", [{"repair_style": True}, {"test_expand": 1}])
def test_maintenance_detects_any_change_in_read_only_tab(online, monkeypatch, mode):
    _uploaded(online)
    original = verify.snapshot

    def corrupt(p, directory):
        sheets = original(p, directory)
        if directory.name != "before":
            sheets["统计方法说明"].cells[7, 30] = ("n", "2", None)
        return sheets

    monkeypatch.setattr(verify, "snapshot", corrupt)
    result = online.run(apply=True, **mode)
    assert result["status"] == "needs_review" and "计划外" in result["error"]
    assert not online.calls


def test_append_full_grid_expands_before_first_write(online, monkeypatch):
    capacity.detect_max_physical_row.return_value = 3
    capacity.ensure_row_capacity.return_value = {
        "expanded": True, "added": 102, "before_max": 3, "after_max": 105}
    check = Mock(wraps=verify.verify_snapshots)
    monkeypatch.setattr(verify, "verify_snapshots", check)
    preview = online.run()
    assert preview["status"] == "preview"
    assert [s["required_with_check_row"] for s in preview["sheets"]] == [41, 40]
    assert all(s["needs_expansion"] for s in preview["sheets"])
    capacity.ensure_row_capacity.assert_not_called()
    assert online.run(apply=True, pilot=True)["status"] == "pilot_verified"
    reader.ensure_row_loaded.assert_called_with(online.page, FIRST.target_sheet, 3)
    capacity.ensure_row_capacity.assert_called_once_with(
        online.page, FIRST.target_sheet, 5, reserve_rows=100, expected_max=3)
    assert check.call_args.args[2] == {FIRST.target_sheet: (4, online.sources[FIRST.key][:1])}
    assert online.calls == [(FIRST.target_sheet, 4, 1)]
    formatting.apply_row_style.assert_called_once_with(online.page, FIRST.target_sheet, 4, 4)


def test_partial_expansion_still_checks_data_and_never_writes(online, monkeypatch):
    capacity.detect_max_physical_row.return_value = 3
    capacity.ensure_row_capacity.side_effect = RuntimeError("第二批未增长")
    check = Mock(wraps=verify.verify_snapshots)
    monkeypatch.setattr(verify, "verify_snapshots", check)
    result = online.run(apply=True)
    assert result["status"] == "needs_review" and "未增长" in result["error"]
    assert result["expansion_data_unchanged"] and not online.calls
    assert check.call_args.kwargs["appended"] == {}
    formatting.apply_row_style.assert_not_called()


def test_cli_maintenance_guards(monkeypatch):
    from tools import yongfeng_sheet_sync as cli
    launch = Mock()
    monkeypatch.setattr(cli, "open_tencent_docs_page", launch)
    for args in (["--test-expand", "1", "--apply"], ["--repair-style"], ["--test-expand", "101"], ["--test-expand", "0"],
                 ["--test-expand", "5", "--repair-style"], ["--test-expand", "1", "--pilot"]):
        with pytest.raises(SystemExit):
            cli.main(args)
    launch.assert_not_called()
    sync = Mock(return_value={"status": "preview"})
    monkeypatch.setattr(cli, "run_sync", sync)
    from contextlib import nullcontext
    launch.return_value = nullcontext(object())
    assert cli.main(["--test-expand", "100"]) == 0
    assert sync.call_args.kwargs["apply"] is False
    assert sync.call_args.kwargs["test_expand"] == 100


def test_zero_download_live_sync_runs_with_zero_exports(tmp_path, monkeypatch):
    from agent.yongfeng.sheet_sync import live_read
    from test_sheet_sync_period import P1, P2, make_source, raw_sheet, records

    sources = {FIRST.key: records(3, day=12), SECOND.key: records(2, day=12)}
    source = make_source(tmp_path / "live_source.xlsx", sources)
    page = SimpleNamespace(url=DOC_URL)
    main_hist = {
        FIRST.target_sheet: records(2, day=10),
        SECOND.target_sheet: records(2, day=10),
    }
    period_raw = {
        P1: raw_sheet(P1, records(1, day=10)),
        P2: raw_sheet(P2, records(1, day=10)),
    }
    written = []
    hydrated = []

    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(verify, "check_document", Mock())
    monkeypatch.setattr(verify, "snapshot", Mock(side_effect=AssertionError("免下载模式不得导出整表")))
    monkeypatch.setattr(verify, "require_empty", Mock())
    monkeypatch.setattr(verify, "verify_rows", Mock())
    monkeypatch.setattr(reader, "activate", lambda p, s: setattr(p, "active", s))
    monkeypatch.setattr(reader, "ensure_row_loaded", lambda p, s, n: hydrated.append((s, n)) or True)
    monkeypatch.setattr(reader, "find_live_last_row",
                        lambda p, s, *a, **kw: (len(main_hist[s]) + 2, main_hist[s][-1]))
    monkeypatch.setattr(live_read, "read_main_tail_history",
                        lambda p, s, last_r, last_row, src: list(main_hist[s]))
    monkeypatch.setattr(live_read, "check_capacity_fast", lambda p, s, req, cached_max=None: max(req, 100))
    monkeypatch.setattr(live_read, "read_period_live", lambda p, s, cached_max=None: (period_raw[s], 100))
    monkeypatch.setattr(formatting, "apply_row_style", Mock(return_value={"borders": True}))
    monkeypatch.setattr(writer, "write_batch", lambda p, s, start, rows, **kw: written.append((s, start, len(rows))) or "turbo")
    monkeypatch.setattr(service.period_writer, "replace_period", Mock(return_value={"borders": True}))

    result = service.run_sync(page, source, apply=True, skip_existing=True, backup_before=False)
    assert result["status"] == "verified", result
    assert result["use_export"] is False
    assert result["backup_before"] is False
    assert result["verified_rows"] == 5
    assert written == [(FIRST.target_sheet, 5, 3), (SECOND.target_sheet, 5, 2)]
    assert hydrated == [(FIRST.target_sheet, 4), (SECOND.target_sheet, 4)]
    assert service.period_writer.replace_period.call_count == 2
    assert all(c.kwargs.get("always_style") is True for c in service.period_writer.replace_period.call_args_list)
    verify.snapshot.assert_not_called()
    assert (tmp_path / "sheet_sync" / DOC_ID / "tail_hints.json").is_file()


def test_plan_live_passes_exact_physical_max_and_saves_hints_on_partial_failure(tmp_path, monkeypatch):
    from agent.yongfeng.sheet_sync import live_read
    from test_sheet_sync_period import P1, P2, make_source, raw_sheet, records

    sources = {FIRST.key: records(3, day=12), SECOND.key: records(2, day=12)}
    source = make_source(tmp_path / "live_source.xlsx", sources)
    page = SimpleNamespace(url=DOC_URL)
    main_hist = {
        FIRST.target_sheet: records(2, day=10),
        SECOND.target_sheet: records(2, day=10),
    }
    period_raw = {
        P1: raw_sheet(P1, records(1, day=10)),
        P2: raw_sheet(P2, records(1, day=10)),
    }
    real_caps = {FIRST.target_sheet: 1537, SECOND.target_sheet: 1814}
    seen_physical_max = {}

    def fake_find(p, s, hint, *, physical_max=1048576, require_hint=False):
        seen_physical_max[s] = physical_max
        return len(main_hist[s]) + 2, main_hist[s][-1]

    def fail_second_period(p, plan, *a, **kw):
        if plan.sheet == P2:
            raise RuntimeError("模拟副表2中断")
        return {"borders": True}

    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(verify, "check_document", Mock())
    monkeypatch.setattr(verify, "snapshot", Mock(side_effect=AssertionError("免下载模式不得导出")))
    monkeypatch.setattr(verify, "require_empty", Mock())
    monkeypatch.setattr(verify, "verify_rows", Mock())
    monkeypatch.setattr(reader, "activate", lambda p, s: setattr(p, "active", s))
    monkeypatch.setattr(reader, "ensure_row_loaded", Mock(return_value=True))
    monkeypatch.setattr(reader, "find_live_last_row", fake_find)
    monkeypatch.setattr(live_read, "read_main_tail_history",
                        lambda p, s, last_r, last_row, src: list(main_hist[s]))
    monkeypatch.setattr(live_read, "check_capacity_fast", lambda p, s, req, cached_max=None: real_caps[s])
    monkeypatch.setattr(live_read, "read_period_live", lambda p, s, cached_max=None: (period_raw[s], 33))
    monkeypatch.setattr(formatting, "apply_row_style", Mock(return_value={"borders": True}))
    monkeypatch.setattr(writer, "write_batch", Mock(return_value="turbo"))
    monkeypatch.setattr(service.period_writer, "replace_period", Mock(side_effect=fail_second_period))

    result = service.run_sync(page, source, apply=True, skip_existing=True, backup_before=False)
    assert result["status"] == "needs_review"
    # find_live_last_row 收到真实物理上限，绝不收到伪造的 1048576
    assert seen_physical_max == real_caps
    # 即使副表 2 失败，已完成的主表 1/2 和副表 1 的真实 tail_hints 仍已落盘
    saved_hints = live_read.load_tail_hints(tmp_path / "sheet_sync" / DOC_ID / "tail_hints.json")
    assert saved_hints[FIRST.target_sheet] == {"last_row": 7, "physical_max": 1537}
    assert saved_hints[SECOND.target_sheet] == {"last_row": 6, "physical_max": 1814}
    assert saved_hints[P1]["last_row"] == 8


def test_plan_b_default_exports_once_before_for_backup_and_skips_post_export(tmp_path, monkeypatch):
    """方案 B 默认行为：同步前导出 1 次保存完整 backup.json.gz，同步后免下载实时回读核对。"""
    from agent.yongfeng.sheet_sync import live_read, recovery
    from test_sheet_sync_period import NOTE, P1, P2, make_source, raw_sheet, records

    sources = {FIRST.key: records(3, day=12), SECOND.key: records(2, day=12)}
    source = make_source(tmp_path / "plan_b_source.xlsx", sources)
    page = SimpleNamespace(url=DOC_URL)
    before_book = {
        FIRST.target_sheet: replace(raw_sheet(FIRST.target_sheet, records(2, day=10), summary=False), physical_hint=2521),
        SECOND.target_sheet: replace(raw_sheet(SECOND.target_sheet, records(2, day=10), summary=False), physical_hint=2413),
        P1: replace(raw_sheet(P1, records(1, day=10)), physical_hint=33),
        P2: replace(raw_sheet(P2, records(1, day=10)), physical_hint=881),
        NOTE: RawSheet(NOTE, {}, borders={}),
    }
    snap = Mock(return_value=before_book)

    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(verify, "check_document", Mock())
    monkeypatch.setattr(verify, "snapshot", snap)
    monkeypatch.setattr(verify, "verify_rows", Mock())
    monkeypatch.setattr(reader, "activate", lambda p, s: setattr(p, "active", s))
    monkeypatch.setattr(reader, "ensure_row_loaded", Mock(return_value=True))
    monkeypatch.setattr(formatting, "apply_row_style", Mock(return_value={"borders": True}))
    monkeypatch.setattr(writer, "write_batch", Mock(return_value="turbo"))
    monkeypatch.setattr(service.period_writer, "replace_period", Mock(return_value={"borders": True}))

    result = service.run_sync(page, source, apply=True, skip_existing=True)
    assert result["status"] == "verified", result
    assert result["use_export"] is False
    assert result["backup_before"] is True
    assert snap.call_count == 1
    assert snap.call_args.args[1].name == "before"
    assert result.get("backup") and result.get("backup_sha256")
    # 完整 backup.json.gz 可被 recovery.latest() 校验加载
    path, audit, data = recovery.latest(tmp_path / "sheet_sync" / DOC_ID)
    assert path.is_file() and audit["backup_sha256"] == result["backup_sha256"]
    assert set(data["original"]) == verify.EXPECTED_TABS
    # 使用真实 before 快照时，副表 replace_period 无需 always_style=True
    assert all(c.kwargs.get("always_style") is False for c in service.period_writer.replace_period.call_args_list)
    saved_hints = live_read.load_tail_hints(tmp_path / "sheet_sync" / DOC_ID / "tail_hints.json")
    assert saved_hints[FIRST.target_sheet] == {"last_row": 7, "physical_max": 2521}
    assert saved_hints[SECOND.target_sheet] == {"last_row": 6, "physical_max": 2413}


def test_preview_zero_exports_then_backup_and_readonly_check_on_interruption(tmp_path, monkeypatch):
    """左侧面板先 0 导出预检，确认后再导出 1 次保存完整备份；多批主表每批写完即时保存 tail_hints。"""
    from agent.yongfeng.sheet_sync import live_read
    from test_sheet_sync_period import NOTE, P1, P2, make_source, raw_sheet, records

    sources = {FIRST.key: records(3, day=12), SECOND.key: records(2, day=12)}
    source = make_source(tmp_path / "preview_confirm.xlsx", sources)
    page = SimpleNamespace(url=DOC_URL)
    main_hist = {
        FIRST.target_sheet: records(2, day=10),
        SECOND.target_sheet: records(2, day=10),
    }
    before_book = {
        FIRST.target_sheet: replace(raw_sheet(FIRST.target_sheet, main_hist[FIRST.target_sheet], summary=False), physical_hint=2521),
        SECOND.target_sheet: replace(raw_sheet(SECOND.target_sheet, main_hist[SECOND.target_sheet], summary=False), physical_hint=2413),
        P1: replace(raw_sheet(P1, records(1, day=10)), physical_hint=33),
        P2: replace(raw_sheet(P2, records(1, day=10)), physical_hint=881),
        NOTE: RawSheet(NOTE, {}, borders={}),
    }
    snap = Mock(return_value=before_book)

    monkeypatch.setattr(service, "get_profile_dir", lambda: tmp_path / "profiles" / "test")
    monkeypatch.setattr(verify, "check_document", Mock())
    monkeypatch.setattr(verify, "snapshot", snap)
    monkeypatch.setattr(verify, "require_empty", Mock())
    monkeypatch.setattr(verify, "verify_rows", Mock())
    monkeypatch.setattr(reader, "activate", lambda p, s: setattr(p, "active", s))
    monkeypatch.setattr(reader, "ensure_row_loaded", Mock(return_value=True))
    monkeypatch.setattr(reader, "find_live_last_row",
                        lambda p, s, *a, **kw: (len(main_hist[s]) + 2, main_hist[s][-1]))
    monkeypatch.setattr(live_read, "read_main_tail_history",
                        lambda p, s, last_r, last_row, src: list(main_hist[s]))
    monkeypatch.setattr(live_read, "check_capacity_fast",
                        lambda p, s, req, cached_max=None: 2521 if s == FIRST.target_sheet else 2413)
    monkeypatch.setattr(live_read, "read_period_live",
                        lambda p, s, cached_max=None: (before_book[s], 33 if s == P1 else 881))
    monkeypatch.setattr(formatting, "apply_row_style", Mock(return_value={"borders": True}))
    monkeypatch.setattr(service.period_writer, "replace_period", Mock(return_value={"borders": True}))

    # 1. 预检：0 次导出
    preview = service.run_sync(page, source, apply=False, skip_existing=True, batch_size=2)
    assert preview["status"] == "preview"
    assert snap.call_count == 0

    # 2. 确认执行：第 1 批（2 行）成功、第 2 批（1 行）中断，验证备份已保存且第 1 批 tail_hints 已落盘
    calls = []

    def fail_second_batch(p, s, start, rows, **kw):
        calls.append((s, start, len(rows)))
        if len(calls) == 2:
            raise RuntimeError("模拟第 2 批断网")
        return "turbo"

    monkeypatch.setattr(writer, "write_batch", fail_second_batch)
    result = service.run_sync(page, source, apply=True, skip_existing=True,
                              expected_preview=preview, batch_size=2)
    assert result["status"] == "needs_review"
    assert snap.call_count == 2
    assert result["error"] == "模拟第 2 批断网"
    assert result.get("backup")
    saved_hints = live_read.load_tail_hints(tmp_path / "sheet_sync" / DOC_ID / "tail_hints.json")
    # 第 1 批（R5..R6）已即时落盘，不因第 2 批中断而丢失
    assert saved_hints[FIRST.target_sheet] == {"last_row": 6, "physical_max": 2521}
