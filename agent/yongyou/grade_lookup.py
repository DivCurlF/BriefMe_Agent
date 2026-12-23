"""按日期和车牌从用友记录表取料型、占比、智能扣杂。

不点图片。人工扣杂与赛迪表里的人工 kg 不一致时不填用友列。
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from typing import Optional
from urllib.parse import urlsplit
from uuid import uuid4

from agent.scrap.inlet_outlet import SourceTruck, display_type

logger = logging.getLogger(__name__)

_KG_TOLERANCE = 0.05


@dataclass
class YongyouHit:
    plate: str
    day: str
    grade: str
    pct: Optional[float]
    smart_kg: Optional[float]
    manual_kg: Optional[float]


def normalize_plate(plate: str) -> str:
    return re.sub(r"\s+", "", (plate or "")).upper()


def parse_kg(value) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip().replace(",", "").replace("，", "")
    text = re.sub(r"(?i)\s*kg\s*$", "", text)
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_pct(value) -> Optional[float]:
    """主料型及占比里的百分数，80 或 80% 都记成 80。"""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if 0 < number <= 1:
            return round(number * 100, 2)
        return number
    text = str(value).strip()
    matched = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    if matched:
        return float(matched.group(1))
    numbers = re.findall(r"\d+(?:\.\d+)?", text)
    if not numbers:
        return None
    number = float(numbers[-1])
    if 0 < number <= 1 and "%" not in text:
        return round(number * 100, 2)
    return number


def kg_matches(left: Optional[float], right: Optional[float]) -> bool:
    if left is None or right is None:
        return False
    return abs(left - right) <= _KG_TOLERANCE


def hit_from_row(row: dict, day: str) -> Optional[YongyouHit]:
    plate = (row.get("carNumber") or "").strip()
    if not plate:
        return None
    grade = display_type(row.get("ibGradingDef") or row.get("materialTypeMax") or "")
    return YongyouHit(
        plate=plate,
        day=day,
        grade=grade,
        pct=parse_pct(row.get("materialTypeMax")),
        smart_kg=parse_kg(row.get("ibOnRmimp")),
        manual_kg=parse_kg(row.get("afRmimp")),
    )


def attach_yongyou(rows: list[SourceTruck], hits: list[YongyouHit]) -> list[str]:
    """把对得上的用友三列写回 rows。返回未写入的说明。"""
    grouped: dict[tuple[str, str], list[YongyouHit]] = {}
    for hit in hits:
        key = (normalize_plate(hit.plate), hit.day)
        grouped.setdefault(key, []).append(hit)

    notes: list[str] = []
    for row in rows:
        key = (normalize_plate(row.plate), row.date)
        candidates = grouped.get(key) or []
        if not candidates:
            notes.append(f"{row.date} {row.plate}：用友当天没有这辆车，用友列留空")
            continue
        matched = [item for item in candidates if kg_matches(item.manual_kg, row.man_kg)]
        if not matched:
            shown = "、".join(
                str(item.manual_kg) if item.manual_kg is not None else "空"
                for item in candidates
            )
            notes.append(
                f"{row.date} {row.plate}：用友人工扣杂 {shown} 与表内人工 {row.man_kg} kg 不一致，用友列留空"
            )
            continue
        chosen = matched[0]
        row.yy_type = display_type(chosen.grade) or chosen.grade
        row.yy_pct = chosen.pct
        row.yy_kg = chosen.smart_kg
    return notes


def _dates(start: str, end: str) -> list[str]:
    current = date.fromisoformat(start)
    last = date.fromisoformat(end)
    days: list[str] = []
    while current <= last:
        days.append(current.isoformat())
        current += timedelta(days=1)
    return days


def _install_static_asset_cache(page, cache_dir):
    def handle(route):
        try:
            request = route.request
            url = urlsplit(request.url)
            if request.method != "GET" or not url.path.endswith((".js", ".css")):
                return route.continue_()
            is_css = url.path.endswith(".css")
            key = f"{url.scheme}://{url.netloc}{url.path}" + ("?" + url.query if url.query else "")
            path = cache_dir / sha256(key.encode()).hexdigest()
            if path.is_file() and (body := path.read_bytes()):
                mime = "text/css" if is_css else "application/javascript"
                return route.fulfill(body=body, content_type=mime)
            response = route.fetch()
            if response.status == 200 and (body := response.body()):
                headers = getattr(response, "headers", None)
                ctype = ""
                if isinstance(headers, dict):
                    ctype = str(headers.get("content-type") or headers.get("Content-Type") or "").lower()
                media = ctype.split(";", 1)[0].strip()
                mime_ok = (
                    media == "text/css"
                    if is_css
                    else media in {
                        "application/javascript",
                        "text/javascript",
                        "application/x-javascript",
                        "application/ecmascript",
                        "text/ecmascript",
                    }
                )
                probe = body.lstrip(b"\xef\xbb\xbf \t\r\n")[:512].lower()
                looks_html = (
                    probe.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<script"))
                    or b"<html" in probe
                )
                if mime_ok and not looks_html:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    tmp = cache_dir / f".{uuid4().hex}.tmp"
                    try:
                        tmp.write_bytes(body)
                        tmp.replace(path)
                    finally:
                        tmp.unlink(missing_ok=True)
            return route.fulfill(response=response)
        except Exception:
            return route.continue_()

    try:
        page.route("**/imp-ib-iv-igs-fe/**", handle)
    except Exception:
        pass


def collect_grade_hits(
    username: str, password: str, start: str, end: str,
    *, failed_days: Optional[list[str]] = None,
) -> list[YongyouHit]:
    """返回料型列表，若传入 failed_days 则回填未加载的日期（空表不算失败）。"""
    from playwright.sync_api import sync_playwright

    from agent.credentials import YONGYOU_BINXIN, get_spec
    from agent.yongyou.auth import (
        _is_login_page,
        ensure_logged_in,
        ensure_record_page_ready,
    )
    from agent.yongyou.config import STORAGE_STATE_FILE, create_settings
    from agent.yongyou.page_actions import wait_spinner_gone

    settings = create_settings(
        username,
        password,
        base_url=get_spec(YONGYOU_BINXIN).url,
    )
    hits: list[YongyouHit] = []
    days = _dates(start, end)
    all_missing = bool(days)
    incomplete_set: set[str] = set()

    def collect(page, day):
        try:
            return _collect_one_day(page, day, incomplete_days=incomplete_set)
        except TypeError as exc:
            if "incomplete_days" not in str(exc):
                raise
            return _collect_one_day(page, day)

    if failed_days is None:
        failed_days = []
    else:
        failed_days.clear()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="msedge",
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        try:
            context = None
            if STORAGE_STATE_FILE.exists():
                try:
                    context = browser.new_context(storage_state=str(STORAGE_STATE_FILE))
                except Exception as exc:
                    logger.warning("用友会话缓存损坏，忽略并重建会话: %s", exc)
                    context = None
            if context is None:
                context = browser.new_context()
            page = context.new_page()
            page.set_default_timeout(30000)
            _install_static_asset_cache(page, settings.cache_dir / "yongyou_static")
            # 料型统计只读记录表，不点详情/图片；拦截自动预加载的 /uploadFile/ 大图和标注 JSON，
            # 防止占满浏览器连接池拖慢或阻塞后续日期查询和翻页。
            try:
                page.route("**/uploadFile/**", lambda route: route.abort())
            except Exception:
                pass
            ensure_logged_in(
                context=context,
                page=page,
                username=settings.username,
                password=settings.password,
                record_url=settings.record_url,
                base_url=settings.base_url,
                storage_state_file=STORAGE_STATE_FILE,
            )
            ensure_record_page_ready(
                context=context,
                page=page,
                username=settings.username,
                password=settings.password,
                record_url=settings.record_url,
                base_url=settings.base_url,
                storage_state_file=STORAGE_STATE_FILE,
            )
            wait_spinner_gone(page, timeout=20)

            for day in days:
                if _is_login_page(page):
                    ensure_record_page_ready(
                        context=context,
                        page=page,
                        username=settings.username,
                        password=settings.password,
                        record_url=settings.record_url,
                        base_url=settings.base_url,
                        storage_state_file=STORAGE_STATE_FILE,
                    )
                    wait_spinner_gone(page, timeout=20)
                logger.info("用友料型查询 %s", day)
                day_hits = collect(page, day)
                if day_hits is None and _is_login_page(page):
                    ensure_record_page_ready(
                        context=context,
                        page=page,
                        username=settings.username,
                        password=settings.password,
                        record_url=settings.record_url,
                        base_url=settings.base_url,
                        storage_state_file=STORAGE_STATE_FILE,
                    )
                    wait_spinner_gone(page, timeout=20)
                    day_hits = collect(page, day)
                if day_hits is None:
                    logger.error("用友 %s 记录表未加载，跳过当天", day)
                    failed_days.append(day)
                    continue
                all_missing = False
                logger.info("用友 %s 取到 %d 条", day, len(day_hits))
                hits.extend(day_hits)
                if day in incomplete_set:
                    failed_days.append(day)
        finally:
            browser.close()
    if all_missing:
        shown = "、".join(failed_days[:5])
        more = f" 等 {len(failed_days)} 天" if len(failed_days) > 5 else ""
        raise RuntimeError(
            f"用友已登录，但记录表没有加载出来（{shown}{more}）。"
            "不是账号密码问题，请确认用友历史数据页能查出车次后重试。"
        )
    return hits


def _wait_rows_ready(page, timeout: float = 8.0) -> list:
    """短暂空表重绘期间轮询等待行出现，避免翻页/刷新瞬间误判为空并提前 break。"""
    deadline = time.time() + timeout
    while True:
        rows = get_table_rows_safe(page)
        if rows:
            return rows
        if time.time() >= deadline:
            return []
        time.sleep(0.25)


def get_table_rows_safe(page) -> list:
    from agent.yongyou.page_actions import get_table_rows

    try:
        return get_table_rows(page)
    except Exception:
        return []


def _collect_one_day(page, day: str, *, incomplete_days: Optional[set[str]] = None) -> Optional[list[YongyouHit]]:
    from agent.yongyou.page_actions import (
        apply_date_filter,
        get_pagination_info,
        get_row_cell_data,
        go_to_next_page,
        query_result_state,
        rows_signature,
        wait_for_table,
        wait_spinner_gone,
    )

    best_hits: Optional[list[YongyouHit]] = None
    best_raw_count = -1

    for attempt in range(2):
        meta = apply_date_filter(page, day, day)
        wait_spinner_gone(page, timeout=20)

        expected_total: Optional[int] = (
            meta.get("total_elements") if isinstance(meta, dict) else None
        )
        expected_pages: Optional[int] = (
            meta.get("total_pages") if isinstance(meta, dict) else None
        )
        settled = meta.get("settled") if isinstance(meta, dict) else None

        if expected_total == 0:
            return []

        if settled is False:
            logger.warning("用友 %s 第 %d 次查询表格未完成刷新，准备重试", day, attempt + 1)
            continue

        wait_for_table(page, timeout=15)
        state = query_result_state(page)
        if state == "missing":
            logger.warning("用友 %s 第 %d 次查询表格未就绪", day, attempt + 1)
            continue
        if state == "empty":
            if expected_total is None or expected_total == 0:
                return []
            logger.warning(
                "用友 %s 接口返回共 %d 条，但表格显示为空，第 %d 次重试",
                day,
                expected_total,
                attempt + 1,
            )
            continue

        day_hits: list[YongyouHit] = []
        raw_count = 0
        seen_pages: set[int] = set()
        last_sig: tuple = ()
        incomplete = False

        for page_idx in range(40):
            if not _wait_rows_ready(page, timeout=8.0):
                incomplete = True
                break

            pag = get_pagination_info(page)
            if expected_total is None and pag.get("total_count") is not None:
                expected_total = pag["total_count"]
            if expected_pages is None and pag.get("total_pages") is not None:
                expected_pages = pag["total_pages"]

            cur_page = pag.get("current_page")
            if isinstance(cur_page, int) and cur_page in seen_pages:
                logger.warning(
                    "用友 %s 翻页后仍停留在第 %d 页，中止本轮并准备重试",
                    day,
                    cur_page,
                )
                incomplete = True
                break

            raw_rows = get_row_cell_data(page)
            cur_sig = rows_signature(raw_rows)
            if page_idx > 0 and cur_sig and cur_sig == last_sig:
                # 兜底防止偶发慢渲染导致连续两轮读到同一页数据
                deadline = time.time() + 6.0
                while time.time() < deadline and cur_sig == last_sig:
                    time.sleep(0.3)
                    raw_rows = get_row_cell_data(page)
                    cur_sig = rows_signature(raw_rows)
                if cur_sig == last_sig:
                    logger.warning("用友 %s 翻页后内容未变化，中止本轮并准备重试", day)
                    incomplete = True
                    break

            if isinstance(cur_page, int):
                seen_pages.add(cur_page)
            last_sig = cur_sig
            raw_count += len(raw_rows)
            for raw in raw_rows:
                hit = hit_from_row(raw, day)
                if hit:
                    day_hits.append(hit)

            if (
                expected_pages is not None
                and isinstance(cur_page, int)
                and cur_page >= expected_pages
            ):
                break
            if (
                expected_total is not None
                and raw_count >= expected_total
                and not pag.get("has_next")
            ):
                break

            try:
                advanced = go_to_next_page(page, from_date=day, to_date=day)
            except TypeError:
                advanced = go_to_next_page(page)
            if not advanced:
                if pag.get("has_next") or (expected_total is not None and raw_count < expected_total):
                    incomplete = True
                elif (
                    expected_pages is not None
                    and isinstance(cur_page, int)
                    and cur_page < expected_pages
                ):
                    incomplete = True
                break
            wait_spinner_gone(page, timeout=20)
        else:
            incomplete = True

        if expected_total is not None and raw_count < expected_total:
            incomplete = True
        if expected_pages is not None and (len(seen_pages) if seen_pages else page_idx + 1) < expected_pages:
            incomplete = True

        if raw_count > best_raw_count:
            best_raw_count = raw_count
            best_hits = day_hits

        if not incomplete:
            return day_hits

        logger.warning(
            "用友 %s 第 %d 次抓取不完整（已取 %d/%s 条，页 %s/%s），重试当天",
            day,
            attempt + 1,
            raw_count,
            expected_total if expected_total is not None else "?",
            len(seen_pages) if seen_pages else "?",
            expected_pages if expected_pages is not None else "?",
        )

    if best_hits is not None:
        if incomplete_days is not None:
            incomplete_days.add(day)
        logger.error(
            "用友 %s 重试后仍未确认抓全（保留最佳结果 %d 条），请核对当天用友记录表",
            day,
            len(best_hits),
        )
    return best_hits
