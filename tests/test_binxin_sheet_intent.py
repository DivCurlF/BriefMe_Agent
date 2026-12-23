"""镔鑫废钢报表只按本轮原文授权。所有数据均来自本地样本。"""
from datetime import date
from unittest.mock import Mock

import pytest

from agent import core, image_download_route as routes
from agent.intent_policy import (
    action_guard, requested_binxin_scrap_upload, requested_scrap_error_images,
    requested_yongfeng_sinter_sync_console,
)
from agent.scrap.sheet_sync import config

PROMPT = "生成并上传 2026-12-26 到 2027-01-01 的【镔鑫】废钢检判统计表+周报"
LOCAL = PROMPT.replace("并上传", "")


@pytest.mark.parametrize("cue", [
    "并上传", "上传", "并同步", "同步到腾讯文档", "同步腾讯文档", "同步测试表", "同步到测试表",
    "同步正式表", "同步到正式表", "同步表格", "同步在线表", "同步到腾讯文档测试表",
])
def test_upload_cues(cue):
    assert requested_binxin_scrap_upload(LOCAL + "，" + cue)


@pytest.mark.parametrize("text", [
    "", LOCAL, "只上传 INLET", "不上传 outlet", "上传成功了吗", "取消上传", "查询腾讯文档同步状态",
    PROMPT + "，只下载", PROMPT + "，仅下载", PROMPT + "，只要本地", PROMPT + "，只导出本地",
    PROMPT + "，改成只上传 inlet", PROMPT + "，不上传outlet",
    LOCAL + "，上传前先让我确认", LOCAL + "，确认后再上传", LOCAL + "，等我确认再上传", LOCAL + "，上传暂缓",
    LOCAL + "，只上传明细", LOCAL + "，只上传周期表", LOCAL + "，仅上传10月份统计表格", LOCAL + "，只上传周报文案",
    LOCAL + "，上传到群里", LOCAL + "，仅上传到网盘", LOCAL + "，上传到飞书",
    "生成镔鑫废钢检判统计表和永锋烧结报表，只上传永锋报表",
    *[LOCAL + "，" + word + "自动同步到腾讯文档" for word in
      ("不要", "不用", "不需要", "无需", "暂不", "别", "不", "仅下载", "只下载", "只生成", "只要本地")],
    *[LOCAL + "并上传，" + word for word in ("不要", "不用", "不需要", "无需", "取消", "停止", "跳过")],
])
def test_local_only(text):
    assert not requested_binxin_scrap_upload(text)


@pytest.mark.parametrize("text", [
    LOCAL + "，不要上传", "导出镔鑫统计表，不上传", "生成周报，只下载", "生成周报，只下载不上传",
    "生成废钢统计表，不要自动同步到腾讯文档", "出表，导出报告，仅下载",
])
def test_local_generation_does_not_authorize_other_tools(text):
    for tool in ("", "scrap_inlet_outlet", "yongfeng_export_accuracy_report", "yongfeng_export_report"):
        assert action_guard(text, tool) is None
    assert action_guard(text, "upload_yongfeng_datasets")
    assert not requested_binxin_scrap_upload(text)


@pytest.mark.parametrize("text", ["不要上传", "取消上传", "上传成功了吗", "不上传", "别同步"])
def test_pure_denial_or_status(text):
    for tool in ("", "scrap_inlet_outlet", "upload_yongfeng_datasets"):
        assert action_guard(text, tool)


def test_console_scope():
    for word in ("镔鑫", "废钢"):
        assert not requested_yongfeng_sinter_sync_console(word + "腾讯文档同步状态")
    assert requested_yongfeng_sinter_sync_console("永锋烧结矿腾讯文档同步状态")


def test_shortcut_crosses_year_without_download_or_pack():
    from app import _quick_prompts

    text = _quick_prompts(date(2027, 1, 2))["镔鑫钢铁"]["废钢检判"]["近 7 天废钢检判统计表+周报"]
    assert text == PROMPT and requested_binxin_scrap_upload(text)
    assert action_guard(text, "scrap_inlet_outlet") is None
    assert not requested_scrap_error_images(text)
    for route in (routes.is_binxin_image_download, routes.is_binxin_multilabel_pack, routes.is_binxin_merged_pack,
                  routes.is_dual_plant_image_or_pack_request, routes.is_ambiguous_multilabel_pack,
                  routes.is_yongfeng_dataset_upload, routes.is_yongfeng_image_download,
                  routes.is_yongfeng_multilabel_pack, routes.is_shenglong_image_download,
                  routes.is_shenglong_multilabel_pack):
        assert not route(text)


