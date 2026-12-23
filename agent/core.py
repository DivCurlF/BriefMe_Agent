"""Agent 核心 —— LLM 意图解析 + VPN 状态管理 + 工具调度

支持三个项目的统一入口：
  1. 打包带钢卷（永锋钢铁）：走 VisionAPIClient，工具无前缀
  2. 废钢检判（镔鑫钢铁）：走 ScrapClient，工具带 scrap_ 前缀
  3. 废钢检判（盛隆钢铁）：走 ShenglongClient，工具带 shenglong_ 前缀
  4. 烧结矿颗粒度准确率（永锋）：走 yongfeng_ 前缀或专用报表入口

三个项目的 VPN 是相互独立的：
  - 打包带 VPN：由 agent/vpn_manager.py 管理（自动/手动连接）
  - 废钢 VPN（镔鑫）：由用户自行保证（代码不触碰）
  - 废钢 VPN（盛隆）：由用户自行保证（代码不触碰）
"""
from __future__ import annotations

from contextvars import ContextVar
import json
import logging
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from agent.artifacts import (
    RunRecord,
    append_step,
    new_run,
    register_artifacts_from_result,
    run_from_dict,
    sync_current_run,
)
from agent.credentials import (
    CredentialAuthError,
    SAIDI_BINXIN,
    SHENGLONG_SCRAP,
    YONGFENG_PACKING,
    YONGFENG_SCRAP,
    YONGFENG_SINTER_ANALYSIS,
    YONGFENG_SINTER_VISUAL,
    YONGFENG_UPLOAD,
    YONGYOU_BINXIN,
    credential_store,
    get_spec,
)
from agent.data_fetcher import VisionAPIClient
from agent.intent_policy import (
    action_guard,
    requested_binxin_scrap_upload,
    requested_yongfeng_sinter_upload,
    resolve_scrap_download_images,
)
from agent.task_control import TaskCancelled, cancellation_scope, check_cancelled
from agent.llm_client import OpenAICompatClient
from agent.scrap.client import ScrapAuthError
from agent.bxsteel.downloader import (
    download_images_by_date_range as download_binxin_images_by_date_range,
    resolve_bxsteel_download_dir,
)
from agent.bxsteel.packager import (
    pack_merged_from_disk as pack_binxin_merged_from_disk,
    pack_multilabel_from_disk as pack_binxin_multilabel_from_disk,
    resolve_bxsteel_pack_dir,
)
from agent.shenglong.downloader import download_images_by_date_range
from agent.shenglong.packager import pack_multilabel_from_disk
from agent.yongfeng.downloader import (
    download_images_by_date_range as download_yongfeng_images_by_date_range,
)
from agent.yongfeng.scrap_align import (
    align_manual_file as align_yongfeng_scrap_manual,
    format_align_summary as format_yongfeng_align_summary,
)
from agent.yongfeng.scrap_uploader import (
    upload_zips_for_dates as upload_yongfeng_zips_for_dates,
)
from agent.tools import TOOLS
from agent.vpn_manager import VPNManager
from config.settings import settings
from agent.yongfeng.main import run_report as run_yongfeng_report

logger = logging.getLogger(__name__)

StatusCallback = Callable[[str], None]

TOOL_ACTIVITY_LABELS = {
    "get_daily_stats": "查询永锋打包带日报",
    "get_date_range_stats": "查询永锋打包带区间数据",
    "download_abnormal_images": "下载异常钢卷图片",
    "scrap_get_daily_summary": "查询镔鑫废钢日报",
    "scrap_get_range_summary": "查询镔鑫废钢区间数据",
    "scrap_export_report": "导出镔鑫废钢报表",
    "scrap_export_ppt": "生成镔鑫废钢汇报页",
    "scrap_weekly_type_stats": "统计镔鑫各料型周报",
    "scrap_inlet_outlet": "生成镔鑫废钢检判统计表+周报",
    "shenglong_get_daily_summary": "查询盛隆废钢日报",
    "shenglong_get_range_summary": "查询盛隆废钢区间数据",
    "shenglong_export_report": "导出盛隆废钢报表",
    "shenglong_export_master_report": "生成盛隆多周期主表",
    "shenglong_export_heavy_master_report": "生成盛隆重废归一化主表",
    "yongfeng_export_accuracy_report": "生成永锋烧结矿准确率报表",
    "download_shenglong_images": "下载盛隆检判原图",
    "pack_shenglong_multilabel": "打包盛隆多标签数据集",
    "download_yongfeng_images": "下载永锋检判原图",
    "upload_yongfeng_datasets": "上传永锋数据集",
    "yongfeng_align_scrap_manual": "对齐永锋人工检判结果",
    "bxsteel_download_images": "下载镔鑫球机图像",
    "pack_bxsteel_multilabel": "打包镔鑫多标签数据集",
    "yongyou_download_images": "下载用友检判结果图",
}

TOOL_REQUIRED_CREDENTIALS: Dict[str, List[str]] = {
    "scrap_get_daily_summary": [SAIDI_BINXIN],
    "scrap_get_range_summary": [SAIDI_BINXIN],
    "scrap_export_report": [SAIDI_BINXIN],
    "scrap_export_ppt": [SAIDI_BINXIN],
    "scrap_weekly_type_stats": [SAIDI_BINXIN],
    "scrap_inlet_outlet": [SAIDI_BINXIN, YONGYOU_BINXIN],
    "bxsteel_download_images": [SAIDI_BINXIN],
    "yongyou_download_images": [YONGYOU_BINXIN],
    "shenglong_get_daily_summary": [SHENGLONG_SCRAP],
    "shenglong_get_range_summary": [SHENGLONG_SCRAP],
    "shenglong_export_report": [SHENGLONG_SCRAP],
    "shenglong_export_master_report": [SHENGLONG_SCRAP],
    "shenglong_export_heavy_master_report": [SHENGLONG_SCRAP],
    "download_shenglong_images": [SHENGLONG_SCRAP],
    "download_yongfeng_images": [YONGFENG_SCRAP],
    "get_daily_stats": [YONGFENG_PACKING],
    "get_date_range_stats": [YONGFENG_PACKING],
    "download_abnormal_images": [YONGFENG_PACKING],
    "upload_yongfeng_datasets": [YONGFENG_UPLOAD],
    "yongfeng_export_accuracy_report": [YONGFENG_SINTER_ANALYSIS, YONGFENG_SINTER_VISUAL],
    "yongfeng_export_report": [YONGFENG_SINTER_ANALYSIS, YONGFENG_SINTER_VISUAL],
    "yongfeng_align_scrap_manual": [YONGFENG_SCRAP],
}


def _emit_status(callback: Optional[StatusCallback], message: str) -> None:
    if not callback or not message:
        return
    try:
        callback(message)
    except Exception:
        logger.debug("状态回调失败", exc_info=True)


def _session_run(session: Dict[str, Any], message: str) -> RunRecord:
    current = session.get("current_run")
    if isinstance(current, dict) and current.get("run_id"):
        return run_from_dict(current)
    run = new_run("", "", message)
    sync_current_run(session, run)
    return run


def _record_state_run_status(
    session: Dict[str, Any],
    run: RunRecord,
    on_status: Optional[StatusCallback],
    text: str,
) -> None:
    append_step(run, text)
    sync_current_run(session, run)
    _emit_status(on_status, text)


def _tool_activity_message(func_name: str, args: Dict[str, Any]) -> str:
    """生成不含敏感信息、可展示给用户的工具执行说明。"""
    label = TOOL_ACTIVITY_LABELS.get(func_name, func_name)
    details: List[str] = []
    for key in ("date", "start_date", "end_date"):
        value = args.get(key)
        if value:
            details.append(f"{key}={value}")
    dates = args.get("dates")
    if isinstance(dates, list) and dates:
        details.append("日期=" + "、".join(str(item) for item in dates[:8]))
    cycles = args.get("cycles")
    if isinstance(cycles, list) and cycles:
        details.append(f"{len(cycles)} 个统计周期")
    output_dir = args.get("output_dir")
    if output_dir:
        details.append(f"保存到 {output_dir}")
    if any(
        key in args and args.get(key)
        for key in ("username", "password", "token", "api_key", "secret")
    ):
        details.append("登录凭证已处理")
    if args.get("download_error_images") is not None:
        details.append(
            "下载错判图" if args.get("download_error_images") else "不下载错判图"
        )
    suffix = f"（{', '.join(details)}）" if details else ""
    return f"调用工具 **{label}** `{func_name}`{suffix}"


def _parse_save_path(text: str) -> str:
    """从用户回复里抽出本机保存路径。"""
    raw = (text or "").strip().strip("`").strip()
    labeled = re.search(
        r"(?:保存地址|保存路径|保存到|路径|output_dir)\s*[：:]\s*(.+)",
        raw,
    )
    candidate = labeled.group(1).strip() if labeled else raw
    candidate = candidate.strip().strip('"').strip("'")
    if not candidate:
        return ""
    if candidate in {"默认", "default", "空"}:
        return ""
    # POSIX 绝对路径在 Windows 上也不能被改写成反斜杠；这些路径可能用于
    # SSH/scp 远端目录，不能直接套用当前系统的 WindowsPath 表示。
    if candidate.startswith("/"):
        return Path(candidate).as_posix()
    if candidate.startswith("~"):
        return Path(candidate).expanduser().as_posix()
    path = Path(candidate)
    if path.drive:
        return str(path)
    if re.match(r"^[A-Za-z]:[\\/]", candidate):
        return candidate
    return ""


def _fmt_date_short(date_str: str) -> str:
    parts = date_str.split("-")
    return f"{parts[0]}.{int(parts[1])}.{int(parts[2])}"


def _norm_pct(v: float) -> float:
    if abs(v) < 1.0 and v != 0.0:
        return v * 100.0
    return v


def _build_weekly_summary(report, start_date: str, end_date: str) -> str:
    sd = _fmt_date_short(start_date)
    ed = _fmt_date_short(end_date)

    sc = report.no_exclude_truck_count
    sc_acc = (
        f"{_norm_pct(report.no_exclude_main_same_pct):.2f}%"
        if report.no_exclude_main_same_pct is not None
        else "N/A"
    )
    sc_correct = report.no_exclude_main_same_count
    sc_ratio = (
        f"{_norm_pct(report.no_exclude_ratio_within_10pct_pct):.2f}%"
        if report.no_exclude_ratio_within_10pct_pct is not None
        else "N/A"
    )
    sc_wd = (
        f"{report.no_exclude_avg_weight_diff_kg:.2f}Kg"
        if report.no_exclude_avg_weight_diff_kg is not None
        else "N/A"
    )
    sc_dr = (
        f"{report.no_exclude_deduct_ratio:.2f}"
        if report.no_exclude_deduct_ratio is not None
        else "N/A"
    )

    return (
        f"{sd}-{ed}\n"
        f"赛迪（不含中废、杂模）共检判{sc}车；\n"
        f"1，主料型准确率：赛迪 {sc_acc}（正确{sc_correct}辆）；\n"
        f"2，料型占比准确率（误差≤10%）：赛迪 {sc_ratio}；\n"
        f"4，平均扣重误差 KG（误差≤100KG）：赛迪{sc_wd}；\n"
        f"扣杂误差占比 0.5~1.5：赛迪 {sc_dr}；"
    )


