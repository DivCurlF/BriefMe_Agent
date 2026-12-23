"""永锋同步面板和聊天确认条。报表生成事件仅更新界面，用户确认后才启动同步。"""
from __future__ import annotations

import hashlib
from html import escape
import threading
from pathlib import Path, PureWindowsPath
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from agent.intent_policy import requested_binxin_scrap_upload, requested_yongfeng_sinter_upload
from . import config, recovery, estimates, history_ui
from .records import elapsed
from .messages import human_error as _human_error, permission_denied, remaining_text
from .session_pool import session as edge
from .browser import LoginTimeoutError, ProfileLockError, open_tencent_docs_page
from .prepare import build_tsv_block, load_checked_source
from .service import run_sync
from .progress import ProgressControls, action_props

_REPORT_TOOLS = {"yongfeng_export_accuracy_report", "yongfeng_export_report"}
_TARGETS = [m.target_sheet for m in config.SHEET_MAPPINGS]
_STATUS = {
    "preview": "四表检查通过。确认后主表追加新行，副表按本期完整报表更新。",
    "unchanged": "四张表均已一致，无需同步。",
    "verified": "同步完成，数据已验收。",
    "blocked": "已拦截。请核对来源、历史记录与日期顺序后重新检查。",
    "needs_review": "同步结果待核查。请先核对正式表和审计记录，切勿直接重试。",
    "data_verified_style_pending": "数据已验收，样式待修复。请仅补样式，勿重复上传。",
    "failed": "检查或同步失败。请核对报表、登录状态和审计记录。",
}


def report_choices(root: Path) -> list[str]:
    try:
        files = [p for p in root.glob("*.xlsx") if not p.name.startswith("~$") and p.is_file()]
        return [str(p) for p in sorted(files, key=lambda p: p.stat().st_mtime_ns, reverse=True)]
    except OSError:
        return []


def generated_report(session):
    run = (session or {}).get("current_run") or {}
    if run.get("status") == "success":
        for item in reversed(run.get("artifacts", [])):
            path = item.get("path", "")
            if item.get("source_tool") in _REPORT_TOOLS and Path(path).suffix.lower() == ".xlsx":
                return path
    return None


def _local_source(value):
    raw = str(value or "").strip().strip('"')
    path = Path(raw)
    if raw.replace("\\", "/").startswith("//") or "://" in raw or path.suffix.lower() != ".xlsx":
        raise ValueError("请选择本地 Excel 报表")
    path = path.resolve(strict=True)
    if path.suffix.lower() != ".xlsx" or not path.is_file():
        raise ValueError("无效报表路径")
    return path


def can_confirm(report):
    if not config.DOC_URL or not report or report.get("status") != "preview" or report.get("apply") is not False:
        return False
    sheets = report.get("sheets", [])
    periods = report.get("period_sheets", [])
    return (
        report.get("doc_id") == config.DOC_ID
        and bool(report.get("source_sha256"))
        and [s.get("sheet") for s in sheets] == _TARGETS
        and not report.get("has_conflicts")
        and [s.get("sheet") for s in periods] == list(config.PERIOD_SHEETS.values())
        and all(s.get("action") in {"replace", "style", "unchanged"} for s in periods)
        and (report.get("total_new", 0) > 0 or any(s["action"] != "unchanged" for s in periods))
        and all(s.get("new", -1) >= 0 and s.get("duplicates", -1) >= 0 and s.get("conflicts") == 0
                for s in sheets)
        and sum(s["new"] for s in sheets) == report["total_new"]
        and sum(s["duplicates"] for s in sheets) == report.get("total_duplicates")
        and not any(s.get(k) for s in sheets for k in (
            "conflicts", "backfills", "blockers", "source_duplicates", "history_duplicates"))
    )


def chat_summary_text(report):
    """面向对话区与结果卡片的精简摘要，去掉冗余模板与底层堆栈。"""
    status = report.get("status", "failed")
    review = report.get("review") or {}
    if review.get("state") == "protected" or (review.get("state") == "remaining" and
                                             permission_denied(report.get("error"))):
        pending = report.get("pending") or {}
        area = ""
        if pending.get("sheet") in _TARGETS and pending.get("start") and pending.get("end"):
            area = f"{_TARGETS.index(pending['sheet']) + 1}# 主表 A{pending['start']}:S{pending['end']} "
        return (f"同步已停止。腾讯文档提示{area}没有编辑权限。\n"
                + remaining_text(review["remaining"]) + "\n备份已保存。请核对区域权限和加载状态后再检查续传。")
    if review.get("state") == "remaining":
        reason = _human_error(report.get("error"))
        return (f"同步暂时中断。{reason}已核对线上数据。\n"
                + remaining_text(review["remaining"]) + "\n完整备份已保存，是否继续？")
    if review.get("state") in ("failed", "conflict"):
        reason = _human_error(report.get("error"))
        note = ("发现冲突，已停止以避免覆盖。" if review["state"] == "conflict" else
                "自动核查未完成。" + _human_error(review.get("error")))
        return f"同步中断。{reason}\n{note}\n备份已保存，请先检查，勿重复上传。"
    if status == "preview" and not can_confirm(report):
        status = "blocked"
    headlines = {
        "verified": "同步完成，四张表已核对一致。",
        "unchanged": "四张表均已一致，无需同步。",
        "blocked": "同步已拦截，未写入任何数据。",
        "needs_review": f"同步未完成，待核查（主表已验证写入 {report.get('verified_rows', 0)} 行）。",
        "data_verified_style_pending": "数据已写入验收，部分样式待修复，请勿重复上传。",
        "failed": "同步失败，请核对报表与登录状态。",
    }
    lines = [headlines.get(status, _STATUS.get(status, _STATUS["failed"]))]
    if report.get("message") and status == "blocked":
        lines.append(_human_error(report["message"]))

    master_parts = []
    for i, s in enumerate(report.get("sheets", []), 1):
        if s.get("conflicts"):
            master_parts.append(f"{i}# 冲突 {s['conflicts']} 行")
        elif s.get("new"):
            if status in ("needs_review", "failed"):
                verified = sum(b["end"] - b["start"] + 1 for b in report.get("batches", [])
                               if b.get("sheet") == s.get("sheet") and "end" in b and "start" in b)
                parts = [f"已验证 {verified} 行"] if verified else []
                if verified < s["new"]:
                    parts.append(f"{s['new'] - verified} 行待核查")
                master_parts.append(f"{i}# " + "，".join(parts))
                continue
            verb = "新增" if status in {"verified", "data_verified_style_pending"} else "待新增"
            master_parts.append(f"{i}# {verb} {s['new']} 行")
        elif s.get("duplicates"):
            master_parts.append(f"{i}# 已存在 {s['duplicates']} 行")
        else:
            master_parts.append(f"{i}# 无变更")
    if master_parts:
        lines.append("主表：" + "；".join(master_parts))

    period_parts = []
    for i, s in enumerate(report.get("period_sheets", []), 1):
        act = s.get("action")
        if act == "blocked":
            period_parts.append(f"{i}# 拦截（{_human_error(s.get('reason'))}）")
        elif act == "unchanged":
            period_parts.append(f"{i}# 已一致")
        elif act == "style":
            period_parts.append(f"{i}# " + ("已修复格式" if s.get("status") == "verified" else "需修复格式"))
        else:
            label = {"verified": "已更新", "pending": "待核查"}.get(s.get("status"), "待更新")
            count = s.get("changed_rows")
            period_parts.append(f"{i}# {label}" + (f" {count} 行" if count is not None else ""))
    if period_parts:
        lines.append("副表：" + "；".join(period_parts))

    if report.get("error") and status in {"needs_review", "failed", "data_verified_style_pending"}:
        lines.append(f"原因：{_human_error(report['error'])}")
    if report.get("capture_error"):
        lines.append(f"副表自动截图失败：{_human_error(report['capture_error'])}")
    return "\n".join(lines)


