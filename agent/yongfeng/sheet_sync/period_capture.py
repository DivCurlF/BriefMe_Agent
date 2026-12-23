"""上传完成后自动截取两张当期副表高清 PNG，并生成周报准确率文案。

- 默认只读。同步完成后可在截图前开启副表汇总行换行并自动调整行高，不修改单元格内容或列宽；
- 通过静默截获腾讯文档原生 Ctrl+C 的带样式 HTML，再用已打开的独立 Edge 以 2 倍高清无损渲染 PNG；
- 仅在上传流程完成（verified / unchanged）后触发，不会在本地只下载或检查预演阶段执行。
"""
from __future__ import annotations

import base64
import ctypes
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import io
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from . import bulk, config, formatting, reader, speed

WEEKLY_REPORT_TITLE = "【烧结矿粒度识别-第一批】"

# 按公司周报顺序：先成203A（2#副表），再成3（1#副表）。
WEEKLY_ORDER: Tuple[Dict[str, str], ...] = (
    {
        "key": "203a_2",
        "sheet": config.PERIOD_SHEETS["203a_2"],
        "point_name": "成203A点位",
        "short_label": "成203A（2#副表）",
        "file_tag": "成203A_2#副表",
    },
    {
        "key": "cheng3_1",
        "sheet": config.PERIOD_SHEETS["cheng3_1"],
        "point_name": "成3点位",
        "short_label": "成3（1#副表）",
        "file_tag": "成3_1#副表",
    },
)

_BASE_RENDER_CSS = """
html, body {
    margin: 0 !important;
    padding: 0 !important;
    background: #ffffff !important;
    font-family: "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif !important;
}
table {
    border-collapse: collapse !important;
    background: #ffffff !important;
    border: 1px solid #d4d8df;
}
td {
    border: 1px solid #dfe3ea;
    box-sizing: border-box;
    padding: 2px 6px;
}
""".strip()


def compute_accuracy_pct(avg_error: Any) -> Optional[str]:
    """根据五区间平均误差计算识别准确率百分比（100 - avg_error，保留两位小数）。"""
    if avg_error is None:
        return None
    raw = str(avg_error).strip().rstrip("%").strip()
    if not raw:
        return None
    try:
        err = Decimal(raw)
    except InvalidOperation:
        return None
    acc = (Decimal("100") - err).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{acc:.2f}"


