from dataclasses import replace
from datetime import date
from html import escape
from unittest.mock import Mock

import pytest

from binxin_sheet_fixture import inlet_copy, raw_copy
from agent.scrap.sheet_sync import capture, config, html_writer as writer, reader, verify
from agent.scrap.sheet_sync.table import parse_copy_html, _Parser


def test_clean_inlet(local):
    assert config.LOCAL_TO_REMOTE == (*range(12), *range(13, 18), *range(19, 23))
    html, tsv = writer.build_inlet(local.days)
    assert all(s not in html for s in ("tdoc-sheet-type", "xmlns:", "selectType", "<tdocs", "class="))
    assert html.count('rowspan="3"') == 3 and html.count("<td></td>") == 8
    assert "=A2+1" in html and "=A5+1" in html and "0.00%" in html
    lines = [s.split("\t") for s in tsv.splitlines()]
    assert all(len(r) == 23 and not r[12] and not r[18] for r in lines)
    assert lines[1][1] == lines[1][8] == lines[1][11] == ""
    cells = _Parser().parse(html, 4).grid(23)
    assert [cells[0][i].style["background-color"] for i in (4, 6, 9)] == [
        writer.BLUE, "#ffffff", writer.BLUE]
    assert "0.00" in cells[0][21].style["mso-number-format"]
    big = replace(local.days[0], rows=local.days[0].rows * 20)
    assert list(writer.batches([big, local.days[1]])) == [(big,), (local.days[1],)]


def test_clean_outlet(local):
    html, plain = writer.build_outlet(replace(local.period, seq=64))
    assert "tdoc-sheet-type" not in html and "class=" not in html
    assert html.count('rowspan="9"') == 3 and html.count('rowspan="8"') == 1
    assert html.count("height:27px") == 9 and html.count("14pt") == 9
    assert all(len(x.split("\t")) == 14 for x in plain.splitlines())
    cells = _Parser().parse(html, 9).grid(14)
    assert cells[0][0].text == "64" and cells[0][0].style["background-color"] == "#fce4d6"
    assert cells[0][1].style["background-color"] == "#e2efda"
    assert cells[7][9].style["background-color"] == "#92d050"
    assert cells[8][9].style["background-color"] == "#99ddff"
    assert cells[8][4].style["background-color"] == "#ddebf7"
    assert cells[5][4].style["border-bottom"] == "1.0pt solid #8497b0"
    assert cells[8][13].style["border-bottom"] == "1.5pt solid #1f4e78"
    assert cells[7][9].style["border-bottom"] == "1.5pt solid #8497b0"
    assert cells[0][4].style["border-right"] == ".5pt solid #000000"


def test_escaped_copy_and_precise_value(local):
    raw = inlet_copy(local.days)
    block = parse_copy_html(raw, 4)
    assert block.cells[0][0].formula == "=R[-1]C[0]+1"
    assert len(block.visible.grid(21)) == 4 and block.cells[0][12].empty
    assert reader.read_days(block.cells, 3)[0].rows[0].values[1:] == local.days[0].rows[0].values[1:]
    cell = _Parser().parse("""<style>.x{font-size:10pt}</style><table><tr>
        <td class="x" data-online-value='{"v":0.012345}'>1.23%</td></tr></table>""", 1).grid(1)[0][0]
    assert cell.value == "0.012345" and cell.style["font-size"] == "10pt"


@pytest.mark.parametrize("case", ["marker", "hidden", "occupied", "filtered", "row", "formula"])
def test_filter_or_hidden_column_block(local, case):
    raw = inlet_copy(local.days)
    visible, full = raw.split("<!--")
    if case == "marker":
        raw = visible
    elif case == "hidden":
        raw = visible + "<!--" + full.replace("hiddenCol", "other")
    elif case == "filtered":
        raw = visible.replace("<tr>", "", 1) + "<!--" + full
    elif case == "row":
        raw = visible + "<!--" + full.replace(escape("<tr>"), escape('<tr hiddenRow="hiddenRow">'), 1)
    else:
        td = '<td data-online-sheet-formula="=1"></td>' if case == "formula" else "<td>1</td>"
        raw = visible + "<!--" + full.replace(escape("<td></td>"), escape(td), 1)
    with pytest.raises(ValueError):
        parse_copy_html(raw, 4)
    # 合并单元格越界撑大复制行数时，给出明确合并诊断而非误报隐藏行
    with pytest.raises(ValueError, match="合并单元格"):
        parse_copy_html(inlet_copy(local.days), 3)


