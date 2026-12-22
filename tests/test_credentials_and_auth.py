"""本地凭证库、登录校验、过期重弹与独立登录弹窗单元测试（不访问真实网络）。"""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from agent.credentials import (
    CREDENTIAL_SPECS,
    CredentialAuthError,
    CredentialStore,
    SAIDI_BINXIN,
    SHENGLONG_SCRAP,
    SYSTEM_ORDER,
    VerifyResult,
    YONGFENG_PACKING,
    YONGFENG_SCRAP,
    YONGFENG_SINTER_ANALYSIS,
    YONGFENG_SINTER_VISUAL,
    YONGFENG_UPLOAD,
    YONGYOU_BINXIN,
)
from agent.scrap.client import ScrapAuthError, ScrapClient
from config.settings import settings


# =====================================================================
# 1. 本地凭证库（保存、读取、DPAPI 加密、失效、.env 兜底与优先级）
# =====================================================================
def test_credential_store_save_load_and_invalidate(tmp_path: Path):
    store = CredentialStore(tmp_path / "credentials.json")
    assert store.get_saved(SAIDI_BINXIN) is None

    store.save(SAIDI_BINXIN, "090001", "Sec#1234")
    rec = store.get_saved(SAIDI_BINXIN)
    assert rec is not None
    assert rec.username == "090001"
    assert rec.password == "Sec#1234"
    assert rec.source == "local"

    # Windows 上走 DPAPI 加密，文件内不应出现明文密码
    raw_text = (tmp_path / "credentials.json").read_text(encoding="utf-8")
    if sys.platform == "win32":
        assert "Sec#1234" not in raw_text
        assert '"encoding": "dpapi"' in raw_text

    # 密码过期/错误失效后：密码被清，但账号名保留用于弹窗预填
    store.invalidate_password(SAIDI_BINXIN)
    assert store.get_saved(SAIDI_BINXIN) is None
    assert store.get_saved_username(SAIDI_BINXIN) == "090001"

    # 更新新密码覆盖保存
    store.save(SAIDI_BINXIN, "090001", "NewPass999")
    rec2 = store.get_saved(SAIDI_BINXIN)
    assert rec2 is not None and rec2.password == "NewPass999"

    store.clear_all()
    assert store.get_saved(SAIDI_BINXIN) is None
    assert store.get_saved_username(SAIDI_BINXIN) == ""


def test_local_vault_overrides_env_fallback(tmp_path: Path, monkeypatch):
    store = CredentialStore(tmp_path / "credentials.json")
    monkeypatch.setattr(
        settings,
        "scrap",
        replace(settings.scrap, employee_id="env_user", password="env_old_password"),
    )

    # 本地未保存时兼容回退 .env
    eff_env = store.get_effective(SAIDI_BINXIN)
    assert eff_env is not None
    assert eff_env.source == "env"
    assert eff_env.username == "env_user"
    assert eff_env.password == "env_old_password"

    # 一旦通过弹窗保存了本地新密码，优先使用本地，不再受旧 .env 影响
    store.save(SAIDI_BINXIN, "local_user", "local_new_password")
    eff_local = store.get_effective(SAIDI_BINXIN)
    assert eff_local is not None
    assert eff_local.source == "local"
    assert eff_local.username == "local_user"
    assert eff_local.password == "local_new_password"


# =====================================================================
# 2. ScrapClient 登录鉴权失败不盲目重试 + tokenInfo.tokenValue 兼容
# =====================================================================
def test_scrap_client_auth_error_fails_fast_without_retrying():
    client = ScrapClient(employee_id="000001", password="wrong")
    calls = {"n": 0}

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"meta": {"success": False, "code": 500, "message": "工号或密码错误"}}

    def fake_post(*args, **kwargs):
        calls["n"] += 1
        return _Resp()

    client._client.post = fake_post
    try:
        with pytest.raises(ScrapAuthError, match="工号或密码错误"):
            client.login()
        assert calls["n"] == 1
    finally:
        client.close()


def test_scrap_client_extracts_token_info_token_value():
    client = ScrapClient(employee_id="090001", password="ok")

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "meta": {"success": True, "code": 200},
                "data": {"tokenInfo": {"tokenValue": "tok-abc-123456"}},
            }

    client._client.post = lambda *a, **kw: _Resp()
    try:
        client.login()
        assert client._sa_token == "tok-abc-123456"
    finally:
        client.close()


# =====================================================================
# 3. SteelCoilAgent 统一认证生命周期（缺密弹窗 / 有密直跑 / 过期重弹 / 续跑登记产物）
# =====================================================================
def _make_fake_llm_tool_response(func_name: str, args: dict):
    tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(
            name=func_name,
            arguments=json.dumps(args, ensure_ascii=False),
        ),
    )
    msg = SimpleNamespace(content="", tool_calls=[tc])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def _make_fake_llm_text_response(text: str):
    msg = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


