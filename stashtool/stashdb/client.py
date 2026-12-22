"""stashdb 会话：API Key 认证 + 主备回源。

stashdb.org（stash-box）支持两种认证：会话 Cookie 与 `ApiKey` 请求头。
本项目只用后者——一把 API Key 同时覆盖 GraphQL 查询、图片回源与收藏写入，
所以不再保存账号密码、也不再跑 6 小时续期的登录循环（那套依赖 `/login` 表单，
站点一改表单或多一步验证就会静默掉线）。

实测要点（2026-12，stashdb.org）：

1. 头名是 `ApiKey`（不是 `Authorization`）；无效 key 直接 401；
2. `me { id name }` 是验证 key 最轻的查询，收藏状态 `is_favorite` 随 key 走；
3. 旧配置（账号/密码/Cookie）在启动时自动换成 API Key 并清理掉——迁移只做一次，
   换不到就保留旧值，下次启动再试，不会把可用配置弄丢。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, Optional

import httpx

from .store import Store
from ..netguard import UnsafeUrlError, ensure_public_url, same_origin

log = logging.getLogger("stashtool.stashdb.client")

USER_AGENT = "Mozilla/5.0 (stashtool)"
MAX_BYTES_FETCH = 20 * 1024 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_CODES = (301, 302, 303, 307, 308)

_COOKIE_RE = re.compile(r"stashbox=([^;]+)")
_LEGACY_KEYS = ("STASHDB_USERNAME", "STASHDB_PASSWORD", "STASHDB_COOKIE")


class StashDBError(RuntimeError):
    """统一错误：`code` 供 API 层翻译成固定 JSON 形状。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class StashDBSession:
    def __init__(self, settings, store: Optional[Store] = None):
        self.settings = settings
        self.store = store or Store(settings)
        self._last_err: str = ""
        self._me: Optional[Dict[str, Any]] = None
        self._clients: Dict[str, httpx.AsyncClient] = {}
        self._loop_id: Optional[int] = None
        self._fail_streak = {"primary": 0, "fallback": 0}
        self._prefer_fallback = False
        self._fallback_until = 0.0
        self._task: Optional[asyncio.Task] = None

    # ---------------------------------------------------------------- 配置
    @property
    def base(self) -> str:
        base = str(self.settings.get("STASHDB_URL") or "https://stashdb.org").strip()
        base = base.rstrip("/")
        if base.endswith("/graphql"):
            base = base[: -len("/graphql")]
        return base

    @property
    def graphql_url(self) -> str:
        return self.base + "/graphql"

    @property
    def api_key(self) -> str:
        return str(self.settings.get("STASHDB_API_KEY") or "").strip()

    @property
    def proxy(self) -> str:
        return str(self.settings.get("STASHDB_PROXY") or "").strip()

    @property
    def prefer_proxy(self) -> bool:
        return bool(self.settings.get("STASHDB_PREFER_PROXY"))

    @property
    def verify_tls(self) -> bool:
        return bool(self.settings.get("STASHDB_VERIFY_TLS"))

    def enabled(self) -> bool:
        """配了 API Key 才算可用（stash-box 的 GraphQL 读接口也要求认证）。"""
        return bool(self.api_key)

    def logged_in(self) -> bool:
        """历史方法名：有 API Key 就视为「已登录」（浏览页的状态胶囊用它）。"""
        return self.enabled()

    def status(self) -> Dict[str, Any]:
        key = self.api_key
        return {
            "enabled": self.enabled(),
            "base": self.base,
            "auth": "apikey",
            "loggedIn": self.enabled(),
            "keySet": bool(key),
            "keyMask": (key[:4] + "…") if len(key) > 4 else ("已保存" if key else ""),
            "me": self._me,
            "lastErr": self._last_err,
        }

    # ---------------------------------------------------------------- HTTP
    def _transport_order(self) -> list[str]:
        if not self.proxy:
            return ["direct"]
        primary = "proxy" if self.prefer_proxy else "direct"
        fallback = "direct" if primary == "proxy" else "proxy"
        if self._prefer_fallback and time.time() < self._fallback_until:
            return [fallback, primary]
        return [primary, fallback]

    def _client(self, kind: str) -> httpx.AsyncClient:
        loop_id = id(asyncio.get_running_loop())
        if self._loop_id != loop_id:
            # 不同事件循环的 client 不能复用（测试里会多次 asyncio.run）
            self._clients = {}
            self._loop_id = loop_id
        client = self._clients.get(kind)
        if client is None or client.is_closed:
            kwargs: Dict[str, Any] = {
                "verify": self.verify_tls,
                "follow_redirects": False,
                "timeout": httpx.Timeout(60.0, connect=15.0),
            }
            if kind == "proxy":
                kwargs["proxy"] = self.proxy
            client = httpx.AsyncClient(**kwargs)
            self._clients[kind] = client
        return client

    async def aclose(self) -> None:
        for client in list(self._clients.values()):
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass
        self._clients = {}

    def _headers(self, url: str = "", extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """按目标地址取请求头：只有同源（与 STASHDB_URL 同 scheme/host/port）才带 API Key
        与 Origin/Referer/Cookie；图床、国旗、favicon 等第三方主机只给 User-Agent。"""
        headers: Dict[str, str] = {
            "User-Agent": USER_AGENT,
            # 要明文响应：压缩体会让错误体变成二进制、日志里也没法看
            "Accept-Encoding": "identity",
        }
        if url and same_origin(url, self.base):
            headers["Origin"] = self.base + "/"
            headers["Referer"] = self.base + "/"
            key = self.api_key
            if key:
                headers["ApiKey"] = key
            if extra:
                headers.update(extra)
        return headers

    def _note_failure(self, kind: str, reason: str) -> None:
        others = "fallback" if kind == "primary" else "primary"
        streak = self._fail_streak["primary" if kind != "fallback" else "fallback"] + 1
        self._fail_streak["primary" if kind != "fallback" else "fallback"] = streak
        if streak >= 3 and others:
            self._prefer_fallback = not self._prefer_fallback
            self._fallback_until = time.time() + 300
            self._fail_streak = {"primary": 0, "fallback": 0}
            log.warning("[stashdb] %s 连续失败 %d 次（%s），5 分钟内切换回源顺序", kind, streak, reason)

    def _note_ok(self) -> None:
        self._fail_streak = {"primary": 0, "fallback": 0}

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """按主备顺序尝试一次；网络错误/502/503/504 换另一条重试。

        `follow_redirects` 关掉，这里手动逐跳跟随并**每跳重算**鉴权头：
        跨域重定向不会再带 ApiKey / Cookie，也不会被带进内网地址。
        """
        from urllib.parse import urljoin

        last: Optional[Exception] = None
        headers = kwargs.pop("headers", None)
        current_method = method.upper()
        current_url = url
        body_kwargs = dict(kwargs)
        for _hop in range(_MAX_REDIRECTS + 1):
            resp: Optional[httpx.Response] = None
            for kind in self._transport_order():
                try:
                    resp = await self._client(kind).request(
                        current_method, current_url,
                        headers=self._headers(current_url, headers), **body_kwargs)
                except httpx.HTTPError as exc:
                    last = exc
                    self._note_failure(kind, str(exc)[:120])
                    continue
                if resp.status_code in (502, 503, 504):
                    last = StashDBError("upstream_failed", f"HTTP {resp.status_code}")
                    self._note_failure(kind, f"HTTP {resp.status_code}")
                    continue
                self._note_ok()
                break
            if resp is None:
                raise StashDBError("upstream_failed", str(last or "no route"))
            location = resp.headers.get("location")
            if resp.status_code not in _REDIRECT_CODES or not location:
                return resp
            current_url = urljoin(current_url, location)
            if not current_url.lower().startswith(("http://", "https://")):
                raise StashDBError("upstream_failed", f"重定向到不支持的地址：{current_url[:120]}")
            if resp.status_code == 303 or (resp.status_code in (301, 302)
                                           and current_method not in ("GET", "HEAD")):
                current_method = "GET"
                body_kwargs = {k: v for k, v in body_kwargs.items()
                               if k not in ("json", "data", "content")}
        raise StashDBError("upstream_failed", "重定向次数过多")

    # ---------------------------------------------------------------- 认证
    async def ensure_ready(self) -> None:
        if not self.enabled():
            raise StashDBError("not_configured", "未配置 StashDB API Key")

    async def me(self, query_override: Optional[str] = None) -> Dict[str, Any]:
        """`me { id name }`：验证 API Key 并拿到账号名（页面状态行用它）。"""
        data = await self.graphql(query_override or "query { me { id name } }")
        account = data.get("me") or {}
        self._me = {"id": account.get("id") or "", "name": account.get("name") or ""}
        self._last_err = ""
        return self._me

    async def verify(self) -> Dict[str, Any]:
        """验一次 key；失败把原因记进 `lastErr` 并重新抛出（端点翻译成 JSON）。"""
        try:
            account = await self.me()
        except StashDBError as exc:
            self._last_err = f"{exc.code}: {exc.detail}" if exc.detail else exc.code
            raise
        except Exception as exc:  # noqa: BLE001
            self._last_err = str(exc)[:300]
            raise StashDBError("upstream_failed", str(exc)[:300]) from exc
        log.info("[stashdb] API Key 有效（%s / %s）", self.base, (self._me or {}).get("name"))
        return account

    async def migrate_legacy_credentials(self) -> bool:
        """旧版账号密码/Cookie → API Key。

        步骤：用旧凭据登录拿 Cookie → `me { api_key }` → 写 STASHDB_API_KEY →
        清掉旧的三个键。任何一步失败都保持原状（下次启动再试）。
        返回是否真的完成了迁移。
        """
        if self.api_key:
            return False
        raw = getattr(self.settings, "_data", {}) or {}
        username = str(raw.get("STASHDB_USERNAME") or "").strip()
        password = str(raw.get("STASHDB_PASSWORD") or "")
        cookie = str(raw.get("STASHDB_COOKIE") or "").strip()
        if not ((username and password) or cookie):
            return False

        extra: Dict[str, str] = {}
        if username and password:
            try:
                resp = await self._request(
                    "POST", self.base + "/login",
                    data={"username": username, "password": password},
                )
            except StashDBError as exc:
                log.warning("[stashdb] 旧凭据登录失败，暂不迁移：%s", exc)
                return False
            if resp.status_code != 200:
                log.warning("[stashdb] 旧凭据登录失败：HTTP %s", resp.status_code)
                return False
            match = _COOKIE_RE.search(
                "\n".join(resp.headers.get_list("set-cookie")))
            if not match:
                log.warning("[stashdb] 旧凭据登录响应里没有 stashbox cookie")
                return False
            extra["Cookie"] = "stashbox=" + match.group(1)
        else:
            extra["Cookie"] = cookie if "stashbox=" in cookie else "stashbox=" + cookie

        try:
            data = await self.graphql_with_headers(
                "query { me { api_key name } }", extra)
        except StashDBError as exc:
            log.warning("[stashdb] 迁移时读取 API Key 失败：%s", exc)
            return False
        account = data.get("me") or {}
        key = str(account.get("api_key") or "").strip()
        if not key:
            log.warning("[stashdb] 账号里没有可用的 API Key，保留旧凭据")
            return False
        self.settings.update({"STASHDB_API_KEY": key})
        self.settings.drop_keys(_LEGACY_KEYS)
        self._me = {"id": account.get("id") or "", "name": account.get("name") or ""}
        self._last_err = ""
        log.info("[stashdb] 已把旧账号密码迁移为 API Key，并清理旧配置键")
        return True

    # ---------------------------------------------------------------- GraphQL
    async def graphql_with_headers(self, query: str, extra: Optional[Dict[str, str]],
                                   variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """带额外请求头的 GraphQL（只给迁移用：临时回退到 Cookie）。"""
        payload = {"query": query, "variables": variables or {}}
        resp = await self._request("POST", self.graphql_url, json=payload, headers=extra or {})
        if resp.status_code in (401, 403):
            raise StashDBError("not_authorized", f"HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise StashDBError("upstream_failed", f"HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise StashDBError("upstream_failed", f"响应不是 JSON: {exc}") from exc
        if data.get("errors"):
            raise StashDBError("upstream_failed", _first_error(data["errors"])[:300])
        return data.get("data") or {}

    async def graphql(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        await self.ensure_ready()
        payload = {"query": query, "variables": variables or {}}
        resp = await self._request("POST", self.graphql_url, json=payload)
        if resp.status_code in (401, 403):
            self._last_err = f"API Key 被拒（HTTP {resp.status_code}）"
            raise StashDBError("not_authorized", f"HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise StashDBError("upstream_failed", f"HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise StashDBError("upstream_failed", f"响应不是 JSON: {exc}") from exc
        if data.get("errors"):
            message = _first_error(data["errors"])
            lowered = message.lower()
            if "not authorized" in lowered or "unauthorized" in lowered or "api key" in lowered:
                self._last_err = message[:300]
                raise StashDBError("not_authorized", message)
            raise StashDBError("upstream_failed", message[:300])
        return data.get("data") or {}

    # ---------------------------------------------------------------- 后台
    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._bootstrap(), name="stashdb-auth")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        await self.aclose()

    async def _bootstrap(self) -> None:
        """启动时迁移旧凭据 + 验一次 key（失败只记 lastErr，不阻塞启动）。"""
        try:
            migrated = await self.migrate_legacy_credentials()
            if migrated:
                log.info("[stashdb] 旧凭据迁移完成，改用 API Key")
            if self.enabled():
                await self.verify()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._last_err = str(exc)[:300]
            log.warning("[stashdb] API Key 校验失败：%s", exc)

    # ---------------------------------------------------------------- 二进制
    async def fetch_bytes(self, url: str) -> Optional[httpx.Response]:
        """取图片/图标字节（失败返回 None）。

        只允许公网地址（挡住 favicon / 图床链到内网的 SSRF），响应体超上限直接丢。
        """
        try:
            url = await ensure_public_url(url)
        except UnsafeUrlError as exc:
            log.info("[stashdb] 拒绝回源地址：%s（%s）", str(url)[:120], exc)
            return None
        try:
            resp = await self._request("GET", url)
        except StashDBError:
            return None
        if resp.status_code >= 400:
            return None
        if len(resp.content) > MAX_BYTES_FETCH:
            log.warning("[stashdb] 回源响应过大（%d 字节）：%s", len(resp.content), url[:120])
            return None
        return resp


def _first_error(errors: Any) -> str:
    if not errors:
        return ""
    first = errors[0]
    if isinstance(first, dict):
        return str(first.get("message") or "")
    return str(first)
