"""刮削结果通知（Telegram Bot）。

移植 stash-webhook-scanner 的场景卡片与「动图优先」发送链，落在 stashtool 的刮削
队列上：任务收尾（done / failed）时把合并结果 + Stash 场景快照拼成一张 HTML 卡片发
出去。token / chat id / 时机 / 模板 / 动图开关全部在「设置 → 通知」里（留空 = 不发）。

发送链（逐级回退，任一成功即止）：
  ① sendAnimation：Stash `paths.preview` 的 mp4；有 ffmpeg 且
     `SCRAPE_TG_ANIMATION_COVER_SECONDS > 0` 时用封面截图当首帧重编码，否则纯 Python
     去掉音轨（带音轨的 mp4 会被 TG 当普通视频，不是动图）；超过
     `SCRAPE_TG_ANIMATION_MAX_MB` 直接不发；
  ② sendPhoto：封面（data URI 走 multipart 上传，URL 直接交给 TG 抓）；
  ③ sendMessage：纯文本（同一套模板渲染）。

失败边界：worker 不允许「通知失败」把任务判失败，所以本模块所有公开函数都不抛异常
（send_result 内部兜底返回 False）。

模板：`SCRAPE_TG_TEMPLATE_DONE` / `SCRAPE_TG_TEMPLATE_FAILED`，单花括号占位符，
按行渲染——**整行只含空占位符时该行不显示**（没有工作室就不出现「🏢 工作室:」），
行里只要有一个非空占位符就保留（`{code_label}` / `{studio_label}` 这类「标签」占位符
不参与空判，否则空番号会留下半行）。未识别的占位符原样保留。所有替换值 html.escape。
渲染结果超过 Telegram caption 上限 1024 字符时截断并补省略号（同时补齐未闭合标签）。

可用占位符（成功模板）：{title} {code} {code_label} {studio} {studio_label} {region}
{date} {performers} {female_performers} {male_performers} {tags} {details} {size_gb}
{duration_min} {sources} {elapsed} {path} {file_name} {scene_id} {url}；失败模板额外有 {error}。

链接：演员 / 片商 / 标签都渲染成 `#名称` + Stash 前端链接（`/performers/{id}`、
`/studios/{id}`、`/tags/{id}`，需要 `STASH_URL` 和快照里的 id）；`{region}` 优先用场景
已挂的类型标签（「日本影片」/「欧美制作」，带 `/tags/{id}` 链接），没有就退回
`#JAV` / `#Non-JAV` 纯文本。类型从 `task.content_type` 取，缺省时按场景标签推断。

1024 预算（实测一张 31 标签的欧美场景卡片，全带链接要 2600+ 字符）：标签最多列
`TAG_LIMIT`(20) 条，超出的补 `+N`；标签条数超过 `TAG_LINK_LIMIT`(10) 时不再带链接
（一条链接 ~50 字符）；整卡仍超限时先压简介（下限 `DETAILS_MIN`），把位置让给标签 /
源 / 路径。标签在模板最后一行，真到硬截断就整行丢，不会留下半个链接。

整张卡片的口径与 `stash-webhook-scanner/app/notify/builder.build_scene_card` 对齐。
"""
from __future__ import annotations

import asyncio
import base64
import html
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx

from . import anim
from ..media_rules import setting_tags
from .sources import DEFAULT_JAV_TAG_NAMES, DEFAULT_WESTERN_TAG_NAMES, tags_say_type

log = logging.getLogger("stashtool.scrape.notify")

API_BASE = "https://api.telegram.org"

CAPTION_LIMIT = 1024          # Telegram caption / 消息文本上限
DETAILS_LIMIT = 300           # 简介节选长度
DETAILS_MIN = 80              # 卡片超长时简介至少留这么多，再少就宁可截标签
ERROR_LIMIT = 300
PATH_LIMIT = 260
TAG_LIMIT = 20                # 卡片里最多列这么多标签（再多只补 +N）
TAG_LINK_LIMIT = 10           # 标签超过这个数量就不带链接：链接一条 ~50 字符，1024 装不下
ATTEMPTS = 3                  # 最多 3 次（含首发）
BACKOFF_BASE = 2.0

