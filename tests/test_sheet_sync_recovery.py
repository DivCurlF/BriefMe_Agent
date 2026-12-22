"""完全离线的五表模拟。保留真实的计划、备份、差异分批和跨表验收逻辑。"""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.yongfeng.sheet_sync import (
    browser, bulk, capacity, config, delta, formatting, period, prepare, reader, recovery, service, speed, verify,
)
from agent.yongfeng.sheet_sync.xlsx_reader import RawSheet
from test_sheet_sync_period import FIRST, SECOND, NOTE, P1, P2, records, raw_sheet, make_source


class Offline:
    def __init__(self, patch, root, book):
        self.page = SimpleNamespace(url=config.DOC_URL, evaluate=lambda *_: True,
                                    keyboard=SimpleNamespace(press=self.delete))
        self.book = deepcopy(book)
        self.root = root / "sheet_sync" / config.DOC_ID
        self.edits = []
        self.snapshots = 0
        self.fail_after = None
        patch.setattr(service, "get_profile_dir", lambda: root / "profiles" / "tencent_docs")
        patch.setattr(verify, "snapshot", self._snapshot)
        patch.setattr(verify, "check_document", Mock())
        patch.setattr(verify, "wait_saved", Mock())
        patch.setattr(verify, "refresh_and_verify", Mock())
        patch.setattr(capacity, "detect_max_physical_row", lambda *_: 50000)
        patch.setattr(capacity, "ensure_row_capacity", lambda *a, **kw: dict(after_max=50000))
        patch.setattr(reader, "find_live_last_row", self.tail)
        patch.setattr(reader, "ensure_row_loaded", Mock(return_value=True))
        patch.setattr(reader, "activate", lambda _, sheet: setattr(self, "sheet", sheet))
        patch.setattr(reader, "get_active_tab_name", lambda page: self.sheet)
        patch.setattr(reader, "select_address", Mock())
        patch.setattr(reader, "read_cell_via_formula_bar",
                      lambda _, cell, **kw: self.book[self.sheet].rows[int(cell[1:])][0])
        patch.setattr(reader, "_wait_sheet_idle", Mock())
        patch.setattr(bulk, "copy", self.copy)
        patch.setattr(bulk, "paste", self.paste)
        patch.setattr(formatting, "_guard", Mock())
        patch.setattr(formatting, "_optional_menu", Mock())
        patch.setattr(formatting, "set_period_time", Mock())
        patch.setattr(formatting, "select_range", Mock())
        patch.setattr(formatting, "clear_period_borders", self.clear_borders)
        patch.setattr(formatting, "apply_row_style", self.draw)
        patch.setattr(formatting, "_apply_grey_borders", self.draw_range)

    def _snapshot(self, *args):
        self.snapshots += 1
        return deepcopy(self.book)

    def tail(self, page, sheet, *args, **kwargs):
        self.sheet = sheet
        history, last = prepare.extract_sinter_rows(self.book[sheet])
        return last, history[-1]

    def copy(self, page, sheet, start, count, *, for_write=False):
        assert sheet == self.sheet
        self.region = sheet, start, count
        return [delta.line(self.book[sheet], n) for n in range(start, start + count)]

    def paste(self, page, sheet, ref, text):
        self.edit(sheet, int(ref[1:]), [line.split("\t") for line in text.split("\n")])

    def delete(self, key):
        assert key == "Delete"
        sheet, start, count = self.region
        self.edit(sheet, start, [delta.EMPTY] * count)

    def edit(self, sheet, start, lines):
        assert self.sheet == sheet
        if self.fail_after == len(self.edits):
            self.fail_after = None
            raise ConnectionError("模拟断线")
        self.edits.append((sheet, start, len(lines)))
        raw = self.book[sheet]
        for n, row in enumerate(lines, start):
            assert len(row) == 19
            raw.rows.pop(n, None)
            for c, val in enumerate(row):
                raw.cells.pop((n, c), None)
                if val:
                    raw.rows.setdefault(n, [None]*19)[c] = val
                    text = c % 2 == 0 if row[0] == period.LABELS[0] else c == 2
                    raw.cells[n, c] = ("text" if text else "n", val, None)

    def clear_borders(self, page, sheet, ref):
        edges = self.book[sheet].borders
        first, last = ref.split(":")
        for n, c in list(edges):
            if c < {"S": 19, "L": 12}[last[0]] and int(first[1:]) <= n <= int(last[1:]):
                edges.pop((n, c))

    def draw_range(self, page, sheet, ref):
        first, last = ref.split(":")
        self.draw(page, sheet, int(first[1:]), int(last[1:]), {"S": 19, "L": 12}[last[0]])

    def draw(self, page, sheet, start, end, width=19):
        for n in range(start, end + 1):
            for c in range(width):
                self.book[sheet].borders[n, c] = dict.fromkeys(
                    ("top", "bottom", "left", "right"), ("thin", "7F7F7F"))
        return dict(borders=True)

    def run(self):
        return service.run_sync(self.page, self.source, apply=True, skip_existing=True, use_export=True)

    def recover(self, action, ticket=None):
        return recovery.recover(self.page, action, ticket, root=self.root)


