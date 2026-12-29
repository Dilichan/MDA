"""Плагин Decky не запускает `systemctl` без конца, пока служба жива и молчит.

Что видит человек на Steam Deck. Служба MDA жива — процесс `--service`
держит замок каталога данных, systemd считает юнит активным, — но её
локальный API не отвечает: файла сокета нет или сокет принимает
подключение и молчит. Панель MDA в Gaming Mode и окно комнаты спрашивают
`status()` раз в секунду, следующий вопрос — после ответа предыдущего.
Каждый вопрос начинал новый цикл восстановления бэкенда
(`linux/decky/main.py`, `_ensure_service_locked`): `systemctl --user start`
и `is-active` раз в секунду до предохранителя `SERVICE_START_LIMIT` (90 с),
отказ — и следующий вопрос сразу начинал следующие 90 с. Замер на Steam
Deck 14.10.2026: за 200 с — 198 процессов `systemctl` без конца, первый
отказ человек видит через 90 с, второй опрашивающий ждёт 180 с.

Требование. После неудачного цикла восстановления тот же честный отказ
приходит сразу и без единого процесса, пока факты прежние: тот же живой
владелец замка каталога данных и пауза не прошла. После паузы — ровно один
новый цикл; пауза растёт вдвое после каждого отказа до предела. Сменился
владелец замка (окно Desktop Mode закрылось, зависшая служба умерла) —
восстановление начинается сразу, без ожидания паузы и без второй службы
рядом с живой. Служба ответила — счёт отказов начинается заново.

Настоящие здесь бэкенд плагина целиком, `app/main.py --service` (замок
`SingleInstance` с номером владельца), локальный API `LocalApiBridge`,
процессы, Unix-сокеты и `sh`. Стенды — из `test_decky_service_regression_r3`:
`systemctl --user` по договору systemd для юнита `Type=simple` (каждый
вызов дописывает строку в `systemctl.log` до ответа — это счёт запущенных
процессов), `Application` с подготовкой вместо `bootstrap()` той же длины
и на том же месте, AppImage — сценарий `sh`.

Время. Длина паузы — само требование, поэтому промежуток от отказа до
следующего цикла здесь измеряется. Предохранитель `SERVICE_START_LIMIT` и
паузы `RETRY_PAUSE_FIRST`/`RETRY_PAUSE_LIMIT` уменьшены подменой констант
модуля, порядок событий тот же. Всё остальное ждёт фактов: записей стенда,
строк `systemctl.log`, ответа API; сроки — предохранители самой проверки.

Требуют Linux (`fcntl`, `/proc`, Unix-сокеты): гоняются в контейнере
`mda-linux-test`.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.regression.test_decky_service_regression_r3 import _Deck, _load_backend, _plugin

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="замок flock, /proc, Unix-сокеты и Decky — Linux"
)

# Строка `systemctl.log`, с которой начинается цикл восстановления бэкенда.
START = "--user start mda.service"
# Панель спрашивает раз в секунду после ответа. Проверка спрашивает чаще:
# в каждую паузу попадает много вопросов, и каждый должен обойтись без процессов.
POLL_GAP = 0.25
# Запас на передачу отказа и шаг опроса при сравнении промежутка с паузой.
EARLY, LATE = 0.5, 2.0


def _systemctl(deck: _Deck) -> list[str]:
    """Вызовы `systemctl` по порядку — по строке на каждый запущенный процесс."""
    log = deck.record / "systemctl.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _wait_fact(fact: Callable[[], bool], what: str, guard: float = 60.0) -> None:
    """Дождаться факта; срок — только предохранитель проверки."""
    deadline = time.monotonic() + guard
    while not fact():
        if time.monotonic() > deadline:
            pytest.fail(f"{what}: нет и через {guard:.0f} с")
        time.sleep(0.05)


def _systemd_starts_unit(deck: _Deck, stage: str, **env: str) -> int:
    """systemd сам поднял юнит (вход в сессию) — до того, как панель спросила.

    Возвращает номер процесса службы, дождавшись её записи `stage`:
    `booting` — замок каталога данных взят, подготовка идёт, API нет;
    `ready` — API открыт.
    """
    launched = len(deck.started())
    subprocess.run(
        ["systemctl", "--user", "start", "mda.service"],
        env={**os.environ, **env},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=30,
    )
    new = deck.started()[launched:]
    assert [by for by, _pid in new] == ["systemd"], f"юнит не запущен: {new}"
    pid = new[0][1]
    _wait_fact(
        lambda: (deck.record / f"{stage}-{pid}").exists() or not deck.alive(pid),
        f"служба юнита дошла до «{stage}»",
    )
    assert deck.alive(pid), f"служба юнита вышла, не дойдя до «{stage}»"
    return pid


@dataclass
class _Question:
    """Один вопрос панели: когда задан, когда пришёл ответ, ответ и `systemctl` за это время."""

    began: float
    ended: float
    state: object
    systemctl: list[str]

    @property
    def recovery(self) -> bool:
        """Вопрос начал цикл восстановления."""
        return START in self.systemctl


async def _ask(plugin, deck: _Deck, guard: float) -> _Question:
    before = len(_systemctl(deck))
    began = time.monotonic()
    try:
        state = await asyncio.wait_for(plugin.status(), timeout=guard)
    except TimeoutError:
        pytest.fail(f"status(): ответа нет и через {guard:.0f} с")
    return _Question(began, time.monotonic(), state, _systemctl(deck)[before:])


async def _panel(
    plugin, deck: _Deck, *, recoveries: int, guard: float, asked: list[_Question] | None = None
) -> list[_Question]:
    """Панель: `status()` за `status()`, следующий — после ответа, до `recoveries` циклов.

    Вопрос, начавший цикл, ждёт его конца: опрос заканчивается отказом
    последнего цикла восстановления.
    """
    asked = [] if asked is None else asked
    deadline = time.monotonic() + guard
    while sum(question.recovery for question in asked) < recoveries:
        left = deadline - time.monotonic()
        if left <= 0:
            pytest.fail(
                f"за {guard:.0f} с меньше {recoveries} циклов восстановления:\n{_story(asked)}"
            )
        asked.append(await _ask(plugin, deck, left))
        await asyncio.sleep(POLL_GAP)
    return asked


def _story(asked: list[_Question]) -> str:
    """Что видела панель — для сообщения о провале; вопросы без процессов подряд — одной строкой."""
    if not asked:
        return "  вопросов не было"
    origin, lines, quiet = asked[0].began, [], []

    def flush() -> None:
        if quiet:
            lines.append(
                f"  +{quiet[0].began - origin:5.1f} … +{quiet[-1].ended - origin:5.1f} с: "
                f"{len(quiet)} вопр. без systemctl → {quiet[-1].state}"
            )
            quiet.clear()

    for question in asked:
        if not question.systemctl:
            quiet.append(question)
            continue
        flush()
        calls: dict[str, int] = {}
        for call in question.systemctl:
            verb = call.removeprefix("--user ").removesuffix(" mda.service")
            calls[verb] = calls.get(verb, 0) + 1
        made = ", ".join(f"{verb}×{count}" for verb, count in calls.items())
        lines.append(
            f"  +{question.began - origin:5.1f} … +{question.ended - origin:5.1f} с: "
            f"systemctl {made} → {question.state}"
        )
    flush()
    return "\n".join(lines)


def _assert_paused(asked: list[_Question], pauses: list[float] | None, what: str) -> None:
    """После каждого отказанного цикла — отказы без процессов, потом ровно один новый цикл.

    `pauses` — ожидаемые паузы между отказом и следующим циклом; `None` —
    длину не сравнивать (вопрос сам по себе идёт дольше паузы).
    """
    story = _story(asked)
    cycles = [index for index, question in enumerate(asked) if question.recovery]
    for question in asked:
        assert question.systemctl.count(START) <= 1, (
            f"{what}: один вопрос запустил несколько циклов восстановления:\n{story}"
        )
        assert question.recovery or not question.systemctl, (
            f"{what}: вопрос без цикла восстановления всё же запускал systemctl:\n{story}"
        )
    for number, (first, second) in enumerate(itertools.pairwise(cycles), start=1):
        assert second - first > 1, (
            f"{what}: после отказа №{number} следующий же вопрос снова начал цикл "
            f"восстановления — systemctl запускается при каждом опросе, без паузы:\n{story}"
        )
        if pauses is None:
            continue
        gap = asked[second].began - asked[first].ended
        pause = pauses[number - 1]
        assert pause - EARLY <= gap <= pause + LATE, (
            f"{what}: после отказа №{number} новый цикл начался через {gap:.1f} с, "
            f"а пауза — {pause:.0f} с:\n{story}"
        )


# ------------------------------------------------------------------ (а)


@linux_only
def test_live_service_without_api_gets_the_refusal_at_once_and_systemctl_only_after_a_pause(
    tmp_path, monkeypatch
):
    """Ключевое требование: служба жива, сокета нет — отказ сразу, `systemctl` только после паузы.

    Служба повисла в подготовке: процесс `--service` держит замок, юнит
    активен, API не открыт. Первый вопрос панели проходит цикл
    восстановления и получает `SERVICE_NOT_ANSWERING`. Пока идёт пауза,
    каждый следующий вопрос — и действие из панели (`call()`) — получает тот
    же отказ сразу, и ни одного процесса `systemctl`. После паузы — ровно
    один новый цикл, и пауза растёт: 4 с, 8 с и не больше предела 8 с
    (в бэкенде 30 с вдвое до 300 с).
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setattr(backend, "SERVICE_START_LIMIT", 2.0)
    monkeypatch.setattr(backend, "RETRY_PAUSE_FIRST", 4.0, raising=False)
    monkeypatch.setattr(backend, "RETRY_PAUSE_LIMIT", 8.0, raising=False)
    plugin = _plugin(backend)
    try:
        _systemd_starts_unit(deck, "booting", MDA_TEST_START_DELAY="3600")

        async def scenario():
            asked = await _panel(plugin, deck, recoveries=1, guard=30)
            # Человек нажал «Пауза всех загрузок» в ту же паузу.
            before = len(_systemctl(deck))
            try:
                await asyncio.wait_for(plugin.call("download.pause_all"), timeout=30)
                acted = "служба ответила"
            except RuntimeError as error:
                acted = str(error)
            spawned = _systemctl(deck)[before:]
            await _panel(plugin, deck, recoveries=4, guard=90, asked=asked)
            return asked, acted, spawned

        asked, acted, spawned = asyncio.run(scenario())
    finally:
        deck.cleanup()

    story = _story(asked)
    assert all(question.state == {"error": backend.SERVICE_NOT_ANSWERING} for question in asked), (
        f"служба жива и молчит — каждый ответ панели должен быть честным отказом:\n{story}"
    )
    _assert_paused(asked, [4.0, 8.0, 8.0], "служба жива, сокета нет")
    assert acted == backend.SERVICE_NOT_ANSWERING and not spawned, (
        f"действие из панели в паузу получило «{acted}» и запустило systemctl {spawned}"
    )