@pytest.mark.parametrize("tool,message", [
    ("upload_yongfeng_datasets", "取消上传永锋数据集"),
    ("download_shenglong_images", "别下载盛隆检判原图"),
    ("download_yongfeng_images", "永锋检判原图只下载到本地，不要同步远程"),
    ("bxsteel_download_images", "有没有下载镔鑫球机图"),
    ("yongyou_download_images", "不要下载用友图片"),
    ("download_abnormal_images", "导出镔鑫报表，不要下载错判图"),
])
def test_forced_llm_tool_and_auth_resume_blocked_before_preflight(monkeypatch, tool, message):
    from unittest.mock import Mock
    from agent.core import SteelCoilAgent, credential_store

    ag = SteelCoilAgent()
    ag.client = Mock()
    create = ag.client.chat.completions.create
    create.return_value = _make_fake_llm_tool_response(tool, {})
    unexpected = Mock(side_effect=AssertionError("被拦截的操作不应触发预检或业务调用"))
    monkeypatch.setattr(ag.vpn, "check_connectivity", unexpected)
    monkeypatch.setattr(credential_store, "missing_systems", unexpected)
    for method in ("_tool_download_shenglong_images", "_tool_download_yongfeng_images",
                   "_tool_upload_yongfeng_datasets", "_tool_bxsteel_download_images",
                   "_tool_yongyou_download_images", "_tool_download_abnormal_images"):
        monkeypatch.setattr(ag, method, unexpected)
    try:
        session = {"messages": []}
        reply, session = ag._process_message(message, session)
        create.assert_called_once()
        assert "未" in reply and session["messages"] == []
        assert ag._execute_tool_by_name(tool, {}, user_message=message)["error"]
        session["pending_auth"] = {"tool_name": tool, "user_message": message}
        reply, session = ag.resume_pending_auth(session)
        assert "未" in reply and "pending_auth" not in session
        unexpected.assert_not_called()
    finally:
        ag.close()


def test_ui_denied_upload_does_not_fall_through_to_agent(tmp_path, monkeypatch):
    import app
    from unittest.mock import Mock

    blocked = Mock(side_effect=AssertionError("不允许预检、调用模型或上传"))
    monkeypatch.setattr(app.credential_store, "missing_systems", blocked)
    monkeypatch.setattr(app.SteelCoilAgent, "chat", blocked)
    monkeypatch.setattr(app, "iter_upload_zips_for_dates", blocked)
    monkeypatch.setattr(app, "_save_download_dir_preference", lambda _: None)
    monkeypatch.setattr("agent.artifacts.ARTIFACT_HISTORY_PATH", tmp_path / "history.json")
    demo = app.build_ui()
    route = next(dep.fn for dep in demo.fns.values()
                 if getattr(dep.fn, "__name__", "") == "_cancelled_route_handler")
    for message in ("永锋 2026-09-01 的数据集上传成功了吗？",
                    "只上传永锋数据集 2026-09-01，不要上传 2026-09-02"):
        history = [{"role": "user", "content": message}]
        frames = list(route("", history, {}, str(tmp_path), None, "永锋钢铁", "废钢检判", ""))
        assert "未" in str(frames[-1][0][-1]["content"])
        assert not frames[-1][2].get("pending_auth")
    blocked.assert_not_called()


def test_agent_missing_creds_sets_pending_auth_without_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    monkeypatch.setattr(
        settings,
        "scrap",
        replace(settings.scrap, employee_id="", password=""),
    )

    from agent.core import SteelCoilAgent

    ag = SteelCoilAgent()
    ag.client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kw: _make_fake_llm_tool_response(
                    "scrap_inlet_outlet",
                    {"start_date": "2026-12-01", "end_date": "2026-12-07"},
                )
            )
        )
    )
    session = {"vpn_state": "unknown", "messages": []}
    reply, session = ag.chat("生成 2026-12-01 到 2026-12-07 赛迪用友料型表", session)

    assert "登录窗口" in reply
    pending = session.get("pending_auth")
    assert pending is not None
    assert pending["systems"] == [SAIDI_BINXIN, YONGYOU_BINXIN]
    assert pending["tool_name"] == "scrap_inlet_outlet"
    assert pending["tool_args"]["start_date"] == "2026-12-01"


def test_agent_saved_creds_runs_directly_without_popup(tmp_path: Path, monkeypatch):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    store = CredentialStore(cred_file)
    store.save(SAIDI_BINXIN, "090001", "saidi_ok")
    store.save(YONGYOU_BINXIN, "yy001", "yy_ok")

    from agent.core import SteelCoilAgent

    ag = SteelCoilAgent()
    llm_calls = {"n": 0}

    def fake_create(**kw):
        llm_calls["n"] += 1
        if llm_calls["n"] == 1:
            return _make_fake_llm_tool_response(
                "scrap_inlet_outlet",
                {"start_date": "2026-12-01", "end_date": "2026-12-01"},
            )
        return _make_fake_llm_text_response("报表已生成：downloads/scrap/demo.xlsx")

    ag.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )
    called_tool = {}

    def fake_inlet(start, end, *args, **kwargs):
        called_tool["dates"] = (start, end)
        return {
            "site": "镔鑫钢铁",
            "xlsx_path": str(tmp_path / "demo.xlsx"),
            "summary_text": "赛迪用友料型表完成",
        }

    ag._tool_scrap_inlet_outlet = fake_inlet
    session = {"vpn_state": "unknown", "messages": []}
    reply, session = ag.chat("生成 2026-12-01 赛迪用友料型表", session)

    assert session.get("pending_auth") is None
    assert called_tool["dates"] == ("2026-12-01", "2026-12-01")
    assert "demo.xlsx" in reply


