"""重复文件检测（docs/96 §14）。

范围：**全库视频文件**（`findFiles` + 视频后缀过滤），不再按 `stash_id_count` 收窄。
旧口径把「挂了两个及以上 stash_id 的场景」当候选池，等于拿「元数据来源数」当重复线索：
一个场景同时对应 StashDB + ThePornDB 是**正常形态**（实测 13,845 个场景里 0 组重复），
而真正重复的那对往往是一条已刮（1 条记录）+ 一条没刮（0 条）→ 永远进不了池子。
现在 `stash_id` 只表示「这个文件已经关联了哪些外部记录」，只影响元数据打分，不再是门禁。
**本模块只读**：扫描、分组、评分、给清理建议，不删文件、不写 Stash；真删除在
`dedupe_delete.py`（人在页面上点了「删除」才走那条路）。

判据（宁可漏报，不可错杀）
1. 指纹分组：优先 `oshash` 精确相等（字节级证据）；没有 oshash 的文件按
   `(大小, 时长四舍五入到秒)` 归一，时长容差 `SCRAPE_DUPLICATE_DURATION_TOLERANCE_SEC`
   （默认 2 秒）→ 这种组只有「大小+时长」证据，标成 `confidence=weak`（疑似），
   页面只提示、不参与一键清理。
2. 强校验码交叉确认：从校验码库（`config/checksums/checksums.db`）取 `ed2k/sha1/md5`，
   同一组里两个文件只要某个双方都有的强校验码不一致，就**绝不**并到一组（拆组）。
3. 重复单元 = 文件。同一场景的多个 `files` 条目也算组内成员（`scope=scene`），
   跨场景同指纹同样成组（`scope=files`）；没有被任何场景引用的孤儿文件也会被扫到。

保留评分顺序（确定性，代码即口径）
  ① 元数据完整度：title 4 分 + studio 3 分 + 演员数×2（上限 3 人）+ 标签数×1（上限 6 个）
  ② 文件名是否重复下载副本（`(1)`、`（2）`、` - 副本`、` copy`）：是副本的扣分——
     **排在校验码之前**：`x(1).mp4` 按定义就是重复下载出来的那份，不能因为「副本先算过
     sha1、原件还没算」就把副本判成保留（实测踩过：29193/29199/29209 三组都反了）
  ③ 强校验码数量（ed2k/sha1/md5 有几项）——同样干净的两个名字里，能对上证据的那份优先
  ④ 路径是否落在「规范根」：`SCRAPE_STASH_PREFIX` 之后至少两层归档目录，且不在
     下载/待整理目录（见 `_TEMP_SEGMENTS`）；不在规范根一律扣分
  ⑤ 文件更大 / 分辨率更高（有 width×height 时先比像素，再比字节）
  ⑥ 场景 id 升序（稳定兜底）
`score` 是把这几项压成一个整数（见 `_score`），排序用显式元组，展示用 score。

为什么把「stash_id 数量」从保留评分里删掉：`stash_id` 是「这个场景已经关联了几条外部
记录」，是刮削的**结果**，不是「这份文件更该保留」的证据。它会带来两个偏置：① 同样内容
两份，先被刮的那份天然 2 条、后入库的 0 条 → 结论永远偏向先入库的那份（哪怕它是
`(1)` 副本）；② 一个场景同时对应 StashDB+ThePDB 就会稳定压过单源场景，跟文件重复无关。
已刮 / 未刮的差别本来就被 ① 元数据完整度覆盖了。

115 复核（`SCRAPE_DUPLICATE_VERIFY_115`，默认开）
  分组出来后，对「组内缺 ed2k/sha1/md5」的成员按 CD2 路径向 115 要整文件 sha1
  （`checksums.lookup_hashes`，`GetSubFiles` 的 fileHashes，不读文件内容），回填后
  **重新按强校验码拆组**：sha1 不一致 = 不是同一份文件，整组不再提示；一致则把
  ②③ 的依据补齐再重排。结果写回校验码库（`source=cd2-verify`），下次扫描直接命中。
  文件名 `(1)` 那类副本若内容与原件一致，靠 ②③ 就能让保留落在原件上。

缓存：`{config}/scrape/dedupe-cache.json`（schema + scanned_at + groups），
TTL 由 `SCRAPE_DUPLICATE_CACHE_MINUTES`（默认 10）控制；忽略清单存
`{config}/scrape/dedupe-ignored.json`（key 的 JSON 数组）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple

from ..media_rules import (compile_pattern, setting_tags, setting_text,
                           video_exts, video_regex)

log = logging.getLogger("stashtool.scrape.dedupe")

# 缓存结构版本：字段/判据变化时 +1，旧缓存自动失效（不要复用旧口径的分组）
# 3：保留评分加入「强校验码数量 / 副本命名」，并新增 115 复核（apply_checksums）
# 4：成员带上 file_id / scene_file_count（真删除要按 id 调 Stash，且要判断删完场景是否空）
# 5：候选池从「双 stash_id 场景」改成「全库视频文件」；组带 scope / confidence；
#    保留评分去掉 stash_id 数量（口径变了，旧缓存必须失效，别复用旧分组）
CACHE_SCHEMA = 5
DEFAULT_MAX_FILES = 60000
DEFAULT_DURATION_TOLERANCE_SEC = 2
DEFAULT_CACHE_MINUTES = 10
DEFAULT_VERIFY_MAX = 300
# Stash 的 `per_page` 没有 250 上限，`-1` = 不分页一次给全（实测 2.9 万文件 6.5s /
# 21MB）。**别用小页**：深 offset 分页才是真正的成本（第 110 页单页 1.44s vs 第 1 页
# 0.75s），250 条/页拆成 118 页、并发 4 也要 44s（线上实测 50s+）。
PAGE_SIZE: int = 10000            # 分页时单页上限（库比 SINGLE_SHOT_MAX 还大时才用）
SINGLE_SHOT_MAX: int = 60000      # ≤ 这个量一次 `per_page: -1` 拿全（~45MB 响应封顶）
MAX_CONCURRENT_PAGES: int = 2     # 分页并发：Stash 侧 CPU 受限，并发再高单页就等比例变慢

# 「规范根」的反例段落：还在下载/待整理目录里的文件不该赢过归档目录里的。
# 实际读取设置 `SCRAPE_DUPLICATE_TEMP_SEGMENTS`，这里保留默认值兼容旧引用。
DEFAULT_TEMP_SEGMENTS = frozenset({"下载", "未归类", "待整理", "待分类", "inbox", "tmp", "temp", "incoming",
                  # CD2 里 PikPak 兜底的下载目录：同一文件既在「pikpak下载」又在 115 归档里时，
                  # 归档那份才是该留的（实测路径都在挂载前缀下，只靠路径升序会碰运气）
                  "pikpak下载", "pikpak"})
_TEMP_SEGMENTS = set(DEFAULT_TEMP_SEGMENTS)


def temp_segments(settings=None) -> set:
    """「不算规范根」的路径段（不区分大小写）；可在设置页改。"""
    rows = setting_tags(settings, "SCRAPE_DUPLICATE_TEMP_SEGMENTS",
                        sorted(DEFAULT_TEMP_SEGMENTS))
    return {str(row).strip().lower() for row in rows if str(row).strip()}

SCENES_QUERY = """
query($scene_filter: SceneFilterType, $page: Int) {
  findScenes(scene_filter: $scene_filter,
             filter: {per_page: 250, page: $page, sort: "id", direction: ASC}) {
    count
    scenes {
      id title code date organized updated_at
      studio { id name }
      tags { id }
      performers { id }
      stash_ids { endpoint stash_id }
      files {
        id path size duration width height
        fingerprints { type value }
      }
    }
  }
}
"""

# 候选池：全库视频文件（不再是「双 stash_id 场景」）。按后缀过滤是必须的——库里
# 52 万条文件里绝大多数是图片（画廊帧），按月拉一遍会拖到几分钟；视频约 2.9 万条。
# `scenes` 给的是「这个文件被哪些场景引用」：空数组 = 孤儿文件（场景被删/没建），
# 同样可能是重复的一份，照样纳入判重（只是没有元数据可打分）。
FILES_QUERY = """
query($file_filter: FileFilterType, $page: Int, $per: Int) {
  findFiles(file_filter: $file_filter,
            filter: {per_page: $per, page: $page, sort: "id", direction: ASC}) {
    count
    files {
      ... on VideoFile {
        id path size duration width height
        fingerprints { type value }
        scenes {
          id title code organized updated_at
          studio { id name }
          tags { id }
          performers { id }
        }
      }
    }
  }
}
"""

# 只数条数（不给 files）：用来决定「一次全拿」还是分页，0.8s 一次，比多拉 100 页便宜
COUNT_QUERY = """
query($file_filter: FileFilterType) {
  findFiles(file_filter: $file_filter, filter: {per_page: 0}) { count }
}
"""

VIDEO_PATH_REGEX = r"\.(mp4|mkv|wmv|avi|mov|ts|m4v|mpg|mpeg|webm|flv|rmvb|iso)$"


# ── 小工具 ──────────────────────────────────────────────────


def _setting(settings, key: str, default: Any) -> Any:
    """settings.get 只有 key 一个参数；缺值/异常时回默认值。"""
    if settings is None:
        return default
    try:
        value = settings.get(key)
    except Exception:  # noqa: BLE001 —— 配置读不到不该让扫描挂掉
        return default
    return default if value in (None, "") else value


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _bool_setting(settings, key: str, default: bool) -> bool:
    """布尔设置：config.json 里可能是 bool，env 覆盖后是字符串，两种都认。"""
    value = _setting(settings, key, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("0", "false", "no", "off", "")


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def human_size(num: Any) -> str:
    """人类可读体积（与前端 formatBytes 口径一致：1024 进制、1 位小数）。"""
    size = float(num or 0)
    if size <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    if index == 0:
        return f"{int(size)} B"
    return f"{size:.1f} {units[index]}"


def _config_dir(settings) -> str:
    base = getattr(settings, "config_dir", None)
    if not base:
        base = os.environ.get("CONFIG_DIR") or os.path.join(os.getcwd(), "config")
    return str(base)


def cache_path(settings) -> str:
    return os.path.join(_config_dir(settings), "scrape", "dedupe-cache.json")


def ignored_path(settings) -> str:
    return os.path.join(_config_dir(settings), "scrape", "dedupe-ignored.json")


def load_ignored(settings) -> List[str]:
    """忽略清单：文件里可以是 JSON 数组，也兼容 `{"keys": [...]}`。"""
    path = ignored_path(settings)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        log.warning("[scrape] 忽略清单读取失败 %s：%s", path, exc)
        return []
    rows = raw.get("keys") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    return sorted({str(row) for row in rows if str(row or "").strip()})


def save_ignored(settings, keys: List[str]) -> List[str]:
    path = ignored_path(settings)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rows = sorted({str(key) for key in keys if str(key or "").strip()})
    # 随机临时名（与项目规范一致）：并发双击「忽略」不会互相踩同一个 .tmp
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return rows


def load_cache(settings, *, fresh_only: bool = False
               ) -> Tuple[Optional[Dict[str, Any]], bool]:
    """读磁盘缓存，回 `(payload, fresh)`；schema 不符一律当没有。

    `fresh_only=True` 时过期即回 None（扫描前判断用）；队列页要的是「有就给、
    但要标出是不是过期」，所以默认 `fresh_only=False`。**任何情况下都不查 Stash。**
    """
    path = cache_path(settings)
    if not os.path.exists(path):
        return None, False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError) as exc:
        log.warning("[scrape] 重复检测缓存读取失败 %s：%s", path, exc)
        return None, False
    if _int(payload.get("schema"), -1) != CACHE_SCHEMA:
        return None, False
    ts = _float(payload.get("scanned_ts")) or 0.0
    ttl = max(1, _int(_setting(settings, "SCRAPE_DUPLICATE_CACHE_MINUTES",
                               DEFAULT_CACHE_MINUTES), DEFAULT_CACHE_MINUTES)) * 60
    fresh = ts > 0 and (time.time() - ts) <= ttl
    if fresh_only and not fresh:
        return None, False
    return payload, fresh


def canonical_root(settings, path: str) -> Optional[str]:
    """`SCRAPE_STASH_PREFIX` 之后的归档根（前两层目录）；非规范根回 None。

    规范根示例：`/netdisk/CloudDrive/20_欧美AV/20-2_工作室/xxx.mp4` → `20_欧美AV/20-2_工作室`。
    前缀之后不足「两层目录 + 文件名」，或中途落在下载/待整理目录，都算非规范根。
    """
    prefix = str(_setting(settings, "SCRAPE_STASH_PREFIX", "") or "").rstrip("/")
    value = str(path or "").strip()
    if not value:
        return None
    rel = value
    if prefix and (value == prefix or value.startswith(prefix + "/")):
        rel = value[len(prefix):]
    segs = [seg for seg in rel.split("/") if seg]
    if len(segs) < 3:  # 至少：归档根两层 + 文件名
        return None
    segments = temp_segments(settings)
    if any(seg.strip().lower() in segments for seg in segs[:-1]):
        return None
    return "/".join(segs[:2])


# ── 成员与指纹 ───────────────────────────────────────────────


def _fingerprints(file: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for fp in (file.get("fingerprints") or []):
        kind = str(fp.get("type") or "").lower()
        value = str(fp.get("value") or "")
        if kind and value and kind not in out:
            out[kind] = value
    return out


def _cd2(settings, path: str) -> str:
    """Stash/CD2 路径 → 115 视角路径（CD2 挂载前缀后的形式）；转不了回空串。"""
    if settings is None or not path:
        return ""
    try:
        from .sources import to_cd2_path
        return str(to_cd2_path(settings, path) or "")
    except Exception:  # noqa: BLE001 —— 路径换算失败不该让扫描挂掉
        return ""


def _checksum_row_for(checksums, scene_id: str, cd2: str,
                      scene_file_count: int = 1) -> Optional[Dict[str, Any]]:
    """按**文件**取校验码行；只有单文件场景才允许用场景行兜底。

    新口径是 `{"scenes": {sid: row}, "files": {cd2_path: row}}`：一个场景挂两条 file 记录时
    两行各有自己的 ed2k/sha1，不能拿场景行糊到两个文件上（实测会把证据算到错的成员头上，
    保留结论就反了）。所以场景行只在 `scene_file_count == 1` 时兜底。
    老口径（门禁还在用）是 `{scene_id: row}`。
    """
    if not checksums:
        return None
    files = checksums.get("files")
    scenes = checksums.get("scenes")
    if isinstance(files, dict) or isinstance(scenes, dict):
        row = (files or {}).get(cd2) if cd2 else None
        if row:
            return row
        return (scenes or {}).get(scene_id) if _int(scene_file_count, 1) <= 1 else None
    return checksums.get(scene_id)


def _pick_checksum_row(row: Optional[Dict[str, Any]], file: Dict[str, Any],
                       settings, scene_file_count: int,
                       cd2: str = "") -> Optional[Dict[str, Any]]:
    """校验码行只认「同一个文件」：CD2 路径或（单文件场景下的）大小必须对得上。

    多文件场景里按大小也能唯一定位；对不上就整行不用——宁可少一条强校验码，
    也不要把 A 文件的 ed2k 挂到 B 文件上（那会导致错杀或漏判）。
    """
    if not row:
        return None
    size = _int(file.get("size"))
    row_size = _int(row.get("file_size"))
    path = str(file.get("path") or "")
    cd2 = cd2 or _cd2(settings, path)
    row_cd2 = str(row.get("cd2_path") or "")
    exact = bool(cd2 and row_cd2 and cd2 == row_cd2)
    if cd2 and row_cd2 and not exact:
        return None
    if row_size and size and row_size != size:
        return None
    return {"row": row, "exact": exact or scene_file_count == 1}


def _scene_meta(scene: Dict[str, Any]) -> Dict[str, Any]:
    """成员里那些「属于场景」的字段（文件本身没有标题/工作室/演员）。"""
    scene = scene or {}
    studio = scene.get("studio") or {}
    tags = scene.get("tags") or []
    performers = scene.get("performers") or []
    stash_ids = scene.get("stash_ids") or []
    return {
        "scene_id": str(scene.get("id") or ""),
        "scene_title": str(scene.get("title") or ""),
        "scene_code": str(scene.get("code") or ""),
        "date": str(scene.get("date") or ""),
        "organized": bool(scene.get("organized")),
        "updated_at": str(scene.get("updated_at") or ""),
        "studio": str(studio.get("name") or studio.get("id") or ""),
        "performer_count": len(performers),
        "tag_count": len(tags),
        # stash_ids 只作参考展示（哪个场景已经挂了哪些源记录），**不参与保留排序**
        "stash_ids": [{"endpoint": str(s.get("endpoint") or "")} for s in stash_ids],
        "stash_id_count": len(stash_ids),
        "title": str(scene.get("title") or ""),
    }


def _member(file: Dict[str, Any], meta: Dict[str, Any], scene_file_count: int,
            settings, checksums: Optional[Dict[str, Dict[str, Any]]]
            ) -> Optional[Dict[str, Any]]:
    """文件 → 重复检测成员；路径/体积缺失的直接丢掉（没法判重也没法删）。"""
    path = str(file.get("path") or "")
    size = _int(file.get("size"))
    if not path or size <= 0:
        return None
    cd2 = _cd2(settings, path)
    picked = _pick_checksum_row(
        _checksum_row_for(checksums, meta.get("scene_id") or "", cd2, scene_file_count),
        file, settings, scene_file_count, cd2)
    csum = (picked or {}).get("row") or {}
    exact = bool((picked or {}).get("exact"))
    fps = _fingerprints(file)
    oshash = fps.get("oshash") or (str(csum.get("oshash") or "") if exact else "")
    scene_count = meta.get("scene_count")
    return {
        **meta,
        "file_id": str(file.get("id") or ""),
        "scene_file_count": scene_file_count,
        # 场景行没有这个字段（默认 1）；文件行带过来，孤儿文件是 0
        "scene_count": 1 if scene_count is None else _int(scene_count),
        "path": path,
        "size": size,
        "duration": round(_float(file.get("duration")), 3) or None,
        "width": _int(file.get("width")),
        "height": _int(file.get("height")),
        "oshash": oshash,
        "phash": fps.get("phash") or str(csum.get("phash") or ""),
        "ed2k": str(csum.get("ed2k") or ""),
        "sha1": str(csum.get("sha1") or ""),
        "md5": str(csum.get("md5") or ""),
    }


def _members_from_scene(scene: Dict[str, Any], settings,
                        checksums: Optional[Dict[str, Dict[str, Any]]]
                        ) -> List[Dict[str, Any]]:
    """场景行（`findScenes` 形状，自带 files）→ 成员列表。门禁/旧调用走这条路。"""
    files = scene.get("files") or []
    meta = _scene_meta(scene)
    out: List[Dict[str, Any]] = []
    for file in files:
        member = _member(file, meta, len(files), settings, checksums)
        if member:
            out.append(member)
    return out


def _members_from_file(row: Dict[str, Any], settings,
                       checksums: Optional[Dict[str, Dict[str, Any]]],
                       scene_file_counts: Optional[Dict[str, int]] = None
                       ) -> List[Dict[str, Any]]:
    """文件行（`findFiles` 形状，`scenes` 反向引用）→ 成员列表。

    一个文件可能被多个场景引用（重复入库后手工 merge 过），也可能一个都没有（孤儿）。
    元数据取 id 最小的那个场景（稳定），`scene_count` 记它被几个场景引用。
    """
    scenes = sorted(row.get("scenes") or [], key=lambda s: _int(s.get("id"), 10 ** 9))
    scene = scenes[0] if scenes else {}
    meta = _scene_meta(scene)
    meta["scene_count"] = len(scenes)
    scene_id = meta.get("scene_id") or ""
    counts = scene_file_counts or {}
    count = _int(counts.get(scene_id), 1) if scene_id else 1
    member = _member(row, meta, max(1, count), settings, checksums)
    return [member] if member else []


def _members_from_row(row: Dict[str, Any], settings,
                      checksums: Optional[Dict[str, Dict[str, Any]]],
                      scene_file_counts: Optional[Dict[str, int]] = None
                      ) -> List[Dict[str, Any]]:
    """两种输入都认：带 `files` 的是场景行，否则当文件行（`findFiles`）。"""
    if isinstance(row, dict) and isinstance(row.get("files"), list):
        return _members_from_scene(row, settings, checksums)
    return _members_from_file(row, settings, checksums, scene_file_counts)



def _compatible(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    """双方都有的强校验码必须一致；不一致绝不并组。"""
    for key in ("ed2k", "sha1", "md5"):
        a, b = str(left.get(key) or ""), str(right.get(key) or "")
        if a and b and a.lower() != b.lower():
            return False
    return True


def _split_by_checksums(members: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """把一个指纹桶按强校验码冲突拆开（关系不传递，用贪心聚类，顺序确定）。"""
    clusters: List[List[Dict[str, Any]]] = []
    for member in sorted(members, key=lambda m: (m["scene_id"], m["path"])):
        for cluster in clusters:
            if all(_compatible(member, other) for other in cluster):
                cluster.append(member)
                break
        else:
            clusters.append([member])
    return [cluster for cluster in clusters if len(cluster) >= 2]


def _meta_points(member: Dict[str, Any]) -> int:
    """元数据完整度：title 4 + studio 3 + 演员 2/人(≤3) + 标签 1/个(≤6)。"""
    return (4 if member.get("title") else 0) \
        + (3 if member.get("studio") else 0) \
        + min(_int(member.get("performer_count")), 3) * 2 \
        + min(_int(member.get("tag_count")), 6)


def _checksum_points(member: Dict[str, Any]) -> int:
    """强校验码有几项（ed2k/sha1/md5）。能对上的那份更值得留，也更好继续核对。"""
    return sum(1 for key in ("ed2k", "sha1", "md5") if str(member.get(key) or ""))


# 重复下载/另存的命名：`file (1).mp4`、`file（2）.mp4`、`file - 副本.mp4`、`file copy.mp4`。
# 只看主干名（去扩展名）且必须落在结尾：`Title (2021).mp4` 这种年份不会被误判，
# 「Part (1)/(2)」这类多段文件会因为两边都命中而互相抵消，不影响排序。
# 判据正则在设置页 `SCRAPE_DUPLICATE_COPY_NAME_PATTERN`，这里保留默认值兼容旧引用。
DEFAULT_DUP_NAME_PATTERN = r"(\s*[\(（]\d{1,2}[\)）]|[\s_-]副本|[\s_-]copy(\s\d{1,2})?)$"
_DUP_NAME_RE = re.compile(DEFAULT_DUP_NAME_PATTERN, re.IGNORECASE)


def _dup_name_re(settings=None):
    pattern = setting_text(settings, "SCRAPE_DUPLICATE_COPY_NAME_PATTERN",
                           DEFAULT_DUP_NAME_PATTERN)
    return compile_pattern(pattern, DEFAULT_DUP_NAME_PATTERN, flags=re.IGNORECASE)


def _dup_name_penalty(path: str, pattern=None) -> int:
    name = str(path or "").rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    regex = pattern if pattern is not None else _DUP_NAME_RE
    return 1 if regex.search(stem.strip()) else 0


def _pixels(member: Dict[str, Any]) -> int:
    return max(0, _int(member.get("width"))) * max(0, _int(member.get("height")))


def _score(member: Dict[str, Any], root: Optional[str],
           dup_re=None) -> int:
    """score 只用于展示与相对比较；排序真值是 `_rank_key`（避免权重溢出互相覆盖）。"""
    meta = min(_meta_points(member), 99)
    checksums = min(_checksum_points(member), 9)
    penalty = _dup_name_penalty(str(member.get("path") or ""), dup_re)
    canonical = 1 if root else 0
    resolution_tier = min(_pixels(member) // 1_000_000, 999)
    size_tier = min(_int(member.get("size")) // 1_000_000_000, 9)
    return meta * 10_000_000_000 - penalty * 500_000_000 + checksums * 100_000_000 \
        + canonical * 100_000 + resolution_tier * 10 + size_tier


def _rank_key(member: Dict[str, Any], root: Optional[str],
              dup_re=None) -> Tuple:
    """确定性排序：元数据 → 非副本命名 → 强校验码 → 规范路径 → 像素/体积 → 场景 id → 路径。

    `stash_id` 数量**不在**这里（见模块 docstring：它是刮削结果，不是保留依据）。
    """
    return (
        -_meta_points(member),
        _dup_name_penalty(str(member.get("path") or ""), dup_re),
        -_checksum_points(member),
        0 if root else 1,
        -_pixels(member),
        -_int(member.get("size")),
        _int(member.get("scene_id"), 10 ** 9),
        str(member.get("path") or ""),
    )


def _resolution(member: Dict[str, Any]) -> str:
    width, height = _int(member.get("width")), _int(member.get("height"))
    return f"{width}×{height}" if width and height else ""


def _decisive_reasons(keep: Dict[str, Any], other: Dict[str, Any],
                      keep_root: Optional[str], other_root: Optional[str],
                      dup_re=None) -> List[str]:
    """保留 / 可清理的理由：只写真正分出胜负的那几项，避免每行一长串套话。"""
    mine = _meta_points(keep)
    theirs = _meta_points(other)
    if mine > theirs:
        return [f"元数据更完整（标题/工作室/{_int(keep.get('performer_count'))} 演员/"
                f"{_int(keep.get('tag_count'))} 标签）"]
    if _dup_name_penalty(str(keep.get("path") or ""), dup_re) < _dup_name_penalty(
            str(other.get("path") or ""), dup_re):
        return ["另一份是重复下载的副本命名（(1)/副本/copy）"]
    if _checksum_points(keep) > _checksum_points(other):
        names = "/".join(k for k in ("ed2k", "sha1", "md5") if keep.get(k))
        return [f"校验码更全（{names}，共 {_checksum_points(keep)} 项）"]
    if bool(keep_root) and not other_root:
        return [f"路径在规范根 {keep_root}"]
    if _pixels(keep) > _pixels(other):
        return [f"分辨率更高（{_resolution(keep)}）"]
    if _int(keep.get("size")) > _int(other.get("size")):
        return [f"文件更大（{human_size(keep.get('size'))}）"]
    if keep.get("scene_id") != other.get("scene_id"):
        return [f"与其它成员同分，按场景 id 升序优先（{keep.get('scene_id')}）"]
    return ["与同场景其它文件记录同分，按路径升序优先"]


def _cleanup_reason(keep: Dict[str, Any], member: Dict[str, Any],
                    keep_root: Optional[str], root: Optional[str],
                    dup_re=None) -> str:
    if _meta_points(member) < _meta_points(keep):
        return (f"元数据更少（标题/工作室/{_int(member.get('performer_count'))} 演员/"
                f"{_int(member.get('tag_count'))} 标签）")
    if _dup_name_penalty(str(member.get("path") or ""), dup_re) > _dup_name_penalty(
            str(keep.get("path") or ""), dup_re):
        return "文件名是重复下载的副本（(1)/副本/copy）"
    if _checksum_points(member) < _checksum_points(keep):
        return (f"校验码更少（{_checksum_points(member)} 项，"
                f"保留侧 {_checksum_points(keep)} 项）")
    if keep_root and not root:
        return "路径不在规范根"
    if _pixels(member) < _pixels(keep):
        return f"分辨率更低（{_resolution(member) or '未知'}）"
    if _int(member.get("size")) < _int(keep.get("size")):
        return f"文件更小（{human_size(member.get('size'))}）"
    if member.get("scene_id") != keep.get("scene_id"):
        return f"排序在保留条之后（场景 id {member.get('scene_id')}）"
    return "同场景重复文件记录，路径排序在保留条之后"


def _signature(members: List[Dict[str, Any]]) -> str:
    oshash = str(members[0].get("oshash") or "")
    if oshash:
        return f"oshash {oshash[:8]}…"
    size = _int(members[0].get("size"))
    duration = _float(members[0].get("duration"))
    return f"{human_size(size)} · {int(round(duration))}s"


def _finalize(members: List[Dict[str, Any]], *, kind: str, key: str,
              settings, confidence: str = "strong") -> Dict[str, Any]:
    """打分、选 keep、生成理由与可回收体积。"""
    roots = {id(member): canonical_root(settings, str(member.get("path") or ""))
             for member in members}
    dup_re = _dup_name_re(settings)
    ordered = sorted(members, key=lambda m: _rank_key(m, roots[id(m)], dup_re))
    keep = ordered[0]
    keep_root = roots[id(keep)]
    keep["reasons"] = _decisive_reasons(keep, ordered[1], keep_root, roots[id(ordered[1])], dup_re)
    keep["recommendation"] = "建议保留"
    reclaim = 0
    for member in ordered[1:]:
        member["reasons"] = [_cleanup_reason(keep, member, keep_root, roots[id(member)], dup_re),
                             "可清理" if confidence == "strong" else "待确认"]
        member["recommendation"] = "可清理" if confidence == "strong" else "待确认"
        reclaim += _int(member.get("size"))
    for member in ordered:
        member["score"] = _score(member, roots[id(member)], dup_re)
        member.setdefault("recommendation",
                          "可清理" if confidence == "strong" else "待确认")
    if confidence != "strong":
        reason = "证据只有大小+时长（缺 oshash / 强校验码）：先补校验码或做 115 复核，确认后再清理"
    elif kind == "scene":
        reason = ("同一场景挂了多份文件：只保留 1 份，清理该场景里其余文件记录"
                  "（已算过的 ed2k 等校验码会转到保留项上）")
    else:
        reason = "同一份内容存在多份：保留元数据最全的一份，清理其余（跨场景的先确认场景该留哪条）"
    return {
        "key": key,
        "kind": kind,
        "scope": "scene" if kind == "scene" else "files",
        "confidence": confidence,
        "signature": _signature(ordered),
        "keep": keep,
        "members": ordered,
        "reclaim_bytes": reclaim,
        "ignored": False,
        "advice": reason,
    }


def exclude_prefixes(settings) -> List[str]:
    """重复检测的排除路径前缀（`SCRAPE_DUPLICATE_EXCLUDE_PATHS`，Stash 视角绝对路径）。"""
    raw = _setting(settings, "SCRAPE_DUPLICATE_EXCLUDE_PATHS", []) or []
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.replace("\n", ",").split(",")]
    out: List[str] = []
    for item in raw if isinstance(raw, (list, tuple)) else []:
        path = str(item or "").strip().rstrip("/")
        if path and path not in out:
            out.append(path)
    return out


def _excluded_path(path: str, prefixes: List[str]) -> bool:
    """前缀匹配（按目录边界）：`/path/to/library` 命中 `/path/to/library/a/b.mp4`，不命中 `/path/to/library2/x.mp4`。"""
    text = str(path or "")
    if not text or not prefixes:
        return False
    return any(text == prefix or text.startswith(prefix + "/") for prefix in prefixes)


def _count_excluded(rows: List[Dict[str, Any]], prefixes: List[str]) -> int:
    """这一批里被排除路径挡掉的文件数（进 stats，页面显示“排除 N 个文件”）。"""
    if not prefixes:
        return 0
    total = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        files = row.get("files") if isinstance(row.get("files"), list) else [row]
        for file in files or []:
            if _excluded_path(str((file or {}).get("path") or ""), prefixes):
                total += 1
    return total


def _confidence(cluster: List[Dict[str, Any]], base_key: str) -> str:
    """这组「同一份内容」的证据够不够硬。

    `strong`：oshash 相等（字节级指纹），或组内至少两项共享同一个强校验码（ed2k/sha1/md5）。
    `weak`：只有「大小 + 时长」撞上，没有交叉确认——可能是同一次压制换了容器、也可能
    只是同大小同长度，页面只标「疑似」，不进一键清理（`dedupe_delete.plan` 也会拦）。
    """
    if str(base_key).startswith("oshash:"):
        return "strong"
    for key in ("ed2k", "sha1", "md5"):
        seen = set()
        for member in cluster:
            value = str(member.get(key) or "").strip().lower()
            if not value:
                continue
            if value in seen:
                return "strong"
            seen.add(value)
    return "weak"


def build_groups(rows: List[Dict[str, Any]], *, settings=None,
                 tolerance: int = DEFAULT_DURATION_TOLERANCE_SEC,
                 checksums: Optional[Dict[str, Dict[str, Any]]] = None
                 ) -> List[Dict[str, Any]]:
    """把场景行 / 文件行摊成文件成员并按指纹分组（纯函数，门禁直接调它）。

    `rows` 两种形状都吃：`findScenes`（带 `files`）与 `findFiles`（带 `scenes`）。
    候选池口径在调用方（`DuplicateScanner._fetch_files`），这里只管判重本身。
    """
    tolerance = max(0, _int(tolerance, DEFAULT_DURATION_TOLERANCE_SEC))
    rows = [row for row in (rows or []) if isinstance(row, dict)]

    # 每个场景这一批里挂了几份文件：`_pick_checksum_row` 只在单文件场景才允许用场景行兜底
    scene_file_counts: Dict[str, int] = {}
    for row in rows:
        if isinstance(row.get("files"), list):
            scene_id = str(row.get("id") or "")
            if scene_id:
                scene_file_counts[scene_id] = max(1, len(row.get("files") or []))
            continue
        for scene in row.get("scenes") or []:
            scene_id = str((scene or {}).get("id") or "")
            if scene_id:
                scene_file_counts[scene_id] = scene_file_counts.get(scene_id, 0) + 1

    members: List[Dict[str, Any]] = []
    for row in rows:
        members.extend(_members_from_row(row, settings, checksums, scene_file_counts))
    if not members:
        return []
    # 排除路径：整份文件不进池子（也不会成为 keep / 可清理，页面上彻底看不见）
    prefixes = exclude_prefixes(settings)
    if prefixes:
        members = [member for member in members
                   if not _excluded_path(str(member.get("path") or ""), prefixes)]
        if not members:
            return []

    buckets: List[Tuple[str, List[Dict[str, Any]]]] = []
    oshash_buckets: Dict[str, List[Dict[str, Any]]] = {}
    for member in members:
        value = str(member.get("oshash") or "")
        if value:
            oshash_buckets.setdefault(value, []).append(member)
    for value, rows in oshash_buckets.items():
        if len(rows) >= 2:
            buckets.append((f"oshash:{value}", rows))

    # 没有 oshash 的才按「大小 + 时长」归一；有 oshash 的不进这条路（少一次误判机会）
    size_buckets: Dict[int, List[Dict[str, Any]]] = {}
    for member in members:
        if member.get("oshash"):
            continue
        duration = _float(member.get("duration"))
        if _int(member.get("size")) <= 0 or duration <= 0:
            continue
        size_buckets.setdefault(_int(member.get("size")), []).append(member)
    for size, rows in size_buckets.items():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda m: (_float(m.get("duration")), m.get("scene_id"), m["path"]))
        cluster: List[Dict[str, Any]] = []
        anchor = 0.0
        for member in rows:
            duration = _float(member.get("duration"))
            if not cluster:
                cluster, anchor = [member], duration
                continue
            if abs(duration - anchor) <= tolerance:
                cluster.append(member)
            else:
                if len(cluster) >= 2:
                    buckets.append((f"size:{size}:dur:{int(round(anchor))}", cluster))
                cluster, anchor = [member], duration
        if len(cluster) >= 2:
            buckets.append((f"size:{size}:dur:{int(round(anchor))}", cluster))

    groups: List[Dict[str, Any]] = []
    used_keys: set = set()
    for base_key, rows in buckets:
        for cluster in _split_by_checksums(rows):
            scene_ids = {str(member.get("scene_id") or "") for member in cluster}
            # 孤儿文件（scene_id 为空）之间不算「同一场景」：它们各自独立
            same_scene = len(scene_ids) == 1 and "" not in scene_ids
            key = base_key
            if same_scene:
                key = f"scene:{cluster[0]['scene_id']}"
            if key in used_keys:  # 同场景两组重复：退回指纹 key，保证忽略清单可定位
                key = base_key if base_key not in used_keys else f"{base_key}:{len(used_keys)}"
            used_keys.add(key)
            kind = "scene" if same_scene else str(base_key).split(":", 1)[0]
            group = _finalize(cluster, kind=kind, key=key, settings=settings,
                              confidence=_confidence(cluster, base_key))
            group["signature"] = _signature(cluster)
            groups.append(group)

    # 组顺序：可回收体积降序 → key 升序（翻页稳定）
    groups.sort(key=lambda g: (-_int(g.get("reclaim_bytes")), str(g.get("key"))))
    return groups


def apply_checksums(groups: List[Dict[str, Any]], hashes: Optional[Dict[str, Dict[str, Any]]],
                    *, settings=None) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """把 115 侧查到的 sha1/md5 回填进成员，再按强校验码重拆组、重排保留结论。

    - `hashes`：`{成员 path: {"sha1", "md5", "size"}}`（path 用成员里那个 Stash 路径）。
    - sha1 冲突 = 不是同一份文件 → 拆组；拆完只剩 1 条的整组丢掉（不再建议清理）。
    - 一致 → 两边的「校验码数量」拉平，靠副本命名 `(1)` 与规范根决定保留。

    返回 `(groups, stats)`，stats 里 `filled/split/dropped` 进缓存与日志，便于自查。
    """
    lookup = {str(k): v for k, v in (hashes or {}).items() if isinstance(v, dict) and v}
    stats = {"filled": 0, "split": 0, "dropped": 0}
    if not lookup:
        return list(groups), stats
    out: List[Dict[str, Any]] = []
    used: set = set()
    for group in groups:
        members = group.get("members") or []
        filled = False
        for member in members:
            row = lookup.get(str(member.get("path") or "")) or {}
            size = _int(row.get("size"))
            if size and _int(member.get("size")) and size != _int(member.get("size")):
                continue                     # 115 侧大小对不上：别拿别人的哈希凑数
            for key in ("sha1", "md5"):
                if not str(member.get(key) or "") and row.get(key):
                    member[key] = str(row[key])
                    stats["filled"] += 1
                    filled = True
        if not filled:
            out.append(group)
            used.add(str(group.get("key") or ""))
            continue
        clusters = _split_by_checksums(members)
        if not clusters:
            stats["dropped"] += 1            # 整组被哈希否掉：不是同一份文件
            continue
        if len(clusters) > 1:
            stats["split"] += 1
        for index, cluster in enumerate(clusters):
            key = str(group.get("key") or "")
            if index:
                key = f"{key}#{index + 1}"
            while key in used:
                key += "+"
            fresh = _finalize(cluster, kind=str(group.get("kind") or "scene"),
                              key=key, settings=settings,
                              confidence="strong" if str(group.get("confidence") or "") == "strong"
                              else _confidence(cluster, "checksum"))
            out.append(fresh)
            used.add(key)
    out.sort(key=lambda g: (-_int(g.get("reclaim_bytes")), str(g.get("key"))))
    return out, stats


# ── 扫描器 ───────────────────────────────────────────────────


def payload_stats(payload: Dict[str, Any], ignored_keys=None) -> Dict[str, Any]:
    """整轮扫描的汇总（含被忽略的组）：POST /scan 的返回用它。"""
    groups = payload.get("groups") or []
    stats = _summarize(groups)
    keys = set(ignored_keys or [])
    involved = {str(member.get("scene_id"))
                for group in groups for member in (group.get("members") or [])}
    stats.update({
        "scanned_at": payload.get("scanned_at") or "",
        "truncated": bool(payload.get("truncated")),
        "partial": bool(payload.get("partial")),
        "failed_pages": _int(payload.get("failed_pages")),
        "scenes": len(involved),
        "scanned_files": _int(payload.get("scanned_files")),
        "file_count": _int(payload.get("file_count")),
        "excluded_files": _int(payload.get("excluded_files")),
        "exclude_paths": list(payload.get("exclude_paths") or []),
        "ignored_count": sum(1 for group in groups if str(group.get("key")) in keys)
        if keys else 0,
        "elapsed": _float(payload.get("elapsed")),
        "verify": payload.get("verify") or {},
    })
    return stats


def _summarize(groups: List[Dict[str, Any]]) -> Dict[str, Any]:
    redundant = 0
    reclaim = 0
    weak = 0
    scene_groups = 0
    for group in groups:
        redundant += max(0, len(group.get("members") or []) - 1)
        reclaim += _int(group.get("reclaim_bytes"))
        if str(group.get("confidence") or "strong") != "strong":
            weak += 1
        if str(group.get("kind") or "") == "scene":
            scene_groups += 1
    return {"groups": len(groups), "redundant_files": redundant, "reclaim_bytes": reclaim,
            "weak_groups": weak, "scene_groups": scene_groups,
            "cross_groups": len(groups) - scene_groups}


# 队列页只用这几项：路径/体积/建议/理由。校验码、评分、stash_ids 这些是「重复文件」页
# 自己看的东西，塞进队列响应只会让 20 秒一次轮询的包变大。
_MAP_MEMBER_FIELDS = ("scene_id", "scene_title", "path", "size", "duration",
                      "recommendation", "reasons")


def _trim_group(group: Dict[str, Any], ignored: bool) -> Dict[str, Any]:
    members: List[Dict[str, Any]] = []
    for member in group.get("members") or []:
        row = {field: member.get(field) for field in _MAP_MEMBER_FIELDS}
        row["reasons"] = list(member.get("reasons") or [])
        members.append(row)
    keep = group.get("keep") or {}
    return {
        "key": str(group.get("key") or ""),
        "kind": str(group.get("kind") or ""),
        "scope": str(group.get("scope") or ("scene" if group.get("kind") == "scene" else "files")),
        "confidence": str(group.get("confidence") or "strong"),
        "signature": str(group.get("signature") or ""),
        "advice": str(group.get("advice") or ""),
        "reclaim_bytes": _int(group.get("reclaim_bytes")),
        "member_count": len(members),
        "ignored": bool(ignored),
        "keep": {"scene_id": str(keep.get("scene_id") or ""),
                 "path": str(keep.get("path") or ""),
                 "size": _int(keep.get("size"))},
        "members": members,
    }


def scene_map(payload: Optional[Dict[str, Any]], scene_ids, ignored_keys=None
              ) -> Dict[str, List[Dict[str, Any]]]:
    """`scene_id → 它所在的重复组列表`（一个场景多个 file 可能各成一组）。"""
    wanted = {str(item) for item in (scene_ids or []) if str(item or "").strip()}
    keys = set(ignored_keys or [])
    out: Dict[str, List[Dict[str, Any]]] = {}
    if not wanted or not payload:
        return out
    for group in payload.get("groups") or []:
        hit = {str(member.get("scene_id") or "") for member in (group.get("members") or [])} & wanted
        if not hit:
            continue
        trimmed = _trim_group(group, str(group.get("key") or "") in keys)
        for scene_id in sorted(hit):
            out.setdefault(scene_id, []).append(trimmed)
    return out


class DuplicateScanner:
    """单个 settings 对应一个实例（`scanner()` 里按 id(settings) 复用）。"""

    def __init__(self, settings, stash=None):
        self.settings = settings
        self.stash = stash
        self._lock = asyncio.Lock()
        self._mem: Optional[Dict[str, Any]] = None
        self._mem_ts = 0.0
        self._last_verify_skipped = 0

    # -- 缓存
    @property
    def cache_path(self) -> str:
        return cache_path(self.settings)

    def _ttl_seconds(self) -> int:
        return max(1, _int(_setting(self.settings, "SCRAPE_DUPLICATE_CACHE_MINUTES",
                                    DEFAULT_CACHE_MINUTES), DEFAULT_CACHE_MINUTES)) * 60

    def _fresh_cache(self) -> Optional[Dict[str, Any]]:
        ttl = self._ttl_seconds()
        if self._mem and (time.time() - self._mem_ts) <= ttl:
            return self._mem
        path = self.cache_path
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError) as exc:
            log.warning("[scrape] 重复检测缓存读取失败 %s：%s", path, exc)
            return None
        if _int(payload.get("schema"), -1) != CACHE_SCHEMA:
            return None
        ts = _float(payload.get("scanned_ts")) or 0.0
        if ts <= 0 or (time.time() - ts) > ttl:
            return None
        self._mem, self._mem_ts = payload, ts
        return payload

    def _write_cache(self, payload: Dict[str, Any]) -> None:
        path = self.cache_path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
        self._mem, self._mem_ts = payload, _float(payload.get("scanned_ts"))

    def invalidate(self) -> None:
        """删过文件之后调用：内存与磁盘缓存一起丢掉，下一次 `ensure()/view()` 必然重扫。

        不能就地改缓存成员：`reclaim_bytes`、`advice`、`signature` 都是按整组算出来的，
        只删成员会得到「组还在、可回收体积还是旧数」的自相矛盾状态。
        """
        self._mem, self._mem_ts = None, 0.0
        try:
            os.remove(self.cache_path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("[scrape] 重复检测缓存删除失败 %s：%s", self.cache_path, exc)

    # -- 取数
    async def _video_regex(self) -> str:
        return video_regex(video_exts(self.settings))

    async def _page(self, page: int, per_page: int) -> Dict[str, Any]:
        if self.stash is None:
            raise RuntimeError("scrape runtime 缺少 stash 客户端")
        regex = video_regex(video_exts(self.settings))
        data = await self.stash.query(FILES_QUERY, {
            "file_filter": {"path": {"value": regex, "modifier": "MATCHES_REGEX"}},
            "page": page,
            "per": per_page,
        })
        return ((data or {}).get("findFiles") or {})

    async def _count(self) -> int:
        if self.stash is None:
            raise RuntimeError("scrape runtime 缺少 stash 客户端")
        regex = video_regex(video_exts(self.settings))
        data = await self.stash.query(COUNT_QUERY, {
            "file_filter": {"path": {"value": regex, "modifier": "MATCHES_REGEX"}},
        })
        return _int(((data or {}).get("findFiles") or {}).get("count"))

    async def _fetch_files(self) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """全库视频文件（含孤儿）→ `(文件行, {count, truncated})`。

        先数条数，量不大就 `per_page: -1` **一次拿全**（Stash 不分页，2.9 万文件 6.5s）；
        超过 `SINGLE_SHOT_MAX` 才按 `PAGE_SIZE` 分页。别退回 250 条/页：深 offset 分页
        每页 1.4s，118 页就是 50 秒。
        """
        limit = max(1, _int(_setting(self.settings, "SCRAPE_DUPLICATE_MAX_SCENES",
                                     DEFAULT_MAX_FILES), DEFAULT_MAX_FILES))
        count = await self._count()
        if count <= 0:
            return [], {"count": 0, "truncated": False}

        if count <= SINGLE_SHOT_MAX:
            # 一次全拿再按 limit 截断：limit 是「用多少条分组」的上限，不是分页大小的依据
            bundle = await self._page(1, -1)
            rows = list(bundle.get("files") or [])
            return rows[:limit], {"count": count, "truncated": len(rows) > limit}

        first = await self._page(1, PAGE_SIZE)
        rows = list(first.get("files") or [])
        failed_pages = 0
        pages = min((count + PAGE_SIZE - 1) // PAGE_SIZE, (limit + PAGE_SIZE - 1) // PAGE_SIZE)
        if pages > 1:
            sem = asyncio.Semaphore(MAX_CONCURRENT_PAGES)

            async def fetch(number: int):
                async with sem:
                    try:
                        return number, await self._page(number, PAGE_SIZE)
                    except Exception as exc:  # noqa: BLE001 —— 单页失败不该让整轮白跑
                        log.warning("[scrape] 重复检测第 %d 页失败：%s", number, exc)
                        return number, {}

            results = await asyncio.gather(*(fetch(n) for n in range(2, pages + 1)))
            for _number, data in sorted(results, key=lambda item: item[0]):
                if not data:
                    failed_pages += 1
                    continue
                rows.extend(data.get("files") or [])
        truncated = count > limit or len(rows) > limit
        rows = rows[:limit]
        return rows, {"count": count, "truncated": truncated, "failed_pages": failed_pages}

    def _checksums(self, rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """一次线程里查完：`{"scenes": {sid: row}, "files": {cd2_path: row}}`。

        **按文件优先**：每个文件自己的 ed2k/sha1 用它自己那条 cd2 记录，别拿同场景另一份
        文件的哈希凑数（实测：`(1)` 副本自身没有 ed2k/sha1、原件有，只看场景行会把证据
        算到副本头上，保留结论就反了）。场景行只在「这个场景这一批里只有 1 份文件」时兜底，
        用来覆盖 cd2 路径换算不出来/路径刚搬过的情况。
        """
        db = os.path.join(_config_dir(self.settings), "checksums", "checksums.db")
        if not rows or not os.path.exists(db):
            return {"scenes": {}, "files": {}}
        try:
            from .checksums import ChecksumStore
            store = ChecksumStore(self.settings)
        except Exception as exc:  # noqa: BLE001 —— 校验码库坏了也要能出建议
            log.warning("[scrape] 校验码库打开失败：%s", exc)
            return {"scenes": {}, "files": {}}
        try:
            out: Dict[str, Dict[str, Dict[str, Any]]] = {"scenes": {}, "files": {}}
            counts: Dict[str, int] = {}
            for row in rows:
                for scene in (row.get("scenes") or []) if "scenes" in row else []:
                    scene_id = str((scene or {}).get("id") or "")
                    if scene_id:
                        counts[scene_id] = counts.get(scene_id, 0) + 1
                if "files" in row:            # 场景行：单文件场景直接用场景行
                    scene_id = str(row.get("id") or "")
                    if scene_id:
                        counts.setdefault(scene_id, max(1, len(row.get("files") or [])))
            for row in rows:
                files = row.get("files") or []
                if "files" in row:
                    files = list(files)
                else:
                    files = [row]
                for file in files:
                    cd2 = _cd2(self.settings, str(file.get("path") or ""))
                    if not cd2:
                        continue
                    file_row = store.get_by_cd2_path(cd2)
                    if file_row:
                        out["files"][cd2] = file_row
            for scene_id, count in counts.items():
                if count > 1:
                    continue                  # 多文件场景：只有文件行可信
                scene_row = store.get_by_scene(scene_id)
                if scene_row:
                    out["scenes"][scene_id] = scene_row
            return out
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 校验码库查询失败：%s", exc)
            return {"scenes": {}, "files": {}}
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    # -- 115 复核（只查重复组里缺强校验码的成员）

    def _lookup_hashes(self, groups: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        # 没配 CD2 就别去连（门禁/本机 dev 跑时 CD2_GRPC 为空，连了要白等超时）
        if not str(_setting(self.settings, "CD2_GRPC", "") or "").strip():
            return {}
        limit = max(0, _int(_setting(self.settings, "SCRAPE_DUPLICATE_VERIFY_MAX",
                                     DEFAULT_VERIFY_MAX), DEFAULT_VERIFY_MAX))
        wanted: List[Tuple[str, Dict[str, Any]]] = []
        for group in groups:
            for member in group.get("members") or []:
                if _checksum_points(member):
                    continue
                cd2 = _cd2(self.settings, str(member.get("path") or ""))
                if cd2:
                    wanted.append((cd2, member))
        total_wanted = len(wanted)
        wanted = wanted[:limit]
        self._last_verify_skipped = max(0, total_wanted - len(wanted))
        if not wanted:
            return {}
        try:
            from .checksums import ChecksumStore, lookup_hashes
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 115 校验码：模块加载失败：%s", exc)
            return {}
        try:
            picked = lookup_hashes(self.settings, [cd2 for cd2, _ in wanted])
        except Exception as exc:  # noqa: BLE001 —— 115 不可用就退回只靠 oshash
            log.warning("[scrape] 115 校验码：查询失败：%s", exc)
            return {}
        if picked:
            self._persist_hashes(ChecksumStore, wanted, picked)
        # 回给 `apply_checksums` 的键必须是成员里的 Stash 路径（picked 的键是 115 视角路径）
        return {str(member.get("path") or ""): picked[cd2]
                for cd2, member in wanted if cd2 in picked}

    def _persist_hashes(self, store_cls, wanted: List[Tuple[str, Dict[str, Any]]],
                        hashes: Dict[str, Dict[str, Any]], ) -> None:
        """把 115 侧 sha1/md5 写回校验码库（`source=cd2-verify`），下次扫描直接命中。"""
        db = os.path.join(_config_dir(self.settings), "checksums", "checksums.db")
        if not os.path.exists(db):
            return
        try:
            store = store_cls(self.settings)
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 115 校验码：校验码库打开失败：%s", exc)
            return
        try:
            for cd2, member in wanted:
                row = hashes.get(cd2) or {}
                if not row.get("sha1") and not row.get("md5"):
                    continue
                size = _int(member.get("size"))
                if _int(row.get("size")) and size and _int(row.get("size")) != size:
                    continue
                store.upsert(cd2, str(member.get("scene_id") or ""), size,
                             {"sha1": row.get("sha1") or "", "md5": row.get("md5") or "",
                              "oshash": member.get("oshash") or "",
                              "phash": member.get("phash") or ""},
                             source="cd2-verify")
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 115 校验码：回写失败：%s", exc)
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    # -- 对外
    async def scan(self, force: bool = False) -> Dict[str, Any]:
        async with self._lock:
            if not force:
                cached = self._fresh_cache()
                if cached:
                    return cached
            started = time.time()
            rows, info = await self._fetch_files()
            checksums = await asyncio.to_thread(self._checksums, rows)
            tolerance = _int(_setting(self.settings, "SCRAPE_DUPLICATE_DURATION_TOLERANCE_SEC",
                                      DEFAULT_DURATION_TOLERANCE_SEC),
                             DEFAULT_DURATION_TOLERANCE_SEC)
            groups = build_groups(rows, settings=self.settings, tolerance=tolerance,
                                  checksums=checksums)
            verify = {"enabled": _bool_setting(self.settings, "SCRAPE_DUPLICATE_VERIFY_115", True),
                      "looked": 0, "filled": 0, "split": 0, "dropped": 0, "skipped": 0}
            self._last_verify_skipped = 0
            if verify["enabled"] and groups:
                try:
                    hashes = await asyncio.to_thread(self._lookup_hashes, groups)
                    verify["looked"] = len(hashes)
                    verify["skipped"] = int(getattr(self, "_last_verify_skipped", 0) or 0)
                    groups, applied = apply_checksums(groups, hashes, settings=self.settings)
                    verify.update(applied)
                except Exception as exc:  # noqa: BLE001 —— 复核失败退回只靠 oshash，不阻断扫描
                    log.warning("[scrape] 115 复核失败（本轮按 oshash 结论）：%s", exc)
            now = time.time()
            prefixes = exclude_prefixes(self.settings)
            payload = {
                "schema": CACHE_SCHEMA,
                "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                "scanned_ts": now,
                "elapsed": round(now - started, 2),
                "scanned_files": len(rows),
                "file_count": info.get("count") or len(rows),
                "excluded_files": _count_excluded(rows, prefixes),
                "exclude_paths": prefixes,
                "truncated": bool(info.get("truncated")),
                "partial": bool(info.get("failed_pages")),
                "failed_pages": _int(info.get("failed_pages")),
                "checksums": len(checksums.get("scenes") or {}) + len(checksums.get("files") or {}),
                "verify": verify,
                "groups": groups,
            }
            self._write_cache(payload)
            log.info("[scrape] 重复检测完成：%d 文件 / %d 组（疑似 %d）/ %.1fs"
                     "（115 复核 查 %d 填 %d 拆 %d 弃 %d）%s",
                     len(rows), len(groups), _summarize(groups).get("weak_groups") or 0,
                     payload["elapsed"], verify["looked"],
                     verify["filled"], verify["split"], verify["dropped"],
                     "（已截断）" if payload["truncated"] else "")
            return payload

    async def ensure(self) -> Dict[str, Any]:
        cached = self._fresh_cache()
        return cached if cached else await self.scan(force=False)

    # -- 统一接口（API 层只认这几个方法；自由函数留在模块内部）
    def ignored_keys(self) -> set:
        return {str(key) for key in load_ignored(self.settings)}

    def ignore(self, key: str, ignored: bool = True) -> Dict[str, Any]:
        """加入/移出忽略清单并落盘（view/map 读清单时现算，无需重扫）。"""
        wanted = str(key or "").strip()
        if not wanted:
            raise ValueError("key 不能为空")
        keys = set(load_ignored(self.settings))
        if ignored:
            keys.add(wanted)
        else:
            keys.discard(wanted)
        saved = save_ignored(self.settings, sorted(keys))
        return {"key": wanted, "ignored": bool(ignored), "ignored_count": len(saved)}

    def stats_for(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """负载统计（带忽略清单）。payload 缺省读当前缓存。"""
        if payload is None:
            payload = self._fresh_cache() or load_cache(self.settings)[0] or {}
        return payload_stats(payload, load_ignored(self.settings))

    async def report(self, *, refresh: bool = False, ignored: bool = False,
                     page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        """`GET /duplicates` 的完整口径：refresh 强制重扫；首次无缓存才扫；过期只标 stale。"""
        if refresh:
            await self.scan(force=True)
        else:
            cached, _fresh = load_cache(self.settings)
            if cached is None:
                await self.scan(force=False)
        return self.view(ignored=bool(ignored), page=page, page_size=page_size)

    async def find_group(self, key: str) -> Dict[str, Any]:
        """按 key 找缓存里的组；找不到（可能刚被删）强制重扫一次再找，仍没有抛 KeyError。"""
        wanted = str(key or "").strip()
        payload = await self.ensure()
        group = next((row for row in (payload.get("groups") or [])
                      if str(row.get("key")) == wanted), None)
        if group is None:
            payload = await self.scan(force=True)
            group = next((row for row in (payload.get("groups") or [])
                          if str(row.get("key")) == wanted), None)
        if group is None:
            raise KeyError(wanted)
        return group

    async def refresh_after_delete(self, deleted: bool) -> Optional[Dict[str, Any]]:
        """删除成功后作废缓存并重扫，返回新 stats；没有实际删除返回 None。"""
        if not deleted:
            return None
        self.invalidate()
        fresh = await self.scan(force=True)
        return payload_stats(fresh, load_ignored(self.settings))

    def map_for_scenes(self, scene_ids, *, limit: int = 200) -> Dict[str, Any]:
        """队列页用：**只读缓存，绝不触发扫描**（同步版，测试/同步调用用）。

        队列 5–20 秒轮询一次，而一次扫描要把全库 ~2.9 万个视频文件翻一遍；这里过期也不
        重扫，只把 `stale` 标出来让人在「重复文件」页手动扫。`ignored` 随组返回，
        由前端决定要不要提示（已忽略的组不该再在队列里催）。
        """
        payload = self._mem
        fresh = bool(payload) and (time.time() - self._mem_ts) <= self._ttl_seconds()
        if payload is None:
            payload, fresh = load_cache(self.settings)
            if payload:
                self._mem = payload
                self._mem_ts = _float((payload or {}).get("scanned_ts"))
        return self._map_payload(payload, fresh, scene_ids, limit=limit)

    async def map_for_scenes_async(self, scene_ids, *, limit: int = 200) -> Dict[str, Any]:
        """异步版（API 路由用）：缓存读盘放线程里，读完回填 `_mem`，不再每轮整文件解析。"""
        if self._mem is None:
            try:
                payload, ts = await asyncio.to_thread(load_cache, self.settings)
            except Exception as exc:  # noqa: BLE001
                log.warning("[scrape] 重复检测缓存读取失败：%s", exc)
                payload, ts = None, 0.0
            if payload:
                self._mem, self._mem_ts = payload, _float(ts)
        fresh = bool(self._mem) and (time.time() - self._mem_ts) <= self._ttl_seconds()
        return self._map_payload(self._mem, fresh, scene_ids, limit=limit)

    def _map_payload(self, payload, fresh: bool, scene_ids, *, limit: int = 200) -> Dict[str, Any]:
        ids: List[str] = []
        for item in scene_ids or []:
            value = str(item or "").strip()
            if value and value not in ids:
                ids.append(value)
        truncated = len(ids) > limit
        ids = ids[:limit]
        ignored_keys = load_ignored(self.settings)
        groups = scene_map(payload, ids, ignored_keys)
        stats = payload_stats(payload or {}, ignored_keys)
        return {
            "scanned_at": (payload or {}).get("scanned_at") or "",
            "scanned_ts": _float((payload or {}).get("scanned_ts")),
            "cached": bool(payload),
            "stale": bool(payload) and not fresh,
            "truncated": truncated,
            "requested": len(ids),
            "found": len(groups),
            "stats": stats,
            "groups": groups,
        }

    def view(self, *, ignored: bool = False, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        payload = self._fresh_cache()
        if payload is None:
            # 过期缓存也要能展示（页面 GET 不再触发全库扫描）：从磁盘读出来并标 stale
            disk, _fresh = load_cache(self.settings)
            if disk is not None:
                self._mem, self._mem_ts = disk, _float(disk.get("scanned_ts"))
            payload = disk or self._mem or {
                "groups": [], "scanned_at": "", "truncated": False, "scanned_files": 0,
            }
        ignored_keys = set(load_ignored(self.settings))
        groups: List[Dict[str, Any]] = payload.get("groups") or []
        for group in groups:
            group["ignored"] = str(group.get("key")) in ignored_keys
        ignored_count = sum(1 for group in groups if group.get("ignored"))
        visible = [group for group in groups if bool(group.get("ignored")) == bool(ignored)]
        size = max(1, min(200, _int(page_size, 20) or 20))
        page = max(1, _int(page, 1) or 1)
        total = len(visible)
        pages = max(1, (total + size - 1) // size)
        start = (page - 1) * size
        stats = _summarize(visible)
        involved = {str(member.get("scene_id"))
                    for group in visible for member in (group.get("members") or [])
                    if str(member.get("scene_id") or "")}
        ts = _float(payload.get("scanned_ts"))
        stale = bool(ts) and (time.time() - ts) > self._ttl_seconds()
        stats.update({
            "scanned_at": payload.get("scanned_at") or "",
            "truncated": bool(payload.get("truncated")),
            "partial": bool(payload.get("partial")),
            "failed_pages": _int(payload.get("failed_pages")),
            "scenes": len(involved),
            "scanned_files": _int(payload.get("scanned_files")),
            "file_count": _int(payload.get("file_count")),
            "excluded_files": _int(payload.get("excluded_files")),
            "exclude_paths": list(payload.get("exclude_paths") or []),
            "ignored_count": ignored_count,
            "elapsed": _float(payload.get("elapsed")),
            "verify": payload.get("verify") or {},
        })
        return {"items": visible[start:start + size], "total": total, "page": page,
                "page_size": size, "pages": pages, "stats": stats,
                "cached": bool(ts), "stale": stale}


# ── 实例注册（按 settings 复用，避免每请求重扫） ──────────────

_SCANNERS: Dict[int, DuplicateScanner] = {}


def scanner(settings, stash=None) -> DuplicateScanner:
    key = id(settings)
    current = _SCANNERS.get(key)
    if current is None or current.settings is not settings:
        current = DuplicateScanner(settings, stash)
        _SCANNERS[key] = current
    elif stash is not None:
        current.stash = stash
    return current
