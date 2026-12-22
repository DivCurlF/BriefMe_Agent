"""腾讯文档烧结矿同步数据结构。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class SinterRow:
    """标准化后的单条 19 列烧结矿明细记录（A–S）。"""

    date_str: str  # YYYY/MM/DD
    time_str: str  # HH:MM
    material: str  # 自产烧结矿
    values: Tuple[Optional[float], ...]  # D–S 共 16 个数值列
    source_row_num: int = 0

    @property
    def key(self) -> Tuple[str, str]:
        return (self.date_str, self.time_str)

    def to_tsv_cells(self) -> List[str]:
        """转为 19 列纯文本单元格（供 TSV 粘贴与半自动复制共用）。"""
        cells = [self.date_str, self.time_str, self.material]
        for v in self.values:
            if v is None:
                cells.append("")
            else:
                cells.append(f"{v:.2f}")
        return cells

    def to_tsv_line(self) -> str:
        return "\t".join(self.to_tsv_cells())


@dataclass(frozen=True)
class RowConflict:
    """同主键（日期+时间）但内容不一致的历史冲突。"""

    key: Tuple[str, str]
    remote_row_num: int
    source_row_num: int
    diff_columns: Tuple[str, ...]
    remote_cells: Tuple[str, ...]
    source_cells: Tuple[str, ...]


@dataclass
class SheetDiff:
    """单张主表的增量比对结果与待写计划。"""

    key: str
    source_sheet: str
    target_sheet: str
    remote_last_row: int
    remote_last_key: Optional[Tuple[str, str]]
    target_start_row: int
    target_range: str
    new_rows: List[SinterRow] = field(default_factory=list)
    duplicate_rows: List[SinterRow] = field(default_factory=list)
    conflicts: List[RowConflict] = field(default_factory=list)
    history_duplicates: List[Tuple[str, str]] = field(default_factory=list)
    source_duplicates: List[Tuple[str, str]] = field(default_factory=list)
    backfill_rows: List[SinterRow] = field(default_factory=list)
    tsv_text: str = ""
    content_hash: str = ""
    blockers: List[str] = field(default_factory=list)

    @property
    def has_blocking_issues(self) -> bool:
        return bool(
            self.conflicts
            or self.history_duplicates
            or self.source_duplicates
            or self.backfill_rows
            or self.blockers
        )


@dataclass
class SyncPlan:
    """整份正式文档的增量同步计划。"""

    doc_id: str
    sheets: List[SheetDiff] = field(default_factory=list)

    @property
    def has_conflicts(self) -> bool:
        return any(s.has_blocking_issues for s in self.sheets)

    @property
    def total_new(self) -> int:
        return sum(len(s.new_rows) for s in self.sheets)

    @property
    def total_duplicates(self) -> int:
        return sum(len(s.duplicate_rows) for s in self.sheets)

    def summary_text(self) -> str:
        lines = [f"腾讯文档同步计划（doc_id={self.doc_id}）"]
        for s in self.sheets:
            status = "阻塞" if s.has_blocking_issues else ("待写入" if s.new_rows else "已是最新")
            lines.append(
                f"- {s.target_sheet}: {status} | 远端末行=R{s.remote_last_row} | "
                f"新增={len(s.new_rows)} 重复={len(s.duplicate_rows)} "
                f"冲突={len(s.conflicts)} 历史补录={len(s.backfill_rows)} "
                f"目标区={s.target_range or '-'}"
            )
            if s.history_duplicates:
                lines.append(f"  ⚠ 远端历史存在重复主键: {len(s.history_duplicates)} 个")
            lines.extend(f"  ⚠ {reason}" for reason in s.blockers)
            if s.source_duplicates:
                lines.append(f"  ⚠ 来源文件存在重复主键: {len(s.source_duplicates)} 个")
            if s.conflicts:
                sample = ", ".join(
                    f"{c.key[0]} {c.key[1]}({','.join(c.diff_columns[:4])})"
                    for c in s.conflicts[:3]
                )
                lines.append(f"  ⚠ 历史数值冲突: {sample}")
            if s.backfill_rows:
                sample = ", ".join(f"{r.date_str} {r.time_str}" for r in s.backfill_rows[:3])
                lines.append(f"  ⚠ 早于末行的历史缺失记录（首期不自动补录）: {sample}")
        lines.append(
            f"合计：待新增 {self.total_new} 行，重复跳过 {self.total_duplicates} 行，"
            f"阻塞={'是' if self.has_conflicts else '否'}"
        )
        return "\n".join(lines)


@dataclass
class ProbeSheetReport:
    """Phase 2 单张目标主表的只读探路结果。"""

    target_sheet: str
    found_tab: bool = False
    activated: bool = False
    active_tab_text: str = ""
    last_row_checked: Optional[int] = None
    last_row_values: List[str] = field(default_factory=list)
    last_row_matched: Optional[bool] = None
    target_empty_range: str = ""
    target_empty_values: List[List[str]] = field(default_factory=list)
    target_area_is_empty: Optional[bool] = None
    error: str = ""


@dataclass
class ProbeReport:
    """Phase 2 完整只读探路报告（可序列化为 JSON 供人工审核）。"""

    doc_id: str
    doc_url: str
    logged_in: bool = False
    all_tabs: List[str] = field(default_factory=list)
    exported_xlsx: str = ""
    sheets: List[ProbeSheetReport] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        if not self.logged_in or self.errors or not self.sheets:
            return False
        return all(
            s.found_tab
            and s.activated
            and not s.error
            and (s.last_row_matched is not False)
            and (s.target_area_is_empty is not False)
            for s in self.sheets
        )

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["ok"] = self.ok
        return data
