"""镔鑫废钢双表的聊天同步、周报卡片和本轮产物回写。"""
from __future__ import annotations

from html import escape
from pathlib import Path
import re

from agent import artifacts
from agent.intent_policy import requested_binxin_scrap_upload
from agent.yongfeng.sheet_sync.browser import LoginTimeoutError, ProfileLockError
from agent.yongfeng.sheet_sync.messages import human_error
from . import config, service

TOOL = "scrap_inlet_outlet"
STAGES = ("检查", "扩容", "明细", "周期", "验收", "截图")
_STATUS = {
    "verified": ("is-ok", "同步完成"),
    "unchanged": ("is-ok", "已一致"),
    "blocked": ("is-warn", "已拦截"),
    "needs_review": ("is-warn", "待核查"),
    "failed": ("is-fail", "同步失败"),
}


def generated_scrap_artifacts(session) -> tuple[str, str | None] | None:
    run = (session or {}).get("current_run") or {}
    if run.get("status") != "success":
        return None
    paths = []
    for item in reversed(run.get("artifacts") or []):
        if item.get("source_tool") != TOOL:
            continue
        raw = str(item.get("path") or "")
        if raw.replace("\\", "/").startswith("//") or "://" in raw:
            continue
        path = Path(raw)
        if path.suffix.lower() in (".xlsx", ".txt") and path.is_file():
            paths.append(path)
    xlsx = next((p for p in paths if p.suffix.lower() == ".xlsx"), None)
    if not xlsx:
        return None
    txt = next((str(p) for p in paths if p.parent == xlsx.parent and p.suffix.lower() == ".txt"), None)
    return str(xlsx), txt


def _artifact_hashes(session, xlsx_path, txt_path) -> tuple[str | None, str | None]:
    run = (session or {}).get("current_run") or {}
    xlsx_sha = txt_sha = None
    for item in reversed(run.get("artifacts") or []):
        if item.get("source_tool") != TOOL:
            continue
        raw = str(item.get("path") or "")
        meta = item.get("metadata") or {}
        sha = str(meta.get("sha256") or "").strip() or None
        if not sha:
            continue
        if xlsx_sha is None and raw == str(xlsx_path):
            xlsx_sha = sha
        elif txt_sha is None and txt_path and raw == str(txt_path):
            txt_sha = sha
    return xlsx_sha, txt_sha


def _shots(report):
    weekly = report.get("weekly_report") or {}
    return [item for item in weekly.get("captures") or []
            if item.get("path") and Path(item["path"]).suffix.lower() == ".png" and item.get("count", 0) > 0]


def _meta(report):
    parts = []
    if report.get("start_date") and report.get("end_date"):
        parts.append(f"{report['start_date']} 至 {report['end_date']}")
    if report.get("status") in ("verified", "unchanged"):
        parts.append(f"明细新增 {report.get('append_rows', 0)} 车，跳过 {report.get('skipped_rows', 0)} 车")
        seq = report.get("period_seq") or report.get("append_seq") or report.get("last_seq")
        if seq:
            parts.append(f"第 {seq} 期" + ("新增 9 行" if report.get("append_seq") else "已一致"))
        parts.append(f"周报高清截图 {len(_shots(report))} 张")
    return " · ".join(parts)


