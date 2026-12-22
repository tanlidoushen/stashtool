"""M1-c 空壳/杂项端点：客户端探测面。

上游 sjp（生产 sjp）实测形状，逐键照抄（**不要**用 fallback 的
`{"Items": [], "TotalRecordCount": 0, "StartIndex": 0}` 兜底 ——
`Plugins`/`Localization/Options` 是**数组**，`Devices` 没有 `StartIndex`，
结构不对客户端会判定服务器缺功能，整块入口隐藏）。
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from .. import media_source as media_source_builder
from ..request_params import settings_of

router = APIRouter()

# Emby 插件列表：上游 sjp 只报一个内置「Custom Css and JavaScript」。
PLUGIN_ID = "98f76c3d-695f-4082-9220-ad5752e0859d"

LOCALIZATION_OPTIONS = [
    {"Name": "English", "Value": "en-US"},
    {"Name": "中文（简体）", "Value": "zh-CN"},
    {"Name": "中文（繁體）", "Value": "zh-TW"},
    {"Name": "日本語", "Value": "ja-JP"},
]

# /DisplayPreferences/{id} —— 首页板块布局：库磁贴 + 最新媒体行。
DISPLAY_PREFS = {
    "CustomPrefs": {
        "homesection0": "smalllibrarytiles",
        "homesection1": "latestmedia",
        "homesection2": "nextup",
        "homesection3": "none",
        "homesection4": "none",
        "homesection5": "none",
        "homesection6": "none",
    },
    "SortBy": "SortName",
    "SortOrder": "Ascending",
    "Client": "emby",
}

# /System/Configuration —— 上游 sjp 实测 73 键。值大多无关紧要（客户端只读少数字段），
# 但键集必须齐，缺键的强类型客户端会拒绝解析整份配置。
SYSTEM_CONFIGURATION = {
    "EnableUPnP": False,
    "PublicPort": 0,                     # 端口类字段运行时按请求替换
    "PublicHttpsPort": 8920,
    "HttpServerPortNumber": 0,
    "HttpsPortNumber": 8920,
    "EnableHttps": False,
    "CertificatePath": "",
    "CertificatePassword": "",
    "BannerText": "",
    "IsPortAuthorized": True,
    "AutoRunWebApp": True,
    "EnableRemoteAccess": True,
    "ValidateImageTags": False,
    "LogAllQueryTimes": False,
    "DisableOutgoingIPv6": False,
    "EnableCaseSensitiveItemIds": False,
    "MetadataPath": "",
    "MetadataNetworkPath": "",
    "PreferredMetadataLanguage": "zh-CN",
    "MetadataCountryCode": "CN",
    "SortRemoveWords": ["The", "A", "An"],
    "LibraryMonitorDelaySeconds": 60,
    "EnableDashboardResponseCaching": True,
    "DashboardSourcePath": "",
    "ImageSavingConvention": "Compatible",
    "EnableAutomaticRestart": False,
    "ServerName": "",
    "PreferredDetectedRemoteAddressFamily": "InterNetwork",
    "WanDdns": "",
    "UICulture": "zh-CN",
    "RemoteClientBitrateLimit": 0,
    "LocalNetworkSubnets": [],
    "LocalNetworkAddresses": [],
    "EnableExternalContentInSuggestions": True,
    "RequireHttps": False,
    "IsBehindProxy": False,
    "RemoteIPFilter": [],
    "IsRemoteIPFilterBlacklist": False,
    "ImageExtractionTimeoutMs": 0,
    "PathSubstitutions": [],
    "UninstalledPlugins": [],
    "CollapseVideoFolders": False,
    "EnableOriginalTrackTitles": False,
    "VacuumDatabaseOnStartup": False,
    "SimultaneousStreamLimit": 0,
    "IsStartupWizardCompleted": True,
    "EnableSavedMetadataForPeople": False,
    "AllowLegacyLocalNetworkPassword": False,
    "CachePath": "",
    "DatabaseAnalysisLimit": 400,
    "DatabaseCacheSizeMB": 128,
    "DisableAsyncIO": False,
    "EnableAutoUpdate": False,
    "EnableDebugLevelLogging": False,
    "EnablePeopleLetterSubFolders": True,
    "EnableSqLiteMmio": False,
    "ImageExtractorUpgraded1": True,
    "IsInMaintenanceMode": False,
    "LogFileRetentionDays": 3,
    "MaxAuthDbConnections": 5,
    "MaxLibraryDatabaseConnections": 5,
    "MaxOtherDbConnections": 3,
    "MigratedLibraryOptionsToDb": True,
    "MigratedToUserItemShares8": True,
    "OptimizeDatabaseOnShutdown": True,
    "PlaylistsUpgradedToM3U": True,
    "ProxyHeaderMode": "AllAddresses",
    "RunAtStartup": False,
    "TvChannelsRefreshed": True,
}


def _port(request: Request) -> int:
    return int(request.url.port or 8096)


def _config_dir(request: Request) -> str:
    return str(settings_of(request).config_dir)


@router.get("/Devices")
async def devices(request: Request):
    """上游 sjp: `{Items: [], TotalRecordCount: 0}` —— 没有 StartIndex。"""
    return {"Items": [], "TotalRecordCount": 0}


@router.get("/Devices/Info")
@router.get("/Devices/Options")
async def devices_info(request: Request):
    return {"Items": [], "TotalRecordCount": 0}


@router.get("/Plugins")
async def plugins(request: Request):
    """上游 sjp 是**数组**（不是分页对象）。"""
    return [{
        "Name": "Custom Css and JavaScript",
        "Version": "1.0.0.2",
        "ConfigurationFileName": "Emby.CustomCssJS.xml",
        "Description": "Custom Css and JavaScript for Emby（stashtool 内置实现）",
        "Id": PLUGIN_ID,
        "ImageTag": "",
    }]


@router.get("/DisplayPreferences/{prefs_id}")
async def display_preferences(prefs_id: str, request: Request):
    return {"Id": prefs_id, **DISPLAY_PREFS}


@router.post("/DisplayPreferences/{prefs_id}")
async def display_preferences_save(prefs_id: str, request: Request):
    """POST 只回显 Id（不持久化客户端 UI 偏好）。"""
    return {"Id": prefs_id}


@router.get("/Branding/Configuration")
async def branding(request: Request):
    """上游 sjp 只有两键，且都是 null。"""
    return {"LoginDisclaimer": None, "CustomCss": None}


@router.get("/Branding/Css.css")
async def branding_css_file(request: Request):
    """`Branding/Css.css` 是网页端启动时挂的 <link>。

    上游 sjp 回 200 + **空** text/css（真正的主题样式在 `/Branding/Css`）；
    落 fallback 会把 `{Items:[],…}` 当 CSS 喂给浏览器，控制台报解析错误。
    """
    return Response(content=b"", media_type="text/css; charset=utf-8")


@router.get("/favicon.ico")
async def favicon(request: Request):
    """网页端在 `/emby/` 下取站点图标；上游 sjp 是真的 42KB ico。"""
    from .webclient import WEB_ROOT

    path = WEB_ROOT / "favicon.ico"
    if path.exists():
        return Response(content=path.read_bytes(), media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})
    return RedirectResponse("/web/favicon.ico", status_code=302)


@router.get("/System/Ping")
async def system_ping(request: Request):
    """部分客户端（Infuse/Emby for Kodi）先打 Ping 判活；上游 sjp 回纯文本。"""
    return Response(content=b"Emby Server", media_type="text/plain; charset=utf-8")


@router.get("/QuickConnect/Enabled")
async def quickconnect_enabled(request: Request):
    """没有 Quick Connect：客户端据此隐藏二维码登录入口（上游 sjp 回 `false`）。"""
    return JSONResponse(False)


@router.get("/QuickConnect/Initiate")
@router.post("/QuickConnect/Initiate")
@router.get("/QuickConnect/Connect")
@router.post("/QuickConnect/Connect")
async def quickconnect_stub(request: Request):
    """上游 sjp 对 Initiate/Connect 都是 400 + `{"ErrCode": …}`，不是空 Items。"""
    return JSONResponse({"ErrCode": "QuickConnect not enabled"}, status_code=400)


@router.get("/Playback/BitrateTest")
async def playback_bitrate_test(request: Request):
    """带宽测试：上游 sjp 回 `Size` 个字节的 application/octet-stream。

    落 fallback 会回 48 字节 JSON —— 客户端算出「带宽极低」后自动降码率/拒播。
    """
    try:
        size = int(request.query_params.get("Size") or 0)
    except ValueError:
        size = 0
    size = max(0, min(size, 20 * 1024 * 1024))
    return Response(content=b"\0" * size, media_type="application/octet-stream")


@router.get("/Shows/NextUp")
@router.get("/Shows/{series_id}/NextUp")
async def shows_next_up(request: Request, series_id: str = ""):
    """没有剧集概念：上游 sjp 回 `{Items:[],TotalRecordCount:0}`（没有 StartIndex）。"""
    return {"Items": [], "TotalRecordCount": 0}


@router.get("/System/Configuration/Encoding")
async def system_configuration_encoding(request: Request):
    """上游 sjp 回 `{}`（不报转码能力，客户端就不会尝试服务端转码）。"""
    return JSONResponse({})


@router.get("/PlaybackInfo")
@router.post("/PlaybackInfo")
async def playback_info_empty(request: Request):
    """不带条目 id 的 PlaybackInfo：上游 sjp 回 `src1` 空 MediaSource 而不是空 Items。"""
    return {
        "MediaSources": [media_source_builder.empty_media_source()],
        "PlaySessionId": "session-1",
    }


@router.get("/System/Configuration")
async def system_configuration(request: Request):
    settings = settings_of(request)
    port = _port(request)
    cfg = dict(SYSTEM_CONFIGURATION)
    cfg["PublicPort"] = port
    cfg["HttpServerPortNumber"] = port
    cfg["HttpsPortNumber"] = 0
    cfg["EnableHttps"] = False
    cfg["ServerName"] = str(settings.get("SERVER_NAME") or "")
    cfg["MetadataPath"] = f"{_config_dir(request)}/metadata"
    cfg["CachePath"] = f"{_config_dir(request)}/cache"
    return cfg


@router.post("/System/Configuration")
@router.post("/System/Configuration/Partial")
async def system_configuration_save(request: Request):
    """接受写回但不落盘（stashtool 的配置在 /admin 里改）。"""
    return await system_configuration(request)


@router.get("/Localization/Options")
async def localization_options(request: Request):
    """上游 sjp 是**数组**（Name/Value 对）。"""
    return LOCALIZATION_OPTIONS


@router.get("/MediaSegments/{item_id}")
@router.get("/Users/{user_id}/Items/{item_id}/MediaSegments")
async def media_segments(item_id: str, request: Request, user_id: str = ""):
    """上游 sjp 只回 `{Items: []}` —— 没有 TotalRecordCount/StartIndex。"""
    return {"Items": []}


# ---------------------------------------------------------------- 形状敏感的空壳
# 这些路径 上游 sjp 回的是**数组**或专用对象，退回 fallback 的
# `{Items:[],TotalRecordCount:0,StartIndex:0}` 会让 Emby 网页端直接抛
# `sections.splice is not a function`（首页整块只剩「重试」）。

@router.get("/Users/{user_id}/GroupingOptions")
@router.get("/UserViews/GroupingOptions")
async def grouping_options(user_id: str = "", request: Request = None):
    return []


@router.get("/ScheduledTasks")
async def scheduled_tasks(request: Request):
    return []


@router.get("/System/Ext/ServerDomains")
async def server_domains(request: Request):
    return []


@router.get("/System/Endpoint")
async def system_endpoint(request: Request):
    return {"IsLocal": True, "IsInNetwork": True}


@router.get("/System/Info/Storage")
async def system_info_storage(request: Request):
    config_dir = _config_dir(request)
    return {
        "ProgramDataFolder": {"Name": "Program Data", "Path": config_dir,
                              "FreeSpace": 0, "UsedSpace": 0, "StorageType": "Unknown"},
        "LogFolder": {"Name": "Logs", "Path": f"{config_dir}/logs",
                      "FreeSpace": 0, "UsedSpace": 0, "StorageType": "Unknown"},
        "CacheFolder": {"Name": "Cache", "Path": "/tmp",
                        "FreeSpace": 0, "UsedSpace": 0, "StorageType": "Unknown"},
        "InternalMetadataFolders": [],
        "ExternalMetadataFolders": [],
        "LibraryFolders": [],
    }


@router.get("/System/ActivityLog/Entries")
async def activity_log(request: Request):
    try:
        start = int(request.query_params.get("startIndex") or 0)
    except (TypeError, ValueError):
        start = 0
    return {"Items": [], "TotalRecordCount": 0, "StartIndex": start}


@router.get("/Items/Prefixes")
async def items_prefixes(request: Request):
    """库页字母跳转条（A–Z）的候选首字母：上游 sjp 恒回空数组。

    漏了这条会落 `/Items/{item_id}` 回 404，网页端 listcontroller 的
    `getItems` 抛未处理的 Response，右下角 A–Z 选择器整块不工作。
    """
    return []


@router.get("/Items/{item_id}/SpecialFeatures")
@router.get("/Users/{user_id}/Items/{item_id}/SpecialFeatures")
async def special_features(item_id: str, request: Request, user_id: str = ""):
    return []


@router.get("/Items/{item_id}/Ancestors")
@router.get("/Users/{user_id}/Items/{item_id}/Ancestors")
async def ancestors(item_id: str, request: Request, user_id: str = ""):
    return []


@router.get("/Users/{user_id}/Items/{item_id}/Intros")
@router.get("/Items/{item_id}/Intros")
async def empty_items(item_id: str = "", request: Request = None, user_id: str = ""):
    return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}


@router.get("/Videos/{item_id}/AdditionalParts")
async def additional_parts(item_id: str, request: Request):
    return {"Items": [], "TotalRecordCount": 0, "OwnerId": item_id}


@router.post("/Sessions/Capabilities")
@router.post("/Sessions/Capabilities/Full")
async def sessions_capabilities(request: Request):
    return Response(status_code=204)


@router.post("/ClientLog/Document")
async def client_log(request: Request):
    return Response(status_code=204)


@router.get("/Collections")
async def collections(request: Request):
    return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}


@router.get("/Library/MediaFolders")
@router.get("/LiveTv/Channels")
@router.get("/Artists")
async def empty_collections(request: Request):
    return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}


# ---------------------------------------------------------------- 头像
_ICON_CACHE: dict = {}


@router.get("/UserImage")
@router.get("/Users/{user_id}/Images/Primary")
async def user_avatar(request: Request, user_id: str = ""):
    """用户头像：优先 `{config}/stash_icon.svg`（矢量、放大不糊），否则生成文字图标。"""
    import os

    from ...emby.util.images import generate_filter_icon

    settings = settings_of(request)
    path = os.path.join(str(settings.config_dir), "stash_icon.svg")
    try:
        if os.path.isfile(path) and os.path.getsize(path) > 100:
            with open(path, "rb") as fh:
                return Response(content=fh.read(), media_type="image/svg+xml",
                                headers={"Cache-Control": "public, max-age=86400"})
    except Exception:  # noqa: BLE001
        pass
    cached = _ICON_CACHE.get("avatar")
    if cached is None:
        data, ctype = generate_filter_icon(str(settings.get("SJS_USER") or "?"))
        cached = (data, ctype)
        _ICON_CACHE["avatar"] = cached
    return Response(content=cached[0], media_type=cached[1],
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/UserSettings/{user_id}")
@router.post("/UserSettings/{user_id}")
@router.get("/Users/{user_id}/Settings")
async def usersettings_of(user_id: str, request: Request):
    """上游 sjp 回 `{}`（Emby 网页端把它当用户偏好容器，形状错了会判定登录失效）。"""
    return {}
