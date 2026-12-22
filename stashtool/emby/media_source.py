"""Emby MediaSource 构建（场景详情 / PlaybackInfo / 主题预览 / 空 src1 共用一份口径）。

此前 MediaSource 字典至少四处各拼一份（mapping/scene.py 的详情页、router.playback_payload、
theme_media.theme_media_source、stubs_extra 的裸 PlaybackInfo），字段增删容易漏一处；
公共模式「整条替换成公开测试片」也散在多个调用点。这里集中：
- `apply_public_test_video(source, url)`：唯一实现（public_mode 里保留同名导出）；
- `scene_media_source(...)`：场景 MediaSource；`detail=True` 为详情页形状（不含
  IsRemote/DirectStreamUrl/ETag），否则为 PlaybackInfo 形状（含三者，并套公共测试片）；
- `preview_media_source(...)`：`preview-scene-*` 主题预览；
- `empty_media_source(item_id="src1")`：裸 PlaybackInfo 的空源（上游 sjp 同形）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def apply_public_test_video(media_source: Dict[str, Any], url: str) -> Dict[str, Any]:
    """公共模式：就地替换 Emby MediaSource 的所有播放地址，并返回原对象。"""
    if url:
        media_source.update({
            "Path": url,
            "Protocol": "Http",
            "Container": "mp4",
            "IsRemote": True,
            "DirectStreamUrl": url,
            "SupportsDirectPlay": True,
            "SupportsDirectStream": True,
            "SupportsTranscoding": False,
        })
    return media_source


def scene_media_source(*, item_id: str, name: str, path: str, container: str,
                       duration: float, size: Any, bitrate: Any,
                       media_streams: List[Dict[str, Any]], detail: bool = False,
                       public_url: str = "") -> Dict[str, Any]:
    """场景 MediaSource；`detail=True` 给详情页 DTO（照 sjp 详情形状），否则 PlaybackInfo。"""
    source: Dict[str, Any] = {
        "Id": item_id,
        "Name": name,
        "Path": path,
        "Protocol": "File",
        "Type": "Default",
        "Container": container,
        "RunTimeTicks": int(duration * 10000000) if duration else 0,
        "Size": int(size) if size else 0,
        "Bitrate": bitrate if bitrate else 0,
        "SupportsDirectPlay": True,
        "SupportsDirectStream": True,
        "SupportsTranscoding": False,
        "MediaStreams": media_streams,
        "DefaultAudioStreamIndex": 1,
        "DefaultSubtitleStreamIndex": -1,
    }
    if not detail:
        source["IsRemote"] = False
        source["DirectStreamUrl"] = f"/Videos/{item_id}/stream?static=true&MediaSourceId={item_id}"
        source["ETag"] = item_id
        apply_public_test_video(source, public_url)
    return source


def preview_media_source(*, ms_id: str, item_id: str, ticks: Optional[int],
                         public_url: str = "") -> Dict[str, Any]:
    """`preview-scene-*` 主题预览片的 MediaSource（mediaStreams 固定 0=视频 / 1=音频）。"""
    source = {
        "Id": ms_id,
        "Name": "预览",
        "Container": "mp4",
        "Type": "Default",
        "Protocol": "Http",
        "IsRemote": False,
        "SupportsDirectPlay": False,
        "SupportsDirectStream": True,
        "SupportsTranscoding": False,
        "DirectStreamUrl": f"/Videos/{item_id}/stream?static=true&MediaSourceId={ms_id}",
        "RunTimeTicks": ticks,
        "DefaultAudioStreamIndex": 1,
        "MediaStreams": [
            {"Type": "Video", "Index": 0, "Codec": "h264", "IsDefault": True,
             "IsInterlaced": False, "VideoRange": "SDR"},
            {"Type": "Audio", "Index": 1, "Codec": "aac", "IsDefault": True},
        ],
    }
    return apply_public_test_video(source, public_url)


def empty_media_source(item_id: str = "src1") -> Dict[str, Any]:
    """裸 `/PlaybackInfo` 的空 MediaSource（上游 sjp 回 `src1` 的那份形状）。"""
    ident = item_id or "src1"
    return {
        "Id": ident,
        "Protocol": "File",
        "MediaStreams": [],
        "SupportsDirectPlay": True,
        "SupportsTranscoding": False,
        "IsRemote": False,
        "Type": "Default",
        "SupportsDirectStream": True,
        "DirectStreamUrl": f"/Videos//stream?static=true&MediaSourceId={ident}",
        "ETag": ident,
        "DefaultAudioStreamIndex": 1,
        "DefaultSubtitleStreamIndex": -1,
    }