def _short_checkpoint_ref(checkpoint) -> str:
    raw = str(checkpoint or "").strip()
    if not raw:
        return ""
    # 审计记录来自 Windows，展示时在任意平台都要识别两种路径分隔符。
    p = PureWindowsPath(raw)
    if p.name.lower() == "audit.json" and p.parent.name:
        return p.parent.name[:8]
    return p.name[:8]


def summary_text(report):
    status = report["status"]
    if status == "needs_review" or report.get("review"):
        return chat_summary_text(report)
    if status == "preview" and not can_confirm(report):
        status = "blocked"
    lines = [_STATUS.get(status, _STATUS["failed"])]
    if report.get("message") and status == "blocked":
        lines.append(_human_error(report["message"]))
    for i, s in enumerate(report.get("sheets", []), 1):
        expansion = "需自动扩容" if s["needs_expansion"] else "容量足够"
        action = "计划新增"
        if status in {"verified", "data_verified_style_pending", "unchanged"}:
            action = "已新增"
            if s["needs_expansion"]:
                expansion = "已扩容"
        lines.extend([
            f"{i}# {s['sheet']}",
            f"{action} {s['new']} 行 · 重复跳过 {s['duplicates']} 行 · 历史冲突 {s['conflicts']} 行 · {expansion}",
        ])
        if s.get("target_range"):
            lines.append(s["target_range"])
        for key, label in (("backfills", "历史补录"), ("history_duplicates", "历史重复键"),
                           ("source_duplicates", "来源重复键")):
            if s.get(key):
                lines.append(f"{label} {s[key]} 条")
        lines.extend(_human_error(note) for note in s.get("blockers", []))
    for i, s in enumerate(report.get("period_sheets", []), 1):
        lines.append(f"{i}# 当期副表 · {s['sheet']}")
        if s["action"] == "blocked":
            lines.append(f"拦截 · {_human_error(s['reason'])}")
            continue
        done = s.get("status") == "verified"
        action = {"replace": "已整期替换" if done else "待整期替换",
                  "style": "框线已修复" if done else "仅需修复框线",
                  "unchanged": "已一致，跳过"}[s["action"]]
        if s["action"] == "replace" and "changed_rows" in s:
            action = ("已按差异更新" if done else "待按差异更新") + f" {s['changed_rows']} 行（含汇总和清理）"
        if s.get("status") == "pending":
            action = "更新结果待核查"
        if s["needs_expansion"]:
            action += " · 已扩容" if done else " · 需扩容"
        lines.append(f"{action} · {s['start_date']} 至 {s['end_date']} · {s['count']} 行 · 汇总 R{s['summary_row']}")
    if report.get("apply"):
        lines.append(f"主表已回读验证写入 {report.get('verified_rows', 0)} 行")
        for entry in report.get("styles", []):
            style = "已应用" if entry["status"] == "applied" else "待修复"
            flags = entry.get("applied") or {}
            for key, label in (("vertical_center", "垂直居中"), ("two_decimals", "两位小数")):
                if flags.get(key) is False:
                    style += f"（未设置{label}）"
            lines.append(f"{entry['sheet']} {entry['range']} 样式{style}")
    if report.get("error") and status in {"needs_review", "failed"}:
        lines.append(f"停止原因 · {_human_error(report['error'])}")
    if report.get("weekly_report"):
        weekly = report["weekly_report"]
        if weekly.get("text"):
            lines.append("周报准确率文案：")
            lines.append(str(weekly["text"]))
        shots = [
            f"{item.get('short_label', item.get('sheet', ''))} · {Path(item['image_path']).name}"
            for item in weekly.get("items") or []
            if item.get("image_path")
        ]
        if shots:
            lines.append("已自动截取副表图片：")
            lines.extend(shots)
    if report.get("capture_error"):
        lines.append(f"副表自动截图失败 · {_human_error(report['capture_error'])}")
    if report.get("backup"):
        lines.append("同步前备份已保存。如需续传或恢复，可直接在对话内操作。")
    if report.get("checkpoint"):
        lines.append(f"记录编号：{_short_checkpoint_ref(report['checkpoint'])}")
    return "\n".join(lines)


def _online(value, *, apply, preview=None):
    """确认前验证路径和摘要。服务层会在取得锁、登录、重新制订计划后再次校验。"""
    if apply and not can_confirm(preview):
        return "请先检查当前文件。四表无冲突且有待处理的变更才可确认。", None
    try:
        source = _local_source(value)
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if apply and (preview.get("source_path") != str(source) or preview["source_sha256"] != digest):
            return "来源文件已更换或内容已变化，请重新检查。", None
        url = config.DOC_URL
        if config.validate_doc_url(url) != config.DOC_ID:
            raise ValueError("正式文档不匹配")
    except (OSError, ValueError, RuntimeError):
        return "请核对本地 .xlsx 文件路径及正式文档配置，未启动同步。", None

    try:
        options = {"expected_preview": preview} if apply else {}
        report = edge.execute(
            open_tencent_docs_page,
            lambda page: run_sync(page, source, apply=apply,
                                  skip_existing=not apply or preview["total_duplicates"] > 0, **options),
            keep=lambda result: not apply and can_confirm(result),
        )
    except ProfileLockError:
        return "腾讯文档会话正被占用，请等待其他任务结束后重新检查。", None
    except LoginTimeoutError:
        return "登录超时，请重新检查并在独立 Edge 窗口内完成扫码或滑块验证。", None
    except Exception:
        return "未能确认腾讯文档操作结果。请检查 Edge、登录和正式表，勿直接重试。可离线生成 TSV。", None
    if report.get("doc_id") != config.DOC_ID:
        return "文档校验失败，禁止继续同步。", None
    if not apply and report.get("status") == "preview" and report.get("source_sha256") != digest:
        return "检查期间文件已变化，请重新检查。", None
    state = dict(report, source_path=str(source)) if not apply and can_confirm(report) else None
    text = summary_text(report)
    if state:
        text += "\n" + estimates.preview_text(report)
    return text, state


def check_sync(value):
    return _online(value, apply=False)


def confirm_sync(value, preview):
    return _online(value, apply=True, preview=preview)


def offline_tsv(value):
    try:
        sources = load_checked_source(_local_source(value))
        rows = [sources[m.key] for m in config.SHEET_MAPPINGS]
        counts = "，".join(f"{i}# {len(group)} 行" for i, group in enumerate(rows, 1))
        return (f"{counts}，每行 19 列。含全部来源明细，未在线去重，粘贴前请核对日期。",
                *(build_tsv_block(group)[0] for group in rows))
    except (OSError, ValueError, KeyError, BadZipFile, ParseError, RuntimeError):
        return "无法生成 TSV，请选择有效的永锋烧结矿准确率 Excel 报表。", "", ""


_FALLBACK = "可点击下方「生成 TSV 兜底」复制表格内容，手动粘贴前请先核对已写入行。"