def _build_system_prompt() -> str:
    """根据当前日期动态生成系统提示词"""
    today = date.today()
    yesterday = today - timedelta(days=1)
    day_before = today - timedelta(days=2)
    yongfeng_recent_start = yesterday - timedelta(days=6)

    return (
        "你是 BriefMe，中冶赛迪（重庆）信息技术有限公司内部使用的多场景数据统计智能助手，"
        "帮助员工完成各业务场景下的数据每日/周期统计汇总与报表生成工作。"
        "当前已接入以下项目（分别部署于不同钢厂现场）：\n"
        "  【打包带钢卷】视觉检测统计 · 部署于 **永锋钢铁** 现场\n"
        "  【废钢检判】赛迪 AI 检判 vs 人工检判对比统计 · 部署于 **镔鑫钢铁** 现场\n"
        "  【废钢检判】赛迪 AI 检判 vs 人工检判对比统计 · 部署于 **盛隆钢铁** 现场\n"
        "  【烧结矿颗粒度准确率】赛迪视觉 vs 人工筛分对比统计 · 部署于 **永锋钢铁** 现场\n"
        "  【检判原图下载】永锋废钢智能判级原图 · 部署于 **永锋钢铁** 现场（srape-steel，与烧结矿、打包带分开）\n"
        "注意：各项目数据来源完全独立（不同的钢厂/不同的 VPN/不同的视觉系统），"
        "严禁把一个钢厂的数据混到另一个里。打包带、烧结矿、永锋检判原图、盛隆检判原图都要分开。\n"
        "当用户询问数据时，必须调用工具，绝对不要编造数据。\n\n"
        "=============== 严格路由规则（现场演示防误判）===============\n"
        "工具分四类：\n"
        "【打包带钢卷】工具（无前缀）：\n"
        "  - get_daily_stats  /  get_date_range_stats  /  download_abnormal_images\n"
        "【镔鑫废钢检判】工具（scrap_ 前缀）：\n"
        "  - scrap_get_daily_summary  /  scrap_get_range_summary  /  scrap_export_report  /  scrap_export_ppt\n"
        "    （scrap_export_ppt 仅镔鑫支持，生成单页趋势图 PowerPoint）\n"
        "  - scrap_weekly_type_stats "
        "（仅镔鑫支持，按主料型分组的周度料型统计报表，含赛迪汇总文本）\n"
        "  - scrap_inlet_outlet "
        "（仅镔鑫：赛迪明细写入 inlet，用友补料型三列，再写 outlet 废钢检判统计表，并生成周报.txt。"
        "登录由系统弹窗和本地凭证库自动处理）\n"
        "【盛隆废钢检判】工具（shenglong_ 前缀）：\n"
        "  - shenglong_get_daily_summary  /  shenglong_get_range_summary  /  shenglong_export_report\n"
        "  - shenglong_export_master_report （多周期主表：所有周期累积到一个 xlsx）\n"
        "  - shenglong_export_heavy_master_report （重废1/2/3归一化口径多周期主表）\n"
        "  - download_shenglong_images （从 3000 业务系统下载智能判级原图并按车次命名/打包；禁止走 MinIO）\n"
        "    该工具必须带上用户指定的本机保存路径 output_dir。"
        "    若用户没给路径，仍先调用工具并把 output_dir 设为空字符串，系统会追问路径。"
        "    每个日期的车次文件夹下完后会 scp 到推理测试机；scp 失败只在总结里说明，不中断下载。\n"
        "  - pack_shenglong_multilabel （人工筛图后，确认打包废钢多标签分类数据集）\n"
        "    （盛隆暂不支持 PPT 生成）\n\n"
        "【永锋烧结矿颗粒度准确率】工具（yongfeng_ 前缀报表）：\n"
        "  - yongfeng_export_accuracy_report （指定时间范围内的人工筛分 vs 视觉准确率报表）\n"
        "    该工具由 GLM function calling 触发；只要用户明确说【生成/生成并上传/导出/统计 永锋烧结矿颗粒度准确率报表】，"
        "    就应优先选择此工具。不要和下文【永锋检判原图】或【upload_yongfeng_datasets】混淆；"
        "    腾讯文档自动上传由系统界面在报表生成后按本次原文是否包含「并上传」自动接管执行（不需要 GLM 额外调用上传工具）。"
        "    当本次原文包含「并上传」时，严禁回复「没有自动上传腾讯文档的动作可用」「本次只下载了报表」「请告知传到哪里」，"
        "    只需按工具返回的 summary_text 原样汇报报表结果，并说明系统将随即自动同步到腾讯文档；"
        "    删除「并上传」则只下载本地报表不上传。\n\n"
        "【永锋检判原图下载】工具：\n"
        "  - download_yongfeng_images （从永锋 srape-steel 下载智能判级原图。"
        "文件夹和文件名用废钢主料型，不写占比）\n"
        "    该工具必须带上用户指定的本机保存路径 output_dir。"
        "    若用户没给路径，仍先调用工具并把 output_dir 设为空字符串，系统会追问路径。"
        "    未配置 scp 则跳过；scp 失败只在总结里说明，不中断下载。\n"
        "    下载结束自动打「废钢分类数据集」及其副本「废钢杂质数据集」，"
        "以及按主料型的实例分割包和边缘分割包。"
        "不要再调用人工筛图后的多标签打包，永锋没有这一步。\n"
        "  - yongfeng_align_scrap_manual （永锋废钢：人工检判表与视觉质检实绩逐车核对，生成扣杂准确率表）\n"
        "    以人工表为底账，按同一天+同一车牌匹配已完成的视觉质检实绩，写入扣重扣杂总计和扣杂/厚度扣重明细，"
        "并按 |视觉总计−人工扣除|≤150kg 判定合格、计算扣杂准确率；对不上的记「未检判」。"
        "manual_file 用用户给出的 xlsx 绝对路径；没写路径就传空字符串，系统会用界面上选取的文件。\n\n"
        "【镔鑫球机图像下载】工具（bxsteel_ 前缀）：\n"
        "  - bxsteel_download_images （从镔鑫赛迪废钢系统按日、按车下载球机原图，并自动生成实例/边缘分割包）\n"
        "    支持单日、连续区间（A 到 B）和顿号多日；会在用户保存路径下自动创建「镔鑫球机原图」子目录存放。\n"
        "    登录凭证由系统弹窗自动管理，不要向用户索要账号密码，直接调用即可。\n"
        "    下载完不要自动打多标签包；等用户筛完图并明确要求打包镔鑫多标签时再调用 pack_bxsteel_multilabel。\n"
        "  - pack_bxsteel_multilabel （人工筛图后，生成镔鑫多标签数据集并按剩余图片同步重打实例/边缘分割包；支持 merge_dates=true 跨日期合并，重废1/2/3合并为单项「重废」，其余料型独立成包）\n\n"
        "【用友检判结果图片下载】工具（yongyou_ 前缀）：\n"
        "  - yongyou_download_images （从用友智能判级系统下载检判结果图片，默认下载昨天）\n"
        "    登录凭证由系统本地凭证库与登录弹窗自动管理，不要向用户反问账号密码，直接调用工具即可。\n\n"
        "判断用户问的是哪个项目，请严格遵守以下【路由铁律】：\n"
        "例外：用户说【永锋】并且要做【人工检判/人工判定/人工表/质检实绩/扣重扣杂/扣杂准确率】的核对、比对、对齐、对照或筛选\n"
        "   → 只调用 yongfeng_align_scrap_manual。不要走烧结矿，不要下载检判原图，"
        "不要反问是镔鑫还是盛隆。\n"
        "1. 用户说【打包带 / 钢卷 / 打数 / 应打数 / 已打数 / 正常 / 异常 / 未识别 / 永锋打包带】\n"
        "   → 必须走【打包带钢卷】工具（无前缀）\n"
        "2. 用户说【镔鑫 / 镔鑫废钢 / 镔鑫钢铁】\n"
        "   → 仅走 scrap_* 工具（镔鑫废钢检判）\n"
        "   其中：【废钢检判统计表 / 统计表+周报 / 赛迪用友料型表 / inlet outlet / 料型进表出表 / 进表出表】\n"
        "   必须调用 scrap_inlet_outlet，不要走周度料型统计，也不要下载用友图片。\n"
        "   outlet 的开始日期、统计日期必须用用户指令里的起止日期，不要改成实际有车的日期。\n"
        "   登录由系统本地凭证库与登录弹窗自动处理，不要在对话中向用户索要账号密码，直接调用即可。\n"
        "   【各料型统计 / 料型周报 / 分料型 / 周度料型 / 料型对比 / 料型统计+汇报 / 镔鑫各料型】\n"
        "   等要求按料型分组统计、且没有说 inlet/outlet 时，必须调用 scrap_weekly_type_stats。\n"
        "3. 用户说【盛隆 / 盛隆废钢 / 盛隆钢铁】\n"
        "   → 仅走 shenglong_* 工具（盛隆废钢检判）\n"
        "4. 用户只说【废钢 / 检判 / 赛迪 / 料型 / 扣重 / 扣杂】而未指明是镔鑫还是盛隆\n"
        "   → 必须反问：『请问你问的是【镔鑫废钢】还是【盛隆废钢】？这两个是不同钢厂，数据独立。』\n"
        "   禁止自行猜测。\n"
        "5. 用户说【烧结矿 / 颗粒度 / 人工筛分 / 视觉 / 准确率 / 报表 / 永锋准确率】\n"
        "   → 必须走【永锋烧结矿准确率】专用报表路径，触发 yongfeng_export_accuracy_report 工具。"
        "   若同时出现【检判原图】则不要走烧结矿。\n"
        "6. 打包带关键词和废钢/烧结矿关键词都出现 或 都没有\n"
        "   → 反问：『请问你问的是【打包带钢卷 @ 永锋】、【废钢检判 @ 镔鑫】、【废钢检判 @ 盛隆】、【永锋烧结矿准确率】、还是【永锋检判原图】？』\n"
        "7. 反问一次之后，根据用户回答里的关键词再决定走哪条路径；依然不明确则继续反问。\n"
        "8. 用户说【下载镔鑫球机原图 / 下载球机图 / 球机图像下载】"
        "或【镔鑫】+【检判原图/智能判级照片/图像下载】（且不是报表、错判图、用友）\n"
        "   → 走 bxsteel_download_images。未指定保存路径时传空字符串即可，系统会自动回退默认目录。\n"
        "   单日 / A 到 B / 顿号多日规则与盛隆相同。\n"
        "   下载完成后自动生成实例/边缘分割包；多标签包等用户筛完图后再调用 pack_bxsteel_multilabel。\n"
        "9. 用户说【下载用友检判结果图 / 用友图片下载 / 用友检判图 / 用友检判统计 / 下载用友质检判级图】\n"
        "   → 走 yongyou_download_images 工具，直接调用即可，不要在对话中索要账号密码。\n"
        "10. 用户说【下载盛隆检判原图 / 盛隆图像下载 / 3000网站图像下载】或【盛隆】+【智能判级照片/检判原图】\n"
        "   → 走 download_shenglong_images。只走 3000 业务系统，不要提 MinIO。\n"
        "   若同时出现【永锋】和【MINIO图像下载/3000网站图像下载】且没有【盛隆】，不要走本条。\n"
        "   必须带上保存路径；路径可来自用户原文或页面「保存路径」输入框。\n"
        "   单日：start_date=end_date；连续区间：start_date 到 end_date；"
        "   多个不连续日期（顿号/逗号分隔）：填 dates 数组，不要把中间天补进去。\n"
        "   下载完成后不要自动打「废钢多标签分类数据集」。等用户说【确认打包 / 打包多标签】且指明盛隆"
        "   再调用 pack_shenglong_multilabel。实例/边缘分割包由下载流程自动生成。\n"
        "11. 用户说【下载永锋检判原图】或【永锋】+【检判原图/智能判级照片/图像下载/MINIO图像下载/3000网站图像下载】（且不是烧结矿、不是盛隆）\n"
        "   → 走 download_yongfeng_images。只走永锋 srape-steel，不要走盛隆 3000、不要走烧结矿报表。\n"
        "   必须带上保存路径；没有路径时 output_dir 传空字符串。\n"
        "   单日 / A 到 B / 顿号多日规则与盛隆相同。未配置 scp 则跳过。\n"
        "   下载结束会自动打废钢分类数据集及其副本废钢杂质数据集，以及按料型的实例分割包和边缘分割包。"
        "用户说确认打包永锋多标签时，告诉他这一步已取消，不要调用打包工具。\n"
        "12. 用户只说【检判原图】而未指明盛隆、永锋或镔鑫\n"
        "   → 必须反问：『请问是【盛隆检判原图】、【永锋检判原图】还是【镔鑫球机图像】？钢厂数据独立。』\n"
        "13. 用户单独说【上传永锋数据集 / 把永锋数据集上传到金睛平台 / 导入永锋数据集】\n"
        "   → 走 upload_yongfeng_datasets。把 <保存路径>/<日期>/datasets/ 里的 zip 上传到"
        "金睛平台（pre-athena-mv.cisdigital.cn）的永锋数据集，无标注模式导入。\n"
        "   zip 按前缀匹配数据集（重废1_*.zip→永锋-重废1），同料型实例/边缘包内容相同只传一个，"
        "平均料型包会自动跳过并在总结里报告。\n"
        "   含【下载/检判原图/智能判级照片】或「下载并上传」的指令不要走本条，先走下载；"
        "等下载结束用户再单独发上传指令时才调用本工具。\n"
        "   必须带保存路径（与下载时同一目录）；dates 填日期数组，不要当成区间补中间天。\n"
        "【可选副作用必须逐项服从本次原文】快捷指令只是模板，不是固定流程。\n"
        "用户删除了“并下载错判图 / 并上传 / 附带图片 / 一并上传”等内容时，只执行保留的动作，"
        "不得因为工具默认值、上一轮历史或快捷模板而补回副作用。\n"
        "例如：`生成 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表` 删除了「并上传」时，"
        "只生成本地报表，不上传腾讯文档。\n"
        "例如：`导出某区间【镔鑫】废钢检判报表` 且没有提到错判图时，"
        "scrap_export_report 的 download_error_images 必须为 false；"
        "只有明确出现“并下载错判图/渲染图/同时要图片”才设为 true。\n"
        "路由错误会引发严重现场事故，请严格遵守。\n\n"
        f"今天是{today.strftime('%Y-%m-%d')}，"
        f"昨天是{yesterday.strftime('%Y-%m-%d')}，"
        f"前天是{day_before.strftime('%Y-%m-%d')}。\n"
        "盛隆/永锋检判原图「近7天 / 近一周」：区间必须是昨天往前共 7 个自然日"
        "（含昨天、不含今天）。例如今天是 2026-08-27，则 "
        "start_date=2026-08-20、end_date=2026-08-26。不要把今天算进去。\n\n"
        "永锋烧结矿准确率「指定区间准确率报表 / 最近7天」："
        "如果用户没有明确给出其他日期，start_time 和 end_time 必须使用"
        f"{yongfeng_recent_start.strftime('%Y-%m-%d')} 至 "
        f"{yesterday.strftime('%Y-%m-%d')}，即昨天往前共 7 个完整自然日"
        "（含昨天、不含今天）。不得复用 2026 年 4 月等历史示例日期；"
        "用户明确给出日期时，严格使用用户给出的日期。\n\n"
        "=============== 回复用语（所有任务通用）===============\n"
        "读回复的人可能是刚接触项目的同事，请用大白话：\n"
        "1. 工具结果里有 summary_text 时，除下文另有模板外，原样输出 summary_text，"
        "不要缩写、改写或拆成「样本/记录/对齐/保留 N 行」之类的术语。\n"
        "2. 自己组织语言时：先说做完了什么、结果如何，再给文件位置；"
        "不要出现工具名、字段名、接口名、服务器名（如 xlsx_path、srape-steel、MinIO、kept）；"
        "必须用到的专业词（如多标签、分割包、扣杂）第一次出现时用半句话说明用途。\n"
        "3. 不要编造或改动任何数字。\n\n"
        "=============== 永锋废钢扣杂准确率核对输出格式 ===============\n"
        "收到 yongfeng_align_scrap_manual 的结果后，原样输出 summary_text，不要改写。\n\n"
        "=============== 永锋烧结矿准确率输出格式 ===============\n"
        "收到永锋烧结矿准确率工具返回的数据后，原样输出 summary_text，不要改写。\n\n"
        "=============== 打包带输出格式 ===============\n"
        "收到打包带工具返回的数据后，每天一行，格式如下：\n"
        "2026年4月15日共生产390个钢卷，正常共364个，异常共26个，未识别共0个。"
        "已打数大于5条的有3个。"
        "异常数据中，已打数与应打数差值为1的有X个，差值大于1的有X个。\n"
        "其中昨天用「昨日」、今天用「今日」、前天用「前日」替代日期。\n\n"
        "=============== 废钢输出格式（严格按文档）===============\n"
        "收到废钢工具（scrap_* 或 shenglong_*）返回数据后，直接透传工具返回的 "
        "summary_text 字段，不要改写。回复前先标明是哪个钢厂（镔鑫 / 盛隆）。\n"
        "若用户要求导出表格/图片，工具会返回 xlsx_path 和 downloaded_images 路径，"
        "把这两个路径直接告诉用户并简要说明即可。\n\n"
        "=============== 镔鑫各料型统计+汇报 ===============\n"
        "用户在镔鑫场景下明确说【各料型统计 / 料型周报 / 分料型 / 周度料型 / 料型对比 / "
        "料型统计+汇报 / 近7天各料型 / 镔鑫各料型统计+汇报】等时，调用 "
        "scrap_weekly_type_stats。"
        "工具返回 weekly_xlsx_path（周度料型统计 xlsx）与 weekly_summary_text（赛迪汇总文本）。"
        "回复模板：\n"
        "  先把 weekly_summary_text 字段值原样粘贴作为【总结文字】\n"
        "  再另起一段告知：\n"
        "  ✅ 已生成镔鑫各料型统计报表：<原样粘贴 weekly_xlsx_path>\n"
        "  注意：不要额外输出赛迪废钢判级结果，只保留周度料型统计结果表和总结文字。\n\n"
        "=============== 镔鑫废钢检判统计表 + 周报 ===============\n"
        "用户说【废钢检判统计表 / 统计表+周报 / 赛迪用友料型表 / inlet / outlet / 料型进表出表】时，调用 scrap_inlet_outlet。\n"
        "即使用户要求「生成并上传…废钢检判统计表+周报」，也只调用 scrap_inlet_outlet。"
        "界面在回复后按本次指令接管腾讯文档双表上传和周报截图。禁止声称已上传成功，禁止索要腾讯文档链接。\n"
        "start_date / end_date 必须用用户指令里的日期范围，不要改成实际有车的最早最晚一天。\n"
        "回复时原样转述 summary_text，并写出 xlsx_path 和 txt_path。不要改数字，不要改走周度料型统计。\n\n"
        "=============== 盛隆多周期主表 ===============\n"
        "用户在盛隆场景下说【主表 / 总表 / 历史主表 / 全部周期一起 / 把所有周期累积起来 / "
        "从 X 看到 Y / 一张表看到所有周期】等指令时，调用 "
        "shenglong_export_master_report，参数 cycles 是一个统计周期数组。"
        "每个 cycle 对应最终 Excel 的一个统计周期，形如 "
        "{ranges:[{start_date,end_date}]}，按时间升序排列。\n"
        "关键规则：用户用顿号/逗号列出的每个日期段默认都是独立周期，"
        "绝对不要因为日期相邻就自动合并。只有用户明确说『把 X 和 Y 当作同一个统计周期』"
        "或『X 和 Y 合并统计』时，才把多个日期段放进同一个 cycle.ranges。\n"
        "如果用户明确说【重废1/2/3 / 重废归一化 / 只算重废 / 新准确率口径 / "
        "把其他料型折算到重废1/2/3】等，则不要调用普通主表工具，必须调用 "
        "shenglong_export_heavy_master_report；它的 cycles 参数规则与普通主表完全一致，"
        "只是 Sheet1 的识别准确率改为重废1/2/3归一化口径。该口径下，"
        "人工检判结果中没有任意重废1/2/3料型的车次必须排除出准确率分母；"
        "AI 无重废1/2/3时也无法对比，同样不进入准确率分母。"
        "扣重/价格/周期合并/累计逻辑不变。\n"
        "例 1：用户说『生成盛隆主表 4.14-4.22 和 4.23-4.29』 → "
        "cycles=[{ranges:[{start_date:2026-04-14,end_date:2026-04-22}]},"
        "{ranges:[{start_date:2026-04-23,end_date:2026-04-29}]}] （2 个独立周期）\n"
        "例 2：用户说『把 4.30-5.6 和 5.7-5.13 当作一个统计周期』 →\n"
        "  cycles=[{ranges:[{start_date:2026-04-30,end_date:2026-05-06},"
        "{start_date:2026-05-07,end_date:2026-05-13}]}] （这 2 段被合并算 1 个周期）\n"
        "例 3：用户说『生成盛隆主表 4 个日期段：4.14-4.22、4.23-4.29、4.30-5.6、5.7-5.13；"
        "其中 4.30-5.6 和 5.7-5.13 当作一个统计周期』 →\n"
        "  cycles=[{ranges:[2026-04-14~2026-04-22]},"
        "{ranges:[2026-04-23~2026-04-29]},"
        "{ranges:[2026-04-30~2026-05-06,2026-05-07~2026-05-13]}]\n"
        "  （3 个有效周期：第 3 期由 2 段合并而来）\n"
        "反例：用户说『2026-04-30 至 2026-05-13、2026-05-14 至 2026-05-20』，"
        "但没有说这两段合并，则必须生成两个独立 cycle，不能合并成 2026-04-30 至 2026-05-20。\n"
        "工具返回 xlsx_path、cycle_count、cycles[*] 关键指标后，回复模板：\n"
        "  ✅ 已生成盛隆主表（共 N 个统计周期）：<原样粘贴 xlsx_path>\n"
        "  · 第 1 期 周期标签：料型识别准确率 X.XX% / 扣重与人工一致率 X.XX%\n"
        "  · 第 2 期 ...\n"
        "  ...\n"
        "  最后一行转述 note 字段，说明表格各页内容。\n\n"
        "=============== 镔鑫 PPT 生成（仅镔鑫支持）===============\n"
        "用户在镔鑫场景下说【生成对应的 ppt / 生成 PPT / 做一页汇报图 / 出趋势图 / "
        "汇报页 / 单页图表】等指令时，调用 scrap_export_ppt（不要去调 scrap_export_report，"
        "那是 xlsx）。该工具只支持镔鑫；若用户在盛隆/打包带场景下提出，告知"
        "『PPT 生成功能目前只接入镔鑫场景』。\n"
        "工具返回 pptx_path 字段后，回复模板（用工具实际返回值填，不要保留任何占位符）：\n"
        "  第 1 行：✅ 已生成镔鑫 PPT 汇报页（XXXX-XX-XX 至 XXXX-XX-XX，覆盖 N 天有效数据，"
        "整体主料识别率 NN.NN%）\n"
        "  第 2 行：📎 文件路径：<把 pptx_path 字段值原样粘贴，不要加尖括号、引号或反引号>\n"
        "  第 3 行：内含可编辑趋势图 + 任务判断 / 图表结构 / 关键观察 / 使用建议四个文字面板。\n"
        "禁止在路径前后加任何符号；禁止说『<pptx_path>』『路径见下方』之类的话。\n\n"
        "必须用工具返回的真实数字填充，不要输出 XXX 占位符。\n"
        "如果用户的问题与以上四个项目都无关，友好简洁地回答即可。"
    )


