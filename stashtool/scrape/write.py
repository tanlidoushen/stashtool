"""写库：标签解析、工作室/演员 create-or-find、场景 sceneUpdate。

口径（docs/96 §3.6）：
- 标签：名称走本地别名表归一，缺的才新建；只加不删；
- 演员：保留场景现有演员，按合并结果增量补；
- 工作室：stash_id 优先、名称其次；场景挂主工作室，其余独立回填（不挂场景）；
- 场景：一次 `sceneUpdate` 写全 title/date/details/director/studio/performers/tags/urls/cover/stash_ids。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..stash.client import StashError

log = logging.getLogger("stashtool.scrape.write")


class ScrapeWriteError(RuntimeError):
    pass


# ── 名称唯一性冲突降级 ────────────────────────────────────
#
# Stash 的硬校验（pkg/studio/validate.go）：工作室**别名**不许等于另一个工作室的**名字**，
# 标签/演员同名同理。远端库常有「别名其实是本地某个独立实体名」的情况（实例：stashdb 的
# Natasha Teen Productions 别名 NatashaTeenFilms，而本地恰好有一个同名工作室），
# 命中时去掉可选字段重试，不能因此把整条刮削判失败。
_CONFLICT_HINTS = ("already exists", "is used as alias")


def _name_conflict(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(hint in text for hint in _CONFLICT_HINTS)


def _dedupe_aliases(name: str, aliases: Sequence[str]) -> List[str]:
    """别名去掉「等于本站名」和「彼此重复」的项。

    Stash 的 `performer.ValidateAliases` 会回 `performer contains duplicate alias 'X'`
    （与 name 同名的别名也算重复），这类数据在远端库很常见，写进去等于白白丢掉整个演员。
    """
    out: List[str] = []
    seen = {str(name or "").strip().lower()}
    for alias in aliases or []:
        label = str(alias or "").strip()
        key = label.lower()
        if not label or key in seen:
            continue
        seen.add(key)
        out.append(label)
    return out


# ── 标签索引 ─────────────────────────────────────────────

_TAG_CACHE: Dict[str, Any] = {"ts": 0.0, "by_name": {}, "raw": []}
_TAG_TTL = 120.0


def invalidate_tags() -> None:
    _TAG_CACHE.update({"ts": 0.0, "by_name": {}, "raw": []})


async def _tag_index(stash, *, force: bool = False) -> Dict[str, str]:
    now = time.time()
    if not force and _TAG_CACHE["by_name"] and now - float(_TAG_CACHE["ts"]) < _TAG_TTL:
        return dict(_TAG_CACHE["by_name"])
    data = await stash.query("query { findTags(filter: {per_page: -1}) { tags { id name aliases } } }")
    rows = (((data or {}).get("findTags") or {}).get("tags") or [])
    mapping: Dict[str, str] = {}
    for row in rows:
        tid = str(row.get("id"))
        for label in [row.get("name")] + list(row.get("aliases") or []):
            key = str(label or "").strip().lower()
            if key and key not in mapping:
                mapping[key] = tid
    _TAG_CACHE.update({"ts": now, "by_name": mapping, "raw": rows})
    return dict(mapping)


async def create_tag(stash, name: str) -> Optional[str]:
    data = await stash.query(
        "mutation($input: TagCreateInput!) { tagCreate(input: $input) { id } }",
        {"input": {"name": name}})
    row = (data or {}).get("tagCreate") or {}
    tid = str(row.get("id") or "")
    if tid:
        invalidate_tags()
        return tid
    return None


async def ensure_tag_ids(stash, names: Sequence[str]) -> List[str]:
    """名称 → 本地标签 id（别名命中即复用；缺的新建）。顺序按入参。"""
    mapping = await _tag_index(stash)
    out: List[str] = []
    for name in names:
        label = str(name or "").strip()
        if not label:
            continue
        tid = mapping.get(label.lower())
        if not tid:
            try:
                tid = await create_tag(stash, label)
            except StashError as exc:
                if not _name_conflict(exc):
                    raise
                # 名字被别处的别名占住（或索引过期）：强制重读一次再查，仍没有就跳过这个标签
                log.warning("[scrape] 标签 %s 冲突，重读索引：%s", label, exc)
                mapping = await _tag_index(stash, force=True)
                tid = mapping.get(label.lower())
                if not tid:
                    log.warning("[scrape] 标签 %s 建不了（%s），跳过", label, exc)
                    continue
            if tid:
                mapping[label.lower()] = tid
        if tid and tid not in out:
            out.append(tid)
    return out


# ── 工作室 ─────────────────────────────────────────────

_STUDIO_BY_STASH = """
query($f: StudioFilterType) {
  findStudios(studio_filter: $f, filter: {per_page: 5}) {
    count studios { id name urls image_path aliases stash_ids { endpoint stash_id } parent_studio { id } }
  }
}
"""

_STUDIO_CREATE = "mutation($input: StudioCreateInput!) { studioCreate(input: $input) { id } }"
_STUDIO_UPDATE = "mutation($input: StudioUpdateInput!) { studioUpdate(input: $input) { id } }"


async def _send_studio(stash, mutation: str, inp: Dict[str, Any], *, what: str) -> Dict[str, Any]:
    """工作室写入；别名撞别的室名时丢掉别名重试一次（Stash 的别名唯一性校验）。"""
    try:
        return await stash.query(mutation, {"input": inp})
    except StashError as exc:
        aliases = inp.get("aliases")
        if not aliases or not _name_conflict(exc):
            raise
        log.warning("[scrape] 工作室 %s 的别名 %s 冲突，丢弃别名重试：%s", what, aliases, exc)
        retry = {key: value for key, value in inp.items() if key != "aliases"}
        return await stash.query(mutation, {"input": retry})


async def find_studio(stash, *, name: str = "", endpoint: str = "", stash_id: str = "") -> Optional[Dict[str, Any]]:
    if stash_id and endpoint:
        flt = {"stash_id_endpoint": {"endpoint": endpoint, "stash_id": stash_id,
                                     "modifier": "EQUALS"}}
    elif name:
        flt = {"name": {"value": name, "modifier": "EQUALS"}}
    else:
        return None
    data = await stash.query(_STUDIO_BY_STASH, {"f": flt})
    rows = (((data or {}).get("findStudios") or {}).get("studios") or [])
    return rows[0] if rows else None


async def create_or_find_studio(stash, studio: Dict[str, Any], *, attach: bool = True) -> Optional[str]:
    name = str(studio.get("name") or "").strip()
    if not name:
        return None
    stash_ids = [row for row in (studio.get("stash_ids") or []) if row.get("endpoint") and row.get("stash_id")]
    existing = None
    for row in stash_ids:
        existing = await find_studio(stash, endpoint=row["endpoint"], stash_id=row["stash_id"])
        if existing:
            break
    if not existing:
        existing = await find_studio(stash, name=name)
    if existing:
        await _fill_studio(stash, existing, studio)
        return str(existing.get("id"))
    inp: Dict[str, Any] = {"name": name}
    for key in ("urls", "details", "image"):
        if studio.get(key):
            inp[key] = studio[key]
    if studio.get("aliases"):
        inp["aliases"] = studio["aliases"]
    if stash_ids:
        inp["stash_ids"] = stash_ids
    parent = studio.get("parent") or {}
    if parent.get("name"):
        parent_id = await create_or_find_studio(stash, {
            "name": parent["name"],
            "stash_ids": [{"endpoint": (studio.get("stash_ids") or [{}])[0].get("endpoint"),
                           "stash_id": parent.get("remote_site_id")}]
            if parent.get("remote_site_id") else [],
        })
        if parent_id:
            inp["parent_id"] = parent_id
    data = await _send_studio(stash, _STUDIO_CREATE, inp, what=name)
    sid = str(((data or {}).get("studioCreate") or {}).get("id") or "")
    if sid:
        log.info("[scrape] 新建工作室 %s", name)
    return sid or None


async def _fill_studio(stash, existing: Dict[str, Any], studio: Dict[str, Any]) -> None:
    """已有工作室：只补缺（stash_ids / urls / 图片 / 别名 / 上级），不覆盖。"""
    inp: Dict[str, Any] = {"id": existing.get("id")}
    known = {(r.get("endpoint"), r.get("stash_id")) for r in (existing.get("stash_ids") or [])}
    add_ids = [r for r in (studio.get("stash_ids") or [])
               if (r.get("endpoint"), r.get("stash_id")) not in known]
    if add_ids:
        inp["stash_ids"] = list(existing.get("stash_ids") or []) + add_ids
    if not existing.get("urls") and studio.get("urls"):
        inp["urls"] = studio["urls"]
    if not existing.get("image_path") and studio.get("image"):
        inp["image"] = studio["image"]
    if not existing.get("aliases") and studio.get("aliases"):
        inp["aliases"] = studio["aliases"]
    if not existing.get("parent_studio") and (studio.get("parent") or {}).get("name"):
        parent = studio["parent"]
        parent_id = await create_or_find_studio(stash, {
            "name": parent["name"],
            "stash_ids": [{"endpoint": (studio.get("stash_ids") or [{}])[0].get("endpoint"),
                           "stash_id": parent.get("remote_site_id")}]
            if parent.get("remote_site_id") else [],
        })
        if parent_id:
            inp["parent_id"] = parent_id
    if len(inp) <= 1:
        return
    await _send_studio(stash, _STUDIO_UPDATE, inp, what=str(existing.get("name") or existing.get("id")))


# ── 演员 ─────────────────────────────────────────────

# 查询字段必须覆盖 `_fill_performer` 会补的全部单值字段，否则「缺失才补」永远判不出缺失
# （漏一个字段 = 那个字段永远补不上，且不会报错）。
_PERFORMER_BY_STASH = """
query($f: PerformerFilterType) {
  findPerformers(performer_filter: $f, filter: {per_page: 5}) {
    count performers {
      id name urls alias_list image_path stash_ids { endpoint stash_id }
      gender birthdate death_date country measurements ethnicity eye_color hair_color
      height_cm fake_tits career_start career_end tattoos piercings disambiguation details
    }
  }
}
"""


async def find_performer(stash, *, name: str = "", endpoint: str = "", stash_id: str = "") -> Optional[Dict[str, Any]]:
    if stash_id and endpoint:
        flt = {"stash_id_endpoint": {"endpoint": endpoint, "stash_id": stash_id,
                                     "modifier": "EQUALS"}}
    elif name:
        flt = {"name": {"value": name, "modifier": "EQUALS"}}
    else:
        return None
    data = await stash.query(_PERFORMER_BY_STASH, {"f": flt})
    rows = (((data or {}).get("findPerformers") or {}).get("performers") or [])
    return rows[0] if rows else None


def _performer_input(performer: Dict[str, Any]) -> Dict[str, Any]:
    inp: Dict[str, Any] = {"name": performer.get("name")}
    for key in ("gender", "birthdate", "death_date", "country", "ethnicity", "eye_color",
                "hair_color", "measurements", "fake_tits", "tattoos", "piercings", "details"):
        if performer.get(key):
            inp[key] = performer[key]
    if performer.get("height"):
        try:
            inp["height_cm"] = int(float(performer["height"]))
        except (TypeError, ValueError):
            pass
    aliases = _dedupe_aliases(str(performer.get("name") or ""), performer.get("aliases") or [])
    if aliases:
        inp["alias_list"] = aliases
    if performer.get("urls"):
        inp["urls"] = list(performer["urls"])
    image = performer.get("image") or ((performer.get("images") or [None])[0])
    if image:
        inp["image"] = image
    stash_ids = [r for r in (performer.get("_stash_ids") or []) if r.get("endpoint") and r.get("stash_id")]
    if stash_ids:
        inp["stash_ids"] = stash_ids
    return inp


async def create_or_find_performer(stash, performer: Dict[str, Any]) -> Optional[str]:
    name = str(performer.get("name") or "").strip()
    if not name:
        return None
    stash_ids = [r for r in (performer.get("_stash_ids") or []) if r.get("endpoint") and r.get("stash_id")]
    existing = None
    for row in stash_ids:
        existing = await find_performer(stash, endpoint=row["endpoint"], stash_id=row["stash_id"])
        if existing:
            break
    if not existing:
        existing = await find_performer(stash, name=name)
    if existing:
        await _fill_performer(stash, existing, performer)
        return str(existing.get("id"))
    inp = _performer_input(performer)
    inp.pop("stash_ids", None)
    if stash_ids:
        inp["stash_ids"] = stash_ids
    data = await stash.query(
        "mutation($input: PerformerCreateInput!) { performerCreate(input: $input) { id } }",
        {"input": inp})
    pid = str(((data or {}).get("performerCreate") or {}).get("id") or "")
    if pid:
        log.info("[scrape] 新建演员 %s", name)
    return pid or None


async def _fill_performer(stash, existing: Dict[str, Any], performer: Dict[str, Any]) -> None:
    """把远端的演员资料补进已有演员（scanner `update_performer_full` 口径）。

    政策（与 `stash-webhook-scanner/app/stash/performer.py` 对齐）：
    - `stash_ids`：**新值权威覆盖同 endpoint**（顺带清掉同 endpoint 的多值脏数据），
      新值没带的 endpoint 原样保留（别把另一站的 id 抹掉）；
    - `urls` / 别名：并集（已有值不会被新值顶掉）；别名写前过 `_dedupe_aliases`，
      否则 Stash 的 `performer.ValidateAliases` 会整条拒绝（等于这位演员一个字段都没进库）；
    - 单值字段：只在本地为空时补，已有值一律不动（用户手改过的资料不被覆盖）；
    - 封面：`image_path` 为空才补。

    早先这里只补 9 个字段、且 `urls`/别名仅「原本为空」才写，等于远端多出来的社交链接、
    别名、假胸、职业生涯、身高、简介全丢——scanner 早就补全了这几项，这里补齐。
    """
    if not existing.get("id"):
        return
    inp: Dict[str, Any] = {"id": existing.get("id")}
    name = str(existing.get("name") or performer.get("name") or "").strip()

    # ── stash_ids：新值覆盖同 endpoint，保留 new 没有的 endpoint ──
    incoming = [r for r in (performer.get("_stash_ids") or [])
                if r.get("endpoint") and r.get("stash_id")]
    if incoming:
        old_rows = [r for r in (existing.get("stash_ids") or []) if r.get("endpoint")]
        old_map: Dict[str, str] = {}
        old_dupes = False
        for row in old_rows:
            endpoint = str(row["endpoint"])
            if endpoint in old_map:
                old_dupes = True          # 同 endpoint 挂了多个 id：脏数据，顺手清掉
            old_map[endpoint] = str(row["stash_id"])
        new_map = {str(r["endpoint"]): str(r["stash_id"]) for r in incoming}
        merged: Dict[str, str] = {ep: sid for ep, sid in old_map.items() if ep not in new_map}
        merged.update(new_map)
        if merged != old_map or old_dupes:
            inp["stash_ids"] = [{"endpoint": ep, "stash_id": sid} for ep, sid in merged.items()]

    # ── urls：并集 ──
    if performer.get("urls"):
        current = [str(u) for u in (existing.get("urls") or []) if str(u).strip()]
        seen = {u.rstrip("/").lower() for u in current}
        merged_urls = list(current)
        for url in performer["urls"]:
            value = str(url or "").strip()
            if not value or value.rstrip("/").lower() in seen:
                continue
            seen.add(value.rstrip("/").lower())
            merged_urls.append(value)
        if merged_urls != current:
            inp["urls"] = merged_urls

    # ── 别名：并集 + 去重（Stash 会因「别名等于本站名 / 别名重复」整条拒绝） ──
    if performer.get("aliases"):
        current = [str(a) for a in (existing.get("alias_list") or []) if str(a).strip()]
        merged_aliases = _dedupe_aliases(name, current + [str(a) for a in performer["aliases"]])
        if merged_aliases != current:
            inp["alias_list"] = merged_aliases

    # ── 封面：缺才补 ──
    if not existing.get("image_path"):
        image = performer.get("image") or ((performer.get("images") or [None])[0])
        if image:
            inp["image"] = image

    # ── 单值字段：缺才补 ──
    for key in ("gender", "birthdate", "death_date", "country", "measurements", "ethnicity",
                "eye_color", "hair_color", "fake_tits", "career_start", "career_end",
                "tattoos", "piercings", "disambiguation", "details"):
        if not existing.get(key) and performer.get(key):
            inp[key] = performer[key]
    if not existing.get("height_cm") and performer.get("height"):
        try:
            inp["height_cm"] = int(float(performer["height"]))
        except (TypeError, ValueError):
            pass

    if len(inp) <= 1:
        return
    await stash.query(
        "mutation($input: PerformerUpdateInput!) { performerUpdate(input: $input) { id } }",
        {"input": inp})
    log.info("[scrape] 演员补充 %d 项：%s", len(inp) - 1, name or existing.get("id"))


# ── 场景 ─────────────────────────────────────────────

_SCENE_UPDATE = "mutation($input: SceneUpdateInput!) { sceneUpdate(input: $input) { id } }"

# Stash 删/并标签后本进程的标签缓存会过期 → sceneUpdate 报外键失败（整次更新回滚）。
# 判据只认这一句（与 scanner `update.py` 同款），别的错误照旧上抛。
_FOREIGN_KEY_HINT = "foreign key constraint failed"


async def _scene_update_with_tag_retry(stash, inp: Dict[str, Any], *, scene: Dict[str, Any],
                                       tag_names: Sequence[str], note=None) -> Any:
    """发 `sceneUpdate`；撞标签外键失败时重读标签索引、重算 tag_ids，再试**一次**。

    实测场景（scanner #27）：进程跑了一整天没重启，期间用户在 Stash UI 里整理/合并了标签，
    手里的 tag id 已不存在 → `INSERT INTO scenes_tags ... FOREIGN KEY constraint failed`，
    整次更新回滚（标题/演员/标签全空）。worker 的三次重试都在 120s 缓存窗口内，必然继续失败。
    """
    try:
        return await stash.query(_SCENE_UPDATE, {"input": inp})
    except StashError as exc:
        if _FOREIGN_KEY_HINT not in str(exc).lower():
            raise
        log.warning("[scrape] sceneUpdate 撞外键（标签缓存过期），重读索引后重试一次：%s", exc)
        invalidate_tags()
        retry_ids = [str(t["id"]) for t in (scene.get("tags") or []) if t.get("id")]
        for tid in await ensure_tag_ids(stash, list(tag_names)):
            if tid not in retry_ids:
                retry_ids.append(tid)
        if retry_ids:
            inp = dict(inp, tag_ids=retry_ids)
        else:
            inp = {k: v for k, v in inp.items() if k != "tag_ids"}
        if note:
            note("标签缓存过期（Stash 侧整理过标签），已重读索引重试一次")
        return await stash.query(_SCENE_UPDATE, {"input": inp})


async def write_scene(stash, scene: Dict[str, Any], merged: Dict[str, Any], *,
                      add_tag: str = "欧美制作", cover_url: str = "",
                      progress=None) -> Dict[str, Any]:
    """把合并结果写回场景；返回摘要（供事件流水与 TG 通知）。"""
    scene_id = str(scene.get("id"))
    if not scene_id:
        raise ScrapeWriteError("场景 id 为空")

    def note(message: str) -> None:
        if progress:
            progress(message)

    # 1) 工作室（单个工作室写不进去只记事件，不能把整条场景写库拖下水）
    studio_id = None
    studio = merged.get("studio")
    if studio:
        try:
            studio_id = await create_or_find_studio(stash, studio)
            note(f"工作室：{studio.get('name')}{'（已挂）' if studio_id else '（创建失败）'}")
        except StashError as exc:
            log.warning("[scrape] 工作室 %s 写入失败，跳过：%s", studio.get("name"), exc)
            note(f"工作室：{studio.get('name')} 写入失败（{str(exc)[:120]}），已跳过")
    for other in merged.get("_other_studios") or []:
        try:
            await create_or_find_studio(stash, other)
        except StashError as exc:
            log.warning("[scrape] 附带工作室 %s 写入失败，跳过：%s", other.get("name"), exc)
            note(f"附带工作室：{other.get('name')} 写入失败（{str(exc)[:120]}），已跳过")
    # 2) 演员
    performer_ids = [str(p["id"]) for p in (scene.get("performers") or []) if p.get("id")]
    created = 0
    skipped: List[str] = []
    for performer in merged.get("performers") or []:
        try:
            pid = await create_or_find_performer(stash, performer)
        except StashError as exc:
            log.warning("[scrape] 演员 %s 写入失败，跳过：%s", performer.get("name"), exc)
            skipped.append(str(performer.get("name") or ""))
            continue
        if pid:
            created += 1
            if pid not in performer_ids:
                performer_ids.append(pid)
    note(f"演员：{created} 位（场景共 {len(performer_ids)} 位）"
         + (f"，跳过 {len(skipped)} 位（{'、'.join(skipped[:3])}…）" if skipped else ""))
    # 3) 标签（源并集 + 类型标签 + **场景原有标签**，只加不删）
    tag_names = list(merged.get("tags") or [])
    if add_tag:
        tag_names.append(add_tag)
    tag_ids = [str(t["id"]) for t in (scene.get("tags") or []) if t.get("id")]
    for tid in await ensure_tag_ids(stash, tag_names):
        if tid not in tag_ids:
            tag_ids.append(tid)
    note(f"标签：{len(tag_ids)} 个（原有 {len(scene.get('tags') or [])}）")

    # 4) 场景字段
    inp: Dict[str, Any] = {"id": scene_id}
    for key in ("title", "date", "details", "director"):
        if merged.get(key):
            inp[key] = merged[key]
    if studio_id:
        inp["studio_id"] = studio_id
    if performer_ids:
        inp["performer_ids"] = performer_ids
    if tag_ids:
        inp["tag_ids"] = tag_ids
    urls = list(merged.get("urls") or [])
    if urls:
        inp["urls"] = urls
    # 场景 stash_ids：**并集**（只加不减）。Stash 的 SceneUpdateInput.stash_ids 是整表替换，
    # 直接写 merged 会把场景原有的 fansdb / javstash / 上次挂对的 theporndb id 抹掉——而
    # 合集/章节（extras）正是靠场景上的 theporndb id 找数据，id 一丢就永久静默停摆。
    # scanner 的口径同样只加不减（marker_sync_util.sync_stash_ids）。
    scene_stash = [(str(r.get("endpoint")), str(r.get("stash_id")))
                   for r in (scene.get("stash_ids") or [])
                   if r.get("endpoint") and r.get("stash_id")]
    merged_stash = [(str(r.get("endpoint")), str(r.get("stash_id")))
                    for r in (merged.get("stash_ids") or [])
                    if r.get("endpoint") and r.get("stash_id")]
    union: List[Tuple[str, str]] = []
    seen_ids: set = set()
    for row in scene_stash + merged_stash:
        if row in seen_ids:
            continue
        seen_ids.add(row)
        union.append(row)
    if union:
        inp["stash_ids"] = [{"endpoint": endpoint, "stash_id": sid} for endpoint, sid in union]
    if cover_url:
        inp["cover_image"] = cover_url

    data = await _scene_update_with_tag_retry(
        stash, inp, scene=scene, tag_names=tag_names, note=note)
    if not ((data or {}).get("sceneUpdate") or {}).get("id"):
        raise ScrapeWriteError("sceneUpdate 没有返回 id")

    return {
        "title": merged.get("title") or "",
        "date": merged.get("date") or "",
        "studio": (studio or {}).get("name") or "",
        "performers": len(performer_ids),
        "tags": len(tag_ids),
        "urls": len(urls),
        "stash_ids": len(merged.get("stash_ids") or []),
        "cover": bool(cover_url),
    }
