"""独立的浏览器工作线程。Gradio 生成器只传递进度和单次暂停令牌。"""
from __future__ import annotations

from html import escape
import re
import threading
import time
from contextvars import copy_context
from queue import Empty, Queue
from uuid import uuid4

from . import config, speed
from .estimates import remaining_text


# 每个阶段的进度区间（下限, 上限）；主表/副表/验收内部按 1#、2# 与实际批次推进，且全程单调递增绝不倒退
_STAGE_BOUNDS = (
    (5, 22),    # 1. 检查（打开/复用页面、导出同步前备份、核对四表）
    (25, 55),   # 2. 主表（1# 主表 25-40%，2# 主表 40-55%）
    (55, 85),   # 3. 副表（1# 副表 55-70%，2# 副表 70-85%）
    (85, 95),   # 4. 验收（收尾核对 + 2# 副表截图 + 1# 副表截图）
)
_BATCH_RE = re.compile(r"第\s*(\d+)\s*/\s*(\d+)\s*批")
_ROW_RANGE_RE = re.compile(r"第\s*(\d+)\s*[–-]\s*(\d+)\s*行[，,]\s*共\s*(\d+)\s*行")


def _sheet_slot(number: int, text: str):
    """返回当前工作表在阶段内的子区间 (start_ratio, end_ratio)，避免 1#→2# 时进度重置倒退。"""
    if number in (1, 2):
        # 主表与副表写入顺序始终为 1#（成3）在前、2#（203A）在后
        if "1#" in text or "成3" in text:
            return 0.0, 0.5
        if "2#" in text or "203" in text:
            return 0.5, 1.0
    elif number == 3:
        # 周报自动截图顺序（WEEKLY_ORDER）为成203A（2#副表）在前、成3（1#副表）在后
        if "203" in text or "2#" in text:
            return 0.15, 0.55
        if "成3" in text or "1#" in text:
            return 0.55, 1.0
    return None


def _substep_ratio(number: int, text: str):
    """解析单张表内部的真实子步骤比例（0.0 ~ 1.0）。"""
    m_batch = _BATCH_RE.search(text)
    if m_batch:
        cur, total = int(m_batch.group(1)), max(1, int(m_batch.group(2)))
        done_part = cur if "已核对" in text else max(0.0, cur - 0.5)
        return min(0.74, max(0.08, 0.08 + 0.64 * (done_part / total)))
    m_rows = _ROW_RANGE_RE.search(text)
    if m_rows:
        start_r, end_r, total_r = int(m_rows.group(1)), int(m_rows.group(2)), max(1, int(m_rows.group(3)))
        mid = (start_r - 1) + 0.5 * max(1, end_r - start_r + 1)
        return min(0.90, max(0.08, (mid / total_r) * 0.85))
    if number in (1, 2):
        for token, ratio in (
            ("已设置格式", 0.98),
            ("设置格式", 0.90),
            ("核对明细与汇总", 0.84),
            ("写入汇总", 0.78),
            ("逐格清理", 0.72),
            ("清空旧数据", 0.72),
            ("清理框线", 0.72),
            ("写入明细", 0.40),
        ):
            if token in text:
                return ratio
    elif number == 3:
        for token, ratio in (
            ("高清图片", 0.90),
            ("截图", 0.90),
            ("行高", 0.55),
            ("换行", 0.25),
        ):
            if token in text:
                return ratio
    return None


