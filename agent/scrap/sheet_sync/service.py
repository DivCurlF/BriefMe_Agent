"""镔鑫双表联合预检、追加、验收和周报。默认只读。"""
from dataclasses import asdict
from datetime import date
import json
from pathlib import Path

from agent.tencent_docs import ensure_row_capacity, open_tencent_docs_page, session
from agent.yongfeng.sheet_sync import speed
from . import capture, config, html_writer, reader, verify
from .checkpoint import Checkpoint
from .config import INLET_SHEET, LOCAL_TO_REMOTE, OUTLET_SHEET
from .plan import build_plan
from .source import DAILY, as_day, number, read_source


def _capacity(page, sheet, end, maximum, audit):
    if end <= maximum:
        return

    def before_expand(bottom, step):
        # 下一批开始前，上一批物理行数已通过回读。
        if bottom > maximum:
            audit.confirmed()
        audit.pending("expand", sheet, bottom + 1, bottom + step)

    speed.progress(f"正在自动扩展{sheet}行数…", stage="扩容")
    ensure_row_capacity(
        page, sheet, end, expected_max=maximum, reserve_rows=0,
        probe_col="C" if sheet == INLET_SHEET else "E", grid=reader.grid,
        before_expand=before_expand,
    )
    audit.confirmed()


def _paste(page, sheet, first, last, payload, audit):
    grid = reader.grid
    grid.activate(page, sheet)
    reader.require_blank(page, sheet, first, last)
    col = "C" if sheet == INLET_SHEET else "E"
    grid.formula_bar(page, f"{col}{first-1}", required=True)
    grid.require_active(page, sheet)
    audit.pending("paste", sheet, first, last)
    grid.paste_html(page, f"A{first}", *payload, expected_sheet=sheet)


def _apply(page, history, plan, audit, verified):
    days, period = plan.append_days, plan.append_period
    if days:
        _capacity(page, INLET_SHEET, days[-1].last_row, history.inlet_max, audit)
    if period:
        _capacity(page, OUTLET_SHEET, period.first_row + 8, history.outlet_max, audit)
    previous = history.days[-1].rows[-1].values[0]
    if days:
        count = sum(len(day.rows) for day in days)
        speed.progress(f"正在写入{INLET_SHEET}（共 {count} 车）并回读验收…", stage="明细")
    for batch in html_writer.batches(days):
        _paste(page, INLET_SHEET, batch[0].first_row, batch[-1].last_row,
               html_writer.build_inlet(batch), audit)
        result = verify.verify_inlet(page, batch, previous)
        verified.append(asdict(result))
        previous += result.last_row - result.first_row + 1
        audit.confirmed()
    if period:
        speed.progress(f"正在写入{OUTLET_SHEET}（第 {period.seq} 期，9 行）并回读验收…", stage="周期")
        _paste(page, OUTLET_SHEET, period.first_row, period.first_row + 8,
               html_writer.build_outlet(period), audit)
        verified.append(asdict(verify.verify_outlet(page, period)))
    audit.confirmed(final=True)


def run_on_page(page, source, *, apply=False, probe_only=False):
    reader.check_document(page)
    history = reader.read_history(page, source.period.start if source else date.max)
    tail = history.periods[-1]
    report = dict(doc_id=config.DOC_ID, inlet_last=history.days[-1].last_row,
                  inlet_max=history.inlet_max, outlet_last=tail.first_row + 8,
                  outlet_max=history.outlet_max, last_period=tail.key, last_seq=tail.seq,
                  verified=[])
    if probe_only:
        return dict(report, status="probed")
    plan = build_plan(source, history)
    added = sum(len(d.rows) for d in plan.append_days)
    period = plan.append_period or next((p for p in history.periods if p.key == source.period.key), None)
    report.update(sha256=source.sha256, txt_sha256=source.txt_sha256,
                  start_date=source.period.start.isoformat(), end_date=source.period.end.isoformat(),
                  period_seq=period.seq if period else None, append_rows=added,
                  skipped_rows=sum(len(d.rows) for d in source.days) - added if not plan.blocked else 0,
                  append_seq=plan.append_period.seq if plan.append_period else None)
    if plan.blocked:
        return dict(report, status="blocked", errors=plan.errors)
    if not apply:
        return dict(report, status="preview")
    changed = bool(plan.append_days or plan.append_period)
    try:
        root = config.sync_root()
        Checkpoint.check_previous(root)
        if changed:
            audit = Checkpoint(root, source, history, plan)
            report["audit"] = str(audit.path)
            _apply(page, history, plan, audit, report["verified"])
    except Exception as exc:
        return dict(report, status="needs_review", errors=[str(exc)])
    report["status"] = "verified" if changed else "unchanged"
    speed.progress("双表数据与隐藏列验收通过，准备截取周报高清图片…", stage="验收")
    try:
        report["weekly_report"] = capture.weekly_report(page, source, history.days + plan.append_days)
        if errors := report["weekly_report"].get("capture_errors"):
            report["capture_error"] = "；".join(errors)
    except capture.CloudDataDivergenceError as exc:
        report.update(status="needs_review", errors=[str(exc)])
    except Exception as exc:
        report["capture_error"] = str(exc)
        report["weekly_report"] = {"text": source.text, "captures": []}
    return report


