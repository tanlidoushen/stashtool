"""演员写真（performer gallery）：从 stash-box 拉演员图片 → 建 Gallery → 关联。

移植自 `stash-webhook-scanner/scrape/performer_gallery.py`（v2 串行队列），差别：
- 目录/`index.json` 格式与现役 scanner **完全一致**（`<根>/<performer_id>/<图片id>.jpg`
  + `index.json` 里 `galleries{endpoint: gallery_id}`），所以两边共用同一份 6GB 图库，
  已经同步过的演员直接跳过，不会重复下载；
- 队列换成 asyncio 队列 + 单 task（stashtool 是 asyncio 进程，没有 `asyncio.run` 那个坑）；
- 「扫描 + 等 job」走本项目自己的 `metadataScan` + jobQueue 轮询（与 worker 同一口径）。

开关与路径在设置页「刮削」分组：`SCRAPE_GALLERY_ENABLED` / `SCRAPE_GALLERY_PATH` /
`SCRAPE_GALLERY_GENDERS`。路径必须是 **Stash 容器里可见**的路径（写进去的图要让
Stash 能扫到），例如 `/mnt/HDD_7.28T_01/图库`。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Dict, List, Optional

import httpx

from ..media_rules import setting_text

log = logging.getLogger("stashtool.scrape.gallery")

FIND_PERFORMER = """
query($id: ID!) {
  findPerformer(id: $id) { id name gender stash_ids { endpoint stash_id } }
}
"""
FIND_SCENE_PERFORMERS = """
query($id: ID!) {
  findScene(id: $id) { id performers { id name gender stash_ids { endpoint stash_id } } }
}
"""
SB_PERFORMER_IMAGES = """
query($id: ID!) { findPerformer(id: $id) { images { id url } } }
"""
FIND_GALLERY = "query($id: ID!) { findGallery(id: $id) { id title } }"
CREATE_GALLERY = ("mutation($input: GalleryCreateInput!) "
                  "{ galleryCreate(input: $input) { id } }")
FIND_IMAGES_BY_PATH = """
query($p: String!) {
  findImages(image_filter: {path: {value: $p, modifier: EQUALS}}, filter: {per_page: 5}) {
    images { id }
  }
}
"""
ADD_GALLERY_IMAGES = ("mutation($input: GalleryAddInput!) "
                      "{ addGalleryImages(input: $input) }")


def domain_of(endpoint: str) -> str:
    return (endpoint or "").replace("https://", "").replace("http://", "").split("/")[0]


def gallery_title(settings, name: str, endpoint: str) -> str:
    """写真 Gallery 标题：模板 `SCRAPE_GALLERY_TITLE_TEMPLATE`（{name} / {domain}）。"""
    template = setting_text(settings, "SCRAPE_GALLERY_TITLE_TEMPLATE",
                            "{name} - {domain}") or "{name} - {domain}"
    domain = domain_of(endpoint)
    try:
        return template.format(name=name, domain=domain)
    except Exception:  # noqa: BLE001 —— 模板占位符写错时退回默认标题
        return f"{name} - {domain}"


def performer_page(endpoint: str, stash_id: str) -> str:
    base = (endpoint or "").replace("/graphql", "").rstrip("/")
    return f"{base}/performers/{stash_id}"


class GallerySyncer:
    """单 task 串行同步演员写真；`enqueue()` 立即返回，不阻塞刮削队列。"""

    def __init__(self, settings, stash):
        self.settings = settings
        self.stash = stash
        self._queue: Optional[asyncio.Queue] = None
        self._task: Optional[asyncio.Task] = None
        self._seen: set[str] = set()
        self._http: Optional[httpx.AsyncClient] = None

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._queue = asyncio.Queue()
        self._task = asyncio.create_task(self._loop(), name="stash-performer-gallery")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        if self._http and not self._http.is_closed:
            await self._http.aclose()
            self._http = None

    @property
    def enabled(self) -> bool:
        if not self.settings.get("SCRAPE_GALLERY_ENABLED"):
            return False
        return bool(str(self.settings.get("SCRAPE_GALLERY_PATH") or "").strip())

    def path(self) -> str:
        return str(self.settings.get("SCRAPE_GALLERY_PATH") or "").strip()

    def enqueue(self, scene_id: str, performer_ids: Optional[List[str]] = None) -> bool:
        if not self.enabled or not self._queue:
            return False
        key = f"{scene_id}:{','.join(performer_ids or [])}"
        if key in self._seen:
            return False
        self._seen.add(key)
        if len(self._seen) > 2000:
            self._seen.clear()
        self._queue.put_nowait({"scene_id": str(scene_id), "performer_ids": performer_ids})
        log.info("[scrape] 写真已入队 scene=%s", scene_id)
        return True

    # ---------------------------------------------------------------- loop
    async def _loop(self) -> None:
        queue = self._queue
        if queue is None:
            return
        while True:
            task = await queue.get()
            try:
                stats = await self._process(task)
                if stats:
                    log.info("[scrape] 写真同步：%s", "；".join(
                        f"{s['name']} 图库{s['galleries']} 下载{s['downloaded']} 关联{s['linked']}"
                        for s in stats))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— 写真失败不能拖垮刮削 worker
                log.exception("[scrape] 写真同步异常")
            finally:
                queue.task_done()

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            from .sources import proxy_url
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=15.0), proxy=proxy_url(self.settings),
                verify=False, follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0"})
        return self._http

    # ---------------------------------------------------------------- one scene
    async def _process(self, task: Dict[str, Any]) -> List[Dict[str, Any]]:
        root = self.path()
        if not root or not os.path.isdir(root):
            log.warning("[scrape] 写真目录不可写/不存在：%s（检查 SCRAPE_GALLERY_PATH 与容器挂载）", root)
            return []
        performers = await self._performers(task)
        allowed = {g.strip().upper() for g in
                   str(self.settings.get("SCRAPE_GALLERY_GENDERS") or "").split(",") if g.strip()}
        if allowed:
            performers = [p for p in performers
                          if str(p.get("gender") or "").upper() in allowed]
        performers = [p for p in performers if p.get("stash_ids")]
        if not performers:
            return []
        out = []
        for performer in performers:
            try:
                stats = await self._sync_one(performer, root)
            except Exception:  # noqa: BLE001
                log.exception("[scrape] 写真同步失败 %s", performer.get("name"))
                continue
            if stats:
                out.append(stats)
        return out

    async def _performers(self, task: Dict[str, Any]) -> List[Dict[str, Any]]:
        ids = task.get("performer_ids") or []
        if ids:
            rows = []
            for pid in ids:
                data = await self.stash.query(FIND_PERFORMER, {"id": str(pid)})
                row = (data or {}).get("findPerformer")
                if row:
                    rows.append(row)
            return rows
        data = await self.stash.query(FIND_SCENE_PERFORMERS, {"id": str(task["scene_id"])})
        scene = (data or {}).get("findScene") or {}
        return scene.get("performers") or []

    async def _sync_one(self, performer: Dict[str, Any], root: str) -> Optional[Dict[str, Any]]:
        pid = str(performer.get("id"))
        name = str(performer.get("name") or pid)
        pdir = os.path.join(root, pid)
        index_file = os.path.join(pdir, "index.json")
        index: Dict[str, Any] = {}
        if os.path.exists(index_file):
            try:
                with open(index_file, "r", encoding="utf-8") as fh:
                    index = json.load(fh)
            except Exception:  # noqa: BLE001
                index = {}
        # 幂等判据：**所有可用的 stash-box 端点**都建过图库、且有图片真的关联上了才跳过。
        # ① 只看 `galleries` 会被「图库建了、图片还没扫进库」的半成品卡死（实测踩过）；
        # ② 只看「有 gallery」会漏掉后来才补上的端点（实测：Sybil A 的 theporndb 端点
        #    后补了 stash_id，旧的 index 只有 stashdb，就再也同步不到 81 张图）。
        from .sources import stash_boxes
        boxes = await stash_boxes(self.stash)
        expected = {str(row.get("endpoint") or "").rstrip("/")
                    for row in (performer.get("stash_ids") or [])
                    if boxes.get(str(row.get("endpoint") or "").rstrip("/"))}
        have = {str(endpoint).rstrip("/") for endpoint in (index.get("galleries") or {})}
        if expected and expected <= have and int(index.get("linked_total") or 0) > 0:
            log.debug("[scrape] 写真已同步过 %s（跳过）", name)
            return None
        index.setdefault("files", {})
        index.setdefault("galleries", {})
        index["performer_id"] = pid
        os.makedirs(pdir, exist_ok=True)

        created = downloaded = 0
        per_endpoint: Dict[str, List[str]] = {}
        need_scan = False

        for row in performer.get("stash_ids") or []:
            endpoint = str(row.get("endpoint") or "")
            stash_id = str(row.get("stash_id") or "")
            key = boxes.get(endpoint.rstrip("/"), "")
            if not endpoint or not stash_id or not key:
                continue
            images = await self._stashbox_images(endpoint, key, stash_id)
            if not images:
                continue
            gallery_id = str((index.get("galleries") or {}).get(endpoint) or "")
            if gallery_id:
                data = await self.stash.query(FIND_GALLERY, {"id": gallery_id})
                if not (data or {}).get("findGallery"):
                    gallery_id = ""
            if not gallery_id:
                title = gallery_title(self.settings, name, endpoint)
                data = await self.stash.query(CREATE_GALLERY, {"input": {
                    "title": title,
                    "urls": [performer_page(endpoint, stash_id)],
                    "performer_ids": [pid],
                }})
                gallery_id = str(((data or {}).get("galleryCreate") or {}).get("id") or "")
                if gallery_id:
                    index.setdefault("galleries", {})[endpoint] = gallery_id
                    created += 1
                    self._write_index(index_file, index)
            if not gallery_id:
                continue
            ids: List[str] = []
            for image in images:
                img_id = str(image.get("id") or "")
                url = str(image.get("url") or "")
                if not img_id or not url:
                    continue
                dest = os.path.join(pdir, f"{img_id}.jpg")
                existed = os.path.exists(dest)
                if not existed:
                    if not await self._download(url, dest):
                        continue          # 下载失败不记入待关联列表（否则 _wait_images 白等）
                    downloaded += 1
                    need_scan = True
                ids.append(img_id)
            if ids:
                per_endpoint[endpoint] = ids

        if not per_endpoint:
            return None

        # 只有这次真下了新图才提交扫描（避免每轮都往 Stash 的 job 队列塞活）
        if need_scan:
            await self._scan(pdir)
        linked = 0
        for endpoint, image_ids in per_endpoint.items():
            gallery_id = str((index.get("galleries") or {}).get(endpoint) or "")
            if not gallery_id:
                continue
            paths = [os.path.join(pdir, f"{img_id}.jpg") for img_id in image_ids]
            found = await self._wait_images(paths, expect=len(paths))
            if found:
                await self.stash.query(ADD_GALLERY_IMAGES,
                                       {"input": {"gallery_id": gallery_id,
                                                  "image_ids": found}})
                linked += len(found)
        index["linked_total"] = int(index.get("linked_total") or 0) + linked
        self._write_index(index_file, index)
        if not linked:
            log.info("[scrape] 写真：%s 的图还没进库（扫描排队中），下次再关联", name)
            return None
        return {"name": name, "galleries": created, "downloaded": downloaded, "linked": linked}

    async def _wait_images(self, paths: List[str], *, expect: int,
                           timeout: float = 180.0) -> List[str]:
        """轮询 `findImages(path EQUALS)` 直到全部进库或超时。

        为什么不盯 scan job：Stash 会把并发的扫描请求合并/排队（实测提交后
        `jobQueue` 里未必出现我们的 id），拿 job 状态当完成判据会永远等不到。
        """
        # 只等真正落盘的文件：下载失败的图不该让整个队列干等超时
        present = [path for path in paths if os.path.exists(path)]
        if not present:
            return []
        expect = min(max(1, int(expect or 0)), len(present))
        found: Dict[str, str] = {}
        deadline = timeout
        waited = 0.0
        while waited < deadline and len(found) < expect:
            for path in present:
                if path in found:
                    continue
                try:
                    data = await self.stash.query(FIND_IMAGES_BY_PATH, {"p": path})
                except Exception:  # noqa: BLE001
                    continue
                rows = (((data or {}).get("findImages") or {}).get("images")) or []
                for row in rows:
                    if row.get("id"):
                        found[path] = str(row["id"])
            if len(found) >= expect:
                break
            await asyncio.sleep(5.0)
            waited += 5.0
        return list(found.values())

    async def _stashbox_images(self, endpoint: str, key: str,
                               stash_id: str) -> List[Dict[str, Any]]:
        try:
            resp = await self._client().post(
                endpoint, json={"query": SB_PERFORMER_IMAGES, "variables": {"id": stash_id}},
                headers={"ApiKey": key, "Accept": "application/json"})
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 写真：stash-box 查询失败 %s：%s", endpoint, exc)
            return []
        if payload.get("errors"):
            log.warning("[scrape] 写真：stash-box 查询报错 %s：%s",
                        endpoint, str(payload["errors"])[:200])
            return []
        performer = ((payload.get("data") or {}).get("findPerformer")) or {}
        return performer.get("images") or []

    async def _download(self, url: str, dest: str) -> bool:
        try:
            resp = await self._client().get(url)
            if resp.status_code >= 400 or not resp.content:
                return False
            tmp = dest + ".part"
            with open(tmp, "wb") as fh:
                fh.write(resp.content)
            os.replace(tmp, dest)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 写真下载失败 %s：%s", url[:80], exc)
            return False

    @staticmethod
    def _write_index(index_file: str, index: Dict[str, Any]) -> None:
        try:
            with open(index_file, "w", encoding="utf-8") as fh:
                json.dump(index, fh, ensure_ascii=False, indent=1)
        except Exception:  # noqa: BLE001
            log.warning("[scrape] 写真 index.json 写入失败 %s", index_file)

    # ---------------------------------------------------------------- scan
    async def _scan(self, path: str) -> None:
        """提交一次目录扫描（不等 job —— 完成与否由 `_wait_images` 用 findImages 判）。"""
        try:
            await self.stash.query(
                "mutation($input: ScanMetadataInput!) { metadataScan(input: $input) }",
                {"input": {"paths": [path], "scanGenerateCovers": True,
                           "scanGeneratePreviews": False, "scanGenerateSprites": False,
                           "scanGeneratePhashes": False, "scanGenerateThumbnails": True,
                           "scanGenerateImagePreviews": False,
                           "scanGenerateClipPreviews": False}})
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 写真扫描提交失败 %s：%s", path, exc)
