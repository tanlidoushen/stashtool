"""StashDB 资产缓存：图片 / 国旗 / 站点图标，磁盘缓存 + 单飞回源。

对齐 Go 侧 `diskCache` + `proxyHandler`（stashdb-proxy/main.go 124-392）：

- 磁盘 key = ``sha1(kind:key:query)``；文件 ``{image_dir}/{sha1}{.ext}`` 与
  ``{image_dir}/{sha1}.json``（元数据 ``{ct, saved_at}``）。
- 命中且未过 TTL → 直接回字节，状态 ``HIT``；否则回源，200 才写盘并回 ``MISS``。
- 单飞：``dict[digest, asyncio.Lock]``，锁内复查缓存，避免并发击穿。
- 非 200 不缓存，返回 ``None``（由 API 层回 404）。
- 容量：写入后由 API 层触发 ``enforce()``，按 ``STASHDB_IMAGE_CACHE_GB`` 上限删最旧，
  每 5 分钟最多跑一次（时间戳判重）。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import time
from pathlib import Path
from typing import Dict, Optional, Tuple

from .store import now
from ..netguard import UnsafeUrlError, ensure_public_url

log = logging.getLogger("stashtool.stashdb.assets")

# 资产响应允许的 Content-Type（按 kind 收紧；上游乱回 text/html 直接丢，避免同源 XSS）
_RASTER_CT = {"image/webp", "image/jpeg", "image/jpg", "image/pjpeg", "image/png",
              "image/gif", "image/bmp", "image/avif", "image/x-icon",
              "image/vnd.microsoft.icon"}
_ALLOWED_CT = {
    "img": _RASTER_CT,
    "tpdb": _RASTER_CT,
    "favicon": _RASTER_CT | {"image/svg+xml"},
    "flag": {"image/svg+xml"},
}
# 资产大小上限（图片/图标都不会超过；防止上游返回整包大文件撑爆内存）
_MAX_ASSET_BYTES = 20 * 1024 * 1024

# 容量清理最小间隔：5 分钟
_ENFORCE_INTERVAL = 5 * 60

# Content-Type → 文件后缀（只影响磁盘可读性，真正回给前端的是元数据里的 ct）
_EXT_BY_CT = {
    "image/webp": ".webp",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/pjpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
}

# 上游没给 Content-Type 时的兜底
_DEFAULT_CT = {
    "img": "image/jpeg",
    "flag": "image/svg+xml",
    "favicon": "image/x-icon",
    "tpdb": "image/jpeg",
}


def _ext_for(ct: str) -> str:
    """按 Content-Type 取文件后缀；未知类型用 .bin（不影响返回的媒体类型）。"""
    base = (ct or "").split(";", 1)[0].strip().lower()
    return _EXT_BY_CT.get(base, ".bin")


class AssetCache:
    """进程内资产缓存（由 ``Runtime.assets()`` 懒加载为单例）。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self.settings = runtime.settings
        self.store = runtime.store
        self.session = runtime.session
        # 单飞锁：digest → asyncio.Lock（loop 变化时重建，见 _lock_for）
        self._locks: Dict[str, asyncio.Lock] = {}
        self._loop_id: Optional[int] = None
        # enforce 的时间戳与互斥锁（同样按 loop 懒创建）
        self._last_enforce: float = 0.0
        self._enforce_lock: Optional[asyncio.Lock] = None
        self._enforce_loop_id: Optional[int] = None

    # ---------------------------------------------------------------- 配置
    def _ttl_seconds(self) -> int:
        """``STASHDB_IMAGE_TTL_DAYS`` → 秒；0（或负数）= 不缓存，每次回源。"""
        try:
            days = int(self.settings.get("STASHDB_IMAGE_TTL_DAYS"))
        except (TypeError, ValueError):
            days = 30
        return max(0, days) * 86400

    def _max_bytes(self) -> int:
        """``STASHDB_IMAGE_CACHE_GB`` → 字节上限。"""
        try:
            gb = float(self.settings.get("STASHDB_IMAGE_CACHE_GB"))
        except (TypeError, ValueError):
            gb = 10.0
        if gb <= 0:
            return 0
        return int(gb * 1024 * 1024 * 1024)

    # ---------------------------------------------------------------- 磁盘
    @staticmethod
    def _digest(kind: str, key: str, query: str) -> str:
        return hashlib.sha1(f"{kind}:{key}:{query}".encode("utf-8")).hexdigest()

    def _body_path(self, digest: str, ct: str) -> Optional[Path]:
        """按元数据里的 ct 推导 body 路径；推不出时在目录里按前缀兜底查找。"""
        image_dir = self.store.image_dir
        primary = image_dir / f"{digest}{_ext_for(ct)}"
        if primary.is_file():
            return primary
        for path in image_dir.glob(f"{digest}.*"):
            # `.json` 是元数据，`.tmp` 是中断写入的残留，都不是 body
            if path.is_file() and path.suffix not in (".json", ".tmp"):
                return path
        return None

    def _read_cached(self, digest: str) -> Optional[Tuple[bytes, str]]:
        """读磁盘缓存；未命中或已过 TTL 返回 None（TTL=0 时永不命中）。"""
        ttl = self._ttl_seconds()
        if ttl <= 0:
            return None
        image_dir = self.store.image_dir
        meta = self.store.read_json(image_dir / f"{digest}.json", None)
        if not isinstance(meta, dict):
            return None
        ct = str(meta.get("ct") or "")
        try:
            saved_at = float(meta.get("saved_at") or 0)
        except (TypeError, ValueError):
            saved_at = 0.0
        if time.time() - saved_at > ttl:
            return None
        body_path = self._body_path(digest, ct)
        if body_path is None:
            return None
        data = self.store.read_bytes(body_path)
        if data is None:
            return None
        return data, ct or _DEFAULT_CT.get("img", "application/octet-stream")

    def _write_cached(self, digest: str, body: bytes, ct: str) -> None:
        """原子写 body + 元数据；清掉同一 digest 下不同后缀的旧 body。"""
        image_dir = self.store.image_dir
        ext = _ext_for(ct)
        body_path = image_dir / f"{digest}{ext}"
        self.store.write_bytes(body_path, body)
        for path in image_dir.glob(f"{digest}.*"):
            if path == body_path or path.suffix in (".json", ".tmp"):
                continue
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass
        self.store.write_json(image_dir / f"{digest}.json",
                              {"ct": ct, "saved_at": now()})

    # ---------------------------------------------------------------- 单飞
    def _lock_for(self, digest: str) -> asyncio.Lock:
        """取该 digest 的锁；换事件循环时重建（测试里会多次 asyncio.run）。"""
        loop_id = id(asyncio.get_running_loop())
        if self._loop_id != loop_id:
            self._locks = {}
            self._loop_id = loop_id
        lock = self._locks.get(digest)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[digest] = lock
        return lock

    # ---------------------------------------------------------------- 回源
    async def _fetch(self, kind: str, key: str, query: str):
        """回源取字节。flag/favicon 主源失败时回落备源；全部失败返回 None。"""
        if kind == "img":
            url = f"{self.session.base}/images/{key}"
            q = (query or "").strip().lstrip("?")
            if q:
                url += "?" + q
            return await self.session.fetch_bytes(url)

        if kind == "tpdb":
            # ThePornDB 的封面直链（cdn/thumb.theporndb.net）：浏览器侧可能取不到（被墙/跨域），
            # 统一由服务端代取并落盘缓存。key 就是完整 URL（api_assets 已做主机白名单）。
            url = (key or "").strip()
            if not url.startswith("https://"):
                return None
            return await self.session.fetch_bytes(url)

        if kind == "flag":
            cc = (key or "").strip().lower()
            candidates = (
                f"https://cdn.jsdelivr.net/gh/hampusborgos/country-flags@main/svg/{cc}.svg",
                f"https://flagcdn.com/{cc}.svg",
            )
        elif kind == "favicon":
            host = (key or "").strip().lower()
            candidates = (
                f"https://icons.duckduckgo.com/ip3/{host}.ico",
                f"https://{host}/favicon.ico",
            )
        else:
            return None

        for url in candidates:
            try:
                url = await ensure_public_url(url)
            except UnsafeUrlError as exc:
                log.info("[stashdb] 拒绝回源 %s（%s）", kind, exc)
                continue
            resp = await self.session.fetch_bytes(url)
            if resp is not None and resp.status_code == 200:
                return resp
        return None

    @staticmethod
    def _ct_allowed(kind: str, ct: str) -> bool:
        base = (ct or "").split(";", 1)[0].strip().lower()
        allowed = _ALLOWED_CT.get(kind)
        if allowed is None:
            return base.startswith("image/")
        return base in allowed

    @staticmethod
    def _maybe_webp(body: bytes, ct: str) -> Tuple[bytes, str]:
        """把可解码的位图重编码成 webp（缩略图字节省一截）；失败或没变小就原样返回。

        只对 stashdb 场景图 / TPDB 封面用（``get_entry`` 里按 kind 调）；
        GIF/动图、已有 webp/avif/svg 不碰。Pillow 在 requirements 里，但缺了也只是不转码。
        """
        base = (ct or "").split(";", 1)[0].strip().lower()
        if base not in ("image/jpeg", "image/jpg", "image/pjpeg", "image/png", "image/bmp"):
            return body, ct
        try:
            from PIL import Image
        except Exception:  # noqa: BLE001 —— 没装 Pillow 就退化为原样缓存
            return body, ct
        try:
            with Image.open(io.BytesIO(body)) as im:
                if getattr(im, "is_animated", False) or getattr(im, "n_frames", 1) > 1:
                    return body, ct
                if im.mode not in ("RGB", "RGBA"):
                    has_alpha = "A" in im.getbands() or "transparency" in im.info
                    im = im.convert("RGBA" if has_alpha else "RGB")
                buf = io.BytesIO()
                im.save(buf, format="WEBP", quality=82, method=4)
                out = buf.getvalue()
        except Exception:  # noqa: BLE001 —— 解不开的图（或 Pillow 异常）原样返回
            return body, ct
        if out and len(out) < len(body):
            return out, "image/webp"
        return body, ct

    # ---------------------------------------------------------------- 对外
    async def get_entry(self, kind: str, key: str,
                        query: str = "") -> Optional[Tuple[bytes, str, str]]:
        """返回 ``(bytes, content_type, cache_status)``；拿不到返回 None。

        ``cache_status`` 为 ``HIT`` / ``MISS``，供 API 层设置 ``X-Cache-Status``。
        """
        digest = self._digest(kind, key, query)
        ttl = self._ttl_seconds()

        if ttl > 0:
            hit = self._read_cached(digest)
            if hit is not None and self._ct_allowed(kind, hit[1]):
                return hit[0], hit[1], "HIT"

        lock = self._lock_for(digest)
        async with lock:
            # 锁内复查：等待期间别的协程可能已经回源写盘
            if ttl > 0:
                hit = self._read_cached(digest)
                if hit is not None and self._ct_allowed(kind, hit[1]):
                    return hit[0], hit[1], "HIT"

            resp = await self._fetch(kind, key, query)
            if resp is None or resp.status_code != 200:
                return None

            body = resp.content
            ct = (resp.headers.get("content-type") or "").strip() or _DEFAULT_CT.get(
                kind, "application/octet-stream")
            base_ct = ct.split(";", 1)[0].strip().lower()
            allowed = _ALLOWED_CT.get(kind)
            if allowed is not None and base_ct not in allowed:
                log.warning("[stashdb] 资产返回了不允许的 Content-Type（%s / %s）：%s",
                            kind, base_ct or "空", key[:80])
                return None
            if len(body) > _MAX_ASSET_BYTES:
                log.warning("[stashdb] 资产过大（%s 字节，上限 %s）：%s",
                            len(body), _MAX_ASSET_BYTES, key[:80])
                return None
            ct = base_ct or _DEFAULT_CT.get(kind, "application/octet-stream")
            if kind in ("img", "tpdb"):
                # 图片转码放线程里（Pillow 解码/编码是同步 CPU 活）；转码失败原样返回
                body, ct = await asyncio.to_thread(self._maybe_webp, body, ct)
            if ttl > 0:
                try:
                    self._write_cached(digest, body, ct)
                except OSError as exc:  # 写盘失败不该让请求失败
                    log.warning("[stashdb] 写资产缓存失败：%s", exc)
            return body, ct, "MISS"

    async def get(self, kind: str, key: str,
                  query: str = "") -> Optional[Tuple[bytes, str]]:
        """契约签名：返回 ``(bytes, content_type)``；拿不到返回 None。"""
        entry = await self.get_entry(kind, key, query)
        if entry is None:
            return None
        return entry[0], entry[1]

    # ---------------------------------------------------------------- 容量
    async def enforce(self) -> None:
        """按 GB 上限删最旧；5 分钟内最多执行一次。"""
        loop_id = id(asyncio.get_running_loop())
        if self._enforce_loop_id != loop_id:
            self._enforce_loop_id = loop_id
            self._enforce_lock = asyncio.Lock()
        if self._last_enforce and time.time() - self._last_enforce < _ENFORCE_INTERVAL:
            return
        assert self._enforce_lock is not None
        async with self._enforce_lock:
            # 拿锁后再判一次，避免并发任务同时进入
            if self._last_enforce and time.time() - self._last_enforce < _ENFORCE_INTERVAL:
                return
            max_bytes = self._max_bytes()
            if max_bytes <= 0:
                return
            self._last_enforce = time.time()
            try:
                await asyncio.to_thread(self._enforce_sync, max_bytes)
            except Exception as exc:  # noqa: BLE001 —— 清理失败只记日志
                log.warning("[stashdb] 资产缓存清理失败：%s", exc)

    def _enforce_sync(self, max_bytes: int) -> None:
        """同步清理（放到线程里跑，避免阻塞事件循环）。"""
        image_dir = self.store.image_dir
        if not image_dir.exists():
            return
        # 复用 Store 的容量工具；元数据 json 体积可忽略，一并计入。
        removed = self.store.enforce_capacity(image_dir, max_bytes)
        # 删掉 body 已不在的孤儿元数据，避免 json 长期堆积
        for meta in image_dir.glob("*.json"):
            digest = meta.stem
            bodies = [p for p in image_dir.glob(f"{digest}.*")
                      if p.is_file() and p.suffix not in (".json", ".tmp")]
            if not bodies:
                try:
                    meta.unlink()
                except OSError:
                    pass
        if removed:
            log.info("[stashdb] 资产缓存清理 %d 个文件", removed)
