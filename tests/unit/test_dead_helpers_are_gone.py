"""Помощники без единого вызова удалены — чинить в них было бы нечего."""

from __future__ import annotations

import pytest

from mediadl.core import models
from mediadl.utils import formatting, logging, paths


@pytest.mark.parametrize(
    ("module", "name"),
    [
        (paths, "ensure_unique_path"),
        (paths, "is_within"),
        (formatting, "format_percent"),
        (logging, "get_logger"),
        (models, "DownloadProgress"),
    ],
)
def test_no_caller_no_helper(module, name):
    assert not hasattr(module, name), name


def test_a_format_has_no_second_description_and_no_unread_flag():
    """Ключевое требование: описание формата — одно, в format_selector."""
    assert not hasattr(models.MediaFormat, "describe")
    assert "is_original" not in models.MediaFormat.model_fields
