"""用友检判统计模块单元/组件 smoke 测试（不需要访问真实 API / Playwright）

运行：
  python tests/test_yongyou_unit.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pytest.importorskip("playwright")

from agent.yongyou.config import create_settings, DEFAULT_DOWNLOAD_DIR
from agent.yongyou.page_actions import (
    ALLOWED_GRADES,
    TABLE_COLUMNS,
    is_allowed_grade,
    parse_primary_grade,
)
from agent.yongyou.downloader import get_image_filename, get_plate_from_filename
from agent.yongyou.excel_builder import (
    _find_hash,
    _format_primary_grade,
    _index_files_by_suffix,
    _scale_image,
    build_stat_excel,
)


# =====================================================================
# config
# =====================================================================
@pytest.mark.parametrize("days,missing", [
    (["hit", None], ["2026-12-02"]),
    ([None, "hit"], ["2026-12-01"]),
    ([None, None], ["2026-12-01", "2026-12-02"]),
    ([[], []], []),
    ([[], None], ["2026-12-02"]),
])
def test_grade_diagnostics_and_chat_summary(days, missing, monkeypatch, tmp_path):
    from unittest.mock import MagicMock, Mock
    from agent.yongyou import auth, config, grade_lookup as lookup, page_actions
    from agent import core
    from agent.scrap import client, inlet_outlet, weekly_txt

    start, end = "2026-12-01", "2026-12-02"
    monkeypatch.setattr("playwright.sync_api.sync_playwright", MagicMock())
    monkeypatch.setattr(config, "STORAGE_STATE_FILE", tmp_path / "no-cache")
    monkeypatch.setattr(auth, "ensure_logged_in", Mock())
    monkeypatch.setattr(auth, "ensure_record_page_ready", Mock())
    monkeypatch.setattr(auth, "_is_login_page", lambda page: False)
    monkeypatch.setattr(page_actions, "wait_spinner_gone", Mock())
    monkeypatch.setattr(page_actions, "_dismiss_spinner", Mock())

    def collect(page, day):
        value = days[int(day[-1]) - 1]
        return [lookup.YongyouHit("A", day, "重废", 80, 100, 100)] if value == "hit" else value

    monkeypatch.setattr(lookup, "_collect_one_day", collect)
    failed = []
    if len(missing) == 2:
        with pytest.raises(RuntimeError, match="记录表没有加载"):
            lookup.collect_grade_hits("u", "p", start, end, failed_days=failed)
    else:
        hits = lookup.collect_grade_hits("u", "p", start, end, failed_days=failed)
        assert isinstance(hits, list) and len(hits) == days.count("hit")
        assert hits == lookup.collect_grade_hits("u", "p", start, end)
    assert failed == missing

    # 从入口验证诊断最终出现在聊天摘要中，不生成实际文件。
    monkeypatch.setattr(core.credential_store, "get_effective", lambda _: None)
    source = inlet_outlet.SourceTruck(start, "A", man_type="重废", man_kg=100)
    fake = Mock()
    fake.build_range_stats.return_value = [Mock(trucks=[source])]
    monkeypatch.setattr(client, "ScrapClient", Mock(return_value=fake))
    monkeypatch.setattr(inlet_outlet, "source_from_truck", lambda truck: truck)
    monkeypatch.setattr(inlet_outlet, "write_workbook", lambda built, path: path)
    monkeypatch.setattr(weekly_txt, "write_weekly_txt", Mock())
    result = core.SteelCoilAgent._tool_scrap_inlet_outlet(None, start, end, "u", "p", "id", "pw")
    text = result["summary_text"]
    if len(missing) == 2:
        assert "用友查询失败" in text and all(day in text for day in missing)
    elif missing:
        assert f"用友取数失败日期：{missing[0]}" in text
        assert "仅基于成功获取并匹配的车辆计算" in text
    else:
        assert "未取到任何车次" in text and "取数失败" not in text


def test_create_settings():
    s = create_settings(username="testuser", password="testpass")
    assert s.username == "testuser"
    assert s.password == "testpass"
    assert s.base_url == "http://172.26.46.12:8890"
    assert s.record_url == f"{s.base_url}/imp-ib-iv-igs-fe/ibd/igs/scheme/#/record"
    assert s.download_dir.resolve() == DEFAULT_DOWNLOAD_DIR.resolve()
    assert s.cache_dir.exists()

    # 自定义下载目录
    custom = create_settings(
        username="u", password="p",
        download_dir="/tmp/test_yy_dl",
    )
    assert custom.download_dir == Path("/tmp/test_yy_dl").resolve()
    print("create_settings OK")


# =====================================================================
# page_actions 纯函数
# =====================================================================
def test_parse_primary_grade():
    # 标准格式
    assert parse_primary_grade("精炉料-等级二-80%,精炉料-等级一-20%") == "精炉料-等级二"
    assert parse_primary_grade("重废-等级一-100%") == "重废-等级一"
    assert parse_primary_grade("精炉料-等级三-50%,中废-50%") == "精炉料-等级三"

    # 无百分号
    assert parse_primary_grade("精炉料-等级二") == "精炉料-等级二"

    # 边界值
    assert parse_primary_grade("") == ""
    assert parse_primary_grade("无等级文字") == "无等级文字"
    print("parse_primary_grade OK")


def test_is_allowed_grade():
    assert is_allowed_grade("精炉料-等级二")
    assert is_allowed_grade("精炉料-等级三")
    assert is_allowed_grade("重废-等级一")
    assert is_allowed_grade("重废-等级二")
    assert not is_allowed_grade("精炉料-等级一")
    assert not is_allowed_grade("中废")
    assert not is_allowed_grade("")
    print("is_allowed_grade OK")


def test_allowed_grades_set():
    assert ALLOWED_GRADES == {"精炉料-等级二", "精炉料-等级三", "重废-等级一", "重废-等级二"}
    print("allowed_grades_set OK")


def test_table_columns():
    # 确保列定义无重复 key，去掉序号后第一列是 carNumber
    col_keys = [c[0] for c in TABLE_COLUMNS]
    assert col_keys[0] == "carNumber"
    assert "index" not in col_keys  # 已去掉序号
    assert len(col_keys) == len(set(col_keys))  # 无重复
    # 每个条目 3 元组
    for entry in TABLE_COLUMNS:
        assert len(entry) == 3
        assert isinstance(entry[0], str)
        assert isinstance(entry[1], str)
        assert isinstance(entry[2], int)
    print("table_columns OK")


# =====================================================================
# downloader 纯函数
# =====================================================================
def test_get_image_filename():
    assert get_image_filename("http://host/a/b/c/abc.jpg") == "abc.jpg"
    assert get_image_filename("/uploadFile/2026/06/14/foo.png") == "foo.png"
    # urlparse 把 "no/slash.jpg" 解析为 path="no/slash.jpg" → basename="slash.jpg"
    assert get_image_filename("no/slash.jpg") == "slash.jpg"
    print("get_image_filename OK")


def test_get_plate_from_filename():
    # 原图
    name1 = "GW9889-b24747b5998543548df17dfad281f58c-20260614144856_1.jpg"
    assert get_plate_from_filename(name1) == "GW9889"

    # visualize 前缀
    name2 = "visualize_GW9889-b24747b5998543548df17dfad281f58c-20260614144856_1.jpg"
    assert get_plate_from_filename(name2) == "GW9889"

    # visualize_superdetect_ 前缀
    name3 = "visualize_superdetect_GW9889-b24747b5998543548df17dfad281f58c-20260614144858_2.jpg"
    assert get_plate_from_filename(name3) == "GW9889"

    # visualize_special_ 前缀
    name4 = "visualize_special_GW9889-b24747b5998543548df17dfad281f58c-20260614144858_2.jpg"
    assert get_plate_from_filename(name4) == "GW9889"

    # 中文车牌
    name5 = "visualize_苏GW9889-b24747b5998543548df17dfad281f58c-20260614144856_1.jpg"
    assert get_plate_from_filename(name5) == "苏GW9889"

    # 未知格式兜底
    assert get_plate_from_filename("no-match-at-all") == "unknown"
    print("get_plate_from_filename OK")


# =====================================================================
# excel_builder 纯函数
# =====================================================================
def test_format_primary_grade():
    assert _format_primary_grade("精炉料-等级二-80%,精炉料-等级一-20%") == "精炉料2"
    assert _format_primary_grade("重废-等级一-100%") == "重废1"
    assert _format_primary_grade("精炉料-等级三-50%,中废-50%") == "精炉料3"
    assert _format_primary_grade("重废-等级二") == "重废2"
    assert _format_primary_grade("") == ""
    assert _format_primary_grade("不匹配的文本") == ""
    print("format_primary_grade OK")


def test_index_files_by_suffix(tmp_path: Path | None = None):
    # 用临时目录模拟
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        # 创建一些文件
        (d / "pie_1.jpg").write_bytes(b"1")
        (d / "pie_2.jpg").write_bytes(b"2")
        (d / "pie_no_suffix.png").write_bytes(b"0")  # 无后缀 → index 0
        (d / "not_an_image.txt").write_bytes(b"x")
        (d / "pie_10.jpg").write_bytes(b"10")

        result = _index_files_by_suffix(d)
        assert result[1] == d / "pie_1.jpg"
        assert result[2] == d / "pie_2.jpg"
        assert result[0] == d / "pie_no_suffix.png"  # 无后缀记 0
        assert result[10] == d / "pie_10.jpg"
        assert "not_an_image.txt" not in str(result.values())
        print("index_files_by_suffix OK")


def test_scale_image():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        from PIL import Image
        d = Path(td)
        # 创建 400x300 的测试图片
        img_path = d / "test.jpg"
        img = Image.new("RGB", (400, 300), color="red")
        img.save(img_path)

        # 目标 200x150 (等比缩小 50%)
        w, h = _scale_image(img_path, 200, 150)
        assert w == 200
        assert h == 150

        # 目标 100x100 (宽受限)
        w2, h2 = _scale_image(img_path, 100, 100)
        assert w2 == 100
        assert h2 == 75  # 保持 4:3

        # 目标 500x500 (等比放大填满)
        w3, h3 = _scale_image(img_path, 500, 500)
        assert w3 == 500
        assert h3 == 375  # 4:3 等比填满宽

        # 文件不存在
        w4, h4 = _scale_image(d / "nope.jpg", 200, 150)
        assert w4 == 200 and h4 == 150
        print("scale_image OK")


def test_find_hash():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / "原图"
        d.mkdir()
        hash_val = "ba52f84a642e4b6dbae450457bbea065"
        (d / f"GW9889-{hash_val}-20260614144856_1.jpg").write_bytes(b"x")
        (d / "other_file_no_hash.jpg").write_bytes(b"y")

        assert _find_hash(d.parent) == hash_val

        # 空目录
        empty_dir = Path(td) / "empty"
        empty_dir.mkdir()
        assert _find_hash(empty_dir) == ""
        print("find_hash OK")


# =====================================================================
# build_stat_excel smoke（端到端）
# =====================================================================
def _make_sample_vehicle(tmp_root: Path, plate: str) -> tuple[str, dict, Path]:
    """创建一辆虚拟车的目录结构 + 表行数据"""
    vdir = tmp_root / plate
    for sub in ["饼图", "原图", "判级识别图", "夹杂物图", "危险物图"]:
        (vdir / sub).mkdir(parents=True)

    hash_val = "abc123def456abc123def456abc123de"
    # 饼图：无后缀 + _1 ~ _3
    from PIL import Image
    img = Image.new("RGB", (200, 150), color="blue")
    img.save(vdir / "饼图" / "废钢加工中心2工位.png")  # index 0
    img.save(vdir / "饼图" / "废钢加工中心2工位_1.png")  # index 1
    img.save(vdir / "饼图" / "废钢加工中心2工位_2.png")  # index 2
    img.save(vdir / "饼图" / "废钢加工中心2工位_3.png")  # index 3

    # 原图
    img.save(vdir / "原图" / f"{plate}-{hash_val}-20260614144856_1.jpg")
    img.save(vdir / "原图" / f"{plate}-{hash_val}-20260614144858_2.jpg")
    img.save(vdir / "原图" / f"{plate}-{hash_val}-20260614144901_3.jpg")
    img.save(vdir / "原图" / f"{plate}-{hash_val}-20260614144903_4.jpg")
    img.save(vdir / "原图" / f"{hash_val}-finish.jpg")  # 车底图

    # 判级识别图
    img.save(vdir / "判级识别图" / f"visualize_{plate}-{hash_val}-20260614144856_1.jpg")
    img.save(vdir / "判级识别图" / f"visualize_{plate}-{hash_val}-20260614144858_2.jpg")
    img.save(vdir / "判级识别图" / f"visualize_{plate}-{hash_val}-20260614144901_3.jpg")
    img.save(vdir / "判级识别图" / f"visualize_{plate}-{hash_val}-20260614144903_4.jpg")

    # 夹杂物图
    img.save(vdir / "夹杂物图" / f"visualize_special_{plate}-{hash_val}-20260614144858_2.jpg")
    img.save(vdir / "夹杂物图" / f"visualize_special_{plate}-{hash_val}-20260614144903_4.jpg")

    # 危险物图
    img.save(vdir / "危险物图" / f"visualize_superdetect_{plate}-{hash_val}-20260614144858_2.jpg")

    row_data = {
        "carNumber": plate,
        "ibGradingDef": "重废-等级一-100%",
        "afGradingDef": "重废-等级一-100%,中废-0%",
        "ibOnRmimp": "120.0",
        "afRmimp": "115.0",
        "synthesizeThickness": "8.5",
        "ib2Price": "2800",
        "price": "2780",
        "punMount": "-20",
        "oversizeRatio": "5.2",
        "materialTypeMax": "重废-等级一",
        "showThickThin": "HM 60%",
        "sysSlagRatio": "3.1",
        "sysWarnSlagSum": "15.0",
        "sysWarnFee": "30.0",
        "baseRmimp": "80.0",
        "lowGradeRmimp": "10.0",
        "slagRmimp": "15.0",
        "compositeRmimp": "10.0",
        "rasWeatherRmimp": "0",
        "counterweightRmimp": "0",
        "pigIronRmimp": "0",
        "oilDegree": "轻微",
        "rustDegree": "无",
        "soilDegree": "轻微",
        "compositeDegree": "轻微",
        "suckerCount": "2%",
        "oilWarning": "0%",
        "sysMohuWarning": "1%",
    }
    return (plate, row_data, vdir)


def test_build_stat_excel():
    with TemporaryDirectory() as td:
        tmp = Path(td)
        v = _make_sample_vehicle(tmp, "苏GW9889")
        vehicles = [v]
        out = tmp / "用友检判统计_20260614.xlsx"

        build_stat_excel(vehicles, out)
        assert out.exists()
        assert out.stat().st_size > 5000

        # 验证 sheet 名
        from openpyxl import load_workbook
        wb = load_workbook(str(out))
        assert "苏GW9889_重废1" in wb.sheetnames
        ws = wb["苏GW9889_重废1"]

        # 表头
        assert ws.cell(row=1, column=1).value == "车牌号"
        # 数据
        assert ws.cell(row=2, column=1).value == "苏GW9889"

        # 列宽统一 21
        from openpyxl.utils import get_column_letter
        assert ws.column_dimensions[get_column_letter(1)].width == 21

        # 冻结
        assert ws.freeze_panes == "A3"

        # 有合并单元格（饼图）
        assert len(ws.merged_cells.ranges) >= 1

        print("build_stat_excel OK")


# =====================================================================
# auth 会话校验与过期重登回归测试
# =====================================================================
class _FakeLocator:
    def __init__(self, count: int):
        self._count = count

    def count(self) -> int:
        return self._count


class _FakeElement:
    def __init__(self, visible: bool = True):
        self._visible = visible

    def is_visible(self) -> bool:
        return self._visible


class _FakePage:
    def __init__(self, states: list[dict]):
        self._states = list(states)
        self._idx = 0
        self.gotos: list[str] = []

    def _cur(self) -> dict:
        return self._states[min(self._idx, len(self._states) - 1)]

    def advance(self) -> None:
        if self._idx < len(self._states) - 1:
            self._idx += 1

    @property
    def url(self) -> str:
        return self._cur().get("url", "")

    def inner_text(self, selector: str) -> str:
        return self._cur().get("body", "")

    def locator(self, selector: str) -> _FakeLocator:
        present = selector in self._cur().get("selectors", ())
        return _FakeLocator(1 if present else 0)

    def query_selector(self, selector: str):
        if selector in self._cur().get("selectors", ()):
            return _FakeElement(True)
        return None

    def query_selector_all(self, selector: str):
        return []

    def goto(self, url: str, **kwargs) -> None:
        self.gotos.append(url)
        self.advance()

    def evaluate(self, script: str):
        return None


class _FakeContext:
    def __init__(self):
        self.cleared = 0
        self.saved_paths: list[str] = []

    def clear_cookies(self) -> None:
        self.cleared += 1

    def storage_state(self, path: str) -> None:
        self.saved_paths.append(path)
        Path(path).write_text("{}", encoding="utf-8")


def test_blank_spa_page_is_not_treated_as_authenticated():
    from agent.yongyou.auth import _is_authenticated_page, _is_login_page

    blank_record = _FakePage([{"url": "http://172.26.46.12:8890/.../#/record", "body": "", "selectors": ()}])
    assert not _is_login_page(blank_record)
    assert not _is_authenticated_page(blank_record)

    login_page = _FakePage([{"url": "http://172.26.46.12:8890/.../#/login", "body": "用友废钢智能判级系统\n登录", "selectors": ("#admin_id", "#admin_pass")}])
    assert _is_login_page(login_page)
    assert not _is_authenticated_page(login_page)

    ready_record = _FakePage([{"url": "http://172.26.46.12:8890/.../#/record", "body": "历史数据", "selectors": ("#fromDate",)}])
    assert not _is_login_page(ready_record)
    assert _is_authenticated_page(ready_record)


def test_ensure_logged_in_relogins_when_cached_session_redirects_after_blank(tmp_path, monkeypatch):
    from agent.yongyou import auth

    storage_file = tmp_path / "yongyou_storage.json"
    storage_file.write_text('{"stale": true}', encoding="utf-8")

    # 1. 初次 goto(#/record) 先空白，随后 SPA 跳到 #/login；
    # 2. 清理缓存后已在登录页渲染 #admin_id/#admin_pass，直接填表提交并进入已登录页。
    states = [
        {"url": "about:blank", "body": "", "selectors": ()},
        {"url": "http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/record", "body": "", "selectors": ()},
        {"url": "http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/login", "body": "用友废钢智能判级系统\n登录", "selectors": ("#admin_id", "#admin_pass")},
        {"url": "http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/home", "body": "今日作业 进场车次", "selectors": ()},
    ]
    page = _FakePage(states)
    ctx = _FakeContext()

    original_wait = auth._wait_auth_state

    def fake_wait(p, timeout=25.0):
        # 第一次仍是空白页 -> 推进一帧模拟 SPA 跳转到 #/login
        assert not auth._is_authenticated_page(p)
        p.advance()
        return original_wait(p, timeout=0.1)

    filled = []

    def fake_fill(p, u, pw):
        filled.append((u, pw))
        p.advance()  # 模拟登录提交后跳转至业务页
        return True

    monkeypatch.setattr(auth, "_wait_auth_state", fake_wait)
    monkeypatch.setattr(auth, "_try_fill_login_form", fake_fill)
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)

    auth.ensure_logged_in(
        context=ctx,
        page=page,
        username="u1",
        password="p1",
        record_url="http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/record",
        base_url="http://172.26.46.12:8890",
        storage_state_file=storage_file,
    )
    assert filled == [("u1", "p1")]
    assert ctx.cleared >= 1
    assert len(ctx.saved_paths) == 1


def test_ensure_record_page_ready_recovers_from_login_kick(tmp_path, monkeypatch):
    from agent.yongyou import auth

    storage_file = tmp_path / "yongyou_storage.json"
    storage_file.write_text('{"stale": true}', encoding="utf-8")

    # 首次进入记录页被踢回 #/login；重登后再次进入记录页 #fromDate 就绪
    states = [
        {"url": "http://172.26.46.12:8890/.../#/home", "body": "今日作业", "selectors": ()},
        {"url": "http://172.26.46.12:8890/.../#/login", "body": "登录", "selectors": ("#admin_id", "#admin_pass")},
        {"url": "http://172.26.46.12:8890/.../#/record", "body": "历史数据", "selectors": ("#fromDate",)},
    ]
    page = _FakePage(states)
    ctx = _FakeContext()
    relogins = []

    def fake_relogin(**kwargs):
        relogins.append(kwargs.get("force_fresh_login"))

    monkeypatch.setattr(auth, "ensure_logged_in", fake_relogin)
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)

    auth.ensure_record_page_ready(
        context=ctx,
        page=page,
        username="u1",
        password="p1",
        record_url="http://172.26.46.12:8890/.../#/record",
        base_url="http://172.26.46.12:8890",
        storage_state_file=storage_file,
        timeout=0.1,
    )
    assert relogins == [True]
    assert not storage_file.exists()


def test_ensure_logged_in_recovers_from_stuck_cached_record_page(tmp_path, monkeypatch):
    """缓存会话直达 #/record 卡住后，切登录页必须经 about:blank 重置且使用 commit 而非 domcontentloaded。"""
    from agent.yongyou import auth

    storage_file = tmp_path / "yongyou_storage.json"
    storage_file.write_text('{"stale": true}', encoding="utf-8")

    goto_calls: list[tuple[str, str]] = []

    class _TrackingPage(_FakePage):
        def goto(self, url: str, **kwargs) -> None:
            goto_calls.append((url, kwargs.get("wait_until", "")))
            if url == "about:blank":
                return
            super().goto(url, **kwargs)

    states = [
        {"url": "about:blank", "body": "", "selectors": ()},
        # 第一次 goto(#/record) 停在空白页，不跳转 login
        {"url": "http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/record", "body": "", "selectors": ()},
        # 经 about:blank 重置后再 goto(#/login) 成功渲染登录表单
        {
            "url": "http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/login",
            "body": "登录",
            "selectors": ("#admin_id", "#admin_pass"),
        },
        {
            "url": "http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/home",
            "body": "今日作业 进场车次",
            "selectors": (),
        },
    ]
    page = _TrackingPage(states)
    ctx = _FakeContext()

    monkeypatch.setattr(auth, "_wait_auth_state", lambda _p, timeout=25.0: "unknown")
    monkeypatch.setattr(auth, "_try_fill_login_form", lambda p, _u, _pw: (p.advance(), True)[1])
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)

    auth.ensure_logged_in(
        context=ctx,
        page=page,
        username="u1",
        password="p1",
        record_url="http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/record",
        base_url="http://172.26.46.12:8890",
        storage_state_file=storage_file,
    )

    assert ("about:blank", "commit") in goto_calls
    login_gotos = [(u, wu) for u, wu in goto_calls if "#/login" in u]
    assert login_gotos == [
        ("http://172.26.46.12:8890/imp-ib-iv-igs-fe/ibd/igs/scheme/#/login", "commit")
    ]
    assert len(ctx.saved_paths) == 1


