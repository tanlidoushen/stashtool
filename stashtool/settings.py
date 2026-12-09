"""配置 schema + 持久化。

核心与前端的分工（见 docs/40-核心与前端契约.md）
- 这里只说**数据**：有哪些键、什么类型、默认值、校验规则、要不要重启。
- **不说 UI**：页签归属（emby / app / page）、图标、控件形态、高级项折叠，
  全部由前端 `admin-ui/src/config-ui.js` 声明。改布局不用碰后端。
- 读取优先级：环境变量 > config.json > 字段默认值。
- 写盘：先备份再原子替换（`config.json.tmp` → `os.replace`）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .library_filters import (
    MODES as LIBRARY_MODES,
    find_of as library_find_of,
    legacy_filter as library_legacy_filter,
    mode_of as library_mode_of,
    normalise as normalise_library_filter,
    SORT_FIELDS as LIBRARY_SORT_FIELDS,
)
from .library_paths import normalise as normalise_library_paths  # noqa: F401  (library_paths 的写入口径，别处按需从这里取)

# ---------------------------------------------------------------- schema

DEFAULT_PUBLIC_TEST_VIDEO_URL = "https://media.w3.org/2010/05/sintel/trailer.mp4"

GROUPS: List[Dict[str, str]] = [
    # 只声明 id + 人类可读名。它属于哪个设置页签（Emby 网关 / stashtool / 独立页）
    # 由前端 config-ui.js 的 SECTION_OF 决定，后端不持有这个知识。
    {"id": "server", "name": "服务端身份"},
    {"id": "libraries", "name": "媒体库"},
    {"id": "clients", "name": "客户端"},
    {"id": "images", "name": "图片与预览"},
    {"id": "playback", "name": "播放"},
    {"id": "stream", "name": "直链加速"},
    {"id": "search", "name": "搜索与筛选"},
    {"id": "appearance", "name": "网页端外观"},
    {"id": "security", "name": "用户与访问"},
    {"id": "system", "name": "日志与系统"},
    {"id": "connection", "name": "Stash 连接"},   # 内联在「概览」页
]


@dataclass
class Field:
    key: str
    label: str
    group: str
    type: str = "text"          # 值类型：text|password|url|int|float|bool|select|tags|json|order
    default: Any = ""
    help: str = ""
    choices: List[Dict[str, str]] = field(default_factory=list)
    restart: bool = False       # 改完要不要重启

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key, "label": self.label, "group": self.group,
            "type": self.type, "default": self.default, "help": self.help,
            "choices": self.choices, "restart": self.restart,
        }


FIELDS: List[Field] = [
    # ---- connection
    Field("STASH_URL", "Stash 地址", "connection", "url", "http://127.0.0.1:9997",
          "含协议与端口，不带 /graphql", restart=True),
    Field("STASH_API_KEY", "API Key", "connection", "password", "",
          "Stash 设置 → 安全 → API Key，图片/私有数据必需", restart=True),
    Field("STASH_GRAPHQL_PATH", "GraphQL 路径", "connection", "text", "/graphql",
          restart=True),
    Field("STASH_VERIFY_TLS", "校验 TLS 证书", "connection", "bool", True,
          "自签证书的内网 Stash 关掉它", restart=True),

    # ---- server
    Field("SERVER_NAME", "服务端名称", "server", "text", "Stash 媒体服务器",
          "客户端列表里显示的名字", restart=True),
    Field("SERVER_ID", "服务端 ID", "server", "text", "", "留空自动生成", restart=True),
    Field("EMBY_REPORTED_VERSION", "对外 Emby 版本", "server", "text", "4.10.0.29",
          "客户端用它判断兼容性；低于 4.8 的网页端会有提示", restart=True),
    Field("PORT", "Emby 兼容端口", "server", "int", 8096,
          "客户端（Yamby/Infuse/SenPlayer）连这个端口，只出 /emby/**", restart=True),
    Field("ADMIN_PORT", "管理界面端口", "server", "int", 8097,
          "只出 /admin 与 /admin/api；与 Emby 端口相同=并回单端口", restart=True),
    Field("EMBY_WEB_CULTURE", "网页语言", "server", "text", "zh-CN", restart=True),
    Field("EMBY_METADATA_LANGUAGE", "元数据语言", "server", "text", "zh",
          restart=False),

    # ---- libraries
    Field("LIBRARY_ORDER", "媒体库顺序", "libraries", "order",
          ["stash-scenes", "stash-performers", "stash-studios", "stash-groups"],
          "拖拽调整客户端导航里的媒体库顺序；保存后立即生效", restart=False),
    Field("CUSTOM_LIBRARIES", "自定义媒体库", "libraries", "json", [],
          "每条 = 库名 + 库类型（场景/演员/工作室/合集）+ 筛选条件（与 Stash「已保存筛选器」"
          "同口径，可一键从 Stash 导入）。保存后自动加入媒体库顺序，删除时同步移除",
          restart=False),
    Field("GENRE_MODE", "流派来源", "libraries", "select", "all_tags",
          "all_tags=所有标签；parent_tag=指定父标签的子标签；top_n=最常见 N 个",
          choices=[{"value": "all_tags", "label": "全部标签"},
                   {"value": "parent_tag", "label": "指定父标签"},
                   {"value": "top_n", "label": "最常见 N 个"}], restart=False),
    Field("GENRE_PARENT_TAG", "流派父标签", "libraries", "text", "",
          "GENRE_MODE=parent_tag 时生效", restart=False),
    Field("GENRE_TOP_N", "流派数量", "libraries", "int", 25, restart=False),
    Field("PLAYLIST_PARENT_TAG", "播放列表父标签", "libraries", "text", "Playlists",
          "它下面每个子标签是一个播放列表；留空=关闭播放列表库", restart=False),
    Field("SERIES_TAG", "系列标签", "libraries", "text", "SERIES",
          "带此标签的场景按文件名 SxxExx 归成系列", restart=False),
    Field("SCENES_DEFAULT_SORT", "场景库默认排序", "libraries", "select", "DateCreated",
          choices=[{"value": v, "label": v} for v in
                   ["DateCreated", "PlayCount", "Title", "Rating"]], restart=False),
    Field("FAVORITE_TAG", "收藏标签", "libraries", "text", "",
          "客户端「收藏」写回 Stash 用的标签名；留空=不可用", restart=False),

    # ---- clients
    Field("EMBY_CLIENT_PROFILES", "客户端档案", "clients", "json", [
        {"match": "Yamby", "performer_type": "Person", "playlist_native": False},
        {"match": "Dalvik", "performer_type": "Person", "playlist_native": False},
    ], "按 UA 子串匹配客户端；决定演员条目类型与播放列表形态。"
       "没命中任何档案时用默认：演员=人员、播放列表=合集兼容", restart=False),
    Field("POSTER_CROP_TAGS", "竖版海报标签", "clients", "tags", [],
          "带这些标签的场景用 2:3 竖版海报；其余场景在原生客户端发原图、网页端按横版补边。"
          "留空=全按横版出图", restart=False),
    Field("POSTER_CROP_ANCHOR", "横图裁竖图保留侧", "clients", "select", "right",
          "把 16:9 截图裁成 2:3 竖版海报时保留哪一侧；竖版海报的文字一般偏一侧",
          choices=[{"value": "center", "label": "居中"},
                   {"value": "left", "label": "靠左"},
                   {"value": "right", "label": "靠右"}], restart=False),
    Field("THRU3D_GUID_IDS", "GUID 媒体库 ID", "clients", "bool", True,
          "Thru3D 等客户端要求库 Id 是 32 位 hex；Yamby 不受影响", restart=False),

    # ---- images
    Field("BIF_ENABLED", "BIF 拖动预览", "images", "bool", True,
          "Emby 进度条缩略图数据源", restart=False),
    Field("BIF_WIDTH", "BIF 帧宽", "images", "int", 320),
    Field("BIF_MAX_FRAMES", "BIF 最大帧数", "images", "int", 324),
    Field("BIF_MEMORY_MB", "BIF 内存上限(MB)", "images", "int", 96,
          "LRU，不写盘", restart=False),
    Field("IMAGE_CACHE_TTL_HOURS", "图片缓存时长(小时)", "images", "int", 24,
          "0=关闭字节缓存", restart=False),
    Field("TRICKPLAY_MODE", "预览生成模式", "images", "select", "both",
          choices=[{"value": "both", "label": "BIF + 缩略图"},
                   {"value": "bif", "label": "仅 BIF"},
                   {"value": "thumb", "label": "仅缩略图"}], restart=False),

    # ---- playback
    Field("MULTI_FILE_SCENES", "多文件合并播放", "playback", "bool", True, restart=False),
    Field("LIBRARY_PATH_MAP", "库路径映射", "playback", "json", [],
          "Stash 上报路径前缀 → 本机路径；留空=关闭", restart=False),
    Field("MARKER_SEGMENTS", "标记→章节/跳过", "playback", "bool", True,
          "Stash marker 映射为 Chapters 与 MediaSegments", restart=False),
    Field("THEME_VIDEO_BACKDROP", "主题视频背景", "playback", "bool", True,
          "详情页背景播场景预览片（Emby 原生 ThemeVideo；关掉=不显示背景视频）",
          restart=False),
    Field("TRAILER_PREVIEW", "预览片当预告片", "playback", "bool", True,
          "把场景预览片同时暴露成 Emby「预告片」（LocalTrailers）", restart=False),

    # ---- 直链加速（原 stash2Alist 并入；整页由「Emby 网关 → 直链加速」管理）
    Field("STREAM_MODE", "视频流模式", "stream", "select", "redirect",
          "redirect=Stash 自己的 302 原样透传（默认）；alist=按路径映射向 Alist 取直链；"
          "cd2=按 CloudDrive2 规则拼直链；proxy=服务器跟 302 取字节再转发（客户端连不到网盘时用）",
          choices=[{"value": "redirect", "label": "Stash 302 透传"},
                   {"value": "alist", "label": "Alist 直链"},
                   {"value": "cd2", "label": "CloudDrive2 直链"},
                   {"value": "proxy", "label": "服务器转发"}], restart=False),
    Field("ALIST_URL", "Alist 地址", "stream", "url", "",
          "如 http://alist.local:5244；只用于 alist 模式", restart=False),
    Field("ALIST_TOKEN", "Alist 令牌", "stream", "password", "",
          "路径需要认证时填；留空=匿名请求 /d/", restart=False),
    Field("CD2_URL", "CloudDrive2 地址", "stream", "url", "",
          "**必须是客户端能访问到的地址**（通常就是 CD2 自己的公网域名），"
          "直链的协议与主机都取自它；只用于 cd2 模式", restart=False),
    Field("STREAM_PATH_MAP", "直链路径映射", "stream", "json", [],
          "最长前缀匹配：{local: Stash 里的路径前缀, alist: Alist 路径前缀, cd2: CD2 路径前缀}",
          restart=False),
    Field("STREAM_LINK_TTL", "直链缓存时长(秒)", "stream", "int", 3600,
          "Alist 直链缓存；带 ?t= 过期时间的签名链接按它自动缩短；0=不缓存", restart=False),

    # ---- search
    Field("SEARCH_INCLUDE_SCENES", "搜索含场景", "search", "bool", True),
    Field("SEARCH_INCLUDE_PERFORMERS", "搜索含演员", "search", "bool", True),
    Field("SEARCH_INCLUDE_STUDIOS", "搜索含片商", "search", "bool", True),
    Field("SEARCH_INCLUDE_GROUPS", "搜索含合集", "search", "bool", True),
    Field("FILTER_TAGS_MAX", "筛选标签上限", "search", "int", 50),
    Field("GENRE_FILTER_LOGIC", "多标签逻辑", "search", "select", "AND",
          choices=[{"value": "AND", "label": "AND"}, {"value": "OR", "label": "OR"}]),
    # 数据桥（AVDB / JavDB / 自定义）统一在「Emby 网关 → 数据桥」管理，
    # 存 config/bridges.json，保存即生效，不要求添加环境变量。
    # 旧 config.json 键或同名环境变量仅在数据桥文件不存在时自动导入一次。

    # ---- 公共模式（对外展示：藏库 + 收口数量，一键开关）
    Field("PUBLIC_MODE", "公共模式", "appearance", "bool", False,
          "打开后按下面的清单藏库、按上限收口场景数量；关掉即恢复", restart=False),
    Field("PUBLIC_HIDE_LIBRARIES", "公共模式隐藏的库", "appearance", "tags", [],
          "在「Emby 网关 → 公共模式」里勾选；公共模式下不下发这些库", restart=False),
    Field("PUBLIC_BAN_TAGS", "公共模式屏蔽的标签", "appearance", "tags", [],
          "带这些标签（Stash 标签名）的影片在公共模式下整体不出现："
          "列表、详情、图片、播放一律拒绝；在「Emby 网关 → 公共模式」里编辑",
          restart=False),
    Field("PUBLIC_HIDE_NO_IMAGE", "公共模式隐藏无图条目", "appearance", "bool", True,
          "隐藏 Stash 里没有封面的影片与没有头像的演员（sjp 同口径）；"
          "公共模式下生效，客户端不会看到空图卡片", restart=False),
    Field("PUBLIC_SCENE_LIMIT", "公共模式场景上限", "appearance", "int", 0,
          "场景列表的 TotalRecordCount 与单页条数上限；0 = 不限", restart=False),
    Field("PUBLIC_IMAGE_MASK", "公共模式图片模糊遮罩", "appearance", "bool", True,
          "网页浏览时给封面、剧照和详情图加模糊与暗色遮罩；只改显示，不处理原图",
          restart=False),
    Field("PUBLIC_TEST_VIDEO", "公共模式使用测试视频", "appearance", "bool", True,
          "播放、下载、背景视频与卡片预览统一换成公开测试片", restart=False),
    Field("PUBLIC_TEST_VIDEO_URL", "公开测试视频地址", "appearance", "url",
          DEFAULT_PUBLIC_TEST_VIDEO_URL,
          "http(s) MP4；仅在公共模式与测试视频开关同时打开时使用", restart=False),
    # 网页端卡片预览源：注入脚本每 4s 读 /emby/PublicMode/Configuration 取当前值，
    # 一键开关在「Emby 网关 → 公共模式」页（PAGE_MANAGED_KEYS，设置页不重复渲染）。
    Field("CARD_PREVIEW_MODE", "卡片预览源", "appearance", "select", "mp4",
          "网页端卡片悬停/点按预览用哪种源：mp4=预览片（带声音），webp=动画图（无声音、省一个解码器），"
          "auto=先 mp4、失败退 webp。在「Emby 网关 → 公共模式」里一键切换", restart=False,
          choices=[{"value": "mp4", "label": "预览片 mp4（带声音）"},
                   {"value": "webp", "label": "动画 WebP（无声音）"},
                   {"value": "auto", "label": "自动（先 mp4，失败退 WebP）"}]),
    Field("CARD_PREVIEW_PUBLIC_WEBP", "公共模式下卡片预览改用 WebP", "appearance", "bool", True,
          "公共模式打开时卡片预览自动换成动画 WebP —— 公共模式会把 mp4 预览替换成公开测试片，"
          "卡片上不该出现测试片；关掉则仍按上面的预览源", restart=False),

    # ---- appearance
    # 网页端只从本地 stashtool/webclient/ 发，**没有**上游 Emby 透传兜底：
    # 缺文件就是 404（index/manifest 有落地页），不要求旁边再跑一台 Emby。
    Field("EMBY_WEB_BRANDING", "品牌化", "appearance", "bool", True,
          "logo/favicon/主题色/文案", restart=False),
    Field("HERO_SOURCE", "首页 Hero 来源", "appearance", "select", "recent",
          choices=[{"value": "recent", "label": "最近添加"},
                   {"value": "rating", "label": "高评分"}], restart=False),
    Field("HERO_MIN_RATING", "Hero 最低评分", "appearance", "int", 75, restart=False),
    # 库封面下排小字：存 {库 id: 文本}，界面在「Emby 网关 → 库封面」逐库编辑
    # （PAGE_MANAGED_KEYS，设置页不重复渲染）。空字符串 = 这张封面不显示小字。
    Field("COVER_SUBTITLES", "库封面下排小字", "appearance", "json", {},
          "按媒体库自定义封面里的下排小字；在「Emby 网关 → 库封面」里逐库编辑。"
          "留空=不显示，未编辑的库用内置文案", restart=False),

    # ---- security
    Field("SJS_USER", "客户端账号", "security", "text", "admin",
          "第三方播放器添加服务器时填这个", restart=True),
    Field("SJS_PASSWORD", "客户端密码", "security", "password", "",
          "留空则任意密码可登录（老 sjp 行为）", restart=True),
    Field("ACCESS_TOKEN", "API Token", "security", "password", "",
          "留空自动生成；curl 验证用 X-Emby-Token", restart=True),
    Field("BANNED_IPS", "封禁 IP", "security", "tags", [], restart=False),
    Field("ADMIN_AUTH_ENABLED", "管理界面登录保护", "security", "bool", False,
          "关闭时 /admin 与 /admin/api 不校验 Token（测试阶段默认关闭，生产请打开）",
          restart=False),

    # ---- system
    Field("SCANNER_URL", "删除联动地址", "system", "url", "",
          "stash-webhook-scanner 的地址（如 http://scanner.local:9991）；"
          "留空=不接受客户端删除（回 501）", restart=False),
    Field("LOG_LEVEL", "日志级别", "system", "select", "INFO",
          choices=[{"value": v, "label": v} for v in
                   ["DEBUG", "INFO", "WARNING", "ERROR"]], restart=False),
    Field("LOG_MAX_SIZE_MB", "单份日志大小(MB)", "system", "int", 10, restart=False),
    Field("LOG_BACKUP_COUNT", "日志保留份数", "system", "int", 3, restart=False),
]

FIELDS_BY_KEY: Dict[str, Field] = {f.key: f for f in FIELDS}


# ---------------------------------------------------------------- store

class Settings:
    """schema 驱动的配置容器。"""

    def __init__(self, config_dir: Optional[str] = None):
        self.config_dir = config_dir or os.environ.get(
            "STASHTOOL_CONFIG_DIR", os.path.join(os.getcwd(), "config"))
        os.makedirs(self.config_dir, exist_ok=True)
        self.path = os.path.join(self.config_dir, "config.json")
        self._data: Dict[str, Any] = {}
        self.load()

    # -- io
    def load(self) -> None:
        data: Dict[str, Any] = {}
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:  # 损坏的配置不让进程起不来
                shutil.copy2(self.path, self.path + ".broken.%d" % int(time.time()))
                data = {}
        self._data = data
        _migrate_tag_groups(self._data)
        _migrate_custom_libraries(self._data)
        if not self.get("SERVER_ID"):
            self._data["SERVER_ID"] = _uuid()
        if not self.get("ACCESS_TOKEN"):
            self._data["ACCESS_TOKEN"] = _uuid()
        self.save()

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        if os.path.exists(self.path):
            shutil.copy2(self.path, self.path + ".bak")
        os.replace(tmp, self.path)

    # -- access
    def env_locked_keys(self, keys=None) -> List[str]:
        """列出被非空环境变量覆盖、因而写入 config.json 也不会生效的键。

        读取优先级是 环境变量 > config.json > 默认值。管理界面若静默接受这些键，
        会显示「已保存」但运行时值不变，用户很难自查（见 verify_env_locked.py）。
        """
        candidates = list(keys) if keys is not None else [f.key for f in FIELDS]
        return sorted(key for key in candidates
                      if key in FIELDS_BY_KEY
                      and os.environ.get(key) not in (None, ""))

    def get(self, key: str) -> Any:
        env = os.environ.get(key)
        if env is not None and env != "":
            return _coerce(FIELDS_BY_KEY[key].type, env) if key in FIELDS_BY_KEY else env
        if key in self._data and self._data[key] not in (None, ""):
            return _coerce(FIELDS_BY_KEY[key].type, self._data[key]) if key in FIELDS_BY_KEY else self._data[key]
        fld = FIELDS_BY_KEY.get(key)
        return fld.default if fld else None

    def as_dict(self, include_secrets: bool = True) -> Dict[str, Any]:
        out = {}
        for fld in FIELDS:
            val = self.get(fld.key)
            if not include_secrets and fld.type == "password" and val:
                out[fld.key] = "******"
            else:
                out[fld.key] = val
        return out

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """按 schema 校验后落盘，返回 {key: restart_required}。"""
        touched: Dict[str, bool] = {}
        errors: List[str] = []
        for key, raw in patch.items():
            fld = FIELDS_BY_KEY.get(key)
            if fld is None:
                errors.append(f"unknown key: {key}")
                continue
            try:
                value = _validate(fld, raw)
                if key == "CUSTOM_LIBRARIES":
                    value = _validate_custom_libraries(value)
                if key == "EMBY_CLIENT_PROFILES":
                    value = _validate_client_profiles(value)
                if key == "COVER_SUBTITLES":
                    value = _validate_cover_subtitles(value)
                if key == "PUBLIC_BAN_TAGS":
                    value = _validate_tag_names(value)
                if key == "STREAM_PATH_MAP":
                    value = _validate_stream_path_map(value)
                self._data[key] = value
                touched[key] = fld.restart
            except ValueError as exc:
                errors.append(f"{key}: {exc}")
        if errors:
            raise ValueError("; ".join(errors))
        if "CUSTOM_LIBRARIES" in patch:
            custom_ids = [lib["id"] for lib in self._data["CUSTOM_LIBRARIES"]]
            order = [str(item) for item in (self.get("LIBRARY_ORDER") or [])]
            order = [item for item in order
                     if not item.startswith("clib-") or item in custom_ids]
            for lib_id in custom_ids:
                if lib_id not in order:
                    order.append(lib_id)
            self._data["LIBRARY_ORDER"] = order
            touched["LIBRARY_ORDER"] = False
        self.save()
        return touched

    # -- schema for the UI
    @staticmethod
    def schema() -> Dict[str, Any]:
        return {
            "groups": GROUPS,
            "fields": [f.to_dict() for f in FIELDS],
        }


def _uuid() -> str:
    import uuid
    return str(uuid.uuid4())


def _coerce(ftype: str, value: Any) -> Any:
    if ftype == "int":
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0
    if ftype == "float":
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0
    if ftype == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}
    if ftype in {"tags", "order", "json"} and isinstance(value, str):
        if ftype == "tags":
            return [p.strip() for p in value.split(",") if p.strip()]
        try:
            return json.loads(value)
        except Exception:
            return [] if ftype != "order" else value
    return value


def _validate(fld: Field, raw: Any) -> Any:
    if fld.type == "bool":
        return bool(raw)
    if fld.type == "int":
        if raw in ("", None):
            return fld.default
        return int(raw)
    if fld.type == "float":
        return float(raw)
    if fld.type == "select":
        allowed = {c["value"] for c in fld.choices}
        if allowed and raw not in allowed:
            raise ValueError(f"must be one of {sorted(allowed)}")
        return raw
    if fld.type == "tags":
        if isinstance(raw, str):
            return [p.strip() for p in raw.split(",") if p.strip()]
        if isinstance(raw, list):
            return [str(p).strip() for p in raw if str(p).strip()]
        raise ValueError("expect list or comma string")
    if fld.type == "order":
        if isinstance(raw, list):
            return [str(p) for p in raw]
        raise ValueError("expect list")
    if fld.type == "json":
        if isinstance(raw, str):
            raw = json.loads(raw)
        if fld.default is not None and isinstance(fld.default, list) and not isinstance(raw, list):
            raise ValueError("expect list")
        return raw
    return str(raw)


def _validate_tag_names(raw: Any) -> List[str]:
    """标签名清单（公共模式屏蔽标签）：去空、去重（忽略大小写）、保留原写法。

    与 `type: "tags"` 的通用校验的区别是这里**忽略大小写去重** —— Stash 的标签名
    区分大小写，重复写 `Anal` / `anal` 会各自查一次，实际是同一个标签。
    """
    if isinstance(raw, str):
        raw = re.split(r"[,，]", raw)
    if not isinstance(raw, list):
        raise ValueError("expect list or comma string")
    cleaned: List[str] = []
    seen: set[str] = set()
    for item in raw:
        # 通用 tags 校验只按半角逗号切过，中文逗号留在这里再切一次
        for part in re.split(r"[,，]", str(item)):
            value = part.strip()
            if not value:
                continue
            if len(value) > 200:
                raise ValueError(f"标签名过长：{value[:20]}…")
            if value.casefold() in seen:
                continue
            seen.add(value.casefold())
            cleaned.append(value)
    return cleaned


def _validate_stream_path_map(raw: Any) -> List[Dict[str, str]]:
    """直链路径映射的唯一写入口径：只留 local/alist/cd2 三个键，local 必填。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"不是合法 JSON：{exc}") from exc
    if not isinstance(raw, list):
        raise ValueError("expect list")
    cleaned: List[Dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 项必须是对象")
        local = str(item.get("local") or "").strip().rstrip("/")
        if not local.startswith("/"):
            raise ValueError(f"第 {index} 项的 local 必须以 / 开头")
        if local in seen:
            raise ValueError(f"local 重复：{local}")
        seen.add(local)
        rule = {"local": local}
        for key in ("alist", "cd2"):
            value = item.get(key)
            if value is None:
                continue
            remote = str(value).strip().rstrip("/")
            # 空串（或 "/"）表示「去掉 local 前缀后原样拼」，必须能表达出来
            rule[key] = "" if remote in ("", "/") else "/" + remote.lstrip("/")
        if "alist" not in rule and "cd2" not in rule:
            raise ValueError(f"{local}: 至少给 alist 或 cd2 一个目标路径")
        cleaned.append(rule)
    cleaned.sort(key=lambda rule: len(rule["local"]), reverse=True)
    return cleaned


def _validate_custom_libraries(raw: Any) -> List[Dict[str, Any]]:
    """自定义媒体库的唯一写入口径：校验并规范化（Saved Filters 同口径）。

    一条自定义库 = 一个实体类型 + 一组筛选条件 + 可选默认排序：

        {id, name, mode, filter, find, source}

    - `mode`：`scenes|performers|studios|movies`（决定它是场景库还是磁贴库）；
    - `filter`：**Stash 已保存筛选器的 `object_filter` 原样形状**（见
      `library_filters`），翻译成 GraphQL 在查询时做；
    - `find`：`{sort, direction}`，客户端没发 SortBy 时的默认排序；
    - `source`：来源已保存筛选器 id（导入时记录，用于去重/回溯）。

    旧配置（`tags`/`logic`/`paths`）继续接受：没有 `filter` 时现场换算成
    `{tags:{…items(label)…}, path:{…正则…}}`，之后统一走 filter 一条路。
    """
    if not isinstance(raw, list):
        raise ValueError("expect list")
    cleaned: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 项必须是对象")
        lib_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not re.fullmatch(r"clib-[a-z0-9][a-z0-9_-]*", lib_id):
            raise ValueError(f"第 {index} 项的 id 须为 clib-小写字母/数字")
        if not name:
            raise ValueError(f"第 {index} 项缺少媒体库名称")
        mode = str(item.get("mode") or "scenes").strip().lower()
        if mode not in LIBRARY_MODES:
            raise ValueError(f"{name}: 库类型必须是 " + " / ".join(LIBRARY_MODES))
        if lib_id in seen_ids:
            raise ValueError(f"媒体库 id 重复：{lib_id}")
        if name.casefold() in seen_names:
            raise ValueError(f"媒体库名称重复：{name}")
        raw_filter = item.get("filter")
        if isinstance(raw_filter, dict) and raw_filter:
            try:
                library_filter = normalise_library_filter(raw_filter)
            except ValueError as exc:
                raise ValueError(f"{name}: {exc}") from exc
        else:
            # 旧配置（标签/路径）或空筛选器
            legacy = {**item, "mode": mode}
            library_filter = normalise_library_filter(library_legacy_filter(legacy))
        library_find: Dict[str, str] = {}
        raw_find = item.get("find")
        if isinstance(raw_find, dict):
            sort = str(raw_find.get("sort") or "").strip().lower()
            direction = str(raw_find.get("direction") or "").strip().upper()
            if sort:
                if sort not in LIBRARY_SORT_FIELDS.get(mode, set()) and not re.fullmatch(
                        r"random_\d+", sort):
                    raise ValueError(f"{name}: {mode} 不支持按 {sort} 排序")
                library_find["sort"] = sort
            if direction in {"ASC", "DESC"}:
                library_find["direction"] = direction
            elif direction:
                raise ValueError(f"{name}: 排序方向必须是 ASC 或 DESC")
        entry: Dict[str, Any] = {"id": lib_id, "name": name, "mode": mode,
                                 "filter": library_filter}
        if library_find:
            entry["find"] = library_find
        source = str(item.get("source") or "").strip()
        if source:
            entry["source"] = source
        seen_ids.add(lib_id)
        seen_names.add(name.casefold())
        cleaned.append(entry)
    return cleaned


CLIENT_PERFORMER_TYPES = {"Person", "BoxSet"}


def _validate_client_profiles(raw: Any) -> List[Dict[str, Any]]:
    """客户端档案的唯一写入口径（管理界面卡片表单与手写 JSON 都走这里）。

    `poster_format` 已不在档案里：海报形态现在只按 `POSTER_CROP_TAGS` 的标签口径决定，
    档案里的那一项从来没被读过，留着只会误导。
    """
    if not isinstance(raw, list):
        raise ValueError("expect list")
    cleaned: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 项必须是对象")
        match = str(item.get("match") or "").strip()
        if not match:
            raise ValueError(f"第 {index} 项缺少 UA 匹配关键词")
        if match.casefold() in seen:
            raise ValueError(f"UA 匹配关键词重复：{match}")
        seen.add(match.casefold())
        performer_type = str(item.get("performer_type") or "Person").strip()
        if performer_type not in CLIENT_PERFORMER_TYPES:
            raise ValueError(f"{match}: 演员条目类型必须是 Person 或 BoxSet")
        native = item.get("playlist_native")
        if isinstance(native, str):
            native = native.strip().lower() in {"1", "true", "yes", "on"}
        cleaned.append({
            "match": match,
            "performer_type": performer_type,
            "playlist_native": bool(native),
        })
    return cleaned


def _validate_cover_subtitles(raw: Any) -> Dict[str, str]:
    """库封面下排小字：{库 id: 文本}。

    值为空字符串是合法状态（= 这张封面不显示小字）；键不存在才表示「用内置文案」，
    所以这里不能像 _name_list 那样把空值去掉。
    """
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("expect object")
    cleaned: Dict[str, str] = {}
    for key, value in raw.items():
        lib_id = str(key or "").strip()
        if not lib_id:
            continue
        cleaned[lib_id] = str(value if value is not None else "").strip()[:60]
    return cleaned


def _name_list(raw: Any) -> List[str]:
    """逗号文本或列表 → 去重后的名字列表（保序）。"""
    if isinstance(raw, str):
        raw = re.split(r"[,，]", raw)
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        value = str(item).strip()
        if value and value not in out:
            out.append(value)
    return out


def _migrate_tag_groups(data: Dict[str, Any]) -> None:
    """旧「标签组库」并入「自定义媒体库」（一次性、幂等）。

    标签组原本是 TAG_GROUPS 里的几个父标签名，运行时展开成 `tag-<名字>` 磁贴库；
    它与「单个标签、命中任一」的自定义库是同一个场景范围，所以并成 clib-* 不丢内容：
    - 每个标签组 → 一个单标签自定义库（logic=any）；同名自定义库已存在时直接复用它的 id；
    - LIBRARY_ORDER 里的 `tag_groups` 占位符就地展开（展开顺序照旧按名字排序）；
    - PUBLIC_HIDE_LIBRARIES 里的 `tag-<名字>` 换成新库 id；
    - 删掉 TAG_GROUPS 键，之后不再有这个配置项。
    """
    if "TAG_GROUPS" not in data:
        return
    names = _name_list(data.pop("TAG_GROUPS"))
    if not names:
        return
    raw_libs = data.get("CUSTOM_LIBRARIES")
    libs = [dict(item) for item in raw_libs if isinstance(item, dict)] \
        if isinstance(raw_libs, list) else []
    by_name = {str(lib.get("name") or "").casefold(): str(lib.get("id") or "")
               for lib in libs if lib.get("name") and lib.get("id")}
    mapping: Dict[str, str] = {}
    ordered_names = sorted(names)
    for name in ordered_names:
        existing = by_name.get(name.casefold())
        if existing:
            mapping[name] = existing
            continue
        used = {str(lib.get("id") or "") for lib in libs}
        index = 1
        while f"clib-{index}" in used:
            index += 1
        lib_id = f"clib-{index}"
        libs.append({"id": lib_id, "name": name, "tags": [name], "logic": "any",
                     "paths": []})
        by_name[name.casefold()] = lib_id
        mapping[name] = lib_id
    data["CUSTOM_LIBRARIES"] = libs
    expanded = [mapping[name] for name in ordered_names]
    order = data.get("LIBRARY_ORDER")
    if isinstance(order, list):
        order = [str(item) for item in order]
        if "tag_groups" in order:
            at = order.index("tag_groups")
            order = order[:at] + expanded + order[at + 1:]
        else:
            order.extend(item for item in expanded if item not in order)
        data["LIBRARY_ORDER"] = list(dict.fromkeys(order))
    hidden = data.get("PUBLIC_HIDE_LIBRARIES")
    if isinstance(hidden, list):
        mapped: List[str] = []
        for item in hidden:
            key = str(item)
            if key == "tag_groups":
                mapped.extend(expanded)
            elif key.startswith("tag-") and key[4:] in mapping:
                mapped.append(mapping[key[4:]])
            else:
                mapped.append(key)
        data["PUBLIC_HIDE_LIBRARIES"] = list(dict.fromkeys(mapped))


def _migrate_custom_libraries(data: Dict[str, Any]) -> None:
    """旧自定义库（tags/logic/paths）→ Saved Filters 口径的 filter（一次性、幂等）。

    2026-12 起自定义库的筛选条件与 Stash 已保存筛选器同构（`library_filters`），
    能力从「标签 + 路径」扩到筛选面板的全部字段。老配置在这里换算：

    - `tags` + `logic` → `{"tags": {modifier, value:{items:[{label}], depth:0}}}`，
      只写标签名（配置里不放 Stash 内部 id），查询时按名字换 id；
    - `paths` → `{"path": {value: 前缀正则, modifier: MATCHES_REGEX}}`。

    换算后删掉 `tags/logic/paths` 三个键，运行期只认 `filter`（单一代码路径）。
    换算失败不回滚配置：记下原键、留空 filter，管理界面会显示「未设置条件」。
    """
    raw = data.get("CUSTOM_LIBRARIES")
    if not isinstance(raw, list):
        return
    changed = False
    out: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if "mode" not in entry:
            entry["mode"] = library_mode_of(entry)
            changed = True
        if not isinstance(entry.get("filter"), dict):
            try:
                converted = normalise_library_filter(library_legacy_filter(entry))
            except ValueError:
                converted = {}
            entry["filter"] = converted
            changed = True
        for old in ("tags", "logic", "paths"):
            if old in entry:
                entry.pop(old, None)
                changed = True
        out.append(entry)
    if changed:
        data["CUSTOM_LIBRARIES"] = out
