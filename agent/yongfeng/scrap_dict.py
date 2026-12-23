"""永锋废钢料型字典（检判原图命名 / 打包用）。

下载命名只用人工上传的废钢主料型。页面写成「废钢主料型：重废1」，
文件夹用罗马数字。2026-12 起现场新增「轻薄料」（declaredSteelTypeCode=7），
此前会落成「无人工」/unknown。本文件自维护，禁止 import agent.shenglong.dict。
烧结矿颗粒度字典在同包 dict.py，不要混用。
"""
from __future__ import annotations

import logging
import re
from typing import Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

STEEL_TYPE: dict[int, str] = {
    0: "",
    1: "重废1",
    2: "重废2",
    3: "重废3",
    4: "剪料1",
    5: "剪料2",
    6: "剪料3",
    7: "轻薄料",
    8: "破碎料1",
    9: "破碎料2",
    10: "破碎料3",
    11: "中废",
    12: "生铁",
    13: "厚剪",
    14: "钢筋切粒",
    15: "汽车壳",
    16: "超标",
}

STEEL_TYPE_EN: dict[int, str] = {
    0: "",
    1: "zhongfei1",
    2: "zhongfei2",
    3: "zhongfei3",
    4: "jianliao1",
    5: "jianliao2",
    6: "jianliao3",
    7: "qingboliao",
    8: "posuiliao1",
    9: "posuiliao2",
    10: "posuiliao3",
    11: "medium",
    12: "shengtie",
    13: "houjian",
    14: "gangjinqieli",
    15: "qicheke",
    16: "chaobiao",
}

REFERENCE_TYPES: frozenset[int] = frozenset({16})
EMPTY_TYPES: frozenset[int] = frozenset({0})

MATERIAL_PRIORITY: dict[int, int] = {
    1: 1,
    2: 2,
    3: 3,
    12: 4,
    11: 5,
    13: 6,
    4: 7,
    5: 8,
    6: 9,
    7: 16,
    8: 11,
    9: 12,
    10: 13,
    14: 14,
    15: 15,
}


# 详情 deductionDetail.declaredSteelTypeCode / declaredSteelTypeName。
# 4 在页面旧字典里写成统料1，现场接口返回的名字是「统料」。以现场名字为准。
DOWNLOAD_MAIN_TYPES: dict[int, tuple[str, str]] = {
    1: ("重废Ⅰ", "zhongfei1"),
    2: ("重废Ⅱ", "zhongfei2"),
    3: ("重废Ⅲ", "zhongfei3"),
    4: ("统料", "tongliao"),
    5: ("统料Ⅰ", "tongliao1"),
    6: ("统料Ⅱ", "tongliao2"),
    # 2026-12 现场新增料型；接口 declaredSteelTypeCode=7。
    7: ("轻薄料", "qingboliao"),
}

_MAIN_LABEL_CODE: dict[str, int] = {
    "重废1": 1,
    "重废2": 2,
    "重废3": 3,
    "统料2": 6,
    "统料1": 5,
    "统料": 4,
    "轻薄料": 7,
}
_ROMAN_TO_DIGIT = str.maketrans({"Ⅰ": "1", "Ⅱ": "2", "Ⅲ": "3"})
_PAREN_LABEL = re.compile(r"[（(]([^）)]+)[）)]")
_CJK_TEXT = re.compile(r"[\u4e00-\u9fff]")
# 现场会出现、但不是「可下载的主料型」的名称。命中这些名字时不要再用
# 编码兜底：7 在旧字典里是「剪料4」，若现场还并存，编码撞车会把剪料4
# 误命名/误打进「轻薄料」数据集。
_NON_MAIN_LABELS: frozenset[str] = frozenset(
    {
        "剪料1",
        "剪料2",
        "剪料3",
        "剪料4",
        "破碎料1",
        "破碎料2",
        "破碎料3",
        "中废",
        "生铁",
        "厚剪",
        "钢筋切粒",
        "汽车壳",
        "超标",
    }
)


