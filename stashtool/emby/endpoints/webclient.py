"""Emby 网页端本地化托管（不依赖、也不回落到任何上游 Emby）。

架构取舍（2026-12 起）
- **纯本地**：`stashtool/webclient/` 里是抽取进来的 Emby 网页客户端
  （原版 4.10 的 js/css + 客户端侧 `modules/CustomCssJS.js`），
  `/web/**` 一律从本地发。**没有上游透传兜底**（旧的 `EMBY_WEB_PASSTHROUGH` /
  `EMBY_WEB_UPSTREAM` 已删除）：本地缺文件就 404，index/manifest 给落地页，
  容器里不要求再跑一台 Emby。
- **只改三个文件**：`index.html`（站点名 / 语言 / 主题色 / 去掉 Emby 推广 meta）、
  `stashtool-theme.css`（品牌色 + 隐藏 Premiere 入口）、`manifest.json`（name/short_name）。
  其余 js/css 一个字节都不动——dashboard.js 对 `.swaggerLink` 没有判空，
  结构一改整块初始化就中断。
"""
from __future__ import annotations

import logging
import mimetypes
import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from ..request_params import settings_of

from .. import runtime

log = logging.getLogger("stashtool.emby.webclient")

router = APIRouter()

# 仓库内的网页客户端根目录：stashtool/webclient/
WEB_ROOT = Path(__file__).resolve().parents[2] / "webclient"

DEFAULT_NAME = "Stash 媒体服务器"

# 静态资源的 Content-Type（mimetypes 对 .mjs/.webmanifest 可能给错）
_CTYPE = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}

# 按资源路径的运行时补丁（bytes 逐段替换，**不改盘上文件**：发布版网页端是使用者
# 从自己的 Emby 抽出来的，只有这层能保证拿到同一份行为）。
_ASSET_PATCHES = {
    # 302 直通网盘直链：Emby 播放器对「非远端」MediaSource 会给 <video> 设
    # crossOrigin="anonymous"，视频请求变成 CORS 请求；网盘直链不回
    # Access-Control-Allow-Origin 时整段播不了（网页端表现为一直转圈/没有兼容的流）。
    # 改成永远 null = 普通媒体请求，跨域 302 能播。
    # 同一处补丁见 MediaWarp（internal/handler/emby.go 的 ModifyBaseHtmlPlayer）。
    "modules/htmlvideoplayer/basehtmlplayer.js": [
        (b'mediaSource.IsRemote&&"DirectPlay"===playMethod?null:"anonymous"', b"null"),
    ],
}


def _patch_asset(asset: str, body: bytes) -> bytes:
    for old, new in _ASSET_PATCHES.get(asset.lstrip("/"), ()):  # 命中才替换
        if old in body:
            body = body.replace(old, new)
    return body



