"""镔鑫 inlet / outlet 口径。不访问赛迪或用友。"""
from __future__ import annotations

from datetime import datetime

from openpyxl import load_workbook

from agent.scrap.calculator import calc_truck, calc_weekly_type_stats
from agent.scrap.inlet_outlet import (
    CLASS_HEAVY,
    CLASS_I,
    CLASS_II,
    CLASS_III,
    CLASS_MEDIUM,
    CLASS_MISC,
    LABEL_EXCL,
    LABEL_OVERALL,
    SourceTruck,
    build_tables,
    classify_type,
    source_from_truck,
    write_workbook,
)
from agent.scrap.weekly_txt import build_weekly_txt, write_weekly_txt
from agent.yongyou.grade_lookup import YongyouHit, attach_yongyou, hit_from_row, parse_pct


def test_mixed_type_priority():
    assert classify_type("精炉料三/重废一") == CLASS_III
    assert classify_type("重废一/重废二") == CLASS_HEAVY
    assert classify_type("中废/重废二") == CLASS_HEAVY
    assert classify_type("精炉料二/精炉料三") == CLASS_II
    assert classify_type("精炉料三/二") == CLASS_II
    assert classify_type("精炉料-等级二") == CLASS_II
    assert classify_type("精炉料III级") == CLASS_III
    assert classify_type("杂模") == "杂摸"
    assert classify_type("精炉料1:100%") == CLASS_I
    assert classify_type("精炉料3:100.00%") == CLASS_III
    assert classify_type("精炉料2:98.27%;精炉料3:1.73%") == CLASS_II
    assert classify_type("精炉料-等级二-80%,精炉料-等级一-20%") == CLASS_I


def test_reference_truck_formulas_and_two_row_header(tmp_path):
    row = SourceTruck(
        date="2026-11-01",
        plate="苏GD3779",
        station=6,
        man_type="重废",
        man_pct=80,
        sd_type="重废",
        sd_pct=92.41,
        man_kg=390,
        sd_kg=427.37,
        yy_type="重废",
        yy_pct=99.43,
        yy_kg=245,
    )
    built = build_tables([row], start_date="2026-11-01", end_date="2026-11-01")
    path = write_workbook(built, tmp_path / "one.xlsx")
    wb = load_workbook(path)
    inlet = wb["inlet"]

    # 两行合并表头，数据从第 3 行开始
    assert inlet["A1"].value == "序号"
    assert inlet["E1"].value == "主料型对比"
    assert inlet["O1"].value == "扣杂结果"
    assert inlet["E2"].value == "人工/%"
    assert inlet["G2"].value == "赛迪/%"
    assert inlet["J2"].value == "用友/%"
    assert inlet["M2"].value == "赛迪废钢判级差异率统计/%"
    assert inlet["U2"].value == "用友扣重占比值"

    # 第 3 行：苏GD3779（全判对，E/G/J 均填浅蓝 #8CDDFA，序号留空）
    assert inlet["A3"].value is None
    assert inlet["B3"].value == datetime(2026, 11, 1)
    assert inlet["E3"].value == "重废"
    assert inlet["F3"].value == 80
    assert inlet["M3"].value == 0.1551
    assert inlet["M3"].number_format == "0.00%"
    assert inlet["N3"].value == 0.2429
    assert inlet["R3"].value == 37.37
    assert inlet["T3"].value == 1.10
    assert inlet["S3"].value == 145
    assert inlet["U3"].value == 0.63
    assert inlet["I3"].value == 1
    assert inlet["E3"].fill.fgColor.rgb.endswith("8CDDFA")
    assert inlet["G3"].fill.fgColor.rgb.endswith("8CDDFA")
    assert inlet["J3"].fill.fgColor.rgb.endswith("8CDDFA")
    assert inlet["A1"].font.name == "等线"
    assert inlet["E3"].font.name == "等线"
    assert inlet["E3"].font.size == 10