def _chat_sync(ticket):
    """一次授权只打开一个正式表会话，先导出并检查四张业务表。"""
    try:
        source = _local_source(ticket["path"])
        if str(source) != ticket["path"] or hashlib.sha256(source.read_bytes()).hexdigest() != ticket["sha256"]:
            return "报表已被替换或修改，本次未上传。请重新生成报表或在左侧面板重新检查。"
        url = config.DOC_URL
        if config.validate_doc_url(url) != config.DOC_ID:
            raise ValueError("正式文档不匹配")
        report = edge.execute(open_tencent_docs_page,
                              lambda page: run_sync(page, source, apply=True, skip_existing=True,
                                                    expected_source_sha256=ticket["sha256"]),
                              keep=lambda r: bool(r.get("review", {}).get("ticket"))
                              and not r["review"].get("modal"))
        if report.get("doc_id") != config.DOC_ID:
            raise ValueError("操作文档不匹配")
        ticket["report"] = report
        if report["status"] == "verified":
            masters = report.get("verified_rows", 0)
            periods = sum(p.get("status") == "verified" for p in report.get("period_sheets", []))
            changes = []
            if masters:
                changes.append(f"主表已写入 {masters} 行")
            if periods:
                changes.append(f"已更新 {periods} 张当期副表")
            summary = "，".join(changes) or "四张表均已核对"
            if report.get("review", {}).get("state") == "complete":
                verify_note = "中断后已重新导出，确认数据和框线完整，无需重复写入。"
            elif report.get("use_export"):
                verify_note = "已导出核对，结果一致。"
            elif report.get("backup"):
                verify_note = "同步前已保存完整备份，写入后已实时回读核对一致。"
            else:
                verify_note = "已实时回读核对，结果一致。"
            reply = (f"**腾讯文档同步完成**\n\n{summary}。{verify_note}"
                     f"[查看腾讯文档]({config.DOC_URL})")
            weekly = report.get("weekly_report")
            if isinstance(weekly, dict) and weekly.get("text"):
                shot_count = sum(1 for item in weekly.get("items") or [] if item.get("image_path"))
                shot_hint = (f"已自动截取 {shot_count} 张副表高清图片，可在下方卡片直接预览或一键复制图片与文案。"
                             if shot_count else "周报准确率文案已生成，可在下方卡片一键复制。")
                reply += f"\n\n{shot_hint}\n\n{weekly['text']}"
            return reply
        message = chat_summary_text(report)
        if report.get("review"):
            return message
        if report.get("backup") and report["status"] == "needs_review":
            return (message + "\n\n同步前备份已保存，可点击下方「检查续传」或「检查恢复」直接处理。")
        if report["status"] in {"unchanged", "blocked", "data_verified_style_pending"}:
            return message
    except ProfileLockError:
        message = "腾讯文档会话正被占用，本次未上传。"
    except LoginTimeoutError:
        message = "登录超时，本次未上传。请在独立 Edge 窗口中完成登录。"
    except Exception:
        message = "无法确认同步结果，请核对本地报表和腾讯正式表，切勿直接重试。"
    return f"{message}\n\n{_FALLBACK}"


def _ask_history(history):
    question = (f"要把这份报表同步到[腾讯文档正式表]({config.DOC_URL})吗？\n\n"
                "继续后，我会向两张主表追加新记录，并用本期完整明细和汇总覆盖两张当期副表，只改有差异的行。")
    if not history or history[-1].get("role") != "assistant":
        return [*(history or []), {"role": "assistant", "content": question}]
    last = dict(history[-1])
    content = last.get("content") or ""
    # Gradio 6 预处理过的聊天消息包含一组文本或附件，保留原报表链接和附件。
    if isinstance(content, list):
        last["content"] = [*content, {"type": "text", "text": "\n\n" + question}]
    else:
        last["content"] = f"{content}\n\n{question}"
    return [*history[:-1], last]


_CONTINUE_NOTICE = (
    "我会打开或复用独立的 Microsoft Edge 窗口，先检查腾讯文档，再同步报表并核对结果。"
    "你可以把窗口放到后台。如需登录，请在该窗口扫码。\n\n"
    "{estimate}同步会使用剪贴板，请保持窗口打开，暂时不要操作表格或复制粘贴。"
    "完成后我会在这里回复你。"
)

_AUTO_UPLOAD_NOTICE = (
    "报表已生成，正在自动上传到[腾讯文档正式表]({url})。\n\n"
    "我会打开或复用独立的 Microsoft Edge 窗口，先检查腾讯文档，再同步报表并核对结果。"
    "你可以把窗口放到后台。如需登录，请在该窗口扫码。\n\n"
    "{estimate}同步会使用剪贴板，请保持窗口打开，暂时不要操作表格或复制粘贴。"
    "完成后我会在这里回复你。"
)


def _run_user_message(session, history, run_id) -> str:
    tasks = (session or {}).get("chat_tasks") or {}
    entry = tasks.get(run_id) if isinstance(tasks, dict) else None
    if isinstance(entry, dict) and str(entry.get("user_message") or "").strip():
        return str(entry["user_message"]).strip()
    for item in reversed(history or []):
        if isinstance(item, dict) and item.get("role") == "user":
            content = item.get("content") or ""
            if isinstance(content, list):
                text = "".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict) and "text" in part
                ).strip()
            else:
                text = str(content).strip()
            if text:
                return text
    return ""


def _chat_exchange(session, history, choice, answer):
    pair = [{"role": "user", "content": choice}, {"role": "assistant", "content": answer}]
    session.setdefault("messages", []).extend(pair)
    return [*(history or []), *pair]


def _weekly_report_html(report, register_file):
    weekly = report.get("weekly_report")
    capture_error = str(report.get("capture_error") or "").strip()
    if not isinstance(weekly, dict) and not capture_error:
        return ""
    blocks = []
    if isinstance(weekly, dict) and weekly.get("text"):
        raw_text = str(weekly["text"])
        attr_text = escape(raw_text, quote=True).replace("\n", "&#10;")
        blocks.append(
            '<div class="sinter-weekly-copy">'
            '<div class="sinter-weekly-head">'
            '<div class="sinter-weekly-title-wrap">'
            '<span class="sinter-weekly-title">周报准确率文案</span>'
            '<span class="sinter-weekly-sub">按周报格式生成，可直接粘贴</span>'
            '</div>'
            f'<button type="button" class="sinter-copy-text-btn" data-briefme-copy-text="{attr_text}">'
            '复制文案</button>'
            '</div>'
            f'<pre class="sinter-weekly-text">{escape(raw_text)}</pre>'
            '</div>'
        )
    cards = []
    for item in (weekly.get("items") or []) if isinstance(weekly, dict) else []:
        image_path = item.get("image_path")
        if not image_path:
            continue
        label = str(item.get("short_label") or item.get("point_name") or item.get("sheet") or "副表截图")
        acc_pct = str(item.get("accuracy_pct") or "").strip()
        meta_bits = []
        if item.get("start_date") and item.get("end_date"):
            meta_bits.append(f"{item['start_date']}–{item['end_date']}")
        if item.get("count"):
            meta_bits.append(f"{item['count']} 行")
        if item.get("width") and item.get("height"):
            meta_bits.append(f"{item['width']}×{item['height']}")
        meta_line = " · ".join(meta_bits)
        acc_badge = (
            f'<span class="sinter-shot-acc">准确率 {escape(acc_pct)}%</span>'
            if acc_pct else ""
        )
        preview_html = ""
        actions_html = ""
        if register_file:
            img_token = escape(register_file(str(image_path)), quote=True)
            img_url = f"/briefme/file?token={img_token}"
            preview_html = (
                f'<a class="sinter-shot-preview" href="{img_url}" target="_blank" '
                f'rel="noopener" title="点击在新标签页查看高清原图">'
                f'<img src="{img_url}" alt="{escape(label, quote=True)}" loading="lazy" />'
                f'</a>'
            )
            actions_html = (
                '<div class="sinter-shot-actions">'
                f'<button type="button" class="sinter-shot-copy-btn" '
                f'data-briefme-copy-image-token="{img_token}">复制图片</button>'
                f'<a class="sinter-shot-btn" href="{img_url}" target="_blank" rel="noopener">查看原图</a>'
                f'<button type="button" class="sinter-shot-btn" '
                f'data-briefme-file-token="{img_token}">定位图片</button>'
                '</div>'
            )
        else:
            fname = escape(str(item.get("image_name") or Path(str(image_path)).name))
            actions_html = f'<div class="sinter-shot-file">{fname}</div>'
        cards.append(
            '<div class="sinter-shot-card">'
            '<div class="sinter-shot-head">'
            f'<strong class="sinter-shot-name">{escape(label)}</strong>'
            f'{acc_badge}'
            '</div>'
            + (f'<div class="sinter-shot-meta">{escape(meta_line)}</div>' if meta_line else "")
            + preview_html
            + actions_html
            + '</div>'
        )
    if cards:
        blocks.append(f'<div class="sinter-weekly-shots">{"".join(cards)}</div>')
    if capture_error and not cards:
        err_short = escape(_human_error(capture_error))
        blocks.append(
            f'<div class="sinter-weekly-warn">副表图片自动截取失败（同步数据已验收）：{err_short}</div>'
        )
    if not blocks:
        return ""
    return f'<div class="sinter-weekly">{"".join(blocks)}</div>'


