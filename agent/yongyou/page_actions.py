"""页面操作模块：表格行识别、点击行加载详情、图片提取、日期筛选、翻页。"""
from __future__ import annotations

import json
import re
import time
import logging
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import Page

logger = logging.getLogger(__name__)

ALLOWED_GRADES = {"精炉料-等级二", "精炉料-等级三", "重废-等级一", "重废-等级二"}

IMAGE_CATEGORIES = {
    "visualize_superdetect_": "危险物图",
    "visualize_special_":     "夹杂物图",
    "visualize_top_":         "判级识别图",
    "visualize_":             "判级识别图",
    "":                       "原图",
}


def _classify_image(url: str) -> str | None:
    if '/thumbnail/' in url or '_s.' in url.lower():
        return None
    fname = url.rsplit('/', 1)[-1] if '/' in url else url
    for prefix, category in IMAGE_CATEGORIES.items():
        if prefix == '':
            return category
        if fname.startswith(prefix):
            return category
    return "原图"


def get_table_rows(page: Page) -> list:
    for sel in [
        '.wui-table-body .wui-table-row',
        '.wui-table-body tr',
        '.wui-table-tbody tr',
        '[class*="table-body"] tr',
        '[class*="table"] tbody tr:not([class*="header"])',
        'table tbody tr',
    ]:
        rows = page.query_selector_all(sel)
        if rows:
            data_rows = []
            for r in rows:
                cls = r.get_attribute('class') or ''
                if 'thead' in cls or 'header' in cls:
                    continue
                text = r.inner_text().strip()
                if text:
                    data_rows.append(r)
            if data_rows:
                return data_rows
    return []


def get_grading_col_index(page: Page) -> int:
    ths = page.query_selector_all('.wui-table-thead-th')
    for idx, th in enumerate(ths):
        key = th.get_attribute('data-col-key') or ''
        if key == 'afGradingDef':
            logger.debug("人工级别列: 第 %d 列", idx)
            return idx
    logger.warning("未找到 data-col-key='afGradingDef' 列")
    return -1


def parse_primary_grade(grade_text: str) -> str:
    if not grade_text:
        return ""
    first = grade_text.split(",")[0].strip()
    first = re.sub(r'-\d+(?:\.\d+)?%$', '', first)
    return first


def get_row_grade(row, col_index: int) -> str:
    if col_index >= 0:
        cells = row.query_selector_all('td')
        if col_index < len(cells):
            title = cells[col_index].get_attribute('title') or cells[col_index].inner_text()
            grade = parse_primary_grade(title)
            if grade:
                return grade

    for cell in row.query_selector_all('td'):
        title = cell.get_attribute('title') or cell.inner_text()
        if title and re.search(r'等级[一二三四五六\d]', title):
            grade = parse_primary_grade(title)
            if grade:
                return grade
    return ""


def is_allowed_grade(grade: str) -> bool:
    return grade in ALLOWED_GRADES


# 列定义（与 excel_exporter 一致，去掉序号）
TABLE_COLUMNS = [
    ("carNumber",         "车牌号",        14),
    ("ibGradingDef",      "智能级别",      22),
    ("afGradingDef",      "人工级别",      26),
    ("ibOnRmimp",         "智能扣杂(kg)",  16),
    ("afRmimp",           "人工扣杂(kg)",  16),
    ("synthesizeThickness","智能综合厚度", 16),
    ("ib2Price",          "智能价格",      14),
    ("price",             "吨钢价格",      14),
    ("punMount",          "奖惩金额",      14),
    ("oversizeRatio",     "超尺寸占比(%)", 16),
    ("materialTypeMax",   "主料型及占比",  20),
    ("showThickThin",     "HM/MT模型及占比",18),
    ("sysSlagRatio",      "智能扣杂率(%)", 16),
    ("sysWarnSlagSum",    "报警物扣杂(kg)", 18),
    ("sysWarnFee",        "报警物扣费(元)", 16),
    ("baseRmimp",         "基础扣杂量(kg)", 16),
    ("lowGradeRmimp",     "最低级别扣杂量(kg)", 20),
    ("slagRmimp",         "渣土扣杂量(kg)", 16),
    ("compositeRmimp",    "综合严重程度扣杂量(kg)", 24),
    ("rasWeatherRmimp",   "雨雪天扣渣重量(kg)", 20),
    ("counterweightRmimp","配重块扣渣重量(kg)", 20),
    ("pigIronRmimp",      "生铁块扣渣重量(kg)", 20),
    ("oilDegree",         "油污严重程度",  16),
    ("rustDegree",        "锈蚀严重程度",  16),
    ("soilDegree",        "土杂严重程度",  16),
    ("compositeDegree",   "综合严重程度",  16),
    ("suckerCount",       "XP数量占比",    14),
    ("oilWarning",        "YW数量占比",    14),
    ("sysMohuWarning",    "MH数量占比",    14),
]