# 默认模板（与 settings.py 的 Field 默认值逐字一致；settings 里没有这两个键时用这里）
# 卡片口径照 stash-webhook-scanner 的 build_scene_card：标题下空行、制作地区、演员/片商/
# 标签带 # 与 Stash 链接、大小与时长各占一行；末尾三行（源·耗时 / 路径）是 stashtool 独有。
DEFAULT_TEMPLATE_DONE = """🎬 <b>刮削完成</b>

<a href="{url}">▶️ 查看原视频</a>
🌐 <b>制作地区:</b> {region}
📝 <b>标题:</b> {title}
📀 <b>{code_label}:</b> <code>{code}</code>
♀️ <b>女优:</b> {female_performers}
♂️ <b>男优:</b> {male_performers}
📅 <b>发行日期:</b> {date}
🏢 <b>{studio_label}:</b> {studio}
💾 <b>大小:</b> {size_gb} GB
⏱ <b>时长:</b> {duration_min} 分钟
📖 <b>简介:</b> <blockquote expandable>{details}</blockquote>

🔗 源：{sources} ｜ {elapsed}s
<code>{path}</code>
🏷️ <b>标签:</b> {tags}"""

DEFAULT_TEMPLATE_FAILED = """⚠️ <b>刮削失败</b>
<b>{file_name}</b>
<code>{error}</code>
<code>{path}</code>"""

# 通知用场景快照：只取卡片与动图需要的字段（paths 里的 URL 是 Stash 直接给出的绝对地址）
SCENE_NOTIFY_QUERY = """
query($id: ID!) {
  findScene(id: $id) {
    id title code date details
    studio { id name }
    performers { id name gender }
    tags { id name }
    stash_ids { endpoint stash_id }
    paths { sprite vtt preview screenshot }
    files { path size duration }
  }
}
"""

# 默认值的唯一来源（settings 里同名 Field 的默认值与之一致）
DEFAULTS: Dict[str, Any] = {
    "SCRAPE_TG_NOTIFY": "both",
    "SCRAPE_TG_TEMPLATE_DONE": DEFAULT_TEMPLATE_DONE,
    "SCRAPE_TG_TEMPLATE_FAILED": DEFAULT_TEMPLATE_FAILED,
    "SCRAPE_TG_ANIMATION": True,
    "SCRAPE_TG_ANIMATION_COVER_SECONDS": 2,
    "SCRAPE_TG_ANIMATION_MAX_MB": 20,
}

_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)[^>]*?(/?)>")
_VOID_TAGS = {"br", "hr", "img", "wbr"}


# ── 设置读取 ────────────────────────────────────────────────────────

def _get(settings, key: str, default: Any = None) -> Any:
    """settings.get 的兜底：None / 空串都当「没配」，回落模块默认值。"""
    value = None
    try:
        value = settings.get(key) if settings is not None else None
    except Exception:  # noqa: BLE001
        value = None
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULTS.get(key, default)
    return value


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "是")


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except Exception:  # noqa: BLE001
        return default


def _get_bool(settings, key: str) -> bool:
    return _as_bool(_get(settings, key, DEFAULTS.get(key, False)))


def _get_int(settings, key: str) -> int:
    return _as_int(_get(settings, key, DEFAULTS.get(key, 0)), DEFAULTS.get(key, 0) or 0)


def _token(settings) -> str:
    return str(_get(settings, "SCRAPE_TG_BOT_TOKEN", "") or "").strip()


def _chat_id(settings) -> str:
    return str(_get(settings, "SCRAPE_TG_CHAT_ID", "") or "").strip()


def configured(settings) -> bool:
    """总开关 + token + chat id 三样都有才发。"""
    return bool(_as_bool(_get(settings, "SCRAPE_TG_ENABLED", False)) and _token(settings)
                and _chat_id(settings))


def _client(settings) -> Optional[httpx.AsyncClient]:
    proxy = str(_get(settings, "SCRAPE_TG_PROXY", "")
                or _get(settings, "SCRAPE_PROXY", "") or "").strip()
    try:
        return httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0),
                                 proxy=proxy or None, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] TG 客户端创建失败：%s", exc)
        return None


# ── 封面：data URI / URL ────────────────────────────────────────────

def _data_uri_bytes(value: str) -> Optional[bytes]:
    """`data:image/...;base64,...` → bytes；不是 data URI 返回 None。"""
    if not value or not str(value).startswith("data:"):
        return None
    try:
        header, _, payload = str(value)[5:].partition(",")
        if ";base64" not in header:
            return None
        return base64.b64decode(payload)
    except Exception:  # noqa: BLE001
        return None


def _data_uri_mime(value: str) -> str:
    header = str(value or "")[5:].partition(",")[0]
    mime = header.split(";")[0].strip().lower()
    return mime if mime.startswith("image/") else "image/jpeg"