def test_daily_accuracy_and_match_highlight_and_na(tmp_path):
    rows = [
        SourceTruck("2026-11-02", "苏A", 4, "精炉料一", 80, "精炉料一", 87.94, 150, 169.5, "精炉料一", 100, 128),
        SourceTruck("2026-11-02", "苏B", 6, "精炉料二", 50, "重废", 86.97, 240, 324.09, "精炉料三", 99.8, 239),
        SourceTruck("2026-11-02", "苏C", 4, "精炉料二", 100, "精炉料二", 86.32, 260, 253.6, "精炉料三", 99.57, 375),
    ]
    built = build_tables(rows)
    path = write_workbook(built, tmp_path / "day.xlsx")
    inlet = load_workbook(path)["inlet"]

    # 行 3=苏A, 行 4=苏B, 行 5=苏C
    assert inlet["I3"].value == 0.6667
    assert inlet["L3"].value == 0.3333
    assert inlet["M4"].value == "N/A"
    assert inlet["N4"].value == "N/A"
    assert inlet["R4"].value == 84.09

    # 样表真实着色：人工 E 恒浅蓝 #8CDDFA；判对填 #8CDDFA，判错白底 #FFFFFF
    assert inlet["E4"].fill.fgColor.rgb.endswith("8CDDFA")
    assert inlet["G4"].fill.fgColor.rgb.endswith("FFFFFF")
    assert inlet["J4"].fill.fgColor.rgb.endswith("FFFFFF")
    assert inlet["G5"].fill.fgColor.rgb.endswith("8CDDFA")
    assert inlet["J5"].fill.fgColor.rgb.endswith("FFFFFF")


def test_medium_and_misc_dropped_from_inlet_and_included_in_overall(tmp_path):
    rows = [
        SourceTruck("2026-11-03", "重1", 1, "重废", 80, "重废", 90, 100, 110, "重废", 80, 100),
        SourceTruck("2026-11-03", "中1", 1, "中废", 70, "中废", 70, 200, 250, "中废", 70, 180),
        SourceTruck("2026-11-03", "杂1", 1, "杂模", 60, "杂模", 60, 50, 40, "杂模", 60, 55),
    ]
    # 故意传入比数据更宽的请求日期范围，验证 outlet C/D 采用请求日期
    built = build_tables(rows, start_date="2026-11-01", end_date="2026-11-07")
    assert built.dropped_medium == 1
    assert built.dropped_misc == 1
    assert [row.plate for row in built.inlet_rows] == ["重1"]
    assert built.sd_stats[CLASS_MEDIUM].truck_count == 1
    assert built.sd_stats[CLASS_MISC].truck_count == 1
    assert built.sd_stats[LABEL_OVERALL].truck_count == 3
    assert built.sd_stats[LABEL_OVERALL].correct == 3
    assert built.sd_stats[LABEL_OVERALL].share_ok == 2  # 重1 差异率 12.5%>10%，中1/杂1 均 0%
    assert built.sd_stats[LABEL_OVERALL].weight_ok == 3
    assert built.sd_stats[LABEL_EXCL].truck_count == 1

    path = write_workbook(built, tmp_path / "medium.xlsx")
    outlet = load_workbook(path)["outlet"]

    # 固定 9 行（行 2..10）：赛迪 8 行 + 用友 1 行「整体（不含中废、杂模）」
    assert outlet.max_row == 10
    assert outlet["A2"].value is None
    assert outlet["B2"].value == "赛迪"
    assert outlet["C2"].value == datetime(2026, 11, 1)
    assert outlet["D2"].value == datetime(2026, 11, 7)

    labels = [outlet.cell(row, 5).value for row in range(2, 11)]
    assert labels == [
        CLASS_I,
        CLASS_II,
        CLASS_III,
        CLASS_HEAVY,
        CLASS_MEDIUM,
        CLASS_MISC,
        LABEL_OVERALL,
        LABEL_EXCL,
        LABEL_EXCL,
    ]
    assert outlet["B10"].value == "用友"

    # 第 6 行（中废）、第 7 行（杂摸）：仅 F 列填车数=1，G..N 全部留空
    for row_idx in (6, 7):
        assert outlet.cell(row_idx, 6).value == 1
        for col in range(7, 15):
            assert outlet.cell(row_idx, col).value is None

    # 精炉料I级（行 2）无车：F..N 全部留空
    assert outlet.cell(2, 6).value is None

    # 行 8 整体（全量含中废、杂摸）= 3 车；行 9 赛迪不含中废杂摸 = 1 车；行 10 用友不含中废杂摸 = 1 车
    assert outlet.cell(8, 6).value == 3
    assert outlet.cell(8, 7).value == 3
    assert outlet.cell(8, 8).value == 2
    assert outlet.cell(8, 9).value == 3
    assert outlet.cell(8, 10).value == 1.0
    assert outlet.cell(8, 11).value == 0.6667
    assert outlet.cell(9, 6).value == 1
    assert outlet.cell(10, 6).value == 1

    # 配色校验：赛迪准确率高亮 #92D050，用友准确率高亮 #99DDFF
    assert outlet["J9"].fill.fgColor.rgb.endswith("92D050")
    assert outlet["J10"].fill.fgColor.rgb.endswith("99DDFF")


