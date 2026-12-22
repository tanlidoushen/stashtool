"""ed2k 哈希（vendored 自 stash-webhook-scanner 的 `app/ed2k`，原源 web-mount-packs）。

115 盘算法：按 9728000B（1024*9500）分块 → 每块 MD4 → 拼接全部块哈希 →
文件大小是块大小整数倍时补一个「MD4 空哈希」→ 整体再做一次 MD4 → hex。

MD4 由 pycryptodome 提供（requirements.txt 已加）；不要改回 hashlib ——
OpenSSL 3 默认不加载 legacy provider，`hashlib` 里没有 md4。
"""
from __future__ import annotations

from typing import Iterator, Union

from Crypto.Hash.MD4 import MD4Hash

__all__ = ["Ed2kHash", "ed2k_hash"]

MD4_BLOCK_SIZE: int = 1024 * 9500
MD4_EMPTY_HASH: bytes = b"\x31\xd6\xcf\xe0\xd1\x6a\xe9\x31\xb7\x3c\x59\xd7\xe0\xc0\x89\xc0"

Buffer = Union[bytes, bytearray, memoryview]


class Ed2kHash:
    """流式 ed2k（增量 update + digest，任意 chunk 边界安全）。"""

    def __init__(self, b: Buffer = b""):
        self.block_hashes = bytearray()
        self._last_hashobj = MD4Hash()
        self._remainder = 0
        self.update(b)

    def update(self, b: Buffer) -> None:
        size = len(b)
        if not size:
            return
        block_hashes = self.block_hashes
        remainder = self._remainder
        last_hashobj = self._last_hashobj
        m = memoryview(b)
        start = 0
        if remainder:
            start = MD4_BLOCK_SIZE - remainder
            last_hashobj.update(m[:start])
            block_hashes[-16:] = last_hashobj.digest()
        if start < size:
            for start in range(start, size, MD4_BLOCK_SIZE):
                last_hashobj = MD4Hash(m[start:start + MD4_BLOCK_SIZE])
                block_hashes += last_hashobj.digest()
        self._remainder = (size - start) % MD4_BLOCK_SIZE
        self._last_hashobj = last_hashobj

    def digest(self) -> bytes:
        block_hashes = self.block_hashes
        if not self._remainder:
            block_hashes = block_hashes + MD4_EMPTY_HASH
        return MD4Hash(block_hashes).digest()

    def hexdigest(self) -> str:
        return self.digest().hex()


def _chunk_iter(buf: Buffer) -> Iterator[Buffer]:
    m = memoryview(buf)
    for i in range(0, len(m), MD4_BLOCK_SIZE):
        yield m[i:i + MD4_BLOCK_SIZE]


def ed2k_hash(data: Buffer) -> tuple:
    """内存数据 → (filesize, ed2k_hex)。大文件走 `Ed2kHash` 流式，别用这个。"""
    block_hashes = bytearray()
    filesize = 0
    for chunk in _chunk_iter(data):
        block_hashes += MD4Hash(chunk).digest()
        filesize += len(chunk)
    if not filesize % MD4_BLOCK_SIZE:
        block_hashes += MD4_EMPTY_HASH
    return filesize, MD4Hash(block_hashes).hexdigest()