def result_card(ticket, register_file):
    report = ticket.get("report")
    if not report:
        return ""
    status = str(report.get("status") or "")
    badge_map = {
        "verified": ("is-ok", "同步完成"),
        "unchanged": ("is-ok", "已一致"),
        "data_verified_style_pending": ("is-warn", "样式待修复"),
        "needs_review": ("is-warn", "待核查"),
        "blocked": ("is-warn", "已拦截"),
        "failed": ("is-fail", "同步失败"),
    }
    badge_cls, badge_label = badge_map.get(status, ("is-warn", "已结束"))
    meta_parts = []
    if report.get("verified_rows"):
        meta_parts.append(f"主表 {report['verified_rows']} 行")
    weekly = report.get("weekly_report")
    shot_count = (
        sum(1 for item in weekly.get("items") or [] if item.get("image_path"))
        if isinstance(weekly, dict) else 0
    )
    if shot_count:
        meta_parts.append(f"副表截图 {shot_count} 张")
    total_sec = elapsed(report)
    if total_sec:
        meta_parts.append(f"{total_sec:.1f} 秒")
    if report.get("backup"):
        meta_parts.append("已备份")
    meta_html = (
        f'<span class="sinter-result-meta">{" · ".join(meta_parts)}</span>'
        if meta_parts
        else ""
    )
    actions = [
        f'<a class="sinter-link-btn" href="{escape(config.DOC_URL)}" target="_blank" rel="noopener">'
        f"打开腾讯文档</a>"
    ]
    if register_file:
        token = escape(register_file(ticket["path"]))
        actions.append(
            f'<button type="button" class="sinter-tool-btn" data-briefme-file-token="{token}">'
            f"定位本地报表</button>"
        )
    weekly_html = _weekly_report_html(report, register_file)
    detail_text = chat_summary_text(report)
    cp_ref = _short_checkpoint_ref(report.get("checkpoint"))
    if cp_ref:
        detail_text = f"{detail_text}\n记录编号：{cp_ref}"
    return (
        f'<section class="sinter-card sinter-result {badge_cls}">'
        f'<div class="sinter-result-bar">'
        f'<div class="sinter-result-status">'
        f'<span class="sinter-result-pill {badge_cls}"><span class="sinter-result-dot"></span>{badge_label}</span>'
        f"{meta_html}"
        f"</div>"
        f'<div class="sinter-result-actions">{"".join(actions)}</div>'
        f"</div>"
        f"{weekly_html}"
        f'<details class="sinter-result-details"><summary>查看同步记录</summary>'
        f'<div class="sinter-result-body">'
        f'<div class="sinter-summary-text">{escape(detail_text)}</div>'
        f"</div></details></section>"
    )


def _has_latest_backup() -> bool:
    try:
        recovery.latest()
        return True
    except Exception:
        return False


def _latest_sinter_report(root: Path | None) -> str:
    if not root:
        return ""
    choices = report_choices(Path(root))
    return next((p for p in choices if Path(p).name.startswith("烧结矿颗粒度准确率统计_")), choices[0] if choices else "")


def sync_console_card(report_root: Path | None, register_file=None):
    """只读汇总最近一次备份状态与近期同步记录，供对话内按需弹出，绝不启动 Edge。"""
    records = history_ui.history()
    backup_note = "当前没有可用的四表同步备份。"
    has_backup = False
    binding = None
    badge_cls, badge_label = "is-ok", "同步管理"
    try:
        bpath, breport, _ = recovery.latest()
        binding = recovery.binding(breport)
        has_backup = True
        bname = str(breport.get("source_name") or bpath.parent.name[:8])
        # 中断记录原样保留，管理卡显示该备份最近一次续传或恢复的实际结果。
        last = next((r.report for r in records if r.report.get("parent_run") == binding["run"]
                     and r.report.get("source_sha256") == binding["digest"]
                     and r.report.get("action") in ("resume", "restore")), breport)
        status = last.get("status", "")
        bstatus = history_ui.STATUS.get(status, "未知")
        if status == "verified" and last is not breport:
            bstatus = "续传已验收" if last["action"] == "resume" else "已恢复同步前数据"
        backup_note = f"最近可恢复备份：{bname}（状态：{bstatus}，可点击下方「检查续传」或「检查恢复」）"
        if status in {"needs_review", "failed"}:
            badge_cls, badge_label = "is-warn", "待续传/恢复"
    except Exception:
        pass
    latest_xlsx = _latest_sinter_report(report_root)
    actions = [
        f'<a class="sinter-link-btn" href="{escape(config.DOC_URL)}" target="_blank" rel="noopener">'
        "打开腾讯文档</a>"
    ]
    if latest_xlsx and register_file:
        tok = escape(register_file(latest_xlsx), quote=True)
        actions.append(
            f'<button type="button" class="sinter-tool-btn" data-briefme-file-token="{tok}">'
            "定位最新报表</button>"
        )
    recent_blocks = "".join(history_ui._details(item, register_file) for item in records[:5])
    if not recent_blocks:
        recent_blocks = '<div class="sync-note">暂无本地同步记录。</div>'
    card_html = (
        f'<section class="sinter-card sinter-result {badge_cls}">'
        '<div class="sinter-result-bar">'
        '<div class="sinter-result-status">'
        f'<span class="sinter-result-pill {badge_cls}"><span class="sinter-result-dot"></span>{badge_label}</span>'
        f'<span class="sinter-result-meta">共 {len(records)} 条同步记录</span>'
        '</div>'
        f'<div class="sinter-result-actions">{"".join(actions)}</div>'
        '</div>'
        f'<div class="sinter-console-note">{escape(backup_note)}</div>'
        f'<details class="sinter-result-details"><summary>查看近期同步记录（最近 {min(5, len(records))} 条）</summary>'
        f'<div class="sinter-result-body">{recent_blocks}</div>'
        '</details></section>'
    )
    chat_summary = (
        f"**永锋烧结矿 · 腾讯文档同步管理**\n\n{backup_note}\n\n"
        "可在下方直接点击对应操作，无需在左侧保留常驻面板。"
    )
    return card_html, {
        "has_backup": has_backup,
        "binding": binding,
        "latest_xlsx": latest_xlsx,
        "chat_summary": chat_summary,
    }


