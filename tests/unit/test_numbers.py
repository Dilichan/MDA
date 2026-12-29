"""Число из чужого JSON — одно правило на yt-dlp и FFprobe."""

from __future__ import annotations

import pytest

from mediadl.utils.numbers import as_float, as_int


def test_strings_and_floats_become_ints():
    assert as_int("1920") == 1920
    assert as_int(29.97) == 29
    assert as_float("23.976") == 23.976


def test_junk_is_none():
    """Ключевое требование: отрицательный битрейт из битого потока — не значение."""
    assert as_int(None) is None
    assert as_int(True) is None
    assert as_int(-5) is None
    assert as_int("N/A") is None
    assert as_float(-0.5) is None
    assert as_float(False) is None


def test_infinity_is_junk_too():
    """Ключевое требование: `1e400` из чужого JSON не роняет разбор.

    `json.loads("1e400")` даёт `inf`, а `int` от неё бросает
    `OverflowError`, которой никто не ждёт: разбор ссылки обрывался
    отказом «Не удалось выполнить операцию». В сообщениях комнаты ту же
    ловушку уже закрыл `protocol.clean_count`.
    """
    import json

    huge = json.loads("1e400")

    assert as_int(huge) is None
    assert as_float(huge) is None
    assert as_int("Infinity") is None
    assert as_float("-Infinity") is None
    assert as_int(float("nan")) is None


@pytest.mark.parametrize("converter", ["as_int", "as_float"])
def test_integer_too_large_for_float_is_safe_junk_with_normal_control(
    converter, request, monkeypatch, tmp_path,
):
    from mediadl.utils import numbers
    from tests.unit.test_remote_media_boundaries import immutable_module

    revision = request.config.getoption("--egress-baseline-revision", default="")
    if revision:
        monkeypatch.setenv("MDA_TEST_HOSTILE_MEDIA_REVISION", revision)
    module = immutable_module("mediadl.utils._oversized_baseline_numbers", "utils/numbers.py",
                              numbers, tmp_path, monkeypatch)
    convert = getattr(module, converter)
    assert convert(2**4096) is None
    assert convert(-(2**4096)) is None
    assert convert(0) == 0
    assert convert("123") == 123
    assert convert("1.5") == (1 if converter == "as_int" else 1.5)
