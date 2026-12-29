"""Canonical language tags shared by download choices and persisted options."""

from __future__ import annotations


def language_tag(value: str | None) -> str:
    """Keep the full tag: choosing a regional track must remain explicit."""
    return (value or "").strip().replace("_", "-").lower()
