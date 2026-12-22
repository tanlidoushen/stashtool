#!/usr/bin/env python3
"""StashDB 资产缓存门禁：全部假上游，不访问真实网络。

覆盖 docs/90 §9 对 ``verify_stashdb_assets.py`` 的要求：

- MISS → HIT（第二次不再回源）
- 单飞（并发 5 个同 key 只回源 1 次）
- 非 200 不写盘
- TTL 过期后回源
- Content-Type 透传（image/webp）
- 容量清理（写入多个大于上限的文件后 enforce 删最旧）
- flag 回源失败回落
- API 层：img/flag/favicon、maxheight 限制、404、X-Cache-Status

用法：``python3 scripts/verify_stashdb_assets.py``，成功输出 ``OK n/n``、退出码 0。
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from stashtool.stashdb.assets import AssetCache  # noqa: E402
from stashtool.stashdb.store import Store  # noqa: E402

CHECKS = 0
FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    line = ("  ok   " if ok else "  FAIL ") + name
    if detail and not ok:
        line += f"  [{detail}]"
    print(line)
    if not ok:
        FAILS.append(name)


def resp(body: bytes, ct: str = "image/webp", status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body, headers={"content-type": ct})


class FakeSettings:
    """只实现 Settings.get / config_dir，够 Store 与 AssetCache 用。"""

    def __init__(self, config_dir: str, values: dict | None = None):
        self.config_dir = config_dir
        self.values = {"STASHDB_IMAGE_TTL_DAYS": 30,
                       "STASHDB_IMAGE_CACHE_GB": 10}
        if values:
            self.values.update(values)

    def get(self, key: str):
        return self.values.get(key)


class FakeSession:
    def __init__(self, base: str = "https://stashdb.test"):
        self.base = base
        self.calls: list[str] = []
        self.handler = None
        self.delay = 0.0

    async def fetch_bytes(self, url: str):
        self.calls.append(url)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.handler is None:
            return None
        return self.handler(url)


def make_runtime(config_dir: str, values: dict | None = None):
    settings = FakeSettings(config_dir, values)
    store = Store(settings)
    session = FakeSession()

    class Rt:
        pass

    rt = Rt()
    rt.settings = settings
    rt.store = store
    rt.session = session
    cache = AssetCache(rt)
    rt.assets = lambda: cache  # type: ignore[assignment]
    return rt, cache, session


def digest_of(kind: str, key: str, query: str = "") -> str:
    return hashlib.sha1(f"{kind}:{key}:{query}".encode("utf-8")).hexdigest()


# ============================================================ 资产缓存单元
async def test_miss_hit(tmp: str) -> None:
    counter = {"n": 0}

    def handler(url: str):
        counter["n"] += 1
        return resp(b"\x00webp-bytes")

    _, cache, _ = make_runtime(tmp)
    cache.session.handler = handler

    r1 = await cache.get_entry("img", "abc", "maxheight=400")
    check("首次回源 MISS", r1 is not None and r1[2] == "MISS")
    check("MISS 返回字节", r1 is not None and r1[0] == b"\x00webp-bytes")
    check("MISS 调用上游一次", counter["n"] == 1)

    r2 = await cache.get_entry("img", "abc", "maxheight=400")
    check("二次命中 HIT", r2 is not None and r2[2] == "HIT")
    check("HIT 不再回源", counter["n"] == 1)
    check("HIT 字节一致", r2 is not None and r2[0] == b"\x00webp-bytes")

    # 契约签名 get() 只回两元组
    r3 = await cache.get("img", "abc", "maxheight=400")
    check("get() 返回 (bytes, ct)", r3 is not None and r3[1] == "image/webp")


async def test_content_type(tmp: str) -> None:
    def handler(url: str):
        return resp(b"X", ct="image/webp")

    _, cache, _ = make_runtime(tmp)
    cache.session.handler = handler

    r = await cache.get_entry("img", "ct1", "maxheight=200")
    check("Content-Type 透传 image/webp", r is not None and r[1] == "image/webp")

    digest = digest_of("img", "ct1", "maxheight=200")
    meta = Store.read_json(cache.store.image_dir / f"{digest}.json", {})
    check("元数据记录 ct", meta.get("ct") == "image/webp")
    check("body 以 .webp 落盘",
          (cache.store.image_dir / f"{digest}.webp").is_file())
    check("元数据含 saved_at", isinstance(meta.get("saved_at"), int))


async def test_non_200(tmp: str) -> None:
    counter = {"n": 0}

    def handler(url: str):
        counter["n"] += 1
        return resp(b"nope", status=404)

    _, cache, _ = make_runtime(tmp)
    cache.session.handler = handler

    r = await cache.get_entry("img", "missing", "maxheight=400")
    check("非 200 返回 None", r is None)
    bodies = [p for p in cache.store.image_dir.glob("*")
              if p.is_file() and p.suffix != ".json"]
    check("非 200 不写盘", not bodies)
    await cache.get_entry("img", "missing", "maxheight=400")
    check("非 200 不缓存（再次回源）", counter["n"] == 2)


async def test_single_flight(tmp: str) -> None:
    counter = {"n": 0}

    def handler(url: str):
        counter["n"] += 1
        return resp(b"SF")

    _, cache, session = make_runtime(tmp)
    session.handler = handler
    session.delay = 0.05  # 拉长回源，确保 5 个协程真并发

    results = await asyncio.gather(
        *[cache.get_entry("img", "same", "maxheight=400") for _ in range(5)])
    check("单飞：5 并发只回源 1 次", counter["n"] == 1, f"n={counter['n']}")
    check("单飞：全部拿到字节", all(r is not None and r[0] == b"SF" for r in results))


async def test_ttl_expiry(tmp: str) -> None:
    counter = {"n": 0}

    def handler(url: str):
        counter["n"] += 1
        return resp(b"TTL")

    _, cache, _ = make_runtime(
        tmp, {"STASHDB_IMAGE_TTL_DAYS": 1, "STASHDB_IMAGE_CACHE_GB": 10})
    cache.session.handler = handler

    await cache.get_entry("img", "ttl1", "maxheight=400")
    check("TTL 首次 MISS 回源", counter["n"] == 1)

    digest = digest_of("img", "ttl1", "maxheight=400")
    meta_path = cache.store.image_dir / f"{digest}.json"
    meta = Store.read_json(meta_path, {})
    meta["saved_at"] = int(time.time()) - 86500  # 超过 1 天
    Store.write_json(meta_path, meta)

    r = await cache.get_entry("img", "ttl1", "maxheight=400")
    check("TTL 过期后回源", counter["n"] == 2)
    check("TTL 过期返回 MISS", r is not None and r[2] == "MISS")


async def test_ttl_zero_no_cache(tmp: str) -> None:
    counter = {"n": 0}

    def handler(url: str):
        counter["n"] += 1
        return resp(b"NC")

    _, cache, _ = make_runtime(tmp, {"STASHDB_IMAGE_TTL_DAYS": 0,
                                     "STASHDB_IMAGE_CACHE_GB": 10})
    cache.session.handler = handler

    await cache.get_entry("img", "nc", "maxheight=400")
    await cache.get_entry("img", "nc", "maxheight=400")
    check("TTL=0 每次都回源", counter["n"] == 2)
    bodies = [p for p in cache.store.image_dir.glob("*")
              if p.is_file() and p.suffix != ".json"]
    check("TTL=0 不落盘", not bodies)


async def test_capacity(tmp: str) -> None:
    _, cache, _ = make_runtime(
        tmp, {"STASHDB_IMAGE_TTL_DAYS": 30, "STASHDB_IMAGE_CACHE_GB": 0.0001})
    image_dir = cache.store.image_dir
    max_bytes = cache._max_bytes()
    chunk = b"Z" * (max_bytes // 2 + 1024)

    base = time.time() - 300
    paths = []
    for i in range(3):
        path = image_dir / f"cap{i}.webp"
        Store.write_bytes(path, chunk)
        os.utime(path, (base + i, base + i))  # i 越大越新
        paths.append(path)
    check("上限前存在 3 个文件", all(p.is_file() for p in paths))

    cache._last_enforce = 0.0  # 绕过 5 分钟节流
    await cache.enforce()

    check("容量清理删到上限内", len([p for p in paths if p.is_file()]) < 3,
          f"剩 {len([p for p in paths if p.is_file()])}")
    check("最旧文件被删", not paths[0].exists())
    check("最新文件保留", paths[-1].exists())
    total = sum(p.stat().st_size for p in image_dir.glob("*") if p.is_file())
    check("清理后不超上限", total <= max_bytes, f"{total}>{max_bytes}")


async def test_flag_fallback(tmp: str) -> None:
    seen: list[str] = []

    def handler(url: str):
        seen.append(url)
        if "jsdelivr" in url:
            return resp(b"", status=404)  # 主源失败
        if "flagcdn" in url:
            return resp(b"<svg>US</svg>", ct="image/svg+xml")
        return resp(b"", status=404)

    _, cache, _ = make_runtime(tmp)
    cache.session.handler = handler

    r = await cache.get_entry("flag", "us")
    check("flag 主源失败回落成功", r is not None and b"<svg>" in r[0])
    check("flag 回落 Content-Type", r is not None and r[1] == "image/svg+xml")
    check("flag 先试主源", any("jsdelivr" in u for u in seen))
    check("flag 再试回落源", any("flagcdn" in u for u in seen))


async def test_favicon_fallback(tmp: str) -> None:
    seen: list[str] = []

    def handler(url: str):
        seen.append(url)
        if "duckduckgo" in url:
            return None  # 主源不可用
        return resp(b"\x00ico", ct="image/x-icon")

    _, cache, _ = make_runtime(tmp)
    cache.session.handler = handler

    r = await cache.get_entry("favicon", "example.com")
    check("favicon 主源失败回落成功", r is not None and r[0] == b"\x00ico")
    check("favicon 换了回落源", any("example.com/favicon.ico" in u for u in seen))


async def test_flag_all_fail(tmp: str) -> None:
    def handler(url: str):
        return None

    _, cache, _ = make_runtime(tmp)
    cache.session.handler = handler
    r = await cache.get_entry("flag", "zz")
    check("flag 全部失败返回 None", r is None)


# ============================================================ API 端点
def test_api(config_dir: str) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from stashtool.stashdb import api_assets

    def handler(url: str):
        if "/images/missing" in url:
            return None
        if url.endswith(".svg"):
            return resp(b"<svg/>", ct="image/svg+xml")
        if url.endswith(".ico"):
            return resp(b"\x00ico", ct="image/x-icon")
        return resp(b"WEBPBYTES", ct="image/webp")

    settings = FakeSettings(config_dir)
    store = Store(settings)
    session = FakeSession()
    session.handler = handler

    class Rt:
        pass

    rt = Rt()
    rt.settings = settings
    rt.store = store
    rt.session = session
    cache = AssetCache(rt)
    rt.assets = lambda: cache  # type: ignore[assignment]

    app = FastAPI()
    app.state.settings = settings
    app.state.stashdb = rt
    app.include_router(api_assets.router, prefix="/admin/api/stashdb")
    client = TestClient(app)
    try:
        first = client.get("/admin/api/stashdb/img/abc?maxheight=200")
        check("API img 200", first.status_code == 200, str(first.status_code))
        check("API img MISS 头", first.headers.get("x-cache-status") == "MISS")
        check("API img 透传 image/webp",
              first.headers.get("content-type") == "image/webp")
        check("API img 字节一致", first.content == b"WEBPBYTES")
        check("API img Cache-Control",
              first.headers.get("cache-control") == "public, max-age=86400")

        second = client.get("/admin/api/stashdb/img/abc?maxheight=200")
        check("API img 二次 HIT", second.headers.get("x-cache-status") == "HIT")

        # maxheight 夹取：5 → 16，99999 → 2000
        session.calls.clear()
        client.get("/admin/api/stashdb/img/clamp1?maxheight=5")
        check("API maxheight 下限夹到 16",
              any("maxheight=16" in u for u in session.calls), str(session.calls[-1:]))
        session.calls.clear()
        client.get("/admin/api/stashdb/img/clamp2?maxheight=99999")
        check("API maxheight 上限夹到 2000",
              any("maxheight=2000" in u for u in session.calls), str(session.calls[-1:]))
        session.calls.clear()
        client.get("/admin/api/stashdb/img/clamp3?maxheight=abc")
        check("API maxheight 非法回落 400",
              any("maxheight=400" in u for u in session.calls), str(session.calls[-1:]))

        missing = client.get("/admin/api/stashdb/img/missing?maxheight=200")
        check("API 拿不到回 404", missing.status_code == 404, str(missing.status_code))
        check("API 404 是纯文本", missing.text == "not found")

        flag = client.get("/admin/api/stashdb/flag/us.svg")
        check("API flag 200", flag.status_code == 200, str(flag.status_code))
        check("API flag 是 SVG", b"<svg" in flag.content)

        bad_flag = client.get("/admin/api/stashdb/flag/toolong.svg")
        check("API flag 非法码 404", bad_flag.status_code == 404,
              str(bad_flag.status_code))

        icon = client.get("/admin/api/stashdb/favicon/example.com")
        check("API favicon 200", icon.status_code == 200, str(icon.status_code))
        check("API favicon 透传 ico",
              icon.headers.get("content-type") == "image/x-icon")
    finally:
        client.close()


# ============================================================ webp 缩略图转码
async def test_webp_transcode(tmp: str) -> None:
    """PNG/JPEG 落盘前转 webp（docs/90 §35）：尺寸不变、字节更小、缓存命中仍是 webp；
    解不开的坏图原样透传。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        check("Pillow 可用（转码用例前置）", False, "未安装 Pillow")
        return
    import io as _io

    img = Image.frombytes("RGB", (480, 270), os.urandom(480 * 270 * 3))
    buf = _io.BytesIO()
    img.save(buf, format="PNG")
    png = buf.getvalue()

    _, cache, _ = make_runtime(tmp)
    cache.session.handler = lambda url: resp(png, "image/png")
    r1 = await cache.get_entry("img", "p1", "maxheight=400")
    check("转码：首次 MISS", r1 is not None and r1[2] == "MISS")
    check("转码：返回 image/webp", r1 is not None and r1[1] == "image/webp")
    if r1 is not None:
        with Image.open(_io.BytesIO(r1[0])) as out:
            check("转码：尺寸不变", out.size == (480, 270), str(out.size))
        check("转码：字节更小", len(r1[0]) < len(png))
    r2 = await cache.get_entry("img", "p1", "maxheight=400")
    check("转码：缓存命中仍是 webp", r2 is not None and r2[2] == "HIT" and r2[1] == "image/webp")

    # 解不开的「图」：原样返回，不因转码失败 404
    _, cache2, _ = make_runtime(tmp + "-bad")
    cache2.session.handler = lambda url: resp(b"not-an-image", "image/jpeg")
    r3 = await cache2.get_entry("img", "p2", "maxheight=400")
    check("转码：坏图原样透传", r3 is not None and r3[0] == b"not-an-image" and r3[1] == "image/jpeg")


