"""Scene-to-Jellyfin-Item mapping.

Takes a Stash scene GraphQL object and produces the flat Jellyfin Item
dict that every list/detail endpoint returns. Reads SERVER_ID and
FAVORITE_TAG from stash_jellyfin_proxy.runtime.

This is the central mapper — any change to its output shape will be
caught by the characterization suite against real Stash data. Keep
logic changes minimal unless the characterization baseline has been
rebuilt with expected-diff annotations.
"""
import hashlib
import os
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .. import media_source as media_source_builder
from .. import runtime
from .genre import compute_genres
from ..util.series import parse_episode
from ..util.sort import sort_name_for


def is_series_scene(scene: Dict[str, Any]) -> bool:
    """A scene is a Series Episode if its studio (or any ancestor studio)
    is tagged with runtime.SERIES_TAG. Per audit §3.5 consistency rule:
    SERIES-tagged studio → Episode type in every context."""
    if not runtime.SERIES_TAG:
        return False
    tag_name = runtime.SERIES_TAG
    studio = scene.get("studio") or {}
    # Walk the studio chain: studio itself, then parent_studio recursively.
    while studio:
        for t in studio.get("tags") or []:
            if (t.get("name") or "").lower() == tag_name.lower():
                return True
        studio = studio.get("parent_studio")
    return False


def is_scene_favorite(scene: Dict[str, Any]) -> bool:
    """Check if a scene has the configured favorite tag.

    Compare case-insensitively to mirror get_or_create_tag's case-insensitive
    lookup: config FAVORITE_TAG="FAVORITE" must still match an existing
    Stash tag named "Favorite", otherwise toggles write but reads return
    IsFavorite=False forever (issue #17)."""
    if not runtime.FAVORITE_TAG:
        return False
    target = runtime.FAVORITE_TAG.strip().lower()
    return any((t.get("name") or "").strip().lower() == target for t in scene.get("tags", []))


def is_group_favorite(group: Dict[str, Any]) -> bool:
    """Check if a group has the configured favorite tag. Case-insensitive
    for the same reason as is_scene_favorite."""
    if not runtime.FAVORITE_TAG:
        return False
    target = runtime.FAVORITE_TAG.strip().lower()
    return any((t.get("name") or "").strip().lower() == target for t in group.get("tags", []))


_GENRE_UNSET = object()


def _normalize_birthdate(bd) -> str:
    """Stash allows partial birthdates ('2008' year only, '2008-06' year-month).

    Normalize to a full YYYY-MM-DD so date parsing never fails; pass
    anything else through unchanged.
    """
    if not bd:
        return bd
    bd = str(bd).strip()
    if len(bd) == 4 and bd.isdigit():
        return f"{bd}-01-01"
    if len(bd) == 7 and bd[:4].isdigit() and bd[4] == "-":
        return f"{bd}-01"
    return bd


def _age_at_scene(birthdate, scene_date):
    """Age (full years) of a performer at the scene's date.

    Mirrors the JS reference (stashdb-enhanced-waterfall
    calculateAgeAtScene): subtract one year if the birthday hasn't
    occurred yet in the scene year. Returns None when data is missing.
    """
    if not birthdate or not scene_date:
        return None
    try:
        b = datetime.strptime(_normalize_birthdate(birthdate)[:10], "%Y-%m-%d")
        s = datetime.strptime(scene_date[:10], "%Y-%m-%d")
        age = s.year - b.year
        if (s.month, s.day) < (b.month, b.day):
            age -= 1
        return age
    except (ValueError, TypeError):
        return None


def _host_of(url: str) -> str:
    """Domain-ish label for an external link button (e.g. 'stashdb.org')."""
    try:
        netloc = urllib.parse.urlparse(url).netloc
        return netloc or url
    except Exception:
        return url