def recovery_status_card(action: str, text: str, ticket=None, *, finished: bool = False) -> str:
    label_map = {"resume": "续传", "restore": "恢复"}
    op = label_map.get(action, "续传/恢复")
    if ticket is not None:
        badge_cls, badge_label = "is-warn", f"{op}待确认"
    elif finished and any(k in text for k in ("已完成", "已恢复", "验收", "无需")):
        badge_cls, badge_label = "is-ok", f"{op}完成"
    elif any(k in text for k in ("一致", "无需", "没有剩余")):
        badge_cls, badge_label = "is-ok", "无需操作"
    else:
        badge_cls, badge_label = "is-warn", f"{op}检查"
    return (
        f'<section class="sinter-card sinter-result {badge_cls}">'
        '<div class="sinter-result-bar">'
        '<div class="sinter-result-status">'
        f'<span class="sinter-result-pill {badge_cls}"><span class="sinter-result-dot"></span>{badge_label}</span>'
        '</div>'
        '<div class="sinter-result-actions">'
        f'<a class="sinter-link-btn" href="{escape(config.DOC_URL)}" target="_blank" rel="noopener">'
        '打开腾讯文档</a>'
        '</div>'
        '</div>'
        f'<div class="sinter-summary-text">{escape(text)}</div>'
        '</section>'
    )


def tsv_fallback_card(path: str):
    message, first, second = offline_tsv(path)
    if not first and not second:
        return message, ""
    blocks = []
    for idx, (sheet_name, tsv_text) in enumerate(zip(_TARGETS, (first, second)), 1):
        lines = tsv_text.splitlines()
        preview = "\n".join(lines[:3]) + (f"\n… 共 {len(lines)} 行" if len(lines) > 3 else "")
        attr = escape(tsv_text, quote=True).replace("\n", "&#10;")
        blocks.append(
            '<div class="sinter-tsv-block">'
            '<div class="sinter-weekly-head">'
            f'<span class="sinter-weekly-title">{idx}# {escape(sheet_name)} · A–S</span>'
            f'<button type="button" class="sinter-copy-text-btn" data-briefme-copy-text="{attr}">'
            f'复制 {idx}# TSV</button>'
            '</div>'
            f'<pre class="sinter-weekly-text sinter-tsv-preview">{escape(preview)}</pre>'
            '</div>'
        )
    card_html = (
        '<section class="sinter-card sinter-result is-ok">'
        '<div class="sinter-result-bar">'
        '<div class="sinter-result-status">'
        '<span class="sinter-result-pill is-ok"><span class="sinter-result-dot"></span>TSV 兜底已就绪</span>'
        f'<span class="sinter-result-meta">{escape(Path(path).name)}</span>'
        '</div>'
        '<div class="sinter-result-actions">'
        f'<a class="sinter-link-btn" href="{escape(config.DOC_URL)}" target="_blank" rel="noopener">'
        '打开腾讯文档</a>'
        '</div>'
        '</div>'
        f'<div class="sinter-console-note">{escape(message)}</div>'
        f'<div class="sinter-tsv-grid">{"".join(blocks)}</div>'
        '</section>'
    )
    return message, card_html


