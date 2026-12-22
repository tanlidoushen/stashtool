"""动图（animation）预处理：纯 Python 去音轨 + 封面首帧重编码。

Telegram 只在 mp4 **无音轨**时才把它当动图内联循环播放；带音轨会被当成普通视频
消息（不自动播放）。Stash 生成的 `paths.preview` 预览 mp4 自带一条 AAC 音轨，所以
推 TG 前必须先去掉：

1. 有 ffmpeg 且要求插封面首帧 → `build_cover_animation()`：封面自己放大+高斯模糊
   铺满背景、封面完整居中（不出现黑边），整条重编码为无音轨 mp4；
2. 没有 ffmpeg / 编码失败 → `strip_audio()`：把 moov 里 handler_type == 'soun' 的
   trak 原地换成**同长度** free 盒，总长度与所有绝对偏移（stco/co64）都不变，
   不重编码、毫秒级、零第三方依赖。

移植自 stash-webhook-scanner 的 `app/notify/{mp4util,anim}.py`，去掉了对
config/日志前缀的耦合（日志走 stashtool 自己的 logger）。
临时文件只写 /dev/shm（内存盘，写不下再退回系统临时目录），产物只以 bytes 返回。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from typing import Iterator, Optional, Tuple

log = logging.getLogger("stashtool.scrape.notify")

# 优先宿主挂载的静态二进制，其次 PATH，最后才用 pip 包（本项目默认没装）
FFMPEG_CANDIDATES = ("/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg")

BLUR_SIGMA = 18           # 背景模糊强度
BG_BRIGHTNESS = -0.08     # 背景稍微压暗，突出居中封面
OUT_FPS = 25
ENCODE_TIMEOUT = 120


# ── mp4 盒解析（纯 Python，不依赖第三方包）────────────────────────────

def iter_boxes(buf, start: int = 0, end: Optional[int] = None
               ) -> Iterator[Tuple[int, int, bytes, int]]:
    """遍历 [start, end) 内的 mp4 盒，产出 (pos, size, type, header_size)。

    碰到尺寸不合法 / 越界就停（宁可真机自愈也不抛异常给调用方）。
    """
    if end is None:
        end = len(buf)
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(buf[pos:pos + 4], "big")
        typ = bytes(buf[pos + 4:pos + 8])
        hdr = 8
        if size == 1:                      # 64 位尺寸
            if pos + 16 > end:
                return
            size = int.from_bytes(buf[pos + 8:pos + 16], "big")
            hdr = 16
        elif size == 0:                    # 到文件尾
            size = end - pos
        if size < hdr or pos + size > end:
            return
        yield pos, size, typ, hdr
        pos += size


def find_box(buf, start: int, end: int, typ: bytes) -> Optional[Tuple[int, int, int]]:
    """在 [start, end) 内找第一个指定类型的盒，返回 (pos, size, header_size)。"""
    for pos, size, t, hdr in iter_boxes(buf, start, end):
        if t == typ:
            return pos, size, hdr
    return None


def _moov(buf) -> Optional[Tuple[int, int, int]]:
    return find_box(buf, 0, len(buf), b"moov")


def handler_type(buf, trak_pos: int, trak_size: int, trak_hdr: int) -> Optional[bytes]:
    """读 trak/mdia/hdlr 的 handler_type（b'vide' / b'soun' / b'text' …）。"""
    start = trak_pos + trak_hdr
    end = trak_pos + trak_size
    mdia = find_box(buf, start, end, b"mdia")
    if not mdia:
        return None
    m_pos, m_size, m_hdr = mdia
    hdlr = find_box(buf, m_pos + m_hdr, m_pos + m_size, b"hdlr")
    if not hdlr:
        return None
    h_pos, _h_size, h_hdr = hdlr
    # hdlr 载荷：version/flags(4) + pre_defined(4) + handler_type(4)
    off = h_pos + h_hdr + 8
    if off + 4 > len(buf):
        return None
    return bytes(buf[off:off + 4])


def video_dimensions(buf) -> Optional[Tuple[int, int]]:
    """读第一个视频轨 tkhd 的像素宽高，返回 (width, height)；解析失败返回 None。"""
    moov = _moov(buf)
    if not moov:
        return None
    m_pos, m_size, m_hdr = moov
    for t_pos, t_size, t_type, t_hdr in iter_boxes(buf, m_pos + m_hdr, m_pos + m_size):
        if t_type != b"trak":
            continue
        if handler_type(buf, t_pos, t_size, t_hdr) != b"vide":
            continue
        tkhd = find_box(buf, t_pos + t_hdr, t_pos + t_size, b"tkhd")
        if not tkhd:
            return None
        k_pos, k_size, k_hdr = tkhd
        payload = k_pos + k_hdr
        if payload + 4 > len(buf):
            return None
        version = buf[payload]
        # tkhd 载荷：width 在 v0 偏移 76 / v1 偏移 84（16.16 定点）
        off = 76 if version == 0 else 84
        if payload + off + 8 > k_pos + k_size:
            return None
        w = int.from_bytes(buf[payload + off:payload + off + 4], "big") / 65536.0
        h = int.from_bytes(buf[payload + off + 4:payload + off + 8], "big") / 65536.0
        if w <= 0 or h <= 0:
            return None
        return int(round(w)), int(round(h))
    return None


def has_audio(buf) -> bool:
    """moov 里是否还有 soun 轨道。"""
    moov = _moov(buf)
    if not moov:
        return False
    m_pos, m_size, m_hdr = moov
    for t_pos, t_size, t_type, t_hdr in iter_boxes(buf, m_pos + m_hdr, m_pos + m_size):
        if t_type == b"trak" and handler_type(buf, t_pos, t_size, t_hdr) == b"soun":
            return True
    return False


def strip_audio(buf) -> Tuple[bytes, int]:
    """去掉所有音频轨道，返回 (新 bytes, 被去掉的音轨数)。

    无法解析（非 mp4 / moov 缺失）时**原样返回** (buf, 0)，由调用方决定是否仍发送。
    """
    if not buf:
        return buf, 0
    moov = _moov(buf)
    if not moov:
        return buf, 0

    m_pos, m_size, m_hdr = moov
    out = bytearray(buf)
    removed = 0
    for t_pos, t_size, t_type, t_hdr in list(iter_boxes(buf, m_pos + m_hdr, m_pos + m_size)):
        if t_type != b"trak":
            continue
        if handler_type(buf, t_pos, t_size, t_hdr) != b"soun":
            continue
        # 同长度 free 盒：保持所有绝对偏移（stco/co64）不变
        out[t_pos:t_pos + 4] = t_size.to_bytes(4, "big")
        out[t_pos + 4:t_pos + 8] = b"free"
        out[t_pos + 8:t_pos + t_size] = b"\x00" * (t_size - 8)
        removed += 1
    return (bytes(out) if removed else buf), removed


# ── ffmpeg：封面首帧 ───────────────────────────────────────────────

def ffmpeg_exe() -> Optional[str]:
    """返回可用的 ffmpeg 可执行文件路径，没有则 None。"""
    for path in FFMPEG_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # 可选依赖，装了就用
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def _tmpdirs():
    """优先 /dev/shm（内存盘），其次系统临时目录。"""
    for base in ("/dev/shm", None):
        try:
            yield tempfile.mkdtemp(prefix="tg_anim_", dir=base)
        except Exception:  # noqa: BLE001
            continue


def cover_filter(width: int, height: int, cover_seconds: float) -> str:
    """封面首帧滤镜链：封面自己放大+模糊铺满背景，封面完整居中，再与预览 concat。"""
    w, h = int(width), int(height)
    return (
        # 0 = 封面图（-loop 1 -t <cover_seconds> 输入）
        f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
        f"gblur=sigma={BLUR_SIGMA},eq=brightness={BG_BRIGHTNESS}[bg];"
        f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p,setsar=1,fps={OUT_FPS},"
        f"trim=duration={float(cover_seconds)},setpts=PTS-STARTPTS[c];"
        # 1 = 预览视频
        f"[1:v]setsar=1,fps={OUT_FPS}[p];"
        f"[c][p]concat=n=2:v=1:a=0[v]"
    )


def _encode(exe: str, tmp: str, preview_mp4: bytes, cover_jpg: bytes,
            width: int, height: int, cover_seconds: float) -> Optional[bytes]:
    src_preview = os.path.join(tmp, "preview.mp4")
    src_cover = os.path.join(tmp, "cover.jpg")
    dst = os.path.join(tmp, "out.mp4")
    with open(src_preview, "wb") as f:
        f.write(preview_mp4)
    with open(src_cover, "wb") as f:
        f.write(cover_jpg)

    cmd = [
        exe, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-loop", "1", "-t", f"{float(cover_seconds)}", "-i", src_cover,
        "-i", src_preview,
        "-filter_complex", cover_filter(width, height, cover_seconds),
        "-map", "[v]", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        dst,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=ENCODE_TIMEOUT)
    if proc.returncode != 0 or not os.path.exists(dst):
        log.warning("[scrape] 动图封面首帧编码失败 (rc=%s)：%s", proc.returncode,
                    (proc.stderr or "").strip()[-300:])
        return None
    with open(dst, "rb") as f:
        data = f.read()
    return data or None


def build_cover_animation(preview_mp4, cover_jpg, width, height, cover_seconds: float = 2.0,
                          *, exe: Optional[str] = None) -> Optional[bytes]:
    """封面前置一段静止画面 + 动态预览，返回无音轨 mp4 bytes；不可用返回 None。

    Args:
        preview_mp4: Stash 预览 mp4 原始字节（可带音轨，输出统一 -an）
        cover_jpg: 封面截图原始字节（JPEG/PNG 均可，ffmpeg 自己识别）
        width, height: 输出尺寸（通常取预览的像素宽高）
        cover_seconds: 封面停留秒数（<=0 直接返回 None）
        exe: 可选的 ffmpeg 路径覆盖（门禁用）
    """
    if not preview_mp4 or not cover_jpg or not width or not height:
        return None
    if float(cover_seconds or 0) <= 0:
        return None
    exe = exe or ffmpeg_exe()
    if not exe:
        log.info("[scrape] 未找到 ffmpeg，跳过封面首帧（退回纯去音轨）")
        return None

    for tmp in _tmpdirs():
        try:
            data = _encode(exe, tmp, preview_mp4, cover_jpg, int(width), int(height),
                           cover_seconds)
            if data:
                return data
            return None          # 编码本身失败：换目录也无意义
        except subprocess.TimeoutExpired:
            log.warning("[scrape] 动图封面首帧编码超时（%ss）", ENCODE_TIMEOUT)
            return None
        except OSError as exc:   # /dev/shm 满、文件写不下 → 试下一个目录
            log.info("[scrape] 临时目录 %s 不可用（%s），换下一个", tmp, exc)
            continue
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 动图封面首帧异常：%s", exc)
            return None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return None