@linux_only
def test_live_service_whose_socket_stays_silent_gets_the_refusal_without_systemctl(
    tmp_path, monkeypatch
):
    """Ключевое требование: сокет принимает подключение и молчит — в паузу ни одного `systemctl`.

    Служба жива и держит замок, файл сокета есть, подключение проходит, а
    ответа нет: главный поток службы занят. Каждый вопрос панели тратит одну
    быструю проверку сокета (её предохранитель — 10 с в `_request`), но
    цикл восстановления с `systemctl` после отказа не повторяет, пока не
    прошла пауза; после паузы — ровно один новый цикл. Пауза здесь 15 с:
    больше одной проверки сокета, иначе в неё не попал бы ни один вопрос.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setattr(backend, "SERVICE_START_LIMIT", 1.0)
    monkeypatch.setattr(backend, "RETRY_PAUSE_FIRST", 15.0, raising=False)
    monkeypatch.setattr(backend, "RETRY_PAUSE_LIMIT", 30.0, raising=False)
    plugin = _plugin(backend)
    silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    api = Path(backend.socket_path())
    try:
        _systemd_starts_unit(deck, "booting", MDA_TEST_START_DELAY="3600")
        # Подключения встают в очередь сокета, но их никто не читает.
        api.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        silent.bind(str(api))
        silent.listen(64)
        asked = asyncio.run(_panel(plugin, deck, recoveries=2, guard=150))
    finally:
        silent.close()
        with contextlib.suppress(OSError):
            api.unlink()
        deck.cleanup()

    story = _story(asked)
    assert all(question.state == {"error": backend.SERVICE_NOT_ANSWERING} for question in asked), (
        f"служба жива и молчит — каждый ответ панели должен быть честным отказом:\n{story}"
    )
    _assert_paused(asked, None, "сокет принимает и молчит")


@linux_only
def test_panel_and_room_window_share_one_recovery_of_a_live_silent_service(tmp_path, monkeypatch):
    """Ключевое требование: два опрашивающих при зависшей службе — один цикл на двоих.

    Панель и окно комнаты спрашивают службу раз в секунду, независимо друг
    от друга. Окно комнаты спрашивает, пока панель ещё ждёт свой цикл
    восстановления. Раньше оно, дождавшись замка, начинало свой цикл и
    получало отказ вдвое позже (на Steam Deck — 180 с). Отказ панели
    годится и окну: факты те же.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setattr(backend, "SERVICE_START_LIMIT", 2.0)
    # Пауза длиннее проверки: второй цикл мог бы начать только второй опрашивающий.
    monkeypatch.setattr(backend, "RETRY_PAUSE_FIRST", 3600.0, raising=False)
    monkeypatch.setattr(backend, "RETRY_PAUSE_LIMIT", 3600.0, raising=False)
    plugin = _plugin(backend)
    try:
        _systemd_starts_unit(deck, "booting", MDA_TEST_START_DELAY="3600")
        baseline = len(_systemctl(deck))

        async def asker(first_question: asyncio.Event | None) -> list[_Question]:
            if first_question is not None:
                # Окно комнаты открылось, когда панель уже ждёт цикл.
                await first_question.wait()
                await asyncio.sleep(0.1)
            answers = []
            for _ in range(3):
                answers.append(await _ask(plugin, deck, 60))
                await asyncio.sleep(POLL_GAP)
            return answers

        async def panel_and_room_window():
            asking = asyncio.Event()

            async def panel_asks():
                asking.set()
                return await asker(None)

            return await asyncio.gather(panel_asks(), asker(asking))

        panel, room = asyncio.run(panel_and_room_window())
        started = [call for call in _systemctl(deck)[baseline:] if call == START]
    finally:
        deck.cleanup()

    answers = [question.state for question in (*panel, *room)]
    assert all(state == {"error": backend.SERVICE_NOT_ANSWERING} for state in answers), (
        f"панель и окно комнаты получили {answers}"
    )
    waited = room[0].ended - panel[0].ended
    assert len(started) == 1, (
        f"панель и окно комнаты за шесть вопросов начали {len(started)} циклов восстановления; "
        f"окно комнаты получило первый отказ через {waited:.1f} с после панели"
    )


