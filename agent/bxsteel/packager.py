"""把已下载的镔鑫球机原图打成「只有 images/」的数据集压缩包。"""
from __future__ import annotations

import json
import logging
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Iterable, Optional, Sequence

from agent.bxsteel.config import BXSTEEL_LEGACY_SUBDIR_NAMES, BXSTEEL_SUBDIR_NAME
from agent.bxsteel.naming import (
    MaterialShare,
    classify_pack_group,
    parse_shares_from_filename,
    parse_shares_from_folder_name,
    shares_from_materials,
)
from agent.task_control import check_cancelled

logger = logging.getLogger(__name__)

INSTANCE_SUFFIX = "实例分割数据集"
EDGE_SUFFIX = "边缘分割数据集"
MULTILABEL_NAME = "废钢多标签分类数据集"
MERGED_DIR_PREFIX = "合并数据集"
_META_FILE = ".briefme_meta.json"
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
_DAY_DIR_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def write_images_zip(zip_path: Path, image_files: Sequence[Path]) -> Path:
    """生成只含 images/ 的 zip；同名文件只收一份。"""
    zip_path = Path(zip_path)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    unique: dict[str, Path] = {}
    for src in image_files:
        src = Path(src)
        if not src.is_file() or src.stat().st_size <= 0:
            continue
        unique[src.name] = src

    tmp_path = zip_path.with_suffix(zip_path.suffix + ".part")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, src in unique.items():
                check_cancelled()
                zf.write(src, arcname=f"images/{name}")
        tmp_path.replace(zip_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    logger.info("已打包 %s （%d 张）", zip_path.name, len(unique))
    return zip_path


def _clean_stale_segmentation_zips(datasets_dir: Path) -> None:
    if not datasets_dir.is_dir():
        return
    for pattern in (f"*{INSTANCE_SUFFIX}.zip", f"*{EDGE_SUFFIX}.zip"):
        for stale in datasets_dir.glob(pattern):
            stale.unlink(missing_ok=True)


def resolve_truck_shares_from_disk(
    truck_dir: Path,
    image_files: Sequence[Path],
) -> list[MaterialShare]:
    """还原磁盘上某车次目录对应的料型占比（元数据优先，回退目录名与文件名）。"""
    meta_path = truck_dir / _META_FILE
    if meta_path.is_file():
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8"))
            raw_mats = payload.get("materials") if isinstance(payload, dict) else None
            if isinstance(raw_mats, list):
                pairs = [
                    (str(item[0]), int(item[1]))
                    for item in raw_mats
                    if isinstance(item, (list, tuple)) and len(item) >= 2
                ]
                shares = shares_from_materials(pairs)
                if shares:
                    return shares
        except (OSError, ValueError, TypeError):
            pass

    shares = parse_shares_from_folder_name(truck_dir.name)
    if shares:
        return shares

    for img in image_files:
        shares = parse_shares_from_filename(img.name)
        if shares:
            return shares
    return []


def collect_reviewed_trucks(day_dir: Path) -> list[dict]:
    """收集某日各车次文件夹里还剩的原图及其料型占比（跳过 datasets）。"""
    trucks: list[dict] = []
    root = Path(day_dir)
    if not root.is_dir():
        return trucks
    for truck_dir in sorted(root.iterdir()):
        if not truck_dir.is_dir() or truck_dir.name == "datasets":
            continue
        files = [
            img
            for img in sorted(truck_dir.iterdir())
            if img.is_file() and img.suffix.lower() in _IMAGE_EXTS and img.stat().st_size > 0
        ]
        if not files:
            continue
        trucks.append({
            "truck_dir": truck_dir,
            "files": files,
            "shares": resolve_truck_shares_from_disk(truck_dir, files),
        })
    return trucks


def collect_reviewed_images(day_dir: Path) -> list[Path]:
    """收集某日各车次文件夹里还剩的原图（跳过 datasets）。"""
    files: list[Path] = []
    for truck in collect_reviewed_trucks(day_dir):
        files.extend(truck["files"])
    return files


def _has_matching_day_dirs(
    root: Path,
    dates: Optional[Sequence[str]] = None,
) -> bool:
    if not root.is_dir():
        return False
    if dates:
        wanted = [str(d) for d in dates if _DAY_DIR_RE.fullmatch(str(d))]
        return any((root / d).is_dir() for d in wanted)
    return any(
        p.is_dir() and _DAY_DIR_RE.fullmatch(p.name)
        for p in root.iterdir()
    )


def resolve_bxsteel_pack_dir(
    output_dir: str | Path,
    dates: Optional[Sequence[str]] = None,
) -> Path:
    """解析镔鑫球机打包任务应读取与存放的根目录。

    优先使用 `<用户路径>/镔鑫球机原图`；若路径本身已是专用子目录则直接使用；
    若仅在旧版平铺目录 `<用户路径>/<YYYY-MM-DD>` 或 `<用户路径>/bxsteel/` 中找到对应日期，则自动兼容。
    """
    text = str(output_dir or "").strip()
    if not text:
        raise ValueError("必须指定本地保存路径")
    root = Path(text).expanduser()
    if not root.is_absolute():
        root = Path.cwd() / root
    root = root.resolve()
    if root.name in (BXSTEEL_SUBDIR_NAME, *BXSTEEL_LEGACY_SUBDIR_NAMES):
        return root

    sub = root / BXSTEEL_SUBDIR_NAME
    if _has_matching_day_dirs(sub, dates):
        return sub
    if _has_matching_day_dirs(root, dates):
        return root
    for legacy_name in BXSTEEL_LEGACY_SUBDIR_NAMES:
        legacy_sub = root / legacy_name
        if _has_matching_day_dirs(legacy_sub, dates):
            return legacy_sub
    if sub.is_dir():
        return sub
    for legacy_name in BXSTEEL_LEGACY_SUBDIR_NAMES:
        legacy_sub = root / legacy_name
        if legacy_sub.is_dir():
            return legacy_sub
    if root.is_dir():
        return root
    return sub


def _day_dirs(output_root: Path, dates: Optional[Sequence[str]]) -> list[Path]:
    if dates:
        return [output_root / d for d in dates if _DAY_DIR_RE.fullmatch(str(d))]
    return sorted(
        p for p in output_root.iterdir()
        if p.is_dir() and _DAY_DIR_RE.fullmatch(p.name)
    )


def pack_multilabel_from_disk(
    output_dir: str | Path,
    dates: Optional[Sequence[str]] = None,
    *,
    repack_segmentation: bool = True,
) -> dict:
    """人工筛图之后，按磁盘上还在的原图打「废钢多标签分类数据集」，并默认同步重打实例/边缘分割包。"""
    root = resolve_bxsteel_pack_dir(output_dir, dates=dates)
    if not root.is_dir():
        raise FileNotFoundError(f"保存目录不存在: {root}")

    created: list[str] = []
    ml_created: list[str] = []
    seg_created: list[str] = []
    day_stats: list[dict] = []
    for day_dir in _day_dirs(root, dates):
        check_cancelled()
        if not day_dir.is_dir():
            day_stats.append({
                "date": day_dir.name,
                "images": 0,
                "zip": "",
                "seg_zips": [],
                "skipped": True,
            })
            continue
        trucks = collect_reviewed_trucks(day_dir)
        files = [img for truck in trucks for img in truck["files"]]
        datasets_dir = day_dir / "datasets"
        zip_path = datasets_dir / f"{MULTILABEL_NAME}.zip"
        if not files:
            if zip_path.exists():
                zip_path.unlink()
            if repack_segmentation:
                _clean_stale_segmentation_zips(datasets_dir)
            day_stats.append({
                "date": day_dir.name,
                "images": 0,
                "zip": "",
                "seg_zips": [],
                "skipped": True,
            })
            continue

        datasets_dir.mkdir(parents=True, exist_ok=True)
        write_images_zip(zip_path, files)
        ml_str = str(zip_path)
        ml_created.append(ml_str)
        created.append(ml_str)

        seg_paths: list[str] = []
        if repack_segmentation:
            _clean_stale_segmentation_zips(datasets_dir)
            rebuilt = pack_day_datasets(day_dir, trucks)
            seg_paths = [str(p) for p in rebuilt]
            seg_created.extend(seg_paths)
            created.extend(seg_paths)

        day_stats.append({
            "date": day_dir.name,
            "images": len(files),
            "zip": ml_str,
            "seg_zips": seg_paths,
            "skipped": False,
        })
    return {
        "output_dir": str(root.resolve()),
        "zip_files": created,
        "multilabel_zips": ml_created,
        "seg_zip_files": seg_created,
        "days": day_stats,
    }


def _group_files_by_stem(
    trucks: Iterable[dict],
    *,
    merge_zhongfei: bool = False,
) -> dict[str, list[Path]]:
    """按主料型把各车次的图片归组；merge_zhongfei=True 时重废1/2/3合并为单项「重废」。"""
    groups: dict[str, list[Path]] = defaultdict(list)
    for truck in trucks:
        files = [Path(p) for p in (truck.get("files") or [])]
        files = [p for p in files if p.is_file() and p.stat().st_size > 0]
        if not files:
            continue
        shares: Sequence[MaterialShare] = truck.get("shares") or []
        kind, stem = classify_pack_group(shares, merge_zhongfei=merge_zhongfei)
        if kind == "none" or not stem:
            continue
        groups[stem].extend(files)
    return groups


def pack_merged_from_disk(
    output_dir: str | Path,
    dates: Optional[Sequence[str]] = None,
) -> dict:
    """把多天已筛图片合并打包：日期合并，重废1/2/3 合并为单项「重废」，其余料型独立成包。

    在 `<保存目录>/合并数据集_<首日>至<末日>/` 下生成：
      - 废钢多标签分类数据集.zip（所有日期剩余图片）
      - 重废_实例分割数据集.zip / 重废_边缘分割数据集.zip（重废1/2/3合并）
      - <其余主料型>_实例分割数据集.zip / <其余主料型>_边缘分割数据集.zip（每种料型一份，跨日期合并）
    各日期自己的 datasets/ 不受影响。
    """
    root = resolve_bxsteel_pack_dir(output_dir, dates=dates)
    if not root.is_dir():
        raise FileNotFoundError(f"保存目录不存在: {root}")

    all_trucks: list[dict] = []
    used_dates: list[str] = []
    skipped_dates: list[str] = []
    ordered_days = sorted(
        {p.name: p for p in _day_dirs(root, dates)}.values(),
        key=lambda p: p.name,
    )
    for day_dir in ordered_days:
        trucks = collect_reviewed_trucks(day_dir) if day_dir.is_dir() else []
        if any(t["files"] for t in trucks):
            used_dates.append(day_dir.name)
            all_trucks.extend(trucks)
        else:
            skipped_dates.append(day_dir.name)

    files = [img for truck in all_trucks for img in truck["files"]]
    unique_total = len({p.name for p in files})
    result = {
        "output_dir": str(root.resolve()),
        "merged_dir": "",
        "dates": used_dates,
        "skipped_dates": skipped_dates,
        "images": unique_total,
        "multilabel_zip": "",
        "seg_zip_files": [],
        "groups": {},
        "zip_files": [],
    }
    if not files:
        return result

    first, last = used_dates[0], used_dates[-1]
    dir_name = (
        f"{MERGED_DIR_PREFIX}_{first}" if first == last
        else f"{MERGED_DIR_PREFIX}_{first}至{last}"
    )
    merged_dir = root / dir_name
    merged_dir.mkdir(parents=True, exist_ok=True)
    for stale in merged_dir.glob("*.zip"):
        stale.unlink(missing_ok=True)

    ml_zip = write_images_zip(merged_dir / f"{MULTILABEL_NAME}.zip", files)
    created: list[str] = [str(ml_zip)]
    seg_created: list[str] = []
    groups = _group_files_by_stem(all_trucks, merge_zhongfei=True)
    for stem in sorted(groups):
        for suffix in (INSTANCE_SUFFIX, EDGE_SUFFIX):
            check_cancelled()
            path = write_images_zip(merged_dir / f"{stem}_{suffix}.zip", groups[stem])
            seg_created.append(str(path))
    created.extend(seg_created)

    result.update({
        "merged_dir": str(merged_dir),
        "multilabel_zip": str(ml_zip),
        "seg_zip_files": seg_created,
        "groups": {stem: len({p.name for p in groups[stem]}) for stem in sorted(groups)},
        "zip_files": created,
    })
    return result


def pack_day_datasets(
    day_dir: Path,
    trucks: Iterable[dict],
) -> list[Path]:
    """一天下完后：只打人工主料的实例+边缘包。多标签包等人工筛图后再打。"""
    groups = _group_files_by_stem(trucks)
    if not groups:
        return []

    datasets_dir = Path(day_dir) / "datasets"
    datasets_dir.mkdir(parents=True, exist_ok=True)
    _clean_stale_segmentation_zips(datasets_dir)
    created: list[Path] = []
    for stem, files in groups.items():
        for suffix in (INSTANCE_SUFFIX, EDGE_SUFFIX):
            check_cancelled()
            created.append(
                write_images_zip(datasets_dir / f"{stem}_{suffix}.zip", files)
            )
    return created
