"""镔鑫球机原图下载（赛迪 process-home 智能检判）。

来源页：http://172.31.1.102:8081/fcs-web/#/process/process-home
程序打该页背后的列表/详情接口，取 originImageUrl。

目录：
    <output>/<YYYY-MM-DD>/<YYYY-MM-DD_车牌_重废1(80)、中废(20)>/日期_料型_点位_第几辆_第几张.jpg

每个日期下完车次后，打本地 datasets 压缩包（实例分割 + 边缘分割）。
多标签包等人工筛图后再打。已存在且非空的文件跳过，中断后可续传。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Sequence, Tuple

from agent.bxsteel.api_client import ApiClient, BxsteelAuthError
from agent.bxsteel.config import (
    BXSTEEL_LEGACY_SUBDIR_NAMES,
    BXSTEEL_SUBDIR_NAME,
    TOKEN_CACHE_FILE,
    create_settings,
)
from agent.bxsteel.detail_fetcher import TruckDetail, fetch_detail
from agent.bxsteel.list_fetcher import enumerate_daily, fetch_day
from agent.bxsteel.naming import (
    MaterialShare,
    build_filename,
    build_truck_folder_name,
    build_truck_folder_stem,
    extract_station_number,
    format_date_compact,
    format_date_iso,
    shares_from_materials,
)
from agent.bxsteel.packager import pack_day_datasets
from agent.credentials import SAIDI_BINXIN, CredentialAuthError, credential_store
from agent.task_control import TaskCancelled, check_cancelled
from config.settings import settings as app_settings

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int, str], None]

_FLOW_MARK = ".briefme_flow"
_META_FILE = ".briefme_meta.json"
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RANGE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\s*(?:到|至|-)\s*(\d{4}-\d{2}-\d{2})")


@dataclass
class DownloadResult:
    flow_code: str
    car_number: str
    folder: str = ""
    saved: List[Tuple[str, Path]] = field(default_factory=list)
    skipped_existing: int = 0
    failed: List[Tuple[str, str]] = field(default_factory=list)
    saved_files: List[Path] = field(default_factory=list)
    shares: List[MaterialShare] = field(default_factory=list)


@dataclass
class DayDownloadResult:
    date: str
    total_trucks: int
    processed: int = 0
    saved_files: int = 0
    skipped_existing: int = 0
    failed_files: int = 0
    skipped_no_manual: int = 0
    skipped_no_images: int = 0
    failed_detail: list[tuple[str, str]] = field(default_factory=list)
    zip_files: list[str] = field(default_factory=list)


def last_complete_7_days(today: Optional[date] = None) -> tuple[str, str]:
    """近 7 天：昨天往前共 7 个自然日（含昨天、不含今天）。"""
    day = today or date.today()
    end = day - timedelta(days=1)
    start = day - timedelta(days=7)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def resolve_bxsteel_download_dir(output_dir: str | Path) -> Path:
    """在用户指定路径下定位镔鑫球机原图专用子目录（不自动创建，幂等不重复嵌套）。"""
    text = str(output_dir or "").strip()
    if not text:
        raise ValueError("必须指定本地保存路径")
    root = Path(text).expanduser()
    if not root.is_absolute():
        root = Path.cwd() / root
    if root.name not in (BXSTEEL_SUBDIR_NAME, *BXSTEEL_LEGACY_SUBDIR_NAMES):
        root = root / BXSTEEL_SUBDIR_NAME
    return root.resolve()


def resolve_output_dir(output_dir: str | Path) -> Path:
    root = resolve_bxsteel_download_dir(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root


class _ProgressWriter:
    """同时写输出目录日志、项目 download_log.txt，并回调 UI。"""

    def __init__(self, output_root: Path, callback: Optional[ProgressCallback]) -> None:
        self.output_root = output_root
        self.callback = callback
        self.log_path = output_root / "download_progress.log"
        self.state_path = output_root / "download_progress.json"
        self.project_log = Path.cwd() / "download_log.txt"
        self.state: dict = {
            "status": "running",
            "output_dir": str(output_root),
            "current_date": "",
            "current_truck": "",
            "saved": 0,
            "skipped": 0,
            "failed": 0,
        }
        self._emit("开始下载，保存目录：" + str(output_root))

    def _emit(self, message: str, done: int = 0, total: int = 0) -> None:
        line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}"
        logger.info(message)
        for path in (self.log_path, self.project_log):
            try:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                logger.warning("写进度日志失败: %s", path)
        self._flush_state()
        if self.callback:
            self.callback(done, total, message)

    def _flush_state(self) -> None:
        try:
            self.state_path.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            logger.warning("写进度状态失败: %s", self.state_path)

    def event(self, message: str, *, done: int = 0, total: int = 0, **updates) -> None:
        self.state.update(updates)
        self._emit(message, done=done, total=total)

    def finish(self, ok: bool) -> None:
        self.state["status"] = "done" if ok else "error"
        self._emit("全部任务结束" if ok else "任务结束（有失败）")

    def cancel(self) -> None:
        self.state["status"] = "cancelled"
        self._emit("任务已由用户停止")


def _read_flow_mark(truck_dir: Path) -> str:
    try:
        return (truck_dir / _FLOW_MARK).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write_flow_mark(truck_dir: Path, flow_code: str) -> None:
    if not flow_code:
        return
    (truck_dir / _FLOW_MARK).write_text(flow_code + "\n", encoding="utf-8")


def _write_truck_meta(truck_dir: Path, detail: TruckDetail) -> None:
    payload = {
        "flow_code": detail.flow_code,
        "car_number": detail.car_number,
        "materials": [[code, int(pct)] for code, pct in detail.materials],
    }
    try:
        (truck_dir / _META_FILE).write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        logger.warning("写车次元数据失败: %s", truck_dir)


def _find_dir_by_flow(day_dir: Path, flow_code: str) -> Optional[Path]:
    if not flow_code or not day_dir.is_dir():
        return None
    for path in day_dir.iterdir():
        if path.is_dir() and path.name != "datasets" and _read_flow_mark(path) == flow_code:
            return path
    return None


def _try_rename_dir(src: Path, dest: Path) -> Path:
    if src.resolve() == dest.resolve():
        return dest
    if dest.exists():
        return src
    try:
        src.rename(dest)
        return dest
    except OSError:
        return src


def _unique_truck_dir(
    day_dir: Path,
    folder_name: str,
    daily_index: int,
    *,
    legacy_name: str = "",
) -> Path:
    """手册规范名 YYYY-MM-DD_车牌_料型(...) 。
    默认不加当日序号。规范名已被另一辆车占用（有 flow 标记）时用 _N。
    """
    candidate = day_dir / folder_name
    indexed = day_dir / f"{folder_name}_{daily_index}"
    if indexed.exists() and not candidate.exists():
        return _try_rename_dir(indexed, candidate)
    if candidate.exists():
        if daily_index <= 1:
            return candidate
        if _read_flow_mark(candidate) or indexed.exists():
            return indexed
        return candidate
    if legacy_name:
        for old_name in (legacy_name, f"{legacy_name}_{daily_index}"):
            old_path = day_dir / old_name
            if old_path.is_dir() and not candidate.exists():
                return _try_rename_dir(old_path, candidate)
    return candidate


def download_truck_images(
    client: ApiClient,
    detail: TruckDetail,
    date_for_name: str,
    daily_index: int,
    output_root: Path,
) -> DownloadResult:
    shares = shares_from_materials(detail.materials)
    date_iso = format_date_iso(date_for_name)
    date_compact = format_date_compact(date_iso)
    try:
        station = extract_station_number(f"{detail.station_number}号工位")
    except ValueError:
        station = "0"
    folder_name = build_truck_folder_name(detail.car_number, shares, date_iso)
    legacy_name = build_truck_folder_stem(detail.car_number, shares)
    day_dir = output_root / date_iso
    day_dir.mkdir(parents=True, exist_ok=True)
    canonical = day_dir / folder_name
    truck_dir = _find_dir_by_flow(day_dir, detail.flow_code)
    if truck_dir is None:
        truck_dir = _unique_truck_dir(
            day_dir,
            folder_name,
            daily_index,
            legacy_name=legacy_name,
        )
    else:
        truck_dir = _try_rename_dir(truck_dir, canonical)
    truck_dir.mkdir(parents=True, exist_ok=True)
    _write_flow_mark(truck_dir, detail.flow_code)
    _write_truck_meta(truck_dir, detail)

    result = DownloadResult(
        flow_code=detail.flow_code,
        car_number=detail.car_number,
        folder=truck_dir.name,
        shares=shares,
    )

    for img_idx, url in enumerate(detail.origin_image_urls, start=1):
        check_cancelled()
        fname = build_filename(
            date_compact=date_compact,
            materials=detail.materials,
            station=station,
            daily_index=daily_index,
            image_index=img_idx,
        )
        dest = truck_dir / fname
        if dest.exists() and dest.stat().st_size > 0:
            result.skipped_existing += 1
            result.saved_files.append(dest)
            continue
        try:
            client.download_image(url, dest)
            result.saved.append((url, dest))
            result.saved_files.append(dest)
            logger.info(
                "下载 [%s #%d/%d] %s",
                detail.car_number,
                img_idx,
                len(detail.origin_image_urls),
                dest.name,
            )
        except (TaskCancelled, CredentialAuthError):
            raise
        except BxsteelAuthError as exc:
            raise CredentialAuthError(SAIDI_BINXIN, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            logger.error("下载失败：%s -> %s", url, exc)
            result.failed.append((url, str(exc)))

    return result


def expand_date_range(start_date: str, end_date: str) -> list[str]:
    start, end = start_date, end_date or start_date
    if start > end:
        start, end = end, start
    cur = datetime.strptime(start, "%Y-%m-%d")
    last = datetime.strptime(end, "%Y-%m-%d")
    out: list[str] = []
    while cur <= last:
        out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def _relative_dates_from_text(text: str) -> list[str]:
    if "近7天" in text or "近 7 天" in text or "近一周" in text:
        start, end = last_complete_7_days(date.today())
        return expand_date_range(start, end)
    if "昨天" in text or "昨日" in text:
        return [(date.today() - timedelta(days=1)).strftime("%Y-%m-%d")]
    return []


def parse_requested_dates(
    text: str = "",
    *,
    start_date: str = "",
    end_date: str = "",
    dates: Optional[Sequence[str]] = None,
) -> list[str]:
    """解析要下载的日期列表。顿号/逗号枚举不补中间天；「A 到 B」才连续补天。"""
    found: set[str] = set()
    if dates:
        for item in dates:
            token = str(item or "").strip()
            if _DATE_RE.fullmatch(token):
                found.add(token)
    if text:
        for start, end in _RANGE_RE.findall(text):
            found.update(expand_date_range(start, end))
        for token in _DATE_RE.findall(text):
            found.add(token)
        if not found:
            found.update(_relative_dates_from_text(text))
    if not found and start_date:
        found.update(expand_date_range(start_date, end_date or start_date))
    return sorted(found)


def _resolve_credentials(username: str = "", password: str = "") -> tuple[str, str]:
    rec = credential_store.get_effective(SAIDI_BINXIN)
    use_user = (username or "").strip() or (rec.username if rec else "")
    use_pass = (password or "").strip() or (rec.password if rec else "")
    if not use_user or not use_pass:
        raise CredentialAuthError(
            SAIDI_BINXIN,
            "未配置赛迪废钢系统账号密码，请在登录弹窗中输入。",
        )
    return use_user, use_pass


def iter_download_images(
    start_date: str = "",
    end_date: str = "",
    output_dir: str | Path = "",
    *,
    dates: Optional[Sequence[str]] = None,
    username: str = "",
    password: str = "",
    progress_callback: Optional[ProgressCallback] = None,
    limit: Optional[int] = None,
    page_size: int = 50,
    cache_dir: Optional[str | Path] = None,
    client: Optional[ApiClient] = None,
) -> Iterator[dict]:
    """边下边产出进度事件；最后一条 type=done，含汇总结果。"""
    day_list = parse_requested_dates(
        start_date=start_date, end_date=end_date, dates=dates
    )
    if not day_list:
        raise ValueError("没有解析到有效日期，请使用 YYYY-MM-DD")
    output_root = resolve_output_dir(output_dir)
    if limit is not None and limit < 1:
        raise ValueError("limit 必须是正整数")
    owns_client = client is None
    token_cache = (
        Path(cache_dir).expanduser().resolve() / "bxsteel_token.json"
        if cache_dir is not None
        else TOKEN_CACHE_FILE
    )
    bx_settings = None
    if owns_client:
        use_user, use_pass = _resolve_credentials(username, password)
        bx_settings = create_settings(
            username=use_user,
            password=use_pass,
            base_url=app_settings.scrap.base_url.rstrip("/"),
            download_dir=output_root,
            cache_dir=token_cache.parent,
        )
    writer = _ProgressWriter(output_root, progress_callback)
    label = "、".join(day_list)
    writer.event(f"日期 {label}，保存到 {output_root}")
    yield {"type": "start", "message": f"开始下载 {label}", "output_dir": str(output_root)}

    day_results: list[DayDownloadResult] = []
    zip_paths: list[str] = []

    if owns_client:
        assert bx_settings is not None
        client = ApiClient(base_url=bx_settings.base_url)

    try:
        check_cancelled()
        if owns_client:
            assert bx_settings is not None
            try:
                client.ensure_login(
                    username=bx_settings.username,
                    password=bx_settings.password,
                    token_file=token_cache,
                )
            except BxsteelAuthError as exc:
                writer.finish(False)
                raise CredentialAuthError(SAIDI_BINXIN, str(exc)) from exc
        elif username and password and not getattr(client, "token", None):
            try:
                client.ensure_login(
                    username=username,
                    password=password,
                    token_file=token_cache,
                )
            except BxsteelAuthError as exc:
                writer.finish(False)
                raise CredentialAuthError(SAIDI_BINXIN, str(exc)) from exc

        for cur in day_list:
            check_cancelled()
            try:
                trucks = fetch_day(client, cur, page_size=page_size)
            except BxsteelAuthError as exc:
                raise CredentialAuthError(SAIDI_BINXIN, str(exc)) from exc
            total_trucks = len(trucks)
            if limit is not None:
                trucks = trucks[:limit]
            day = DayDownloadResult(date=cur, total_trucks=total_trucks)
            pack_trucks: list[dict] = []
            writer.event(
                f"{cur}：共 {total_trucks} 车，本次处理 {len(trucks)} 车，开始下载",
                current_date=cur,
                current_truck="",
            )
            yield {
                "type": "day_start",
                "message": f"{cur}：共 {total_trucks} 车，本次处理 {len(trucks)} 车",
                "date": cur,
            }

            for daily_index, meta in enumerate_daily(trucks):
                check_cancelled()
                try:
                    detail = fetch_detail(client, meta.flow_code, meta_fallback=meta.__dict__)
                except (TaskCancelled, CredentialAuthError):
                    raise
                except BxsteelAuthError as exc:
                    raise CredentialAuthError(SAIDI_BINXIN, str(exc)) from exc
                except Exception as exc:  # noqa: BLE001
                    day.failed_detail.append((meta.flow_code, str(exc)))
                    day.failed_files += 1
                    msg = f"{cur} [{daily_index}/{len(trucks)}] {meta.car_number}：获取详情失败（{exc}）"
                    writer.event(msg, done=daily_index, total=len(trucks), failed=day.failed_files)
                    yield {"type": "progress", "message": msg}
                    continue

                if not detail.has_manual:
                    day.skipped_no_manual += 1
                    msg = f"{cur} [{daily_index}/{len(trucks)}] {meta.car_number}：无人工判级，已跳过"
                    writer.event(msg, done=daily_index, total=len(trucks))
                    yield {"type": "progress", "message": msg}
                    continue
                if not detail.origin_image_urls:
                    day.skipped_no_images += 1
                    msg = f"{cur} [{daily_index}/{len(trucks)}] {meta.car_number}：无原图，已跳过"
                    writer.event(msg, done=daily_index, total=len(trucks))
                    yield {"type": "progress", "message": msg}
                    continue

                try:
                    result = download_truck_images(
                        client, detail, cur, daily_index, output_root
                    )
                except (TaskCancelled, CredentialAuthError):
                    raise
                except BxsteelAuthError as exc:
                    raise CredentialAuthError(SAIDI_BINXIN, str(exc)) from exc
                day.processed += 1
                day.saved_files += len(result.saved)
                day.skipped_existing += result.skipped_existing
                day.failed_files += len(result.failed)
                pack_trucks.append({"files": result.saved_files, "shares": result.shares})
                fail_part = f"，失败 {len(result.failed)} 张" if result.failed else ""
                msg = (
                    f"{cur} [{daily_index}/{len(trucks)}] {meta.car_number}："
                    f"新下 {len(result.saved)} 张，跳过 {result.skipped_existing} 张{fail_part}"
                )
                writer.event(
                    msg,
                    done=daily_index,
                    total=len(trucks),
                    current_date=cur,
                    current_truck=meta.car_number,
                    saved=writer.state.get("saved", 0) + len(result.saved),
                    skipped=writer.state.get("skipped", 0) + result.skipped_existing,
                    failed=writer.state.get("failed", 0) + len(result.failed),
                )
                yield {"type": "progress", "message": msg}

            check_cancelled()
            zips = pack_day_datasets(output_root / cur, pack_trucks) if pack_trucks else []
            day.zip_files = [str(p) for p in zips]
            zip_paths.extend(day.zip_files)
            if zips:
                pack_msg = f"{cur}：已自动打包 {len(zips)} 个分割包（" + "、".join(
                    Path(p).name for p in zips
                ) + "）"
            else:
                pack_msg = f"{cur}：没有可打包的车次，未生成压缩包"
            writer.event(pack_msg, current_date=cur)
            yield {"type": "day_packed", "message": pack_msg, "zips": day.zip_files}

            day_results.append(day)
    except TaskCancelled:
        writer.cancel()
        raise
    finally:
        if owns_client and client is not None:
            try:
                client.session.close()
            except Exception:  # noqa: BLE001
                pass

    summary = {
        "output_dir": str(output_root),
        "days": [d.__dict__ for d in day_results],
        "success": sum(d.saved_files for d in day_results),
        "failed": sum(d.failed_files for d in day_results),
        "skipped_existing": sum(d.skipped_existing for d in day_results),
        "skipped_no_manual": sum(d.skipped_no_manual for d in day_results),
        "skipped_no_images": sum(d.skipped_no_images for d in day_results),
        "zip_files": zip_paths,
        "dates": day_list,
    }
    writer.finish(summary["failed"] == 0)
    yield {
        "type": "done",
        "message": (
            "下载完成，已自动按主料型生成实例分割和边缘分割压缩包。"
            "人工删掉不合格图片后，执行筛图后打包可生成多标签包并按剩余图片同步重打分割包。"
        ),
        "result": summary,
    }


def download_images_by_date_range(
    start_date: str = "",
    end_date: str = "",
    output_dir: str | Path | None = None,
    *,
    dates: Optional[Sequence[str]] = None,
    username: str = "",
    password: str = "",
    progress_callback: Optional[ProgressCallback] = None,
    limit: Optional[int] = None,
    page_size: int = 50,
    cache_dir: Optional[str | Path] = None,
    client: Optional[ApiClient] = None,
) -> dict:
    """兼容旧入口：跑完整条迭代，返回最终汇总。"""
    if output_dir is None:
        raise ValueError("必须指定本地保存路径 output_dir")
    final: dict = {}
    for event in iter_download_images(
        start_date,
        end_date,
        output_dir,
        dates=dates,
        username=username,
        password=password,
        progress_callback=progress_callback,
        limit=limit,
        page_size=page_size,
        cache_dir=cache_dir,
        client=client,
    ):
        if event.get("type") == "done":
            final = event.get("result") or {}
    return final