def _image_kind(data: bytes) -> Tuple[str, str]:
    """(mime, 扩展名)：按魔数判断，认不出就当 jpeg。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return "image/jpeg", "jpg"


class _Media:
    """媒体下载器：按 URL 归属选客户端，别把 Stash 内网资源塞进 TG/外网代理。

    - Stash 自己（`STASH_URL` 同 host）→ 直连，不吃任何代理；
    - 站外封面（stashdb CDN 之类）→ 走 `SCRAPE_PROXY`（刮削代理，和指纹/封面下载同口径）；
    - TG 代理只用于 api.telegram.org，这里一律不用。
    """

    def __init__(self, stash_http: Optional[httpx.AsyncClient],
                 scrape_http: Optional[httpx.AsyncClient], stash_host: str):
        self._stash_http = stash_http
        self._scrape_http = scrape_http or stash_http
        self._stash_host = stash_host
        self._clients = [c for c in {id(stash_http): stash_http,
                                     id(self._scrape_http): self._scrape_http}.values() if c]

    def client_for(self, url: str) -> Optional[httpx.AsyncClient]:
        host = urlparse(str(url or "")).netloc.lower()
        if host and host == self._stash_host:
            return self._stash_http or self._scrape_http
        return self._scrape_http or self._stash_http

    async def get(self, url: str, timeout: float = 20.0,
                  max_bytes: int = 0) -> Optional[bytes]:
        """流式下载二进制；失败/超限只记日志返回 None（不抛）。

        `max_bytes` 为 0 不限制；下载过程累计超过上限立刻断开，避免整包读进内存。
        """
        if not url:
            return None
        client = self.client_for(url)
        if client is None:
            log.warning("[scrape] 没有可用的下载客户端：%s", url)
            return None
        try:
            async with client.stream("GET", url,
                                     timeout=httpx.Timeout(timeout, connect=10.0)) as resp:
                if resp.status_code >= 400:
                    log.warning("[scrape] 下载失败 HTTP %s：%s", resp.status_code, url)
                    return None
                chunks = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if max_bytes and total > max_bytes:
                        log.warning("[scrape] 下载超过上限（%.1f MB）：%s",
                                    total / 1048576.0, url)
                        return None
                    chunks.append(chunk)
                return b"".join(chunks) or None
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 下载异常 %s：%s", url, exc)
            return None

    async def aclose(self) -> None:
        for client in self._clients:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass


def _new_http(proxy: str, timeout: float = 30.0) -> Optional[httpx.AsyncClient]:
    try:
        return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0),
                                 proxy=proxy or None, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] 媒体客户端创建失败（proxy=%s）：%s", proxy or "直连", exc)
        return None


def new_media(settings) -> _Media:
    """建一套媒体下载客户端（Stash 直连 + 站外走刮削代理）。"""
    stash_host = urlparse(str(_get(settings, "STASH_URL", "") or "")).netloc.lower()
    scrape_proxy = str(_get(settings, "SCRAPE_PROXY", "") or "").strip()
    return _Media(_new_http("", 30.0), _new_http(scrape_proxy, 30.0), stash_host)


async def _cover(media: "_Media", cover: str, scene: Optional[Dict[str, Any]]
                 ) -> Tuple[Optional[bytes], str, str]:
    """准备封面：返回 (bytes, mime, url)。

    - data URI（Stash `scrapeSingleScene` 就返回这种）→ 解出字节，走 multipart 上传；
    - http(s) URL → 先下载（动图首帧要用字节），下不到就把 URL 交给 TG 自己抓；
    - 都没有 → 用快照里的 `paths.screenshot`。
    """
    value = str(cover or "").strip()
    if value.startswith("data:"):
        raw = _data_uri_bytes(value)
        if raw:
            mime = _data_uri_mime(value)
            return raw, mime, ""
    elif value.startswith(("http://", "https://")):
        raw = await media.get(value, timeout=15.0)
        if raw:
            mime, _ext = _image_kind(raw)
            return raw, mime, value
        return None, "", value
    shot = str(((scene or {}).get("paths") or {}).get("screenshot") or "")
    if shot:
        raw = await media.get(shot, timeout=15.0)
        if raw:
            mime, _ext = _image_kind(raw)
            return raw, mime, shot
        return None, "", shot
    return None, "", ""


# ── 模板渲染 ────────────────────────────────────────────────────────

class _Html(str):
    """已经是 HTML 片段的值（链接）：渲染时不再转义，空值照样算「没有」。"""


# 「标签」型占位符：永远有值，但不参与「整行是否为空」的判断，
# 否则 `📀 <b>{code_label}:</b> <code>{code}</code>` 在没有番号时会留下半行。
_AUX_KEYS = frozenset({"code_label", "studio_label"})


def _basename(path: str) -> str:
    return str(path or "").replace("\\", "/").rsplit("/", 1)[-1]


def _site_base(settings) -> str:
    return str(_get(settings, "STASH_URL", "") or "").rstrip("/")


def _anchor(base: str, kind: str, ident: Any, text: str) -> _Html:
    """`#名称` 包成 Stash 前端链接；缺 id / 没配 STASH_URL 时退回纯文本（照样转义）。"""
    label = html.escape(str(text), quote=True)
    key = str(ident or "").strip()
    if base and key:
        href = html.escape(f"{base}/{kind}/{quote(key, safe='')}", quote=True)
        return _Html(f'<a href="{href}">{label}</a>')
    return _Html(label)


def _join_html(parts: List[_Html], sep: str = " ") -> _Html:
    return _Html(sep.join(str(p) for p in parts))


def _performer_entries(rows: Any) -> List[Dict[str, str]]:
    """合并结果 / 场景快照里的 performers → [{name, gender, id}]（顺序不变）。"""
    if isinstance(rows, dict):
        rows = [rows]
    elif not isinstance(rows, (list, tuple)):
        return []          # 合并结果里 performers 可能是计数（int），别当列表迭代
    out: List[Dict[str, str]] = []
    for row in rows:
        if isinstance(row, str):
            name, gender, ident = row, "", ""
        elif isinstance(row, dict):
            name = str(row.get("name") or "")
            gender = str(row.get("gender") or "")
            ident = str(row.get("id") or "")
        else:
            continue
        name = name.strip()
        if not name:
            continue
        out.append({"name": name, "gender": gender, "id": ident})
    return out


def _person_label(base: str, person: Dict[str, str]) -> _Html:
    return _anchor(base, "performers", person.get("id"),
                   "#" + person["name"].replace(" ", "_"))


def _is_male(person: Dict[str, str]) -> bool:
    return person.get("gender", "").strip().upper() in ("MALE", "1")


def _type_of(scene: Dict[str, Any], content_type: Any,
             settings=None) -> str:
    """内容类型：以任务上的 content_type 为准，缺省时按场景标签推断（'' = 不知道）。"""
    ctype = str(content_type or "").strip().lower()
    if ctype in ("jav", "western"):
        return ctype
    names = [str(t.get("name") or "") for t in (scene or {}).get("tags") or []
             if isinstance(t, dict)]
    return tags_say_type(names, settings) or ""


def _region_html(base: str, scene: Dict[str, Any], ctype: str,
                 settings=None) -> _Html:
    """制作地区：优先用场景已挂的类型标签（带链接），没有就退回 #JAV / #Non-JAV 纯文本。"""
    if ctype == "jav":
        wanted = {str(n).strip().lower() for n in setting_tags(
            settings, "SCRAPE_JAV_TAG_NAMES", DEFAULT_JAV_TAG_NAMES)}
    else:
        wanted = {str(n).strip().lower() for n in setting_tags(
            settings, "SCRAPE_WESTERN_TAG_NAMES", DEFAULT_WESTERN_TAG_NAMES)}
    for tag in (scene or {}).get("tags") or []:
        if not isinstance(tag, dict):
            continue
        name = str(tag.get("name") or "").strip()
        if name and name.lower() in wanted:
            return _anchor(base, "tags", tag.get("id"), "#" + name.replace(" ", "_"))
    if ctype == "jav":
        return _Html("#JAV")
    if ctype == "western":
        return _Html("#Non-JAV")
    return _Html("")