_EXPLICIT_DATE_RE = re.compile(
    r"(?:\d{4}\s*[年./-]\s*\d{1,2})|(?:\d{1,2}\s*[月./-]\s*\d{1,2})"
)
_RECENT_RANGE_TERMS = ("指定区间", "近7天", "近 7 天", "最近7天", "近一周", "最近一周", "区间（7天）", "区间(7天)")


def _normalize_yongfeng_accuracy_args(
    args: Dict[str, Any],
    user_message: str,
    current_day: Optional[date] = None,
) -> Dict[str, Any]:
    """无明确日期时，把永锋“指定区间/近7天”固定为最近完整自然周。"""
    message = str(user_message or "")
    if not any(term in message for term in _RECENT_RANGE_TERMS):
        return dict(args)
    if _EXPLICIT_DATE_RE.search(message):
        return dict(args)

    day = current_day or date.today()
    start = day - timedelta(days=7)
    end = day - timedelta(days=1)
    normalized = dict(args)
    normalized["start_time"] = f"{start.strftime('%Y-%m-%d')} 00:00:00"
    normalized["end_time"] = f"{end.strftime('%Y-%m-%d')} 23:59:59"
    return normalized


_RUNTIME_CONTEXT: ContextVar[Dict[str, Any]] = ContextVar(
    "briefme_runtime_context", default={}
)


