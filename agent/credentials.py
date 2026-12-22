"""本地账号密码存储与登录校验。

凭证默认保存在当前用户目录 `~/.briefme/credentials.json`（可通过环境变量
`BRIEFME_CREDENTIALS_PATH` 覆盖，便于测试隔离），不写入仓库也不依赖 `.env`。
在 Windows 上使用当前用户的 DPAPI 加密密码；其他平台以 0600 权限本地保存。
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys
import threading
from typing import Callable, Dict, List, Optional, Tuple
import uuid

import httpx

from config.settings import settings

logger = logging.getLogger(__name__)

SAIDI_BINXIN = "saidi_binxin"
YONGYOU_BINXIN = "yongyou_binxin"
SHENGLONG_SCRAP = "shenglong_scrap"
YONGFENG_SCRAP = "yongfeng_scrap"
YONGFENG_PACKING = "yongfeng_packing"
YONGFENG_SINTER_ANALYSIS = "yongfeng_sinter_analysis"
YONGFENG_SINTER_VISUAL = "yongfeng_sinter_visual"
YONGFENG_UPLOAD = "yongfeng_upload"

SYSTEM_ORDER: Tuple[str, ...] = (
    SAIDI_BINXIN,
    YONGYOU_BINXIN,
    SHENGLONG_SCRAP,
    YONGFENG_SCRAP,
    YONGFENG_PACKING,
    YONGFENG_SINTER_ANALYSIS,
    YONGFENG_SINTER_VISUAL,
    YONGFENG_UPLOAD,
)


class CredentialAuthError(RuntimeError):
    """账号或密码被目标系统拒绝（错误、失效或已过期）。"""

    def __init__(self, system_id: str, message: str) -> None:
        super().__init__(message)
        self.system_id = system_id
        self.detail = message


@dataclass(frozen=True)
class CredentialSpec:
    system_id: str
    title: str
    url: str
    user_label: str
    pass_label: str
    env_getter: Callable[[], Tuple[str, str]]
    is_builtin_default: Optional[Callable[[str, str], bool]] = None


@dataclass
class CredentialRecord:
    system_id: str
    username: str
    password: str
    source: str = "local"  # "local" | "env" | "default" | "session"
    updated_at: str = ""


@dataclass
class VerifyResult:
    ok: bool
    system_id: str
    message: str = ""
    is_auth_error: bool = False


def _saidi_env() -> Tuple[str, str]:
    return (
        (settings.scrap.employee_id or "").strip(),
        (settings.scrap.password or "").strip(),
    )


def _yongyou_env() -> Tuple[str, str]:
    return (
        (os.getenv("YONGYOU_USERNAME") or "").strip(),
        (os.getenv("YONGYOU_PASSWORD") or "").strip(),
    )


def _shenglong_env() -> Tuple[str, str]:
    return (
        (settings.shenglong.employee_id or "").strip(),
        (settings.shenglong.password or "").strip(),
    )


def _yongfeng_scrap_env() -> Tuple[str, str]:
    return (
        (settings.yongfeng_scrap.employee_id or "").strip(),
        (settings.yongfeng_scrap.password or "").strip(),
    )


def _packing_env() -> Tuple[str, str]:
    return (
        (settings.vision.username or "").strip(),
        (settings.vision.password or "").strip(),
    )


def _sinter_analysis_env() -> Tuple[str, str]:
    return (
        (settings.yongfeng.account or "").strip(),
        (settings.yongfeng.password or "").strip(),
    )


def _sinter_analysis_is_default(user: str, password: str) -> bool:
    return (
        not (os.getenv("YONGFENG_ACCOUNT") or "").strip()
        and not (os.getenv("YONGFENG_PASSWORD") or "").strip()
        and user == settings.yongfeng.DEFAULT_ACCOUNT
        and password == settings.yongfeng.DEFAULT_PASSWORD
    )


def _sinter_visual_env() -> Tuple[str, str]:
    return (
        (settings.yongfeng.visual_username or "").strip(),
        (settings.yongfeng.visual_password or "").strip(),
    )


def _sinter_visual_is_default(user: str, password: str) -> bool:
    return (
        not (os.getenv("YONGFENG_VISUAL_USERNAME") or "").strip()
        and not (os.getenv("YONGFENG_VISUAL_PASSWORD") or "").strip()
        and user == settings.yongfeng.DEFAULT_VISUAL_USERNAME
        and password == settings.yongfeng.DEFAULT_VISUAL_PASSWORD
    )


def _upload_env() -> Tuple[str, str]:
    return (
        (settings.yongfeng_upload.username or "").strip(),
        (settings.yongfeng_upload.password or "").strip(),
    )


CREDENTIAL_SPECS: Dict[str, CredentialSpec] = {
    SAIDI_BINXIN: CredentialSpec(
        system_id=SAIDI_BINXIN,
        title="赛迪废钢系统（镔鑫）",
        url=settings.scrap.base_url.rstrip("/"),
        user_label="赛迪工号",
        pass_label="赛迪密码",
        env_getter=_saidi_env,
    ),
    YONGYOU_BINXIN: CredentialSpec(
        system_id=YONGYOU_BINXIN,
        title="用友智能判级系统（镔鑫）",
        url=os.getenv("YONGYOU_BASE_URL", "http://172.26.46.12:8890").rstrip("/"),
        user_label="用友账号",
        pass_label="用友密码",
        env_getter=_yongyou_env,
    ),
    SHENGLONG_SCRAP: CredentialSpec(
        system_id=SHENGLONG_SCRAP,
        title="盛隆废钢系统",
        url=settings.shenglong.base_url.rstrip("/"),
        user_label="盛隆工号",
        pass_label="盛隆密码",
        env_getter=_shenglong_env,
    ),
    YONGFENG_SCRAP: CredentialSpec(
        system_id=YONGFENG_SCRAP,
        title="永锋废钢检判系统",
        url=settings.yongfeng_scrap.base_url.rstrip("/"),
        user_label="永锋废钢工号",
        pass_label="永锋废钢密码",
        env_getter=_yongfeng_scrap_env,
    ),
    YONGFENG_PACKING: CredentialSpec(
        system_id=YONGFENG_PACKING,
        title="永锋打包带系统",
        url=settings.vision.base_url.rstrip("/"),
        user_label="打包带账号",
        pass_label="打包带密码",
        env_getter=_packing_env,
    ),
    YONGFENG_SINTER_ANALYSIS: CredentialSpec(
        system_id=YONGFENG_SINTER_ANALYSIS,
        title="永锋烧结矿分析系统",
        url=settings.yongfeng.analysis_base_url.rstrip("/"),
        user_label="烧结矿分析账号",
        pass_label="烧结矿分析密码",
        env_getter=_sinter_analysis_env,
        is_builtin_default=_sinter_analysis_is_default,
    ),
    YONGFENG_SINTER_VISUAL: CredentialSpec(
        system_id=YONGFENG_SINTER_VISUAL,
        title="永锋烧结矿视觉系统",
        url=settings.yongfeng.visual_1_base_url.rstrip("/"),
        user_label="烧结矿视觉账号",
        pass_label="烧结矿视觉密码",
        env_getter=_sinter_visual_env,
        is_builtin_default=_sinter_visual_is_default,
    ),
    YONGFENG_UPLOAD: CredentialSpec(
        system_id=YONGFENG_UPLOAD,
        title="金睛视觉AI平台",
        url=settings.yongfeng_upload.base_url.rstrip("/"),
        user_label="金睛账号",
        pass_label="金睛密码",
        env_getter=_upload_env,
    ),
}


def get_spec(system_id: str) -> CredentialSpec:
    if system_id not in CREDENTIAL_SPECS:
        raise KeyError(f"未知凭证系统: {system_id}")
    return CREDENTIAL_SPECS[system_id]


def credentials_path() -> Path:
    override = os.getenv("BRIEFME_CREDENTIALS_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".briefme" / "credentials.json"


# ----------------------------------------------------------------------
#  Windows DPAPI 透明加解密（无第三方依赖；非 Windows 自动降级为 plain）
# ----------------------------------------------------------------------
class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(plaintext: str) -> Optional[str]:
    if sys.platform != "win32":
        return None
    try:
        raw = plaintext.encode("utf-8")
        if not raw:
            return ""
        buf = ctypes.create_string_buffer(raw, len(raw))
        in_blob = _DataBlob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        out_blob = _DataBlob()
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            0x01,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(out_blob),
        )
        if not ok:
            return None
        try:
            encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return base64.b64encode(encrypted).decode("ascii")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        logger.debug("DPAPI 加密不可用，降级为本地存储", exc_info=True)
        return None


def _dpapi_unprotect(encoded: str) -> Optional[str]:
    if sys.platform != "win32":
        return None
    try:
        if not encoded:
            return ""
        raw = base64.b64decode(encoded.encode("ascii"))
        buf = ctypes.create_string_buffer(raw, len(raw))
        in_blob = _DataBlob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        out_blob = _DataBlob()
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            0x01,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(out_blob),
        )
        if not ok:
            return None
        try:
            decrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return decrypted.decode("utf-8")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        logger.debug("DPAPI 解密失败", exc_info=True)
        return None


def _encode_secret(plaintext: str) -> Tuple[str, str]:
    protected = _dpapi_protect(plaintext)
    if protected is not None:
        return protected, "dpapi"
    return base64.b64encode(plaintext.encode("utf-8")).decode("ascii"), "b64"


def _decode_secret(encoded: str, encoding: str) -> Optional[str]:
    if not encoded:
        return ""
    if encoding == "dpapi":
        return _dpapi_unprotect(encoded)
    if encoding == "b64":
        try:
            return base64.b64decode(encoded.encode("ascii")).decode("utf-8")
        except Exception:
            return None
    if encoding == "plain":
        return encoded
    return None


# ----------------------------------------------------------------------
#  本地凭证库读写
# ----------------------------------------------------------------------
_TEMP_OVERRIDES: ContextVar[Optional[Dict[str, Tuple[str, str]]]] = ContextVar(
    "briefme_temp_credential_overrides",
    default=None,
)
_CRED_LOCK = threading.RLock()


class CredentialStore:
    """管理本机 `~/.briefme/credentials.json` 的读写与 `.env` 兜底。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._explicit_path = path

    @property
    def path(self) -> Path:
        return self._explicit_path if self._explicit_path is not None else credentials_path()

    def _read_raw(self) -> Dict[str, dict]:
        with _CRED_LOCK:
            path = self.path
            if not path.is_file():
                return {}
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                logger.warning("本地凭证文件读取失败，忽略损坏内容: %s", path)
                return {}
            systems = payload.get("systems") if isinstance(payload, dict) else None
            return dict(systems) if isinstance(systems, dict) else {}

    def _write_raw(self, systems: Dict[str, dict]) -> None:
        with _CRED_LOCK:
            path = self.path
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "systems": systems}
            tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                tmp.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                try:
                    if sys.platform != "win32":
                        os.chmod(tmp, 0o600)
                except OSError:
                    pass
                tmp.replace(path)
                try:
                    if sys.platform != "win32":
                        os.chmod(path, 0o600)
                except OSError:
                    pass
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

    def get_saved(self, system_id: str) -> Optional[CredentialRecord]:
        """仅读取本地文件里保存的凭证（完整账号密码都有时返回）。"""
        entry = self._read_raw().get(system_id)
        if not isinstance(entry, dict):
            return None
        username = str(entry.get("username") or "").strip()
        enc = str(entry.get("password_enc") or "")
        encoding = str(entry.get("encoding") or "plain")
        password = _decode_secret(enc, encoding) if enc else ""
        if not username or not password:
            return None
        return CredentialRecord(
            system_id=system_id,
            username=username,
            password=password,
            source="local",
            updated_at=str(entry.get("updated_at") or ""),
        )

    def get_saved_username(self, system_id: str) -> str:
        """返回本地记录的账号名（即使密码已失效被清空，也可用于弹窗预填）。"""
        entry = self._read_raw().get(system_id)
        if isinstance(entry, dict):
            username = str(entry.get("username") or "").strip()
            if username:
                return username
        spec = CREDENTIAL_SPECS.get(system_id)
        if spec:
            env_user, _ = spec.env_getter()
            if env_user:
                return env_user
        return ""

    @contextmanager
    def temporary_overrides(
        self, overrides: Optional[Dict[str, Tuple[str, str]]]
    ):
        """仅在本次执行上下文生效的内存凭证（不落盘，用于未勾选“自动保存密码”时）。"""
        if not overrides:
            yield
            return
        merged = dict(_TEMP_OVERRIDES.get() or {})
        for sys_id, pair in overrides.items():
            if pair and pair[0] and pair[1]:
                merged[sys_id] = (pair[0].strip(), pair[1].strip())
        token = _TEMP_OVERRIDES.set(merged)
        try:
            yield
        finally:
            _TEMP_OVERRIDES.reset(token)

    def get_effective(self, system_id: str) -> Optional[CredentialRecord]:
        """优先读取本次临时凭证，其次本地保存的凭证，未保存时兼容回退 `.env`。"""
        temp = (_TEMP_OVERRIDES.get() or {}).get(system_id)
        if temp and temp[0] and temp[1]:
            return CredentialRecord(
                system_id=system_id,
                username=temp[0],
                password=temp[1],
                source="session",
            )
        saved = self.get_saved(system_id)
        if saved is not None:
            return saved
        spec = CREDENTIAL_SPECS.get(system_id)
        if spec is None:
            return None
        env_user, env_pass = spec.env_getter()
        if env_user and env_pass:
            source = (
                "default"
                if spec.is_builtin_default and spec.is_builtin_default(env_user, env_pass)
                else "env"
            )
            return CredentialRecord(
                system_id=system_id,
                username=env_user,
                password=env_pass,
                source=source,
            )
        return None

    def save(self, system_id: str, username: str, password: str) -> None:
        username = (username or "").strip()
        password = (password or "").strip()
        if not username or not password:
            raise ValueError("账号和密码均不能为空")
        with _CRED_LOCK:
            systems = self._read_raw()
            encoded, encoding = _encode_secret(password)
            spec = CREDENTIAL_SPECS.get(system_id)
            systems[system_id] = {
                "username": username,
                "password_enc": encoded,
                "encoding": encoding,
                "url": spec.url if spec else "",
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            self._write_raw(systems)

    def invalidate_password(self, system_id: str) -> None:
        """密码过期/失效时清除本地密码，保留账号名用于弹窗预填。"""
        with _CRED_LOCK:
            systems = self._read_raw()
            entry = systems.get(system_id)
            if not isinstance(entry, dict):
                return
            entry["password_enc"] = ""
            entry["encoding"] = "plain"
            entry["invalidated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            systems[system_id] = entry
            self._write_raw(systems)

    def delete(self, system_id: str) -> None:
        with _CRED_LOCK:
            systems = self._read_raw()
            if system_id in systems:
                systems.pop(system_id, None)
                self._write_raw(systems)

    def clear_all(self) -> None:
        with _CRED_LOCK:
            self._write_raw({})

    def missing_systems(self, required: List[str]) -> List[str]:
        return [sys_id for sys_id in required if self.get_effective(sys_id) is None]

    def summary(self) -> Dict[str, Dict[str, str]]:
        out: Dict[str, Dict[str, str]] = {}
        for sys_id in SYSTEM_ORDER:
            rec = self.get_effective(sys_id)
            if rec is not None:
                status = (
                    "saved"
                    if rec.source == "local"
                    else ("default" if rec.source == "default" else "env")
                )
                out[sys_id] = {
                    "status": status,
                    "username": rec.username,
                    "updated_at": rec.updated_at,
                }
            else:
                out[sys_id] = {
                    "status": "missing",
                    "username": self.get_saved_username(sys_id),
                    "updated_at": "",
                }
        return out


credential_store = CredentialStore()


def require_effective(system_id: str) -> CredentialRecord:
    """读取当前生效凭证；缺失时抛 CredentialAuthError 以触发登录弹窗。"""
    rec = credential_store.get_effective(system_id)
    if rec is None:
        title = CREDENTIAL_SPECS[system_id].title if system_id in CREDENTIAL_SPECS else system_id
        raise CredentialAuthError(
            system_id,
            f"未配置{title}账号密码，请在登录弹窗中输入。",
        )
    return rec


# ----------------------------------------------------------------------
#  真实登录校验（弹窗点击「验证并登录」时调用）
# ----------------------------------------------------------------------
def verify_saidi_binxin(
    username: str,
    password: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 15.0,
) -> VerifyResult:
    """直连赛迪废钢系统 `/fcs/auth/login` 验证账号密码。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        return VerifyResult(
            ok=False,
            system_id=SAIDI_BINXIN,
            message="赛迪工号和密码不能为空。",
            is_auth_error=True,
        )

    root = (base_url or settings.scrap.base_url).rstrip("/")
    url = f"{root}{settings.scrap.login_endpoint}"
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": f"{root}/fcs-web/",
            },
        ) as client:
            resp = client.post(
                url,
                data={"employeeId": username, "password": password},
            )
            if resp.status_code in (401, 403):
                return VerifyResult(
                    ok=False,
                    system_id=SAIDI_BINXIN,
                    message=f"赛迪登录被拒绝（HTTP {resp.status_code}），请检查工号和密码。",
                    is_auth_error=True,
                )
            resp.raise_for_status()
            body = resp.json()
            meta = body.get("meta") if isinstance(body, dict) else {}
            if not isinstance(meta, dict):
                meta = {}
            if not meta.get("success"):
                msg = str(meta.get("message") or "工号或密码错误").strip()
                code = meta.get("code")
                detail = f"{msg} (code={code})" if code is not None else msg
                return VerifyResult(
                    ok=False,
                    system_id=SAIDI_BINXIN,
                    message=f"赛迪登录失败：{detail}",
                    is_auth_error=True,
                )

            data = body.get("data") if isinstance(body, dict) else {}
            if not isinstance(data, dict):
                data = {}
            token_info = data.get("tokenInfo") if isinstance(data.get("tokenInfo"), dict) else {}
            token = (
                client.cookies.get("satoken")
                or token_info.get("tokenValue")
                or data.get("tokenValue")
                or data.get("token")
            )
            if not token:
                return VerifyResult(
                    ok=False,
                    system_id=SAIDI_BINXIN,
                    message="赛迪接口返回成功但未返回有效 token，请联系现场确认。",
                    is_auth_error=False,
                )
            return VerifyResult(
                ok=True,
                system_id=SAIDI_BINXIN,
                message="赛迪登录验证成功",
            )
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return VerifyResult(
            ok=False,
            system_id=SAIDI_BINXIN,
            message=f"无法连接赛迪系统（{root}），请确认镔鑫 VPN 已连通：{exc}",
            is_auth_error=False,
        )
    except Exception as exc:
        return VerifyResult(
            ok=False,
            system_id=SAIDI_BINXIN,
            message=f"赛迪登录校验异常：{exc}",
            is_auth_error=False,
        )


def verify_yongyou_binxin(
    username: str,
    password: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 25.0,
) -> VerifyResult:
    """使用无头 Edge 真实验证用友登录（不复用旧会话），成功后刷新会话缓存。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        return VerifyResult(
            ok=False,
            system_id=YONGYOU_BINXIN,
            message="用友账号和密码不能为空。",
            is_auth_error=True,
        )

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return VerifyResult(
            ok=False,
            system_id=YONGYOU_BINXIN,
            message="缺少 playwright 依赖，无法验证用友登录。请先安装 playwright。",
            is_auth_error=False,
        )

    from agent.yongyou.auth import YongyouAuthError, ensure_logged_in
    from agent.yongyou.config import STORAGE_STATE_FILE, create_settings

    yy_cfg = create_settings(
        username=username,
        password=password,
        base_url=base_url or CREDENTIAL_SPECS[YONGYOU_BINXIN].url,
    )
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                channel="msedge",
                headless=True,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            try:
                context = browser.new_context()
                page = context.new_page()
                effective_timeout = max(5.0, float(timeout))
                page.set_default_timeout(int(effective_timeout * 1000))
                ensure_logged_in(
                    context=context,
                    page=page,
                    username=yy_cfg.username,
                    password=yy_cfg.password,
                    record_url=yy_cfg.record_url,
                    base_url=yy_cfg.base_url,
                    storage_state_file=STORAGE_STATE_FILE,
                    force_fresh_login=True,
                    timeout=effective_timeout,
                )
            finally:
                browser.close()
        return VerifyResult(
            ok=True,
            system_id=YONGYOU_BINXIN,
            message="用友登录验证成功",
        )
    except YongyouAuthError as exc:
        return VerifyResult(
            ok=False,
            system_id=YONGYOU_BINXIN,
            message=f"用友登录失败：{exc}",
            is_auth_error=True,
        )
    except Exception as exc:
        return VerifyResult(
            ok=False,
            system_id=YONGYOU_BINXIN,
            message=f"用友登录校验异常（请确认用友 VPN 已连通）：{exc}",
            is_auth_error=False,
        )


def _empty_result(system_id: str, message: str) -> VerifyResult:
    return VerifyResult(
        ok=False,
        system_id=system_id,
        message=message,
        is_auth_error=True,
    )


def _connect_result(system_id: str, message: str) -> VerifyResult:
    return VerifyResult(
        ok=False,
        system_id=system_id,
        message=message,
        is_auth_error=False,
    )


def _http_client(timeout: float) -> httpx.Client:
    read_s = max(1.0, float(timeout))
    return httpx.Client(
        timeout=httpx.Timeout(connect=min(5.0, read_s), read=read_s, write=10.0, pool=5.0),
        follow_redirects=True,
        verify=False,
        transport=httpx.HTTPTransport(retries=0),
    )


def _json_body(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _meta_failed(body: dict) -> Tuple[bool, str]:
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    if meta and not meta.get("success"):
        msg = str(meta.get("message") or "账号或密码错误").strip()
        code = meta.get("code")
        detail = f"{msg} (code={code})" if code is not None else msg
        return True, detail
    return False, ""


def verify_shenglong_scrap(
    username: str,
    password: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 15.0,
) -> VerifyResult:
    """POST `/api/auth/login?employeeId=&password=`（空 body）验证盛隆账号。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        return _empty_result(SHENGLONG_SCRAP, "盛隆工号和密码不能为空。")
    root = (base_url or CREDENTIAL_SPECS[SHENGLONG_SCRAP].url).rstrip("/")
    url = f"{root}{settings.shenglong.login_endpoint}"
    try:
        with _http_client(timeout) as client:
            resp = client.post(
                url,
                params={"employeeId": username, "password": password},
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Content-Length": "0",
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"{root}/",
                },
                content=b"",
            )
            if resp.status_code in (401, 403):
                return _empty_result(
                    SHENGLONG_SCRAP,
                    f"盛隆登录被拒绝（HTTP {resp.status_code}），请检查工号和密码。",
                )
            resp.raise_for_status()
            body = _json_body(resp)
            failed, detail = _meta_failed(body)
            if failed:
                return _empty_result(SHENGLONG_SCRAP, f"盛隆登录失败：{detail}")
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            token_info = data.get("tokenInfo") if isinstance(data.get("tokenInfo"), dict) else {}
            token = (
                token_info.get("tokenValue")
                or client.cookies.get(settings.shenglong.cookie_name)
                or data.get("tokenValue")
            )
            if not token:
                return _connect_result(
                    SHENGLONG_SCRAP,
                    "盛隆接口返回成功但未返回有效 token，请联系现场确认。",
                )
            return VerifyResult(ok=True, system_id=SHENGLONG_SCRAP, message="盛隆登录验证成功")
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return _connect_result(
            SHENGLONG_SCRAP,
            f"无法连接盛隆系统（{root}），请确认盛隆专网已连通：{exc}",
        )
    except Exception as exc:
        return _connect_result(SHENGLONG_SCRAP, f"盛隆登录校验异常：{exc}")


def verify_yongfeng_scrap(
    username: str,
    password: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 15.0,
) -> VerifyResult:
    """永锋废钢与盛隆相同：query-string 登录。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        return _empty_result(YONGFENG_SCRAP, "永锋废钢工号和密码不能为空。")
    root = (base_url or CREDENTIAL_SPECS[YONGFENG_SCRAP].url).rstrip("/")
    url = f"{root}{settings.yongfeng_scrap.login_endpoint}"
    try:
        with _http_client(timeout) as client:
            resp = client.post(
                url,
                params={"employeeId": username, "password": password},
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Content-Length": "0",
                    "Accept": "application/json, text/plain, */*",
                },
                content=b"",
            )
            if resp.status_code in (401, 403):
                return _empty_result(
                    YONGFENG_SCRAP,
                    f"永锋废钢登录被拒绝（HTTP {resp.status_code}），请检查工号和密码。",
                )
            resp.raise_for_status()
            body = _json_body(resp)
            failed, detail = _meta_failed(body)
            if failed:
                return _empty_result(YONGFENG_SCRAP, f"永锋废钢登录失败：{detail}")
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            token_info = data.get("tokenInfo") if isinstance(data.get("tokenInfo"), dict) else {}
            token = (
                token_info.get("tokenValue")
                or client.cookies.get(settings.yongfeng_scrap.cookie_name)
                or data.get("tokenValue")
            )
            if not token:
                return _connect_result(
                    YONGFENG_SCRAP,
                    "永锋废钢接口返回成功但未返回有效 token，请联系现场确认。",
                )
            return VerifyResult(ok=True, system_id=YONGFENG_SCRAP, message="永锋废钢登录验证成功")
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return _connect_result(
            YONGFENG_SCRAP,
            f"无法连接永锋废钢系统（{root}），请确认永锋 VPN 已连通：{exc}",
        )
    except Exception as exc:
        return _connect_result(YONGFENG_SCRAP, f"永锋废钢登录校验异常：{exc}")


def verify_yongfeng_packing(
    username: str,
    password: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 15.0,
) -> VerifyResult:
    """GET `/api/record/doLogin?account=&password=` 验证打包带账号。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        return _empty_result(YONGFENG_PACKING, "打包带账号和密码不能为空。")
    root = (base_url or CREDENTIAL_SPECS[YONGFENG_PACKING].url).rstrip("/")
    url = f"{root}{settings.vision.login_endpoint}"
    try:
        with _http_client(timeout) as client:
            try:
                client.get(f"{root}/")
            except Exception:
                pass
            resp = client.get(url, params={"account": username, "password": password})
            if resp.status_code in (401, 403):
                return _empty_result(
                    YONGFENG_PACKING,
                    f"打包带登录被拒绝（HTTP {resp.status_code}），请检查账号和密码。",
                )
            resp.raise_for_status()
            body = _json_body(resp)
            if body.get("success") is False:
                msg = str(body.get("message") or "账号或密码错误").strip()
                return _empty_result(YONGFENG_PACKING, f"打包带登录失败：{msg}")
            if body.get("success") is not True and not client.cookies:
                msg = str(body.get("message") or "登录未成功").strip()
                return _empty_result(YONGFENG_PACKING, f"打包带登录失败：{msg}")
            return VerifyResult(ok=True, system_id=YONGFENG_PACKING, message="打包带登录验证成功")
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return _connect_result(
            YONGFENG_PACKING,
            f"无法连接打包带系统（{root}），请确认永锋 VPN 已连通：{exc}",
        )
    except Exception as exc:
        return _connect_result(YONGFENG_PACKING, f"打包带登录校验异常：{exc}")


def verify_yongfeng_sinter_analysis(
    username: str,
    password: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 15.0,
) -> VerifyResult:
    """POST `/auth/api/sysmgr/sso/login` 验证烧结矿分析账号。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        return _empty_result(YONGFENG_SINTER_ANALYSIS, "烧结矿分析账号和密码不能为空。")
    root = (base_url or CREDENTIAL_SPECS[YONGFENG_SINTER_ANALYSIS].url).rstrip("/")
    url = f"{root}/auth/api/sysmgr/sso/login"
    try:
        with _http_client(timeout) as client:
            try:
                client.get(f"{root}/auth/")
            except Exception:
                pass
            resp = client.post(
                url,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "captchaCode": "",
                    "captchaId": "",
                    "account": username,
                    "domainNumber": "",
                    "password": password,
                },
            )
            if resp.status_code in (401, 403):
                return _empty_result(
                    YONGFENG_SINTER_ANALYSIS,
                    f"烧结矿分析登录被拒绝（HTTP {resp.status_code}），请检查账号和密码。",
                )
            resp.raise_for_status()
            body = _json_body(resp)
            msg = str(body.get("message") or body.get("msg") or "").strip()
            code = body.get("code")
            if body.get("success") is False or (
                code not in (None, 0, 200, "0", "200") and ("密码" in msg or "账号" in msg)
            ):
                return _empty_result(
                    YONGFENG_SINTER_ANALYSIS,
                    f"烧结矿分析登录失败：{msg or '账号或密码错误'}",
                )
            if "密码" in msg or "账号或" in msg:
                return _empty_result(
                    YONGFENG_SINTER_ANALYSIS,
                    f"烧结矿分析登录失败：{msg}",
                )
            return VerifyResult(
                ok=True,
                system_id=YONGFENG_SINTER_ANALYSIS,
                message="烧结矿分析登录验证成功",
            )
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return _connect_result(
            YONGFENG_SINTER_ANALYSIS,
            f"无法连接烧结矿分析系统（{root}），请确认永锋 VPN 已连通：{exc}",
        )
    except Exception as exc:
        return _connect_result(YONGFENG_SINTER_ANALYSIS, f"烧结矿分析登录校验异常：{exc}")


def verify_yongfeng_sinter_visual(
    username: str,
    password: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 15.0,
) -> VerifyResult:
    """GET `/furnace-particle-c3/api/record/doLogin`，失败再试 `/furnace-particle/...`。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        return _empty_result(YONGFENG_SINTER_VISUAL, "烧结矿视觉账号和密码不能为空。")
    root = (base_url or CREDENTIAL_SPECS[YONGFENG_SINTER_VISUAL].url).rstrip("/")
    paths = (
        "/furnace-particle-c3/api/record/doLogin",
        "/furnace-particle/api/record/doLogin",
    )
    last_auth_msg = ""
    last_server_msg = ""
    try:
        with _http_client(timeout) as client:
            try:
                client.get(f"{root}/")
            except Exception:
                pass
            for path in paths:
                resp = client.get(
                    f"{root}{path}",
                    params={"account": username, "password": password},
                )
                if resp.status_code in (401, 403):
                    last_auth_msg = (
                        f"烧结矿视觉登录被拒绝（HTTP {resp.status_code}），请检查账号和密码。"
                    )
                    continue
                if resp.status_code >= 500:
                    last_server_msg = f"烧结矿视觉服务异常（HTTP {resp.status_code}），请稍后重试。"
                    continue
                if resp.status_code >= 400:
                    last_server_msg = f"烧结矿视觉登录接口异常（HTTP {resp.status_code}）"
                    continue
                body = _json_body(resp)
                if body.get("success") is False:
                    last_auth_msg = (
                        f"烧结矿视觉登录失败：{str(body.get('message') or '账号或密码错误').strip()}"
                    )
                    continue
                if body.get("success") is True or client.cookies:
                    return VerifyResult(
                        ok=True,
                        system_id=YONGFENG_SINTER_VISUAL,
                        message="烧结矿视觉登录验证成功",
                    )
                last_auth_msg = "烧结矿视觉登录未成功，请检查账号和密码。"
            if last_auth_msg:
                return _empty_result(YONGFENG_SINTER_VISUAL, last_auth_msg)
            if last_server_msg:
                return _connect_result(YONGFENG_SINTER_VISUAL, last_server_msg)
            return _empty_result(
                YONGFENG_SINTER_VISUAL,
                "烧结矿视觉登录失败，请检查账号和密码。",
            )
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return _connect_result(
            YONGFENG_SINTER_VISUAL,
            f"无法连接烧结矿视觉系统（{root}），请确认永锋 VPN 已连通：{exc}",
        )
    except Exception as exc:
        return _connect_result(YONGFENG_SINTER_VISUAL, f"烧结矿视觉登录校验异常：{exc}")


def verify_yongfeng_upload(
    username: str,
    password: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 15.0,
) -> VerifyResult:
    """POST `/api/auth/login/` JSON 验证金睛账号。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        return _empty_result(YONGFENG_UPLOAD, "金睛账号和密码不能为空。")
    root = (base_url or CREDENTIAL_SPECS[YONGFENG_UPLOAD].url).rstrip("/")
    url = f"{root}/api/auth/login/"
    try:
        with _http_client(timeout) as client:
            resp = client.post(url, json={"username": username, "password": password})
            if resp.status_code in (401, 403):
                return _empty_result(
                    YONGFENG_UPLOAD,
                    f"金睛登录被拒绝（HTTP {resp.status_code}），请检查账号和密码。",
                )
            resp.raise_for_status()
            body = _json_body(resp)
            if body.get("code") != 0:
                msg = str(body.get("message") or "账号或密码错误").strip()
                return _empty_result(YONGFENG_UPLOAD, f"金睛登录失败：{msg}")
            token = (body.get("data") or {}).get("access") if isinstance(body.get("data"), dict) else ""
            if not token:
                return _connect_result(YONGFENG_UPLOAD, "金睛登录响应缺少 access token，请联系现场确认。")
            return VerifyResult(ok=True, system_id=YONGFENG_UPLOAD, message="金睛登录验证成功")
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return _connect_result(
            YONGFENG_UPLOAD,
            f"无法连接金睛平台（{root}），请确认网络已连通：{exc}",
        )
    except Exception as exc:
        return _connect_result(YONGFENG_UPLOAD, f"金睛登录校验异常：{exc}")


VERIFIERS: Dict[str, Callable[[str, str], VerifyResult]] = {
    SAIDI_BINXIN: verify_saidi_binxin,
    YONGYOU_BINXIN: verify_yongyou_binxin,
    SHENGLONG_SCRAP: verify_shenglong_scrap,
    YONGFENG_SCRAP: verify_yongfeng_scrap,
    YONGFENG_PACKING: verify_yongfeng_packing,
    YONGFENG_SINTER_ANALYSIS: verify_yongfeng_sinter_analysis,
    YONGFENG_SINTER_VISUAL: verify_yongfeng_sinter_visual,
    YONGFENG_UPLOAD: verify_yongfeng_upload,
}


def verify_credentials(system_id: str, username: str, password: str) -> VerifyResult:
    verifier = VERIFIERS.get(system_id)
    if verifier is None:
        return VerifyResult(
            ok=False,
            system_id=system_id,
            message=f"不支持校验的系统：{system_id}",
            is_auth_error=False,
        )
    return verifier(username, password)
