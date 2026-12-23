"""只读采用原生静默事件；富文本写入独立派发，绝不调用系统剪贴板。"""
import re
import time
from dataclasses import dataclass
from typing import Callable

from agent.yongfeng.sheet_sync import browser, bulk, formatting, reader, verify


_PASTE = """({url, ref, html, plain}) => {
    const editor = document.querySelector('#alloy-rich-text-editor');
    const box = document.querySelector('input.bar-label');
    const masked = [...document.querySelectorAll(
      '.dui-modal-mask-visible,.dui-modal-mask-display,.dui-modal-mask[aria-hidden="false"],[aria-modal="true"],dialog[open]'
    )].some(m => m.getClientRects().length && getComputedStyle(m).visibility !== 'hidden');
    if (masked || location.href !== url || !editor || !editor.contains(document.activeElement)
        || !box || box.value.trim().replaceAll('$','').toUpperCase() !== ref) return false;
    const dt = new DataTransfer();
    dt.setData('text/html', html);
    dt.setData('text/plain', plain);
    editor.dispatchEvent(new ClipboardEvent('paste', {
        bubbles:true, cancelable:true, clipboardData:dt
    }));
    return true;
}"""


@dataclass(frozen=True)
class Grid:
    validate_url: Callable[[str], str]
    expected_tabs: frozenset[str]

    def check_document(self, page):
        self.validate_url(page.url)
        reader.require_unblocked(page)
        if browser.is_login_required(page):
            raise RuntimeError("腾讯文档未登录")
        tabs = reader.list_sheet_tabs(page)
        if len(tabs) != len(self.expected_tabs) or {t["name"] for t in tabs} != self.expected_tabs:
            raise RuntimeError("工作表数量或名称不匹配")
        active = [t["name"] for t in tabs if t["active"]]
        if len(active) != 1:
            raise RuntimeError("无法确认唯一活动工作表")
        return active[0]

    def require_active(self, page, sheet):
        if self.check_document(page) != sheet:
            raise RuntimeError(f"活动工作表不是 {sheet}")

    def activate(self, page, sheet):
        if sheet not in self.expected_tabs:
            raise ValueError("非目标工作表")
        if self.check_document(page) != sheet:
            reader.switch_to_sheet_tab(page, sheet)
        reader._wait_sheet_idle(page)
        self.require_active(page, sheet)

    def wait_saved(self, page, sheet):
        verify.wait_saved(page, sheet, guard=self.require_active)

    def submit_address(self, page, ref):
        return formatting.submit_address(page, ref, validate_url=self.validate_url)

    def select_range(self, page, ref):
        m = re.fullmatch(r"([A-W])([1-9]\d*)(?::([A-W])([1-9]\d*))?", ref)
        if not m or (m[3] and (m[1] > m[3] or int(m[2]) > int(m[4]))):
            raise ValueError("非法 A–W 选区")
        if not formatting.matches_selection(self.submit_address(page, ref), ref):
            raise RuntimeError(f"未能选中 {ref}")

    def formula_bar(self, page, ref, *, required=False, wait=None):
        sheet = self.check_document(page)
        self.select_range(page, ref)
        reader._wait_sheet_idle(page)
        bar = page.locator("#alloy-simple-text-editor")
        timeout_s = float(wait) if wait is not None else (5.0 if required else 0.9)
        deadline = time.monotonic() + timeout_s
        while True:
            value = bar.inner_text(timeout=2000).strip()
            if value or time.monotonic() >= deadline:
                break
            page.wait_for_timeout(80)
        self.require_active(page, sheet)
        if required and not value:
            raise RuntimeError(f"{ref} 为空或分片尚未加载")
        return value

    def _focus(self, page, sheet, ref):
        self.require_active(page, sheet)
        editor = page.locator("#alloy-rich-text-editor")
        editor.focus(timeout=2000)
        actual = page.locator("input.bar-label").first.input_value(timeout=2000)
        if not formatting.matches_selection(actual, ref) or not editor.evaluate(
                "el => el.contains(document.activeElement)"):
            raise RuntimeError(f"{ref} 焦点或选区已变化")

    def copy_html(self, page, ref):
        sheet = self.check_document(page)
        for attempt in range(3):
            board = page.locator(".excel-container .operate-board")
            if board.count() and (attempt or bulk._editor_offscreen(page)):
                board.click(timeout=3000)
            # 避免名称框只显示相同锚点，无法确认选区是否已改变。
            anchor = ref.split(":")[0]
            if page.locator("input.bar-label").first.input_value() == anchor:
                self.select_range(page, ("E" if anchor.startswith("C") else "C") + anchor[1:])
            self.select_range(page, ref)
            reader._wait_sheet_idle(page)
            with bulk.gate(page, mode="copy_html", silent=True):
                self._focus(page, sheet, ref)
                page.keyboard.press("Control+c")
                for _ in range(30):
                    html = page.evaluate("() => window.__briefmeGate.result()")
                    if html and "</table>" in html.lower():
                        self.require_active(page, sheet)
                        return html
                    page.wait_for_timeout(40)
        raise RuntimeError(f"未取得 {ref} 的静默复制结果")

    def ensure_cell_editable(self, page, sheet, ref):
        self.select_range(page, ref)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self.require_active(page, sheet)
            state = reader._editor_state(page)
            if not state or state["cur_ref"] != ref:
                raise RuntimeError(f"{ref} 选区不可确认")
            if reader._editable(state):
                return
            page.wait_for_timeout(200)
        raise RuntimeError(f"{ref} 不可编辑")

    def paste_html(self, page, ref, html, plain_tsv, *, expected_sheet=None):
        if (not re.fullmatch(r"[A-W][1-9]\d*", ref) or not plain_tsv or not html
                or re.search(r"xmlns:|tdoc-sheet-type|<tdocs|selectType", html, re.I)):
            raise ValueError("粘贴锚点或内容不合法")
        sheet = self.check_document(page)
        if expected_sheet is not None and sheet != expected_sheet:
            raise RuntimeError("粘贴前工作表已改变")
        url = page.url
        self.ensure_cell_editable(page, sheet, ref)
        self._focus(page, sheet, ref)
        if not page.evaluate(_PASTE, dict(url=url, ref=ref, html=html, plain=plain_tsv)):
            raise RuntimeError("粘贴前焦点、地址或遮罩异常")
        self.require_active(page, sheet)
