"""镔鑫球机原图的目录名、文件名、数据集分组。

单张原图：
    日期_料型1_占比1[_料型2_占比2...]_点位_当天第几辆_此辆车的第几张图.jpg
    20260417_zhongfei1_80_jingluliao3_20_2_5_3.jpg

车次文件夹：
    2026-04-17_皖A12345_重废1(80)、精炉料3(20)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Sequence, Tuple

_UNSAFE_FS = re.compile(r'[\\/:*?"<>|]+')

MATERIAL_ZH: dict[str, str] = {
    "zhongfei1": "重废1",
    "zhongfei2": "重废2",
    "zhongfei3": "重废3",
    "jingluliao1": "精炉料1",
    "jingluliao2": "精炉料2",
    "jingluliao3": "精炉料3",
    "medium": "中废",
    "zamo": "杂模",
    "chongdou201": "冲豆201",
    "chongdou202": "冲豆202",
    "chongdou203": "冲豆203",
    "gangjinqietou": "钢筋切头",
    "gunjiangangjinqietou": "滚剪钢筋切头",
}

# 占比相同时：先比料型族，同族数字越小越优先
MATERIAL_PRIORITY: dict[str, int] = {
    "jingluliao1": 1,
    "jingluliao2": 2,
    "jingluliao3": 3,
    "zhongfei1": 4,
    "zhongfei2": 5,
    "zhongfei3": 6,
    "medium": 7,
    "zamo": 8,
    "chongdou201": 9,
    "chongdou202": 10,
    "chongdou203": 11,
    "gangjinqietou": 12,
    "gunjiangangjinqietou": 13,
}

VALID_CODES: frozenset[str] = frozenset(MATERIAL_ZH)
ZHONGFEI_CODES: frozenset[str] = frozenset({"zhongfei1", "zhongfei2", "zhongfei3"})
ZHONGFEI_MERGED_CODE = "zhongfei"
ZHONGFEI_MERGED_ZH = "重废"
MATERIAL_ZH_TO_CODE: dict[str, str] = {
    **{zh: code for code, zh in MATERIAL_ZH.items()},
    "杂摸": "zamo",
}

_FOLDER_SHARE_RE = re.compile(r"([^\s_、()（）]+)\((\d+(?:\.\d+)?)\)")
_FILE_DATE_PREFIX_RE = re.compile(r"^\d{8}_")
_FILE_TRAILER_RE = re.compile(r"_\d+_\d+_\d+$")
_FILE_PAIR_RE = re.compile(r"([a-zA-Z0-9]+)_(\d+)")


@dataclass(frozen=True)
class MaterialShare:
    code: str
    rate_pct: float
    name_zh: str

    @property
    def pct_int(self) -> int:
        return int(round(self.rate_pct))


def extract_station_number(station_text: str) -> str:
    m = re.search(r"(\d+)", station_text or "")
    if not m:
        raise ValueError(f"无法从工位文本中解析数字：{station_text!r}")
    return m.group(1)


def format_date_compact(date_text: str) -> str:
    m = re.search(r"(\d{4})[-/]?(\d{2})[-/]?(\d{2})", date_text or "")
    if not m:
        raise ValueError(f"无法从时间文本解析日期：{date_text!r}")
    y, mo, d = m.groups()
    return f"{y}{mo}{d}"


def format_date_iso(date_text: str) -> str:
    m = re.search(r"(\d{4})[-/]?(\d{2})[-/]?(\d{2})", date_text or "")
    if not m:
        raise ValueError(f"无法从时间文本解析日期：{date_text!r}")
    y, mo, d = m.groups()
    return f"{y}-{mo}-{d}"


def build_filename(
    date_compact: str,
    materials: Sequence[Tuple[str, int]],
    station: str,
    daily_index: int,
    image_index: int,
    ext: str = "jpg",
) -> str:
    if not materials:
        raise ValueError("materials 不能为空")
    mat_part = "_".join(f"{code}_{pct}" for code, pct in materials)
    return f"{date_compact}_{mat_part}_{station}_{daily_index}_{image_index}.{ext}"


def sanitize_for_fs(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("_")


def sanitize_fs_name(value: str) -> str:
    text = _UNSAFE_FS.sub("_", (value or "").strip())
    return text.strip(" .") or "unknown"


def material_zh(code: str) -> str:
    return MATERIAL_ZH.get(code, code or "未知")


def shares_from_materials(materials: Sequence[Tuple[str, int]]) -> List[MaterialShare]:
    shares: list[MaterialShare] = []
    for code, pct in materials:
        key = str(code or "").strip()
        if not key:
            continue
        try:
            rate = float(pct)
        except (TypeError, ValueError):
            continue
        if rate <= 0:
            continue
        shares.append(
            MaterialShare(
                code=key,
                rate_pct=rate,
                name_zh=material_zh(key),
            )
        )
    shares.sort(key=lambda s: (-s.rate_pct, MATERIAL_PRIORITY.get(s.code, 999)))
    return shares


def format_folder_materials(shares: Sequence[MaterialShare]) -> str:
    if not shares:
        return "无人工"
    return "、".join(f"{s.name_zh}({s.pct_int})" for s in shares)


def build_truck_folder_stem(
    car_number: str,
    shares: Sequence[MaterialShare],
) -> str:
    plate = sanitize_fs_name(car_number) or "未知车牌"
    return sanitize_fs_name(f"{plate}_{format_folder_materials(shares)}")


def build_truck_folder_name(
    car_number: str,
    shares: Sequence[MaterialShare],
    date_text: str,
) -> str:
    date_part = sanitize_fs_name(date_text) or "未知日期"
    return sanitize_fs_name(f"{date_part}_{build_truck_folder_stem(car_number, shares)}")


def filter_main_candidates(shares: Sequence[MaterialShare]) -> List[MaterialShare]:
    out: list[MaterialShare] = []
    for share in shares:
        if share.code not in VALID_CODES:
            continue
        if share.rate_pct <= 0:
            continue
        out.append(share)
    return out


def classify_pack_group(
    shares: Sequence[MaterialShare],
    *,
    merge_zhongfei: bool = False,
) -> Tuple[str, str]:
    """返回 (main|none, 压缩包主料型名)。

    取人工占比最高的料型单独成包；占比相同按 MATERIAL_PRIORITY。
    merge_zhongfei=True 时将重废1/2/3 合并为单项「重废」后再归组。
    """
    valid = filter_main_candidates(shares)
    if not valid:
        return "none", ""
    if merge_zhongfei:
        merged: list[MaterialShare] = []
        zhongfei_total = 0.0
        for share in valid:
            if share.code in ZHONGFEI_CODES:
                zhongfei_total += share.rate_pct
            else:
                merged.append(share)
        if zhongfei_total > 0:
            merged.append(
                MaterialShare(
                    code=ZHONGFEI_MERGED_CODE,
                    rate_pct=zhongfei_total,
                    name_zh=ZHONGFEI_MERGED_ZH,
                )
            )
        valid = merged
    valid.sort(
        key=lambda s: (
            -s.rate_pct,
            MATERIAL_PRIORITY.get(
                s.code,
                MATERIAL_PRIORITY["zhongfei1"]
                if s.code == ZHONGFEI_MERGED_CODE
                else 999,
            ),
        )
    )
    return "main", valid[0].name_zh


def parse_shares_from_folder_name(folder_name: str) -> List[MaterialShare]:
    """从车次文件夹名（如 2026-12-09_皖A12345_重废1(80)、中废(20)）反解料型占比。"""
    materials: list[tuple[str, int]] = []
    for zh, pct_str in _FOLDER_SHARE_RE.findall(folder_name or ""):
        code = MATERIAL_ZH_TO_CODE.get(zh.strip())
        if not code:
            continue
        try:
            pct = int(round(float(pct_str)))
        except ValueError:
            continue
        if pct > 0:
            materials.append((code, pct))
    return shares_from_materials(materials)


def parse_shares_from_filename(filename: str) -> List[MaterialShare]:
    """从单张图片文件名（如 20261209_zhongfei1_80_medium_20_2_1_1.jpg）反解料型占比。"""
    stem = re.sub(r"\.[^.]+$", "", (filename or "").strip())
    body = _FILE_DATE_PREFIX_RE.sub("", stem)
    body = _FILE_TRAILER_RE.sub("", body)
    materials: list[tuple[str, int]] = []
    for code, pct_str in _FILE_PAIR_RE.findall(body):
        if code not in VALID_CODES:
            continue
        pct = int(pct_str)
        if pct > 0:
            materials.append((code, pct))
    return shares_from_materials(materials)
