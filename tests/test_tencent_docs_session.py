from contextlib import contextmanager
from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest

from agent import tencent_docs as docs
from agent.scrap.sheet_sync import config
from agent.tencent_docs import grid as common
from agent.yongfeng.sheet_sync import browser, bulk, capacity, formatting, reader, session_pool


def test_switch_mutual_exclusion(monkeypatch):
    events = []
    target = config.DOC_ID, config.DOC_URL, config.validate_doc_url

    @contextmanager
    def opener(url, validate_url=None):
        if validate_url:
            assert validate_url(url) == target[0]
        events.append(("open", url, threading.get_ident()))
        try:
            yield SimpleNamespace(url=url, is_closed=lambda: False)
        finally:
            events.append(("close", url, threading.get_ident()))

    pool = docs.BrowserSession()
    assert docs.session is session_pool.session
    monkeypatch.setattr(browser, "wait_for_sheet_ready", Mock())
    try:
        def busy(page):
            with pytest.raises(browser.ProfileLockError):
                pool.execute(opener, Mock(), target=target)
            return page

        old = pool.execute(opener, busy, keep=lambda _: True)
        new = pool.execute(opener, lambda p: p, keep=lambda _: True, target=target)
        assert pool.execute(opener, lambda p: p, keep=lambda _: True, target=target) is new
        assert pool.execute(opener, lambda p: p) is not old
        assert [e[0] for e in events] == ["open", "close"] * 3
        assert [e[1] for e in events[::2]] == [old.url, target[1], old.url]
        assert len({e[2] for e in events}) == 1
        with pytest.raises(ValueError):
            pool.execute(opener, Mock(), target=("bad", *target[1:]))
        assert len(events) == 6
    finally:
        pool.close()


@pytest.mark.parametrize("col", ["C", "E"])
def test_probe_board(col, monkeypatch):
    grid = Mock()
    state = SimpleNamespace(n=10, ref="")
    asked = []

    def submit(page, ref):
        asked.append(ref)
        assert ref.startswith(col)
        if int(ref[1:]) <= state.n:
            state.ref = ref
        return state.ref

    grid.submit_address.side_effect = submit
    button, field = Mock(), Mock()
    button.click.side_effect = lambda **kw: setattr(state, "n", state.n+3)
    field.input_value.return_value = "3"
    monkeypatch.setattr(formatting, "_visible_item", lambda p, s: {
        capacity._EXPAND_BUTTON: button, capacity._EXPAND_INPUT: field}.get(s))
    result = docs.ensure_row_capacity(Mock(), "test", 13, expected_max=10, reserve_rows=0,
                                      probe_col=col, grid=grid)
    assert result["after_max"] == 13 and asked.count(col+"10") >= 2
    grid.wait_saved.assert_called_once()


def test_range_and_paste_event(monkeypatch):
    grid = docs.Grid(config.validate_doc_url, config.EXPECTED_TABS)
    monkeypatch.setattr(formatting, "submit_address", lambda p, ref, **kw: ref)
    grid.select_range(None, "A1:W2")
    with pytest.raises(ValueError):
        formatting.select_range(None, "A1:W2")
    with pytest.raises(ValueError):
        grid.select_range(None, "A1:X2")
    page = Mock(url=config.DOC_URL)
    monkeypatch.setattr(common.Grid, "check_document", lambda self, p: config.INLET_SHEET)
    monkeypatch.setattr(common.Grid, "ensure_cell_editable", Mock())
    monkeypatch.setattr(common.Grid, "_focus", Mock())
    page.evaluate.return_value = True
    grid.paste_html(page, "A3", "<table></table>", "1\t2")
    js, args = page.evaluate.call_args.args
    assert "dt.setData('text/html'" in js and "dt.setData('text/plain'" in js
    assert "new ClipboardEvent('paste'" in js and "document.activeElement" in js and "masked" in js
    assert args["plain"] == "1\t2" and args["ref"] == "A3"
    assert "e.isTrusted" in bulk.INIT and "key === 'text/plain'" in bulk.INIT
    page.keyboard.press.assert_not_called()
    page.evaluate.return_value = False
    with pytest.raises(RuntimeError):
        grid.paste_html(page, "A3", "<table></table>", "123")
    with pytest.raises(ValueError):
        grid.paste_html(page, "A3", '<table tdoc-sheet-type="sheet">', "x")
    with pytest.raises(RuntimeError, match="工作表"):
        grid.paste_html(page, "A3", "<table></table>", "1", expected_sheet=config.OUTLET_SHEET)


def test_extra_tab_blocks(monkeypatch):
    grid = docs.Grid(config.validate_doc_url, config.EXPECTED_TABS)
    monkeypatch.setattr(browser, "is_login_required", lambda p: False)
    monkeypatch.setattr(reader, "list_sheet_tabs", lambda p: [
        {"name": name, "active": name == config.INLET_SHEET}
        for name in (*config.EXPECTED_TABS, "其他")])
    with pytest.raises(RuntimeError, match="工作表"):
        grid.check_document(SimpleNamespace(url=config.DOC_URL))
