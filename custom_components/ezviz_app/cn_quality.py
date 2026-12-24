"""Sanitized, read-only camera quality capabilities from the existing CN resources.

This parser NEVER makes network calls or changes the camera. Raw resource data,
serials, signed URLs, session ids, and unknown vendor strings are never exposed.
"""
from __future__ import annotations

from collections.abc import Mapping

_LABELS = frozenset({"流畅", "均衡", "标清", "高清", "超清", "极清", "3K", "4K"})


def _level(value):
    # bool is an int subclass; keep only true integer levels in a small range.
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 2:
        value = int(value)
    return value if type(value) is int and 0 <= value <= 9 else None


def _stream_type(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value in ("1", "2"):
        value = int(value)
    return value if type(value) is int and value in (1, 2) else None


def _match_camera(camera, resource_id: str, serial: str, channel: int) -> bool:
    if not isinstance(camera, Mapping):
        return False
    if camera.get("cameraId") is not None and str(camera["cameraId"]) != resource_id:
        return False
    if camera.get("resourceId") is not None and str(camera["resourceId"]) != resource_id:
        return False
    if camera.get("deviceSerial") is not None and str(camera["deviceSerial"]) != serial:
        return False
    for key in ("channelNo", "localIndex"):
        if camera.get(key) is not None and str(camera[key]) != str(channel):
            return False
    return True


def sanitized_quality_capabilities(pagelist: dict, resource: dict, *, serial: str, channel: int) -> dict:
    """Return only recognized quality labels, levels and stream mappings.

    An advertised level is NOT proof that this App-account client can change it.
    Never infer the mapping of '标清' from a static SDK level table.
    """
    result = {
        "state": "not_reported", "source": "none", "current_video_level": None,
        "quality_options": [], "read_only": True, "switch_control": "not_verified",
    }
    if not isinstance(pagelist, Mapping) or not isinstance(resource, Mapping):
        return result
    rid = resource.get("resourceId")
    if not isinstance(rid, str) or not rid or resource.get("deviceSerial") != serial or str(resource.get("localIndex")) != str(channel):
        result["state"] = "resource_mismatch"
        return result
    cameras = pagelist.get("CHANNEL")
    camera = cameras.get(rid) if isinstance(cameras, Mapping) else None
    if camera is not None and not _match_camera(camera, rid, serial, channel):
        result["state"] = "camera_mismatch"
        return result
    sources = []
    if isinstance(camera, Mapping):
        sources.append(("camera_infos", camera))
    sources.append(("resource_infos", resource))
    quality_map = pagelist.get("VIDEO_QUALITY")
    if isinstance(quality_map, Mapping) and rid in quality_map:
        sources.append(("video_quality_map", {"videoQualityInfos": quality_map[rid]}))
    for _, node in sources:
        if result["current_video_level"] is None:
            result["current_video_level"] = _level(node.get("videoLevel"))
    for name, node in sources:
        raw_options = node.get("videoQualityInfos")
        if not isinstance(raw_options, list):
            continue
        result["source"] = name
        unique = set()
        options = []
        for item in raw_options[:24]:
            if not isinstance(item, Mapping):
                continue
            video_level = _level(item.get("videoLevel"))
            if video_level is None:
                continue
            stream_type = _stream_type(item.get("streamType"))
            # Unknown labels are never copied verbatim from untrusted cloud data.
            raw_name = item.get("videoQualityName")
            label = raw_name if isinstance(raw_name, str) and raw_name in _LABELS else "未标注"
            identity = (video_level, stream_type, label)
            if identity in unique:
                continue
            unique.add(identity)
            options.append({"video_level": video_level, "stream_type": stream_type, "name": label})
            if len(options) == 12:
                break
        result["quality_options"] = options
        result["state"] = "available" if options else "empty_or_unrecognized"
        if options:
            break
    return result


def mapped_stream(snapshot, level=None):
    """Resolve one unambiguous advertised stream. Never infer from level."""
    if not isinstance(snapshot, Mapping) or snapshot.get("state") != "available":
        return None
    if level is None:
        level = snapshot.get("current_video_level")
    if type(level) is not int:
        return None
    matches = [q for q in snapshot.get("quality_options", []) if q.get("video_level") == level]
    streams = {q.get("stream_type") for q in matches}
    return next(iter(streams)) if len(streams) == 1 and streams <= {1, 2} else None


def highest_quality_option(snapshot) -> dict | None:
    """Return the highest unambiguous quality option (preferring main stream 1)."""
    if not isinstance(snapshot, Mapping) or snapshot.get("state") != "available":
        return None
    candidates = [
        dict(q)
        for q in snapshot.get("quality_options", [])
        if isinstance(q, Mapping)
        and type(q.get("video_level")) is int
        and mapped_stream(snapshot, q["video_level"]) in (1, 2)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda q: (1 if q.get("stream_type") == 1 else 0, q["video_level"]))