def _compute_percent(
    number: int,
    elapsed: float,
    text: str,
    eta=None,
    *,
    stage_elapsed=None,
    floor: int = 0,
) -> int:
    lo, hi = _STAGE_BOUNDS[max(0, min(number, len(_STAGE_BOUNDS) - 1))]
    span = hi - lo
    msg = text or ""
    t_stage = max(0.0, float(elapsed if stage_elapsed is None else stage_elapsed))

    slot = _sheet_slot(number, msg)
    sub = _substep_ratio(number, msg)

    if number == 0 and "已保存同步前备份" in msg:
        pct = 20
    elif slot is not None and sub is not None:
        stage_ratio = slot[0] + (slot[1] - slot[0]) * sub
        pct = int(round(lo + span * stage_ratio))
    elif slot is not None:
        # 仅知道哪张表但暂无批次号时，在该表子区间前段平缓推进
        gentle = 0.25 * (1.0 - 1.0 / (1.0 + t_stage / 10.0))
        stage_ratio = slot[0] + (slot[1] - slot[0]) * gentle
        pct = int(round(lo + span * stage_ratio))
    elif sub is not None:
        pct = int(round(lo + span * sub))
    elif number == 0:
        # 检查阶段无分表批次，按本阶段耗时渐近推进（5% → 20%），不卡死也绝不越界
        ratio = 0.85 * (1.0 - 1.0 / (1.0 + t_stage / 12.0))
        pct = int(round(lo + span * ratio))
    else:
        # 主表/副表/验收的过渡提示（无具体表名与批次），仅在本阶段起点微幅推进，绝不提前冲到 80% 再回落
        ratio = 0.18 * (1.0 - 1.0 / (1.0 + t_stage / 10.0))
        pct = int(round(lo + span * ratio))

    pct = max(lo, min(hi, pct))
    # 量化到 5% 档位，配合纯 CSS 类名渲染，并严格受高水位 floor 保护，绝不倒退
    quantized = max(5, min(95, int(round(pct / 5.0)) * 5))
    return max(min(95, int(floor)), quantized)


def _render_progress_card(text, stage, elapsed, paused, eta=None, *, stage_elapsed=None, floor=0,
                          stage_labels=None):
    labels = stage_labels or ("检查", "主表", "副表", "验收")
    number = labels.index(stage) if stage in labels else 0
    if stage_labels:
        # 自定义阶段均分 5%–95%，按阶段内耗时或实际截图进度推进。
        duration = max(0, elapsed if stage_elapsed is None else stage_elapsed)
        ratio = duration / (duration + 12)
        if match := re.search(r"第\s*(\d+)/(\d+)\s*张", text):
            ratio = min(1, (int(match[1]) - .5) / max(1, int(match[2])))
        percent = max(min(95, floor), 5 + 5 * round(18 * (number + ratio) / len(labels)))
    else:
        percent = _compute_percent(number, elapsed, text, eta=eta, stage_elapsed=stage_elapsed, floor=floor)
    step_items = []
    for i, label in enumerate(labels):
        if i < number:
            state, node = "past", "✓"
        elif i == number:
            state, node = "current", str(i + 1)
        else:
            state, node = "pending", str(i + 1)
        step_items.append(
            f'<div class="sinter-step is-{state}">'
            f'<i class="sinter-step-node" aria-hidden="true">{node}</i>'
            f'<span class="{state}">{escape(label)}</span>'
            f"</div>"
        )
    steps = "".join(step_items)
    title = "等待选择" if paused else "极速同步"
    pill_cls = "is-paused" if paused else "is-running"
    seconds = max(0, int(elapsed))
    forecast = (
        ""
        if paused or not eta
        else f'<small class="sinter-eta">{remaining_text(eta[0] - time.monotonic(), eta[1])}</small>'
    )
    html = (
        f'<section class="sinter-card sinter-progress{" paused" if paused else ""}" role="status" aria-live="polite">'
        f'<header class="sinter-progress-head">'
        f'<div class="sinter-head-left">'
        f'<span class="sinter-status-pill {pill_cls}"><span class="sinter-pulse-dot"></span><strong>{title}</strong></span>'
        f'<span class="sinter-stage-chip">第 {number + 1}/{len(labels)} 步 · {percent}%</span>'
        f"</div>"
        f'<div class="sinter-head-meta">{forecast}'
        f'<time class="sinter-time">已用 {seconds//60:02d}:{seconds%60:02d}</time></div>'
        f"</header>"
        f'<div class="sinter-bar-track" aria-hidden="true">'
        f'<span class="sinter-bar-fill is-p{percent}" style="width:{percent}%"></span>'
        f"</div>"
        f'<div class="sinter-steps{" scrap-steps" if len(labels) == 6 else ""}">{steps}</div>'
        f'<div class="sinter-progress-msg">{escape(text)}</div>'
        f"</section>"
    )
    return html, percent


def progress_card(text, stage, elapsed, paused, eta=None, *, stage_elapsed=None, floor=0, stage_labels=None):
    html, _ = _render_progress_card(text, stage, elapsed, paused, eta=eta, stage_elapsed=stage_elapsed,
                                    floor=floor, stage_labels=stage_labels)
    return html