def get_row_cell_data(page: Page) -> list[dict]:
    """从当前页提取所有列数据（通过 JS 读取表头 data-col-key 映射）。

    一次 JS 调用提取整页数据，调用方在点击行之前调用。
    """
    col_keys = [c[0] for c in TABLE_COLUMNS]
    result = page.evaluate('''(targetKeys) => {
        const keyToIndex = {};
        const allThs = document.querySelectorAll('.wui-table-thead-th');
        allThs.forEach((th, i) => {
            const key = th.getAttribute('data-col-key') || '';
            if (targetKeys.indexOf(key) >= 0) {
                keyToIndex[key] = i;
            }
        });
        const rows = [];
        const trs = document.querySelectorAll(
            '.wui-table-body .wui-table-row, .wui-table-body tr, .wui-table-tbody tr, [class*="table-body"] tr'
        );
        trs.forEach(tr => {
            const tds = tr.querySelectorAll('td');
            if (tds.length < 3) return;
            const row = {};
            for (const [key, idx] of Object.entries(keyToIndex)) {
                if (idx >= tds.length) continue;
                const td = tds[idx];
                const title = td.getAttribute('title');
                row[key] = (title || td.innerText || '').trim();
            }
            rows.push(row);
        });
        return rows;
    }''', col_keys)
    return result


def get_pagination_info(page: Page) -> dict[str, Any]:
    """读取分页栏状态（当前页、总页数、总条数、是否有下一页）。"""
    empty: dict[str, Any] = {
        "present": False,
        "current_page": None,
        "total_pages": None,
        "total_count": None,
        "has_next": False,
    }
    try:
        info = page.evaluate('''() => {
            const root = document.querySelector('.wui-pagination, [class*="pagination"]');
            if (!root) {
                return {
                    present: false,
                    current_page: null,
                    total_pages: null,
                    total_count: null,
                    has_next: false,
                };
            }
            let currentPage = null;
            const activeLi = root.querySelector('li.active');
            if (activeLi) {
                const raw = (activeLi.getAttribute('title') || activeLi.innerText || '').trim();
                const parsed = parseInt(raw, 10);
                if (!Number.isNaN(parsed)) currentPage = parsed;
            }
            let totalPages = null;
            const itemsAttr = root.getAttribute('items');
            if (itemsAttr !== null && itemsAttr !== '') {
                const parsed = parseInt(itemsAttr, 10);
                if (!Number.isNaN(parsed) && parsed >= 0) totalPages = parsed;
            }
            let totalCount = null;
            const totalEl = root.querySelector('.wui-pagination-total');
            if (totalEl) {
                const m = (totalEl.innerText || '').match(/(\\d+)/);
                if (m) totalCount = parseInt(m[1], 10);
            }
            const nextLi = root.querySelector('li.wui-pagination-next, li[title="下一页"]');
            let hasNext = false;
            if (nextLi) {
                const cls = nextLi.getAttribute('class') || '';
                const aria = nextLi.getAttribute('aria-disabled') || '';
                const anchor = nextLi.querySelector('a');
                const anchorDisabled = anchor ? anchor.hasAttribute('disabled') : false;
                hasNext = !cls.includes('disabled') && aria !== 'true' && !anchorDisabled;
            }
            return {
                present: true,
                current_page: currentPage,
                total_pages: totalPages,
                total_count: totalCount,
                has_next: hasNext,
            };
        }''')
        if isinstance(info, dict):
            return {**empty, **info}
    except Exception:
        pass
    return empty