def test_match_record_list_response_checks_both_dates_and_page_index():
    from types import SimpleNamespace
    from agent.yongyou.page_actions import _match_record_list_response

    def _resp(url: str, payload: str):
        return SimpleNamespace(url=url, request=SimpleNamespace(post_data=payload))

    # 仅改完 fromDate、toDate 还是前一天时，绝不能误匹配为 12-16 全天查询
    half_updated = _resp(
        "http://172.26.46.12:8890/imp-ib-iv-igs-server/ibd/igs/record/listPage",
        '{"pageIndex":0,"fromDate":"2026-12-16 00:00:00","toDate":"2026-12-15 23:59:59"}',
    )
    assert not _match_record_list_response(
        half_updated, from_date="2026-12-16", to_date="2026-12-16", page_index=0
    )

    exact = _resp(
        "http://172.26.46.12:8890/imp-ib-iv-igs-server/ibd/igs/record/listPage",
        '{"pageIndex":1,"fromDate":"2026-12-15 00:00:00","toDate":"2026-12-15 23:59:59"}',
    )
    assert _match_record_list_response(
        exact, from_date="2026-12-15", to_date="2026-12-15", page_index=1
    )
    assert not _match_record_list_response(
        exact, from_date="2026-12-15", to_date="2026-12-15", page_index=0
    )