def test_agent_expired_saved_password_triggers_reauth_popup_and_resumes(
    tmp_path: Path, monkeypatch
):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    store = CredentialStore(cred_file)
    store.save(SAIDI_BINXIN, "090001", "old_expired_pw")
    store.save(YONGYOU_BINXIN, "yy001", "yy_ok")

    from agent.core import SteelCoilAgent

    ag = SteelCoilAgent()
    ag.client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kw: _make_fake_llm_tool_response(
                    "scrap_inlet_outlet",
                    {"start_date": "2026-12-01", "end_date": "2026-12-01"},
                )
            )
        )
    )

    out_xlsx = tmp_path / "镔鑫料型_inlet_outlet_2026-12-01.xlsx"
    out_xlsx.write_bytes(b"PK\x03\x04dummy")

    def fake_inlet(start, end, *args, **kwargs):
        rec = store.get_effective(SAIDI_BINXIN)
        if rec is None or rec.password == "old_expired_pw":
            raise CredentialAuthError(SAIDI_BINXIN, "登录失败: 工号或密码错误 (code=500)")
        return {
            "site": "镔鑫钢铁",
            "xlsx_path": str(out_xlsx),
            "summary_text": f"已生成料型表：{out_xlsx}",
        }

    ag._tool_scrap_inlet_outlet = fake_inlet
    session = {"vpn_state": "unknown", "messages": []}

    # 1. 首次自动跑时发现本地赛迪密码过期 → 清除失效密码并触发弹窗（只弹赛迪）
    reply1, session = ag.chat("生成 2026-12-01 赛迪用友料型表", session)
    assert "登录窗口" in reply1
    pending = session.get("pending_auth")
    assert pending is not None
    assert pending["systems"] == [SAIDI_BINXIN]
    assert "工号或密码错误" in pending["errors"][SAIDI_BINXIN]
    assert pending["prefill"][SAIDI_BINXIN]["username"] == "090001"
    assert store.get_saved(SAIDI_BINXIN) is None
    assert store.get_saved_username(SAIDI_BINXIN) == "090001"

    # 2. 用户在弹窗更新了新密码并验证保存 → 自动续跑并登记产物
    store.save(SAIDI_BINXIN, "090001", "fresh_new_pw")
    reply2, session = ag.resume_pending_auth(session)
    assert session.get("pending_auth") is None
    assert str(out_xlsx) in reply2
    artifacts = (session.get("current_run") or {}).get("artifacts") or []
    assert any(a.get("path") == str(out_xlsx) for a in artifacts)


# =====================================================================
# 4. 独立登录弹窗交互行为（失败不退出不清空 / 部分成功记忆 / 全部成功关闭）
# =====================================================================
def test_modal_stays_open_and_preserves_inputs_on_failure_then_saves_on_success(
    tmp_path: Path, monkeypatch
):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))

    import app as briefme_app

    pending = {
        "systems": [SAIDI_BINXIN, YONGYOU_BINXIN],
        "tool_name": "scrap_inlet_outlet",
        "tool_args": {"start_date": "2026-12-01", "end_date": "2026-12-07"},
        "reason": "请先登录赛迪与用友",
        "errors": {},
        "prefill": {},
    }
    opened = briefme_app._modal_updates_for_pending_auth(pending)
    modal_state = opened[0]
    assert opened[1]["visible"] is True
    assert opened[4]["visible"] is True  # saidi box visible
    assert opened[8]["visible"] is True  # yongyou box visible

    verify_calls: list[tuple[str, str, str]] = []

    def fake_verifier(sys_id: str, user: str, pwd: str) -> VerifyResult:
        verify_calls.append((sys_id, user, pwd))
        if sys_id == SAIDI_BINXIN and user == "090001" and pwd == "good_sd":
            return VerifyResult(ok=True, system_id=sys_id, message="ok")
        if sys_id == YONGYOU_BINXIN and user == "yy001" and pwd == "good_yy":
            return VerifyResult(ok=True, system_id=sys_id, message="ok")
        return VerifyResult(
            ok=False,
            system_id=sys_id,
            message=f"{sys_id} 密码错误",
            is_auth_error=True,
        )

    # 第一次提交：赛迪对、用友错 → 弹窗保持打开、不清空输入框、赛迪已保存并记忆
    ok1, state1, errors1, banner1 = briefme_app._verify_and_save_modal_creds(
        modal_state,
        "090001",
        "good_sd",
        "yy001",
        "bad_yy",
        verifier=fake_verifier,
    )
    assert ok1 is False
    assert YONGYOU_BINXIN in errors1
    assert SAIDI_BINXIN not in errors1
    assert "密码错误" in banner1
    assert briefme_app.credential_store.get_saved(SAIDI_BINXIN).password == "good_sd"
    assert briefme_app.credential_store.get_saved(YONGYOU_BINXIN) is None

    retry_updates = briefme_app._modal_updates_retry(state1, errors1, banner1)
    assert retry_updates[1]["visible"] is True  # 弹窗不退出
    # 四个输入框均为无 value 的 gr.update()，绝不清空用户上一次填写的内容
    for idx in (6, 7, 10, 11):
        assert "value" not in retry_updates[idx]

    # 第二次提交：只改了用友密码 → 赛迪已验证过不重复请求，用友验证通过并保存
    verify_calls.clear()
    ok2, state2, errors2, banner2 = briefme_app._verify_and_save_modal_creds(
        state1,
        "090001",
        "good_sd",
        "yy001",
        "good_yy",
        verifier=fake_verifier,
    )
    assert ok2 is True
    assert errors2 == {}
    assert verify_calls == [(YONGYOU_BINXIN, "yy001", "good_yy")]
    assert briefme_app.credential_store.get_saved(YONGYOU_BINXIN).password == "good_yy"

    hidden = briefme_app._modal_updates_hidden()
    assert hidden[1]["visible"] is False  # 验证通过后关闭弹窗
    assert hidden[briefme_app._modal_submit_idx()]["value"] == "登录"