def _studio_html(base: str, value: Any) -> _Html:
    if isinstance(value, dict):
        name = str(value.get("name") or "").strip()
        ident = value.get("id")
    else:
        name, ident = str(value or "").strip(), ""
    if not name:
        return _Html("")
    return _anchor(base, "studios", ident, "#" + name.replace(" ", "_"))


def _tags_html(base: str, summary: Dict[str, Any], scene: Dict[str, Any]) -> _Html:
    """标签：`#名称` 空格分隔；条数少时带 /tags 链接，多了只留名字（1024 字符装不下）。

    scene 没标签时退回合并结果里的名字（没有 id，自然没有链接）。
    """
    entries: List[Tuple[str, Any]] = []
    for tag in (scene or {}).get("tags") or []:
        if not isinstance(tag, dict):
            continue
        name = str(tag.get("name") or "").strip()
        if name:
            entries.append((name, tag.get("id")))
    if not entries:
        raw = (summary or {}).get("tags")
        if isinstance(raw, int):
            return _Html(str(raw) if raw else "")
        names = raw if isinstance(raw, (list, tuple)) else ([raw] if raw else [])
        entries = [(str(n).strip(), "") for n in names if str(n).strip()]

    total = len(entries)
    link_base = base if (base and total <= TAG_LINK_LIMIT) else ""
    chips = [_anchor(link_base, "tags", ident, "#" + name.replace(" ", "_"))
             for name, ident in entries[:TAG_LIMIT]]
    if total > TAG_LIMIT:
        chips.append(_Html("+%d" % (total - TAG_LIMIT)))
    return _join_html(chips)