def test_week61_parity_with_vba_reference(tmp_path):
    """以 VBA.xlsm（2026-11-28 ~ 2026-12-04，16 车 + 1 中废）核对 outlet 全部指标。"""
    rows = [
        SourceTruck("2026-11-29", "苏H9676N", 2, "精炉料二", 80, "精炉料二", 88.27, 240, 250, "精炉料二", 78.32, 244),
        SourceTruck("2026-11-29", "苏GP7687", 4, "精炉料二", 90, "精炉料二", 92.75, 330, 256, "精炉料三", 100, 280),
        SourceTruck("2026-11-29", "苏GW2972", 2, "精炉料二", 50, "精炉料二", 93.85, 230, 254.5, "精炉料三", 99.51, 237),
        SourceTruck("2026-11-30", "苏H2166E", 2, "精炉料二", 100, "精炉料二", 89.26, 200, 250, "精炉料二", 99.86, 207),
        SourceTruck("2026-12-01", "苏JS0725", 4, "精炉料二", 95, "精炉料二", 88.89, 200, 258.9, "精炉料三", 99.28, 206),
        SourceTruck("2026-12-02", "苏GT8399", 2, "重废", 80, "重废", 87.64, 350, 380, "重废", 94.81, 267),
        SourceTruck("2026-12-02", "苏GR1582", 4, "精炉料二", 80, "精炉料二", 89.04, 240, 250, "精炉料三", 100, 226),
        SourceTruck("2026-12-02", "苏GU7600", 2, "重废", 100, "重废", 86.82, 300, 380, "重废", 98.98, 246),
        SourceTruck("2026-12-03", "苏GG3659", 2, "重废", 95, "重废", 89.37, 300, 380, "重废", 95.45, 278),
        SourceTruck("2026-12-03", "苏GE3355", 2, "精炉料一", 95, "精炉料一", 89.52, 140, 165, "精炉料一", 100, 170),
        SourceTruck("2026-12-03", "苏GU7600", 2, "精炉料二", 50, "精炉料二", 94.98, 300, 255.3, "精炉料三", 99.91, 293),
        SourceTruck("2026-12-04", "鲁L89381", 2, "精炉料三", 80, "精炉料三", 81.71, 240, 310.77, "精炉料三", 98.4, 233),
        SourceTruck("2026-12-04", "苏GS1027", 4, "精炉料二", 50, "精炉料二", 86.45, 260, 255.3, "重废", 96.85, 247),
        SourceTruck("2026-12-04", "苏GU8786", 6, "精炉料二", 80, "精炉料二", 93.1, 300, 255.8, "精炉料二", 98.27, 275),
        SourceTruck("2026-12-04", "苏GV6321", 6, "精炉料三", 50, "精炉料三", 86.05, 240, 294.3, "精炉料三", 97.39, 210),
        SourceTruck("2026-12-04", "苏JS0725", 2, "精炉料二", 80, "精炉料二", 86.92, 260, 258.5, "精炉料三", 99.46, 231),
        SourceTruck("2026-11-30", "中废车1", 2, "中废", 80, "中废", 80, 200, 200, "中废", 80, 200),
    ]
    built = build_tables(rows, start_date="2026-11-28", end_date="2026-12-04")
    path = write_workbook(built, tmp_path / "week61.xlsx")
    outlet = load_workbook(path)["outlet"]

    expected = {
        2: (1, 1, 1, 1, 1.0, 1.0, 25.0, 1.0, 1.18),          # 精炉料I级
        3: (10, 10, 3, 10, 1.0, 0.3, 32.25, 1.0, 1.02),      # 精炉料II级
        4: (2, 2, 1, 2, 1.0, 0.5, 62.54, 1.0, 1.26),         # 精炉料III级
        5: (3, 3, 2, 3, 1.0, 0.6667, 63.33, 1.0, 1.21),      # 重废
        6: (1, None, None, None, None, None, None, None, None),  # 中废（仅 F）
        7: (None, None, None, None, None, None, None, None, None),  # 杂摸
        8: (17, 17, 8, 17, 1.0, 0.4706, 38.97, 1.0, 1.09),   # 赛迪 整体（含中废、杂模）
        9: (16, 16, 7, 16, 1.0, 0.4375, 41.41, 1.0, 1.09),   # 赛迪 整体（不含中废、杂模）
        10: (16, 9, 5, 16, 0.5625, 0.5556, 24.25, 1.0, 0.95),  # 用友 整体（不含中废、杂模）
    }
    for row_idx, exp in expected.items():
        actual = tuple(outlet.cell(row_idx, c).value for c in range(6, 15))
        assert actual == exp, f"row {row_idx}: {actual} != {exp}"


