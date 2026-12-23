from dataclasses import replace
from datetime import date
from html import escape
import re

import pytest

from agent.scrap.inlet_outlet import SourceTruck, build_tables, write_workbook
from agent.scrap.weekly_txt import build_weekly_txt
from agent.scrap.sheet_sync import html_writer, source
from agent.scrap.sheet_sync.models import History


@pytest.fixture
def local(tmp_path):
    rows = [
        SourceTruck(f"2026-12-{d}", plate, 2, grade, 100, "精炉料一", 90,
                    100, 110, "重废", 95, 90)
        for d, plate, grade in [(15, "苏A1", "重废"), (15, "苏A2", "精炉料一"),
                                (15, "苏A3", "精炉料一"), (16, "苏A4", "精炉料二")]
    ]
    start, end = "2026-12-14", "2026-12-16"
    path = tmp_path / f"镔鑫料型_inlet_outlet_{start}_{end}_新.xlsx"
    write_workbook(build_tables(rows, start_date=start, end_date=end), path)
    (tmp_path / "周报_新.txt").write_text(build_weekly_txt(rows, start, end), encoding="utf-8-sig")
    return source.read_source(path)


@pytest.fixture
def history(local):
    day = date(2026, 12, 13)
    r = local.days[-1].rows[0]
    row = replace(r, values=(88, day, *r.values[2:]))
    previous = replace(local.days[-1], day=day, first_row=100, rows=(row,))
    period = replace(local.period, start=date(2026, 12, 10), end=date(2026, 12, 14),
                     seq=63, first_row=600)
    return History((previous,), (period,), 110, 662)


def raw_copy(html, *, seq=89):
    serial = iter(range(seq, seq+500))
    html = re.sub(r'(<td [^>]+)>(=A\d+\+1)</td>',
                  lambda m: m[1] + ' data-online-sheet-formula="=R[-1]C[0]+1">' +
                  str(next(serial)) + '</td>', html)
    cols = "".join('<col hiddenCol="hiddenCol">' if i in (12, 18) else '<col width="80">'
                   for i in range(23))
    full = html.replace("<tr", cols + "<tr", 1)
    visible = full.replace('<col hiddenCol="hiddenCol">', "").replace("<td></td>", "")
    return visible + "<!--tdoc-full-html:" + escape(full) + "-->"


def inlet_copy(days):
    return raw_copy(html_writer.build_inlet(days)[0])
