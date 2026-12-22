"""极速模式：内存表、模拟剪贴板和对话事件，不依赖生产账号。"""
from copy import deepcopy
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock

import pytest

from agent.yongfeng.sheet_sync import browser, bulk, config, period, period_writer, reader, speed, verify, writer
from agent.yongfeng.sheet_sync.progress import ProgressControls
from agent.yongfeng.sheet_sync.xlsx_reader import RawSheet
from test_sheet_sync_period import records, raw_sheet, P2

SHEET = config.SHEET_MAPPINGS[0].target_sheet


@pytest.fixture
def run(tmp_path, monkeypatch):
    source = tmp_path / "source.xlsx"
    source.write_bytes(b"source")
    report = dict(method="turbo", status="pending", verified_rows=0, checkpoint=str(tmp_path / "audit.json"),
                  source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    page = Mock(url=config.DOC_URL)
    for module, name in [(reader, "activate"), (reader, "require_active"), (verify, "check_document"),
                         (verify, "wait_saved"), (browser, "wait_for_sheet_ready"), (verify, "require_empty"),
                         (writer, "_write_cells")]:
        monkeypatch.setattr(module, name, Mock())
    monkeypatch.setattr(bulk, "paste", Mock())
    book = {name: RawSheet(name, {}, borders={}) for name in verify.EXPECTED_TABS}
    monkeypatch.setattr(verify, "snapshot", Mock(side_effect=lambda *args: deepcopy(book)))
    task = speed.Run(report, source, Mock())
    task.start_run()
    sink = Mock(return_value="batch")
    token = speed.events.set(sink)
    try:
        yield SimpleNamespace(page=page, report=report, sink=sink, source=source, book=book)
    finally:
        speed.events.reset(token)
        task.finish()


def test_rectangle_preserves_trailing_empty_cells():
    assert bulk.rectangle("a\t\t\r\n\t\t\r\n", 2, 3) == [["a", "", ""], ["", "", ""]]
    for text in ("", "a\t\t", "a\t\n\t\t", "a\t\t\n\t\t\nx"):
        with pytest.raises(bulk.Unavailable):
            bulk.rectangle(text, 2, 3)


@pytest.mark.parametrize("decision", ["batch", "cell", "stop", "source_changed", "sheet_changed"])
def test_recheck_before_resume(run, monkeypatch, decision):
    def decide(msg, pause):
        if pause:
            if decision == "source_changed":
                run.source.write_bytes(b"other")
            if decision == "sheet_changed":
                run.book[SHEET].cells[3, 0] = ("text", "other", None)
        return decision if decision in ("cell", "stop") else "batch"

    run.sink.side_effect = decide
    rows = records(10)
    bulk.paste.side_effect = [bulk.Unavailable("被占用"), None]
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", Mock(return_value=rows[0].date_str))
    monkeypatch.setattr(verify, "read_block", Mock(return_value=[r.to_tsv_cells() for r in rows]))
    audit = {}

    def write():
        return writer.write_batch(run.page, SHEET, 3, rows, method="turbo", diagnostics=audit)

    if decision in ("stop", "source_changed", "sheet_changed"):
        with pytest.raises(RuntimeError):
            write()
        writer._write_cells.assert_not_called()
        assert bulk.paste.call_count == 1
    elif decision == "batch":
        assert write() == "turbo"
        assert audit["readback_verified"]
        assert bulk.paste.call_count == 2
        assert len(bulk.rectangle(bulk.paste.call_args.args[-1], 10)) == 10
        writer._write_cells.assert_not_called()
    else:
        assert write() == "cell"
        writer._write_cells.assert_called_once()
        assert not speed.fast()
    assert len(run.report["decisions"]) == 1


def test_uncertain_paste_never_offers_replay(run, monkeypatch):
    rows = records(1)
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", Mock(return_value=rows[0].date_str))
    monkeypatch.setattr(verify, "read_block", Mock(return_value=[[rows[0].date_str] + [""]*18]))
    with pytest.raises(RuntimeError, match="部分写入"):
        writer.write_batch(run.page, SHEET, 3, rows, method="turbo")
    run.sink.assert_not_called()
    writer._write_cells.assert_not_called()
    bulk.paste.assert_called_once()


@pytest.mark.parametrize("result", ["cleared", "partial", "unchanged", "outside", "changed"])
def test_bulk_clear_791_cells(run, result, tmp_path, monkeypatch):
    old = raw_sheet(P2, records(41, day=10))
    old.borders.clear()
    run.book[P2] = old
    before = deepcopy(run.book)
    plan = period.plan_period(old, records(11), 46)
    copied = [[v or "" for v in old.rows.get(r, [""] * 19)] for r in range(3, 47)]
    if result == "changed":
        copied[0][2] = "其他数据"
    monkeypatch.setattr(bulk, "copy", Mock(return_value=copied))

    def clear(page, sheet, ref, text):
        assert sheet == P2 and ref == "A3"
        assert bulk.rectangle(text, 44) == [[""] * 19] * 44
        if result == "partial":
            del old.cells[3, 0]
        if result in ("outside", "cleared"):
            for r, c in list(old.cells):
                if r >= 3 and c < 19:
                    del old.cells[r, c]
            if result == "outside":
                del old.cells[8, 19]

    bulk.paste.side_effect = clear
    run.sink.return_value = "stop"

    def apply():
        period_writer._clear_fast(run.page, before, plan, tmp_path, Mock())

    if result == "cleared":
        apply()
        bulk.paste.assert_called_once()
    else:
        with pytest.raises(RuntimeError):
            apply()
    assert bulk.paste.call_count == int(result != "changed")
    assert run.sink.call_count == int(result == "unchanged")


def test_buttons_are_single_use_and_session_bound(monkeypatch):
    import sys
    gr = MagicMock()
    gr.update.side_effect = lambda **kw: kw
    monkeypatch.setitem(sys.modules, "gradio", gr)
    controls = ProgressControls()

    def work():
        yield (speed.events.get()("暂停", True),)

    stream = controls.stream(work, 1)
    pause = next(stream)
    token = pause[2]
    assert token and token == pause[3]
    controls._handler("cell")(token, "another")
    assert token in controls.pending
    controls._handler("batch")(token, token)
    controls._handler("cell")(token, token)
    assert any(frame[0] == "batch" for frame in stream)
    assert not controls.pending


def test_copy_waits_for_two_consistent_rectangles(run, monkeypatch):
    rows = [r.to_tsv_cells() for r in records(10)]
    early = rows[:7] + [[""] * 19 for _ in range(3)]
    for obj, fn in [(bulk, "prime_grid"), (bulk, "focus_grid"), (bulk.formatting, "select_range"),
                    (bulk.formatting, "_guard"), (reader, "_wait_sheet_idle")]:
        monkeypatch.setattr(obj, fn, Mock())
    monkeypatch.setattr(bulk, "_copy_selected", Mock(side_effect=[early, rows, rows]))
    assert bulk.copy(run.page, SHEET, 3, 10) == rows
    assert bulk._copy_selected.call_count == 3


def test_range_wait_does_not_leave_selection_or_accept_one_ready_frame(run, monkeypatch):
    ready = dict(cur_ref="A1785", fb_editable="true", bold_disabled="false")
    busy = dict(ready, fb_editable="false", bold_disabled="true")
    probe = Mock(side_effect=[busy, ready, busy, ready, ready, ready])
    monkeypatch.setattr(reader, "_editor_state", probe)
    monkeypatch.setattr(reader, "select_address", Mock(side_effect=AssertionError("禁止收拢选区")))
    monkeypatch.setattr(reader.time, "sleep", Mock())
    assert reader.wait_range_editable(run.page, SHEET, "A1785:S1813")
    assert probe.call_count == 6 and run.report["operation_counts"]["range_wait"] == 1


@pytest.mark.parametrize("state", [
    None, dict(cur_ref="B1785", fb_editable="true", bold_disabled="false"),
    dict(cur_ref="A1785", fb_editable="false", bold_disabled="false"),
    dict(cur_ref="A1785", fb_editable="true", bold_disabled="true"),
    dict(cur_ref="A1785", fb_editable=None, bold_disabled=None),
])
def test_missing_busy_or_wrong_range_aborts(run, monkeypatch, state):
    monkeypatch.setattr(reader, "_editor_state", Mock(return_value=state))
    with pytest.raises(RuntimeError, match="停止写入"):
        reader.wait_range_editable(run.page, SHEET, "A1785:S1813", timeout_s=0)
    bulk.paste.assert_not_called()


def test_data_changes_while_selection_wakes_up_stop_write(run, monkeypatch):
    blank = [[""] * 19 for _ in range(29)]
    changed = deepcopy(blank)
    changed[-1][-1] = "42"
    for obj, fn in [(bulk, "prime_grid"), (bulk, "focus_grid"), (bulk.formatting, "select_range"),
                    (bulk.formatting, "_guard"), (reader, "_wait_sheet_idle"), (reader, "wait_range_editable")]:
        monkeypatch.setattr(obj, fn, Mock())
    monkeypatch.setattr(bulk, "_copy_selected", Mock(side_effect=[blank, blank, changed]))
    with pytest.raises(RuntimeError, match="内容发生变化"):
        bulk.copy(run.page, SHEET, 1785, 29, for_write=True)
    reader.wait_range_editable.assert_called_once_with(run.page, SHEET, "A1785:S1813")
    bulk.paste.assert_not_called()


@pytest.mark.parametrize("changed", [False, True])
def test_clipboard_restore_after_close_and_external_change(run, monkeypatch, changed):
    from contextlib import contextmanager
    clip = Mock()
    clip.user.GetClipboardOwner.return_value = clip.hwnd
    clip.backup.return_value = {13: b"original"}
    clip.text.return_value = "new"
    generation = [0]

    @contextmanager
    def opened():
        yield
        if not generation[0]:
            generation[0] = 4

    clip.opened = opened
    clip.sequence.side_effect = lambda: generation[0]
    monkeypatch.setattr(bulk, "Clipboard", Mock(return_value=clip))
    with bulk.borrowed("new") as handle:
        assert handle.owned == 4
        if changed:
            generation[0] += 1
    if changed:
        assert clip.replace.call_count == 1
    else:
        assert clip.replace.call_args.args[0] == {13: b"original"}
    clip.user.DestroyWindow.assert_called_once()


def test_partial_old_period_stops_before_any_navigation(run, monkeypatch):
    from agent.yongfeng.sheet_sync import service
    root = run.source.parent
    monkeypatch.setattr(service, "get_profile_dir", lambda: root / "profiles" / "test")
    monkeypatch.setattr(service, "load_checked_source", lambda _: {})
    for name in config.PERIOD_SHEETS.values():
        run.book[name] = raw_sheet(name, records(41))
    for n in range(3, 29):
        for c in range(19 if n < 28 else 5):
            del run.book[P2].cells[n, c]
            run.book[P2].rows[n][c] = None
    monkeypatch.setattr(service, "_plan", Mock())
    result = service.run_sync(run.page, run.source, apply=True, use_export=True)
    assert result["status"] == "blocked"
    assert "残缺" in result["message"]
    service._plan.assert_not_called()
    bulk.paste.assert_not_called()


def test_silent_copy_does_not_open_windows_clipboard(run, monkeypatch):
    monkeypatch.setattr(bulk, "borrowed", Mock(side_effect=AssertionError("静默复制不得占用系统剪贴板")))
    monkeypatch.setattr(bulk.formatting, "_guard", Mock())
    row1 = ["2026/12/16", "06:00", "自产烧结矿"] + ["1.50"] * 16
    row2 = ["2026/12/16", "08:00", "自产烧结矿"] + ["2.00"] * 16
    payload = "\t".join(row1) + "\n" + "\t".join(row2) + "\n"
    run.page.evaluate.side_effect = [None, None, payload, None]
    assert bulk._copy_selected(run.page, SHEET, "A3:S4", 2) == [row1, row2]
    run.page.keyboard.press.assert_called_with("Control+c")


def test_build_live_period_sheet_matches_period_plan_and_delta():
    from agent.yongfeng.sheet_sync import delta, live_read
    rows = records(2, day=16)
    lines = [
        [c or "" for c in period.HEADER],
        [c or "" for c in period.SUBHEADER],
        [f"{c} " if i >= 3 else c for i, c in enumerate(rows[0].to_tsv_cells())],
        [f"{c} " if i >= 3 else c for i, c in enumerate(rows[1].to_tsv_cells())],
        [""] * 19,
        [""] * 19,
        [*period.summary_cells(rows), *([""] * 7)],
    ]
    raw = live_read.build_live_period_sheet(P2, 1, lines)
    assert period.old_summary_row(raw) == 7
    plan = period.plan_period(raw, rows, 20)
    assert period.data_matches(raw, plan)
    new_rows = records(3, day=17)
    plan2 = period.plan_period(raw, new_rows, 20)
    work = delta.batches(raw, delta.period_lines(plan2), 50)
    assert len(work) == 3  # 明细1批 + 新汇总1批 + 清旧汇总1批


def test_delta_matches_returns_false_on_time_formatted_summary_cell():
    from agent.yongfeng.sheet_sync import delta
    expected = (*period.summary_cells(records(2, day=16)), *([""] * 7))
    actual = list(expected)
    actual[1] = "7:26"  # B 列仍为 H:MM 时间格式导致 2.31 显示成 7:26
    assert delta.matches(actual, expected) is False


def test_delta_formats_b_column_across_summary_data_and_clear_transitions(run, monkeypatch):
    from agent.yongfeng.sheet_sync import delta, formatting
    rows_old = records(4, day=9)
    summary_old = (*period.summary_cells(rows_old), *([""] * 7))
    data_new = tuple(records(1, day=16)[0].to_tsv_cells())
    summary_new = (*period.summary_cells(records(2, day=16)), *([""] * 7))

    calls = []

    def fake_optional_menu(page, sheet, ref, button, label):
        calls.append((ref, button, label))
        # 验证第一个菜单失败时能回退到常规格式
        return not (ref == "B34" and label == formatting.NUMERIC_FORMAT_LABEL)

    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(formatting, "_optional_menu", fake_optional_menu)
    monkeypatch.setattr(formatting, "set_period_time", Mock())

    # 1. 旧明细 -> 新汇总：尝试数值格式，未命中时回退常规
    b1 = delta.Batch(34, (tuple(rows_old[0].to_tsv_cells()),), (summary_new,))
    delta._format_time_or_summary(run.page, P2, b1)
    assert calls == [
        ("B34", "#toolbar-button-number-format", formatting.NUMERIC_FORMAT_LABEL),
        ("B34", "#toolbar-button-number-format", formatting.GENERAL_FORMAT_LABEL),
    ]

    # 2. 旧汇总 -> 新明细：切回时间格式
    calls.clear()
    b2 = delta.Batch(46, (summary_old,), (data_new,))
    delta._format_time_or_summary(run.page, P2, b2)
    formatting.set_period_time.assert_called_once_with(run.page, P2, 46, data_new[1])
    assert not calls

    # 3. 旧汇总 -> 清空：重置为常规格式，避免后续明细行 B 列变成小数
    calls.clear()
    b3 = delta.Batch(46, (summary_old,), (delta.EMPTY,))
    delta._format_time_or_summary(run.page, P2, b3)
    assert calls == [("B46", "#toolbar-button-number-format", formatting.GENERAL_FORMAT_LABEL)]
    formatting.set_period_time.assert_called_once()


def test_delta_repairs_b_column_display_format_on_readback(run, monkeypatch):
    from agent.yongfeng.sheet_sync import delta, formatting
    # 模拟 2#(副本) 场景：明细写入空行但 B 列残留 0.00 格式显示为 0.43；汇总行 B 列首次回读仍为 7:26
    data_row = tuple(records(1, day=16)[0].to_tsv_cells())
    summary_row = (*period.summary_cells(records(2, day=16)), *([""] * 7))
    formatted = []

    monkeypatch.setattr(reader, "select_address", Mock())
    monkeypatch.setattr(formatting, "set_period_time", Mock())
    monkeypatch.setattr(formatting, "_optional_menu",
                        lambda p, s, ref, btn, lbl: (formatted.append((ref, lbl)), True)[1])

    # 汇总行首读 7:26，修复格式后重读为正确数值
    bad_summary = list(summary_row)
    bad_summary[1] = "7:26"
    b_sum = delta.Batch(34, (data_row,), (summary_row,))
    assert delta._repair_b_column_format(run.page, P2, b_sum, [bad_summary]) is True
    assert formatted == [("B34", formatting.NUMERIC_FORMAT_LABEL)]

    # 明细行首读 B 列为小数 0.43（非 HH:MM），修复格式为时间
    formatted.clear()
    bad_data = list(data_row)
    bad_data[1] = "0.43"
    b_data = delta.Batch(20, (delta.EMPTY,), (data_row,))
    assert delta._repair_b_column_format(run.page, P2, b_data, [bad_data]) is True
    formatting.set_period_time.assert_called_once_with(run.page, P2, 20, data_row[1])
    assert not formatted
    # 主表恢复仍使用原有逻辑，不进入副表格式对话框。
    assert delta._repair_b_column_format(run.page, SHEET, b_data, [bad_data]) is True
    assert formatted == [("B20", formatting.TIME_FORMAT_LABEL)]
    formatting.set_period_time.assert_called_once()

    # 若其他列缺失（真部分写入），绝不触发格式修复
    formatted.clear()
    partial = list(bad_summary)
    partial[3] = ""
    assert delta._repair_b_column_format(run.page, P2, b_sum, [partial]) is False
    assert not formatted


def test_delta_apply_shrink_overwriting_time_cell_cleans_all_old_rows(run, monkeypatch):
    """复现 2#(副本) 从 41 行缩为 29 行、新汇总 R34 覆盖旧明细 R34 的完整 5 批流程。"""
    from agent.yongfeng.sheet_sync import delta, formatting
    old_rows = records(41, day=9)
    new_rows = records(29, day=16)
    old = raw_sheet(P2, old_rows)
    plan = period.plan_period(old, new_rows, 881)
    work = delta.batches(old, delta.period_lines(plan), 50)
    assert [(b.start, b.end) for b in work] == [(3, 31), (34, 34), (32, 33), (35, 43), (46, 46)]

    # 模拟在线单元格值 + B 列格式（原明细行 3..43 的 B 列为 time，原汇总 R46 为 number）
    grid = {n: list(delta.line(old, n)) for n in range(3, 47)}
    b_fmt = {n: "time" for n in range(3, 44)}
    b_fmt[46] = "number"
    selected = {"ref": "A1", "range": None}

    def copy_rows(page, sheet, start, count, *, for_write=False):
        selected["range"] = (start, count)
        out = []
        for n in range(start, start + count):
            row = list(grid.get(n, delta.EMPTY))
            # 如果汇总数值落在 time 格式的 B 格中，模拟腾讯文档复制出 7:26
            if row[0] == period.LABELS[0] and b_fmt.get(n) == "time":
                row[1] = "7:26"
            out.append(row)
        return out

    def paste_rows(page, sheet, ref, text):
        start = int(ref[1:])
        for off, line in enumerate(text.split("\n")):
            grid[start + off] = line.split("\t")

    def press_key(key):
        assert key == "Delete"
        start, count = selected["range"]
        for n in range(start, start + count):
            grid[n] = list(delta.EMPTY)

    def opt_menu(page, sheet, ref, button, label):
        assert button == "#toolbar-button-number-format"
        n = int(ref[1:])
        if label == formatting.NUMERIC_FORMAT_LABEL:
            b_fmt[n] = "number"
            return True
        if label == formatting.GENERAL_FORMAT_LABEL:
            b_fmt[n] = "general"
            return True
        if label == formatting.TIME_FORMAT_LABEL:
            b_fmt[n] = "time"
            return True
        return False

    run.page.evaluate.return_value = True
    run.page.keyboard.press.side_effect = press_key
    monkeypatch.setattr(bulk, "copy", copy_rows)
    monkeypatch.setattr(bulk, "paste", paste_rows)
    monkeypatch.setattr(verify, "read_block", copy_rows)
    monkeypatch.setattr(formatting, "_guard", Mock())
    monkeypatch.setattr(formatting, "_optional_menu", opt_menu)
    monkeypatch.setattr(reader, "select_address", lambda p, ref: selected.__setitem__("ref", ref))

    recorded = []
    delta.apply(run.page, P2, work, lambda stage, **kw: recorded.append((stage, kw)))
    # 全部 5 批均完成并验证，无 12/9 残留，仅剩 R34 一份汇总，且 R46 的 B 格式已恢复为 general
    assert [s for s, _ in recorded].count("delta_verified") == 5
    assert b_fmt[34] == "number"
    assert b_fmt[46] == "general"
    for n in (*range(32, 34), *range(35, 47)):
        assert tuple(grid[n]) == delta.EMPTY
    assert grid[34][0] == period.LABELS[0] and grid[34][1] == plan.summary[1]


def test_parse_live_row_handles_tencent_docs_trailing_spaces_and_percent():
    row = reader._parse_live_row(
        None,
        1536,
        [" 2026/12/20 ", " 22:27 ", " 自产烧结矿 ", "2.27 ", "18.91% ", " ", *(["1.50 "] * 13)],
    )
    assert row.date_str == "2026/12/20"
    assert row.time_str == "22:27"
    assert row.material == "自产烧结矿"
    assert row.values[:3] == (2.27, 18.91, None)


def test_live_read_copy_rows_uses_silent_copy_even_when_not_fast(monkeypatch):
    from agent.yongfeng.sheet_sync import live_read
    expected = [["2026/12/20", "22:27", "自产烧结矿"] + ["1.50"] * 16]
    monkeypatch.setattr(bulk, "copy", Mock(return_value=expected))
    monkeypatch.setattr(verify, "read_block", Mock(side_effect=AssertionError("不应回退到逐格公式栏读取")))
    assert not speed.fast()
    assert live_read._copy_rows(Mock(), SHEET, 3, 1) == expected