def test_outlet_borders_follow_vba_xlsm(tmp_path):
    """outlet 边框、主题色板、填充与字号必须沿用 VBA.xlsm。"""
    import zipfile
    from xml.etree import ElementTree as ET

    built = build_tables(
        [SourceTruck("2026-11-03", "重1", 1, "重废", 80, "重废", 90, 100, 110, "重废", 80, 100)],
        start_date="2026-11-01",
        end_date="2026-11-07",
    )
    out_path = write_workbook(built, tmp_path / "borders.xlsx")

    # 工作簿必须嵌入与 VBA.xlsm 一致的 Office 2013+ 主题色板，否则 theme=3/4 边框会严重偏色
    with zipfile.ZipFile(out_path) as zf:
        theme_root = ET.fromstring(zf.read("xl/theme/theme1.xml"))
    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    scheme = {
        child.tag.split("}")[-1]: list(child)[0].attrib.get("val")
        or list(child)[0].attrib.get("lastClr")
        for child in theme_root.find(".//a:clrScheme", ns)
    }
    assert scheme["dk2"] == "44546A"
    assert scheme["accent1"] == "5B9BD5"
    assert scheme["accent2"] == "ED7D31"
    assert scheme["accent6"] == "70AD47"

    outlet = load_workbook(out_path)["outlet"]

    a2 = outlet["A2"].border
    assert a2.left.style == "thick"
    assert a2.left.color.theme == 4
    assert abs(a2.left.color.tint - (-0.499984740745262)) < 1e-6
    assert a2.top.style == "thick"
    assert a2.top.color.theme == 4

    n10 = outlet["N10"].border
    assert n10.right.style == "thick"
    assert n10.right.color.theme == 4
    assert n10.bottom.style == "thick"
    assert n10.bottom.color.theme == 4
    assert n10.top.style == "thick"
    assert n10.top.color.theme == 3

    b2 = outlet["B2"].border
    assert b2.left.style == "thick"
    assert b2.left.color.theme == 3
    assert abs(b2.left.color.tint - 0.3999450666829432) < 1e-6
    assert b2.right.style == "thick"
    assert b2.right.color.theme == 3

    e2 = outlet["E2"].border
    assert e2.left.style == "medium"
    assert e2.left.color.theme == 3
    assert e2.top.style == "thick"
    assert e2.top.color.theme == 4

    e7 = outlet["E7"].border
    assert e7.bottom.style == "medium"
    assert e7.bottom.color.theme == 3

    j9 = outlet["J9"].border
    assert j9.bottom.style == "thick"
    assert j9.bottom.color.theme == 3
    assert j9.left.style == "thin"
    assert j9.left.color.theme == 1

    f3 = outlet["F3"].border
    assert f3.left.style == "thin"
    assert f3.left.color.theme == 1
    assert f3.right.style == "thin"
    assert f3.top.style == "thin"
    assert f3.bottom.style == "thin"

    a1 = outlet["A1"].border
    assert a1.left.style == "thin"
    assert a1.bottom is None or a1.bottom.style is None
    assert str(a1.left.color.rgb) == "FF000000"
    b1_left = outlet["B1"].border.left
    assert b1_left is None or b1_left.style is None

    # 填充主题色与主料型准确率列（J2:J10）14 号字
    assert outlet["A2"].fill.fgColor.theme == 5
    assert outlet["B2"].fill.fgColor.theme == 9
    assert outlet["E8"].fill.fgColor.theme == 9
    assert outlet["B10"].fill.fgColor.theme == 4
    assert outlet["J9"].fill.fgColor.rgb == "FF92D050"
    assert outlet["J10"].fill.fgColor.rgb == "FF99DDFF"

    assert outlet["A1"].font.name == "等线"
    assert outlet["A1"].font.size == 11
    for r in range(2, 11):
        assert outlet[f"J{r}"].font.name == "等线"
        assert outlet[f"J{r}"].font.size == 14
        assert outlet.row_dimensions[r].height == 20.0
    assert outlet.row_dimensions[1].height == 56.5
    assert outlet.column_dimensions["A"].width == 13
    assert outlet.column_dimensions["C"].width == 10.58203125
    assert outlet.column_dimensions["E"].width == 24.5
    assert outlet.column_dimensions["N"].width == 10.58203125