class ChatUploadBar:
    """待确认文件保存在服务端会话。浏览器只回传当时显示的随机编号，不能指定路径或目标。"""

    def __init__(self, *, show_progress=False, register_file=None, report_root=None):
        import gradio as gr

        self.gr = gr
        self._lock = threading.Lock()
        self.state = gr.State({})
        self.token = gr.Textbox(visible=False, container=False)
        self.register_file = register_file
        self.report_root = Path(report_root) if report_root else None
        # Gradio 6.16 首轮生成器结束后可能保留 hidden 类。行和按钮始终挂载，显隐只交给 CSS。
        with gr.Row(elem_classes="sinter-upload-bar", visible=True):
            self.no = gr.Button("不了", size="sm", scale=0, min_width=88, visible=True,
                                **self._button_props(False))
            self.yes = gr.Button("继续", variant="primary", size="sm", scale=0, min_width=88, visible=True,
                                 elem_id="sinter-confirm",
                                 **self._button_props(False))
        if show_progress:
            self.result = gr.HTML(value="", elem_classes=["bare", "sinter-result-slot"])
            self.rec_state = gr.State(None)
            self.rec_token = gr.Textbox(visible=False, container=False)
            with gr.Row(elem_classes="sinter-recovery-bar", visible=True):
                self.cancel_rec = gr.Button("收起", size="sm", scale=0, min_width=72, visible=True,
                                            **self._rec_btn_props(False))
                self.check_resume = gr.Button("检查续传", size="sm", scale=0, min_width=92, visible=True,
                                              **self._rec_btn_props(False))
                self.confirm_rec = gr.Button("确认执行", variant="primary", size="sm", scale=0, min_width=112,
                                             visible=True, **self._rec_btn_props(False, "sinter-rec-primary"))
                self.check_restore = gr.Button("检查恢复", size="sm", scale=0, min_width=92, visible=True,
                                               **self._rec_btn_props(False))
                self.tsv_btn = gr.Button("生成 TSV 兜底", size="sm", scale=0, min_width=108, visible=True,
                                         **self._rec_btn_props(False))
            self.progress = ProgressControls()
            # 保持 (self.no, self.yes, self.token) 位于 outputs 末尾三位，兼容外部契约。
            self.outputs = (
                self.result,
                self.rec_state,
                self.rec_token,
                self.check_resume,
                self.check_restore,
                self.confirm_rec,
                self.tsv_btn,
                self.cancel_rec,
                self.no,
                self.yes,
                self.token,
            )
        else:
            self.result = None
            self.rec_state = None
            self.rec_token = None
            self.check_resume = None
            self.check_restore = None
            self.confirm_rec = None
            self.tsv_btn = None
            self.cancel_rec = None
            self.progress = None
            self.outputs = (self.no, self.yes, self.token)

    @staticmethod
    def _button_props(enabled):
        classes = ["sinter-upload-btn"]
        if not enabled:
            classes.append("is-hidden")
        return {"elem_classes": classes, "interactive": enabled}

    @staticmethod
    def _rec_btn_props(enabled, extra_class=None):
        classes = ["sinter-rec-btn"]
        if extra_class:
            classes.append(extra_class)
        if not enabled:
            classes.append("is-hidden")
        return {"elem_classes": classes, "interactive": enabled}

    def _controls(
        self,
        token="",
        *,
        result_html="",
        rec_state=None,
        rec_token="",
        show_resume=False,
        show_restore=False,
        confirm_label="",
        confirm_stop=False,
        show_tsv=False,
        show_cancel=False,
    ):
        enabled = bool(token)
        tail = (
            self.gr.update(**self._button_props(enabled)),
            self.gr.update(**self._button_props(enabled)),
            token,
        )
        if self.result is None:
            return tail
        confirm_extra = "sinter-rec-stop" if confirm_stop else "sinter-rec-primary"
        return (
            result_html,
            rec_state,
            rec_token,
            self.gr.update(**self._rec_btn_props(show_resume)),
            self.gr.update(value="恢复同步前数据" if confirm_label else "检查恢复",
                           **self._rec_btn_props(show_restore)),
            self.gr.update(
                value=confirm_label or "确认执行",
                variant="stop" if confirm_stop else "primary",
                **self._rec_btn_props(bool(confirm_label), confirm_extra),
            ),
            self.gr.update(**self._rec_btn_props(show_tsv)),
            self.gr.update(value="不了" if confirm_label else "收起", **self._rec_btn_props(show_cancel)),
            *tail,
        )

    def _post_sync_outputs(self, ticket, run_id, *, parent=None):
        if self.result is None:
            return (self.gr.skip(), self.gr.skip(), self.gr.skip())
        card = result_card(ticket, self.register_file)
        report = ticket.get("report") or {}
        status = str(report.get("status") or "")
        needs_tools = (not report) or status in {"needs_review", "failed", "blocked", "data_verified_style_pending"}
        if not needs_tools:
            return (
                card,
                None,
                "",
                self.gr.update(**self._rec_btn_props(False)),
                self.gr.update(**self._rec_btn_props(False)),
                self.gr.update(**self._rec_btn_props(False, "sinter-rec-primary")),
                self.gr.update(**self._rec_btn_props(False)),
                self.gr.update(**self._rec_btn_props(False)),
                self.gr.skip(),
                self.gr.skip(),
                self.gr.skip(),
            )
        has_backup = bool(report.get("backup") or parent)
        ref = parent or (recovery.binding(report) if has_backup and report.get("backup_sha256") else None)
        rec_state = {"path": ticket.get("path") or "", "has_backup": has_backup, "run_id": run_id,
                     "binding": ref}
        review = report.get("review") or {}
        if review.get("state") == "remaining" and ref and not permission_denied(report.get("error")):
            nonce = uuid4().hex
            rec_state.update(nonce=nonce, ticket=review["ticket"], automatic=True)
            label = "继续续传" if any(i["count"] for i in review["remaining"]) else "修复格式"
            return self._controls(result_html=card, rec_state=rec_state, rec_token=nonce,
                                  show_restore=True, confirm_label=label, show_cancel=True)
        return self._controls(result_html=card, rec_state=rec_state, show_resume=has_backup,
                              show_restore=has_backup, show_tsv=bool(rec_state["path"]) and not review,
                              show_cancel=True)

    def reset(self, state):
        with self._lock:
            state.clear()
        return self._controls()

    def begin(self, state, run_id):
        with self._lock:
            state.clear()
            state["run_id"] = run_id

    def ask(self, session, history, state):
        path = generated_report(session)
        if not config.DOC_URL or not path or session.get("pending_auth"):
            return self.gr.skip()
        run_id = session["current_run"].get("run_id")
        if not requested_yongfeng_sinter_upload(_run_user_message(session, history, run_id)):
            return self.gr.skip()
        try:
            source = _local_source(path)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
        except (OSError, ValueError, RuntimeError):
            return self.gr.skip()
        with self._lock:
            if not run_id or state.get("run_id") != run_id or state.get("offered"):
                return self.gr.skip()
            token = uuid4().hex
            state.update(offered=True, ticket={
                "token": token, "path": str(source), "sha256": digest, "artifact": path,
            })
        return _ask_history(history), *self._controls(token)

    def auto_upload(self, session, history, state):
        run = (session or {}).get("current_run") or {}
        run_id = run.get("run_id")
        # 若本轮对话明确触发「烧结矿同步管理 / 续传与恢复」，在对话内按需弹出操作块（不启动 Edge）
        if (
            self.result is not None
            and run_id
            and (session or {}).get("sinter_console_run_id") == run_id
            and not (session or {}).get("pending_auth")
        ):
            with self._lock:
                if state.get("run_id") != run_id or state.get("offered"):
                    yield self.gr.skip()
                    return
                state["offered"] = True
            card_html, meta = sync_console_card(self.report_root, self.register_file)
            rec_state = {
                "path": meta["latest_xlsx"],
                "has_backup": meta["has_backup"],
                "binding": meta.get("binding"),
                "run_id": run_id,
            }
            yield history, *self._controls(
                result_html=card_html,
                rec_state=rec_state,
                show_resume=meta["has_backup"],
                show_restore=meta["has_backup"],
                show_tsv=bool(meta["latest_xlsx"]),
                show_cancel=True,
            )
            return

        path = generated_report(session)
        msg = _run_user_message(session, history, run_id)
        yongfeng = bool(path) and requested_yongfeng_sinter_upload(msg)
        if any(item.get("source_tool") == "scrap_inlet_outlet" for item in run.get("artifacts") or []):
            binxin = requested_binxin_scrap_upload(msg)
            if binxin == yongfeng:
                yield self.gr.skip()
                return
            if binxin:
                from agent.scrap.sheet_sync import ui_bridge as scrap

                yield from scrap.auto_upload(self, session, history, state, run_id, msg)
                return
        if not config.DOC_URL or not yongfeng or session.get("pending_auth"):
            yield self.gr.skip()
            return
        try:
            source = _local_source(path)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
        except (OSError, ValueError, RuntimeError):
            yield self.gr.skip()
            return
        with self._lock:
            if not run_id or state.get("run_id") != run_id or state.get("offered"):
                yield self.gr.skip()
                return
            state["offered"] = True
            ticket = {"path": str(source), "sha256": digest, "artifact": path}
        original_run_id = run_id
        prediction = estimates.notice(ticket["path"], ticket["sha256"])
        if not self._current(session, state, original_run_id):
            yield self.gr.skip()
            return
        notice = _AUTO_UPLOAD_NOTICE.format(url=config.DOC_URL, estimate=prediction)
        reply_notice = {"role": "assistant", "content": notice.replace("\n", "  \n")}
        session.setdefault("messages", []).append(reply_notice)
        history = [*(history or []), reply_notice]
        yield history, *self._controls()
        yield from self._finish_upload(session, history, state, ticket, original_run_id)

    @staticmethod
    def _current(session, state, original_run_id):
        return (original_run_id and state.get("run_id") == original_run_id
                and (session.get("current_run") or {}).get("run_id") == original_run_id)

    def _finish_upload(self, session, history, state, ticket, original_run_id):
        if not self._current(session, state, original_run_id):
            return
        message = _chat_sync(ticket)
        if self._current(session, state, original_run_id):
            controls = self._post_sync_outputs(ticket, original_run_id)
        if self._current(session, state, original_run_id):
            reply = {"role": "assistant", "content": message.replace("\n", "  \n")}
            session.setdefault("messages", []).append(reply)
            yield [*history, reply], *controls
        else:
            self.gr.Info(f"上一轮永锋报表同步结果\n{message}", duration=None)

    def _claim(self, session, state, token):
        # 两按钮可能同时入队。先核对再原子取走，不让迟到的旧点击消费新报表。
        with self._lock:
            ticket = state.get("ticket")
            if not ticket or ticket["token"] != token:
                return None
            if ((session.get("current_run") or {}).get("run_id") != state["run_id"]
                    or generated_report(session) != ticket["artifact"]):
                return None
            return state.pop("ticket")

    def decline(self, session, history, state, token):
        ticket = self._claim(session, state, token)
        if not ticket:
            return self.gr.skip()
        directory = Path(ticket["path"]).parent
        location = "downloads/yongfeng" if directory == Path("downloads/yongfeng").resolve() else str(directory)
        answer = f"好的，这次不上传到腾讯文档。报表已保存在本地 `{location}`，需要上传时重新发送带「并上传」的指令即可。"
        return _chat_exchange(session, history, "不了", answer), *self._controls()

    def proceed(self, session, history, state, token):
        original_run_id = state.get("run_id")
        ticket = self._claim(session, state, token)
        if not ticket:
            yield self.gr.skip()
            return
        prediction = estimates.notice(ticket["path"], ticket["sha256"])
        if not self._current(session, state, original_run_id):
            yield self.gr.skip()
            return
        history = _chat_exchange(session, history, "继续", _CONTINUE_NOTICE.format(estimate=prediction))
        yield history, *self._controls()
        yield from self._finish_upload(session, history, state, ticket, original_run_id)

    def _check_recovery(self, action, session, history, rec_state):
        if (not rec_state or not rec_state.get("has_backup") or
                rec_state.get("run_id") != (session.get("current_run") or {}).get("run_id")):
            return (self.gr.skip(),) * (len(self.outputs) + 1)
        with self._lock:
            rec_state.pop("nonce", None)
        label = ("恢复同步前数据" if rec_state.get("automatic") else "检查恢复") if action == "restore" else "检查续传"
        outcome = {}
        text, ticket = _recover(action, expected=rec_state.get("binding"), outcome=outcome)
        history = _chat_exchange(session, history, label, text.replace("\n", "  \n"))
        path = (rec_state or {}).get("path") or _latest_sinter_report(self.report_root)
        run_id = ((session or {}).get("current_run") or {}).get("run_id")
        card = recovery_status_card(action, text, ticket)
        if ticket is None:
            has_backup = rec_state["has_backup"]
            return history, *self._controls(
                result_html=card,
                rec_state={"path": path, "has_backup": has_backup, "run_id": run_id,
                           "binding": rec_state.get("binding")},
                show_resume=has_backup,
                show_restore=has_backup,
                show_tsv=bool(path),
                show_cancel=True,
            )
        nonce = uuid4().hex
        restore = ticket["action"] == "restore"
        confirm_label = "确认恢复同步前数据" if restore else "确认续传"
        next_state = {
            "path": path,
            "binding": outcome.get("binding") or rec_state.get("binding"),
            "has_backup": True,
            "run_id": run_id,
            "nonce": nonce,
            "ticket": ticket,
        }
        return history, *self._controls(
            result_html=card,
            rec_state=next_state,
            rec_token=nonce,
            confirm_label=confirm_label,
            confirm_stop=restore,
            show_restore=not restore,
            show_cancel=True,
        )

    def _confirm_recovery(self, session, history, rec_state, rec_token):
        with self._lock:
            valid = (isinstance(rec_state, dict) and rec_token and rec_state.get("nonce") == rec_token
                     and rec_state.get("ticket") and
                     rec_state.get("run_id") == (session.get("current_run") or {}).get("run_id"))
            if valid:
                rec_state.pop("nonce")
        if not valid:
            yield (self.gr.skip(),) * (len(self.outputs) + 1)
            return
        ticket = rec_state["ticket"]
        action = ticket["action"]
        choice = "确认恢复同步前数据" if action == "restore" else "确认续传"
        if rec_state.get("automatic"):
            choice = "继续续传" if any(i["count"] for i in ticket["remaining"]) else "修复格式"
        operation = "续传剩余数据" if action == "resume" and choice != "修复格式" else choice.removeprefix("确认")
        notice = (f"将打开或复用 Edge 窗口，重新核对备份和线上数据后{operation}。"
                  "预计 1～3 分钟，可将窗口置于后台。请暂时不要操作表格或复制粘贴，完成后我会回复。")
        history = _chat_exchange(session, history, choice, notice)
        yield history, *self._controls(result_html="", rec_state=None, rec_token="")
        outcome = {}
        text, _ = _recover(action, ticket, expected=rec_state.get("binding"), outcome=outcome)
        report = outcome.get("report")
        brief = text
        if report and report.get("status") == "needs_review":
            text = chat_summary_text(report)
        elif report and report.get("weekly_report"):
            text += "\n\n" + report["weekly_report"]["text"]
        reply = {"role": "assistant", "content": text.replace("\n", "  \n")}
        session.setdefault("messages", []).append(reply)
        if report and report.get("status") == "needs_review":
            retry = {"path": rec_state.get("path", ""), "report": report}
            yield [*history, reply], *self._post_sync_outputs(retry, rec_state["run_id"], parent=outcome["binding"])
            return
        if outcome.get("failed"):
            yield [*history, reply], *self._controls(result_html=recovery_status_card(action, text),
                    rec_state={**rec_state, "ticket": None, "automatic": False},
                    show_resume=True, show_restore=True, show_cancel=True)
            return
        card = recovery_status_card(action, brief, finished=True)
        if report:
            card = card.removesuffix("</section>") + _weekly_report_html(report, self.register_file) + "</section>"
        yield [*history, reply], *self._controls(result_html=card)

    def _generate_tsv(self, session, history, rec_state):
        path = (rec_state or {}).get("path") or _latest_sinter_report(self.report_root)
        if not path:
            msg = "未找到本地永锋烧结矿 Excel 报表，请先生成报表。"
            return _chat_exchange(session, history, "生成 TSV 兜底", msg), *self._controls()
        msg, card = tsv_fallback_card(path)
        history = _chat_exchange(session, history, "生成 TSV 兜底", msg)
        has_backup = bool((rec_state or {}).get("has_backup"))
        return history, *self._controls(
            result_html=card,
            rec_state={**(rec_state or {}), "path": path, "has_backup": has_backup},
            show_resume=has_backup,
            show_restore=has_backup,
            show_tsv=True,
            show_cancel=True,
        )

    def _dismiss_recovery(self, session, history, rec_state, rec_token):
        with self._lock:
            if (not rec_state or rec_state.get("nonce", "") != rec_token or
                    rec_state.get("run_id") != (session.get("current_run") or {}).get("run_id")):
                return (self.gr.skip(),) * (len(self.outputs) + 1)
            rec_state.pop("nonce", None)
        if rec_token:
            edge.release_idle()
            history = _chat_exchange(session, history, "不了", "已取消本次操作，未做额外写入。备份已保留，可稍后在同步管理中重新检查。")
        return history, *self._controls()

    def bind(self, events, session, chatbot):
        inputs = [session, chatbot, self.state]
        outputs = [chatbot, *self.outputs]
        private = dict(api_visibility="private", show_progress="hidden")

        def ask(session, history, state):
            run_id = state.get("run_id")
            action = self.auto_upload(session, history, state)
            first = next(action)
            if not isinstance(first, tuple):
                yield self.gr.skip()
                return
            stage_labels = state.get("stage_labels")
            yield *self.progress.render(), *first
            for frame in self.progress.stream(
                lambda: action, len(outputs),
                lambda: state.get("run_id") == run_id and
                (session.get("current_run") or {}).get("run_id") == run_id,
                stage_labels=stage_labels,
            ):
                yield *frame[len(outputs):], *frame[:len(outputs)]

        uploads = []
        for event in events:
            if self.progress:
                upload = event.then(ask, inputs, [*self.progress.outputs, *outputs],
                                    show_progress="minimal", api_visibility="private")
            else:
                upload = event.then(self.ask, inputs, outputs, queue=False, **private)
            uploads.append(upload)
        self.no.click(self.decline, [*inputs, self.token], outputs, queue=False, **private)

        def proceed(session, history, state, token):
            run_id = state.get("run_id")
            # 先将选择与预告发送到聊天窗口。下一次生成时才在独立线程打开 Edge。
            action = self.proceed(session, history, state, token)
            first = next(action)
            if not isinstance(first, tuple):
                yield self.gr.skip()
                return
            yield *self.progress.render(), *first
            for frame in self.progress.stream(
                lambda: action, len(outputs),
                lambda: state.get("run_id") == run_id and
                (session.get("current_run") or {}).get("run_id") == run_id,
            ):
                yield *frame[len(outputs):], *frame[:len(outputs)]

        self.yes.click(proceed if self.progress else self.proceed, [*inputs, self.token],
                       [*self.progress.outputs, *outputs] if self.progress else outputs,
                       show_progress="minimal", api_visibility="private")

        if self.progress:
            rec_opts = dict(api_visibility="private", show_progress="minimal", concurrency_id="sinter-recovery")

            def on_check_resume(session, history, rec_state):
                return self._check_recovery("resume", session, history, rec_state)

            def on_check_restore(session, history, rec_state):
                return self._check_recovery("restore", session, history, rec_state)

            def on_confirm_recovery(session, history, rec_state, rec_token):
                action = self._confirm_recovery(session, history, rec_state, rec_token)
                first = next(action)
                yield *self.progress.render(), *first
                for frame in self.progress.stream(lambda: action, len(outputs)):
                    yield *frame[len(outputs):], *frame[:len(outputs)]

            def on_tsv(session, history, rec_state):
                return self._generate_tsv(session, history, rec_state)

            def on_cancel_recovery(session, history, rec_state, rec_token):
                return self._dismiss_recovery(session, history, rec_state, rec_token)

            self.check_resume.click(on_check_resume, [session, chatbot, self.rec_state], outputs, **rec_opts)
            self.check_restore.click(on_check_restore, [session, chatbot, self.rec_state], outputs, **rec_opts)
            self.confirm_rec.click(
                on_confirm_recovery,
                [session, chatbot, self.rec_state, self.rec_token],
                [*self.progress.outputs, *outputs],
                **rec_opts,
            )
            self.tsv_btn.click(on_tsv, [session, chatbot, self.rec_state], outputs, queue=False, **private)
            self.cancel_rec.click(on_cancel_recovery, [session, chatbot, self.rec_state, self.rec_token],
                                  outputs, **rec_opts)
        return uploads


