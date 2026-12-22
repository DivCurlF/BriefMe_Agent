"""Phase 1 单元测试：ZIP+XML 兼容读取、19 列标准化、汇总行剥离与 TSV 生成。"""
from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from agent.yongfeng.sheet_sync.config import SHEET_MAPPINGS, DOC_ID
from agent.yongfeng.sheet_sync.prepare import (
    build_tsv_block,
    load_checked_source,
    load_remote_baseline_workbook,
    load_source_workbook,
    normalize_date,
    normalize_time,
)
from agent.yongfeng.sheet_sync.xlsx_reader import (
    col_letters_to_index,
    index_to_col_letters,
    read_xlsx_sheets,
)


def _write_synthetic_xlsx(
    path: Path,
    sheets: dict[str, list[tuple[int, list[tuple[str, str, str]]]]],
    *,
    broken_styles: bool = True,
) -> Path:
    """构造最小 `.xlsx`（可选注入腾讯文档同款非标准 <fill> 样式以验证 XML 直读容错）。"""
    wb_sheets_xml = []
    rels_xml = []
    sheet_files: dict[str, str] = {}

    for idx, (name, rows) in enumerate(sheets.items(), start=1):
        rid = f"rId{idx}"
        wb_sheets_xml.append(
            f'<sheet name="{name}" sheetId="{idx}" r:id="{rid}"/>'
        )
        rels_xml.append(
            f'<Relationship Id="{rid}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        row_xml_parts = []
        for rnum, cells in rows:
            c_parts = []
            for col_l, ctype, val in cells:
                if ctype == "inlineStr":
                    c_parts.append(
                        f'<c r="{col_l}{rnum}" t="inlineStr"><is><t>{val}</t></is></c>'
                    )
                else:
                    c_parts.append(f'<c r="{col_l}{rnum}"><v>{val}</v></c>')
            row_xml_parts.append(f'<row r="{rnum}">{"".join(c_parts)}</row>')
        sheet_files[f"xl/worksheets/sheet{idx}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
            "</worksheet>"
        )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(wb_sheets_xml)}</sheets>'
        "</workbook>"
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(rels_xml)}'
        "</Relationships>"
    )

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        if broken_styles:
            # 模拟腾讯文档导出的非标准 styles.xml
            zf.writestr("xl/styles.xml", "<styleSheet><fills><fill><invalid/></fill></fills></styleSheet>")
        for rel_path, xml_text in sheet_files.items():
            zf.writestr(rel_path, xml_text)
    return path


def _make_data_cells(
    date_val: str | None,
    time_val: str,
    vals: list[float],
    *,
    date_is_serial: bool = False,
    time_is_serial: bool = False,
) -> list[tuple[str, str, str]]:
    cells: list[tuple[str, str, str]] = []
    if date_val is not None:
        cells.append(("A", "" if date_is_serial else "inlineStr", date_val))
    cells.append(("B", "" if time_is_serial else "inlineStr", time_val))
    cells.append(("C", "inlineStr", "自产烧结矿"))
    for offset, num in enumerate(vals):
        col = index_to_col_letters(3 + offset)
        cells.append((col, "", str(num)))
    return cells


def test_column_index_roundtrip():
    assert col_letters_to_index("A") == 0
    assert col_letters_to_index("S") == 18
    assert index_to_col_letters(0) == "A"
    assert index_to_col_letters(18) == "S"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026/12/13", "2026/12/13"),
        ("2026-12-4", "2026/12/04"),
        ("46366", "2026/12/10"),
        ("46360", "2026/12/04"),
        ("日期", None),
        ("", None),
    ],
)
def test_normalize_date(raw, expected):
    assert normalize_date(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("06:08", "06:08"),
        ("6:8", "06:08"),
        ("06:08:00", "06:08"),
        ("0.255555555555556", "06:08"),
        ("0.91875", "22:03"),
        ("时间", None),
    ],
)
def test_normalize_time(raw, expected):
    assert normalize_time(raw) == expected