def test_modal_minimal_ui_and_unchecked_remember_does_not_persist(
    tmp_path: Path, monkeypatch
):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setattr(
        settings,
        "scrap",
        replace(settings.scrap, employee_id="", password=""),
    )

    import app as briefme_app
    from agent.core import SteelCoilAgent

    opened = briefme_app._modal_updates_for_pending_auth(
        {
            "systems": [SAIDI_BINXIN],
            "tool_name": "scrap_get_daily_summary",
            "tool_args": {"date": "2026-12-01"},
            "reason": "首次登录",
            "errors": {},
            "prefill": {},
        }
    )
    assert "cred-modal-sub" not in opened[2]  # 无大标题下灰色小字
    assert opened[3] == ""  # 首次打开不显示多余蓝色横幅
    assert opened[briefme_app._modal_remember_idx()]["value"] is True  # 自动保存密码默认勾选
    assert opened[briefme_app._modal_submit_idx()]["value"] == "登录"

    # 取消勾选自动保存密码：验证通过但不写入本地文件，且本次任务可正常续跑
    ok, state, errors, _ = briefme_app._verify_and_save_modal_creds(
        opened[0],
        "090001",
        "temp_pw",
        "",
        "",
        remember=False,
        verifier=lambda s, u, p: VerifyResult(ok=True, system_id=s, message="ok"),
    )
    assert ok is True
    assert errors == {}
    assert briefme_app.credential_store.get_saved(SAIDI_BINXIN) is None
    assert not cred_file.exists()

    ag = SteelCoilAgent()
    seen = {}

    def fake_daily(date_str: str):
        rec = briefme_app.credential_store.get_effective(SAIDI_BINXIN)
        seen["user"] = rec.username if rec else ""
        seen["pass"] = rec.password if rec else ""
        return {"summary_text": f"{date_str} 汇总正常"}

    ag._tool_scrap_daily = fake_daily
    session = {
        "vpn_state": "unknown",
        "messages": [],
        "pending_auth": {
            "systems": [SAIDI_BINXIN],
            "tool_name": "scrap_get_daily_summary",
            "tool_args": {"date": "2026-12-01"},
            "user_message": "查 2026-12-01 镔鑫废钢",
        },
    }
    ephemeral = {
        SAIDI_BINXIN: (
            state["verified"][SAIDI_BINXIN]["username"],
            state["verified"][SAIDI_BINXIN]["password"],
        )
    }
    reply, session = ag.resume_pending_auth(session, ephemeral_creds=ephemeral)
    assert seen == {"user": "090001", "pass": "temp_pw"}
    assert "汇总正常" in reply
    # 任务结束后临时凭证自动销毁，本地仍无保存
    assert briefme_app.credential_store.get_effective(SAIDI_BINXIN) is None


# =====================================================================
# 5. 账号管理弹窗显示已保存密码、仅校验变更项 & 历史任务记录跳转对话
# =====================================================================
def test_manage_modal_displays_saved_passwords_and_only_verifies_changed(
    tmp_path: Path, monkeypatch
):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    store = CredentialStore(cred_file)
    store.save(SAIDI_BINXIN, "090001", "Saidi#2026")
    store.save(YONGYOU_BINXIN, "wangyutai", "Yongyou#888")

    import app as briefme_app

    opened = briefme_app._modal_updates_for_manage()
    state = opened[0]
    assert opened[1]["visible"] is True
    # 预填本地已保存的账号和具体密码，默认密文隐藏，点击右侧眼睛图标切换明文显示
    assert opened[6]["value"] == "090001"
    assert opened[7]["value"] == "Saidi#2026"
    assert opened[7]["type"] == "password"
    assert opened[10]["value"] == "wangyutai"
    assert opened[11]["value"] == "Yongyou#888"
    assert opened[11]["type"] == "password"

    # 1. 未修改直接点登录 → 不重复触发耗时的远程验证，直接通过关闭弹窗
    calls = []
    ok0, _, errs0, _ = briefme_app._verify_and_save_modal_creds(
        state,
        "090001",
        "Saidi#2026",
        "wangyutai",
        "Yongyou#888",
        verifier=lambda s, u, p: (calls.append((s, u, p)) or VerifyResult(ok=True, system_id=s, message="ok")),
    )
    assert ok0 is True
    assert errs0 == {}
    assert calls == []

    # 2. 只修改了赛迪密码 → 只验证并保存赛迪，不冗余启动用友浏览器校验
    ok1, _, errs1, _ = briefme_app._verify_and_save_modal_creds(
        state,
        "090001",
        "Saidi#New999",
        "wangyutai",
        "Yongyou#888",
        verifier=lambda s, u, p: (calls.append((s, u, p)) or VerifyResult(ok=True, system_id=s, message="ok")),
    )
    assert ok1 is True
    assert errs1 == {}
    assert calls == [(SAIDI_BINXIN, "090001", "Saidi#New999")]
    assert store.get_saved(SAIDI_BINXIN).password == "Saidi#New999"
    assert store.get_saved(YONGYOU_BINXIN).password == "Yongyou#888"


