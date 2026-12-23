"""聊天和历史共用的同步提示。原始异常只进入本地审计。"""
import re

from .config import PERIOD_SHEETS, SHEET_MAPPINGS


def permission_denied(raw):
    return any(word in str(raw) for word in ("暂无权限", "无编辑权限", "无权编辑", "范围已被保护", "没有编辑权限"))


def human_error(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    lower = text.lower()
    if permission_denied(text):
        return "腾讯文档提示选区受保护。请核对区域权限和加载状态。"
    if any(s in lower for s in ("dui-modal", "intercepts pointer", "弹窗遮罩")):
        return "腾讯文档弹窗挡住了操作。"
    if "targetclosed" in lower or "has been closed" in lower:
        return "浏览器窗口已关闭，请重新检查。"
    if any(s in lower for s in ("net::err", "connection", "network", "断网", "断线", "离线")):
        return "网络连接中断，请联网后重新检查。"
    if "登录" in text or "login" in lower:
        return "登录已失效，请重新登录后检查。"
    if "bar-label" in lower:
        return "腾讯文档名称框暂时无法操作。"
    if "timeout" in lower or "超时" in text:
        return "腾讯文档响应超时，请稍后检查。"
    if "尚未进入可编辑状态" in text:
        return "单元格尚未就绪或受保护。"
    if "计划外" in text or "禁止覆盖" in text:
        return "发现计划外修改，已停止以避免覆盖。"
    if "上次操作待核查" in text:
        return "上次同步记录待核查，已拦截本次自动写入以避免重复追加。"
    first = text.splitlines()[0]
    if (not re.search(r"[\u4e00-\u9fff]", first) or
            re.search(r"\\|(?<!\d)/|\.json|\.xlsx|\.py\b|[a-zA-Z]{6,}|[<>]", first)):
        return "当前操作未完成，请核对同步记录。"
    return first[:120]


def remaining_text(remaining, *, restore=False):
    labels = {}
    for i, m in enumerate(SHEET_MAPPINGS, 1):
        labels[m.target_sheet] = f"{i}# 主表"
        labels[PERIOD_SHEETS[m.key]] = f"{i}# 副表"
    lines = []
    for item in remaining:
        name = item["sheet"]
        parts = []
        if item["details"]:
            parts.append(("还需补充" if name not in PERIOD_SHEETS.values() else "需更新") +
                         f" {item['details']} 行明细")
        if item["summary"]:
            parts.append("需更新汇总")
        if item["clear"]:
            parts.append(f"需清理 {item['clear']} 行")
        if restore and item["count"]:
            parts = [f"需还原 {item['count']} 行"]
        if item["style"] and not item["count"]:
            parts.append("需修复格式")
        if parts:
            lines.append(f"{labels[name]}{'，'.join(parts)}")
    return "\n".join(lines)