# ------------------------------------------------------------------ (б)


@linux_only
@pytest.mark.parametrize("change", ["окно закрылось", "зависшая служба умерла"])
def test_changed_lock_owner_starts_recovery_at_once_and_gets_the_service_answer(
    change, tmp_path, monkeypatch
):
    """Ключевое требование: сменился владелец замка — восстановление сразу, без ожидания паузы.

    «Окно закрылось»: в Desktop Mode открыто окно MDA — оно держит замок,
    служба не поднимается, и панель получает `SERVICE_NOT_STARTED`. Человек
    закрыл окно и вернулся в Gaming Mode: следующий вопрос панели обязан
    поднять службу и получить её снимок, а не ждать паузы.
    «Зависшая служба умерла»: служба держала замок и молчала
    (`SERVICE_NOT_ANSWERING`), потом её убил systemd-oomd. Следующий вопрос
    поднимает новую службу — одну, рядом с живой второй нет.

    Пауза здесь длиннее любой проверки: снять её может только смена фактов.
    Пока факты прежние, повторный вопрос получает тот же отказ без
    `systemctl` — иначе проверка не про паузу.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setattr(backend, "RETRY_PAUSE_FIRST", 3600.0, raising=False)
    monkeypatch.setattr(backend, "RETRY_PAUSE_LIMIT", 3600.0, raising=False)
    limit = backend.SERVICE_START_LIMIT
    plugin = _plugin(backend)
    window = None
    try:
        if change == "окно закрылось":
            window = deck.launch(by="окно", cold_start=0)
            deck.wait_for("ready", window)
            owner, refusal = window.pid, backend.SERVICE_NOT_STARTED
        else:
            monkeypatch.setattr(backend, "SERVICE_START_LIMIT", 2.0)
            owner = _systemd_starts_unit(deck, "booting", MDA_TEST_START_DELAY="3600")
            refusal = backend.SERVICE_NOT_ANSWERING

        async def scenario():
            first = await _ask(plugin, deck, 120)
            again = await _ask(plugin, deck, 120)
            if window is not None:
                (deck.record / "stop").write_bytes(b"")
                window.wait(timeout=30)
            else:
                os.kill(owner, signal.SIGKILL)
                _wait_fact(lambda: not deck.alive(owner), "зависшая служба умерла")
            # Новая служба стартует быстро; ждать её можно сколько положено бэкендом.
            monkeypatch.setattr(backend, "SERVICE_START_LIMIT", limit)
            monkeypatch.setenv("MDA_TEST_START_DELAY", "1")
            launched = len(deck.started())
            after = await _ask(plugin, deck, 60)
            return first, again, after, deck.started()[launched:]

        first, again, after, new = asyncio.run(scenario())
        living = deck.living()
    finally:
        deck.cleanup()
        if window is not None and window.poll() is None:
            window.kill()
            window.wait(timeout=10)

    assert first.state == {"error": refusal}, f"{change}: первый ответ панели {first.state}"
    assert again.state == {"error": refusal} and not again.systemctl, (
        f"{change}: пока факты прежние, повторный вопрос должен сразу получить тот же отказ "
        f"без systemctl, а получил {again.state} и запустил {again.systemctl}"
    )
    assert "error" not in after.state, (
        f"{change}: владелец замка сменился, а панель получила {after.state} — "
        "пауза держится дольше фактов, при которых был отказ"
    )
    assert [by for by, _pid in new] == ["systemd"] and living == ["systemd"], (
        f"{change}: после смены владельца запущены {new}, живы {living}"
    )


# ------------------------------------------------------------------ (в)


@linux_only
def test_answer_resets_the_pause_to_the_first_one(tmp_path, monkeypatch):
    """Ключевое требование: служба ответила — следующий отказ снова с первой паузой.

    Служба повисла в подготовке, панель получила два отказа (пауза выросла
    до 8 с). Службу сняли, systemd поднял новую, и панель получила её
    снимок. Потом новую службу попросили уйти (`app.quit`), и она повисла в
    остановке: API закрыт первым (`_on_quit`), замок у неё — владелец тот
    же. Пауза после следующего отказа — снова первая (4 с), а не
    продолжение прежнего счёта (16 с).
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setattr(backend, "SERVICE_START_LIMIT", 2.0)
    monkeypatch.setattr(backend, "RETRY_PAUSE_FIRST", 4.0, raising=False)
    monkeypatch.setattr(backend, "RETRY_PAUSE_LIMIT", 64.0, raising=False)
    plugin = _plugin(backend)
    try:
        hung = _systemd_starts_unit(deck, "booting", MDA_TEST_START_DELAY="3600")

        async def scenario():
            before = await _panel(plugin, deck, recoveries=2, guard=60)
            os.kill(hung, signal.SIGKILL)
            _wait_fact(lambda: not deck.alive(hung), "зависшая служба умерла")
            fresh = _systemd_starts_unit(
                deck, "ready", MDA_TEST_START_DELAY="0", MDA_TEST_QUIT_DELAY="3600"
            )
            answered = await _ask(plugin, deck, 30)
            # Просит уйти не панель: её счёт сбрасывает только её же вопрос.
            # Ответа на `app.quit` нет — Qt 6 испускает aboutToQuit прямо
            # в quit(), и служба закрывает API раньше, чем отвечает.
            with contextlib.suppress(RuntimeError, OSError, TimeoutError):
                await asyncio.wait_for(_plugin(backend)._request("app.quit", {}), timeout=15)
            _wait_fact(
                lambda: (deck.record / f"yielding-{fresh}").exists(), "служба закрыла API и уходит"
            )
            after = await _panel(plugin, deck, recoveries=2, guard=60)
            return before, answered, after

        before, answered, after = asyncio.run(scenario())
    finally:
        deck.cleanup()

    _assert_paused(before, [4.0], "до ответа службы")
    assert "error" not in answered.state, f"новая служба не ответила панели: {answered.state}"
    story = _story(after)
    assert all(question.state == {"error": backend.SERVICE_NOT_ANSWERING} for question in after), (
        f"служба уходит и молчит — каждый ответ панели должен быть честным отказом:\n{story}"
    )
    _assert_paused(after, [4.0], "после ответа службы")
