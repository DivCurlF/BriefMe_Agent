"""用户原文优先的可选工具副作用策略。"""
from __future__ import annotations

import re
from typing import Any


_ACTION = r"(?:上传|导入|下载|同步|打包(?!带)|拉取|推送|传输|scp)"
_NEGATED = re.compile(
    rf"(?:不要|不用|不需要|无需|禁止|取消|停止|(?<![分识级类])别|暂不|不再)"
    rf"[^，。；,;！？!?]{{0,32}}?{_ACTION}|不{_ACTION}|{_ACTION}(?:取消|停止)"
)
_STATUS = re.compile(
    rf"(?:有没有|是否|有无|查询|查看|查一下|检查一下|怎么|如何).*{_ACTION}"
    rf"|{_ACTION}.*(?:了吗|了没|没有|过吗|状态|进度|结果如何|成功没|完成没|[吗呢么？?]$)"
)
_DENIED = "这是停止、否定或状态查询指令，未执行新操作。请在任务历史中查看已有任务。"
_CLARIFY = "指令包含执行和排除要求，未自动执行。请明确要执行的操作和日期，分开发送。"


def action_guard(message: str, tool_name: str = "") -> str | None:
    """返回拦截提示，None 表示可继续。始终检查原文，不信任模型生成的参数。"""
    text = re.sub(r"\s+", "", str(message or "")).lower()
    if not re.search(_ACTION, text):
        return None
    if _STATUS.search(text):
        return _DENIED
    # 镔鑫导出可独立关闭错判图，永锋烧结矿报表可独立关闭上传；不能把该例外扩展到独立下载/上传工具。
    if ("报表" in text or "报告" in text) and re.search(r"生成|导出|出表", text):
        without_images = re.sub(
            r"(?:不要|不用|不需要|无需|别|不)下载(?:错判|判错)(?:渲染)?图(?:片)?", "", text
        )
        if without_images != text:
            if tool_name and tool_name != "scrap_export_report":
                return _DENIED
            text = without_images
        without_upload = re.sub(
            r"(?:不要|不用|不需要|无需|暂不|别|不)(?:并)?(?:上传|同步)(?:到?腾讯文档|表格|在线表|正式表|测试表)?",
            "",
            text,
        )
        if without_upload != text:
            if tool_name and tool_name not in ("yongfeng_export_accuracy_report", "yongfeng_export_report"):
                return _DENIED
            text = without_upload
        only_dl = re.sub(r"(?:只|仅)(?:下载|导出)(?:本地)?(?:报表)?[，,。；;]?", "", text)
        if only_dl != text and without_upload != text:
            text = only_dl
    if _NEGATED.search(text):
        return _CLARIFY if re.search(_ACTION, _NEGATED.sub("", text)) else _DENIED
    if re.search(r"(?:排除|除了?|不含|不要|跳过)\d{4}-\d{2}-\d{2}", text):
        return _CLARIFY
    return None


def requested_scrap_error_images(message: str) -> bool:
    """按本次用户原文判断是否要下载镔鑫错判图，不沿用快捷指令模板。"""
    text = re.sub(r"\s+", "", str(message or "").lower())
    if not text:
        return False

    negative_patterns = (
        r"(不要|不需要|无需|不用|别|不含|不附带|不下载).{0,10}(错判|判错|渲染图|图片)",
        r"(错判|判错|渲染图|图片).{0,10}(不要|不需要|无需|不用|别|不含|不附带)",
    )
    if any(re.search(pattern, text) for pattern in negative_patterns):
        return False

    image_terms = ("错判图", "判错图", "错判渲染图", "判错渲染图", "渲染图", "错判图片")
    actions = ("下载", "导出", "保存", "附带", "包含", "一起", "同时", "也要", "还要", "给我")
    return any(term in text for term in image_terms) and any(
        action in text for action in actions
    )


def resolve_scrap_download_images(user_message: str, supplied_value: Any) -> bool:
    """用户原文优先；没有原文时才使用模型显式传入的值。"""
    if str(user_message or "").strip():
        return requested_scrap_error_images(user_message)
    if supplied_value is None:
        return False
    if isinstance(supplied_value, str):
        return supplied_value.strip().lower() in {"1", "true", "yes", "y", "是"}
    return bool(supplied_value)


def requested_yongfeng_sinter_upload(message: str) -> bool:
    """按本次用户原文判断是否自动上传永锋烧结矿报表到腾讯文档。

    包含「并上传 / 上传 / 并同步 / 同步到腾讯文档」等正向动作且无否定时返回 True；
    删掉「并上传」或明确要求只下载/不上传时返回 False。
    """
    text = re.sub(r"\s+", "", str(message or "").lower())
    if not text:
        return False

    negative_patterns = (
        r"测试表|测试文档",
        r"(不要|不用|不需要|无需|暂不|别|不|仅下载|只下载|只生成|只要本地).{0,8}(上传|同步)",
        r"(上传|同步).{0,8}(不要|不用|不需要|无需|取消|停止|跳过)",
        r"只下载|仅下载|只要本地报表|只导出本地",
    )
    if any(re.search(pattern, text) for pattern in negative_patterns):
        return False

    positive_cues = (
        "并上传",
        "上传",
        "并同步",
        "同步到腾讯文档",
        "同步腾讯文档",
        "同步正式表",
        "同步到正式表",
        "同步表格",
        "同步在线表",
    )
    return any(cue in text for cue in positive_cues)


def requested_yongfeng_sinter_sync_console(message: str) -> bool:
    """判断用户是否要求在对话内打开永锋烧结矿腾讯文档的续传/恢复/同步记录/TSV 操作块。

    绝不拦截常规报表生成指令（如「生成并上传 ... 烧结矿颗粒度 ... 报表」）。
    """
    text = re.sub(r"\s+", "", str(message or "").lower())
    if not text:
        return False
    if any(tok in text for tok in ("打包带", "钢卷", "废钢", "扣杂", "错判", "镔鑫", "盛隆")):
        if "烧结矿" not in text and "腾讯文档" not in text:
            return False
    # 排除常规「生成 ... 准确率报表」任务
    if ("报表" in text or "报告" in text) and re.search(r"生成|导出|出表", text):
        if not any(k in text for k in ("续传", "恢复", "回滚", "撤销同步", "tsv", "同步记录", "同步管理")):
            return False

    explicit_phrases = (
        "续传与恢复",
        "检查续传",
        "检查恢复",
        "烧结矿续传",
        "烧结矿恢复",
        "烧结矿同步记录",
        "烧结矿同步状态",
        "烧结矿同步管理",
        "腾讯文档续传",
        "腾讯文档恢复",
        "腾讯文档同步记录",
        "腾讯文档同步状态",
        "腾讯文档同步管理",
    )
    if any(phrase in text for phrase in explicit_phrases):
        return True

    domain_cues = ("烧结矿", "腾讯文档", "正式表", "四表同步", "永锋同步")
    action_cues = ("续传", "恢复", "回滚", "撤销同步", "同步记录", "同步状态", "同步管理", "tsv")
    return any(d in text for d in domain_cues) and any(a in text for a in action_cues)
