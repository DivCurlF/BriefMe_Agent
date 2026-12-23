"""BriefMe · 多场景数据统计助手（by 中冶赛迪） —— Gradio 入口

界面结构（浅色企业工作台）：
  L0 页面   浅灰底，只做背景
  L1 卡片   白底 + 1px 灰实线 + 12 圆角，标题行在卡片内部
  L2 分区   卡内分隔线 / 浅底内嵌块，自带 11.5px 分区小标题
  L3 控件   项目分段（2px）/ 业务·指令选项列表（2px 描边圆角项）

  应用栏：品牌块 + 当日日期 + 四个 VPN 状态灯 + 刷新操作按钮
  左栏  ：指令台卡片（标题·项目·业务·指令·待发送内容·填入按钮同框）
         + 文件下载路径卡片 + 文件上传卡片（均为常展开，可交互强调）
  右栏  ：对话卡片（标题行 / 气泡区 / 输入区）+ 输出中心卡片（日志·文档·图片三标签）

Agent 业务逻辑完全不改，仅重写 app.py 的 UI 层。
"""
from __future__ import annotations

import atexit
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import html
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import gradio as gr
import httpx
from starlette import status as _starlette_status
from starlette.responses import FileResponse, JSONResponse

# Gradio 6.x 每次入队都会读 Starlette 已弃用的 HTTP_422_UNPROCESSABLE_ENTITY，
# 终端刷 StarletteDeprecationWarning，用户易当成上传报错。
# 在模块上写入同值新常量，避免走 __getattr__ 弃用分支；并过滤残留警告。
_starlette_status.HTTP_422_UNPROCESSABLE_ENTITY = (
    _starlette_status.HTTP_422_UNPROCESSABLE_CONTENT
)
try:
    from starlette.exceptions import StarletteDeprecationWarning as _StarletteDeprecationWarning
except ImportError:  # pragma: no cover
    _StarletteDeprecationWarning = UserWarning  # type: ignore[misc, assignment]
warnings.filterwarnings(
    "ignore",
    message=".*HTTP_422_UNPROCESSABLE_ENTITY.*",
    category=_StarletteDeprecationWarning,
)

logger = logging.getLogger(__name__)

from agent.core import SteelCoilAgent, _parse_save_path
from agent.task_control import TaskCancelled, cancellation_scope
from agent.vpn_manager import VPNManager
from agent.credentials import (
    CREDENTIAL_SPECS,
    SAIDI_BINXIN,
    SHENGLONG_SCRAP,
    SYSTEM_ORDER,
    YONGFENG_SCRAP,
    YONGFENG_UPLOAD,
    YONGYOU_BINXIN,
    CredentialAuthError,
    credential_store,
    get_spec,
    verify_credentials,
)
from agent.artifacts import (
    add_output_dir,
    append_step,
    artifact_files_by_kind,
    commit_run,
    finalize_run,
    image_items,
    new_run,
    output_dirs,
    reconcile_stale_running_runs,
    register_artifact,
    run_from_dict,
    scan_new_artifacts,
    sync_current_run,
)
from agent.intent_policy import action_guard, requested_yongfeng_sinter_sync_console
from agent.image_download_route import (
    is_ambiguous_multilabel_pack,
    is_binxin_image_download,
    is_binxin_merged_pack,
    is_binxin_multilabel_pack,
    is_dual_plant_image_or_pack_request,
    is_shenglong_image_download,
    is_shenglong_multilabel_pack,
    is_yongfeng_dataset_upload,
    is_yongfeng_image_download,
    is_yongfeng_multilabel_pack,
)
from agent.bxsteel.config import BXSTEEL_SUBDIR_NAME
from agent.bxsteel.downloader import (
    iter_download_images as iter_binxin_images,
    parse_requested_dates as parse_binxin_dates,
    resolve_bxsteel_download_dir,
)
from agent.bxsteel.packager import (
    pack_merged_from_disk as pack_binxin_merged,
    pack_multilabel_from_disk as pack_binxin_multilabel,
    resolve_bxsteel_pack_dir,
)
from agent.shenglong.calculator import last_complete_7_days
from agent.shenglong.downloader import (
    iter_download_images as iter_shenglong_images,
    parse_requested_dates as parse_shenglong_dates,
)
from agent.shenglong.packager import pack_multilabel_from_disk as pack_shenglong_multilabel
from agent.yongfeng.downloader import (
    iter_download_images as iter_yongfeng_images,
    parse_requested_dates as parse_yongfeng_dates,
)
from agent.yongfeng.scrap_align import (
    format_align_summary,
    is_yongfeng_manual_align,
    iter_align_manual,
    resolve_manual_path,
    uploaded_to_path,
)
from agent.yongfeng.scrap_packager import pack_multilabel_from_disk as pack_yongfeng_multilabel
from agent.yongfeng.scrap_uploader import iter_upload_zips_for_dates
from config.settings import settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)

agent = SteelCoilAgent()
agent.close()  # 仅为旧外部调用保留；UI 任务使用独立实例。
vpn_probe = VPNManager()
STATUS_CACHE_TTL_SECONDS = 10.0
STATUS_PROBE_TIMEOUT_SECONDS = 2.0
_status_cache: Dict[str, object] = {"expires_at": 0.0, "checks": {}}
_status_lock = threading.Lock()
_status_executor = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="briefme-status"
)
atexit.register(_status_executor.shutdown, wait=False, cancel_futures=True)
_status_future = None

DOWNLOADS_ROOT = Path("downloads")
DEFAULT_DOWNLOAD_DIR = "./downloads"
_preferences_override = os.getenv("BRIEFME_PREFERENCES_PATH")
UI_PREFERENCES_PATH = (
    Path(_preferences_override).expanduser()
    if _preferences_override
    else Path.home() / ".briefme" / "preferences.json"
)
SCRAP_ROOT = DOWNLOADS_ROOT / "scrap"
SHENGLONG_ROOT = DOWNLOADS_ROOT / "shenglong"
YONGFENG_ROOT = DOWNLOADS_ROOT / "yongfeng"
BXSTEEL_ROOT = DOWNLOADS_ROOT / BXSTEEL_SUBDIR_NAME
BXSTEEL_LEGACY_ROOT = DOWNLOADS_ROOT / "bxsteel"
YONGYOU_ROOT = DOWNLOADS_ROOT / "yongyou"
DOWNLOAD_HISTORY_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".bmp",
    ".webp",
    ".zip",
}
_FILE_SELECTION_TARGETS: Dict[str, str] = {}
_FILE_SELECTION_LOCK = threading.Lock()
_DOWNLOAD_ALLOWED_DIRS: set[str] = set()
_ALLOWED_DIRS_LOCK = threading.Lock()
_PREFS_LOCK = threading.RLock()
_ACTIVE_RUN_IDS: set[str] = set()
_ACTIVE_RUN_LOCK = threading.Lock()
_TERMINAL_RUN_STATUSES = {"success", "failed", "cancelled"}


def _mark_run_active(run_id: str) -> None:
    if not run_id:
        return
    with _ACTIVE_RUN_LOCK:
        _ACTIVE_RUN_IDS.add(str(run_id))


def _mark_run_inactive(run_id: str) -> None:
    if not run_id:
        return
    with _ACTIVE_RUN_LOCK:
        _ACTIVE_RUN_IDS.discard(str(run_id))


def _snapshot_active_run_ids(session: Optional[Dict] = None) -> set[str]:
    with _ACTIVE_RUN_LOCK:
        active = set(_ACTIVE_RUN_IDS)
    # 正在弹窗等待用户登录的任务不算已终止，直至用户完成登录或点取消
    if isinstance(session, dict):
        pending = session.get("pending_auth")
        current = session.get("current_run")
        if (
            isinstance(pending, dict)
            and pending.get("systems")
            and isinstance(current, dict)
            and current.get("run_id")
        ):
            active.add(str(current["run_id"]))
    return active


def _normalize_run_status(run: Dict, active_ids: set[str]) -> Dict:
    status = str(run.get("status") or "").lower()
    run_id = str(run.get("run_id") or "")
    if status == "running" and run_id not in active_ids:
        fixed = dict(run)
        fixed["status"] = "cancelled"
        return fixed
    return run


# =====================================================================
# VPN 状态探测
# =====================================================================
def _check_packing_vpn() -> bool:
    """永锋专网是否连通（探测打包带业务域名，与烧结矿/检判原图同一 VPN）"""
    try:
        return vpn_probe.check_connectivity()
    except Exception:
        return False