def sample(monkeypatch, tmp_path, *, append=False):
    new = records(11, day=17)
    tail = records(day=10) if append else new
    book = {m.target_sheet: raw_sheet(m.target_sheet, tail, summary=False) for m in (FIRST, SECOND)}
    book.update({P1: raw_sheet(P1, records(5, day=10) if append else new),
                 P2: raw_sheet(P2, records(41, day=10)), NOTE: RawSheet(NOTE, {})})
    env = Offline(monkeypatch, tmp_path, book)
    env.source = make_source(tmp_path / "local.xlsx", {m.key: new for m in (FIRST, SECOND)})
    return env


@pytest.mark.parametrize("interrupted", [None, 1, 2, 4])
def test_resume_and_restore(monkeypatch, tmp_path, interrupted):
    env = sample(monkeypatch, tmp_path)
    before = deepcopy(env.book)
    env.fail_after = interrupted
    report = env.run()
    if interrupted is not None:
        assert report["status"] == "needs_review" and report["error"] == "模拟断线", report
        assert env.snapshots == 2  # 同步前备份 + 异常后只读核查
        assert report["review"]["state"] == "remaining"
        _, ticket = env.recover("resume")
        assert len(env.edits) == interrupted
        env.snapshots = 0
        assert "续传完成" in env.recover("resume", ticket)[0]
        assert env.snapshots == 2
    else:
        assert report["status"] == "verified", report
        assert env.snapshots == 2
    assert all(name == P2 for name, *_ in env.edits)
    assert len(env.edits) == len(set(env.edits)) == 5
    assert env.run()["status"] == "unchanged"
    assert len(env.edits) == 5
    assert env.recover("resume")[1] is None
    _, ticket = env.recover("restore")
    assert len(env.edits) == 5 and ticket["action"] == "restore"
    env.snapshots = 0
    assert "已恢复" in env.recover("restore", ticket)[0]
    assert env.snapshots == 2
    verify.verify_snapshots(before, env.book, {})
    assert env.recover("restore")[1] is None


def test_summary_only_interruption_resume_and_restore(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path)
    env.book[P2] = raw_sheet(P2, records(11, day=17))
    for sheet in (P1, P2):
        for c in range(12):
            del env.book[sheet].borders[16, c]
    before = deepcopy(env.book)
    calls = []

    def draw(page, sheet, ref):
        calls.append((sheet, ref))
        if len(calls) == 2:
            raise TimeoutError("模拟第二张副表画线中断")
        env.draw_range(page, sheet, ref)

    monkeypatch.setattr(formatting, "_apply_grey_borders", draw)
    monkeypatch.setattr(formatting, "apply_row_style", Mock(side_effect=AssertionError("禁止重画明细")))
    clear = Mock(wraps=env.clear_borders)
    monkeypatch.setattr(formatting, "clear_period_borders", clear)
    report = env.run()
    assert report["status"] == "needs_review", report
    assert [item["action"] for item in report["period_sheets"]] == ["style", "style"]
    assert [item["style_range"] for item in report["period_sheets"]] == ["A16:L16"] * 2
    _, ticket = env.recover("resume")
    assert [item["sheet"] for item in ticket["remaining"] if item["style"]] == [P2]
    assert "续传完成" in env.recover("resume", ticket)[0]
    assert calls == [(P1, "A16:L16"), (P2, "A16:L16"), (P2, "A16:L16")]
    clear.assert_not_called()
    assert env.run()["status"] == "unchanged"
    assert "已恢复" in env.recover("restore", env.recover("restore")[1])[0]
    assert [c.args[2] for c in clear.call_args_list] == ["A16:L16"] * 2
    assert not env.edits
    verify.verify_snapshots(before, env.book, {})


