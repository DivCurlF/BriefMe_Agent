"""增量去重、历史冲突检测与同步计划生成。"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .config import EXPECTED_COL_COUNT, SHEET_MAPPINGS, DOC_ID, validate_doc_id
from .models import RowConflict, SheetDiff, SinterRow, SyncPlan
from .prepare import build_tsv_block, load_remote_baseline_workbook, load_source_workbook, matches_expected_row
from .xlsx_reader import index_to_col_letters

_FLOAT_TOL = 1e-6


def _diff_columns(remote: SinterRow, source: SinterRow) -> List[str]:
    diffs: List[str] = []
    if remote.material != source.material:
        diffs.append("C")
    for idx, (rv, sv) in enumerate(zip(remote.values, source.values), start=3):
        if rv is None and sv is None:
            continue
        if rv is None or sv is None or abs(rv - sv) > _FLOAT_TOL:
            diffs.append(index_to_col_letters(idx))
    return diffs


def compare_sheet_rows(
    *,
    key: str,
    source_sheet: str,
    target_sheet: str,
    remote_rows: Sequence[SinterRow],
    remote_last_row: int,
    source_rows: Sequence[SinterRow],
) -> SheetDiff:
    """对比单张主表的远端历史记录与本地来源记录，产出增量同步计划。"""
    remote_by_key: Dict[Tuple[str, str], SinterRow] = {}
    history_dups: List[Tuple[str, str]] = []
    for row in remote_rows:
        if row.key in remote_by_key:
            history_dups.append(row.key)
        else:
            remote_by_key[row.key] = row

    remote_last_key: Optional[Tuple[str, str]] = remote_rows[-1].key if remote_rows else None

    seen_source_keys = set()
    source_dups: List[Tuple[str, str]] = []
    new_rows: List[SinterRow] = []
    duplicate_rows: List[SinterRow] = []
    conflicts: List[RowConflict] = []
    backfill_rows: List[SinterRow] = []

    for row in source_rows:
        if row.key in seen_source_keys:
            source_dups.append(row.key)
            continue
        seen_source_keys.add(row.key)

        existing = remote_by_key.get(row.key)
        if existing is not None:
            diff_cols = _diff_columns(existing, row)
            if diff_cols:
                conflicts.append(
                    RowConflict(
                        key=row.key,
                        remote_row_num=existing.source_row_num,
                        source_row_num=row.source_row_num,
                        diff_columns=tuple(diff_cols),
                        remote_cells=tuple(existing.to_tsv_cells()),
                        source_cells=tuple(row.to_tsv_cells()),
                    )
                )
            else:
                duplicate_rows.append(row)
            continue

        # 未在远端找到：若早于远端末行时间，标记历史补录（首期不自动插入历史中间）
        if remote_last_key is not None and row.key < remote_last_key:
            backfill_rows.append(row)
        else:
            new_rows.append(row)

    target_start_row = remote_last_row + 1
    end_col = index_to_col_letters(EXPECTED_COL_COUNT - 1)
    if new_rows:
        target_end_row = target_start_row + len(new_rows) - 1
        target_range = f"A{target_start_row}:{end_col}{target_end_row}"
    else:
        target_range = ""

    tsv_text, content_hash = build_tsv_block(new_rows)
    diff = SheetDiff(
        key=key,
        source_sheet=source_sheet,
        target_sheet=target_sheet,
        remote_last_row=remote_last_row,
        remote_last_key=remote_last_key,
        target_start_row=target_start_row,
        target_range=target_range,
        new_rows=new_rows,
        duplicate_rows=duplicate_rows,
        conflicts=conflicts,
        history_duplicates=history_dups,
        source_duplicates=source_dups,
        backfill_rows=backfill_rows,
        tsv_text=tsv_text,
        content_hash=content_hash,
    )
    if any(a.key > b.key for a, b in zip(source_rows, source_rows[1:])):
        diff.blockers.append("来源时间倒序")
    # 末行仍须是全表最大时间。局部倒序仅检查末尾一批及其前一条锚点，
    # 以及跨过来源时间区间的相邻行（包括位于历史中段的重叠记录）。
    if remote_last_key is not None and any(r.key > remote_last_key for r in remote_rows):
        diff.blockers.append("历史时间倒序")
    elif source_rows:
        tail_start = len(remote_rows) - max(3, len(source_rows) + 1)
        first, last = source_rows[0].key, source_rows[-1].key
        for i, (a, b) in enumerate(zip(remote_rows, remote_rows[1:])):
            if a.key > b.key and (i >= tail_start or (a.key >= first and b.key <= last)):
                diff.blockers.append(f"历史时间倒序 R{a.source_row_num} → R{b.source_row_num}")
                break
    return diff


def compare_live_rows(mapping, source_rows, live_last_row, live_last, *,
                      history=None, skip_existing=False) -> SheetDiff:
    """历史缺失时仅凭末行阻止重复提交，不凭时间推定旧记录内容一致。"""
    if not source_rows or live_last.source_row_num != live_last_row:
        raise ValueError("来源为空或线上末行号不一致")
    if history is not None:
        if (not history or history[-1].source_row_num != live_last_row
                or not matches_expected_row(live_last.to_tsv_cells(), history[-1])):
            raise ValueError("线上末行与核对历史不一致，请重新预演")
    diff = compare_sheet_rows(
        key=mapping.key, source_sheet=mapping.source_sheet,
        target_sheet=mapping.target_sheet, source_rows=source_rows,
        remote_rows=history if history is not None else [live_last],
        remote_last_row=live_last_row,
    )
    if history is None and diff.backfill_rows:
        diff.blockers.append("存在早于末行的记录，须先核对历史")
    if diff.new_rows and any(row.key <= live_last.key for row in source_rows):
        if not skip_existing:
            diff.blockers.append("日期重叠，确认后使用 --skip-existing")
    return diff


def build_sync_plan_from_files(
    baseline_xlsx: Path | str,
    source_xlsx: Path | str,
    *,
    doc_id: str = DOC_ID,
) -> SyncPlan:
    """纯离线比对腾讯导出基线副本与 BriefMe 导出报表，生成 SyncPlan。"""
    valid_id = validate_doc_id(doc_id)
    remote_map = load_remote_baseline_workbook(baseline_xlsx)
    source_map = load_source_workbook(source_xlsx)

    diffs: List[SheetDiff] = []
    for mapping in SHEET_MAPPINGS:
        remote_rows, remote_last_row = remote_map[mapping.key]
        source_rows = source_map[mapping.key]
        diffs.append(
            compare_sheet_rows(
                key=mapping.key,
                source_sheet=mapping.source_sheet,
                target_sheet=mapping.target_sheet,
                remote_rows=remote_rows,
                remote_last_row=remote_last_row,
                source_rows=source_rows,
            )
        )
    return SyncPlan(doc_id=valid_id, sheets=diffs)