def test_task_history_html_renders_all_tasks_and_chat_jump_buttons(
    tmp_path: Path, monkeypatch
):
    from agent import artifacts
    import app as briefme_app

    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", tmp_path / "history.json")
    r1 = artifacts.new_run("镔鑫钢铁", "废钢检判", "发昨天的【镔鑫】废钢检判情况")
    artifacts.finalize_run(r1, "success")
    r2 = artifacts.new_run("永锋钢铁", "打包带钢卷", "发昨天的打包带情况")
    artifacts.finalize_run(r2, "cancelled")

    session = {
        "current_run": r2.to_dict(),
        "recent_runs": [r2.to_dict(), r1.to_dict()],
        "chat_tasks": {
            r2.run_id: {"turn_index": 1, "user_message": "发昨天的打包带情况"},
        },
    }
    html_out = briefme_app._task_history_html(session)
    assert "历史任务记录" in html_out
    assert "下载任务记录" not in html_out
    assert 'data-briefme-jump-turn="1"' in html_out
    assert "跳转对话" in html_out
    assert "历史会话" in html_out
    assert "发昨天的打包带情况" in html_out
    assert "发昨天的【镔鑫】废钢检判情况" in html_out

    # 清空对话后移除当前对话的跳转映射，并重置标题栏运行状态
    _, _, cleared_head, cleared_session, _, cleared_html = briefme_app.clear_chat(session)
    assert 'data-chat-running="false"' in cleared_head
    assert cleared_session["chat_tasks"] == {}
    assert 'data-briefme-jump-turn="' not in cleared_html


def test_history_runs_reconciles_stale_running_in_session_and_disk(
    tmp_path: Path, monkeypatch
):
    from agent import artifacts
    import app as briefme_app

    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", tmp_path / "history.json")
    stale_run = artifacts.new_run("永锋钢铁", "打包带钢卷", "中断的旧任务")
    live_run = artifacts.new_run("镔鑫钢铁", "废钢检判", "当前运行中任务")
    artifacts.save_artifact_history([live_run.to_dict(), stale_run.to_dict()])

    # 模拟 GeneratorExit 后：磁盘上 stale_run 仍为 running 且不在 _ACTIVE_RUN_IDS，
    # 而前端 session 快照里也残留 running；live_run 处于 _ACTIVE_RUN_IDS 中。
    briefme_app._mark_run_active(live_run.run_id)
    try:
        session = {
            "current_run": stale_run.to_dict(),
            "recent_runs": [stale_run.to_dict(), live_run.to_dict()],
            "chat_tasks": {},
        }
        runs = {r["run_id"]: r for r in briefme_app._history_runs(session)}
        assert runs[stale_run.run_id]["status"] == "cancelled"
        assert runs[live_run.run_id]["status"] == "running"
        assert briefme_app._active_run(session)["status"] == "cancelled"

        html_out = briefme_app._task_history_html(session)
        assert "已终止" in html_out
        assert "运行中" in html_out
    finally:
        briefme_app._mark_run_inactive(live_run.run_id)


def test_escape_single_tilde_markdown_preserves_code_and_double_tilde():
    import app as briefme_app

    src = "「生成盛隆主表：11-10~11-16、11-17~11-23、11-24~11-30 三个周期」"
    escaped = briefme_app._escape_single_tilde_markdown(src)
    assert escaped == r"「生成盛隆主表：11-10\~11-16、11-17\~11-23、11-24\~11-30 三个周期」"
    # 幂等：重复处理不会产生双重反斜杠
    assert briefme_app._escape_single_tilde_markdown(escaped) == escaped

    # 保留真正的 ~~删除线~~、行内代码与代码块中的 ~
    mixed = "区间 0.5~1.5 与 0.8~1.2，~~真删除线~~，路径 `~/Downloads`，\n```\n11-10~11-16\n```"
    out = briefme_app._escape_single_tilde_markdown(mixed)
    assert r"0.5\~1.5 与 0.8\~1.2" in out
    assert "~~真删除线~~" in out
    assert "`~/Downloads`" in out
    assert "```\n11-10~11-16\n```" in out

    # 用户气泡原文不被改动（避免影响路径/日期解析），仅转义助手气泡
    hist = briefme_app._prepare_chatbot_history(
        [
            {"role": "user", "content": "查 11-10~11-16 和 ~/Desktop"},
            {"role": "assistant", "content": src},
        ]
    )
    assert hist[0]["content"] == "查 11-10~11-16 和 ~/Desktop"
    assert hist[1]["content"] == escaped


# =====================================================================
# 6. 后端回归审计：工具 schema/路由一致性、鉴权重试、并发落盘、日期校验
# =====================================================================
def test_all_tools_schemas_valid_and_dispatched():
    import ast
    from pathlib import Path as _P
    from agent.tools import TOOLS
    from agent.core import TOOL_ACTIVITY_LABELS

    src = _P("agent/core.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    exec_fn = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_execute_tool_by_name"
    )
    exec_src = ast.get_source_segment(src, exec_fn)

    seen_names = set()
    for tool in TOOLS:
        fn = tool["function"]
        name = fn["name"]
        assert name not in seen_names, f"duplicate tool name: {name}"
        seen_names.add(name)
        params = fn.get("parameters") or {}
        props = set((params.get("properties") or {}).keys())
        req = set(params.get("required") or [])
        assert req <= props, f"{name} required fields missing from properties: {req - props}"
        assert (f'"{name}"' in exec_src) or (f"'{name}'" in exec_src), (
            f"{name} missing from _execute_tool_by_name"
        )
        assert name in TOOL_ACTIVITY_LABELS, f"{name} missing from TOOL_ACTIVITY_LABELS"


def test_download_abnormal_images_dispatched_and_sets_output_dir(tmp_path: Path, monkeypatch):
    from agent.core import SteelCoilAgent
    from agent.credentials import YONGFENG_PACKING

    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    CredentialStore(cred_file).save(YONGFENG_PACKING, "pack_user", "pack_pass")

    ag = SteelCoilAgent()
    out_dir = str(tmp_path / "2026-12-08")
    called = []
    ag.fetcher.download_abnormal_images = lambda d: (
        called.append(d)
        or {"date": d, "target_count": 2, "downloaded": 4, "path": out_dir}
    )
    res = ag._execute_tool_by_name("download_abnormal_images", {"date": "2026-12-08"})
    assert called == ["2026-12-08"]
    assert res["downloaded"] == 4
    assert res["output_dir"] == out_dir