def test_yongyou_same_plate_picks_matching_manual_kg():
    row = SourceTruck(
        date="2026-12-05",
        plate="苏GU7600",
        man_type="精炉料三",
        man_pct=50,
        sd_type="精炉料三",
        sd_pct=53.83,
        man_kg=300,
        sd_kg=280,
    )
    notes = attach_yongyou(
        [row],
        [
            YongyouHit("苏GU7600", "2026-12-05", "精炉料三", 86, 206, 280),
            YongyouHit("苏GU7600", "2026-12-05", "精炉料三", 86, 249, 300),
        ],
    )
    assert not notes
    assert row.yy_type == "精炉料三"
    assert row.yy_kg == 249


def test_yongyou_kg_mismatch_leaves_columns_blank():
    row = SourceTruck(
        date="2026-11-01",
        plate="苏gd3779",
        man_type="重废",
        man_pct=80,
        sd_type="重废",
        sd_pct=90,
        man_kg=390,
        sd_kg=400,
    )
    notes = attach_yongyou(
        [row],
        [YongyouHit("苏GD3779", "2026-11-01", "重废", 99.43, 245, 300)],
    )
    assert row.yy_type == ""
    assert row.yy_kg is None
    assert notes and "不一致" in notes[0]

    notes = attach_yongyou(
        [row],
        [YongyouHit("苏GD3779", "2026-11-01", "精炉料-等级一", 57, 91, 390)],
    )
    assert row.yy_type == "精炉料一"
    assert row.yy_pct == 57
    assert row.yy_kg == 91
    assert parse_pct("重废 99.43%") == 99.43
    hit = hit_from_row(
        {
            "carNumber": "苏GD3779",
            "ibGradingDef": "精炉料-等级一",
            "materialTypeMax": "精炉料一 57%",
            "ibOnRmimp": "91",
            "afRmimp": "390",
        },
        "2026-11-01",
    )
    assert hit is not None
    assert hit.grade == "精炉料一"
    assert hit.pct == 57
    assert hit.smart_kg == 91
    assert hit.manual_kg == 390


def test_weekly_txt_uses_command_dates_and_saidi_type_blocks(tmp_path):
    rows = [
        SourceTruck(
            "2026-11-03", "苏A", 2, "精炉料二", 80,
            "精炉料二", 80, 100, 100, "精炉料二", 80, 100,
        ),
        SourceTruck(
            "2026-11-05", "苏B", 2, "重废", 100,
            "精炉料三", 90, 200, 250, "重废", 100, 200,
        ),
        SourceTruck(
            "2026-11-05", "中1", 2, "中废", 70,
            "中废", 70, 200, 200, "中废", 70, 180,
        ),
    ]
    text = build_weekly_txt(rows, "2026-11-01", "2026-11-07")
    # 中废既不计入顶部总览，也不写入底部分料型块
    assert text.startswith("11.1-11.7赛迪共检判2车；用友2车")
    assert "1，主料型准确率：赛迪50.00%（正确1辆）；用友100.00%（正确2辆）" in text
    assert "精炉料二赛迪检判1车" in text
    assert "重废赛迪检判1车" in text
    assert "中废赛迪检判" not in text
    assert "精炉料一赛迪检判" not in text
    assert "精炉料三级赛迪检判" not in text

    path = write_weekly_txt(rows, "2026-11-01", "2026-11-07", tmp_path / "周报.txt")
    assert path.read_text(encoding="utf-8-sig") == text


def test_weekly_txt_zero_correct_share_error_is_100_percent():
    rows = [
        SourceTruck(
            "2026-09-01", "苏C", 2, "精炉料三级", 80,
            "重废", 90, 100, 150, "重废", 80, 100,
        ),
    ]
    text = build_weekly_txt(rows, "2026-09-01", "2026-09-07")
    assert text.startswith("9.1-9.7赛迪共检判1车；用友1车")
    assert "精炉料三级赛迪检判1车" in text
    assert "主料型准确率：0.00%，（目标值95%）- 未达标" in text
    assert "料型占比误差率：100%，（目标值小于10%）- 未达标" in text


