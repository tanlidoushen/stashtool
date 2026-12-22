#!/usr/bin/env python3
"""门禁：StashDB 会话（API Key 认证 + 旧凭据迁移，离线）。

不联网：`httpx.MockTransport` 假上游直接判请求头与路径。断言
1) 请求头带 `ApiKey`（没有就是 not_configured，不再发 /login）；
2) `verify()` 用 `me { name }` 验证并记下账号；
3) 401 / GraphQL `not authorized` 都翻成 `not_authorized`；
4) 旧配置（账号/密码/Cookie）迁移成 STASHDB_API_KEY 并清掉旧键；
5) 迁移失败时保留旧键、不写半截配置。

跑法：`python3 scripts/verify_stashdb_auth.py`，全过输出 `OK n/n` 且退出码 0。
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from stashtool.settings import Settings  # noqa: E402
from stashtool.stashdb.client import StashDBSession, StashDBError  # noqa: E402

API_KEY = "eyJtest.key.for.gate"
LEGACY_USER = "someone"
LEGACY_PASS = "secret"
LEGACY_KEY = "migrated-api-key"

_PASS = 0
_FAIL = 0
_FAILURES: List[str] = []


def check(name: str, condition: Any, detail: str = "") -> None:
    global _PASS, _FAIL
    if condition:
        _PASS += 1
    else:
        _FAIL += 1
        _FAILURES.append(f"{name}{('：' + detail) if detail else ''}")


def check_eq(name: str, actual: Any, expected: Any) -> None:
    check(name, actual == expected, f"期望 {expected!r}，实际 {actual!r}")


class Upstream:
    """假 stash-box：/login 发 cookie、/graphql 认 ApiKey/Cookie。"""

    def __init__(self, *, fail_login: bool = False, login_key: Optional[str] = LEGACY_KEY):
        self.requests: List[Dict[str, Any]] = []
        self.fail_login = fail_login
        self.login_key = login_key

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode() if request.content else ""
        self.requests.append({
            "path": request.url.path,
            "headers": dict(request.headers),
            "body": body,
        })
        if request.url.path == "/login":
            if self.fail_login:
                return httpx.Response(401, text="bad login")
            return httpx.Response(200, headers={"set-cookie": "stashbox=abc123; Path=/; HttpOnly"})
        if request.url.path == "/graphql":
            payload = json.loads(body or "{}")
            query = payload.get("query") or ""
            api_key = request.headers.get("apikey")
            cookie = request.headers.get("cookie") or ""
            if "api_key" in query:
                # 迁移查询：只认 Cookie（此时还没有 Key）
                if "stashbox=abc123" not in cookie:
                    return httpx.Response(401, text="not authorized")
                return httpx.Response(200, json={"data": {"me": {
                    "id": "uid-1", "name": LEGACY_USER, "api_key": self.login_key}}})
            if api_key != API_KEY and "stashbox=abc123" not in cookie:
                return httpx.Response(401, text="not authorized")
            if "me" in query:
                return httpx.Response(200, json={"data": {"me": {"id": "uid-1", "name": "someone"}}})
            return httpx.Response(200, json={"data": {"ok": True}})
        return httpx.Response(404, text="not found")


def make_env(upstream: Upstream, *, data: Optional[Dict[str, Any]] = None) -> tuple[Settings, StashDBSession]:
    tmp = tempfile.mkdtemp(prefix="stashdb-auth-")
    settings = Settings(config_dir=tmp)
    settings._data.update({
        "STASHDB_URL": "https://stashdb.test",
        "STASHDB_PROXY": "",
        "STASHDB_PREFER_PROXY": False,
        "STASHDB_VERIFY_TLS": False,
    })
    settings._data.update(data or {})
    settings.save()
    session = StashDBSession(settings)
    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler))
    session._client = lambda kind: client  # type: ignore[method-assign]
    return settings, session


async def test_api_key(upstream: Upstream) -> None:
    settings, session = make_env(upstream, data={"STASHDB_API_KEY": API_KEY})
    check("配了 Key 就算可用", session.enabled() is True)
    status = session.status()
    check_eq("状态认证方式", status.get("auth"), "apikey")
    check_eq("状态 keySet", status.get("keySet"), True)
    check("状态掩码不泄全 Key", status.get("keyMask") == API_KEY[:4] + "…", str(status.get("keyMask")))

    await session.graphql("query { queryScenes { count } }")
    headers = upstream.requests[-1]["headers"]
    check_eq("GraphQL 带 ApiKey 头", headers.get("apikey"), API_KEY)
    check("不再带 Cookie", "cookie" not in headers)

    account = await session.verify()
    check_eq("verify 拿到账号名", account.get("name"), "someone")
    check_eq("状态里记下 me", (session.status().get("me") or {}).get("id"), "uid-1")

    # 401：Key 被拒 → not_authorized，且不发 /login
    bad = Upstream()
    _, session_bad = make_env(bad, data={"STASHDB_API_KEY": "wrong"})
    try:
        await session_bad.graphql("query { me { name } }")
        check("错误 Key 抛 not_authorized", False)
    except StashDBError as exc:
        check_eq("错误 Key 抛 not_authorized", exc.code, "not_authorized")
    check("不再自动登录", all(r["path"] != "/login" for r in bad.requests))
    await session.aclose()
    await session_bad.aclose()


async def test_headers_without_key(upstream: Upstream) -> None:
    _, session = make_env(upstream)
    try:
        await session.graphql("query { me { name } }")
        check("没 Key 抛 not_configured", False)
    except StashDBError as exc:
        check_eq("没 Key 抛 not_configured", exc.code, "not_configured")
    check("没 Key 不打上游", len(upstream.requests) == 0)
    await session.aclose()


async def test_migration() -> None:
    upstream = Upstream()
    settings, session = make_env(upstream, data={
        "STASHDB_USERNAME": LEGACY_USER,
        "STASHDB_PASSWORD": LEGACY_PASS,
    })
    ok = await session.migrate_legacy_credentials()
    check("迁移成功", ok is True)
    check_eq("迁移写入 API Key", settings.get("STASHDB_API_KEY"), LEGACY_KEY)
    check_eq("UI 读取时 Key 打码", settings.as_dict(include_secrets=False).get("STASHDB_API_KEY"), "******")
    raw = json.loads(Path(settings.path).read_text(encoding="utf-8"))
    check("config.json 里不再有旧账号键",
          not ({"STASHDB_USERNAME", "STASHDB_PASSWORD", "STASHDB_COOKIE"} & set(raw)), str(sorted(raw)))
    login = [r for r in upstream.requests if r["path"] == "/login"]
    check_eq("/login 用表单账号密码", parse_qs(login[-1]["body"]).get("username"), [LEGACY_USER])
    migrated = [r for r in upstream.requests if "api_key" in r["body"]]
    check("/ 迁移查询带 Cookie", "stashbox=abc123" in migrated[-1]["headers"].get("cookie", ""))
    await session.aclose()

    # 账号里没有 Key：保留旧配置，不写空值
    no_key = Upstream(login_key="")
    settings2, session2 = make_env(no_key, data={
        "STASHDB_USERNAME": LEGACY_USER, "STASHDB_PASSWORD": LEGACY_PASS,
    })
    ok = await session2.migrate_legacy_credentials()
    check_eq("账号没有 Key 时不迁移", ok, False)
    check_eq("旧账号仍保留", settings2._data.get("STASHDB_USERNAME"), LEGACY_USER)
    check_eq("没有写入空 Key", settings2._data.get("STASHDB_API_KEY"), None)
    await session2.aclose()

    # 登录失败：同样保留
    fail = Upstream(fail_login=True)
    settings3, session3 = make_env(fail, data={
        "STASHDB_USERNAME": LEGACY_USER, "STASHDB_PASSWORD": LEGACY_PASS,
    })
    check_eq("登录失败不迁移", await session3.migrate_legacy_credentials(), False)
    check_eq("登录失败保留旧键", settings3._data.get("STASHDB_PASSWORD"), LEGACY_PASS)
    await session3.aclose()


async def main() -> int:
    await test_api_key(Upstream())
    await test_headers_without_key(Upstream())
    await test_migration()
    print(f"OK {_PASS}/{_PASS + _FAIL}" if not _FAIL else f"FAIL {_FAIL}/{_PASS + _FAIL}")
    for line in _FAILURES:
        print("  !!", line)
    return 0 if not _FAIL else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
