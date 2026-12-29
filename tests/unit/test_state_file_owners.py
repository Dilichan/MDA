"""Владельцы файлов состояния при чужих дескрипторах: настройки, ключи SSH, карта фрагментов.

Три файла, которые может читать или заменять другой процесс (другой
экземпляр MDA, антивирус, индексатор), — ``settings.json``,
``известные_серверы.json`` и ``фрагменты.json`` докачки комнаты. На Windows
обычное чтение во время замены получает отказ совместного доступа, а замена
отказывает, пока файл открыт обычным ``open()``. Прежний код считал первое
порчей (умолчания вместо настроек, «ключи повреждены», удалённая скачанная
часть), а второе терял (запись настроек, ключ сервера, отметка фрагмента).

Сценарии на каждого владельца:

* чтение во время замены не превращается в порчу;
* запись при чужом ``open()`` дожидается освобождения и не теряется;
* постоянный отказ (каталог на месте файла, ACL, «только чтение») даёт
  прежний честный итог без ожидания предела повторов в 2 с.

Удержания настоящие (``tests/unit/sharing_holds.py``): каждое проверяет,
что обычное чтение под ним действительно отказывает. На Linux открытый файл
замене не мешает; там проверяется, что замена осталась обычным
``os.replace`` без ожидания.

С ``--state-owners-baseline-revision REV`` каждая проверка идёт в отдельном
дочернем pytest, который импортирует ``src`` ревизии ``REV`` (обратный ход).
Архив можно заранее положить в
``tests/.pytest_cache/state-owners-baseline-REV.tar`` для контейнера без git.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from mediadl.config.settings import AppSettings
from mediadl.downloader.exceptions import DownloadError
from mediadl.services.vps_install import InstallError, KnownHosts
from mediadl.watch import fragmented, pinned_http
from tests.unit import sharing_holds
from tests.unit.isolated_child import run_isolated_child
from tests.unit.sharing_holds import WATCHDOG_SECONDS, Hold, plain_reader, released_after

ROOT = Path(__file__).resolve().parents[2]
CHILD_FLAG = "MDA_STATE_OWNERS_CHILD"
EXPECTED_SOURCE = "MDA_STATE_OWNERS_SOURCE"
CHILD_BOUND = 120.0

# Немедленный отказ — миллисекунды, повтор до предела — около 2 с.
AT_ONCE_SECONDS = 1.0
# Удержание, которое отпускается во время вызова.
SHORT_HOLD_SECONDS = 0.1

windows_only = pytest.mark.skipif(
    sys.platform != "win32",
    reason="совместный доступ Windows: на Linux открытый файл не мешает чтению и замене",
)
linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="обычный os.replace без повторов — путь Linux",
)

HOST = "203.0.113.7"
OTHER_HOST = "198.51.100.4"
KEY = "SHA256:старый-ключ"
OTHER_KEY = "SHA256:второй-ключ"
URL = "https://example.com/media/ACDEFG/abc123/film.mp4"
CHUNK = 1024


# ------------------------------------------------------------ обратный ход


@pytest.fixture(scope="module")
def baseline_source(request, tmp_path_factory) -> Path | None:
    """``src`` исходной ревизии для детей обратного хода или ``None``."""
    revision = request.config.getoption("--state-owners-baseline-revision")
    if not revision or os.environ.get(CHILD_FLAG):
        return None
    if not re.fullmatch(r"[0-9a-f]{7,40}", revision):
        raise pytest.UsageError("--state-owners-baseline-revision expects a commit hash")
    saved = ROOT / "tests" / ".pytest_cache" / f"state-owners-baseline-{revision}.tar"
    if saved.is_file():
        packed = saved.read_bytes()
    else:
        packed = subprocess.run(
            ["git", "-c", f"safe.directory={ROOT}", "archive", revision, "src"],
            cwd=ROOT, check=True, capture_output=True,
        ).stdout
    target = tmp_path_factory.mktemp("state-owners-baseline")
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        archive.extractall(target, filter="data")
    source = target / "src"
    assert (source / "mediadl" / "__init__.py").is_file(), "baseline archive has no src/mediadl"
    return source


def _delegated(request, tmp_path: Path, source: Path | None) -> bool:
    """``True`` — проверку уже прогнал ребёнок на исходной ревизии, её исход повторён."""
    if os.environ.get(CHILD_FLAG) == request.node.name:
        import mediadl

        expected = Path(os.environ[EXPECTED_SOURCE]).resolve()
        assert Path(mediadl.__file__).resolve().is_relative_to(expected), (
            f"child imported {mediadl.__file__}, expected sources under {expected}"
        )
        return False
    if source is None:
        return False
    env = os.environ.copy()
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "MEDIADL_PORTABLE", "MDA_CHECK_RUN_ROOT"):
        env.pop(name, None)
    # Исходная ревизия первой; src этой копии остаётся в пути только затем,
    # чтобы общий conftest не поставил его впереди ещё раз.
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([str(source), str(ROOT / "src")]))
    env[CHILD_FLAG] = request.node.name
    env[EXPECTED_SOURCE] = str(source)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    run_isolated_child(
        Path(__file__).resolve(), request.node.name, tmp_path, timeout=CHILD_BOUND, env=env,
        cwd=ROOT, pytest_args=["-o", "pythonpath=", "--basetemp", str(tmp_path / "child-pytest")],
    )
    return True


@pytest.fixture
def delegated(request, tmp_path, baseline_source) -> Callable[[], bool]:
    """Зовётся первой строкой проверки: ``True`` — её прогнал ребёнок обратного хода."""
    return lambda: _delegated(request, tmp_path, baseline_source)


# ------------------------------------------------------------ общее


@pytest.fixture
def folder(tmp_path) -> Path:
    """Каталог данных проверки без посторонних файлов фикстур."""
    path = tmp_path / "data"
    path.mkdir()
    return path


def _names(path: Path) -> list[str]:
    return sorted(item.name for item in path.iterdir())


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


# Чтение пришлось на замену файла:
# * replace-in-progress — DELETE без совместного доступа: обычное чтение и
#   удаление отказывают, пока замена идёт; отпускается через 0,1 с;
# * rename-in-progress — DELETE с полным совместным доступом: обычный
#   open() отказывает, а удаление и переименование проходят.
READ_HOLDS = ["replace-in-progress", "rename-in-progress"]


@contextlib.contextmanager
def _held_for_reading(path: Path, kind: str) -> Iterator[Hold]:
    if kind == "replace-in-progress":
        hold, seconds = sharing_holds.replace_in_progress(path), SHORT_HOLD_SECONDS
    else:
        hold, seconds = sharing_holds.rename_in_progress(path), WATCHDOG_SECONDS
    with released_after(hold, seconds) as held:
        with pytest.raises(PermissionError):
            path.read_bytes()          # удержание настоящее: обычное чтение отказывает
        yield held


def _waited(hold: Hold, finished: float) -> bool:
    return hold.released_at is not None and finished >= hold.released_at


@contextlib.contextmanager
def _unreadable(path: Path) -> Iterator[None]:
    """Постоянный запрет чтения: ACL на Windows, права файла на Linux."""
    if sys.platform == "win32":
        with sharing_holds.read_data_denied(path):
            yield
        return
    if _is_root():
        pytest.skip("root читает файл без прав доступа")
    path.chmod(0)
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)


@contextlib.contextmanager
def _read_only(path: Path) -> Iterator[None]:
    """Атрибут «только чтение» Windows: его ставят чистильщики и копирование с диска."""
    path.chmod(stat.S_IREAD)
    try:
        yield
    finally:
        path.chmod(stat.S_IREAD | stat.S_IWRITE)


def _timed(action: Callable[[], object]) -> float:
    started = time.monotonic()
    action()
    return time.monotonic() - started


# ------------------------------------------------------------ settings.json


def _persons_settings() -> AppSettings:
    settings = AppSettings()
    settings.download.speed_limit_kib = 777
    settings.cookies.browser = "firefox"
    return settings


def _saved_limit(path: Path) -> int:
    return json.loads(path.read_text(encoding="utf-8"))["download"]["speed_limit_kib"]


def _settings_messages(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.name == "mediadl.config.settings" and record.levelno >= logging.WARNING]


@windows_only
@pytest.mark.parametrize("kind", READ_HOLDS)
def test_settings_read_during_replacement_keeps_the_persons_settings(
    delegated, folder, caplog, kind,
):
    """Запуск пришёлся на замену ``settings.json`` другим процессом.

    Прежний код считал отказ чтения порчей: человек получал умолчания, а
    файл уезжал в ``settings.broken.json`` или затирался первой же записью.
    """
    if delegated():
        return
    target = folder / "settings.json"
    _persons_settings().save(target)
    caplog.set_level(logging.WARNING, logger="mediadl.config.settings")
    with _held_for_reading(target, kind) as hold:
        loaded = AppSettings.load(target)
        finished = time.monotonic()
    messages = _settings_messages(caplog)
    assert (loaded.download.speed_limit_kib, loaded.cookies.browser) == (777, "firefox"), (
        "чтение во время замены стало «повреждено» и умолчаниями", messages)
    assert _names(folder) == ["settings.json"], ("файл человека отодвинут как испорченный", _names(folder))
    assert _saved_limit(target) == 777, "файл человека затёрт умолчаниями"
    assert not messages, messages
    if kind == "replace-in-progress":
        assert _waited(hold, finished), "удержание не мешало чтению: сценарий не воспроизведён"


@windows_only
def test_settings_save_outlasts_foreign_plain_reader(delegated, folder, caplog):
    """Пока сохраняются настройки, файл читает другой экземпляр или антивирус.

    Прежняя замена отказывала (ошибка 5), и изменение человека пропадало
    с одной строкой в журнале.
    """
    if delegated():
        return
    target = folder / "settings.json"
    AppSettings().save(target)
    caplog.set_level(logging.WARNING, logger="mediadl.config.settings")
    with released_after(plain_reader(target), SHORT_HOLD_SECONDS) as hold:
        _persons_settings().save(target)
        finished = time.monotonic()
    messages = _settings_messages(caplog)
    assert _saved_limit(target) == 777 and not messages, ("запись настроек потеряна", messages)
    assert _names(folder) == ["settings.json"], _names(folder)
    assert _waited(hold, finished), "чужой читатель не мешал замене: сценарий не воспроизведён"


@pytest.mark.parametrize("refusal", ["folder", "read-denied"])
def test_settings_permanent_read_refusal_moves_the_file_aside_at_once(
    delegated, folder, refusal,
):
    """Файл не читается совсем: прежний итог — он рядом как ``settings.broken.json``,
    запуск с умолчаниями, которые сохранены на место, и без ожидания предела."""
    if delegated():
        return
    target = folder / "settings.json"
    broken = folder / "settings.broken.json"
    loaded: list[AppSettings] = []
    if refusal == "folder":
        target.mkdir()
        (target / "внутри.txt").write_bytes(b"kept")
        elapsed = _timed(lambda: loaded.append(AppSettings.load(target)))
    else:
        _persons_settings().save(target)
        size = target.stat().st_size
        with _unreadable(target):
            elapsed = _timed(lambda: loaded.append(AppSettings.load(target)))
    assert elapsed < AT_ONCE_SECONDS, f"постоянный отказ повторялся {elapsed:.2f} с"
    assert loaded[0].download.speed_limit_kib == 0
    assert _names(folder) == ["settings.broken.json", "settings.json"], (
        "непрочитанный файл не отодвинут, умолчания не сохранены на его место", _names(folder))
    assert target.is_file() and _saved_limit(target) == 0
    if refusal == "folder":
        assert (broken / "внутри.txt").read_bytes() == b"kept"
    else:
        assert broken.stat().st_size == size, "прежний файл не сохранён рядом целиком"


@pytest.mark.parametrize("refusal", ["folder", pytest.param("read-only", marks=windows_only)])
def test_settings_save_onto_permanent_refusal_fails_at_once(delegated, folder, caplog, refusal):
    """Сохранить нельзя совсем: честная ошибка в журнале сразу, файл и каталог целы."""
    if delegated():
        return
    target = folder / "settings.json"
    caplog.set_level(logging.ERROR, logger="mediadl.config.settings")
    if refusal == "folder":
        target.mkdir()
        elapsed = _timed(lambda: _persons_settings().save(target))
        assert target.is_dir() and not any(target.iterdir())
    else:
        AppSettings().save(target)
        with _read_only(target):
            elapsed = _timed(lambda: _persons_settings().save(target))
        assert _saved_limit(target) == 0
    assert elapsed < AT_ONCE_SECONDS, f"постоянный отказ повторялся {elapsed:.2f} с"
    assert _settings_messages(caplog), "отказ сохранения не попал в журнал"
    assert _names(folder) == ["settings.json"], ("временный файл остался", _names(folder))


# ------------------------------------------------------------ известные_серверы.json


@windows_only
@pytest.mark.parametrize("kind", READ_HOLDS)
def test_trusted_keys_read_during_replacement_stay_trusted(delegated, folder, kind):
    """Список доверенных ключей читается, пока его заменяет другой экземпляр.

    Прежний код объявлял файл повреждённым: установка на VPS отказывала с
    советом удалить файл — и с ним все подтверждённые ключи.
    """
    if delegated():
        return
    path = folder / "известные_серверы.json"
    KnownHosts(path).remember(HOST, KEY)
    with _held_for_reading(path, kind) as hold:
        try:
            remembered = KnownHosts(path).remembered(HOST)
        except InstallError as error:
            pytest.fail(f"ключи, прочитанные во время замены, объявлены повреждёнными: {error}")
        finished = time.monotonic()
    assert remembered == KEY
    if kind == "replace-in-progress":
        assert _waited(hold, finished), "удержание не мешало чтению: сценарий не воспроизведён"


@windows_only
def test_trusted_key_save_outlasts_foreign_plain_reader(delegated, folder):
    """Человек подтверждает ключ, пока файл держит чужой обычный ``open()``.

    Прежняя замена отказывала, и подтверждение кончалось ``InstallError``.
    """
    if delegated():
        return
    path = folder / "известные_серверы.json"
    known = KnownHosts(path)
    known.remember(HOST, KEY)
    with released_after(plain_reader(path), SHORT_HOLD_SECONDS) as hold:
        try:
            known.remember(OTHER_HOST, OTHER_KEY)
        except InstallError as error:
            pytest.fail(f"подтверждённый ключ не сохранён из-за чужого читателя: {error}")
        finished = time.monotonic()
    again = KnownHosts(path)
    assert (again.remembered(HOST), again.remembered(OTHER_HOST)) == (KEY, OTHER_KEY)
    assert _names(folder) == ["известные_серверы.json"], ("временный файл остался", _names(folder))
    assert _waited(hold, finished), "чужой читатель не мешал замене: сценарий не воспроизведён"


@pytest.mark.parametrize("refusal", ["folder", "read-denied"])
def test_unreadable_trusted_keys_fail_closed_at_once(delegated, folder, refusal):
    """Файл не читается совсем: установка отказывает сразу, пароль не уходит."""
    if delegated():
        return
    path = folder / "известные_серверы.json"
    failures: list[InstallError] = []

    def ask() -> None:
        with pytest.raises(InstallError) as failure:
            KnownHosts(path).remembered(HOST)
        failures.append(failure.value)

    if refusal == "folder":
        path.mkdir()
        elapsed = _timed(ask)
    else:
        KnownHosts(path).remember(HOST, KEY)
        with _unreadable(path):
            elapsed = _timed(ask)
    assert elapsed < AT_ONCE_SECONDS, f"постоянный отказ повторялся {elapsed:.2f} с"
    assert "повреждён или недоступен" in str(failures[0])


@pytest.mark.parametrize("refusal", ["folder", pytest.param("read-only", marks=windows_only)])
def test_trusted_key_save_onto_permanent_refusal_fails_at_once(delegated, folder, refusal):
    """Сохранить ключ нельзя совсем: ``InstallError`` сразу, прежний ключ на месте."""
    if delegated():
        return
    path = folder / "известные_серверы.json"
    known = KnownHosts(path)
    known.remember(HOST, KEY)

    def confirm() -> None:
        with pytest.raises(InstallError):
            known.remember(HOST, OTHER_KEY)

    if refusal == "folder":
        path.unlink()
        path.mkdir()
        elapsed = _timed(confirm)
    else:
        with _read_only(path):
            elapsed = _timed(confirm)
        assert KnownHosts(path).remembered(HOST) == KEY
    assert elapsed < AT_ONCE_SECONDS, f"постоянный отказ повторялся {elapsed:.2f} с"
    assert known.remembered(HOST) == KEY
    assert _names(folder) == ["известные_серверы.json"], ("временный файл остался", _names(folder))


# ------------------------------------------------------------ фрагменты.json


def _store(part: Path) -> fragmented.ChunkStore:
    remote = pinned_http.RemoteFile(size=4 * CHUNK, etag='"e-1"', content_type="video/mp4")
    return fragmented.ChunkStore(part, URL, remote, chunk_size=CHUNK)


def _fragment(index: int) -> bytes:
    return bytes([index + 1]) * CHUNK


@windows_only
@pytest.mark.parametrize("kind", READ_HOLDS)
def test_fragment_map_read_during_replacement_keeps_downloaded_part(delegated, folder, kind):
    """Докачка ролика комнаты открывает карту, пока её заменяет другой процесс.

    Прежний код при любом отказе чтения удалял карту и уже скачанную часть
    (или падал, не сумев удалить карту) — копия начиналась заново.
    """
    if delegated():
        return
    part = folder / "part"
    first = _store(part)
    first.write(0, _fragment(0))
    first.write(1, _fragment(1))
    with _held_for_reading(first.manifest, kind) as hold:
        try:
            again = _store(part)
        except OSError as error:
            pytest.fail(f"карта, прочитанная во время замены, уронила докачку: {error!r}")
        finished = time.monotonic()
    assert again.completed_indices() == {0, 1}, "карта фрагментов сброшена"
    assert again.data.is_file(), "скачанная часть удалена"
    assert again.data.read_bytes()[:2 * CHUNK] == _fragment(0) + _fragment(1)
    if kind == "replace-in-progress":
        assert _waited(hold, finished), "удержание не мешало чтению: сценарий не воспроизведён"


@windows_only
def test_fragment_write_outlasts_foreign_plain_reader_of_the_map(delegated, folder):
    """Карту читает чужой обычный ``open()``, пока загрузка отмечает фрагмент.

    Прежняя замена карты отказывала, и загрузка падала с ошибкой записи.
    """
    if delegated():
        return
    part = folder / "part"
    store = _store(part)
    store.write(0, _fragment(0))
    with released_after(plain_reader(store.manifest), SHORT_HOLD_SECONDS) as hold:
        try:
            store.write(1, _fragment(1))
        except DownloadError as error:
            pytest.fail(f"чужой читатель карты уронил загрузку: {error.details!r}")
        finished = time.monotonic()
    assert _waited(hold, finished), "чужой читатель не мешал замене: сценарий не воспроизведён"
    assert _store(part).completed_indices() == {0, 1}, "отметка фрагмента потеряна"
    assert _names(part) == sorted([store.manifest.name, store.data.name]), _names(part)


@pytest.mark.parametrize("refusal", ["folder", "read-denied"])
def test_unreadable_fragment_map_keeps_its_old_outcome_at_once(delegated, folder, refusal):
    """Карта не читается совсем: прежний итог без ожидания предела.

    Каталог на месте карты — отказ открытия докачки; запрет чтения — докачка
    начинается заново с пустой картой.
    """
    if delegated():
        return
    part = folder / "part"
    first = _store(part)
    first.write(0, _fragment(0))
    opened: list[fragmented.ChunkStore] = []
    if refusal == "folder":
        first.manifest.unlink()
        first.manifest.mkdir()

        def reopen() -> None:
            with pytest.raises(OSError):
                _store(part)

        elapsed = _timed(reopen)
        assert first.data.read_bytes()[:CHUNK] == _fragment(0)
    else:
        with _unreadable(first.manifest):
            elapsed = _timed(lambda: opened.append(_store(part)))
        assert opened[0].completed_indices() == set()
        assert json.loads(first.manifest.read_text(encoding="utf-8"))["completed"] == []
    assert elapsed < AT_ONCE_SECONDS, f"постоянный отказ повторялся {elapsed:.2f} с"


@windows_only
@pytest.mark.parametrize("kind", READ_HOLDS)
def test_saved_fragments_read_during_replacement_still_promise_the_kept_part(
    delegated, folder, kind,
):
    """Отказ загрузки совпал с заменой карты: «скачанное сохранено» говорится по факту.

    Прежнее обычное чтение считало отказ пустой картой, и человеку
    не говорили, что повтор продолжит с сохранённого места.
    """
    if delegated():
        return
    part = folder / "part"
    store = _store(part)
    store.write(0, _fragment(0))
    with _held_for_reading(store.manifest, kind) as hold:
        saved = fragmented.saved_fragments(part)
        finished = time.monotonic()
    assert saved, "сохранённый фрагмент не замечен, пока карту заменяли"
    if kind == "replace-in-progress":
        assert _waited(hold, finished), "удержание не мешало чтению: сценарий не воспроизведён"


@pytest.mark.parametrize("refusal", ["folder", "read-denied"])
def test_saved_fragments_with_unreadable_map_answer_no_at_once(delegated, folder, refusal):
    """Карта не читается совсем: прежний ответ «ничего не сохранено» без ожидания предела."""
    if delegated():
        return
    part = folder / "part"
    store = _store(part)
    store.write(0, _fragment(0))
    answers: list[bool] = []
    if refusal == "folder":
        store.manifest.unlink()
        store.manifest.mkdir()
        elapsed = _timed(lambda: answers.append(fragmented.saved_fragments(part)))
    else:
        with _unreadable(store.manifest):
            elapsed = _timed(lambda: answers.append(fragmented.saved_fragments(part)))
    assert answers == [False]
    assert elapsed < AT_ONCE_SECONDS, f"постоянный отказ повторялся {elapsed:.2f} с"


@pytest.mark.parametrize("refusal", ["folder", pytest.param("read-only", marks=windows_only)])
def test_fragment_map_save_onto_permanent_refusal_fails_at_once(delegated, folder, refusal):
    """Карту нельзя заменить совсем: ошибка загрузки сразу, временный файл убран."""
    if delegated():
        return
    part = folder / "part"
    store = _store(part)
    store.write(0, _fragment(0))

    def mark() -> None:
        with pytest.raises(DownloadError):
            store.write(1, _fragment(1))

    if refusal == "folder":
        store.manifest.unlink()
        store.manifest.mkdir()
        elapsed = _timed(mark)
    else:
        with _read_only(store.manifest):
            elapsed = _timed(mark)
        assert json.loads(store.manifest.read_text(encoding="utf-8"))["completed"] == [0]
    assert elapsed < AT_ONCE_SECONDS, f"постоянный отказ повторялся {elapsed:.2f} с"
    assert _names(part) == sorted([store.manifest.name, store.data.name]), _names(part)


# ------------------------------------------------------------ Linux: обычный os.replace


@linux_only
@pytest.mark.parametrize("owner", ["settings", "known-hosts", "fragment-map"])
def test_linux_swap_stays_plain_os_replace_without_waiting(delegated, folder, monkeypatch, owner):
    """На Linux открытый читатель не мешает замене: она идёт одним ``os.replace``.

    Читатель дочитывает старое содержимое, новые читатели видят новое, а
    запись не ждёт его закрытия.
    """
    if delegated():
        return
    if owner == "settings":
        target = folder / "settings.json"
        AppSettings().save(target)
        action: Callable[[], object] = lambda: _persons_settings().save(target)  # noqa: E731
    elif owner == "known-hosts":
        target = folder / "известные_серверы.json"
        known = KnownHosts(target)
        known.remember(HOST, KEY)
        action = lambda: known.remember(OTHER_HOST, OTHER_KEY)  # noqa: E731
    else:
        store = _store(folder / "part")
        store.write(0, _fragment(0))
        target = store.manifest
        action = lambda: store.write(1, _fragment(1))  # noqa: E731
    replaced: list[tuple[str, str]] = []
    real_replace = os.replace

    def recording(source, destination, *args, **kwargs):
        replaced.append((Path(source).name, Path(destination).name))
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "replace", recording)
    old = target.read_bytes()
    stream = target.open("rb")
    with released_after(Hold(stream.close), WATCHDOG_SECONDS) as hold:
        action()
        returned_while_held = hold.held
        seen = stream.read()
    assert returned_while_held, "замена ждала читателя, который на Linux ей не мешает"
    assert seen == old, "читатель старого файла увидел чужие байты"
    assert target.read_bytes() != old
    assert len(replaced) == 1 and replaced[0][1] == target.name, replaced
    assert not (target.parent / replaced[0][0]).exists(), "временный файл остался"