def test_outlet_and_weekly_type_parity_with_medium_and_misc():
    """验证 outlet 与各料型周报在含中废、杂模及汇总行 K 列(H/G)上的口径完全一致。"""
    raw_cases = [
        # 精炉料二：判对，差异率 5% <= 10%，扣重差 20 <= 100
        ("2026-11-07", "苏A1", "精炉料等级二100%", "200", 1, 2, 0.95, 220.0),
        # 精炉料三：判错（AI 重废），扣重差 120 > 100
        ("2026-11-08", "苏A2", "精炉料等级三80%", "300", 3, 0, 0.90, 420.0),
        # 重废：判对，差异率 20% > 10%，扣重差 40 <= 100
        ("2026-11-09", "苏A3", "重废等级一50%", "250", 3, 0, 0.60, 290.0),
        # 中废：判错（AI 重废），扣重差 50 <= 100 -> 应全量计入「整体」，不计入「不含」
        ("2026-11-10", "苏A4", "中废等级一100%", "300", 3, 0, 0.85, 350.0),
        # 杂模：判对，差异率 0% <= 10%，扣重差 10 <= 100 -> 应全量计入「整体」，不计入「不含」
        ("2026-11-11", "苏A5", "杂模100%", "100", 2, 0, 1.00, 110.0),
    ]
    trucks = []
    for idx, (day, plate, man_txt, man_kg, ai_st, ai_sl, ai_rate, ai_kg) in enumerate(raw_cases):
        detail = {
            "manualCheck": {"manualResults": man_txt, "deductionResults": man_kg},
            "steelTypeRateDTOList": [
                {"steelType": ai_st, "steelLevel": ai_sl, "steelRate": ai_rate},
            ],
            "deductCalculationResultDTO": {"finalDeduct": ai_kg},
        }
        trucks.append(calc_truck(day, plate, 2, f"f-{idx}", detail))

    report = calc_weekly_type_stats(trucks, "2026-11-07", "2026-11-13")
    built = build_tables(
        [source_from_truck(t) for t in trucks],
        start_date="2026-11-07",
        end_date="2026-11-13",
    )

    # inlet 不含中废、杂摸
    assert built.dropped_medium == 1
    assert built.dropped_misc == 1
    assert len(built.inlet_rows) == 3

    # 整体：5 车（含中废+杂摸），正确=3(A1,A3,A5)，占比<=10%=2(A1,A5)，扣重<=100=4(A1,A3,A4,A5)
    sd_all = built.sd_stats[LABEL_OVERALL]
    assert sd_all is not None
    assert (report.overall_truck_count, sd_all.truck_count) == (5, 5)
    assert (report.overall_main_same_count, sd_all.correct) == (3, 3)
    assert (report.overall_ratio_within_10pct_count, sd_all.share_ok) == (2, 2)
    assert (report.overall_weight_within_100kg_count, sd_all.weight_ok) == (4, 4)
    # K 列统一按 H / G = 2 / 3 = 66.67%（不再是 2 / 5 = 40.00%）
    assert round(report.overall_ratio_within_10pct_pct, 2) == 66.67
    assert sd_all.share_accuracy == 0.6667
    assert report.overall_avg_weight_diff_kg == sd_all.avg_weight_diff == 48.0

    # 整体（不含中废、杂模）：3 车（A1,A2,A3），正确=2(A1,A3)，占比<=10%=1(A1)，扣重<=100=2(A1,A3)
    sd_excl = built.sd_stats[LABEL_EXCL]
    assert sd_excl is not None
    assert (report.no_exclude_truck_count, sd_excl.truck_count) == (3, 3)
    assert (report.no_exclude_main_same_count, sd_excl.correct) == (2, 2)
    assert (report.no_exclude_ratio_within_10pct_count, sd_excl.share_ok) == (1, 1)
    assert (report.no_exclude_weight_within_100kg_count, sd_excl.weight_ok) == (2, 2)
    # K 列统一按 H / G = 1 / 2 = 50.00%（不再是 1 / 3 = 33.33%）
    assert round(report.no_exclude_ratio_within_10pct_pct, 2) == 50.00
    assert sd_excl.share_accuracy == 0.5
    assert report.no_exclude_avg_weight_diff_kg == sd_excl.avg_weight_diff == 60.0

    # 分料型行：中废与杂摸单行仅填车数，不填准确率
    by_name = {r.material_name: r for r in report.rows}
    assert by_name["中废"].truck_count == 1 and by_name["中废"].main_accuracy_pct is None
    assert by_name["杂摸"].truck_count == 1 and by_name["杂摸"].main_accuracy_pct is None


