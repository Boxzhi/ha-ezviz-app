"""Internal H.264 fallback profiles. Source-codec passthrough is preferred.
The fallback limits CPU and avoids upscaling the source.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VideoProfile:
    name: str
    fps: int
    max_width: int
    bitrate_kbps: int
    maxrate_kbps: int
    buffer_kbps: int
    gop: int
    filtergraph: str


VIDEO_PROFILES = {
    "h264_compatible": VideoProfile(
        "h264_compatible", 10, 640, 750, 900, 1200, 20,
        "fps=10,scale=w=640:h=-2:flags=fast_bilinear,format=yuv420p",
    ),
    "h264_balanced": VideoProfile(
        "h264_balanced", 15, 960, 1500, 1800, 2200, 30,
        "fps=15,scale=w='min(960,iw)':h=-2:flags=fast_bilinear,format=yuv420p",
    ),
    "h264_hd": VideoProfile(
        "h264_hd", 18, 1280, 2200, 2700, 3400, 36,
        "fps=18,scale=w='min(1280,iw)':h=-2:flags=fast_bilinear,format=yuv420p",
    ),
    "h264_fhd": VideoProfile(
        "h264_fhd", 20, 1920, 3200, 4000, 4800, 40,
        "fps=20,scale=w='min(1920,iw)':h=-2:flags=fast_bilinear,format=yuv420p",
    ),
}


def get_video_profile(mode: str) -> VideoProfile | None:
    """Return a transcoding profile, or None for source-codec passthrough."""
    if mode in ("hevc_copy", "source_copy"):
        return None
    return VIDEO_PROFILES.get(mode, VIDEO_PROFILES["h264_compatible"])