def test_go_to_next_page_ignores_last_page_button_and_waits_for_refresh(monkeypatch):
    from agent.yongyou import page_actions

    class _FakeBtn:
        def __init__(self, attrs: dict, on_click=None):
            self._attrs = attrs
            self._on_click = on_click
            self.clicks = 0

        def get_attribute(self, name: str):
            return self._attrs.get(name)

        def query_selector(self, _sel: str):
            return None

        def click(self, **_kwargs):
            self.clicks += 1
            if self._on_click:
                self._on_click()

    state = {"step": 0}
    last_btn = _FakeBtn({"class": "wui-pagination-last iconBtn", "title": "跳至尾页"})
    next_btn = _FakeBtn(
        {"class": "wui-pagination-next iconBtn", "title": "下一页"},
        on_click=lambda: state.__setitem__("step", 1),
    )

    class _FakePaginationPage:
        def query_selector(self, sel: str):
            if "last" in sel:
                return last_btn
            if "wui-pagination-next" in sel or "下一页" in sel:
                return next_btn
            return None

        def query_selector_all(self, _sel: str):
            return []

    page = _FakePaginationPage()
    # 模拟点击下一页后：第 1 次轮询仍停在旧页，第 2 次轮询才渲染出第 2 页
    pag_snapshots = [
        {"present": True, "current_page": 1, "total_pages": 3, "total_count": 22, "has_next": True},
        {"present": True, "current_page": 1, "total_pages": 3, "total_count": 22, "has_next": True},
        {"present": True, "current_page": 2, "total_pages": 3, "total_count": 22, "has_next": True},
    ]
    row_snapshots = [
        [
            {
                "carNumber": "苏GW2972",
                "ibGradingDef": "精炉料3:100%",
                "materialTypeMax": "86%",
                "ibOnRmimp": "242",
                "afRmimp": "270",
            }
        ],
        [
            {
                "carNumber": "苏GW2972",
                "ibGradingDef": "精炉料3:100%",
                "materialTypeMax": "86%",
                "ibOnRmimp": "242",
                "afRmimp": "270",
            }
        ],
        [
            {
                "carNumber": "苏GW9975",
                "ibGradingDef": "精炉料1:100%",
                "materialTypeMax": "100%",
                "ibOnRmimp": "147",
                "afRmimp": "400",
            }
        ],
    ]
    poll_idx = {"pag": 0, "row": 0}

    def fake_pag(_p):
        idx = min(poll_idx["pag"], len(pag_snapshots) - 1)
        if state["step"] >= 1:
            poll_idx["pag"] += 1
        return pag_snapshots[idx]

    def fake_rows(_p):
        idx = min(poll_idx["row"], len(row_snapshots) - 1)
        if state["step"] >= 1:
            poll_idx["row"] += 1
        return row_snapshots[idx]

    monkeypatch.setattr(page_actions, "get_pagination_info", fake_pag)
    monkeypatch.setattr(page_actions, "get_row_cell_data", fake_rows)
    monkeypatch.setattr(page_actions, "get_table_rows", lambda _p: [object()])
    monkeypatch.setattr(page_actions, "wait_spinner_gone", lambda _p, timeout=15.0: None)
    monkeypatch.setattr(page_actions.time, "sleep", lambda _s: None)

    assert page_actions.go_to_next_page(page, timeout=2.0) is True
    assert next_btn.clicks == 1
    assert last_btn.clicks == 0