def build_weekly_report(
    period_sheets: Optional[List[Dict[str, Any]]],
    captures: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """根据当期副表汇总与截图产物组装周报准确率文案和结构化条目。"""
    if not period_sheets:
        return None
    by_sheet = {
        str(entry.get("sheet") or ""): entry
        for entry in period_sheets
        if isinstance(entry, dict) and entry.get("sheet")
    }
    cap_map = captures or {}
    items: List[Dict[str, Any]] = []
    lines: List[str] = [WEEKLY_REPORT_TITLE]

    for spec in WEEKLY_ORDER:
        sheet = spec["sheet"]
        entry = by_sheet.get(sheet)
        if not entry or entry.get("action") == "blocked":
            continue
        totals = entry.get("totals")
        avg_err = str(totals[0]).strip() if isinstance(totals, (list, tuple)) and totals else None
        acc_pct = compute_accuracy_pct(avg_err)
        if acc_pct is None:
            continue
        prefix = "准确率：" if not items else ""
        line = f"{prefix}{spec['point_name']}烧结矿识别准确率{acc_pct}%；"
        lines.append(line)

        summary_row = entry.get("summary_row")
        item: Dict[str, Any] = {
            "key": spec["key"],
            "sheet": sheet,
            "point_name": spec["point_name"],
            "short_label": spec["short_label"],
            "avg_error": avg_err,
            "accuracy_pct": acc_pct,
            "line": line,
            "start_date": str(entry.get("start_date") or ""),
            "end_date": str(entry.get("end_date") or ""),
            "count": int(entry.get("count") or 0),
            "summary_row": int(summary_row) if isinstance(summary_row, int) else None,
            "range": f"A1:S{summary_row}" if isinstance(summary_row, int) else "",
        }
        cap = cap_map.get(sheet)
        if isinstance(cap, dict) and cap.get("path"):
            cap_path = Path(str(cap["path"]))
            item.update(
                image_path=str(cap_path),
                image_name=cap_path.name,
                width=cap.get("width"),
                height=cap.get("height"),
            )
        items.append(item)

    if not items:
        return None
    return {
        "title": WEEKLY_REPORT_TITLE,
        "text": "\n".join(lines),
        "items": items,
    }


def style_captured_html(raw_html: str) -> str:
    """将基础网格线样式插入腾讯文档原生 <style> 之前，让显式细灰框线优先生效。"""
    base_tag = f"<style>{_BASE_RENDER_CSS}</style>"
    lower = raw_html.lower()
    idx = lower.find("<style")
    if idx != -1:
        return raw_html[:idx] + base_tag + raw_html[idx:]
    return base_tag + raw_html


def _png_dimensions(path: Path) -> Tuple[Optional[int], Optional[int]]:
    try:
        header = path.read_bytes()[:24]
        if len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n":
            w = int.from_bytes(header[16:20], "big")
            h = int.from_bytes(header[20:24], "big")
            return w, h
    except OSError:
        pass
    return None, None


def render_table_html_to_png(
    context: Any,
    raw_html: str,
    output_path: Path,
    *,
    scale: int = 2,
    require_scale: bool = False,
    normalize_dpr: bool = False,
) -> Dict[str, Any]:
    """在现有 Edge BrowserContext 中开临时空白页，以高 DPI 渲染表格并输出 PNG。"""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.{uuid4().hex}.tmp.png")
    render_page = context.new_page()
    cdp = None
    try:
        def pixel_ratio():
            try:
                val = float(render_page.evaluate("() => window.devicePixelRatio || 1") or 1.0)
                return val if val > 0 else 1.0
            except Exception:
                return 1.0

        # 必须在 set_viewport_size 之前读取系统真实 DPR；
        # Windows 150% 缩放下 set_viewport_size 会把 JS devicePixelRatio 覆写为 ~1.0，
        # 但 Chromium 合成器仍按物理 OS DPR 放大 CDP captureScreenshot。
        native_dpr = pixel_ratio() if (normalize_dpr or require_scale) else 1.0
        render_page.set_viewport_size({"width": 2600, "height": 1800})
        render_page.set_content(style_captured_html(raw_html), wait_until="load")
        tbl = render_page.locator("table").first
        box = tbl.bounding_box(timeout=5000)
        if not box or box["width"] <= 0 or box["height"] <= 0:
            raise RuntimeError("未能测量待渲染副表尺寸")
        target_w = max(1200, math.ceil(box["width"]) + 32)
        target_h = max(800, math.ceil(box["height"]) + 32)
        render_page.set_viewport_size({"width": target_w, "height": target_h})
        render_page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )
        box = tbl.bounding_box(timeout=5000) or box
        compositor_dpr = native_dpr
        captured_via_cdp = False
        if scale > 1 and callable(getattr(context, "new_cdp_session", None)):
            try:
                cdp = context.new_cdp_session(render_page)
                if normalize_dpr:
                    # 实测 CDP 合成器真实缩放倍率：Playwright 默认固定视口会让 JS devicePixelRatio 报告 1.0，
                    # 但 Windows 高分屏合成器仍按物理 OS DPR（如 1.5x）放大 captureScreenshot。
                    try:
                        probe_res = cdp.send(
                            "Page.captureScreenshot",
                            {
                                "format": "png",
                                "captureBeyondViewport": True,
                                "clip": {
                                    "x": 0.0,
                                    "y": 0.0,
                                    "width": 100.0,
                                    "height": 100.0,
                                    "scale": 1.0,
                                },
                            },
                        )
                        probe_b64 = probe_res.get("data") if isinstance(probe_res, dict) else None
                        if probe_b64:
                            probe_raw = base64.b64decode(probe_b64)
                            if len(probe_raw) >= 24 and probe_raw[:8] == b"\x89PNG\r\n\x1a\n":
                                measured = int.from_bytes(probe_raw[16:20], "big") / 100.0
                                if 0.5 <= measured <= 4.0:
                                    compositor_dpr = measured
                    except Exception:
                        pass
                clip_scale = (
                    max(0.5, float(scale) / max(1.0, compositor_dpr))
                    if normalize_dpr
                    else float(scale)
                )
                res = cdp.send(
                    "Page.captureScreenshot",
                    {
                        "format": "png",
                        "captureBeyondViewport": True,
                        "clip": {
                            "x": float(box["x"]),
                            "y": float(box["y"]),
                            "width": float(box["width"]),
                            "height": float(box["height"]),
                            "scale": clip_scale,
                        },
                    },
                )
                data = res.get("data") if isinstance(res, dict) else None
                if data:
                    tmp_path.write_bytes(base64.b64decode(data))
                    captured_via_cdp = True
            except Exception:
                captured_via_cdp = False
        if not captured_via_cdp:
            if require_scale and scale > 1:
                raise RuntimeError("未能按指定倍率渲染高清截图")
            tbl.screenshot(path=str(tmp_path), animations="disabled")
        if require_scale:
            w, h = _png_dimensions(tmp_path)
            tolerance = 6 if normalize_dpr else 4
            factors = {float(scale), float(scale) * native_dpr, float(scale) * compositor_dpr}
            ok = bool(w and h) and any(
                abs(w - box["width"] * f) <= tolerance and abs(h - box["height"] * f) <= tolerance
                for f in factors
            )
            if not ok:
                raise RuntimeError(
                    f"PNG 实际尺寸与表格高清尺寸不符 ({w}x{h} vs {box['width']}x{box['height']} @{scale}x dpr={compositor_dpr})"
                )
        os.replace(tmp_path, output_path)
        width, height = _png_dimensions(output_path)
        return {
            "path": str(output_path),
            "width": width,
            "height": height,
        }
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass
        try:
            render_page.close()
        except Exception:
            pass


