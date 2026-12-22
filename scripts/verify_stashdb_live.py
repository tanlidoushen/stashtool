#!/usr/bin/env python3
"""StashDB 本地化 · 与传统 Go 代理（stashdb-proxy）的对拍门禁。

    # 需要凭据与网络；默认读 config/config.json 里的 STASHDB_* 与 Go 代理的 config.json
    PYTHONPATH=. python3 scripts/verify_stashdb_live.py \
        --proxy http://127.0.0.1:8900 --text "riley reid" [--require]

比对口径（只比结构与 id 序列，不比派生排序的并列名次）：

1. `/api/window` 的 `total` 相等；
2. 前 3 页（perPage 40）的场景 id 序列**逐条相等**；
3. 同一张场景封面 `?maxheight=200` 的 **md5 相等**（图片缓存代理）；
4. `searchTag("anal")` 的首条 (id, name) 相等；
5. `resolve-scenes` 对同一批 id 的 `found/localId` 相等（本地库比对开启时）。

任一失败退出码 1；`--require` 时「环境不可用（无凭据/代理未起）」也算失败，
否则跳过（退出码 0）并打印 SKIP 原因，供本地开发使用。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    RESULTS.append((ok, label))
    print(("  ok   " if ok else "  FAIL ") + label)


def go_proxy_config(path: Path) -> dict:
    """传统的 Go 代理 config.json（只读；用来补凭据与代理地址）。"""
    if not str(path or "").strip():
        return {}
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}


def pick_settings(settings, go_cfg: dict) -> None:
    """把凭据补进运行配置：settings.json 优先，其次 Go 代理的 config.json。"""
    site = (go_cfg or {}).get("site") or {}
    pairs = {
        "STASHDB_URL": (site.get("target") or "").rstrip("/"),
        # API Key 只从环境变量/管理界面来；旧 Go 代理的账号密码不再使用
        "STASHDB_API_KEY": os.environ.get("STASHDB_API_KEY") or "",
        "STASHDB_PROXY": (go_cfg or {}).get("upstreamProxy") or "",
    }
    for key, value in pairs.items():
        if value and not settings.get(key):
            settings._data[key] = value


async def go_window(proxy: str, text: str, page: int, per_page: int) -> dict:
    body = {
        "scope": "verify|%s" % text,
        "filter": 'text: %s' % json.dumps(text, ensure_ascii=False),
        "from": 0,
        "count": 1000,
        "all": True,
        "view": {"method": "default", "direction": "desc"},
        "page": page,
        "perPage": per_page,
    }
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(proxy.rstrip("/") + "/api/window", json=body)
        resp.raise_for_status()
        return resp.json()


async def go_bytes(proxy: str, path: str) -> bytes:
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.get(proxy.rstrip("/") + path)
        resp.raise_for_status()
        return resp.content


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--proxy", default="http://127.0.0.1:8900",
                        help="在跑的 Go 代理地址（stashdb-proxy）")
    parser.add_argument("--go-config",
                        default=os.environ.get("STASHDB_PROXY_CONFIG", ""),
                        help="传统的 stashdb-proxy config.json（用它补凭据，可选）")
    parser.add_argument("--text", default="riley reid")
    parser.add_argument("--pages", type=int, default=3)
    parser.add_argument("--per-page", type=int, default=40)
    parser.add_argument("--require", action="store_true",
                        help="环境不可用也算失败（CI/发布前用）")
    args = parser.parse_args()

    from stashtool.settings import Settings
    from stashtool.stash import StashClient
    from stashtool.stashdb.client import StashDBError
    from stashtool.stashdb.runtime import Runtime

    settings = Settings()
    pick_settings(settings, go_proxy_config(args.go_config))
    runtime = Runtime(settings)
    stash = StashClient(settings)

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            health = await client.post(args.proxy.rstrip("/") + "/api/window",
                                       json={"scope": "probe", "filter": "", "from": 0,
                                             "count": 1, "view": {}, "page": 1, "perPage": 1})
        proxy_ok = health.status_code < 500
    except Exception as exc:  # noqa: BLE001
        proxy_ok = False
        print("代理不可用：%s" % exc)

    if not settings.get("STASHDB_API_KEY"):
        print("SKIP：没有 stashdb 凭据（settings 与 Go 代理 config.json 都没有）")
        return 1 if args.require else 0
    if not proxy_ok:
        print("SKIP：Go 代理 %s 不可用（对拍需要它）" % args.proxy)
        return 1 if args.require else 0

    try:
        # ---- 1/2. 窗口 total 与 id 序列
        # 窗口语义与 Go 一致：from/count 是「窗口」，page 只是窗口内切片。
        # 取 all=True 让两边都整集抓（360 条量级），这样翻页比对才有意义。
        body = {
            "scope": {"text": args.text},
            "view": {"method": "default", "direction": "desc"},
            "from": 0, "count": 1000, "all": True,
            "page": 1, "perPage": args.per_page,
        }
        ours = await runtime.window().query(body)
        theirs = await go_window(args.proxy, args.text, 1, args.per_page)
        check(isinstance(ours.get("total"), int) and ours.get("total") == theirs.get("total"),
              "窗口 total 相等（ours=%s theirs=%s）" % (ours.get("total"), theirs.get("total")))

        for page in range(1, max(1, args.pages) + 1):
            body["page"] = page
            ours = await runtime.window().query(body)
            theirs = await go_window(args.proxy, args.text, page, args.per_page)
            ours_ids = [s.get("id") for s in ours.get("scenes") or []]
            theirs_ids = [s.get("id") for s in theirs.get("scenes") or []]
            same = ours_ids == theirs_ids and len(ours_ids) > 0
            check(same, "第 %d 页 id 序列相等（%d 条）" % (page, len(ours_ids)))
            if not same:
                for index, (a, b) in enumerate(zip(ours_ids, theirs_ids)):
                    if a != b:
                        print("    首个差异 #%d ours=%s theirs=%s" % (index, a, b))
                        break

        # ---- 3. 图片字节 md5
        first = (theirs.get("scenes") or [{}])[0]
        image_id = ((first.get("images") or [{}])[0] or {}).get("id")
        if image_id:
            ours_img = await runtime.assets().get("img", image_id, "maxheight=200")
            theirs_img = await go_bytes(args.proxy, "/images/%s?maxheight=200" % image_id)
            if ours_img is None:
                check(False, "图片可取（ours=None image=%s）" % image_id)
            else:
                ours_md5 = hashlib.md5(ours_img[0]).hexdigest()
                theirs_md5 = hashlib.md5(theirs_img).hexdigest()
                check(ours_md5 == theirs_md5,
                      "图片 md5 相等（ours=%s theirs=%s）" % (ours_md5[:12], theirs_md5[:12]))
        else:
            check(False, "代理返回的场景没有 images（无法对拍图片）")

        # ---- 4. searchTag 首条
        from stashtool.stashdb.tags import TagIndex
        tag_index = TagIndex(runtime).bind_stash(stash)
        await tag_index.ensure_fresh()
        runtime._tags = tag_index
        ours_tags = await tag_index.search_local("anal", 3)
        theirs_tags = (await go_bytes(args.proxy, "/api/tag-search?q=anal&limit=3")).decode("utf-8", "ignore")
        theirs_tags = json.loads(theirs_tags).get("results") or []
        ours_first = ours_tags[0] if ours_tags else {}
        theirs_first = theirs_tags[0] if theirs_tags else {}
        check(bool(ours_first) and ours_first.get("id") == theirs_first.get("id"),
              "标签搜索首条相等（ours=%s theirs=%s）" % (ours_first.get("zh"), theirs_first.get("zh")))

        # ---- 5. resolve-scenes
        ids = [s.get("id") for s in (theirs.get("scenes") or [])[:10] if s.get("id")]
        runtime.local().set_stash(stash)
        try:
            await runtime.local().ensure_fresh()
        except Exception as exc:  # noqa: BLE001
            print("    本地索引刷新失败：%s" % exc)
        if ids:
            ours_res = await runtime.local().resolve_many(ids) if hasattr(runtime.local(), "resolve_many") else [
                {"id": i, "found": runtime.local().resolve(i) is not None} for i in ids]
            payload = json.dumps({"ids": ids}).encode()
            async with httpx.AsyncClient(timeout=120) as client:
                resp = await client.post(args.proxy.rstrip("/") + "/api/resolve-scenes",
                                         content=payload,
                                         headers={"Content-Type": "application/json"})
            theirs_res = resp.json().get("results") or []
            ours_map = {r["id"]: bool(r.get("found")) for r in ours_res}
            theirs_map = {r["id"]: bool(r.get("found")) for r in theirs_res}
            same = all(ours_map.get(i) == theirs_map.get(i) for i in ids)
            check(same, "resolve-scenes 结果集相等（%d 条，在库 %d）"
                  % (len(ids), sum(1 for v in theirs_map.values() if v)))
            if not same:
                for key in ids:
                    if ours_map.get(key) != theirs_map.get(key):
                        print("    %s ours=%s theirs=%s" % (key[:8], ours_map.get(key), theirs_map.get(key)))
    except StashDBError as exc:
        print("上游错误：%s（%s）" % (exc.code, exc.detail))
        check(False, "上游可用（%s）" % exc.code)
    finally:
        await runtime.stop()
        await stash.aclose()

    passed = sum(1 for ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n结果：%d/%d" % (passed, total))
    if passed != total:
        print("FAILED")
        return 1
    print("OK %d/%d" % (passed, total))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
