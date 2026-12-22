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
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .config_io import MASK, atomic_write, load_json

from .library_filters import (
    MODES as LIBRARY_MODES,
    create_library as library_create_library,
    find_of as library_find_of,
    legacy_filter as library_legacy_filter,
    mode_of as library_mode_of,
    normalise as normalise_library_filter,
    SORT_FIELDS as LIBRARY_SORT_FIELDS,
)
from .library_paths import normalise as normalise_library_paths  # noqa: F401  (library_paths 的写入口径，别处按需从这里取)
from .media_rules import (
    CLASSIFY_CONTENT_TYPES,
    DEFAULT_CLASSIFY_KEYWORDS,
    DEFAULT_VIDEO_EXTS,
    DOWNLOAD_BACKENDS,
)
from .stashdb.config_fields import (
    validate_proxy as _sdb_validate_proxy,
    validate_quick_tags as _sdb_validate_quick_tags,
    validate_search_links as _sdb_validate_search_links,
    validate_tag_search as _sdb_validate_tag_search,
    validate_url as _sdb_validate_url,
)

# ---------------------------------------------------------------- schema

DEFAULT_PUBLIC_TEST_VIDEO_URL = "https://media.w3.org/2010/05/sintel/trailer.mp4"

# 「已刮」判据可选字段（schema 默认/说明与 _validate_skip_fields 共用一份）
SKIP_SCRAPED_FIELD_CHOICES = ("title", "studio", "performers", "date", "code", "details", "tags")
DEFAULT_SKIP_SCRAPED_FIELDS = SKIP_SCRAPED_FIELD_CHOICES[:3]