def rows_signature(rows: list[dict]) -> tuple[tuple[str, str, str, str, str], ...]:
    """把当前页行列表浓缩成可比较的指纹，用于判断表格是否真正刷新。"""
    return tuple(
        (
            str(r.get("carNumber") or "").strip(),
            str(r.get("ibGradingDef") or "").strip(),
            str(r.get("materialTypeMax") or "").strip(),
            str(r.get("ibOnRmimp") or "").strip(),
            str(r.get("afRmimp") or "").strip(),
        )
        for r in (rows or [])
    )


def get_table_signature(page: Page) -> tuple[tuple[str, str, str, str, str], ...]:
    try:
        return rows_signature(get_row_cell_data(page))
    except Exception:
        return ()


def _match_record_list_response(
    resp: Any,
    *,
    from_date: str = "",
    to_date: str = "",
    page_index: Optional[int] = None,
) -> bool:
    url = getattr(resp, "url", "") or ""
    if "/record/listPage" not in url:
        return False
    req = getattr(resp, "request", None)
    post_data = (getattr(req, "post_data", None) or "") if req is not None else ""
    payload: Optional[dict[str, Any]] = None
    if post_data:
        try:
            parsed = json.loads(post_data)
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:
            payload = None

    if payload is not None:
        if from_date and not str(payload.get("fromDate") or "").startswith(from_date):
            return False
        if to_date and not str(payload.get("toDate") or "").startswith(to_date):
            return False
        if page_index is not None:
            try:
                if int(payload.get("pageIndex", -1)) != page_index:
                    return False
            except (TypeError, ValueError):
                return False
        return True

    if from_date and from_date not in post_data:
        return False
    if to_date and to_date not in post_data:
        return False
    return page_index is None


def _extract_list_meta(resp: Any) -> Optional[dict[str, Any]]:
    try:
        body = resp.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    content = data.get("content")
    items = content if isinstance(content, list) else []
    plates = [
        str(item.get("carNumber") or "").strip()
        for item in items
        if isinstance(item, dict)
    ]
    total_elements = data.get("totalElements")
    total_pages = data.get("totalPages")
    page_index = data.get("number")
    page_size = data.get("size")
    return {
        "total_elements": int(total_elements) if total_elements is not None else None,
        "total_pages": int(total_pages) if total_pages is not None else None,
        "page_index": int(page_index) if page_index is not None else None,
        "page_size": int(page_size) if page_size is not None else None,
        "count": len(items),
        "plates": plates,
    }


def _wait_table_settled(
    page: Page,
    *,
    prev_sig: tuple = (),
    expected_page: Optional[int] = None,
    meta: Optional[dict[str, Any]] = None,
    require_change: bool = False,
    timeout: float = 15.0,
) -> bool:
    """等待记录表 DOM 真正渲染到目标页/目标接口返回的数据。"""
    expected_total = meta.get("total_elements") if isinstance(meta, dict) else None
    expected_count = meta.get("count") if isinstance(meta, dict) else None
    expected_plates = meta.get("plates") if isinstance(meta, dict) else None
    deadline = time.time() + timeout

    while time.time() < deadline:
        pag = get_pagination_info(page)
        if expected_total == 0:
            if not get_table_rows(page) and query_result_state(page) == "empty":
                return True
            time.sleep(0.25)
            continue

        rows = get_row_cell_data(page)
        sig = rows_signature(rows)
        cur_page = pag.get("current_page")
        cur_total = pag.get("total_count")

        if expected_page is not None and cur_page is not None and cur_page != expected_page:
            time.sleep(0.25)
            continue
        if expected_total is not None and cur_total is not None and cur_total != expected_total:
            time.sleep(0.25)
            continue
        if expected_plates:
            cur_plates = [str(r.get("carNumber") or "").strip() for r in rows]
            if cur_plates == expected_plates:
                return True
            time.sleep(0.25)
            continue
        if expected_count is not None and expected_count > 0:
            if len(rows) == expected_count and (not require_change or sig != prev_sig or not prev_sig):
                return True
            time.sleep(0.25)
            continue
        if rows:
            if not require_change or sig != prev_sig or not prev_sig:
                return True
        elif not require_change and query_result_state(page) == "empty":
            return True
        time.sleep(0.25)

    return False