def _normalize_main_label(value: object) -> str:
    """去空格、罗马数字归一化；保留括号内容，供 _label_candidates 组合。"""
    text = str(value or "").strip().replace(" ", "")
    text = text.translate(_ROMAN_TO_DIGIT)
    return text.replace("III", "3").replace("II", "2")


def _label_candidates(value: object) -> List[str]:
    """同一字段可能写成「轻薄料」或「轻薄料（100%）」，把两种写法都收进来。"""
    text = str(value or "").strip()
    if not text:
        return []
    raw_candidates = [_normalize_main_label(text)]
    matched = _PAREN_LABEL.search(text)
    if matched:
        raw_candidates.append(_normalize_main_label(matched.group(1)))
        raw_candidates.append(_normalize_main_label(text[: matched.start()]))
    candidates: List[str] = []
    for item in raw_candidates:
        if item and item not in candidates:
            candidates.append(item)
    return candidates


def resolve_download_main_type(
    label: object = None,
    code: object = None,
) -> Optional[Tuple[int, str, str]]:
    """把废钢主料型收成 (编码, 文件夹中文名, 文件英文码)。对不上返回 None。

    先按人工填写的中文名判断；名字明确属于「非下载主料型」时直接返回 None，
    不能因为编码命中就改写成别的料型。只有名字缺失/无法识别时才用编码兜底。
    """
    resolved: Optional[int] = None
    candidates = _label_candidates(label)
    for normalized in candidates:
        for alias, mapped in sorted(_MAIN_LABEL_CODE.items(), key=lambda item: len(item[0]), reverse=True):
            if normalized == alias:
                resolved = mapped
                break
        if resolved is not None:
            break
    if resolved is None and any(
        item.endswith("统料") and "统料1" not in item and "统料2" not in item
        for item in candidates
    ):
        resolved = 4
    if resolved is None and any(item in _NON_MAIN_LABELS for item in candidates):
        logger.warning("废钢主料型「%s」不是可下载主料型，忽略编码 %r", label, code)
        return None
    if resolved is None and code not in (None, ""):
        try:
            resolved = int(code)
        except (TypeError, ValueError):
            resolved = None
        if resolved is not None and any(_CJK_TEXT.search(item) for item in candidates):
            logger.warning("废钢主料型名称「%s」未识别，按编码 %s 兜底", label, resolved)
    spec = DOWNLOAD_MAIN_TYPES.get(resolved) if resolved is not None else None
    if spec is None or resolved is None:
        return None
    name_zh, name_en = spec
    return resolved, name_zh, name_en


def get_material_en(steel_type: Optional[int]) -> str:
    if steel_type is None:
        return "unknown"
    code = int(steel_type)
    if code in EMPTY_TYPES:
        return "unknown"
    return STEEL_TYPE_EN.get(code, f"unknown{code}")


def get_material_name(steel_type: Optional[int]) -> str:
    if steel_type is None:
        return "--"
    code = int(steel_type)
    if code in EMPTY_TYPES:
        return "--"
    return STEEL_TYPE.get(code, f"未知{code}")


def is_valid(steel_type: Optional[int]) -> bool:
    if steel_type is None:
        return False
    code = int(steel_type)
    if code in EMPTY_TYPES or code in REFERENCE_TYPES:
        return False
    return code in STEEL_TYPE


def filter_main_candidates(
    items: Iterable[Tuple[Optional[int], float]],
) -> List[Tuple[int, float]]:
    out: List[Tuple[int, float]] = []
    for st, rate in items:
        if st is None:
            continue
        code = int(st)
        if code in EMPTY_TYPES or code in REFERENCE_TYPES:
            continue
        if code not in STEEL_TYPE:
            continue
        try:
            out.append((code, float(rate)))
        except (TypeError, ValueError):
            continue
    return out