def test_scrap_client_relogins_on_http_401_and_propagates_auth_error():
    from agent.scrap.client import ScrapAuthError, ScrapClient
    from agent.scrap.models import ScrapRecord

    cli = ScrapClient(employee_id="090001", password="old")
    cli._sa_token = "expired"

    class _FakeResp:
        def __init__(self, code: int, payload: dict):
            self.status_code = code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    # 第一次返回 HTTP 401，重登后第二次返回 200
    responses = iter([
        _FakeResp(401, {"meta": {"success": False}}),
        _FakeResp(200, {"meta": {"success": True}, "data": {"ok": 1}}),
    ])
    login_calls = []
    cli._client.request = lambda *a, **kw: next(responses)
    cli.login = lambda: login_calls.append(1)

    resp = cli._request_authed("GET", "http://example/api")
    assert resp.status_code == 200
    assert len(login_calls) == 1

    # build_daily_stats 不应吞掉详情查询中的 ScrapAuthError
    cli.query_list_by_date = lambda d: [
        ScrapRecord.from_list_item(
            {"flowCode": "f1", "carNumber": "苏G12345", "stationNumber": 1}
        )
    ]

    def _raise_auth(_flow):
        raise ScrapAuthError("密码已失效")

    cli.get_detail_by_flow = _raise_auth
    with pytest.raises(ScrapAuthError):
        cli.build_daily_stats("2026-12-08")
    cli.close()


def test_bxsteel_token_cache_respects_username_and_cleans_on_auth_error(tmp_path: Path):
    from agent.bxsteel.api_client import ApiClient, BxsteelAuthError

    token_file = tmp_path / "bxsteel_token.json"
    cli = ApiClient(base_url="http://127.0.0.1:9999", token="tok_user_a")
    cli.save_token(token_file, username="user_a")

    cli2 = ApiClient(base_url="http://127.0.0.1:9999")
    assert cli2.load_token(token_file, expected_username="user_b") is False
    assert cli2.load_token(token_file, expected_username="user_a") is True
    assert cli2.token == "tok_user_a"

    # 登录失败时应删除过期缓存 token
    def _fail_login(u, p):
        raise BxsteelAuthError("密码错误")

    cli2.login = _fail_login
    with pytest.raises(BxsteelAuthError):
        cli2.ensure_login("user_b", "wrong", token_file=token_file)
    assert not token_file.exists()