# Known external sites from the "externalLinksEnhanced" Stash plugin
# (QxxxGit/stash-plugins, default definitions + custom.json): URLs
# matching these get a higher weight and sort BEFORE unknown URLs (but
# still after the local Stash and stash-box links). Order mirrors the
# plugin's definition order. Default match pattern is
# `https?://(?:www\.)?{addr}/`; entries with an explicit regex use it.
_KNOWN_EXTERNAL_SITES: List[Dict[str, Any]] = [
    # 特殊站点（用户指定提权，排在已知组最前；仍在本地 Stash + stash_ids 之后）。
    # 官方名称/大小写已核实：JavBus（J+B 大写）、JavDB（Jav+DB）、
    # 素人女優 wiki / AV男優まとめ（日文原名）。
    {"name": "JavBus", "addresses": ["javbus.com"]},
    {"name": "JavDB", "addresses": ["javdb.com"]},
    {"name": "素人女優 wiki", "addresses": ["shiroutowiki.work"]},
    {"name": "AV男優まとめ", "addresses": ["avdanyuwiki.com"]},
    # externalLinksEnhanced 默认定义 + custom.json，顺序保持插件原样
    {"name": "Facebook", "addresses": ["facebook.com"]},
    {"name": "IMDB", "addresses": ["imdb.com"]},
    {"name": "Instagram", "addresses": ["instagram.com"]},
    {"name": "Patreon", "addresses": ["patreon.com"]},
    {"name": "Reddit", "addresses": ["reddit.com"]},
    {"name": "Telegram", "addresses": ["telegram.com", "t.me"]},
    {"name": "TikTok", "addresses": ["tiktok.com"]},
    {"name": "Tumblr", "addresses": ["tumblr.com"], "regex": r"^https?://(.+)tumblr\.com/"},
    {"name": "Twitch", "addresses": ["twitch.tv"]},
    {"name": "Twitter", "addresses": ["twitter.com", "x.com"]},
    {"name": "VK", "addresses": ["vk.com"]},
    {"name": "Wordpress", "addresses": ["wordpress.com"], "regex": r"^https?://(.+)wordpress\.com/"},
    {"name": "YouTube", "addresses": ["youtube.com"]},
    {"name": "Bluesky", "addresses": ["bsky.app"], "regex": r"^https?://(?:www\.)?bsky\.app/profile/(.*?)/"},
    {"name": "OnlyFans", "addresses": ["onlyfans.com"]},
]


def _known_site_index(url: str) -> Optional[int]:
    """Definition index in _KNOWN_EXTERNAL_SITES if url matches, else None."""
    for i, site in enumerate(_KNOWN_EXTERNAL_SITES):
        regex = site.get("regex")
        if regex:
            if re.search(regex, url):
                return i
        else:
            for addr in site["addresses"]:
                if re.match(rf"https?://(?:www\.)?{re.escape(addr)}/", url):
                    return i
    return None


# 外部播放入口：用户明确不要（4XVR 那条已删）。ExternalUrls 只留 Stash 本地链接 +
# stash-box 外链 + 自由 URL，见 build_external_urls。
def build_external_urls(
    kind: str,
    numeric_id: str,
    stash_ids: list = None,
    urls: list = None,
) -> List[Dict[str, str]]:
    """ExternalUrls for Jellyfin detail pages.

    Order (user spec): local Stash UI link first, then one link per
    stash-box id (endpoint minus '/graphql' + /{kind}s/{stash_id}, which
    covers stashdb.org / theporndb.net / a local stash-box), then any
    remaining free-form URLs sorted by URL. Deduplicated.
    """
    stash_base = (getattr(runtime, "STASH_URL", "") or "").rstrip("/")
    if not stash_base:
        stash_base = "http://stash.local:9999"
    out: List[Dict[str, str]] = []
    seen = set()

    local = f"{stash_base}/{kind}s/{numeric_id}"
    out.append({"Name": "本地 Stash", "Url": local})
    seen.add(local)

    for entry in stash_ids or []:
        if not isinstance(entry, dict):
            continue
        sid = (entry.get("stash_id") or "").strip()
        if not sid:
            continue
        endpoint = (entry.get("endpoint") or "").strip()
        base = endpoint.replace("/graphql", "").rstrip("/") if endpoint else "https://stashdb.org"
        u = f"{base}/{kind}s/{sid}"
        if u in seen:
            continue
        out.append({"Name": _host_of(u), "Url": u})
        seen.add(u)

    # Remaining free-form URLs: known sites (per externalLinksEnhanced
    # definitions) first in definition order, then unknown URLs sorted
    # by URL.
    known: List[tuple] = []
    unknown: List[str] = []
    for u in {x.strip() for x in (urls or []) if x and x.strip()}:
        if u in seen:
            continue
        idx = _known_site_index(u)
        if idx is not None:
            known.append((idx, u))
        else:
            unknown.append(u)
    for idx, u in sorted(known):
        out.append({"Name": _KNOWN_EXTERNAL_SITES[idx]["name"], "Url": u})
        seen.add(u)
    for u in sorted(unknown):
        out.append({"Name": _host_of(u), "Url": u})
        seen.add(u)

    return out