def test_tool_note(monkeypatch):
    note = core.SteelCoilAgent._attach_binxin_scrap_upload_note
    original = {"summary_text": "周报已保存"}
    result = note(original, PROMPT)
    assert result["tencent_docs_auto_upload"] is True
    assert "回复后自动上传" in result["summary_text"] and "自动截取周报高清图片" in result["summary_text"]
    assert "上传成功" not in result["summary_text"]
    assert not note(original, LOCAL)["tencent_docs_auto_upload"]
    assert "仅保存本地" in note(original, LOCAL)["summary_text"]
    blocked = note(dict(original, upload_blocked_reason="用友部分日期取数失败"), PROMPT)
    assert not blocked["tencent_docs_auto_upload"]
    assert "暂停自动上传" in blocked["summary_text"] and "取数失败" in blocked["summary_text"]
    monkeypatch.setattr(config, "DOC_ID", "")
    missing = note(original, PROMPT)
    assert not missing["tencent_docs_auto_upload"]
    assert "BINXIN_SCRAP_SHEET_ID" in missing["summary_text"] and "重启" in missing["summary_text"]
    assert original == {"summary_text": "周报已保存"}


@pytest.mark.parametrize("mode", ["failed_day", "exception", "unmatched", "mismatch"])
def test_grade_fetch_blocks_only_on_explicit_failure(monkeypatch, tmp_path, mode):
    from agent.scrap import client, inlet_outlet, weekly_txt
    from agent.yongyou import grade_lookup as lookup

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core.credential_store, "get_effective", lambda _: Mock(username="u", password="p"))
    day = "2026-12-26"
    row = inlet_outlet.SourceTruck(day, "A", man_type="重废", man_kg=100)
    fake = Mock()
    fake.build_range_stats.return_value = [Mock(trucks=[row])]
    monkeypatch.setattr(client, "ScrapClient", Mock(return_value=fake))
    monkeypatch.setattr(inlet_outlet, "source_from_truck", lambda truck: truck)
    monkeypatch.setattr(inlet_outlet, "write_workbook", lambda built, path: path)
    monkeypatch.setattr(weekly_txt, "write_weekly_txt", Mock())

    def collect(*args, failed_days):
        if mode == "exception":
            raise RuntimeError("取数失败")
        if mode == "failed_day":
            failed_days.append(day)
        return [lookup.YongyouHit("A" if mode == "mismatch" else "B", day, "重废", 80, 90, 200)]

    monkeypatch.setattr(lookup, "collect_grade_hits", collect)
    agent = object.__new__(core.SteelCoilAgent)
    result = agent._execute_tool_by_name("scrap_inlet_outlet", {"start_date": day, "end_date": "2027-01-01"},
                                         user_message=PROMPT)
    assert result["start_date"] == day and result["end_date"] == "2027-01-01"
    assert result["xlsx_path"] and result["txt_path"]
    blocked = mode in ("exception", "failed_day")
    assert bool(result.get("upload_blocked_reason")) == blocked
    assert result["tencent_docs_auto_upload"] == (not blocked)


def test_core_atomic_generation_binds_exact_hashes_to_artifacts(monkeypatch, tmp_path):
    from hashlib import sha256
    from agent import artifacts
    from agent.scrap import client, inlet_outlet
    from agent.yongyou import grade_lookup as lookup

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core.credential_store, "get_effective", lambda _: Mock(username="u", password="p"))
    day = "2026-12-26"
    row = inlet_outlet.SourceTruck(day, "苏A12345", 2, "重废", 100, "重废", 95, 100, 105)
    fake = Mock()
    fake.build_range_stats.return_value = [Mock(trucks=[row])]
    monkeypatch.setattr(client, "ScrapClient", Mock(return_value=fake))
    monkeypatch.setattr(inlet_outlet, "source_from_truck", lambda truck: truck)
    monkeypatch.setattr(lookup, "collect_grade_hits", lambda *a, **kw: [])
    agent = object.__new__(core.SteelCoilAgent)
    result = agent._execute_tool_by_name("scrap_inlet_outlet", {"start_date": day, "end_date": day},
                                         user_message=PROMPT)
    xlsx = tmp_path / result["xlsx_path"]
    txt = tmp_path / result["txt_path"]
    assert result["xlsx_sha256"] == sha256(xlsx.read_bytes()).hexdigest()
    assert result["txt_sha256"] == sha256(txt.read_bytes()).hexdigest()
    run = artifacts.new_run("镔鑫钢铁", "废钢检判", PROMPT)
    artifacts.register_artifacts_from_result(run, "scrap_inlet_outlet", result)
    by_kind = {a.kind: a.metadata.get("sha256") for a in run.artifacts}
    assert by_kind == {"xlsx": result["xlsx_sha256"], "txt": result["txt_sha256"]}
