"""永锋 / 盛隆检判原图 Gradio 拦截的对抗用例（不连网、不启 Gradio）。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.image_download_route import (
    is_ambiguous_multilabel_pack,
    is_binxin_image_download,
    is_binxin_merged_pack,
    is_binxin_multilabel_pack,
    is_dual_plant_image_or_pack_request,
    is_shenglong_image_download,
    is_shenglong_multilabel_pack,
    is_yongfeng_image_download,
    is_yongfeng_dataset_upload,
    is_yongfeng_multilabel_pack,
    mentions_both_plants,
)


def test_direct_routes_deny_negations_queries_and_exclusions():
    for text in (
        "不要上传 2026-09-01 的永锋数据集", "永锋数据集上传成功了吗？",
        "取消上传永锋数据集", "只上传永锋数据集 2026-09-01，不要上传 2026-09-02",
    ):
        assert not is_yongfeng_dataset_upload(text)
    assert not is_yongfeng_image_download("永锋检判原图只下载到本地，不要同步远程")
    assert not is_shenglong_image_download("别下载盛隆检判原图")
    assert not is_binxin_image_download("有没有下载镔鑫球机原图")
    assert is_yongfeng_image_download("帮我下载昨天的永锋检判原图")
    assert not is_yongfeng_dataset_upload("下载并上传永锋数据集")


def test_yongfeng_shortcut_hits_and_does_not_steal_packing_tape():
    assert is_yongfeng_image_download("下载 2026-09-01 的【永锋】检判原图")
    assert is_yongfeng_image_download("下载昨天的永锋智能判级照片")
    assert not is_yongfeng_image_download("下载昨天打包带的异常图片")
    assert not is_yongfeng_image_download("下载永锋打包带异常图片")
    assert not is_yongfeng_image_download("生成 2026-04-01 到 2026-04-07 的烧结矿颗粒度准确率报表")
    assert not is_yongfeng_image_download("下载 2026-09-01 的【盛隆】检判原图")
    assert not is_yongfeng_image_download("下载检判原图")
    assert is_yongfeng_image_download("下载永锋 MINIO图像下载 2026-09-01")
    assert is_yongfeng_image_download("下载永锋 3000网站图像下载 2026-09-01")
    assert not is_shenglong_image_download("下载永锋 MINIO图像下载 2026-09-01")
    assert not is_shenglong_image_download("下载永锋 3000网站图像下载 2026-09-01")


def test_shenglong_keeps_old_intercept():
    assert is_shenglong_image_download("下载 2026-08-01 的【盛隆】检判原图")
    assert is_shenglong_image_download("3000网站图像下载")
    assert is_shenglong_image_download("MINIO图像下载")
    assert is_shenglong_image_download("3000网站图像下载 2026-08-01")
    assert not is_shenglong_image_download("下载 2026-09-01 的【永锋】检判原图")
    assert not is_shenglong_image_download("下载检判原图")
    assert not is_shenglong_image_download("下载 2026-12-01 的【镔鑫】球机图像")


def test_binxin_image_and_pack_intercept():
    assert is_binxin_image_download("下载 2026-12-01 的【镔鑫】球机图像")
    assert is_binxin_image_download("下载 2026-12-01 的【镔鑫】球机原图")
    assert is_binxin_image_download("下载昨天的镔鑫球机图像")
    assert is_binxin_image_download("下载昨天的球机图")
    assert is_binxin_image_download("下载 2026-12-01 的【镔鑫】检判原图")
    assert not is_binxin_image_download("球机是什么？")
    assert not is_binxin_image_download("导出 2026-12-01 到 2026-12-07 的【镔鑫】废钢检判报表并下载错判图片")
    assert not is_binxin_image_download("下载 2026-12-01 的【盛隆】检判原图")
    assert not is_binxin_image_download("下载 2026-09-01 的【永锋】检判原图")
    assert not is_binxin_image_download("下载昨天的用友检判结果图片并生成统计 Excel")
    assert not is_shenglong_image_download("下载 2026-12-01 的【镔鑫】球机图像")
    assert not is_yongfeng_image_download("下载 2026-12-01 的【镔鑫】球机图像")
    bx_old = "确认打包保存目录下已筛完的【镔鑫】废钢多标签分类数据集"
    bx_all = "打包目录下全部已筛好的【镔鑫】多标签与分割包"
    bx_day = "打包 2026-12-09 的已筛【镔鑫】多标签与分割包"
    for bx in (bx_old, bx_all, bx_day):
        assert is_binxin_multilabel_pack(bx)
        assert not is_binxin_merged_pack(bx)
        assert not is_shenglong_multilabel_pack(bx)
        assert not is_yongfeng_multilabel_pack(bx)
        assert not is_binxin_image_download(bx)
        assert not is_ambiguous_multilabel_pack(bx)
    for bx_merge in (
        "合并打包目录下全部已筛好的【镔鑫】多标签与分割包（日期合并、料型不合并）",
        "合并打包 2026-12-10 到 2026-12-12 的已筛【镔鑫】球机图",
        "把所有已筛【镔鑫】图片打包至一个zip",
        "把10、11、12号已筛球机图日期合并打包",
    ):
        assert is_binxin_multilabel_pack(bx_merge)
        assert is_binxin_merged_pack(bx_merge)
        assert not is_shenglong_multilabel_pack(bx_merge)
        assert not is_yongfeng_multilabel_pack(bx_merge)
        assert not is_binxin_image_download(bx_merge)
    assert is_binxin_multilabel_pack("把筛好的球机图打包为多标签数据集")
    assert not is_ambiguous_multilabel_pack("把筛好的球机图打包为多标签数据集")
    assert not is_binxin_multilabel_pack("下载 2026-12-09 的【镔鑫】球机原图并打包")
    assert is_binxin_image_download("下载 2026-12-09 的【镔鑫】球机原图并打包")


def test_multilabel_is_mutually_exclusive():
    yf = "确认打包保存目录下已筛完的【永锋】废钢多标签分类数据集"
    sl = "确认打包保存目录下已筛完的【盛隆】废钢多标签分类数据集"
    assert is_yongfeng_multilabel_pack(yf)
    assert not is_shenglong_multilabel_pack(yf)
    assert is_shenglong_multilabel_pack(sl)
    assert not is_yongfeng_multilabel_pack(sl)
    assert not is_shenglong_multilabel_pack("确认打包多标签")
    assert not is_yongfeng_multilabel_pack("确认打包多标签")
    assert not is_binxin_multilabel_pack("确认打包多标签")
    assert is_ambiguous_multilabel_pack("确认打包多标签")
    assert not is_ambiguous_multilabel_pack(yf)
    assert not is_ambiguous_multilabel_pack(sl)
    assert not is_yongfeng_image_download(yf)
    assert not is_shenglong_image_download(sl)


def test_both_plants_are_refused_by_intercept():
    msg = "下载 2026-09-01 的【永锋】和【盛隆】检判原图"
    assert mentions_both_plants(msg)
    assert not is_yongfeng_image_download(msg)
    assert not is_shenglong_image_download(msg)
    pack = "确认打包【永锋】【盛隆】废钢多标签分类数据集"
    assert not is_yongfeng_multilabel_pack(pack)
    assert not is_shenglong_multilabel_pack(pack)
    shortcut = "下载【永锋】【盛隆】3000网站图像下载"
    assert is_dual_plant_image_or_pack_request(shortcut)
    assert not is_yongfeng_image_download(shortcut)
    assert not is_shenglong_image_download(shortcut)
    minio = "下载【永锋】【盛隆】MINIO图像下载"
    assert is_dual_plant_image_or_pack_request(minio)
    assert not is_yongfeng_image_download(minio)
    assert not is_shenglong_image_download(minio)
    mixed = "下载【镔鑫】【盛隆】球机图像"
    assert is_dual_plant_image_or_pack_request(mixed)
    assert not is_binxin_image_download(mixed)
    assert not is_shenglong_image_download(mixed)


def test_help_quick_prompts_are_not_intercepted_as_dual_plant_download():
    import app as briefme_app
    from agent.yongfeng.scrap_align import is_yongfeng_manual_align

    prompts = briefme_app._quick_prompts()
    for proj, businesses in prompts.items():
        biz_names = list(businesses.keys())
        assert biz_names[-1] == "支持哪些指令", f"{proj} 业务下拉最后一项应为 支持哪些指令"
        for biz, commands in businesses.items():
            if biz != "支持哪些指令":
                assert "支持哪些指令" not in commands, f"{proj}/{biz} 不应重复挂载 支持哪些指令"
            else:
                for name, text in commands.items():
                    assert not is_dual_plant_image_or_pack_request(text), f"{proj}/{biz}/{name}"
                    assert not is_yongfeng_image_download(text), f"{proj}/{biz}/{name}"
                    assert not is_shenglong_image_download(text), f"{proj}/{biz}/{name}"
                    assert not is_binxin_image_download(text), f"{proj}/{biz}/{name}"
                    assert not is_yongfeng_multilabel_pack(text), f"{proj}/{biz}/{name}"
                    assert not is_shenglong_multilabel_pack(text), f"{proj}/{biz}/{name}"
                    assert not is_binxin_multilabel_pack(text), f"{proj}/{biz}/{name}"
                    assert not is_ambiguous_multilabel_pack(text), f"{proj}/{biz}/{name}"
                    assert not is_yongfeng_manual_align(text), f"{proj}/{biz}/{name}"

    # 普通功能咨询即使同时提及永锋和盛隆检判原图也不应误拦
    assert not is_dual_plant_image_or_pack_request("永锋和盛隆检判原图下载怎么用？")
    assert not is_yongfeng_image_download("永锋检判原图下载支持哪些指令？")
    assert not is_yongfeng_manual_align("永锋废钢人工检判对齐怎么用？")


if __name__ == "__main__":
    test_yongfeng_shortcut_hits_and_does_not_steal_packing_tape()
    test_shenglong_keeps_old_intercept()
    test_binxin_image_and_pack_intercept()
    test_multilabel_is_mutually_exclusive()
    test_both_plants_are_refused_by_intercept()
    print("All image download route tests PASSED")