def test_collect_one_day_retries_incomplete_pagination_and_transient_empty_page(monkeypatch):
    from agent.yongyou import grade_lookup as lookup, page_actions

    p1_rows = [
        {
            "carNumber": f"苏P1_{i}",
            "ibGradingDef": "精炉料3:100%",
            "materialTypeMax": "86%",
            "ibOnRmimp": "242",
            "afRmimp": str(200 + i),
        }
        for i in range(10)
    ]
    p2_rows = [
        {
            "carNumber": "苏GW9975",
            "ibGradingDef": "精炉料1:100%",
            "materialTypeMax": "100%",
            "ibOnRmimp": "147",
            "afRmimp": "400",
        },
        {
            "carNumber": "苏GA6208",
            "ibGradingDef": "精炉料1:100%",
            "materialTypeMax": "78%",
            "ibOnRmimp": "135",
            "afRmimp": "100",
        },
    ]

    sim = {"attempt": 0, "page": 1, "p2_empty_once": True}

    def fake_apply(_p, _from, _to, **_kwargs):
        sim["attempt"] += 1
        sim["page"] = 1
        return {
            "total_elements": 12,
            "total_pages": 2,
            "page_index": 0,
            "count": 10,
            "plates": [r["carNumber"] for r in p1_rows],
        }

    def fake_rows(_p):
        if sim["page"] == 2 and sim["p2_empty_once"]:
            sim["p2_empty_once"] = False
            return []  # 翻页重绘瞬间短暂为空，不能直接 break 丢掉第 2 页
        return [object()]

    def fake_cell_data(_p):
        return p1_rows if sim["page"] == 1 else p2_rows

    def fake_pag(_p):
        return {
            "present": True,
            "current_page": sim["page"],
            "total_pages": 2,
            "total_count": 12,
            "has_next": sim["page"] < 2,
        }

    def fake_next(_p, **_kwargs):
        # 第 1 次尝试模拟翻页失败（只拿到 10/12 条），应触发当天自动重试
        if sim["attempt"] == 1:
            return False
        if sim["page"] < 2:
            sim["page"] += 1
            return True
        return False

    monkeypatch.setattr(page_actions, "apply_date_filter", fake_apply)
    monkeypatch.setattr(page_actions, "wait_spinner_gone", lambda _p, timeout=20: None)
    monkeypatch.setattr(page_actions, "wait_for_table", lambda _p, timeout=15: [object()])
    monkeypatch.setattr(page_actions, "query_result_state", lambda _p: "rows")
    monkeypatch.setattr(page_actions, "get_table_rows", fake_rows)
    monkeypatch.setattr(page_actions, "get_row_cell_data", fake_cell_data)
    monkeypatch.setattr(page_actions, "get_pagination_info", fake_pag)
    monkeypatch.setattr(page_actions, "go_to_next_page", fake_next)
    monkeypatch.setattr(lookup.time, "sleep", lambda _s: None)

    hits = lookup._collect_one_day(object(), "2026-12-15")
    assert sim["attempt"] == 2
    assert hits is not None
    assert len(hits) == 12
    plates = {h.plate for h in hits}
    assert "苏GW9975" in plates
    assert "苏GA6208" in plates


if __name__ == "__main__":
    test_create_settings()
    test_parse_primary_grade()
    test_is_allowed_grade()
    test_allowed_grades_set()
    test_table_columns()
    test_get_image_filename()
    test_get_plate_from_filename()
    test_format_primary_grade()
    test_index_files_by_suffix()
    test_scale_image()
    test_find_hash()
    test_build_stat_excel()
    print("\nAll yongyou unit smoke tests PASSED")
