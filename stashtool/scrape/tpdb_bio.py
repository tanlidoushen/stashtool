"""ThePornDB 演员简介（bio）抓取。

移植自 `stash-webhook-scanner/app/scrape/box.py` 的 `fetch_performer_bio()`：

- **为什么必须走网页**：stash-box 的 `scrapeSingleScene` 返回的 `ScrapedPerformer` 没有 bio，
  theporndb 的 GraphQL 也不暴露它——简介只出现在登录后的 performer 详情页里
  （Inertia 的 `data-page` JSON）。所以欧美演员的 `details` 在别的链路里永远是空的。
- **登录**：`GET /login` 取 `XSRF-TOKEN` cookie（要 URL 解码后放进 `X-XSRF-TOKEN`），
  再 `POST /login`（form-urlencoded）。成功判据是回包里出现 `two_factor`（与 scanner 一致）。
- **bio 解析**：`data-page` 是 HTML 转义过的 JSON，且 bio 里常含裸引号（`6'5"`）导致整份
  JSON 解析失败 → 用正则直接抠 `"bio":"…"`（值内引号已被 Inertia 转义成 `\\"`）。
- **凭据**：设置页「文件刮削」的 `SCRAPE_TPDB_EMAIL` / `SCRAPE_TPDB_PASSWORD`；
  没配就静默跳过（不是错误，多数人不用 theporndb 账号）。
- **代理**：与指纹查库/封面下载同口径（`SCRAPE_PROXY` → 回落 `STASHDB_PROXY`）。
"""
from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
import urllib.parse
from typing import Any, Dict, List, Optional

import httpx

from .sources import proxy_url

log = logging.getLogger("stashtool.scrape.tpdb_bio")

TPDB_WEB = "https://theporndb.net"

_TAG_RE = re.compile(r"<script[^>]*\bdata-page\b[^>]*>", re.S)
_ATTR_OPEN_RE = re.compile(r"""data-page\s*=\s*(["'])""")
_INNER_RE = re.compile(r"<script[^>]*data-page[^>]*>(.*?)</script>", re.S)
# bio 值内引号已由 Inertia 转义成 \"，所以「非引号非反斜杠」或「转义序列」两种字符都能吃
_BIO_RE = re.compile(r'"bio"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _page_payload(page: str) -> str:
    """抠 Inertia 的页面载荷 JSON。

    实测 theporndb 的形态是 `<script data-page="app" type="application/json">{…}</script>`
    —— `data-page` 只是个标记属性（值就是 `app`），**JSON 在标签体里**。
    为了不被别的形态坑到，两种都吃：先取标签体（非空就用），再退回「属性值就是 JSON」的写法。
    """
    inner = _INNER_RE.search(page or "")
    if inner and inner.group(1).strip():
        return html_lib.unescape(inner.group(1))
    for tag in _TAG_RE.finditer(page or ""):
        text = tag.group(0)
        opened = _ATTR_OPEN_RE.search(text)
        if opened:
            quote = opened.group(1)
            start = opened.end()
            end = text.find(quote, start)
            value = html_lib.unescape(text[start:end]) if end > start else ""
            if value.strip().startswith("{"):
                return value
    return ""


def _parse_bio(page: str) -> str:
    raw = _page_payload(page)
    if not raw:
        return ""
    found = _BIO_RE.search(raw)
    if not found:
        return ""
    bio = found.group(1)
    # 反转义 \" → "、\n → 换行、\\ → \
    bio = bio.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    try:
        # 处理 \uXXXX 之类的非 ASCII 转义（这一步失败就用上面结果）
        bio = bio.encode("utf-8").decode("unicode_escape")
    except Exception:  # noqa: BLE001
        pass
    return bio.strip()


_client: Optional[httpx.AsyncClient] = None
_client_key = ""


def _credentials(settings) -> tuple[str, str]:
    return (str(settings.get("SCRAPE_TPDB_EMAIL") or "").strip(),
            str(settings.get("SCRAPE_TPDB_PASSWORD") or ""))


async def _session(settings) -> Optional[httpx.AsyncClient]:
    """登录后的会话（进程内缓存；凭据/代理变了就重建）。失败返回 None。"""
    global _client, _client_key
    email, password = _credentials(settings)
    if not email or not password:
        return None
    proxy = proxy_url(settings)
    raw_verify = settings.get("STASHDB_VERIFY_TLS")
    verify = True if raw_verify in (None, "") else bool(raw_verify)
    key = "\0".join([email, password, str(proxy or ""), str(verify)])
    if _client is not None and _client_key == key and not _client.is_closed:
        return _client
    if _client is not None and not _client.is_closed:
        try:
            await _client.aclose()
        except Exception:  # noqa: BLE001 —— 关旧会话失败不影响新建
            pass
    _client = None
    client: Optional[httpx.AsyncClient] = None
    try:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=15.0), proxy=proxy, verify=verify,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        await client.get(f"{TPDB_WEB}/login")
        xsrf = client.cookies.get("XSRF-TOKEN")
        if not xsrf:
            await client.aclose()
            log.warning("[scrape] TPDB 登录页没有 XSRF token，跳过简介抓取")
            return None
        response = await client.post(
            f"{TPDB_WEB}/login",
            data={"email": email, "password": password},
            headers={"X-XSRF-TOKEN": urllib.parse.unquote(xsrf),
                     "X-Requested-With": "XMLHttpRequest",
                     "Accept": "application/json"})
        if response.status_code != 200 or "two_factor" not in response.text:
            await client.aclose()
            log.warning("[scrape] TPDB 登录失败 status=%s（检查账号密码）", response.status_code)
            return None
        _client, _client_key = client, key
        log.info("[scrape] TPDB 登录成功，可抓演员简介")
        return client
    except Exception as exc:  # noqa: BLE001 —— 登录失败只是没有简介，不拖垮刮削
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass
        log.warning("[scrape] TPDB 登录异常：%s", exc)
        return None


