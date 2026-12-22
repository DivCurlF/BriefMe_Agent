"""基于标准库 zipfile + ElementTree 的兼容 Excel 读取器。

用于稳定读取腾讯文档导出的 `.xlsx`（绕开其 xl/styles.xml 中非标准 <fill> 导致
openpyxl 抛 TypeError 的问题），同时兼容 BriefMe 生成的标准 `.xlsx`。
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS = {"m": _MAIN_NS, "r": _REL_NS}
_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")


@dataclass(frozen=True)
class RawSheet:
    """单个工作表的原始行数据（按真实 1-based 行号索引）。"""

    name: str
    rows: Dict[int, List[Optional[str]]]  # row_num -> 固定宽度列数组（0-based）
    date1904: bool = False
    # 稀疏快照涵盖 A:S 以外的内容，保留公式（包括没有缓存值的公式）。
    cells: dict = field(default_factory=dict)
    merges: frozenset[str] = frozenset()
    borders: Optional[dict] = None  # 仅保留实际有框线的坐标及边线属性
    # 导出的工作表范围可能含空白格式行，仅用于引导实时容量探测。
    physical_hint: Optional[int] = field(default=None, compare=False)


def col_letters_to_index(letters: str) -> int:
    """将 Excel 列名转为 0-based 索引（A -> 0, S -> 18）。"""
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def index_to_col_letters(idx: int) -> str:
    """将 0-based 列索引转为 Excel 列名（0 -> A, 18 -> S）。"""
    n = idx + 1
    out = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _load_shared_strings(zf: zipfile.ZipFile) -> List[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    sst: List[str] = []
    t_tag = f"{{{_MAIN_NS}}}t"
    for si in root.findall("m:si", _NS):
        sst.append("".join(t.text or "" for t in si.iter(t_tag)))
    return sst


def _resolve_sheet_targets(zf: zipfile.ZipFile) -> Tuple[List[Tuple[str, str]], bool]:
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    wb_pr = wb_root.find("m:workbookPr", _NS)
    date1904 = bool(wb_pr is not None and wb_pr.attrib.get("date1904") in {"1", "true", "True"})

    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rel_map = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels_root}

    sheets: List[Tuple[str, str]] = []
    rid_attr = f"{{{_REL_NS}}}id"
    for sh in wb_root.findall(".//m:sheet", _NS):
        name = sh.attrib["name"]
        rid = sh.attrib[rid_attr]
        target = rel_map[rid].lstrip("/")
        if not target.startswith("xl/"):
            target = f"xl/{target}"
        sheets.append((name, target))
    return sheets, date1904


def _border_styles(zf):
    if "xl/styles.xml" not in zf.namelist():
        return None
    root = ET.fromstring(zf.read("xl/styles.xml"))
    borders = []
    for border in root.findall("m:borders/m:border", _NS):
        edges = {}
        for side in border:
            if side.get("style") not in (None, "none"):
                color = side.find("m:color", _NS)
                rgb = color.get("rgb", "") if color is not None else ""
                edges[side.tag.split("}")[-1]] = (side.get("style"), rgb[-6:].upper())
        borders.append(edges)
    styles = root.findall("m:cellXfs/m:xf", _NS)
    return [borders[int(x.get("borderId", 0))] for x in styles] if borders and styles else None


def _parse_sheet_xml(
    xml_bytes: bytes | ET.Element,
    sst: List[str],
    max_cols: int,
    styles=None,
    borders=None,
):
    root = xml_bytes if isinstance(xml_bytes, ET.Element) else ET.fromstring(xml_bytes)
    cells = {}
    merges = frozenset(m.attrib["ref"] for m in root.findall(".//m:mergeCell", _NS))
    t_tag = f"{{{_MAIN_NS}}}t"
    rows: Dict[int, List[Optional[str]]] = {}

    for row_el in root.findall(".//m:sheetData/m:row", _NS):
        r_attr = row_el.attrib.get("r")
        rnum = int(r_attr) if r_attr and r_attr.isdigit() else (max(rows.keys(), default=0) + 1)
        row_vals: List[Optional[str]] = [None] * max_cols
        has_any = False
        fallback_col = 0

        for c_el in row_el.findall("m:c", _NS):
            ref = c_el.attrib.get("r", "")
            m = _CELL_REF_RE.match(ref)
            if m:
                col_idx = col_letters_to_index(m.group(1))
                fallback_col = col_idx + 1
            else:
                col_idx = fallback_col
                fallback_col += 1

            cell_type = c_el.attrib.get("t", "")
            if styles is not None and borders is not None:
                edges = styles[int(c_el.get("s", 0))]
                if edges:
                    borders[rnum, col_idx] = edges
            v_el = c_el.find("m:v", _NS)
            is_el = c_el.find("m:is", _NS)

            val: Optional[str] = None
            if cell_type == "s" and v_el is not None and v_el.text is not None:
                s_idx = int(v_el.text)
                val = sst[s_idx] if 0 <= s_idx < len(sst) else None
            elif cell_type == "inlineStr" and is_el is not None:
                val = "".join(el.text or "" for el in is_el.iter(t_tag))
            elif cell_type == "str" and v_el is not None:
                val = v_el.text
            elif cell_type == "b" and v_el is not None:
                val = "TRUE" if v_el.text == "1" else "FALSE"
            elif v_el is not None:
                val = v_el.text

            formula = c_el.find("m:f", _NS)
            if formula is not None or val is not None:
                kind = "text" if cell_type in ("s", "str", "inlineStr") else cell_type or "n"
                expression = None if formula is None else (
                    formula.text or "", tuple(sorted(formula.attrib.items()))
                )
                cells[rnum, col_idx] = (kind, val, expression)
            if 0 <= col_idx < max_cols and val is not None and str(val).strip() != "":
                row_vals[col_idx] = val
                has_any = True

        if has_any:
            rows[rnum] = row_vals

    return rows, cells, merges


def read_xlsx_sheets(path: Path | str, *, max_cols: int = 19) -> Dict[str, RawSheet]:
    """读取工作簿中所有工作表，返回 {sheet_name: RawSheet}（保持表顺序）。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Excel 文件不存在: {file_path}")

    with zipfile.ZipFile(file_path, "r") as zf:
        sst = _load_shared_strings(zf)
        styles = _border_styles(zf)
        targets, date1904 = _resolve_sheet_targets(zf)
        result: Dict[str, RawSheet] = {}
        for name, target in targets:
            if target not in zf.namelist():
                continue
            borders = {} if styles is not None else None
            root = ET.fromstring(zf.read(target))
            dimension = root.find("m:dimension", _NS)
            ref = dimension.get("ref", "").split(":")[-1] if dimension is not None else ""
            corner = _CELL_REF_RE.fullmatch(ref)
            hint = int(corner[2]) if corner and len(corner[2]) <= 7 else 0
            rows, cells, merges = _parse_sheet_xml(root, sst, max_cols, styles, borders)
            result[name] = RawSheet(name, rows, date1904, cells, merges, borders,
                                    hint if 3 <= hint <= 1048576 else None)
        return result
