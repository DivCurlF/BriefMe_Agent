from datetime import date, timedelta

from app import _quick_prompt_catalog, _quick_prompts
from agent.core import _normalize_yongfeng_accuracy_args
from agent.image_download_route import (
    is_ambiguous_multilabel_pack,
    is_binxin_image_download,
    is_binxin_merged_pack,
    is_binxin_multilabel_pack,
    is_dual_plant_image_or_pack_request,
    is_shenglong_image_download,
    is_shenglong_multilabel_pack,
    is_yongfeng_dataset_upload,
    is_yongfeng_image_download,
    is_yongfeng_multilabel_pack,
)
from agent.yongfeng.scrap_align import is_yongfeng_manual_align


def test_quick_prompt_week_ranges_use_seven_complete_days():
    current_day = date(2026, 11, 13)
    expected_start = "2026-11-06"
    expected_end = "2026-11-12"
    expected_prev_start = "2026-10-30"
    expected_prev_end = "2026-11-05"

    prompts = _quick_prompts(current_day)
    catalog = _quick_prompt_catalog(current_day)

    # 每条快捷指令都必须配有非空中文「说明」提示，且不含过期硬编码示例年份日期
    for proj, businesses in catalog.items():
        for biz, commands in businesses.items():
            for cmd, (text, hint) in commands.items():
                assert text.strip(), f"{proj}/{biz}/{cmd} 待发送内容为空"
                assert hint.strip(), f"{proj}/{biz}/{cmd} 缺少说明提示"
                for stale in ("2026-04-14", "2026-08-01", "2026-09-01"):
                    assert stale not in text, f"{proj}/{biz}/{cmd} 不应包含写死的旧日期 {stale}"

    binxin = prompts["镔鑫钢铁"]["废钢检判"]
    assert expected_start in binxin["近 7 天报表 + 错判图"]
    assert expected_end in binxin["近 7 天报表 + 错判图"]
    assert expected_start in binxin["近 7 天 PPT 汇报页"]
    assert expected_end in binxin["近 7 天 PPT 汇报页"]
    assert expected_start in binxin["近 7 天各料型统计+汇报"]
    assert expected_end in binxin["近 7 天各料型统计+汇报"]
    assert expected_start in binxin["近 7 天废钢检判统计表+周报"]
    assert expected_end in binxin["近 7 天废钢检判统计表+周报"]
    weekly = binxin["近 7 天废钢检判统计表+周报"]
    assert weekly.startswith("生成并上传 ")
    assert "并上传" in catalog["镔鑫钢铁"]["废钢检判"]["近 7 天废钢检判统计表+周报"][1]
    for route in (is_binxin_image_download, is_binxin_multilabel_pack, is_binxin_merged_pack,
                  is_shenglong_image_download, is_shenglong_multilabel_pack, is_yongfeng_dataset_upload,
                  is_yongfeng_image_download, is_yongfeng_multilabel_pack):
        assert not route(weekly), route.__name__

    ballcam = prompts["镔鑫钢铁"]["球机图像下载"]
    assert list(ballcam.keys()) == [
        "下载球机原图（昨日 / 指定日期）",
        "下载球机原图（近 7 天 / 日期区间）",
        "按天分别打包（全部日期）",
        "按天分别打包（指定日期）",
        "跨天合并打包（合为一套包·重废合并）",
    ]
    assert expected_end in ballcam["下载球机原图（昨日 / 指定日期）"]
    assert expected_start in ballcam["下载球机原图（近 7 天 / 日期区间）"]
    assert expected_end in ballcam["下载球机原图（近 7 天 / 日期区间）"]
    assert expected_end in ballcam["按天分别打包（指定日期）"]
    assert "合并" in ballcam["跨天合并打包（合为一套包·重废合并）"]
    assert "重废" in ballcam["跨天合并打包（合为一套包·重废合并）"]

    # 永锋：精简合并后的下载与上传指令、以及表述清晰化后的扣杂准确率核对
    yf_orig = prompts["永锋钢铁"]["检判原图下载与上传"]
    assert list(yf_orig.keys()) == [
        "下载原图（昨日 / 指定日期）",
        "下载原图（近 7 天 / 日期区间）",
        "上传数据集到金睛平台",
    ]
    assert expected_end in yf_orig["下载原图（昨日 / 指定日期）"]
    assert expected_start in yf_orig["下载原图（近 7 天 / 日期区间）"]
    assert expected_end in yf_orig["上传数据集到金睛平台"]

    yf_align = prompts["永锋钢铁"]["废钢扣杂准确率核对"]
    assert list(yf_align.keys()) == ["核对人工表并生成扣杂准确率表"]

    yongfeng = prompts["永锋钢铁"]["烧结矿颗粒度"]["区间（7天）准确率报表"]
    yongfeng_hint = catalog["永锋钢铁"]["烧结矿颗粒度"]["区间（7天）准确率报表"][1]
    assert yongfeng.startswith("生成并上传 ")
    assert expected_start in yongfeng
    assert expected_end in yongfeng
    assert "2026-04-01" not in yongfeng
    assert "并上传" in yongfeng_hint
    assert not is_yongfeng_dataset_upload(yongfeng)
    assert not is_yongfeng_image_download(yongfeng)
    assert not is_yongfeng_dataset_upload(yongfeng.replace("烧结矿", "永锋烧结矿"))
    assert not is_yongfeng_image_download(yongfeng.replace("烧结矿", "永锋烧结矿"))

    # 盛隆：精简原图与清晰化主表口径
    sl_orig = prompts["盛隆钢铁"]["检判原图下载"]
    assert list(sl_orig.keys()) == [
        "下载原图（昨日 / 指定日期）",
        "下载原图（近 7 天 / 日期区间）",
        "筛图后打包多标签（全部日期）",
        "筛图后打包多标签（指定日期）",
    ]
    sl_scrap = prompts["盛隆钢铁"]["废钢检判"]
    assert expected_prev_start in sl_scrap["多周期累积主表（常规口径）"]
    assert expected_prev_end in sl_scrap["多周期累积主表（常规口径）"]
    assert expected_start in sl_scrap["多周期累积主表（常规口径）"]
    assert expected_end in sl_scrap["多周期累积主表（常规口径）"]
    assert "重废1/2/3归一化" in sl_scrap["多周期累积主表（重废1/2/3归一化口径）"]

    start = date.fromisoformat(expected_start)
    end = date.fromisoformat(expected_end)
    assert (end - start).days + 1 == 7
    assert end == current_day - timedelta(days=1)