def _recover(action, ticket=None, *, expected=None, outcome=None):
    if outcome is None:
        outcome = {}
    try:
        _, audit, _ = recovery.bound_backup(expected)  # 没有可用备份时不启动 Edge。
        expected = recovery.binding(audit)
        return edge.execute(open_tencent_docs_page,
                            lambda page: recovery.recover(page, action, ticket, expected=expected, outcome=outcome),
                            keep=lambda result: result[1] is not None
                            and not outcome.get("report", {}).get("review", {}).get("modal"))
    except ProfileLockError:
        outcome["failed"] = True
        return "腾讯文档会话正被占用，请稍后再检查。", None
    except LoginTimeoutError:
        outcome["failed"] = True
        return "登录超时，请在独立 Edge 窗口内登录后重新检查。", None
    except (RuntimeError, ValueError) as exc:
        outcome["failed"] = True
        return f"已停止，请核对备份和在线文档。{_human_error(exc)}", None
    except Exception as exc:
        outcome["failed"] = True
        return "已停止。" + _human_error(exc), None


def _recovery_panel(gr):
    with gr.Accordion("续传与恢复", open=False):
        gr.HTML("只检查最近一次四表写入的备份。续传跳过已完成的行，恢复会撤销该次数据变更。")
        state = gr.State(None)
        token = gr.Textbox(visible=False, container=False)
        with gr.Row():
            resume = gr.Button("检查续传", size="sm")
            undo = gr.Button("检查恢复", size="sm")
        message = gr.Textbox(label="检查结果", lines=2, max_lines=10, interactive=False)
        confirm = gr.Button("确认执行", size="sm", **action_props(False))
        controls = ProgressControls()

    def render(text, ticket=None):
        if ticket is None:
            return text, None, "", gr.update(**action_props(False))
        nonce = uuid4().hex
        restore = ticket["action"] == "restore"
        label = "确认恢复同步前数据" if restore else "确认续传"
        return text, (nonce, ticket), nonce, gr.update(
            value=label, variant="stop" if restore else "primary", **action_props(True))

    def confirm_recovery(stored, nonce):
        if not stored or not nonce or stored[0] != nonce:
            yield *render("此次检查已失效，请重新检查。"), *controls.render()
            return
        ticket = stored[1]
        yield *render("正在重新核对备份和在线数据…"), *controls.render()
        yield from controls.stream(lambda: [render(*_recover(ticket["action"], ticket))], 4)

    outputs = [message, state, token, confirm]
    options = dict(api_visibility="private", show_progress="minimal", concurrency_id="sinter-recovery")
    resume.click(lambda: render(*_recover("resume")), None, outputs, **options)
    undo.click(lambda: render(*_recover("restore")), None, outputs, **options)
    confirm.click(confirm_recovery, [state, token], [*outputs, *controls.outputs], **options)


