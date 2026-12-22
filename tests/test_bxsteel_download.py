"""镔鑫球机原图命名 / 打包 / 续传 单测。"""
from __future__ import annotations

import sys
import zipfile
from datetime import date as date_cls
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.bxsteel.config import BXSTEEL_SUBDIR_NAME
from agent.bxsteel.downloader import (
    _unique_truck_dir,
    download_truck_images,
    iter_download_images,
    parse_requested_dates,
    resolve_bxsteel_download_dir,
)
from agent.bxsteel.detail_fetcher import TruckDetail
from agent.bxsteel.naming import (
    build_filename,
    build_truck_folder_name,
    classify_pack_group,
    shares_from_materials,
)
from agent.bxsteel.packager import (
    MULTILABEL_NAME,
    pack_day_datasets,
    pack_merged_from_disk,
    pack_multilabel_from_disk,
    resolve_bxsteel_pack_dir,
    write_images_zip,
)
from agent.bxsteel.parser import parse_manual_result


def test_folder_and_filename():
    shares = shares_from_materials([("zhongfei1", 80), ("medium", 20)])
    folder = build_truck_folder_name("皖A12345", shares, "2026-12-09")
    assert folder == "2026-12-09_皖A12345_重废1(80)、中废(20)"

    name = build_filename(
        date_compact="20261209",
        materials=[("zhongfei1", 80), ("medium", 20)],
        station="2",
        daily_index=5,
        image_index=3,
    )
    assert name == "20261209_zhongfei1_80_medium_20_2_5_3.jpg"
    print("folder/filename OK")


def test_classify_pack_group_main_only():
    close = shares_from_materials([("zhongfei1", 40), ("medium", 38)])
    assert classify_pack_group(close) == ("main", "重废1")

    swapped = shares_from_materials([("medium", 40), ("zhongfei1", 38)])
    assert classify_pack_group(swapped) == ("main", "中废")

    main_only = shares_from_materials([("zhongfei1", 80), ("medium", 20)])
    assert classify_pack_group(main_only) == ("main", "重废1")

    # 占比相同：先比料型族，同族数字 1>2>3
    assert classify_pack_group(
        shares_from_materials([("zhongfei1", 50), ("jingluliao3", 50)])
    ) == ("main", "精炉料3")
    assert classify_pack_group(
        shares_from_materials([("jingluliao1", 50), ("jingluliao2", 50)])
    ) == ("main", "精炉料1")
    assert classify_pack_group(
        shares_from_materials([("jingluliao2", 50), ("jingluliao3", 50)])
    ) == ("main", "精炉料2")
    assert classify_pack_group(
        shares_from_materials([("zhongfei1", 50), ("zhongfei2", 50)])
    ) == ("main", "重废1")
    assert classify_pack_group(
        shares_from_materials([("zhongfei2", 50), ("zhongfei3", 50)])
    ) == ("main", "重废2")
    assert classify_pack_group(
        shares_from_materials([("chongdou201", 50), ("chongdou202", 50)])
    ) == ("main", "冲豆201")

    empty = classify_pack_group([])
    assert empty == ("none", "")
    print("pack group OK")


