"""最小可用的 Stash 访问层。

- `StashClient.query()`：GraphQL，失败抛 `StashError`（**不像 sjp 那样静默吞掉**，
  静默吞会让 "Variable $x is never used" 这类错表现成空列表，排查成本极高）。
- `StashClient.fetch_image()` / `stream()`：图片与视频字节流（带 ApiKey）。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator, Dict, Optional

import httpx

log = logging.getLogger("stashtool.stash")


class StashError(RuntimeError):
    pass


class StashClient:
    def __init__(self, settings):
        self.settings = settings
        self._client: Optional[httpx.AsyncClient] = None
        self._loop_id: Optional[int] = None
        self._lock = asyncio.Lock()

    # -- plumbing
    @property
    def base(self) -> str:
        return str(self.settings.get("STASH_URL") or "").rstrip("/")

    @property
    def graphql_url(self) -> str:
        return self.base + str(self.settings.get("STASH_GRAPHQL_PATH") or "/graphql")

    def _headers(self) -> Dict[str, str]:
        key = self.settings.get("STASH_API_KEY")
        return {"ApiKey": key} if key else {}

    async def _get_client(self) -> httpx.AsyncClient:
        loop_id = id(asyncio.get_running_loop())
        async with self._lock:
            if self._client is None or self._client.is_closed or self._loop_id != loop_id:
                self._client = httpx.AsyncClient(
                    timeout=httpx.Timeout(30.0, connect=10.0),
                    verify=bool(self.settings.get("STASH_VERIFY_TLS")),
                    follow_redirects=True,
                )
                self._loop_id = loop_id
            return self._client

    async def aclose(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    # -- graphql
    async def query(self, query: str, variables: Optional[Dict[str, Any]] = None,
                    *, timeout: Optional[float] = None) -> Dict[str, Any]:
        # 公共模式：给 findScenes 补上「屏蔽标签」的排除条件（响应层过滤是兜底）。
        from ..emby import public_filter
        if public_filter.is_public_request():
            query, variables = public_filter.prepare_query(query, variables)
        client = await self._get_client()
        extra: Dict[str, Any] = {"timeout": timeout} if timeout else {}
        try:
            resp = await client.post(
                self.graphql_url, json={"query": query, "variables": variables or {}},
                headers=self._headers(), **extra,
            )
        except httpx.HTTPError as exc:
            raise StashError(f"connect failed: {exc}") from exc
        if resp.status_code >= 400:
            raise StashError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        payload = resp.json()
        if payload.get("errors"):
            raise StashError(str(payload["errors"])[:500])
        return payload.get("data") or {}

    async def version(self) -> Optional[str]:
        try:
            data = await self.query("{ version { version } }")
            return (data.get("version") or {}).get("version")
        except StashError:
            return None

    async def stats(self) -> Dict[str, Any]:
        data = await self.query(
            "{ stats { scene_count performer_count studio_count tag_count } }")
        return data.get("stats") or {}

    # -- binaries
    async def fetch_image(self, path: str) -> Optional[Dict[str, Any]]:
        client = await self._get_client()
        resp = await client.get(self.base + path, headers=self._headers())
        if resp.status_code >= 400:
            return None
        return {
            "body": resp.content,
            "content_type": resp.headers.get("content-type", "image/jpeg"),
        }

    async def probe(self, path: str, limit: int = 4096) -> Optional[Dict[str, Any]]:
        """只取头部一小段：判断某个产物文件在不在（Stash 对 HEAD 不一定支持）。

        返回 `{status, length, content_type}`；请求本身失败返回 None（调用方别据此定罪）。
        """
        client = await self._get_client()
        try:
            resp = await client.get(
                self.base + path,
                headers={**self._headers(), "Range": f"bytes=0-{max(0, int(limit) - 1)}"})
        except httpx.HTTPError as exc:
            log.warning("[stash] probe %s 失败：%s", path, exc)
            return None
        return {
            "status": resp.status_code,
            "length": len(resp.content),
            "content_type": resp.headers.get("content-type", ""),
        }

    async def open(self, path: str, headers: Optional[Dict[str, str]] = None,
                   follow_redirects: bool = True, timeout: Optional[float] = None):
        """流式打开（视频/HLS）；调用方负责读 `resp.aiter_raw()`。

        `timeout` 是「等首字节」的上限：Stash 会 302 到网盘 CDN，冷启动常 >5s，
        所以视频流要显式给 60s，别吃 client 默认的 30s。
        """
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _ctx():
            client = await self._get_client()
            merged = dict(self._headers())
            merged.update(headers or {})
            kwargs = {"follow_redirects": follow_redirects}
            if timeout:
                kwargs["timeout"] = httpx.Timeout(timeout, connect=15.0)
            async with client.stream("GET", self.base + path, headers=merged,
                                     **kwargs) as resp:
                yield resp

        return _ctx()



stash_client: Optional[StashClient] = None


def bind(client: StashClient) -> StashClient:
    global stash_client
    stash_client = client
    return client