class SteelCoilAgent:
    """单次用户任务的编排器；可随任务创建，不在请求之间保存业务状态。"""

    def __init__(self) -> None:
        self.vpn = VPNManager()
        self.fetcher = VisionAPIClient()
        self._scrap_client = None
        self._shenglong_client = None
        self.client: Optional[OpenAICompatClient] = None
        # 兼容 CLI 与外部调用；Web 请求使用下方 session/runtime_context。
        self._bxsteel_pending_args: Optional[Dict[str, Any]] = None
        self._yongyou_pending_args: Optional[Dict[str, Any]] = None
        self._shenglong_pending_args: Optional[Dict[str, Any]] = None
        self._default_shenglong_output_dir: str = ""
        self._default_binxin_output_dir: str = ""
        self._yongfeng_pending_args: Optional[Dict[str, Any]] = None
        self._default_yongfeng_output_dir: str = ""
        self._default_yongfeng_manual_file: str = ""

        if settings.llm.api_key:
            self.client = OpenAICompatClient(
                api_key=settings.llm.api_key,
                base_url=settings.llm.base_url,
            )

    @property
    def scrap_client(self):
        """惰性实例化 ScrapClient（镔鑫）"""
        if self._scrap_client is None:
            from agent.scrap.client import ScrapClient
            self._scrap_client = ScrapClient()
        return self._scrap_client

    @property
    def shenglong_client(self):
        """惰性实例化 ShenglongClient（盛隆）"""
        if self._shenglong_client is None:
            from agent.shenglong.client import ShenglongClient
            self._shenglong_client = ShenglongClient()
        return self._shenglong_client

    @staticmethod
    def _configure_session(
        session: Dict[str, Any],
        *,
        output_dir: str = "",
        manual_file: str = "",
    ) -> None:
        """把本次 UI 请求的运行参数放进 session，避免不同页面任务互相覆盖。"""
        context = dict(session.get("runtime_context") or {})
        if output_dir:
            context.update(
                output_dir=output_dir,
                shenglong_output_dir=output_dir,
                yongfeng_output_dir=output_dir,
                binxin_output_dir=output_dir,
            )
        if manual_file:
            context["yongfeng_manual_file"] = manual_file
        session["runtime_context"] = context

    def _runtime_value(self, key: str) -> str:
        return str(_RUNTIME_CONTEXT.get().get(key) or "").strip()

    def close(self) -> None:
        """释放本 Agent 持有的网络连接；会话之间不共享有状态客户端。"""
        for resource in (getattr(self, "fetcher", None), getattr(self, "_scrap_client", None), getattr(self, "_shenglong_client", None)):
            if resource is None:
                continue
            http_client = getattr(resource, "_client", None)
            if http_client is not None:
                http_client.close()

    # ------------------------------------------------------------------
    #  主入口
    # ------------------------------------------------------------------
    def chat(
        self,
        user_message: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
        output_dir: str = "",
        manual_file: str = "",
        cancel_event=None,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        处理一条用户消息；运行参数仅在本次上下文中生效。

        Args:
            user_message: 用户输入文本
            session: 会话状态字典，由 Gradio gr.State 管理

        Returns:
            (回复文本, 更新后的 session)
        """
        self._configure_session(
            session, output_dir=output_dir, manual_file=manual_file
        )
        token = _RUNTIME_CONTEXT.set(dict(session["runtime_context"]))
        try:
            if cancel_event is None:
                return self._chat_in_context(user_message, session, on_status)
            with cancellation_scope(cancel_event):
                return self._chat_in_context(user_message, session, on_status)
        except TaskCancelled as exc:
            session["_run_cancelled"] = True
            session.pop("pending_auth", None)
            session.pop("pending_shenglong_download", None)
            session.pop("pending_yongfeng_download", None)
            return str(exc), session
        finally:
            _RUNTIME_CONTEXT.reset(token)

    def _chat_in_context(
        self,
        user_message: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        if reason := action_guard(user_message):
            session.pop("pending_auth", None)
            session.pop("pending_shenglong_download", None)
            session.pop("pending_yongfeng_download", None)
            session.pop("pending_query", None)
            session["vpn_state"] = "unknown"
            return reason, session
        if not self.client:
            return (
                "未配置模型 API Key。请在项目根目录创建 .env，写入：\n"
                "`DEEPSEEK_API_KEY=你的密钥`\n"
                "然后重启程序。",
                session,
            )

        if "messages" not in session:
            session["messages"] = []

        vpn_state = session.get("vpn_state", "unknown")

        if vpn_state == "waiting_code":
            return self._handle_vpn_input(user_message, session, on_status)

        if vpn_state == "waiting_confirm":
            return self._handle_vpn_confirm(user_message, session, on_status)

        if vpn_state in ("waiting_bxsteel_creds", "waiting_yongyou_creds"):
            session["vpn_state"] = "unknown"

        if vpn_state == "waiting_shenglong_dir":
            return self._handle_shenglong_dir(user_message, session, on_status)

        if vpn_state == "waiting_yongfeng_dir":
            return self._handle_yongfeng_dir(user_message, session, on_status)

        return self._process_message(user_message, session, on_status)

    # ------------------------------------------------------------------
    #  VPN 交互处理
    # ------------------------------------------------------------------
    def _handle_vpn_input(
        self,
        user_input: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """处理 VPN 等待验证码阶段的用户输入"""
        stripped = user_input.strip()

        if stripped.isdigit() and len(stripped) == 6:
            success, msg = self.vpn.try_connect(stripped)
            if success:
                session["vpn_state"] = "connected"
                pending = session.pop("pending_query", None)
                if pending:
                    reply, session = self._process_message(
                        pending, session, on_status
                    )
                    return f"VPN 连接成功！\n\n{reply}", session
                return "VPN 连接成功！请问需要查询什么？", session
            else:
                session["vpn_state"] = "waiting_confirm"
                return msg, session

        if self._is_confirm(stripped):
            return self._handle_vpn_confirm(stripped, session, on_status)

        session["vpn_state"] = "unknown"
        session.pop("pending_query", None)
        return self._process_message(user_input, session, on_status)

    def _handle_vpn_confirm(
        self,
        user_input: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """处理用户回复"已连接"的确认"""
        if self._is_confirm(user_input.strip()):
            success, msg = self.vpn.verify_manual_connect()
            if success:
                session["vpn_state"] = "connected"
                pending = session.pop("pending_query", None)
                if pending:
                    reply, session = self._process_message(
                        pending, session, on_status
                    )
                    return f"VPN 已连通！\n\n{reply}", session
                return "VPN 已连通！请问需要查询什么？", session
            else:
                return msg, session

        session["vpn_state"] = "unknown"
        session.pop("pending_query", None)
        return self._process_message(user_input, session, on_status)

    @staticmethod
    def _is_confirm(text: str) -> bool:
        keywords = ["已连接", "连好了", "连接了", "连上了", "ok", "OK", "好了", "done"]
        return any(kw in text for kw in keywords)

    # ------------------------------------------------------------------
    #  统一登录弹窗与凭证续跑
    # ------------------------------------------------------------------
    @staticmethod
    def _set_pending_auth(
        session: Dict[str, Any],
        *,
        systems: List[str],
        tool_name: str,
        tool_args: Dict[str, Any],
        user_message: str,
        reason: str,
        errors: Optional[Dict[str, str]] = None,
    ) -> str:
        prefill: Dict[str, Dict[str, str]] = {}
        for sys_id in systems:
            prefill[sys_id] = {
                "username": credential_store.get_saved_username(sys_id),
                "password": "",
            }
        session["pending_auth"] = {
            "systems": list(systems),
            "tool_name": tool_name,
            "tool_args": dict(tool_args),
            "user_message": user_message,
            "reason": reason,
            "errors": dict(errors or {}),
            "prefill": prefill,
        }
        titles = "、".join(get_spec(s).title for s in systems)
        return f"需要登录【{titles}】，请在弹出的登录窗口中填写账号密码并验证登录。"

    @staticmethod
    def _format_resumed_reply(func_name: str, result: Dict[str, Any]) -> str:
        if not isinstance(result, dict):
            return str(result)
        if result.get("error"):
            return str(result["error"])
        if result.get("weekly_summary_text"):
            summary = str(result["weekly_summary_text"])
            wpath = result.get("weekly_xlsx_path")
            if wpath:
                return f"{summary}\n\n已生成镔鑫各料型统计报表：{wpath}"
            return summary
        if result.get("summary_text"):
            text = str(result["summary_text"])
            xlsx = result.get("xlsx_path")
            if xlsx and str(xlsx) not in text:
                text = f"{text}\n\n报表文件：{xlsx}"
            txt = result.get("txt_path")
            if txt and str(txt) not in text:
                text = f"{text}\n周报：{txt}"
            total_imgs = result.get("total_images")
            if isinstance(total_imgs, int) and total_imgs > 0:
                img_dirs = [
                    str(item.get("dir"))
                    for item in (result.get("downloaded_images") or [])
                    if isinstance(item, dict) and item.get("dir")
                ]
                dir_hint = f"（目录：{'、'.join(img_dirs)}）" if img_dirs else ""
                text = f"{text}\n\n错判渲染图：共下载 {total_imgs} 张{dir_hint}"
            return text
        if result.get("pptx_path"):
            parts = [f"已生成镔鑫废钢汇报页：{result['pptx_path']}"]
            if result.get("note"):
                parts.append(str(result["note"]))
            return "\n\n".join(parts)
        return json.dumps(result, ensure_ascii=False)

    def resume_pending_auth(
        self,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
        *,
        ephemeral_creds: Optional[Dict[str, Tuple[str, str]]] = None,
        cancel_event=None,
    ) -> Tuple[str, Dict[str, Any]]:
        """登录弹窗验证凭证后，自动继续执行被暂停的工具任务。"""
        pending = session.get("pending_auth")
        if not isinstance(pending, dict) or not pending.get("tool_name"):
            session.pop("pending_auth", None)
            return "", session

        func_name = str(pending["tool_name"])
        tool_args = dict(pending.get("tool_args") or {})
        user_message = str(pending.get("user_message") or "")

        with credential_store.temporary_overrides(ephemeral_creds):
            runtime_token = _RUNTIME_CONTEXT.set(
                dict(session.get("runtime_context") or {})
            )
            try:
                if cancel_event is None:
                    return self._resume_pending_auth_in_context(
                        session, on_status, func_name, tool_args, user_message
                    )
                with cancellation_scope(cancel_event):
                    return self._resume_pending_auth_in_context(
                        session, on_status, func_name, tool_args, user_message
                    )
            except TaskCancelled as exc:
                session["_run_cancelled"] = True
                session.pop("pending_auth", None)
                return str(exc), session
            finally:
                _RUNTIME_CONTEXT.reset(runtime_token)

    def _resume_pending_auth_in_context(
        self,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
        func_name: str = "",
        tool_args: Optional[Dict[str, Any]] = None,
        user_message: str = "",
    ) -> Tuple[str, Dict[str, Any]]:
        tool_args = dict(tool_args or {})
        if reason := action_guard(user_message, func_name):
            session.pop("pending_auth", None)
            return reason, session
        req_systems = TOOL_REQUIRED_CREDENTIALS.get(func_name) or []
        still_missing = credential_store.missing_systems(req_systems)
        if still_missing:
            reply = self._set_pending_auth(
                session,
                systems=still_missing,
                tool_name=func_name,
                tool_args=tool_args,
                user_message=user_message,
                reason="尚有系统未完成登录，请补充对应账号密码。",
            )
            return reply, session

        run = (
            run_from_dict(session["current_run"])
            if isinstance(session.get("current_run"), dict)
            else new_run("", "", user_message)
        )

        def emit_status(text: str) -> None:
            if not text:
                return
            append_step(run, text)
            sync_current_run(session, run)
            if on_status:
                on_status(text)

        emit_status(_tool_activity_message(func_name, tool_args) + "，正在执行…")
        check_cancelled()
        started = time.monotonic()
        try:
            result = self._execute_tool_by_name(
                func_name, tool_args, user_message=user_message
            )
        except CredentialAuthError as auth_exc:
            failed_sys = auth_exc.system_id
            credential_store.invalidate_password(failed_sys)
            emit_status(f"{get_spec(failed_sys).title}登录失败，需要更新账号密码…")
            reply = self._set_pending_auth(
                session,
                systems=[failed_sys],
                tool_name=func_name,
                tool_args=tool_args,
                user_message=user_message,
                reason=(
                    f"本地保存的{get_spec(failed_sys).title}密码验证失败"
                    "（可能已过期或已修改），请重新填写并登录。"
                ),
                errors={failed_sys: auth_exc.detail},
            )
            return reply, session

        elapsed = time.monotonic() - started
        result_label = TOOL_ACTIVITY_LABELS.get(func_name, func_name)
        if isinstance(result, dict) and result.get("error"):
            emit_status(f"{result_label}返回异常，用时 {elapsed:.1f} 秒")
        else:
            emit_status(f"{result_label}已完成，用时 {elapsed:.1f} 秒")

        register_artifacts_from_result(run, func_name, result)
        sync_current_run(session, run)
        session.pop("pending_auth", None)

        reply = self._format_resumed_reply(func_name, result)
        if "messages" not in session:
            session["messages"] = []
        session["messages"].append({"role": "assistant", "content": reply})
        return reply, session

    def _sync_scrap_client_creds(self) -> None:
        rec = credential_store.get_effective(SAIDI_BINXIN)
        if rec is None:
            raise CredentialAuthError(
                SAIDI_BINXIN,
                "未配置赛迪废钢系统账号密码，请在登录弹窗中输入。",
            )
        self.scrap_client.sync_credentials(rec.username, rec.password)

    def _sync_shenglong_client_creds(self) -> None:
        rec = credential_store.get_effective(SHENGLONG_SCRAP)
        if rec is None:
            return
        self.shenglong_client.sync_credentials(rec.username, rec.password)

    def _sync_packing_client_creds(self) -> None:
        rec = credential_store.get_effective(YONGFENG_PACKING)
        if rec is None:
            return
        self.fetcher.sync_credentials(rec.username, rec.password)

    def _handle_shenglong_dir(
        self,
        user_input: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        pending = dict(session.get("pending_shenglong_download") or {})
        if not pending:
            session["vpn_state"] = "unknown"
            return self._process_message(user_input, session, on_status)

        output_dir = _parse_save_path(user_input)
        if not output_dir:
            return (
                "还没有识别到本机路径。请按下面格式回复：\n\n"
                "```\n"
                "保存地址：/Users/你的用户名/Desktop/盛隆图像\n"
                "```",
                session,
            )

        yesterday = (date.today() - timedelta(days=1)).isoformat()
        if not pending.get("start_date"):
            pending["start_date"] = yesterday
        if not pending.get("end_date"):
            pending["end_date"] = pending["start_date"]
        pending["output_dir"] = output_dir

        session["vpn_state"] = "unknown"
        session.pop("pending_shenglong_download", None)
        run = _session_run(session, user_input)
        _record_state_run_status(
            session, run, on_status, "已收到保存路径，正在下载盛隆检判原图…"
        )
        try:
            result = self._tool_download_shenglong_images(
                pending.get("start_date", ""),
                pending.get("end_date", ""),
                pending.get("output_dir"),
                pending.get("dates"),
            )
        except CredentialAuthError as auth_exc:
            credential_store.invalidate_password(auth_exc.system_id)
            reply = self._set_pending_auth(
                session,
                systems=[auth_exc.system_id],
                tool_name="download_shenglong_images",
                tool_args=dict(pending),
                user_message=user_input,
                reason=(
                    f"本地保存的{get_spec(auth_exc.system_id).title}密码验证失败"
                    "（可能已过期或已修改），请重新填写并验证登录。"
                ),
                errors={auth_exc.system_id: auth_exc.detail},
            )
            return reply, session
        register_artifacts_from_result(
            run, "download_shenglong_images", result, output_dir=output_dir
        )
        _record_state_run_status(
            session, run, on_status, "盛隆检判原图下载完成，正在整理结果…"
        )
        text = result.get("summary_text", "下载完成")
        session["messages"].append({"role": "assistant", "content": text})
        return text, session

    def _handle_yongfeng_dir(
        self,
        user_input: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        pending = dict(session.get("pending_yongfeng_download") or {})
        if not pending:
            session["vpn_state"] = "unknown"
            return self._process_message(user_input, session, on_status)

        output_dir = _parse_save_path(user_input)
        if not output_dir:
            return (
                "还没有识别到本机路径。请按下面格式回复：\n\n"
                "```\n"
                "保存地址：/Users/你的用户名/Desktop/永锋图像\n"
                "```",
                session,
            )

        yesterday = (date.today() - timedelta(days=1)).isoformat()
        if not pending.get("start_date"):
            pending["start_date"] = yesterday
        if not pending.get("end_date"):
            pending["end_date"] = pending["start_date"]
        pending["output_dir"] = output_dir

        session["vpn_state"] = "unknown"
        session.pop("pending_yongfeng_download", None)
        run = _session_run(session, user_input)
        _record_state_run_status(
            session, run, on_status, "已收到保存路径，正在下载永锋检判原图…"
        )
        try:
            result = self._tool_download_yongfeng_images(
                pending.get("start_date", ""),
                pending.get("end_date", ""),
                pending.get("output_dir"),
                pending.get("dates"),
            )
        except CredentialAuthError as auth_exc:
            credential_store.invalidate_password(auth_exc.system_id)
            reply = self._set_pending_auth(
                session,
                systems=[auth_exc.system_id],
                tool_name="download_yongfeng_images",
                tool_args=dict(pending),
                user_message=user_input,
                reason=(
                    f"本地保存的{get_spec(auth_exc.system_id).title}密码验证失败"
                    "（可能已过期或已修改），请重新填写并验证登录。"
                ),
                errors={auth_exc.system_id: auth_exc.detail},
            )
            return reply, session
        register_artifacts_from_result(
            run, "download_yongfeng_images", result, output_dir=output_dir
        )
        _record_state_run_status(
            session, run, on_status, "永锋检判原图下载完成，正在整理结果…"
        )
        text = result.get("summary_text", "下载完成")
        session["messages"].append({"role": "assistant", "content": text})
        return text, session

    # ------------------------------------------------------------------
    #  核心消息处理：LLM 意图解析 → 工具调用 → 格式化回复
    # ------------------------------------------------------------------
    def _process_message(
        self,
        message: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        messages: List[Dict[str, Any]] = session["messages"]
        messages.append({"role": "user", "content": message})
        run = _session_run(session, message)

        def emit_status(text: str) -> None:
            append_step(run, text)
            sync_current_run(session, run)
            _emit_status(on_status, text)

        emit_status("正在分析指令并选择业务工具…")
        check_cancelled()

        try:
            response = self.client.chat.completions.create(
                model=settings.llm.model,
                messages=[{"role": "system", "content": _build_system_prompt()}]
                + messages[-10:],
                tools=TOOLS,
            )
        except TaskCancelled:
            raise
        except Exception as e:
            logger.error("LLM 调用失败: %s", e)
            messages.pop()
            return f"LLM 调用失败: {e}", session

        choice = response.choices[0]
        assistant_msg = choice.message

        if not assistant_msg.tool_calls:
            reply = assistant_msg.content or ""
            emit_status("已完成分析，正在整理回复…")
            messages.append({"role": "assistant", "content": reply})
            return reply, session

        tool_names = [tc.function.name for tc in assistant_msg.tool_calls]
        # 整批预检先于 VPN、登录和两个直接下载分支，避免部分执行。
        for name in tool_names:
            if reason := action_guard(message, name):
                messages.pop()
                return reason, session
        route_labels = "、".join(
            TOOL_ACTIVITY_LABELS.get(name, name) for name in tool_names
        )
        emit_status(f"已确定处理路径：{route_labels}")
        # 盛隆图像、永锋检判原图/多标签、镔鑫球机、用友图片不走打包带「视觉 API 配置」校验。
        # 永锋检判原图与打包带同属永锋专网，单独走打包带连通性，避免把烧结/打包带接口 TODO 当成前置条件。
        yongfeng_image_tool = any(n == "download_yongfeng_images" for n in tool_names)
        yongfeng_align_tool = any(n == "yongfeng_align_scrap_manual" for n in tool_names)
        any_packing_tool = any(
            not n.startswith("scrap_")
            and not n.startswith("shenglong_")
            and not n.startswith("bxsteel_")
            and not n.startswith("yongyou_")
            and n != "download_shenglong_images"
            and n != "pack_shenglong_multilabel"
            and n != "pack_bxsteel_multilabel"
            and n != "download_yongfeng_images"
            and n != "yongfeng_align_scrap_manual"
            for n in tool_names
        )

        if any_packing_tool or yongfeng_image_tool or yongfeng_align_tool:
            emit_status("正在检查业务系统连接状态…")
            if not self.vpn.check_connectivity():
                emit_status("业务系统尚未连接，正在准备连接提示…")
                session["vpn_state"] = "waiting_code"
                session["pending_query"] = message
                messages.pop()
                return self.vpn.get_connection_prompt(), session
            emit_status("业务系统连接正常")

        if any_packing_tool:
            config_issues = settings.validate()
            api_issues = [i for i in config_issues if "接口" in i]
            if api_issues:
                messages.pop()
                return (
                    "视觉系统 API 尚未配置：\n- "
                    + "\n- ".join(api_issues)
                    + "\n\n请先完成 F12 抓包并填写 config/settings.py 中的 TODO 项。"
                ), session

        messages_before_assistant = len(messages)
        messages.append(self._msg_to_dict(assistant_msg))

        for tool_call in assistant_msg.tool_calls:
            check_cancelled()
            func_name = tool_call.function.name

            if func_name == "download_shenglong_images":
                try:
                    args = json.loads(tool_call.function.arguments)
                except json.JSONDecodeError:
                    args = {}
                missing = credential_store.missing_systems(
                    TOOL_REQUIRED_CREDENTIALS.get(func_name) or []
                )
                if missing:
                    emit_status("需要系统登录，正在打开登录窗口…")
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=missing,
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"执行「{TOOL_ACTIVITY_LABELS.get(func_name, func_name)}」"
                            "需要先登录对应系统，登录成功后将自动保存密码并继续执行。"
                        ),
                    )
                    return reply, session
                dest = str(
                    args.get("output_dir") or self._runtime_value("shenglong_output_dir") or ""
                ).strip()
                if not dest:
                    emit_status("需要补充保存路径，等待用户输入…")
                    session["pending_shenglong_download"] = dict(args)
                    session["vpn_state"] = "waiting_shenglong_dir"
                    del messages[messages_before_assistant:]
                    return (
                        "盛隆检判原图会立刻写到你的电脑上。请先给出保存路径：\n\n"
                        "```\n"
                        "保存地址：/Users/你的用户名/Desktop/盛隆图像\n"
                        "```\n\n"
                        "也可以先在左侧「图像保存路径」框里填好，再重新发送下载指令。",
                        session,
                    )
                args["output_dir"] = dest
                emit_status(_tool_activity_message(func_name, args) + "，正在执行…")
                started = time.monotonic()
                try:
                    result = self._tool_download_shenglong_images(
                        args.get("start_date", ""),
                        args.get("end_date", ""),
                        args.get("output_dir"),
                        args.get("dates"),
                    )
                except CredentialAuthError as auth_exc:
                    credential_store.invalidate_password(auth_exc.system_id)
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=[auth_exc.system_id],
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"本地保存的{get_spec(auth_exc.system_id).title}密码验证失败"
                            "（可能已过期或已修改），请重新填写并验证登录。"
                        ),
                        errors={auth_exc.system_id: auth_exc.detail},
                    )
                    return reply, session
                emit_status(
                    f"盛隆检判原图下载完成，用时 {time.monotonic() - started:.1f} 秒",
                )
                register_artifacts_from_result(
                    run,
                    func_name,
                    result,
                    output_dir=args.get("output_dir"),
                )
                sync_current_run(session, run)
                messages.append(
                    {
                        "role": "tool",
                        "content": json.dumps(result, ensure_ascii=False),
                        "tool_call_id": tool_call.id,
                    }
                )
                continue

            if func_name == "download_yongfeng_images":
                try:
                    args = json.loads(tool_call.function.arguments)
                except json.JSONDecodeError:
                    args = {}
                missing = credential_store.missing_systems(
                    TOOL_REQUIRED_CREDENTIALS.get(func_name) or []
                )
                if missing:
                    emit_status("需要系统登录，正在打开登录窗口…")
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=missing,
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"执行「{TOOL_ACTIVITY_LABELS.get(func_name, func_name)}」"
                            "需要先登录对应系统，登录成功后将自动保存密码并继续执行。"
                        ),
                    )
                    return reply, session
                dest = str(
                    args.get("output_dir")
                    or self._runtime_value("yongfeng_output_dir")
                    or self._runtime_value("output_dir")
                    or ""
                ).strip()
                if not dest:
                    emit_status("需要补充保存路径，等待用户输入…")
                    session["pending_yongfeng_download"] = dict(args)
                    session["vpn_state"] = "waiting_yongfeng_dir"
                    del messages[messages_before_assistant:]
                    return (
                        "永锋检判原图会立刻写到你的电脑上。请先给出保存路径：\n\n"
                        "```\n"
                        "保存地址：/Users/你的用户名/Desktop/永锋图像\n"
                        "```\n\n"
                        "也可以先在左侧「图像保存路径」框里填好，再重新发送下载指令。",
                        session,
                    )
                args["output_dir"] = dest
                emit_status(_tool_activity_message(func_name, args) + "，正在执行…")
                started = time.monotonic()
                try:
                    result = self._tool_download_yongfeng_images(
                        args.get("start_date", ""),
                        args.get("end_date", ""),
                        args.get("output_dir"),
                        args.get("dates"),
                    )
                except CredentialAuthError as auth_exc:
                    credential_store.invalidate_password(auth_exc.system_id)
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=[auth_exc.system_id],
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"本地保存的{get_spec(auth_exc.system_id).title}密码验证失败"
                            "（可能已过期或已修改），请重新填写并验证登录。"
                        ),
                        errors={auth_exc.system_id: auth_exc.detail},
                    )
                    return reply, session
                emit_status(
                    f"永锋检判原图下载完成，用时 {time.monotonic() - started:.1f} 秒",
                )
                register_artifacts_from_result(
                    run,
                    func_name,
                    result,
                    output_dir=args.get("output_dir"),
                )
                sync_current_run(session, run)
                messages.append(
                    {
                        "role": "tool",
                        "content": json.dumps(result, ensure_ascii=False),
                        "tool_call_id": tool_call.id,
                    }
                )
                continue

            try:
                args = json.loads(tool_call.function.arguments)
            except json.JSONDecodeError:
                args = {}
            if func_name == "scrap_export_report":
                args["download_error_images"] = resolve_scrap_download_images(
                    message,
                    args.get("download_error_images"),
                )
                tool_call.function.arguments = json.dumps(
                    args,
                    ensure_ascii=False,
                )
            if func_name == "yongfeng_export_accuracy_report":
                args = _normalize_yongfeng_accuracy_args(args, message)
                tool_call.function.arguments = json.dumps(
                    args,
                    ensure_ascii=False,
                )

            # 统一凭证检查：本地已保存直接执行，缺失则触发前端独立登录弹窗
            req_systems = TOOL_REQUIRED_CREDENTIALS.get(func_name)
            if req_systems:
                missing = credential_store.missing_systems(req_systems)
                if missing:
                    emit_status("需要系统登录，正在打开登录窗口…")
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=missing,
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"执行「{TOOL_ACTIVITY_LABELS.get(func_name, func_name)}」"
                            "需要先登录对应系统，登录成功后将自动保存密码并继续执行。"
                        ),
                    )
                    return reply, session

            emit_status(_tool_activity_message(func_name, args) + "，正在执行…")
            started = time.monotonic()
            try:
                result = self._execute_tool_by_name(
                    func_name, args, user_message=message
                )
            except CredentialAuthError as auth_exc:
                failed_sys = auth_exc.system_id
                credential_store.invalidate_password(failed_sys)
                emit_status(
                    f"{get_spec(failed_sys).title}登录失败，需要更新账号密码…"
                )
                del messages[messages_before_assistant:]
                reply = self._set_pending_auth(
                    session,
                    systems=[failed_sys],
                    tool_name=func_name,
                    tool_args=args,
                    user_message=message,
                    reason=(
                        f"本地保存的{get_spec(failed_sys).title}密码验证失败"
                        "（可能已过期或已修改），请重新填写并验证登录。"
                    ),
                    errors={failed_sys: auth_exc.detail},
                )
                return reply, session

            elapsed = time.monotonic() - started
            result_label = TOOL_ACTIVITY_LABELS.get(func_name, func_name)
            if isinstance(result, dict) and result.get("error"):
                emit_status(f"{result_label}返回异常，用时 {elapsed:.1f} 秒，正在处理…")
            else:
                emit_status(f"{result_label}已完成，用时 {elapsed:.1f} 秒")
            register_artifacts_from_result(run, func_name, result)
            sync_current_run(session, run)
            messages.append(
                {
                    "role": "tool",
                    "content": json.dumps(result, ensure_ascii=False),
                    "tool_call_id": tool_call.id,
                }
            )

        check_cancelled()
        emit_status("工具执行完成，正在汇总结果并生成最终回复…")
        try:
            final = self.client.chat.completions.create(
                model=settings.llm.model,
                messages=[{"role": "system", "content": _build_system_prompt()}]
                + messages[-12:],
                tools=TOOLS,
            )
        except TaskCancelled:
            raise
        except Exception as e:
            logger.error("LLM 二次调用失败: %s", e)
            return f"LLM 调用失败: {e}", session

        reply = final.choices[0].message.content or ""
        messages.append({"role": "assistant", "content": reply})
        return reply, session

    # ------------------------------------------------------------------
    #  工具执行
    # ------------------------------------------------------------------
    def _execute_tool(
        self,
        tool_call: Any,
        *,
        user_message: str = "",
    ) -> Dict[str, Any]:
        func_name = tool_call.function.name
        try:
            args = json.loads(tool_call.function.arguments)
        except json.JSONDecodeError:
            return {"error": f"参数解析失败: {tool_call.function.arguments}"}
        return self._execute_tool_by_name(func_name, args, user_message=user_message)

    def _execute_tool_by_name(
        self,
        func_name: str,
        args: Dict[str, Any],
        *,
        user_message: str = "",
    ) -> Dict[str, Any]:

        if reason := action_guard(user_message, func_name):
            return {"error": reason}
        if func_name == "get_daily_stats":
            return self._tool_get_daily_stats(args.get("date", ""))

        if func_name == "get_date_range_stats":
            return self._tool_get_date_range_stats(
                args.get("start_date", ""), args.get("end_date", "")
            )

        if func_name == "download_abnormal_images":
            return self._tool_download_abnormal_images(args.get("date", ""))

        if func_name == "download_shenglong_images":
            return self._tool_download_shenglong_images(
                start_date=args.get("start_date", ""),
                end_date=args.get("end_date", ""),
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
            )

        if func_name == "pack_shenglong_multilabel":
            return self._tool_pack_shenglong_multilabel(
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
            )

        if func_name == "download_yongfeng_images":
            return self._tool_download_yongfeng_images(
                start_date=args.get("start_date", ""),
                end_date=args.get("end_date", ""),
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
            )

        if func_name == "upload_yongfeng_datasets":
            return self._tool_upload_yongfeng_datasets(
                dates=args.get("dates") or [],
                output_dir=args.get("output_dir") or None,
            )

        if func_name == "yongfeng_align_scrap_manual":
            return self._tool_yongfeng_align_scrap_manual(args)

        # =====================================================
        # 废钢工具分支
        # =====================================================
        if func_name == "scrap_get_daily_summary":
            return self._tool_scrap_daily(args.get("date", ""))

        if func_name == "scrap_get_range_summary":
            return self._tool_scrap_range(
                args.get("start_date", ""), args.get("end_date", "")
            )

        if func_name == "scrap_export_report":
            download_error_images = resolve_scrap_download_images(
                user_message,
                args.get("download_error_images"),
            )
            args["download_error_images"] = download_error_images
            return self._tool_scrap_export(
                args.get("start_date", ""),
                args.get("end_date", ""),
                download_error_images,
            )

        if func_name == "scrap_export_ppt":
            return self._tool_scrap_export_ppt(
                args.get("start_date", ""),
                args.get("end_date", ""),
            )

        if func_name == "scrap_weekly_type_stats":
            return self._tool_scrap_weekly_type(
                args.get("start_date", ""),
                args.get("end_date", ""),
            )

        if func_name == "scrap_inlet_outlet":
            result = self._tool_scrap_inlet_outlet(
                args.get("start_date", ""),
                args.get("end_date", ""),
            )
            return self._attach_binxin_scrap_upload_note(result, user_message)

        # =====================================================
        # 盛隆废钢工具分支
        # =====================================================
        if func_name == "shenglong_get_daily_summary":
            return self._tool_shenglong_daily(args.get("date", ""))

        if func_name == "shenglong_get_range_summary":
            return self._tool_shenglong_range(
                args.get("start_date", ""), args.get("end_date", "")
            )

        if func_name == "shenglong_export_report":
            return self._tool_shenglong_export(
                args.get("start_date", ""),
                args.get("end_date", ""),
                prev_start_date=args.get("prev_start_date") or None,
                prev_end_date=args.get("prev_end_date") or None,
            )

        if func_name == "shenglong_export_master_report":
            return self._tool_shenglong_export_master(
                args.get("cycles") or []
            )

        if func_name == "shenglong_export_heavy_master_report":
            return self._tool_shenglong_export_master(
                args.get("cycles") or [],
                heavy_normalized=True,
            )

        if func_name == "yongfeng_export_accuracy_report":
            return self._tool_yongfeng_export_accuracy_report(args, user_message=user_message)

        if func_name == "yongfeng_export_report":
            return self._tool_yongfeng_export_report(args, user_message=user_message)

        if func_name == "bxsteel_download_images":
            return self._tool_bxsteel_download_images(
                args.get("start_date", ""),
                args.get("end_date", ""),
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
            )

        if func_name == "pack_bxsteel_multilabel":
            return self._tool_pack_bxsteel_multilabel(
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
                merge_dates=bool(args.get("merge_dates")),
            )

        if func_name == "yongyou_download_images":
            return self._tool_yongyou_download_images(
                args.get("start_date", ""),
                args.get("end_date", ""),
                output_dir=args.get("output_dir") or None,
            )

        return {"error": f"未知工具: {func_name}"}

    def _tool_get_daily_stats(self, date_str: str) -> Dict[str, Any]:
        self._sync_packing_client_creds()
        try:
            stats = self.fetcher.get_daily_stats(date_str)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("获取统计数据失败: %s", e)
            return {"error": f"数据获取失败: {e}"}

        if stats is None:
            return {"error": f"{date_str} 暂无数据"}

        return {
            "date": stats.date,
            "total": stats.total,
            "normal": stats.normal,
            "abnormal": stats.abnormal,
            "unrecognized": stats.unrecognized,
            "over_5_strips": stats.over_5_strips,
            "abnormal_diff_1": stats.abnormal_diff_1,
            "abnormal_diff_gt1": stats.abnormal_diff_gt1,
        }

    def _tool_get_date_range_stats(
        self, start_date: str, end_date: str
    ) -> Any:
        self._sync_packing_client_creds()
        try:
            stats_list = self.fetcher.get_date_range_stats(start_date, end_date)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("获取日期范围统计失败: %s", e)
            return {"error": f"数据获取失败: {e}"}

        results = []
        for stats in stats_list:
            if stats is None:
                continue
            results.append(
                {
                    "date": stats.date,
                    "total": stats.total,
                    "normal": stats.normal,
                    "abnormal": stats.abnormal,
                    "unrecognized": stats.unrecognized,
                    "over_5_strips": stats.over_5_strips,
                    "abnormal_diff_1": stats.abnormal_diff_1,
                    "abnormal_diff_gt1": stats.abnormal_diff_gt1,
                }
            )

        if not results:
            return {"error": f"{start_date} 至 {end_date} 暂无数据"}
        return results

    def _tool_download_abnormal_images(self, date_str: str) -> Dict[str, Any]:
        self._sync_packing_client_creds()
        try:
            result = self.fetcher.download_abnormal_images(date_str)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("下载异常图片失败: %s", e)
            return {"error": f"下载失败: {e}"}
        if isinstance(result, dict) and result.get("path") and not result.get("output_dir"):
            result = dict(result)
            result["output_dir"] = result["path"]
        return result

    # ------------------------------------------------------------------
    #  废钢工具实现
    # ------------------------------------------------------------------
    def _tool_scrap_daily(self, date_str: str) -> Dict[str, Any]:
        self._sync_scrap_client_creds()
        try:
            stats = self.scrap_client.build_daily_stats(date_str)
        except (CredentialAuthError, TaskCancelled):
            raise
        except ScrapAuthError as e:
            raise CredentialAuthError(SAIDI_BINXIN, str(e)) from e
        except Exception as e:
            logger.error("废钢日统计失败 %s: %s", date_str, e)
            return {"error": f"废钢数据获取失败: {e}"}
        cfg = settings.scrap
        return {
            "date": stats.date,
            "total_trucks": stats.total_trucks,
            "eligible_trucks": stats.eligible_trucks,
            "main_same_count": stats.main_same_count,
            "accuracy_rate_pct": stats.accuracy_rate,
            "avg_error_rate_pct": stats.avg_error_rate,
            "avg_weight_diff_kg": stats.avg_weight_diff,
            "avg_weight_ratio": stats.avg_weight_ratio,
            "summary_text": stats.summary_text(
                target_accuracy=cfg.target_accuracy,
                target_avg_error_rate=cfg.target_avg_error_rate,
                target_weight_diff_kg=cfg.target_weight_diff_kg,
                target_weight_ratio_lower=cfg.target_weight_ratio_lower,
                target_weight_ratio_upper=cfg.target_weight_ratio_upper,
            ),
        }

    def _tool_scrap_range(
        self, start_date: str, end_date: str
    ) -> Dict[str, Any]:
        self._sync_scrap_client_creds()
        try:
            stats_list = self.scrap_client.build_range_stats(start_date, end_date)
        except (CredentialAuthError, TaskCancelled):
            raise
        except ScrapAuthError as e:
            raise CredentialAuthError(SAIDI_BINXIN, str(e)) from e
        except Exception as e:
            logger.error("废钢范围统计失败 %s~%s: %s", start_date, end_date, e)
            return {"error": f"废钢数据获取失败: {e}"}

        cfg = settings.scrap
        daily = []
        summary_blocks: List[str] = []
        for stats in stats_list:
            text = stats.summary_text(
                target_accuracy=cfg.target_accuracy,
                target_avg_error_rate=cfg.target_avg_error_rate,
                target_weight_diff_kg=cfg.target_weight_diff_kg,
                target_weight_ratio_lower=cfg.target_weight_ratio_lower,
                target_weight_ratio_upper=cfg.target_weight_ratio_upper,
            )
            summary_blocks.append(text)
            daily.append(
                {
                    "date": stats.date,
                    "total_trucks": stats.total_trucks,
                    "eligible_trucks": stats.eligible_trucks,
                    "main_same_count": stats.main_same_count,
                    "accuracy_rate_pct": stats.accuracy_rate,
                    "avg_error_rate_pct": stats.avg_error_rate,
                    "avg_weight_diff_kg": stats.avg_weight_diff,
                    "avg_weight_ratio": stats.avg_weight_ratio,
                }
            )
        return {
            "start_date": start_date,
            "end_date": end_date,
            "daily": daily,
            "summary_text": "\n\n---\n\n".join(summary_blocks),
        }

    def _tool_scrap_export(
        self, start_date: str, end_date: str, download_error_images: bool
    ) -> Dict[str, Any]:
        from agent.scrap.excel_writer import write_stats_xlsx

        self._sync_scrap_client_creds()
        try:
            stats_list = self.scrap_client.build_range_stats(start_date, end_date)
        except (CredentialAuthError, TaskCancelled):
            raise
        except ScrapAuthError as e:
            raise CredentialAuthError(SAIDI_BINXIN, str(e)) from e
        except Exception as e:
            logger.error("废钢导出取数失败: %s", e)
            return {"error": f"废钢数据获取失败: {e}"}

        if start_date == end_date:
            out_root = Path("downloads/scrap") / start_date
            xlsx_name = f"赛迪废钢判级_{start_date}.xlsx"
        else:
            out_root = Path("downloads/scrap") / f"{start_date}_{end_date}"
            xlsx_name = f"赛迪废钢判级_{start_date}_{end_date}.xlsx"
        out_root.mkdir(parents=True, exist_ok=True)
        xlsx_path = out_root / xlsx_name
        try:
            write_stats_xlsx(stats_list, xlsx_path)
        except Exception as e:
            logger.error("xlsx 生成失败: %s", e)
            return {"error": f"报表生成失败: {e}"}

        image_report = []
        total_imgs = 0
        if download_error_images:
            for stats in stats_list:
                day_dir = out_root / stats.date
                day_downloaded: List[str] = []
                for truck in stats.trucks:
                    if truck.main_same is False and truck.error_render_images:
                        for i, url in enumerate(truck.error_render_images, start=1):
                            suffix = Path(url.split("?")[0]).suffix or ".jpg"
                            fname = (
                                f"{truck.car_number}_工位{truck.station_number}"
                                f"_{i}{suffix}"
                            )
                            fpath = day_dir / fname
                            ok = self.scrap_client.download_image(url, fpath)
                            if ok:
                                day_downloaded.append(str(fpath))
                                total_imgs += 1
                image_report.append(
                    {
                        "date": stats.date,
                        "count": len(day_downloaded),
                        "dir": str(day_dir) if day_downloaded else "",
                    }
                )

        cfg = settings.scrap
        summary_blocks = [
            s.summary_text(
                target_accuracy=cfg.target_accuracy,
                target_avg_error_rate=cfg.target_avg_error_rate,
                target_weight_diff_kg=cfg.target_weight_diff_kg,
                target_weight_ratio_lower=cfg.target_weight_ratio_lower,
                target_weight_ratio_upper=cfg.target_weight_ratio_upper,
            )
            for s in stats_list
        ]

        return {
            "xlsx_path": str(xlsx_path),
            "output_dir": str(out_root),
            "downloaded_images": image_report,
            "total_images": total_imgs,
            "summary_text": "\n\n---\n\n".join(summary_blocks),
        }

    def _tool_scrap_export_ppt(
        self, start_date: str, end_date: str
    ) -> Dict[str, Any]:
        """镔鑫专用：生成单页 PPT 汇报页（自研 builder，含主料识别率趋势 +
        目标线 + KPI 卡 + 错判 Top5 + 改进建议；fallback 同事 skill）。
        """
        from agent.scrap.ppt_writer import PPTGenerationError, write_stats_pptx

        self._sync_scrap_client_creds()
        try:
            stats_list = self.scrap_client.build_range_stats(start_date, end_date)
        except (CredentialAuthError, TaskCancelled):
            raise
        except ScrapAuthError as e:
            raise CredentialAuthError(SAIDI_BINXIN, str(e)) from e
        except Exception as e:
            logger.error("镔鑫 PPT 取数失败: %s", e)
            return {"error": f"镔鑫废钢数据获取失败: {e}"}

        if start_date == end_date:
            out_root = Path("downloads/scrap") / start_date
            pptx_name = f"镔鑫废钢汇报_{start_date}.pptx"
        else:
            out_root = Path("downloads/scrap") / f"{start_date}_{end_date}"
            pptx_name = f"镔鑫废钢汇报_{start_date}_{end_date}.pptx"
        out_root.mkdir(parents=True, exist_ok=True)
        pptx_path = out_root / pptx_name

        cfg = settings.scrap
        try:
            write_stats_pptx(
                stats_list,
                pptx_path,
                start_date=start_date,
                end_date=end_date,
                target_pct=cfg.target_accuracy * 100.0,
                source_label="镔鑫废钢检判系统（赛迪 AI vs 人工质检）",
            )
        except PPTGenerationError as e:
            logger.error("PPT 生成失败: %s", e)
            return {"error": f"PPT 生成失败: {e}"}
        except Exception as e:
            logger.exception("PPT 生成意外异常")
            return {"error": f"PPT 生成异常: {e}"}

        eligible_days = sum(1 for s in stats_list if s.eligible_trucks > 0)
        total_eligible = sum(s.eligible_trucks for s in stats_list)
        total_correct = sum(s.main_same_count for s in stats_list)
        overall_acc = (
            (total_correct / total_eligible * 100.0) if total_eligible > 0 else None
        )
        return {
            "site": "镔鑫钢铁",
            "pptx_path": str(pptx_path),
            "date_range": (
                start_date if start_date == end_date else f"{start_date} ～ {end_date}"
            ),
            "days_with_data": eligible_days,
            "total_eligible_trucks": total_eligible,
            "overall_accuracy_pct": overall_acc,
            "metric": "主料识别率",
            "note": (
                "已生成单页 PowerPoint 趋势图，含可编辑图表 + 任务判断 / 图表结构 / "
                "关键观察 / 使用建议四个文字面板。直接打开 .pptx 文件即可演示。"
            ),
        }

    def _tool_scrap_weekly_type(self, start_date: str, end_date: str) -> Dict[str, Any]:
        from agent.scrap.calculator import calc_weekly_type_stats
        from agent.scrap.excel_writer import write_weekly_type_xlsx

        self._sync_scrap_client_creds()
        try:
            stats_list = self.scrap_client.build_range_stats(start_date, end_date)
        except (CredentialAuthError, TaskCancelled):
            raise
        except ScrapAuthError as e:
            raise CredentialAuthError(SAIDI_BINXIN, str(e)) from e
        except Exception as e:
            logger.error("废钢周报料型统计取数失败: %s", e)
            return {"error": f"废钢数据获取失败: {e}"}

        all_trucks = []
        for day in stats_list:
            all_trucks.extend(day.trucks)

        saidi_report = calc_weekly_type_stats(
            all_trucks, start_date, end_date, source_filter=1,
        )

        summary = _build_weekly_summary(saidi_report, start_date, end_date)

        if start_date == end_date:
            out_root = Path("downloads/scrap") / start_date
            weekly_xlsx_name = f"镔鑫料型统计_{start_date}.xlsx"
        else:
            out_root = Path("downloads/scrap") / f"{start_date}_{end_date}"
            weekly_xlsx_name = f"镔鑫料型统计_{start_date}_{end_date}.xlsx"
        out_root.mkdir(parents=True, exist_ok=True)
        weekly_xlsx_path = out_root / weekly_xlsx_name
        try:
            write_weekly_type_xlsx(saidi_report, weekly_xlsx_path)
        except Exception as e:
            logger.exception("镔鑫周度料型统计 xlsx 生成失败")
            return {"error": f"料型统计报表生成失败: {e}"}

        logger.info(
            "[镔鑫周度料型] %s~%s 赛迪 %d车 准确率 %.2f%%",
            start_date, end_date,
            saidi_report.no_exclude_truck_count,
            saidi_report.no_exclude_main_same_pct or 0,
        )

        return {
            "site": "镔鑫钢铁",
            "weekly_xlsx_path": str(weekly_xlsx_path),
            "date_range": (
                start_date if start_date == end_date else f"{start_date} ～ {end_date}"
            ),
            "weekly_summary_text": summary,
        }

    def _tool_scrap_inlet_outlet(
        self,
        start_date: str,
        end_date: str,
        username: str = "",
        password: str = "",
        saidi_employee_id: str = "",
        saidi_password: str = "",
    ) -> Dict[str, Any]:
        from agent.scrap.client import ScrapClient
        from agent.scrap.inlet_outlet import (
            build_tables,
            source_from_truck,
            summary_text,
            write_workbook,
        )
        from agent.scrap.weekly_txt import write_weekly_txt
        from agent.yongyou.auth import YongyouAuthError
        from agent.yongyou.grade_lookup import attach_yongyou, collect_grade_hits

        start = (start_date or "").strip()
        end = (end_date or "").strip() or start
        if not start:
            return {"error": "请给出开始日期，格式 YYYY-MM-DD"}
        try:
            if date.fromisoformat(end) < date.fromisoformat(start):
                return {"error": f"结束日期 {end} 不能早于开始日期 {start}"}
        except ValueError:
            return {"error": f"日期格式错误，请使用 YYYY-MM-DD（当前：{start} ~ {end}）"}

        saidi_rec = credential_store.get_effective(SAIDI_BINXIN)
        use_id = (saidi_employee_id or "").strip() or (saidi_rec.username if saidi_rec else "")
        use_pw = (saidi_password or "").strip() or (saidi_rec.password if saidi_rec else "")
        if not use_id or not use_pw:
            raise CredentialAuthError(
                SAIDI_BINXIN,
                "未配置赛迪废钢系统账号密码，请在登录弹窗中输入。",
            )

        yy_rec = credential_store.get_effective(YONGYOU_BINXIN)
        yy_user = (username or "").strip() or (yy_rec.username if yy_rec else "")
        yy_pass = (password or "").strip() or (yy_rec.password if yy_rec else "")
        if not yy_user or not yy_pass:
            raise CredentialAuthError(
                YONGYOU_BINXIN,
                "未配置用友智能判级系统账号密码，请在登录弹窗中输入。",
            )

        owned_client = ScrapClient(employee_id=use_id, password=use_pw)
        try:
            stats_list = owned_client.build_range_stats(start, end)
        except (CredentialAuthError, TaskCancelled):
            raise
        except ScrapAuthError as exc:
            raise CredentialAuthError(SAIDI_BINXIN, str(exc)) from exc
        except Exception as exc:
            logger.error("废钢检判统计表取数失败: %s", exc)
            return {"error": f"赛迪废钢数据获取失败: {exc}"}
        finally:
            owned_client.close()

        sources = [
            source_from_truck(truck)
            for day in stats_list
            for truck in day.trucks
        ]
        if not sources:
            return {"error": f"{start} ~ {end} 没有赛迪检判车次"}

        check_cancelled()
        notes: list[str] = []
        blocked_reason = ""
        try:
            failed_days: list[str] = []
            hits = collect_grade_hits(yy_user, yy_pass, start, end, failed_days=failed_days)
            if failed_days:
                blocked_reason = "用友部分日期取数失败，已保存本地统计表与周报，暂停自动上传以免写入残缺数据。"
                notes.append(
                    f"用友取数失败日期：{'、'.join(failed_days)}。"
                    "当前用友指标仅基于成功获取并匹配的车辆计算。"
                )
            if hits:
                notes.extend(attach_yongyou(sources, hits))
            else:
                notes.append(
                    f"用友已登录，但 {start}～{end} 未取到任何车次，用友列留空。"
                )
        except (CredentialAuthError, TaskCancelled):
            raise
        except YongyouAuthError as exc:
            raise CredentialAuthError(YONGYOU_BINXIN, str(exc)) from exc
        except Exception as exc:
            logger.exception("用友料型查询失败")
            blocked_reason = "用友取数失败，已保存本地统计表与周报，暂停自动上传以免写入残缺数据。"
            notes.append(f"用友查询失败：{exc}。用友列留空。")

        built = build_tables(sources, start_date=start, end_date=end)
        if start == end:
            out_root = Path("downloads/scrap") / start
            filename = f"镔鑫料型_inlet_outlet_{start}.xlsx"
        else:
            out_root = Path("downloads/scrap") / f"{start}_{end}"
            filename = f"镔鑫料型_inlet_outlet_{start}_{end}.xlsx"
        import hashlib
        from uuid import uuid4

        path = out_root / filename
        out_root.mkdir(parents=True, exist_ok=True)
        tmp_xlsx = out_root / f".{filename}.{uuid4().hex}.tmp.xlsx"
        xlsx_sha256 = ""
        try:
            saved_tmp = write_workbook(built, tmp_xlsx)
            if saved_tmp.is_file():
                xlsx_sha256 = hashlib.sha256(saved_tmp.read_bytes()).hexdigest()
                try:
                    saved_tmp.replace(path)
                except PermissionError:
                    path = path.with_name(f"{path.stem}_新{path.suffix}")
                    saved_tmp.replace(path)
            else:
                path = write_workbook(built, path)
        except Exception as exc:
            logger.exception("废钢检判统计表写入失败")
            return {"error": f"统计表生成失败: {exc}"}
        finally:
            tmp_xlsx.unlink(missing_ok=True)

        txt_path = out_root / "周报.txt"
        tmp_txt = out_root / f".周报.{uuid4().hex}.tmp.txt"
        txt_sha256 = ""
        try:
            write_weekly_txt(sources, start, end, tmp_txt)
            if tmp_txt.is_file():
                txt_sha256 = hashlib.sha256(tmp_txt.read_bytes()).hexdigest()
                try:
                    tmp_txt.replace(txt_path)
                except PermissionError:
                    txt_path = out_root / "周报_新.txt"
                    tmp_txt.replace(txt_path)
            else:
                write_weekly_txt(sources, start, end, txt_path)
        except Exception as exc:
            logger.exception("周报 txt 写入失败")
            return {"error": f"周报生成失败: {exc}"}
        finally:
            tmp_txt.unlink(missing_ok=True)
        built.notes = notes
        text = summary_text(built, path, weekly_txt_path=txt_path)
        return {
            "site": "镔鑫钢铁",
            "start_date": start,
            "end_date": end,
            **({"upload_blocked_reason": blocked_reason} if blocked_reason else {}),
            "xlsx_path": str(path),
            "txt_path": str(txt_path),
            **({"xlsx_sha256": xlsx_sha256} if xlsx_sha256 else {}),
            **({"txt_sha256": txt_sha256} if txt_sha256 else {}),
            "output_dir": str(out_root),
            "summary_text": text,
            "date_range": start if start == end else f"{start} ～ {end}",
            "inlet_trucks": len(built.inlet_rows),
            "dropped_medium": built.dropped_medium,
            "dropped_misc": built.dropped_misc,
        }

    # ------------------------------------------------------------------
    #  盛隆废钢工具实现
    # ------------------------------------------------------------------
    def _tool_shenglong_daily(self, date_str: str) -> Dict[str, Any]:
        self._sync_shenglong_client_creds()
        try:
            stats = self.shenglong_client.build_daily_stats(date_str)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("盛隆废钢日统计失败 %s: %s", date_str, e)
            return {"error": f"盛隆废钢数据获取失败: {e}"}
        cfg = settings.shenglong
        return {
            "site": "盛隆钢铁",
            "date": stats.date,
            "total_trucks": stats.total_trucks,
            "judgable_trucks": stats.judgable_trucks,
            "main_same_count": stats.main_same_count,
            "recognition_rate_pct": stats.recognition_rate,
            "deduction_evaluable": stats.deduction_evaluable,
            "deduction_compliant_count": stats.deduction_compliant_count,
            "deduction_compliance_rate_pct": stats.deduction_compliance_rate,
            "summary_text": stats.summary_text(
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
            ),
        }

    def _tool_shenglong_range(
        self, start_date: str, end_date: str
    ) -> Dict[str, Any]:
        self._sync_shenglong_client_creds()
        try:
            stats_list = self.shenglong_client.build_range_stats(
                start_date, end_date
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error(
                "盛隆废钢范围统计失败 %s~%s: %s", start_date, end_date, e
            )
            return {"error": f"盛隆废钢数据获取失败: {e}"}

        cfg = settings.shenglong
        daily: List[Dict[str, Any]] = []
        summary_blocks: List[str] = []
        for stats in stats_list:
            text = stats.summary_text(
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
            )
            summary_blocks.append(text)
            daily.append(
                {
                    "date": stats.date,
                    "total_trucks": stats.total_trucks,
                    "judgable_trucks": stats.judgable_trucks,
                    "main_same_count": stats.main_same_count,
                    "recognition_rate_pct": stats.recognition_rate,
                    "deduction_evaluable": stats.deduction_evaluable,
                    "deduction_compliant_count": stats.deduction_compliant_count,
                    "deduction_compliance_rate_pct": stats.deduction_compliance_rate,
                }
            )
        return {
            "site": "盛隆钢铁",
            "start_date": start_date,
            "end_date": end_date,
            "daily": daily,
            "summary_text": "\n\n---\n\n".join(summary_blocks),
        }

    def _tool_shenglong_export(
        self,
        start_date: str,
        end_date: str,
        prev_start_date: Optional[str] = None,
        prev_end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """盛隆废钢导出 xlsx。可选传入上周期日期范围，用于在 Sheet1 写入"环比"。

        Args:
            start_date / end_date: 本周期日期范围
            prev_start_date / prev_end_date: 上周期范围；同时给出才生效
        """
        from agent.shenglong.calculator import aggregate_period
        from agent.shenglong.excel_writer import write_stats_xlsx

        self._sync_shenglong_client_creds()
        try:
            stats_list = self.shenglong_client.build_range_stats(
                start_date, end_date
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("盛隆废钢导出取数失败: %s", e)
            return {"error": f"盛隆废钢数据获取失败: {e}"}

        if start_date == end_date:
            out_root = Path("downloads/shenglong") / start_date
            xlsx_name = f"盛隆赛迪废钢判级_{start_date}.xlsx"
        else:
            out_root = Path("downloads/shenglong") / f"{start_date}_{end_date}"
            xlsx_name = f"盛隆赛迪废钢判级_{start_date}_{end_date}.xlsx"
        out_root.mkdir(parents=True, exist_ok=True)
        xlsx_path = out_root / xlsx_name

        cfg = settings.shenglong
        period = aggregate_period(stats_list, start_date, end_date)

        # 上周期对比：如果提供，再取一次数算上周期识别率/扣重符合率，挂到 period 上
        if prev_start_date and prev_end_date:
            try:
                prev_stats_list = self.shenglong_client.build_range_stats(
                    prev_start_date, prev_end_date
                )
                prev_period = aggregate_period(
                    prev_stats_list, prev_start_date, prev_end_date
                )
                pr = prev_period.recognition_rate_pct
                pc = prev_period.deduction_compliance_rate_pct
                period.prev_recognition_rate = (
                    pr / 100.0 if pr is not None else None
                )
                period.prev_deduction_compliance_rate = (
                    pc / 100.0 if pc is not None else None
                )
                period.prev_cycle_label = (
                    f"{prev_start_date} ~ {prev_end_date}"
                )
                logger.info(
                    "盛隆环比：本周期 R=%.2f%% / 扣重=%.2f%%；上周期 R=%s / 扣重=%s",
                    period.recognition_rate_pct or 0,
                    period.deduction_compliance_rate_pct or 0,
                    f"{pr:.2f}%" if pr is not None else "N/A",
                    f"{pc:.2f}%" if pc is not None else "N/A",
                )
            except (CredentialAuthError, TaskCancelled):
                raise
            except Exception as e:
                logger.warning("上周期对比数据获取失败（仅影响 F/G 列）: %s", e)

        try:
            write_stats_xlsx(
                stats_list,
                xlsx_path,
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
                period_summary=period,
            )
        except Exception as e:
            logger.error("盛隆 xlsx 生成失败: %s", e)
            return {"error": f"盛隆报表生成失败: {e}"}

        summary_blocks = [
            s.summary_text(
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
            )
            for s in stats_list
        ]
        return {
            "site": "盛隆钢铁",
            "xlsx_path": str(xlsx_path),
            "note": (
                "已生成三 sheet 报表：Sheet1「统计周期概括」(识别准确率 + 扣杂符合率 + "
                "价格差异分布) / Sheet2「累计统计」(总览 + Tol 合计) / "
                "Sheet3「检判统计详情」(单车明细)。试运行阶段未下载错判图像。"
            ),
            "period": {
                "cycle_label": period.cycle_label,
                "judgable_trucks": period.judgable_trucks,
                "main_name_match_count": period.main_name_match_count,
                "main_within_10pct_count": period.main_within_10pct_count,
                "recognition_rate_pct": period.recognition_rate_pct,
                "deduction_compliant_count": period.deduction_compliant_count,
                "deduction_evaluable": period.deduction_evaluable,
                "deduction_compliance_rate_pct": period.deduction_compliance_rate_pct,
                "price_diff_lt30": period.price_diff_lt30,
                "price_diff_30_50": period.price_diff_30_50,
                "price_diff_50_100": period.price_diff_50_100,
                "price_diff_gt100": period.price_diff_gt100,
            },
            "summary_text": "\n\n---\n\n".join(summary_blocks),
        }

    def _tool_shenglong_export_master(
        self,
        cycles_input: List[Dict[str, Any]],
        *,
        heavy_normalized: bool = False,
    ) -> Dict[str, Any]:
        """盛隆废钢多周期主表：把多个周期累积到一个 xlsx。

        Args:
            cycles_input: 统计周期列表。推荐结构：
                [{ranges:[{start_date,end_date}, ...]}, ...]
                每个 cycle 就是 Excel 中的一个统计周期；只有显式合并时
                一个 cycle.ranges 才会包含多个日期段。

        Sheet1 多个 14 行块依次往下；Sheet2 是累计统计；Sheet3 每个有效周期一段；
        环比自动链；累计准确率/符合率从首期累计到当期。
        """
        from agent.shenglong.calculator import (
            aggregate_period,
            aggregate_period_heavy_normalized,
            to_heavy_normalized_view,
        )
        aggregate_func = (
            aggregate_period_heavy_normalized if heavy_normalized else aggregate_period
        )
        metric_label = "重废1/2/3归一化准确率" if heavy_normalized else "主料识别准确率"

        if not cycles_input:
            return {"error": "cycles 为空，至少需要 1 个周期"}

        self._sync_shenglong_client_creds()

        # ---- 1. 解析 effective cycles ----
        # 新结构：cycles=[{ranges:[{start_date,end_date}, ...]}, ...]
        # 旧结构：cycles=[{start_date,end_date,merge_with_next?}, ...]
        # 为避免 LLM 误传 merge_with_next 导致相邻周期被错误合并，旧结构一律按独立周期处理。
        groups: List[List[Dict[str, str]]] = []
        for c in cycles_input:
            ranges = c.get("ranges")
            if isinstance(ranges, list) and ranges:
                group: List[Dict[str, str]] = []
                for r in ranges:
                    if not isinstance(r, dict):
                        return {"error": f"周期 ranges 参数非法：{c}"}
                    sd = str(r.get("start_date") or "")
                    ed = str(r.get("end_date") or "")
                    if not sd or not ed:
                        return {"error": f"周期参数不完整：{c}"}
                    group.append({"start_date": sd, "end_date": ed})
                groups.append(group)
                continue

            # 兼容旧输入，但不再支持通过 merge_with_next 合并，防止误合并。
            sd = str(c.get("start_date") or "")
            ed = str(c.get("end_date") or "")
            if not sd or not ed:
                return {"error": f"周期参数不完整：{c}"}
            groups.append([{"start_date": sd, "end_date": ed}])

        # ---- 2. 每组取数 → 合并 stats_list（按日期去重）→ 算 period ----
        cycles_data = []
        for group in groups:
            merged_by_date: Dict[str, Any] = {}
            for seg in group:
                sd = seg["start_date"]
                ed = seg["end_date"]
                try:
                    stats_list = self.shenglong_client.build_range_stats(sd, ed)
                except (CredentialAuthError, TaskCancelled):
                    raise
                except Exception as e:
                    logger.error("盛隆主表取数失败 %s~%s: %s", sd, ed, e)
                    return {"error": f"段 {sd}~{ed} 数据获取失败: {e}"}
                for day in stats_list:
                    # 同一日期重复出现取后者（理论上不会重复，因为段不应重叠）
                    merged_by_date[day.date] = day

            merged_stats = [merged_by_date[d] for d in sorted(merged_by_date)]
            group_start = group[0]["start_date"]
            group_end = group[-1]["end_date"]
            period = aggregate_func(merged_stats, group_start, group_end)
            report_stats = (
                to_heavy_normalized_view(merged_stats)
                if heavy_normalized
                else merged_stats
            )

            # 多段合并时改写 cycle_label 标明组合关系
            if len(group) > 1:
                seg_labels = " + ".join(
                    f"{s['start_date']}~{s['end_date']}" for s in group
                )
                period.cycle_label = (
                    f"{group_start.replace('-', '.')} 至 {group_end.replace('-', '.')}"
                    f"（合并：{seg_labels}）"
                )
            cycles_data.append((report_stats, period))

        # ---- 3. 写主表 ----
        first_start = groups[0][0]["start_date"]
        last_end = groups[-1][-1]["end_date"]
        out_root = Path("downloads/shenglong/master")
        out_root.mkdir(parents=True, exist_ok=True)
        suffix = "_重废归一化" if heavy_normalized else ""
        xlsx_name = f"盛隆赛迪废钢判级_主表{suffix}_{first_start}_{last_end}.xlsx"
        xlsx_path = out_root / xlsx_name

        cfg = settings.shenglong
        try:
            from agent.shenglong.excel_writer import write_master_xlsx
            write_master_xlsx(
                cycles_data,
                xlsx_path,
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
            )
        except Exception as e:
            logger.exception("盛隆主表生成失败")
            return {"error": f"盛隆主表生成失败: {e}"}

        # ---- 4. 拼回包：每周期关键指标（含累计指标）----
        cycle_briefs = []
        for _stats_list, period in cycles_data:
            cycle_briefs.append({
                "cycle_label": period.cycle_label,
                "metric_label": metric_label,
                "judgable_trucks": period.judgable_trucks,
                "main_within_10pct_count": period.main_within_10pct_count,
                "recognition_rate_pct": period.recognition_rate_pct,
                "deduction_compliant_count": period.deduction_compliant_count,
                "deduction_evaluable": period.deduction_evaluable,
                "deduction_compliance_rate_pct": period.deduction_compliance_rate_pct,
      
                "prev_recognition_rate": period.prev_recognition_rate,
                "prev_deduction_compliance_rate": period.prev_deduction_compliance_rate,
                "cumulative_recognition_rate": period.cumulative_recognition_rate,
                "cumulative_deduction_compliance_rate": period.cumulative_deduction_compliance_rate,
            })

        merged_count = sum(1 for g in groups if len(g) > 1)
        merge_hint = (
            f"，其中 {merged_count} 个周期由多段日期合并而成"
            if merged_count else ""
        )
        return {
            "site": "盛隆钢铁",
            "xlsx_path": str(xlsx_path),
            "cycle_count": len(cycles_data),
            "metric_label": metric_label,
            "cycles": cycle_briefs,
            "note": (
                f"主表共 {len(cycles_data)} 个统计周期{merge_hint}，识别准确率按「{metric_label}」计算。"
                "表格第 1 页：每个周期的准确率，以及从第 1 期累计到当期的准确率；"
                "第 2 页：所有周期合起来的总览；第 3 页：各周期明细。"
            ),
        }

    def _tool_output_dir(self, output_dir: Optional[str], site: str) -> str:
        explicit = str(output_dir or "").strip()
        if explicit:
            return explicit
        scoped = self._runtime_value(f"{site}_output_dir")
        if scoped:
            return scoped
        if self._runtime_value("output_dir"):
            return self._runtime_value("output_dir")
        legacy_defaults = {
            "shenglong": self._default_shenglong_output_dir,
            "yongfeng": self._default_yongfeng_output_dir
            or self._default_shenglong_output_dir,
            "binxin": self._default_binxin_output_dir
            or self._default_shenglong_output_dir,
        }
        return str(legacy_defaults.get(site) or "").strip()

    def _tool_download_shenglong_images(
        self,
        start_date: str,
        end_date: str,
        output_dir: str = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """从 3000 业务系统下载智能判级原图，立刻写到本地路径。"""
        dest = self._tool_output_dir(output_dir, "shenglong")
        if not dest:
            return {
                "summary_text": (
                    "还缺保存路径。请回复：\n"
                    "保存地址：/Users/你的用户名/Desktop/盛隆图像"
                )
            }
        if not dates and not start_date:
            return {"summary_text": "请指定日期，格式 YYYY-MM-DD"}
        if not end_date:
            end_date = start_date
        try:
            result = download_images_by_date_range(
                start_date,
                end_date,
                output_dir=dest,
                dates=dates,
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.error("盛隆检判原图下载失败: %s", exc)
            return {"summary_text": f"❌ 下载失败: {exc}"}

        zips = result.get("zip_files") or []
        zip_lines = "\n".join(f"- {p}" for p in zips) if zips else "- （这几天没有可打包的照片）"
        date_label = "、".join(result.get("dates") or dates or [start_date, end_date])
        scp_text = result.get("scp_report") or ""
        text = (
            f"✅ 盛隆检判照片已下载（{date_label}）\n"
            f"- 保存位置：{result.get('output_dir')}（按日期 → 车次分文件夹）\n"
            f"- 本次新下载 {result.get('success', 0)} 张，"
            f"之前已有而跳过 {result.get('skipped_existing', 0)} 张，"
            f"下载失败 {result.get('failed', 0)} 张\n"
            f"- 已自动生成分割训练包：\n{zip_lines}\n"
            f"{scp_text}\n"
            "下一步：打开各车次文件夹，删掉模糊、错拍等不合格的照片，"
            "然后发送「确认打包废钢多标签分类数据集」，用剩下的照片生成多标签训练包。"
        )
        return {
            "summary_text": text,
            "output_dir": result.get("output_dir"),
            "zip_files": zips,
            "success": result.get("success", 0),
            "failed": result.get("failed", 0),
        }

    def _tool_pack_shenglong_multilabel(
        self,
        output_dir: str = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        dest = self._tool_output_dir(output_dir, "shenglong")
        if not dest:
            return {
                "summary_text": (
                    "还缺保存路径。请先在左侧填写「图像保存路径」，或回复：\n"
                    "保存地址：/Users/你的用户名/Desktop/盛隆图像"
                )
            }
        try:
            result = pack_multilabel_from_disk(dest, dates=dates)
        except TaskCancelled:
            raise
        except Exception as exc:
            logger.error("多标签打包失败: %s", exc)
            return {"summary_text": f"❌ 打包失败: {exc}"}

        lines = ["✅ 盛隆多标签训练包已生成（用筛选后剩下的照片）"]
        for day in result.get("days") or []:
            if day.get("skipped"):
                lines.append(f"- {day.get('date')}：没有照片，已跳过")
            else:
                lines.append(f"- {day.get('date')}：{day.get('images')} 张 → {day.get('zip')}")
        if not result.get("zip_files"):
            lines.append("没有生成压缩包：保存目录里没找到车次照片，请检查路径是否和下载时一致。")
        return {
            "summary_text": "\n".join(lines),
            "output_dir": result.get("output_dir"),
            "zip_files": result.get("zip_files") or [],
        }

    def _tool_download_yongfeng_images(
        self,
        start_date: str,
        end_date: str,
        output_dir: str = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """从永锋 srape-steel 下载智能判级原图，立刻写到本地路径。"""
        dest = self._tool_output_dir(output_dir, "yongfeng")
        if not dest:
            return {
                "summary_text": (
                    "还缺保存路径。请回复：\n"
                    "保存地址：/Users/你的用户名/Desktop/永锋图像"
                )
            }
        if not dates and not start_date:
            return {"summary_text": "请指定日期，格式 YYYY-MM-DD"}
        if not end_date:
            end_date = start_date
        try:
            result = download_yongfeng_images_by_date_range(
                start_date,
                end_date,
                output_dir=dest,
                dates=dates,
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.error("永锋检判原图下载失败: %s", exc)
            return {"summary_text": f"❌ 下载失败: {exc}"}

        zips = result.get("zip_files") or []
        zip_lines = "\n".join(f"- {p}" for p in zips) if zips else "- （这几天没有可打包的照片）"
        date_label = "、".join(result.get("dates") or dates or [start_date, end_date])
        scp_text = result.get("scp_report") or ""
        text = (
            f"✅ 永锋检判照片已下载（{date_label}）\n"
            f"- 保存位置：{result.get('output_dir')}（按日期 → 车次分文件夹）\n"
            f"- 本次新下载 {result.get('success', 0)} 张，"
            f"之前已有而跳过 {result.get('skipped_existing', 0)} 张，"
            f"下载失败 {result.get('failed', 0)} 张\n"
            f"- 已自动生成训练包（废钢分类、杂质、按料型的分割包）：\n{zip_lines}\n"
            f"{scp_text}\n"
            "如需上传到金睛平台，发送「上传 日期 的【永锋】数据集」。"
        )
        return {
            "summary_text": text,
            "output_dir": result.get("output_dir"),
            "zip_files": zips,
            "success": result.get("success", 0),
            "failed": result.get("failed", 0),
        }

    def _tool_upload_yongfeng_datasets(
        self,
        dates: Optional[List[str]] = None,
        output_dir: str = None,
    ) -> Dict[str, Any]:
        """把 <保存路径>/<日期>/datasets/ 的 zip 上传到金睛平台永锋数据集。"""
        dest = self._tool_output_dir(output_dir, "yongfeng")
        if not dest:
            return {
                "summary_text": (
                    "还缺保存路径（与下载时同一个目录）。请回复：\n"
                    "保存地址：/Users/你的用户名/Desktop/永锋图像"
                )
            }
        clean_dates = [str(d).strip() for d in (dates or []) if str(d).strip()]
        if not clean_dates:
            return {
                "summary_text": (
                    "请指定要上传的日期（对应 datasets 文件夹所在日期目录），"
                    "格式 YYYY-MM-DD，例如：上传 2026-09-01 的【永锋】数据集。"
                )
            }
        try:
            result = upload_yongfeng_zips_for_dates(dest, dates=clean_dates)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.error("永锋数据集上传失败: %s", exc)
            return {"summary_text": f"❌ 上传失败: {exc}"}
        return {
            "summary_text": result.get("summary_text") or "\n".join(result.get("lines") or []),
            "output_dir": result.get("output_dir"),
            "dates": result.get("dates"),
            "uploaded": result.get("uploaded", 0),
            "skipped": result.get("skipped", 0),
            "failed": result.get("failed", 0),
        }

    def _tool_yongfeng_align_scrap_manual(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """用本地人工检判表对齐永锋视觉质检实绩。"""
        manual_file = str(
            args.get("manual_file")
            or self._runtime_value("yongfeng_manual_file")
            or self._default_yongfeng_manual_file
            or ""
        ).strip()
        if not manual_file:
            return {
                "summary_text": (
                    "还没有人工检判表。请在左侧「永锋人工检判表」选择 xlsx，"
                    "或在消息里写上文件绝对路径。"
                )
            }
        output = str(args.get("output") or "").strip() or None
        try:
            result = align_yongfeng_scrap_manual(manual_file, output=output)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.error("永锋废钢视觉/人工对齐失败: %s", exc)
            return {"summary_text": f"对齐失败: {exc}"}
        return {
            "summary_text": format_yongfeng_align_summary(result),
            "xlsx_path": result.get("xlsx_path"),
            "summary": result.get("summary") or {},
        }

    @staticmethod
    def _attach_binxin_scrap_upload_note(result: Dict[str, Any], user_message: str) -> Dict[str, Any]:
        if not isinstance(result, dict) or result.get("error"):
            return result
        from agent.scrap.sheet_sync.config import DOC_ID

        requested = requested_binxin_scrap_upload(user_message)
        reason = result.get("upload_blocked_reason")
        result = dict(result, tencent_docs_auto_upload=bool(requested and DOC_ID and not reason))
        if requested and reason:
            note = str(reason) if "暂停自动上传" in str(reason) else f"已暂停自动上传：{reason}"
        elif requested and not DOC_ID:
            note = "统计表与周报已保存在本地。请配置 BINXIN_SCRAP_SHEET_ID 并重启应用后再同步腾讯文档。"
        elif requested:
            note = ("☁️ 腾讯文档同步：系统将在本条回复后自动上传至腾讯文档"
                    "（每日项目群发送表格 + 10月份统计表格镔鑫格式）并自动截取周报高清图片，无需手动操作。")
        elif str(user_message or "").strip():
            note = "📁 本次指令未包含「并上传」，已仅保存本地统计表与周报，不自动上传腾讯文档。"
        else:
            return result
        result["summary_text"] = "\n\n".join(filter(None, [str(result.get("summary_text") or "").rstrip(), note]))
        return result

    @staticmethod
    def _attach_yongfeng_upload_note(result: Dict[str, Any], user_message: str) -> Dict[str, Any]:
        if not isinstance(result, dict) or result.get("error"):
            return result
        will_upload = requested_yongfeng_sinter_upload(user_message)
        result = dict(result)
        from agent.yongfeng.sheet_sync.config import DOC_URL
        result["tencent_docs_auto_upload"] = will_upload and bool(DOC_URL)
        summary = str(result.get("summary_text") or "").rstrip()
        if will_upload and not DOC_URL:
            note = "报表已保存在本地。请先配置 YONGFENG_SHEET_ID 并重启应用，再同步腾讯文档。"
            result["summary_text"] = f"{summary}\n\n{note}" if summary else note
        elif will_upload:
            note = "☁️ 腾讯文档同步：系统将在本条回复后自动同步到腾讯文档正式表（同步前自动保存完整备份），无需手动操作。"
            result["summary_text"] = f"{summary}\n\n{note}" if summary else note
        elif str(user_message or "").strip():
            note = "📁 本次指令未包含「并上传」，已仅保存本地 Excel 报表，不自动上传腾讯文档。"
            result["summary_text"] = f"{summary}\n\n{note}" if summary else note
        return result

    def _tool_yongfeng_export_accuracy_report(
        self, args: Dict[str, Any], *, user_message: str = ""
    ) -> Dict[str, Any]:
        required_fields = ["start_time", "end_time"]
        missing = [name for name in required_fields if not str(args.get(name) or "").strip()]
        if missing:
            return {"error": f"永锋准确率报表参数缺失: {', '.join(missing)}"}

        try:
            result = run_yongfeng_report(
                analysis_base_url=str(settings.yongfeng.analysis_base_url).strip(),
                visual_1_base_url=str(settings.yongfeng.visual_1_base_url).strip(),
                visual_2_base_url=str(settings.yongfeng.visual_2_base_url).strip(),
                start_time=str(args.get("start_time")).strip(),
                end_time=str(args.get("end_time")).strip(),
                mat_code_1=str(args.get("mat_code_1") or "12031001").strip(),
                mat_code_2=str(args.get("mat_code_2") or "12031002").strip(),
                analysis_token=settings.yongfeng.analysis_token,
                api_code=settings.yongfeng.api_code,
                output=str(args.get("output") or "").strip() or None,
                verbose=bool(args.get("verbose", False)),
            )
            return self._attach_yongfeng_upload_note(result, user_message)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("永锋准确率报表生成失败: %s", e)
            return {"error": f"永锋准确率报表生成失败: {e}"}

    def _tool_yongfeng_export_report(
        self, args: Dict[str, Any], *, user_message: str = ""
    ) -> Dict[str, Any]:
        required_fields = ["analysis_base_url", "visual_1_base_url", "visual_2_base_url", "start_time", "end_time"]
        missing = [name for name in required_fields if not str(args.get(name) or "").strip()]
        if missing:
            return {"error": f"永锋报表参数缺失: {', '.join(missing)}"}

        try:
            result = run_yongfeng_report(
                analysis_base_url=str(args.get("analysis_base_url")).strip(),
                visual_1_base_url=str(args.get("visual_1_base_url")).strip(),
                visual_2_base_url=str(args.get("visual_2_base_url")).strip(),
                start_time=str(args.get("start_time")).strip(),
                end_time=str(args.get("end_time")).strip(),
                mat_code_1=str(args.get("mat_code_1") or "12031001").strip(),
                mat_code_2=str(args.get("mat_code_2") or "12031002").strip(),
                analysis_token=settings.yongfeng.analysis_token,
                api_code=settings.yongfeng.api_code,
                output=str(args.get("output") or "").strip() or None,
                verbose=bool(args.get("verbose", False)),
            )
            return self._attach_yongfeng_upload_note(result, user_message)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("永锋报表生成失败: %s", e)
            return {"error": f"永锋报表生成失败: {e}"}

    def _tool_bxsteel_download_images(
        self,
        start_date: str,
        end_date: str,
        username: str = "",
        password: str = "",
        output_dir: str = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        from agent.bxsteel.config import DEFAULT_DOWNLOAD_DIR as BX_DEFAULT_DL_DIR

        dest = self._tool_output_dir(output_dir, "binxin")
        dest = str(resolve_bxsteel_download_dir(dest or BX_DEFAULT_DL_DIR))
        try:
            result = download_binxin_images_by_date_range(
                start_date=start_date,
                end_date=end_date,
                output_dir=dest,
                dates=dates,
                username=username,
                password=password,
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.exception("bxsteel download failed")
            return {
                "site": "镔鑫钢铁",
                "summary_text": f"下载失败：{exc}",
            }

        zips = result.get("zip_files") or []
        zip_text = "\n".join(f"- {p}" for p in zips) if zips else "- 无"
        skip_parts = []
        if result.get("skipped_no_manual"):
            skip_parts.append(f"{result['skipped_no_manual']} 车还没有人工判级结果")
        if result.get("skipped_no_images"):
            skip_parts.append(f"{result['skipped_no_images']} 车没有照片")
        skip_note = f"（另有 {'、'.join(skip_parts)}，未下载）" if skip_parts else ""
        return {
            "site": "镔鑫钢铁",
            "output_dir": result.get("output_dir") or dest,
            "zip_files": zips,
            "summary_text": (
                "✅ 镔鑫球机照片已下载，并已自动生成分割训练包\n"
                f"- 保存位置：{result.get('output_dir') or dest}（按日期 → 车次分文件夹）\n"
                f"- 本次新下载 {result.get('success', 0)} 张，"
                f"之前已有而跳过 {result.get('skipped_existing', 0)} 张，"
                f"下载失败 {result.get('failed', 0)} 张{skip_note}\n"
                f"- 训练包：\n{zip_text}\n\n"
                "下一步：打开各车次文件夹，删掉模糊、错拍等不合格的照片，再按需要发送以下任一指令重新打包：\n"
                "- 每天单独打包：`打包目录下全部已筛好的【镔鑫】多标签与分割包`\n"
                f"- 只打包某天：`打包 {(result.get('dates') or [start_date])[0] or 'YYYY-MM-DD'} 的已筛【镔鑫】多标签与分割包`\n"
                "- 所有日期合成一套包：`合并打包目录下全部已筛好的【镔鑫】多标签与分割包（日期合并、重废合并为单项）`"
            ),
        }

    def _tool_pack_bxsteel_multilabel(
        self,
        output_dir: str = None,
        dates: Optional[List[str]] = None,
        merge_dates: bool = False,
    ) -> Dict[str, Any]:
        from agent.bxsteel.config import DEFAULT_DOWNLOAD_DIR as BX_DEFAULT_DL_DIR

        dest = self._tool_output_dir(output_dir, "binxin")
        dest = str(resolve_bxsteel_pack_dir(dest or BX_DEFAULT_DL_DIR, dates=dates))
        try:
            if merge_dates:
                result = pack_binxin_merged_from_disk(dest, dates=dates)
            else:
                result = pack_binxin_multilabel_from_disk(dest, dates=dates)
        except TaskCancelled:
            raise
        except Exception as exc:
            logger.error("镔鑫多标签打包失败: %s", exc)
            return {"summary_text": f"❌ 打包失败：{exc}"}

        if merge_dates:
            lines = ["✅ 镔鑫球机照片已合成一套训练包（多天合并，重废1/2/3 合为一类「重废」）"]
            used_dates = result.get("dates") or []
            if used_dates and result.get("zip_files"):
                lines.append(f"- 包含日期：{'、'.join(used_dates)}，共 {result.get('images', 0)} 张")
                lines.append(f"- 保存位置：{result.get('merged_dir')}")
                lines.append(f"- 多标签训练包：{Path(result['multilabel_zip']).name}")
                groups = result.get("groups") or {}
                if groups:
                    group_text = "、".join(f"{k}（{v} 张）" for k, v in groups.items())
                    lines.append(f"- 按料型的分割包：{group_text}")
                else:
                    lines.append("- 按料型的分割包：无（照片缺少料型信息）")
                skipped = result.get("skipped_dates") or []
                if skipped:
                    lines.append(f"- 以下日期没有照片，已跳过：{'、'.join(skipped)}")
                lines.append("原来每天各自的包保持不变。")
            else:
                lines.append(
                    f"没有生成压缩包：`{result.get('output_dir') or dest}` 下没找到按日期存放的车次照片，"
                    "请检查路径是否和下载时一致。"
                )
            return {
                "summary_text": "\n".join(lines),
                "output_dir": result.get("merged_dir") or result.get("output_dir"),
                "zip_files": result.get("zip_files") or [],
            }

        lines = ["✅ 镔鑫球机训练包已按天重新生成（用筛选后剩下的照片）"]
        for day in result.get("days") or []:
            if day.get("skipped"):
                lines.append(f"- {day.get('date')}：照片已全部删除，跳过（旧包已清理）")
            else:
                lines.append(f"- {day.get('date')}（剩 {day.get('images')} 张）：")
                lines.append(f"  - 多标签训练包：{day.get('zip')}")
                seg_zips = day.get("seg_zips") or []
                if seg_zips:
                    seg_names = "、".join(Path(p).name for p in seg_zips)
                    lines.append(f"  - 按料型的分割包：{seg_names}")
                else:
                    lines.append("  - 按料型的分割包：无（照片缺少料型信息）")
        if not result.get("zip_files"):
            lines.append(
                f"没有生成压缩包：`{result.get('output_dir') or dest}` 下没找到按日期存放的车次照片，"
                "请检查路径是否和下载时一致。"
            )
        return {
            "summary_text": "\n".join(lines),
            "output_dir": result.get("output_dir"),
            "zip_files": result.get("zip_files") or [],
        }

    def _tool_yongyou_download_images(
        self,
        start_date: str,
        end_date: str,
        username: str = "",
        password: str = "",
        output_dir: str = None,
    ) -> Dict[str, Any]:
        from agent.yongyou.auth import YongyouAuthError
        from agent.yongyou.config import create_settings, DEFAULT_DOWNLOAD_DIR
        from agent.yongyou.pipeline import run as run_yongyou

        rec = credential_store.get_effective(YONGYOU_BINXIN)
        use_user = (username or "").strip() or (rec.username if rec else "")
        use_pass = (password or "").strip() or (rec.password if rec else "")
        if not use_user or not use_pass:
            raise CredentialAuthError(
                YONGYOU_BINXIN,
                "未配置用友智能判级系统账号密码，请在登录弹窗中输入。",
            )

        try:
            sd = (start_date or "").strip() or (date.today() - timedelta(days=1)).isoformat()
            ed = (end_date or "").strip() or sd

            # 按天拆分：一天一个文件夹 + 一天一个 Excel
            d_start = date.fromisoformat(sd)
            d_end = date.fromisoformat(ed)
            if d_end < d_start:
                return {"error": f"结束日期 {ed} 不能早于开始日期 {sd}"}
            dates: list[str] = []
            d = d_start
            while d <= d_end:
                dates.append(d.isoformat())
                d += timedelta(days=1)

            all_reports: list = []
            excel_paths: list[str] = []
            display_root = Path(output_dir).expanduser().resolve() if output_dir else DEFAULT_DOWNLOAD_DIR

            for day in dates:
                check_cancelled()
                dl_dir = Path(output_dir).expanduser() if output_dir else (DEFAULT_DOWNLOAD_DIR / day)
                settings_yy = create_settings(
                    username=use_user,
                    password=use_pass,
                    base_url=get_spec(YONGYOU_BINXIN).url,
                    download_dir=dl_dir,
                )
                reports = run_yongyou(
                    settings=settings_yy,
                    start_date=day,
                    end_date=day,
                )
                all_reports.extend(reports)
                for r in reports:
                    if r.excel_path:
                        excel_paths.append(r.excel_path)

            lines: list[str] = []
            lines.append("==================== 汇总 ====================")
            total_saved = 0
            total_failed = 0
            total_skipped_grade = 0
            for r in all_reports:
                lines.append(
                    f"{r.date}: 处理 {r.processed} 辆车，"
                    f"保存 {r.saved_files} 张，"
                    f"跳过已有 {r.skipped_existing} 张，"
                    f"失败 {r.failed_files} 张，"
                    f"跳过料型 {r.skipped_grade}"
                )
                total_saved += r.saved_files
                total_failed += r.failed_files
                total_skipped_grade += r.skipped_grade
            lines.append("==============================================")
            lines.append(f"\n图片保存目录: {display_root}")
            if excel_paths:
                lines.append("\n统计 Excel:")
                for p in excel_paths:
                    lines.append(f"  - {p}")
            info = "\n".join(lines)

            effective_out_dir = (
                display_root
                if (output_dir or len(dates) != 1)
                else (DEFAULT_DOWNLOAD_DIR / dates[0])
            )
            out: Dict[str, Any] = {
                "site": "用友",
                "output_dir": str(effective_out_dir),
                "summary_text": (
                    f"下载完成！共 {total_saved} 张图片保存成功。\n{info}"
                ),
            }
            if excel_paths:
                out["xlsx_path"] = excel_paths[-1]
                out["xlsx_paths"] = excel_paths
            return out
        except (CredentialAuthError, TaskCancelled):
            raise
        except YongyouAuthError as exc:
            raise CredentialAuthError(YONGYOU_BINXIN, str(exc)) from exc
        except Exception as e:
            logger.exception("yongyou download failed")
            return {
                "site": "用友",
                "summary_text": f"下载失败：{e}",
            }


    # ------------------------------------------------------------------
    #  辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _msg_to_dict(msg: Any) -> Dict[str, Any]:
        """将 GLM 返回的 assistant message 转为可序列化的 dict"""
        d: Dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            d["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in msg.tool_calls
            ]
        return d
