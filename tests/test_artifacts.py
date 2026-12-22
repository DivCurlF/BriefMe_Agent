from __future__ import annotations

from agent import artifacts


def test_artifact_registration_and_deduplication(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", tmp_path / "history.json")
    output = tmp_path / "output"
    output.mkdir()
    xlsx = output / "report.xlsx"
    pptx = output / "slides.pptx"
    zip_file = output / "images.zip"
    txt = output / "周报.txt"
    xlsx.write_bytes(b"xlsx")
    pptx.write_bytes(b"pptx")
    zip_file.write_bytes(b"zip")
    txt.write_text("weekly", encoding="utf-8")

    run = artifacts.new_run("永锋钢铁", "打包带钢卷", "生成报表", output)
    result = {
        "xlsx_path": str(xlsx),
        "pptx_path": str(pptx),
        "txt_path": str(txt),
        "zip_files": [str(zip_file), str(zip_file)],
    }
    artifacts.register_artifacts_from_result(run, "test_tool", result)
    artifacts.register_artifacts_from_result(run, "test_tool", result)

    assert [item.kind for item in run.artifacts] == ["xlsx", "txt", "pptx", "zip"]
    assert artifacts.artifact_files(run.to_dict()) == [
        str(xlsx),
        str(txt),
        str(pptx),
        str(zip_file),
    ]
    assert artifacts.artifact_files_by_kind(
        run.to_dict(), {"xlsx", "pptx"}
    ) == [str(xlsx), str(pptx)]
    assert artifacts.artifact_files_by_kind(
        run.to_dict(), {"txt"}
    ) == [str(txt)]
    assert artifacts.artifact_files_by_kind(
        run.to_dict(), {"zip"}
    ) == [str(zip_file)]


def test_new_images_are_scanned(tmp_path):
    output = tmp_path / "images"
    day = output / "2026-11-04"
    day.mkdir(parents=True)
    image = day / "truck_01.jpg"
    image.write_bytes(b"jpg")

    run = artifacts.new_run("盛隆钢铁", "检判原图下载", "下载原图", output)
    artifacts.scan_new_artifacts(run, output)

    assert [item.path for item in run.artifacts] == [str(image)]
    assert artifacts.image_items(run.to_dict()) == [(str(image), image.name)]


def test_history_persistence_roundtrip(tmp_path, monkeypatch):
    history_path = tmp_path / "artifact_history.json"
    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", history_path)
    run = artifacts.new_run("镔鑫钢铁", "废钢检判", "每日统计")
    artifacts.finalize_run(run)
    session = {}

    artifacts.commit_run(session, run)
    loaded = artifacts.load_artifact_history()

    assert loaded[0]["run_id"] == run.run_id
    assert session["current_run"]["status"] == "success"
    assert history_path.is_file()


def test_corrupt_history_falls_back_to_empty(tmp_path, monkeypatch):
    history_path = tmp_path / "artifact_history.json"
    history_path.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", history_path)

    assert artifacts.load_artifact_history() == []


def test_reconcile_stale_running_runs_marks_inactive_as_cancelled(tmp_path, monkeypatch):
    history_path = tmp_path / "artifact_history.json"
    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", history_path)
    r_done = artifacts.new_run("镔鑫钢铁", "废钢检判", "已完成任务")
    artifacts.finalize_run(r_done, "success")
    r_dead = artifacts.new_run("永锋钢铁", "打包带钢卷", "进程重启前中断的任务")
    r_live = artifacts.new_run("盛隆钢铁", "废钢检判", "正在执行的任务")
    artifacts.save_artifact_history([r_live.to_dict(), r_dead.to_dict(), r_done.to_dict()])

    reconciled = artifacts.reconcile_stale_running_runs(active_run_ids={r_live.run_id})
    by_id = {item["run_id"]: item for item in reconciled}
    assert by_id[r_live.run_id]["status"] == "running"
    assert by_id[r_dead.run_id]["status"] == "cancelled"
    assert by_id[r_dead.run_id]["finished_at"] is not None
    assert by_id[r_done.run_id]["status"] == "success"

    # 修复结果已落盘，重新读取也不再显示 running
    reloaded = {item["run_id"]: item for item in artifacts.load_artifact_history()}
    assert reloaded[r_dead.run_id]["status"] == "cancelled"


def test_moved_artifacts_retained_with_moved_or_deleted_label(tmp_path, monkeypatch):
    import app

    history_path = tmp_path / "artifact_history.json"
    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", history_path)
    monkeypatch.setattr(app, "reconcile_stale_running_runs", lambda active=None: artifacts.reconcile_stale_running_runs(active))

    out_dir = tmp_path / "dl"
    out_dir.mkdir()
    kept_xlsx = out_dir / "kept_report.xlsx"
    moved_xlsx = out_dir / "moved_report.xlsx"
    moved_img = out_dir / "img_01.jpg"
    kept_xlsx.write_bytes(b"ok")
    moved_xlsx.write_bytes(b"will-move")
    moved_img.write_bytes(b"jpg")

    run = artifacts.new_run("镔鑫钢铁", "废钢检判", "导出料型表", out_dir)
    artifacts.register_artifact(run, kept_xlsx, kind="xlsx", source_tool="test")
    artifacts.register_artifact(run, moved_xlsx, kind="xlsx", source_tool="test")
    artifacts.register_artifact(run, moved_img, kind="image", source_tool="test")
    artifacts.finalize_run(run, "success")
    session = {}
    artifacts.commit_run(session, run)

    # 模拟用户将文件剪切移走
    moved_xlsx.unlink()
    moved_img.unlink()

    run_dict = session["current_run"]
    assert artifacts.artifact_files_by_kind(run_dict, {"xlsx"}) == [str(kept_xlsx)]
    assert artifacts.artifact_files_by_kind(run_dict, {"xlsx"}, include_missing=True) == [
        str(kept_xlsx),
        str(moved_xlsx),
    ]

    history_html = app._task_history_html(session)
    assert "kept_report.xlsx" in history_html
    assert "定位文件" in history_html
    assert "moved_report.xlsx" in history_html
    assert "已移走或删除" in history_html
    assert "1 张图片（已移走或删除）" in history_html

    doc_html = app._artifact_history_html(
        run_dict,
        [str(kept_xlsx), str(moved_xlsx)],
        title="最近生成的报表 / PPT",
        empty_text="空",
        status_label="已生成",
    )
    assert "kept_report.xlsx" in doc_html
    assert "moved_report.xlsx" in doc_html
    assert "已移走或删除" in doc_html


def test_stream_content_and_chat_head_running_states():
    import app

    header = "📥 正在下载【镔鑫】球机原图（2026-12-06）"
    progress = [f"2026-12-06 [{i}/60] 苏G{i:04d}: 新下 10 张，跳过 0 张" for i in range(1, 61)]

    live_fast = app._render_stream_content(
        header,
        progress,
        max_tail=50,
        running=True,
        action_label="正在下载【镔鑫】球机原图并自动打包",
        elapsed=84.2,
        idle_elapsed=5.0,
    )
    assert live_fast.startswith(header)
    assert "已折叠更早的 10 条进度记录" in live_fast
    assert "⏳ **正在下载【镔鑫】球机原图并自动打包…** 已用时 1 分 24 秒 · 距上次更新 5 秒" in live_fast
    assert "仍在执行中" not in live_fast

    live_slow = app._render_stream_content(
        header,
        progress,
        max_tail=50,
        running=True,
        action_label="正在下载【镔鑫】球机原图并自动打包",
        elapsed=125.0,
        idle_elapsed=26.0,
        slow_hint="当前车次下载或打包耗时较长，仍在执行中，请稍候…",
    )
    assert "当前车次下载或打包耗时较长，仍在执行中，请稍候…" in live_slow

    done_text = app._render_stream_content(
        header,
        progress,
        max_tail=50,
        running=False,
        final_block="✅ 下载与初步分割打包完成",
    )
    assert done_text.startswith(header)
    assert "✅ 下载与初步分割打包完成" in done_text
    assert "⏳" not in done_text

    idle_head = app._chat_head_html(running=False, run_id="r1")
    assert 'data-chat-running="false"' in idle_head
    assert "chat-running-pill" not in idle_head

    running_head = app._chat_head_html(running=True, elapsed=84.0, run_id="r1")
    assert 'data-chat-running="true"' in running_head
    assert "运行中 · 01:24" in running_head
