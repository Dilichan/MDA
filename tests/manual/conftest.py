"""Explicit artifact selection for isolated packaged checks."""

from __future__ import annotations

import sys

import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--packaged-appimage", default="",
        help="New AppImage visible inside the canonical Linux test container",
    )


@pytest.fixture(autouse=True)
def explicit_packaged_appimage(request, monkeypatch):
    target = request.config.getoption("--packaged-appimage")
    if target:
        if not sys.platform.startswith("linux"):
            raise pytest.UsageError("--packaged-appimage requires Linux")
        monkeypatch.setenv("MDA_TEST_APPIMAGE", target)
        monkeypatch.setenv("APPIMAGE_EXTRACT_AND_RUN", "1")