def test_concurrent_artifact_and_credential_writes_are_thread_safe(tmp_path: Path, monkeypatch):
    import threading
    from agent import artifacts

    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", tmp_path / "history.json")
    cred_file = tmp_path / "creds.json"
    store = CredentialStore(cred_file)

    errors = []

    def _artifact_worker(idx: int):
        try:
            for j in range(15):
                sess = {}
                run = artifacts.new_run("镔鑫钢铁", "废钢检判", f"cmd-{idx}-{j}")
                artifacts.finalize_run(run, "success")
                artifacts.commit_run(sess, run)
                artifacts.reconcile_stale_running_runs()
        except Exception as exc:
            errors.append(exc)

    def _cred_worker(idx: int):
        try:
            for j in range(15):
                store.save(SAIDI_BINXIN, f"u{idx}", f"p{idx}-{j}")
                rec = store.get_saved(SAIDI_BINXIN)
                assert rec is not None and rec.username.startswith("u")
        except Exception as exc:
            errors.append(exc)

    threads = [
        *[threading.Thread(target=_artifact_worker, args=(i,)) for i in range(4)],
        *[threading.Thread(target=_cred_worker, args=(i,)) for i in range(4)],
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(artifacts.load_artifact_history()) > 0
    assert store.get_saved(SAIDI_BINXIN) is not None


def test_inlet_outlet_and_yongyou_validate_date_order_and_multi_xlsx(tmp_path: Path):
    from agent import artifacts
    from agent.core import SteelCoilAgent

    ag = SteelCoilAgent()
    err = ag._tool_scrap_inlet_outlet("2026-12-10", "2026-12-01")
    assert "不能早于" in err["error"]

    # _format_resumed_reply 保留错判图信息
    resumed = ag._format_resumed_reply(
        "scrap_export_report",
        {
            "summary_text": "汇总正文",
            "xlsx_path": "downloads/scrap/a.xlsx",
            "total_images": 3,
            "downloaded_images": [{"date": "2026-12-08", "count": 3, "dir": "downloads/scrap/2026-12-08"}],
        },
    )
    assert "downloads/scrap/a.xlsx" in resumed
    assert "共下载 3 张" in resumed

    # register_artifacts_from_result 支持 xlsx_paths 登记多天报表
    f1 = tmp_path / "d1.xlsx"
    f2 = tmp_path / "d2.xlsx"
    f1.write_bytes(b"1")
    f2.write_bytes(b"2")
    run = artifacts.new_run("镔鑫钢铁", "用友检判统计", "下载用友图")
    artifacts.register_artifacts_from_result(
        run,
        "yongyou_download_images",
        {"xlsx_path": str(f2), "xlsx_paths": [str(f1), str(f2)], "output_dir": str(tmp_path)},
    )
    registered = {Path(a.path).name for a in run.artifacts}
    assert registered == {"d1.xlsx", "d2.xlsx"}


# =====================================================================
# 7. 现场业务站全量接入（save 落盘 url / 管理页 8 站 / 缺凭证 pending_auth）
# =====================================================================
_NEW_SITES = (
    SHENGLONG_SCRAP,
    YONGFENG_SCRAP,
    YONGFENG_PACKING,
    YONGFENG_SINTER_ANALYSIS,
    YONGFENG_SINTER_VISUAL,
    YONGFENG_UPLOAD,
)


def test_all_credential_sites_save_load_with_url(tmp_path: Path):
    store = CredentialStore(tmp_path / "credentials.json")
    assert len(SYSTEM_ORDER) == 8
    assert set(SYSTEM_ORDER) == set(CREDENTIAL_SPECS)
    for sys_id in SYSTEM_ORDER:
        store.save(sys_id, f"user-{sys_id}", f"pass-{sys_id}")
        rec = store.get_saved(sys_id)
        assert rec is not None
        assert rec.username == f"user-{sys_id}"
        assert rec.password == f"pass-{sys_id}"

    payload = json.loads((tmp_path / "credentials.json").read_text(encoding="utf-8"))
    systems = payload["systems"]
    for sys_id in _NEW_SITES:
        assert systems[sys_id]["url"] == CREDENTIAL_SPECS[sys_id].url
        assert systems[sys_id]["url"]
    for sys_id in (SAIDI_BINXIN, YONGYOU_BINXIN):
        assert systems[sys_id]["url"] == CREDENTIAL_SPECS[sys_id].url


def test_manage_modal_lists_all_eight_sites(tmp_path: Path, monkeypatch):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    import app as briefme_app

    opened = briefme_app._modal_updates_for_manage()
    state = opened[0]
    assert state["systems"] == list(SYSTEM_ORDER)
    assert set(state["initial"]) == set(SYSTEM_ORDER)
    assert len(SYSTEM_ORDER) == 8
    for sys_id in SYSTEM_ORDER:
        box_idx = 4 + SYSTEM_ORDER.index(sys_id) * 4
        assert opened[box_idx]["visible"] is True


def test_missing_shenglong_and_yongfeng_creds_set_pending_auth(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    monkeypatch.setattr(
        settings,
        "shenglong",
        replace(settings.shenglong, employee_id="", password=""),
    )
    monkeypatch.setattr(
        settings,
        "yongfeng_scrap",
        replace(settings.yongfeng_scrap, employee_id="", password=""),
    )

    from agent.core import SteelCoilAgent

    ag = SteelCoilAgent()
    session = {"vpn_state": "unknown", "messages": []}

    ag.client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kw: _make_fake_llm_tool_response(
                    "shenglong_get_daily_summary",
                    {"date": "2026-12-01"},
                )
            )
        )
    )
    reply, session = ag.chat("查 2026-12-01 盛隆废钢日报", session)
    assert "登录窗口" in reply
    pending = session.get("pending_auth")
    assert pending is not None
    assert pending["systems"] == [SHENGLONG_SCRAP]
    assert pending["tool_name"] == "shenglong_get_daily_summary"

    ag.client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kw: _make_fake_llm_tool_response(
                    "download_yongfeng_images",
                    {
                        "start_date": "2026-12-01",
                        "end_date": "2026-12-01",
                        "output_dir": str(tmp_path / "yf"),
                    },
                )
            )
        )
    )
    session2 = {"vpn_state": "unknown", "messages": []}
    ag.vpn.check_connectivity = lambda: True
    reply2, session2 = ag.chat("下载 2026-12-01 的【永锋】检判原图", session2)
    assert "登录窗口" in reply2
    pending2 = session2.get("pending_auth")
    assert pending2 is not None
    assert pending2["systems"] == [YONGFENG_SCRAP]
    assert pending2["tool_name"] == "download_yongfeng_images"


def test_accuracy_report_missing_visual_creds_sets_pending_auth(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    monkeypatch.setattr(
        settings,
        "yongfeng",
        replace(
            settings.yongfeng,
            visual_username="",
            visual_password="",
            account="",
            password="",
        ),
    )

    from agent.core import SteelCoilAgent

    ag = SteelCoilAgent()
    ag.vpn.check_connectivity = lambda: True
    session = {"vpn_state": "unknown", "messages": []}
    ag.client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kw: _make_fake_llm_tool_response(
                    "yongfeng_export_accuracy_report",
                    {
                        "start_time": "2026-12-04 00:00:00",
                        "end_time": "2026-12-10 23:59:59",
                    },
                )
            )
        )
    )
    reply, session = ag.chat(
        "导出 12月4日到10日烧结矿颗粒度准确率报表",
        session,
    )
    assert "登录窗口" in reply
    pending = session.get("pending_auth")
    assert pending is not None
    assert pending["systems"] == [YONGFENG_SINTER_ANALYSIS, YONGFENG_SINTER_VISUAL]
    assert pending["tool_name"] == "yongfeng_export_accuracy_report"

    # 若分析系统已有凭证，仅缺视觉系统时只弹视觉登录框
    store = CredentialStore(tmp_path / "creds.json")
    store.save(YONGFENG_SINTER_ANALYSIS, "ana_u", "ana_p")
    session2 = {"vpn_state": "unknown", "messages": []}
    reply2, session2 = ag.chat(
        "导出 12月4日到10日烧结矿颗粒度准确率报表",
        session2,
    )
    assert "登录窗口" in reply2
    pending2 = session2.get("pending_auth")
    assert pending2 is not None
    assert pending2["systems"] == [YONGFENG_SINTER_VISUAL]
    assert pending2["tool_name"] == "yongfeng_export_accuracy_report"