def _expected_rows(snapshot, sheet, first, last):
    """从操作前快照恢复写入值和合并高度，不依赖可能已变化的本地 Excel。"""
    plan = snapshot["plan"]
    if sheet == INLET_SHEET:
        days = plan["append_days"]
        seq = int(snapshot["history"]["days"][-1]["rows"][-1]["values"][0])
        for day in days:
            rows = day["rows"]
            for offset, row in enumerate(rows):
                seq += 1
                index = day["first_row"] + offset
                if first <= index <= last:
                    values = [seq, *row["values"][1:]]
                    yield index, values, {col: len(rows) for col in DAILY}
    else:
        period = plan["append_period"]
        for i, row in enumerate(period["rows"]):
            values = [period["seq"], "用友" if i == 8 else "赛迪", period["start"], period["end"], *row]
            yield period["first_row"] + i, values, {0: 9, 1: 8 if i < 8 else 1, 2: 9, 3: 9}


def _review_operation(page, snapshot, op):
    sheet, first, last = op["sheet"], op["first"], op["last"]
    if sheet not in config.EXPECTED_TABS or not 1 <= first <= last:
        raise ValueError("操作表名或范围无效")
    inlet = sheet == INLET_SHEET
    if op["action"] == "expand":
        maximum = reader.detect_max_physical_row(page, sheet, last, probe_col="C" if inlet else "E",
                                                 grid=reader.grid)
        if maximum < first - 1:
            return "内容冲突"
        if maximum == first - 1:
            return "尚未写入"
        return "已写入且一致" if maximum >= last else "部分写入"
    if op["action"] != "paste":
        raise ValueError("未知操作")
    expected = list(_expected_rows(snapshot, sheet, first, last))
    if [r[0] for r in expected] != list(range(first, last + 1)):
        raise ValueError("操作范围与快照不符")
    reader.grid.activate(page, sheet)
    rows = reader.read_range(page, sheet, first, last).cells
    if len(rows) != len(expected):
        raise ValueError("回读行数不符")
    if all(c.empty and c.height == c.width == 1 for row in rows for c in row):
        return "尚未写入"
    columns = LOCAL_TO_REMOTE if inlet else range(14)
    dates = (1,) if inlet else (2, 3)
    texts = (2, 3, 4, 6, 9) if inlet else (1, 4)
    partial = False
    for row, (_, values, spans) in zip(rows, expected):
        for i, col in enumerate(columns):
            cell, value = row[col], values[i]
            if cell.empty:
                partial |= value not in (None, "")
                continue
            if cell.formula != ("=R[-1]C[0]+1" if inlet and i == 0 else ""):
                return "内容冲突"
            normalize = as_day if i in dates else str if i in texts or value == "N/A" else number
            try:
                if normalize(cell.value) != normalize(value):
                    return "内容冲突"
            except ValueError:
                return "内容冲突"
            if cell.width != 1 or cell.height != spans.get(i, 1):
                partial = True
    return "部分写入" if partial else "已写入且一致"


def review_pending():
    """只读核对，绝不确认、归档或重放操作。"""
    root = config.sync_root()
    path = root / "audit.json"
    report = dict(status="clean", audit=str(path), snapshot=None, operations=[])
    if not path.exists():
        return report
    audit = json.loads(path.read_text(encoding="utf-8"))
    report["snapshot"] = audit.get("snapshot")
    if audit.get("status") == "verified":
        return report
    report["status"] = "needs_review"
    ops = audit.get("operations") or []
    snapshot_path = Path(audit.get("snapshot") or "").resolve()
    try:
        if snapshot_path.parent != (root / "snapshots").resolve() or snapshot_path.suffix != ".json":
            raise ValueError("快照路径无效")
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        if any(snapshot.get(k) != audit.get(k) for k in ("sha256", "txt_sha256")):
            raise ValueError("快照与审计记录不匹配")
    except (OSError, ValueError) as exc:
        report["errors"] = [str(exc)]
        report["operations"] = [dict(op, classification="无法确认") for op in ops]
        return report

    def inspect(page):
        reader.check_document(page)
        for op in ops:
            try:
                result = dict(op, classification=_review_operation(page, snapshot, op))
            except Exception as exc:
                result = dict(op, classification="无法确认", error=str(exc))
            report["operations"].append(result)
        return report

    doc_id = config.validate_doc_url(config.DOC_URL)
    return session.execute(open_tencent_docs_page, inspect,
                           target=(doc_id, config.DOC_URL, config.validate_doc_url))


def sync(source=None, txt=None, *, apply=False, probe_only=False,
         expected_sha256=None, expected_txt_sha256=None):
    doc_id = config.validate_doc_url(config.DOC_URL)
    if apply and probe_only:
        raise ValueError("探测模式禁止写入")
    if source is None and (not probe_only or txt):
        raise ValueError("缺少 Excel 来源")
    parsed = read_source(source, txt) if source else None
    if parsed is not None:
        if expected_sha256 and parsed.sha256 != expected_sha256:
            raise ValueError("本地统计表文件已发生变化，请重新生成后再上传")
        if expected_txt_sha256 and parsed.txt_sha256 != expected_txt_sha256:
            raise ValueError("本地周报文件已发生变化，请重新生成后再上传")
    speed.progress("正在连接腾讯文档并核对两张工作表历史数据…", stage="检查")
    return session.execute(
        open_tencent_docs_page,
        lambda page: run_on_page(page, parsed, apply=apply, probe_only=probe_only),
        target=(doc_id, config.DOC_URL, config.validate_doc_url),
    )
