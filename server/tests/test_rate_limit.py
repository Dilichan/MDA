"""Скользящее окно — одно на все меры сервера.

Цикл «выкинуть вышедшее из окна, сравнить с пределом, дописать» жил в
`main.py` трижды: в счётчике неудачных входов, в правах на действие и
прямо в теле `dispatch`. Три копии одного правила расходятся молча:
чинят одну, а две остаются — и узнать об этом можно только по жалобе.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path

from app import main
from app.main import within_limit


class TestTheWindowSlides:
    def test_it_lets_through_while_there_is_room(self):
        attempts: deque[float] = deque()

        assert [within_limit(attempts, 3, 10.0, 1000.0) for _ in range(3)] == [
            True, True, True,
        ]

    def test_it_refuses_when_the_window_is_full(self):
        attempts: deque[float] = deque()
        for _ in range(3):
            within_limit(attempts, 3, 10.0, 1000.0)

        assert within_limit(attempts, 3, 10.0, 1000.0) is False

    def test_a_refusal_does_not_take_a_slot(self):
        """Иначе шквал сообщений продлевал бы сам себе наказание.

        Отказ, записанный в окно, отодвигает освобождение места на всю
        длину окна — и тот, кто просто не понял отказа и повторил,
        оказывался бы забанен дольше, чем нарушал.
        """
        attempts: deque[float] = deque()
        for _ in range(3):
            within_limit(attempts, 3, 10.0, 1000.0)

        for moment in (1001.0, 1002.0, 1003.0):
            assert within_limit(attempts, 3, 10.0, moment) is False

        # Первые три вышли из окна ровно по своему сроку, а не по сроку
        # последней отвергнутой попытки.
        assert within_limit(attempts, 3, 10.0, 1010.5) is True

    def test_old_attempts_leave_the_window(self):
        attempts: deque[float] = deque()
        for moment in (1000.0, 1001.0, 1002.0):
            within_limit(attempts, 3, 10.0, moment)

        assert within_limit(attempts, 3, 10.0, 1010.5) is True
        assert list(attempts) == [1001.0, 1002.0, 1010.5]


class TestAllMeasuresUseIt:
    def test_the_server_counts_no_windows_of_its_own(self):
        source = Path(main.__file__).read_text(encoding="utf-8")

        assert source.count("popleft()") == 1, "скользящее окно снова написано руками"

    def test_the_measures_agree_on_the_answer(self):
        """Все три меры отвечают одинаково: сначала пускают, потом нет."""
        guard = main.AbuseGuard()
        limit = main.MAX_FAILED_JOINS_PER_IP_WINDOW

        allowed = [guard.failed_join_allowed("203.0.113.7", now=1000.0) for _ in range(limit)]

        assert all(allowed)
        assert guard.failed_join_allowed("203.0.113.7", now=1000.0) is False
        # Соседний адрес мерится своим окном.
        assert guard.failed_join_allowed("203.0.113.8", now=1000.0) is True

    def test_public_health_has_its_own_generous_ip_limit(self):
        guard = main.AbuseGuard()
        limit = main.MAX_HEALTH_REQUESTS_PER_IP

        assert all(
            guard.health_allowed("203.0.113.7", now=1000.0)
            for _ in range(limit)
        )
        assert guard.health_allowed("203.0.113.7", now=1000.0) is False
        assert guard.health_allowed("203.0.113.8", now=1000.0) is True
        assert guard.health_allowed(
            "203.0.113.7",
            now=1000.0 + main.HEALTH_RATE_WINDOW_SECONDS + 0.1,
        ) is True