def test_all_four_changed_and_undo_interruption(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path, append=True)
    before = deepcopy(env.book)
    report = env.run()
    assert report["status"] == "verified" and report["verified_rows"] == 22, report
    assert {edit[0] for edit in env.edits} == recovery.MASTER | recovery.PERIOD
    assert env.run()["status"] == "unchanged"
    env.fail_after = len(env.edits) + 1
    with pytest.raises(ConnectionError):
        env.recover("restore", env.recover("restore")[1])
    assert "已恢复" in env.recover("restore", env.recover("restore")[1])[0]
    assert all(before[k].cells == env.book[k].cells for k in before)


@pytest.mark.parametrize("issue", ["partial", "note", "formula", "foreign", "corrupt", "stale"])
def test_refuses_uncertain_changes(monkeypatch, tmp_path, issue):
    env = sample(monkeypatch, tmp_path)
    env.fail_after = 1
    env.run()
    _, ticket = env.recover("resume")
    raw = env.book[P2]
    if issue == "partial":
        raw.cells.pop((3, 3))
        raw.rows[3][3] = None
    elif issue == "note":
        raw.cells[4, 19] = "text", "外部备注", None
    elif issue == "formula":
        raw.cells[3, 3] = "n", "1.50", ("3/2", ())
    elif issue == "foreign":
        raw.cells[46, 0] = "text", "其他内容", None
        raw.rows[46][0] = "其他内容"
    elif issue == "corrupt":
        recovery.latest(env.root)[0].write_bytes(b"damaged")
    else:
        raw.borders.pop((3, 0))
    with pytest.raises((ValueError, RuntimeError)):
        env.recover("resume", ticket)
    assert len(env.edits) == 1


def test_skip_matching_rows_and_clear_only_after_data():
    old = raw_sheet(P2, records(14))
    new = records(11)
    new[1] = records(2, values=(2,)*5)[1]
    plan = period.plan_period(old, new, 100)
    work = delta.batches(old, delta.period_lines(plan), 10)
    assert [(b.start, b.end) for b in work] == [(4, 4), (16, 16), (14, 15), (19, 19)]


def test_resume_expansion_must_match_review(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path, append=True)
    env.fail_after = 0
    assert env.run()["status"] == "needs_review"
    limits = {P1: 10}
    monkeypatch.setattr(capacity, "detect_max_physical_row", lambda _, name, hint: limits.get(name, 100))
    expand = Mock(return_value={"after_max": 16})
    monkeypatch.setattr(capacity, "ensure_row_capacity", expand)
    preview, ticket = env.recover("resume")
    assert "需扩容 6 行" in preview
    expand.assert_not_called()
    limits[P1] = 11
    with pytest.raises(ValueError, match="有变化"):
        env.recover("resume", ticket)
    assert not env.edits
    assert "续传完成" in env.recover("resume", env.recover("resume")[1])[0]
    expand.assert_called_once_with(env.page, P1, 16, reserve_rows=0, expected_max=11)


def test_matching_foreign_row_without_checkpoint_is_not_ours(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path)
    env.fail_after = 1
    env.run()
    env.edit(P2, 46, [delta.EMPTY])
    for action in ["restore", "resume"]:
        with pytest.raises(ValueError, match="无对应写入记录"):
            env.recover(action)


def test_partial_write_stops_without_deleting_old_rows(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path)
    real_paste = env.paste

    def partial(*args):
        real_paste(*args)
        env.book[P2].cells.pop((3, 4))
        env.book[P2].rows[3][4] = None

    monkeypatch.setattr(bulk, "paste", partial)
    report = env.run()
    assert report["status"] == "needs_review" and "禁止重放" in report["error"]
    assert len(env.edits) == 1 and env.book[P2].rows[46][0] == period.LABELS[0]
    assert report["review"]["state"] == "conflict" and "ticket" not in report["review"]
    with pytest.raises(ValueError):
        env.recover("resume")