def wait_spinner_gone(page: Page, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        spinners = page.query_selector_all('.wui-spin-full-screen')
        visible = False
        for spinner in spinners:
            try:
                if spinner.is_visible():
                    visible = True
                    break
            except Exception:
                continue
        if not visible:
            return
        time.sleep(0.3)
    logger.warning("加载遮罩超时 %ds", timeout)
    # 超时后强制移除遮罩
    _dismiss_spinner(page)


def query_result_state(page: Page) -> str:
    """记录表状态：rows=有数据，empty=表头在但没车，missing=表都没出来。"""
    if get_table_rows(page):
        return "rows"
    body = ""
    try:
        body = page.inner_text("body") or ""
    except Exception:
        body = ""
    if any(token in body for token in ("暂无数据", "没有数据", "无匹配", "查询无结果")):
        return "empty"
    if page.query_selector(".wui-table-thead") or page.query_selector(".wui-table"):
        return "empty"
    return "missing"


def _dismiss_spinner(page: Page):
    """仅移除当前仍在阻塞页面的加载遮罩，避免永久给复用遮罩写死 display:none。"""
    try:
        dismissed = page.evaluate('''() => {
            let count = 0;
            const spinners = document.querySelectorAll('.wui-spin-full-screen, .wui-spin-backdrop');
            spinners.forEach(el => {
                const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
                const blocking = el.offsetParent !== null || (style && style.display !== 'none' && style.visibility !== 'hidden');
                if (blocking) {
                    el.style.display = 'none';
                    count += 1;
                }
            });
            return count;
        }''')
        if dismissed:
            time.sleep(0.3)
            logger.info("已强制移除 %d 个阻塞加载遮罩", dismissed)
    except Exception:
        pass


def click_row_and_extract(
    page: Page,
    row,
    row_index: int,
    total: int,
    delay: float = 2.0,
) -> Tuple[str, Dict[str, List[str]]]:
    plate = f"row_{row_index}"
    plate_cell = None

    cells = row.query_selector_all('td')
    for cell in cells:
        title = (cell.get_attribute('title') or '').strip()
        if title and not title.isdigit() and len(title) >= 2:
            plate = title
            plate_cell = cell
            break

    if plate_cell is None:
        for cell in cells:
            title = (cell.get_attribute('title') or '').strip()
            if title:
                plate = title
                plate_cell = cell
                break

    if plate_cell is None:
        if cells:
            plate_cell = cells[0]
            plate = cells[0].inner_text().strip() or plate
        else:
            plate_cell = row

    logger.info("=" * 50)
    logger.info("[%d] %s", total + 1, plate.strip())
    logger.info("=" * 50)

    try:
        wait_spinner_gone(page, timeout=30)

        # 先关闭旧的详情面板（按 ESC），确保每次点击都从干净状态开始
        try:
            page.keyboard.press("Escape")
            time.sleep(0.5)
        except Exception:
            pass

        try:
            plate_cell.click(timeout=5000)
        except Exception:
            logger.debug("正常点击被拦截，使用 force click")
            plate_cell.click(force=True, timeout=5000)

        time.sleep(delay)
        _wait_for_detail_section(page)

        # 等遮罩消失（detail 加载），超时后再给 10 秒宽限期
        wait_spinner_gone(page, timeout=15)
        time.sleep(2)

        logger.debug("触发图片懒加载...")
        _scroll_detail_section(page)

        classified = _extract_classified_images(page)
        total_imgs = sum(len(v) for v in classified.values())
        for cat, urls in classified.items():
            logger.info("  %s: %d 张", cat, len(urls))
        logger.info("  合计: %d 张图片", total_imgs)
        return plate.strip(), classified
    except Exception as e:
        logger.error("点击行失败: %s", e)
        return plate.strip(), {}


def _wait_for_detail_section(page: Page):
    try:
        page.wait_for_selector('img[src*="/uploadFile/"]', timeout=15000)
        time.sleep(3)
    except Exception:
        time.sleep(2)


def _scroll_detail_section(page: Page):
    container = None
    for sel in [
        '.wui-table-body', '[class*="detail"]', '[class*="result"]',
        '[class*="image"]', '[class*="preview"]', '[class*="scroll"]',
    ]:
        container = page.query_selector(sel)
        if container:
            break

    if not container:
        page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
        time.sleep(1)
        return

    prev_height = 0
    for i in range(8):
        container.evaluate('el => el.scrollTop = el.scrollHeight')
        time.sleep(1)
        new_height = container.evaluate('el => el.scrollHeight')
        if new_height == prev_height and i > 0:
            break
        prev_height = new_height
        page.evaluate('window.scrollBy(0, 300)')
        time.sleep(0.5)


def _extract_classified_images(page: Page) -> Dict[str, List[str]]:
    classified: Dict[str, List[str]] = {}
    seen: set[str] = set()

    for img in page.query_selector_all('img[data-original]'):
        url = img.get_attribute('data-original') or ''
        if url and '/uploadFile/' in url and url not in seen:
            cat = _classify_image(url)
            if cat:
                seen.add(url)
                classified.setdefault(cat, []).append(url)

    for img in page.query_selector_all('img[src]'):
        url = img.get_attribute('src') or ''
        if url and '/uploadFile/' in url and url not in seen:
            cat = _classify_image(url)
            if cat:
                seen.add(url)
                classified.setdefault(cat, []).append(url)

    for attr in ['data-src', 'data-lazy-src']:
        for img in page.query_selector_all(f'img[{attr}]'):
            url = img.get_attribute(attr) or ''
            if url and '/uploadFile/' in url and url not in seen:
                cat = _classify_image(url)
                if cat:
                    seen.add(url)
                    classified.setdefault(cat, []).append(url)

    return classified


def extract_pie_charts(page: Page) -> List[Tuple[str, str]]:
    charts: List[Tuple[str, str]] = []

    result = page.evaluate('''() => {
        const charts = [];
        const pieDivs = document.querySelectorAll('[id^="PieChart"]');
        pieDivs.forEach((div, idx) => {
            const canvas = div.querySelector('canvas');
            if (!canvas) return;

            let label = '';
            const picture = div.closest('.picture');
            if (picture) {
                const pointName = picture.querySelector('.chart-point-name');
                if (pointName) label = pointName.innerText.trim();
            }
            if (!label) label = 'pie_' + idx;

            const dataUrl = canvas.toDataURL('image/png');
            charts.push({
                label: label.replace(/[\\\\/:*?"<>|]/g, '_'),
                dataUrl: dataUrl,
                idx: idx
            });
        });
        return charts;
    }''')

    label_count: dict[str, int] = {}
    for c in result:
        lbl = c['label']
        if lbl not in label_count:
            label_count[lbl] = 0
        else:
            label_count[lbl] += 1
        if label_count[lbl] > 0:
            lbl = f"{lbl}_{label_count[lbl]}"
        charts.append((lbl, c['dataUrl']))

    logger.info("提取到 %d 个饼图", len(charts))
    return charts


def click_history_data(page: Page):
    logger.info("进入历史数据...")
    link = page.query_selector('a[href="#/record"]:has-text("历史数据")')
    if not link:
        link = page.query_selector('span:has-text("历史数据")')
    if link:
        link.click()
        time.sleep(4)
        logger.info("已点击'历史数据'")


_SEARCH_BUTTON_SELECTORS = (
    'button:has(.uf-search-light-2)',
    '.uf-search-light-2',
    'button:has-text("查询")',
    'button:has-text("搜索")',
)

_NEXT_PAGE_SELECTORS = (
    'li.wui-pagination-next:not([class*="disabled"])',
    '[class*="pagination"] li[title="下一页"]:not([class*="disabled"])',
    'li[title="下一页"]:not([aria-disabled="true"])',
    '.wui-pagination [class*="next"]:not([class*="disabled"])',
)


def _fill_date_inputs(page: Page, from_date: str = "", to_date: str = "") -> None:
    """填写 #fromDate / #toDate，不提前触发错配查询并确保日期弹层关闭。"""
    for date_id, date_val in (("#fromDate", from_date), ("#toDate", to_date)):
        if not date_val:
            continue
        try:
            page.click(f"span#{date_id.replace('#', '')}_suffix i", timeout=3000)
            time.sleep(0.3)
        except Exception:
            pass
        try:
            inp = page.wait_for_selector(date_id, state="visible", timeout=3000)
            if inp:
                inp.click()
                time.sleep(0.15)
                page.keyboard.press("Control+a")
                page.keyboard.type(date_val, delay=25)
                page.keyboard.press("Enter")
                logger.info("已填写 %s: %s", date_id, date_val)
        except Exception:
            _set_input_value_js(page, date_id, date_val)
            logger.info("JS 赋值 %s: %s", date_id, date_val)
        else:
            try:
                actual = page.evaluate(
                    '(id) => (document.querySelector(id)?.value || "").trim()',
                    date_id,
                )
                if actual and not str(actual).startswith(date_val):
                    _set_input_value_js(page, date_id, date_val)
                    logger.info("校验修正 %s: %s -> %s", date_id, actual, date_val)
            except Exception:
                pass
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    time.sleep(0.3)


def _set_input_value_js(page: Page, date_id: str, date_val: str) -> None:
    page.evaluate('''({id, val}) => {
        const inp = document.querySelector(id);
        if (inp) {
            const setter = Object.getOwnPropertyDescriptor(
                window.HTMLInputElement.prototype, 'value'
            ).set;
            setter.call(inp, val);
            inp.dispatchEvent(new Event('input', {bubbles: true}));
            inp.dispatchEvent(new Event('change', {bubbles: true}));
        }
    }''', {"id": date_id, "val": date_val})


def _click_search_button(page: Page) -> bool:
    for sel in _SEARCH_BUTTON_SELECTORS:
        btn = page.query_selector(sel)
        if btn:
            try:
                btn.click(force=True)
                logger.info("已点击查询按钮: %s", sel)
                return True
            except Exception:
                continue
    return False


def _click_first_page(
    page: Page,
    *,
    from_date: str = "",
    to_date: str = "",
    timeout: float = 15.0,
) -> Optional[dict[str, Any]]:
    """若当前停留在第 2 页及以后，显式切回第 1 页并等待响应与表格刷新。"""
    btn = page.query_selector('.wui-pagination li[title="1"]:not(.active)')
    if not btn:
        btn = page.query_selector('li.wui-pagination-first:not([class*="disabled"])')
    if not btn:
        return None

    prev_sig = get_table_signature(page)
    meta: Optional[dict[str, Any]] = None
    expect_fn = getattr(page, "expect_response", None)
    if callable(expect_fn):
        try:
            with expect_fn(
                lambda r: _match_record_list_response(
                    r, from_date=from_date, to_date=to_date, page_index=0
                ),
                timeout=int(timeout * 1000),
            ) as resp_info:
                btn.click(force=True)
            meta = _extract_list_meta(resp_info.value)
        except Exception as exc:
            logger.warning("切回第 1 页等待接口响应超时: %s", exc)
    else:
        btn.click(force=True)
    wait_spinner_gone(page, timeout=timeout)
    settled = _wait_table_settled(
        page,
        prev_sig=prev_sig,
        expected_page=1,
        meta=meta,
        require_change=False,
        timeout=timeout,
    )
    if isinstance(meta, dict):
        return {**meta, "settled": settled}
    return {"settled": False} if not settled else meta


def apply_date_filter(
    page: Page,
    from_date: str = "",
    to_date: str = "",
    *,
    timeout: float = 20.0,
) -> Optional[dict[str, Any]]:
    if not from_date and not to_date:
        return None

    wait_spinner_gone(page, timeout=8)
    logger.info("应用时间筛选: %s ~ %s", from_date or "(不限)", to_date or "(不限)")

    expect_fn = getattr(page, "expect_response", None)
    meta: Optional[dict[str, Any]] = None

    for attempt in range(2):
        prev_sig = get_table_signature(page)
        _fill_date_inputs(page, from_date, to_date)

        if callable(expect_fn):
            try:
                with expect_fn(
                    lambda r: _match_record_list_response(
                        r, from_date=from_date, to_date=to_date
                    ),
                    timeout=int(min(timeout, 15.0) * 1000),
                ) as resp_info:
                    if not _click_search_button(page):
                        page.keyboard.press("Enter")
                        logger.info("已按 Enter 触发查询")
                meta = _extract_list_meta(resp_info.value)
                break
            except Exception as exc:
                logger.warning(
                    "第 %d 次查询 %s~%s 未捕获到 listPage 响应: %s",
                    attempt + 1,
                    from_date,
                    to_date,
                    exc,
                )
                if attempt == 0:
                    time.sleep(0.5)
                    continue
        else:
            if not _click_search_button(page):
                page.keyboard.press("Enter")
                logger.info("已按 Enter 触发查询")
            time.sleep(2)
            break

    wait_spinner_gone(page, timeout=timeout)

    # 若跨天查询后接口仍停留在上一天的非首页（pageIndex > 0），强制切回第 1 页
    if isinstance(meta, dict) and (meta.get("page_index") or 0) > 0:
        first_meta = _click_first_page(
            page, from_date=from_date, to_date=to_date, timeout=timeout
        )
        if first_meta is not None:
            meta = first_meta

    expected_page = 1 if (not isinstance(meta, dict) or (meta.get("total_elements") or 0) > 0) else None
    settled = _wait_table_settled(
        page,
        prev_sig=prev_sig,
        expected_page=expected_page,
        meta=meta,
        require_change=(meta is None and bool(prev_sig)),
        timeout=min(timeout, 15.0),
    )

    pag_after = get_pagination_info(page)
    if pag_after.get("present") and (pag_after.get("current_page") or 1) > 1:
        first_meta = _click_first_page(
            page, from_date=from_date, to_date=to_date, timeout=timeout
        )
        if first_meta is not None:
            meta = first_meta
            if isinstance(first_meta, dict) and "settled" in first_meta:
                settled = bool(first_meta["settled"])

    if isinstance(meta, dict):
        return {**meta, "settled": settled}
    return {"settled": False} if not settled else meta


def change_page_size(page: Page, page_size: int = 100):
    time.sleep(1)
    for sel in [
        '.wui-pagination .wui-select',
        '[class*="pagination"] [class*="select"]',
        '.wui-table-footer [class*="select"]',
    ]:
        trigger = page.query_selector(sel)
        if trigger:
            trigger.click()
            time.sleep(0.5)
            break

    for opt_sel in [
        f'.wui-select-dropdown [title="{page_size}"]',
        f'[role="option"][title="{page_size}"]',
        f'.wui-select-item[title="{page_size}"]',
    ]:
        option = page.query_selector(opt_sel)
        if option:
            option.click()
            time.sleep(2)
            logger.info("每页显示 %d 条", page_size)
            return
    logger.warning("未能修改每页显示条数")


def _find_next_page_button(page: Page):
    for sel in _NEXT_PAGE_SELECTORS:
        btn = page.query_selector(sel)
        if not btn:
            continue
        cls = (btn.get_attribute('class') or '').lower()
        aria = (btn.get_attribute('aria-disabled') or '').lower()
        title = (btn.get_attribute('title') or '').strip()
        if 'disabled' in cls or aria == 'true' or 'last' in cls or '尾页' in title:
            continue
        try:
            anchor = btn.query_selector('a')
            if anchor is not None and anchor.get_attribute('disabled') is not None:
                continue
        except Exception:
            pass
        return btn
    return None


def go_to_next_page(
    page: Page,
    *,
    timeout: float = 20.0,
    from_date: str = "",
    to_date: str = "",
) -> bool:
    """点击真正的「下一页」按钮（绝不点「跳至尾页」），并等待新页数据真正渲染完成。"""
    prev_pag = get_pagination_info(page)
    if prev_pag.get("present") and not prev_pag.get("has_next"):
        return False

    prev_page = prev_pag.get("current_page")
    expected_page = (prev_page + 1) if isinstance(prev_page, int) else None
    expected_page_index = (expected_page - 1) if expected_page is not None else None
    prev_sig = get_table_signature(page)
    expect_fn = getattr(page, "expect_response", None)

    for attempt in range(2):
        btn = _find_next_page_button(page)
        if not btn:
            return False

        meta: Optional[dict[str, Any]] = None
        if callable(expect_fn):
            try:
                with expect_fn(
                    lambda r: _match_record_list_response(
                        r,
                        from_date=from_date,
                        to_date=to_date,
                        page_index=expected_page_index,
                    ),
                    timeout=int(min(timeout, 15.0) * 1000),
                ) as resp_info:
                    btn.click()
                meta = _extract_list_meta(resp_info.value)
            except Exception as exc:
                logger.warning(
                    "第 %d 次翻到第 %s 页等待 listPage 响应超时: %s",
                    attempt + 1,
                    expected_page or "?",
                    exc,
                )
        else:
            btn.click()
            time.sleep(0.2)

        wait_spinner_gone(page, timeout=timeout)
        settled = _wait_table_settled(
            page,
            prev_sig=prev_sig,
            expected_page=expected_page,
            meta=meta,
            require_change=True,
            timeout=min(timeout, 15.0),
        )
        if settled:
            return True

        cur_pag = get_pagination_info(page)
        if expected_page is not None and cur_pag.get("current_page") == expected_page:
            return True
        if get_table_signature(page) != prev_sig and get_table_rows(page):
            return True
        logger.warning(
            "翻页后表格未刷新（prev_page=%s, cur_page=%s），%s",
            prev_page,
            cur_pag.get("current_page"),
            "重试一次" if attempt == 0 else "放弃翻页",
        )
    return False


def wait_for_table(page: Page, timeout: float = 20.0):
    logger.info("等待表格加载...")
    deadline = time.time() + timeout
    last_state = "missing"
    while time.time() < deadline:
        last_state = query_result_state(page)
        rows = get_table_rows(page)
        if rows:
            logger.info("表格已就绪 (%d 行)", len(rows))
            return rows
        if last_state == "empty":
            logger.info("记录表已就绪，当天无车次")
            return []
        time.sleep(2)

    logger.error("表格未加载！正在 dump 页面信息...")
    try:
        logger.error("  当前 URL: %s", page.url)
        logger.error("  页面标题: %s", page.title())
        logger.error("  表格状态: %s", last_state)
        for sel in ['.wui-table', '[class*="table"]', 'table', '.wui-table-body']:
            cnt = len(page.query_selector_all(sel))
            if cnt > 0:
                logger.error("  %s: %d 个", sel, cnt)
        logger.error("  页面文本前500字: %s", page.inner_text('body')[:500])
    except Exception:
        pass
    return []
