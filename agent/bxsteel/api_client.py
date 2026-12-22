"""镔鑫系统 HTTP API 客户端。

业务页：http://172.31.1.102:8081/fcs-web/#/process/process-home
登录：POST /fcs/auth/login  (form-encoded: employeeId + password)
    响应 data.tokenInfo.tokenValue 用作后续请求的 `token` 请求头。
列表：GET /fcs/intelligence/intelliTaskInfo/page
    参数 pageIndex / pageSize / startTime / endTime (YYYY-MM-DD HH:mm:ss)
详情：GET /fcs/intelligence/intelliTaskInfo/getCheckDetail?flowCode=<uuid>
图片：详情 oneCheckSummaryDTOList.originImageUrl
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

import requests

from agent.task_control import TaskCancelled, check_cancelled

logger = logging.getLogger(__name__)


class ApiError(RuntimeError):
    """API 返回 meta.success=False 时抛出。"""


class BxsteelAuthError(ApiError):
    """镔鑫赛迪系统登录被拒绝（账号密码错误或已过期）。"""


@dataclass
class ApiClient:
    base_url: str
    token: Optional[str] = None
    timeout_s: float = 20.0
    connect_timeout_s: float = 5.0
    session: requests.Session = field(default_factory=requests.Session)
    retries: int = 1
    retry_sleep_s: float = 1.0
    username: str = ""
    password: str = field(default="", repr=False)
    token_file: Optional[Path] = None

    def login(self, username: str, password: str) -> str:
        url = f"{self.base_url}/fcs/auth/login"
        resp = self.session.post(
            url,
            data={"employeeId": username, "password": password},
            headers={"content-type": "application/x-www-form-urlencoded"},
            timeout=(self.connect_timeout_s, self.timeout_s),
        )
        if resp.status_code in (401, 403):
            raise BxsteelAuthError(
                f"登录被拒绝 (HTTP {resp.status_code})，请检查工号和密码"
            )
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError as exc:
            preview = (resp.text or "")[:200].replace("\n", " ")
            raise ApiError(
                f"登录响应非 JSON (HTTP {resp.status_code}): {preview}"
            ) from exc
        meta = payload.get("meta") if isinstance(payload, dict) else {}
        if not isinstance(meta, dict):
            meta = {}
        if not meta.get("success"):
            msg = meta.get("message") or str(meta)
            raise BxsteelAuthError(f"登录失败：{msg}")
        data = payload.get("data") if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            data = {}
        token_info = data.get("tokenInfo") if isinstance(data.get("tokenInfo"), dict) else {}
        token = (
            token_info.get("tokenValue")
            or data.get("tokenValue")
            or data.get("token")
            or resp.cookies.get("satoken")
            or self.session.cookies.get("satoken")
        )
        if not token:
            raise ApiError(f"登录响应缺少 tokenValue：{payload}")
        self.token = token
        logger.info(
            "登录成功：user=%s name=%s",
            username,
            data.get("userFullName"),
        )
        return token

    def load_token(self, token_file: Path, *, expected_username: Optional[str] = None) -> bool:
        try:
            obj = json.loads(token_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(obj, dict):
            return False
        if expected_username is not None:
            cached_user = obj.get("username")
            if cached_user and str(cached_user) != str(expected_username):
                logger.info("缓存 token 属于其他工号，忽略并重新登录")
                return False
        tok = obj.get("token")
        if not tok:
            return False
        self.token = tok
        return True

    def save_token(self, token_file: Path, *, username: Optional[str] = None) -> None:
        token_file.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {"token": self.token, "saved_at": time.time()}
        if username:
            payload["username"] = username
        token_file.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )

    def ensure_login(
        self,
        username: str,
        password: str,
        token_file: Optional[Path] = None,
    ) -> str:
        self.username = username
        self.password = password
        self.token_file = token_file
        if token_file is not None and self.load_token(token_file, expected_username=username):
            try:
                self._request(
                    "GET",
                    "/fcs/intelligence/intelliTaskInfo/page",
                    params={"pageIndex": 1, "pageSize": 1},
                    _allow_reauth=False,
                )
                logger.info("复用缓存 token")
                return self.token or ""
            except (ApiError, requests.HTTPError) as exc:
                logger.info("缓存 token 无效（%s），重新登录", exc)
                self.token = None

        try:
            self.login(username, password)
        except BxsteelAuthError:
            if token_file is not None and token_file.exists():
                try:
                    token_file.unlink()
                except OSError:
                    pass
            raise
        if token_file is not None:
            try:
                self.save_token(token_file, username=username)
            except OSError as exc:
                logger.warning("保存缓存 token 失败（忽略继续）：%s", exc)
        return self.token or ""

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        _reauthenticated: bool = False,
        _allow_reauth: bool = True,
    ) -> Any:
        url = f"{self.base_url}{path}"
        reauthenticated = bool(_reauthenticated)

        for _attempt in range(2):
            headers = {"accept": "application/json"}
            if self.token:
                headers["token"] = self.token

            try:
                resp = self.session.request(
                    method=method,
                    url=url,
                    params=params,
                    data=data,
                    headers=headers,
                    timeout=(self.connect_timeout_s, self.timeout_s),
                )
                payload: Any = {}
                json_err: Optional[Exception] = None
                if resp.content:
                    try:
                        payload = resp.json()
                    except ValueError as exc:
                        json_err = exc
                meta = payload.get("meta") if isinstance(payload, dict) else {}
                if not isinstance(meta, dict):
                    meta = {}
                code_raw = meta.get("code")
                code_str = str(code_raw).strip() if code_raw is not None else ""
                message = str(meta.get("message") or "")
                auth_expired = (
                    resp.status_code in (401, 403)
                    or code_str in {"401", "403"}
                    or "未登录" in message
                    or ("登录" in message and "失效" in message)
                )
                if auth_expired:
                    self.token = None
                    if (
                        _allow_reauth
                        and not reauthenticated
                        and self.username
                        and self.password
                    ):
                        reauthenticated = True
                        self.login(self.username, self.password)
                        if self.token_file is not None:
                            try:
                                self.save_token(self.token_file, username=self.username)
                            except OSError as exc:
                                logger.warning("保存缓存 token 失败（忽略继续）：%s", exc)
                        continue
                    raise BxsteelAuthError(
                        f"镔鑫赛迪登录已失效：{message or f'HTTP {resp.status_code}'}"
                    )
                resp.raise_for_status()
                if json_err is not None:
                    preview = (resp.text or "")[:200].replace("\n", " ")
                    raise RuntimeError(
                        f"请求返回非 JSON：{method} {path} (HTTP {resp.status_code}): {preview}"
                    ) from json_err
                if not meta.get("success"):
                    raise ApiError(f"{method} {path} -> meta={meta}")
                return payload.get("data")
            except (BxsteelAuthError, ApiError):
                raise
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as exc:
                logger.warning("请求失败 %s %s: %s", method, path, exc)
                raise RuntimeError(f"请求失败：{method} {path}: {exc}") from exc

        raise BxsteelAuthError(f"镔鑫赛迪登录已失效：{method} {path}")

    def list_judgments(
        self,
        page_index: int = 1,
        page_size: int = 50,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "pageIndex": page_index,
            "pageSize": page_size,
        }
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time
        data = self._request(
            "GET", "/fcs/intelligence/intelliTaskInfo/page", params=params
        )
        return data or {}

    def iter_judgments_by_date(
        self,
        start_time: str,
        end_time: str,
        page_size: int = 50,
    ) -> Iterator[dict[str, Any]]:
        page_index = 1
        while True:
            page = self.list_judgments(
                page_index=page_index,
                page_size=page_size,
                start_time=start_time,
                end_time=end_time,
            )
            records = page.get("records") or []
            if not records:
                return
            for rec in records:
                yield rec
            total = page.get("total") or 0
            if page_index * page_size >= total:
                return
            page_index += 1

    def get_check_detail(self, flow_code: str) -> dict[str, Any]:
        data = self._request(
            "GET",
            "/fcs/intelligence/intelliTaskInfo/getCheckDetail",
            params={"flowCode": flow_code},
        )
        return data or {}

    def download_image(self, url: str, dest: Path) -> int:
        dest.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, self.retries + 1):
            check_cancelled()
            tmp = dest.with_suffix(dest.suffix + ".part")
            try:
                with self.session.get(
                    url,
                    timeout=(self.connect_timeout_s, self.timeout_s),
                    stream=True,
                ) as resp:
                    if resp.status_code in (401, 403):
                        raise BxsteelAuthError(
                            f"图片下载鉴权失败 (HTTP {resp.status_code})"
                        )
                    resp.raise_for_status()
                    size = 0
                    with tmp.open("wb") as f:
                        for chunk in resp.iter_content(chunk_size=64 * 1024):
                            check_cancelled()
                            if chunk:
                                f.write(chunk)
                                size += len(chunk)
                tmp.replace(dest)
                return size
            except (TaskCancelled, BxsteelAuthError):
                tmp.unlink(missing_ok=True)
                raise
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as exc:
                tmp.unlink(missing_ok=True)
                logger.warning(
                    "下载失败 (attempt %d/%d) %s: %s", attempt, self.retries, url, exc
                )
                if attempt < self.retries:
                    time.sleep(self.retry_sleep_s * attempt)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        raise RuntimeError(f"下载失败：{url}")
