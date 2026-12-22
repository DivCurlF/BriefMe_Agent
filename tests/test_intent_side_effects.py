from agent.intent_policy import (
    action_guard,
    requested_scrap_error_images,
    requested_yongfeng_sinter_upload,
    resolve_scrap_download_images,
)


def test_action_guard_distinguishes_exclusions_from_denials():
    for text in ("不要上传", "别下载", "上传成功了吗", "有没有下载", "取消上传"):
        assert "未执行" in action_guard(text)
    for text in ("只上传 2026-09-01，不要上传 2026-09-02", "只下载到本地，不要同步远程"):
        assert "请明确" in action_guard(text)
    for text in ("下载近7天，不含今天", "下载并上传永锋数据集", "帮我下载昨天的永锋检判原图"):
        assert action_guard(text) is None
    text = "导出镔鑫报表，不要下载错判图"
    assert action_guard(text) is None
    assert action_guard(text, "scrap_export_report") is None
    assert action_guard(text, "download_abnormal_images")
    assert not resolve_scrap_download_images(text, True)
    assert action_guard("按天分别打包目录下全部已筛好的【镔鑫】多标签与分割包") is None


def test_report_only_does_not_download_error_images():
    message = "导出 2026-10-26 到 2026-11-02 的【镔鑫】废钢检判报表"

    assert requested_scrap_error_images(message) is False
    assert resolve_scrap_download_images(message, True) is False


def test_explicit_error_images_enables_download_even_if_model_omits_it():
    message = (
        "导出 2026-10-26 到 2026-11-02 的【镔鑫】废钢检判报表并下载错判图"
    )

    assert requested_scrap_error_images(message) is True
    assert resolve_scrap_download_images(message, None) is True


def test_negative_image_instruction_overrides_image_keyword():
    message = "导出【镔鑫】废钢检判报表，报表不需要错判图"

    assert requested_scrap_error_images(message) is False
    assert resolve_scrap_download_images(message, True) is False


def test_report_and_error_images_enables_download():
    message = "导出【镔鑫】废钢检判报表和错判图"

    assert requested_scrap_error_images(message) is True


def test_fallback_uses_explicit_tool_argument_without_user_message():
    assert resolve_scrap_download_images("", True) is True
    assert resolve_scrap_download_images("", False) is False
    assert resolve_scrap_download_images("", None) is False


def test_yongfeng_sinter_upload_rule_and_guard():
    with_upload = "生成并上传 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表"
    without_upload = "生成 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表"
    yesterday = "生成 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表"
    negated = "生成 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表，不要上传"
    only_dl = "生成 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表，只下载不上传"

    assert requested_yongfeng_sinter_upload(with_upload) is True
    assert requested_yongfeng_sinter_upload(without_upload) is False
    assert requested_yongfeng_sinter_upload(yesterday) is False
    assert requested_yongfeng_sinter_upload(negated) is False
    assert requested_yongfeng_sinter_upload(only_dl) is False

    assert action_guard(with_upload) is None
    assert action_guard(without_upload) is None
    assert action_guard(negated) is None
    assert action_guard(negated, "yongfeng_export_accuracy_report") is None
    assert action_guard(negated, "upload_yongfeng_datasets") is not None
    assert action_guard(only_dl, "yongfeng_export_accuracy_report") is None
    assert "未执行" in action_guard("不要上传")
