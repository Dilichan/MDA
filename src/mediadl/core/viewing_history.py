"""Small source-bound contexts and compressed, observed playback intervals.

Wall time is only for calendar attribution. Elapsed time is measured by the
player's monotonic reports; a clock jump creates an unknown calendar interval.
No paths or URLs belong to this local history model.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

HISTORY_SEGMENTS = 256
KINDS = frozenset({"local", "url", "personal", "cache", "unknown"})
_LANGUAGE = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{1,8}){0,3}\Z")


def hexadecimal(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and all(c in "0123456789abcdef" for c in value)


def language(value: object, *, subtitles: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    result = value.lower()
    if subtitles and result == "off":
        return result
    return result if _LANGUAGE.fullmatch(result) else ""


def history_title(value: str) -> str:
    value = " ".join(value.split())[:160]
    if "://" in value or value.startswith(("/", "\\")) or re.match(r"[A-Za-z]:[\\/]", value):
        return ""
    return value


@dataclass(frozen=True, slots=True)
class ViewingContext:
    session: str
    visit: str
    kind: str
    title: str = ""
    collection: str = ""

    def __post_init__(self) -> None:
        if (not hexadecimal(self.session, 32) or not hexadecimal(self.visit, 32)
                or self.kind not in KINDS or (self.collection and not hexadecimal(self.collection, 32))):
            raise ValueError("Invalid viewing context")

    def payload(self) -> dict[str, Any]:
        result = asdict(self)
        result["title"] = history_title(self.title)
        return {**result, "segments": [], "motion": [], "limited": False, "unknown": 0.0}


def append_motion(history: dict[str, Any], start: float, end: float,
                  start_position: float, end_position: float) -> None:
    rows = history["motion"]
    if (rows and abs(rows[-1][1] - start) < 0.002 and abs(rows[-1][3] - start_position) < 0.002
            and end - rows[-1][0] <= 3602):
        rows[-1][1], rows[-1][3] = end, end_position
        return
    if len(rows) >= HISTORY_SEGMENTS:
        history["limited"] = True
        return
    rows.append([start, end, start_position, end_position])


def append_segment(history: dict[str, Any], *, end: float, elapsed: float,
                   start_position: float, end_position: float,
                   previous_wall: float | None, room: bool,
                   audio: str = "", subtitle: str = "",
                   explicit_audio: bool = False, explicit_subtitle: bool = False) -> None:
    """Only called for an already validated pair of moving player reports."""
    if (previous_wall is None or not math.isfinite(end)
            or abs(end - previous_wall - elapsed) > 0.25):
        history["unknown"] += elapsed
        return
    start = end - elapsed
    try:
        offset = datetime.fromtimestamp(start).astimezone().utcoffset()
    except (ValueError, OverflowError, OSError):
        history["unknown"] += elapsed
        return
    offset_minutes = int(offset.total_seconds() / 60) if offset is not None else 0
    audio, subtitle = language(audio), language(subtitle, subtitles=True)
    row = [start, end, start_position, end_position, offset_minutes, audio, subtitle,
           bool(explicit_audio and audio), bool(explicit_subtitle and subtitle and subtitle != "off"), bool(room)]
    rows = history["segments"]
    if rows:
        previous = rows[-1]
        if start < previous[1] - 0.002:
            history["unknown"] += elapsed
            return
        if (previous[4:] == row[4:]
                and abs(previous[1] - start) < 0.002
                and abs(previous[3] - start_position) < 0.002
                and int((previous[0] + offset_minutes * 60) // 3600)
                == int((end + offset_minutes * 60) // 3600)):
            previous[1], previous[3] = end, end_position
            return
    if len(rows) >= HISTORY_SEGMENTS:
        history["limited"] = True
        history["unknown"] += elapsed
        return
    rows.append(row)


def validate_history(value: Any) -> None:
    expected = {"session", "visit", "kind", "title", "collection", "segments", "limited", "unknown"}
    if not isinstance(value, dict) or set(value) not in (expected, expected | {"motion"}):
        raise ValueError("Invalid viewing history")
    ViewingContext(value["session"], value["visit"], value["kind"], value["title"], value["collection"])
    if (not isinstance(value["title"], str) or value["title"] != history_title(value["title"])
            or type(value["limited"]) is not bool or type(value["unknown"]) not in {int, float}
            or not math.isfinite(value["unknown"]) or not 0 <= value["unknown"] <= 1e12
            or not isinstance(value["segments"], list) or len(value["segments"]) > HISTORY_SEGMENTS):
        raise ValueError("Invalid viewing detail")
    previous = -1.0
    for row in value["segments"]:
        if (not isinstance(row, list) or len(row) != 10
                or any(type(number) not in {int, float} or not math.isfinite(number)
                       or not 0 <= number <= 1e12 for number in row[:4])
                or row[0] < previous or row[1] <= row[0] or row[3] <= row[2]
                or row[1] > 253402214399 or row[1] - row[0] > 3602
                or row[3] - row[2] > 8 * (row[1] - row[0]) + 0.1
                or type(row[4]) is not int or not -1440 <= row[4] <= 1440
                or row[5] != language(row[5]) or row[6] != language(row[6], subtitles=True)
                or any(type(flag) is not bool for flag in row[7:])
                or (row[7] and not row[5]) or (row[8] and row[6] in {"", "off"})):
            raise ValueError("Invalid observed viewing interval")
        previous = row[1]
    previous = -1.0
    motion = value.get("motion", [])
    if not isinstance(motion, list) or len(motion) > HISTORY_SEGMENTS:
        raise ValueError("Invalid monotonic viewing evidence")
    for row in motion:
        if (not isinstance(row, list) or len(row) != 4
                or any(type(number) not in {int, float} or not math.isfinite(number)
                       or not 0 <= number <= 1e12 for number in row)
                or row[0] < previous or row[1] <= row[0] or row[3] <= row[2]
                or row[1] - row[0] > 3602 or row[3] - row[2] > 8 * (row[1] - row[0]) + 0.1):
            raise ValueError("Invalid monotonic viewing interval")
        previous = row[1]
