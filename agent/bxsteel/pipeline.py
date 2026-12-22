"""串联登录 → 列表 → 详情 → 下载 → 打包的顶层流程。"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date as date_cls
from pathlib import Path
from typing import List, Optional

from .config import BxSettings
from .downloader import download_images_by_date_range

logger = logging.getLogger(__name__)


@dataclass
class DayReport:
    date: str
    total_trucks: int
    processed: int
    skipped_no_manual: int
    skipped_no_images: int
    saved_files: int
    skipped_existing: int
    failed_files: int
    failed_detail: list[tuple[str, str]] = field(default_factory=list)
    zip_files: list[str] = field(default_factory=list)


def _day_from_summary(item: dict) -> DayReport:
    return DayReport(
        date=str(item.get("date") or ""),
        total_trucks=int(item.get("total_trucks") or 0),
        processed=int(item.get("processed") or 0),
        skipped_no_manual=int(item.get("skipped_no_manual") or 0),
        skipped_no_images=int(item.get("skipped_no_images") or 0),
        saved_files=int(item.get("saved_files") or 0),
        skipped_existing=int(item.get("skipped_existing") or 0),
        failed_files=int(item.get("failed_files") or 0),
        failed_detail=list(item.get("failed_detail") or []),
        zip_files=list(item.get("zip_files") or []),
    )


def run_for_day(
    client,
    date_str: str,
    output_root: Path,
    cache_dir: Path,
    limit: Optional[int] = None,
    page_size: int = 50,
    progress_callback: callable = None,
) -> DayReport:
    summary = download_images_by_date_range(
        start_date=date_str,
        end_date=date_str,
        output_dir=output_root,
        username=getattr(client, "username", ""),
        password=getattr(client, "password", ""),
        progress_callback=(
            (lambda _done, _total, msg: progress_callback(msg))
            if progress_callback
            else None
        ),
        limit=limit,
        page_size=page_size,
        cache_dir=cache_dir,
        client=client,
    )
    days = summary.get("days") or []
    if days:
        return _day_from_summary(days[0])
    return DayReport(
        date=date_str,
        total_trucks=0,
        processed=0,
        skipped_no_manual=0,
        skipped_no_images=0,
        saved_files=0,
        skipped_existing=0,
        failed_files=0,
    )


def run(
    settings: BxSettings,
    start_date: str,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    progress_callback: callable = None,
) -> List[DayReport]:
    if end_date is None:
        end_date = start_date

    def _parse(s: str) -> date_cls:
        y, m, d = s.split("-")
        return date_cls(int(y), int(m), int(d))

    start = _parse(start_date)
    end = _parse(end_date)
    if end < start:
        raise ValueError("end_date 不能早于 start_date")

    def _cb(done: int, total: int, message: str) -> None:
        if progress_callback:
            progress_callback(message)

    summary = download_images_by_date_range(
        start_date=start_date,
        end_date=end_date,
        output_dir=settings.download_dir,
        username=settings.username,
        password=settings.password,
        progress_callback=_cb if progress_callback else None,
        limit=limit,
        cache_dir=settings.cache_dir,
    )
    reports = [_day_from_summary(item) for item in (summary.get("days") or [])]
    logger.info("镔鑫球机下载完成：%s → %s，%d 天", start_date, end_date, len(reports))
    return reports