def test_fake_verifier_saves_record_with_url(tmp_path: Path, monkeypatch):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setattr(
        settings,
        "shenglong",
        replace(settings.shenglong, employee_id="", password=""),
    )

    import app as briefme_app

    opened = briefme_app._modal_updates_for_pending_auth(
        {
            "systems": [SHENGLONG_SCRAP],
            "tool_name": "shenglong_get_daily_summary",
            "tool_args": {"date": "2026-12-01"},
            "reason": "首次登录",
            "errors": {},
            "prefill": {},
        }
    )
    ok, state, errors, _ = briefme_app._verify_and_save_modal_creds(
        opened[0],
        remember=True,
        verifier=lambda s, u, p: VerifyResult(ok=True, system_id=s, message="ok"),
        inputs_map={SHENGLONG_SCRAP: ("sl001", "sl_ok")},
    )
    assert ok is True
    assert errors == {}
    rec = briefme_app.credential_store.get_saved(SHENGLONG_SCRAP)
    assert rec is not None
    assert rec.username == "sl001"
    assert rec.password == "sl_ok"
    payload = json.loads(cred_file.read_text(encoding="utf-8"))
    assert payload["systems"][SHENGLONG_SCRAP]["url"] == CREDENTIAL_SPECS[SHENGLONG_SCRAP].url
    assert SHENGLONG_SCRAP in (state.get("verified") or {})


def test_cred_modal_header_footer_layout_and_mode_attrs(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BRIEFME_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    import app as briefme_app

    manage = briefme_app._modal_updates_for_manage()
    assert 'data-cred-mode="manage"' in manage[2]
    assert f'data-cred-count="{len(SYSTEM_ORDER)}"' in manage[2]
    assert "账号管理" in manage[2]
    assert manage[briefme_app._modal_remember_idx()]["value"] is True
    assert manage[briefme_app._modal_remember_idx() + 1]["visible"] is True
    assert manage[briefme_app._modal_submit_idx()]["value"] == "登录"

    single = briefme_app._modal_updates_for_pending_auth(
        {
            "systems": [SAIDI_BINXIN],
            "tool_name": "scrap_get_daily_summary",
            "tool_args": {"date": "2026-12-01"},
            "reason": "",
            "errors": {},
            "prefill": {},
        }
    )
    assert 'data-cred-mode="task"' in single[2]
    assert 'data-cred-count="1"' in single[2]
    assert "系统登录" in single[2]
    assert single[briefme_app._modal_remember_idx() + 1]["visible"] is False

    dual = briefme_app._modal_updates_for_pending_auth(
        {
            "systems": [SAIDI_BINXIN, YONGYOU_BINXIN],
            "tool_name": "scrap_inlet_outlet",
            "tool_args": {"start_date": "2026-12-01", "end_date": "2026-12-07"},
            "reason": "",
            "errors": {},
            "prefill": {},
        }
    )
    assert 'data-cred-mode="task"' in dual[2]
    assert 'data-cred-count="2"' in dual[2]

    # 固定顶栏 / 独立滚动体 / 底部常驻栏样式均存在于 CUSTOM_CSS 中
    for cls in (
        ".cred-modal-header",
        ".cred-modal-body",
        ".cred-sections-grid",
        ".cred-modal-footer",
        ".cred-footer-bar",
        ".cred-pill-default",
    ):
        assert cls in briefme_app.CUSTOM_CSS


def test_builtin_default_credentials_distinguished_from_env(tmp_path: Path, monkeypatch):
    import app as briefme_app
    from agent.credentials import YONGFENG_SINTER_ANALYSIS, YONGFENG_SINTER_VISUAL

    store = CredentialStore(tmp_path / "credentials.json")
    monkeypatch.setattr(briefme_app, "credential_store", store)
    for var in (
        "YONGFENG_ACCOUNT",
        "YONGFENG_PASSWORD",
        "YONGFENG_VISUAL_USERNAME",
        "YONGFENG_VISUAL_PASSWORD",
    ):
        monkeypatch.delenv(var, raising=False)

    defaults = replace(settings.yongfeng, account="demo", password="example",
                       visual_username="visual-demo", visual_password="visual-example")
    for field in ("account", "password", "visual_username", "visual_password"):
        monkeypatch.setattr(defaults, "DEFAULT_" + field.upper(), getattr(defaults, field))
    monkeypatch.setattr(settings, "yongfeng", defaults)

    # 未保存且未通过 .env 覆盖时，内置默认应标记为 default（界面显示“系统默认”）
    for sys_id in (YONGFENG_SINTER_ANALYSIS, YONGFENG_SINTER_VISUAL):
        rec = store.get_effective(sys_id)
        assert rec is not None and rec.source == "default"
        assert store.summary()[sys_id]["status"] == "default"
        head = briefme_app._cred_section_head_html(sys_id)
        assert "系统默认" in head and "来自 .env" not in head

    # 一旦通过环境变量/.env 显式提供，界面显示“来自 .env”
    monkeypatch.setenv("YONGFENG_ACCOUNT", "custom_env_user")
    monkeypatch.setenv("YONGFENG_PASSWORD", "custom_env_pass")
    monkeypatch.setattr(
        settings,
        "yongfeng",
        replace(settings.yongfeng, account="custom_env_user", password="custom_env_pass"),
    )
    assert store.summary()[YONGFENG_SINTER_ANALYSIS]["status"] == "env"
    assert "来自 .env" in briefme_app._cred_section_head_html(YONGFENG_SINTER_ANALYSIS)