@pytest.mark.parametrize("failure", [ConnectionError("断网"), browser.LoginTimeoutError("登录失效")])
def test_failed_auto_review_preserves_first_error(monkeypatch, tmp_path, failure):
    env = sample(monkeypatch, tmp_path, append=True)
    env.fail_after = 0
    monkeypatch.setattr(verify, "snapshot", Mock(side_effect=[deepcopy(env.book), failure]))
    report = env.run()
    assert report["error"] == "模拟断线"
    assert report["review"] == dict(state="failed", error=str(failure))
    assert not env.edits


def test_completed_write_with_failed_readback_auto_accepts_once(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path)
    def export(*args):
        env.snapshots += 1
        if env.snapshots == 2:
            raise TimeoutError("验收回读超时")
        return deepcopy(env.book)
    monkeypatch.setattr(verify, "snapshot", export)
    report = env.run()
    assert report["status"] == "verified" and report["review"]["state"] == "complete"
    assert report["error"] == "验收回读超时" and "ticket" not in report["review"]
    assert len(env.edits) == len(set(env.edits)) == 5 and env.snapshots == 3
    assert len(report["weekly_report"]["items"]) == 2


def test_automatic_ticket_is_bound_and_resumes_with_captures(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path, append=True)
    env.fail_after = 1
    r = env.run()
    t = r["review"]["ticket"]
    assert len(env.edits) == 1
    pending = {i["sheet"]: i for i in t["remaining"]}
    assert pending[FIRST.target_sheet]["count"] == 0
    assert pending[SECOND.target_sheet]["details"] == 11
    with pytest.raises(ValueError, match="备份已变更"):
        recovery.recover(env.page, "resume", t, root=env.root, expected=dict(recovery.binding(r), run="0"*32))
    with pytest.raises(ValueError, match="有变化"):
        env.recover("restore", t)
    assert len(env.edits) == 1
    shots = {s: dict(path=f"{s}.png") for s in (P1, P2)}
    monkeypatch.setattr(service.period_capture, "can_capture", lambda _: True)
    monkeypatch.setattr(service.period_capture, "capture_period_screenshots", Mock(return_value=shots))
    out = {}
    recovery.recover(env.page, "resume", t, root=env.root, expected=recovery.binding(r), outcome=out)
    assert out["report"]["period_captures"] == shots
    # 原 1# 副表 5 行明细，续传时仅原汇总 B10 需要恢复时分格式。
    formatting.set_period_time.assert_called_once_with(env.page, P1, 10, "06:07")
    assert service.period_capture.capture_period_screenshots.call_args.kwargs["fit_rows"] is True
    assert {i["image_path"] for i in out["report"]["weekly_report"]["items"]} == {f"{P1}.png", f"{P2}.png"}
    assert sum(s == FIRST.target_sheet for s, *_ in env.edits) == 1
    with pytest.raises(ValueError, match="有变化"):
        env.recover("resume", t)


def test_style_only_never_replays_paste(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path)
    monkeypatch.setattr(formatting, "apply_row_style", Mock(side_effect=RuntimeError("框线超时")))
    r = env.run()
    t = r["review"]["ticket"]
    assert all(not i["count"] for i in t["remaining"]) and any(i["style"] for i in t["remaining"])
    edits = env.edits.copy()
    monkeypatch.setattr(formatting, "apply_row_style", env.draw)
    assert "续传完成" in env.recover("resume", t)[0]
    assert env.edits == edits


