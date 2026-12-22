"""Phase 2 单元测试：只读探路（工作表精确切换、名称框定位、剪贴板哨兵与空区校验）。"""
from __future__ import annotations

from typing import Any, Dict, List

import pytest

from agent.yongfeng.sheet_sync import reader

from agent.yongfeng.sheet_sync.config import SHEET_MAPPINGS, DOC_URL
from agent.yongfeng.sheet_sync.models import SinterRow
from agent.yongfeng.sheet_sync.reader import (
    is_copied_matrix_empty,
    matches_expected_row,
    probe_document,
    read_range_via_clipboard,
    switch_to_sheet_tab,
)


class _FakeTabItem:
    def __init__(self, page: "_FakeSheetPage", idx: int):
        self._page = page
        self._idx = idx

    def inner_text(self, timeout: int = 2000) -> str:
        return self._page.tabs[self._idx]

    def get_attribute(self, name: str) -> str:
        is_active = self._page.active_idx == self._idx
        if name == "aria-selected":
            return "true" if is_active else "false"
        if name == "class":
            return "tab-item active" if is_active else "tab-item"
        return ""

    def click(self, timeout: int = 5000) -> None:
        self._page.active_idx = self._idx


class _FakeTabListLocator:
    def __init__(self, page: "_FakeSheetPage"):
        self._page = page

    def count(self) -> int:
        return len(self._page.tabs)

    def nth(self, idx: int) -> _FakeTabItem:
        return _FakeTabItem(self._page, idx)


class _FakeNameBox:
    def __init__(self, page: "_FakeSheetPage"):
        self._page = page

    def count(self) -> int:
        return 1 if self._page.has_name_box else 0

    @property
    def first(self):
        return self

    def is_visible(self) -> bool:
        return self._page.has_name_box

    def click(self, timeout: int = 3000) -> None:
        pass

    def fill(self, value: str, timeout: int = 3000) -> None:
        self._page.selected_range = value

    def press(self, key: str, timeout: int = 3000) -> None:
        pass


class _FakeEmptyLocator:
    def count(self) -> int:
        return 0


class _FakeKeyboard:
    def __init__(self, page: "_FakeSheetPage"):
        self._page = page

    def press(self, combo: str) -> None:
        if combo == "Control+c":
            key = (self._page.tabs[self._page.active_idx], self._page.selected_range)
            if key in self._page.range_payloads:
                self._page.clipboard = self._page.range_payloads[key]


class _FakeSheetPage:
    def __init__(
        self,
        tabs: List[str],
        range_payloads: Dict[tuple[str, str], str],
        *,
        has_name_box: bool = True,
    ):
        self.tabs = tabs
        self.active_idx = 0
        self.selected_range = ""
        self.clipboard = ""
        self.range_payloads = range_payloads
        self.has_name_box = has_name_box
        self.keyboard = _FakeKeyboard(self)

    def locator(self, selector: str) -> Any:
        if selector == ".sheet-tab-bar [role='tab']":
            return _FakeTabListLocator(self)
        if selector == "input[class*='name-box']":
            return _FakeNameBox(self)
        return _FakeEmptyLocator()

    def evaluate(self, script: str, arg: Any = None) -> Any:
        if "writeText" in script:
            self.clipboard = str(arg)
            return None
        if "readText" in script:
            return self.clipboard
        return None


def _sample_row() -> SinterRow:
    vals = (2.29, 19.76, 45.56, 22.14, 10.25, 2.49, 16.25, 41.82, 25.69, 13.75, 2.90, 0.20, 3.51, 3.74, 3.55, 3.50)
    return SinterRow(date_str="2026/12/10", time_str="22:03", material="自产烧结矿", values=vals, source_row_num=1479)


def test_exact_tab_switch_never_confuses_copy_sheet(monkeypatch):
    monkeypatch.setattr("agent.yongfeng.sheet_sync.reader.time.sleep", lambda _s: None)
    tabs = [
        "永锋烧结矿统计表成3皮带_1#烧结(副本)",
        "永锋烧结矿统计表成3皮带_1#烧结",
    ]
    page = _FakeSheetPage(tabs, {})
    ok, active = switch_to_sheet_tab(page, "永锋烧结矿统计表成3皮带_1#烧结")
    assert ok is True
    assert active == "永锋烧结矿统计表成3皮带_1#烧结"