# ============================================================ 运行
def _run(name: str, fn) -> None:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 —— 单个用例崩了也继续
        traceback.print_exc()
        check(f"{name} 未抛异常", False, repr(exc))


def main() -> int:
    root = tempfile.mkdtemp(prefix="stashdb-assets-")
    try:
        async_tests = [
            ("test_miss_hit", test_miss_hit),
            ("test_content_type", test_content_type),
            ("test_non_200", test_non_200),
            ("test_single_flight", test_single_flight),
            ("test_ttl_expiry", test_ttl_expiry),
            ("test_ttl_zero_no_cache", test_ttl_zero_no_cache),
            ("test_capacity", test_capacity),
            ("test_flag_fallback", test_flag_fallback),
            ("test_favicon_fallback", test_favicon_fallback),
            ("test_flag_all_fail", test_flag_all_fail),
            ("test_webp_transcode", test_webp_transcode),
        ]
        for idx, (name, fn) in enumerate(async_tests):
            tmp = os.path.join(root, f"{idx}-{name}")
            _run(name, lambda fn=fn, tmp=tmp: asyncio.run(fn(tmp)))
        _run("test_api", lambda: test_api(os.path.join(root, "api")))
    finally:
        shutil.rmtree(root, ignore_errors=True)

    if FAILS:
        print(f"FAIL {len(FAILS)}/{CHECKS}")
        return 1
    print(f"OK {CHECKS}/{CHECKS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
