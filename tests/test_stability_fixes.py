"""稳定性修复离线回归测试（全 mock/fake，不访问真实业务站点与外网）。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest
import requests

import app as briefme_app
from agent.bxsteel.api_client import ApiClient, BxsteelAuthError
from agent.bxsteel.downloader import iter_download_images
from agent.bxsteel import pipeline as bx_pipeline
from agent.core import SteelCoilAgent
from agent.credentials import (
    CredentialAuthError,
    CredentialStore,
    SAIDI_BINXIN,
    SHENGLONG_SCRAP,
    VerifyResult,
    YONGFENG_PACKING,
    YONGFENG_SCRAP,
    YONGFENG_SINTER_ANALYSIS,
    YONGFENG_UPLOAD,
    verify_yongfeng_sinter_visual,
)
from agent.data_fetcher import VisionAPIClient
from agent.scrap.client import ScrapAuthError, ScrapClient
from agent.shenglong.client import ShenglongClient
from agent.shenglong.downloader import (
    download_truck_images as sl_download_truck_images,
)
from agent.shenglong.models import ShenglongRecord
from agent.task_control import TaskCancelled, cancellation_scope, check_cancelled
from agent.yongfeng import client as yf_sinter_client
from agent.yongfeng.downloader import (
    download_truck_images as yf_download_truck_images,
)
from agent.yongfeng.scrap_align import iter_align_manual
from agent.yongfeng.scrap_client import LOGIN_RETRIES as YF_LOGIN_RETRIES, YongfengScrapClient
from agent.yongfeng.scrap_models import YongfengRecord
from agent.yongfeng.scrap_uploader import (
    AthenaClient,
    _reconcile_pending,
    _record_pending,
    _sleep_cancelable,
    _stop_platform_job,
    plan_day_zips,
    upload_day_zips,
    upload_one_zip,
)
from config.settings import settings


# =====================================================================
# 1. Gradio 6.16 SyncToAsyncIterator + _iter_in_thread 取消与队列测试
# =====================================================================
def test_gradio_sync_to_async_iterator_no_contextvar_error_on_normal_and_cancel():
    """验证显式传递 cancel_event 在 Gradio SyncToAsyncIterator 下正常结束与 aclose 均不抛 ContextVar ValueError。"""
    import gradio.utils as gu

    observed: list[tuple[str, bool]] = []
    worker_cancelled = threading.Event()
    worker_started = threading.Event()
    worker_exited = threading.Event()

    def inner_route(*, cancel_event: threading.Event):
        def _bg():
            try:
                with cancellation_scope(cancel_event):
                    worker_started.set()
                    for _ in range(50):
                        check_cancelled()
                        time.sleep(0.02)
            except TaskCancelled:
                worker_cancelled.set()
            finally:
                worker_exited.set()

        t = threading.Thread(target=_bg, daemon=True)
        t.start()
        worker_started.wait(timeout=1.0)
        try:
            yield ("step1", cancel_event.is_set())
            yield ("step2", cancel_event.is_set())
        except GeneratorExit:
            cancel_event.set()
            t.join(timeout=1.0)
            raise
        t.join(timeout=1.0)

    def wrapper(mode: str, holder: dict):
        ev = threading.Event()
        holder["event"] = ev
        completed = False
        try:
            if mode == "normal":
                yield "a"
                yield "b"
            else:
                yield from inner_route(cancel_event=ev)
            completed = True
        finally:
            if not completed:
                ev.set()

    async def _run():
        # 正常结束不应置位 cancel_event，也不应抛 ValueError
        h1: dict = {}
        it1 = gu.SyncToAsyncIterator(wrapper("normal", h1), limiter=None)
        items = [item async for item in it1]
        assert items == ["a", "b"]
        assert h1["event"].is_set() is False

        # 中途 aclose() 应置位 cancel_event 并让后台 worker 退出，无 ContextVar ValueError
        h2: dict = {}
        it2 = gu.SyncToAsyncIterator(wrapper("cancel", h2), limiter=None)
        first = await it2.__anext__()
        observed.append(first)
        await it2.aclose()
        assert h2["event"].is_set() is True
        assert worker_exited.wait(timeout=1.5)
        assert worker_cancelled.is_set() is True

    asyncio.run(_run())
    assert observed == [("step1", False)]


def test_iter_in_thread_full_queue_cancel_exits_promptly_without_race():
    """队列写满(>16)时关闭外层生成器，worker 应在短时间内退出且不报 generator already executing。"""
    worker_closed = threading.Event()
    worker_thread_id: dict[str, int] = {}
    close_thread_id: dict[str, int] = {}
    produced = {"n": 0}
    cancel_ev = threading.Event()

    def noisy_gen():
        worker_thread_id["id"] = threading.get_ident()
        try:
            for i in range(200):
                produced["n"] = i + 1
                yield i
        finally:
            close_thread_id["id"] = threading.get_ident()
            worker_closed.set()

    gen = briefme_app._iter_in_thread(
        noisy_gen, poll_interval=0.05, cancel_event=cancel_ev
    )
    first = next(gen)
    assert first == 0
    # 等待 worker 把有界队列(maxsize=16)填满并进入等待状态
    deadline = time.monotonic() + 1.0
    while produced["n"] < 17 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert produced["n"] >= 17

    t0 = time.monotonic()
    gen.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5
    assert cancel_ev.is_set() is True
    assert worker_closed.wait(timeout=1.0)
    # 确认 iterator.close() 是在 worker 自己线程执行的，没有跨线程 close
    assert close_thread_id["id"] == worker_thread_id["id"]


def test_iter_in_thread_normal_completion_does_not_set_cancel_event():
    cancel_ev = threading.Event()
    got = [
        item
        for item in briefme_app._iter_in_thread(
            lambda: iter([{"k": 1}, {"k": 2}]),
            poll_interval=0.05,
            cancel_event=cancel_ev,
        )
        if item is not None
    ]
    assert got == [{"k": 1}, {"k": 2}]
    assert cancel_ev.is_set() is False


def test_verify_and_save_modal_creds_respects_cancel_event_and_does_not_save(
    tmp_path: Path, monkeypatch
):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setattr(
        briefme_app, "UI_PREFERENCES_PATH", tmp_path / "preferences.json"
    )
    cancel_ev = threading.Event()

    def slow_verifier(sys_id, u, p):
        # 模拟校验期间用户点击停止
        cancel_ev.set()
        return VerifyResult(ok=True, system_id=sys_id, message="ok")

    modal_state = {"mode": "task", "systems": [SAIDI_BINXIN], "verified": {}}
    with pytest.raises(TaskCancelled):
        briefme_app._verify_and_save_modal_creds(
            modal_state,
            remember=True,
            verifier=slow_verifier,
            inputs_map={SAIDI_BINXIN: ("u1", "p1")},
            cancel_event=cancel_ev,
        )
    assert CredentialStore(cred_file).get_saved(SAIDI_BINXIN) is None


# =====================================================================
# 2. agent/core.py TaskCancelled 不被 _tool_* 吞掉 & 不二次调 LLM
# =====================================================================
def test_agent_chat_tool_cancellation_not_swallowed_and_skips_second_llm(
    tmp_path: Path, monkeypatch
):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setattr(
        briefme_app, "UI_PREFERENCES_PATH", tmp_path / "preferences.json"
    )
    CredentialStore(cred_file).save(SAIDI_BINXIN, "u1", "p1")

    ag = SteelCoilAgent()
    llm_calls = {"n": 0}

    def fake_create(**_kw):
        llm_calls["n"] += 1
        tc = SimpleNamespace(
            id="call_cancel_1",
            function=SimpleNamespace(
                name="bxsteel_download_images",
                arguments=json.dumps(
                    {
                        "start_date": "2026-12-01",
                        "end_date": "2026-12-01",
                        "output_dir": str(tmp_path / "out"),
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))]
        )

    ag.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )

    cancel_ev = threading.Event()

    def fake_dl(**_kw):
        cancel_ev.set()
        check_cancelled()
        return {}

    monkeypatch.setattr(
        "agent.core.download_binxin_images_by_date_range", fake_dl
    )

    session = {"vpn_state": "unknown", "messages": []}
    reply, session = ag.chat(
        "下载 2026-12-01 的【镔鑫】球机原图",
        session,
        cancel_event=cancel_ev,
    )
    ag.close()
    assert llm_calls["n"] == 1
    assert "停止" in reply
    assert session.get("_run_cancelled") is True
    assert session.get("pending_auth") is None


# =====================================================================
# 3. 镔鑫 ApiClient 单次重登 / 非 JSON / 超时不误判 & downloader 契约
# =====================================================================
class _MockResp:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data=None,
        text: str = "",
        content: bytes | None = None,
        cookies: dict | None = None,
    ):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
        self.content = content if content is not None else self.text.encode("utf-8")
        self.cookies = cookies or {}
        self.headers = {"Content-Type": "application/json" if json_data is not None else "text/html"}
        self.url = "http://mock.local"

    def json(self):
        if self._json_data is None:
            raise ValueError("not json")
        return self._json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def iter_content(self, chunk_size=65536):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


def test_bxsteel_ensure_login_expired_cache_wrong_password_logs_in_once(tmp_path: Path):
    token_file = tmp_path / "bx_tok.json"
    cli = ApiClient(base_url="http://mock.local", token="stale-tok")
    cli.save_token(token_file, username="u1")

    cli2 = ApiClient(base_url="http://mock.local")
    login_calls = {"n": 0}
    req_calls = {"n": 0}

    def fake_request(**_kw):
        req_calls["n"] += 1
        return _MockResp(status_code=401, text="<html>Unauthorized</html>")

    def fake_post(*_a, **_kw):
        login_calls["n"] += 1
        return _MockResp(
            status_code=200,
            json_data={"meta": {"success": False, "code": 500, "message": "工号或密码错误"}},
        )

    cli2.session.request = fake_request
    cli2.session.post = fake_post

    with pytest.raises(BxsteelAuthError, match="工号或密码错误"):
        cli2.ensure_login("u1", "bad-pw", token_file=token_file)

    assert req_calls["n"] == 1
    assert login_calls["n"] == 1
    assert not token_file.exists()


def test_bxsteel_request_reauth_at_most_once_and_handles_non_json_and_timeout(tmp_path: Path):
    token_file = tmp_path / "bx_tok.json"
    cli = ApiClient(
        base_url="http://mock.local",
        token="old",
        username="u1",
        password="p1",
        token_file=token_file,
    )

    # 场景 1: 业务请求先 401（字符串 code="401"），重登 1 次后成功
    seq = [
        _MockResp(status_code=200, json_data={"meta": {"success": False, "code": "401", "message": "未登录"}}),
        _MockResp(status_code=200, json_data={"meta": {"success": True}, "data": {"ok": 1}}),
    ]
    login_n = {"n": 0}
    req_n = {"n": 0}

    def fake_req(**_kw):
        req_n["n"] += 1
        return seq.pop(0)

    def fake_post(*_a, **_kw):
        login_n["n"] += 1
        return _MockResp(
            status_code=200,
            json_data={"meta": {"success": True}, "data": {"tokenValue": "fresh-tok"}},
        )

    cli.session.request = fake_req
    cli.session.post = fake_post
    assert cli._request("GET", "/x") == {"ok": 1}
    assert login_n["n"] == 1
    assert req_n["n"] == 2

    # 场景 2: 重登后仍返回非 JSON 401 -> 抛 BxsteelAuthError（不抛 JSONDecodeError），不循环
    login_n["n"] = 0
    req_n["n"] = 0
    cli.session.request = lambda **_kw: (
        req_n.__setitem__("n", req_n["n"] + 1) or _MockResp(status_code=401, text="<html>login</html>")
    )
    with pytest.raises(BxsteelAuthError):
        cli._request("GET", "/x")
    assert login_n["n"] == 1
    assert req_n["n"] == 2

    # 场景 3: 502 HTML -> 抛 RuntimeError，不抛 BxsteelAuthError/JSONDecodeError
    cli.session.request = lambda **_kw: _MockResp(status_code=502, text="<html>Bad Gateway</html>")
    with pytest.raises(RuntimeError) as exc_502:
        cli._request("GET", "/x")
    assert not isinstance(exc_502.value, BxsteelAuthError)

    # 场景 4: 连接超时 -> 抛 RuntimeError，不抛 BxsteelAuthError
    def raise_timeout(**_kw):
        raise requests.Timeout("connect timed out")

    cli.session.request = raise_timeout
    with pytest.raises(RuntimeError) as exc_to:
        cli._request("GET", "/x")
    assert not isinstance(exc_to.value, BxsteelAuthError)


def test_bxsteel_downloader_loop_limit_external_client_and_fetch_day_auth(tmp_path: Path):
    class _FakeBxClient:
        def __init__(self, fail_list_auth: bool = False):
            self.fail_list_auth = fail_list_auth
            self.downloaded: list[str] = []
            self.ensure_login_called = False

        def ensure_login(self, *a, **kw):
            self.ensure_login_called = True
            raise AssertionError("外部已登录 client 不应强行调用 ensure_login")

        def iter_judgments_by_date(self, start, end, page_size=50):
            if self.fail_list_auth:
                raise BxsteelAuthError("token 过期")
            yield {"flowCode": "f1", "carNumber": "苏A00001", "stationNumber": 1, "checkStartTime": "2026-12-01 08:00:00"}
            yield {"flowCode": "f2", "carNumber": "苏A00002", "stationNumber": 2, "checkStartTime": "2026-12-01 09:00:00"}

        def get_check_detail(self, flow_code):
            return {
                "carNumber": "苏A00001" if flow_code == "f1" else "苏A00002",
                "stationNumber": 1,
                "manualCheck": {"manualResults": "重废1 100%"},
                "oneCheckSummaryDTOList": [
                    {"accTimestamp": "2026-12-01 08:00:01", "originImageUrl": f"http://img/{flow_code}.jpg"}
                ],
            }

        def download_image(self, url, dest: Path):
            self.downloaded.append(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"\xff\xd8\xff\xe0demo")
            return 8

    # 1. 两辆车都必须进入下载循环（验证缩进修复）
    c1 = _FakeBxClient()
    rep = bx_pipeline.run_for_day(c1, "2026-12-01", tmp_path / "all", tmp_path / "cache")
    assert rep.processed == 2
    assert rep.saved_files == 2
    assert len(c1.downloaded) == 2
    assert c1.ensure_login_called is False

    # 2. limit=1 仅处理 1 辆车
    c2 = _FakeBxClient()
    rep_lim = bx_pipeline.run_for_day(c2, "2026-12-01", tmp_path / "lim", tmp_path / "cache", limit=1)
    assert rep_lim.processed == 1
    assert len(c2.downloaded) == 1

    # 3. fetch_day 抛 BxsteelAuthError 必须转为 CredentialAuthError(SAIDI_BINXIN)
    c3 = _FakeBxClient(fail_list_auth=True)
    with pytest.raises(CredentialAuthError) as auth_exc:
        list(iter_download_images(dates=["2026-12-01"], output_dir=tmp_path / "auth", client=c3))
    assert auth_exc.value.system_id == SAIDI_BINXIN


def test_bxsteel_owned_client_session_closed_when_ensure_login_fails(
    tmp_path: Path, monkeypatch
):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setattr(
        briefme_app, "UI_PREFERENCES_PATH", tmp_path / "preferences.json"
    )
    CredentialStore(cred_file).save(SAIDI_BINXIN, "u1", "p1")

    closed = {"n": 0}

    class _FakeSession:
        def close(self):
            closed["n"] += 1

    class _FailLoginClient:
        def __init__(self, *a, **kw):
            self.session = _FakeSession()

        def ensure_login(self, *a, **kw):
            raise BxsteelAuthError("密码错")

    monkeypatch.setattr("agent.bxsteel.downloader.ApiClient", _FailLoginClient)
    with pytest.raises(CredentialAuthError) as exc:
        list(iter_download_images(dates=["2026-12-01"], output_dir=tmp_path / "o"))
    assert exc.value.system_id == SAIDI_BINXIN
    assert closed["n"] == 1


# =====================================================================
# 4. 盛隆 / 永锋 / 镔鑫统计 / 打包带 / 上传 / 对齐 / 校验 认证与取消测试
# =====================================================================
def test_shenglong_client_and_downloader_propagate_auth_error(tmp_path: Path):
    cli = ShenglongClient(employee_id="u", password="p")
    cli._token = "tok"
    login_n = {"n": 0}

    def fake_login():
        login_n["n"] += 1
        cli._token = "tok2"

    cli.login = fake_login
    cli._client.request = lambda *a, **kw: _MockResp(status_code=401)
    try:
        with pytest.raises(CredentialAuthError) as exc:
            cli._request_authed("GET", "http://mock/api")
        assert exc.value.system_id == SHENGLONG_SCRAP
        assert login_n["n"] == 1

        # 单图下载持续 401 必须透传 CredentialAuthError，不得吞入 failed_files
        cli._client.get = lambda *a, **kw: _MockResp(status_code=401)
        rec = ShenglongRecord(
            flow_code="fl1",
            car_number="桂A1",
            station_number=1,
            create_time="2026-12-01 08:00:00",
        )
        detail = {
            "manualCheckResultVO": {"avgResult": "重废1(100%)"},
            "totalCheckResult": {
                "oneCheckSummaryDTOList": [
                    {"originImageUrl": "http://mock/a.jpg", "accTimestamp": "1"}
                ]
            },
        }
        with pytest.raises(CredentialAuthError) as exc_img:
            sl_download_truck_images(cli, rec, detail, "2026-12-01", tmp_path, 1)
        assert exc_img.value.system_id == SHENGLONG_SCRAP
    finally:
        cli.close()


def test_yongfeng_scrap_client_and_downloader_propagate_auth_error(tmp_path: Path):
    assert YF_LOGIN_RETRIES == 1
    cli = YongfengScrapClient(employee_id="u", password="p")
    cli.token = "tok"
    cli.login = lambda: None
    cli.session.request = lambda *a, **kw: _MockResp(
        status_code=200,
        json_data={"meta": {"success": False, "code": "401", "message": "未登录"}},
    )
    try:
        with pytest.raises(CredentialAuthError) as exc:
            cli._request_json("GET", "/x")
        assert exc.value.system_id == YONGFENG_SCRAP

        # 单图下载：网络异常重登抛 CredentialAuthError 时不得被 swallow
        cli.session.get = lambda *a, **kw: (_ for _ in ()).throw(requests.ConnectionError("drop"))

        def fail_relogin():
            raise CredentialAuthError(YONGFENG_SCRAP, "密码已改")

        cli.login = fail_relogin
        rec = YongfengRecord(
            flow_code="fl1",
            car_number="鲁A1",
            station_number=1,
            create_time="2026-12-01 08:00:00",
            raw={},
        )
        detail = {
            "manualCheckResultVO": {"avgResult": "重废Ⅰ(100%)"},
            "totalCheckResult": {
                "oneCheckSummaryDTOList": [
                    {"originImageUrl": "http://mock/a.jpg", "accTimestamp": "1"}
                ]
            },
        }
        with pytest.raises(CredentialAuthError) as exc_img:
            yf_download_truck_images(cli, rec, detail, "2026-12-01", tmp_path, 1)
        assert exc_img.value.system_id == YONGFENG_SCRAP
    finally:
        cli.close()


def test_yongfeng_sinter_client_preserves_login_and_propagates_auth(monkeypatch):
    closed_sessions: list[str] = []

    class _FakeSess:
        def __init__(self, tag):
            self.tag = tag

        def close(self):
            closed_sessions.append(self.tag)

    seen_auths: list[dict] = []

    monkeypatch.setattr(
        yf_sinter_client,
        "_login_analysis",
        lambda _cfg: {"cookie": "c=ok", "token": "real-tok"},
    )
    monkeypatch.setattr(
        yf_sinter_client,
        "_login_visual",
        lambda _cfg, idx: (_FakeSess(f"v{idx}"), {"cookie": f"vc{idx}=1", "token": "", "satoken": ""}),
    )

    def fake_fetch_manual(_cfg, _code, _st, _et, auth=None):
        seen_auths.append(dict(auth or {}))
        return []

    monkeypatch.setattr(yf_sinter_client, "_fetch_manual", fake_fetch_manual)
    monkeypatch.setattr(yf_sinter_client, "_fetch_visual", lambda *a, **kw: [])

    cfg = yf_sinter_client.HttpConfig(
        analysis_cookie="old", analysis_token="old-tok", visual_account="u", visual_password="p"
    )
    raw = yf_sinter_client.fetch_raw_data(cfg, "m1", "m2", "2026-12-01 00:00:00", "2026-12-01 23:59:59")
    # 确认分析登录成功后没有被第 304 行空 fallback 覆盖
    assert raw["login"]["analysis"] == {"cookie": "c=ok", "token": "real-tok"}
    assert seen_auths[0]["token"] == "real-tok"
    assert closed_sessions == ["v1", "v2"]

    # 分析登录抛 CredentialAuthError 必须上抛
    monkeypatch.setattr(
        yf_sinter_client,
        "_login_analysis",
        lambda _cfg: (_ for _ in ()).throw(CredentialAuthError(YONGFENG_SINTER_ANALYSIS, "密码错")),
    )
    with pytest.raises(CredentialAuthError) as exc:
        yf_sinter_client.fetch_raw_data(cfg, "m1", "m2", "2026-12-01 00:00:00", "2026-12-01 23:59:59")
    assert exc.value.system_id == YONGFENG_SINTER_ANALYSIS


def test_yongfeng_uploader_auth_propagation_and_cancellation(tmp_path: Path):
    datasets = tmp_path / "2026-12-01" / "datasets"
    datasets.mkdir(parents=True)
    zp = datasets / "重废1_实例分割数据集.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("images/a.jpg", b"x")

    # 1. _reconcile_pending 不得吞 CredentialAuthError
    _record_pending(zp, "永锋-重废1", 777, 42)

    class _AuthFailJobClient(AthenaClient):
        def __init__(self):
            self.cfg = settings.yongfeng_upload

        def get_job_status(self, job_id: int):
            raise CredentialAuthError(YONGFENG_UPLOAD, "token 过期")

    with pytest.raises(CredentialAuthError) as exc1:
        _reconcile_pending(_AuthFailJobClient(), datasets)
    assert exc1.value.system_id == YONGFENG_UPLOAD

    # 2. upload_one_zip 的 wait_job 抛 CredentialAuthError 必须上抛（不能变成 failed/retry_pending）
    class _WaitAuthClient(AthenaClient):
        def __init__(self):
            self.cfg = settings.yongfeng_upload

        def search_dataset_id(self, name):
            return 42

        def find_running_import_job(self, did):
            return None

        def get_upload_signature(self, did):
            return {"key": "k1", "endpoint": "http://e", "access_key": "a", "secret_key": "s", "bucket": "b"}

        def put_zip_to_minio(self, sig, path):
            return None

        def create_import_job(self, did, key):
            return 888

        def wait_job(self, job_id):
            raise CredentialAuthError(YONGFENG_UPLOAD, "鉴权失效")

    plan = plan_day_zips(datasets)[0]
    with pytest.raises(CredentialAuthError) as exc2:
        upload_one_zip(plan, _WaitAuthClient())
    assert exc2.value.system_id == YONGFENG_UPLOAD

    # 3. _stop_platform_job 不得吞 CredentialAuthError
    class _StopAuthClient(AthenaClient):
        def __init__(self):
            self.cfg = settings.yongfeng_upload

        def stop_job(self, did, jid):
            raise CredentialAuthError(YONGFENG_UPLOAD, "鉴权失效")

    with pytest.raises(CredentialAuthError):
        _stop_platform_job(_StopAuthClient(), "永锋-重废1", 42, 888, own_job=True)

    # 4. AthenaClient._request 持续 401/403 抛 CredentialAuthError
    athena = AthenaClient()
    athena._token = "tok"
    athena.login = lambda: "tok2"
    athena._session.request = lambda *a, **kw: _MockResp(status_code=401)
    try:
        with pytest.raises(CredentialAuthError) as exc3:
            athena._request("get", "devel/datasets/")
        assert exc3.value.system_id == YONGFENG_UPLOAD
    finally:
        athena.close()

    # 5. _sleep_cancelable 与 upload_day_zips 响应取消
    cancel_ev = threading.Event()
    with cancellation_scope(cancel_ev):
        cancel_ev.set()
        with pytest.raises(TaskCancelled):
            _sleep_cancelable(10.0)
        with pytest.raises(TaskCancelled):
            upload_day_zips(tmp_path / "2026-12-01", client=_AuthFailJobClient())


def test_scrap_and_packing_clients_and_sinter_verifier_auth_classification():
    # ScrapClient: 业务 code="401" 重登后仍失效 -> 抛 ScrapAuthError，build_daily_stats 不吞
    sc = ScrapClient(employee_id="u", password="p")
    sc._sa_token = "t"
    sc.login = lambda: None
    sc._client.request = lambda *a, **kw: _MockResp(
        status_code=200,
        json_data={"meta": {"success": False, "code": "401", "message": "未登录"}},
    )
    try:
        with pytest.raises(ScrapAuthError):
            sc._request_authed("GET", "http://mock/fcs")
    finally:
        sc.close()

    # VisionAPIClient: 持续未登录抛 CredentialAuthError(YONGFENG_PACKING)，不静默返回 []
    vc = VisionAPIClient()
    vc._logged_in = True
    vc._ensure_login = lambda: None
    vc._client.post = lambda *a, **kw: _MockResp(
        status_code=200, json_data={"success": False, "code": "401", "message": "未登录"}
    )
    try:
        with pytest.raises(CredentialAuthError) as exc_p:
            vc.get_history_records("2026-12-01")
        assert exc_p.value.system_id == YONGFENG_PACKING
    finally:
        vc._client.close()

    # verify_yongfeng_sinter_visual: HTTP 502 不应标为 is_auth_error=True
    class _FakeHttpxClient:
        cookies = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def get(self, url, **_kw):
            return _MockResp(status_code=502, text="Bad Gateway")

    from agent import credentials as creds_mod

    orig = creds_mod._http_client
    creds_mod._http_client = lambda _t: _FakeHttpxClient()
    try:
        vr = verify_yongfeng_sinter_visual("u", "p", base_url="http://mock")
        assert vr.ok is False
        assert vr.is_auth_error is False
    finally:
        creds_mod._http_client = orig


def test_ui_upload_and_align_precheck_set_pending_auth_with_reason(
    tmp_path: Path, monkeypatch
):
    """验证 UI 的 upload_yongfeng_handler 与 align_manual_handler 缺凭证时不报 NameError/TypeError。"""
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setattr(
        briefme_app, "UI_PREFERENCES_PATH", tmp_path / "preferences.json"
    )
    monkeypatch.setattr(
        settings,
        "yongfeng_upload",
        replace(settings.yongfeng_upload, username="", password=""),
    )
    monkeypatch.setattr(
        settings,
        "yongfeng_scrap",
        replace(settings.yongfeng_scrap, employee_id="", password=""),
    )

    demo = briefme_app.build_ui()
    # 找到绑定在 submit_btn.click().then(...) 上的 _cancelled_route_handler
    route_fns = [
        dep.fn
        for dep in demo.fns.values()
        if getattr(dep.fn, "__name__", "") == "_cancelled_route_handler"
    ]
    assert route_fns, "未找到 _cancelled_route_handler"
    route_fn = route_fns[0]

    # 1. 永锋上传预检（通过真实 Gradio SyncToAsyncIterator 驱动，顺便验证无跨 Context 崩溃）
    import gradio.utils as gu

    async def _collect_via_gradio(gen):
        it = gu.SyncToAsyncIterator(gen, limiter=None)
        return [frame async for frame in it]

    sess1 = {"vpn_state": "unknown", "messages": []}
    hist1 = [{"role": "user", "content": "上传 2026-12-01 的【永锋】数据集"}]
    frames1 = asyncio.run(
        _collect_via_gradio(
            route_fn(
                "",
                hist1,
                sess1,
                str(tmp_path),
                None,
                "永锋钢铁",
                "废钢检判",
                "",
            )
        )
    )
    final_sess1 = frames1[-1][2]
    pending1 = final_sess1.get("pending_auth")
    assert pending1 is not None
    assert pending1["systems"] == [YONGFENG_UPLOAD]
    assert pending1["tool_name"] == "upload_yongfeng_datasets"
    assert pending1["reason"]

    # 2. 永锋人工对齐预检（同样通过 SyncToAsyncIterator 驱动）
    manual_xlsx = tmp_path / "manual.xlsx"
    manual_xlsx.write_bytes(b"PK\x03\x04dummy")
    sess2 = {"vpn_state": "unknown", "messages": []}
    hist2 = [{"role": "user", "content": f"对齐【永锋】废钢视觉质检实绩和人工检判结果 {manual_xlsx}"}]
    frames2 = asyncio.run(
        _collect_via_gradio(
            route_fn(
                "",
                hist2,
                sess2,
                str(tmp_path),
                str(manual_xlsx),
                "永锋钢铁",
                "废钢检判",
                "",
            )
        )
    )
    final_sess2 = frames2[-1][2]
    pending2 = final_sess2.get("pending_auth")
    assert pending2 is not None
    assert pending2["systems"] == [YONGFENG_SCRAP]
    assert pending2["tool_name"] == "yongfeng_align_scrap_manual"
    assert pending2["reason"]


def test_yongfeng_align_respects_cancellation(tmp_path: Path):
    cancel_ev = threading.Event()
    with cancellation_scope(cancel_ev):
        cancel_ev.set()
        with pytest.raises(TaskCancelled):
            list(iter_align_manual(str(tmp_path / "nonexistent.xlsx")))
