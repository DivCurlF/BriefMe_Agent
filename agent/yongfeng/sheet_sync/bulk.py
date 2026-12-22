"""受控 Ctrl+C / Ctrl+V。只处理当前工作表，剪贴板备份不进入网页或日志。"""
from __future__ import annotations

import ctypes
import time
from contextlib import contextmanager
from ctypes import wintypes as w

from . import formatting, reader, speed


class Unavailable(RuntimeError):
    """提交前已确认未发送任何写入。"""


def normalize(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def rectangle(text, rows, cols=19):
    lines = normalize(text).split("\n")
    if len(lines) == rows + 1 and not lines[-1]:
        lines.pop()
    values = [line.split("\t") for line in lines]
    if len(values) != rows or any(len(row) != cols for row in values):
        raise Unavailable("复制区域行列数不符，不能判定为空")
    return values


class Clipboard:
    """仅备份可直接复制的 Windows 全局内存格式。其他格式保持原状。"""
    def __init__(self):
        self.user = u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        self.memory = k
        u.GetClipboardData.restype = u.SetClipboardData.restype = w.HANDLE
        u.SetClipboardData.argtypes = [w.UINT, w.HANDLE]
        u.GetClipboardSequenceNumber.restype = w.DWORD
        k.GlobalAlloc.argtypes = [w.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = w.HANDLE
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalSize.restype = ctypes.c_size_t
        for name in ("GlobalSize", "GlobalLock", "GlobalUnlock", "GlobalFree"):
            getattr(k, name).argtypes = [w.HANDLE]
        u.GetClipboardOwner.restype = w.HWND
        u.CreateWindowExW.restype = w.HWND
        u.OpenClipboard.argtypes = u.DestroyWindow.argtypes = [w.HWND]
        self.hwnd = u.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0, w.HWND(-3), None, None, None)
        if not self.hwnd:
            raise Unavailable("无法创建剪贴板窗口")

    @contextmanager
    def opened(self):
        for _ in range(20):
            if self.user.OpenClipboard(self.hwnd):
                break
            time.sleep(.015)
        else:
            raise Unavailable("系统剪贴板正被占用")
        try:
            yield
        finally:
            self.user.CloseClipboard()

    def data(self, fmt):
        handle = self.user.GetClipboardData(fmt)
        size = self.memory.GlobalSize(handle)
        if not size or size > 32 * 1024 * 1024:
            raise Unavailable("无法安全备份剪贴板，请先复制一段普通文本")
        ptr = self.memory.GlobalLock(handle)
        if not ptr:
            raise Unavailable("剪贴板数据不可读")
        try:
            return ctypes.string_at(ptr, size)
        finally:
            self.memory.GlobalUnlock(handle)

    def backup(self):
        saved = {}
        fmt = 0
        while (fmt := self.user.EnumClipboardFormats(fmt)):
            if fmt in (1, 7) and self.user.IsClipboardFormatAvailable(13):
                continue  # ANSI/OEM 文本可由系统从 Unicode 合成
            if fmt == 2 and self.user.IsClipboardFormatAvailable(8):
                continue
            if fmt not in (8, 13, 15, 16, 17):
                name = ctypes.create_unicode_buffer(256)
                self.user.GetClipboardFormatNameW(fmt, name, 256)
                if name.value in (
                    "DataObject", "Ole Private Data",
                    "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard",
                    "ExcludeClipboardContentFromMonitorProcessing",
                ):
                    continue  # 系统临时元数据或 COM 包装格式，保留实际文本/图像格式即可
                if name.value not in ("HTML Format", "Rich Text Format", "PNG", "Preferred DropEffect",
                                       "Chromium Web Custom MIME Data Format Map", "WebKit Smart Paste Format",
                                       "Chromium Web Custom MIME Data Format", "Chromium internal source RFH token",
                                       "Chromium internal source URL"):
                    raise Unavailable("剪贴板含特殊格式，已保留原内容，请先复制普通文本")
            saved[fmt] = self.data(fmt)
        return saved

    def replace(self, formats):
        handles = {}
        k = self.memory
        try:
            for fmt, data in formats.items():
                handle = handles[fmt] = k.GlobalAlloc(0x42, len(data))
                ptr = k.GlobalLock(handle)
                if not ptr:
                    raise Unavailable("无法分配剪贴板内存")
                ctypes.memmove(ptr, data, len(data))
                k.GlobalUnlock(handle)
            if not self.user.EmptyClipboard():
                raise Unavailable("无法占用剪贴板")
            for fmt, handle in handles.items():
                if not self.user.SetClipboardData(fmt, handle):
                    raise RuntimeError("系统剪贴板写入失败")
                handles[fmt] = None  # 已移交系统
        finally:
            for handle in handles.values():
                if handle:
                    k.GlobalFree(handle)

    def sequence(self):
        return self.user.GetClipboardSequenceNumber()

    def text(self):
        return self.data(13).decode("utf-16-le", errors="replace").split("\0", 1)[0]


@contextmanager
def borrowed(text=None):
    clip = Clipboard()
    try:
        with clip.opened():
            saved = clip.backup()
            clip.owned = None
            clip.initial = clip.sequence()
            if text is not None:
                clip.replace({13: (text + "\0").encode("utf-16-le")})
        # Ctrl+C 前只备份，不抢占所有权。否则 Edge 会同步等待当前线程处理剪贴板通知。
        if text is not None:
            with clip.opened():
                if clip.user.GetClipboardOwner() != clip.hwnd or clip.text() != text:
                    raise Unavailable("剪贴板被其他程序替换")
                clip.owned = clip.sequence()
        try:
            yield clip
        finally:
            try:
                with clip.opened():
                    if clip.owned is None:
                        pass
                    elif clip.owned == clip.sequence():
                        clip.replace(saved)
                    else:
                        speed.count("clipboard_changed")
            except Exception as exc:
                raise RuntimeError("无法确认剪贴板恢复状态，已停止") from exc
    finally:
        clip.user.DestroyWindow(clip.hwnd)


# 在网页脚本注册前安装捕获监听器。粘贴事件到达时再次检查数据、目标及焦点。
INIT = r"""() => {
    if (window.__briefmeGate) return;
    let state = null;
    const norm = s => s.replace(/\r\n?/g, '\n');
    window.__briefmeGate = {
        arm: spec => {state = spec;},
        result: () => state && state.result,
        reset: () => {state = null;}
    };
    window.addEventListener('paste', e => {
        if (!state || state.mode !== 'paste') return;
        const box = document.querySelector('input.bar-label');
        const targets = [...document.querySelectorAll('#CopyPasteDiv,#alloy-rich-text-editor')];
        const dt = e.clipboardData;
        const masked = [...document.querySelectorAll(
          '.dui-modal-mask-visible,.dui-modal-mask-display,.dui-modal-mask[aria-hidden="false"],[aria-modal="true"],dialog[open]'
        )].some(m => m.getClientRects().length && getComputedStyle(m).visibility !== 'hidden');
        const ok = !masked && !state.result && e.isTrusted && location.href === state.url &&
          targets.some(t => t.contains(document.activeElement) && t.contains(e.target)) &&
          box && box.value.trim().replaceAll('$','').toUpperCase() === state.ref &&
          dt && [...dt.types].every(key => key === 'text/plain') &&
          norm(dt.getData('text/plain')) === state.text;
        if (!ok) {
            e.preventDefault(); e.stopImmediatePropagation();
            if (!state.result) state.result = 'blocked';
        } else state.result = 'sent';
    }, true);
    window.addEventListener('copy', e => {
        if (!state || (state.mode !== 'copy' && state.mode !== 'copy_html') || !e.isTrusted) return;
        const dt = e.clipboardData;
        const capture = state;
        const original = dt.setData.bind(dt);
        dt.setData = (type, value) => {
            if (capture.mode === 'copy' && /^(text|text\/plain)$/i.test(type)) {
                capture.result = norm(String(value));
            } else if (capture.mode === 'copy_html' && /^text\/html$/i.test(type)) {
                capture.result = String(value);
            }
            if (capture.silent) return;
            return original(type, value);
        };
        if (capture.silent) e.preventDefault();
    }, true);
}"""


@contextmanager
def gate(page, **spec):
    page.evaluate(INIT)
    page.evaluate("spec => window.__briefmeGate.arm(spec)", spec)
    try:
        yield
    finally:
        page.evaluate("() => window.__briefmeGate.reset()")


def _editor_offscreen(page) -> bool:
    try:
        return bool(page.evaluate("""() => {
            const el = document.querySelector('#alloy-rich-text-editor');
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.x < 0 || r.y < 0;
        }"""))
    except Exception:
        return False


def prime_grid(page, sheet, *, force=False):
    """切入画布一次，建立工作表的快捷键上下文；若编辑器退回屏外则重新激活。"""
    reader.require_active(page, sheet)
    board = page.locator(".excel-container .operate-board")
    if not board.count():
        return
    if not force and board.evaluate("(el, sheet) => el.__briefmeSheet === sheet", sheet) and not _editor_offscreen(page):
        return
    board.click(timeout=3000)
    reader.require_active(page, sheet)
    board.evaluate("(el, sheet) => {el.__briefmeSheet = sheet}", sheet)


def focus_grid(page):
    # 名称框回车后焦点停在 BODY。腾讯文档在画布的富文本编辑器绑定快捷键。
    editor = page.locator("#alloy-rich-text-editor")
    if editor.count() == 1:
        editor.focus(timeout=2000)


@speed.timed("copy")
def copy(page, sheet, start, count, *, for_write=False):
    ref = f"A{start}:S{start + count - 1}"
    reader.require_active(page, sheet)
    prime_grid(page, sheet)
    formatting.select_range(page, ref)
    reader._wait_sheet_idle(page)
    previous = None
    for attempt in range(4):
        focus_grid(page)
        if attempt:
            page.wait_for_timeout(80 if attempt == 1 else 250)
        formatting._guard(page, sheet, ref)
        try:
            values = _copy_selected(page, sheet, ref, count)
        except Unavailable as exc:
            if attempt < 2 and str(exc) == "未取得可验证的复制事件":
                prime_grid(page, sheet, force=True)
                formatting.select_range(page, ref)
                continue
            raise
        if values == previous:
            if for_write:
                reader.wait_range_editable(page, sheet, ref)
                # 名称框只显示左上角。重新静默读取可同时验证矩形大小及等待期间的旧值。
                focus_grid(page)
                if _copy_selected(page, sheet, ref, count) != values:
                    raise RuntimeError(f"{ref} 等待期间内容发生变化，已停止写入")
                reader.require_unblocked(page)
            return values
        previous = values
        reader._wait_sheet_idle(page)
    raise Unavailable("云端选区内容尚未稳定")


def _copy_selected(page, sheet, ref, count):
    # 优先通过页面 copy 事件静默截获 TSV，不打开也不覆盖系统剪贴板。
    with gate(page, mode="copy", silent=True):
        formatting._guard(page, sheet, ref)
        page.keyboard.press("Control+c")
        deadline = time.monotonic() + 0.8
        captured = None
        while time.monotonic() < deadline:
            captured = page.evaluate("() => window.__briefmeGate.result()")
            if captured is not None:
                break
            page.wait_for_timeout(30)
        if captured is None:
            raise Unavailable("未取得可验证的复制事件")
    formatting._guard(page, sheet, ref)
    return rectangle(captured, count)


def copy_html(page, sheet, start, end):
    """静默截获当前工作表 A{start}:S{end} 的带样式 HTML，不改动系统剪贴板。"""
    if not (1 <= start <= end):
        raise ValueError("HTML 复制范围非法")
    ref = f"A{start}:S{end}"
    reader.require_active(page, sheet)
    prime_grid(page, sheet)
    if formatting.current_selection(page) == f"A{start}":
        reader.select_address(page, f"B{end}")
    formatting.select_range(page, ref)
    reader._wait_sheet_idle(page)
    for attempt in range(3):
        focus_grid(page)
        if attempt:
            page.wait_for_timeout(120 if attempt == 1 else 260)
        formatting._guard(page, sheet, ref)
        with gate(page, mode="copy_html", silent=True):
            formatting._guard(page, sheet, ref)
            page.keyboard.press("Control+c")
            deadline = time.monotonic() + 1.2
            captured = None
            while time.monotonic() < deadline:
                captured = page.evaluate("() => window.__briefmeGate.result()")
                if captured is not None:
                    break
                page.wait_for_timeout(35)
        if captured and "<table" in captured.lower() and "</table>" in captured.lower():
            formatting._guard(page, sheet, ref)
            return captured
        prime_grid(page, sheet, force=True)
        if formatting.current_selection(page) == f"A{start}":
            reader.select_address(page, f"B{end}")
        formatting.select_range(page, ref)
    raise Unavailable(f"未能静默获取 {sheet} {ref} 的表格样式 HTML")


@speed.timed("paste")
def paste(page, sheet, ref, text):
    from .writer import _check_focus, _focus
    reader.require_unblocked(page)
    prime_grid(page, sheet)
    # 若当前名称框已停留在目标锚点（例如刚选过 A1785:S1813），先跳离再回选，确保收拢为单格选区。
    if formatting.current_selection(page) == ref:
        row_part = ref[1:]
        alt_col = "B" if ref[0] == "A" else "A"
        if row_part.isdigit():
            reader.select_address(page, f"{alt_col}{row_part}")
    selector = "#alloy-rich-text-editor" if page.locator("#alloy-rich-text-editor").count() else "#CopyPasteDiv"
    target = _focus(page, sheet, ref, selector)
    if selector == "#alloy-rich-text-editor" and _editor_offscreen(page):
        prime_grid(page, sheet, force=True)
        row_part = ref[1:]
        if row_part.isdigit():
            reader.select_address(page, f"{'B' if ref[0] == 'A' else 'A'}{row_part}")
        target = _focus(page, sheet, ref, selector)
    if reader.ensure_cell_editable(page, sheet, ref, timeout_s=10.0):
        target = _focus(page, sheet, ref, selector)
    with borrowed(text) as clip, gate(page, mode="paste", url=page.url, ref=ref, text=text):
        _check_focus(page, sheet, ref, target)
        if clip.sequence() != clip.owned:
            raise Unavailable("粘贴前剪贴板被其他程序改动")
        page.keyboard.press("Control+v")
        reader.require_unblocked(page)
        result = page.evaluate("() => window.__briefmeGate.result()")
        if result == "blocked":
            raise Unavailable("粘贴内容或焦点变化，已拦截")
        if result != "sent":
            raise RuntimeError("未能确认原生粘贴事件，禁止重放")
