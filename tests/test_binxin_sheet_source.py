from dataclasses import replace
from datetime import date
from hashlib import sha256

import pytest
from openpyxl import load_workbook

from agent.scrap.sheet_sync import config, plan, source


@pytest.mark.parametrize("bad", ["", "DOfflineSheetFixture", "x/x", "x?", "x."])
def test_forbidden_even_if_configured(bad, monkeypatch):
    monkeypatch.setattr(config, "DOC_ID", bad)
    with pytest.raises(ValueError):
        config.validate_doc_id(bad)


@pytest.mark.parametrize("url", [
    "http://docs.qq.com/sheet/{}", "https://docs.qq.com.evil/sheet/{}",
    "https://a@docs.qq.com/sheet/{}", "https://docs.qq.com/sheet/{}/x",
    "https://docs.qq.com/doc/{}", "https://docs.qq.com/sheet/other",
])
def test_whitelist(url):
    assert config.validate_doc_url(config.DOC_URL) == "DOfflineScrapSheetFixture"
    with pytest.raises(ValueError):
        config.validate_doc_url(url.format(config.DOC_ID))


def test_root_isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert config.sync_root() == tmp_path / "BriefMe" / "sheet_sync" / config.DOC_ID
    monkeypatch.setenv("LOCALAPPDATA", str(config.Path.cwd()))
    with pytest.raises(ValueError):
        config.sync_root()


def test_input(local):
    assert len(local.days) == 2 and len(local.days[0].rows) == 3
    assert local.period.start == date(2026, 12, 14) and len(local.period.rows) == 9
    assert local.sha256 == sha256(local.path.read_bytes()).hexdigest()
    assert local.text.startswith("12.14-12.16") and local.text.endswith("\n")
    assert local.days[0].rows[1].values[8] == local.days[0].rows[0].values[8]
    path = local.path.rename(str(local.path).replace("_新.xlsx", ".xlsx"))
    local.txt.rename(path.with_name("周报.txt"))
    assert source.read_source(path).text == local.text


@pytest.mark.parametrize("case", ["column", "type", "date", "txt", "formula", "missing_tab"])
def test_reject_source(local, case):
    book = load_workbook(local.path)
    if case == "column":
        book["inlet"].delete_cols(21)
    if case == "type":
        book["inlet"]["E3"] = "精炉料I级"
    if case == "date":
        book["outlet"]["C2"] = date(2026, 12, 18)
    if case == "txt":
        local.txt.write_text("12.14-12.15", encoding="utf8")
    if case == "formula":
        book["inlet"]["C3"] = "=1+1"
    if case == "missing_tab":
        del book["outlet"]
    book.save(local.path)
    with pytest.raises(ValueError):
        source.read_source(local.path)


def test_counter_same_plate_duplicate_reorder(local):
    d = local.days[0]
    a, b, c = d.rows
    normalized = replace(a, values=(*a.values[:2], "苏 a·1", *a.values[3:]))
    remote = replace(d, rows=(c, b, normalized))
    assert not plan.plan_inlet(local, (remote, local.days[1]))
    twice = replace(d, rows=(a, a, c))
    src = replace(local, days=(twice, local.days[1]))
    assert not plan.plan_inlet(src, (twice, local.days[1]))
    with pytest.raises(ValueError):
        plan.plan_inlet(src, (d, local.days[1]))


@pytest.mark.parametrize("case", ["half", "date_gap", "extra", "weight", "rate", "station"])
def test_inlet_block(local, case):
    first, second = local.days
    if case == "date_gap":
        remote = (second,)
    elif case == "extra":
        remote = (first, second)
        local = replace(local, days=(first,))
    elif case == "half":
        remote = (replace(first, rows=first.rows[:1]),)
    else:
        row = first.rows[0]
        values = list(row.values)
        values[{"rate": 8, "weight": 14, "station": 3}[case]] = 999
        remote = (replace(first, rows=(replace(row, values=tuple(values)), *first.rows[1:])),)
    with pytest.raises(ValueError):
        plan.plan_inlet(local, remote)


def test_rolling_and_skipped(local, history):
    p = plan.build_plan(local, history)
    assert [d.first_row for d in p.append_days] == [101, 104]
    assert p.append_period.seq == 64 and p.append_period.first_row == 609
    assert plan.plan_outlet(local.period, (p.append_period,)) is None


@pytest.mark.parametrize("case", ["conflict", "duplicate", "incomplete", "start", "reverse", "end"])
def test_outlet_block(local, history, case):
    old, = history.periods
    period = local.period
    if case == "conflict":
        old = replace(period, rows=period.rows[::-1])
    elif case == "incomplete":
        old = replace(old, complete=False)
    elif case == "start":
        old = replace(old, start=period.start)
    elif case == "end":
        old = replace(old, end=period.end)
    entries = (old, old) if case == "duplicate" else (period, old) if case == "reverse" else (old,)
    p = plan.build_plan(local, replace(history, periods=entries))
    assert p.blocked and not p.append_days and not p.append_period
    if case == "start":
        assert any("周期表同起点" in e and "第 63 期" in e and "2026-12-14 至 2026-12-16" in e and "~" not in e for e in p.errors)
    elif case == "end":
        assert any("周期表截止日期未推进" in e and "第 63 期" in e and "~" not in e for e in p.errors)
