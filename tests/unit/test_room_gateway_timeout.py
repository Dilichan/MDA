"""Бесконечное ожидание допустимо только у своего фрагментного шлюза."""

import pytest

from tests.unit.test_player_runtime import make_player


@pytest.mark.parametrize("url", [
    "https://example.test/movie.mp4", "http://127.0.0.1:9000/ordinary.mp4",
    "http://localhost:9000/abcdefghijklmnopqrstuvwxyz012345/media",
    "http://127.0.0.2:9000/abcdefghijklmnopqrstuvwxyz012345/media",
    "http://127.0.0.1:bad/abcdefghijklmnopqrstuvwxyz012345/media", "http://[",
    "http://user@127.0.0.1:9000/abcdefghijklmnopqrstuvwxyz012345/media",
    "http://127.0.0.1:9000/abcdefghijklmnopqrstuvwxyz012345/media?foreign=1",
    "http://127.0.0.1:9000/abcdefghijklmnopqrstuvwxyz012345/media#foreign",
])
def test_external_or_malformed_url_retains_finite_timeout_after_room(monkeypatch, url):
    """Переход из комнаты к обычной ссылке не наследует вечное ожидание."""
    player = make_player(monkeypatch)
    try:
        player.load("http://127.0.0.1:9000/abcdefghijklmnopqrstuvwxyz012345/media")
        assert player._mpv.texts["network-timeout"] == "0"
        player.load(url)
        assert float(player._mpv.texts["network-timeout"]) > 0
    finally:
        player.shutdown()
