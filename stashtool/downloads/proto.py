"""极简 protobuf 编解码：只实现 CloudDrive2 用到的那几个消息。

为什么不装官方生成的 pb2：
- 生成代码需要 protoc / grpcio-tools，且要把 clouddrive.proto 一起放进仓库；
- 我们只碰十来条消息，字段号固定写在 `cd2.py` 的调用点上，代码自解释、零构建依赖。

编码：`varint` / `tagged` 几个小函数拼字节流；
解码：`parse()` 把一段字节拆成 `{字段号: [(wire, 值)]}`，再按需取字符串/整数/嵌套消息。
未识别的字段一律跳过（proto 的向后兼容就是靠这个）。
"""
from __future__ import annotations

import struct
from typing import Any, Dict, Iterable, List, Tuple

VARINT = 0
I64 = 1
LEN = 2
I32 = 5


# ---------------------------------------------------------------- 编码
def varint(value: int) -> bytes:
    """无符号 varint（负数按补码当 64 位处理）。"""
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def key(field: int, wire: int) -> bytes:
    return varint((field << 3) | wire)


def string(field: int, value: Any) -> bytes:
    """string / bytes 字段（wire=2）。"""
    if value is None:
        return b""
    data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return key(field, LEN) + varint(len(data)) + data


def message(field: int, payload: bytes) -> bytes:
    """嵌套消息字段（wire=2）。"""
    return key(field, LEN) + varint(len(payload)) + payload


def bool_(field: int, value: bool) -> bytes:
    return key(field, VARINT) + varint(1 if value else 0)


def int_(field: int, value: int) -> bytes:
    return key(field, VARINT) + varint(value)


def double(field: int, value: float) -> bytes:
    return key(field, I64) + struct.pack("<d", value)


def repeated_string(field: int, values: Iterable[str]) -> bytes:
    return b"".join(string(field, value) for value in values)


# ---------------------------------------------------------------- 解码
def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    shift = 0
    result = 0
    while True:
        if pos >= len(buf):
            raise ValueError("varint 越界")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint 过长")


def parse(buf: bytes) -> Dict[int, List[Tuple[int, Any]]]:
    """拆成 {字段号: [(wire, 值)]}；wire=0 是 int、wire=1 是 float、wire=2 是 bytes。"""
    out: Dict[int, List[Tuple[int, Any]]] = {}
    pos = 0
    total = len(buf)
    while pos < total:
        tag, pos = _read_varint(buf, pos)
        field, wire = tag >> 3, tag & 0x07
        if field == 0:
            raise ValueError("字段号 0 非法")
        if wire == VARINT:
            value, pos = _read_varint(buf, pos)
        elif wire == I64:
            value = struct.unpack("<d", buf[pos:pos + 8])[0]
            pos += 8
        elif wire == LEN:
            size, pos = _read_varint(buf, pos)
            value = buf[pos:pos + size]
            pos += size
        elif wire == I32:
            value = struct.unpack("<f", buf[pos:pos + 4])[0]
            pos += 4
        else:
            raise ValueError(f"不支持的 wire 类型 {wire}")
        out.setdefault(field, []).append((wire, value))
    return out


def get_str(fields: Dict[int, Any], field: int, default: str = "") -> str:
    for wire, value in reversed(fields.get(field) or []):
        if wire == LEN:
            return bytes(value).decode("utf-8", "replace")
    return default


def get_int(fields: Dict[int, Any], field: int, default: int = 0) -> int:
    for wire, value in reversed(fields.get(field) or []):
        if wire == VARINT:
            return int(value)
    return default


def get_bool(fields: Dict[int, Any], field: int, default: bool = False) -> bool:
    value = get_int(fields, field, -1)
    return default if value < 0 else bool(value)


def get_double(fields: Dict[int, Any], field: int, default: float = 0.0) -> float:
    for wire, value in reversed(fields.get(field) or []):
        if wire in (I64, I32):
            return float(value)
    return default


def get_bytes(fields: Dict[int, Any], field: int, default: bytes = b"") -> bytes:
    for wire, value in reversed(fields.get(field) or []):
        if wire == LEN:
            return bytes(value)
    return default


def get_all_bytes(fields: Dict[int, Any], field: int) -> List[bytes]:
    return [bytes(value) for wire, value in fields.get(field) or [] if wire == LEN]


def get_map_str(fields: Dict[int, Any], field: int) -> Dict[int, str]:
    """`map<uint32, string>`：每个条目是一条嵌套消息 {1: key, 2: value}。"""
    out: Dict[int, str] = {}
    for raw in get_all_bytes(fields, field):
        entry = parse(raw)
        out[get_int(entry, 1)] = get_str(entry, 2)
    return out
