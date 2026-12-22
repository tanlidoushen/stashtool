"""直链加速（原 stash2Alist 并入）：自己算网盘直链，把 302 交给客户端。

为什么要自己算
- 只靠 Stash 的 302，直链的协议/域名完全由网盘驱动决定；一旦它给的是
  `http://内网地址` 而网页端跑在 https 上，浏览器把它当混合内容直接拦掉。
- Alist/OpenList 那条路 Stash 根本不知道，只有自己映射路径才拿得到直链。

三种来源（`STREAM_MODE`）
- `redirect`：Stash 自己的 302 原样透传（默认，最省事也最不容易错）
- `alist`   ：`STREAM_PATH_MAP` 把 Stash 路径映射成 Alist 路径 → 请求 `/d/` 拿 CDN 直链
- `cd2`     ：映射成 CloudDrive2 路径 → 按 `/static/http/<host:port>/False/<编码路径>` 直接拼
  （基址有两条：公网 https 与局域网 http，按客户端访问本服务的协议自动选，见 `choose_base`）
- `proxy`   ：服务器跟 302 取字节转发（客户端连不到网盘时的兜底）

失败一律返回 None，由调用方回落到「Stash 302」或「代理」，绝不把半截地址甩给播放器。
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx

log = logging.getLogger("stashtool.emby.stream_link")

MODES = ("redirect", "alist", "cd2", "proxy")
MODE_LABELS = {
    "redirect": "Stash 302 透传",
    "alist": "Alist 直链",
    "cd2": "CloudDrive2 直链",
    "proxy": "服务器转发",
}
REDIRECT_CODES = (301, 302, 303, 307, 308)

# 直链缓存：key = sha1(alist 地址 + 路径 + UA)，value = (过期时间戳, url)
_CACHE: Dict[str, Tuple[float, str]] = {}
_CACHE_MAX = 512
_CLIENTS: Dict[int, httpx.AsyncClient] = {}


# ------------------------------------------------------------------ 配置

def mode_of(settings) -> str:
    mode = str(settings.get("STREAM_MODE") or "redirect").strip().lower()
    return mode if mode in MODES else "redirect"


def rules_of(settings) -> List[Dict[str, Any]]:
    """路径映射规则：`[{"local": "/netdisk/CloudDrive", "alist": "/115", "cd2": "/115"}]`。"""
    raw = settings.get("STREAM_PATH_MAP") or []
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            return []
    if not isinstance(raw, list):
        return []
    rules = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        local = str(item.get("local") or "").rstrip("/")
        if not local:
            continue
        rule: Dict[str, str] = {"local": local}
        for key in ("alist", "cd2"):
            value = item.get(key)
            if value is not None:
                rule[key] = str(value)
        rules.append(rule)
    return rules


def int_setting(settings, key: str, default: int = 0) -> int:
    try:
        return int(settings.get(key))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ 映射与 URL

def normalise_path(path: str) -> str:
    path = "/" + str(path or "").strip().lstrip("/")
    return path


def map_path(path: str, rules: List[Dict[str, Any]], key: str) -> Optional[str]:
    """最长前缀匹配；`remote` 为空串表示「去掉 local 前缀后原样拼」。"""
    path = normalise_path(path)
    best: Optional[Tuple[int, str]] = None
    for rule in rules or []:
        local = str(rule.get("local") or "")
        remote = rule.get(key)
        if not local or remote is None:
            continue
        if path != local and not path.startswith(local + "/"):
            continue
        if best is None or len(local) > best[0]:
            best = (len(local), str(remote).rstrip("/"))
    if best is None:
        return None
    rest = path[best[0]:]
    remote = best[1]
    if not remote:
        return rest or "/"
    return remote + rest


def encode_path(path: str, keep_slash: bool = True) -> str:
    return quote(normalise_path(path), safe="/" if keep_slash else "")


def build_cd2_url(base: str, cd2_path: str) -> str:
    """`{CD2_URL}/static/http/{host:port}/False/{编码后的路径}`（CD2 的固定格式）。"""
    base = str(base or "").rstrip("/")
    parsed = urlparse(base)
    netloc = parsed.netloc or ""
    return f"{base}/static/http/{netloc}/False/{encode_path(cd2_path, keep_slash=False)}"


def dynamic_ttl(url: str, now: Optional[int] = None, margin: int = 300) -> int:
    """签名直链里的 `?t=<过期时间戳>` 决定缓存时长（留 margin 秒余量）。"""
    match = re.search(r"[?&]t=(\d+)", str(url or ""))
    if not match:
        return 0
    return max(1, int(match.group(1)) - int(now if now is not None else time.time()) - margin)


def page_scheme(request) -> str:
    """客户端访问本服务用的协议（反代要看 X-Forwarded-Proto）。"""
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    scheme = (forwarded or str(request.url.scheme or "")).lower()
    return "https" if scheme == "https" else "http"


def scheme_mismatch(request, url: str) -> bool:
    """https 页面 + http 直链 = 浏览器按混合内容拦掉，必须回落代理。"""
    return page_scheme(request) == "https" and str(url or "").lower().startswith("http://")


# ------------------------------------------------------------ 基址（按访问协议选）
#
# 同一个 CloudDrive2 通常有两张脸：局域网 `http://<内网 IP>:<端口>` 和公网
# `https://cd2.example.com:8081`。以前只存一个，于是 http 访问也被迫走公网域名
# （绕一圈回家，慢且占上行）；只存局域网地址又会让 https 页面撞混合内容。
# 现在两条都存，按**客户端访问本服务的协议**挑：同协议优先，http 页面可以退到
# https 地址（升级不算混合内容），https 页面拿到 http 地址时由
# `STREAM_MIXED_CONTENT` 决定「照样给客户端」还是「回落服务器转发」。
#
# 主机也可以动态：Stash 与 CD2 在同一台设备上时，局域网地址不用写死 IP ——
# 填 `http://{host}:19798`（或干脆只填 `19798`）就按**客户端访问本服务用的主机**
# 展开，换 IP / 换主机名 / 走 DDNS 都不用改配置。

HOST_PLACEHOLDER = "{host}"
_PORT_ONLY_RE = re.compile(r"^:?(\d{1,5})$")


def request_host(request) -> str:
    """客户端访问本服务用的主机（反代优先 X-Forwarded-Host），保留 IPv6 方括号。"""
    if request is None:
        return ""
    raw = ""
    headers = getattr(request, "headers", None) or {}
    for key in ("x-forwarded-host", "host"):
        raw = str(headers.get(key) or "").split(",")[0].strip()
        if raw:
            break
    if not raw:
        raw = str(getattr(request, "base_url", "") or "")
    if "://" in raw:
        raw = urlparse(raw).netloc
    if raw.startswith("["):                       # [fe80::1]:18098
        end = raw.find("]")
        return raw[: end + 1] if end > 0 else raw
    return raw.split(":")[0]


def expand_base(value: str, host: str) -> str:
    """展开基址：只填端口 → `http://<主机>:<端口>`；含 `{host}` → 换成本次请求的主机。

    拿不到主机时返回空串（宁可这一条基址不可用，也不要拼出一个错主机的地址）。
    """
    value = str(value or "").strip().rstrip("/")
    if not value:
        return ""
    port_only = _PORT_ONLY_RE.match(value)
    if port_only:
        return f"http://{host}:{port_only.group(1)}" if host else ""
    if HOST_PLACEHOLDER in value:
        return value.replace(HOST_PLACEHOLDER, host) if host else ""
    return value


def cd2_bases(settings, request=None) -> List[Dict[str, Any]]:
    """CD2 基址清单（配置顺序：主地址 → 局域网 http 地址），scheme 取自地址本身。

    `template` 是配置里的原样（可能含 `{host}`），`url` 是按本次请求展开后的地址。
    """
    out: List[Dict[str, str]] = []
    seen: set = set()
    host = request_host(request)
    for key in ("CD2_URL", "CD2_URL_HTTP"):
        raw = str(settings.get(key) or "").strip().rstrip("/")
        if not raw:
            continue
        value = expand_base(raw, host)
        if not value or value in seen:
            continue
        parsed = urlparse(value)
        out.append({"key": key, "url": value, "template": raw,
                    "dynamic": raw != value,
                    "scheme": (parsed.scheme or "http").lower(),
                    "host": parsed.netloc})
        seen.add(value)
    return out


def choose_base(settings, scheme: str, request=None) -> Tuple[Optional[Dict[str, str]], Dict[str, Any]]:
    """按访问协议挑基址，返回 `(基址 或 None, 诊断信息)`。

    同协议优先；没有同协议的就退回另一个（https 页面退回 http 地址时，
    是否真的用由 `allow_mixed()` 决定，不在这里拦）。
    """
    want = "https" if str(scheme or "").lower() == "https" else "http"
    bases = cd2_bases(settings, request)
    info: Dict[str, Any] = {"page_scheme": want, "bases": [b["url"] for b in bases]}
    if not bases:
        info["reason"] = "还没配 CloudDrive2 地址"
        return None, info
    same = [b for b in bases if b["scheme"] == want]
    chosen = same[0] if same else bases[0]
    info.update(base=chosen["url"], base_key=chosen["key"], base_scheme=chosen["scheme"],
                scheme_match=chosen["scheme"] == want)
    if chosen["scheme"] != want:
        info["reason"] = f"没有 {want} 基址，改用 {chosen['scheme']} 的 {chosen['url']}"
    return chosen, info


def cd2_targets(settings, mapped: str, request=None) -> Dict[str, Dict[str, Any]]:
    """两种访问协议各自会拿到什么直链（管理页试算一次看全）。"""
    out: Dict[str, Dict[str, Any]] = {}
    for want in ("http", "https"):
        base, info = choose_base(settings, want, request)
        entry: Dict[str, Any] = dict(info)
        entry["url"] = build_cd2_url(base["url"], mapped) if base and mapped else ""
        out[want] = entry
    return out


MIXED_POLICIES = ("direct", "proxy")
MIXED_LABELS = {"direct": "照样给 http 直链", "proxy": "回落服务器转发"}


def mixed_policy(settings) -> str:
    value = str(settings.get("STREAM_MIXED_CONTENT") or "direct").strip().lower()
    return value if value in MIXED_POLICIES else "direct"


def allow_mixed(settings) -> bool:
    """https 页面拿到自己拼的 http 直链时，是否照样交给客户端。

    只作用于 alist / cd2 这类**本服务自己拼**的直链：地址是用户按「客户端能访问到」
    亲自配的，要不要冒险由他定。上游 Stash 的 302 仍按协议守卫回落代理 —— 那条地址
    不是本服务配的，也无法判断客户端能不能访问。
    """
    return mixed_policy(settings) == "direct"


def should_redirect(request, settings, url: str) -> bool:
    """自己拼的直链是否可以直接 302 给客户端（协议不一致时看混合内容策略）。"""
    if not url:
        return False
    return not scheme_mismatch(request, url) or allow_mixed(settings)


def redirect_response(url: str, status_code: int = 302):
    """302 直通。链接随访问协议变化，不让客户端/中间层把错协议的那一条缓存住。"""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(
        url, status_code=status_code,
        headers={"Cache-Control": "no-store", "Vary": "X-Forwarded-Proto"})


# ------------------------------------------------------------------ 缓存

def cache_key(base: str, path: str, user_agent: str) -> str:
    raw = f"{str(base or '').rstrip('/')}\x00{path}\x00{user_agent or ''}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def cache_get(key: str) -> str:
    entry = _CACHE.get(key)
    if not entry:
        return ""
    expire_at, url = entry
    if expire_at and expire_at <= time.time():
        _CACHE.pop(key, None)
        return ""
    return url


def cache_set(key: str, url: str, ttl: int) -> None:
    if not url or ttl <= 0:
        return
    if len(_CACHE) >= _CACHE_MAX:
        # 最简单的收敛：清掉已过期的一半，再不行就整表清空（缓存丢一次不影响正确性）
        now = time.time()
        for stale in [k for k, (exp, _) in _CACHE.items() if exp and exp <= now]:
            _CACHE.pop(stale, None)
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
    _CACHE[key] = (time.time() + ttl, url)


def cache_stats() -> Dict[str, int]:
    now = time.time()
    alive = [k for k, (exp, _) in _CACHE.items() if not exp or exp > now]
    return {"entries": len(alive), "capacity": _CACHE_MAX}


def clear_cache() -> int:
    count = len(_CACHE)
    _CACHE.clear()
    return count


# ------------------------------------------------------------------ HTTP

def client() -> httpx.AsyncClient:
    """按事件循环隔离的 httpx 客户端（--reload 换循环后重建）。"""
    import asyncio
    key = id(asyncio.get_running_loop())
    existing = _CLIENTS.get(key)
    if existing is None or existing.is_closed:
        existing = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=False,
            trust_env=True,
        )
        _CLIENTS[key] = existing
    return existing


async def _alist_link(alist_base: str, alist_path: str, token: str,
                      user_agent: str) -> Tuple[str, int]:
    """请求 Alist `/d/<路径>`：3xx 拿 Location；200 = 由本服务的 `/alist-d/` 代取。"""
    url = f"{alist_base.rstrip('/')}/d/{encode_path(alist_path)}"
    headers = {"Accept-Encoding": "identity"}
    if user_agent:
        headers["User-Agent"] = user_agent
    if token:
        headers["Authorization"] = token
    try:
        async with client().stream("GET", url, headers=headers) as resp:
            if resp.status_code in REDIRECT_CODES:
                return (resp.headers.get("location") or "").strip(), resp.status_code
            return "", resp.status_code
    except httpx.HTTPError as exc:
        log.warning("Alist /d/ 请求失败 %s: %s", url, exc)
        return "", 0


async def fetch_scene_files(stash, scene_id: str) -> List[Dict[str, Any]]:
    data = await stash.query(
        "query($id: ID!) { findScene(id: $id) { id files { path size } } }",
        {"id": str(scene_id)})
    scene = data.get("findScene") or {}
    return [f for f in (scene.get("files") or []) if f.get("path")]


async def alist_direct(settings, request, alist_path: str) -> Tuple[str, Dict[str, Any]]:
    """Alist 路径 → 直链（带缓存）；返回 `(url, 诊断信息)`。"""
    base = str(settings.get("ALIST_URL") or "").strip().rstrip("/")
    if not base:
        return "", {"reason": "还没配 Alist 地址"}
    user_agent = request.headers.get("user-agent", "")
    key = cache_key(base, alist_path, user_agent)
    cached = cache_get(key)
    if cached:
        return cached, {"url": cached, "from_cache": True}
    location, status = await _alist_link(base, alist_path,
                                        str(settings.get("ALIST_TOKEN") or ""), user_agent)
    if location:
        ttl = dynamic_ttl(location) or int_setting(settings, "STREAM_LINK_TTL", 3600)
        cache_set(key, location, ttl)
        return location, {"url": location, "status": status, "ttl": ttl}
    if status == 200:
        # Alist 直接给字节（本地存储/不支持 302 的驱动）：转到本服务的代取端点
        fallback = f"{str(request.base_url).rstrip('/')}/alist-d/{encode_path(alist_path)}"
        return fallback, {"url": fallback, "status": status,
                          "reason": "Alist 未返回 302，改由本服务代取"}
    return "", {"reason": f"Alist 返回 {status or '无响应'}"}


async def probe_bases(settings, mapped: str = "", request=None,
                      timeout: float = 6.0) -> List[Dict[str, Any]]:
    """从服务器侧逐个探测 CD2 基址：给 `mapped` 就探真文件（Range 0-0），否则探根路径。

    服务器能连通不等于客户端能连通，但「地址填错 / 服务没起 / 端口不通 / 证书不对」
    这几类问题都会在这里现形，比等用户报「点了没反应」快。
    """
    results: List[Dict[str, Any]] = []
    for base in cd2_bases(settings, request):
        target = build_cd2_url(base["url"], mapped) if mapped else base["url"] + "/"
        started = time.time()
        entry: Dict[str, Any] = {"key": base["key"], "base": base["url"],
                                 "scheme": base["scheme"], "target": target,
                                 "ok": False, "status": 0, "ms": 0, "error": ""}
        try:
            async with client().stream("GET", target, headers={"Range": "bytes=0-0"},
                                       timeout=timeout) as resp:
                entry["status"] = resp.status_code
                entry["ok"] = resp.status_code in (200, 206)
                entry["content_type"] = resp.headers.get("content-type", "")
                entry["content_range"] = resp.headers.get("content-range", "")
        except httpx.HTTPError as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"[:200]
        entry["ms"] = int((time.time() - started) * 1000)
        results.append(entry)
    return results


async def resolve(settings, request, stash, scene_id: str) -> Tuple[str, Dict[str, Any]]:
    """返回 `(直链 或 "", 诊断信息)`；任何异常都由这里收口成空直链。"""
    mode = mode_of(settings)
    info: Dict[str, Any] = {"mode": mode, "scene": scene_id}
    if mode not in ("alist", "cd2"):
        info["reason"] = "当前模式不用自己算直链"
        return "", info
    try:
        files = await fetch_scene_files(stash, scene_id)
    except Exception as exc:  # noqa: BLE001 - StashError 也要降级，不能把播放打断
        info["reason"] = f"查 Stash 路径失败：{exc}"
        return "", info
    if len(files) != 1:
        info["reason"] = f"这个条目有 {len(files)} 个文件，直链只处理单文件"
        return "", info
    path = str(files[0]["path"])
    info["path"] = path
    mapped = map_path(path, rules_of(settings), mode)
    if not mapped:
        info["reason"] = "没有匹配的路径映射规则"
        return "", info
    info["mapped"] = mapped
    if mode == "cd2":
        base, detail = choose_base(settings, page_scheme(request), request)
        info.update(detail)
        if base is None:
            return "", info
        url = build_cd2_url(base["url"], mapped)
        info["url"] = url
        return url, info

    base = str(settings.get("ALIST_URL") or "").strip().rstrip("/")
    if not base:
        info["reason"] = "还没配 Alist 地址"
        return "", info
    url, detail = await alist_direct(settings, request, mapped)
    info.update(detail)
    return url, info