def test_period_index_legacy_gaps_and_tail(local):
    period = replace(local.period, seq=63, first_row=4)
    old = ["1", "赛迪", "2026/12/1", "2026/12/7", "旧格式"] + [""] * 9
    prefix = "<tr>" + "".join(f"<td>{v}</td>" for v in old) + "</tr><tr>" + "<td></td>" * 14 + "</tr>"
    html = writer.build_outlet(period)[0].replace("<tr ", prefix + "<tr ", 1)
    block = parse_copy_html(html, 11, inlet=False)
    periods = reader.read_periods(block.cells)
    assert len(periods) == 2 and not periods[0].complete and periods[1] == period
    with pytest.raises(ValueError):
        reader.read_periods(block.cells[:-1])


@pytest.fixture
def copied(local):
    body = parse_copy_html(inlet_copy(local.days), 4).visible
    html = """<table onclick="x"><tr><td colspan="21" onerror="x"
        style="background:url(http://invalid);color:red"><img src='x'>表头</td></tr>
        <tr><td colspan="21">表头2</td></tr></table>"""
    return _Parser().parse(html, 2), body


def test_captures_rebuild_merges(local, copied):
    tables = capture.build_tables(*copied, *local.period.key)
    assert list(tables) == ["01_全量", "02_精炉料一", "03_精炉料二", "05_重废"]
    assert sum(x[1] for x in list(tables.values())[1:]) == 4
    html, count = tables["02_精炉料一"]
    assert count == 2 and html.count("<table") == 1
    assert not any(x in html for x in ("<img", "onclick", "onerror", "url(", "tdoc-full-html"))
    rows = _Parser().parse(html, 4).grid(21)
    assert rows[2][0].text == "90" and rows[3][0].text == "91"
    for c in (1, 8, 11):
        assert rows[2][c].height == 2 and rows[2][c].text == copied[1].grid(21)[0][c].text
    # 明细单元格强制单行 nowrap 并保障序号/日期/车牌列最小宽度，避免宽车牌折行撑高行高
    parsed_tbl = _Parser().parse(html, 4)
    assert parsed_tbl.cols[0]["style"] == "width:80px"
    assert capture._col_style(0, {"width": "36", "style": "width:36px"}) == "width:48px"
    assert capture._col_style(4, {"width": "120", "style": "background:#fff"}) == "background:#fff;width:120px"
    assert capture._body_row_style({"height": "30"}) == "height:30px"
    assert parsed_tbl.cols[1]["style"] == "width:88px"
    assert parsed_tbl.cols[2]["style"] == "width:96px"
    assert rows[2][2].style["white-space"] == "nowrap"
    assert rows[2][2].style["padding"] == "2px 4px"
    assert "width" not in rows[2][2].style
    assert parsed_tbl.row_attrs[2]["style"] == "height:24px"
    from agent.scrap.sheet_sync.table import Cell
    hdr_td = capture._td(Cell({}, "表头", {"white-space": "nowrap"}), 1, body=False)
    assert "white-space:normal" in hdr_td
    body_td = capture._td(Cell({}, "值", {"padding": "2px 10px"}), 1, body=True)
    assert "padding:2px 4px" in body_td


def test_capture_invalid(local, copied):
    with pytest.raises(ValueError, match="日期"):
        capture.build_tables(*copied, date(2026, 12, 16), local.period.end)
    copied[1].grid(21)[0][4].text = "中废"
    with pytest.raises(ValueError, match="四类"):
        capture.build_tables(*copied, *local.period.key)