def test_missing_yongyou_full_day_and_single_truck_keeps_saidi_diff_outlet_and_weekly(tmp_path):
    """整日用友缺失与单车用友缺失时，赛迪差异率/准确率/outlet/周报.txt 均正常计算并纳入。"""
    rows = [
        # Day 1：赛迪与用友均有数据
        SourceTruck("2026-12-14", "苏A1", 2, "精炉料一", 80, "精炉料一", 88, 200, 180),
        # Day 2：整日缺失用友数据（2 车）
        SourceTruck("2026-12-15", "苏B1", 4, "精炉料一", 95, "精炉料一", 92, 550, 182),
        SourceTruck("2026-12-15", "苏B2", 4, "重废", 100, "重废", 95, 300, 320),
        # Day 3：1 车有用友，1 车缺用友，另 1 车中废缺用友
        SourceTruck("2026-12-16", "苏C1", 6, "精炉料二", 80, "精炉料二", 84, 250, 260),
        SourceTruck("2026-12-16", "苏C2", 6, "精炉料一", 95, "精炉料一", 93.44, 120, 165),
        SourceTruck("2026-12-16", "苏中1", 6, "中废", 80, "中废", 80, 200, 210),
    ]
    hits = [
        YongyouHit("苏A1", "2026-12-14", "精炉料一", 90.0, 190.0, 200.0),
        YongyouHit("苏C1", "2026-12-16", "精炉料二", 82.0, 240.0, 250.0),
    ]
    notes = attach_yongyou(rows, hits)
    assert len(notes) == 4  # Day 2 两车 + Day 3 两车无用友

    built = build_tables(rows, start_date="2026-12-14", end_date="2026-12-16")
    path = write_workbook(built, tmp_path / "missing_yy.xlsx")
    wb = load_workbook(path)
    inlet = wb["inlet"]
    outlet = wb["outlet"]

    # Day 2 两车（R04 苏B1、R05 苏B2）用友全空，但赛迪准确率(I)、差异率(M)、扣重差(R)、占比(T)全部正常算出
    assert inlet["I4"].value == 1.0
    assert inlet["L4"].value is None
    assert inlet["J4"].value is None and inlet["N4"].value is None
    assert inlet["M4"].value == 0.0316
    assert inlet["R4"].value == 368
    assert inlet["T4"].value == 0.33
    assert inlet["J5"].value is None and inlet["N5"].value is None
    assert inlet["M5"].value == 0.05
    assert inlet["R5"].value == 20
    assert inlet["T5"].value == 1.07

    # Day 3 缺用友的苏C2（R07）：M7 = 1.64%，N7 为空
    assert inlet["I6"].value == 1.0
    assert inlet["L6"].value == 1.0
    assert inlet["J7"].value is None and inlet["N7"].value is None
    assert inlet["M7"].value == 0.0164

    # outlet：赛迪整体=6 车、不含中废杂模=5 车、精炉料I级=3 车；用友不含中废杂模=2 车
    assert outlet["F2"].value == 3  # 精炉料I级：苏A1 + 苏B1 + 苏C2
    assert outlet["H2"].value == 3  # 3 车占比差异均 <= 10%
    assert outlet["F8"].value == 6  # 赛迪整体含中废
    assert outlet["F9"].value == 5  # 赛迪不含中废杂模
    assert outlet["F10"].value == 2  # 用友不含中废杂模

    # 周报.txt：中废既不计入顶部总览也不写分料型块，其余 5 车（含缺用友的整日/单车）均纳入赛迪统计
    txt = build_weekly_txt(rows, "2026-12-14", "2026-12-16")
    assert txt.startswith("12.14-12.16赛迪共检判5车；用友2车")
    assert "精炉料一赛迪检判3车" in txt
    assert "重废赛迪检判1车" in txt
    assert "中废赛迪检判" not in txt