def _safe_blocked_reason(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    first = text.splitlines()[0]
    if (not re.search(r"[\u4e00-\u9fff]", first)
            or re.search(
                r"\\|://|[a-zA-Z]:[/\\]|(?<!\d)/[\w.-]+/|\.(?:json|xlsx|py|log|csv|png)\b"
                r"|[/\\][^/\s]+\.txt\b|[<>]",
                first,
                re.I,
            )):
        mapped = human_error(first)
        if mapped == first[:120]:
            return "当前操作未完成，请核对同步记录。"
        return mapped
    return first[:220]


def _reason_text(report):
    errors = report.get("errors") or []
    status = report.get("status")
    mapper = _safe_blocked_reason if status == "blocked" else human_error
    return report.get("message") or "；".join(filter(None, map(mapper, errors)))


def _escape_chat_markdown(text):
    # 防止动态字段中的 ASCII 波浪号在 Gradio 聊天框中误触发 Markdown 删除线。
    return str(text).replace("~", "～")


def chat_summary_text(report):
    status = report.get("status")
    label = _STATUS.get(status, _STATUS["failed"])[1]
    if status in ("verified", "unchanged"):
        cap_err = report.get("capture_error")
        if cap_err:
            detail = human_error(cap_err)
            warning = (f" 截图未全部生成（{detail}），双表已验收，无需重复上传。"
                       if detail else " 截图未全部生成，双表已验收，无需重复上传。")
        else:
            warning = ""
        return _escape_chat_markdown(f"镔鑫腾讯文档双表{label}。{_meta(report)}。{warning}")
    reason = _reason_text(report)
    hint = "请先核对双表和审计记录，切勿直接重试。" if status == "needs_review" else ""
    return _escape_chat_markdown(f"镔鑫腾讯文档双表{label}。{reason} {hint}".strip())


def _shot_card(item, register_file):
    name = str(item["name"])
    label = escape(name.split("_", 1)[-1])
    wide = " scrap-shot-all" if name == "01_全量" else ""
    preview = ""
    if register_file:
        token = escape(register_file(str(item["path"])))
        url = f"/briefme/file?token={token}"
        preview = (
            '<div class="scrap-shot-frame">'
            f'<a class="sinter-shot-preview" href="{url}" target="_blank" rel="noopener">'
            f'<img src="{url}" alt="{label}" loading="lazy" /></a></div>'
            '<div class="sinter-shot-actions">'
            f'<button type="button" class="sinter-shot-copy-btn" data-briefme-copy-image-token="{token}">复制图片</button>'
            f'<a class="sinter-shot-btn" href="{url}" target="_blank" rel="noopener">查看原图</a>'
            f'<button type="button" class="sinter-shot-btn" data-briefme-file-token="{token}">定位图片</button></div>'
        )
    return (
        f'<div class="sinter-shot-card{wide}"><div class="sinter-shot-head">'
        f'<strong class="sinter-shot-name">{label}</strong>'
        f'<span class="sinter-shot-acc">{int(item["count"])} 车</span></div>'
        f'{preview}</div>'
    )


def _weekly_html(report, source_txt, register_file):
    text = (report.get("weekly_report") or {}).get("text")
    if not text and source_txt and Path(source_txt).suffix.lower() == ".txt":
        try:
            text = Path(source_txt).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            pass
    parts = []
    if text and report.get("status") not in ("verified", "unchanged"):
        draft_note = (
            "本次同步未完成，写入状态待核查"
            if report.get("status") == "needs_review"
            else "本次未上传"
        )
        parts.append(f'<details class="sinter-result-details"><summary>查看本地未核验草稿（{draft_note}）</summary>'
                     f'<pre class="sinter-weekly-text">{escape(text)}</pre></details>')
    elif text:
        attr = escape(text).replace("\n", "&#10;")
        parts.append(
            '<div class="sinter-weekly-copy"><div class="sinter-weekly-head">'
            '<span class="sinter-weekly-title">废钢检判周报文案</span>'
            f'<button type="button" class="sinter-copy-text-btn" data-briefme-copy-text="{attr}">复制文案</button>'
            f'</div><pre class="sinter-weekly-text">{escape(text)}</pre></div>'
        )
    shots = _shots(report)
    skipped = (report.get("weekly_report") or {}).get("skipped_types") or []
    if shots or skipped:
        note = f"（本期无「{escape('、'.join(skipped))}」车次，已自动跳过）" if skipped else ""
        cards = "".join(_shot_card(item, register_file) for item in shots)
        parts.append(f'<div class="sinter-weekly-title">周报高清截图 · 共 {len(shots)} 张{note}</div>'
                     f'<div class="scrap-weekly-shots">{cards}</div>')
    if error := report.get("capture_error"):
        parts.append('<div class="sinter-weekly-warn">双表已验收，周报截图未全部生成。'
                     f'{escape(human_error(error))}</div>')
    return f'<div class="sinter-weekly">{"".join(parts)}</div>' if parts else ""


def result_card(report, source_xlsx, source_txt, register_file):
    cls, label = _STATUS.get(report.get("status"), _STATUS["failed"])
    actions = []
    if config.DOC_ID:
        actions.append(f'<a class="sinter-link-btn" href="{escape(config.DOC_URL)}" '
                       'target="_blank" rel="noopener">打开腾讯文档</a>')
    for path, title in ((source_xlsx, "定位 Excel"), (source_txt, "定位周报.txt")):
        if path and register_file:
            token = escape(register_file(str(path)))
            actions.append(f'<button type="button" class="sinter-tool-btn" '
                           f'data-briefme-file-token="{token}">{title}</button>')
    details = [chat_summary_text(report)]
    for item in report.get("verified") or []:
        details.append(f'{item["sheet"]} · 已回读第 {item["first_row"]}–{item["last_row"]} 行')
    reason_banner = ""
    if report.get("status") not in ("verified", "unchanged"):
        reason = _reason_text(report)
        if reason:
            reason_banner = f'<div class="sinter-weekly-warn">停止原因：{escape(reason)}</div>'
    return (
        f'<section class="sinter-card sinter-result {cls}">'
        '<div class="sinter-result-bar"><div class="sinter-result-status">'
        f'<span class="sinter-result-pill {cls}"><span class="sinter-result-dot"></span>{label}</span>'
        f'<span class="sinter-result-meta">{escape(_meta(report))}</span></div>'
        f'<div class="sinter-result-actions">{"".join(actions)}</div></div>'
        f'{reason_banner}'
        f'{_weekly_html(report, source_txt, register_file)}'
        '<details class="sinter-result-details"><summary>查看同步详情</summary>'
        '<div class="sinter-result-body"><div class="sinter-summary-text">'
        + escape("\n".join(details)) + '</div></div></details></section>'
    )


def run_chat_sync(xlsx_path, txt_path, *, expected_sha256=None, expected_txt_sha256=None):
    try:
        kwargs = {"apply": True}
        if expected_sha256:
            kwargs["expected_sha256"] = expected_sha256
        if expected_txt_sha256:
            kwargs["expected_txt_sha256"] = expected_txt_sha256
        return service.sync(xlsx_path, txt_path, **kwargs)
    except ProfileLockError:
        message = "腾讯文档会话正被占用，请等待当前同步结束。本次未上传。"
    except LoginTimeoutError:
        message = "登录超时，请在独立 Edge 窗口扫码登录。本次未上传。"
    except ValueError as exc:
        return {"status": "blocked", "errors": [_safe_blocked_reason(exc)]}
    except Exception as exc:
        reason = human_error(exc)
        if reason and reason != "当前操作未完成，请核对同步记录。":
            message = f"{reason} 请核对双表和审计记录，切勿直接重试。"
        else:
            message = "无法确认同步结果，请核对本地报表、双表和审计记录，切勿直接重试。"
    return {"status": "failed", "message": message}


def auto_upload(bar, session, history, state, run_id, message):
    """首帧后才开始同步，所有异步写回都绑定进入时的 run_id。"""
    def current():
        return (run_id and state.get("run_id") == run_id
                and (session.get("current_run") or {}).get("run_id") == run_id)

    files = generated_scrap_artifacts(session)
    if not files or session.get("pending_auth") or not requested_binxin_scrap_upload(message):
        yield bar.gr.skip()
        return
    xlsx, txt = files
    expected_sha256, expected_txt_sha256 = _artifact_hashes(session, xlsx, txt)
    reason = (session.get("current_run") or {}).get("upload_blocked_reason")
    if not reason and not config.DOC_ID:
        reason = "请配置 BINXIN_SCRAP_SHEET_ID 并重启应用。"
    if not reason and not txt:
        # CLI 可自行选择同目录 TXT，聊天上传只接受本轮显式登记的文件。
        reason = "未找到本轮生成的周报.txt，请重新生成统计表与周报。"
    with bar._lock:
        claimed = current() and not state.get("offered")
        if claimed:
            state.update(offered=True, stage_labels=STAGES)
            if not reason:
                notice = {"role": "assistant", "content": "正在同步镔鑫腾讯文档双表。如需登录，请在独立 Edge 窗口扫码。"
                          "同步时请保持窗口打开，暂勿操作表格或使用剪贴板。"}
                session.setdefault("messages", []).append(notice)
                history = [*(history or []), notice]
    if not claimed:
        yield bar.gr.skip()
        return
    if reason:
        report = {"status": "blocked", "message": reason}
    else:
        yield history, *bar._controls()
        if not current():
            return
        if expected_sha256 or expected_txt_sha256:
            report = run_chat_sync(
                xlsx, txt,
                expected_sha256=expected_sha256,
                expected_txt_sha256=expected_txt_sha256,
            )
        else:
            report = run_chat_sync(xlsx, txt)
    if not current():
        return
    card = result_card(report, xlsx, txt, bar.register_file)
    reply = {"role": "assistant", "content": chat_summary_text(report)}
    with bar._lock:
        if not current():
            return
        shots = _shots(report)
        if report.get("status") in ("verified", "unchanged") and shots:
            run = artifacts.run_from_dict(session["current_run"])
            for shot in shots:
                artifacts.register_artifact(run, shot["path"], kind="image", source_tool=TOOL)
            if not current():
                return
            artifacts.commit_run(session, run)
        session.setdefault("messages", []).append(reply)
    yield [*(history or []), reply], *bar._controls(result_html=card)
