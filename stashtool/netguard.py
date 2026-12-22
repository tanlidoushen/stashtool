"""外网请求校验：拒绝内网 / 回环 / 链路本地 / 保留地址。

给两类地方用：
- 服务端代取用户可控地址（favicon 回源、`.torrent` 直链、TPDB 图片）；
- 带鉴权/会话凭据的客户端（StashDB API Key / Pornolab Cookie）只在**同源**请求上附带。

DNS 仍可能被重绑定绕过（解析与连接分两次做）；这里挡住字面量内网地址与解析到
私有网段的域名，够覆盖误填/恶意填内网地址这类常见情形。
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit


class UnsafeUrlError(ValueError):
    """地址不允许服务端去取（协议不对 / 内网回环 / 解析不到公网地址）。"""


def _public_addr(ip_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return bool(addr.is_global) and not addr.is_multicast


async def _host_ips(host: str, port: int) -> list[str]:
    """解析主机名 → IP 列表（字面量 IP 直接返回）。"""
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeUrlError(f"域名解析失败：{host}") from exc
    return sorted({str(info[4][0]) for info in infos})


async def ensure_public_url(url: str, *, schemes: tuple[str, ...] = ("http", "https")) -> str:
    """校验 URL：协议白名单 + 主机名解析出的**所有**地址都是公网。返回原串。"""
    value = str(url or "").strip()
    if not value:
        raise UnsafeUrlError("地址为空")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise UnsafeUrlError("地址格式不对") from exc
    scheme = parts.scheme.lower()
    if scheme not in schemes:
        raise UnsafeUrlError(f"不支持的协议：{parts.scheme or '空'}")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise UnsafeUrlError("缺少主机名")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost") \
            or host.endswith(".local") or host.endswith(".internal"):
        raise UnsafeUrlError("不允许访问本机/内网主机")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeUrlError("端口不合法") from exc
    if not (0 < port < 65536):
        raise UnsafeUrlError("端口不合法")
    ips = await _host_ips(host, port)
    if not ips or not all(_public_addr(ip) for ip in ips):
        raise UnsafeUrlError("不允许访问内网/回环地址")
    return value


def origin_of(url: str) -> tuple[str, str, int]:
    """(scheme, host, port) —— 默认端口补齐，便于比较是否同源。"""
    parts = urlsplit(str(url or ""))
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port or (443 if scheme == "https" else 80 if scheme == "http" else 0)
    except ValueError:
        port = 0
    return scheme, host, port


def same_origin(a: str, b: str) -> bool:
    oa, ob = origin_of(a), origin_of(b)
    return bool(oa[1]) and oa == ob