def test_auto_pack_skips_multilabel(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    img = tmp_path / "keep.jpg"
    img.write_bytes(b"x")
    shares = shares_from_materials([("zhongfei1", 80), ("medium", 20)])
    zips = pack_day_datasets(tmp_path, [{"files": [img], "shares": shares}])
    names = {p.name for p in zips}
    assert f"{MULTILABEL_NAME}.zip" not in names
    assert "重废1_实例分割数据集.zip" in names
    assert "重废1_边缘分割数据集.zip" in names
    print("auto pack skips multilabel OK")


def test_close_shares_pack_by_main(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    img = tmp_path / "keep.jpg"
    img.write_bytes(b"x")
    shares = shares_from_materials([("zhongfei1", 40), ("jingluliao1", 38)])
    names = {p.name for p in pack_day_datasets(tmp_path, [{"files": [img], "shares": shares}])}
    assert "重废1_实例分割数据集.zip" in names
    assert "重废1_边缘分割数据集.zip" in names
    assert "平均料型_实例分割数据集.zip" not in names
    print("close shares pack by main OK")


def test_multilabel_pack_uses_remaining_files(tmp_path: Path):
    day = tmp_path / "2026-12-01"
    truck = day / "皖A00001_重废1(80)、中废(20)"
    truck.mkdir(parents=True)
    keep = truck / "keep.jpg"
    drop = truck / "drop.jpg"
    keep.write_bytes(b"keep")
    drop.write_bytes(b"drop")
    drop.unlink()
    result = pack_multilabel_from_disk(tmp_path, dates=["2026-12-01"])
    zpath = Path(result["zip_files"][0])
    with zipfile.ZipFile(zpath) as zf:
        names = zf.namelist()
    assert names == ["images/keep.jpg"]
    assert "drop.jpg" not in "".join(names)
    print("multilabel pack reviewed files OK")


def test_zip_contains_only_images_folder(tmp_path: Path):
    img = tmp_path / "20261209_zhongfei1_80_2_1_1.jpg"
    img.write_bytes(b"fake-jpg")
    zpath = write_images_zip(tmp_path / "重废1_实例分割数据集.zip", [img])
    with zipfile.ZipFile(zpath) as zf:
        names = zf.namelist()
    assert names == ["images/20261209_zhongfei1_80_2_1_1.jpg"]
    print("zip layout OK")


def test_unique_truck_dir_renames_legacy_folder(tmp_path: Path):
    day = tmp_path / "2026-12-09"
    day.mkdir(parents=True)
    legacy = day / "皖A12345_重废1(80)、中废(20)"
    legacy.mkdir()
    (legacy / "old.jpg").write_bytes(b"x")
    new_name = "2026-12-09_皖A12345_重废1(80)、中废(20)"
    resolved = _unique_truck_dir(day, new_name, 1, legacy_name=legacy.name)
    assert resolved.name == new_name
    assert resolved.is_dir()
    assert (resolved / "old.jpg").is_file()
    assert not legacy.exists()
    print("legacy folder rename OK")


def test_unique_truck_dir_collision_keeps_second_truck_separate(tmp_path: Path):
    day = tmp_path
    day.mkdir(parents=True, exist_ok=True)
    name = "2026-12-09_皖A12345_重废1(80)"
    first = _unique_truck_dir(day, name, 1)
    first.mkdir()
    (first / "a.jpg").write_bytes(b"x")
    (first / ".briefme_flow").write_text("flow-first\n", encoding="utf-8")
    second = _unique_truck_dir(day, name, 2)
    assert second.name == f"{name}_2"
    assert second != first
    print("collision keeps second truck separate OK")


def test_parse_requested_dates_single_range_and_list():
    assert parse_requested_dates("下载 2026-12-01 的【镔鑫】球机图像") == ["2026-12-01"]
    assert parse_requested_dates(
        "下载 2026-12-01、2026-12-03 的【镔鑫】球机图像"
    ) == ["2026-12-01", "2026-12-03"]
    assert parse_requested_dates("下载 2026-12-01 到 2026-12-03 的【镔鑫】球机图像") == [
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
    ]

    class _FixedToday(date_cls):
        @classmethod
        def today(cls):
            return date_cls(2026, 12, 10)

    with patch("agent.bxsteel.downloader.date", _FixedToday):
        assert parse_requested_dates("下载昨天的【镔鑫】球机图像") == ["2026-12-09"]
        week = parse_requested_dates("下载近一周的【镔鑫】球机图像")
        assert week[0] == "2026-12-03" and week[-1] == "2026-12-09"
    print("parse requested dates OK")


def test_parse_manual_result_extended_saidi_variants():
    assert parse_manual_result("杂摸100%") == [("zamo", 100)]
    assert parse_manual_result("重废II级80%,中废20%") == [("zhongfei2", 80), ("medium", 20)]
    assert parse_manual_result("精炉料一级95%") == [("jingluliao1", 95)]
    assert parse_manual_result("精炉料一95.00%") == [("jingluliao1", 95)]
    assert parse_manual_result("精炉料Ⅰ级60%,精炉料Ⅲ级40%") == [
        ("jingluliao1", 60),
        ("jingluliao3", 40),
    ]
    assert parse_manual_result("重废1 70%, 冲豆201 30%") == [
        ("zhongfei1", 70),
        ("chongdou201", 30),
    ]
    assert parse_manual_result("滚剪钢筋切头60%,钢筋切头40%") == [
        ("gunjiangangjinqietou", 60),
        ("gangjinqietou", 40),
    ]
    assert parse_manual_result("中废等级一50.00%,重废等级二50.00%") == [
        ("medium", 50),
        ("zhongfei2", 50),
    ]
    assert parse_manual_result("精炉料100%") == []
    shares = shares_from_materials(parse_manual_result("滚剪钢筋切头60%,冲豆202 40%"))
    assert classify_pack_group(shares) == ("main", "滚剪钢筋切头")


def test_download_truck_images_accepts_timestamp_date(tmp_path: Path):
    class _FakeClient:
        def download_image(self, url: str, dest: Path) -> int:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"img-bytes")
            return 9

    detail = TruckDetail(
        flow_code="flow-ts-1",
        car_number="皖A12345",
        station_number=2,
        check_start_time="2026-12-09 10:30:00",
        manual_raw="重废等级一80%,中废20%",
        materials=[("zhongfei1", 80), ("medium", 20)],
        origin_image_urls=["http://example.com/a.jpg"],
    )
    res = download_truck_images(
        _FakeClient(), detail, "2026-12-09 10:30:00", 1, tmp_path
    )
    assert res.folder == "2026-12-09_皖A12345_重废1(80)、中废(20)"
    assert (tmp_path / "2026-12-09" / res.folder / "20261209_zhongfei1_80_medium_20_2_1_1.jpg").is_file()
    assert (tmp_path / "2026-12-09" / res.folder / ".briefme_meta.json").is_file()


def test_screened_pack_sync_repacks_segmentation_and_drops_stale(tmp_path: Path):
    day = tmp_path / "2026-12-09"
    # 车1：重废1(80)、中废(20)，留 1 张、删 1 张
    t1 = day / "2026-12-09_皖A00001_重废1(80)、中废(20)"
    t1.mkdir(parents=True)
    keep1 = t1 / "20261209_zhongfei1_80_medium_20_2_1_1.jpg"
    drop1 = t1 / "20261209_zhongfei1_80_medium_20_2_1_2.jpg"
    keep1.write_bytes(b"keep-1")
    drop1.write_bytes(b"drop-1")
    # 车2：重废1(40)、精炉料1(38) → 主料仍是重废1；筛图后整车删空
    t2 = day / "2026-12-09_皖A00002_重废1(40)、精炉料1(38)"
    t2.mkdir(parents=True)
    drop2 = t2 / "20261209_zhongfei1_40_jingluliao1_38_2_2_1.jpg"
    drop2.write_bytes(b"drop-2")

    # 模拟下载阶段初步自动打包
    pack_day_datasets(
        day,
        [
            {"files": [keep1, drop1], "shares": shares_from_materials([("zhongfei1", 80), ("medium", 20)])},
            {"files": [drop2], "shares": shares_from_materials([("zhongfei1", 40), ("jingluliao1", 38)])},
        ],
    )
    assert (day / "datasets" / "重废1_实例分割数据集.zip").is_file()
    stale_avg = day / "datasets" / "平均料型_实例分割数据集.zip"
    stale_avg.write_bytes(b"stale-avg")

    # 人工筛图：删掉 drop1 和整车 drop2
    drop1.unlink()
    drop2.unlink()

    result = pack_multilabel_from_disk(tmp_path, dates=["2026-12-09"])
    assert len(result["days"]) == 1
    day_stat = result["days"][0]
    assert day_stat["images"] == 1
    assert not stale_avg.exists()
    assert not (day / "datasets" / "平均料型_边缘分割数据集.zip").exists()

    ml_zip = Path(day_stat["zip"])
    inst_zip = day / "datasets" / "重废1_实例分割数据集.zip"
    edge_zip = day / "datasets" / "重废1_边缘分割数据集.zip"
    assert inst_zip.is_file() and edge_zip.is_file()
    for zp in (ml_zip, inst_zip, edge_zip):
        with zipfile.ZipFile(zp) as zf:
            assert zf.namelist() == [f"images/{keep1.name}"]

    # 整天删空后再次打包：清理多标签包及旧分割包
    keep1.unlink()
    empty_res = pack_multilabel_from_disk(tmp_path, dates=["2026-12-09"])
    assert empty_res["days"][0]["skipped"] is True
    assert not ml_zip.exists()
    assert not inst_zip.exists()
    assert not edge_zip.exists()


def test_screened_pack_falls_back_to_filename_when_folder_renamed(tmp_path: Path):
    day = tmp_path / "2026-12-08"
    custom = day / "custom_folder_name"
    custom.mkdir(parents=True)
    img = custom / "20261208_jingluliao2_85_medium_15_1_1_1.jpg"
    img.write_bytes(b"ok")
    result = pack_multilabel_from_disk(tmp_path, dates=["2026-12-08"])
    seg_names = {Path(p).name for p in result["seg_zip_files"]}
    assert seg_names == {"精炉料2_实例分割数据集.zip", "精炉料2_边缘分割数据集.zip"}


def test_merged_pack_merges_dates_and_merges_zhongfei_grades(tmp_path: Path):
    # 模拟 10、11、12 号三天已筛图片（跨天合并，重废1/2/3合并为单项「重废」，其余料型各自独立成包）
    d10_t1 = tmp_path / "2026-12-10" / "2026-12-10_皖A10001_重废1(80)、中废(20)"
    d10_t1.mkdir(parents=True)
    img10_zf1 = d10_t1 / "20261210_zhongfei1_80_medium_20_2_1_1.jpg"
    img10_zf1.write_bytes(b"d10-zf1")
    # 10 号原 datasets/ 应保持不动
    orig_day_zip = tmp_path / "2026-12-10" / "datasets" / "重废1_实例分割数据集.zip"
    orig_day_zip.parent.mkdir(parents=True)
    orig_day_zip.write_bytes(b"original-day-zip")

    d11_t1 = tmp_path / "2026-12-11" / "2026-12-11_皖A11001_重废2(90)、中废(10)"
    d11_t1.mkdir(parents=True)
    img11_zf2 = d11_t1 / "20261211_zhongfei2_90_medium_10_2_1_1.jpg"
    img11_zf2.write_bytes(b"d11-zf2")

    # 混合重废：重废1(30)+重废2(30)=60% > 中废(40%)，合并模式下应归入单项「重废」
    d11_t3 = tmp_path / "2026-12-11" / "2026-12-11_皖A11003_中废(40)、重废1(30)、重废2(30)"
    d11_t3.mkdir(parents=True)
    img11_zf_mix = d11_t3 / "20261211_medium_40_zhongfei1_30_zhongfei2_30_2_3_1.jpg"
    img11_zf_mix.write_bytes(b"d11-zf-mix")

    d11_t2 = tmp_path / "2026-12-11" / "2026-12-11_皖A11002_精炉料2(100)"
    d11_t2.mkdir(parents=True)
    img11_jll = d11_t2 / "20261211_jingluliao2_100_2_2_1.jpg"
    img11_jll.write_bytes(b"d11-jll")

    d12_t1 = tmp_path / "2026-12-12" / "2026-12-12_皖A12001_精炉料2(85)、中废(15)"
    d12_t1.mkdir(parents=True)
    img12_jll = d12_t1 / "20261212_jingluliao2_85_medium_15_2_1_1.jpg"
    img12_jll.write_bytes(b"d12-jll")

    d12_t2 = tmp_path / "2026-12-12" / "2026-12-12_皖A12002_重废3(100)"
    d12_t2.mkdir(parents=True)
    img12_zf3 = d12_t2 / "20261212_zhongfei3_100_2_2_1.jpg"
    img12_zf3.write_bytes(b"d12-zf3")

    # 13 号空目录应跳过
    (tmp_path / "2026-12-13").mkdir(parents=True)

    res = pack_merged_from_disk(tmp_path)
    merged_dir = Path(res["merged_dir"])
    assert merged_dir.name == "合并数据集_2026-12-10至2026-12-12"
    assert res["dates"] == ["2026-12-10", "2026-12-11", "2026-12-12"]
    assert res["skipped_dates"] == ["2026-12-13"]
    assert res["images"] == 6
    assert res["groups"] == {"精炉料2": 2, "重废": 4}
    # 不再产生按等级拆分的重废1/重废2/重废3压缩包
    for grade in ("重废1", "重废2", "重废3"):
        for suffix in ("实例分割数据集", "边缘分割数据集"):
            assert not (merged_dir / f"{grade}_{suffix}.zip").exists()
    # 各日期原有 datasets/ 不受影响
    assert orig_day_zip.read_bytes() == b"original-day-zip"

    with zipfile.ZipFile(merged_dir / f"{MULTILABEL_NAME}.zip") as zf:
        assert set(zf.namelist()) == {
            f"images/{img10_zf1.name}",
            f"images/{img11_zf2.name}",
            f"images/{img11_zf_mix.name}",
            f"images/{img11_jll.name}",
            f"images/{img12_jll.name}",
            f"images/{img12_zf3.name}",
        }
    for suffix in ("实例分割数据集", "边缘分割数据集"):
        with zipfile.ZipFile(merged_dir / f"重废_{suffix}.zip") as zf:
            assert set(zf.namelist()) == {
                f"images/{img10_zf1.name}",
                f"images/{img11_zf2.name}",
                f"images/{img11_zf_mix.name}",
                f"images/{img12_zf3.name}",
            }
        with zipfile.ZipFile(merged_dir / f"精炉料2_{suffix}.zip") as zf:
            assert set(zf.namelist()) == {
                f"images/{img11_jll.name}",
                f"images/{img12_jll.name}",
            }

    # 指定乱序日期子集时仍按时间排序并只合并所选日期
    sub = pack_merged_from_disk(tmp_path, dates=["2026-12-12", "2026-12-10"])
    assert Path(sub["merged_dir"]).name == "合并数据集_2026-12-10至2026-12-12"
    assert sub["dates"] == ["2026-12-10", "2026-12-12"]
    assert sub["images"] == 3
    assert sub["groups"] == {"精炉料2": 1, "重废": 2}


def test_bxsteel_download_creates_subfolder_and_all_three_packs_use_it(tmp_path: Path):
    user_dir = tmp_path / "user_downloads"
    user_dir.mkdir()

    class _FakeClient:
        def iter_judgments_by_date(self, start, end, page_size=50):
            if str(start).startswith("2026-12-10"):
                yield {
                    "flowCode": "f10",
                    "carNumber": "鲁A10001",
                    "stationNumber": 1,
                    "checkStartTime": "2026-12-10 08:00:00",
                }
            elif str(start).startswith("2026-12-11"):
                yield {
                    "flowCode": "f11",
                    "carNumber": "鲁A11001",
                    "stationNumber": 2,
                    "checkStartTime": "2026-12-11 09:00:00",
                }

        def get_check_detail(self, flow_code):
            if flow_code == "f10":
                return {
                    "carNumber": "鲁A10001",
                    "stationNumber": 1,
                    "manualCheck": {"manualResults": "重废1 100%"},
                    "oneCheckSummaryDTOList": [
                        {"accTimestamp": "2026-12-10 08:00:01", "originImageUrl": "http://img/f10.jpg"}
                    ],
                }
            return {
                "carNumber": "鲁A11001",
                "stationNumber": 2,
                "manualCheck": {"manualResults": "重废2 100%"},
                "oneCheckSummaryDTOList": [
                    {"accTimestamp": "2026-12-11 09:00:01", "originImageUrl": "http://img/f11.jpg"}
                ],
            }

        def download_image(self, url, dest: Path):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"\xff\xd8\xff\xe0demo")
            return 8

    # 1. 下载到用户路径时，自动在用户路径下创建专用子目录，不直接散落在 user_dir 中
    done_event = None
    for ev in iter_download_images(
        start_date="2026-12-10",
        end_date="2026-12-11",
        output_dir=user_dir,
        client=_FakeClient(),
    ):
        if ev.get("type") == "done":
            done_event = ev["result"]

    expected_sub = (user_dir / BXSTEEL_SUBDIR_NAME).resolve()
    assert done_event is not None
    assert Path(done_event["output_dir"]) == expected_sub
    assert expected_sub.is_dir()
    assert (expected_sub / "2026-12-10").is_dir()
    assert (expected_sub / "2026-12-11").is_dir()
    assert not (user_dir / "2026-12-10").exists()
    assert not (user_dir / "download_progress.log").exists()
    assert (expected_sub / "download_progress.log").is_file()
    # 幂等：传入子目录本身不会重复嵌套
    assert resolve_bxsteel_download_dir(expected_sub) == expected_sub
    assert resolve_bxsteel_pack_dir(user_dir) == expected_sub
    assert resolve_bxsteel_pack_dir(expected_sub) == expected_sub

    # 2. 打包任务一：打包全部日期（用户仍传 user_dir，自动读取并写回 user_dir/镔鑫球机原图）
    all_pack = pack_multilabel_from_disk(user_dir)
    assert Path(all_pack["output_dir"]) == expected_sub
    assert len(all_pack["multilabel_zips"]) == 2
    assert (expected_sub / "2026-12-10" / "datasets" / f"{MULTILABEL_NAME}.zip").is_file()
    assert (expected_sub / "2026-12-11" / "datasets" / f"{MULTILABEL_NAME}.zip").is_file()
    # 按天打包仍区分重废1/重废2
    assert (expected_sub / "2026-12-10" / "datasets" / "重废1_实例分割数据集.zip").is_file()
    assert (expected_sub / "2026-12-11" / "datasets" / "重废2_实例分割数据集.zip").is_file()

    # 3. 打包任务二：打包指定日期
    one_pack = pack_multilabel_from_disk(user_dir, dates=["2026-12-10"])
    assert Path(one_pack["output_dir"]) == expected_sub
    assert [d["date"] for d in one_pack["days"]] == ["2026-12-10"]
    assert one_pack["days"][0]["images"] == 1

    # 4. 打包任务三：合并打包（读取并存放在 user_dir/镔鑫球机原图/合并数据集_...，且重废1/2合并为单项重废）
    merged_pack = pack_merged_from_disk(user_dir)
    merged_dir = Path(merged_pack["merged_dir"])
    assert merged_dir.parent == expected_sub
    assert merged_dir.name == "合并数据集_2026-12-10至2026-12-11"
    assert merged_pack["groups"] == {"重废": 2}
    assert (merged_dir / "重废_实例分割数据集.zip").is_file()
    assert (merged_dir / "重废_边缘分割数据集.zip").is_file()
    assert not (merged_dir / "重废1_实例分割数据集.zip").exists()
    assert not (merged_dir / "重废2_实例分割数据集.zip").exists()



if __name__ == "__main__":
    from pathlib import Path as _P
    import tempfile

    test_folder_and_filename()
    test_classify_pack_group_main_only()
    with tempfile.TemporaryDirectory() as td:
        test_zip_contains_only_images_folder(_P(td))
        test_auto_pack_skips_multilabel(_P(td) / "auto")
        test_close_shares_pack_by_main(_P(td) / "avg")
        test_multilabel_pack_uses_remaining_files(_P(td) / "ml")
        test_unique_truck_dir_renames_legacy_folder(_P(td) / "legacy")
        test_unique_truck_dir_collision_keeps_second_truck_separate(_P(td) / "collide")
    test_parse_requested_dates_single_range_and_list()
    print("\nAll bxsteel download tests PASSED")
