#!/usr/bin/env python3
"""加固门禁：SSRF 校验 / 管理鉴权 / 资产 Content-Type / 下载路由顺序 / 设置原子性 / 刮削端点校验。

离线运行，不联网、不碰运行实例：
    PYTHONPATH=. python3 scripts/verify_hardening.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.requests import Request as StarletteRequest  # noqa: E402

from stashtool import netguard  # noqa: E402
from stashtool.downloads.api import build_downloads_router  # noqa: E402
from stashtool.emby import auth as emby_auth  # noqa: E402
from stashtool.scrape.config_fields import validate_endpoint  # noqa: E402
from stashtool.settings import Settings  # noqa: E402
from stashtool.stashdb import assets as sdb_assets  # noqa: E402
from stashtool.stashdb.store import Store as SdbStore  # noqa: E402

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


def _expect_raise(fn, exc_type=Exception):
    try:
        fn()
    except exc_type:
        return
    raise AssertionError(f"应当抛 {exc_type.__name__}")


# ---------------------------------------------------------------- SSRF 防护

@case
def test_netguard_rejects_private_urls():
    async def go():
        for url in ("http://127.0.0.1/x", "http://localhost/x", "http://[::1]/x",
                    "http://192.0.2.2/x", "http://169.254.169.254/latest/meta-data",
                    "file:///etc/passwd", "ftp://example.com/x", ""):
            try:
                await netguard.ensure_public_url(url)
            except netguard.UnsafeUrlError:
                continue
            raise AssertionError(f"应拒绝：{url!r}")
        # 字面量公网 IP 不需要 DNS，直接通过
        assert await netguard.ensure_public_url("https://8.8.8.8/a") == "https://8.8.8.8/a"
        assert netguard.same_origin("https://stashdb.org/graphql", "https://stashdb.org")
        assert not netguard.same_origin("https://cdn.example/a", "https://stashdb.org")
    asyncio.run(go())


# ---------------------------------------------------------------- 管理鉴权

def _fake_request(host: str, headers: dict | None = None, query: str = ""):
    scope = {
        "type": "http", "method": "GET", "path": "/admin/api/status",
        "query_string": query.encode(), "headers": [
            (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": (host, 12345),
    }
    return StarletteRequest(scope)


@case
def test_admin_auth_rules():
    st = SimpleNamespace(get=lambda key: {"ADMIN_AUTH_ENABLED": True,
                                          "ACCESS_TOKEN": "tok"}.get(key))
    # 1) 正常：请求头 token 通过
    emby_auth.check_admin(_fake_request("10.0.0.2", {"X-Admin-Token": "tok"}), st)
    # 2) 普通 admin 端点不接受查询串 token
    _expect_raise(lambda: emby_auth.check_admin(
        _fake_request("10.0.0.2", query="api_key=tok"), st), Exception)
    # 3) 图片端点显式 allow_query 才接受
    emby_auth.check_admin(_fake_request("10.0.0.2", query="api_key=tok"), st,
                          allow_query=True)
    # 4) 直连 127.0.0.1 免鉴权，但带代理转发头不算直连
    emby_auth.check_admin(_fake_request("127.0.0.1"), st)
    _expect_raise(lambda: emby_auth.check_admin(
        _fake_request("127.0.0.1", {"X-Forwarded-For": "8.8.8.8"}), st), Exception)
    # 5) 错误 token 拒绝
    _expect_raise(lambda: emby_auth.check_admin(
        _fake_request("10.0.0.2", {"X-Admin-Token": "nope"}), st), Exception)


# ---------------------------------------------------------------- 资产类型

@case
def test_asset_content_type_whitelist():
    with tempfile.TemporaryDirectory(prefix="st-hard-") as tmp:
        settings = Settings(tmp)
        settings.update({"STASHDB_IMAGE_TTL_DAYS": 30, "STASHDB_IMAGE_CACHE_GB": 1})
        store = SdbStore(settings)

        class FakeSession:
            def __init__(self, status, ctype, body):
                self._payload = httpx.Response(status, headers={"content-type": ctype},
                                               content=body)

            async def fetch_bytes(self, url):
                return self._payload

        def entry_for(kind, ctype, body):
            rt = SimpleNamespace(settings=settings, store=store,
                                 session=FakeSession(200, ctype, body))
            cache = sdb_assets.AssetCache(rt)
            return asyncio.run(cache.get_entry(kind, "abc", ""))

        from unittest.mock import patch

        # 本用例只验 Content-Type 白名单：把 SSRF 的 DNS 校验桩掉，避免依赖真实
        # 解析（无网/超时会变成「和被测逻辑无关的偶发失败」，之前在 Docker/发布
        # gates 里偶发报 AssertionError(None) 就是这个原因）。
        async def _allow(url):
            return url

        with patch.object(sdb_assets, "ensure_public_url", _allow):
            assert entry_for("favicon", "text/html", b"<script>alert(1)</script>") is None
            ok = entry_for("favicon", "image/x-icon", b"\x00\x00\x01\x00" + b"a" * 32)
            assert ok is not None and ok[1] == "image/x-icon", ok
            assert entry_for("flag", "text/html", b"<html>") is None
            assert entry_for("flag", "image/svg+xml", b"<svg/>") is not None


# ---------------------------------------------------------------- 下载路由

@case
def test_downloads_probe_route_not_shadowed():
    class FakeManager:
        paused = False

        def config(self):
            return {"cron": "0 */8 * * *", "poll": 30, "fallback": 60, "hot": 3600}

        class _Store:
            path = ":memory:"

            def stats(self):
                return {"total": 0, "by_state": {}}

        store = _Store()

        def probe(self):
            return {"cd2": {"ok": False}, "pikpak": {"ok": False}, "folders": []}

        def _next_cron(self, expr, now):
            return now + 3600

    app = FastAPI()
    app.state.settings = SimpleNamespace(get=lambda key: False)
    app.state.downloads = FakeManager()
    app.include_router(build_downloads_router())
    with TestClient(app) as client:
        resp = client.get("/admin/api/downloads/probe")
        assert resp.status_code == 200, (resp.status_code, resp.text)
        assert "cd2" in resp.json()
        # 非数字 task_id 不会命中 /{task_id:int}（404）；静态 /probe 已不再被吞
        assert client.get("/admin/api/downloads/abc").status_code in (404, 422)


# ---------------------------------------------------------------- 设置原子性

@case
def test_settings_update_is_atomic():
    with tempfile.TemporaryDirectory(prefix="st-hard-") as tmp:
        settings = Settings(tmp)
        before = settings.get("STASHDB_URL")
        try:
            settings.update({"STASHDB_URL": "https://example.test",
                             "DOWNLOAD_CRON": "not a cron"})
        except ValueError:
            pass
        else:
            raise AssertionError("非法 cron 应报错")
        assert settings.get("STASHDB_URL") == before, "校验失败不应改内存中的旧配置"


# ---------------------------------------------------------------- 刮削端点

@case
def test_scrape_endpoint_requires_graphql():
    assert validate_endpoint("https://stashdb.org/graphql/") == "https://stashdb.org/graphql"
    for bad in ("https://stashdb.org", "https://stashdb.org/", "https://stashdb.org/api"):
        _expect_raise(lambda value=bad: validate_endpoint(value), ValueError)


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"ok  {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