def test_clipboard_sentinel_prevents_false_empty_on_copy_failure(monkeypatch):
    monkeypatch.setattr("agent.yongfeng.sheet_sync.reader.time.sleep", lambda _s: None)
    page = _FakeSheetPage(["永锋烧结矿统计表成3皮带_1#烧结"], range_payloads={})
    # range_payloads 中无该选区 → Ctrl+C 不更新剪贴板 → 哨兵未被覆盖 → 返回 None
    got = read_range_via_clipboard(page, "A1480:S1484")
    assert got is None
    assert is_copied_matrix_empty(got) is None


def test_probe_document_succeeds_on_matching_last_row_and_empty_target(monkeypatch):
    monkeypatch.setattr("agent.yongfeng.sheet_sync.reader.time.sleep", lambda _s: None)
    row = _sample_row()
    t1 = SHEET_MAPPINGS[0].target_sheet
    t2 = SHEET_MAPPINGS[1].target_sheet
    tabs = [t1, f"{t1}(副本)", t2, f"{t2}(副本)", "统计方法说明"]
    empty_block = "\n".join("\t".join([""] * 19) for _ in range(5))

    page = _FakeSheetPage(
        tabs,
        range_payloads={
            (t1, "A1479:S1479"): row.to_tsv_line(),
            (t1, "A1480:S1484"): empty_block,
            (t2, "A1756:S1756"): row.to_tsv_line(),
            (t2, "A1757:S1761"): empty_block,
        },
    )
    report = probe_document(
        page,
        doc_url=DOC_URL,
        expected_last_rows={
            t1: (1479, row, 5),
            t2: (1756, row, 5),
        },
    )
    assert report.ok is True
    assert len(report.all_tabs) == 5
    assert all(s.last_row_matched and s.target_area_is_empty for s in report.sheets)


def test_matches_expected_row_tolerates_date_format_variants():
    row = _sample_row()
    copied = ["2026-12-10", "22:03:00", "自产烧结矿"] + [f"{v:.2f}" for v in row.values]
    assert matches_expected_row(copied, row) is True


def _mock_live(monkeypatch, end, changes):
    calls = []
    sheet = SHEET_MAPPINGS[0].target_sheet
    page = _FakeSheetPage([sheet], {})
    page.url = reader.DOC_URL

    def read(page, ref, **kwargs):
        calls.append(ref)
        if ref in changes:
            return changes[ref]
        n = int(ref[1:])
        if n > end:
            return ""
        return {"A": "2026/12/10", "B": "22:03" if n == end else "21:03",
                "C": "自产烧结矿"}.get(ref[0], "1.00")

    monkeypatch.setattr(reader, "read_cell_via_formula_bar", read)
    monkeypatch.setattr(reader.time, "sleep", lambda _: None)
    return page, sheet, calls


@pytest.mark.parametrize("hint", [None, 1475, 1479, 1756])
def test_live_tail_search(monkeypatch, hint):
    page, sheet, calls = _mock_live(monkeypatch, 1479, {"A1479": ""})
    n, tail = reader.find_live_last_row(page, sheet, hint)
    assert n == 1479 and tail.key == ("2026/12/10", "22:03")
    assert "S1480" in calls and len(calls) < 120


@pytest.mark.parametrize("changes", [
    {"B1480": "", "B1481": "12:00"}, {"E1480": "1"}, {"C1479": ""},
    {"B1479": None}, {"B1478": ""}, {"B1479": "18:00"},
])
def test_live_tail_rejects_hole_or_partial(monkeypatch, changes):
    page, sheet, _ = _mock_live(monkeypatch, 1479, changes)
    with pytest.raises((ValueError, RuntimeError)):
        reader.find_live_last_row(page, sheet, 1479)