def _clip(value: str, limit: int) -> str:
    value = str(value or "")
    if limit and len(value) > limit:
        return value[:limit - 1].rstrip() + "…"
    return value


def _label_values(settings, task: Dict[str, Any], summary: Dict[str, Any], *,
                  ok: bool, error: str, scene: Optional[Dict[str, Any]]
                  ) -> Dict[str, Any]:
    """占位符 → 原始（未转义）值。空值 = 该占位符在这一行算「没有」。

    演员 / 片商 / 标签是 `_Html`（自带转义与链接），其余是纯文本，由 `_render` 转义。
    """
    task = task or {}
    summary = summary or {}
    scene = scene or {}
    paths = scene.get("paths") or {}
    files = scene.get("files") or []
    first_file = files[0] if files and isinstance(files[0], dict) else {}

    path = str(task.get("path") or first_file.get("path") or paths.get("path") or "")
    scene_id = str(task.get("scene_id") or scene.get("id") or "")
    base_url = _site_base(settings)

    performers = scene.get("performers")
    if not performers:
        performers = summary.get("performers")
    people = _performer_entries(performers)

    size_bytes = first_file.get("size") or 0
    duration = first_file.get("duration") or 0
    size_gb = f"{float(size_bytes) / (1024 ** 3):.2f}" if size_bytes else ""
    duration_min = str(int(float(duration) // 60)) if duration else ""

    sources = task.get("sources")
    if isinstance(sources, (list, tuple)):
        sources_text = " + ".join(str(s) for s in sources if str(s).strip())
    else:
        sources_text = str(sources or "")

    elapsed = task.get("elapsed")
    elapsed_text = f"{float(elapsed):.1f}" if elapsed not in (None, "") else ""

    ctype = _type_of(scene, task.get("content_type"), settings)
    is_jav = ctype == "jav"

    return {
        "title": str(summary.get("title") or scene.get("title") or ""),
        "code": str(scene.get("code") or summary.get("code") or ""),
        "code_label": "番号" if is_jav else "工作室代码",
        "studio": _studio_html(base_url, scene.get("studio") or summary.get("studio")),
        "studio_label": "片商" if is_jav else "工作室",
        "region": _region_html(base_url, scene, ctype, settings),
        "date": str(summary.get("date") or scene.get("date") or ""),
        "performers": _join_html([_person_label(base_url, p) for p in people]),
        "female_performers": _join_html([_person_label(base_url, p) for p in people
                                         if not _is_male(p)]),
        "male_performers": _join_html([_person_label(base_url, p) for p in people
                                       if _is_male(p)]),
        "tags": _tags_html(base_url, summary, scene),
        "details": _clip(summary.get("details") or scene.get("details") or "", DETAILS_LIMIT),
        "size_gb": size_gb,
        "duration_min": duration_min,
        "sources": sources_text,
        "elapsed": elapsed_text,
        "path": _clip(path, PATH_LIMIT),
        "file_name": _basename(path),
        "scene_id": scene_id,
        "url": f"{base_url}/scenes/{scene_id}" if base_url and scene_id else "",
        "error": _clip(str(error or ""), ERROR_LIMIT) if not ok else "",
    }


def _render(template: str, values: Dict[str, Any]) -> str:
    """按行渲染：整行只含空占位符时丢弃该行；未识别的占位符原样保留。"""
    lines = []
    for line in str(template or "").split("\n"):
        keys = [k for k in _PLACEHOLDER_RE.findall(line)
                if k in values and k not in _AUX_KEYS]
        if keys and not any(str(values[k]).strip() for k in keys):
            continue

        def _sub(match, _values=values):
            key = match.group(1)
            if key not in _values:
                return match.group(0)
            value = _values[key]
            if isinstance(value, _Html):
                return str(value)
            return html.escape(str(value), quote=True)

        lines.append(_PLACEHOLDER_RE.sub(_sub, line))
    return "\n".join(lines).strip("\n")


def _open_tags(text: str):
    stack = []
    for match in _TAG_RE.finditer(text):
        closing, name, self_closing = match.group(1), match.group(2).lower(), match.group(3)
        if name in _VOID_TAGS or self_closing:
            continue
        if closing:
            if stack and stack[-1] == name:
                stack.pop()
        else:
            stack.append(name)
    return stack


def _truncate(text: str, limit: int = CAPTION_LIMIT) -> str:
    """截到 limit 以内并补省略号；顺手丢掉半个标签、补齐未闭合标签（否则 TG 400）。"""
    text = str(text or "")
    if limit <= 0 or len(text) <= limit:
        return text
    budget = limit - 1                       # 给省略号留一格
    cut = text[:budget]
    lt = cut.rfind("<")
    if lt > cut.rfind(">"):
        cut = cut[:lt]
    amp = cut.rfind("&")
    if amp > cut.rfind(";"):
        cut = cut[:amp]
    closers = "".join(f"</{t}>" for t in reversed(_open_tags(cut)))
    if len(cut) + len(closers) > budget:
        cut = cut[:max(0, budget - len(closers))]
        closers = "".join(f"</{t}>" for t in reversed(_open_tags(cut)))
    return cut.rstrip() + "…" + closers


def _fit_details(template: str, values: Dict[str, Any]) -> None:
    """整卡超过 1024 时先压简介，把位置让给标签 / 源 / 路径（只改 values，不动模板）。

    简介是折叠的 blockquote，压短影响最小；标签在最后一行，真到硬截断就整行没了。
    """
    if not values.get("details"):
        return
    if len(_render(template, values)) <= CAPTION_LIMIT:
        return
    tail = dict(values)
    tail["details"] = ""
    rest = len(_render(template, tail))                 # 没有简介时的长度
    tags_len = len(str(values.get("tags") or ""))
    room = CAPTION_LIMIT - rest - tags_len - 1
    if room < DETAILS_MIN:
        return                                          # 腾不出空间，交给 _truncate 收尾
    values["details"] = _clip(str(values["details"]), room)


def render_caption(settings, task: Dict[str, Any], summary: Dict[str, Any], *,
                   ok: bool, error: str = "",
                   scene: Optional[Dict[str, Any]] = None) -> str:
    """渲染通知正文（HTML）。settings 为 None / 缺键时用默认模板。"""
    key = "SCRAPE_TG_TEMPLATE_DONE" if ok else "SCRAPE_TG_TEMPLATE_FAILED"
    template = str(_get(settings, key, DEFAULTS[key]) or DEFAULTS[key])
    values = _label_values(settings, task, summary, ok=ok, error=error, scene=scene)
    _fit_details(template, values)
    return _truncate(_render(template, values))


def _caption(task: Dict[str, Any], summary: Dict[str, Any], ok: bool,
             error: str = "") -> str:
    """默认模板渲染（无 settings 的兼容入口，老门禁与日志预览用）。"""
    return render_caption(None, task, summary, ok=ok, error=error)


# ── 场景快照 ────────────────────────────────────────────────────────

async def scene_snapshot(stash, scene_id: str) -> Optional[Dict[str, Any]]:
    """按 id 查通知所需快照；失败返回 None（通知照发，只是没有动图/文件信息）。"""
    if stash is None or not str(scene_id or "").strip():
        return None
    try:
        data = await stash.query(SCENE_NOTIFY_QUERY, {"id": str(scene_id)})
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] 通知快照查询失败 scene=%s：%s", scene_id, exc)
        return None
    scene = (data or {}).get("findScene")
    return scene if isinstance(scene, dict) else None


async def _with_snapshot(scene: Optional[Dict[str, Any]], stash,
                        scene_id: str) -> Optional[Dict[str, Any]]:
    """调用方给的 scene 不够用时自己补一份通知快照。

    worker 手里那份快照（`box.scene_snapshot`）没有 `paths`、演员也没有 `gender`，
    直接拿来发通知会既没有动图又分不出女优/男优，所以只要缺 `paths` 就补查一次，
    并用补到的字段覆盖（补不到的字段保留原值）。
    """
    thin = not isinstance(scene, dict) or "paths" not in scene
    if not thin or stash is None or not str(scene_id or "").strip():
        return scene if isinstance(scene, dict) else None
    snap = await scene_snapshot(stash, scene_id)
    if not snap:
        return scene if isinstance(scene, dict) else None
    merged = dict(scene or {})
    merged.update({k: v for k, v in snap.items() if v not in (None, "", [], {})})
    return merged


# ── 动图 ────────────────────────────────────────────────────────────

async def _animation(media: "_Media", settings, scene: Optional[Dict[str, Any]],
                     cover_bytes: Optional[bytes]) -> Optional[bytes]:
    """准备动图 mp4（无音轨）；不可用返回 None（调用方退回静态图）。"""
    if not _get_bool(settings, "SCRAPE_TG_ANIMATION"):
        return None
    preview_url = str(((scene or {}).get("paths") or {}).get("preview") or "")
    if not preview_url:
        return None
    max_mb = _get_int(settings, "SCRAPE_TG_ANIMATION_MAX_MB")
    limit = max_mb * 1024 * 1024 if max_mb > 0 else 0      # 0 = 不限
    # 下载阶段就限长（未配置上限时兜 200MB 硬顶，避免把整部片读进内存）
    raw = await media.get(preview_url, timeout=30.0, max_bytes=limit or 200 * 1024 * 1024)
    if not raw:
        log.info("[scrape] 动态预览不可用，退回静态封面")
        return None
    if limit and len(raw) > limit:
        log.warning("[scrape] 动态预览过大（%.1f MB > %d MB），退回静态封面",
                    len(raw) / 1048576.0, max_mb)
        return None

    data: Optional[bytes] = None
    seconds = _get_int(settings, "SCRAPE_TG_ANIMATION_COVER_SECONDS")
    # ffmpeg/ffprobe 是同步子进程（最长 120s）：放进线程池，别阻塞事件循环
    dims = await asyncio.to_thread(anim.video_dimensions, raw)
    if seconds > 0 and dims and cover_bytes:
        data = await asyncio.to_thread(
            anim.build_cover_animation, raw, cover_bytes, dims[0], dims[1], float(seconds))
        if data:
            log.info("[scrape] 动图封面首帧已插入 | %dx%d | %ss | %d bytes",
                     dims[0], dims[1], seconds, len(data))
    if not data:
        try:
            data, removed = await asyncio.to_thread(anim.strip_audio, raw)
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 动态预览去音轨失败：%s", exc)
            return None
        if not data:
            return None
        log.info("[scrape] 动图就绪（纯去音轨）| %d bytes | 去掉音轨 %d 条", len(data), removed)
    if limit and len(data) > limit:
        log.warning("[scrape] 动图产物过大（%.1f MB > %d MB），退回静态封面",
                    len(data) / 1048576.0, max_mb)
        return None
    return data


# ── 发送 ────────────────────────────────────────────────────────────

async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _post(client, url: str, *, data=None, files=None, json=None
                ) -> Tuple[bool, str]:
    """发一条请求：429 按 retry_after、5xx/网络错指数退避，最多 ATTEMPTS 次。

    返回 (成功与否, 失败说明)。其它 4xx 直接失败（重试也不会变）。
    """
    detail = ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            resp = await client.post(url, data=data, files=files, json=json)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPError) as exc:
            detail = f"网络错误：{exc}"
            log.warning("[scrape] TG 网络错误（第 %d/%d 次）：%s", attempt, ATTEMPTS, exc)
            if attempt < ATTEMPTS:
                await _sleep(BACKOFF_BASE * attempt)
            continue
        body: Dict[str, Any] = {}
        try:
            body = resp.json() if resp.content else {}
        except Exception:  # noqa: BLE001
            body = {}
        if resp.status_code == 200 and (body.get("ok") or not body):
            return True, ""
        if resp.status_code == 429:
            wait = float((body.get("parameters") or {}).get("retry_after") or 0) or 3.0
            detail = f"429 限流（retry_after={wait}）"
            log.warning("[scrape] TG 限流（第 %d/%d 次），%.0fs 后重试", attempt, ATTEMPTS, wait)
            if attempt < ATTEMPTS:
                await _sleep(min(30.0, max(1.0, wait)))
            continue
        if resp.status_code >= 500:
            detail = f"HTTP {resp.status_code}：{resp.text[:200]}"
            log.warning("[scrape] TG 服务端错误 %s（第 %d/%d 次）", resp.status_code,
                        attempt, ATTEMPTS)
            if attempt < ATTEMPTS:
                await _sleep(BACKOFF_BASE * attempt)
            continue
        detail = f"HTTP {resp.status_code}：{resp.text[:200]}"
        log.warning("[scrape] TG 拒绝发送（不重试）：%s", detail)
        return False, detail
    return False, detail or "重试耗尽"