async def aclose() -> None:
    """关掉 TPDB 简介会话（运行时停止时调用）。"""
    global _client, _client_key
    client, _client, _client_key = _client, None, ""
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass


async def fetch_bio(tp_performer_id: str, settings) -> str:
    """抓一位 theporndb 演员的简介；任何失败都返回空串（静默跳过）。"""
    if not tp_performer_id:
        return ""
    client = await _session(settings)
    if client is None:
        return ""
    try:
        response = await client.get(f"{TPDB_WEB}/performers/{tp_performer_id}")
        if response.status_code != 200:
            log.debug("[scrape] TPDB 演员页 %s status=%s", tp_performer_id, response.status_code)
            return ""
        bio = _parse_bio(response.text)
        if bio:
            log.info("[scrape] TPDB 简介 %s（%d 字）", tp_performer_id[:8], len(bio))
        return bio
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] TPDB 简介抓取异常 %s：%s", tp_performer_id, exc)
        return ""


def tpdb_id_of(performer: Dict[str, Any]) -> str:
    """演员的 theporndb stash_id（`_stash_ids` 里 endpoint 命中 theporndb.net 的那条）。"""
    for row in (performer.get("_stash_ids") or []):
        endpoint = str(row.get("endpoint") or "")
        stash_id = str(row.get("stash_id") or "")
        if stash_id and "theporndb.net" in endpoint and "type=" not in endpoint:
            return stash_id
    return ""


async def fill_performer_bios(merged: Dict[str, Any], settings) -> List[str]:
    """给合并结果里**还没有简介**的 theporndb 演员补 bio，返回被补上的演员名。

    只在写库前调用一次；凭据缺失/抓取失败都只影响简介，不影响其它字段。
    """
    if not bool(settings.get("SCRAPE_TPDB_BIO")):
        return []
    performers = merged.get("performers") or []
    if not performers:
        return []
    email, password = _credentials(settings)
    if not email or not password:
        return []
    filled: List[str] = []
    for performer in performers:
        if not isinstance(performer, dict):
            continue
        if str(performer.get("details") or "").strip():
            continue
        tp_id = tpdb_id_of(performer)
        if not tp_id:
            continue
        bio = await fetch_bio(tp_id, settings)
        if bio:
            performer["details"] = bio
            filled.append(str(performer.get("name") or tp_id))
    return filled
