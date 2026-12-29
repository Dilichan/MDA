"""Input surface for a downloaded file supplied by another participant.

Manifests/playlists are resolved by the owned network downloader, never by a
local media probe or merger. A filename extension does not establish trust.
This restricts supported demuxers/protocols, not arbitrary native decoder code.
"""

from __future__ import annotations

# Flat video/audio containers, text subtitles and yt-dlp's generated chapter
# metadata. In particular: no HLS, concat, image sequences or device inputs.
FLAT_MEDIA_FORMATS = (
    "mov,matroska,webm,avi,asf,flv,mpeg,mpegts,ogg,"
    "mp3,wav,flac,aac,ac3,eac3,dts,amr,aiff,ape,au,dsf,wv,tta,"
    "srt,ass,webvtt,ffmetadata"
)


def flat_file_input_options(*, descriptor: bool = False) -> list[str]:
    """Options for one FFmpeg/FFprobe local input, before its -i/filename."""
    return ["-protocol_whitelist", "fd" if descriptor else "file",
            "-format_whitelist", FLAT_MEDIA_FORMATS]