async def _send_animation(client, token: str, chat_id: str, caption: str, mp4: bytes
                          ) -> Tuple[bool, str]:
    url = f"{API_BASE}/bot{token}/sendAnimation"
    return await _post(
        client, url,
        data={"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"},
        files={"animation": ("preview.mp4", mp4, "video/mp4")})


async def _send_photo(client, token: str, chat_id: str, caption: str,
                      photo_bytes: Optional[bytes], photo_url: str, mime: str
                      ) -> Tuple[bool, str]:
    url = f"{API_BASE}/bot{token}/sendPhoto"
    if photo_bytes:
        _mime, ext = _image_kind(photo_bytes)
        mime = mime or _mime
        return await _post(
            client, url,
            data={"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"},
            files={"photo": (f"cover.{ext}", photo_bytes, mime)})
    if photo_url:
        return await _post(client, url, json={"chat_id": chat_id, "photo": photo_url,
                                              "caption": caption, "parse_mode": "HTML"})
    return False, "没有封面"


async def _send_text(client, token: str, chat_id: str, caption: str) -> Tuple[bool, str]:
    return await _post(client, f"{API_BASE}/bot{token}/sendMessage",
                       json={"chat_id": chat_id, "text": caption, "parse_mode": "HTML"})


async def _deliver(settings, task: Dict[str, Any], summary: Dict[str, Any], *,
                   ok: bool, error: str, cover: str,
                   scene: Optional[Dict[str, Any]], stash) -> bool:
    mode = str(_get(settings, "SCRAPE_TG_NOTIFY", "both") or "both").strip().lower()
    if mode not in ("both", "done", "failed"):
        mode = "both"
    if ok and mode == "failed":
        return False
    if not ok and mode == "done":
        return False
    if not configured(settings):
        return False

    task = task or {}
    summary = summary or {}
    scene = await _with_snapshot(scene, stash, str(task.get("scene_id") or ""))

    caption = render_caption(settings, task, summary, ok=ok, error=error, scene=scene)
    cover_src = str(cover or summary.get("_cover") or "").strip()

    token, chat_id = _token(settings), _chat_id(settings)
    client = _client(settings)
    if client is None:
        return False
    media = new_media(settings)
    try:
        photo_bytes, mime, photo_url = await _cover(media, cover_src, scene)
        mp4 = await _animation(media, settings, scene, photo_bytes)
        if mp4:
            sent, detail = await _send_animation(client, token, chat_id, caption, mp4)
            if sent:
                log.info("[scrape] TG 动图已发送 task=%s", task.get("id"))
                return True
            log.warning("[scrape] TG 动图发送失败（%s），回退静态封面", detail[:160])
        sent, detail = await _send_photo(client, token, chat_id, caption,
                                         photo_bytes, photo_url, mime)
        if sent:
            log.info("[scrape] TG 封面已发送 task=%s", task.get("id"))
            return True
        if photo_bytes or photo_url:
            log.warning("[scrape] TG 封面发送失败（%s），回退纯文本", detail[:160])
        sent, detail = await _send_text(client, token, chat_id, caption)
        if sent:
            log.info("[scrape] TG 文本已发送 task=%s", task.get("id"))
        else:
            log.warning("[scrape] TG 通知发送失败 task=%s：%s", task.get("id"), detail[:200])
        return sent
    finally:
        await media.aclose()
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass


