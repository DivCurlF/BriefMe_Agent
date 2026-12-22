"""解析人工判级结果文本为 (料型代码, 占比) 列表。

输入示例：
    "重废等级一-80.00%,精炉料等级三20.00%"
    "重废II级80%,中废20%"
    "精炉料一级95%"
    "中废 100%"
    "杂摸 100%"

输出：按占比降序排列的 [(code, percent_int), ...]
"""
from __future__ import annotations

import logging
import re
from typing import List, Tuple

logger = logging.getLogger(__name__)

_GRADE_TO_NUM: dict[str, int] = {
    "一": 1,
    "二": 2,
    "三": 3,
    "1": 1,
    "2": 2,
    "3": 3,
    "I": 1,
    "II": 2,
    "III": 3,
    "Ⅰ": 1,
    "Ⅱ": 2,
    "Ⅲ": 3,
}

_GRADED: dict[str, str] = {
    "重废": "zhongfei",
    "精炉料": "jingluliao",
    "精炼料": "jingluliao",
}
_UNGRADED: dict[str, str] = {
    "中废": "medium",
    "杂模": "zamo",
    "杂摸": "zamo",
    "冲豆201": "chongdou201",
    "冲豆202": "chongdou202",
    "冲豆203": "chongdou203",
    "滚剪钢筋切头": "gunjiangangjinqietou",
    "钢筋切头": "gangjinqietou",
}

# 最长优先匹配（滚剪钢筋切头 > 钢筋切头；III > II > I）
_PATTERN = re.compile(
    r"(滚剪钢筋切头|钢筋切头|冲豆201|冲豆202|冲豆203|精炉料|精炼料|重废|中废|杂摸|杂模)"
    r"(?:"
    r"\s*-?\s*等级\s*(III|II|I|Ⅲ|Ⅱ|Ⅰ|[一二三123])"
    r"|\s*-?\s*(III|II|I|Ⅲ|Ⅱ|Ⅰ|[一二三123])\s*级"
    r"|\s*-?\s*(III|II|I|Ⅲ|Ⅱ|Ⅰ|[一二三])"
    r"|\s*-?\s*([123])(?=[-\s]+[0-9])"
    r")?"
    r"[^\d%\-\u4e00-\u9fa5]*[-\s]*"
    r"([0-9]+(?:\.[0-9]+)?)\s*%"
)


def _to_code(material: str, grade_token: str | None) -> str | None:
    if material in _UNGRADED:
        return _UNGRADED[material]
    if material in _GRADED:
        if not grade_token:
            logger.warning("料型 %s 缺少等级后缀，跳过", material)
            return None
        num = _GRADE_TO_NUM.get(grade_token.upper())
        if num is None:
            logger.warning("不认识的等级标识：%s", grade_token)
            return None
        return f"{_GRADED[material]}{num}"
    return None


def parse_manual_result(text: str) -> List[Tuple[str, int]]:
    if not text or not text.strip():
        return []

    totals: dict[str, float] = {}
    first_idx: dict[str, int] = {}
    for idx, m in enumerate(_PATTERN.finditer(text)):
        material = m.group(1)
        grade_token = m.group(2) or m.group(3) or m.group(4) or m.group(5)
        pct_str = m.group(6)
        code = _to_code(material, grade_token)
        if code is None:
            continue
        try:
            pct = float(pct_str)
        except ValueError:
            logger.warning("无法解析百分比：%s", pct_str)
            continue
        totals[code] = totals.get(code, 0.0) + pct
        if code not in first_idx:
            first_idx[code] = idx

    results = [(code, round(val)) for code, val in totals.items() if round(val) > 0]
    results.sort(key=lambda x: (-x[1], first_idx.get(x[0], 0)))
    return results
