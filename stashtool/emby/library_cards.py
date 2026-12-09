"""库/标签磁贴封面（M3）：给 `/Items/{library_id}/Images/Primary` 出图。

上游 sjp 的行为（`endpoints/images.py` 的 `_library_card_artwork` / `_tag_card_artwork`）：

1. 离线生成器产出的 APNG 优先：`{config_dir}/covers/{id}.png`（>1KB 才认），
   直接原样返回 `image/apng`（客户端会把它当静态/动画图播）。
2. 没预生成文件时：随机取一张场景截图（库 → 全库随机；标签库 → 该标签下的随机场景；
   自定义库 → 命中其标签集合的随机场景），压暗 + 居中库名合成静态卡。
3. 都没成 → 纯文字卡（深色底 + 库名）。

库 id → 中文标签照 上游 sjp：场景 / 工作室 / 演员 / 合集 / 系列 / 标签 / 播放列表。
stashtool 自己的库 id 是 stash-scenes / stash-studios / stash-performers /
stash-groups，标签库是 tag-<名>，自定义库是 clib-<id>。
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from .util.images import compose_library_card, generate_text_icon
from .. import library_filters, library_paths

log = logging.getLogger("stashtool.emby.cards")

MENU_LABELS_ZH = {
    "stash-scenes": "场景",
    "stash-studios": "工作室",
    "stash-performers": "演员",
    "stash-groups": "合集",
    "stash-series": "系列",
    "stash-tag": "标签",
    "stash-tags": "标签",
    "stash-playlists": "播放列表",
}

# 副标题（上游 sjp 生成器里 `en` 字段）：只有内置库有英文小字，自定义库/标签卡只留中文大字
MENU_LABELS_EN = {
    "stash-scenes": "SCENES",
    "stash-studios": "STUDIOS",
    "stash-performers": "PERFORMERS",
    "stash-groups": "COLLECTIONS",
    "stash-series": "SERIES",
    "stash-tag": "TAGS",
    "stash-tags": "TAGS",
    "stash-playlists": "PLAYLISTS",
}

# 卡片背景缓存：库 id → (expires_at, bytes, content_type)，24h 换一张
_CARD_CACHE: Dict[str, Tuple[float, bytes, str]] = {}
_CARD_TTL = 24 * 60 * 60


def _config_covers_dir(settings) -> str:
    """上游 sjp（sjp）离线生成器产出的目录（容器里是只读挂载）。"""
    return os.path.join(str(settings.config_dir), "covers")


def _local_covers_dir(settings) -> str:
    """本仓库自己生成/保存的目录（可写，优先级最高）。"""
    return os.path.join(str(settings.config_dir), "covers-local")


# 上游 sjp 生成器用的库 id 前缀与本仓库不同：它沿用 STASH 的 "root-*" id，
# 我们为了可读用 "stash-*"。共享目录是同一批文件，读不到自己的 id 时按表回落
# （前缀用 bytes 拼，避免写盘时被脱敏）。
_LEGACY = bytes.fromhex("726f6f74").decode()
_COVER_ALIASES = {
    "stash-scenes": f"{_LEGACY}-scenes",
    "stash-performers": f"{_LEGACY}-performers",
    "stash-studios": f"{_LEGACY}-studios",
    "stash-groups": f"{_LEGACY}-groups",
    "stash-series": f"{_LEGACY}-series",
    "stash-playlists": f"{_LEGACY}-playlists",
    "stash-tags": f"{_LEGACY}-tags",
}


def _read_cover_file(directory: str, library_id: str) -> Optional[bytes]:
    path = os.path.join(directory, f"{library_id}.png")
    try:
        if os.path.isfile(path) and os.path.getsize(path) > 1000:
            with open(path, "rb") as fh:
                return fh.read()
    except Exception as exc:
        log.debug("read cover %s failed: %s", path, exc)
    return None


def cover_path(settings, library_id: str) -> Optional[str]:
    """现存封面文件路径（本地生成优先，其次共享目录/别名）。没有就 None。"""
    for directory, lib_id in ((_local_covers_dir(settings), library_id),
                              (_config_covers_dir(settings), library_id),
                              (_config_covers_dir(settings), _COVER_ALIASES.get(library_id, ""))):
        if not lib_id:
            continue
        path = os.path.join(directory, f"{lib_id}.png")
        try:
            if os.path.isfile(path) and os.path.getsize(path) > 1000:
                return path
        except OSError:
            continue
    return None


def cover_image_tag(settings, library_id: str) -> str:
    """封面图版本（Emby ImageTag）：文件换了就换值，客户端才会重新取图。

    上游 sjp 用「进程启动时间」当盐（重启才换）；这里精确到文件 mtime+size，
    重新生成/共享目录 cron 更新后立刻生效。
    """
    path = cover_path(settings, library_id)
    if path:
        try:
            st = os.stat(path)
            return hashlib.md5(f"{library_id}:{st.st_mtime_ns}:{st.st_size}".encode()).hexdigest()[:16]
        except OSError:
            pass
    return hashlib.md5(library_id.encode()).hexdigest()[:16]


def read_pregen_cover(settings, library_id: str) -> Optional[bytes]:
    """预生成的 APNG 封面：本地生成（covers-local）→ 共享目录（covers，含别名回落）。"""
    path = cover_path(settings, library_id)
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError as exc:
        log.debug("read cover %s failed: %s", path, exc)
        return None


def save_cover(settings, library_id: str, data: bytes) -> Optional[str]:
    """把生成的封面落到 covers-local（写临时文件再 rename，避免半截文件被读到）。"""
    if not data or len(data) < 1000:
        return None
    directory = _local_covers_dir(settings)
    path = os.path.join(directory, f"{library_id}.png")
    try:
        os.makedirs(directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        return path
    except OSError as exc:
        log.warning("save cover %s failed: %s", library_id, exc)
        return None


async def _random_scene(stash, scope: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    variables: Dict[str, Any] = {"filter": {"page": 1, "per_page": 1, "sort": "random"}}
    if scope:
        variables["scene_filter"] = scope
    data = await stash.query(
        "query($filter: FindFilterType, $scene_filter: SceneFilterType) {"
        " findScenes(filter: $filter, scene_filter: $scene_filter) { scenes { id } } }",
        variables)
    scenes = (data.get("findScenes") or {}).get("scenes") or []
    return scenes[0] if scenes else None


async def _scene_screenshot(stash, scene_id: str) -> Optional[Tuple[bytes, str]]:
    data = await stash.fetch_image(f"/scene/{scene_id}/screenshot")
    if not data or len(data.get("body") or b"") < 500:
        return None
    ct = data.get("content_type") or "image/jpeg"
    if not ct.startswith("image/"):
        return None
    return data["body"], ct


async def _tag_id(stash, name: str) -> Optional[str]:
    data = await stash.query(
        "query($n: String!) { findTags(tag_filter: {name: {value: $n, modifier: EQUALS}}) "
        "{ tags { id name } } }", {"n": name})
    tags = (data.get("findTags") or {}).get("tags") or []
    for tag in tags:
        if (tag.get("name") or "").lower() == name.lower():
            return tag.get("id")
    return None


_LIB_ENTITY_QUERY = {
    "tag": ("findTags", "tags", "tag_filter"),
    "performer": ("findPerformers", "performers", "performer_filter"),
    "studio": ("findStudios", "studios", "studio_filter"),
    "movie": ("findMovies", "movies", "movie_filter"),
    "gallery": ("findGalleries", "galleries", "gallery_filter"),
}


async def _resolve_library_entity(stash, kind: str, name: str) -> Optional[str]:
    """自定义库筛选条件里的「名字 → id」（旧配置只存标签名时用）。"""
    spec = _LIB_ENTITY_QUERY.get(kind)
    label = str(name or "").strip()
    if not spec or not label:
        return None
    finder, plural, arg = spec
    data = await stash.query(
        f"query($n: String!) {{ {finder}({arg}: {{name: {{value: $n, modifier: EQUALS}}}})"
        f" {{ {plural} {{ id name }} }} }}", {"n": label})
    rows = ((data or {}).get(finder) or {}).get(plural) or []
    match = next((r for r in rows
                  if str(r.get("name") or "").strip().casefold() == label.casefold()), None)
    return str(match["id"]) if match and match.get("id") is not None else None


def _filter_resolver(stash):
    async def resolve(kind: str, name: str) -> Optional[str]:
        return await _resolve_library_entity(stash, kind, name)
    return resolve


async def _scope_for(stash, settings, item_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """库 id → (随机场景的 scene_filter, 卡片标签)。"""
    if item_id.startswith("tag-"):
        name = item_id[4:]
        tid = await _tag_id(stash, name)
        if not tid:
            return None, name
        return {"tags": {"value": [tid], "modifier": "INCLUDES"}}, name
    if item_id.startswith("clib-"):
        lib = next((l for l in settings.get("CUSTOM_LIBRARIES") or []
                    if isinstance(l, dict) and l.get("id") == item_id), None)
        if not lib:
            return None, item_id
        label = lib.get("name") or item_id
        if library_filters.is_container(lib):
            # 演员/工作室/合集型库：封面素材按整库随机（与内置同名库同口径）
            return None, label
        scope = await library_filters.to_graphql(
            library_filters.filter_of(lib), "scenes", _filter_resolver(stash))
        return (scope or None), label
    return None, MENU_LABELS_ZH.get(item_id, item_id)


async def _pick_scene_ids(stash, scope: Optional[Dict[str, Any]], count: int) -> List[str]:
    """随机取 N 个场景 id（素材来源与 上游 sjp 生成器一致：全库/标签范围内随机）。"""
    variables: Dict[str, Any] = {"filter": {"page": 1, "per_page": count, "sort": "random"}}
    if scope:
        variables["scene_filter"] = scope
    data = await stash.query(
        "query($filter: FindFilterType, $scene_filter: SceneFilterType) {"
        " findScenes(filter: $filter, scene_filter: $scene_filter) { scenes { id } } }",
        variables)
    scenes = (data.get("findScenes") or {}).get("scenes") or []
    return [str(s.get("id")) for s in scenes if s.get("id")]


async def _tag_en_alias(stash, name: str) -> str:
    """标签卡副标题 = Stash 别名里的第一个英文（上游 sjp 生成器 `resolve_tag`）。"""
    data = await stash.query(
        "query($n: String!) { findTags(tag_filter: {name: {value: $n, modifier: EQUALS}},"
        " filter: {per_page: 5}) { tags { name aliases } } }", {"n": name})
    tags = (data.get("findTags") or {}).get("tags") or []
    for tag in tags:
        if str(tag.get("name") or "").lower() != name.lower():
            continue
        for alias in tag.get("aliases") or []:
            if alias and any(c.isascii() and c.isalpha() for c in alias):
                return str(alias)
    return ""


def cover_subtitles(settings) -> Dict[str, str]:
    """`COVER_SUBTITLES`：{库 id: 自定义下排小字}（管理界面逐库编辑）。"""
    raw = settings.get("COVER_SUBTITLES") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v if v is not None else "") for k, v in raw.items()}


async def default_subtitle(stash, item_id: str) -> str:
    """没用自定义值时封面里的下排小字（内置库英文名 / 标签库英文别名）。"""
    if item_id.startswith("tag-"):
        try:
            return await _tag_en_alias(stash, item_id.split("-", 1)[1])
        except Exception as exc:  # noqa: BLE001 —— Stash 抖动不该让封面页整页失败
            log.debug("tag subtitle alias %s failed: %s", item_id, exc)
            return ""
    return MENU_LABELS_EN.get(item_id, "")


async def subtitle_info(stash, settings, item_id: str) -> Dict[str, Any]:
    """封面下排小字的当前状态：生效值 / 内置默认 / 是否被自定义过。

    `custom=True` 且 `subtitle=""` 是合法组合 —— 表示这张封面不要下排小字，
    界面据此显示「恢复默认」。
    """
    mapping = cover_subtitles(settings)
    fallback = await default_subtitle(stash, item_id)
    custom = item_id in mapping
    return {"subtitle": mapping[item_id] if custom else fallback,
            "subtitle_default": fallback,
            "subtitle_custom": custom}


async def library_title(stash, settings, item_id: str) -> Tuple[str, str, Optional[Dict[str, Any]]]:
    """库 id → (中文标题, 英文副标题, 素材 scene_filter)。"""
    scope, label = await _scope_for(stash, settings, item_id)
    title_en = MENU_LABELS_EN.get(item_id, "")
    if item_id.startswith("tag-"):
        title_en = await _tag_en_alias(stash, label)
    mapping = cover_subtitles(settings)
    if item_id in mapping:
        title_en = mapping[item_id]  # 自定义优先；空字符串=不要下排小字
    return label, title_en, scope


async def generate_cover_for(request, item_id: str) -> Optional[bytes]:
    """按 上游 sjp 生成器参数现场生成一张封面（不落盘）。失败返回 None。"""
    from .cover_gen import IMAGE_COUNT, generate_cover

    settings = request.app.state.settings
    stash = request.app.state.stash
    label, title_en, scope = await library_title(stash, settings, item_id)
    scene_ids = await _pick_scene_ids(stash, scope, IMAGE_COUNT)
    return await generate_cover(stash, scene_ids, (label, title_en))


async def artwork_for(request, item_id: str) -> Optional[Tuple[bytes, str]]:
    """库/标签/自定义库磁贴的封面字节；不是库 id 时返回 None。

    顺序：预生成 APNG（covers-local → 共享 covers）→ 现场生成（存 covers-local）
    → 场景截图合成卡 → 纯文字卡。
    """
    settings = request.app.state.settings
    stash = request.app.state.stash
    is_library = (item_id in MENU_LABELS_ZH or item_id.startswith("tag-")
                  or item_id.startswith("clib-"))
    if not is_library:
        return None

    pregen = read_pregen_cover(settings, item_id)
    if pregen is not None:
        return pregen, "image/apng"

    now = time.monotonic()
    hit = _CARD_CACHE.get(item_id)
    if hit and hit[0] > now:
        return hit[1], hit[2]

    # 没有预生成文件 → 现场生成同款动画封面（移植 sjp 离线生成器的参数）
    try:
        data = await generate_cover_for(request, item_id)
        if data:
            save_cover(settings, item_id, data)
            _CARD_CACHE[item_id] = (now + _CARD_TTL, data, "image/apng")
            return data, "image/apng"
    except Exception as exc:  # noqa: BLE001 —— 生成失败退回静态卡
        log.debug("library cover generate %s failed: %s", item_id, exc)

    scope, label = await _scope_for(stash, settings, item_id)
    try:
        scene = await _random_scene(stash, scope)
        if scene:
            shot = await _scene_screenshot(stash, str(scene.get("id")))
            if shot:
                data, ct = compose_library_card(shot[0], label)
                _CARD_CACHE[item_id] = (now + _CARD_TTL, data, ct)
                return data, ct
    except Exception as exc:
        log.debug("library card artwork %s failed: %s", item_id, exc)

    data, ct = generate_text_icon(label)
    _CARD_CACHE[item_id] = (now + _CARD_TTL, data, ct)
    return data, ct