def test_protected_paste_is_inspected_in_separate_tab_not_retried(monkeypatch, tmp_path):
    from agent.yongfeng.sheet_sync import ui_bridge
    env = sample(monkeypatch, tmp_path, append=True)
    tab = Mock(url=config.DOC_URL)
    env.page.context = SimpleNamespace(new_page=Mock(return_value=tab))
    monkeypatch.setattr(browser, "wait_for_sheet_ready", Mock())
    modal = "出现问题 暂无权限——此范围已被保护，暂无编辑权限。如需编辑请联系创建者「私密名字」授予权限。"
    def denied(*_):
        env.page.evaluate = lambda *_: modal
        reader.require_unblocked(env.page)
    paste = Mock(side_effect=denied)
    monkeypatch.setattr(bulk, "paste", paste)
    r = env.run()
    paste.assert_called_once()
    tab.close.assert_called_once()
    assert not env.edits and env.snapshots == 2
    assert r["review"]["state"] == "protected" and "ticket" not in r["review"]
    message = ui_bridge.chat_summary_text(r)
    assert "没有编辑权限" in message and "私密名字" not in message and "是否继续" not in message


def test_mask_even_when_editor_is_ready_and_after_paste(monkeypatch):
    from agent.yongfeng.sheet_sync import writer
    monkeypatch.setattr(reader, "require_active", Mock())
    modal = "需要确认覆盖"
    state = dict(has_editor=True, cur_ref="A1785", fb_editable="true", bold_disabled="false")
    page = SimpleNamespace(evaluate=lambda script: state if "fb_editable" in script else modal)
    with pytest.raises(reader.ModalBlocked, match=modal):
        reader.ensure_cell_editable(page, SECOND.target_sheet, "A1785")
    read = Mock()
    monkeypatch.setattr(reader, "read_cell_via_formula_bar", read)
    monkeypatch.setattr(reader, "visible_modal_text", Mock(side_effect=["", modal]))
    monkeypatch.setattr(verify, "wait_saved", Mock())
    with pytest.raises(reader.ModalBlocked, match=modal):
        writer._confirm_paste(page, SECOND.target_sheet, 1785, [], {})
    read.assert_not_called()


def test_second_interruption_uses_original_binding_and_refreshes_plan(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path, append=True)
    env.fail_after = 0
    r = env.run()
    env.fail_after = 1
    out = {}
    _, t = recovery.recover(env.page, "resume", r["review"]["ticket"], expected=recovery.binding(r),
                            root=env.root, outcome=out)
    assert t["run"] == recovery.binding(r)["run"]
    assert out["report"]["review"]["state"] == "remaining"
    assert len(env.edits) == 1
    assert "续传完成" in env.recover("resume", t)[0]
    assert len([s for s, *_ in env.edits if s == FIRST.target_sheet]) == 1


def test_recheck_when_source_is_replaced(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path)
    env.fail_after = 0
    r = env.run()
    another = env.run()
    assert another["status"] == "verified"
    edits = env.edits.copy()
    with pytest.raises(ValueError, match="备份已变更"):
        recovery.recover(env.page, "resume", r["review"]["ticket"], root=env.root, expected=recovery.binding(r))
    assert env.edits == edits


def test_irreversible_time_precision_blocked_before_edit(monkeypatch, tmp_path):
    env = sample(monkeypatch, tmp_path)
    env.book[P2].cells[3, 1] = "n", "0.25001", None
    env.book[P2].rows[3][1] = "0.25001"
    report = env.run()
    assert report["status"] == "blocked" and not env.edits


@pytest.mark.parametrize("decision", ["stop", "batch"])
def test_confirmed_no_effect_requires_a_decision(monkeypatch, tmp_path, decision):
    env = sample(monkeypatch, tmp_path)
    env.page.reload = Mock()
    monkeypatch.setattr(browser, "wait_for_sheet_ready", Mock())
    attempts = []
    pauses = []

    def paste(*args):
        attempts.append(args[2])
        if len(attempts) > 1:
            env.paste(*args)

    def respond(message, paused):
        if paused:
            assert env.page.reload.called and not env.edits and attempts == ["A3"]
            pauses.append(message)
            return decision

    monkeypatch.setattr(bulk, "paste", paste)
    token = speed.events.set(respond)
    try:
        report = env.run()
    finally:
        speed.events.reset(token)
    assert len(pauses) == 1 and "未生效" in pauses[0]
    if decision == "batch":
        assert report["status"] == "verified" and attempts.count("A3") == 2
    else:
        assert report["status"] == "needs_review" and attempts == ["A3"] and not env.edits
