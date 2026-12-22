"""种子解析：`.torrent` → infoHash / magnet / 名称 / 体积。

全程在内存里做（PornoLab 只给 .torrent、不给磁力），**不落盘**：
`from_bytes()` 吃 HTTP 响应体，返回一个 dict 给 store 记账。

只实现 BEP-3 需要的部分：`announce` / `announce-list` / `info`（含 `files`、`name`、
`pieces` 长度推算总大小）。不做下载、不校验分片。
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional


class TorrentError(ValueError):
    """不是合法种子（或缺少 info 字典）。"""


def _decode(raw: bytes) -> Any:
    """bencode 解码：bytes / int / list / dict（键保持 bytes）。"""
    value, _ = _decode_at(raw, 0)
    return value


def _decode_at(raw: bytes, pos: int):
    if pos >= len(raw):
        raise TorrentError("种子内容截断")
    char = raw[pos:pos + 1]
    if char == b"i":
        end = raw.index(b"e", pos)
        return int(raw[pos + 1:end]), end + 1
    if char == b"l":
        pos += 1
        out: List[Any] = []
        while raw[pos:pos + 1] != b"e":
            item, pos = _decode_at(raw, pos)
            out.append(item)
        return out, pos + 1
    if char == b"d":
        pos += 1
        out: Dict[bytes, Any] = {}
        while raw[pos:pos + 1] != b"e":
            key, pos = _decode_at(raw, pos)
            if not isinstance(key, bytes):
                raise TorrentError("字典键必须是字符串")
            value, pos = _decode_at(raw, pos)
            out[key] = value
        return out, pos + 1
    if char.isdigit():
        sep = raw.index(b":", pos)
        size = int(raw[pos:sep])
        start = sep + 1
        return raw[start:start + size], start + size
    raise TorrentError(f"种子格式不对（偏移 {pos}）")


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def _info_span(raw: bytes) -> bytes:
    """从原始字节里抠出 `info` 字典的**原始片段**（哈希必须用原字节，不能重编码）。"""
    pos = 0
    if raw[:1] != b"d":
        raise TorrentError("不是 BEP-3 种子（顶层不是字典）")
    pos = 1
    while pos < len(raw) and raw[pos:pos + 1] != b"e":
        key_start = pos
        _, pos = _decode_at(raw, pos)          # 键
        if raw[key_start:pos].startswith(b"4:info"):
            start = pos
            _, end = _decode_at(raw, pos)
            return raw[start:end]
        _, pos = _decode_at(raw, pos)          # 值
    raise TorrentError("种子里没有 info 字典")


def parse_bytes(raw: bytes) -> Dict[str, Any]:
    """解析种子字节 → {infoHash, name, size, files, trackers, magnet}。"""
    if not raw:
        raise TorrentError("种子内容为空")
    data = _decode(raw)
    if not isinstance(data, dict):
        raise TorrentError("不是 BEP-3 种子")
    info = data.get(b"info")
    if not isinstance(info, dict):
        raise TorrentError("种子里没有 info 字典")
    info_hash = hashlib.sha1(_info_span(raw)).hexdigest()

    name = _text(info.get(b"name"))
    files: List[Dict[str, Any]] = []
    if isinstance(info.get(b"files"), list):
        for item in info[b"files"]:
            if not isinstance(item, dict):
                continue
            path = "/".join(_text(part) for part in item.get(b"path") or [] if part)
            files.append({"path": path, "size": int(item.get(b"length") or 0)})
        total = sum(item["size"] for item in files)
    else:
        total = int(info.get(b"length") or 0)
        if name:
            files.append({"path": name, "size": total})

    trackers: List[str] = []
    announce = _text(data.get(b"announce"))
    if announce:
        trackers.append(announce)
    for tier in data.get(b"announce-list") or []:
        if not isinstance(tier, list):
            continue
        for url in tier:
            text = _text(url)
            if text and text not in trackers:
                trackers.append(text)

    return {
        "infoHash": info_hash,
        "name": name,
        "size": total,
        "files": files,
        "trackers": trackers,
        "magnet": build_magnet(info_hash, name, total, trackers),
    }


def build_magnet(info_hash: str, name: str = "", size: Optional[int] = None,
                 trackers: Optional[List[str]] = None) -> str:
    """拼 magnet：`dn` 给 CD2/115 当目录名，`tr` 提命中率，`xl` 是种子总长。"""
    from urllib.parse import quote, urlencode

    info_hash = (info_hash or "").strip().lower()
    if not info_hash:
        raise TorrentError("infoHash 为空")
    # xt 里的冒号保持原样（`urn:btih:<hex>` 是标准写法，115/CD2 都按这个形式认；
    # 编码成 %3A 有些解析器会认不出来），其余字段照常 URL 编码。
    parts = [f"xt=urn:btih:{quote(info_hash, safe='')}"]
    if name:
        parts.append("dn=" + quote(str(name), safe=""))
    if size:
        parts.append("xl=" + str(int(size)))
    for tracker in trackers or []:
        if tracker:
            parts.append("tr=" + quote(str(tracker), safe=""))
    return "magnet:?" + "&".join(parts)


def magnet_name(magnet: str) -> str:
    """从 magnet 的 `dn=` 取名字（没名字的纯 hash 磁力返回空串）。"""
    from urllib.parse import parse_qs, unquote_plus

    text = str(magnet or "").strip()
    if not text.lower().startswith("magnet:?"):
        return ""
    params = parse_qs(text[8:])
    for key in ("dn", "name"):
        values = params.get(key) or []
        if values and str(values[0]).strip():
            return unquote_plus(str(values[0])).strip()
    return ""


def clean_magnet(url: str, name: str = "") -> str:
    """接受 magnet / ed2k / http(s) 直链：原样保留，只补掉多余空白。"""
    value = str(url or "").strip()
    if not value:
        raise TorrentError("链接为空")
    lowered = value.lower()
    if lowered.startswith(("magnet:", "ed2k://", "http://", "https://")):
        return value
    # 30~40 位十六进制 = 裸 infoHash
    if 30 <= len(value) <= 40 and all(c in "0123456789abcdefABCDEF" for c in value):
        return build_magnet(value, name)
    raise TorrentError("无法识别的链接（要 magnet / ed2k / http(s) 或 infoHash）")