@pytest.mark.parametrize("change", ["", "formula", "style", "bar", "serial", "value", "format"])
def test_inlet_verification(monkeypatch, local, change):
    raw = inlet_copy(local.days)
    if change == "formula":
        raw = raw.replace("=R[-1]C[0]+1", "=1")
    if change == "style":
        raw = raw.replace("#8cddfa", "#ffffff")
    if change == "serial":
        raw = raw.replace(">89<", ">88<").replace("&gt;89&lt;", "&gt;88&lt;")
    if change == "value":
        raw = raw.replace("苏A1", "苏B1")
    if change == "format":
        raw = raw.replace("0.00%", "0.0%")
    block = parse_copy_html(raw, 4)
    monkeypatch.setattr(reader, "read_range", Mock(return_value=block))
    grid = Mock()
    grid.formula_bar.side_effect = ["=A2+1", "=A4+1" if change == "bar" else "=A5+1"]
    monkeypatch.setattr(reader, "grid", grid)
    if change:
        with pytest.raises(ValueError):
            verify.verify_inlet(None, local.days, 88)
    else:
        assert verify.verify_inlet(None, local.days, 88).last_row == 6
        assert grid.formula_bar.call_count == 2


@pytest.mark.parametrize("change", ["", "color", "font", "seq"])
def test_outlet_verification(monkeypatch, local, change):
    p = replace(local.period, seq=64)
    raw = writer.build_outlet(p)[0]
    if change == "color":
        raw = raw.replace("#99ddff", "#ffffff")
    if change == "font":
        raw = raw.replace("14pt", "11pt")
    if change == "seq":
        raw = raw.replace(">64<", ">65<")
    monkeypatch.setattr(reader, "read_range", Mock(return_value=parse_copy_html(raw, 9, inlet=False)))
    monkeypatch.setattr(reader, "grid", Mock())
    if change:
        with pytest.raises(ValueError):
            verify.verify_outlet(None, p)
    else:
        assert verify.verify_outlet(None, p).last_row == 10


def test_outlet_reverse_scan_ignores_early_gaps(monkeypatch, local):
    p = replace(local.period, seq=63, first_row=8)
    blank = "<tr>" + "<td></td>" * 14 + "</tr>"
    body = writer.build_outlet(p)[0].replace("<tr ", blank * 6 + "<tr ", 1)
    tail_blank = "<table>" + blank * 5 + "</table>"
    # 模拟腾讯文档复制 E2:E21 时自动裁掉末尾 5 行纯空行，仅返回 15 行（2..16）。
    col = "<table>" + "".join(f"<tr><td>{'x' if 8 <= n <= 16 else ''}</td></tr>"
                              for n in range(2, 17)) + "</table>"
    monkeypatch.setattr(reader, "detect_max_physical_row", Mock(return_value=21))
    monkeypatch.setattr(reader, "grid", Mock())
    monkeypatch.setattr(reader, "copy_html", Mock(side_effect=[col, tail_blank, body]))
    assert reader._outlet(None) == ((p,), 21)
    reader.grid.formula_bar.assert_called_once_with(None, "E16", required=True)