def test_all_quick_prompts_hit_exact_expected_route():
    prompts = _quick_prompts(date(2026, 11, 13))

    # 永锋检判原图下载与上传
    yf_orig = prompts["永锋钢铁"]["检判原图下载与上传"]
    assert is_yongfeng_image_download(yf_orig["下载原图（昨日 / 指定日期）"])
    assert is_yongfeng_image_download(yf_orig["下载原图（近 7 天 / 日期区间）"])
    assert is_yongfeng_dataset_upload(yf_orig["上传数据集到金睛平台"])
    assert not is_yongfeng_image_download(yf_orig["上传数据集到金睛平台"])

    # 永锋废钢扣杂准确率核对
    yf_align_msg = prompts["永锋钢铁"]["废钢扣杂准确率核对"]["核对人工表并生成扣杂准确率表"]
    assert is_yongfeng_manual_align(yf_align_msg)
    assert not is_yongfeng_image_download(yf_align_msg)

    # 镔鑫球机下载与三种打包严格区分（按天分别打包绝不误入合并打包）
    bx = prompts["镔鑫钢铁"]["球机图像下载"]
    assert is_binxin_image_download(bx["下载球机原图（昨日 / 指定日期）"])
    assert is_binxin_image_download(bx["下载球机原图（近 7 天 / 日期区间）"])
    for per_day in (bx["按天分别打包（全部日期）"], bx["按天分别打包（指定日期）"]):
        assert is_binxin_multilabel_pack(per_day)
        assert not is_binxin_merged_pack(per_day)
        assert not is_binxin_image_download(per_day)
    merged = bx["跨天合并打包（合为一套包·重废合并）"]
    assert is_binxin_multilabel_pack(merged)
    assert is_binxin_merged_pack(merged)
    assert not is_binxin_image_download(merged)

    # 盛隆原图下载与筛图后打包
    sl = prompts["盛隆钢铁"]["检判原图下载"]
    assert is_shenglong_image_download(sl["下载原图（昨日 / 指定日期）"])
    assert is_shenglong_image_download(sl["下载原图（近 7 天 / 日期区间）"])
    assert is_shenglong_multilabel_pack(sl["筛图后打包多标签（全部日期）"])
    assert is_shenglong_multilabel_pack(sl["筛图后打包多标签（指定日期）"])
    assert not is_shenglong_image_download(sl["筛图后打包多标签（全部日期）"])

    # 任何快捷指令都不能触发多厂冲突或模糊打包反问
    for proj, businesses in prompts.items():
        for biz, commands in businesses.items():
            for cmd, text in commands.items():
                assert not is_dual_plant_image_or_pack_request(text), f"{proj}/{biz}/{cmd}"
                assert not is_ambiguous_multilabel_pack(text), f"{proj}/{biz}/{cmd}"
                assert not is_yongfeng_multilabel_pack(text), f"{proj}/{biz}/{cmd}"


def test_yongfeng_recent_range_is_enforced_when_message_has_no_explicit_date():
    current_day = date(2026, 11, 13)
    normalized = _normalize_yongfeng_accuracy_args(
        {
            "start_time": "2026-04-01 00:00:00",
            "end_time": "2026-04-07 23:59:59",
        },
        "生成永锋烧结矿指定区间准确率报表",
        current_day=current_day,
    )

    assert normalized["start_time"] == "2026-11-06 00:00:00"
    assert normalized["end_time"] == "2026-11-12 23:59:59"


def test_yongfeng_explicit_dates_are_not_overridden():
    args = {
        "start_time": "2026-04-01 00:00:00",
        "end_time": "2026-04-07 23:59:59",
    }
    normalized = _normalize_yongfeng_accuracy_args(
        args,
        "生成 2026-04-01 到 2026-04-07 的永锋烧结矿指定区间准确率报表",
        current_day=date(2026, 11, 13),
    )

    assert normalized == args