def action_props(enabled, extra_class=None):
    # 组件常驻，仅切换禁用状态和样式，避免生成器更新后遗留 hidden 标记。
    classes = ["sinter-action"]
    if extra_class:
        classes.append(extra_class)
    if not enabled:
        classes.append("is-hidden")
    return {"interactive": enabled, "elem_classes": classes}


class ProgressControls:
    def __init__(self):
        import gradio as gr

        self.gr = gr
        self.lock = threading.Lock()
        self.pending = {}
        self.notice = gr.HTML(value="", elem_classes=["bare", "sinter-progress-slot"])
        self.token = gr.Textbox(visible=False, container=False)
        self.session_token = gr.State("")
        self._btn_classes = ("sinter-action-primary", "sinter-action-secondary", "sinter-action-stop")
        with gr.Row(elem_classes="sinter-actions"):
            self.buttons = [
                gr.Button(label, size="sm", variant=variant, scale=0, min_width=108,
                          **action_props(False, extra))
                for (label, variant), extra in zip(
                    (("继续批量处理", "primary"), ("转为逐格处理", "secondary"), ("终止同步", "stop")),
                    self._btn_classes,
                )
            ]
        self.outputs = [self.notice, self.token, self.session_token, *self.buttons]
        for button, choice in zip(self.buttons, ("batch", "cell", "stop")):
            button.click(self._handler(choice), [self.token, self.session_token], None,
                         api_visibility="private", queue=False, show_progress="hidden")

    def _handler(self, choice):
        def decide(token, session_token):
            if token and token == session_token:
                with self.lock:
                    reply = self.pending.pop(token, None)
                if reply is not None:
                    reply.put(choice)
        return decide

    def render(self, text="", token=""):
        return (
            text,
            token,
            token,
            *(self.gr.update(**action_props(bool(token), extra))
              for _, extra in zip(self.buttons, self._btn_classes)),
        )

    def stream(self, run, output_count, current=lambda: True, *, stage_labels=None):
        updates = Queue()
        stopped = threading.Event()
        started = time.monotonic()

        def notify(text, pause):
            if stopped.is_set() or not current():
                raise RuntimeError("同步窗口已关闭或已切换任务，操作已停止")
            if not pause:
                updates.put(("progress", (text, speed.phase(), speed.deadline()), ""))
                return
            token = uuid4().hex
            reply = Queue()
            with self.lock:
                self.pending[token] = reply
            try:
                updates.put(("progress", (text, speed.phase(), None), token))
                deadline = time.monotonic() + config.CONFIRM_IDLE_SECONDS
                while not stopped.is_set() and current() and time.monotonic() < deadline:
                    try:
                        decision = reply.get(timeout=.5)
                    except Empty:
                        continue
                    updates.put(("progress", ("已收到选择，正在核对同步状态…", speed.phase(), None), ""))
                    return decision if current() and not stopped.is_set() else "stop"
                return "stop"
            finally:
                with self.lock:
                    self.pending.pop(token, None)

        def worker():
            handle = speed.events.set(notify)
            try:
                for frame in run():
                    updates.put(("frame", frame, ""))
            except Exception as exc:
                updates.put(("error", exc, ""))
            finally:
                speed.events.reset(handle)
                updates.put(("done", None, ""))

        context = copy_context()
        thread = threading.Thread(target=context.run, args=(worker,), daemon=True, name="sinter-sync")
        thread.start()
        skip = (self.gr.skip(),) * output_count
        last = None
        high_water = 0
        current_stage = None
        stage_started = started
        try:
            while True:
                try:
                    kind, value, token = updates.get(timeout=1 if last else None)
                except Empty:
                    kind, value, token = last
                if not current():
                    return
                if kind == "done":
                    break
                if kind == "error":
                    raise value
                if kind == "frame":
                    last = None
                    if isinstance(value, tuple):
                        yield *value, *self.render()
                    continue
                last = None if token else (kind, value, token)
                text, stage, eta = value
                now = time.monotonic()
                if stage != current_stage:
                    current_stage = stage
                    stage_started = now
                card, percent = _render_progress_card(
                    text, stage, now - started, bool(token), eta,
                    stage_elapsed=now - stage_started, floor=high_water, stage_labels=stage_labels,
                )
                high_water = max(high_water, percent)
                yield *skip, *self.render(card, token)
            if current():
                yield *skip, *self.render()
        finally:
            stopped.set()
