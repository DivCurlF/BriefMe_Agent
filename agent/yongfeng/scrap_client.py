"""永锋废钢检判系统客户端；独立于盛隆客户端。

只走 http://vision.lg.china-yongfeng.com/srape-steel ，Cookie 名 satoken。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

import requests
import urllib3

from agent.credentials import YONGFENG_SCRAP, CredentialAuthError, credential_store
from agent.task_control import TaskCancelled, check_cancelled
from config.settings import settings
from .scrap_models import YongfengRecord

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

PAGE_SIZE = 200
MAX_PAGES = 500
LOGIN_RETRIES = 1
LOGIN_RETRY_DELAY = 1.5
CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 20.0


def _token_from_login(body: dict, cookie_value: str | None) -> str:
    """JSON tokenInfo 优先，其次 Cookie satoken / data.tokenValue。"""
    data = body.get("data") or {}
    token_info = data.get("tokenInfo") or {}
    return (
        str(token_info.get("tokenValue") or "").strip()
        or str(cookie_value or "").strip()
        or str(data.get("tokenValue") or "").strip()
    )


class YongfengScrapClient:
    def __init__(
        self,
        employee_id: Optional[str] = None,
        password: Optional[str] = None,
    ) -> None:
        from dataclasses import replace

        cfg = settings.yongfeng_scrap
        if employee_id is not None or password is not None:
            cfg = replace(
                cfg,
                employee_id=(employee_id if employee_id is not None else cfg.employee_id),
                password=(password if password is not None else cfg.password),
            )
        else:
            rec = credential_store.get_effective(YONGFENG_SCRAP)
            if rec is not None:
                cfg = replace(cfg, employee_id=rec.username, password=rec.password)
        self.cfg = cfg
        self.base_url = cfg.base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json, text/plain, */*",
            "User-Agent": "Mozilla/5.0",
        })
        self.token: str | None = None

    def sync_credentials(self, employee_id: str, password: str) -> None:
        from dataclasses import replace

        if self.cfg.employee_id != employee_id or self.cfg.password != password:
            self.cfg = replace(self.cfg, employee_id=employee_id, password=password)
            self.token = None

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> "YongfengScrapClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _cookie_value(self, name: str) -> str:
        """读取 Cookie；同名多条时取最后一条，避免 CookieConflictError。"""
        matches = [c.value for c in self.session.cookies if c.name == name]
        if not matches:
            return ""
        return str(matches[-1] or "").strip()

    def _set_auth_cookie(self, token: str) -> None:
        """只保留一条 satoken，防止重复登录后 jar 里同名冲突。"""
        name = self.cfg.cookie_name
        for cookie in list(self.session.cookies):
            if cookie.name == name:
                self.session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        self.session.cookies.set(name, token)

    def login(self) -> None:
        last_err: Exception | None = None
        for attempt in range(1, LOGIN_RETRIES + 1):
            check_cancelled()
            try:
                resp = self.session.post(
                    f"{self.base_url}{self.cfg.login_endpoint}",
                    params={"employeeId": self.cfg.employee_id, "password": self.cfg.password},
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Content-Length": "0"},
                    data=b"",
                    timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
                    verify=False,
                )
                if getattr(resp, "status_code", 200) in (401, 403):
                    raise CredentialAuthError(
                        YONGFENG_SCRAP,
                        f"登录被拒绝 (HTTP {resp.status_code})，请检查工号和密码",
                    )
                resp.raise_for_status()
                body = resp.json()
                if not (body.get("meta") or {}).get("success"):
                    meta = body.get("meta") or {}
                    raise CredentialAuthError(
                        YONGFENG_SCRAP,
                        f"登录失败: {meta.get('message')} (code={meta.get('code')})",
                    )
                self.token = _token_from_login(
                    body, self._cookie_value(self.cfg.cookie_name)
                )
                if not self.token:
                    raise RuntimeError("永锋登录成功但未返回 token / satoken")
                self._set_auth_cookie(self.token)
                logger.info("永锋废钢系统登录成功 token=%s…", self.token[:8])
                return
            except (CredentialAuthError, TaskCancelled):
                raise
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                logger.warning("永锋登录尝试 %d/%d 失败: %s", attempt, LOGIN_RETRIES, exc)
                if attempt < LOGIN_RETRIES:
                    time.sleep(LOGIN_RETRY_DELAY)
        raise RuntimeError(f"永锋登录失败（已重试{LOGIN_RETRIES}次）: {last_err}")

    def _headers(self) -> dict[str, str]:
        return {"token": self.token or ""}

    def _request_json(
        self,
        method: str,
        endpoint: str,
        *,
        _retried: bool = False,
        **kwargs: Any,
    ) -> dict:
        check_cancelled()
        if not self.token:
            self.login()
        resp = self.session.request(
            method,
            f"{self.base_url}{endpoint}",
            headers=self._headers(),
            timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
            verify=False,
            **kwargs,
        )
        if resp.status_code in (401, 403):
            if not _retried:
                logger.warning("永锋 token 失效（HTTP %s），重新登录后重试", resp.status_code)
                self.login()
                return self._request_json(method, endpoint, _retried=True, **kwargs)
            raise CredentialAuthError(
                YONGFENG_SCRAP,
                f"永锋请求被拒绝 (HTTP {resp.status_code})，登录凭证已失效，请重新登录",
            )
        resp.raise_for_status()
        body = resp.json()
        meta = body.get("meta") or {}
        if not meta.get("success"):
            code = meta.get("code")
            code_str = str(code).strip() if code is not None else ""
            msg = str(meta.get("message") or "")
            auth_expired = (
                code_str in {"401", "403"}
                or "未登录" in msg
                or ("登录" in msg and "失效" in msg)
            )
            if auth_expired:
                if not _retried:
                    logger.warning("永锋 token 疑似失效，重新登录后重试: %s", msg)
                    self.login()
                    return self._request_json(method, endpoint, _retried=True, **kwargs)
                raise CredentialAuthError(
                    YONGFENG_SCRAP,
                    f"永锋登录凭证已失效：{msg or f'code={code}'}",
                )
            raise RuntimeError(f"永锋接口失败: {meta.get('message')}")
        return body

    def query_list_by_date(self, date_str: str) -> list[YongfengRecord]:
        """查某一天全部车次（按 data.pages / total 翻完）。"""
        start_time = f"{date_str} 00:00:00"
        end_time = f"{date_str} 23:59:59"
        all_records: list[YongfengRecord] = []
        seen_flows: set[str] = set()
        page = 1
        while page <= MAX_PAGES:
            body = self._request_json(
                "GET",
                self.cfg.list_endpoint,
                params={
                    # 这个接口不认 current/size：size 会被忽略成 10，current 翻页不生效。
                    # 实测 pageIndex + pageSize 才能翻完一天。
                    "pageIndex": page,
                    "pageSize": PAGE_SIZE,
                    "startTime": start_time,
                    "endTime": end_time,
                },
            )
            data = body.get("data") or {}
            records = data.get("records") or []
            new_on_page = 0
            for item in records:
                rec = YongfengRecord.from_dict(item)
                if rec.flow_code and rec.flow_code in seen_flows:
                    continue
                if rec.flow_code:
                    seen_flows.add(rec.flow_code)
                all_records.append(rec)
                new_on_page += 1
            total_pages = int(data.get("pages") or 1)
            total = int(data.get("total") or 0)
            logger.info(
                "永锋列表 %s 第 %d/%d 页, 本页 %d 条, 累计 %d 条",
                date_str, page, total_pages, len(records), len(all_records),
            )
            if page >= total_pages or not records or new_on_page == 0:
                break
            if total and len(all_records) >= total:
                break
            page += 1
        return all_records

    def get_detail_by_flow(
        self,
        flow_code: str,
        station_number: Optional[int | str] = None,
    ) -> dict:
        params: dict[str, Any] = {"flowCode": flow_code}
        if isinstance(station_number, (list, tuple)) and station_number:
            params["stationNumber"] = station_number[-1]
        elif station_number not in (None, "", 0):
            params["stationNumber"] = station_number
        body = self._request_json("GET", self.cfg.detail_endpoint, params=params)
        return body.get("data") or {}
