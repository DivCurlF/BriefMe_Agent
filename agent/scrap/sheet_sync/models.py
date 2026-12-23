from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

Value = str | Decimal | date | None


@dataclass(frozen=True)
class TruckRow:
    # 展开合并格后的本地 A–U；序号只来自云端。
    values: tuple[Value, ...]


@dataclass(frozen=True)
class DayBlock:
    day: date
    rows: tuple[TruckRow, ...]
    first_row: int

    @property
    def last_row(self):
        return self.first_row + len(self.rows) - 1


@dataclass(frozen=True)
class Period:
    start: date
    end: date
    rows: tuple[tuple[Value, ...], ...]  # E–N
    seq: int = 0
    first_row: int = 2
    complete: bool = True

    @property
    def key(self):
        return self.start, self.end


@dataclass(frozen=True)
class Source:
    path: Path
    txt: Path
    text: str
    sha256: str
    txt_sha256: str
    days: tuple[DayBlock, ...]
    period: Period


@dataclass(frozen=True)
class History:
    days: tuple[DayBlock, ...]
    periods: tuple[Period, ...]
    inlet_max: int
    outlet_max: int


@dataclass(frozen=True)
class SyncPlan:
    append_days: tuple[DayBlock, ...] = ()
    append_period: Period | None = None
    errors: tuple[str, ...] = ()

    @property
    def blocked(self):
        return bool(self.errors)


@dataclass(frozen=True)
class Verification:
    sheet: str
    first_row: int
    last_row: int


@dataclass(frozen=True)
class Capture:
    name: str
    path: str
    count: int
    width: int
    height: int