def _check_scrap_vpn() -> bool:
    """镔鑫废钢 VPN 是否连通（3s 内能访问前端页）"""
    try:
        r = httpx.get(
            f"{settings.scrap.base_url}/fcs-web/",
            timeout=STATUS_PROBE_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        return r.status_code < 500
    except Exception:
        return False


def _check_shenglong_vpn() -> bool:
    """盛隆废钢 VPN 是否连通（3s 内能访问前端根页）"""
    try:
        r = httpx.get(
            f"{settings.shenglong.base_url}/",
            timeout=STATUS_PROBE_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        return r.status_code < 500
    except Exception:
        return False


def _check_yongyou_vpn() -> bool:
    """用友 VPN 是否连通（3s 内能访问前端页）"""
    try:
        r = httpx.get(
            f"{get_spec(YONGYOU_BINXIN).url}/",
            timeout=STATUS_PROBE_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        return r.status_code < 500
    except Exception:
        return False


def _run_status_checks() -> Dict[str, bool]:
    """四个独立站点并行探测；只在后台单 worker 中执行。"""
    checks = (
        ("packing", _check_packing_vpn),
        ("scrap", _check_scrap_vpn),
        ("shenglong", _check_shenglong_vpn),
        ("yongyou", _check_yongyou_vpn),
    )
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        futures = {name: pool.submit(check) for name, check in checks}
        return {name: future.result() for name, future in futures.items()}


def _probe_and_store_status_checks() -> Dict[str, Optional[bool]]:
    """执行一次完整 VPN 探测并原子写回缓存。"""
    try:
        checks: Dict[str, Optional[bool]] = dict(_run_status_checks())
    except Exception:
        logger.exception("后台 VPN 状态探测失败")
        with _status_lock:
            _status_cache["expires_at"] = (
                time.monotonic() + STATUS_CACHE_TTL_SECONDS
            )
            return dict(_status_cache["checks"])
    with _status_lock:
        _status_cache["checks"] = dict(checks)
        _status_cache["expires_at"] = (
            time.monotonic() + STATUS_CACHE_TTL_SECONDS
        )
        return dict(checks)


def _status_checks(
    *,
    wait: bool = False,
    force: bool = False,
) -> Dict[str, Optional[bool]]:
    """读取或刷新 VPN 连通性状态。

    wait=False 时同步读取缓存并在过期时异步刷新；
    wait=True 时等待进行中或新发起的探测完成并返回最新结果；
    force=True 时忽略缓存 TTL，立即触发新一轮探测（若有正在进行的探测则复用）。
    """
    global _status_future
    now = time.monotonic()
    target_future = None
    with _status_lock:
        checks = dict(_status_cache["checks"])
        expired = force or now >= float(_status_cache["expires_at"])
        running = _status_future is not None and not _status_future.done()
        if running:
            target_future = _status_future
        elif expired:
            target_future = _status_executor.submit(
                _probe_and_store_status_checks
            )
            _status_future = target_future
    if wait and target_future is not None:
        return dict(target_future.result())
    return checks


def _refresh_status_html() -> str:
    """页面首次进入、刷新网页或点击「刷新状态」时强制实测并返回最新状态栏。"""
    return _status_html(_status_checks(wait=True, force=True))


def _status_html(checks: Optional[Dict[str, Optional[bool]]] = None) -> str:
    today_str = date.today().strftime("%Y-%m-%d")
    if checks is None:
        checks = _status_checks()
    return (
        f'<div class="status-bar">'
        f'<span class="today-chip">{today_str}</span>'
        f"{_badge('永锋 VPN', checks.get('packing'))}"
        f"{_badge('镔鑫 VPN', checks.get('scrap'))}"
        f"{_badge('盛隆 VPN', checks.get('shenglong'))}"
        f"{_badge('用友 VPN', checks.get('yongyou'))}"
        f"</div>"
    )


def _badge(label: str, ok: Optional[bool]) -> str:
    cls = "ok" if ok is True else "fail" if ok is False else "unknown"
    text = "已连接" if ok is True else "未连接" if ok is False else "检测中"
    return (
        f'<span class="status-badge {cls}">'
        f'<span class="status-dot {cls}"></span>'
        f"{label}<b>{text}</b>"
        f"</span>"
    )


def _resolve_download_dir(raw_path: Optional[str]) -> Path:
    text = os.path.expandvars(
        os.path.expanduser((raw_path or "").strip() or DEFAULT_DOWNLOAD_DIR)
    )
    path = Path(text)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def _load_download_dir_preference() -> str:
    try:
        payload = json.loads(UI_PREFERENCES_PATH.read_text(encoding="utf-8"))
        value = payload.get("download_dir")
        if isinstance(value, str) and value.strip():
            return value.strip()
    except (OSError, ValueError, TypeError):
        pass
    return DEFAULT_DOWNLOAD_DIR


def _save_download_dir_preference(raw_path: Optional[str]) -> None:
    value = (raw_path or "").strip() or DEFAULT_DOWNLOAD_DIR
    with _PREFS_LOCK:
        payload: Dict = {}
        temp_path: Optional[Path] = None
        try:
            if UI_PREFERENCES_PATH.is_file():
                current = json.loads(UI_PREFERENCES_PATH.read_text(encoding="utf-8"))
                if isinstance(current, dict):
                    payload.update(current)
            payload["download_dir"] = value
            UI_PREFERENCES_PATH.parent.mkdir(parents=True, exist_ok=True)
            temp_path = UI_PREFERENCES_PATH.with_name(
                f"{UI_PREFERENCES_PATH.name}.{uuid.uuid4().hex[:8]}.tmp"
            )
            temp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp_path.replace(UI_PREFERENCES_PATH)
        except (OSError, ValueError, TypeError) as exc:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            logger.warning("保存下载路径偏好失败: %s", exc)


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    if mins >= 60:
        hours, mins = divmod(mins, 60)
        return f"{hours} 小时 {mins:02d} 分 {secs:02d} 秒"
    if mins > 0:
        return f"{mins} 分 {secs:02d} 秒"
    return f"{secs} 秒"


def _format_clock_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    if mins >= 60:
        hours, mins = divmod(mins, 60)
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _chat_head_html(
    running: bool = False,
    elapsed: float = 0.0,
    run_id: str = "",
) -> str:
    if not running:
        return (
            '<div class="chat-head-title-row" data-chat-running="false" '
            f'data-chat-run-id="{html.escape(run_id, quote=True)}">'
            '<div class="card-title">对话</div>'
            "</div>"
        )
    clock = _format_clock_mmss(elapsed)
    return (
        '<div class="chat-head-title-row" data-chat-running="true" '
        f'data-chat-run-id="{html.escape(run_id, quote=True)}">'
        '<div class="card-title">对话</div>'
        '<span class="chat-running-pill">'
        '<span class="chat-running-dot"></span>'
        f"<span>运行中 · {html.escape(clock)}</span>"
        "</span>"
        "</div>"
    )


def _render_live_status(
    steps: List[str],
    elapsed: float = 0.0,
    idle_elapsed: float = 0.0,
) -> str:
    lines = ["🧠 **BriefMe 正在处理**", ""]
    if not steps:
        steps = ["正在提交请求…"]
    for index, step in enumerate(steps):
        marker = "✓" if index < len(steps) - 1 else "◌"
        lines.append(f"{marker} {step}")
    if elapsed >= 1.0:
        extra = (
            "（当前步骤耗时较长，仍在处理中，请稍候…）"
            if idle_elapsed >= 20.0
            else ""
        )
        lines.extend(["", f"⏱ 已用时 {_format_elapsed(elapsed)}{extra}"])
    return "\n".join(lines)


def _render_stream_content(
    header: str,
    progress_lines: List[str],
    *,
    max_tail: int = 50,
    running: bool = False,
    action_label: str = "正在处理",
    elapsed: float = 0.0,
    idle_elapsed: float = 0.0,
    slow_hint: str = "当前步骤耗时较长，仍在执行中，请稍候…",
    final_block: Optional[str] = None,
) -> str:
    """组装流式任务气泡：始终保留首行摘要，运行期间在底部挂实时心跳行。"""
    parts: List[str] = []
    if header:
        parts.append(header)
    if len(progress_lines) > max_tail:
        folded = len(progress_lines) - max_tail
        parts.append(f"…（已折叠更早的 {folded} 条进度记录）")
        parts.extend(progress_lines[-max_tail:])
    else:
        parts.extend(progress_lines)
    if final_block:
        parts.append("")
        parts.append(final_block)
    elif running:
        elapsed_text = _format_elapsed(elapsed)
        idle_text = _format_elapsed(idle_elapsed)
        extra = f"（{slow_hint}）" if idle_elapsed >= 20.0 else ""
        parts.append("")
        parts.append("---")
        parts.append(
            f"> ⏳ **{action_label}…** 已用时 {elapsed_text} · 距上次更新 {idle_text}{extra}"
        )
    return "\n".join(parts)


def _open_download_dir(raw_path: Optional[str]) -> None:
    folder = _resolve_download_dir(raw_path)
    _save_download_dir_preference(raw_path)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise gr.Error(f"无法创建保存目录：{folder}\n{exc}") from exc

    try:
        if sys.platform == "win32":
            startfile = getattr(os, "startfile", None)
            if startfile is None:
                raise OSError("Windows 文件管理器调用不可用")
            startfile(str(folder))
        elif sys.platform == "darwin":
            subprocess.Popen(
                ["open", str(folder)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        elif os.name == "posix":
            subprocess.Popen(
                ["xdg-open", str(folder)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        else:
            raise OSError(f"暂不支持当前系统：{sys.platform}")
    except OSError as exc:
        raise gr.Error(f"无法打开文件夹：{folder}\n{exc}") from exc


def _format_file_size(size: int) -> str:
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _remember_download_dir(raw_path: str | Path) -> None:
    path = Path(raw_path).expanduser()
    directory = path if path.is_dir() else path.parent
    try:
        resolved = str(directory.resolve())
    except OSError:
        return
    with _ALLOWED_DIRS_LOCK:
        _DOWNLOAD_ALLOWED_DIRS.add(resolved)


def _sync_allowed_paths(blocks: Optional[gr.Blocks]) -> None:
    if blocks is None:
        return
    with _ALLOWED_DIRS_LOCK:
        dirs = sorted(_DOWNLOAD_ALLOWED_DIRS)
    for directory in dirs:
        if directory not in blocks.allowed_paths:
            blocks.allowed_paths.append(directory)


def _gradio_download_url(path: str | Path) -> str:
    resolved = Path(path).expanduser().resolve()
    _remember_download_dir(resolved)
    return f"/gradio_api/file={quote(str(resolved), safe='/:')}"


def _register_file_selection_target(path: str) -> str:
    resolved = str(Path(path).resolve())
    token = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:20]
    with _FILE_SELECTION_LOCK:
        _FILE_SELECTION_TARGETS[token] = resolved
        if len(_FILE_SELECTION_TARGETS) > 2000:
            oldest = next(iter(_FILE_SELECTION_TARGETS))
            _FILE_SELECTION_TARGETS.pop(oldest, None)
    return token


def _resolve_file_selection_target(token: str) -> Optional[Path]:
    with _FILE_SELECTION_LOCK:
        raw_path = _FILE_SELECTION_TARGETS.get(token or "")
    if not raw_path:
        return None
    path = Path(raw_path)
    return path if path.is_file() else None


def _reveal_file_in_folder(path: Path) -> None:
    resolved = path.resolve()
    if not resolved.is_file():
        raise OSError(f"文件不存在：{resolved}")
    quiet_options = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        subprocess.Popen(
            ["explorer.exe", f"/select,{resolved}"],
            **quiet_options,
        )
    elif sys.platform == "darwin":
        subprocess.Popen(
            ["open", "-R", str(resolved)],
            start_new_session=True,
            **quiet_options,
        )
    elif os.name == "posix":
        subprocess.Popen(
            ["xdg-open", str(resolved.parent)],
            start_new_session=True,
            **quiet_options,
        )
    else:
        raise OSError(f"暂不支持当前系统：{sys.platform}")


def _enable_high_dpi_for_tk() -> None:
    """让 Windows 原生文件夹对话框按显示器 DPI 渲染，而不是被系统位图拉伸。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
    except ImportError:
        return

    user32 = ctypes.windll.user32
    try:
        set_context = user32.SetProcessDpiAwarenessContext
        set_context.argtypes = [ctypes.c_void_p]
        set_context.restype = ctypes.c_bool
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        if set_context(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass

    try:
        set_awareness = ctypes.windll.shcore.SetProcessDpiAwareness
        set_awareness.argtypes = [ctypes.c_int]
        set_awareness.restype = ctypes.c_long
        if set_awareness(2) == 0:  # PROCESS_PER_MONITOR_DPI_AWARE
            return
    except (AttributeError, OSError):
        pass

    try:
        user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def _configure_tk_dpi_scaling(root) -> None:
    """按当前窗口所在显示器的实际 DPI 设置 Tk 字体与控件缩放。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        root.update_idletasks()
        get_dpi = ctypes.windll.user32.GetDpiForWindow
        get_dpi.argtypes = [ctypes.c_void_p]
        get_dpi.restype = ctypes.c_uint
        dpi = int(get_dpi(root.winfo_id())) or 96
        root.tk.call("tk", "scaling", dpi / 72.0)
    except Exception:
        # DPI 优化失败时保留 Tk 默认缩放，不影响目录选择功能。
        return


def _choose_download_dir(raw_path: Optional[str]) -> str:
    _enable_high_dpi_for_tk()
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError as exc:
        raise gr.Error("当前 Python 环境缺少文件夹选择组件。") from exc

    initial_dir = _resolve_download_dir(raw_path)
    while not initial_dir.exists() and initial_dir != initial_dir.parent:
        initial_dir = initial_dir.parent

    try:
        root = tk.Tk()
    except Exception as exc:
        raise gr.Error(f"无法初始化文件夹选择窗口：{exc}") from exc
    try:
        root.withdraw()
        _configure_tk_dpi_scaling(root)
        root.attributes("-topmost", True)
        root.update_idletasks()
        selected = filedialog.askdirectory(
            parent=root,
            initialdir=str(initial_dir),
            title="选择检判原图保存目录",
            mustexist=False,
        )
    except Exception as exc:
        raise gr.Error(f"无法打开文件夹选择窗口：{exc}") from exc
    finally:
        root.destroy()

    if not selected:
        return (raw_path or DEFAULT_DOWNLOAD_DIR).strip() or DEFAULT_DOWNLOAD_DIR
    selected_path = str(Path(selected).resolve())
    _save_download_dir_preference(selected_path)
    return selected_path


BRAND_HTML = (
    '<div class="brand">'
    '<div class="brand-text">'
    '<div class="brand-title">'
    '<span class="brand-accent">BriefMe</span>'
    '<span class="brand-sep">·</span>多场景数据统计助手'
    "</div>"
    '<div class="brand-sub">'
    '<span class="brand-org">中冶赛迪（重庆）信息技术有限公司</span>'
    "</div>"
    "</div>"
    "</div>"
)


# =====================================================================
# 产物扫描（产物停靠面板）
# =====================================================================
IMG_EXTS = {".jpg", ".jpeg", ".png"}


def _is_visible_file(p: Path) -> bool:
    name = p.name
    if name.startswith(".") or name.startswith("~$"):
        return False
    return True


def _scan_latest_artifacts() -> Tuple[Optional[str], Optional[str], List[str]]:
    roots = [
        r
        for r in (
            SCRAP_ROOT,
            SHENGLONG_ROOT,
            YONGFENG_ROOT,
            BXSTEEL_ROOT,
            BXSTEEL_LEGACY_ROOT,
            YONGYOU_ROOT,
        )
        if r.exists()
    ]
    if not roots:
        return None, None, []

    xlsxs: List[Path] = []
    pptxs: List[Path] = []
    imgs: List[Path] = []
    for root in roots:
        xlsxs.extend(p for p in root.rglob("*.xlsx") if _is_visible_file(p))
        pptxs.extend(p for p in root.rglob("*.pptx") if _is_visible_file(p))
        for ext in IMG_EXTS:
            imgs.extend(p for p in root.rglob(f"*{ext}") if _is_visible_file(p))

    xlsxs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    latest_xlsx = str(xlsxs[0]) if xlsxs else None

    pptxs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    latest_pptx = str(pptxs[0]) if pptxs else None

    imgs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    img_paths = [str(p) for p in imgs[:20]]

    return latest_xlsx, latest_pptx, img_paths


def _scan_recent_zip_files(limit: int = 20) -> List[str]:
    roots = [
        root
        for root in (
            SCRAP_ROOT,
            SHENGLONG_ROOT,
            YONGFENG_ROOT,
            BXSTEEL_ROOT,
            BXSTEEL_LEGACY_ROOT,
            YONGYOU_ROOT,
        )
        if root.exists()
    ]
    zips = [
        path
        for root in roots
        for path in root.rglob("*.zip")
        if _is_visible_file(path)
    ]
    zips.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return [str(path) for path in zips[:limit]]


def _legacy_run_from_scan() -> Optional[Dict]:
    xlsx, pptx, images = _scan_latest_artifacts()
    zip_files = _scan_recent_zip_files()
    if not any((xlsx, pptx, images, zip_files)):
        return None
    run = new_run("历史扫描", "本地目录", "上次生成的产物")
    if xlsx:
        register_artifact(run, xlsx, kind="xlsx", source_tool="legacy_scan")
    if pptx:
        register_artifact(run, pptx, kind="pptx", source_tool="legacy_scan")
    for path in images:
        register_artifact(run, path, kind="image", source_tool="legacy_scan")
    for path in zip_files:
        register_artifact(run, path, kind="zip", source_tool="legacy_scan")
    finalize_run(run, "success")
    return run.to_dict()


def _active_run(session: Optional[Dict]) -> Optional[Dict]:
    if not isinstance(session, dict):
        return None
    runs = _history_runs(session)
    current = session.get("current_run")
    if isinstance(current, dict):
        cur_id = str(current.get("run_id") or "")
        if cur_id:
            for item in runs:
                if str(item.get("run_id") or "") == cur_id:
                    return item
        return _normalize_run_status(current, _snapshot_active_run_ids(session))
    if runs:
        return runs[0]
    return None


def _status_label(status: str) -> str:
    return {
        "running": "运行中",
        "success": "已完成",
        "failed": "失败",
        "cancelled": "已终止",
    }.get(status, status or "未知")


def _artifact_summary_html(run: Optional[Dict]) -> str:
    if not run:
        return '<div class="output-empty">本次任务暂未生成报表或 PPT</div>'
    files = artifact_files_by_kind(run, {"xlsx", "pptx", "txt"}, include_missing=True)
    if not files:
        return '<div class="output-empty">本次任务暂未生成报表或 PPT</div>'
    kinds = {}
    for item in run.get("artifacts", []):
        if item.get("path") not in files:
            continue
        kind = item.get("kind") or "other"
        kinds[kind] = kinds.get(kind, 0) + 1
    kind_text = " · ".join(f"{name.upper()} {count}" for name, count in kinds.items())
    project = html.escape(str(run.get("project") or "未指定项目"))
    business = html.escape(str(run.get("business") or "未指定业务"))
    status = html.escape(_status_label(str(run.get("status") or "")))
    return (
        '<div class="output-summary">'
        '<div class="output-summary-main">'
        f"<strong>{project}</strong><span>{business}</span>"
        "</div>"
        f'<div class="output-summary-meta"><span>{status}</span><span>{html.escape(kind_text)}</span></div>'
        "</div>"
    )


def _image_summary_html(run: Optional[Dict]) -> str:
    if not run:
        return '<div class="output-empty">本次任务暂未生成错判图或图片包</div>'
    images = image_items(run, limit=20)
    packages = artifact_files_by_kind(run, {"zip"}, include_missing=True)
    if not images and not packages:
        return '<div class="output-empty">本次任务暂未生成错判图或图片包</div>'
    detail = []
    if images:
        weekly = {item.get("path") for item in run.get("artifacts", [])
                  if item.get("source_tool") == "scrap_inlet_outlet" and item.get("kind") == "image"}
        shots = sum(path in weekly for path, _ in images)
        if shots:
            detail.append(f"{shots} 张周报截图")
        if len(images) > shots:
            detail.append(f"{len(images) - shots} 张错判图")
    if packages:
        detail.append(f"{len(packages)} 个图片包")
    return (
        '<div class="output-summary">'
        '<div class="output-summary-main">'
        f"<strong>{html.escape(str(run.get('project') or '未指定项目'))}</strong>"
        f"<span>{' · '.join(detail)}</span>"
        "</div>"
        "<div class=\"output-summary-meta\"><span>当前任务</span></div>"
        "</div>"
    )


def _tail_text_file(path: str, max_lines: int = 400) -> str:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def _run_log_text(run: Optional[Dict]) -> str:
    if not run:
        return "暂无运行日志"
    log_path = run.get("log_path")
    if log_path:
        content = _tail_text_file(log_path)
        if content.strip():
            return content
    steps = run.get("steps") or []
    if steps:
        return "\n".join(
            f"{item.get('time', '')}  {item.get('message', '')}".strip()
            for item in steps[-400:]
        )
    return "暂无运行日志"


def _download_status_meta(status: str) -> Tuple[str, str]:
    normalized = (status or "unknown").lower()
    return {
        "running": ("下载中", "running"),
        "success": ("已完成", "success"),
        "failed": ("失败", "failed"),
        "cancelled": ("已终止", "cancelled"),
    }.get(normalized, ("已写入", "written"))


def _history_runs(session: Optional[Dict]) -> List[Dict]:
    active_ids = _snapshot_active_run_ids(session)
    disk_runs = reconcile_stale_running_runs(active_ids)
    disk_by_id = {
        str(item.get("run_id") or ""): item
        for item in disk_runs
        if isinstance(item, dict) and item.get("run_id")
    }

    runs: List[Dict] = []
    seen = set()
    sources: List[Dict] = []
    if isinstance(session, dict):
        current = session.get("current_run")
        if isinstance(current, dict):
            sources.append(current)
        sources.extend(
            item for item in session.get("recent_runs", []) if isinstance(item, dict)
        )
    sources.extend(disk_runs)
    for run in sources:
        run_id = str(run.get("run_id") or "")
        if run_id and run_id in seen:
            continue
        if run_id:
            seen.add(run_id)
            # 若 GeneratorExit 已将终态写盘，而前端 session 快照仍停留在 running，则优先采用磁盘终态
            disk_item = disk_by_id.get(run_id)
            if (
                disk_item is not None
                and str(run.get("status") or "").lower() not in _TERMINAL_RUN_STATUSES
                and str(disk_item.get("status") or "").lower() in _TERMINAL_RUN_STATUSES
            ):
                run = disk_item
        runs.append(_normalize_run_status(run, active_ids))
    return runs


def _format_history_minute(raw_value: object, fallback: Optional[float] = None) -> str:
    try:
        value = datetime.fromisoformat(str(raw_value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        if fallback is None:
            return "—"
        value = datetime.fromtimestamp(fallback).astimezone()
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def _collect_download_history(
    session: Optional[Dict],
    *,
    limit: int = 300,
) -> List[Dict[str, object]]:
    rows: Dict[str, Dict[str, object]] = {}
    runs = _history_runs(session)
    for run in runs:
        status_label, status_code = _download_status_meta(str(run.get("status") or ""))
        file_status_label = "下载中" if status_code == "running" else "已完成"
        file_status_code = "running" if status_code == "running" else "success"
        run_id = str(run.get("run_id") or "")
        run_command = str(run.get("command") or "下载任务")
        run_project = str(run.get("project") or "")
        run_business = str(run.get("business") or "")
        run_time = _format_history_minute(run.get("started_at"))
        for artifact in run.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            raw_path = str(artifact.get("path") or "")
            if not raw_path:
                continue
            path = Path(raw_path)
            if (
                not path.is_file()
                or path.suffix.lower() not in DOWNLOAD_HISTORY_EXTS
            ):
                continue
            resolved = str(path.resolve())
            if resolved in rows:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            rows[resolved] = {
                "path": resolved,
                "name": path.name,
                "time": _format_history_minute(artifact.get("created_at"), stat.st_mtime),
                "mtime": stat.st_mtime,
                "status": file_status_label,
                "status_code": file_status_code,
                "size": _format_file_size(stat.st_size),
                "location": str(path.parent),
                "run_id": run_id,
                "command": run_command,
                "project": run_project,
                "business": run_business,
                "run_time": run_time,
                "run_status": status_label,
                "run_status_code": status_code,
            }

    # 所有已持久化但仍处于 running 的任务都要扫描，进程重启后也能找回部分文件。
    for run in runs:
        if str(run.get("status") or "") != "running":
            continue
        started = 0.0
        try:
            started = datetime.fromisoformat(
                str(run.get("started_at") or "").replace("Z", "+00:00")
            ).timestamp() - 2
        except (TypeError, ValueError):
            pass
        for raw_dir in run.get("output_dirs") or []:
            directory = Path(raw_dir)
            if not directory.is_dir():
                continue
            for path in directory.rglob("*"):
                if (
                    not path.is_file()
                    or path.suffix.lower() not in DOWNLOAD_HISTORY_EXTS
                ):
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_mtime < started:
                    continue
                resolved = str(path.resolve())
                rows.setdefault(
                    resolved,
                    {
                        "path": resolved,
                        "name": path.name,
                        "time": _format_history_minute(None, stat.st_mtime),
                        "mtime": stat.st_mtime,
                        "status": "下载中",
                        "status_code": "running",
                        "size": _format_file_size(stat.st_size),
                        "location": str(path.parent),
                        "run_id": str(run.get("run_id") or ""),
                        "command": str(run.get("command") or "下载任务"),
                        "project": str(run.get("project") or ""),
                        "business": str(run.get("business") or ""),
                        "run_time": _format_history_minute(run.get("started_at")),
                        "run_status": "下载中",
                        "run_status_code": "running",
                    },
                )

    # 首次升级或任务异常退出、历史未提交时，回退扫描默认下载目录。
    if not rows and DOWNLOADS_ROOT.is_dir():
        candidates = [
            path
            for path in DOWNLOADS_ROOT.rglob("*")
            if path.is_file()
            and path.suffix.lower() in DOWNLOAD_HISTORY_EXTS
            and _is_visible_file(path)
        ]
        candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        for path in candidates[:limit]:
            try:
                stat = path.stat()
            except OSError:
                continue
            resolved = str(path.resolve())
            rows[resolved] = {
                "path": resolved,
                "name": path.name,
                "time": _format_history_minute(None, stat.st_mtime),
                "mtime": stat.st_mtime,
                "status": "已完成",
                "status_code": "success",
                "size": _format_file_size(stat.st_size),
                "location": str(path.parent),
                "run_id": "",
                "command": "本地下载记录",
                "project": "",
                "business": "",
                "run_time": _format_history_minute(None, stat.st_mtime),
                "run_status": "已写入",
                "run_status_code": "written",
            }

    ordered = sorted(rows.values(), key=lambda row: float(row["mtime"]), reverse=True)
    return ordered[:limit]


def _task_history_html(session: Optional[Dict]) -> str:
    runs = _history_runs(session)
    chat_tasks = (
        session.get("chat_tasks")
        if isinstance(session, dict) and isinstance(session.get("chat_tasks"), dict)
        else {}
    )

    if not runs:
        return '<div class="download-history-empty">暂无历史任务记录</div>'

    in_chat_count = 0
    task_cards = []
    for run in runs:
        run_id = str(run.get("run_id") or "")
        chat_link = chat_tasks.get(run_id) if run_id else None
        in_chat = isinstance(chat_link, dict) and chat_link.get("turn_index") is not None
        if in_chat:
            in_chat_count += 1

        raw_user_msg = str((chat_link or {}).get("user_message") or "").strip()
        title = raw_user_msg or str(run.get("command") or "未命名任务").strip() or "未命名任务"
        status_label = _status_label(str(run.get("status") or ""))
        _, status_code = _download_status_meta(str(run.get("status") or ""))
        run_project = str(run.get("project") or "")
        run_business = str(run.get("business") or "")
        run_time = _format_history_minute(run.get("started_at"))

        # 统计该任务产生的历史文件（包含已被移走或删除的文件，避免记录静默消失）
        kind_counts: Dict[str, int] = {}
        missing_kind_counts: Dict[str, int] = {}
        artifact_rows: List[Tuple[str, str, str, Optional[str]]] = []
        seen_paths = set()
        for artifact in run.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            raw_path = str(artifact.get("path") or "")
            if not raw_path or raw_path in seen_paths:
                continue
            seen_paths.add(raw_path)
            path = Path(raw_path)
            exists = path.is_file()
            kind = str(artifact.get("kind") or "other").lower()
            kind_counts[kind] = kind_counts.get(kind, 0) + 1
            if not exists:
                missing_kind_counts[kind] = missing_kind_counts.get(kind, 0) + 1
            if kind in ("xlsx", "pptx", "txt", "zip") and len(artifact_rows) < 3:
                token = _register_file_selection_target(str(path.resolve())) if exists else None
                suffix = path.suffix.lstrip(".").upper() or kind.upper()
                artifact_rows.append((suffix, path.name, raw_path, token))

        artifact_parts = []
        report_cnt = (
            kind_counts.get("xlsx", 0)
            + kind_counts.get("pptx", 0)
            + kind_counts.get("txt", 0)
        )
        if report_cnt:
            artifact_parts.append(f"{report_cnt} 个报表/PPT")
        if kind_counts.get("zip", 0):
            artifact_parts.append(f"{kind_counts['zip']} 个压缩包")
        img_cnt = kind_counts.get("image", 0)
        if img_cnt:
            missing_img = missing_kind_counts.get("image", 0)
            if missing_img >= img_cnt:
                artifact_parts.append(f"{img_cnt} 张图片（已移走或删除）")
            elif missing_img > 0:
                artifact_parts.append(f"{img_cnt} 张图片（{missing_img} 张已移走或删除）")
            else:
                artifact_parts.append(f"{img_cnt} 张图片")

        steps = run.get("steps") or []
        last_step = ""
        if steps and isinstance(steps[-1], dict):
            step_text = str(steps[-1].get("message") or "").strip()
            if step_text and step_text != "已接收任务，开始处理":
                last_step = step_text

        subtitle_parts = [part for part in (run_project, run_business, run_time) if part]
        subtitle_parts.extend(artifact_parts)
        if status_code == "running" and last_step:
            subtitle_parts.append(last_step)
        subtitle = " · ".join(subtitle_parts)

        if in_chat:
            turn_idx = int(chat_link["turn_index"])
            snippet = title[:36]
            action_html = (
                '<button type="button" class="history-jump-btn" '
                f'data-briefme-jump-turn="{turn_idx}" '
                f'data-briefme-jump-text="{html.escape(snippet, quote=True)}" '
                'title="跳转到上方对话框中对应的对话位置">'
                "跳转对话</button>"
            )
        else:
            action_html = (
                '<span class="history-session-tag" '
                'title="该记录来自之前的会话，不在当前对话窗口中">历史会话</span>'
            )

        file_chips = ""
        if artifact_rows:
            chips = []
            for suffix, fname, raw_path, token in artifact_rows:
                if token is not None:
                    chips.append(
                        '<div class="history-artifact-row">'
                        f'<span class="download-file-kind">{html.escape(suffix)}</span>'
                        f'<span class="history-artifact-name" title="{html.escape(raw_path, quote=True)}">'
                        f"{html.escape(fname)}</span>"
                        '<button type="button" class="download-open-folder" '
                        f'data-briefme-file-token="{html.escape(token, quote=True)}">'
                        "定位文件</button>"
                        "</div>"
                    )
                else:
                    missing_tip = f"原路径已不存在：{raw_path}"
                    chips.append(
                        '<div class="history-artifact-row is-missing">'
                        f'<span class="download-file-kind is-missing">{html.escape(suffix)}</span>'
                        f'<span class="history-artifact-name is-missing" '
                        f'title="{html.escape(missing_tip, quote=True)}">'
                        f"{html.escape(fname)}</span>"
                        '<span class="history-artifact-missing" '
                        f'title="{html.escape(missing_tip, quote=True)}">'
                        "已移走或删除</span>"
                        "</div>"
                    )
            file_chips = f'<div class="history-artifact-list">{"".join(chips)}</div>'

        task_cards.append(
            '<article class="download-task-card history-task-card">'
            '<header class="download-task-head history-task-head">'
            '<div class="download-task-title">'
            f'<strong title="{html.escape(title, quote=True)}">{html.escape(title)}</strong>'
            f'<span title="{html.escape(subtitle, quote=True)}">{html.escape(subtitle)}</span>'
            "</div>"
            '<div class="history-task-actions">'
            f'<span class="download-status {html.escape(status_code)}">'
            f"{html.escape(status_label)}</span>"
            f"{action_html}"
            "</div>"
            "</header>"
            f"{file_chips}"
            "</article>"
        )

    count_text = (
        f"共 {len(runs)} 条任务 · 当前对话 {in_chat_count} 条"
        if in_chat_count
        else f"共 {len(runs)} 条任务"
    )
    return (
        '<div class="download-history">'
        '<div class="download-history-head">'
        '<div class="download-history-title">'
        "<strong>历史任务记录</strong>"
        f"<span>{html.escape(count_text)}</span>"
        "</div>"
        '<button type="button" class="download-history-expand" '
        'data-briefme-expand-history="true">'
        '<span class="expand-label">展开查看</span>'
        '<span class="collapse-label">退出全屏</span>'
        "</button>"
        "</div>"
        '<div class="download-history-scroll">'
        f"{''.join(task_cards)}"
        "</div>"
        "</div>"
    )


def _download_history_html(session: Optional[Dict]) -> str:
    return _task_history_html(session)


def _download_progress_text(run: Optional[Dict]) -> str:
    if not isinstance(run, dict):
        return "等待运行状态更新"
    for raw_dir in run.get("output_dirs") or []:
        progress_path = Path(raw_dir) / "download_progress.json"
        try:
            payload = json.loads(progress_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        parts = []
        if payload.get("current_date"):
            parts.append(f"日期 {payload['current_date']}")
        if payload.get("current_truck"):
            parts.append(f"车辆 {payload['current_truck']}")
        for key, label in (
            ("saved", "已保存"),
            ("skipped", "跳过"),
            ("failed", "失败"),
        ):
            if payload.get(key) is not None:
                parts.append(f"{label} {payload.get(key)}")
        if parts:
            return " · ".join(parts)
    steps = run.get("steps") or []
    if steps and isinstance(steps[-1], dict):
        return str(steps[-1].get("message") or "等待运行状态更新")
    return "等待运行状态更新"


def _log_summary_html(run: Optional[Dict]) -> str:
    if not run:
        return (
            '<div class="current-task-status">'
            '<div class="current-task-status-title">当前任务状态</div>'
            '<div class="current-task-item current-task-item-empty">暂无任务</div>'
            "</div>"
        )
    current_step = _download_progress_text(run)
    command = str(run.get("command") or "当前任务")
    return (
        '<div class="current-task-status">'
        '<div class="current-task-status-title">当前任务状态</div>'
        '<div class="current-task-item">'
        '<div class="current-task-item-head">'
        f"<strong>{html.escape(command)}</strong>"
        f'<span class="download-status {html.escape(_download_status_meta(str(run.get("status") or ""))[1])}">'
        f"{html.escape(_status_label(str(run.get('status') or '')))}</span>"
        "</div>"
        '<div class="current-task-item-progress">'
        f"<span>{html.escape(current_step)}</span>"
        "</div>"
        "</div>"
        "</div>"
    )


def _artifact_history_html(
    run: Optional[Dict],
    files: List[str],
    *,
    title: str,
    empty_text: str,
    status_label: str,
) -> str:
    rendered_files = []
    for raw_path in files:
        path = Path(raw_path)
        suffix = path.suffix.lstrip(".").upper() or "FILE"
        try:
            stat = path.stat()
        except OSError:
            missing_tip = f"原路径已不存在：{raw_path}"
            rendered_files.append(
                '<div class="artifact-history-file download-file-item is-missing">'
                '<div class="download-file-main">'
                f'<span class="download-file-kind is-missing">{html.escape(suffix)}</span>'
                f'<strong title="{html.escape(missing_tip, quote=True)}">'
                f"{html.escape(path.name)}</strong>"
                '<span class="download-status missing">已移走或删除</span>'
                "</div>"
                '<div class="download-file-meta">'
                "<span>原路径已不存在</span>"
                "</div>"
                f'<div class="download-file-location" title="{html.escape(str(path.parent), quote=True)}">'
                f"{html.escape(str(path.parent))}</div>"
                '<div class="artifact-history-actions">'
                f'<span class="history-artifact-missing" title="{html.escape(missing_tip, quote=True)}">'
                "已移走或删除</span>"
                "</div>"
                "</div>"
            )
            continue
        selection_token = _register_file_selection_target(str(path.resolve()))
        download_url = _gradio_download_url(path)
        rendered_files.append(
            '<div class="artifact-history-file download-file-item">'
            '<div class="download-file-main">'
            f'<span class="download-file-kind">{html.escape(suffix)}</span>'
            f'<strong title="{html.escape(path.name, quote=True)}">'
            f"{html.escape(path.name)}</strong>"
            f'<span class="download-status success">{html.escape(status_label)}</span>'
            "</div>"
            '<div class="download-file-meta">'
            f"<span>{_format_history_minute(None, stat.st_mtime)}</span>"
            f"<span>{html.escape(_format_file_size(stat.st_size))}</span>"
            "</div>"
            f'<div class="download-file-location" title="{html.escape(str(path.parent), quote=True)}">'
            f"{html.escape(str(path.parent))}</div>"
            '<div class="artifact-history-actions">'
            '<a class="artifact-download-link" '
            f'href="{html.escape(download_url, quote=True)}">'
            "下载文件</a>"
            '<button type="button" class="download-open-folder" '
            f'data-briefme-file-token="{html.escape(selection_token, quote=True)}">'
            "定位文件</button>"
            "</div>"
            "</div>"
        )
    body = (
        f'<div class="artifact-history-list">{"".join(rendered_files)}</div>'
        if rendered_files
        else f'<div class="download-history-empty">{html.escape(empty_text)}</div>'
    )
    return (
        '<div class="download-history artifact-history">'
        '<div class="download-history-head">'
        '<div class="download-history-title">'
        f"<strong>{html.escape(title)}</strong>"
        f"<span>{len(rendered_files)} 个文件</span>"
        "</div>"
        "</div>"
        f'<div class="download-history-scroll">{body}</div>'
        "</div>"
    )


def _output_view(
    session: Optional[Dict],
) -> Tuple[str, str, str, List[Tuple[str, str]], str, str, str]:
    run = _active_run(session)
    product_files = (
        artifact_files_by_kind(run, {"xlsx", "pptx", "txt"}, include_missing=True)
        if run
        else []
    )
    package_files = (
        artifact_files_by_kind(run, {"zip"}, include_missing=True)
        if run
        else []
    )
    product_html = _artifact_history_html(
        run,
        product_files,
        title="最近生成的报表 / PPT",
        empty_text="本次任务暂未生成报表或 PPT",
        status_label="已生成",
    )
    package_html = _artifact_history_html(
        run,
        package_files,
        title="下载图片包",
        empty_text="本次任务暂未生成图片包",
        status_label="已完成",
    )
    return (
        _artifact_summary_html(run),
        product_html,
        _image_summary_html(run),
        image_items(run, limit=20) if run else [],
        package_html,
        _log_summary_html(run),
        _download_history_html(session),
    )


def _open_run_folder(session: Optional[Dict]) -> None:
    run = _active_run(session)
    if not run:
        raise gr.Error("当前还没有可打开的输出目录。")
    dirs = output_dirs(run)
    if not dirs:
        raise gr.Error("当前任务没有可用输出目录。")
    _open_download_dir(dirs[0])


# =====================================================================
# 聊天主回调
# =====================================================================
def _normalize_chat_history(history: list):
    normalized = []
    for item in history or []:
        if isinstance(item, dict) and "role" in item and "content" in item:
            normalized.append({"role": item["role"], "content": item.get("content") or ""})
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            user_text = (item[0] or "").strip()
            assistant_text = (item[1] or "").strip()
            if user_text:
                normalized.append({"role": "user", "content": user_text})
            if assistant_text:
                normalized.append({"role": "assistant", "content": assistant_text})
    return normalized


_CODE_OR_TILDE_RE = re.compile(
    r"(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`|\\~|(?<!~)~(?!~))"
)


def _escape_single_tilde_markdown(text: str) -> str:
    """转义正文里的单个 ~，防止 GFM 将 11-10~11-16、11-17~11-23 误解析为删除线。"""
    if not text or "~" not in text:
        return text

    def _replace(match: re.Match) -> str:
        token = match.group(0)
        return r"\~" if token == "~" else token

    return _CODE_OR_TILDE_RE.sub(_replace, text)


def _prepare_chatbot_history(history: list) -> list:
    prepared = []
    for item in _normalize_chat_history(history):
        if item.get("role") == "assistant" and isinstance(item.get("content"), str):
            prepared.append(
                {
                    "role": "assistant",
                    "content": _escape_single_tilde_markdown(item["content"]),
                }
            )
        else:
            prepared.append(item)
    return prepared


def append_message(message: str, history: list):
    history = _normalize_chat_history(history)
    message = (message or "").strip()
    if not message:
        return "", history, ""
    return "", history + [{"role": "user", "content": message}], message


def clear_chat(session: Optional[Dict] = None):
    next_session = copy.deepcopy(session or {})
    next_session["vpn_state"] = "unknown"
    next_session["messages"] = []
    next_session["chat_tasks"] = {}
    next_session.pop("pending_auth", None)
    return (
        "",
        [],
        _chat_head_html(running=False),
        next_session,
        _log_summary_html(_active_run(next_session)),
        _task_history_html(next_session),
    )


# 首次启动时只提示一次保存路径（同一进程内不重复打扰）
_FIRST_RUN_NOTICED = False


def first_run_path_notice(history: list):
    """初次运行：告知默认下载路径，并提示可按需自定义。"""
    global _FIRST_RUN_NOTICED
    history = _normalize_chat_history(history)
    if _FIRST_RUN_NOTICED:
        return history
    _FIRST_RUN_NOTICED = True

    saved_dir = _load_download_dir_preference()
    default_path = _resolve_download_dir(saved_dir)
    example_download_path = Path.home() / "Downloads" / "检判原图"
    history.append(
        {
            "role": "assistant",
            "content": (
                f"📁 **图像保存路径**：`{saved_dir}`\n\n"
                f"当前解析为：`{default_path}`\n\n"
                "该路径会被记住，下次打开时自动恢复。\n\n"
                "**是否需要自定义下载路径？**\n"
                "- 用默认：无需任何操作，直接发送任务即可\n"
                "- 要自定义：在左侧「图像保存路径」里填入目标目录（如 "
                f"`{example_download_path}`），再发送任务"
            ),
        }
    )
    return _prepare_chatbot_history(history)


# =====================================================================
# 快捷 prompt（左侧指令台）—— 点选后展示用途/改法说明并预览，再「填入输入框」
# =====================================================================
def _quick_prompt_catalog(
    current_day: Optional[date] = None,
) -> Dict[str, Dict[str, Dict[str, Tuple[str, str]]]]:
    """返回 {项目: {业务: {指令名: (待发送内容, 指令说明)}}}。"""
    day = current_day or date.today()
    yesterday = (day - timedelta(days=1)).strftime("%Y-%m-%d")
    week_start = (day - timedelta(days=7)).strftime("%Y-%m-%d")
    today_s = day.strftime("%Y-%m-%d")
    complete_week_start, complete_week_end = last_complete_7_days(day)
    prev_end_date = date.fromisoformat(complete_week_start) - timedelta(days=1)
    prev_week_start = (prev_end_date - timedelta(days=6)).strftime("%Y-%m-%d")
    prev_week_end = prev_end_date.strftime("%Y-%m-%d")

    help_commands: Dict[str, Tuple[str, str]] = {
        "全部功能与典型用法": (
            "请列出你支持的所有功能和典型用法示例。"
            "分【打包带钢卷 @ 永锋】【烧结矿颗粒度 @ 永锋】【检判原图下载与上传 @ 永锋】【废钢扣杂准确率核对 @ 永锋】"
            "【废钢检判 @ 镔鑫】【球机图像下载 @ 镔鑫】【用友检判统计 @ 镔鑫】"
            "【检判原图下载 @ 盛隆】【废钢检判 @ 盛隆】回答。",
            "列出这个助手能做的所有事情，并给出每项的示例指令。",
        ),
    }
    return {
        "永锋钢铁": {
            "打包带钢卷": {
                "昨日打包带情况": (
                    "发昨天的打包带情况",
                    "统计昨天打包了多少钢卷，其中捆扎正常、异常、没识别出来的各有多少。想看别的日期，把「昨天」改成具体日期即可。",
                ),
                "下载昨日打包带异常图": (
                    "下载昨天打包带的异常图片",
                    "把捆扎道数不对的钢卷照片下载到本地，方便人工复查。想换日期，可改成某一天，或「A 到 B」一段日期。",
                ),
            },
            "烧结矿颗粒度": {
                "昨日准确率报表": (
                    f"生成 {yesterday} 的烧结矿颗粒度人工筛分 vs 视觉准确率报表",
                    "用化验室人工筛分的粒度结果，检验视觉系统测得准不准，导出对比 Excel。想看别的日期，改掉日期即可。",
                ),
                "区间（7天）准确率报表": (
                    f"生成并上传 {complete_week_start} 到 {complete_week_end} 的"
                    "烧结矿颗粒度人工筛分 vs 视觉准确率报表",
                    "用化验室人工筛分的粒度结果，检验视觉系统在一段时间内测得准不准，导出对比 Excel 并自动上传到腾讯文档。"
                    "默认最近 7 天（不含今天），想换时间段就改起止日期；如果只要本地报表不上传，删掉「并上传」即可。",
                ),
                "同步续传与恢复": (
                    "检查永锋烧结矿腾讯文档同步状态（续传、恢复与记录）",
                    "在对话内查看最近一次同步记录与备份状态，并按需展开续传、恢复或生成 TSV 兜底操作。",
                ),
            },
            "检判原图下载与上传": {
                "下载原图（昨日 / 指定日期）": (
                    f"下载 {yesterday} 的【永锋】检判原图",
                    "下载智能判级用的车辆照片，并自动整理成模型训练用的压缩包。想下载不连续的几天，日期之间用「、」隔开。",
                ),
                "下载原图（近 7 天 / 日期区间）": (
                    f"下载 {complete_week_start} 到 {complete_week_end} 的【永锋】检判原图",
                    "下载一段连续日期内智能判级用的车辆照片，并自动整理成模型训练用的压缩包。默认最近 7 天，想换时间段就改起止日期。",
                ),
                "上传数据集到金睛平台": (
                    f"上传 {yesterday} 的【永锋】数据集",
                    "把已下载好的训练压缩包上传到金睛平台（模型训练平台）。日期要和下载时一致；想一次上传多天，日期之间用「、」隔开。",
                ),
            },
            "废钢扣杂准确率核对": {
                "核对人工表并生成扣杂准确率表": (
                    "核对【永锋】人工检判表与视觉质检实绩，生成扣杂准确率表",
                    "先在下方「文件上传」放入人工检判表（Excel）。系统按日期和车牌找到同一车，比较视觉系统与人工扣的杂质重量，相差不超过 150 kg 算准确，最后给出准确率和明细表。",
                ),
            },
            "支持哪些指令": dict(help_commands),
        },
        "镔鑫钢铁": {
            "废钢检判": {
                "昨日废钢检判情况": (
                    f"发 {yesterday} 的【镔鑫】废钢检判情况",
                    "汇总昨天进厂的废钢车辆：AI 判断料型准不准、扣杂情况，直接在对话里给出文字结论。想看别的日期，改掉日期即可。",
                ),
                "近 7 天报表 + 错判图": (
                    f"导出 {complete_week_start} 到 {complete_week_end} 的"
                    "【镔鑫】废钢检判报表并下载错判图",
                    "导出一段时间的检判明细 Excel，同时下载 AI 判错的车辆照片。想换时间段就改起止日期；如果只要表格，就删掉「并下载错判图」。",
                ),
                "近 7 天 PPT 汇报页": (
                    f"按 {complete_week_start} 到 {complete_week_end} 的"
                    "【镔鑫】检判结果生成对应的 PPT 汇报页",
                    "把一段时间的检判结果做成一页可编辑的趋势图 PPT，可直接用于周报汇报。想换时间段就改起止日期。",
                ),
                "近 7 天各料型统计+汇报": (
                    f"统计 {complete_week_start} 到 {complete_week_end} 的"
                    "【镔鑫】各料型周度数据并导出报表",
                    "按废钢种类（重废、中废等）分别统计一段时间的识别情况，导出 Excel 并附一段总结。想换时间段就改起止日期。",
                ),
                "近 7 天废钢检判统计表+周报": (
                    f"生成并上传 {complete_week_start} 到 {complete_week_end} 的"
                    "【镔鑫】废钢检判统计表+周报",
                    "合并赛迪和用友数据，生成统计表 Excel 和周报文字，自动上传腾讯文档并截取周报高清图。"
                    "删掉「并上传」即可仅生成本地文件。",
                ),
            },
            "球机图像下载": {
                "下载球机原图（昨日 / 指定日期）": (
                    f"下载 {yesterday} 的【镔鑫】球机原图",
                    "下载球机拍的车辆照片，存到「下载路径/镔鑫球机原图/日期」，并自动生成训练压缩包。想下载不连续的几天，日期之间用「、」隔开。",
                ),
                "下载球机原图（近 7 天 / 日期区间）": (
                    f"下载 {complete_week_start} 到 {complete_week_end} 的【镔鑫】球机原图",
                    "下载一段连续日期内球机拍的车辆照片，存到「下载路径/镔鑫球机原图/日期」，并自动生成训练压缩包。默认最近 7 天，想换时间段就改起止日期。",
                ),
                "按天分别打包（全部日期）": (
                    "按天分别打包目录下全部已筛好的【镔鑫】多标签与分割包（每天各自存进当日 datasets）",
                    "先手动删掉不合格的照片再发送。每天单独重新打一套训练包，放回各自日期文件夹；重废1/2/3 分开。",
                ),
                "按天分别打包（指定日期）": (
                    f"按天分别打包 {yesterday} 的已筛【镔鑫】多标签与分割包",
                    "先手动删掉不合格的照片再发送。只重新打包指定日期的训练包，放回该日期文件夹；重废1/2/3 分开。想打包多天，日期之间用「、」隔开。",
                ),
                "跨天合并打包（合为一套包·重废合并）": (
                    "合并打包目录下全部已筛好的【镔鑫】多标签与分割包（跨天合并到一个目录，重废1/2/3合并为单项重废）",
                    "先手动删掉不合格的照片再发送。把所有日期的照片合成一套训练包，放在「合并数据集_首日至末日」；重废1/2/3 合为一类「重废」。每天原来的包不受影响。",
                ),
            },
            "用友检判统计": {
                "下载昨日检判结果图": (
                    f"下载 {yesterday} 的用友检判结果图片并生成统计 Excel",
                    "从用友系统下载昨天的检判结果图片，并生成统计 Excel。想看别的日期，改掉日期即可。",
                ),
                "下载近 7 天 / 区间检判结果图": (
                    f"下载 {week_start} 到 {today_s} 的用友检判结果图片并生成统计 Excel",
                    "从用友系统下载一段时间的检判结果图片，每天各生成一份统计 Excel。想换时间段就改起止日期。",
                ),
            },
            "支持哪些指令": dict(help_commands),
        },
        "盛隆钢铁": {
            "检判原图下载": {
                "下载原图（昨日 / 指定日期）": (
                    f"下载 {yesterday} 的【盛隆】检判原图",
                    "下载智能判级用的车辆照片，并自动生成分割训练包；多标签训练包要等人工筛完照片后再打。想下载不连续的几天，日期之间用「、」隔开。",
                ),
                "下载原图（近 7 天 / 日期区间）": (
                    f"下载 {complete_week_start} 到 {complete_week_end} 的【盛隆】检判原图",
                    "下载一段连续日期内智能判级用的车辆照片，并自动生成分割训练包；多标签训练包要等人工筛完照片后再打。默认最近 7 天，想换时间段就改起止日期。",
                ),
                "筛图后打包多标签（全部日期）": (
                    "确认打包保存目录下全部已筛完的【盛隆】废钢多标签分类数据集",
                    "人工删掉不合格照片后发送，用剩下的照片给每天生成一个多标签训练包（废钢多标签分类数据集.zip）。",
                ),
                "筛图后打包多标签（指定日期）": (
                    f"确认打包 {yesterday} 的【盛隆】废钢多标签分类数据集",
                    "人工删掉不合格照片后发送，只给指定日期生成多标签训练包（废钢多标签分类数据集.zip）。想打包多天，日期之间用「、」隔开。",
                ),
            },
            "废钢检判": {
                "昨日废钢检判情况": (
                    f"发 {yesterday} 的【盛隆】废钢检判情况",
                    "汇总昨天进厂的废钢车辆：AI 判断料型准不准、扣的杂质重量和人工是否一致，直接给出文字结论。想看别的日期，改掉日期即可。",
                ),
                "单周期检判报表（近 7 天）": (
                    f"导出 {complete_week_start} 到 {complete_week_end} 的"
                    "【盛隆】废钢检判报表",
                    "导出一段时间的检判明细 Excel（默认最近 7 天，不含今天），想换时间段就改起止日期。",
                ),
                "多周期累积主表（常规口径）": (
                    "生成【盛隆】多周期累积主表，把以下周期汇总到一个 xlsx："
                    f"{prev_week_start} 至 {prev_week_end}、"
                    f"{complete_week_start} 至 {complete_week_end}",
                    "把多个时间段（如每周一段）放进同一张 Excel，逐段对比准确率并累计。想增减时间段，时间段之间用「、」隔开。",
                ),
                "多周期累积主表（重废1/2/3归一化口径）": (
                    "生成【盛隆】重废1/2/3归一化准确率主表，把以下周期汇总到一个 xlsx"
                    "（排除人工不含重废1/2/3的车次）："
                    f"{prev_week_start} 至 {prev_week_end}、"
                    f"{complete_week_start} 至 {complete_week_end}",
                    "把多个时间段放进同一张 Excel 逐段对比并累计，但只用人工判为重废1/2/3 的车辆来算准确率。想增减时间段，时间段之间用「、」隔开；想把两段算作一个周期，句末加「其中 A 至 B、C 至 D 当作一个周期」。",
                ),
            },
            "支持哪些指令": dict(help_commands),
        },
    }


def _quick_prompts(
    current_day: Optional[date] = None,
) -> Dict[str, Dict[str, Dict[str, str]]]:
    catalog = _quick_prompt_catalog(current_day)
    return {
        project: {
            business: {
                command: text for command, (text, _hint) in commands.items()
            }
            for business, commands in businesses.items()
        }
        for project, businesses in catalog.items()
    }


def _quick_prompt_hint_html(hint: str) -> str:
    safe_hint = html.escape((hint or "").strip())
    if not safe_hint:
        return ""
    return (
        '<div class="cmd-hint">'
        '<span class="cmd-hint-tag">说明</span>'
        f"{safe_hint}"
        "</div>"
    )


# =====================================================================
# 设计令牌 + 主题 + CSS（浅色企业工作台）
#   L0 页面灰底 / L1 白底描边卡片 / L2 卡内分区 / L3 控件
# =====================================================================
THEME = gr.themes.Soft(
    primary_hue="blue",
    secondary_hue="orange",
    neutral_hue="slate",
    # 现场多为内网 / VPN，GoogleFont 取不到会静默回退，直接使用系统字体栈
    font=[
        "Source Han Sans SC",
        "Microsoft YaHei",
        "PingFang SC",
        "system-ui",
        "sans-serif",
    ],
    font_mono=["JetBrains Mono", "Consolas", "Menlo", "monospace"],
).set(
    body_background_fill="#f4f6f9",
    body_text_color="#0f172a",
    background_fill_primary="#ffffff",
    background_fill_secondary="#f8fafc",
    border_color_primary="#e3e8ef",
    border_color_accent="#1983F0",
    color_accent_soft="#eff6ff",
    panel_background_fill="#ffffff",
    block_background_fill="#ffffff",
    block_border_color="#e3e8ef",
    block_border_width="1px",
    block_label_background_fill="#ffffff",
    block_label_text_color="#475569",
    block_title_text_color="#0f172a",
    block_radius="12px",
    # 组件一律不投影：白框内部的按钮/选项下方不该出现深色阴影
    block_shadow="none",
    input_background_fill="#ffffff",
    input_border_color="#d8dee9",
    input_border_color_focus="#1983F0",
    input_border_width="1px",
    input_radius="10px",
    input_shadow="none",
    input_shadow_focus="0 0 0 3px rgba(25,131,240,.12)",
    button_primary_background_fill="#1983F0",
    button_primary_background_fill_hover="#0F6FD6",
    button_primary_border_color="#1983F0",
    button_primary_text_color="#ffffff",
    button_secondary_background_fill="#ffffff",
    button_secondary_background_fill_hover="#f1f5f9",
    button_secondary_border_color="#e3e8ef",
    button_secondary_text_color="#1e293b",
    button_large_radius="10px",
    button_small_radius="10px",
    shadow_drop="none",
    shadow_drop_lg="none",
)

CUSTOM_CSS = """
/* =========================================================
   BriefMe · 浅色企业工作台
   L0 页面灰底 / L1 白底描边卡片 / L2 卡内分区 / L3 控件
   ========================================================= */
:root {
    --bm-bg: #f4f6f9;
    --bm-card: #ffffff;
    --bm-border: #e3e8ef;
    --bm-divider: #eef1f5;
    --bm-soft: #f8fafc;
    --bm-navy: #1983F0;
    --bm-blue: #1983F0;
    --bm-blue-dark: #0F6FD6;
    --bm-blue-soft: #eff6ff;
    --bm-amber: #e08a1e;
    --bm-ok: #16a34a;
    --bm-fail: #dc2626;
    --bm-warn: #d97706;
    --bm-text: #0f172a;
    --bm-text-2: #475569;
    --bm-text-3: #94a3b8;
    --bm-radius: 12px;
    --bm-shadow: 0 1px 2px rgba(15,23,42,.05), 0 8px 24px rgba(15,23,42,.06);
}

/* ---------- L0 页面 ---------- */
.gradio-container {
    background: var(--bm-bg) !important;
    max-width: 1680px !important;
    width: 100% !important;
    margin: 0 auto !important;
    padding: 0 20px 28px !important;
    box-sizing: border-box !important;
    /* Gradio 默认 overflow:hidden，会让应用栏的 sticky 失效 */
    overflow: visible !important;
    font-family: "Source Han Sans SC", "Microsoft YaHei", "PingFang SC",
        system-ui, -apple-system, "Segoe UI", sans-serif !important;
    color: var(--bm-text);
}
footer { display: none !important; }

/* 纯 HTML 标签块：不占位、不加内边距 */
.gradio-container .bare {
    padding: 0 !important;
    margin: 0 !important;
    border: none !important;
    background: transparent !important;
    box-shadow: none !important;
    min-height: 0 !important;
}
.gradio-container .bare .prose {
    padding: 0 !important;
    max-width: 100% !important;
    color: inherit !important;
    line-height: 1.5 !important;
}
.gradio-container .bare .html-container {
    padding: 0 !important;
    margin: 0 !important;
}
.gradio-container .bare .prose p { margin: 0 !important; }

/* ---------- 顶部应用栏 ---------- */
.app-bar {
    position: sticky;
    top: 0;
    z-index: 30;
    align-items: center !important;
    gap: 16px !important;
    padding: 12px 18px !important;
    margin: 0 0 16px !important;
    flex-wrap: wrap !important;
    width: 100% !important;
    box-sizing: border-box !important;
    border: 0;
    border-bottom: 1px solid var(--bm-border);
    border-radius: 0;
    background: rgba(244, 246, 249, .92);
    box-shadow: none;
    -webkit-backdrop-filter: blur(10px);
    backdrop-filter: blur(10px);
}
/* 状态区整体不压缩：放不下时整列换行，而不是把 badge 折成两行 */
.app-bar .brand-col { flex: 1 1 0 !important; min-width: 280px !important; }
.app-bar .status-col {
    flex: 0 0 auto !important;
    width: max-content !important;
    max-width: 100% !important;
    min-width: 0 !important;
    margin-left: auto;
}
.app-bar .brand-col,
.app-bar .status-col {
    gap: 0 !important;
    padding: 0 !important;
    box-sizing: border-box !important;
}
.app-bar .brand-col { justify-content: flex-start; }
.app-bar .status-col { justify-content: flex-end; }
.brand { display: flex; align-items: center; gap: 0; min-width: 0; }
.brand-text {
    display: flex;
    flex-direction: column;
    gap: 5px;
    min-width: 0;
    transform: translateY(-2px);
}
.brand-title {
    font-size: 19px;
    font-weight: 700;
    line-height: 1.25;
    color: var(--bm-text);
    letter-spacing: .2px;
    white-space: nowrap;
}
.brand-title .brand-accent { color: var(--bm-navy); }
.brand-title .brand-sep { color: var(--bm-text-3); font-weight: 400; margin: 0 7px; }
.brand-sub { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.brand-org {
    font-size: 11.5px;
    font-weight: 600;
    color: var(--bm-navy);
    background: var(--bm-blue-soft);
    border: 1px solid #dbeafe;
    border-radius: 999px;
    padding: 1px 9px;
}
/* ---------- 状态灯 ---------- */
.status-row {
    align-items: center !important;
    justify-content: flex-end !important;
    gap: 8px !important;
    width: 100% !important;
    flex-wrap: nowrap !important;
}
.status-row .status-html { flex: 0 0 auto !important; min-width: 0 !important; }
.status-row .ghost-btn { flex: 0 0 auto !important; min-width: 0 !important; }
.status-bar {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 6px;
    flex-wrap: nowrap;
    white-space: nowrap;
}
.today-chip {
    padding: 3px 9px;
    border-radius: 999px;
    background: #eaf4fe;
    color: var(--bm-blue-dark);
    font-size: 12px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
}
.status-badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 8px;
    border-radius: 999px;
    background: var(--bm-card);
    border: 1px solid var(--bm-border);
    color: var(--bm-text-2);
    font-size: 12px;
    font-weight: 500;
    white-space: nowrap;
}
.status-badge b { font-weight: 600; }
.status-badge.ok b { color: var(--bm-ok); }
.status-badge.fail b { color: var(--bm-fail); }
.status-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    display: inline-block;
    background: var(--bm-text-3);
}
.status-dot.ok {
    background: var(--bm-ok);
    box-shadow: 0 0 0 3px rgba(22, 163, 74, .14);
    animation: bm-pulse 2.4s ease-in-out infinite;
}
.status-dot.fail { background: var(--bm-fail); box-shadow: 0 0 0 3px rgba(220, 38, 38, .12); }
.status-dot.warn { background: var(--bm-warn); box-shadow: 0 0 0 3px rgba(217, 119, 6, .14); }
@keyframes bm-pulse {
    0%, 100% { opacity: 1; }
    50% { opacity: .42; }
}
/* 统一按钮动效由 CHAT_KEYBOARD_JS 的单一状态机驱动。
   CSS 只负责颜色、边框和阴影，避免位移被多套动画同时控制。 */
.gradio-container button {
    transform-origin: center !important;
    box-shadow:
        0 1px 2px rgba(15, 23, 42, .06),
        0 2px 6px rgba(15, 23, 42, .035) !important;
    transition: box-shadow .18s ease;
}
.gradio-container button:where(:hover:not(:disabled)) {
    box-shadow:
        0 3px 10px rgba(15, 23, 42, .09),
        0 1px 3px rgba(15, 23, 42, .06) !important;
}
/* 操作按钮（刷新状态 / 清空对话 / 刷新日志）：描边 + 悬停 + 按压回弹 */
.ghost-btn {
    background: #ffffff !important;
    border: 1.5px solid #cbd8e6 !important;
    color: var(--bm-text-2) !important;
    font-weight: 600 !important;
    height: 32px !important;
    padding: 0 12px !important;
    border-radius: 10px !important;
    cursor: pointer !important;
    transition: border-color .15s, background .15s, color .15s,
        box-shadow .15s;
}
.ghost-btn::before {
    content: "\\21BB";
    margin-right: 6px;
    font-size: 13px;
    color: var(--bm-navy);
    opacity: .9;
}
.ghost-btn.refresh-btn::before {
    content: "";
    width: 14px;
    height: 14px;
    flex: 0 0 14px;
    margin-right: 6px;
    background-color: var(--bm-navy);
    opacity: .92;
    -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M3 12a9 9 0 0 1 15-6.7L21 8'/%3E%3Cpath d='M21 3v5h-5'/%3E%3Cpath d='M21 12a9 9 0 0 1-15 6.7L3 16'/%3E%3Cpath d='M3 21v-5h5'/%3E%3C/svg%3E") center / contain no-repeat;
    mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M3 12a9 9 0 0 1 15-6.7L21 8'/%3E%3Cpath d='M21 3v5h-5'/%3E%3Cpath d='M21 12a9 9 0 0 1-15 6.7L3 16'/%3E%3Cpath d='M3 21v-5h5'/%3E%3C/svg%3E") center / contain no-repeat;
    transition: transform .18s ease, opacity .18s ease;
}
.ghost-btn.refresh-btn:not(.is-refreshing):hover::before {
    opacity: 1;
    transform: rotate(18deg);
}
.ghost-btn.head-btn::before {
    content: "";
    width: 14px;
    height: 14px;
    flex: 0 0 14px;
    margin-right: 6px;
    background-color: var(--bm-navy);
    opacity: .92;
    -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M3 6h18'/%3E%3Cpath d='M8 6V4h8v2'/%3E%3Cpath d='M19 6l-1 14H6L5 6'/%3E%3Cpath d='M10 11v5'/%3E%3Cpath d='M14 11v5'/%3E%3C/svg%3E") center / contain no-repeat;
    mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M3 6h18'/%3E%3Cpath d='M8 6V4h8v2'/%3E%3Cpath d='M19 6l-1 14H6L5 6'/%3E%3Cpath d='M10 11v5'/%3E%3Cpath d='M14 11v5'/%3E%3C/svg%3E") center / contain no-repeat;
}
.ghost-btn.creds-btn::before {
    content: "";
    width: 14px;
    height: 14px;
    flex: 0 0 14px;
    margin-right: 6px;
    background-color: var(--bm-navy);
    opacity: .92;
    -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Crect x='3' y='11' width='18' height='11' rx='2' ry='2'/%3E%3Cpath d='M7 11V7a5 5 0 0 1 10 0v4'/%3E%3C/svg%3E") center / contain no-repeat;
    mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Crect x='3' y='11' width='18' height='11' rx='2' ry='2'/%3E%3Cpath d='M7 11V7a5 5 0 0 1 10 0v4'/%3E%3C/svg%3E") center / contain no-repeat;
}
.ghost-btn:hover {
    border-color: var(--bm-navy) !important;
    color: var(--bm-navy) !important;
    background: #f5f9ff !important;
    box-shadow: 0 2px 8px rgba(25, 131, 240, .16) !important;
}
.ghost-btn:active {
    background: #eaf4fe !important;
    box-shadow: none !important;
}
.ghost-btn:focus-visible {
    outline: none !important;
    box-shadow: 0 0 0 3px rgba(25, 131, 240, .22) !important;
}
/* 刷新状态时隐藏 Gradio 外置进度条，将等待动效收进按钮内部 */
.status-row .status-html [data-testid="status-tracker"] {
    display: none !important;
}
.status-row .status-html .html-container.pending {
    opacity: 1 !important;
}
.status-row:has(.status-html .html-container.pending) .ghost-btn.refresh-btn,
.ghost-btn.refresh-btn.status-refresh-btn.is-refreshing {
    cursor: progress !important;
    color: var(--bm-navy) !important;
    border-color: rgba(25, 131, 240, .55) !important;
    background: #f5f9ff !important;
    box-shadow: 0 0 0 3px rgba(25, 131, 240, .08) !important;
}
.status-row:has(.status-html .html-container.pending) .ghost-btn.refresh-btn::before,
.ghost-btn.refresh-btn.status-refresh-btn.is-refreshing::before,
.ghost-btn.refresh-btn.log-refresh-btn.is-refreshing::before {
    content: "";
    width: 14px;
    height: 14px;
    flex: 0 0 14px;
    margin-right: 6px;
    border-radius: 50%;
    background: conic-gradient(
        from 20deg,
        rgba(25, 131, 240, .06) 0deg,
        rgba(25, 131, 240, .22) 90deg,
        rgba(25, 131, 240, .58) 190deg,
        var(--bm-navy) 285deg,
        rgba(25, 131, 240, .08) 360deg
    );
    -webkit-mask: radial-gradient(
        farthest-side,
        transparent calc(100% - 2.5px),
        #000 calc(100% - 2px)
    );
    mask: radial-gradient(
        farthest-side,
        transparent calc(100% - 2.5px),
        #000 calc(100% - 2px)
    );
    animation: bm-win-spin .78s linear infinite;
    opacity: 1;
}
.log-refresh-btn.is-refreshing {
    cursor: progress !important;
    color: var(--bm-navy) !important;
    border-color: rgba(25, 131, 240, .55) !important;
    background: #f5f9ff !important;
}
@keyframes bm-win-spin {
    from { transform: rotate(0deg); }
    to { transform: rotate(360deg); }
}
@media (prefers-reduced-motion: reduce) {
    .status-dot.ok { animation: none; }
    .gradio-container button:where(:hover:not(:disabled)),
    .gradio-container .project-seg label:hover {
        translate: none !important;
        transition: none !important;
    }
    .status-row:has(.status-html .html-container.pending) .ghost-btn.refresh-btn::before,
    .ghost-btn.refresh-btn.status-refresh-btn.is-refreshing::before,
    .ghost-btn.refresh-btn.log-refresh-btn.is-refreshing::before {
        animation-duration: 1.8s;
    }
}

/* ---------- L1 卡片 ---------- */
.workspace {
    width: 100% !important;
    min-width: 0 !important;
    gap: 16px !important;
    align-items: flex-start !important;
    box-sizing: border-box !important;
}
.side-col, .main-col { gap: 16px !important; }
.gradio-container .card {
    background: var(--bm-card) !important;
    border: 1px solid var(--bm-border) !important;
    border-radius: var(--bm-radius) !important;
    box-shadow: var(--bm-shadow) !important;
    padding: 0 !important;
    gap: 0 !important;
    overflow: hidden;
}
.gradio-container .card.card-flat { box-shadow: 0 1px 2px rgba(15, 23, 42, .04) !important; }
/* Gradio Group 内部用描边色铺了一层底，卡片已自带 1px 边框，这里清掉 */
.gradio-container .card .styler {
    background: transparent !important;
    border: 0 !important;
    border-radius: inherit !important;
    padding: 0 !important;
    box-shadow: none !important;
}
/* Group 在 DOM 里是「外层 + 内层」两层同名容器，避免双重描边与阴影 */
.gradio-container .card .card {
    border: none !important;
    box-shadow: none !important;
}
/* 常展开的设置卡：卡内自带标题栏，无折叠箭头 */
.gradio-container .setting-card .card-body {
    padding: 12px 16px 14px !important;
    gap: 10px !important;
}
/* 上传投放区（Gradio 6 空态 = 整块可点击的 button） */
.gradio-container .card .block.upload-zone {
    border: 2px dashed #bfdbfe !important;
    border-radius: 12px !important;
    background: #f7fbff !important;
    min-height: 120px !important;
    height: 120px !important;
    padding: 0 !important;
    overflow: hidden !important;
    box-shadow:
        0 1px 3px rgba(15, 23, 42, .07),
        0 2px 7px rgba(25, 131, 240, .06) !important;
    cursor: pointer !important;
    transition: border-color .15s ease, background .15s ease, box-shadow .15s ease;
}
.gradio-container .card .block.upload-zone:hover {
    border-color: var(--bm-navy) !important;
    background: #eff7ff !important;
    box-shadow: 0 0 0 3px rgba(25, 131, 240, .10) !important;
}
.gradio-container .card .block.upload-zone:active { background: #e6f2ff !important; }
.gradio-container .card .block.upload-zone:focus-within {
    border-color: var(--bm-navy) !important;
    box-shadow: 0 0 0 3px rgba(25, 131, 240, .20) !important;
}
/* 空态按钮铺满投放区，内容居中 */
.gradio-container .upload-zone > button {
    width: 100% !important;
    min-height: 118px !important;
    height: 100% !important;
    padding: 16px 12px !important;
    display: flex !important;
    flex-direction: column !important;
    align-items: center !important;
    justify-content: center !important;
    background: transparent !important;
    border: none !important;
    box-shadow:
        0 1px 3px rgba(15, 23, 42, .07),
        0 2px 7px rgba(25, 131, 240, .06) !important;
    cursor: pointer !important;
}
/* 隐藏默认英文提示，换成中文（不改 Python 结构） */
.gradio-container .upload-zone > button .wrap {
    font-size: 0 !important;
    display: flex !important;
    flex-direction: column !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 6px !important;
    line-height: 1.5 !important;
    min-height: 0 !important;
    height: auto !important;
}
.gradio-container .upload-zone > button .wrap .or { display: none !important; }
.gradio-container .upload-zone > button .wrap::before {
    content: "拖拽文件到此处";
    font-size: 13px !important;
    font-weight: 600 !important;
    color: var(--bm-text) !important;
}
.gradio-container .upload-zone > button .wrap::after {
    content: "或点击选择 .xlsx 文件";
    font-size: 12px !important;
    color: var(--bm-text-3) !important;
}
.gradio-container .upload-zone > button .icon-wrap {
    width: 26px !important;
    height: 26px !important;
    color: var(--bm-navy) !important;
}
.gradio-container .upload-zone > button .icon-wrap svg {
    stroke: var(--bm-navy) !important;
}
/* 已选文件态：收起虚线大框，改为紧凑行式预览 */
.gradio-container .card .block.upload-zone:has(.file-preview) {
    border-style: solid !important;
    border-color: var(--bm-border) !important;
    background: var(--bm-soft) !important;
    min-height: 0 !important;
    height: auto !important;
    box-shadow: none !important;
    cursor: default !important;
}
.gradio-container .upload-zone .file-preview,
.gradio-container .upload-zone .file-preview-holder {
    background: transparent !important;
    border: none !important;
}
/* 保存路径输入框 */
.gradio-container .card .form { background: transparent !important; }
.gradio-container .path-input { padding: 0 !important; }
.gradio-container .path-input textarea,
.gradio-container .path-input input {
    height: 38px !important;
    min-height: 38px !important;
    max-height: 38px !important;
    padding: 7px 10px !important;
    border: 2px solid var(--bm-border) !important;
    border-radius: 10px !important;
    background: var(--bm-card) !important;
    box-shadow: none !important;
    font-size: 13px !important;
    font-weight: 500 !important;
    line-height: 20px !important;
    color: var(--bm-text-2) !important;
    -webkit-text-fill-color: var(--bm-text-2) !important;
    caret-color: var(--bm-text-2) !important;
    color-scheme: light !important;
    cursor: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='20' viewBox='0 0 16 20'%3E%3Cpath d='M4 2h8M8 2v16M4 18h8' fill='none' stroke='%230f172a' stroke-width='1.5' stroke-linecap='round'/%3E%3C/svg%3E") 8 10, text !important;
    box-sizing: border-box !important;
    white-space: pre !important;
    overflow-x: auto !important;
    overflow-y: hidden !important;
    overflow-wrap: normal !important;
    word-break: normal !important;
    resize: none !important;
    scrollbar-width: none !important;
    transition: border-color .15s ease, background .15s ease, box-shadow .15s ease;
}
.gradio-container .path-input textarea::placeholder,
.gradio-container .path-input input::placeholder {
    color: #8a9aab !important;
    -webkit-text-fill-color: #8a9aab !important;
    opacity: 1 !important;
}
.gradio-container .path-input textarea::-webkit-scrollbar,
.gradio-container .path-input input::-webkit-scrollbar {
    display: none !important;
    width: 0 !important;
    height: 0 !important;
}
.gradio-container .path-input textarea:hover,
.gradio-container .path-input input:hover {
    border-color: #bfdbfe !important;
    background: #f8fbff !important;
}
.gradio-container .path-input textarea:focus,
.gradio-container .path-input input:focus {
    border-color: var(--bm-navy) !important;
    background: var(--bm-card) !important;
    box-shadow: 0 0 0 3px rgba(25, 131, 240, .12) !important;
}
.path-actions {
    gap: 8px !important;
    flex-wrap: nowrap !important;
    margin-top: 2px !important;
}
.path-actions .path-action-btn {
    flex: 1 1 0 !important;
    min-width: 0 !important;
    height: 34px !important;
    padding: 0 10px !important;
    font-size: 12.5px !important;
    font-weight: 600 !important;
    transition: background .15s ease, border-color .15s ease,
        color .15s ease, box-shadow .15s ease;
}
.path-actions .path-action-btn.secondary {
    background: var(--bm-card) !important;
    border: 1.5px solid #cbd8e6 !important;
    color: var(--bm-text-2) !important;
    box-shadow:
        0 1px 3px rgba(15, 23, 42, .08),
        0 2px 7px rgba(25, 131, 240, .07) !important;
}
.path-actions .path-action-btn.secondary:hover {
    border-color: var(--bm-navy) !important;
    background: #f5f9ff !important;
    color: var(--bm-navy) !important;
}
/* 卡片内部一律不投影：选项、按钮、文件表格、输入框都不该在白框里压出深色影 */
.gradio-container .card label,
.gradio-container .card .block,
.gradio-container .card .wrap,
.gradio-container .card textarea,
.gradio-container .card input,
.gradio-container .card table,
.gradio-container .card tr,
.gradio-container .card .file-preview-holder,
.gradio-container .card .file-preview {
    box-shadow: none !important;
}
/* 路径操作按钮与快捷填入按钮：常驻轻阴影，悬停时增强 */
.gradio-container .card .path-actions button.path-action-btn,
.gradio-container .card .fill-btn {
    box-shadow:
        0 1px 3px rgba(15, 23, 42, .08),
        0 2px 7px rgba(25, 131, 240, .07) !important;
}
.gradio-container .card .path-actions button.path-action-btn:hover,
.gradio-container .card .fill-btn:hover {
    box-shadow: 0 3px 10px rgba(25, 131, 240, .18) !important;
}
.gradio-container .card .path-actions button.path-action-btn.secondary:hover {
    box-shadow: 0 2px 8px rgba(25, 131, 240, .14) !important;
}

.card-head {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 12px 16px !important;
    margin: 0 !important;
    min-height: 0 !important;
    border-bottom: 1px solid var(--bm-divider) !important;
    border-radius: 0 !important;
    background: transparent !important;
}
.card-head .head-left { flex: 1 1 0 !important; min-width: 0 !important; }
.card-head .head-btn {
    flex: 0 0 auto !important;
    min-width: 0 !important;
    width: auto !important;
    white-space: nowrap;
}
.card-title {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 14px;
    font-weight: 700;
    color: var(--bm-text);
    letter-spacing: .3px;
}
.card-title::before {
    content: "";
    width: 3px;
    height: 14px;
    border-radius: 2px;
    background: var(--bm-navy);
}
.chat-head-title-row {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
}
.chat-running-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 22px;
    padding: 0 9px;
    border: 1px solid #bfdbfe;
    border-radius: 999px;
    background: #eff6ff;
    color: var(--bm-blue-dark);
    font-size: 11px;
    font-weight: 600;
    line-height: 1;
    white-space: nowrap;
}
.chat-running-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--bm-blue);
    box-shadow: 0 0 0 3px rgba(25, 131, 240, .18);
    animation: bm-pulse 1.5s ease-in-out infinite;
    flex: 0 0 7px;
}
.card-note {
    margin-left: auto;
    font-size: 11.5px;
    color: var(--bm-text-3);
    letter-spacing: .3px;
}

/* ---------- L2 卡内分区 ---------- */
.card-body {
    display: flex;
    flex-direction: column;
    gap: 14px !important;
    padding: 14px 16px 16px !important;
    border: none !important;
    background: transparent !important;
}
.card-section {
    display: flex;
    flex-direction: column;
    gap: 6px !important;
    padding: 0 !important;
    border: none !important;
    background: transparent !important;
}
.card-section + .card-section {
    border-top: 1px solid var(--bm-divider) !important;
    padding-top: 12px !important;
}
.section-label {
    font-size: 11.5px;
    font-weight: 600;
    letter-spacing: .4px;
    color: var(--bm-text-2);
}
/* ---------- L3 控件：项目分段（2px）+ 选项列表（2px 描边圆角） ---------- */
.gradio-container .project-seg .wrap,
.gradio-container .opt-list .wrap {
    display: flex !important;
    gap: 8px !important;
    padding: 0 !important;
    border: none !important;
    background: transparent !important;
    box-shadow: none !important;
}
/* 保留 input 以便键盘与读屏可用，只做视觉隐藏 */
.gradio-container .project-seg input[type="radio"],
.gradio-container .opt-list input[type="radio"] {
    position: absolute !important;
    width: 1px !important;
    height: 1px !important;
    opacity: 0 !important;
    margin: 0 !important;
    padding: 0 !important;
    pointer-events: none !important;
}
.gradio-container .project-seg label:has(input:focus-visible),
.gradio-container .opt-list label:has(input:focus-visible) {
    outline: 2px solid #93c5fd;
    outline-offset: 1px;
}

/* 项目：三段式，2px 描边（比选项行细一档） */
.gradio-container .project-seg {
    overflow: visible !important;
    scrollbar-width: none !important;
    -ms-overflow-style: none !important;
}
.gradio-container .project-seg .wrap {
    flex-wrap: nowrap !important;
    overflow: visible !important;
    scrollbar-width: none !important;
    -ms-overflow-style: none !important;
}
.gradio-container .project-seg::-webkit-scrollbar,
.gradio-container .project-seg .wrap::-webkit-scrollbar {
    display: none !important;
    width: 0 !important;
    height: 0 !important;
}
.gradio-container .project-seg label {
    flex: 1 1 0;
    min-width: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 8px 4px !important;
    border: 2px solid var(--bm-border) !important;
    border-radius: 10px !important;
    background: var(--bm-card) !important;
    color: var(--bm-text-2) !important;
    font-size: 13px !important;
    font-weight: 600 !important;
    text-align: center;
    cursor: pointer;
    box-shadow:
        0 1px 3px rgba(15, 23, 42, .07),
        0 2px 7px rgba(25, 131, 240, .06) !important;
    transition: background .15s ease, color .15s ease, border-color .15s ease,
        box-shadow .15s ease;
}
.gradio-container .project-seg label:hover {
    border-color: var(--bm-navy) !important;
    background: #f5f9ff !important;
    color: var(--bm-navy) !important;
    box-shadow: 0 2px 8px rgba(25, 131, 240, .16) !important;
}
.gradio-container .project-seg label:active {
    background: #eaf4fe !important;
    box-shadow: none !important;
}
.gradio-container .project-seg label.selected,
.gradio-container .project-seg label:has(input:checked) {
    background: #f5f9ff !important;
    border-color: var(--bm-navy) !important;
    color: var(--bm-navy) !important;
    font-weight: 700 !important;
}
/* 分段项内部文本严格居中（含选中态加粗，避免字重变化导致视觉偏移） */
.gradio-container .project-seg label,
.gradio-container .project-seg label > span {
    text-align: center !important;
    justify-content: center !important;
    padding-left: 0 !important;
    padding-right: 0 !important;
    margin: 0 !important;
}
.gradio-container .project-seg label > span {
    display: block !important;
    width: 100% !important;
    line-height: 1.3 !important;
}

/* 业务 / 指令：与项目区使用同一套字号和控件语言 */
.gradio-container .task-dropdown {
    min-height: 0 !important;
    padding: 0 !important;
    border: 0 !important;
    background: transparent !important;
    box-shadow: none !important;
}
.gradio-container .task-dropdown .wrap {
    min-height: 36px !important;
    height: 36px !important;
    padding: 0 6px 0 13px !important;
    border: 2px solid var(--bm-border) !important;
    border-radius: 10px !important;
    background: var(--bm-card) !important;
    box-shadow: none !important;
    transition: background .15s ease, border-color .15s ease, box-shadow .15s ease;
}
.gradio-container .task-dropdown .wrap:hover {
    border-color: #bfdbfe !important;
    background: #f8fbff !important;
}
.gradio-container .task-dropdown .wrap:focus-within {
    border-color: var(--bm-navy) !important;
    box-shadow: 0 0 0 3px rgba(25, 131, 240, .12) !important;
}
.gradio-container .task-dropdown .wrap-inner {
    width: 100% !important;
    height: 100% !important;
    padding: 0 !important;
    gap: 0 !important;
    border: 0 !important;
    background: transparent !important;
    box-shadow: none !important;
}
.gradio-container .task-dropdown .secondary-wrap {
    display: flex !important;
    flex: 1 1 auto !important;
    width: 100% !important;
    min-width: 0 !important;
    align-items: center !important;
    position: relative !important;
    gap: 0 !important;
    padding: 0 0 0 4px !important;
    margin: 0 !important;
}
.gradio-container .task-dropdown input {
    width: 100% !important;
    min-width: 0 !important;
    flex: 1 1 auto !important;
    margin: 0 !important;
    padding: 0 22px 0 0 !important;
    border: 0 !important;
    font-size: 13px !important;
    font-weight: 600 !important;
    color: var(--bm-text-2) !important;
    background: transparent !important;
    box-shadow: none !important;
    caret-color: transparent !important;
}
.gradio-container .task-dropdown .icon-wrap {
    position: absolute !important;
    display: grid !important;
    top: 50% !important;
    right: 0 !important;
    width: 14px !important;
    height: 14px !important;
    flex: 0 0 14px !important;
    place-items: center !important;
    margin: 0 !important;
    transform: translateY(-50%);
    pointer-events: none !important;
    color: var(--bm-text-2) !important;
}
.gradio-container .task-dropdown .icon-wrap svg {
    display: none !important;
}
.gradio-container .task-dropdown .icon-wrap::after {
    content: "";
    display: block !important;
    width: 14px;
    height: 14px;
    background: currentColor !important;
    -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E") center / 14px 14px no-repeat;
    mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E") center / 14px 14px no-repeat;
    transform: rotate(0deg);
    transition: transform .16s ease;
}
.gradio-container .task-dropdown:has(input[aria-expanded="true"]) .icon-wrap::after {
    transform: rotate(180deg);
}
.gradio-container .task-dropdown,
.gradio-container .task-dropdown * {
    -webkit-user-select: none !important;
    user-select: none !important;
    -webkit-user-drag: none !important;
}
.gradio-container .task-dropdown input::selection,
.gradio-container .task-dropdown *::selection {
    color: inherit !important;
    background: transparent !important;
}
.gradio-container .task-dropdown input::-moz-selection,
.gradio-container .task-dropdown *::-moz-selection {
    color: inherit !important;
    background: transparent !important;
}
.gradio-container .task-dropdown .token-remove {
    display: none !important;
}
.gradio-container .task-dropdown .options {
    max-height: min(330px, calc(100vh - 32px)) !important;
    margin-top: 12px !important;
    display: flex !important;
    flex-direction: column !important;
    gap: 4px !important;
    padding: 5px !important;
    overflow-y: auto !important;
    border: 1px solid rgba(203, 213, 225, .92) !important;
    border-radius: 10px !important;
    background: rgba(255, 255, 255, .98) !important;
    box-shadow:
        0 14px 38px rgba(15, 23, 42, .18),
        0 2px 8px rgba(15, 23, 42, .08) !important;
    box-sizing: border-box !important;
    -webkit-backdrop-filter: blur(18px);
    backdrop-filter: blur(18px);
}
.gradio-container .task-dropdown .options.bm-dropdown-unrolling {
    overflow-y: hidden !important;
}
.gradio-container .task-dropdown .options .item {
    display: flex !important;
    width: 100% !important;
    align-items: center !important;
    gap: 10px !important;
    min-height: 36px !important;
    margin: 0 !important;
    padding: 6px 9px !important;
    border-radius: 7px !important;
    color: #24364b !important;
    background: transparent !important;
    box-shadow: none !important;
    font-size: 12.5px !important;
    text-align: left !important;
    cursor: pointer !important;
    transition: background .12s ease, color .12s ease;
    box-sizing: border-box !important;
}
.gradio-container .task-dropdown .options .item:hover {
    background: #f1f3f5 !important;
}
.gradio-container .task-dropdown .options .item.selected,
.gradio-container .task-dropdown .options .item[aria-selected="true"] {
    color: #1f2937 !important;
    background: #f3f4f6 !important;
    font-weight: 600 !important;
}
.gradio-container .task-dropdown .options .item.active:not(.selected):not([aria-selected="true"]):not(:hover) {
    color: #24364b !important;
    background: transparent !important;
    font-weight: 400 !important;
}
.gradio-container .task-dropdown .options .inner-item {
    display: block !important;
    width: 3px !important;
    height: 18px !important;
    flex: 0 0 3px !important;
    padding: 0 !important;
    overflow: hidden !important;
    border-radius: 3px !important;
    color: transparent !important;
    background: transparent !important;
    font-size: 0 !important;
}
.gradio-container .task-dropdown .options .item.selected .inner-item,
.gradio-container .task-dropdown .options .item[aria-selected="true"] .inner-item {
    background: var(--bm-navy) !important;
}
.gradio-container .task-dropdown .options .item.active:not(.selected):not([aria-selected="true"]) .inner-item {
    background: transparent !important;
}
.gradio-container .task-dropdown .options::-webkit-scrollbar { width: 7px; }
.gradio-container .task-dropdown .options::-webkit-scrollbar-thumb {
    border-radius: 10px;
    background: #cfd7e2;
}
.gradio-container .task-dropdown .options::-webkit-scrollbar-track { background: transparent; }

/* 业务 / 指令：同一套「一行一个 + 2px 描边圆角项」，行高更紧凑 */
.gradio-container .opt-list {
    padding: 0 !important;
    border: none !important;
    background: transparent !important;
    box-shadow: none !important;
    gap: 0 !important;
}
.gradio-container .opt-list > div { padding: 0 !important; }
.gradio-container .opt-list .wrap {
    flex-direction: column !important;
    flex-wrap: nowrap !important;
    gap: 6px !important;
    max-height: 232px;
    overflow-y: auto;
}
.gradio-container .opt-list label {
    display: flex;
    align-items: center;
    width: 100%;
    min-height: 0 !important;
    padding: 6px 10px !important;
    border: 2px solid var(--bm-border) !important;
    border-radius: 9px !important;
    background: var(--bm-card) !important;
    color: var(--bm-text-2) !important;
    font-size: 12.5px !important;
    font-weight: 500 !important;
    line-height: 1.35;
    cursor: pointer;
    transition: background .15s ease, color .15s ease, border-color .15s ease;
}
.gradio-container .opt-list label:hover {
    border-color: #bfdbfe !important;
    background: #f8fbff !important;
    color: var(--bm-navy) !important;
}
.gradio-container .opt-list label.selected,
.gradio-container .opt-list label:has(input:checked) {
    background: #f5f9ff !important;
    border-color: var(--bm-navy) !important;
    color: var(--bm-navy) !important;
    font-weight: 600 !important;
}
.gradio-container .opt-list .wrap::-webkit-scrollbar { width: 6px; }
.gradio-container .opt-list .wrap::-webkit-scrollbar-thumb {
    background: #d8dee9;
    border-radius: 3px;
}
.gradio-container .opt-list .wrap::-webkit-scrollbar-track { background: transparent; }

/* 预览 + 指令说明 + 填入按钮 */
.cmd-hint {
    margin-top: 2px;
    padding: 6px 10px;
    border-radius: 9px;
    background: #f5f9ff;
    border: 1px solid #dbeafe;
    color: var(--bm-text-2);
    font-size: 11.5px;
    line-height: 1.5;
    word-break: break-word;
}
.cmd-hint-tag {
    display: inline-block;
    margin-right: 6px;
    padding: 0 6px;
    border-radius: 999px;
    background: #e0edff;
    color: var(--bm-navy);
    font-size: 11px;
    font-weight: 600;
    vertical-align: 1px;
}
.preview-box textarea {
    font-size: 13px !important;
    line-height: 1.6 !important;
    color: var(--bm-text) !important;
    background: var(--bm-soft) !important;
    border: 1px solid #d8dee9 !important;
    border-radius: 10px !important;
    resize: vertical;
    box-shadow: none !important;
}
.gradio-container .preview-box,
.gradio-container .preview-box * {
    cursor: not-allowed !important;
}
.fill-btn {
    width: 100% !important;
    min-height: 36px !important;
    margin-top: 2px !important;
    font-weight: 600 !important;
    transition: background .15s ease, border-color .15s ease,
        color .15s ease, box-shadow .15s ease;
}

/* ---------- 对话卡片 ---------- */
.chatbot {
    border: none !important;
    background: transparent !important;
    padding: 0 !important;
    box-shadow: none !important;
}
/* Gradio 6 的真正气泡是 .message（bot / user 两种角色） */
.chatbot .message {
    font-size: 13.5px !important;
    line-height: 1.7 !important;
    padding: 10px 14px !important;
    border: 1px solid var(--bm-divider) !important;
    border-radius: 12px !important;
    background: var(--bm-soft) !important;
    color: var(--bm-text) !important;
}
.chatbot .message.bot,
.chatbot .message.assistant {
    border-radius: 12px 12px 12px 4px !important;
}
.chatbot .message.user {
    background: #eff6ff !important;
    border: 1px solid #8fc4f4 !important;
    color: var(--bm-text) !important;
    border-radius: 12px 12px 4px 12px !important;
    box-shadow: none !important;
}
/* Gradio 的内层 .message 只承载 Markdown，不再重复绘制第二层气泡 */
.chatbot .message > .message {
    padding: 0 !important;
    border: 0 !important;
    border-radius: 0 !important;
    background: transparent !important;
    box-shadow: none !important;
}
.chatbot .message.user > .message,
.chatbot .message.user [data-testid="user"],
.chatbot .message.user .prose {
    color: var(--bm-text) !important;
    background: transparent !important;
}
.chatbot .prose { color: inherit; }
@keyframes bm-chat-jump-pulse {
    0% {
        box-shadow: 0 0 0 0 rgba(25, 131, 240, 0.36);
        border-color: #1983F0 !important;
    }
    30% {
        box-shadow: 0 0 0 4px rgba(25, 131, 240, 0.24);
        border-color: #1983F0 !important;
    }
    100% {
        box-shadow: 0 0 0 0 rgba(25, 131, 240, 0);
    }
}
.chatbot .message-row.bm-chat-jump-highlight .message {
    animation: bm-chat-jump-pulse 1.8s ease-out !important;
}
.chatbot .message-row.bm-chat-jump-highlight .message > .message {
    animation: none !important;
}
.chat-empty { text-align: center; padding: 28px 12px; color: var(--bm-text-2); }
.chat-empty-title { font-size: 16px; font-weight: 700; color: var(--bm-text); margin-bottom: 6px; }
.chat-empty-sub { font-size: 13px; line-height: 1.7; margin-bottom: 10px; }
.chat-empty-eg {
    display: inline-block;
    font-size: 12.5px;
    color: var(--bm-navy);
    background: var(--bm-blue-soft);
    border: 1px solid #dbeafe;
    border-radius: 8px;
    padding: 6px 12px;
}
/* 终止分割线只做覆盖提示，不参与卡片高度计算，避免切换时推动输入区。 */
.gradio-container .block.chat-stop-divider-wrap {
    position: relative !important;
    display: block !important;
    width: 100% !important;
    height: 0 !important;
    min-height: 0 !important;
    max-height: 0 !important;
    margin: 0 !important;
    padding: 0 !important;
    border: 0 !important;
    overflow: visible !important;
    background: transparent !important;
    pointer-events: none !important;
    z-index: 4;
}
.gradio-container .block.chat-stop-divider-wrap > .html-container {
    height: 0 !important;
    min-height: 0 !important;
    margin: 0 !important;
    padding: 0 !important;
    overflow: visible !important;
}
.gradio-container .block.chat-stop-divider-wrap .prose.chat-stop-divider-wrap {
    position: static !important;
    display: block !important;
    width: auto !important;
    height: 0 !important;
    min-height: 0 !important;
    max-height: none !important;
    margin: 0 !important;
    padding: 0 !important;
    overflow: visible !important;
    opacity: 0;
    transform: translateY(4px);
    transition: opacity .18s ease, transform .18s ease;
}
.gradio-container .block.chat-stop-divider-wrap.is-visible .prose.chat-stop-divider-wrap {
    opacity: 1;
    transform: translateY(0);
}
.gradio-container .block.chat-stop-divider-wrap .chat-stop-divider {
    position: absolute;
    top: 0;
    left: 16px;
    right: 16px;
    display: flex;
    align-items: center;
    gap: 12px;
    color: var(--bm-text-3);
    font-size: 11.5px;
    line-height: 1;
    white-space: nowrap;
    transform: translateY(-50%);
}
.gradio-container .block.chat-stop-divider-wrap .chat-stop-divider::before,
.gradio-container .block.chat-stop-divider-wrap .chat-stop-divider::after {
    content: "";
    flex: 1 1 auto;
    height: 1px;
    background: #e2e8f0;
}

/* ---------- 永锋腾讯文档同步卡片 / 进度条 / 结果条（对齐 BriefMe 视觉体系） ---------- */
@keyframes bm-sinter-shimmer {
    0% { background-position: 200% 0; }
    100% { background-position: -200% 0; }
}
/* 隐藏 Gradio 默认悬浮 loading 胶囊与半透明闪烁，防止遮挡进度条 */
.sinter-progress-slot [data-testid="status-tracker"],
.sinter-result-slot [data-testid="status-tracker"] {
    display: none !important;
}
.sinter-progress-slot .html-container.pending,
.sinter-result-slot .html-container.pending {
    opacity: 1 !important;
}
.gradio-container .sinter-card {
    margin: 6px 0;
    padding: 14px 16px !important;
    border: 2px solid #cbd5e1;
    background: var(--bm-card);
    border-radius: var(--bm-radius);
    font-size: 13px;
    line-height: 1.55;
    overflow-wrap: anywhere;
    color: var(--bm-text-2);
    box-sizing: border-box !important;
    box-shadow: none !important;
    overflow: hidden;
}
/* 抵消 Gradio 6.16 .prose 对 button/pre 注入的 margin-bottom，防止同行按钮错位 */
.gradio-container .prose .sinter-card button,
.gradio-container .prose .sinter-card pre {
    margin: 0 !important;
    box-shadow: none !important;
}
/* Gradio 6 会把 elem_classes 同时挂在 .block 和内层 .prose 上：
   仅给外层 .block 加左右 16px 留白，严禁使用 > * 清零 padding 以免抹掉 .sinter-card 内边距。 */
.gradio-container .chat-card .block.sinter-progress-slot,
.gradio-container .chat-card .block.sinter-result-slot {
    padding: 6px 16px 10px !important;
    margin: 0 !important;
    overflow: visible !important;
    max-height: none !important;
    box-sizing: border-box !important;
}
.gradio-container .chat-card .block.sinter-progress-slot > .html-container,
.gradio-container .chat-card .block.sinter-result-slot > .html-container,
.gradio-container .chat-card .block.sinter-progress-slot .prose,
.gradio-container .chat-card .block.sinter-result-slot .prose {
    overflow: visible !important;
    max-height: none !important;
    padding: 0 !important;
    margin: 0 !important;
    width: 100% !important;
    box-sizing: border-box !important;
}
.gradio-container .chat-card .sinter-progress-slot .sinter-card,
.gradio-container .chat-card .sinter-result-slot .sinter-card {
    margin: 0 !important;
    width: 100% !important;
    box-sizing: border-box !important;
}
/* 中间步骤进度卡：沉稳 2px 外框 + 无框扁平步骤条 + 底部分割线提示，彻底去掉框套框 */
.gradio-container .sinter-card.sinter-progress {
    border: 2px solid #7ea9dc;
    background: var(--bm-card);
    box-shadow: none !important;
}
.gradio-container .sinter-card.sinter-progress.paused {
    border: 2px solid #d5ab60;
    background: var(--bm-card);
    box-shadow: none !important;
}
.sinter-progress-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
}
.sinter-head-left,
.sinter-head-meta {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
}
.sinter-status-pill {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    height: 24px;
    padding: 0 9px;
    border-radius: 8px;
    font-size: 12px;
    font-weight: 600;
    line-height: 1;
    box-sizing: border-box;
}
.sinter-status-pill strong {
    font-weight: 700;
    color: inherit;
}
.sinter-status-pill.is-running {
    background: var(--bm-blue-soft);
    border: 1px solid #bfdbfe;
    color: var(--bm-blue-dark);
}
.sinter-status-pill.is-paused {
    background: #fef7e6;
    border: 1px solid #ecc97e;
    color: #a16207;
}
.sinter-pulse-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex: 0 0 7px;
    background: var(--bm-blue);
    box-shadow: 0 0 0 2.5px rgba(25, 131, 240, .16);
    animation: bm-pulse 1.5s ease-in-out infinite;
}
.sinter-status-pill.is-paused .sinter-pulse-dot {
    background: var(--bm-warn);
    box-shadow: 0 0 0 2.5px rgba(217, 119, 6, .16);
    animation: none;
}
.sinter-stage-chip {
    font-size: 12px;
    font-weight: 600;
    color: var(--bm-text-2);
    font-variant-numeric: tabular-nums;
}
.sinter-card .sinter-eta {
    display: inline-flex;
    align-items: center;
    margin: 0;
    padding: 0;
    border-radius: 0;
    background: transparent;
    color: var(--bm-text-3);
    font-size: 12px;
    font-weight: 500;
    font-variant-numeric: tabular-nums;
}
.sinter-card .sinter-eta::after {
    content: "·";
    margin-left: 10px;
    color: #cbd5e1;
}
.sinter-card .sinter-time {
    display: inline-flex;
    align-items: center;
    padding: 0;
    border-radius: 0;
    background: transparent;
    color: var(--bm-text-2);
    font-size: 12px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
}
.sinter-card.paused .sinter-time {
    background: transparent;
    color: #a16207;
}
.sinter-bar-track {
    position: relative;
    display: block !important;
    width: 100%;
    height: 6px !important;
    margin: 12px 0 12px;
    border-radius: 999px;
    background: #e5edf7 !important;
    overflow: hidden;
}
.sinter-bar-fill {
    position: absolute;
    left: 0;
    top: 0;
    bottom: 0;
    display: block !important;
    height: 6px !important;
    min-height: 6px !important;
    border-radius: 999px;
    background-color: #1983F0 !important;
    background-image: linear-gradient(90deg, #1983F0 0%, #4aa3ff 50%, #1983F0 100%) !important;
    background-size: 200% 100%;
    animation: bm-sinter-shimmer 2.2s linear infinite;
    transition: width .45s cubic-bezier(.22, 1, .36, 1);
}
.sinter-bar-fill.is-p5  { width: 5% !important; }
.sinter-bar-fill.is-p10 { width: 10% !important; }
.sinter-bar-fill.is-p15 { width: 15% !important; }
.sinter-bar-fill.is-p20 { width: 20% !important; }
.sinter-bar-fill.is-p25 { width: 25% !important; }
.sinter-bar-fill.is-p30 { width: 30% !important; }
.sinter-bar-fill.is-p35 { width: 35% !important; }
.sinter-bar-fill.is-p40 { width: 40% !important; }
.sinter-bar-fill.is-p45 { width: 45% !important; }
.sinter-bar-fill.is-p50 { width: 50% !important; }
.sinter-bar-fill.is-p55 { width: 55% !important; }
.sinter-bar-fill.is-p60 { width: 60% !important; }
.sinter-bar-fill.is-p65 { width: 65% !important; }
.sinter-bar-fill.is-p70 { width: 70% !important; }
.sinter-bar-fill.is-p75 { width: 75% !important; }
.sinter-bar-fill.is-p80 { width: 80% !important; }
.sinter-bar-fill.is-p85 { width: 85% !important; }
.sinter-bar-fill.is-p90 { width: 90% !important; }
.sinter-bar-fill.is-p95 { width: 95% !important; }
.sinter-bar-fill.is-p100 { width: 100% !important; }
.sinter-card.paused .sinter-bar-track {
    background: #f6e7c8 !important;
}
.sinter-card.paused .sinter-bar-fill {
    background-color: #d97706 !important;
    background-image: none !important;
    animation: none;
}
.sinter-steps {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
    margin: 0 0 12px;
}
.sinter-steps.scrap-steps {
    grid-template-columns: repeat(6, minmax(0, 1fr));
}
@media (max-width: 720px) {
    .sinter-steps.scrap-steps {
        grid-template-columns: repeat(3, minmax(0, 1fr));
    }
}
.sinter-step {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 7px;
    padding: 6px 8px;
    border-radius: 8px;
    background: #f8fafc;
    border: 1px solid #dde6f0;
    font-size: 12.5px;
    line-height: 1.2;
    color: var(--bm-text-3);
    transition: background .2s ease, border-color .2s ease, color .2s ease;
}
.sinter-step-node {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 19px;
    height: 19px;
    flex: 0 0 19px;
    border-radius: 50%;
    font-style: normal;
    font-size: 11px;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
    background: #e6edf5;
    color: var(--bm-text-3);
}
.sinter-step.is-past {
    background: #edf8f1;
    border-color: #b4dfc4;
    color: #166534;
    font-weight: 600;
}
.sinter-step.is-past .sinter-step-node {
    background: #16a34a;
    color: #ffffff;
}
.sinter-step.is-current {
    background: var(--bm-blue-soft);
    border-color: #93c5fd;
    color: var(--bm-blue-dark);
    font-weight: 700;
}
.sinter-step.is-current .sinter-step-node {
    background: var(--bm-blue);
    color: #ffffff;
    box-shadow: 0 0 0 2.5px rgba(25, 131, 240, .16);
}
.sinter-card.paused .sinter-step.is-current {
    background: #fef7e6;
    border-color: #ecc97e;
    color: #a16207;
}
.sinter-card.paused .sinter-step.is-current .sinter-step-node {
    background: var(--bm-warn);
    box-shadow: 0 0 0 2.5px rgba(217, 119, 6, .16);
}
.sinter-progress-msg {
    padding: 10px 0 0;
    border-radius: 0;
    background: transparent;
    border: none;
    border-top: 1px solid var(--bm-divider);
    color: var(--bm-text-2);
    font-size: 12.5px;
    line-height: 1.55;
    white-space: pre-line;
}
.sinter-actions {
    justify-content: flex-end !important;
    align-items: center !important;
    gap: 8px !important;
    flex-wrap: wrap !important;
    padding: 2px 0 8px !important;
}
.chat-card .sinter-actions {
    padding: 2px 16px 12px !important;
    box-sizing: border-box !important;
    overflow: visible !important;
}
.gradio-container .sinter-action.is-hidden,
.sinter-actions:not(:has(.sinter-action:not(.is-hidden))),
.gradio-container .chat-card .block.sinter-progress-slot:not(:has(.sinter-card)),
.gradio-container .chat-card .block.sinter-result-slot:not(:has(.sinter-result)),
.sinter-progress-slot:not(:has(.sinter-card)),
.sinter-result-slot:not(:has(.sinter-result)) {
    display: none !important;
    padding: 0 !important;
    margin: 0 !important;
}
.gradio-container .sinter-actions button.sinter-action {
    flex: 0 0 auto !important;
    width: auto !important;
    min-width: 104px !important;
    height: 32px !important;
    min-height: 32px !important;
    padding: 0 14px !important;
    border-radius: 8px !important;
    font-size: 12.5px !important;
    font-weight: 600 !important;
    box-shadow: none !important;
    transition: background .15s ease, border-color .15s ease, color .15s ease;
}
.gradio-container .sinter-actions button.sinter-action-primary {
    background: var(--bm-blue) !important;
    border: 1px solid var(--bm-blue) !important;
    color: #ffffff !important;
    box-shadow: none !important;
}
.gradio-container .sinter-actions button.sinter-action-primary:hover {
    background: var(--bm-blue-dark) !important;
    border-color: var(--bm-blue-dark) !important;
    box-shadow: none !important;
}
.gradio-container .sinter-actions button.sinter-action-secondary {
    background: var(--bm-card) !important;
    border: 1px solid #cbd5e1 !important;
    color: var(--bm-text-2) !important;
    box-shadow: none !important;
}
.gradio-container .sinter-actions button.sinter-action-secondary:hover {
    background: #f5f9ff !important;
    border-color: var(--bm-blue) !important;
    color: var(--bm-blue) !important;
    box-shadow: none !important;
}
.gradio-container .sinter-actions button.sinter-action-stop {
    background: #fff5f2 !important;
    border: 1px solid #e6a896 !important;
    color: #c23608 !important;
    box-shadow: none !important;
}
.gradio-container .sinter-actions button.sinter-action-stop:hover {
    background: #D73800 !important;
    border-color: #D73800 !important;
    color: #ffffff !important;
    box-shadow: none !important;
}
/* 同步完成结果卡片：沉稳 2px 外框 + 统一 8px 内部圆角 + 全部控件零阴影、像素级齐平 */
.gradio-container .sinter-result {
    display: flex;
    flex-direction: column;
    gap: 12px;
    padding: 14px 16px !important;
    background: var(--bm-card);
    box-shadow: none !important;
    box-sizing: border-box !important;
    overflow: hidden;
}
.gradio-container .sinter-result.is-ok {
    border: 2px solid #74b48f;
    box-shadow: none !important;
}
.gradio-container .sinter-result.is-warn {
    border: 2px solid #d5ab60;
    box-shadow: none !important;
}
.gradio-container .sinter-result.is-fail {
    border: 2px solid #d68a8a;
    box-shadow: none !important;
}
.sinter-result-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
}
.sinter-result-status,
.sinter-result-actions {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
}
.sinter-result-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 24px;
    padding: 0 9px;
    border-radius: 8px;
    font-size: 12px;
    font-weight: 600;
    line-height: 1;
    box-sizing: border-box;
}
.sinter-result-pill.is-ok { background: #edf8f1; border: 1px solid #b4dfc4; color: #166534; }
.sinter-result-pill.is-warn { background: #fef7e6; border: 1px solid #ecc97e; color: #a16207; }
.sinter-result-pill.is-fail { background: #fef2f2; border: 1px solid #ebb5b5; color: #b91c1c; }
.sinter-result-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    flex: 0 0 6px;
    background: currentColor;
}
.sinter-result-pill.is-ok .sinter-result-dot { background: #15803d !important; }
.sinter-result-pill.is-warn .sinter-result-dot { background: #d97706 !important; }
.sinter-result-pill.is-fail .sinter-result-dot { background: #dc2626 !important; }
.sinter-result-meta {
    font-size: 12px;
    color: var(--bm-text-2);
    font-variant-numeric: tabular-nums;
}
/* 卡内所有按钮 / 链接 / 折叠头：绝对统一高度 30px、圆角 8px、零阴影、基线齐平、压过 Gradio .prose a 默认橙色与 :visited */
.gradio-container .sinter-result :is(a.sinter-link-btn, a.sinter-link-btn:visited, button.sinter-tool-btn, button.sinter-copy-text-btn, button.sinter-shot-copy-btn, a.sinter-shot-btn, a.sinter-shot-btn:visited, button.sinter-shot-btn, .sinter-result-details > summary) {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 5px !important;
    box-sizing: border-box !important;
    height: 30px !important;
    min-height: 30px !important;
    margin: 0 !important;
    padding: 0 12px !important;
    border: 1px solid #cbd5e1 !important;
    border-radius: 8px !important;
    background: #ffffff !important;
    color: var(--bm-text-2) !important;
    font-family: inherit !important;
    font-size: 12px !important;
    font-weight: 600 !important;
    line-height: 1 !important;
    white-space: nowrap !important;
    vertical-align: middle !important;
    text-decoration: none !important;
    box-shadow: none !important;
    cursor: pointer !important;
    list-style: none !important;
    transition: background .15s ease, border-color .15s ease, color .15s ease !important;
}
.gradio-container .sinter-result :is(a.sinter-link-btn, a.sinter-link-btn:visited, button.sinter-copy-text-btn, button.sinter-shot-copy-btn) {
    border-color: #93c5fd !important;
    background: var(--bm-blue-soft) !important;
    color: var(--bm-blue-dark) !important;
}
.gradio-container .sinter-result :is(a.sinter-link-btn, button.sinter-copy-text-btn, button.sinter-shot-copy-btn):hover,
.gradio-container .sinter-result :is(a.sinter-link-btn, button.sinter-copy-text-btn, button.sinter-shot-copy-btn):active {
    background: #dbeafe !important;
    border-color: var(--bm-blue) !important;
    color: var(--bm-blue-dark) !important;
    box-shadow: none !important;
}
.gradio-container .sinter-result :is(button.sinter-tool-btn, a.sinter-shot-btn, button.sinter-shot-btn, .sinter-result-details > summary):hover,
.gradio-container .sinter-result :is(button.sinter-tool-btn, a.sinter-shot-btn, button.sinter-shot-btn, .sinter-result-details > summary):active {
    background: #f5f9ff !important;
    border-color: var(--bm-blue) !important;
    color: var(--bm-blue) !important;
    box-shadow: none !important;
}
.gradio-container .sinter-result :is(.sinter-copy-text-btn, .sinter-shot-copy-btn).is-copied {
    background: #edf8f1 !important;
    border-color: #82be9b !important;
    color: #166534 !important;
    box-shadow: none !important;
}
.sinter-result-details {
    border-top: 1px solid var(--bm-divider);
    padding-top: 10px;
}
.sinter-result-details summary::-webkit-details-marker { display: none; }
.sinter-result-details summary::before {
    content: "▸";
    font-size: 11px;
    color: var(--bm-text-3);
    transition: transform .15s ease;
}
.sinter-result-details[open] summary::before {
    transform: rotate(90deg);
    color: var(--bm-blue);
}
.sinter-result-body {
    margin-top: 10px;
    max-height: 240px;
    overflow: auto;
    padding-right: 4px;
}
.sinter-summary-text {
    white-space: pre-line;
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--bm-soft);
    border: 1px solid var(--bm-divider);
    font-size: 12px;
    line-height: 1.6;
    color: var(--bm-text-2);
}
/* 上传后周报准确率文案与副表高清截图区：去套娃，仅保留单一清晰容器层级 */
.sinter-weekly {
    display: flex;
    flex-direction: column;
    gap: 12px;
    padding-top: 12px;
    border-top: 1px solid var(--bm-divider);
}
.sinter-weekly-copy {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 0;
    border-radius: 0;
    background: transparent;
    border: none;
    box-sizing: border-box;
    overflow: visible;
}
.sinter-weekly-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
}
.sinter-weekly-title-wrap {
    display: inline-flex;
    align-items: baseline;
    gap: 8px;
    flex-wrap: wrap;
}
.sinter-weekly-title {
    font-size: 12.5px;
    font-weight: 700;
    color: var(--bm-text);
}
.sinter-weekly-sub {
    font-size: 11.5px;
    color: var(--bm-text-3);
}
.sinter-weekly-text {
    margin: 0;
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--bm-soft);
    border: 1px solid var(--bm-border);
    font-family: inherit;
    font-size: 12.5px;
    line-height: 1.65;
    color: var(--bm-text);
    white-space: pre-wrap;
    word-break: break-word;
    user-select: all;
}
.sinter-weekly-shots {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
}
@media (max-width: 720px) {
    .sinter-weekly-shots {
        grid-template-columns: 1fr;
    }
}
.scrap-weekly-shots {
    display: grid;
    grid-template-columns: 1fr;
    gap: 12px;
    min-width: 0;
}
.scrap-weekly-shots .scrap-shot-all {
    grid-column: 1 / -1;
}
.gradio-container .sinter-result .scrap-weekly-shots .scrap-shot-frame {
    overflow: hidden;
    border-radius: 8px;
    border: 1px solid #dfe6ef;
    background: #ffffff;
    transition: border-color .15s ease;
}
.gradio-container .sinter-result .scrap-weekly-shots .scrap-shot-frame:hover {
    border-color: var(--bm-blue);
}
.gradio-container .sinter-result .scrap-weekly-shots a.sinter-shot-preview,
.gradio-container .sinter-result .scrap-weekly-shots a.sinter-shot-preview:hover {
    overflow: auto;
    max-width: 100%;
    max-height: 480px;
    border: none !important;
    border-radius: 0 !important;
}
.gradio-container .sinter-result .scrap-weekly-shots a.sinter-shot-preview::-webkit-scrollbar {
    width: 8px;
    height: 8px;
}
.gradio-container .sinter-result .scrap-weekly-shots a.sinter-shot-preview::-webkit-scrollbar-track {
    background: #f5f7fa;
}
.gradio-container .sinter-result .scrap-weekly-shots a.sinter-shot-preview::-webkit-scrollbar-thumb {
    background: #cbd5e1;
    border-radius: 4px;
}
.gradio-container .sinter-result .scrap-weekly-shots a.sinter-shot-preview::-webkit-scrollbar-thumb:hover {
    background: #94a3b8;
}
.scrap-weekly-shots .sinter-shot-preview img {
    width: max(100%, 1180px);
    max-width: none;
    height: auto;
    max-height: none;
    object-fit: contain;
}
.scrap-weekly-shots .sinter-shot-acc {
    padding: 2px 8px;
    border-radius: 12px;
    background: #e5efff;
}
.sinter-shot-card {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 12px;
    border-radius: 8px;
    background: var(--bm-soft);
    border: 1px solid var(--bm-border);
    min-width: 0;
    box-sizing: border-box;
    overflow: hidden;
}
.sinter-shot-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
}
.sinter-shot-name {
    font-size: 12.5px;
    font-weight: 700;
    color: var(--bm-text);
}
.sinter-shot-acc {
    padding: 0;
    border-radius: 0;
    background: transparent;
    border: none;
    color: var(--bm-blue-dark);
    font-size: 12px;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
}
.sinter-shot-meta {
    font-size: 11.5px;
    color: var(--bm-text-3);
    font-variant-numeric: tabular-nums;
}
.gradio-container .sinter-result a.sinter-shot-preview {
    display: block !important;
    overflow: hidden;
    border-radius: 8px;
    border: 1px solid #dfe6ef;
    background: #ffffff;
    box-shadow: none !important;
    text-decoration: none !important;
    transition: border-color .15s ease;
}
.gradio-container .sinter-result a.sinter-shot-preview:hover {
    border-color: var(--bm-blue);
    box-shadow: none !important;
}
.sinter-shot-preview img {
    display: block;
    width: 100%;
    max-height: 150px;
    object-fit: contain;
    object-position: top center;
    background: #ffffff;
}
.sinter-shot-actions {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    margin-top: auto;
    padding-top: 2px;
}
.sinter-shot-file {
    font-size: 11.5px;
    color: var(--bm-text-2);
    word-break: break-all;
}
.sinter-weekly-warn {
    padding: 8px 12px;
    border-radius: 8px;
    background: #fef7e6;
    border: 1px solid #ecc97e;
    color: #a16207;
    font-size: 12px;
}
/* 对话内按需显示的续传/恢复/TSV 操作条与同步管理块 */
.sinter-console-note {
    font-size: 12.5px;
    color: var(--bm-text-2);
    line-height: 1.55;
}
.sinter-tsv-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
}
@media (max-width: 720px) {
    .sinter-tsv-grid {
        grid-template-columns: 1fr;
    }
}
.sinter-tsv-block {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 12px;
    border-radius: 8px;
    background: var(--bm-soft);
    border: 1px solid var(--bm-border);
    min-width: 0;
    box-sizing: border-box;
    overflow: hidden;
}
.sinter-tsv-preview {
    font-size: 11.5px;
    line-height: 1.5;
    max-height: 86px;
    overflow: auto;
}
.chat-card .sinter-recovery-bar {
    justify-content: flex-end !important;
    align-items: center !important;
    gap: 8px !important;
    flex-wrap: wrap !important;
    padding: 2px 16px 12px !important;
    margin: 0 !important;
    box-sizing: border-box !important;
    overflow: visible !important;
}
.gradio-container .sinter-recovery-bar .sinter-rec-btn.is-hidden,
.sinter-recovery-bar:not(:has(.sinter-rec-btn:not(.is-hidden))) {
    display: none !important;
    padding: 0 !important;
    margin: 0 !important;
}
.gradio-container .sinter-recovery-bar button.sinter-rec-btn {
    flex: 0 0 auto !important;
    width: auto !important;
    height: 32px !important;
    min-height: 32px !important;
    padding: 0 13px !important;
    border-radius: 8px !important;
    border: 1px solid #cbd5e1 !important;
    background: var(--bm-card) !important;
    color: var(--bm-text-2) !important;
    font-size: 12.5px !important;
    font-weight: 600 !important;
    box-shadow: none !important;
    transition: background .15s ease, border-color .15s ease, color .15s ease;
}
.gradio-container .sinter-recovery-bar button.sinter-rec-btn:hover {
    background: #f5f9ff !important;
    border-color: var(--bm-blue) !important;
    color: var(--bm-blue) !important;
    box-shadow: none !important;
}
.gradio-container .sinter-recovery-bar button.sinter-rec-primary {
    background: var(--bm-blue) !important;
    border-color: var(--bm-blue) !important;
    color: #ffffff !important;
    box-shadow: none !important;
}
.gradio-container .sinter-recovery-bar button.sinter-rec-primary:hover {
    background: var(--bm-blue-dark) !important;
    border-color: var(--bm-blue-dark) !important;
    color: #ffffff !important;
    box-shadow: none !important;
}
.gradio-container .sinter-recovery-bar button.sinter-rec-stop {
    background: #fff5f2 !important;
    border-color: #e6a896 !important;
    color: #c23608 !important;
    box-shadow: none !important;
}
.gradio-container .sinter-recovery-bar button.sinter-rec-stop:hover {
    background: #D73800 !important;
    border-color: #D73800 !important;
    color: #ffffff !important;
    box-shadow: none !important;
}
/* 左侧同步记录与耗时分析 */
.sinter-sync-accordion {
    border: 1px solid var(--bm-border) !important;
    border-radius: var(--bm-radius) !important;
    background: var(--bm-card) !important;
    box-shadow: none !important;
}
.sync-overview {
    display: flex; flex-wrap: wrap; gap: 6px 12px; justify-content: space-between;
    background: var(--bm-blue-soft); color: var(--bm-blue-dark);
    border: 1px solid #dbeafe;
    padding: 10px 12px; border-radius: 10px; font-size: 13px;
}
.sync-overview div {flex-basis: 100%; color: var(--bm-text-2); font-size: 12px;}
.sync-history {display: grid; gap: 5px; white-space: normal;}
.sync-history header {display: flex; align-items: center; justify-content: space-between; gap: 8px;}
.sync-history .ok {color: var(--bm-ok);}
.sync-files {display: flex; gap: 8px; flex-wrap: wrap; margin-top: 4px;}
.gradio-container .sync-files button {
    display: inline-flex !important;
    align-items: center !important;
    height: 30px !important;
    margin: 0 !important;
    background: var(--bm-card) !important;
    color: var(--bm-text-2) !important;
    border: 1px solid #cbd5e1 !important;
    padding: 0 12px !important;
    font-size: 12px !important;
    font-weight: 600 !important;
    border-radius: 8px !important;
    box-shadow: none !important;
    cursor: pointer !important;
}
.gradio-container .sync-files button:hover {
    background: #f5f9ff !important;
    border-color: var(--bm-blue) !important;
    color: var(--bm-blue) !important;
    box-shadow: none !important;
}
.sync-history .attention {color: var(--bm-warn);}
.sync-note {color: var(--bm-text-2); font-size: 12px;}
.sync-error {padding: 8px 10px; background: #fff7ed; border: 1px solid #fed7aa; color: #9a3412; border-radius: 8px; font-size: 12px;}
.sync-analysis {margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--bm-divider);}
.sync-analysis header {display: flex; align-items: center; justify-content: space-between; font-size: 12.5px; color: var(--bm-text); margin-bottom: 4px;}
.sync-analysis summary {cursor: pointer; color: var(--bm-blue-dark); font-size: 12px; font-weight: 600; margin: 6px 0;}
.sync-stat {
    display: flex; flex-wrap: wrap; gap: 4px 8px; justify-content: space-between;
    margin: 7px 0; font-size: 12px; font-variant-numeric: tabular-nums;
}
.sync-stat div {flex-basis: 100%; background: #eaf2fc; height: 6px; border-radius: 999px; overflow: hidden;}
.sync-stat i {display: block; background: linear-gradient(90deg, var(--bm-blue), #4aa3ff); height: 100%; border-radius: 999px;}
.sync-counts {
    display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px;
}
.sync-count-chip {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 2px 9px; border-radius: 999px;
    background: var(--bm-soft); border: 1px solid var(--bm-border);
    font-size: 11.5px; color: var(--bm-text-2); font-variant-numeric: tabular-nums;
}
.sync-count-chip b {color: var(--bm-text); font-weight: 600;}
.sinter-upload-bar {
    justify-content: flex-end !important;
    align-items: center !important;
    gap: 10px !important;
    padding: 4px 16px 14px !important;
}
.gradio-container .sinter-upload-bar button.sinter-upload-btn {
    box-sizing: border-box !important;
    flex: 0 0 88px !important;
    width: 88px !important;
    height: 38px !important;
    padding: 0 18px !important;
    border: 1px solid var(--bm-border) !important;
    border-radius: 10px !important;
    background: var(--bm-card) !important;
    color: var(--bm-text-2) !important;
    font-size: 14px !important;
    font-weight: 600 !important;
    box-shadow: 0 1px 2px rgba(15,23,42,.05) !important;
    transition: background .15s ease, border-color .15s ease, box-shadow .15s ease;
}
.gradio-container .sinter-upload-bar button.sinter-upload-btn:hover {
    background: var(--bm-soft) !important;
    border-color: #b5c4d7 !important;
}
.gradio-container .sinter-upload-bar button#sinter-confirm {
    color: white !important;
    border-color: var(--bm-blue) !important;
    background: var(--bm-blue) !important;
    box-shadow: 0 2px 6px rgba(25,131,240,.18) !important;
}
.gradio-container .sinter-upload-bar button#sinter-confirm:hover {
    border-color: var(--bm-blue-dark) !important;
    background: var(--bm-blue-dark) !important;
}
.sinter-upload-bar .sinter-upload-btn:focus-visible {
    outline: 3px solid rgba(25,131,240,.3) !important;
    outline-offset: 2px;
}
/* 确认条始终挂载。没有待确认报表时，按钮和整行均不占空间。 */
.gradio-container .sinter-upload-bar .sinter-upload-btn.is-hidden,
.sinter-upload-bar:not(:has(.sinter-upload-btn:not(.is-hidden))) {
    display: none !important;
    padding: 0 !important;
}
.composer {
    align-items: flex-end !important;
    gap: 10px !important;
    padding: 12px 16px 14px !important;
    margin: 0 !important;
    border-top: 1px solid var(--bm-divider) !important;
    border-bottom-left-radius: inherit;
    border-bottom-right-radius: inherit;
    box-shadow: none !important;
}
.composer-input,
.composer-input .block,
.composer-input .wrap,
.composer-input .input-container,
.composer-input textarea {
    background: transparent !important;
    border: none !important;
    box-shadow: none !important;
    border-radius: 10px !important;
}
.composer-input textarea {
    font-size: 13.5px !important;
    line-height: 1.6 !important;
    padding: 10px 12px !important;
    border: 1px solid var(--bm-border) !important;
    background: var(--bm-soft) !important;
    color: var(--bm-text) !important;
    caret-color: var(--bm-text) !important;
    color-scheme: light !important;
    cursor: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='20' viewBox='0 0 16 20'%3E%3Cpath d='M4 2h8M8 2v16M4 18h8' fill='none' stroke='%230f172a' stroke-width='1.5' stroke-linecap='round'/%3E%3C/svg%3E") 8 10, text !important;
    transition: background .15s ease, border-color .15s ease, box-shadow .15s ease;
}
.composer-input textarea:focus {
    background: var(--bm-card) !important;
    border-color: var(--bm-blue) !important;
    box-shadow: 0 0 0 3px rgba(25, 131, 240, .15) !important;
}
.send-btn {
    flex: 0 0 46px !important;
    width: 100% !important;
    min-width: 0 !important;
    height: 46px !important;
    font-weight: 600 !important;
    transition: background .15s ease, border-color .15s ease,
        box-shadow .15s ease;
}
.send-btn:hover {
    background: var(--bm-blue-dark) !important;
    border-color: var(--bm-blue-dark) !important;
    box-shadow: 0 3px 10px rgba(25, 131, 240, .22) !important;
}
.send-btn:active {
    background: var(--bm-blue-dark) !important;
    box-shadow: none !important;
}
.send-actions {
    flex: 0 0 104px !important;
    min-width: 104px !important;
    gap: 6px !important;
    padding: 0 !important;
    justify-content: flex-start !important;
    align-self: stretch !important;
}
.send-actions .stop-btn {
    flex: 1 1 auto !important;
    width: 100% !important;
    height: auto !important;
    min-height: 0 !important;
    padding: 0 8px !important;
    border: 1px solid #D73800 !important;
    border-radius: 9px !important;
    background: #D73800 !important;
    color: #ffffff !important;
    font-size: 12px !important;
    font-weight: 600 !important;
    box-shadow:
        0 1px 3px rgba(15, 23, 42, .08),
        0 2px 7px rgba(215, 56, 0, .09) !important;
    transition: background .15s ease, border-color .15s ease,
        box-shadow .15s ease;
}
.send-actions .stop-btn:hover {
    border-color: #bd3100 !important;
    background: #bd3100 !important;
    color: #ffffff !important;
    box-shadow: 0 3px 10px rgba(215, 56, 0, .2) !important;
}
.send-actions .stop-btn:active {
    background: #a92c00 !important;
    border-color: #a92c00 !important;
    box-shadow: none !important;
}
.send-actions .stop-btn.is-idle,
.send-actions .stop-btn.is-idle:hover,
.send-actions .stop-btn.is-idle:active {
    border: 1px solid #e2e8f0 !important;
    background: #f8fafc !important;
    color: #94a3b8 !important;
    box-shadow: none !important;
    cursor: default !important;
    transform: none !important;
    translate: none !important;
}
.send-actions .stop-btn.is-stopping,
.send-actions .stop-btn.is-stopping:hover,
.send-actions .stop-btn.is-stopping:active {
    opacity: 1 !important;
    transform: none !important;
    translate: none !important;
    animation: none !important;
    border: 1px solid #D73800 !important;
    background: #fff5f2 !important;
    color: #D73800 !important;
    box-shadow: none !important;
    cursor: not-allowed !important;
    transition: none !important;
}
.send-actions .stop-btn.is-stopping::before {
    animation: none !important;
    scale: 1 !important;
    background: currentColor !important;
}
.send-actions .stop-btn::before {
    content: "";
    width: 8px;
    height: 8px;
    margin-right: 5px;
    border-radius: 2px;
    background: currentColor;
}

/* ---------- 底部停靠面板 ---------- */
.dock-card,
.dock,
.dock .tab-wrapper,
.dock .tabitem {
    width: 100% !important;
    max-width: 100% !important;
    min-width: 0 !important;
    box-sizing: border-box !important;
}
.dock { padding: 0 !important; background: transparent !important; overflow: hidden !important; }
.dock .tab-wrapper {
    display: flex !important;
    align-items: center !important;
    height: auto !important;
    min-height: 62px !important;
    max-height: none !important;
    padding: 12px 16px 16px !important;
    margin: 0 !important;
    border-bottom: 0 !important;
    box-shadow: none !important;
    box-sizing: border-box !important;
}
.dock .tab-wrapper::before,
.dock .tab-wrapper::after {
    display: none !important;
}
.dock .tabitem {
    border-top: 0 !important;
    box-shadow: none !important;
}
.dock .tab-container:not(.visually-hidden) {
    position: relative;
    isolation: isolate;
    display: inline-flex !important;
    align-items: center !important;
    flex: 0 0 auto !important;
    width: min(250px, 100%) !important;
    height: 36px !important;
    min-height: 36px !important;
    max-height: 36px !important;
    min-width: 0 !important;
    gap: 2px !important;
    padding: 3px !important;
    margin: 0 !important;
    overflow: hidden !important;
    border: 0 !important;
    border-radius: 11px !important;
    background: #dde2e8 !important;
    box-sizing: border-box !important;
}
.dock .tab-container:not(.visually-hidden)::before {
    content: "";
    position: absolute;
    z-index: 0;
    top: 4px;
    left: 3px;
    width: calc((100% - 10px) / 3);
    height: 28px;
    border-radius: 8px;
    background: var(--bm-navy);
    box-shadow: 0 2px 7px rgba(25, 131, 240, .22);
    pointer-events: none;
    transition: transform .28s cubic-bezier(.2, .8, .2, 1);
}
.dock .tab-container:not(.visually-hidden):has(button:nth-child(2).selected)::before {
    transform: translateX(calc(100% + 2px));
}
.dock .tab-container:not(.visually-hidden):has(button:nth-child(3).selected)::before {
    transform: translateX(calc(200% + 4px));
}
.dock .tab-container:not(.visually-hidden) button {
    position: relative;
    z-index: 1;
    display: inline-flex !important;
    flex: 1 1 0 !important;
    align-items: center !important;
    justify-content: center !important;
    width: auto !important;
    height: 28px !important;
    min-height: 28px !important;
    max-height: 28px !important;
    padding: 0 !important;
    margin: 0 !important;
    font-size: 12.5px !important;
    font-weight: 600 !important;
    line-height: 1.2 !important;
    color: var(--bm-text-2) !important;
    border: 0 !important;
    border-radius: 8px !important;
    background: transparent !important;
    box-shadow: none !important;
    transition: color .15s ease, background .15s ease, box-shadow .15s ease;
}
.dock .tab-container:not(.visually-hidden) button:hover {
    color: var(--bm-navy) !important;
    background: rgba(255, 255, 255, .72) !important;
}
.dock .tab-container:not(.visually-hidden) button.selected {
    color: #ffffff !important;
    background: transparent !important;
    box-shadow: none !important;
}
.dock .tab-container:not(.visually-hidden) button::before,
.dock .tab-container:not(.visually-hidden) button::after {
    display: none !important;
}
.dock .tabitem {
    height: 444px !important;
    min-height: 444px !important;
    max-height: 444px !important;
    padding: 14px 16px !important;
    overflow: hidden !important;
    box-sizing: border-box !important;
}
#log_textbox {
    height: 250px !important;
    min-height: 250px !important;
    max-height: 250px !important;
}
.artifact-grid { gap: 12px !important; }
.output-content-panel {
    width: 100% !important;
    height: 416px !important;
    max-height: 416px !important;
    gap: 10px !important;
    padding: 0 !important;
    box-sizing: border-box !important;
}
.output-summary-html {
    padding: 0 !important;
    margin: 0 !important;
}
.output-content-panel > .output-summary-html {
    flex: 0 0 58px !important;
    width: 100% !important;
    height: 58px !important;
    min-height: 58px !important;
}
.output-content-panel > .output-summary-html .html-container,
.output-content-panel > .output-summary-html .prose {
    width: 100% !important;
    height: 100% !important;
    padding: 0 !important;
    margin: 0 !important;
}
.output-summary {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    min-height: 38px;
    width: 100%;
    padding: 7px 10px;
    border: 1px solid #e8edf3;
    border-radius: 9px;
    background: #f8fafc;
    box-sizing: border-box;
}
.output-summary-main,
.output-summary-meta {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
}
.output-summary-main strong {
    overflow: hidden;
    color: var(--bm-text);
    font-size: 12px;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.output-summary-main span,
.output-summary-meta span {
    color: var(--bm-text-3);
    font-size: 10.5px;
}
.output-summary-meta span:first-child {
    padding: 2px 7px;
    border-radius: 999px;
    color: var(--bm-blue-dark);
    background: var(--bm-blue-soft);
}
.output-empty {
    display: flex;
    min-height: 38px;
    align-items: center;
    justify-content: center;
    color: var(--bm-text-3);
    font-size: 11px;
}
.output-artifact-files,
.output-zip-files {
    display: flex !important;
    min-height: 0 !important;
    flex: 1;
    padding: 0 !important;
    overflow: hidden !important;
    border: 0 !important;
    background: transparent !important;
    box-shadow: none !important;
}
.output-artifact-files .html-container,
.output-artifact-files .prose,
.output-zip-files .html-container,
.output-zip-files .prose {
    display: flex !important;
    flex-direction: column !important;
    width: 100% !important;
    height: 100% !important;
    max-width: none !important;
    min-height: 0 !important;
    padding: 0 !important;
    margin: 0 !important;
}
.output-action-btn {
    width: max-content !important;
    min-width: 104px !important;
    height: 32px !important;
    align-self: flex-end !important;
    padding: 0 12px !important;
    font-size: 11.5px !important;
    font-weight: 600 !important;
}
.output-gallery {
    flex: 1;
    min-height: 120px !important;
    padding: 0 !important;
    border: 0 !important;
    background: transparent !important;
    box-shadow: none !important;
}
.output-image-panel {
    gap: 10px !important;
}
.output-image-content-row {
    flex: 1 1 auto !important;
    width: 100% !important;
    min-height: 0 !important;
    gap: 10px !important;
    align-items: stretch !important;
}
.output-gallery-column,
.output-zip-column {
    height: 100% !important;
    min-height: 0 !important;
    padding: 0 !important;
}
.output-gallery-column {
    display: flex !important;
    flex-direction: column !important;
    flex-wrap: nowrap !important;
    align-items: stretch !important;
    overflow: hidden !important;
    border: 1px solid #e4eaf1 !important;
    border-radius: 10px !important;
    background: #f8fafc !important;
}
.artifact-panel-head-html {
    flex: 0 0 40px !important;
    min-height: 40px !important;
    padding: 0 !important;
    border: 0 !important;
    background: var(--bm-card) !important;
    box-shadow: none !important;
}
.artifact-panel-head-html .html-container,
.artifact-panel-head-html .prose {
    width: 100% !important;
    height: 100% !important;
    padding: 0 !important;
    margin: 0 !important;
}
.artifact-panel-head {
    display: flex;
    align-items: center;
    width: 100%;
    height: 100%;
    padding: 0 12px;
    border-bottom: 1px solid var(--bm-divider);
    color: var(--bm-text);
    font-size: 12px;
    box-sizing: border-box;
}
.artifact-panel-head strong {
    font-weight: 700;
}
.output-gallery-column .output-gallery,
.output-zip-column .output-zip-files {
    width: 100% !important;
    min-height: 0 !important;
}
.output-gallery-column .output-gallery {
    flex: 1 1 auto !important;
    height: auto !important;
    border-radius: 0 0 10px 10px !important;
}
.output-gallery-column .output-gallery .gallery-container,
.output-gallery-column .output-gallery .grid-wrap {
    width: 100% !important;
    height: 100% !important;
    max-height: 100% !important;
    min-height: 0 !important;
}
.output-gallery-column .output-gallery .caption-label {
    display: block !important;
    overflow: visible !important;
    white-space: normal !important;
    text-overflow: clip !important;
    word-break: break-all !important;
    font-size: 11px !important;
    line-height: 1.3 !important;
}
.output-zip-column .output-zip-files {
    height: 100% !important;
}
.output-zip-files {
    min-height: 120px !important;
}
.artifact-history {
    min-height: 0 !important;
}
.artifact-history-list {
    display: flex;
    flex-direction: column;
    gap: 8px;
    width: 100%;
}
.artifact-history-actions {
    grid-area: action;
    display: flex;
    align-items: center;
    gap: 6px;
}
.artifact-download-link {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    height: 24px;
    padding: 0 9px;
    border: 1px solid var(--bm-blue);
    border-radius: 7px;
    background: var(--bm-blue);
    color: #ffffff !important;
    font-size: 10.5px;
    font-weight: 600;
    line-height: 1;
    text-decoration: none !important;
    white-space: nowrap;
}
.artifact-download-link:hover {
    border-color: var(--bm-blue-dark);
    background: var(--bm-blue-dark);
}
}
.dock-card .generating,
.dock-card .eta-bar,
.dock-card .progress-text,
.dock-card .streaming-bar,
.dock-card [class*="streaming-bar"],
.dock-card [data-testid="status-tracker"] {
    display: none !important;
}
.dock-card .output-artifact-files .wrap,
.dock-card .output-gallery .wrap,
.dock-card .output-zip-files .wrap {
    border: 0 !important;
    outline: none !important;
    box-shadow: none !important;
}
.output-log-panel {
    display: grid !important;
    grid-template-rows: auto minmax(0, 1fr) 32px;
    gap: 8px !important;
    height: 416px !important;
    max-height: 416px !important;
    min-height: 0 !important;
}
.output-log-history {
    overflow: hidden !important;
    min-height: 0 !important;
    height: 100% !important;
    padding: 0 !important;
    border: 0 !important;
    background: transparent !important;
    box-shadow: none !important;
}
.output-log-panel .output-summary-html {
    width: 100% !important;
    height: auto !important;
    min-height: 0 !important;
    padding: 0 !important;
}
.output-log-panel .output-summary-html .html-container,
.output-log-panel .output-summary-html .prose {
    width: 100% !important;
    height: 100% !important;
    padding: 0 !important;
    margin: 0 !important;
}
.current-task-status {
    display: flex;
    flex-direction: column;
    width: 100%;
    height: auto;
    min-height: 102px;
    gap: 0;
    padding: 0;
    overflow: hidden;
    border: 1px solid #e4eaf1;
    border-radius: 10px;
    background: var(--bm-card);
    box-sizing: border-box;
}
.current-task-status-title {
    display: flex;
    align-items: center;
    flex: 0 0 30px;
    padding: 0 12px;
    border-bottom: 0;
    color: var(--bm-text);
    font-size: 11.5px;
    font-weight: 700;
}
.current-task-item {
    display: flex;
    flex-direction: column;
    justify-content: center;
    flex: 0 0 auto;
    min-width: 0;
    width: auto;
    min-height: 56px;
    margin: 12px !important;
    gap: 4px;
    padding: 6px 10px;
    border: 1px solid #e1e8f0;
    border-radius: 10px;
    background: #f8fafc;
    box-sizing: border-box;
}
.current-task-item-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
}
.current-task-item-head strong {
    overflow: hidden;
    color: var(--bm-text);
    font-size: 12px;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.current-task-item-progress {
    overflow: hidden;
    color: var(--bm-text-3);
    font-size: 10px;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.current-task-item-progress span {
    overflow: hidden;
    color: var(--bm-text-3);
    font-size: 10px;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.current-task-item-empty {
    align-items: center;
    color: var(--bm-text-3);
    font-size: 11px;
}
.output-log-history .html-container {
    display: flex !important;
    flex-direction: column !important;
    width: 100% !important;
    height: 100% !important;
    max-width: none !important;
    padding: 0 !important;
    margin: 0 !important;
}
.output-log-history .prose {
    flex: 1 !important;
    width: 100% !important;
    height: 100% !important;
    max-width: none !important;
    min-height: 0 !important;
    padding: 0 !important;
    margin: 0 !important;
}
.download-history {
    display: flex;
    flex-direction: column;
    width: 100%;
    height: 100%;
    min-height: 0;
    overflow: hidden;
    border: 1px solid #e4eaf1;
    border-radius: 10px;
    background: #f8fafc;
}
.download-history-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex: 0 0 40px;
    padding: 0 12px;
    border-bottom: 1px solid var(--bm-divider);
    background: var(--bm-card);
    color: var(--bm-text);
    font-size: 12px;
}
.download-history-title {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
}
.download-history-title span {
    color: var(--bm-text-3);
    font-size: 10.5px;
}
.download-history-expand {
    height: 26px !important;
    padding: 0 9px !important;
    border: 1px solid #d7e1ec !important;
    border-radius: 7px !important;
    background: #ffffff !important;
    color: var(--bm-text-2) !important;
    font-size: 10.5px !important;
    font-weight: 600 !important;
    white-space: nowrap;
    transition: border-color .15s ease, background .15s ease,
        color .15s ease, box-shadow .15s ease;
}
.download-history-expand:hover {
    border-color: var(--bm-blue) !important;
    background: #eff6ff !important;
    color: var(--bm-blue-dark) !important;
    box-shadow: 0 2px 8px rgba(25, 131, 240, .16) !important;
}
.download-history-expand .collapse-label {
    display: none;
}
.download-history-expand .expand-label,
.download-history-expand .collapse-label {
    color: inherit !important;
    transition: color .15s ease;
}
.output-log-history.bm-log-expanded .download-history-expand .expand-label {
    display: none;
}
.output-log-history.bm-log-expanded .download-history-expand .collapse-label {
    display: inline;
}
.output-log-history.bm-log-expanded {
    position: fixed !important;
    inset: 20px !important;
    z-index: 10001 !important;
    width: auto !important;
    height: auto !important;
    padding: 14px !important;
    overflow: hidden !important;
    border: 1px solid #dbe4ee !important;
    border-radius: 14px !important;
    background: #f4f6f9 !important;
    box-shadow: 0 24px 70px rgba(15, 23, 42, .28) !important;
}
.output-log-history.bm-log-expanded .html-container,
.output-log-history.bm-log-expanded .prose,
.output-log-history.bm-log-expanded .download-history {
    height: 100% !important;
    min-height: 0 !important;
}
body.bm-log-expanded-open {
    overflow: hidden !important;
}
body.bm-log-expanded-open::before {
    content: "";
    position: fixed;
    inset: 0;
    z-index: 10000;
    background: rgba(15, 23, 42, .18);
    pointer-events: none;
}
.download-history-scroll {
    display: flex;
    flex-direction: column;
    gap: 10px;
    flex: 1;
    min-height: 0;
    padding: 10px;
    overflow-x: hidden !important;
    overflow-y: auto !important;
    scrollbar-width: thin;
    scrollbar-color: #c3ceda transparent;
    scrollbar-gutter: stable;
    overscroll-behavior: contain;
}
.download-history-scroll::-webkit-scrollbar {
    width: 8px !important;
}
.download-history-scroll::-webkit-scrollbar-track {
    background: transparent;
}
.download-history-scroll::-webkit-scrollbar-thumb {
    border: 2px solid transparent;
    border-radius: 999px;
    background: #c3ceda;
    background-clip: padding-box;
}
.download-task-card {
    flex: 0 0 auto;
    width: 100%;
    box-sizing: border-box;
    overflow: hidden;
    border: 1px solid #dbe4ee;
    border-radius: 11px;
    background: var(--bm-card);
    box-shadow: 0 1px 3px rgba(15, 23, 42, .045);
}
.download-task-empty {
    padding: 14px 12px;
    color: var(--bm-text-3);
    background: var(--bm-card);
    font-size: 10.5px;
    text-align: center;
}
.download-task-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 12px;
    border-bottom: 1px solid #eef2f6;
    background: #ffffff;
}
.history-task-card .history-task-head {
    border-bottom: none;
}
.output-log-history .download-history {
    background: #f1f5f9;
}
.download-task-title {
    display: flex;
    flex-direction: column;
    gap: 3px;
    min-width: 0;
}
.download-task-title strong {
    overflow: hidden;
    color: var(--bm-text);
    font-size: 12px;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.download-task-title span {
    overflow: hidden;
    color: var(--bm-text-3);
    font-size: 10.5px;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.download-task-meta {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 7px 12px;
    border-bottom: 1px solid #f1f4f8;
    color: var(--bm-text-3);
    background: #f8fafc;
    font-size: 10.5px;
}
.download-task-meta span:last-child {
    overflow: hidden;
    min-width: 0;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.history-task-actions {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    flex: 0 0 auto;
}
.gradio-container .history-jump-btn {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    box-sizing: border-box !important;
    min-width: 66px !important;
    height: 22px !important;
    min-height: 22px !important;
    padding: 0 8px !important;
    margin: 0 !important;
    border: 1px solid #bfdbfe !important;
    border-radius: 6px !important;
    background: #eff6ff !important;
    color: var(--bm-blue-dark) !important;
    font-family: inherit !important;
    font-size: 11px !important;
    font-weight: 600 !important;
    line-height: 1 !important;
    white-space: nowrap !important;
    cursor: pointer !important;
    box-shadow: none !important;
    transition: border-color .15s ease, background .15s ease, color .15s ease;
}
.gradio-container .history-jump-btn:hover {
    border-color: var(--bm-blue) !important;
    background: var(--bm-blue) !important;
    color: #ffffff !important;
    box-shadow: none !important;
}
.gradio-container .history-session-tag {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    box-sizing: border-box !important;
    min-width: 66px !important;
    height: 22px !important;
    min-height: 22px !important;
    padding: 0 8px !important;
    margin: 0 !important;
    border-radius: 6px !important;
    border: 1px solid #e2e8f0 !important;
    background: #f8fafc !important;
    color: var(--bm-text-3) !important;
    font-family: inherit !important;
    font-size: 11px !important;
    font-weight: 500 !important;
    line-height: 1 !important;
    white-space: nowrap !important;
    cursor: default !important;
}
.history-artifact-list {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 0 12px 10px;
    background: #ffffff;
}
.history-artifact-row {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
    padding: 6px 9px;
    border: 1px solid #e6edf5;
    border-radius: 8px;
    background: #f8fafc;
}
.history-artifact-row.is-missing,
.download-file-item.is-missing {
    border-style: dashed;
    border-color: #dde5ee;
    background: #f8fafc;
}
.download-file-kind.is-missing {
    opacity: .6;
}
.history-artifact-name {
    flex: 1 1 auto;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    color: var(--bm-text-2);
    font-size: 11px;
}
.history-artifact-name.is-missing,
.download-file-item.is-missing .download-file-main strong {
    color: var(--bm-text-3);
}
.history-artifact-missing {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    box-sizing: border-box;
    height: 22px;
    padding: 0 8px;
    border: 1px solid #e2e8f0;
    border-radius: 6px;
    background: #f1f5f9;
    color: var(--bm-text-3);
    font-size: 10.5px;
    font-weight: 500;
    line-height: 1;
    white-space: nowrap;
    flex: 0 0 auto;
    cursor: default;
}
.download-task-files {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 8px;
}
.download-file-item {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(180px, .8fr) auto;
    grid-template-areas:
        "main meta action"
        "location location action";
    align-items: center;
    gap: 4px 12px;
    min-width: 0;
    padding: 8px 9px;
    border: 1px solid #edf1f5;
    border-radius: 9px;
    background: #ffffff;
    transition: border-color .15s ease, background .15s ease;
}
.download-file-item:hover {
    border-color: #d8e6f5;
    background: #fbfdff;
}
.download-file-main {
    grid-area: main;
    display: flex;
    align-items: center;
    gap: 7px;
    min-width: 0;
}
.download-file-main strong {
    overflow: hidden;
    color: var(--bm-text-2);
    font-size: 11.5px;
    font-weight: 600;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.download-file-kind {
    flex: 0 0 auto;
    padding: 2px 5px;
    border-radius: 5px;
    color: #58708a;
    background: #eef3f8;
    font-size: 9px;
    font-weight: 700;
    line-height: 1.2;
}
.download-file-meta {
    grid-area: meta;
    display: flex;
    justify-content: flex-end;
    gap: 10px;
    color: var(--bm-text-3);
    font-size: 10px;
    white-space: nowrap;
}
.download-file-location {
    grid-area: location;
    overflow: hidden;
    color: #8a9aab;
    font-size: 9.5px;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.download-status {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    box-sizing: border-box;
    height: 22px;
    padding: 0 8px;
    border-radius: 999px;
    font-size: 10.5px;
    line-height: 1;
    white-space: nowrap;
}
.download-status.success { color: #15803d; background: #ecfdf3; }
.download-status.running { color: var(--bm-blue-dark); background: var(--bm-blue-soft); }
.download-status.failed { color: #b42318; background: #fff1f0; }
.download-status.cancelled { color: #b45309; background: #fff7e8; }
.download-status.written,
.download-status.missing { color: var(--bm-text-3); background: #f1f5f9; }
.download-open-folder {
    grid-area: action;
    position: relative;
    height: 24px !important;
    padding: 0 9px 0 24px !important;
    border: 1px solid #d7e1ec !important;
    border-radius: 7px !important;
    background: var(--bm-card) !important;
    color: var(--bm-blue-dark) !important;
    font-size: 10.5px !important;
    font-weight: 600 !important;
    white-space: nowrap;
}
.download-open-folder::before {
    content: "";
    position: absolute;
    left: 8px;
    top: 50%;
    width: 11px;
    height: 11px;
    translate: 0 -50%;
    background: currentColor;
    -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M3 7h7l2 2h9v9H3z'/%3E%3Cpath d='M3 7V5h7l2 2'/%3E%3C/svg%3E") center / contain no-repeat;
    mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M3 7h7l2 2h9v9H3z'/%3E%3Cpath d='M3 7V5h7l2 2'/%3E%3C/svg%3E") center / contain no-repeat;
}
.output-log-panel .ghost-btn {
    align-self: flex-end;
}
.download-history-empty {
    display: flex;
    align-items: center;
    justify-content: center;
    width: 100%;
    height: 100%;
    min-height: 120px;
    border: 1px solid #e8edf3;
    border-radius: 10px;
    color: var(--bm-text-3);
    background: #f8fafc;
    font-size: 11px;
}
.artifact-block {
    background: var(--bm-soft) !important;
    border: 1px solid var(--bm-divider) !important;
    border-radius: 10px !important;
    padding: 10px 12px !important;
    gap: 8px !important;
    align-items: stretch !important;
    text-align: center !important;
}
/* 产物卡片内部：标题与文件单元格一律水平、垂直居中 */
.artifact-block .section-label {
    text-align: center !important;
    justify-content: center !important;
    align-self: center !important;
    width: 100% !important;
}
.artifact-block .file-preview-holder,
.artifact-block .file-preview,
.artifact-block .file,
.artifact-block .file-preview table,
.artifact-block .file-preview tbody,
.artifact-block .file-preview tr,
.artifact-block .file-preview td,
.artifact-block .file-preview td.filename,
.artifact-block .file-preview td.download,
.artifact-block .file-preview .stem,
.artifact-block .file-preview span,
.artifact-block .file-preview a {
    text-align: center !important;
    justify-content: center !important;
    align-items: center !important;
    background: transparent !important;
}
.artifact-block .file-preview table {
    width: 100% !important;
    margin: 0 auto !important;
}
.artifact-block .file-preview td.filename,
.artifact-block .file-preview td.download {
    padding-left: 0 !important;
    padding-right: 0 !important;
}
.empty-hint { font-size: 12.5px; color: var(--bm-text-3); padding: 6px 0; }

/* ---------- 圆角统一：消灭残留方角 ---------- */
.gradio-container .card .block,
.gradio-container .card .wrap { border-radius: 10px !important; }
.gradio-container .file-preview-holder,
.gradio-container .file-preview,
.gradio-container .file {
    border-radius: 10px !important;
    overflow: hidden;
}
.preview-box textarea,
#log_textbox textarea { border-radius: 10px !important; }
.gradio-container .chat-empty-eg { border-radius: 10px !important; }
.gradio-container .card .label-wrap { border-radius: 10px !important; }

/* ---------- 按钮文字居中 ---------- */
.gradio-container button:not(.label-wrap) {
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    text-align: center !important;
    line-height: 1.2 !important;
    border-radius: 10px !important;
}
.gradio-container .card .label-wrap {
    display: flex !important;
    align-items: center !important;
    justify-content: space-between !important;
    line-height: 1.2 !important;
}

/* ---------- 响应式 ---------- */
@media (max-width: 1180px) {
    .workspace {
        flex-direction: column !important;
        align-items: stretch !important;
    }
    .side-col,
    .main-col {
        width: 100% !important;
        min-width: 0 !important;
        flex: 1 1 auto !important;
    }
    .app-bar { flex-wrap: wrap !important; }
    .app-bar .status-col {
        flex-basis: 100% !important;
        width: 100% !important;
        max-width: 100% !important;
    }
    .status-row { flex-wrap: wrap !important; }
}
@media (max-width: 720px) {
    .gradio-container { padding: 0 12px 20px !important; }
    .app-bar {
        top: 0;
        gap: 16px !important;
        padding: 12px 14px !important;
    }
    .app-bar .brand-col {
        flex-basis: 100% !important;
        min-width: 0 !important;
    }
    .status-bar {
        justify-content: flex-end;
        flex-wrap: wrap;
        row-gap: 6px;
    }
    .brand-title { font-size: 17px; }
    .project-seg label { font-size: 12px !important; }
    .send-actions {
        flex-basis: 88px !important;
        min-width: 88px !important;
    }
    .send-btn { min-width: 72px !important; }
}

/* ================= 独立登录弹窗（Credential Modal） ================= */
body.cred-modal-open {
    overflow: hidden !important;
}
.cred-modal-backdrop:not(.hide):not(.hidden) {
    position: fixed !important;
    inset: 0 !important;
    z-index: 9999 !important;
    background: rgba(15, 23, 42, 0.44) !important;
    -webkit-backdrop-filter: blur(6px);
    backdrop-filter: blur(6px);
    display: flex !important;
    align-items: center !important;
    justify-content: center !important;
    padding: 24px !important;
    margin: 0 !important;
    width: 100vw !important;
    height: 100vh !important;
    max-width: none !important;
    overflow: hidden !important;
    gap: 0 !important;
    box-sizing: border-box !important;
}
.cred-modal-backdrop.hide,
.cred-modal-backdrop.hidden {
    display: none !important;
}
.cred-modal-card {
    display: flex !important;
    flex-direction: column !important;
    flex-wrap: nowrap !important;
    flex: 0 0 auto !important;
    width: min(920px, 92vw) !important;
    max-width: 920px !important;
    height: auto !important;
    max-height: min(692px, 85vh) !important;
    min-width: 0 !important;
    min-height: 0 !important;
    overflow: hidden !important;
    background: #ffffff !important;
    border: 1px solid #e2e8f0 !important;
    border-radius: 18px !important;
    padding: 0 !important;
    box-shadow:
        0 24px 64px rgba(15, 23, 42, 0.22),
        0 4px 16px rgba(15, 23, 42, 0.08) !important;
    gap: 0 !important;
    box-sizing: border-box !important;
}
.cred-modal-card:has(.cred-modal-title[data-cred-mode="task"][data-cred-count="2"]) {
    width: min(820px, 92vw) !important;
    max-width: 820px !important;
}
.cred-modal-card:has(.cred-modal-title[data-cred-mode="task"][data-cred-count="1"]) {
    width: min(460px, 92vw) !important;
    max-width: 460px !important;
}
/* 顶部固定区：账号管理大标题 + 关闭按钮 + 状态横幅 */
.cred-modal-header {
    flex: 0 0 auto !important;
    width: 100% !important;
    min-width: 0 !important;
    padding: 18px 26px 16px !important;
    gap: 0 !important;
    background: #ffffff !important;
    border-bottom: 1px solid #e9eef5 !important;
    overflow: visible !important;
    box-sizing: border-box !important;
}
.cred-modal-head {
    display: flex !important;
    flex-direction: row !important;
    flex-wrap: nowrap !important;
    align-items: center !important;
    justify-content: space-between !important;
    width: 100% !important;
    min-width: 0 !important;
    padding: 0 !important;
    gap: 12px !important;
    overflow: visible !important;
}
.cred-title-slot {
    flex: 1 1 auto !important;
    min-width: 0 !important;
    width: auto !important;
}
.cred-modal-title {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    font-size: 22px;
    font-weight: 700;
    color: #0f172a;
    letter-spacing: 0.01em;
    line-height: 1.25;
}
.cred-modal-title::before {
    content: "";
    width: 4px;
    height: 22px;
    border-radius: 999px;
    background: var(--bm-navy, #1983F0);
    flex: 0 0 4px;
}
.cred-close-btn {
    flex: 0 0 auto !important;
    min-width: 34px !important;
    width: 34px !important;
    height: 34px !important;
    padding: 0 !important;
    background: transparent !important;
    border: none !important;
    border-radius: 10px !important;
    color: #64748b !important;
    font-size: 22px !important;
    font-weight: 400 !important;
    line-height: 1 !important;
    box-shadow: none !important;
    cursor: pointer !important;
}
.cred-close-btn::before,
.cred-clear-btn::before {
    content: none !important;
    display: none !important;
}
.cred-close-btn:hover {
    background: #f1f5f9 !important;
    color: #0f172a !important;
    box-shadow: none !important;
}
.cred-modal-header .cred-banner-slot {
    width: 100% !important;
    min-width: 0 !important;
}
.cred-modal-header .cred-banner-slot:not(:has(.cred-banner)) {
    display: none !important;
}
.cred-modal-header .cred-banner-slot:has(.cred-banner) {
    margin-top: 8px !important;
}
.cred-banner {
    padding: 10px 14px;
    border-radius: 10px;
    font-size: 13px;
    line-height: 1.5;
    border: 1px solid transparent;
}
.cred-banner-info {
    background: #eff6ff;
    border-color: #bfdbfe;
    color: #1d4ed8;
}
.cred-banner-loading {
    background: #f0f9ff;
    border-color: #bae6fd;
    color: #0369a1;
}
.cred-banner-error {
    background: #fef2f2;
    border-color: #fecaca;
    color: #b91c1c;
    white-space: pre-line;
}
.cred-banner-success {
    background: #f0fdf4;
    border-color: #bbf7d0;
    color: #15803d;
}
/* 中间独立滚动区：双列网格排布系统账号卡 */
.cred-modal-body {
    flex: 1 1 auto !important;
    min-height: 0 !important;
    min-width: 0 !important;
    width: 100% !important;
    overflow-y: auto !important;
    overflow-x: hidden !important;
    padding: 18px 18px 20px 26px !important;
    gap: 0 !important;
    background: #ffffff !important;
    box-sizing: border-box !important;
    scrollbar-width: thin;
    scrollbar-color: #cbd5e1 transparent;
}
.cred-modal-body::-webkit-scrollbar {
    width: 7px;
}
.cred-modal-body::-webkit-scrollbar-track {
    background: transparent;
}
.cred-modal-body::-webkit-scrollbar-thumb {
    background: #cbd5e1;
    border-radius: 999px;
}
.cred-modal-body::-webkit-scrollbar-thumb:hover {
    background: #94a3b8;
}
.cred-sections-grid {
    display: grid !important;
    grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
    gap: 14px !important;
    width: 100% !important;
    min-width: 0 !important;
    flex: 0 0 auto !important;
    align-items: start !important;
    overflow: visible !important;
    padding: 0 !important;
}
.cred-modal-card:has(.cred-modal-title[data-cred-mode="task"][data-cred-count="1"]) .cred-sections-grid {
    grid-template-columns: minmax(0, 1fr) !important;
}
.cred-section {
    background: #f8fafc !important;
    border: 1px solid #e5ebf3 !important;
    border-radius: 12px !important;
    padding: 13px 15px 14px !important;
    gap: 9px !important;
    min-width: 0 !important;
    overflow: visible !important;
    box-sizing: border-box !important;
    transition: border-color .16s ease, box-shadow .16s ease, background .16s ease;
}
.cred-section:hover {
    border-color: #cfdbe8 !important;
}
.cred-section:focus-within {
    border-color: #93c5fd !important;
    background: #fbfdff !important;
    box-shadow: 0 2px 10px rgba(25, 131, 240, 0.08) !important;
}
.cred-section.hide,
.cred-section.hidden {
    display: none !important;
}
.cred-sec-head {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 10px;
    min-width: 0;
}
.cred-sec-meta {
    min-width: 0;
    flex: 1 1 auto;
}
.cred-sec-title {
    font-size: 14px;
    font-weight: 600;
    color: #0f172a;
    line-height: 1.35;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.cred-sec-url {
    font-size: 11.5px;
    color: #94a3b8;
    font-family: "JetBrains Mono", Consolas, monospace;
    margin-top: 2px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.cred-pill {
    display: inline-flex;
    align-items: center;
    flex: 0 0 auto;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    white-space: nowrap;
}
.cred-pill-ok {
    background: #dcfce7;
    color: #15803d;
}
.cred-pill-env {
    background: #e0f2fe;
    color: #0369a1;
}
.cred-pill-default {
    background: #e0f2fe;
    color: #0369a1;
}
.cred-pill-warn {
    background: #fef3c7;
    color: #b45309;
}
.cred-pill-err {
    background: #fee2e2;
    color: #b91c1c;
}
.cred-sec-err {
    margin-top: 6px;
    font-size: 12px;
    color: #b91c1c;
    line-height: 1.45;
}
.cred-modal-card .cred-input,
.cred-modal-card .cred-input > label,
.cred-modal-card .cred-input .input-container {
    background: transparent !important;
    border: none !important;
    border-radius: 0 !important;
    padding: 0 !important;
    box-shadow: none !important;
    overflow: visible !important;
    min-width: 0 !important;
}
.cred-modal-card .cred-input label > span,
.cred-modal-card .cred-input .label-wrap,
.cred-modal-card .cred-input span[data-testid="block-info"] {
    font-size: 12.5px !important;
    font-weight: 500 !important;
    color: #475569 !important;
    margin-bottom: 5px !important;
}
.cred-modal-card .cred-input textarea,
.cred-modal-card .cred-input input {
    display: block !important;
    width: 100% !important;
    height: 38px !important;
    min-height: 38px !important;
    max-height: 38px !important;
    padding: 8px 12px !important;
    margin: 0 !important;
    background: #ffffff !important;
    border: 1px solid #d5dde7 !important;
    border-radius: 9px !important;
    box-shadow: none !important;
    font-size: 13.5px !important;
    line-height: 20px !important;
    color: #0f172a !important;
    box-sizing: border-box !important;
    resize: none !important;
    overflow: hidden !important;
    outline: none !important;
    transition: border-color .15s ease, box-shadow .15s ease !important;
}
.cred-modal-card .cred-input textarea:hover,
.cred-modal-card .cred-input input:hover {
    border-color: #b6c4d6 !important;
}
.cred-modal-card .cred-input textarea:focus,
.cred-modal-card .cred-input input:focus {
    border-color: #1983F0 !important;
    box-shadow: 0 0 0 3px rgba(25, 131, 240, 0.14) !important;
}
.cred-modal-card .cred-input textarea::placeholder,
.cred-modal-card .cred-input input::placeholder {
    color: #94a3b8 !important;
    opacity: 1 !important;
}
.cred-modal-card .cred-pass-input .input-container {
    position: relative !important;
}
.cred-modal-card .cred-pass-input input {
    padding-right: 38px !important;
}
.cred-modal-card .cred-pass-toggle {
    position: absolute !important;
    top: 50% !important;
    right: 6px !important;
    transform: translateY(-50%) !important;
    width: 28px !important;
    height: 28px !important;
    min-width: 28px !important;
    padding: 0 !important;
    margin: 0 !important;
    border: none !important;
    border-radius: 6px !important;
    background: transparent !important;
    color: #64748b !important;
    cursor: pointer !important;
    box-shadow: none !important;
    display: inline-flex !important;
    align-items: center !important;
    justify-content: center !important;
    z-index: 2;
}
.cred-modal-card .cred-pass-toggle:hover {
    background: #f1f5f9 !important;
    color: #0f172a !important;
    box-shadow: none !important;
}
.cred-modal-card .cred-pass-toggle svg {
    width: 16px;
    height: 16px;
    pointer-events: none;
}
/* 底部常驻操作栏：自动保存密码 / 清除已存密码 / 取消 / 登录 */
.cred-modal-footer {
    flex: 0 0 auto !important;
    width: 100% !important;
    min-width: 0 !important;
    padding: 14px 26px 16px !important;
    gap: 0 !important;
    background: #f8fafd !important;
    border-top: 1px solid #e9eef5 !important;
    box-shadow: 0 -4px 16px rgba(15, 23, 42, 0.03) !important;
    overflow: visible !important;
    box-sizing: border-box !important;
}
.cred-footer-bar {
    display: flex !important;
    flex-direction: row !important;
    flex-wrap: nowrap !important;
    align-items: center !important;
    justify-content: space-between !important;
    width: 100% !important;
    min-width: 0 !important;
    gap: 16px !important;
    padding: 0 !important;
    overflow: visible !important;
}
.cred-remember-row {
    display: flex !important;
    flex-direction: row !important;
    flex-wrap: nowrap !important;
    align-items: center !important;
    justify-content: flex-start !important;
    flex: 0 1 auto !important;
    width: auto !important;
    min-width: 0 !important;
    padding: 0 !important;
    gap: 14px !important;
    overflow: visible !important;
}
.cred-modal-card .cred-remember {
    background: transparent !important;
    border: none !important;
    border-radius: 0 !important;
    padding: 0 !important;
    box-shadow: none !important;
    flex: 0 0 auto !important;
    width: auto !important;
    min-width: 0 !important;
    overflow: visible !important;
}
.cred-modal-card .cred-remember label {
    display: inline-flex !important;
    align-items: center !important;
    gap: 8px !important;
    padding: 2px 0 !important;
    font-size: 13.5px !important;
    font-weight: 500 !important;
    color: #334155 !important;
    white-space: nowrap !important;
    cursor: pointer !important;
    overflow: visible !important;
}
.cred-modal-card .cred-remember input[type="checkbox"] {
    width: 16px !important;
    height: 16px !important;
    min-width: 16px !important;
    min-height: 16px !important;
    margin: 0 !important;
    border-radius: 4px !important;
    box-sizing: border-box !important;
    flex: 0 0 16px !important;
}
.cred-clear-btn {
    flex: 0 0 auto !important;
    width: auto !important;
    height: 34px !important;
    min-height: 34px !important;
    min-width: 0 !important;
    padding: 0 13px !important;
    background: #ffffff !important;
    border: 1px solid #fecaca !important;
    border-radius: 9px !important;
    color: #dc2626 !important;
    font-size: 12.5px !important;
    font-weight: 500 !important;
    white-space: nowrap !important;
    box-shadow: none !important;
    cursor: pointer !important;
}
.cred-clear-btn:hover {
    background: #fef2f2 !important;
    border-color: #f87171 !important;
    box-shadow: none !important;
}
.cred-clear-btn.hide,
.cred-clear-btn.hidden {
    display: none !important;
}
.cred-modal-actions {
    display: flex !important;
    flex-direction: row !important;
    flex-wrap: nowrap !important;
    align-items: center !important;
    justify-content: flex-end !important;
    flex: 0 0 auto !important;
    width: auto !important;
    min-width: 0 !important;
    margin-left: auto !important;
    gap: 10px !important;
    padding: 0 !important;
    overflow: visible !important;
}
.cred-modal-actions .cred-cancel-btn,
.cred-modal-actions .cred-submit-btn {
    flex: 0 0 auto !important;
    width: auto !important;
    height: 38px !important;
    min-height: 38px !important;
    font-size: 14px !important;
    font-weight: 600 !important;
    border-radius: 10px !important;
    white-space: nowrap !important;
    cursor: pointer !important;
}
.cred-modal-actions .cred-cancel-btn {
    min-width: 88px !important;
    padding: 0 20px !important;
    background: #ffffff !important;
    border: 1px solid #cbd5e1 !important;
    color: #334155 !important;
}
.cred-modal-actions .cred-cancel-btn:hover {
    background: #f1f5f9 !important;
    border-color: #94a3b8 !important;
}
.cred-modal-actions .cred-submit-btn {
    min-width: 104px !important;
    padding: 0 24px !important;
}
@media (max-width: 760px) {
    .cred-modal-backdrop:not(.hide):not(.hidden) {
        padding: 14px !important;
    }
    .cred-modal-card,
    .cred-modal-card:has(.cred-modal-title[data-cred-mode="task"][data-cred-count="2"]),
    .cred-modal-card:has(.cred-modal-title[data-cred-mode="task"][data-cred-count="1"]) {
        width: min(500px, 94vw) !important;
        max-width: 94vw !important;
        max-height: 88vh !important;
    }
    .cred-modal-header {
        padding: 16px 18px 14px !important;
    }
    .cred-modal-title {
        font-size: 20px;
    }
    .cred-modal-body {
        padding: 14px 18px 16px !important;
    }
    .cred-sections-grid {
        grid-template-columns: minmax(0, 1fr) !important;
        gap: 12px !important;
    }
    .cred-modal-footer {
        padding: 12px 18px 14px !important;
    }
    .cred-footer-bar {
        flex-direction: column !important;
        align-items: stretch !important;
        gap: 12px !important;
    }
    .cred-remember-row {
        justify-content: space-between !important;
        width: 100% !important;
    }
    .cred-modal-actions {
        width: 100% !important;
        margin-left: 0 !important;
    }
    .cred-modal-actions .cred-cancel-btn,
    .cred-modal-actions .cred-submit-btn {
        flex: 1 1 0 !important;
    }
}
/* 隐藏登录弹窗内 Gradio 自动挂载的蓝色加载横线与 pending 边框 */
.cred-modal-backdrop [data-testid="status-tracker"],
.cred-modal-backdrop .eta-bar,
.cred-modal-backdrop .progress-bar,
.cred-modal-backdrop .progress-bar-wrap,
.cred-modal-backdrop .progress-level,
.cred-modal-backdrop .progress-text,
.cred-modal-backdrop .streaming-bar,
.cred-modal-backdrop [class*="streaming-bar"] {
    display: none !important;
}
.cred-modal-backdrop .generating,
.cred-modal-backdrop .pending,
.cred-modal-backdrop .translucent {
    opacity: 1 !important;
    box-shadow: none !important;
    animation: none !important;
}
.cred-modal-backdrop .cred-input.generating,
.cred-modal-backdrop .cred-input.pending,
.cred-modal-backdrop .cred-remember.generating,
.cred-modal-backdrop .cred-remember.pending,
.cred-modal-backdrop .bare.generating,
.cred-modal-backdrop .bare.pending {
    border: none !important;
}
.cred-modal-backdrop .cred-section.generating,
.cred-modal-backdrop .cred-section.pending {
    border-color: #e5ebf3 !important;
}
"""


REFRESH_STATUS_JS = r"""
() => {
    const button = document.querySelector(".status-refresh-btn");
    if (!button) return;
    button.classList.add("is-refreshing");
    window.clearTimeout(button.__briefMeRefreshTimer);
    button.__briefMeRefreshTimer = window.setTimeout(() => {
        button.classList.remove("is-refreshing");
    }, 780);
}
"""


REFRESH_LOG_JS = r"""
() => {
    const button = document.querySelector(".log-refresh-btn");
    if (!button) return;
    button.classList.add("is-refreshing");
    window.clearTimeout(button.__briefMeRefreshTimer);
    button.__briefMeRefreshTimer = window.setTimeout(() => {
        button.classList.remove("is-refreshing");
    }, 900);
}
"""


CHAT_KEYBOARD_JS = r"""
(() => {
    const installKey = "__briefMeComposerKeysInstalled";
    if (window[installKey]) return;
    window[installKey] = true;

    // Gradio 下拉菜单展开后，再次点击箭头不会关闭。捕获本次点击并转为 Esc。
    document.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        const dropdown = event.target.closest(".task-dropdown");
        if (!dropdown || event.target.closest(".options")) return;

        const input = dropdown.querySelector('input[role="listbox"]');
        if (!input) return;

        event.preventDefault();
        event.stopImmediatePropagation();
        input.focus();
        const expanded = input.getAttribute("aria-expanded") === "true";
        setTimeout(() => {
            input.dispatchEvent(new KeyboardEvent("keydown", {
                key: expanded ? "Escape" : "ArrowDown",
                code: expanded ? "Escape" : "ArrowDown",
                bubbles: true,
                cancelable: true,
            }));
        }, 0);
    }, true);

    const alignDropdownMenu = (dropdown) => {
        const field = dropdown?.querySelector(".wrap:not(.hide)");
        const menu = dropdown?.querySelector(".options");
        if (!field || !menu) return;
        const rect = field.getBoundingClientRect();
        menu.style.left = `${rect.left}px`;
        menu.style.width = `${rect.width}px`;
        menu.style.minWidth = `${rect.width}px`;
    };

    const alignVisibleDropdownMenus = () => {
        document
            .querySelectorAll('.task-dropdown input[aria-expanded="true"]')
            .forEach((input) => alignDropdownMenu(input.closest(".task-dropdown")));
    };

    const dropdownOpenStates = new WeakMap();
    const dropdownOpenAnimations = new WeakMap();
    const dropdownReducedMotion = window.matchMedia(
        "(prefers-reduced-motion: reduce)"
    );

    const stopDropdownOpenAnimation = (dropdown) => {
        const animation = dropdownOpenAnimations.get(dropdown);
        if (animation) {
            animation.cancel();
            dropdownOpenAnimations.delete(dropdown);
        }
        const menu = dropdown.querySelector(".options");
        if (menu) menu.classList.remove("bm-dropdown-unrolling");
    };

    const playDropdownOpenAnimation = (dropdown) => {
        const menu = dropdown.querySelector(".options");
        if (!menu) return;

        // 取消 Gradio 默认的「从下向上滑入」，避免两套位移叠加。
        menu.getAnimations().forEach((animation) => animation.cancel());
        if (dropdownReducedMotion.matches) return;
        const menuHeight = menu.offsetHeight;
        if (!menuHeight) return;

        menu.classList.add("bm-dropdown-unrolling");
        const animation = menu.animate(
            [
                {
                    opacity: 0,
                    height: "0px",
                    transform: "translateY(-4px)",
                },
                {
                    opacity: 1,
                    height: `${menuHeight}px`,
                    transform: "translateY(0)",
                },
            ],
            {
                duration: 180,
                easing: "cubic-bezier(.2, .8, .2, 1)",
                fill: "both",
            }
        );
        animation.id = "briefme-dropdown-unroll";
        dropdownOpenAnimations.set(dropdown, animation);
        animation.finished.catch(() => {}).finally(() => {
            if (dropdownOpenAnimations.get(dropdown) !== animation) return;
            dropdownOpenAnimations.delete(dropdown);
            animation.cancel();
            menu.classList.remove("bm-dropdown-unrolling");
        });
    };

    const syncDropdownStates = () => {
        document.querySelectorAll(".task-dropdown").forEach((dropdown) => {
            const input = dropdown.querySelector('input[role="listbox"]');
            if (!input) return;
            const isOpen = input.getAttribute("aria-expanded") === "true";
            const wasOpen = dropdownOpenStates.get(dropdown) ?? false;
            if (isOpen === wasOpen) {
                if (isOpen) alignDropdownMenu(dropdown);
                return;
            }

            dropdownOpenStates.set(dropdown, isOpen);
            if (isOpen) {
                alignDropdownMenu(dropdown);
                playDropdownOpenAnimation(dropdown);
            } else {
                stopDropdownOpenAnimation(dropdown);
            }
        });
    };

    const dropdownMenuObserver = new MutationObserver(() => {
        requestAnimationFrame(syncDropdownStates);
    });
    dropdownMenuObserver.observe(document.body, {
        subtree: true,
        attributes: true,
        attributeFilter: ["aria-expanded", "style", "class"],
    });
    window.addEventListener("resize", alignVisibleDropdownMenus);

    // 原生 input 仍可能绕过 user-select 产生选区，这里强制清理。
    const clearDropdownSelection = (target) => {
        const dropdown = target?.closest?.(".task-dropdown");
        if (!dropdown) return;
        const selection = window.getSelection();
        if (selection && selection.rangeCount) selection.removeAllRanges();
        const input = dropdown.querySelector('input[role="listbox"]');
        if (input?.setSelectionRange && input.selectionStart !== input.selectionEnd) {
            input.setSelectionRange(input.value.length, input.value.length);
        }
    };
    document.addEventListener("selectstart", (event) => {
        if (event.target.closest?.(".task-dropdown")) event.preventDefault();
    }, true);
    document.addEventListener("dragstart", (event) => {
        if (event.target.closest?.(".task-dropdown")) event.preventDefault();
    }, true);
    document.addEventListener("contextmenu", (event) => {
        if (event.target.closest?.(".task-dropdown")) event.preventDefault();
    }, true);
    document.addEventListener("pointerup", (event) => {
        if (event.target.closest?.(".task-dropdown")) {
            requestAnimationFrame(() => clearDropdownSelection(event.target));
        }
    }, true);
    document.addEventListener("selectionchange", () => {
        clearDropdownSelection(document.activeElement);
    }, true);

    // Gradio 用 textarea 承载单行路径，必须显式关闭软换行才能横向查看完整内容。
    const enforceSingleLinePathInput = (root = document) => {
        root.querySelectorAll?.(".path-input textarea").forEach((textarea) => {
            textarea.setAttribute("wrap", "off");
            textarea.rows = 1;
        });
    };
    enforceSingleLinePathInput();
    document.addEventListener("focusin", (event) => {
        if (event.target.matches?.(".path-input textarea")) {
            event.target.setAttribute("wrap", "off");
            event.target.rows = 1;
        }
    }, true);

    const setElementText = (root, text) => {
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        let node = walker.nextNode();
        while (node) {
            if (node.nodeValue.trim()) {
                node.nodeValue = text;
                return;
            }
            node = walker.nextNode();
        }
    };

    const setStopButtonState = (mode, { deferDisable = false, clearDivider = false } = {}) => {
        const button = document.querySelector(".send-actions .stop-btn");
        if (!button) return;
        button.style.removeProperty("translate");
        button.style.removeProperty("scale");
        const isIdle = mode === "idle";
        const isStopping = mode === "stopped";
        button.classList.toggle("is-idle", isIdle);
        button.classList.toggle("is-stopping", isStopping);
        button.disabled = isStopping && !deferDisable;
        button.setAttribute("aria-busy", isStopping ? "true" : "false");
        setElementText(button, isStopping ? "对话已终止" : "终止对话");
        const divider = document.querySelector(".chat-stop-divider-wrap");
        if (divider) {
            if (isStopping) {
                divider.classList.add("is-visible");
            } else if (mode === "running" || clearDivider) {
                divider.classList.remove("is-visible");
            }
        }
        if (isStopping) {
            document
                .querySelectorAll(".chat-head-html .chat-running-pill")
                .forEach((pill) => {
                    pill.style.display = "none";
                });
            const botBubbles = document.querySelectorAll(".chatbot .message.bot, .chatbot .message.assistant");
            const lastBot = botBubbles[botBubbles.length - 1];
            if (lastBot) {
                const quotes = lastBot.querySelectorAll("blockquote");
                const lastQuote = quotes[quotes.length - 1];
                if (lastQuote && lastQuote.textContent && lastQuote.textContent.includes("⏳")) {
                    lastQuote.textContent = "⏹ 任务已手动终止";
                }
            }
        }
    };

    let lastServerHeadSig = null;
    const syncChatHeadRunningState = () => {
        const row = document.querySelector(".chat-head-html .chat-head-title-row");
        const button = document.querySelector(".send-actions .stop-btn");
        if (!row || !button) return;
        const isRunning = row.getAttribute("data-chat-running") === "true";
        const runId = row.getAttribute("data-chat-run-id") || "";
        const sig = `${isRunning}:${runId}`;
        if (sig === lastServerHeadSig) return;
        lastServerHeadSig = sig;
        if (isRunning) {
            if (!button.classList.contains("is-stopping")) {
                setStopButtonState("running");
            }
        } else if (!button.classList.contains("is-stopping")) {
            setStopButtonState("idle");
        }
    };
    syncChatHeadRunningState();
    const chatHeadObserver = new MutationObserver(() => {
        syncChatHeadRunningState();
    });
    chatHeadObserver.observe(document.body, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["data-chat-running", "data-chat-run-id"],
    });

    document.addEventListener("click", (event) => {
        if (event.target.closest?.(".send-actions .send-btn")) {
            const composer = document.querySelector(".composer-input textarea");
            if (composer && composer.value.trim()) {
                setStopButtonState("running");
            }
            return;
        }
        if (event.target.closest?.(".chat-card .head-btn")) {
            setStopButtonState("idle", { clearDivider: true });
            return;
        }
        if (event.target.closest?.(".cred-submit-btn")) {
            setStopButtonState("idle", { clearDivider: true });
            return;
        }
        const stopButton = event.target.closest?.(".send-actions .stop-btn");
        if (!stopButton) return;
        if (stopButton.disabled || stopButton.classList.contains("is-idle")) {
            event.preventDefault();
            event.stopImmediatePropagation();
            return;
        }
        // 视觉反馈立即生效；下一次事件循环再锁定按钮，确保本次取消请求仍能发出。
        setStopButtonState("stopped", { deferDisable: true });
        window.setTimeout(() => {
            if (stopButton.isConnected) stopButton.disabled = true;
            const composer = document.querySelector(".composer-input textarea");
            if (composer) {
                composer.disabled = false;
                composer.readOnly = false;
            }
        }, 0);
    }, true);

    // 登录弹窗密码框内嵌显示/隐藏密码按钮（纯前端切换，零性能开销）
    const EYE_OPEN_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
    const EYE_OFF_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';

    const syncPasswordToggleButton = (container) => {
        const input = container.querySelector("input");
        if (!input) return;
        let btn = container.querySelector(".cred-pass-toggle");
        if (!btn) {
            btn = document.createElement("button");
            btn.type = "button";
            btn.className = "cred-pass-toggle";
            btn.tabIndex = -1;
            container.appendChild(btn);
        }
        const revealed = input.type === "text";
        const nextState = revealed ? "true" : "false";
        if (btn.getAttribute("data-revealed") !== nextState) {
            btn.setAttribute("data-revealed", nextState);
            btn.setAttribute("aria-label", revealed ? "隐藏密码" : "显示密码");
            btn.title = revealed ? "隐藏密码" : "显示密码";
            btn.innerHTML = revealed ? EYE_OFF_SVG : EYE_OPEN_SVG;
        }
    };

    const syncAllPasswordToggles = () => {
        document
            .querySelectorAll(".cred-modal-card .cred-pass-input .input-container")
            .forEach(syncPasswordToggleButton);
    };
    let credModalWasVisible = false;
    const syncModalPasswordVisibility = () => {
        const backdrop = document.getElementById("cred-modal-backdrop");
        const isVisible = Boolean(
            backdrop
            && !backdrop.classList.contains("hide")
            && !backdrop.classList.contains("hidden")
        );
        if (isVisible !== credModalWasVisible) {
            credModalWasVisible = isVisible;
            document.body.classList.toggle("cred-modal-open", isVisible);
            if (isVisible) {
                const body = backdrop?.querySelector(".cred-modal-body");
                if (body) body.scrollTop = 0;
            }
            // 每次重新打开或关闭弹窗时恢复默认隐藏密码，避免上次点击明文残留
            document
                .querySelectorAll(".cred-modal-card .cred-pass-input input")
                .forEach((input) => {
                    if (input.type !== "password") input.type = "password";
                });
        }
        syncAllPasswordToggles();
    };
    syncModalPasswordVisibility();
    const passToggleObserver = new MutationObserver(() => {
        syncModalPasswordVisibility();
    });
    passToggleObserver.observe(document.body, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["type", "class"],
    });

    document.addEventListener("click", (event) => {
        const toggleBtn = event.target.closest?.(".cred-pass-toggle");
        if (!toggleBtn) return;
        event.preventDefault();
        event.stopPropagation();
        const container = toggleBtn.closest(".input-container");
        const input = container?.querySelector("input");
        if (!input) return;
        input.type = input.type === "password" ? "text" : "password";
        syncPasswordToggleButton(container);
        input.focus();
    }, true);

    const setLogExpanded = (host, expanded) => {
        if (!host) return;
        host.classList.toggle("bm-log-expanded", expanded);
        document.body.classList.toggle("bm-log-expanded-open", expanded);
    };

    // 历史任务记录：点击「跳转对话」定位上方对话框到对应对话气泡并高亮
    document.addEventListener("click", (event) => {
        const button = event.target.closest?.("[data-briefme-jump-turn]");
        if (!button) return;
        event.preventDefault();
        event.stopPropagation();

        const rawIndex = Number(button.getAttribute("data-briefme-jump-turn"));
        const expectedText = (button.getAttribute("data-briefme-jump-text") || "").trim();

        const expandedHost = document.querySelector(".output-log-history.bm-log-expanded");
        if (expandedHost) setLogExpanded(expandedHost, false);

        const chatbot = document.querySelector(".chatbot");
        if (!chatbot) return;

        const userRows = Array.from(chatbot.querySelectorAll(".message-row.user-row"));
        let targetRow =
            Number.isInteger(rawIndex) && rawIndex >= 0 && rawIndex < userRows.length
                ? userRows[rawIndex]
                : null;
        if (expectedText && (!targetRow || !(targetRow.innerText || "").includes(expectedText))) {
            const matched = [...userRows]
                .reverse()
                .find((row) => (row.innerText || "").includes(expectedText));
            if (matched) targetRow = matched;
        }
        if (!targetRow) return;

        const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        const chatCard = chatbot.closest(".chat-card") || chatbot;
        const cardRect = chatCard.getBoundingClientRect();
        if (cardRect.top < 60 || cardRect.top > window.innerHeight - 160) {
            chatCard.scrollIntoView({
                behavior: reduceMotion ? "auto" : "smooth",
                block: "start",
            });
        }

        const scroller =
            chatbot.querySelector(".bubble-wrap")
            || [chatbot, ...chatbot.querySelectorAll("*")].find((el) => {
                const st = getComputedStyle(el);
                return /(auto|scroll)/.test(st.overflowY) && el.scrollHeight > el.clientHeight;
            })
            || chatbot;
        const scrollerRect = scroller.getBoundingClientRect();
        const rowRect = targetRow.getBoundingClientRect();
        const targetTop = Math.max(
            0,
            scroller.scrollTop + rowRect.top - scrollerRect.top - 16
        );
        if (typeof scroller.scrollTo === "function") {
            scroller.scrollTo({
                top: targetTop,
                behavior: reduceMotion ? "auto" : "smooth",
            });
        } else {
            scroller.scrollTop = targetTop;
        }

        chatbot.querySelectorAll(".bm-chat-jump-highlight").forEach((el) => {
            el.classList.remove("bm-chat-jump-highlight");
        });
        const highlightRows = [targetRow];
        const nextRow = targetRow.nextElementSibling;
        if (
            nextRow
            && nextRow.classList.contains("message-row")
            && !nextRow.classList.contains("user-row")
        ) {
            highlightRows.push(nextRow);
        }
        highlightRows.forEach((row) => {
            void row.offsetWidth;
            row.classList.add("bm-chat-jump-highlight");
            window.clearTimeout(row.__briefMeJumpTimer);
            row.__briefMeJumpTimer = window.setTimeout(() => {
                row.classList.remove("bm-chat-jump-highlight");
            }, 1800);
        });
    }, true);

    document.addEventListener("click", (event) => {
        const button = event.target.closest?.("[data-briefme-expand-history]");
        if (!button) return;
        event.preventDefault();
        event.stopPropagation();
        const host = button.closest(".output-log-history");
        setLogExpanded(host, !host?.classList.contains("bm-log-expanded"));
    }, true);

    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        const host = document.querySelector(".output-log-history.bm-log-expanded");
        if (!host) return;
        event.preventDefault();
        setLogExpanded(host, false);
    }, true);

    document.addEventListener("click", (event) => {
        const button = event.target.closest?.("[data-briefme-copy-text]");
        if (!button) return;
        event.preventDefault();
        event.stopPropagation();
        const text = button.getAttribute("data-briefme-copy-text") || "";
        if (!text || button.disabled) return;
        button.disabled = true;
        const originalText = button.textContent;
        const finish = (ok) => {
            button.textContent = ok ? "已复制文案 ✓" : "复制失败";
            if (ok) button.classList.add("is-copied");
            setTimeout(() => {
                button.disabled = false;
                button.classList.remove("is-copied");
                button.textContent = originalText;
            }, 1600);
        };
        const fallbackCopy = () => {
            try {
                const ta = document.createElement("textarea");
                ta.value = text;
                ta.style.position = "fixed";
                ta.style.opacity = "0";
                document.body.appendChild(ta);
                ta.focus();
                ta.select();
                const ok = document.execCommand("copy");
                document.body.removeChild(ta);
                return Boolean(ok);
            } catch {
                return false;
            }
        };
        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
            navigator.clipboard.writeText(text)
                .then(() => finish(true))
                .catch(() => finish(fallbackCopy()));
        } else {
            finish(fallbackCopy());
        }
    }, true);

    document.addEventListener("click", (event) => {
        const button = event.target.closest?.("[data-briefme-copy-image-token]");
        if (!button) return;
        event.preventDefault();
        event.stopPropagation();
        const token = button.getAttribute("data-briefme-copy-image-token");
        if (!token || button.disabled) return;
        button.disabled = true;
        const originalText = button.textContent;
        button.textContent = "复制中…";
        const finish = (ok) => {
            button.textContent = ok ? "已复制图片 ✓" : "复制失败";
            if (ok) button.classList.add("is-copied");
            setTimeout(() => {
                button.disabled = false;
                button.classList.remove("is-copied");
                button.textContent = originalText;
            }, 1800);
        };
        const serverCopy = () =>
            fetch(`/briefme/copy-image?token=${encodeURIComponent(token)}`, { method: "POST" })
                .then((res) => {
                    if (!res.ok) throw new Error("server copy failed");
                    finish(true);
                })
                .catch(() => finish(false));
        const canBrowserImageClip =
            window.isSecureContext &&
            navigator.clipboard &&
            typeof navigator.clipboard.write === "function" &&
            typeof window.ClipboardItem === "function";
        if (canBrowserImageClip) {
            fetch(`/briefme/file?token=${encodeURIComponent(token)}`, { cache: "no-store" })
                .then((res) => {
                    if (!res.ok) throw new Error("fetch image failed");
                    return res.blob();
                })
                .then((blob) => navigator.clipboard.write([new window.ClipboardItem({ "image/png": blob })]))
                .then(() => finish(true))
                .catch(() => serverCopy());
        } else {
            serverCopy();
        }
    }, true);

    document.addEventListener("click", (event) => {
        const button = event.target.closest?.("[data-briefme-file-token]");
        if (!button) return;
        event.preventDefault();
        event.stopPropagation();
        const token = button.getAttribute("data-briefme-file-token");
        if (!token || button.disabled) return;
        button.disabled = true;
        button.classList.add("is-busy");
        const originalText = button.textContent;
        button.textContent = "正在打开…";
        fetch(`/briefme/open-file?token=${encodeURIComponent(token)}`)
            .then((response) => {
                if (!response.ok) throw new Error("open failed");
            })
            .catch(() => {
                button.textContent = "打开失败";
                button.title = "文件可能已被移动、删除，或当前系统不支持定位。";
                setTimeout(() => {
                    button.textContent = originalText;
                }, 1200);
            })
            .finally(() => {
                setTimeout(() => {
                    button.disabled = false;
                    button.classList.remove("is-busy");
                    if (button.textContent === "正在打开…") {
                        button.textContent = originalText;
                    }
                }, 650);
            });
    }, true);

    // 统一按钮动效状态机：
    // hover 只抬升，pointerdown 只压缩，松开只执行一次短回弹。
    // 同一时刻每个控件最多保留一个 Web Animation，避免 CSS/JS 位移互相抢占。
    const motionSelector = "button, .project-seg label";
    const motionStates = new WeakMap();
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    let pressedControl = null;
    let pressedPointerId = null;

    const getMotionState = (control) => {
        let state = motionStates.get(control);
        if (!state) {
            state = {
                hovered: false,
                pressed: false,
                rebounding: false,
                animation: null,
            };
            motionStates.set(control, state);
        }
        return state;
    };

    const canAnimateControl = (control) => {
        if (!(control instanceof HTMLElement) || !control.isConnected) return false;
        if (reducedMotion.matches) return false;
        if (control.matches(":disabled, [aria-disabled='true'], .is-stopping, .is-idle")) {
            return false;
        }
        if (control.closest(".task-dropdown .options")) return false;
        const rect = control.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    };

    const motionMetrics = (control) => {
        const height = control.getBoundingClientRect().height;
        const compact = height <= 34 || Boolean(control.closest(".dock"));
        return {
            lift: compact ? .5 : 1,
            pressY: compact ? .35 : .65,
            pressScale: compact ? .993 : .986,
            bounce: compact ? .10 : .18,
            overshootScale: compact ? 1.0006 : 1.0012,
        };
    };

    const targetPose = (control, state) => {
        const metrics = motionMetrics(control);
        if (state.pressed) {
            return { y: metrics.pressY, scale: metrics.pressScale };
        }
        if (state.hovered) {
            return { y: -metrics.lift, scale: 1 };
        }
        return { y: 0, scale: 1 };
    };

    const applyPose = (control, pose) => {
        if (Math.abs(pose.y) < .01) {
            control.style.removeProperty("translate");
        } else {
            control.style.translate = `0 ${pose.y}px`;
        }
        if (Math.abs(pose.scale - 1) < .0001) {
            control.style.removeProperty("scale");
        } else {
            control.style.scale = String(pose.scale);
        }
    };

    const clearMotion = (control) => {
        const state = getMotionState(control);
        state.animation?.cancel();
        state.animation = null;
        state.pressed = false;
        state.rebounding = false;
        state.hovered = false;
        control.style.removeProperty("translate");
        control.style.removeProperty("scale");
    };

    const animatePose = (
        control,
        state,
        keyframes,
        options,
        finalPose,
        onFinish
    ) => {
        const computed = getComputedStyle(control);
        const fromTranslate = computed.translate || "none";
        const fromScale = computed.scale || "none";
        const frames = keyframes.map((frame, index) => {
            if (index !== 0) return frame;
            return {
                translate: fromTranslate,
                scale: fromScale,
                ...frame,
            };
        });
        state.animation?.cancel();
        const animation = control.animate(frames, {
            ...options,
            fill: "both",
        });
        animation.id = "briefme-control-motion";
        state.animation = animation;
        const finish = () => {
            if (state.animation !== animation) return;
            state.animation = null;
            applyPose(control, finalPose);
            animation.cancel();
            onFinish?.();
        };
        animation.addEventListener("finish", finish, { once: true });
    };

    const animateHover = (control) => {
        if (!canAnimateControl(control)) return;
        const state = getMotionState(control);
        const pose = targetPose(control, state);
        animatePose(
            control,
            state,
            [
                { offset: 0 },
                {
                    translate: `0 ${pose.y}px`,
                    scale: String(pose.scale),
                },
            ],
            {
                duration: 150,
                easing: "cubic-bezier(.2, .72, .2, 1)",
            },
            pose
        );
    };

    const animateRest = (control) => {
        if (!canAnimateControl(control)) return;
        const state = getMotionState(control);
        animatePose(
            control,
            state,
            [
                { offset: 0 },
                { offset: 1, translate: "0 0px", scale: "1" },
            ],
            {
                duration: 170,
                easing: "cubic-bezier(.2, .72, .2, 1)",
            },
            { y: 0, scale: 1 }
        );
    };

    const releaseControl = (control) => {
        if (!(control instanceof HTMLElement) || !control.isConnected) return;
        const state = getMotionState(control);
        if (!state.pressed) return;

        state.pressed = false;
        state.rebounding = true;
        const pose = targetPose(control, state);
        const metrics = motionMetrics(control);

        animatePose(
            control,
            state,
            [
                { offset: 0 },
                {
                    offset: .62,
                    translate: `0 ${pose.y - metrics.bounce}px`,
                    scale: String(metrics.overshootScale),
                },
                {
                    offset: 1,
                    translate: `0 ${pose.y}px`,
                    scale: String(pose.scale),
                },
            ],
            {
                duration: 200,
                easing: "cubic-bezier(.2, .8, .2, 1)",
            },
            pose,
            () => {
                state.rebounding = false;
            }
        );
    };

    document.addEventListener("pointerover", (event) => {
        if (event.pointerType && event.pointerType !== "mouse") return;
        const control = event.target.closest?.(motionSelector);
        if (!control) return;
        if (event.relatedTarget && control.contains(event.relatedTarget)) return;
        const state = getMotionState(control);
        state.hovered = true;
        if (state.pressed) return;
        state.rebounding = false;
        animateHover(control);
    }, true);

    document.addEventListener("pointerout", (event) => {
        if (event.pointerType && event.pointerType !== "mouse") return;
        const control = event.target.closest?.(motionSelector);
        if (!control) return;
        if (event.relatedTarget && control.contains(event.relatedTarget)) return;
        const state = getMotionState(control);
        state.hovered = false;
        if (state.pressed) return;
        state.rebounding = false;
        animateRest(control);
    }, true);

    document.addEventListener("pointerdown", (event) => {
        if (event.button !== 0 || !event.isPrimary) return;
        const control = event.target.closest?.(motionSelector);
        if (!control || !canAnimateControl(control)) return;
        const state = getMotionState(control);
        state.hovered = event.pointerType === "mouse"
            ? Boolean(state.hovered || control.matches(":hover"))
            : false;
        state.pressed = true;
        state.rebounding = false;
        pressedControl = control;
        pressedPointerId = event.pointerId;
        const pose = targetPose(control, state);
        animatePose(
            control,
            state,
            [
                { offset: 0 },
                {
                    offset: 1,
                    translate: `0 ${pose.y}px`,
                    scale: String(pose.scale),
                },
            ],
            {
                duration: 70,
                easing: "cubic-bezier(.25, .62, .3, 1)",
            },
            pose
        );
    }, true);

    document.addEventListener("pointerup", (event) => {
        if (
            pressedPointerId !== null
            && event.pointerId !== pressedPointerId
        ) {
            return;
        }
        const control = pressedControl;
        pressedControl = null;
        pressedPointerId = null;
        if (control) releaseControl(control);
    }, true);

    document.addEventListener("pointercancel", (event) => {
        if (
            pressedPointerId !== null
            && event.pointerId !== pressedPointerId
        ) {
            return;
        }
        const control = pressedControl;
        pressedControl = null;
        pressedPointerId = null;
        if (!control) return;
        const state = getMotionState(control);
        state.pressed = false;
        state.hovered = false;
        animateRest(control);
    }, true);

    reducedMotion.addEventListener?.("change", () => {
        document.querySelectorAll(motionSelector).forEach(clearMotion);
    });

    // 键盘触发的 click 没有 pointerdown/up，补一次完整但更短的按压。
    document.addEventListener("click", (event) => {
        if (event.detail !== 0) return;
        const control = event.target.closest?.(motionSelector);
        if (!control || !canAnimateControl(control)) return;
        const state = getMotionState(control);
        state.pressed = true;
        state.hovered = false;
        const pose = targetPose(control, state);
        animatePose(
            control,
            state,
            [
                { offset: 0 },
                {
                    offset: 1,
                    translate: `0 ${pose.y}px`,
                    scale: String(pose.scale),
                },
            ],
            {
                duration: 60,
                easing: "cubic-bezier(.25, .62, .3, 1)",
            },
            pose,
            () => {
                window.setTimeout(() => releaseControl(control), 45);
            }
        );
    }, true);

    document.addEventListener("keydown", (event) => {
        const target = event.target;
        if (!(target instanceof HTMLTextAreaElement)) return;
        if (!target.closest(".composer-input")) return;
        if (event.key !== "Enter") return;

        // 输入法组合状态中的回车只用于确认候选词。
        if (event.isComposing || event.keyCode === 229) {
            event.stopImmediatePropagation();
            return;
        }

        // Shift+Enter 明确插入换行。不能只依赖浏览器默认行为，因为不同输入法/
        // WebView 下 Gradio 仍可能把组合后的回车识别为提交。
        if (event.shiftKey) {
            event.preventDefault();
            event.stopImmediatePropagation();
            const start = target.selectionStart ?? target.value.length;
            const end = target.selectionEnd ?? start;
            target.setRangeText("\n", start, end, "end");
            const inputEvent = typeof InputEvent === "function"
                ? new InputEvent("input", {
                    bubbles: true,
                    inputType: "insertLineBreak",
                    data: "\n",
                })
                : new Event("input", { bubbles: true });
            target.dispatchEvent(inputEvent);
            return;
        }

        event.preventDefault();
        event.stopImmediatePropagation();
        if (event.repeat || !target.value.trim()) return;

        const sendButton = document.querySelector(".composer .send-btn");
        if (sendButton && !sendButton.disabled) sendButton.click();
    }, true);

    // 发送后只跟随新出现的用户气泡；AI 流式更新不再反复抢占滚动位置。
    const chatScrollKey = "__briefMeChatAutoScrollInstalled";
    if (!window[chatScrollKey]) {
        window[chatScrollKey] = true;
        let pendingUserBaseline = null;
        let pendingUntil = 0;

        const userMessages = () =>
            Array.from(document.querySelectorAll(".chatbot .message.user"));

        const findChatScroller = () => {
            const chatbot = document.querySelector(".chatbot");
            if (!chatbot) return null;
            const bubbleWrap = chatbot.querySelector(".bubble-wrap");
            if (bubbleWrap) return bubbleWrap;
            return [chatbot, ...chatbot.querySelectorAll("*")].find((element) => {
                const style = getComputedStyle(element);
                return /(auto|scroll)/.test(style.overflowY)
                    && element.scrollHeight > element.clientHeight;
            }) || chatbot;
        };

        const scrollToLatestUserMessage = () => {
            const messages = userMessages();
            const scroller = findChatScroller();
            if (!messages.length || !scroller) return false;

            const latest = messages[messages.length - 1];
            const scrollerRect = scroller.getBoundingClientRect();
            const messageRect = latest.getBoundingClientRect();
            const targetTop = Math.max(
                0,
                scroller.scrollTop + messageRect.bottom - scrollerRect.bottom + 18
            );
            const reduceMotion = window.matchMedia(
                "(prefers-reduced-motion: reduce)"
            ).matches;

            if (typeof scroller.scrollTo === "function") {
                scroller.scrollTo({
                    top: targetTop,
                    behavior: reduceMotion ? "auto" : "smooth",
                });
            } else {
                scroller.scrollTop = targetTop;
            }
            return true;
        };

        const flushPendingChatScroll = () => {
            if (pendingUserBaseline === null) return;
            if (userMessages().length > pendingUserBaseline) {
                requestAnimationFrame(() => {
                    requestAnimationFrame(() => {
                        if (scrollToLatestUserMessage()) {
                            pendingUserBaseline = null;
                        }
                    });
                });
            } else if (Date.now() >= pendingUntil) {
                pendingUserBaseline = null;
            }
        };

        const beginPendingChatScroll = () => {
            pendingUserBaseline = userMessages().length;
            pendingUntil = Date.now() + 1800;
            [0, 80, 220, 500, 1000].forEach((delay) => {
                window.setTimeout(flushPendingChatScroll, delay);
            });
        };

        document.addEventListener("click", (event) => {
            const sendButton = event.target.closest?.(".composer .send-btn");
            if (sendButton && !sendButton.disabled) {
                beginPendingChatScroll();
            }
        }, true);

        const chatObserver = new MutationObserver(flushPendingChatScroll);
        chatObserver.observe(document.body, { childList: true, subtree: true });
    }
})();
"""


# =====================================================================
# 独立登录弹窗（Credential Modal）状态与校验辅助
# =====================================================================
def _escape_html(text: str) -> str:
    return html.escape(str(text or ""), quote=True)


def _cred_modal_title_html(mode: str, systems: List[str]) -> str:
    safe_mode = "manage" if mode == "manage" else "task"
    title = "账号管理" if safe_mode == "manage" else "系统登录"
    return (
        f'<div class="cred-modal-title" data-cred-mode="{safe_mode}" '
        f'data-cred-count="{len(systems)}">{title}</div>'
    )


def _cred_banner_html(kind: str, message: str) -> str:
    if not message:
        return ""
    cls = {
        "info": "cred-banner-info",
        "loading": "cred-banner-loading",
        "error": "cred-banner-error",
        "success": "cred-banner-success",
    }.get(kind, "cred-banner-info")
    return f'<div class="cred-banner {cls}">{_escape_html(message)}</div>'


def _cred_section_head_html(
    system_id: str,
    *,
    verified: bool = False,
    error: str = "",
) -> str:
    spec = get_spec(system_id)
    summary = credential_store.summary().get(system_id, {})
    status = summary.get("status", "missing")
    if error:
        pill = '<span class="cred-pill cred-pill-err">登录失败</span>'
    elif verified:
        pill = '<span class="cred-pill cred-pill-ok">已通过</span>'
    elif status == "saved":
        pill = '<span class="cred-pill cred-pill-ok">已保存</span>'
    elif status == "default":
        pill = '<span class="cred-pill cred-pill-default">系统默认</span>'
    elif status == "env":
        pill = '<span class="cred-pill cred-pill-env">来自 .env</span>'
    else:
        pill = '<span class="cred-pill cred-pill-warn">未登录</span>'

    err_html = (
        f'<div class="cred-sec-err">{_escape_html(error)}</div>' if error else ""
    )
    return (
        '<div class="cred-sec-head">'
        '<div class="cred-sec-meta">'
        f'<div class="cred-sec-title" title="{_escape_html(spec.title)}">{_escape_html(spec.title)}</div>'
        f'<div class="cred-sec-url" title="{_escape_html(spec.url)}">{_escape_html(spec.url)}</div>'
        "</div>"
        f"{pill}"
        "</div>"
        f"{err_html}"
    )


_MODAL_HEAD = 4
_MODAL_PER = 4
_MODAL_TAIL = 3


def _modal_output_count() -> int:
    return _MODAL_HEAD + _MODAL_PER * len(SYSTEM_ORDER) + _MODAL_TAIL


def _modal_remember_idx() -> int:
    return _MODAL_HEAD + _MODAL_PER * len(SYSTEM_ORDER)


def _modal_submit_idx() -> int:
    return _modal_remember_idx() + 2


def _modal_user_idx(system_id: str) -> int:
    return _MODAL_HEAD + SYSTEM_ORDER.index(system_id) * _MODAL_PER + 2


def _modal_pass_idx(system_id: str) -> int:
    return _MODAL_HEAD + SYSTEM_ORDER.index(system_id) * _MODAL_PER + 3


def _modal_slot_updates(
    *,
    systems_visible: List[str],
    heads: Optional[Dict[str, str]] = None,
    user_updates: Optional[Dict[str, object]] = None,
    pass_updates: Optional[Dict[str, object]] = None,
) -> list:
    heads = heads or {}
    user_updates = user_updates or {}
    pass_updates = pass_updates or {}
    visible = set(systems_visible)
    slots: list = []
    for sys_id in SYSTEM_ORDER:
        show = sys_id in visible
        slots.append(gr.update(visible=show))
        slots.append(heads.get(sys_id, "") if show else "")
        if show:
            slots.append(user_updates.get(sys_id, gr.update()))
            slots.append(pass_updates.get(sys_id, gr.update()))
        else:
            slots.append(gr.update())
            slots.append(gr.update())
    return slots


def _modal_updates_noop() -> tuple:
    return tuple(gr.update() for _ in range(_modal_output_count()))


def _modal_updates_hidden(state: Optional[Dict] = None) -> tuple:
    next_state = state or {"mode": "task", "systems": [], "verified": {}}
    return (
        next_state,
        gr.update(visible=False),
        gr.update(),
        "",
        *_modal_slot_updates(systems_visible=[]),
        gr.update(),
        gr.update(visible=False),
        gr.update(value="登录", interactive=True),
    )


def _modal_updates_for_pending_auth(pending_auth: Dict) -> tuple:
    systems = [
        s for s in (pending_auth.get("systems") or [])
        if s in CREDENTIAL_SPECS
    ]
    if not systems:
        return _modal_updates_hidden()
    errors = dict(pending_auth.get("errors") or {})
    prefill = dict(pending_auth.get("prefill") or {})
    reason = str(pending_auth.get("reason") or "")
    state = {"mode": "task", "systems": systems, "verified": {}}

    heads: Dict[str, str] = {}
    user_updates: Dict[str, object] = {}
    pass_updates: Dict[str, object] = {}
    for sys_id in systems:
        pre_user = (prefill.get(sys_id) or {}).get("username") or credential_store.get_saved_username(sys_id)
        heads[sys_id] = _cred_section_head_html(sys_id, error=errors.get(sys_id, ""))
        user_updates[sys_id] = gr.update(value=pre_user)
        pass_updates[sys_id] = gr.update(value="", type="password")

    # 正常首次打开保持极简不弹蓝色提示框；仅在密码失效/出错时展示红框错误
    if errors:
        err_lines = ([reason] if reason else []) + [f"• {v}" for v in errors.values() if v]
        banner = _cred_banner_html("error", "\n".join(err_lines))
    else:
        banner = ""

    return (
        state,
        gr.update(visible=True),
        _cred_modal_title_html("task", systems),
        banner,
        *_modal_slot_updates(
            systems_visible=systems,
            heads=heads,
            user_updates=user_updates,
            pass_updates=pass_updates,
        ),
        gr.update(value=True),
        gr.update(visible=False),
        gr.update(value="登录", interactive=True),
    )


def _modal_updates_for_manage(banner_kind: str = "info", banner_text: str = "") -> tuple:
    systems = list(SYSTEM_ORDER)
    initial: Dict[str, Dict[str, object]] = {}
    heads: Dict[str, str] = {}
    user_updates: Dict[str, object] = {}
    pass_updates: Dict[str, object] = {}
    for sys_id in systems:
        rec = credential_store.get_effective(sys_id)
        username = rec.username if rec else credential_store.get_saved_username(sys_id)
        password = rec.password if rec else ""
        initial[sys_id] = {
            "username": username,
            "password": password,
            "saved": rec is not None,
        }
        heads[sys_id] = _cred_section_head_html(sys_id)
        user_updates[sys_id] = gr.update(value=username)
        pass_updates[sys_id] = gr.update(value=password, type="password")
    state = {
        "mode": "manage",
        "systems": systems,
        "verified": {},
        "initial": initial,
    }
    banner = _cred_banner_html(banner_kind, banner_text) if banner_text else ""
    return (
        state,
        gr.update(visible=True),
        _cred_modal_title_html("manage", systems),
        banner,
        *_modal_slot_updates(
            systems_visible=systems,
            heads=heads,
            user_updates=user_updates,
            pass_updates=pass_updates,
        ),
        gr.update(value=True),
        gr.update(visible=True),
        gr.update(value="登录", interactive=True),
    )


def _modal_updates_verifying(state: Dict) -> tuple:
    systems = [s for s in (state.get("systems") or []) if s in CREDENTIAL_SPECS]
    verified = dict(state.get("verified") or {})
    heads = {
        sys_id: _cred_section_head_html(sys_id, verified=(sys_id in verified))
        for sys_id in systems
    }
    return (
        state,
        gr.update(visible=True),
        gr.update(),
        _cred_banner_html("loading", "正在验证登录，请稍候…"),
        *_modal_slot_updates(systems_visible=systems, heads=heads),
        gr.update(),
        gr.update(),
        gr.update(value="登录中…", interactive=False),
    )


def _modal_updates_retry(state: Dict, errors: Dict[str, str], banner_msg: str) -> tuple:
    systems = [s for s in (state.get("systems") or []) if s in CREDENTIAL_SPECS]
    verified = dict(state.get("verified") or {})
    heads = {
        sys_id: _cred_section_head_html(
            sys_id,
            verified=(sys_id in verified and sys_id not in errors),
            error=errors.get(sys_id, ""),
        )
        for sys_id in systems
    }
    return (
        state,
        gr.update(visible=True),
        gr.update(),
        _cred_banner_html("error", banner_msg),
        *_modal_slot_updates(systems_visible=systems, heads=heads),
        gr.update(),
        gr.update(),
        gr.update(value="登录", interactive=True),
    )


def _parse_modal_inputs_map(*field_values, inputs_map=None) -> Dict[str, Tuple[str, str]]:
    if inputs_map is not None:
        parsed = inputs_map
    elif field_values and isinstance(field_values[0], dict):
        parsed = field_values[0]
    else:
        parsed = {}
        pairs = list(field_values)
        if len(pairs) == 4:
            parsed = {
                SAIDI_BINXIN: (pairs[0], pairs[1]),
                YONGYOU_BINXIN: (pairs[2], pairs[3]),
            }
        else:
            for i, sys_id in enumerate(SYSTEM_ORDER):
                if i * 2 + 1 < len(pairs):
                    parsed[sys_id] = (pairs[i * 2], pairs[i * 2 + 1])
    out: Dict[str, Tuple[str, str]] = {}
    for sys_id, pair in (parsed or {}).items():
        if isinstance(pair, (tuple, list)) and len(pair) >= 2:
            out[sys_id] = (str(pair[0] or "").strip(), str(pair[1] or "").strip())
        else:
            out[sys_id] = ("", "")
    return out


def _iter_in_thread(factory, *, poll_interval: float = 0.4, cancel_event=None):
    """后台迭代业务生成器；取消时仅置位事件，由 worker 自行清理并退出。"""
    event_queue: queue.Queue = queue.Queue(maxsize=16)
    sentinel = object()
    stop_event = cancel_event if cancel_event is not None else threading.Event()
    done_event = threading.Event()

    def _put_cancelable(entry) -> bool:
        while not stop_event.is_set():
            try:
                event_queue.put(entry, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    def _put_terminal(entry) -> None:
        if stop_event.is_set():
            try:
                event_queue.put_nowait(entry)
            except queue.Full:
                pass
            return
        while not stop_event.is_set():
            try:
                event_queue.put(entry, timeout=0.2)
                return
            except queue.Full:
                continue

    def _consume_worker() -> None:
        iterator = iter(factory())
        try:
            for item in iterator:
                if stop_event.is_set():
                    break
                if not _put_cancelable(("item", item)):
                    break
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass

    def _worker() -> None:
        try:
            with cancellation_scope(stop_event):
                _consume_worker()
        except TaskCancelled:
            pass
        except Exception as exc:
            _put_terminal(("error", exc))
        finally:
            _put_terminal(("done", sentinel))
            done_event.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    normal_done = False
    try:
        while True:
            if stop_event.is_set() and event_queue.empty() and done_event.is_set():
                break
            try:
                kind, payload = event_queue.get(timeout=poll_interval)
            except queue.Empty:
                if done_event.is_set():
                    break
                yield None
                continue
            if kind == "done":
                normal_done = True
                break
            if kind == "error":
                normal_done = True
                raise payload
            yield payload
    finally:
        if not normal_done:
            stop_event.set()
        worker.join(timeout=1.0)


def _verify_and_save_modal_creds(
    modal_state: Optional[Dict],
    *field_values,
    remember: bool = True,
    verifier=verify_credentials,
    inputs_map=None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[bool, Dict, Dict[str, str], str]:
    """校验弹窗内输入的凭证；勾选自动保存时写入本地，否则仅在本次任务生效。"""
    state = copy.deepcopy(modal_state or {"mode": "task", "systems": [], "verified": {}})
    mode = str(state.get("mode") or "task")
    systems = [
        s for s in (state.get("systems") or [])
        if s in CREDENTIAL_SPECS
    ]
    verified = dict(state.get("verified") or {})
    inputs_map = _parse_modal_inputs_map(*field_values, inputs_map=inputs_map)

    if mode == "manage":
        initial_map = state.get("initial") if isinstance(state.get("initial"), dict) else {}
        changed_targets = []
        unchanged_saved_any = False
        for sys_id in systems:
            u, p = inputs_map.get(sys_id, ("", ""))
            init = initial_map.get(sys_id) if isinstance(initial_map.get(sys_id), dict) else {}
            init_u = str(init.get("username") or "")
            init_p = str(init.get("password") or "")
            is_saved = bool(init.get("saved")) and credential_store.get_effective(sys_id) is not None
            if is_saved and u == init_u and p == init_p and u and p:
                unchanged_saved_any = True
                continue
            if (u != init_u or p != init_p) and (u or p):
                changed_targets.append(sys_id)
            elif p or (u and credential_store.get_effective(sys_id) is None):
                changed_targets.append(sys_id)

        if changed_targets:
            targets = changed_targets
        elif unchanged_saved_any:
            return True, state, {}, ""
        else:
            return (
                False,
                state,
                {},
                "请输入需要新增或更新的账号密码后再点击「登录」。",
            )
    else:
        targets = systems

    errors: Dict[str, str] = {}
    for sys_id in targets:
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelled("任务已由用户停止")
        u, p = inputs_map.get(sys_id, ("", ""))
        prev = verified.get(sys_id)
        if isinstance(prev, dict) and prev.get("username") == u and prev.get("password") == p and u and p:
            if remember:
                if cancel_event is not None and cancel_event.is_set():
                    raise TaskCancelled("任务已由用户停止")
                credential_store.save(sys_id, u, p)
            continue
        if not u or not p:
            spec = get_spec(sys_id)
            errors[sys_id] = f"请填写{spec.user_label}和{spec.pass_label}。"
            continue
        res = verifier(sys_id, u, p)
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelled("任务已由用户停止")
        if res.ok:
            if remember:
                credential_store.save(sys_id, u, p)
            verified[sys_id] = {"username": u, "password": p}
        else:
            verified.pop(sys_id, None)
            errors[sys_id] = res.message or f"{get_spec(sys_id).title}登录失败，请检查账号密码。"

    state["verified"] = verified
    state["remember"] = bool(remember)
    if errors:
        lines = ["登录失败，请核对账号密码后重试："]
        for sys_id in targets:
            if sys_id in errors:
                lines.append(f"• {errors[sys_id]}")
        return False, state, errors, "\n".join(lines)
    return True, state, {}, ""


# =====================================================================
# UI 组装
# =====================================================================
def build_ui() -> gr.Blocks:
    from agent.yongfeng.sheet_sync.ui_bridge import ChatUploadBar

    catalog = _quick_prompt_catalog()
    preferred_download_dir = _load_download_dir_preference()

    def _update_businesses(project):
        cat = _quick_prompt_catalog()
        first_business = next(iter(cat[project]))
        first_command = next(iter(cat[project][first_business]))
        text, hint = cat[project][first_business][first_command]
        return (
            gr.update(choices=list(cat[project].keys()), value=first_business),
            gr.update(choices=list(cat[project][first_business].keys()), value=first_command),
            _quick_prompt_hint_html(hint),
            text,
        )

    def _update_commands(project, business):
        cat = _quick_prompt_catalog()
        first_command = next(iter(cat[project][business]))
        text, hint = cat[project][business][first_command]
        return (
            gr.update(choices=list(cat[project][business].keys()), value=first_command),
            _quick_prompt_hint_html(hint),
            text,
        )

    def _select_command(project, business, command):
        cat = _quick_prompt_catalog()
        text, hint = cat[project][business][command]
        return _quick_prompt_hint_html(hint), text

    with gr.Blocks(
        title="BriefMe · 多场景数据统计助手",
        fill_height=True,
    ) as demo:

        # ------- 顶部应用栏 -------
        with gr.Row(elem_classes="app-bar"):
            with gr.Column(scale=5, min_width=260, elem_classes="brand-col"):
                gr.HTML(BRAND_HTML, elem_classes="bare")
            with gr.Column(scale=5, min_width=380, elem_classes="status-col"):
                with gr.Row(elem_classes="status-row"):
                    status_display = gr.HTML(
                        _status_html(checks={}), elem_classes="bare status-html"
                    )
                    creds_btn = gr.Button(
                        "账号密码", size="sm", elem_classes="ghost-btn creds-btn"
                    )
                    refresh_btn = gr.Button(
                        "刷新状态",
                        size="sm",
                        elem_classes="ghost-btn refresh-btn status-refresh-btn",
                    )

        # ------- 左右分栏 -------
        with gr.Row(elem_classes="workspace"):
            # --- 左侧：指令台（标题 / 选择 / 预览 / 填入按钮同处一张卡片）---
            with gr.Column(scale=1, min_width=320, elem_classes="side-col"):
                with gr.Group(elem_classes="card"):
                    gr.HTML(
                        '<div class="card-head">'
                        '<div class="card-title">快捷指令</div>'
                        "</div>",
                        elem_classes="bare",
                    )
                    with gr.Column(elem_classes="card-body"):
                        with gr.Column(elem_classes="card-section"):
                            gr.HTML(
                                '<div class="section-label">项目</div>',
                                elem_classes="bare",
                            )
                            project_select = gr.Radio(
                                choices=list(catalog.keys()),
                                value="永锋钢铁",
                                show_label=False,
                                container=False,
                                elem_classes="project-seg",
                            )
                        with gr.Column(elem_classes="card-section"):
                            gr.HTML(
                                '<div class="section-label">业务</div>',
                                elem_classes="bare",
                            )
                            business_select = gr.Dropdown(
                                choices=list(catalog["永锋钢铁"].keys()),
                                value="打包带钢卷",
                                show_label=False,
                                container=False,
                                filterable=False,
                                allow_custom_value=False,
                                elem_classes="task-dropdown business-dropdown",
                            )
                        with gr.Column(elem_classes="card-section"):
                            gr.HTML(
                                '<div class="section-label">指令</div>',
                                elem_classes="bare",
                            )
                            command_select = gr.Dropdown(
                                choices=list(
                                    catalog["永锋钢铁"]["打包带钢卷"].keys()
                                ),
                                value="昨日打包带情况",
                                show_label=False,
                                container=False,
                                filterable=False,
                                allow_custom_value=False,
                                elem_classes="task-dropdown command-dropdown",
                            )
                        with gr.Column(elem_classes="card-section"):
                            gr.HTML(
                                '<div class="section-label">待发送内容</div>',
                                elem_classes="bare",
                            )
                            init_text, init_hint = catalog["永锋钢铁"]["打包带钢卷"][
                                "昨日打包带情况"
                            ]
                            command_preview = gr.Textbox(
                                value=init_text,
                                show_label=False,
                                interactive=False,
                                lines=3,
                                container=False,
                                elem_classes="preview-box",
                            )
                            command_hint = gr.HTML(
                                value=_quick_prompt_hint_html(init_hint),
                                elem_classes="bare cmd-hint-wrap",
                            )
                            fill_btn = gr.Button(
                                "填入输入框",
                                variant="primary",
                                size="sm",
                                elem_classes="fill-btn",
                            )

                # 从属卡片 1：文件下载路径（常展开）
                with gr.Group(elem_classes="card card-flat setting-card"):
                    gr.HTML(
                        '<div class="card-head">'
                        '<div class="card-title">文件下载路径</div>'
                        "</div>",
                        elem_classes="bare",
                    )
                    with gr.Column(elem_classes="card-body"):
                        download_dir = gr.Textbox(
                            show_label=False,
                            container=True,
                            value=preferred_download_dir,
                            placeholder=DEFAULT_DOWNLOAD_DIR,
                            lines=1,
                            elem_classes="path-input",
                        )
                        with gr.Row(elem_classes="path-actions"):
                            open_folder_btn = gr.Button(
                                "打开文件夹",
                                variant="secondary",
                                size="sm",
                                elem_classes="path-action-btn",
                            )
                            choose_path_btn = gr.Button(
                                "选择路径",
                                variant="primary",
                                size="sm",
                                elem_classes="path-action-btn",
                            )

                # 从属卡片 2：文件上传（常展开，重点强调投放区）
                with gr.Group(elem_classes="card card-flat setting-card upload-card"):
                    gr.HTML(
                        '<div class="card-head">'
                        '<div class="card-title">文件上传</div>'
                        '<div class="card-note">永锋扣杂核对 · 人工检判表</div>'
                        "</div>",
                        elem_classes="bare",
                    )
                    with gr.Column(elem_classes="card-body"):
                        manual_file = gr.File(
                            label="永锋人工检判表",
                            file_types=[".xlsx"],
                            type="filepath",
                            show_label=False,
                            elem_classes="upload-zone",
                        )

            # --- 右侧：对话 + 产物停靠 ---
            with gr.Column(scale=4, min_width=480, elem_classes="main-col"):
                with gr.Group(elem_classes="card chat-card"):
                    with gr.Row(elem_classes="card-head"):
                        chat_head_html = gr.HTML(
                            value=_chat_head_html(running=False),
                            elem_classes="bare head-left chat-head-html",
                        )
                        clear_btn = gr.Button(
                            "清空对话",
                            size="sm",
                            variant="secondary",
                            elem_classes="ghost-btn head-btn",
                        )
                    chatbot = gr.Chatbot(
                        height=520,
                        show_label=False,
                        render_markdown=True,
                        elem_classes="chatbot",
                        avatar_images=(None, None),
                        container=False,
                        layout="bubble",
                        group_consecutive_messages=False,
                        placeholder=(
                            '<div class="chat-empty">'
                            '<div class="chat-empty-title">你好，我是 BriefMe</div>'
                            '<div class="chat-empty-sub">'
                            "中冶赛迪多场景数据统计助手。左侧挑一条快捷指令，"
                            "或在下方直接输入问题。"
                            "</div>"
                            '<div class="chat-empty-eg">'
                            "试试：发 2026-04-15 的废钢检判情况"
                            "</div>"
                            "</div>"
                        ),
                    )
                    upload_bar = ChatUploadBar(
                        show_progress=True,
                        register_file=_register_file_selection_target,
                        report_root=YONGFENG_ROOT,
                    )
                    gr.HTML(
                        '<div class="chat-stop-divider">'
                        "<span>对话已终止</span>"
                        "</div>",
                        elem_classes="chat-stop-divider-wrap",
                    )
                    with gr.Row(elem_classes="composer"):
                        msg = gr.Textbox(
                            placeholder="输入消息，如：发 2026-04-15 的废钢检判情况 ...",
                            show_label=False,
                            scale=9,
                            container=False,
                            autofocus=True,
                            lines=3,
                            elem_classes="composer-input",
                        )
                        with gr.Column(
                            scale=1,
                            min_width=104,
                            elem_classes="send-actions",
                        ):
                            stop_btn = gr.Button(
                                "终止对话",
                                size="sm",
                                variant="secondary",
                                elem_classes=["stop-btn", "is-idle"],
                            )
                            submit_btn = gr.Button(
                                "发送",
                                variant="primary",
                                elem_classes="send-btn",
                            )

                initial_runs = reconcile_stale_running_runs(_snapshot_active_run_ids())
                initial_run = initial_runs[0] if initial_runs else _legacy_run_from_scan()
                initial_session = {
                    "vpn_state": "unknown",
                    "messages": [],
                    "current_run": initial_run,
                    "recent_runs": initial_runs,
                    "chat_tasks": {},
                }
                (
                    artifact_summary_init,
                    product_history_init,
                    image_summary_init,
                    gallery_init,
                    package_history_init,
                    log_summary_init,
                    log_history_init,
                ) = _output_view(initial_session)
                with gr.Group(elem_classes="card dock-card"):
                    gr.HTML(
                        '<div class="card-head">'
                        '<div class="card-title">输出中心</div>'
                        "</div>",
                        elem_classes="bare",
                    )
                    with gr.Tabs(elem_classes="dock"):
                        with gr.Tab("日志"):
                            with gr.Column(
                                elem_classes="output-content-panel output-log-panel"
                            ):
                                log_summary = gr.HTML(
                                    value=log_summary_init,
                                    elem_classes="output-summary-html",
                                )
                                log_history_display = gr.HTML(
                                    value=log_history_init,
                                    elem_classes="output-log-history",
                                )
                                log_refresh_btn = gr.Button(
                                    "刷新日志",
                                    size="sm",
                                    elem_classes="ghost-btn refresh-btn log-refresh-btn",
                                )
                                log_timer = gr.Timer(2.0, active=True)
                        with gr.Tab("文档"):
                            with gr.Column(elem_classes="output-content-panel"):
                                artifact_summary = gr.HTML(
                                    value=artifact_summary_init,
                                    elem_classes="output-summary-html",
                                )
                                artifact_file_panel = gr.HTML(
                                    value=product_history_init,
                                    elem_classes="output-artifact-files",
                                    container=False,
                                )
                                open_output_dir_btn = gr.Button(
                                    "打开所在文件夹",
                                    size="sm",
                                    variant="secondary",
                                    elem_classes="output-action-btn",
                                )
                        with gr.Tab("图片"):
                            with gr.Column(
                                elem_classes="output-content-panel output-image-panel"
                            ):
                                image_summary = gr.HTML(
                                    value=image_summary_init,
                                    elem_classes="output-summary-html",
                                )
                                with gr.Row(
                                    elem_classes="output-image-content-row"
                                ):
                                    with gr.Column(
                                        scale=2,
                                        min_width=0,
                                        elem_classes="output-gallery-column",
                                    ):
                                        gr.HTML(
                                            '<div class="artifact-panel-head">'
                                            "<strong>最近生成的图片</strong>"
                                            "</div>",
                                            elem_classes="artifact-panel-head-html",
                                        )
                                        gallery = gr.Gallery(
                                            label="最近生成的图片",
                                            value=gallery_init,
                                            columns=4,
                                            height=210,
                                            show_label=False,
                                            allow_preview=True,
                                            elem_classes="output-gallery",
                                        )
                                    with gr.Column(
                                        scale=1,
                                        min_width=260,
                                        elem_classes="output-zip-column",
                                    ):
                                        image_zip_panel = gr.HTML(
                                            value=package_history_init,
                                            elem_classes="output-zip-files",
                                            container=False,
                                        )
                                open_image_dir_btn = gr.Button(
                                    "打开图片目录",
                                    size="sm",
                                    variant="secondary",
                                    elem_classes="output-action-btn",
                                )
        session = gr.State(initial_session)
        log_cache = gr.State(
            {"summary": log_summary_init, "history": log_history_init, "chat_running": False}
        )
        cred_modal_state = gr.State({"mode": "task", "systems": [], "verified": {}})

        # ------- 独立登录弹窗（Credential Modal） -------
        with gr.Column(
            visible=False,
            elem_id="cred-modal-backdrop",
            elem_classes=["cred-modal-backdrop"],
        ) as cred_modal:
            with gr.Column(elem_classes=["cred-modal-card"]):
                with gr.Column(elem_classes=["cred-modal-header"]):
                    with gr.Row(elem_classes=["cred-modal-head"]):
                        cred_modal_title = gr.HTML(
                            '<div class="cred-modal-title" data-cred-mode="task" data-cred-count="0">系统登录</div>',
                            elem_classes=["bare", "cred-title-slot"],
                        )
                        cred_close_btn = gr.Button(
                            "×",
                            size="sm",
                            variant="secondary",
                            elem_classes="cred-close-btn",
                        )
                    cred_modal_banner = gr.HTML(
                        "",
                        elem_classes=["bare", "cred-banner-slot"],
                    )

                with gr.Column(elem_classes=["cred-modal-body"]):
                    with gr.Column(elem_classes=["cred-sections-grid"]):
                        cred_sections: List[Tuple[str, object, object, object, object]] = []
                        for sys_id in SYSTEM_ORDER:
                            spec = get_spec(sys_id)
                            with gr.Column(
                                visible=False,
                                elem_classes=["cred-section"],
                            ) as cred_box:
                                cred_head = gr.HTML("", elem_classes="bare")
                                cred_user = gr.Textbox(
                                    label=spec.user_label,
                                    placeholder="请输入账号",
                                    lines=1,
                                    max_lines=1,
                                    container=False,
                                    elem_classes="cred-input",
                                )
                                cred_pass = gr.Textbox(
                                    label=spec.pass_label,
                                    placeholder="请输入密码",
                                    type="password",
                                    lines=1,
                                    max_lines=1,
                                    container=False,
                                    elem_classes=["cred-input", "cred-pass-input"],
                                )
                            cred_sections.append((sys_id, cred_box, cred_head, cred_user, cred_pass))

                with gr.Column(elem_classes=["cred-modal-footer"]):
                    with gr.Row(elem_classes=["cred-footer-bar"]):
                        with gr.Row(elem_classes=["cred-remember-row"]):
                            cred_remember = gr.Checkbox(
                                label="自动保存密码",
                                value=True,
                                container=False,
                                elem_classes="cred-remember",
                            )
                            cred_clear_btn = gr.Button(
                                "清除已存密码",
                                size="sm",
                                variant="secondary",
                                visible=False,
                                elem_classes="cred-clear-btn",
                            )

                        with gr.Row(elem_classes=["cred-modal-actions"]):
                            cred_cancel_btn = gr.Button(
                                "取消",
                                size="lg",
                                variant="secondary",
                                elem_classes="cred-cancel-btn",
                            )
                            cred_submit_btn = gr.Button(
                                "登录",
                                size="lg",
                                variant="primary",
                                elem_classes="cred-submit-btn",
                            )

        cred_modal_outputs = [
            cred_modal_state,
            cred_modal,
            cred_modal_title,
            cred_modal_banner,
        ]
        for _, cred_box, cred_head, cred_user, cred_pass in cred_sections:
            cred_modal_outputs.extend([cred_box, cred_head, cred_user, cred_pass])
        cred_modal_outputs.extend([
            cred_remember,
            cred_clear_btn,
            cred_submit_btn,
        ])

# --- 绑定：输入/按钮 ---
        def _sync_append(message, history, upload_state):
            history = _normalize_chat_history(history)
            message = (message or "").strip()
            if message:
                history.append({"role": "user", "content": message})
            return "", history, "", *upload_bar.reset(upload_state)

        def _clear_with_upload(session, upload_state):
            return *clear_chat(session), "", *upload_bar.reset(upload_state)

        def _attach_run_output_dir(session_obj, raw_path: str) -> None:
            if not raw_path or not isinstance(session_obj, dict):
                return
            run_data = session_obj.get("current_run")
            if isinstance(run_data, dict):
                run_obj = run_from_dict(run_data)
                add_output_dir(run_obj, raw_path)
                sync_current_run(session_obj, run_obj)
            try:
                resolved = str(Path(raw_path).expanduser().resolve())
                if resolved not in demo.allowed_paths:
                    demo.allowed_paths.append(resolved)
            except OSError:
                pass

        def pack_multilabel_handler(
            message,
            history,
            session,
            save_dir,
            *,
            site: str = "shenglong",
            merged: bool = False,
            cancel_event=None,
        ):
            history = _normalize_chat_history(history)
            cancel_event = cancel_event or threading.Event()
            dest = (save_dir or "").strip() or _parse_save_path(message)
            if site == "yongfeng":
                dates = parse_yongfeng_dates(message)
                pack_fn = pack_yongfeng_multilabel
                site_name = "永锋"
            elif site == "binxin":
                dates = parse_binxin_dates(message)
                pack_fn = pack_binxin_merged if merged else pack_binxin_multilabel
                site_name = "镔鑫"
                dest = str(
                    resolve_bxsteel_pack_dir(dest or DOWNLOADS_ROOT, dates=dates or None)
                )
            else:
                dates = parse_shenglong_dates(message)
                pack_fn = pack_shenglong_multilabel
                site_name = "盛隆"
            xlsx, pptx, imgs = _scan_latest_artifacts()
            if not dest:
                history.append({
                    "role": "assistant",
                    "content": (
                        "请先在左侧「文件下载路径」填写下载目录（须与下载时同一目录），"
                        f"再打包【{site_name}】多标签数据集。"
                    ),
                })
                yield history, session, xlsx, pptx, imgs, None
                return
            _attach_run_output_dir(session, dest)
            pack_title = (
                f"📦 正在跨日期合并打包【{site_name}】已筛图片（日期合并、重废合并为单项）\n目录：{dest}"
                if (site == "binxin" and merged)
                else f"📦 正在打包【{site_name}】已筛图片数据集\n目录：{dest}"
            )
            action_label = (
                f"正在合并打包【{site_name}】多标签与分料型分割包"
                if (site == "binxin" and merged)
                else f"正在打包【{site_name}】多标签与分割数据集"
            )
            pack_started = time.monotonic()
            pack_last_sec = -1
            history.append({
                "role": "assistant",
                "content": _render_stream_content(
                    pack_title,
                    [],
                    running=True,
                    action_label=action_label,
                    elapsed=0.0,
                    idle_elapsed=0.0,
                    slow_hint="正在压缩图片并生成数据集包，请稍候…",
                ),
            })
            yield history, session, xlsx, pptx, imgs, None
            result = None
            try:
                def _run_pack_gen():
                    yield pack_fn(dest, dates=dates or None)

                for event in _iter_in_thread(_run_pack_gen, cancel_event=cancel_event):
                    if event is None:
                        now = time.monotonic()
                        sec = int(now - pack_started)
                        if sec != pack_last_sec:
                            pack_last_sec = sec
                            history[-1]["content"] = _render_stream_content(
                                pack_title,
                                [],
                                running=True,
                                action_label=action_label,
                                elapsed=now - pack_started,
                                idle_elapsed=now - pack_started,
                                slow_hint="正在压缩图片并生成数据集包，请稍候…",
                            )
                        yield history, session, xlsx, pptx, imgs, None
                        continue
                    result = event
            except TaskCancelled:
                if isinstance(session, dict):
                    session["_run_cancelled"] = True
                history[-1]["content"] = "任务已由用户停止"
                yield history, session, xlsx, pptx, imgs, None
                return
            except Exception as exc:
                if isinstance(session, dict):
                    session["_run_failed"] = True
                history[-1]["content"] = f"❌ 打包失败：{exc}"
                yield history, session, xlsx, pptx, imgs, None
                return
            if cancel_event.is_set() and result is None:
                if isinstance(session, dict):
                    session["_run_cancelled"] = True
                history[-1]["content"] = "任务已由用户停止"
                yield history, session, xlsx, pptx, imgs, None
                return
            result = result or {}
            if site == "binxin" and merged:
                merged_dir = result.get("merged_dir") or ""
                if merged_dir:
                    _attach_run_output_dir(session, merged_dir)
                lines = ["✅ 【镔鑫】跨日期合并打包完成（日期已合并，重废合并为单项，其余料型独立成包）"]
                used_dates = result.get("dates") or []
                if used_dates and result.get("zip_files"):
                    lines.append(f"- 合并日期：{'、'.join(used_dates)}（共 {result.get('images', 0)} 张）")
                    lines.append(f"- 输出目录：{merged_dir}")
                    lines.append(f"- 多标签包：{Path(result['multilabel_zip']).name}")
                    groups = result.get("groups") or {}
                    if groups:
                        group_text = "、".join(f"{k}（{v} 张）" for k, v in groups.items())
                        lines.append(f"- 分料型实例/边缘分割包：{group_text}")
                    else:
                        lines.append("- 分料型实例/边缘分割包：无可用料型分组")
                    skipped = result.get("skipped_dates") or []
                    if skipped:
                        lines.append(f"- 空目录已跳过：{'、'.join(skipped)}")
                else:
                    lines.append(
                        f"未生成压缩包，请确认目录 `{result.get('output_dir') or dest}` 下"
                        "有按日期（YYYY-MM-DD）存放的车次图片。"
                    )
            elif site == "binxin":
                lines = ["✅ 【镔鑫】筛图后打包完成（已同步按剩余图片重打实例/边缘分割包）"]
                for day in result.get("days") or []:
                    if day.get("skipped"):
                        lines.append(f"- {day.get('date')}：没有可打包的图片，已跳过（旧包已清理）")
                    else:
                        lines.append(f"- {day.get('date')}（剩余 {day.get('images')} 张）：")
                        lines.append(f"  - 多标签包：{day.get('zip')}")
                        seg_zips = day.get("seg_zips") or []
                        if seg_zips:
                            seg_names = "、".join(Path(p).name for p in seg_zips)
                            lines.append(f"  - 重打分割包：{seg_names}")
                        else:
                            lines.append("  - 重打分割包：无可用料型分组")
                if not result.get("zip_files"):
                    lines.append(
                        f"未生成压缩包，请确认目录 `{result.get('output_dir') or dest}` 下"
                        "有按日期（YYYY-MM-DD）存放的车次图片。"
                    )
            else:
                lines = [f"✅ 已按人工筛完后的原图打包「废钢多标签分类数据集」（{site_name}）"]
                for day in result.get("days") or []:
                    if day.get("skipped"):
                        lines.append(f"- {day.get('date')}: 没有可打包的图，已跳过")
                    else:
                        lines.append(
                            f"- {day.get('date')}: {day.get('images')} 张 → {day.get('zip')}"
                        )
                if not result.get("zip_files"):
                    lines.append("没有生成任何压缩包。请确认目录里还有车次图片。")
            history[-1]["content"] = "\n".join(lines)
            yield history, session, xlsx, pptx, imgs, None

        def download_image_handler(
            message,
            history,
            session,
            save_dir,
            *,
            site: str,
            cancel_event=None,
        ):
            history = _normalize_chat_history(history)
            cancel_event = cancel_event or threading.Event()
            dest = (save_dir or "").strip() or _parse_save_path(message)
            if site == "yongfeng":
                dates = parse_yongfeng_dates(message)
                iter_fn = iter_yongfeng_images
                site_name = "永锋"
                source = "srape-steel"
                example = "永锋图像"
                kind = "检判原图"
            elif site == "binxin":
                dates = parse_binxin_dates(message)
                iter_fn = iter_binxin_images
                site_name = "镔鑫"
                source = "赛迪废钢系统"
                example = "镔鑫球机图"
                kind = "球机原图"
                dest = str(resolve_bxsteel_download_dir(dest or DOWNLOADS_ROOT))
            else:
                dates = parse_shenglong_dates(message)
                iter_fn = iter_shenglong_images
                site_name = "盛隆"
                source = "3000"
                example = "盛隆图像"
                kind = "检判原图"
            xlsx, pptx, imgs = _scan_latest_artifacts()
            if not dest:
                history.append({
                    "role": "assistant",
                    "content": (
                        "请先在左侧「文件下载路径」选择保存目录，例如 "
                        f"`/Users/你的用户名/Desktop/{example}`，再发送下载指令。"
                        "图片边下边存，中断后重跑同一日期会自动跳过已有文件。"
                    ),
                })
                yield history, session, xlsx, pptx, imgs, None
                return
            if not dates:
                if site == "binxin":
                    no_date_msg = (
                        "请写明要下载的日期，支持以下写法：\n"
                        "- 单日：`下载 2026-12-01 的【镔鑫】球机原图`\n"
                        "- 区间：`下载 2026-12-01 到 2026-12-07 的【镔鑫】球机原图`\n"
                        "- 多日：`下载 2026-12-01、2026-12-03 的【镔鑫】球机原图`（只下所列日期）"
                    )
                else:
                    no_date_msg = (
                        f"请写明日期。单日：下载 2026-09-01 的【{site_name}】{kind}；"
                        f"多日：下载 2026-08-31、2026-09-01 的【{site_name}】{kind}；"
                        f"连续区间：下载 2026-08-31 到 2026-09-01 的【{site_name}】{kind}。"
                    )
                history.append({"role": "assistant", "content": no_date_msg})
                yield history, session, xlsx, pptx, imgs, None
                return

            _attach_run_output_dir(session, dest)

            download_cred_map = {
                "binxin": ([SAIDI_BINXIN], "bxsteel_download_images", "赛迪废钢系统"),
                "shenglong": ([SHENGLONG_SCRAP], "download_shenglong_images", "盛隆废钢系统"),
                "yongfeng": ([YONGFENG_SCRAP], "download_yongfeng_images", "永锋废钢检判系统"),
            }
            req_systems, tool_name, login_title = download_cred_map[site]
            missing = credential_store.missing_systems(req_systems)
            if missing:
                reply = SteelCoilAgent._set_pending_auth(
                    session,
                    systems=missing,
                    tool_name=tool_name,
                    tool_args={
                        "start_date": dates[0],
                        "end_date": dates[-1],
                        "output_dir": dest,
                        "dates": dates,
                    },
                    user_message=message,
                    reason=(
                        f"下载【{site_name}】{kind}前需要先登录{login_title}，"
                        "登录成功后会自动继续下载。"
                    ),
                )
                history.append({"role": "assistant", "content": reply})
                yield history, session, xlsx, pptx, imgs, None
                return

            date_label = "、".join(dates)
            note = ""
            if site == "shenglong" and "MINIO图像下载" in message:
                note = "已改为走 3000 业务系统，不再扫描 MinIO 桶。\n"
            if site == "binxin":
                start_text = (
                    f"📥 正在下载【镔鑫】球机原图（{date_label}）\n"
                    f"保存目录：{dest}\n"
                    "图片边下边存，如中途中断，重跑会自动跳过已有文件。"
                )
            else:
                start_text = (
                    f"{note}📥 开始从 {source} 下载 {date_label} 的【{site_name}】智能判级原图\n"
                    f"保存目录：{dest}\n"
                    "每下一车就会写到磁盘，可在该目录看进度。"
                )
            stream_action = f"正在下载【{site_name}】{kind}并自动打包"
            stream_slow_hint = "当前车次下载或打包耗时较长，仍在执行中，请稍候…"
            started_at = time.monotonic()
            last_update_at = started_at
            last_tick_sec = 0
            progress_lines: List[str] = []
            history.append({
                "role": "assistant",
                "content": _render_stream_content(
                    start_text,
                    progress_lines,
                    running=True,
                    action_label=stream_action,
                    elapsed=0.0,
                    idle_elapsed=0.0,
                    slow_hint=stream_slow_hint,
                ),
            })
            yield history, session, xlsx, pptx, imgs, None

            try:
                for event in _iter_in_thread(
                    lambda: iter_fn(output_dir=dest, dates=dates),
                    cancel_event=cancel_event,
                ):
                    if event is None:
                        now = time.monotonic()
                        sec = int(now - started_at)
                        if sec != last_tick_sec:
                            last_tick_sec = sec
                            history[-1]["content"] = _render_stream_content(
                                start_text,
                                progress_lines,
                                running=True,
                                action_label=stream_action,
                                elapsed=now - started_at,
                                idle_elapsed=now - last_update_at,
                                slow_hint=stream_slow_hint,
                            )
                        yield history, session, xlsx, pptx, imgs, None
                        continue
                    if event.get("type") == "done":
                        result = event.get("result") or {}
                        zips = result.get("zip_files") or []
                        zip_text = "\n".join(f"- {p}" for p in zips) if zips else "- 无"
                        scp_text = (result.get("scp_report") or "").strip()
                        if site == "binxin":
                            skip_parts = []
                            if result.get("skipped_no_manual"):
                                skip_parts.append(f"无人工判级 {result['skipped_no_manual']} 车")
                            if result.get("skipped_no_images"):
                                skip_parts.append(f"无原图 {result['skipped_no_images']} 车")
                            skip_note = f"（已跳过：{'、'.join(skip_parts)}）" if skip_parts else ""
                            done_block = (
                                "✅ 下载与初步分割打包完成\n"
                                f"- 图片统计：新下载 {result.get('success', 0)} 张，"
                                f"跳过已有 {result.get('skipped_existing', 0)} 张，"
                                f"失败 {result.get('failed', 0)} 张{skip_note}\n"
                                f"- 保存目录：{result.get('output_dir') or dest}\n"
                                f"- 自动生成的分割包：\n{zip_text}\n\n"
                                "下一步：先打开车次文件夹删掉不合格图片，再按需选择打包方式（会生成多标签包，并按剩余图片同步重打分割包）：\n"
                                "- 全部日期（按天分别打包）：`打包目录下全部已筛好的【镔鑫】多标签与分割包`\n"
                                f"- 指定日期：`打包 {dates[0]} 的已筛【镔鑫】多标签与分割包`\n"
                                "- 合并打包（日期合并、重废合并为单项）：`合并打包目录下全部已筛好的【镔鑫】多标签与分割包（日期合并、重废合并为单项）`"
                            )
                        else:
                            if site == "yongfeng":
                                pack_note = (
                                    "已自动打好「废钢分类数据集」，以及按主料型的实例分割包和边缘分割包。\n"
                                    "永锋不再另打「废钢多标签分类数据集」。"
                                )
                                pack_label = "废钢分类数据集和按料型的实例/边缘分割包"
                            else:
                                pack_note = (
                                    "「废钢多标签分类数据集」还没打。"
                                    "请按日期、按车次打开文件夹删掉不合格图，"
                                    "再点指令「确认打包多标签」或在对话里发送：确认打包【盛隆】废钢多标签分类数据集。"
                                )
                                pack_label = "实例/边缘分割包"
                            scp_block = f"{scp_text}\n" if scp_text else ""
                            done_block = (
                                f"✅ 完成：新下载 {result.get('success', 0)} 张，"
                                f"跳过 {result.get('skipped_existing', 0)} 张，"
                                f"失败 {result.get('failed', 0)} 张\n"
                                f"进度日志：{result.get('output_dir')}/download_progress.log\n"
                                f"{pack_label}：\n{zip_text}\n"
                                f"{scp_block}"
                                f"{pack_note}"
                            )
                        history[-1]["content"] = _render_stream_content(
                            start_text,
                            progress_lines,
                            running=False,
                            final_block=done_block,
                        )
                    else:
                        msg_line = event.get("message") or ""
                        if msg_line:
                            progress_lines.append(msg_line)
                            last_update_at = time.monotonic()
                            last_tick_sec = int(last_update_at - started_at)
                        now = time.monotonic()
                        history[-1]["content"] = _render_stream_content(
                            start_text,
                            progress_lines,
                            running=True,
                            action_label=stream_action,
                            elapsed=now - started_at,
                            idle_elapsed=now - last_update_at,
                            slow_hint=stream_slow_hint,
                        )
                    xlsx, pptx, imgs = _scan_latest_artifacts()
                    yield history, session, xlsx, pptx, imgs, None
            except CredentialAuthError as exc:
                credential_store.invalidate_password(exc.system_id)
                reply = SteelCoilAgent._set_pending_auth(
                    session,
                    systems=[exc.system_id],
                    tool_name=tool_name,
                    tool_args={
                        "start_date": dates[0],
                        "end_date": dates[-1],
                        "output_dir": dest,
                        "dates": dates,
                    },
                    user_message=message,
                    reason=(
                        f"本地保存的{get_spec(exc.system_id).title}密码验证失败"
                        "（可能已过期或已修改），请重新填写并登录。"
                    ),
                    errors={exc.system_id: exc.detail},
                )
                history[-1]["content"] = _render_stream_content(
                    start_text,
                    progress_lines,
                    running=False,
                    final_block=reply,
                )
                xlsx, pptx, imgs = _scan_latest_artifacts()
                yield history, session, xlsx, pptx, imgs, None
            except TaskCancelled:
                if isinstance(session, dict):
                    session["_run_cancelled"] = True
                history[-1]["content"] = _render_stream_content(
                    start_text,
                    progress_lines,
                    running=False,
                    final_block="任务已由用户停止。",
                )
                xlsx, pptx, imgs = _scan_latest_artifacts()
                yield history, session, xlsx, pptx, imgs, None
            except Exception as exc:
                if isinstance(session, dict):
                    session["_run_failed"] = True
                history[-1]["content"] = _render_stream_content(
                    start_text,
                    progress_lines,
                    running=False,
                    final_block=(
                        f"❌ 下载中断：{exc}\n"
                        f"已写入的文件仍在 {dest}，重跑同一日期会跳过已有文件。"
                    ),
                )
                xlsx, pptx, imgs = _scan_latest_artifacts()
                yield history, session, xlsx, pptx, imgs, None
            else:
                if cancel_event.is_set() and isinstance(session, dict):
                    session["_run_cancelled"] = True

        def upload_yongfeng_handler(
            message, history, session, save_dir, *, cancel_event=None
        ):
            """永锋 datasets/ zip 上传到金睛平台（单独指令，逐日流式汇报）。"""
            history = _normalize_chat_history(history)
            cancel_event = cancel_event or threading.Event()
            dest = (save_dir or "").strip() or _parse_save_path(message)
            dates = parse_yongfeng_dates(message)
            xlsx, pptx, imgs = _scan_latest_artifacts()
            if not dest:
                history.append({
                    "role": "assistant",
                    "content": (
                        "请先在左侧填写「图像保存路径」（与下载时同一个目录），"
                        "再发送上传指令。程序会上传该目录下 <日期>/datasets/ 里的 zip。"
                    ),
                })
                yield history, session, xlsx, pptx, imgs, None
                return
            if not dates:
                history.append({
                    "role": "assistant",
                    "content": (
                        "请写明要上传的日期，例如：\n"
                        "上传 2026-09-01 的【永锋】数据集；\n"
                        "上传 2026-08-31、2026-09-01 的【永锋】数据集。"
                    ),
                })
                yield history, session, xlsx, pptx, imgs, None
                return

            date_label = "、".join(dates)
            missing = credential_store.missing_systems([YONGFENG_UPLOAD])
            if missing:
                reply = SteelCoilAgent._set_pending_auth(
                    session,
                    systems=missing,
                    tool_name="upload_yongfeng_datasets",
                    tool_args={"dates": dates, "output_dir": dest},
                    user_message=message,
                    reason=(
                        "上传【永锋】数据集前需要先登录金睛视觉AI平台，"
                        "登录成功后会自动继续上传。"
                    ),
                )
                history.append({"role": "assistant", "content": reply})
                yield history, session, xlsx, pptx, imgs, None
                return
            upload_header = (
                f"📤 开始上传 {date_label} 的【永锋】数据集 zip 到金睛平台\n"
                f"（pre-athena-mv.cisdigital.cn，无标注模式导入）\n"
                f"目录：{dest}\n"
                "每个 zip 上传后会自动建导入任务并等待结果。"
            )
            upload_action = "正在上传数据集并等待金睛平台导入"
            upload_slow_hint = "金睛平台导入或大文件上传耗时较长，仍在等待响应…"
            started_at = time.monotonic()
            last_update_at = started_at
            last_tick_sec = 0
            progress_lines: List[str] = []
            history.append({
                "role": "assistant",
                "content": _render_stream_content(
                    upload_header,
                    progress_lines,
                    max_tail=80,
                    running=True,
                    action_label=upload_action,
                    elapsed=0.0,
                    idle_elapsed=0.0,
                    slow_hint=upload_slow_hint,
                ),
            })
            yield history, session, xlsx, pptx, imgs, None

            # 编排仍一次传入全部日期（跨日入口锁 + 统一重试）；
            # 聊天版式与旧版一致：开场白 + 逐日【日期】块 + 全部日期处理完成。
            try:
                for event in _iter_in_thread(
                    lambda: iter_upload_zips_for_dates(dest, dates=dates),
                    cancel_event=cancel_event,
                ):
                    if event is None:
                        now = time.monotonic()
                        sec = int(now - started_at)
                        if sec != last_tick_sec:
                            last_tick_sec = sec
                            history[-1]["content"] = _render_stream_content(
                                upload_header,
                                progress_lines,
                                max_tail=80,
                                running=True,
                                action_label=upload_action,
                                elapsed=now - started_at,
                                idle_elapsed=now - last_update_at,
                                slow_hint=upload_slow_hint,
                            )
                        yield history, session, xlsx, pptx, imgs, None
                        continue
                    if event.get("type") == "day":
                        day_report = event.get("day_report") or {}
                        day = day_report.get("day") or ""
                        progress_lines.append(f"\n【{day}】")
                        progress_lines.extend(day_report.get("lines") or [])
                        last_update_at = time.monotonic()
                        last_tick_sec = int(last_update_at - started_at)
                        history[-1]["content"] = _render_stream_content(
                            upload_header,
                            progress_lines,
                            max_tail=80,
                            running=True,
                            action_label=upload_action,
                            elapsed=last_update_at - started_at,
                            idle_elapsed=0.0,
                            slow_hint=upload_slow_hint,
                        )
                        xlsx, pptx, imgs = _scan_latest_artifacts()
                        yield history, session, xlsx, pptx, imgs, None
                    elif event.get("type") == "done":
                        result = event.get("result") or {}
                        # 用最终态（含统一重试结果）重写逐日块，避免留下首轮 ⏳
                        final_lines: List[str] = []
                        for day in result.get("days") or []:
                            final_lines.append(f"\n【{day.get('day')}】")
                            final_lines.extend(day.get("lines") or [])
                        done_block = (
                            f"✅ 全部日期处理完成：成功 {int(result.get('uploaded') or 0)} 个，"
                            f"跳过 {int(result.get('skipped') or 0)} 个，"
                            f"失败 {int(result.get('failed') or 0)} 个。"
                        )
                        history[-1]["content"] = _render_stream_content(
                            upload_header,
                            final_lines,
                            max_tail=80,
                            running=False,
                            final_block=done_block,
                        )
                        xlsx, pptx, imgs = _scan_latest_artifacts()
                        yield history, session, xlsx, pptx, imgs, None
            except CredentialAuthError as exc:
                credential_store.invalidate_password(exc.system_id)
                reply = SteelCoilAgent._set_pending_auth(
                    session,
                    systems=[exc.system_id],
                    tool_name="upload_yongfeng_datasets",
                    tool_args={"dates": dates, "output_dir": dest},
                    user_message=message,
                    reason=f"{get_spec(exc.system_id).title}密码验证失败，请重新填写并登录。",
                    errors={exc.system_id: exc.detail},
                )
                history[-1]["content"] = _render_stream_content(
                    upload_header, progress_lines, max_tail=80, running=False,
                    final_block=reply,
                )
                yield history, session, xlsx, pptx, imgs, None
            except TaskCancelled:
                if isinstance(session, dict):
                    session["_run_cancelled"] = True
                history[-1]["content"] = _render_stream_content(
                    upload_header,
                    progress_lines,
                    max_tail=80,
                    running=False,
                    final_block="任务已由用户停止。",
                )
                xlsx, pptx, imgs = _scan_latest_artifacts()
                yield history, session, xlsx, pptx, imgs, None
            except Exception as exc:
                if isinstance(session, dict):
                    session["_run_failed"] = True
                history[-1]["content"] = _render_stream_content(
                    upload_header,
                    progress_lines,
                    max_tail=80,
                    running=False,
                    final_block=f"❌ 上传中断：{exc}",
                )
                xlsx, pptx, imgs = _scan_latest_artifacts()
                yield history, session, xlsx, pptx, imgs, None
            else:
                if cancel_event.is_set() and isinstance(session, dict):
                    session["_run_cancelled"] = True

        # ========== 其他功能处理器（普通）==========
        def align_manual_handler(
            message, history, session, manual_upload, *, cancel_event=None
        ):
            history = _normalize_chat_history(history)
            cancel_event = cancel_event or threading.Event()
            path = resolve_manual_path(message, manual_upload)
            example_manual_path = Path.home() / "Downloads" / "废钢人工判定.xlsx"
            xlsx, pptx, imgs = _scan_latest_artifacts()
            if not path or not Path(path).is_file():
                history.append({
                    "role": "assistant",
                    "content": (
                        "请先在左侧「文件上传（永锋扣杂核对 · 人工检判表）」拖入或选择 xlsx，"
                        "或在消息里写上文件绝对路径。\n"
                        "例如：核对【永锋】人工检判表与视觉质检实绩，生成扣杂准确率表 "
                        f"`{example_manual_path}`"
                    ),
                })
                yield history, session, xlsx, pptx, imgs, None
                return
            missing = credential_store.missing_systems([YONGFENG_SCRAP])
            if missing:
                reply = SteelCoilAgent._set_pending_auth(
                    session,
                    systems=missing,
                    tool_name="yongfeng_align_scrap_manual",
                    tool_args={"manual_file": path},
                    user_message=message,
                    reason=(
                        "执行【永锋】废钢扣杂准确率核对前需要先登录永锋废钢检判系统，"
                        "登录成功后会自动继续核对。"
                    ),
                )
                history.append({"role": "assistant", "content": reply})
                yield history, session, xlsx, pptx, imgs, None
                return
            align_header = (
                "开始核对永锋废钢人工检判表与视觉质检实绩（生成扣杂准确率表）。\n"
                f"人工表：{path}\n"
                "按同日同车牌匹配已完成的视觉质检记录，以 |差值|≤150kg 判定合格；对不上的记为未检判。"
            )
            align_action = "正在核对视觉质检与人工检判数据"
            started_at = time.monotonic()
            last_update_at = started_at
            last_tick_sec = 0
            progress_lines: List[str] = []
            history.append({
                "role": "assistant",
                "content": _render_stream_content(
                    align_header,
                    progress_lines,
                    max_tail=60,
                    running=True,
                    action_label=align_action,
                    elapsed=0.0,
                    idle_elapsed=0.0,
                ),
            })
            yield history, session, xlsx, pptx, imgs, None
            try:
                for event in _iter_in_thread(
                    lambda: iter_align_manual(path), cancel_event=cancel_event
                ):
                    if event is None:
                        now = time.monotonic()
                        sec = int(now - started_at)
                        if sec != last_tick_sec:
                            last_tick_sec = sec
                            history[-1]["content"] = _render_stream_content(
                                align_header,
                                progress_lines,
                                max_tail=60,
                                running=True,
                                action_label=align_action,
                                elapsed=now - started_at,
                                idle_elapsed=now - last_update_at,
                            )
                        yield history, session, xlsx, pptx, imgs, None
                        continue
                    if event.get("type") == "status":
                        progress_lines.append(str(event.get("message") or ""))
                        last_update_at = time.monotonic()
                        last_tick_sec = int(last_update_at - started_at)
                        history[-1]["content"] = _render_stream_content(
                            align_header,
                            progress_lines,
                            max_tail=60,
                            running=True,
                            action_label=align_action,
                            elapsed=last_update_at - started_at,
                            idle_elapsed=0.0,
                        )
                    elif event.get("type") == "done":
                        history[-1]["content"] = _render_stream_content(
                            align_header,
                            progress_lines,
                            max_tail=60,
                            running=False,
                            final_block=format_align_summary(event.get("result") or {}),
                        )
                    xlsx, pptx, imgs = _scan_latest_artifacts()
                    yield history, session, xlsx, pptx, imgs, None
            except CredentialAuthError as exc:
                credential_store.invalidate_password(exc.system_id)
                reply = SteelCoilAgent._set_pending_auth(
                    session,
                    systems=[exc.system_id],
                    tool_name="yongfeng_align_scrap_manual",
                    tool_args={"manual_file": path},
                    user_message=message,
                    reason=f"{get_spec(exc.system_id).title}密码验证失败，请重新填写并登录。",
                    errors={exc.system_id: exc.detail},
                )
                history[-1]["content"] = _render_stream_content(
                    align_header, progress_lines, max_tail=60, running=False,
                    final_block=reply,
                )
                yield history, session, xlsx, pptx, imgs, None
            except TaskCancelled:
                if isinstance(session, dict):
                    session["_run_cancelled"] = True
                history[-1]["content"] = _render_stream_content(
                    align_header,
                    progress_lines,
                    max_tail=60,
                    running=False,
                    final_block="任务已由用户停止。",
                )
                xlsx, pptx, imgs = _scan_latest_artifacts()
                yield history, session, xlsx, pptx, imgs, None
            except Exception as exc:
                if isinstance(session, dict):
                    session["_run_failed"] = True
                history[-1]["content"] = _render_stream_content(
                    align_header,
                    progress_lines,
                    max_tail=60,
                    running=False,
                    final_block=f"❌ 对齐失败：{exc}\n请确认永锋 VPN 已连接，并且人工表能打开。",
                )
                xlsx, pptx, imgs = _scan_latest_artifacts()
                yield history, session, xlsx, pptx, imgs, None
            else:
                if cancel_event.is_set() and isinstance(session, dict):
                    session["_run_cancelled"] = True

        def normal_handler(
            user_message,
            history,
            session,
            save_dir,
            manual_upload=None,
            *,
            cancel_event=None,
        ):
            history = _normalize_chat_history(history)
            xlsx, pptx, imgs = _scan_latest_artifacts()
            if not user_message:
                yield history, session, xlsx, pptx, imgs, None
                return

            task_agent = SteelCoilAgent()
            cancel_event = cancel_event or threading.Event()
            working_session = copy.deepcopy(
                session or {"vpn_state": "unknown", "messages": []}
            )
            # 主线程维护独立 ui_session，避免后台线程修改 working_session 时 deepcopy 竞态报错
            ui_session = copy.deepcopy(working_session)
            status_queue: queue.Queue = queue.Queue()
            result: Dict[str, object] = {}
            started_at = time.monotonic()
            last_step_at = started_at

            def emit_status(message):
                if message:
                    status_queue.put(str(message))

            def run_agent():
                try:
                    result["value"] = task_agent.chat(
                        user_message,
                        working_session,
                        on_status=emit_status,
                        output_dir=(save_dir or "").strip(),
                        manual_file=uploaded_to_path(manual_upload),
                        cancel_event=cancel_event,
                    )
                except Exception as exc:
                    result["error"] = exc
                finally:
                    task_agent.close()
                    status_queue.put(None)

            steps: List[str] = []
            history.append(
                {
                    "role": "assistant",
                    "content": _render_live_status(steps),
                }
            )
            yield history, copy.deepcopy(ui_session), xlsx, pptx, imgs, None

            worker = threading.Thread(target=run_agent, daemon=True)
            worker.start()

            try:
                while True:
                    try:
                        message = status_queue.get(timeout=0.4)
                    except queue.Empty:
                        now = time.monotonic()
                        history[-1]["content"] = _render_live_status(
                            steps, now - started_at, now - last_step_at
                        )
                        yield history, copy.deepcopy(ui_session), xlsx, pptx, imgs, None
                        continue

                    if message is None:
                        break
                    if not steps or steps[-1] != message:
                        steps.append(message)
                        last_step_at = time.monotonic()
                        ui_run_data = ui_session.get("current_run")
                        if isinstance(ui_run_data, dict):
                            ui_run = run_from_dict(ui_run_data)
                            append_step(ui_run, message)
                            sync_current_run(ui_session, ui_run)
                    now = time.monotonic()
                    history[-1]["content"] = _render_live_status(
                        steps, now - started_at, now - last_step_at
                    )
                    yield history, copy.deepcopy(ui_session), xlsx, pptx, imgs, None
            except GeneratorExit:
                cancel_event.set()
                worker.join(timeout=1.0)
                raise

            worker.join(timeout=1.0)
            history.pop()

            if "error" in result:
                reply = f"处理失败：{result['error']}"
                final_session = working_session
                final_session["_run_failed"] = True
            else:
                reply, final_session = result.get("value") or (
                    "处理完成，但没有返回内容。",
                    working_session,
                )

            history.append({"role": "assistant", "content": str(reply)})
            xlsx, pptx, imgs = _scan_latest_artifacts()
            yield history, final_session, xlsx, pptx, imgs, None

        # ========== 路由处理器 ==========
        def _dispatch_route(
            _pending_message,
            history,
            session,
            save_dir,
            manual_upload,
            *,
            cancel_event=None,
        ):
            _save_download_dir_preference(save_dir)
            user_message = ""
            if history and len(history) > 0:
                last_item = history[-1]
                if isinstance(last_item, dict):
                    content = last_item.get("content", "")
                    if isinstance(content, list):
                        text_parts = [str(item.get("text", "")) for item in content if isinstance(item, dict) and "text" in item]
                        user_message = "".join(text_parts).strip()
                    else:
                        user_message = str(content).strip()

            if reason := action_guard(user_message):
                history = _normalize_chat_history(history)
                history.append({"role": "assistant", "content": reason})
                session.pop("pending_query", None)
                session.pop("pending_shenglong_download", None)
                session.pop("pending_yongfeng_download", None)
                session["vpn_state"] = "unknown"
                yield history, session, None, None, [], None
                return

            if is_yongfeng_manual_align(user_message):
                for result in align_manual_handler(
                    user_message,
                    history,
                    session,
                    manual_upload,
                    cancel_event=cancel_event,
                ):
                    yield result
            elif is_dual_plant_image_or_pack_request(user_message):
                xlsx, pptx, imgs = _scan_latest_artifacts()
                history = _normalize_chat_history(history)
                history.append({
                    "role": "assistant",
                    "content": (
                        "这句话里同时提到了多家钢厂，请分开发送：\n"
                        "- 镔鑫：`下载 2026-12-01 的【镔鑫】球机原图`\n"
                        "- 盛隆：`下载 2026-08-01 的【盛隆】检判原图`\n"
                        "- 永锋：`下载 2026-09-01 的【永锋】检判原图`"
                    ),
                })
                yield history, session, xlsx, pptx, imgs, None
            elif is_ambiguous_multilabel_pack(user_message):
                xlsx, pptx, imgs = _scan_latest_artifacts()
                history = _normalize_chat_history(history)
                history.append({
                    "role": "assistant",
                    "content": (
                        "请指明要打包哪家钢厂的多标签数据集：\n"
                        "- 镔鑫（全部日期）：`打包目录下全部已筛好的【镔鑫】多标签与分割包`\n"
                        "- 镔鑫（指定日期）：`打包 2026-12-09 的已筛【镔鑫】多标签与分割包`\n"
                        "- 镔鑫（日期合并、重废合并为单项）：`合并打包目录下全部已筛好的【镔鑫】多标签与分割包（日期合并、重废合并为单项）`\n"
                        "- 盛隆：`确认打包保存目录下已筛完的【盛隆】废钢多标签分类数据集`\n"
                        "（注：永锋下载结束时已自动打好分类包与分割包，无需手动打包多标签。）"
                    ),
                })
                yield history, session, xlsx, pptx, imgs, None
            elif is_yongfeng_multilabel_pack(user_message):
                xlsx, pptx, imgs = _scan_latest_artifacts()
                history = _normalize_chat_history(history)
                history.append({
                    "role": "assistant",
                    "content": (
                        "永锋不再在人工筛图后另打「废钢多标签分类数据集」。"
                        "下载结束时会自动生成「废钢分类数据集」，"
                        "以及每种主料型的实例分割包和边缘分割包。"
                    ),
                })
                yield history, session, xlsx, pptx, imgs, None
            elif is_shenglong_multilabel_pack(user_message):
                for result in pack_multilabel_handler(
                    user_message,
                    history,
                    session,
                    save_dir,
                    site="shenglong",
                    cancel_event=cancel_event,
                ):
                    yield result
            elif is_binxin_multilabel_pack(user_message):
                for result in pack_multilabel_handler(
                    user_message,
                    history,
                    session,
                    save_dir,
                    site="binxin",
                    merged=is_binxin_merged_pack(user_message),
                    cancel_event=cancel_event,
                ):
                    yield result
            elif is_yongfeng_dataset_upload(user_message):
                for result in upload_yongfeng_handler(
                    user_message,
                    history,
                    session,
                    save_dir,
                    cancel_event=cancel_event,
                ):
                    yield result
            elif is_yongfeng_image_download(user_message):
                for result in download_image_handler(
                    user_message,
                    history,
                    session,
                    save_dir,
                    site="yongfeng",
                    cancel_event=cancel_event,
                ):
                    yield result
            elif is_shenglong_image_download(user_message):
                for result in download_image_handler(
                    user_message,
                    history,
                    session,
                    save_dir,
                    site="shenglong",
                    cancel_event=cancel_event,
                ):
                    yield result
            elif is_binxin_image_download(user_message):
                for result in download_image_handler(
                    user_message,
                    history,
                    session,
                    save_dir,
                    site="binxin",
                    cancel_event=cancel_event,
                ):
                    yield result
            elif requested_yongfeng_sinter_sync_console(user_message):
                from agent.yongfeng.sheet_sync.ui_bridge import sync_console_card

                hist = _normalize_chat_history(history)
                _, meta = sync_console_card(YONGFENG_ROOT, _register_file_selection_target)
                session["sinter_console_run_id"] = (session.get("current_run") or {}).get("run_id")
                reply_msg = {"role": "assistant", "content": meta["chat_summary"]}
                hist.append(reply_msg)
                session.setdefault("messages", []).append(reply_msg)
                xlsx, pptx, imgs = _scan_latest_artifacts()
                yield hist, session, xlsx, pptx, imgs, None
            else:
                for result in normal_handler(
                    user_message,
                    history,
                    session,
                    save_dir,
                    manual_upload,
                    cancel_event=cancel_event,
                ):
                    yield result

        def route_handler(
            pending_message,
            history,
            session,
            save_dir,
            manual_upload,
            active_project,
            active_business,
            active_command,
            upload_state=None,
            *,
            cancel_event=None,
        ):
            _save_download_dir_preference(save_dir)
            if (save_dir or "").strip():
                allowed_dir = str(Path(save_dir).expanduser().resolve())
                if allowed_dir not in demo.allowed_paths:
                    demo.allowed_paths.append(allowed_dir)
            user_message = ""
            if history:
                last_item = history[-1]
                if isinstance(last_item, dict):
                    content = last_item.get("content", "")
                    if isinstance(content, list):
                        user_message = "".join(
                            str(item.get("text", ""))
                            for item in content
                            if isinstance(item, dict) and "text" in item
                        ).strip()
                    else:
                        user_message = str(content).strip()

            current_session = copy.deepcopy(
                session or {"vpn_state": "unknown", "messages": []}
            )
            # 若上一条任务处于未结束状态（如上次弹登录框后直接发了新消息）且未在运行，先收敛为已终止
            prev_run = current_session.get("current_run")
            if isinstance(prev_run, dict) and str(prev_run.get("status") or "").lower() == "running":
                prev_id = str(prev_run.get("run_id") or "")
                with _ACTIVE_RUN_LOCK:
                    still_active = prev_id in _ACTIVE_RUN_IDS
                if not still_active:
                    prev_obj = run_from_dict(prev_run)
                    finalize_run(prev_obj, "cancelled")
                    commit_run(current_session, prev_obj)
            # 新一轮对话开始时清除上一轮残留的 pending_auth 与失败/取消标记，避免终止任务后误弹登录框
            current_session.pop("pending_auth", None)
            current_session.pop("sinter_console_run_id", None)
            current_session.pop("_run_failed", None)
            current_session.pop("_run_cancelled", None)
            normalized_hist = _normalize_chat_history(history)
            user_turn_index = max(
                0,
                sum(1 for item in normalized_hist if item.get("role") == "user") - 1,
            )
            task_title = user_message or str(active_command or "")
            run = new_run(
                str(active_project or ""),
                str(active_business or ""),
                task_title,
                save_dir,
            )
            if upload_state is not None:
                upload_bar.begin(upload_state, run.run_id)
            _mark_run_active(run.run_id)
            chat_tasks = dict(current_session.get("chat_tasks") or {})
            chat_tasks[run.run_id] = {
                "turn_index": user_turn_index,
                "user_message": user_message,
            }
            current_session["chat_tasks"] = chat_tasks
            append_step(run, "已接收任务，开始处理")
            sync_current_run(current_session, run)
            # 先持久化任务本身，即使随后取消或进程退出，也不会从历史中消失。
            commit_run(current_session, run)
            last_history = history
            last_session = current_session
            status = "success"
            route_started_at = time.monotonic()

            try:
                for result in _dispatch_route(
                    pending_message,
                    history,
                    current_session,
                    save_dir,
                    manual_upload,
                    cancel_event=cancel_event,
                ):
                    out_history, out_session = result[0], result[1]
                    if isinstance(out_session, dict):
                        current_session = out_session
                    if "chat_tasks" not in current_session:
                        current_session["chat_tasks"] = dict(chat_tasks)
                    run_data = current_session.get("current_run")
                    if isinstance(run_data, dict):
                        run = run_from_dict(run_data)
                    else:
                        sync_current_run(current_session, run)
                    for directory in run.output_dirs:
                        log_candidate = Path(directory) / "download_progress.log"
                        if log_candidate.is_file():
                            run.log_path = str(log_candidate)
                            break
                    sync_current_run(current_session, run)
                    last_history = out_history
                    last_session = current_session
                    out_view = _output_view(current_session)
                    _sync_allowed_paths(demo)
                    yield (
                        _prepare_chatbot_history(out_history),
                        _chat_head_html(
                            running=True,
                            elapsed=time.monotonic() - route_started_at,
                            run_id=run.run_id,
                        ),
                        current_session,
                        *out_view,
                        *_modal_updates_noop(),
                    )
            except GeneratorExit:
                if cancel_event is not None:
                    cancel_event.set()
                last_session.pop("_run_failed", None)
                last_session.pop("_run_cancelled", None)
                run = run_from_dict(
                    last_session.get("current_run") or run.to_dict()
                )
                for directory in run.output_dirs:
                    scan_new_artifacts(run, directory)
                finalize_run(run, "cancelled")
                commit_run(last_session, run)
                raise
            except Exception as exc:
                status = "failed"
                last_session.pop("_run_failed", None)
                last_session.pop("_run_cancelled", None)
                run = run_from_dict(
                    last_session.get("current_run") or run.to_dict()
                )
                for directory in run.output_dirs:
                    scan_new_artifacts(run, directory)
                finalize_run(run, status)
                commit_run(last_session, run)
                error_history = _normalize_chat_history(last_history)
                error_history.append(
                    {"role": "assistant", "content": f"处理失败：{exc}"}
                )
                out_view = _output_view(last_session)
                _sync_allowed_paths(demo)
                yield (
                    _prepare_chatbot_history(error_history),
                    _chat_head_html(running=False, run_id=run.run_id),
                    last_session,
                    *out_view,
                    *_modal_updates_noop(),
                )
            else:
                if last_session.pop("_run_cancelled", False):
                    last_session.pop("_run_failed", None)
                    status = "cancelled"
                elif last_session.pop("_run_failed", False):
                    status = "failed"
                run = run_from_dict(
                    last_session.get("current_run") or run.to_dict()
                )
                for directory in run.output_dirs:
                    scan_new_artifacts(run, directory)
                pending_auth = last_session.get("pending_auth")
                if not pending_auth:
                    finalize_run(run, status)
                commit_run(last_session, run)
                modal_out = (
                    _modal_updates_for_pending_auth(pending_auth)
                    if isinstance(pending_auth, dict) and pending_auth.get("systems")
                    else _modal_updates_noop()
                )
                out_view = _output_view(last_session)
                _sync_allowed_paths(demo)
                yield (
                    _prepare_chatbot_history(last_history),
                    _chat_head_html(running=False, run_id=run.run_id),
                    last_session,
                    *out_view,
                    *modal_out,
                )
            finally:
                _mark_run_inactive(run.run_id)

        def submit_cred_modal_handler(modal_state, *args, cancel_event=None):
            cancel_event = cancel_event or threading.Event()
            pair_count = len(SYSTEM_ORDER) * 2
            remember = args[pair_count] if len(args) > pair_count else True
            history = args[pair_count + 1] if len(args) > pair_count + 1 else []
            session = args[pair_count + 2] if len(args) > pair_count + 2 else {}
            inputs_map = {
                sys_id: (args[i * 2], args[i * 2 + 1])
                for i, sys_id in enumerate(SYSTEM_ORDER)
                if i * 2 + 1 < len(args)
            }
            history = _normalize_chat_history(history)
            working_session = copy.deepcopy(
                session or {"vpn_state": "unknown", "messages": []}
            )
            working_session.pop("_run_cancelled", None)
            # 1. 验证期间保持弹窗打开，禁用登录按钮，保留输入不清空
            yield (
                _prepare_chatbot_history(history),
                gr.update(),
                working_session,
                *_output_view(working_session),
                *_modal_updates_verifying(modal_state or {}),
            )

            remember_flag = bool(remember)
            verify_queue: queue.Queue = queue.Queue()
            verify_box: Dict[str, object] = {}

            def run_verify():
                try:
                    with cancellation_scope(cancel_event):
                        verify_box["value"] = _verify_and_save_modal_creds(
                            modal_state,
                            remember=remember_flag,
                            inputs_map=inputs_map,
                            cancel_event=cancel_event,
                        )
                except TaskCancelled:
                    verify_box["cancelled"] = True
                except Exception as exc:
                    verify_box["error"] = exc
                finally:
                    verify_queue.put(None)

            verify_worker = threading.Thread(target=run_verify, daemon=True)
            verify_worker.start()
            try:
                while True:
                    try:
                        verify_queue.get(timeout=0.4)
                        break
                    except queue.Empty:
                        yield (
                            _prepare_chatbot_history(history),
                            gr.update(),
                            working_session,
                            *_output_view(working_session),
                            *_modal_updates_noop(),
                        )
            except GeneratorExit:
                cancel_event.set()
                verify_worker.join(timeout=1.0)
                if working_session.pop("pending_auth", None):
                    run_data = working_session.get("current_run")
                    if isinstance(run_data, dict):
                        run_obj = run_from_dict(run_data)
                        finalize_run(run_obj, "cancelled")
                        commit_run(working_session, run_obj)
                raise

            verify_worker.join(timeout=1.0)
            if verify_box.get("cancelled") or cancel_event.is_set():
                if working_session.pop("pending_auth", None):
                    run_data = working_session.get("current_run")
                    if isinstance(run_data, dict):
                        run_obj = run_from_dict(run_data)
                        finalize_run(run_obj, "cancelled")
                        commit_run(working_session, run_obj)
                yield (
                    _prepare_chatbot_history(history),
                    _chat_head_html(running=False),
                    working_session,
                    *_output_view(working_session),
                    *_modal_updates_hidden(),
                )
                return
            if "error" in verify_box:
                ok, next_state, errors, banner_msg = (
                    False,
                    copy.deepcopy(modal_state or {}),
                    {},
                    f"登录校验异常：{verify_box['error']}",
                )
            else:
                ok, next_state, errors, banner_msg = verify_box["value"]
            if not ok:
                # 2. 登录失败：弹窗不退出，展示红框错误，原样保留上次填写的账号密码
                yield (
                    _prepare_chatbot_history(history),
                    gr.update(),
                    working_session,
                    *_output_view(working_session),
                    *_modal_updates_retry(next_state, errors, banner_msg),
                )
                return

            mode = str(next_state.get("mode") or "task")
            pending_auth = working_session.get("pending_auth")
            if mode == "manage" or not isinstance(pending_auth, dict) or not pending_auth.get("tool_name"):
                yield (
                    _prepare_chatbot_history(history),
                    gr.update(),
                    working_session,
                    *_output_view(working_session),
                    *_modal_updates_hidden(),
                )
                return

            # 3. 任务模式验证通过：关闭弹窗，自动续跑被暂停的指令
            ephemeral_creds = None
            if not remember_flag:
                ephemeral_creds = {
                    sys_id: (item["username"], item["password"])
                    for sys_id, item in (next_state.get("verified") or {}).items()
                    if isinstance(item, dict) and item.get("username") and item.get("password")
                }

            task_agent = SteelCoilAgent()

            # 主线程维护独立 ui_session，避免后台线程修改 working_session 时 deepcopy 竞态报错
            ui_session = copy.deepcopy(working_session)
            ui_session.pop("pending_auth", None)
            status_queue: queue.Queue = queue.Queue()
            result_box: Dict[str, object] = {}
            started_at = time.monotonic()
            last_step_at = started_at

            def emit_status(msg_text):
                if msg_text:
                    status_queue.put(str(msg_text))

            def run_resume():
                try:
                    result_box["value"] = task_agent.resume_pending_auth(
                        working_session,
                        on_status=emit_status,
                        ephemeral_creds=ephemeral_creds,
                        cancel_event=cancel_event,
                    )
                except Exception as exc:
                    result_box["error"] = exc
                finally:
                    task_agent.close()
                    status_queue.put(None)

            resumed_run_id = str(
                (ui_session.get("current_run") or {}).get("run_id") or ""
            )
            _mark_run_active(resumed_run_id)
            try:
                status_lead = (
                    "登录成功并已保存密码，正在继续执行任务…"
                    if remember_flag
                    else "登录成功（本次未保存密码），正在继续执行任务…"
                )
                steps: List[str] = [status_lead]
                history.append(
                    {"role": "assistant", "content": _render_live_status(steps)}
                )
                yield (
                    _prepare_chatbot_history(history),
                    _chat_head_html(running=True, elapsed=0.0, run_id=resumed_run_id),
                    copy.deepcopy(ui_session),
                    *_output_view(ui_session),
                    *_modal_updates_hidden(),
                )

                worker = threading.Thread(target=run_resume, daemon=True)
                worker.start()

                while True:
                    try:
                        step_msg = status_queue.get(timeout=0.4)
                    except queue.Empty:
                        now = time.monotonic()
                        history[-1]["content"] = _render_live_status(
                            steps, now - started_at, now - last_step_at
                        )
                        yield (
                            _prepare_chatbot_history(history),
                            _chat_head_html(
                                running=True,
                                elapsed=now - started_at,
                                run_id=resumed_run_id,
                            ),
                            copy.deepcopy(ui_session),
                            *_output_view(ui_session),
                            *_modal_updates_noop(),
                        )
                        continue
                    if step_msg is None:
                        break
                    if not steps or steps[-1] != step_msg:
                        steps.append(step_msg)
                        last_step_at = time.monotonic()
                        ui_run_data = ui_session.get("current_run")
                        if isinstance(ui_run_data, dict):
                            ui_run = run_from_dict(ui_run_data)
                            append_step(ui_run, step_msg)
                            sync_current_run(ui_session, ui_run)
                    now = time.monotonic()
                    history[-1]["content"] = _render_live_status(
                        steps, now - started_at, now - last_step_at
                    )
                    yield (
                        _prepare_chatbot_history(history),
                        _chat_head_html(
                            running=True,
                            elapsed=now - started_at,
                            run_id=resumed_run_id,
                        ),
                        copy.deepcopy(ui_session),
                        *_output_view(ui_session),
                        *_modal_updates_noop(),
                    )

                worker.join(timeout=1.0)
                history.pop()

                status_str = "success"
                if "error" in result_box:
                    status_str = "failed"
                    reply = f"处理失败：{result_box['error']}"
                    final_session = working_session
                else:
                    reply, final_session = result_box.get("value") or (
                        "处理完成。",
                        working_session,
                    )
                    if final_session.pop("_run_cancelled", False):
                        status_str = "cancelled"

                if reply:
                    history.append({"role": "assistant", "content": str(reply)})

                run_data = final_session.get("current_run")
                if isinstance(run_data, dict):
                    run_obj = run_from_dict(run_data)
                    for directory in run_obj.output_dirs:
                        scan_new_artifacts(run_obj, directory)
                    if not final_session.get("pending_auth"):
                        finalize_run(run_obj, status_str)
                    commit_run(final_session, run_obj)

                next_pending = final_session.get("pending_auth")
                modal_out = (
                    _modal_updates_for_pending_auth(next_pending)
                    if isinstance(next_pending, dict) and next_pending.get("systems")
                    else _modal_updates_noop()
                )
                out_view = _output_view(final_session)
                _sync_allowed_paths(demo)
                yield (
                    _prepare_chatbot_history(history),
                    _chat_head_html(running=False, run_id=resumed_run_id),
                    final_session,
                    *out_view,
                    *modal_out,
                )
            except GeneratorExit:
                cancel_event.set()
                if "worker" in locals():
                    worker.join(timeout=1.0)
                run_data = ui_session.get("current_run")
                if isinstance(run_data, dict):
                    run_obj = run_from_dict(run_data)
                    for directory in run_obj.output_dirs:
                        scan_new_artifacts(run_obj, directory)
                    finalize_run(run_obj, "cancelled")
                    commit_run(ui_session, run_obj)
                raise
            finally:
                _mark_run_inactive(resumed_run_id)

        def cancel_cred_modal_handler(session):
            next_session = copy.deepcopy(session or {"vpn_state": "unknown", "messages": []})
            had_pending = bool(next_session.pop("pending_auth", None))
            if had_pending:
                run_data = next_session.get("current_run")
                if isinstance(run_data, dict) and str(run_data.get("status") or "").lower() == "running":
                    run_obj = run_from_dict(run_data)
                    finalize_run(run_obj, "cancelled")
                    commit_run(next_session, run_obj)
            return (
                next_session,
                _log_summary_html(_active_run(next_session)),
                _task_history_html(next_session),
                *_modal_updates_hidden(),
            )

        def open_cred_manage_handler():
            return _modal_updates_for_manage()

        def clear_saved_creds_handler():
            credential_store.clear_all()
            try:
                from agent.yongyou.config import STORAGE_STATE_FILE
                if STORAGE_STATE_FILE.exists():
                    STORAGE_STATE_FILE.unlink()
            except Exception:
                pass
            try:
                from agent.bxsteel.config import TOKEN_CACHE_FILE
                if TOKEN_CACHE_FILE.exists():
                    TOKEN_CACHE_FILE.unlink()
            except Exception:
                pass
            return _modal_updates_for_manage(
                banner_kind="success",
                banner_text="已清除本机保存的全部账号密码与会话缓存，下次执行指令时将弹出登录框。",
            )

        # ------- 事件绑定 -------
        def _fill_message(text):
            return text

        main_and_modal_outputs = [
            chatbot,
            chat_head_html,
            session,
            artifact_summary,
            artifact_file_panel,
            image_summary,
            gallery,
            image_zip_panel,
            log_summary,
            log_history_display,
            *cred_modal_outputs,
        ]

        def _cancelled_route_handler(*args):
            cancel_event = threading.Event()
            completed = False
            try:
                yield from route_handler(*args, cancel_event=cancel_event)
                completed = True
            finally:
                if not completed:
                    cancel_event.set()

        def _cancelled_cred_submit_handler(*args):
            cancel_event = threading.Event()
            completed = False
            try:
                yield from submit_cred_modal_handler(*args, cancel_event=cancel_event)
                completed = True
            finally:
                if not completed:
                    cancel_event.set()

        def _wire_submit(trigger):
            return trigger(
                _sync_append,
                inputs=[msg, chatbot, upload_bar.state],
                outputs=[msg, chatbot, upload_bar.progress.notice, *upload_bar.outputs],
                queue=False,
            ).then(
                _cancelled_route_handler,
                inputs=[
                    msg,
                    chatbot,
                    session,
                    download_dir,
                    manual_file,
                    project_select,
                    business_select,
                    command_select,
                    upload_bar.state,
                ],
                outputs=main_and_modal_outputs,
                show_progress_on=[chatbot],
                concurrency_limit=None,
                trigger_mode="multiple",
            )

        cred_submit_inputs = [cred_modal_state]
        for _, _, _, cred_user, cred_pass in cred_sections:
            cred_submit_inputs.extend([cred_user, cred_pass])
        cred_submit_inputs.extend([
            cred_remember,
            chatbot,
            session,
            download_dir,
        ])
        cred_submit_events = [
            cred_submit_btn.click(
                _cancelled_cred_submit_handler,
                inputs=cred_submit_inputs,
                outputs=main_and_modal_outputs,
                show_progress="hidden",
                show_progress_on=[cred_modal_banner],
                concurrency_limit=None,
            ),
        ]
        for _, _, _, _, cred_pass in cred_sections:
            cred_submit_events.append(
                cred_pass.submit(
                    _cancelled_cred_submit_handler,
                    inputs=cred_submit_inputs,
                    outputs=main_and_modal_outputs,
                    show_progress="hidden",
                    show_progress_on=[cred_modal_banner],
                    concurrency_limit=None,
                )
            )

        creds_btn.click(
            open_cred_manage_handler,
            inputs=None,
            outputs=cred_modal_outputs,
            queue=False,
            show_progress="hidden",
            show_progress_on=[cred_modal_banner],
        )
        cred_cancel_btn.click(
            cancel_cred_modal_handler,
            inputs=[session],
            outputs=[session, log_summary, log_history_display, *cred_modal_outputs],
            queue=False,
            show_progress="hidden",
            show_progress_on=[cred_modal_banner],
        )
        cred_close_btn.click(
            cancel_cred_modal_handler,
            inputs=[session],
            outputs=[session, log_summary, log_history_display, *cred_modal_outputs],
            queue=False,
            show_progress="hidden",
            show_progress_on=[cred_modal_banner],
        )
        cred_clear_btn.click(
            clear_saved_creds_handler,
            inputs=None,
            outputs=cred_modal_outputs,
            queue=False,
            show_progress="hidden",
            show_progress_on=[cred_modal_banner],
        )

        submit_events = [
            _wire_submit(submit_btn.click),
            _wire_submit(msg.submit),
            *cred_submit_events,
        ]
        def _refresh_upload_outputs(session):
            if not isinstance(session, dict) or not isinstance(session.get("current_run"), dict):
                return gr.skip(), gr.skip(), gr.skip()
            for img_path, _ in image_items(session["current_run"], limit=20):
                _remember_download_dir(img_path)
            _sync_allowed_paths(demo)
            return _output_view(session)[2:5]

        for upload in upload_bar.bind(submit_events, session, chatbot):
            upload.then(_refresh_upload_outputs, [session], [image_summary, gallery, image_zip_panel],
                        queue=False, show_progress="hidden", api_visibility="private")
        stop_btn.click(
            None,
            None,
            None,
            cancels=submit_events,
            queue=False,
            api_visibility="private",
        )

        demo.load(
            _refresh_status_html,
            inputs=None,
            outputs=status_display,
            queue=False,
            show_progress="minimal",
            js=REFRESH_STATUS_JS,
        )

        clear_btn.click(
            _clear_with_upload,
            inputs=[session, upload_bar.state],
            outputs=[msg, chatbot, chat_head_html, session, log_summary, log_history_display,
                     upload_bar.progress.notice, *upload_bar.outputs],
            show_progress="hidden",
            queue=False,
        )

        refresh_btn.click(
            _refresh_status_html,
            inputs=None,
            outputs=status_display,
            queue=False,
            show_progress="minimal",
            js=REFRESH_STATUS_JS,
        )
        open_folder_btn.click(
            _open_download_dir,
            inputs=[download_dir],
            outputs=None,
            queue=False,
        )
        choose_path_btn.click(
            _choose_download_dir,
            inputs=[download_dir],
            outputs=[download_dir],
            queue=False,
            show_progress="hidden",
        )
        download_dir.change(
            _save_download_dir_preference,
            inputs=[download_dir],
            outputs=None,
            queue=False,
            show_progress="hidden",
        )
        download_dir.blur(
            _save_download_dir_preference,
            inputs=[download_dir],
            outputs=None,
            queue=False,
            show_progress="hidden",
        )
        open_output_dir_btn.click(
            _open_run_folder,
            inputs=[session],
            outputs=None,
            queue=False,
        )
        open_image_dir_btn.click(
            _open_run_folder,
            inputs=[session],
            outputs=None,
            queue=False,
        )

        def _refresh_log_panels(current):
            summary_html = _log_summary_html(_active_run(current))
            history_html = _task_history_html(current)
            is_running = bool(_snapshot_active_run_ids(current))
            head_update = gr.update() if is_running else _chat_head_html(running=False)
            return (
                summary_html,
                history_html,
                head_update,
                {"summary": summary_html, "history": history_html, "chat_running": is_running},
            )

        def _tick_log_panels(current, cache):
            summary_html = _log_summary_html(_active_run(current))
            history_html = _task_history_html(current)
            is_running = bool(_snapshot_active_run_ids(current))
            prev = cache if isinstance(cache, dict) else {}
            prev_running = bool(prev.get("chat_running"))
            same_summary = prev.get("summary") == summary_html
            same_history = prev.get("history") == history_html
            need_reset_head = prev_running and not is_running
            if same_summary and same_history and not need_reset_head and prev_running == is_running:
                return gr.update(), gr.update(), gr.update(), gr.update()
            return (
                gr.update() if same_summary else summary_html,
                gr.update() if same_history else history_html,
                _chat_head_html(running=False) if need_reset_head else gr.update(),
                {"summary": summary_html, "history": history_html, "chat_running": is_running},
            )

        log_refresh_btn.click(
            _refresh_log_panels,
            inputs=[session],
            outputs=[log_summary, log_history_display, chat_head_html, log_cache],
            queue=False,
            show_progress="hidden",
            js=REFRESH_LOG_JS,
        )
        log_timer.tick(
            _tick_log_panels,
            inputs=[session, log_cache],
            outputs=[log_summary, log_history_display, chat_head_html, log_cache],
            queue=False,
            show_progress="hidden",
        )

        project_select.change(
            _update_businesses,
            inputs=project_select,
            outputs=[business_select, command_select, command_hint, command_preview],
            queue=False,
            show_progress="hidden",
        )
        business_select.change(
            _update_commands,
            inputs=[project_select, business_select],
            outputs=[command_select, command_hint, command_preview],
            queue=False,
            show_progress="hidden",
        )
        command_select.change(
            _select_command,
            inputs=[project_select, business_select, command_select],
            outputs=[command_hint, command_preview],
            queue=False,
            show_progress="hidden",
        )
        fill_btn.click(_fill_message, inputs=command_preview, outputs=msg, queue=False)

    def _open_file_endpoint(token: str):
        path = _resolve_file_selection_target(token)
        if path is None:
            return JSONResponse(
                {"ok": False, "error": "原文件已移走或删除，无法在原路径定位"},
                status_code=404,
            )
        try:
            _reveal_file_in_folder(path)
        except OSError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=500,
            )
        return JSONResponse({"ok": True})

    def _serve_image_endpoint(token: str):
        path = _resolve_file_selection_target(token)
        if path is None:
            return JSONResponse(
                {"ok": False, "error": "图片不存在或已失效"},
                status_code=404,
            )
        media_map = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }
        media_type = media_map.get(path.suffix.lower())
        if not media_type:
            return JSONResponse(
                {"ok": False, "error": "仅支持预览已登记的图片文件"},
                status_code=403,
            )
        return FileResponse(
            str(path),
            media_type=media_type,
            headers={"Cache-Control": "no-store"},
        )

    def _copy_image_endpoint(token: str):
        path = _resolve_file_selection_target(token)
        if path is None:
            return JSONResponse(
                {"ok": False, "error": "图片不存在或已失效"},
                status_code=404,
            )
        if path.suffix.lower() != ".png":
            return JSONResponse(
                {"ok": False, "error": "仅支持复制已登记的 PNG 图片"},
                status_code=403,
            )
        try:
            from agent.yongfeng.sheet_sync.period_capture import copy_png_to_windows_clipboard

            copy_png_to_windows_clipboard(path)
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=500,
            )
        return JSONResponse({"ok": True})

    if not any(
        getattr(route, "path", None) == "/briefme/open-file"
        for route in demo.app.routes
    ):
        demo.app.add_api_route(
            "/briefme/open-file",
            _open_file_endpoint,
            methods=["GET"],
            name="briefme_open_file",
        )
    if not any(
        getattr(route, "path", None) == "/briefme/file"
        for route in demo.app.routes
    ):
        demo.app.add_api_route(
            "/briefme/file",
            _serve_image_endpoint,
            methods=["GET"],
            name="briefme_file",
        )
    if not any(
        getattr(route, "path", None) == "/briefme/copy-image"
        for route in demo.app.routes
    ):
        demo.app.add_api_route(
            "/briefme/copy-image",
            _copy_image_endpoint,
            methods=["POST"],
            name="briefme_copy_image",
        )
    _remember_download_dir(DOWNLOADS_ROOT)
    _sync_allowed_paths(demo)
    return demo


# 只监听本机，并禁止 Gradio 公网分享。分享会下载并运行 frpc。
GRADIO_SERVER_NAME = "127.0.0.1"
GRADIO_SHARE = False


if __name__ == "__main__":
    demo = build_ui()
    demo.launch(
        server_name=GRADIO_SERVER_NAME,
        server_port=int(os.environ.get("BRIEFME_PORT", "7860")),
        share=GRADIO_SHARE,
        theme=THEME,
        css=CUSTOM_CSS,
        js=CHAT_KEYBOARD_JS,
        allowed_paths=demo.allowed_paths,
        _app=demo.app,
    )