def test_read_periods_skips_legacy_non_date_labels_and_plan_allows_legacy_monthly(local):
    p = replace(local.period, seq=63, first_row=5)
    legacy_row = "<tr>" + "".join(
        f"<td>{'统计时间周期' if c in (2, 3) else ''}</td>" for c in range(14)
    ) + "</tr>"
    raw = writer.build_outlet(p)[0].replace("<tr ", legacy_row * 3 + "<tr ", 1)
    parsed = parse_copy_html(raw, 12, inlet=False)
    assert reader.read_periods(parsed.cells, first=2) == (p,)

    # 历史旧版月度汇总（complete=False）不阻塞新版完整 9 行周期的递增推进。
    from datetime import date
    from agent.scrap.sheet_sync.models import Period
    from agent.scrap.sheet_sync.plan import plan_outlet

    legacy_week = Period(date(2026, 2, 5), date(2026, 2, 11), (), seq=0, first_row=182, complete=False)
    legacy_month = Period(date(2026, 1, 1), date(2026, 1, 31), (), seq=0, first_row=202, complete=False)
    tail = replace(local.period, start=date(2026, 12, 12), end=date(2026, 12, 18), seq=63, first_row=600, complete=True)
    nxt = replace(local.period, start=date(2026, 12, 15), end=date(2026, 12, 21), seq=0, first_row=2, complete=True)
    planned = plan_outlet(nxt, (legacy_week, legacy_month, tail))
    assert planned.seq == 64 and planned.first_row == 609


def test_verify_accepts_omitted_white_bg_and_async_formula_retry(monkeypatch, local):
    days = (replace(local.days[0], first_row=3),)
    raw_ready = raw_copy(writer.build_inlet(days)[0], seq=101).replace("background-color:#ffffff;", "")
    raw_pending = raw_ready
    for s in ("101", "102", "103"):
        raw_pending = raw_pending.replace(f">{s}<", "><").replace(f"&gt;{s}&lt;", "&gt;&lt;")
    page = Mock()
    grid = Mock(formula_bar=Mock(side_effect=["=A2+1", "=A4+1"]))
    monkeypatch.setattr(reader, "read_range", Mock(side_effect=[
        parse_copy_html(raw_pending, 3),
        parse_copy_html(raw_ready, 3),
    ]))
    monkeypatch.setattr(reader, "grid", grid)
    assert verify.verify_inlet(page, days, 100).last_row == 5
    page.wait_for_timeout.assert_called_once_with(400)
    assert grid.wait_saved.call_count == 2


def test_verify_inlet_waits_past_5_attempts_and_reports_exact_cell(monkeypatch, local):
    days = (replace(local.days[0], first_row=3),)
    raw_ready = raw_copy(writer.build_inlet(days)[0], seq=101)
    blank_row = "<tr>" + "".join("<td></td>" if c in (12, 18) else '<td style=""></td>' for c in range(23)) + "</tr>"
    raw_blank = raw_copy("<table>" + blank_row * 3 + "</table>", seq=101)
    raw_zero = raw_ready.replace(">103<", ">0<").replace("&gt;103&lt;", "&gt;0&lt;")
    page = Mock()
    grid = Mock(formula_bar=Mock(side_effect=["", "=A2+1", "=A4+1"]))
    # 前 7 次为粘贴未落表/短暂 0 值/瞬态解析错（第 7 次触发额外 wait_saved + formula_bar 唤醒），第 8 次就绪
    monkeypatch.setattr(reader, "read_range", Mock(side_effect=[
        parse_copy_html(raw_blank, 3),
        parse_copy_html(raw_blank, 3),
        ValueError("复制区域合并越界"),
        parse_copy_html(raw_zero, 3),
        parse_copy_html(raw_zero, 3),
        parse_copy_html(raw_zero, 3),
        parse_copy_html(raw_zero, 3),
        parse_copy_html(raw_ready, 3),
    ]))
    monkeypatch.setattr(reader, "grid", grid)
    assert verify.verify_inlet(page, days, 100).last_row == 5
    assert page.wait_for_timeout.call_count == 7
    assert grid.wait_saved.call_count == 3
    assert grid.formula_bar.call_args_list[0].args == (page, "A5")

    # 始终未计算出正整数时，给出明确单元格和值诊断
    monkeypatch.setattr(verify, "_PASTE_VERIFY_ATTEMPTS", 2)
    monkeypatch.setattr(reader, "read_range", Mock(return_value=parse_copy_html(raw_zero, 3)))
    with pytest.raises(ValueError, match=r"A5 序号尚未计算完成或异常（实际：0）"):
        verify.verify_inlet(page, days, 100)