async def send_result(settings, task: Dict[str, Any], summary: Dict[str, Any], *,
                      ok: bool, error: str = "", cover: str = "",
                      scene: Optional[Dict[str, Any]] = None,
                      stash=None) -> bool:
    """发送一条刮削结果通知；任何异常都吞掉并返回 False（不许影响任务状态）。"""
    try:
        return await _deliver(settings, task, summary, ok=ok, error=error, cover=cover,
                              scene=scene, stash=stash)
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] TG 通知异常（已忽略，不影响任务）：%s", exc)
        return False


async def send_test(settings) -> Dict[str, Any]:
    """页面上的「发送测试消息」：用默认模板渲染一条假任务，只发纯文本。"""
    try:
        if not configured(settings):
            return {"ok": False, "error": "未启用或 token / chat id 为空"}
        task = {"id": 0, "path": "/stashtool/测试/示例文件.mp4", "scene_id": "",
                "content_type": "western",
                "sources": ["stashdb", "theporndb"], "elapsed": 12.3}
        summary = {
            "title": "stashtool 通知测试",
            "studio": {"name": "示例工作室"},
            "date": "2026-12-12",
            "performers": [{"name": "示例 女优", "gender": "FEMALE"},
                           {"name": "示例 男优", "gender": "MALE"}],
            "tags": ["示例", "测试"],
            "details": "这是一条测试消息：收到就说明 token / chat id / 模板渲染都通了。",
        }
        caption = render_caption(settings, task, summary, ok=True)
        client = _client(settings)
        if client is None:
            return {"ok": False, "error": "客户端创建失败"}
        try:
            sent, detail = await _send_text(client, _token(settings), _chat_id(settings),
                                            caption)
        finally:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": bool(sent), "error": "" if sent else detail[:300]}
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] TG 测试消息异常：%s", exc)
        return {"ok": False, "error": str(exc)[:300]}