LANDING = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>{name}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  html,body{{height:100%;margin:0;background:#15151a;color:#e8e8ee;
    font:15px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif}}
  main{{max-width:640px;margin:12vh auto;padding:0 24px}}
  h1{{font-size:22px;margin:0 0 12px}}
  code{{background:#22222a;padding:2px 6px;border-radius:4px}}
  a{{color:#b9803f}}
</style></head><body><main>
<h1>{name}</h1>
<p>网页客户端没有接上：本地 <code>webclient/</code> 目录缺失或读不出来。</p>
<p>把 Emby 的 <code>/web</code> 目录放到 <code>stashtool/webclient/</code> 即可
   （本服务只从本地发网页端，特意不再回落到上游 Emby）。</p>
<p>客户端（Yamby / Infuse / SenPlayer）不受影响，直接连本机 Emby 端口即可。</p>
</main></body></html>"""


def _brand(request: Request) -> bool:
    raw = settings_of(request).get("EMBY_WEB_BRANDING")
    return raw is None or bool(raw)


def _local_file(rel: str) -> Optional[Path]:
    """仓库内网页客户端的文件；越界/缺失返回 None。"""
    rel = (rel or "").lstrip("/")
    if not rel or ".." in rel.split("/"):
        return None
    path = WEB_ROOT / rel
    try:
        if path.is_file():
            return path
    except OSError:
        return None
    return None


def _rewrite_index(request: Request, raw: bytes) -> bytes:
    """换站点名 + 按需插主题样式表，**不动 HTML 结构**。

    上游 sjp 改的正是这几处（实测差异）：`<title>`、`<meta name="description">`、
    `<meta name="application-name">`、`<meta property="og:title">`、
    `<meta property="og:site_name">`。结构一改就会踩上游 dashboard.js
    对 `.swaggerLink` 没判空的坑（整块初始化中断）。
    """
    name = str(settings_of(request).get("SERVER_NAME") or "").strip()
    culture = str(settings_of(request).get("EMBY_WEB_CULTURE") or "zh-CN").strip()
    try:
        text = raw.decode("utf-8-sig")
    except Exception:  # noqa: BLE001
        return raw
    if name:
        text = text.replace(f"<title>{DEFAULT_NAME}</title>", f"<title>{name}</title>")
        for attr in ("description", "application-name"):
            text = text.replace(f'<meta name="{attr}" content="{DEFAULT_NAME}">',
                                f'<meta name="{attr}" content="{name}">')
        for prop in ("og:title", "og:site_name"):
            text = text.replace(f'<meta property="{prop}" content="{DEFAULT_NAME}">',
                                f'<meta property="{prop}" content="{name}">')
    if culture:
        text = re.sub(r'data-culture="[^"]*"', f'data-culture="{culture}"', text, count=1)
        text = re.sub(r'<html([^>]*?)lang="[^"]*"', r'<html\1lang="%s"' % culture.split("-")[0],
                      text, count=1)
    if _brand(request) and "stashtool-theme.css" not in text:
        text = text.replace(
            "</head>", '    <link rel="stylesheet" href="stashtool-theme.css?v=1">\n</head>', 1)
    return text.encode("utf-8")


@router.get("/web")
@router.get("/web/")
async def web_root(request: Request):
    """真 Emby：/web 与 /web/ 都 302 到 /web/index.html。"""
    return RedirectResponse("/web/index.html", status_code=302)


@router.get("/web/index.html")
async def web_index(request: Request):
    local = _local_file("index.html")
    if local is not None:
        try:
            return Response(content=_rewrite_index(request, local.read_bytes()),
                            media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-cache"})
        except OSError as exc:
            log.warning("local webclient index unreadable: %s", exc)
    name = str(settings_of(request).get("SERVER_NAME") or DEFAULT_NAME)
    return Response(content=LANDING.format(name=name),
                    media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})


def _manifest_dict(request: Request, raw: bytes) -> Optional[dict]:
    """manifest 只换站点名，其余键原样保留（icons/display_override 由上游带）。"""
    name = str(settings_of(request).get("SERVER_NAME") or DEFAULT_NAME)
    try:
        import json as _json
        data = _json.loads(raw.decode("utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        log.debug("manifest parse failed: %s", exc)
        return None
    if isinstance(data, dict):
        data["name"] = name
        data["short_name"] = name
        return data
    return None


@router.get("/web/manifest.json")
@router.get("/web/manifest.webmanifest")
async def web_manifest(request: Request):
    local = _local_file("manifest.json")
    if local is not None:
        try:
            data = _manifest_dict(request, local.read_bytes())
            if data is not None:
                return JSONResponse(data, media_type="application/manifest+json")
        except OSError as exc:
            log.warning("local manifest unreadable: %s", exc)
    name = str(settings_of(request).get("SERVER_NAME") or DEFAULT_NAME)
    # 没有 manifest 文件：给一份与 Emby 4.10 同键集的兜底（含 display_override）
    base = {
        "name": name,
        "short_name": name,
        "start_url": "/web/index.html",
        "description": "Personal Media Server.",
        "lang": str(settings_of(request).get("EMBY_WEB_CULTURE") or "zh-CN"),
        "icons": [],
        "display_override": ["standalone", "minimal-ui"],
        "display": "standalone",
        "theme_color": "#b9803f",
        "background_color": "#000",
    }
    return JSONResponse(base, media_type="application/manifest+json")


THEME_CSS = """/* ==== Stash 主题（主色 棕金 #b9803f）—— 对齐 sjp 的 sjp-theme.css ==== */
html, html.accent-emby, html[class*="accent-"] {
    --theme-primary-color-hue: 32 !important;
    --theme-primary-color-saturation: 49% !important;
    --theme-primary-color-lightness: 49% !important;
    --accent-color: #b9803f !important;
    --theme-accent-text-color-darkbg: #d9a86c !important;
    --theme-accent-text-color-lightbg: #8c5f2c !important;
}
.md-icon.md-icon-fill, .button-submit { --accent-color: #b9803f; }

/* Emby Premiere 相关入口全部隐藏（自建服务器没有这些） */
.btnHeaderPremiere,
.premiereBanner,
.premiereFooter,
#embyPremierePage,
.premierePage,
#discoverPremiere,
.embyPremierePromo,
[data-role="premiereBanner"],
.embyPremiereDialogBanner { display: none !important; }

/* 设置抽屉 / 列表里的 Emby Premiere 条目 */
.navDrawerListItem:has(.listItem-content[title="Emby Premiere"]),
.listItem:has(> .listItem-content[title="Emby Premiere"]) { display: none !important; }

/* 页脚 / 帮助菜单里的 premiere 外链 */
a[href*="emby.media/premiere" i] { display: none !important; }
a[href*="emby.media" i][target="_blank"] { display: none !important; }

/* 页脚品牌字 */
.dashboardFooter .footerTitle { color: #b9803f !important; }

/* 播放开始时左上角的「分级为 NC-17」浮层（videoosd 的 .videoOsd-ratingInfo）：
   左侧竖条 Emby 原色是绿 #52b54b，文字只吃主题色（深色视频上几乎看不见）。
   与 emby-client 的换皮口径一致：竖条棕金 + 白字投影 + 提前并拉长显示窗口。 */
.videoOsd-ratingText::before { background: #b9803f !important; }
.videoOsd-ratingText {
    color: #fff !important;
    text-shadow: 0 0 .45em rgba(0,0,0,.85) !important;
    animation-delay: .2s !important;
    animation-duration: 5s !important;
    -webkit-animation-delay: .2s !important;
    -webkit-animation-duration: 5s !important;
}
"""


@router.get("/web/stashtool-theme.css")
async def web_theme(request: Request):
    """品牌化主题：主题色 + 隐藏 Premiere 入口，不改布局。"""
    return Response(content=THEME_CSS, media_type="text/css; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=3600"})


@router.get("/web/{asset:path}")
async def web_asset(asset: str, request: Request):
    """本地网页客户端静态资源。**没有上游兜底**：本地没有就是 404。"""
    local = _local_file(asset)
    if local is None:
        # 上游 sjp 对缺失的静态资源回 text/plain 的 "Not Found"（9 字节），照抄：
        # 空体会让浏览器把某些导航（如 /web/dashboard.html）当 ERR_EMPTY_RESPONSE。
        return Response("Not Found", status_code=404,
                        media_type="text/plain; charset=utf-8")
    try:
        body = local.read_bytes()
    except OSError as exc:
        log.debug("local asset %s unreadable: %s", asset, exc)
        return Response("Not Found", status_code=404,
                        media_type="text/plain; charset=utf-8")
    ctype = _CTYPE.get(local.suffix.lower()) or mimetypes.guess_type(local.name)[0] \
        or "application/octet-stream"
    patched = _patch_asset(asset, body)
    if patched is not body:
        # 补丁过的资源不许长缓存，否则换了补丁浏览器还吃旧文件（这类文件都很小）
        return Response(content=patched, media_type=ctype,
                        headers={"Cache-Control": "no-cache"})
    return Response(content=body, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/Branding/Splashscreen")
async def branding_splashscreen(request: Request):
    """没有品牌启动图（上游 sjp 也是 404）。"""
    return Response(status_code=404)


@router.get("/Branding/Css")
async def branding_css(request: Request):
    """Emby 网页端会拉这个做主题定制；给同一份主题样式。"""
    return await web_theme(request)