def build_sync_panel(root, *, register_file=None):
    import gradio as gr

    if not config.DOC_URL:
        gr.Markdown("请先配置 YONGFENG_SHEET_ID 并重启应用，再同步腾讯文档。")
        return
    config.validate_doc_url(config.DOC_URL)
    choices = report_choices(root)
    latest = next((p for p in choices if Path(p).name.startswith("烧结矿颗粒度准确率统计_")), None)
    with gr.Accordion("永锋烧结矿 · 腾讯文档同步（正式）", open=False, elem_classes="sinter-sync-accordion"):
        gr.Markdown(f"仅同步至[腾讯文档正式表]({config.DOC_URL})。"
                    "确认后主表增量追加，两张副表按差异更新。检查通过后会保留独立 Edge 窗口 2 分钟。"
                    "**极速模式**会短暂使用系统剪贴板，检查和同步期间请暂停复制粘贴。")
        source = gr.Dropdown(choices=choices, value=latest, label="来源报表",
                             allow_custom_value=True, interactive=True, info="选择或输入本地 .xlsx 路径后回车")
        state = gr.State(None)
        check = gr.Button("检查腾讯文档同步", size="sm")
        result = gr.Textbox(label="同步结果", lines=2, max_lines=14, interactive=False,
                            placeholder="检查时请在独立 Edge 窗口完成登录")
        confirm = gr.Button("确认自动同步", variant="primary", size="sm", interactive=False)
        progress = ProgressControls()
        history_ui.build_history(gr, register_file)
        _recovery_panel(gr)
        fallback = gr.Button("生成 TSV（半自动兜底）", size="sm")
        blocks = [gr.Textbox(label=f"{i}# {name} · A–S", buttons=["copy"], visible=False,
                             interactive=False, lines=3, max_lines=5) for i, name in enumerate(_TARGETS, 1)]

    def render(message="", preview=None, first="", second=""):
        return (message, preview, gr.update(interactive=can_confirm(preview)),
                gr.update(value=first, visible=bool(first)), gr.update(value=second, visible=bool(second)))

    def on_check(path):
        return render(*check_sync(path))

    def on_confirm(path, ticket):
        yield from progress.stream(lambda: [render(*confirm_sync(path, ticket))], len(outputs))

    def on_tsv(path):
        message, first, second = offline_tsv(path)
        return render(message, None, first, second)

    outputs = [result, state, confirm, *blocks]
    private = dict(api_visibility="private", show_progress="minimal")
    source.change(lambda: render(), inputs=None, outputs=outputs, queue=False, **private)
    check.click(on_check, source, outputs, **private)
    confirm.click(on_confirm, [source, state], [*outputs, *progress.outputs], **private)
    fallback.click(on_tsv, source, outputs, **private)

    def on_export(session):
        path = generated_report(session)
        if not path:
            return gr.skip()
        files = report_choices(root)
        # 同名报表覆盖时下拉框的值可能不变，也要清除旧预演和旧 TSV。
        return gr.update(choices=list(dict.fromkeys([path, *files])), value=path), *render()

    def bind(events, session):
        for event in events:
            event.then(on_export, session, [source, *outputs], queue=False,
                       api_visibility="private", show_progress="hidden")

    return bind