# poster_original_tags / poster_crop_tags 配置缓存。
# 按「原始配置值」做键：设置页改了标签后，下一次映射就用新值，不需要重启进程
# （旧实现只缓存一次解析结果，改配置要重启才生效，而两个字段都标了 restart=False）。
_POSTER_TAGS_CACHE: Dict[str, tuple] = {}


def _load_poster_tags(key: str) -> list:
    """Read a comma-separated poster tag list from settings (via runtime)."""
    raw = getattr(runtime, key.upper(), "") or ""
    if isinstance(raw, str):
        signature: Any = raw
        tags = [t.strip().lower() for t in raw.split(",") if t.strip()]
    else:
        signature = tuple(str(t) for t in raw)
        tags = [str(t).strip().lower() for t in raw if str(t).strip()]
    hit = _POSTER_TAGS_CACHE.get(key)
    if hit and hit[0] == signature:
        return hit[1]
    _POSTER_TAGS_CACHE[key] = (signature, tags)
    return tags


def _load_poster_original_tags() -> list:
    """`poster_original_tags`: scenes WITH any of these tags → raw poster."""
    return _load_poster_tags("poster_original_tags")


def _load_poster_crop_tags() -> list:
    """`poster_crop_tags` (inverse filter): scenes WITH any of these tags →
    normal config processing (poster_format crop); scenes WITHOUT → raw."""
    return _load_poster_tags("poster_crop_tags")


# backdrop_webp_first 配置缓存：开启后场景背景图顺序反转，Stash 动画
# WebP 变为主背景图（index 0），静态截图挪到 index 1。默认关闭。
_BACKDROP_WEBP_FIRST_CACHE: "bool | None" = None


def _load_backdrop_webp_first() -> bool:
    """`backdrop_webp_first` (bool): true → animated WebP is Backdrop index 0,
    static screenshot index 1 (inverted from default)."""
    global _BACKDROP_WEBP_FIRST_CACHE
    if _BACKDROP_WEBP_FIRST_CACHE is not None:
        return _BACKDROP_WEBP_FIRST_CACHE
    _BACKDROP_WEBP_FIRST_CACHE = bool(getattr(runtime, "BACKDROP_WEBP_FIRST", False))
    return _BACKDROP_WEBP_FIRST_CACHE