# 刮削结果通知的默认模板（HTML）。模板由 scrape/notify.py 渲染：单花括号占位符，
# 整行只含空占位符时该行不显示；用户在「设置 → 通知」里可以整段改写。
# 卡片口径与 stash-webhook-scanner/app/notify/builder.build_scene_card 对齐（must 与
# notify.DEFAULT_TEMPLATE_DONE 逐字一致，verify_scrape_notify 会断言）。
_TG_TEMPLATE_DONE_DEFAULT = """🎬 <b>刮削完成</b>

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

_TG_TEMPLATE_FAILED_DEFAULT = """⚠️ <b>刮削失败</b>
<b>{file_name}</b>
<code>{error}</code>
<code>{path}</code>"""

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
    {"id": "media", "name": "媒体文件规则"},   # 下载归类 / 文件刮削 / 重复检测共用的文件类型规则
    {"id": "connection", "name": "Stash 连接"},   # 内联在「概览」页
    # 设置页只露「演员页全量缓存」两项（其余键在 PAGE_MANAGED_KEYS 里、归「StashDB 浏览」页）
    {"id": "stashdb", "name": "演员全量缓存"},
    {"id": "downloads", "name": "下载管理"},      # 整页由「下载管理」管理（见 docs/95）
    {"id": "scrape", "name": "文件刮削"},          # 源/路由在「文件刮削」页，参数在本组
    {"id": "notify", "name": "通知"},              # 刮削结果 TG 通知（模板/时机/动图），照 amane 按关注点分区
]


@dataclass
class Field:
    key: str
    label: str
    group: str
    type: str = "text"          # 值类型：text|textarea|password|url|int|float|bool|select|tags|json|order
    default: Any = ""
    help: str = ""
    choices: List[Dict[str, str]] = field(default_factory=list)
    restart: bool = False       # 改完要不要重启
    # 该键专属的写入口径（value -> 规范化后的 value，非法抛 ValueError）。
    # 由下方 `bind_field_validators()` 挂载；不进 schema（to_dict 不带）。
    validate: Optional[Any] = None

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
          "把 16:9 截图裁成 2:3 竖版海报时保留哪一侧；日本影片海报的文字多在右侧",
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
    Field("PLAY_TRACK_ACTIVITY", "记录播放进度", "playback", "bool", True,
          "把 Emby 客户端上报的播放进度写回 Stash（续播位 / 累计播放时长 / 播放次数；"
          "语义照 Stash 官方网页播放器：≥98% 清续播位）。关掉=不写，等同旧的空壳接口",
          restart=False),
    Field("PLAY_MINIMUM_PERCENT", "计一次播放的最低播放百分比", "playback", "int", 0,
          "累计实际播放时长达到影片时长的该百分比才计一次播放（对应 Stash 的"
          " minimumPlayPercent，官方默认 0=有实际播放就计一次，每次播放只计一次）",
          restart=False),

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
    Field("CD2_URL", "CloudDrive2 地址（https / 公网）", "stream", "url", "",
          "客户端能访问到的 https 基址（通常就是 CD2 自己的公网域名）：https 请求拿它拼直链，"
          "没配 http 基址时 http 请求也用它；只用于 cd2 模式", restart=False),
    Field("CD2_URL_HTTP", "CloudDrive2 地址（http / 局域网）", "stream", "url", "",
          "可选的 http 基址。Stash 与 CD2 同机时**只填端口**（如 19798）即可，"
          "主机自动取客户端访问本服务用的那个（也可写 http://{host}:19798 或完整地址）；"
          "http 请求优先用它，https 请求不会用它（混合内容）", restart=False),
    Field("STREAM_MIXED_CONTENT", "混合内容处理", "stream", "select", "direct",
          "https 页面拿到自己拼的 http 直链时（没配 https 基址）怎么办："
          "direct=照样交给客户端（App 能播、网页端会被浏览器拦）；proxy=改由服务器转发字节",
          choices=[{"value": "direct", "label": "照样给 http 直链"},
                   {"value": "proxy", "label": "回落服务器转发"}], restart=False),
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
    Field("CARD_PREVIEW_SOUND", "卡片预览出声", "appearance", "bool", True,
          "鼠标悬停与触屏点按预览共用一个声音开关（mp4 才有音轨，WebP 本身没声音）；"
          "浏览器自动播策略拦下时会自动退回静音。在「Emby 网关 → 公共模式 → 卡片预览」里切换，"
          "对外展示时可一键关掉", restart=False),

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

    # ---- media（下载归类 / 文件刮削 / 重复检测共用的媒体文件规则）
    Field("VIDEO_EXTS", "视频扩展名", "media", "tags",
          list(DEFAULT_VIDEO_EXTS),
          "逗号分隔（可不带点、大小写不敏感）；下载归类判断视频文件、文件刮削入队/监控目录/"
          "重复检测共用这一份清单，字幕/封面等非视频后缀按非视频跳过", restart=False),

    # ---- stashdb（整页由「StashDB 浏览」管理；全部键在 PAGE_MANAGED_KEYS）
    # 设计见 docs/90-StashDB本地化.md
    Field("STASHDB_URL", "StashDB 站点", "stashdb", "url", "https://stashdb.org",
          "填站点根地址（不带 /graphql）；换成自建 stash-box 时也填这里", restart=False),
    Field("STASHDB_API_KEY", "API Key", "stashdb", "password", "",
          "在 StashDB 的「我的账号」页生成，填进来即可；站点一律走 ApiKey 请求头认证"
          "（浏览、图片、收藏都用这一把钥匙，不再保存账号密码）", restart=False),
    Field("STASHDB_PROXY", "回源代理", "stashdb", "text", "",
          "如 http://stash.local:7890；留空=直连。主备会自动切换", restart=False),
    Field("STASHDB_PREFER_PROXY", "代理优先", "stashdb", "bool", True,
          "开=代理为主、直连兜底；关=直连为主、代理兜底", restart=False),
    Field("STASHDB_VERIFY_TLS", "校验 TLS", "stashdb", "bool", True, restart=False),
    Field("STASHDB_IMAGE_TTL_DAYS", "图片缓存天数", "stashdb", "int", 30,
          "0=不缓存（每次都回源）", restart=False),
    Field("STASHDB_IMAGE_CACHE_GB", "图片缓存上限(GB)", "stashdb", "int", 10,
          "超过后按最近使用时间删最旧", restart=False),
    Field("STASHDB_WINDOW_TTL_HOURS", "窗口缓存时长(小时)", "stashdb", "int", 24,
          "场景窗口落盘缓存的 TTL；0=不缓存", restart=False),
    Field("STASHDB_WINDOW_CACHE_MB", "窗口缓存上限(MB)", "stashdb", "int", 2000, restart=False),
    Field("STASHDB_PERFORMER_FULL_TTL_HOURS", "演员全量缓存时长(小时)", "stashdb", "int", 24,
          "演员页「一份全量数据排所有排序」的落盘 TTL；0=只用内存（重启即失效）", restart=False),
    Field("STASHDB_PERFORMER_FULL_CACHE_MB", "演员全量缓存上限(MB)", "stashdb", "int", 512,
          "每个演员约 1.7 MB/300 部；超过后按最近写入时间删最旧", restart=False),
    Field("STASHDB_REFRESH_MINUTES", "本地索引刷新(分钟)", "stashdb", "int", 60,
          "标签索引与「在库」场景索引的刷新周期", restart=False),
    Field("STASHDB_LOCAL_MATCH", "本地库比对", "stashdb", "bool", True,
          "读取本地 Stash 的 stash_id，标记「在库」并支持只在库/隐藏已有筛选；"
          "关掉则卡片不显示在库角标", restart=False),
    Field("STASHDB_PLAYER_URL", "本地播放入口", "stashdb", "url", "",
          "「在库」卡片点击跳转的地址；留空用 Stash 地址", restart=False),
    Field("STASHDB_DEFAULT_PER_PAGE", "每页条数", "stashdb", "int", 40,
          "首次进入的每页数量（页面里可改）", restart=False),
    Field("STASHDB_TAG_SEARCH", "标签搜索行为", "stashdb", "json",
          {"cloudFallback": False, "limit": 0},
          "cloudFallback=本地没命中时查 stashdb；limit=下拉结果上限，0=不限制",
          restart=False),
    Field("STASHDB_SEARCH_LINKS", "磁力/全局搜索", "stashdb", "json",
          {"magnetUrl": "", "globalSearchUrl": ""},
          "卡片上「磁力」「全局」按钮的跳转前缀；留空=不显示按钮", restart=False),
    Field("STASHDB_QUICK_TAGS", "快捷标签", "stashdb", "json", [],
          "把某个标签组的全部场景抓到本地，一键进入全量视图："
          "[{key, name(本地标签名), label, syncCron, reconcileCron, schedule, enabled}]"
          "；cron 为 5 字段（分 时 日 月 周），留空=该档不自动。"
          "在「StashDB 浏览 → ⚙ 语料」里管理（设置页不渲染）",
          restart=False),
    Field("STASHDB_QUICK_SCHEDULE", "语料定时抓取", "stashdb", "bool", True,
          "快捷标签语料的定时总开关；关掉后只保留现有语料，不再自动增量/对账"
          "（手动「立即增量 / 全量重抓」仍可用）", restart=False),
    Field("STASHDB_QUICK_SYNC_CRON", "语料增量 cron", "stashdb", "text", "0 */8 * * *",
          "新增语料的默认增量 cron（标准 5 字段：分 时 日 月 周）。到触发点按 UPDATED_AT "
          "倒序扫头部，通常 2–10 秒；例 0 */8 * * * = 每 8 小时，0 3 * * * = 每天 03:00。"
          "与「下载管理」的降级复核同一种口径", restart=False),
    Field("STASHDB_QUICK_RECONCILE_CRON", "语料对账 cron", "stashdb", "text", "0 3 * * *",
          "新增语料的默认全量对账 cron（5 字段）：到触发点整份重抓重写，清掉被移出标签的场景；"
          "例 0 3 * * 0 = 每周日 03:00", restart=False),
    Field("STASHDB_QUICK_DISK_MB", "语料磁盘上限(MB)", "stashdb", "int", 5120,
          "语料目录上限，超了按「最久没同步」整份淘汰；0 = 不限制", restart=False),

    # ---- downloads（整页由「下载管理」管理；全部键在 PAGE_MANAGED_KEYS）
    # 设计见 docs/95-下载管理.md
    Field("DOWNLOADS_ENABLED", "启用下载管理", "downloads", "bool", False,
          "打开后磁力任务会按「115 离线 → PikPak 兜底 → 本地复制 → 115 归档」自动跑；"
          "关掉只停止调度，已在跑的任务保留台账", restart=False),
    Field("CD2_GRPC", "CloudDrive2 地址", "downloads", "text", "127.0.0.1:19798",
          "gRPC 明文端口（CD2 的 19798），不带 http://；同机可用 127.0.0.1", restart=False),
    Field("CD2_TOKEN", "CloudDrive2 令牌", "downloads", "password", "",
          "CD2 网页端「设置 → API 令牌」生成的 Bearer 令牌，离线下载与复制都要它", restart=False),
    Field("DOWNLOAD_115_DIR", "115 离线落点", "downloads", "text", "/115",
          "CD2 视角的路径，如 /115/MoviePilo影视/待刮削；主网盘/兜底投到 115 时的默认落点"
          "（投递路由规则可按任务覆盖）", restart=False),
    Field("DOWNLOAD_PIKPAK_DIR", "PikPak 落点", "downloads", "text", "/三号",
          "PikPak 侧目录（pikpaktui 的路径）；投 PikPak 时的默认落点"
          "（投递路由规则可按任务覆盖）", restart=False),
    Field("DOWNLOAD_PIKPAK_MOUNT", "PikPak 挂载路径（CD2）", "downloads", "text", "/pikpak",
          "CD2 里 PikPak WebDAV 的挂载点；复制到本地盘时按它拼源路径", restart=False),
    Field("DOWNLOAD_LOCAL_DIR", "本地盘目录", "downloads", "text", "",
          "CD2 视角的本地盘路径（/mnt/...）；留空=不复制到本地。只服务 PikPak 成功的任务 —— "
          "115 下好的直接在中转站归入分卷桶，不再复制一份本地", restart=False),
    Field("DOWNLOAD_UPLOAD_DIR", "115 归档目录", "downloads", "text", "",
          "归类关闭时的旧行为：下载完成后复制到这里的 115 目录；留空=不归档。"
          "归类打开时这项不用填", restart=False),
    # ---- 下载后归类（115 落点只是中转站，下完搬进 20-1_个人 / 20-2_工作室 的分卷桶）
    Field("DOWNLOAD_CLASSIFY_ENABLED", "下载后归类", "downloads", "bool", True,
          "下载完成后把条目搬进目标分卷桶（文件名不改）。具体去哪个目录由「完成后移动规则」决定；"
          "没配规则时沿用旧口径：OnlyFans 等关键词命中 → 个人，其余 → 工作室", restart=False),
    Field("DOWNLOAD_CLASSIFY_ROOT", "归类根目录", "downloads", "text", "/115/成人影视/20_欧美AV",
          "CD2 视角路径；移动规则的相对目录挂在它下面，各目录内部再按桶分卷", restart=False),
    Field("DOWNLOAD_CLASSIFY_PERSONAL", "个人子目录", "downloads", "text", "20-1_个人",
          "未配置「完成后移动规则」时的默认个人目录（关键词命中进这里）", restart=False),
    Field("DOWNLOAD_CLASSIFY_STUDIO", "工作室子目录", "downloads", "text", "20-2_工作室",
          "未配置「完成后移动规则」时的默认工作室目录，也是自定义规则全不命中时的兜底", restart=False),
    Field("DOWNLOAD_CLASSIFY_KEYWORDS", "个人关键词", "downloads", "text",
          ",".join(DEFAULT_CLASSIFY_KEYWORDS),
          "未配置「完成后移动规则」时用：逗号分隔、不区分大小写；命中任意一个就归「个人」", restart=False),
    Field("DOWNLOAD_CLASSIFY_CONTENT_TYPE", "归类后刮削类型", "downloads", "select", "auto",
          "下载归档自动登记进文件刮削时用的内容类型：auto=按归类根路径判定"
          "（路径含「日本」→ JAV，否则欧美）；也可以固定成欧美 / JAV",
          choices=[{"value": v, "label": {
              "auto": "自动（按路径含「日本」判 JAV）",
              "western": "固定 欧美",
              "jav": "固定 JAV",
          }.get(v, v)} for v in CLASSIFY_CONTENT_TYPES], restart=False),
    Field("DOWNLOAD_BUCKET_PREFIX", "分卷桶前缀", "downloads", "text", "目录",
          "桶名 = 前缀 + 三位序号（目录001、目录002…），沿用扫描器的分卷习惯", restart=False),
    Field("DOWNLOAD_BUCKET_SIZE", "每桶条目上限", "downloads", "int", 2000,
          "一个桶装到这么多项就开下一个（文件算 1 项，整包目录也算 1 项）", restart=False),
    Field("DOWNLOAD_POLL_SECONDS", "轮询间隔(秒)", "downloads", "int", 30,
          "密集监控期的核对间隔，最小 5 秒", restart=False),
    Field("DOWNLOAD_FALLBACK_MINUTES", "备用网盘兜底等待(分钟)", "downloads", "int", 5,
          "主网盘这么久还没下完（或主网盘报错），就把同一磁力也交给另一个网盘，两边一起盯", restart=False),
    Field("DOWNLOAD_HOT_MINUTES", "密集监控时长(分钟)", "downloads", "int", 60,
          "只对离线下载阶段生效：超过这个时长 115 与 PikPak 都还没下完，就停止密集轮询，"
          "改为按下面的 cron 复核；下载完成后的复制/入库/搬桶/重扫会一直密集监控",
          restart=False),
    Field("DOWNLOAD_CRON", "降级复核 cron", "downloads", "text", "0 */8 * * *",
          "五分钟字段的 cron（分 时 日 月 周）；只有「降级后」的复核与语料同步用它。"
          "如 0 */8 * * * = 每 8 小时整点", restart=False),
    Field("DOWNLOAD_PIKPAK_CLI", "PikPak 命令行", "downloads", "text", "pikpaktui",
          "默认直接调容器里的 pikpaktui；也可写 `docker exec pikpaktui pikpaktui` "
          "转给别的容器（需要挂 docker.sock）", restart=False),
    Field("DOWNLOAD_COPY_CONFLICT", "同名冲突处理", "downloads", "select", "rename",
          "CD2 复制时目标已存在同名文件怎么办",
          choices=[{"value": "rename", "label": "重命名（保留两份）"},
                   {"value": "skip", "label": "跳过（已存在就不动）"},
                   {"value": "overwrite", "label": "覆盖"}], restart=False),
    Field("DOWNLOAD_PIKPAK_RETRY_SECONDS", "PikPak 失败冷却(秒)", "downloads", "int", 600,
          "PikPak 提交失败（如登录失效）后的重试冷却；冷却内不重复提交，期间仍继续盯 115",
          restart=False),
    Field("DOWNLOAD_BUCKET_DIGITS", "分卷桶序号位数", "downloads", "int", 3,
          "桶名 = 前缀 + 定宽序号（默认 3 位：目录001）；可改成 1–6 位", restart=False),
    Field("DOWNLOAD_CLEANUP_STATION", "清理中转站空目录", "downloads", "bool", True,
          "115 会给任务建同名壳目录；搬完归类桶后顺手把空掉的中转目录删掉", restart=False),
    # ---- 下载整体流程规则（后端链路 → 路由 → 完成后移动/复制） ----
    Field("DOWNLOAD_PRIMARY_BACKEND", "主下载网盘", "downloads", "select", "cd2",
          "新任务先投到哪个网盘：cd2=115 离线（经 CloudDrive2，落点「115 离线落点」）；"
          "pikpak=PikPak（经 pikpaktui，落点「PikPak 落点」）。另一个网盘作为兜底/互补",
          choices=[{"value": v, "label": {
              "cd2": "115（CloudDrive2 离线）",
              "pikpak": "PikPak（pikpaktui）",
          }.get(v, v)} for v in DOWNLOAD_BACKENDS], restart=False),
    Field("DOWNLOAD_FALLBACK_ENABLED", "启用备用网盘", "downloads", "bool", True,
          "主网盘超过「PikPak 兜底等待(分钟)」还没下完，或主网盘报错时，把同一磁力也投给另一个网盘，两边一起盯；"
          "关掉后只等主网盘，失败/超时不改投", restart=False),
    Field("DOWNLOAD_ROUTE_RULES", "投递路由规则", "downloads", "json", [],
          "按任务名覆盖「主下载网盘 / 离线落点」，从上往下第一条命中的生效："
          "[{label, keywords:[子串...], regex, backend(留空=沿用全局主网盘|cd2|pikpak), "
          "dir(留空=用该网盘默认落点；绝对路径), enabled}]；"
          "keywords 与 regex 任一命中即命中，两者都不填=匹配所有任务", restart=False),
    Field("DOWNLOAD_CLASSIFY_RULES", "完成后移动规则", "downloads", "json", [],
          "下载完成后条目去哪、怎么搬，从上往下第一条命中的生效（空列表=沿用下面「个人关键词/个人子目录/工作室子目录」的旧两条默认）："
          "[{id(稳定短标识), label, from([cd2|pikpak]，空=任意来源), keywords:[子串...], regex, "
          "dir(相对「归类根目录」；/ 开头=绝对路径), action(move=移动删源|copy=复制留源), enabled}]；"
          "全都不命中时落到「工作室子目录」兜底", restart=False),
    Field("DOWNLOAD_RESCAN_ENABLED", "归桶后重扫合并", "downloads", "bool", True,
          "归档到 115 归类桶后触发 Stash 重扫并做合箱校验；关掉只搬文件、不重扫", restart=False),

    # ---- scrape（文件刮削，docs/96）
    # 源的增删/排序/启停在「文件刮削」页（PAGE_MANAGED_KEYS 里的两个 json 键），
    # 这里只放行为参数；改完即时生效（worker 每轮现读）。
    Field("SCRAPE_ENABLED", "启用文件刮削", "scrape", "bool", True,
          "打开后扫描入库与元数据刮削按队列自动跑；关掉只停 worker，台账保留", restart=False),
    Field("SCRAPE_AUTO_ON_CLASSIFY", "归类完成自动刮削", "scrape", "bool", True,
          "下载管理把文件搬进归类桶后，自动登记到刮削队列", restart=False),
    Field("SCRAPE_JAV_ENABLED", "启用 JAV 刮削", "scrape", "bool", False,
          "JAV 槽位：v1 只有类型判定与路由，打开后仍会跳过（等 JAV 源接入）", restart=False),
    Field("SCRAPE_SCAN_MODE", "扫描生成粒度", "scrape", "select", "full",
          "full = 预览/雪碧图/缩略图/phash 一次生成（慢，但播放端有拖动预览）；"
          "fast = 只算 phash（入库快，暂时没有拖动预览）",
          choices=[{"value": "full", "label": "最全（预览+雪碧图+phash）"},
                   {"value": "fast", "label": "快（只 phash）"}], restart=False),
    Field("SCRAPE_STASH_PREFIX", "Stash 挂载前缀", "scrape", "text", "/netdisk/CloudDrive",
          "CD2 路径 → Stash 路径的挂载前缀；库路径与它拼不起来就扫不到", restart=False),
    Field("SCRAPE_PROXY", "刮削代理", "scrape", "text", "",
          "指纹查库/封面下载走的 http(s) 代理；留空=直连", restart=False),
    Field("SCRAPE_SOURCE_CONCURRENCY", "源并发数", "scrape", "int", 3,
          "同一场景查指纹/拉全量时同时请求几个源（1–5 之间比较稳）", restart=False),
    Field("SCRAPE_SKIP_SCRAPED", "跳过已刮场景", "scrape", "bool", True,
          "场景已有 stash_id 时默认跳过；手动/补刮勾「强制重刮」可覆盖", restart=False),
    Field("SCRAPE_DURATION_CHECK", "多源时长校验", "scrape", "bool", True,
          "命中多个源且时长差 > max(120s, 15%) 时剔除该源（防错指纹）", restart=False),
    Field("SCRAPE_SCAN_TIMEOUT", "扫描等待上限(秒)", "scrape", "int", 1800,
          "单文件扫描任务的等待上限；超时判失败可重试", restart=False),
    Field("SCRAPE_MAX_ATTEMPTS", "失败重试次数", "scrape", "int", 3,
          "网络类失败自动重排队；到达上限后停在失败，等页面手动重试", restart=False),
    Field("SCRAPE_TPDB_TAG_CREATE_NEW", "TPDB 新标签落库", "scrape", "bool", True,
          "关闭后 theporndb 返回的标签只关联本地已存在的（名称/别名命中），不新建", restart=False),
    Field("SCRAPE_TPDB_BIO", "抓取 TPDB 演员简介", "scrape", "bool", True,
          "theporndb 的演员简介不在 stash-box 接口里，只能登录网页抓；"
          "关闭后演员 details 只保留接口给的值（欧美演员通常为空）", restart=False),
    Field("SCRAPE_TPDB_EMAIL", "ThePornDB 账号", "scrape", "text", "",
          "抓演员简介用的 theporndb 登录邮箱；留空=不抓简介（其它刮削不受影响）", restart=False),
    Field("SCRAPE_TPDB_PASSWORD", "ThePornDB 密码", "scrape", "password", "",
          "与上一个配对；只用于登录网页抓简介，不走代理以外的任何地方", restart=False),
    Field("SCRAPE_MIN_SIZE_MB", "最小文件体积(MB)", "scrape", "int", 100,
          "监控目录/手动目录枚举时跳过小于它的文件（预告片、碎片）", restart=False),
    Field("SCRAPE_BACKFILL_LIMIT", "补刮单批上限", "scrape", "int", 200,
          "按目录补刮一次最多入队多少条（可分批多次点）", restart=False),
    Field("SCRAPE_WATCH_DIRS", "监控目录", "scrape", "json", [],
          "在「文件刮削」页编辑：[{path(CD2 视角), content_type, enabled}]", restart=False),
    Field("SCRAPE_WATCH_MINUTES", "监控周期(分钟)", "scrape", "int", 10,
          "多久列一次监控目录、把新文件登记进队列", restart=False),
    Field("SCRAPE_ROUTES", "刮削路由", "scrape", "json", {},
          "内容类型 → 有序源 id；在「文件刮削」页编辑", restart=False),
    Field("SCRAPE_SOURCES", "刮削源", "scrape", "json", [],
          "源定义（endpoint/指纹/启停）；API Key 从 Stash stashBoxes 读", restart=False),

    # ---- scrape：规则（原先写死在代码里的判据，全部可在设置页改）
    Field("SCRAPE_JAV_TAG_NAMES", "判 JAV 的场景标签", "scrape", "tags",
          ["日本影片", "jav", "日本成人视频", "日本av"],
          "场景带这些标签（或它们的别名）就判成 JAV（不区分大小写）", restart=False),
    Field("SCRAPE_WESTERN_TAG_NAMES", "判欧美的场景标签", "scrape", "tags",
          ["欧美制作", "non-jav", "western production", "欧美进口", "西洋片"],
          "场景带这些标签（或别名）就判成欧美", restart=False),
    Field("SCRAPE_JAV_CJK_DETECT", "文件名含中日韩字符判 JAV", "scrape", "bool", True,
          "文件名里出现假名/汉字/韩文就当作 JAV 信号（目录名不参与判定）", restart=False),
    Field("SCRAPE_JAV_FILENAME_PATTERN", "JAV 番号文件名正则", "scrape", "text",
          r"^(?:\[[^\]]{0,20}\]\s*)?(?:[A-Za-z]{2,6}[-_ ]?\d{2,6}|\d{6}[-_]\d{2,3}|FC2[-_ ]?PPV[-_ ]?\d{4,8})\b",
          "文件名开头命中这个正则就判 JAV（例如 MISM-470 / FC2-PPV-1234567）；"
          "保存时会校验正则合法性", restart=False),
    Field("SCRAPE_ADD_REGION_TAG", "写库后补挂类型标签", "scrape", "bool", True,
          "刮削写库时按内容类型额外挂下面那个类型标签（关掉=不挂）", restart=False),
    Field("SCRAPE_ADD_TAG_WESTERN", "欧美类型标签", "scrape", "text", "欧美制作",
          "欧美内容写库时额外挂的 Stash 标签名（按别名解析，没有会新建）", restart=False),
    Field("SCRAPE_ADD_TAG_JAV", "JAV 类型标签", "scrape", "text", "日本影片",
          "JAV 内容写库时额外挂的 Stash 标签名", restart=False),
    Field("SCRAPE_STUDIO_PRIORITY", "工作室归属优先级", "scrape", "tags",
          ["fansdb", "stashdb", "theporndb"],
          "多源工作室名称归一后同一家时，场景挂优先级最高的源；不在清单里的源排在后面按路由顺序",
          restart=False),
    Field("SCRAPE_STUDIO_NAME_PREFIXES", "工作室名要剥掉的前缀", "scrape", "tags",
          ["fansdb", "theporndb", "stashdb", "javstash"],
          "归一工作室名时剥掉 `前缀:`（如 ThePornDB: xxx）；配置里的源 id/域名也会自动参与",
          restart=False),
    Field("SCRAPE_DURATION_TOLERANCE_PERCENT", "时长校验容差(%)", "scrape", "int", 15,
          "多源时长校验：与本地时长相差超过 这个百分比 就剔除该源（防错指纹）", restart=False),
    Field("SCRAPE_DURATION_MIN_DIFF_SEC", "时长校验最小偏差(秒)", "scrape", "int", 120,
          "短片段容差下限：相差不到这么多秒不算不符（默认 120 秒）", restart=False),
    Field("SCRAPE_SKIP_SCRAPED_FIELDS", "判「已刮」的元数据字段", "scrape", "tags",
          list(DEFAULT_SKIP_SCRAPED_FIELDS),
          "场景有 stash_id 时，这些字段至少一个非空才按「已刮过」跳过；"
          f"可选 {' / '.join(SKIP_SCRAPED_FIELD_CHOICES)}", restart=False),
    Field("SCRAPE_POLL_SECONDS", "扫描等待轮询(秒)", "scrape", "int", 3,
          "等待 Stash 扫描/生成任务时的轮询间隔（秒）", restart=False),
    Field("SCRAPE_RETRY_BASE_SEC", "失败重试基础等待(秒)", "scrape", "int", 15,
          "第 N 次失败后等待 基础×N 秒再重排，不超过右边的上限", restart=False),
    Field("SCRAPE_RETRY_MAX_SEC", "失败重试等待上限(秒)", "scrape", "int", 120,
          "重试退避的最长等待（秒）", restart=False),
    Field("SCRAPE_MARKER_TT_TAG_NAME", "tt 标记标签名", "scrape", "text", "[Timestamp]",
          "timestamp.trade 来源的章节标记额外挂的标签名（配合「tt 标记加标签」开关）",
          restart=False),
    Field("SCRAPE_MARKER_TT_TITLE_PREFIX", "tt 标记标题前缀", "scrape", "text", "[TsTrade] ",
          "timestamp.trade 来源的章节标记标题前缀（保留末尾空格；配合对应开关）",
          restart=False),
    Field("SCRAPE_MARKER_TPDB_TAG_NAME", "TPDB 标记标签名", "scrape", "text", "[TPDBMarker]",
          "ThePornDB 来源的章节标记额外挂的标签名（配合对应开关）", restart=False),
    Field("SCRAPE_MARKER_TPDB_TITLE_PREFIX", "TPDB 标记标题前缀", "scrape", "text", "[TPDBMarker] ",
          "ThePornDB 来源的章节标记标题前缀（保留末尾空格；配合对应开关）", restart=False),
    Field("SCRAPE_GALLERY_TITLE_TEMPLATE", "写真 Gallery 标题模板", "scrape", "text", "{name} - {domain}",
          "演员写真图库标题；占位符 {name}=演员名、{domain}=stash-box 域名", restart=False),
    Field("SCRAPE_ED2K_ENABLED", "采集 ed2k 校验码", "scrape", "bool", True,
          "ed2k 要整读一遍文件（慢但只算一次）；关掉后仍采 sha1/md5/oshash/phash", restart=False),
    Field("SCRAPE_DUPLICATE_TEMP_SEGMENTS", "不算规范根的目录段", "scrape", "tags",
          ["下载", "未归类", "待整理", "待分类", "inbox", "tmp", "temp", "incoming",
           "pikpak下载", "pikpak"],
          "重复检测保留评分：路径里出现这些目录段就不算归档规范根（不区分大小写）",
          restart=False),
    Field("SCRAPE_DUPLICATE_COPY_NAME_PATTERN", "重复副本命名正则", "scrape", "text",
          r"(\s*[\(（]\d{1,2}[\)）]|[\s_-]副本|[\s_-]copy(\s\d{1,2})?)$",
          "文件名主干命中它就在保留评分里扣分（(1) / （2） / 副本 / copy）；"
          "保存时会校验正则合法性", restart=False),
    Field("SCRAPE_SPRITE_MIN_FRAMES", "雪碧图最少帧数", "scrape", "int", 2,
          "VTT 时间轴少于这么多帧就判素材缺失（只有 1 帧拖不动）", restart=False),
    Field("SCRAPE_SPRITE_INTERVAL_MIN_MS", "雪碧图帧间隔下限(ms)", "scrape", "int", 7000,
          "首两帧间隔小于它算异常（Stash 默认约 10000ms，留 ±3s 容差）", restart=False),
    Field("SCRAPE_SPRITE_INTERVAL_MAX_MS", "雪碧图帧间隔上限(ms)", "scrape", "int", 13000,
          "首两帧间隔大于它算异常", restart=False),
    # ---- notify（刮削结果 Telegram 通知，docs/96 §12.9）
    # 「开关 / 时机 / 模板内容 / 是否带动图」统一在这一组（照 amane 按关注点分区的做法）；
    # 模板里的单花括号占位符由 scrape/notify.py 渲染，整行占位符都为空时该行自动不显示。
    Field("SCRAPE_TG_ENABLED", "刮削结果通知(TG)", "notify", "bool", False,
          "刮削完成/失败推到 Telegram；token / chat id / 代理填下面三项", restart=False),
    Field("SCRAPE_TG_BOT_TOKEN", "TG Bot Token", "notify", "password", "",
          "BotFather 给的 token；留空=不发送", restart=False),
    Field("SCRAPE_TG_CHAT_ID", "TG Chat ID", "notify", "text", "",
          "私聊是用户 id，群是负数（-100…）", restart=False),
    Field("SCRAPE_TG_PROXY", "TG 代理", "notify", "text", "",
          "留空沿用刮削代理；TG 直连不通时填 http(s) 代理", restart=False),
    Field("SCRAPE_TG_NOTIFY", "通知时机", "notify", "select", "both",
          "成功与失败 / 只发成功 / 只发失败",
          choices=[{"value": "both", "label": "成功与失败"},
                   {"value": "done", "label": "只发成功"},
                   {"value": "failed", "label": "只发失败"}], restart=False),
    Field("SCRAPE_TG_TEMPLATE_DONE", "成功消息模板", "notify", "textarea",
          _TG_TEMPLATE_DONE_DEFAULT,
          "HTML；可用占位符：{title} {code} {code_label} {studio} {studio_label} "
          "{region} {date} {performers} {female_performers} {male_performers} {tags} "
          "{details} {size_gb} {duration_min} {sources} {elapsed} {path} {file_name} "
          "{scene_id} {url}。整行只含空占位符时该行不显示（{code_label}/{studio_label} "
          "不参与空判）；演员/片商/标签带 Stash 链接", restart=False),
    Field("SCRAPE_TG_TEMPLATE_FAILED", "失败消息模板", "notify", "textarea",
          _TG_TEMPLATE_FAILED_DEFAULT,
          "HTML；可用占位符：{file_name} {path} {error} {scene_id} {elapsed} {url}",
          restart=False),
    Field("SCRAPE_TG_ANIMATION", "附带动态预览", "notify", "bool", True,
          "优先发动态图（Stash 预览 mp4，可加封面首帧）；拿不到就退回封面截图，"
          "再退回纯文本", restart=False),
    Field("SCRAPE_TG_ANIMATION_COVER_SECONDS", "动图封面停留(秒)", "notify", "int", 2,
          "把封面截图当成动图首帧（需要 ffmpeg）；0 = 不插首帧，只去掉音轨", restart=False),
    Field("SCRAPE_TG_ANIMATION_MAX_MB", "动图体积上限(MB)", "notify", "int", 20,
          "超过它的预览不发动图，退回静态封面", restart=False),

    # ---- scrape：写库之后的四件附加活（docs/96 §12）
    Field("SCRAPE_MARKERS_ENABLED", "合集与章节", "scrape", "bool", True,
          "写库后从 timestamp.trade / ThePornDB 补场景合集（Group）与章节（标记），"
          "并在有变更时让 Stash 生成章节图预览；关掉只刮元数据", restart=False),
    Field("SCRAPE_MARKER_TT_TAG", "tt 标记加 [Timestamp] 标签", "scrape", "bool", False,
          "timestamp.trade 来源的每个标记额外挂 [Timestamp] 标签", restart=False),
    Field("SCRAPE_MARKER_TT_TITLE", "tt 标记加 [TsTrade] 前缀", "scrape", "bool", True,
          "标题前加 [TsTrade] （与现役 scanner 一致，便于区分来源）", restart=False),
    Field("SCRAPE_MARKER_TPDB_TAG", "TPDB 标记加 [TPDBMarker] 标签", "scrape", "bool", False,
          "ThePornDB 来源的标记额外挂 [TPDBMarker] 标签", restart=False),
    Field("SCRAPE_MARKER_TPDB_TITLE", "TPDB 标记加 [TPDBMarker] 前缀", "scrape", "bool", True,
          "标题前加 [TPDBMarker] 前缀", restart=False),
    Field("SCRAPE_MARKER_GENERATE", "生成章节图预览", "scrape", "bool", True,
          "标记有变更后调 metadataGenerate 生成 标记视频流 / 动图预览 / 截图"
          "（会占 CPU，量大可关）", restart=False),
    Field("SCRAPE_GALLERY_ENABLED", "演员写真同步", "scrape", "bool", True,
          "刮削完成后从 stash-box 拉演员图片，建 Gallery 并关联；"
          "已同步过的演员按 index.json 跳过", restart=False),
    Field("SCRAPE_GALLERY_PATH", "写真图库目录", "scrape", "text", "/mnt/HDD_7.28T_01/图库",
          "必须是 Stash 容器里可见的路径（写进去的图要让 Stash 扫到），"
          "且已挂进 stashtool 容器", restart=False),
    Field("SCRAPE_GALLERY_GENDERS", "写真同步性别", "scrape", "text", "FEMALE,TRANSGENDER_FEMALE",
          "逗号分隔（FEMALE / TRANSGENDER_FEMALE / MALE）；留空=全部", restart=False),
    Field("SCRAPE_CHECKSUM_ENABLED", "采集校验码(含 ed2k)", "scrape", "bool", True,
          "写库后把 oshash/phash/sha1/md5/ed2k 落进校验码库，并拼出 ed2k 链接；"
          "ed2k 要整读一遍云盘文件，慢但只算一次", restart=False),
    Field("SCRAPE_ED2K_MAX_MB", "ed2k 体积上限(MB)", "scrape", "int", 0,
          "超过它的文件跳过 ed2k（0 = 不限）；sha1/md5 照常零成本采集", restart=False),
    Field("SCRAPE_ED2K_TIMEOUT", "ed2k 计算超时(秒)", "scrape", "int", 1200,
          "单文件流式计算 ed2k 的读超时；超时留空不阻塞", restart=False),

    # ---- scrape：重复文件（内容判重 + 清理建议，docs/96 §14）
    Field("SCRAPE_DUPLICATE_MAX_SCENES", "重复检测扫描上限（文件数）", "scrape", "int", 60000,
          "一次最多扫多少个视频文件（全库口径，不再按 stash_id 数量收窄）；超过会被标记截断",
          restart=False),
    Field("SCRAPE_DUPLICATE_EXCLUDE_PATHS", "重复检测排除路径", "scrape", "json", [],
          "路径前缀列表（Stash 视角，例如 /mnt/HDD_1/pt下载）：命中的文件不参与判重，"
          "也不会被建议清理；不影响刮削与库里的其它功能", restart=False),
    Field("SCRAPE_DUPLICATE_DURATION_TOLERANCE_SEC", "判重时长容差(秒)", "scrape", "int", 2,
          "没有 oshash 时按「大小 + 时长」判重，时长差在此范围内算同一文件", restart=False),
    Field("SCRAPE_DUPLICATE_CACHE_MINUTES", "重复检测缓存(分钟)", "scrape", "int", 10,
          "扫描结果缓存多久；点「重新扫描」会强制重算", restart=False),
    Field("SCRAPE_DUPLICATE_VERIFY_115", "重复组用 115 校验码复核", "scrape", "bool", True,
          "对重复组里缺 ed2k/sha1 的文件，从 115（CD2 GetSubFiles）取整文件 sha1 复核并回填；"
          "sha1 不一致说明不是同一份文件，该组不再提示清理", restart=False),
    Field("SCRAPE_DUPLICATE_VERIFY_MAX", "115 校验码查询上限", "scrape", "int", 300,
          "一次扫描最多给多少个缺校验码的成员查 sha1（只查重复组内的文件）", restart=False),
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
        data = load_json(self.path, dict, quarantine=True)
        self._data = data if isinstance(data, dict) else {}
        _migrate_tag_groups(self._data)
        _migrate_custom_libraries(self._data)
        _migrate_quick_schedule(self._data)
        if not self.get("SERVER_ID"):
            self._data["SERVER_ID"] = _uuid()
        if not self.get("ACCESS_TOKEN"):
            self._data["ACCESS_TOKEN"] = _uuid()
        # 文件刮削（docs/96）：首次启动把默认源/路由写进配置，页面才有东西可编辑
        if not self._data.get("SCRAPE_SOURCES") or not isinstance(self._data.get("SCRAPE_SOURCES"), list):
            self._data["SCRAPE_SOURCES"] = _scrape_default_sources()
        if not isinstance(self._data.get("SCRAPE_ROUTES"), dict) or not self._data.get("SCRAPE_ROUTES"):
            self._data["SCRAPE_ROUTES"] = _scrape_default_routes()
        self.save()

    def save(self) -> None:
        atomic_write(self.path, self._data, indent=2, sort_keys=True, backup=True)

    def drop_keys(self, keys) -> None:
        """删掉已废弃的配置键（如旧版的 StashDB 账号/密码/Cookie 字段）。

        只用于迁移：字段已不在 schema 里，`update()` 会以 unknown key 拒绝，
        但旧值还躺在 config.json 中，需要显式清掉（凭据不该继续落盘）。
        """
        changed = [key for key in keys if key in self._data]
        if not changed:
            return
        for key in changed:
            self._data.pop(key, None)
        self.save()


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
                out[fld.key] = MASK
            else:
                out[fld.key] = val
        return out

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """按 schema 校验后落盘，返回 {key: restart_required}。

        全部键先校验进临时表，**任何一键不合法就整批拒绝**（不修改内存里的旧配置）——
        旧实现在循环里直接 `self._data[key] = value`，后面某键报错时前面合法的键
        已经生效（没落盘但进程里已变），下次保存会把半套配置写进 config.json。
        """
        touched: Dict[str, bool] = {}
        errors: List[str] = []
        staged: Dict[str, Any] = {}
        for key, raw in patch.items():
            fld = FIELDS_BY_KEY.get(key)
            if fld is None:
                errors.append(f"unknown key: {key}")
                continue
            try:
                value = _validate(fld, raw)
                if fld.validate is not None:
                    value = fld.validate(value)
                staged[key] = value
                touched[key] = fld.restart
            except ValueError as exc:
                errors.append(f"{key}: {exc}")
        if errors:
            raise ValueError("; ".join(errors))
        self._data.update(staged)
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


# 文件刮削的默认值/校验放在 `stashtool/scrape/config_fields.py`；这里惰性导入，
# 避免 settings → scrape 包（__init__ 会拉 FastAPI 路由）的循环依赖。
def _scrape_default_sources():
    from .scrape.config_fields import defaults_sources
    return defaults_sources()


def _scrape_default_routes():
    from .scrape.config_fields import defaults_routes
    return defaults_routes()


def _scrape_validate_routes(value):
    from .scrape.config_fields import validate_routes
    return validate_routes(value)


def _scrape_validate_sources(value):
    from .scrape.config_fields import validate_sources
    return validate_sources(value)


def _scrape_validate_watch_dirs(value):
    from .scrape.config_fields import validate_watch_dirs
    return validate_watch_dirs(value)


def _validate_regex(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        re.compile(text)
    except re.error as exc:
        raise ValueError(f"不是合法正则：{exc}") from exc
    return text


def _flow_validate_route_rules(value):
    from .downloads.flow_rules import normalize_route_rules
    return normalize_route_rules(value)


def _flow_validate_move_rules(value):
    from .downloads.flow_rules import normalize_move_rules
    return normalize_move_rules(value)


def _validate_video_exts(raw: Any) -> List[str]:
    if isinstance(raw, str):
        raw = re.split(r"[,;，、\s]+", raw)
    if not isinstance(raw, (list, tuple)):
        raise ValueError("expect list or comma string")
    out: List[str] = []
    for item in raw:
        ext = str(item or "").strip().lower().lstrip(".")
        if not ext:
            continue
        if not re.fullmatch(r"[a-z0-9]{1,12}", ext):
            raise ValueError(f"扩展名只能是字母/数字：{item}")
        if ext not in out:
            out.append(ext)
    if not out:
        raise ValueError("至少保留一个视频扩展名")
    return out


def _validate_skip_fields(raw: Any) -> List[str]:
    if isinstance(raw, str):
        raw = re.split(r"[,;，、\s]+", raw)
    if not isinstance(raw, (list, tuple)):
        raise ValueError("expect list or comma string")
    allowed = set(SKIP_SCRAPED_FIELD_CHOICES)
    out: List[str] = []
    for item in raw:
        field = str(item or "").strip().lower()
        if not field:
            continue
        if field not in allowed:
            raise ValueError(f"未知字段 {field}（可选 {'/'.join(SKIP_SCRAPED_FIELD_CHOICES)}）")
        if field not in out:
            out.append(field)
    if not out:
        raise ValueError("至少保留一个字段")
    return out


def _scrape_validate_path_list(value):
    """字符串数组型路径前缀（重复检测排除路径）：去空、去尾斜杠、去重、必须是绝对路径。"""
    if isinstance(value, str):
        raw = [part.strip() for part in value.replace("\n", ",").split(",")]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise ValueError("排除路径必须是数组")
    out: List[str] = []
    for item in raw:
        path = str(item or "").strip().rstrip("/")
        if not path:
            continue
        if not path.startswith("/"):
            raise ValueError(f"排除路径必须是绝对路径（Stash 视角）：{path}")
        if path not in out:
            out.append(path)
    return out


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


def _validate_cron(raw: Any, *, allow_empty: bool = False) -> str:
    """cron 表达式写入口径：空值按 allow_empty 决定，非空必须能被 croniter 解析。"""
    text = " ".join(str(raw or "").split())
    if not text:
        if allow_empty:
            return ""
        raise ValueError("cron 表达式必填（示例 0 */8 * * *）")
    from . import cron as cron_util
    return cron_util.validate(text)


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


# 与 `emby/stream_link.py` 的 HOST_PLACEHOLDER 同一个标记；core 层不反向 import emby
STREAM_HOST_PLACEHOLDER = "{host}"


def _validate_stream_base(key: str, raw: Any) -> str:
    """CD2 基址的唯一写入口径：空值允许，否则必须是带主机的 http(s) 根地址。

    直链的协议与主机都从基址里取（`{基址}/static/http/{主机}/False/<路径>`），
    所以不能带路径、也不能漏协议——写成 `cd2.local:8081` 会让拼出来的直链变成
    相对地址，播放器直接报错。

    两种动态写法（Stash 与 CD2 同机、IP 会变时用）：
    - `{host}:19798` / `http://{host}:19798`：主机取客户端访问本服务用的那个；
    - 只填 `19798`（或 `:19798`）：等价于 `http://{host}:19798`，写盘时归一成这种形式。
    """
    value = str(raw or "").strip().rstrip("/")
    if not value:
        return ""
    port_only = re.match(r"^:?(\d{1,5})$", value)
    if port_only:
        port = int(port_only.group(1))
        if not 1 <= port <= 65535:
            raise ValueError("端口要在 1-65535 之间")
        value = f"http://{STREAM_HOST_PLACEHOLDER}:{port}"
    from urllib.parse import urlparse
    parsed = urlparse(value.replace(STREAM_HOST_PLACEHOLDER, "placeholder.invalid"))
    if parsed.scheme not in ("http", "https"):
        raise ValueError("必须以 http:// 或 https:// 开头（直链的协议取自这里）")
    if not parsed.netloc:
        raise ValueError("缺少主机名")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("只填到端口为止，不要带路径或查询串")
    if parsed.scheme == "https" and key == "CD2_URL_HTTP":
        raise ValueError("这是 http 基址，https 地址请填到「公网」那一栏")
    return value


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


def _migrate_quick_schedule(data: Dict[str, Any]) -> None:
    """语料定时：旧的「小时周期 + 全局 STASHDB_QUICK_CRON 闸门」→ 每档 cron（一次性、幂等）。

    - 全局 `STASHDB_QUICK_CRON` / `STASHDB_QUICK_SYNC_HOURS` / `STASHDB_QUICK_RECONCILE_HOURS`
      换算成 `STASHDB_QUICK_SYNC_CRON` / `STASHDB_QUICK_RECONCILE_CRON`，旧键删掉；
    - `STASHDB_QUICK_TAGS` 每条里的 `syncHours` / `reconcileHours` 换成 `syncCron` / `reconcileCron`
      （已是 cron 的条目不动）。
    """
    from .cron import hours_to_cron
    legacy_gate = str(data.get("STASHDB_QUICK_CRON") or "").strip()
    if "STASHDB_QUICK_SYNC_CRON" not in data:
        if legacy_gate:
            data["STASHDB_QUICK_SYNC_CRON"] = legacy_gate
        elif data.get("STASHDB_QUICK_SYNC_HOURS") not in (None, ""):
            data["STASHDB_QUICK_SYNC_CRON"] = hours_to_cron(data.get("STASHDB_QUICK_SYNC_HOURS"))
    if "STASHDB_QUICK_RECONCILE_CRON" not in data:
        if data.get("STASHDB_QUICK_RECONCILE_HOURS") not in (None, ""):
            data["STASHDB_QUICK_RECONCILE_CRON"] = hours_to_cron(
                data.get("STASHDB_QUICK_RECONCILE_HOURS"))
    for old_key in ("STASHDB_QUICK_CRON", "STASHDB_QUICK_SYNC_HOURS",
                    "STASHDB_QUICK_RECONCILE_HOURS"):
        data.pop(old_key, None)
    entries = data.get("STASHDB_QUICK_TAGS")
    if not isinstance(entries, list):
        return
    for item in entries:
        if not isinstance(item, dict):
            continue
        if "syncCron" not in item:
            if item.get("syncHours") not in (None, ""):
                item["syncCron"] = hours_to_cron(item.get("syncHours"))
        if "reconcileCron" not in item:
            if item.get("reconcileHours") not in (None, ""):
                item["reconcileCron"] = hours_to_cron(item.get("reconcileHours"))
        item.pop("syncHours", None)
        item.pop("reconcileHours", None)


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
    mapping: Dict[str, str] = {}
    ordered_names = sorted(names)
    for name in ordered_names:
        existing = next((lib for lib in libs
                         if str(lib.get("name") or "").casefold() == name.casefold()
                         and lib.get("id")), None)
        if existing:
            mapping[name] = str(existing["id"])
            continue
        entry = library_create_library(
            {"name": name, "tags": [name], "logic": "any", "paths": []}, libs)
        libs.append(entry)
        mapping[name] = str(entry["id"])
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


# ---------------------------------------------------------------- 字段校验器

def _validate_bucket_digits(value: Any) -> Any:
    if not 1 <= int(value) <= 6:
        raise ValueError("分卷桶序号位数须在 1–6 之间")
    return value


def _validate_non_negative(value: Any) -> Any:
    if int(value) < 0:
        raise ValueError("不能为负数")
    return value


def _validate_duration_tolerance(value: Any) -> Any:
    if not 0 <= int(value) <= 100:
        raise ValueError("时长校验容差须在 0–100 之间")
    return value


def _validate_cd2_url(value: Any) -> Any:
    return _validate_stream_base("CD2_URL", value)


def _validate_cd2_url_http(value: Any) -> Any:
    return _validate_stream_base("CD2_URL_HTTP", value)


def _validate_player_url(value: Any) -> Any:
    return _sdb_validate_url(value, allow_empty=True)


# 写入口径表：键 → 专属校验函数（value -> value，非法抛 ValueError）。
# update() 不再按 key 分支；新增键要有专属规则时，在这里（或直接给 Field 传
# validate=）挂上即可。PornoLab 等发布版会整块删掉的键用 .get() 容错跳过。
_FIELD_VALIDATORS: Dict[str, Any] = {
    "CUSTOM_LIBRARIES": _validate_custom_libraries,
    "EMBY_CLIENT_PROFILES": _validate_client_profiles,
    "COVER_SUBTITLES": _validate_cover_subtitles,
    "PUBLIC_BAN_TAGS": _validate_tag_names,
    "STREAM_PATH_MAP": _validate_stream_path_map,
    "CD2_URL": _validate_cd2_url,
    "CD2_URL_HTTP": _validate_cd2_url_http,
    "STASHDB_URL": _sdb_validate_url,
    "STASHDB_PLAYER_URL": _validate_player_url,
    "STASHDB_PORNOLAB_BASE": _sdb_validate_url,
    "STASHDB_PORNOLAB_PROXY": _sdb_validate_proxy,
    "STASHDB_PROXY": _sdb_validate_proxy,
    "STASHDB_TAG_SEARCH": _sdb_validate_tag_search,
    "STASHDB_SEARCH_LINKS": _sdb_validate_search_links,
    "STASHDB_QUICK_TAGS": _sdb_validate_quick_tags,
    "DOWNLOAD_CRON": _validate_cron,
    "STASHDB_QUICK_SYNC_CRON": _validate_cron,
    "STASHDB_QUICK_RECONCILE_CRON": _validate_cron,
    "SCRAPE_ROUTES": _scrape_validate_routes,
    "SCRAPE_SOURCES": _scrape_validate_sources,
    "SCRAPE_WATCH_DIRS": _scrape_validate_watch_dirs,
    "SCRAPE_DUPLICATE_EXCLUDE_PATHS": _scrape_validate_path_list,
    "VIDEO_EXTS": _validate_video_exts,
    "DOWNLOAD_ROUTE_RULES": _flow_validate_route_rules,
    "DOWNLOAD_CLASSIFY_RULES": _flow_validate_move_rules,
    "SCRAPE_JAV_FILENAME_PATTERN": _validate_regex,
    "SCRAPE_DUPLICATE_COPY_NAME_PATTERN": _validate_regex,
    "SCRAPE_SKIP_SCRAPED_FIELDS": _validate_skip_fields,
    "DOWNLOAD_BUCKET_DIGITS": _validate_bucket_digits,
    "DOWNLOAD_PIKPAK_RETRY_SECONDS": _validate_non_negative,
    "SCRAPE_POLL_SECONDS": _validate_non_negative,
    "SCRAPE_RETRY_BASE_SEC": _validate_non_negative,
    "SCRAPE_RETRY_MAX_SEC": _validate_non_negative,
    "SCRAPE_SPRITE_MIN_FRAMES": _validate_non_negative,
    "SCRAPE_SPRITE_INTERVAL_MIN_MS": _validate_non_negative,
    "SCRAPE_SPRITE_INTERVAL_MAX_MS": _validate_non_negative,
    "SCRAPE_DURATION_MIN_DIFF_SEC": _validate_non_negative,
    "SCRAPE_DURATION_TOLERANCE_PERCENT": _validate_duration_tolerance,
    "SCRAPE_PROXY": _sdb_validate_proxy,
    "SCRAPE_TG_PROXY": _sdb_validate_proxy,
}


def bind_field_validators() -> None:
    """把 `_FIELD_VALIDATORS` 挂到各 Field 上（幂等；缺键=该键不出现在本构建里）。"""
    for key, fn in _FIELD_VALIDATORS.items():
        fld = FIELDS_BY_KEY.get(key)
        if fld is not None:
            fld.validate = fn


bind_field_validators()