def test_verify_outlet_retries_delayed_paste(monkeypatch, local):
    p = replace(local.period, seq=64)
    raw_ready = writer.build_outlet(p)[0]
    raw_blank = "<table>" + ("<tr>" + "<td></td>" * 14 + "</tr>") * 9 + "</table>"
    raw_zero = raw_ready.replace(">64<", ">0<", 1)
    page = Mock()
    grid = Mock()
    monkeypatch.setattr(reader, "read_range", Mock(side_effect=[
        parse_copy_html(raw_blank, 9, inlet=False),
        parse_copy_html(raw_zero, 9, inlet=False),
        parse_copy_html(raw_ready, 9, inlet=False),
    ]))
    monkeypatch.setattr(reader, "grid", grid)
    assert verify.verify_outlet(page, p).last_row == 10
    assert page.wait_for_timeout.call_count == 2
    assert grid.wait_saved.call_count == 2

    # 持续为 0 时给出明确期号单元格诊断
    monkeypatch.setattr(verify, "_PASTE_VERIFY_ATTEMPTS", 2)
    monkeypatch.setattr(reader, "read_range", Mock(return_value=parse_copy_html(raw_zero, 9, inlet=False)))
    with pytest.raises(ValueError, match=r"A2 期号尚未落表或异常（实际：0）"):
        verify.verify_outlet(page, p)


def test_verify_transient_value_error_still_wakes_and_exhausts(monkeypatch, local):
    p = replace(local.period, seq=64)
    raw_ready = writer.build_outlet(p)[0]
    page = Mock()
    grid = Mock()
    # 前 15 次全部抛出瞬态 ValueError，第 7/15 次仍应触发 wait_saved + formula_bar 唤醒
    monkeypatch.setattr(reader, "read_range", Mock(side_effect=[
        *(ValueError("瞬态合并异常") for _ in range(15)),
        parse_copy_html(raw_ready, 9, inlet=False),
    ]))
    monkeypatch.setattr(reader, "grid", grid)
    assert verify.verify_outlet(page, p).last_row == 10
    assert grid.formula_bar.call_count == 2
    assert grid.formula_bar.call_args_list[0].args == (page, "E10")

    # 全部 25 次失败时抛出最终 ValueError
    monkeypatch.setattr(reader, "read_range", Mock(side_effect=ValueError("持续解析失败")))
    with pytest.raises(ValueError, match="持续解析失败"):
        verify.verify_outlet(page, p)


def test_capture_cloud_integrity_errors_become_divergence(monkeypatch, local):
    monkeypatch.setattr(reader, "grid", Mock())
    monkeypatch.setattr(reader, "read_range", Mock(side_effect=ValueError("M/S 隐藏列含数据或合并")))
    with pytest.raises(capture.CloudDataDivergenceError, match="M/S 隐藏列含数据或合并"):
        capture.weekly_report(Mock(), local, local.days)


def test_unhidden_ms_columns_projected_and_checked(local):
    # 模拟正式表 M/S 列未隐藏（直接返回 23 列且无 tdoc-full-html）
    full_23 = raw_copy(writer.build_inlet(local.days)[0]).split("<!--tdoc-full-html:", 1)[1].removesuffix("-->")
    from html import unescape
    unhidden_raw = unescape(full_23).replace(' hiddenCol="hiddenCol"', ' width="94"')
    parsed = parse_copy_html(unhidden_raw, 4)
    assert len(parsed.full.cols) == 23 and len(parsed.visible.cols) == 21
    assert len(parsed.visible.grid(21)) == 4
    # 表头 23 列（主料型对比 colspan=11、扣杂结果 colspan=8）投影后自动缩减为 21 列（10 和 7）
    hdr_cols = "".join('<col width="80">' for _ in range(23))
    hdr_23 = (
        f"<table>{hdr_cols}"
        '<tr><td>序号</td><td>日期</td><td>车牌</td><td>工位</td>'
        '<td colspan="11">主料型对比</td><td colspan="8">扣杂结果</td></tr>'
        "<tr>" + "".join(f"<td>{'结论' if i in (12, 18) else f'H{i}'}</td>" for i in range(23)) + "</tr>"
        "</table>"
    )
    hdr = parse_copy_html(hdr_23, 2, header=True)
    assert len(hdr.visible.cols) == 21
    assert hdr.visible.rows[0][4].width == 10 and hdr.visible.rows[0][5].width == 7
    assert "结论" not in [c.text for c in hdr.visible.rows[1]]
    # 若未隐藏的 M/S 列存在内容，仍必须严格拦截
    dirty = unhidden_raw.replace("<td></td>", "<td>残留</td>", 1)
    with pytest.raises(ValueError, match="M/S"):
        parse_copy_html(dirty, 4)