def format_jellyfin_item(
    scene: Dict[str, Any],
    parent_id: str = "root-scenes",
    genre_allowed=_GENRE_UNSET,
    markers: list = None,
) -> Dict[str, Any]:
    """Build a Jellyfin Item dict from a Stash scene object.

    `markers` (optional) is the Stash scene-marker list (from
    findSceneMarkers); when present it is mapped to Jellyfin Chapters
    (ChapterInfo[]: StartPositionTicks + Name).
    """
    raw_id = str(scene.get("id"))
    item_id = f"scene-{raw_id}"
    date = scene.get("date")
    files = scene.get("files", [])
    path = files[0].get("path") if files else ""
    raw_duration = files[0].get("duration") if files else None
    duration = float(raw_duration or 0) if files else 0

    # Title fallback: title -> code -> filename (without extension) -> Scene #
    title = scene.get("title") or scene.get("code")
    if not title and path:
        filename = os.path.basename(path)
        title = os.path.splitext(filename)[0] if filename else None
    if not title:
        title = f"Scene {raw_id}"
    studio = scene.get("studio", {}).get("name") if scene.get("studio") else None
    description = scene.get("details") or ""
    tags = scene.get("tags", [])
    performers = scene.get("performers", [])

    # Per-item unique image tags (Infuse caches image data by (ItemId,
    # ImageTag); shared tags across many items in a refreshing list
    # confuse its resolver and images end up never loading in rows like
    # Next Up).
    # 封面版本摘要（2026-10-17）：客户端按 (ItemId, ImageTag) 缓存图片，tag
    # 恒定就会永远显示旧海报——最典型的就是「原本无封面、显示文字图标，后来
    # 在 Stash 补了封面仍显示文字图标」。scene.updated_at 随任何场景更新
    # （含封面变更）变化，取短摘要塞进 tag：封面一变 tag 就变，客户端自动重拉。
    image_version = hashlib.md5(str(scene.get("updated_at") or "").encode()).hexdigest()[:8]
    primary_tag = f"p{raw_id}-{image_version}"
    backdrop_tag = f"b{raw_id}"
    # Poster mode (config poster_original_tags / poster_crop_tags):
    # - poster_crop_tags (inverse filter) set → scenes WITH any of these
    #   tags get normal config processing ("p{id}"), scenes WITHOUT get
    #   the raw Stash image ("p{id}-orig").
    # - otherwise poster_original_tags set → scenes WITH any of these tags
    #   get the raw image, the rest normal processing.
    # images.py serves the raw image for "-orig" tags; clients refetch
    # automatically because the ImageTag changed.
    scene_tag_names = {t.get("name", "").strip().lower() for t in tags if t.get("name")}
    is_original_poster = False
    crop_tags = set(_load_poster_crop_tags())
    if crop_tags:
        is_original_poster = not bool(scene_tag_names & crop_tags)
    # else:  # poster_original_tags（欧美制作→原图）已注释停用（2026-08-14）
    #     original_tags = set(_load_poster_original_tags())
    #     is_original_poster = bool(original_tags) and bool(scene_tag_names & original_tags)
    if is_original_poster:
        primary_tag = f"p{raw_id}-{image_version}-orig"
    # Preview-video backdrop (Emby multi-backdrop): advertise a second
    # backdrop "b{id}-prev" when the scene has a Stash preview clip;
    # /Images/Backdrop/1 then serves the preview video (images.py).
    # backdrop_webp_first=true inverts the order: the animated WebP preview
    # becomes Backdrop index 0, the static screenshot moves to index 1.
    backdrop_tags = [backdrop_tag]
    if (scene.get("paths") or {}).get("preview"):
        if _load_backdrop_webp_first():
            backdrop_tags = [f"b{raw_id}-prev", backdrop_tag]
        else:
            backdrop_tags.append(f"b{raw_id}-prev")
    etag = hashlib.md5(
        f"{item_id}|{scene.get('play_count') or 0}|{scene.get('resume_time') or 0}|{scene.get('last_played_at') or ''}".encode()
    ).hexdigest()[:16]

    # Infuse ignores PlaybackPositionTicks on cold launch unless UserData
    # looks like a real Jellyfin UserItemDataDto: LastPlayedDate must be
    # a valid datetime (not ""), PlayedPercentage must be present when a
    # resume exists, and ItemId must accompany Key. Senplayer is lenient
    # here; Infuse is not.
    resume_seconds = float(scene.get("resume_time") or 0)
    play_count = scene.get("play_count") or 0
    last_played = scene.get("last_played_at") or None
    user_data = {
        "PlaybackPositionTicks": int(resume_seconds * 10000000),
        "PlayCount": play_count,
        "IsFavorite": is_scene_favorite(scene),
        "Played": play_count > 0,
        "Key": item_id,
        "ItemId": item_id,
    }
    if last_played:
        user_data["LastPlayedDate"] = last_played
    if resume_seconds > 0 and duration > 0:
        user_data["PlayedPercentage"] = min(100.0, (resume_seconds / duration) * 100.0)

    # Per audit §3.5: SERIES-tagged studio scenes are Episode type *everywhere*.
    # Consistency rule applies in browse, search, favorites, history — no
    # exceptions. Season/Episode numbers come from title parsing; unparseable
    # titles fall back to Season 0 so grouping still works.
    is_episode = is_series_scene(scene)
    item_type = "Episode" if is_episode else "Movie"

    item = {
        "Name": title,
        "SortName": sort_name_for(title),
        "Id": item_id,
        "Etag": etag,
        "ServerId": runtime.SERVER_ID,
        "Type": item_type,
        "IsFolder": False,
        "MediaType": "Video",
        "CanDownload": True,
        "CanDelete": True,  # 2026-08-15：Yamby 按此字段显示删除按钮（缺省=隐藏）
        "ParentId": parent_id,
        "ImageTags": {"Primary": primary_tag},
        "BackdropImageTags": backdrop_tags,
        "ImageBlurHashes": {"Primary": {primary_tag: "000000"}, "Backdrop": {backdrop_tag: "000000"}},
        "OfficialRating": runtime.OFFICIAL_RATING,
        "RunTimeTicks": int(duration * 10000000) if duration else 0,
        "UserData": user_data,
    }

    # StashDB provider id — lets Swiftfin/Infuse surface a "View on StashDB"
    # external-link button on the scene detail page. Omit if the scene has
    # no stash_ids entry.
    stash_ids = scene.get("stash_ids") or []
    if stash_ids:
        first = stash_ids[0] or {}
        sid = first.get("stash_id") if isinstance(first, dict) else None
        if sid:
            item["ProviderIds"] = {"StashDb": sid}

    # External links: local Stash UI first, then stash-box ids, then any
    # free-form URLs sorted by URL (see build_external_urls).
    raw_urls = list(scene.get("urls") or [])
    if scene.get("url"):
        raw_urls.insert(0, scene["url"])
    item["ExternalUrls"] = build_external_urls(
        "scene", raw_id, scene.get("stash_ids"), raw_urls
    )

    if is_episode:
        studio_obj = scene.get("studio") or {}
        studio_id = studio_obj.get("id")
        studio_name = studio_obj.get("name") or ""
        parsed = parse_episode(title)
        season_num, episode_num = parsed if parsed else (0, 0)
        item["ParentIndexNumber"] = season_num
        item["IndexNumber"] = episode_num
        if studio_id:
            item["SeriesId"] = f"series-{studio_id}"
            item["SeriesName"] = studio_name
            item["SeasonId"] = f"season-{studio_id}-{season_num}"
            item["SeasonName"] = f"Season {season_num}" if season_num else "Specials"

    if date:
        item["ProductionYear"] = int(date[:4])
        if len(date) == 4:
            item["PremiereDate"] = f"{date}-01-01T00:00:00.0000000Z"
        elif len(date) == 7:
            item["PremiereDate"] = f"{date}-01T00:00:00.0000000Z"
        else:
            item["PremiereDate"] = f"{date}T00:00:00.0000000Z"

    # DateCreated = Stash scene created_at (library add time), normalized
    # to UTC ISO 8601 with .NET 7-digit format. Omitted when Stash has no
    # created_at (clients use this for "newest added" sorting).
    created_at = scene.get("created_at")
    if created_at:
        try:
            item["DateCreated"] = (
                datetime.fromisoformat(created_at)
                .astimezone(timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%S")
                + ".0000000Z"
            )
        except (ValueError, TypeError):
            pass

    # Overview is just the Stash `details` text now — the studio is already
    # exposed as a structured field (Studios[] below), appending "Studio: X"
    # here was redundant and cluttered the description.
    if description:
        item["Overview"] = description

    # Structured studio reference so clients can render it as a clickable
    # link in the About panel instead of as free-form text.
    studio_obj = scene.get("studio") or {}
    if studio_obj.get("name") and studio_obj.get("id"):
        item["Studios"] = [
            {"Name": studio_obj["name"], "Id": f"studio-{studio_obj['id']}"}
        ]

    if tags:
        tag_names = [t.get("name") for t in tags if t.get("name")]
        if genre_allowed is _GENRE_UNSET:
            genres, residual = compute_genres(tag_names)
        else:
            genres, residual = compute_genres(tag_names, genre_allowed)
        # Always populate both. Clients that filter by Tags vs Genres see
        # the split; clients that only look at Tags get the residual
        # (non-genre, non-system) list.
        item["Genres"] = genres
        item["Tags"] = residual
        # GenreItems (NameGuidPair[]): new Jellyfin SDK clients (e.g.
        # Yamby) render the detail-page genre section from this field.
        # Id format matches endpoint_genres' genre-<stash-tag-id>.
        tag_id_map = {t.get("name"): t.get("id") for t in tags if t.get("id")}
        item["GenreItems"] = [
            {"Name": g, "Id": f"genre-{tag_id_map[g]}"}
            for g in genres if g in tag_id_map
        ]

    if performers:
        people_list = []
        # Female performers first, then youngest first within each gender
        # (age computed at the scene's date). Unknown ages sort last.
        scene_date = (scene.get("date") or "")[:10]
        def _perf_sort_key(p):
            gender = p.get("gender") or ""
            is_female = gender == "FEMALE"
            age = _age_at_scene(p.get("birthdate"), scene_date)
            return (0 if is_female else 1, age if age is not None else 10 ** 9)

        def _perf_role(p):
            gender = p.get("gender") or ""
            icon = "♀️" if gender == "FEMALE" else ("♂️" if gender == "MALE" else "⚧️")
            age = _age_at_scene(p.get("birthdate"), scene_date)
            if age is not None:
                return f"{icon} {age}岁"
            return icon if gender else ""

        for idx, p in enumerate(sorted([x for x in performers if x.get("name")], key=_perf_sort_key)):
            person = {
                "Name": p.get("name"),
                "Type": "Actor",
                "Role": _perf_role(p),
                "Id": f"person-{p.get('id')}",
                "SortOrder": idx,
            }
            if p.get("image_path"):
                person_tag = f"p{p.get('id')}"
                person["PrimaryImageTag"] = person_tag
                person["ImageTags"] = {"Primary": person_tag}
                person["ImageBlurHashes"] = {"Primary": {person_tag: "000000"}}
            people_list.append(person)
        item["People"] = people_list

    if path:
        item["Path"] = path
        item["LocationType"] = "FileSystem"

        file_data = files[0] if files else {}
        video_codec = (file_data.get("video_codec") or "h264").lower()
        audio_codec = (file_data.get("audio_codec") or "").lower()
        vid_width = file_data.get("width") or 0
        vid_height = file_data.get("height") or 0
        frame_rate = file_data.get("frame_rate") or 0
        bit_rate = file_data.get("bit_rate") or 0
        file_size = file_data.get("size") or 0

        container = "mp4"
        if path:
            ext = os.path.splitext(path)[1].lower().lstrip(".")
            if ext in ("mkv", "avi", "wmv", "flv", "webm", "mov", "ts", "m4v", "mp4"):
                container = ext

        video_stream = {
            "Index": 0,
            "Type": "Video",
            "Codec": video_codec,
            "IsDefault": True,
            "IsForced": False,
            "IsExternal": False,
            "IsInterlaced": False,
            "IsHearingImpaired": False,
            "IsOriginal": False,
            "IsAVC": video_codec in ("h264", "avc"),
            "LocalizedDefault": "Default",
            "LocalizedUndefined": "Undefined",
            "LocalizedForced": "Forced",
            "LocalizedExternal": "External",
        }
        if vid_width and vid_height:
            video_stream["Width"] = vid_width
            video_stream["Height"] = vid_height
            video_stream["AspectRatio"] = f"{vid_width}:{vid_height}"
            # DisplayTitle drives the client's detail-header stream summary
            # (Yamby shows it next to the audio stream label). Jellyfin
            # convention: resolution label + codec, e.g. "1080p H264".
            if vid_height >= 2160:
                res_label = "4K"
            elif vid_height >= 1440:
                res_label = "2K"
            elif vid_height >= 1080:
                res_label = "1080p"
            elif vid_height >= 720:
                res_label = "720p"
            elif vid_height >= 480:
                res_label = "SD"
            else:
                res_label = f"{vid_height}p"
            video_stream["DisplayTitle"] = f"{res_label} {video_codec.upper()}"
            video_stream["Title"] = f"{res_label} {video_codec.upper()}"
        if bit_rate:
            video_stream["BitRate"] = bit_rate
        if frame_rate:
            video_stream["RealFrameRate"] = frame_rate
            video_stream["AverageFrameRate"] = frame_rate

        media_streams = [video_stream]

        audio_stream_idx = 1
        effective_audio_codec = audio_codec if audio_codec else "aac"
        audio_stream = {
            "Index": audio_stream_idx,
            "Type": "Audio",
            "Codec": effective_audio_codec,
            "Language": "und",
            "DisplayLanguage": "Unknown",
            "IsDefault": True,
            "IsForced": False,
            "IsExternal": False,
            "IsInterlaced": False,
            "IsHearingImpaired": False,
            "IsOriginal": False,
            "IsTextSubtitleStream": False,
            "SupportsExternalStream": False,
            "DisplayTitle": f"{effective_audio_codec.upper()} - Stereo",
            "Channels": 2,
            "ChannelLayout": "stereo",
            "SampleRate": 48000,
            "LocalizedDefault": "Default",
            "LocalizedUndefined": "Undefined",
            "LocalizedForced": "Forced",
            "LocalizedExternal": "External",
            "LocalizedLanguage": "Unknown",
        }
        media_streams.append(audio_stream)
        audio_stream_idx += 1

        captions = scene.get("captions") or []
        for idx, caption in enumerate(captions):
            lang_code = caption.get("language_code", "und")
            caption_type = (caption.get("caption_type", "") or "").lower()
            if caption_type not in ("srt", "vtt"):
                caption_type = "vtt"
            codec = "srt" if caption_type == "srt" else "webvtt"
            lang_names = {
                "en": "English", "de": "German", "es": "Spanish",
                "fr": "French", "it": "Italian", "nl": "Dutch",
                "pt": "Portuguese", "ja": "Japanese", "ko": "Korean",
                "zh": "Chinese", "ru": "Russian", "und": "Unknown"
            }
            display_lang = lang_names.get(lang_code, lang_code.upper())
            media_streams.append({
                "Index": audio_stream_idx + idx,
                "Type": "Subtitle",
                "Codec": codec,
                "Language": lang_code,
                "DisplayLanguage": display_lang,
                "DisplayTitle": f"{display_lang} ({caption_type.upper()})",
                "Title": display_lang,
                "IsDefault": idx == 0,
                "IsForced": False,
                "IsExternal": True,
                "IsTextSubtitleStream": True,
                "SupportsExternalStream": True,
                "DeliveryMethod": "External",
                "DeliveryUrl": f"Subtitles/{idx + 1}/0/Stream.{caption_type}"
            })

        item["HasSubtitles"] = len(captions) > 0

        media_source = media_source_builder.scene_media_source(
            item_id=item_id, name=title, path=path, container=container,
            duration=duration, size=file_size, bitrate=bit_rate,
            media_streams=media_streams, detail=True)

        item["MediaSources"] = [media_source]
        # Web client's playbackManager reads MediaStreams / VideoType /
        # Container off the top-level item (not just the MediaSource)
        # when constructing the stream URL and selecting audio/sub tracks.
        item["MediaStreams"] = media_streams
        item["Container"] = container
        item["VideoType"] = "VideoFile"
        item["SourceType"] = "Default"
        item["PartCount"] = 1

    # Chapters from Stash scene markers (ChapterInfo[]): clients use them
    # for the chapter list / quick navigation. Negative or missing times
    # are dropped; Name falls back to the marker's primary tag name.
    # ImageTag lets the client fetch the marker screenshot via
    # /Items/{id}/Images/Chapter/{index}.
    if markers:
        chapters = []
        seen = set()
        for idx, m in enumerate(markers):
            seconds = m.get("seconds")
            if seconds is None or seconds < 0:
                continue
            # Dedupe: plugins (timestampTrade/TPDB) sometimes sync the
            # same marker twice -> identical (seconds, tag, title) pairs.
            key = (
                seconds,
                ((m.get("primary_tag") or {}).get("id") or ""),
                (m.get("title") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            # Prefer the user's (Chinese) primary tag over the English
            # plugin title. Pseudo-chapters from _build_sprite_chapters
            # have no primary_tag, so they keep their H:MM:SS title.
            primary_tag = (m.get("primary_tag") or {}).get("name") or ""
            name = primary_tag.strip()
            if not name:
                name = (m.get("title") or "").strip()
            if not name:
                name = "Chapter"
            chapter = {
                "StartPositionTicks": int(seconds * 10000000),
                "Name": name,
            }
            if m.get("screenshot") or m.get("sprite_index") is not None:
                # 伪章节（_build_sprite_chapters）用 sprite_index = 真实帧索引，
                # 防降采样后枚举 idx 与帧索引错位；真 markers 无 sprite_index 回退 idx。
                chapter["ImageTag"] = f"chapter_{m.get('sprite_index', idx)}"
            chapters.append(chapter)
        if chapters:
            item["Chapters"] = chapters

    return item