def test_xml_reader_handles_broken_styles_and_merged_dates_and_strips_summary(tmp_path: Path):
    vals_1 = [2.24, 16.34, 44.78, 25.28, 11.36, 2.42, 15.95, 40.83, 26.37, 14.43, 1.73, 0.18, 0.39, 3.95, 1.09, 3.07]
    vals_2 = [2.31, 18.29, 42.14, 24.86, 12.40, 2.47, 16.60, 40.91, 25.27, 14.75, 1.17, 0.16, 1.69, 1.23, 0.41, 2.35]

    baseline_path = _write_synthetic_xlsx(
        tmp_path / "baseline.xlsx",
        {
            SHEET_MAPPINGS[0].target_sheet: [
                (1, [("A", "inlineStr", "日期"), ("B", "inlineStr", "时间"), ("C", "inlineStr", "烧结类别")]),
                (2, [("D", "inlineStr", "0-5mm%")]),
                (3, _make_data_cells("46366", "0.255555555555556", vals_1, date_is_serial=True, time_is_serial=True)),
                # 模拟合并日期单元格（A4 为空，沿用 A3 的 2026/12/10）
                (4, _make_data_cells(None, "0.91875", vals_2, time_is_serial=True)),
            ],
            SHEET_MAPPINGS[1].target_sheet: [
                (1, [("A", "inlineStr", "日期")]),
                (3, _make_data_cells("46366", "0.255555555555556", vals_1, date_is_serial=True, time_is_serial=True)),
            ],
        },
        broken_styles=True,
    )

    sheets = read_xlsx_sheets(baseline_path)
    assert len(sheets) == 2

    baseline = load_remote_baseline_workbook(baseline_path)
    rows_1, last_1 = baseline[SHEET_MAPPINGS[0].key]
    assert last_1 == 4
    assert len(rows_1) == 2
    assert rows_1[0].key == ("2026/12/10", "06:08")
    assert rows_1[1].key == ("2026/12/10", "22:03")

    # 校验来源文件会剥离汇总行
    source_path = _write_synthetic_xlsx(
        tmp_path / "source.xlsx",
        {
            SHEET_MAPPINGS[0].source_sheet: [
                (1, [("A", "inlineStr", "日期")]),
                (3, _make_data_cells("2026/12/13", "06:32", vals_1)),
                (6, [("A", "inlineStr", "五区间平均误差（不包含异常数据）"), ("B", "", "1.73")]),
            ],
            SHEET_MAPPINGS[1].source_sheet: [
                (1, [("A", "inlineStr", "日期")]),
                (3, _make_data_cells("2026/12/13", "06:32", vals_2)),
                (6, [("A", "inlineStr", "五区间平均误差（不包含异常数据）"), ("B", "", "1.17")]),
            ],
        },
        broken_styles=False,
    )
    src = load_source_workbook(source_path)
    assert len(src[SHEET_MAPPINGS[0].key]) == 1
    assert len(src[SHEET_MAPPINGS[1].key]) == 1

    tsv, digest = build_tsv_block(src[SHEET_MAPPINGS[0].key])
    assert len(tsv.split("\n")) == 1
    assert len(tsv.split("\t")) == 19
    assert len(digest) == 64
    assert DOC_ID == "DOfflineSheetFixture"


def test_checked_source_rejects_corrupt_rows_and_wrong_dates(tmp_path):
    cells = _make_data_cells("2026/12/11", "06:08", [1.1] * 16)
    source = tmp_path / "报表_2026-12-11_2026-12-17.xlsx"

    def save():
        return _write_synthetic_xlsx(source, {m.source_sheet: [(3, cells)] for m in SHEET_MAPPINGS})

    assert len(load_checked_source(save())) == 2
    cells[0] = ("A", "inlineStr", "2026/12/10")
    with pytest.raises(ValueError, match="日期区间"):
        load_checked_source(save())
    cells[0] = ("A", "inlineStr", "2026/12/11")
    cells[-1] = ("S", "inlineStr", "NaN")
    with pytest.raises(ValueError, match="数值"):
        load_checked_source(save())
    cells[2] = ("C", "inlineStr", "=bad")
    with pytest.raises(ValueError, match="类别"):
        load_checked_source(save())


def test_xml_audit_reads_uncached_formula_and_merges():
    from agent.yongfeng.sheet_sync.xlsx_reader import _parse_sheet_xml
    raw = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="9"><c r="T9"><f>ABS(N9)</f></c></row></sheetData>'
        '<mergeCells><mergeCell ref="A9:A10"/></mergeCells></worksheet>'
    )
    rows, cells, merges = _parse_sheet_xml(raw.encode(), [], 19)
    assert cells[9, 19] == ("n", None, ("ABS(N9)", ()))
    assert not rows and merges == {"A9:A10"}

@pytest.mark.parametrize("ref,expected", [
    ("Z2441", 2441), ("A1:S881", 881), ("", None), ("Z2000000", None),
])
def test_dimension_is_only_a_capacity_hint(tmp_path, ref, expected):
    path = _write_synthetic_xlsx(tmp_path / "base.xlsx", {"main": [(3, [("B", "inlineStr", "06:30")])]})
    with zipfile.ZipFile(path) as zf, zipfile.ZipFile(tmp_path / "hint.xlsx", "w") as target:
        for name in zf.namelist():
            data = zf.read(name)
            if name == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<sheetData>", f'<dimension ref="{ref}"/><sheetData>'.encode())
            target.writestr(name, data)
    sheet = read_xlsx_sheets(tmp_path / "hint.xlsx")["main"]
    assert sheet.physical_hint == expected
    assert max(sheet.rows) == 3