def test_outlet_cold_tab_hydration_wake(monkeypatch, local):
    p = replace(local.period, seq=63, first_row=8)
    blank = "<tr>" + "<td></td>" * 14 + "</tr>"
    body = writer.build_outlet(p)[0].replace("<tr ", blank * 6 + "<tr ", 1)
    tail_blank = "<table>" + blank * 5 + "</table>"
    col_cold = "<table>" + "<tr><td></td></tr>" * 15 + "</table>"
    col_warm = "<table>" + "".join(
        f"<tr><td>{'x' if 8 <= n <= 16 else ''}</td></tr>" for n in range(2, 17)
    ) + "</table>"
    grid = Mock(formula_bar=Mock(side_effect=["精炉料I级", "整体（不含中废、杂模）"]))
    monkeypatch.setattr(reader, "detect_max_physical_row", Mock(return_value=21))
    monkeypatch.setattr(reader, "grid", grid)
    monkeypatch.setattr(reader, "copy_html", Mock(side_effect=[col_cold, col_warm, tail_blank, body]))
    assert reader._outlet(None) == ((p,), 21)
    assert [c.args[1] for c in grid.formula_bar.call_args_list] == ["E2", "E16"]


def test_capture_requests_header_and_full_range(monkeypatch, local, copied):
    from types import SimpleNamespace
    data = parse_copy_html(inlet_copy(local.days), 4)
    monkeypatch.setattr(reader, "grid", Mock())
    monkeypatch.setattr(reader, "read_range", Mock(side_effect=[SimpleNamespace(visible=copied[0]), data]))
    render = Mock(return_value={"width": 4000, "height": 240})
    monkeypatch.setattr(capture, "render_table_html_to_png", render)
    result = capture.weekly_report(Mock(), local, local.days)
    assert result["text"] == local.text and len(result["captures"]) == 4
    assert result["skipped_types"] == ["精炉料三"]
    assert result["captures"][0]["count"] == 4
    assert [c.args[2:4] for c in reader.read_range.call_args_list] == [(1, 2), (3, 6)]
    for call in render.call_args_list:
        assert call.kwargs == {"scale": 2, "require_scale": True, "normalize_dpr": True}
        assert call.args[2].parent == local.path.parent


def test_strict_png_dimensions_before_replace(tmp_path):
    from base64 import b64encode
    from agent.yongfeng.sheet_sync.period_capture import render_table_html_to_png
    context = Mock()
    page = context.new_page.return_value
    page.locator.return_value.first.bounding_box.return_value = dict(x=0, y=0, width=200, height=100)
    path = tmp_path / "capture.png"
    path.write_bytes(b"previous")
    for width in (200, 400):
        header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + width.to_bytes(4, "big") + (200).to_bytes(4, "big")
        context.new_cdp_session.return_value.send.return_value = {"data": b64encode(header)}
        if width == 200:
            with pytest.raises(RuntimeError, match="尺寸"):
                render_table_html_to_png(context, "<table/>", path, require_scale=True)
            assert path.read_bytes() == b"previous"
        else:
            result = render_table_html_to_png(context, "<table/>", path, require_scale=True)
            assert result["width"] == 400 and result["height"] == 200