def can_capture(page: Any) -> bool:
    """判断页面对象是否具备真实 Playwright 渲染上下文（单测 Mock 页面自动跳过）。"""
    if page is None:
        return False
    ctx = getattr(page, "context", None)
    kbd = getattr(page, "keyboard", None)
    return (
        callable(getattr(page, "evaluate", None))
        and callable(getattr(page, "locator", None))
        and callable(getattr(page, "wait_for_timeout", None))
        and callable(getattr(kbd, "press", None))
        and callable(getattr(ctx, "new_page", None))
    )


def _output_png_path(source: Path, file_tag: str) -> Path:
    source_resolved = Path(source).resolve()
    out_dir = source_resolved.parent
    if out_dir.is_relative_to(config.get_profile_dir().resolve()):
        raise ValueError("禁止将副表截图写入浏览器会话目录")
    return out_dir / f"{source_resolved.stem}_{file_tag}.png"


@speed.timed("capture_screenshot")
def capture_period_screenshots(
    page: Any,
    source: Path,
    period_sheets: List[Dict[str, Any]],
    *,
    scale: int = 2,
    fit_rows: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """上传完成后从当前腾讯文档依次截取两张当期副表的高清 PNG。"""
    config.validate_doc_url(page.url)
    by_sheet = {
        str(entry.get("sheet") or ""): entry
        for entry in (period_sheets or [])
        if isinstance(entry, dict) and entry.get("sheet")
    }
    captured: Dict[str, Dict[str, Any]] = {}
    for spec in WEEKLY_ORDER:
        sheet = spec["sheet"]
        entry = by_sheet.get(sheet)
        if not entry or entry.get("action") == "blocked":
            continue
        summary_row = entry.get("summary_row")
        if not isinstance(summary_row, int) or summary_row < 6:
            continue
        with reader.period_scope(page, sheet):
            reader.activate(page, sheet)
            reader._wait_sheet_idle(page)
            if fit_rows:
                speed.progress(f"正在检查{spec['short_label']}汇总行换行…", stage="验收")
                try:
                    entry["summary_wrap"] = formatting.ensure_summary_wrap(page, sheet, summary_row)
                except Exception as exc:
                    entry["summary_wrap"] = "unconfirmed"
                    raise RuntimeError(f"{spec['short_label']}汇总行换行未确认，已暂停截图。") from exc
                speed.progress(f"正在自动设置{spec['short_label']}行高…", stage="验收")
                entry["row_height"] = "pending"
                try:
                    formatting.auto_fit_period_rows(page, sheet)
                except Exception as exc:
                    entry["row_height"] = "unconfirmed"
                    raise RuntimeError(f"{spec['short_label']}自动设置行高未确认，已暂停截图。") from exc
                entry["row_height"] = "auto"
            speed.progress(f"正在截取{spec['short_label']}高清图片…", stage="验收")
            html = ""
            for attempt in range(2):
                candidate = bulk.copy_html(page, sheet, 1, summary_row)
                if "日期" in candidate and "五区间平均误差" in candidate:
                    html = candidate
                    break
                if attempt == 0:
                    reader._wait_sheet_idle(page)
            if not html:
                raise RuntimeError(f"{sheet} 截取的表格 HTML 缺少表头或汇总行")
            out_path = _output_png_path(source, spec["file_tag"])
            info = render_table_html_to_png(page.context, html, out_path, scale=scale)
            info["range"] = f"A1:S{summary_row}"
            captured[sheet] = info
    return captured


def copy_png_to_windows_clipboard(image_path: Path) -> None:
    """将本地 PNG 同时以 CF_DIB 与 PNG 格式写入 Windows 剪贴板（兼容 Word/PPT/WPS/企微/微信）。"""
    if os.name != "nt":
        raise OSError("仅 Windows 支持服务端剪贴板写入")
    resolved = Path(image_path).resolve()
    if not resolved.is_file() or resolved.suffix.lower() != ".png":
        raise ValueError("仅支持复制已存在的 PNG 图片")
    png_bytes = resolved.read_bytes()
    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as img:
        rgb = img.convert("RGB")
        bmp_buf = io.BytesIO()
        rgb.save(bmp_buf, format="BMP")
        dib_bytes = bmp_buf.getvalue()[14:]  # 剥离 14 字节 BITMAPFILEHEADER 得到 CF_DIB

    clip = bulk.Clipboard()
    try:
        register_fmt = clip.user.RegisterClipboardFormatW
        register_fmt.argtypes = [ctypes.c_wchar_p]
        register_fmt.restype = ctypes.c_uint
        png_fmt = register_fmt("PNG")
        formats = {8: dib_bytes}  # CF_DIB = 8
        if png_fmt:
            formats[int(png_fmt)] = png_bytes
        with clip.opened():
            clip.replace(formats)
    finally:
        clip.user.DestroyWindow(clip.hwnd)
