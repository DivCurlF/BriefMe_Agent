"""Phase 1 单元测试：增量去重、冲突检测、历史补录拦截与白名单校验。"""
from __future__ import annotations

import pytest

from agent.yongfeng.sheet_sync.compare import compare_sheet_rows
from agent.yongfeng.sheet_sync.config import DOC_ID, DOC_URL, validate_doc_url
from agent.yongfeng.sheet_sync.models import SinterRow


def _row(date_str: str, time_str: str, base: float = 1.0, row_num: int = 3) -> SinterRow:
    vals = tuple(round(base + i * 0.1, 2) for i in range(16))
    return SinterRow(
        date_str=date_str,
        time_str=time_str,
        material="自产烧结矿",
        values=vals,
        source_row_num=row_num,
    )


def test_validate_doc_url_whitelist():
    assert validate_doc_url(DOC_URL) == DOC_ID
    assert validate_doc_url(f"https://docs.qq.com/sheet/{DOC_ID}") == DOC_ID

    with pytest.raises(ValueError):
        validate_doc_url("https://docs.qq.com/sheet/PRODUCTION_DOC_ID?tab=abc")
    with pytest.raises(ValueError):
        validate_doc_url(f"https://evil.example.com/sheet/{DOC_ID}")
    with pytest.raises(ValueError):
        validate_doc_url("javascript:alert(1)")


def test_compare_incremental_append_and_idempotency():
    remote = [
        _row("2026/12/10", "06:08", base=1.0, row_num=1478),
        _row("2026/12/10", "22:03", base=2.0, row_num=1479),
    ]
    source = [
        _row("2026/12/13", "06:32", base=3.0, row_num=3),
        _row("2026/12/13", "10:15", base=4.0, row_num=4),
    ]

    diff = compare_sheet_rows(
        key="cheng3_1",
        source_sheet="成3#烧结矿",
        target_sheet="永锋烧结矿统计表成3皮带_1#烧结",
        remote_rows=remote,
        remote_last_row=1479,
        source_rows=source,
    )
    assert not diff.has_blocking_issues
    assert len(diff.new_rows) == 2
    assert len(diff.duplicate_rows) == 0
    assert diff.target_start_row == 1480
    assert diff.target_range == "A1480:S1481"
    assert len(diff.tsv_text.splitlines()) == 2
    assert len(diff.content_hash) == 64

    # 模拟追加后再跑一次：必须 0 新增、2 重复
    remote_after = remote + [
        _row("2026/12/13", "06:32", base=3.0, row_num=1480),
        _row("2026/12/13", "10:15", base=4.0, row_num=1481),
    ]
    diff_again = compare_sheet_rows(
        key="cheng3_1",
        source_sheet="成3#烧结矿",
        target_sheet="永锋烧结矿统计表成3皮带_1#烧结",
        remote_rows=remote_after,
        remote_last_row=1481,
        source_rows=source,
    )
    assert not diff_again.has_blocking_issues
    assert len(diff_again.new_rows) == 0
    assert len(diff_again.duplicate_rows) == 2
    assert diff_again.target_range == ""
    assert diff_again.tsv_text == ""


def test_compare_detects_conflict_and_blocks():
    remote = [_row("2026/12/10", "06:08", base=1.0, row_num=100)]
    source = [_row("2026/12/10", "06:08", base=9.9, row_num=3)]

    diff = compare_sheet_rows(
        key="cheng3_1",
        source_sheet="成3#烧结矿",
        target_sheet="永锋烧结矿统计表成3皮带_1#烧结",
        remote_rows=remote,
        remote_last_row=100,
        source_rows=source,
    )
    assert diff.has_blocking_issues
    assert len(diff.conflicts) == 1
    assert diff.conflicts[0].key == ("2026/12/10", "06:08")
    assert "D" in diff.conflicts[0].diff_columns


def test_compare_flags_backfill_and_duplicates():
    remote = [
        _row("2026/12/10", "22:03", base=1.0, row_num=10),
        _row("2026/12/10", "22:03", base=1.0, row_num=11),  # 历史重复
    ]
    source = [
        _row("2026/12/09", "08:00", base=2.0, row_num=3),  # 早于末行但缺失
        _row("2026/12/13", "06:32", base=3.0, row_num=4),
        _row("2026/12/13", "06:32", base=3.0, row_num=5),  # 来源重复
    ]

    diff = compare_sheet_rows(
        key="cheng3_1",
        source_sheet="成3#烧结矿",
        target_sheet="永锋烧结矿统计表成3皮带_1#烧结",
        remote_rows=remote,
        remote_last_row=11,
        source_rows=source,
    )
    assert diff.has_blocking_issues
    assert len(diff.history_duplicates) == 1
    assert len(diff.source_duplicates) == 1
    assert len(diff.backfill_rows) == 1
    assert len(diff.new_rows) == 1


@pytest.mark.parametrize("url", [
    DOC_URL.replace("https:", "http:"),
    DOC_URL.replace("docs.qq.com", "name@docs.qq.com"),
    DOC_URL.replace("?tab", "/other?tab"),
])
def test_restrict_actual_url(url):
    with pytest.raises(ValueError):
        validate_doc_url(url)


def test_live_overlap_policy_without_local_baseline():
    from agent.yongfeng.sheet_sync.compare import compare_live_rows
    from agent.yongfeng.sheet_sync.config import SHEET_MAPPINGS
    old = _row("2026/12/10", "19:00", row_num=9)
    tail = _row("2026/12/10", "22:03", row_num=10)
    new = _row("2026/12/11", "06:08")

    def compare(rows, **kwargs):
        return compare_live_rows(SHEET_MAPPINGS[0], rows, 10, tail, **kwargs)

    assert compare([new]).target_range == "A11:S11"
    assert not compare([tail]).new_rows
    assert compare([tail, new]).has_blocking_issues
    assert compare([tail, new], skip_existing=True).new_rows == [new]
    assert compare([old, new], skip_existing=True).has_blocking_issues
    assert not compare([old, new], history=[old, tail], skip_existing=True).has_blocking_issues
    assert compare([_row(*tail.key, base=2), new], skip_existing=True).conflicts
    assert compare([new, tail], skip_existing=True).has_blocking_issues
    assert compare([new, new]).source_duplicates
    assert compare([_row("2026/12/10", "23:03")]).new_rows
