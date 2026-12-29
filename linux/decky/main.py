"""Decky backend: starts MDA service and talks to its user-only socket."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import decky

_logging_source = Path(__file__).resolve().with_name("bounded_logging.py")
if _logging_source.is_file():
    # Decky исполняет backend через exec_module без каталога плагина в sys.path.
    # Загружаем именно свой файл: одноимённый модуль другого плагина не подходит.
    _logging_spec = importlib.util.spec_from_file_location(
        "mda_decky_bounded_logging", _logging_source,
    )
    if _logging_spec is None or _logging_spec.loader is None:
        raise ImportError("Cannot load MDA plugin logging helper")
    _logging_module = importlib.util.module_from_spec(_logging_spec)
    _logging_spec.loader.exec_module(_logging_module)
    BoundedFormatter = _logging_module.BoundedFormatter
    BoundedRotatingFileHandler = _logging_module.BoundedRotatingFileHandler
else:
    # В checkout общий исходник ещё не скопирован сборщиком в каталог плагина.
    from mediadl.utils.bounded_logging import BoundedFormatter, BoundedRotatingFileHandler

API_VERSION = 4
# API отдаёт whitelist DTO с пагинацией; общий предел совпадает с bridge.
MAX_REPLY = 1024 * 1024
# Предохранитель от зависшей службы: решение «жива» принимается по фактам
# (`_service_alive`), а срок лишь обрывает ожидание ответа, который так и не
# пришёл, — честным отказом, без второй службы. С запасом к худшему честному
# случаю: первый запуск AppImage с карты памяти и `yt-dlp --version`.
SERVICE_START_LIMIT = 90.0
SERVICE_NOT_STARTED = (
    "Служба MDA не запустилась. Если MDA открыта в Desktop Mode, закройте её; "
    "иначе один раз откройте установленную MDA в Desktop Mode."
)
SERVICE_NOT_ANSWERING = (
    "Служба MDA запущена, но не отвечает. Перезагрузите Steam Deck или откройте MDA "
    "в Desktop Mode."
)
# Частота повторов, а не решение «служба мертва»: после отказанного цикла
# восстановления следующий начинается сразу, если сменился владелец замка
# каталога данных, иначе — после паузы. Панель и окно спрашивают службу раз в
# секунду, и без паузы зависшая служба давала `systemctl` каждую секунду без
# конца. Удвоение до 5 мин — как CrashLoopBackOff у Kubernetes.
RETRY_PAUSE_FIRST = 30.0
RETRY_PAUSE_LIMIT = 300.0
SERVICE_MAINTENANCE = "MDA обновляется или удаляется. Повторите после завершения."


@contextlib.contextmanager
def recovery_lease():
    """Exclude intentional maintenance through the whole admitted recovery."""
    # The provider runs on Linux; Windows executes its protocol-only unit tests.
    if os.name == "nt":
        yield
        return
    import fcntl

    directory = _data_dir()
    if directory.is_symlink():
        raise RuntimeError("Папка данных MDA не должна быть ссылкой")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        directory / ".mda-maintenance.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
    )
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(SERVICE_MAINTENANCE) from exc
        yield
    finally:
        os.close(descriptor)


def configure_plugin_logging() -> None:
    """Одна цепочка MDA вместо неограниченных timestamp-журналов Decky."""
    logger = decky.logger
    given = getattr(decky, "DECKY_PLUGIN_LOG_DIR", "")
    if not isinstance(logger, logging.Logger) or not given or not Path(given).is_absolute():
        return
    directory = Path(given).resolve()
    for handler in list(logger.handlers):
        if isinstance(handler, logging.FileHandler):
            if Path(handler.baseFilename).resolve().parent == directory:
                logger.removeHandler(handler)
                handler.close()
        elif isinstance(handler, logging.StreamHandler):
            old = handler.formatter
            handler.setFormatter(BoundedFormatter(
                old._fmt if old else "%(message)s", datefmt=old.datefmt if old else None,
            ))
    try:
        bounded = BoundedRotatingFileHandler(
            directory / "mda.log", maxBytes=1024 * 1024, backupCount=4, encoding="utf-8",
        )
    except OSError:
        logger.warning("MDA file log is unavailable")
        return
    bounded.setFormatter(BoundedFormatter("[%(asctime)s][%(levelname)s]: %(message)s"))
    logger.addHandler(bounded)
    # Миграция только известных файлов нашего provider: сохранить хвост
    # каждого, прежде чем убрать старую цепочку с неограниченным размером.
    for path in sorted(directory.glob("*.log")):
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}\.[0-9]{2}\.[0-9]{2}\.log", path.name):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 64 * 1024))
                tail = stream.read(64 * 1024).decode("utf-8", "replace")
            if tail:
                bounded.handle(logging.LogRecord(
                    "MDA", logging.INFO, "", 0,
                    "Previous plugin log %s:\n%s", (path.name, tail), None,
                ))
            path.unlink()
        except OSError:
            logger.warning("A previous MDA plugin log could not be migrated")


def _absolute_env_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw and Path(raw).is_absolute() else None


def runtime_dir() -> Path | None:
    """Session directory, the same rule as ``mediadl.utils.paths.runtime_dir``.

    The Decky backend has no session environment, while the desktop launch
    does. Both must find the service channel and API socket in one place.
    """
    given = _absolute_env_path("XDG_RUNTIME_DIR")
    if given is not None:
        return given
    session = Path(f"/run/user/{os.getuid()}")
    try:
        if session.is_dir() and session.stat().st_uid == os.getuid():
            return session
    except OSError:
        pass
    return None


def session_env() -> dict[str, str]:
    """Decky environment plus the user session it lacks."""
    env = dict(os.environ)
    runtime = runtime_dir()
    if runtime is not None:
        env.setdefault("XDG_RUNTIME_DIR", str(runtime))
        bus = runtime / "bus"
        if not env.get("DBUS_SESSION_BUS_ADDRESS") and bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return env


def socket_path() -> Path:
    runtime = runtime_dir()
    root = runtime / "mda" if runtime is not None else Path.home() / ".cache" / "mda"
    return root / "control.sock"


def _data_dir() -> Path:
    data = _absolute_env_path("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return data / "MDA"


def launcher_path() -> Path:
    return _data_dir() / "launcher.json"


def data_lock_owner() -> tuple[int, bool] | None:
    """Живой владелец замка каталога данных: номер процесса и `--service` ли он.

    Тот же файл замка, что `SingleInstance._lock_path` у приложения:
    владелец пишет в него номер своего процесса. Файл после выхода
    владельца остаётся, поэтому номер сверяется с живым процессом и его
    командной строкой.
    """
    try:
        text = (_data_dir() / ".mda-single-instance.lock").read_text(encoding="ascii").strip()
        if not text.isdigit():
            return None
        pid = int(text)
        arguments = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (OSError, UnicodeDecodeError):
        return None
    return pid, b"--service" in arguments


def service_owns_data() -> bool:
    """Каталог данных MDA держит живой процесс `--service`."""
    owner = data_lock_owner()
    return owner is not None and owner[1]


class Plugin:
    async def _main(self) -> None:
        configure_plugin_logging()
        self._request_id = 0
        self._unloaded = False
        self._spawned: subprocess.Popen[bytes] | None = None
        try:
            await self._ensure_service()
        except Exception as exc:
            # Обычный случай: в Desktop Mode окно MDA держит замок. Панель и
            # окно комнаты спросят службу сами; трасса необработанной задачи
            # в журнале Decky («Task exception was never retrieved») ничего
            # к этому не добавляла.
            decky.logger.warning("MDA service is not ready at plugin load: %s", exc)
            return
        decky.logger.info("MDA Decky backend ready")

    async def _unload(self) -> None:
        # Reloading or updating Decky must not close the desktop application,
        # abort an active download, or eject the user from a room. The MDA
        # service owns its own lifetime and is reused after the plugin reloads.
        self._unloaded = True
        task = self.__dict__.get("_ensure_task")
        self._ensure_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                decky.logger.debug("MDA recovery had already failed at unload: %s", exc)
        self._spawned = None

    async def status(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            await self._ensure_service()
            result = await self._request("state", params or {})
            if not isinstance(result, dict) or not isinstance(result.get("room"), dict):
                return {"error": "Некорректный ответ MDA"}
            return result
        except Exception as exc:
            decky.logger.error("MDA status failed: %s", exc)
            return {"error": str(exc)}

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        await self._ensure_service()
        return await self._request(str(method), params or {})

    async def _ensure_service(self) -> None:
        # Панель и окно комнаты спрашивают службу раз в секунду внахлёст:
        # без замка второй вызов запускал бы службу, пока первый её ждёт.
        if self.__dict__.get("_unloaded", False):
            raise RuntimeError("Плагин MDA выгружен")
        task = self.__dict__.get("_ensure_task")
        if task is None:
            # Creation and reservation are synchronous. All callers share one
            # plugin-owned recovery, rather than a queue of lock waiters each
            # starting it again after cancellation/unload.
            task = asyncio.create_task(self._ensure_service_locked(), name="mda-decky-recovery")
            self._ensure_task = task
            task.add_done_callback(self._recovery_finished)
        await asyncio.shield(task)

    def _recovery_finished(self, task: asyncio.Task[None]) -> None:
        if self.__dict__.get("_ensure_task") is task:
            self._ensure_task = None
        # A caller can disappear while shielded recovery is still running.
        # Retrieving its exception prevents an unowned task warning; active
        # awaiters still receive the original exception.
        if not task.cancelled():
            task.exception()

    async def _ensure_service_locked(self) -> None:
        with recovery_lease():
            await self._ensure_service_admitted()

    async def _ensure_service_admitted(self) -> None:
        if await self._answers():
            self._recovery_failure = None
            return
        loop = asyncio.get_running_loop()
        # (текст отказа, владелец замка при отказе, когда можно снова, номер попытки)
        failure: tuple[str, tuple[int, bool] | None, float, int] | None = (
            self.__dict__.get("_recovery_failure")
        )
        if failure is not None and failure[1] == data_lock_owner() and loop.time() < failure[2]:
            # Те же факты, что при отказе: новый цикл снова опрашивал бы
            # systemd 90 с. Человек сразу получает тот же честный ответ.
            raise RuntimeError(failure[0])
        try:
            await self._recover_service()
        except Exception as exc:
            attempt = failure[3] + 1 if failure is not None else 1
            pause = min(RETRY_PAUSE_LIMIT, RETRY_PAUSE_FIRST * 2 ** (attempt - 1))
            self._recovery_failure = (str(exc), data_lock_owner(), loop.time() + pause, attempt)
            decky.logger.warning(
                "MDA service recovery failed (attempt %d); next in %.0f s unless the owner changes",
                attempt, pause,
            )
            raise
        self._recovery_failure = None

    async def _recover_service(self) -> None:
        systemd = await self._systemctl("start", "mda.service") == 0
        # Служба могла остаться от прежнего экземпляра плагина (Decky его
        # перезагрузил): вторую рядом с живой не запускаем.
        launched = False
        if not systemd and not self._process_alive():
            await self._launch_from_descriptor()
            launched = True
        await self._wait_for_service(systemd, launched=launched)

    async def _wait_for_service(self, systemd: bool, *, launched: bool) -> None:
        """Ждать API службы, пока она по фактам жива.

        Живой служба считается, пока так говорит хоть один источник:
        systemd (`is-active`), запущенный нами процесс или замок каталога
        данных в руках процесса `--service`. Холодный запуск AppImage на
        Steam Deck — секунды, и угаданный срок здесь запускал вторую службу
        рядом с живой первой (CLAUDE.md, «Решения — по флагам, а не по
        времени»). Умерли все — запасной запуск из launcher.json; не
        поднялся и он — честный отказ.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SERVICE_START_LIMIT
        fallback_used = launched
        # `start` вернул 0 — у юнита `Type=simple` это значит «процесс
        # запущен»; дальше systemd спрашиваем раз в секунду (частота опроса,
        # а не срок решения): каждый вопрос — отдельный процесс.
        unit_alive, unit_checked = systemd, loop.time()
        while loop.time() < deadline:
            if await self._answers():
                return
            if systemd and loop.time() - unit_checked >= 1.0:
                unit_alive = await self._systemctl("is-active", "mda.service") == 0
                unit_checked = loop.time()
            if not unit_alive and not self._process_alive():
                if await self._answers():
                    return
                if fallback_used:
                    raise RuntimeError(SERVICE_NOT_STARTED)
                fallback_used = True
                await self._launch_from_descriptor()
            await asyncio.sleep(0.2)
        raise RuntimeError(SERVICE_NOT_ANSWERING)

    def _process_alive(self) -> bool:
        """Жив запущенный нами процесс или служба, держащая каталог данных."""
        spawned = getattr(self, "_spawned", None)
        return (spawned is not None and spawned.poll() is None) or service_owns_data()

    async def _answers(self) -> bool:
        if not socket_path().exists():
            return False
        try:
            await self._request("hello", {})
        except Exception:
            return False
        return True

    async def _systemctl(self, *arguments: str) -> int:
        """Код возврата `systemctl --user`; -1 — не запустился или завис.

        10 с — предохранитель от зависшей шины сессии: обычный ответ
        приходит за доли секунды. Зависший процесс снимается, а не остаётся
        висеть рядом с каждым следующим вопросом.
        """
        try:
            process = await asyncio.create_subprocess_exec(
                "systemctl", "--user", *arguments,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=session_env(),
            )
        except OSError:
            return -1
        try:
            return int(await asyncio.wait_for(process.wait(), timeout=10))
        # Python у Decky свой, и до 3.11 встроенный TimeoutError не ловит
        # отказ wait_for (CLAUDE.md, «Сервер живёт на Python 3.10»).
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:  # noqa: UP041
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            return -1

    async def _launch_from_descriptor(self) -> None:
        descriptor = launcher_path()
        try:
            data = json.loads(descriptor.read_text(encoding="utf-8"))
            executable = Path(str(data.get("appimage") or "")).expanduser().resolve()
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Не найдена установленная MDA") from exc
        if not executable.is_file() or executable.stat().st_uid != os.getuid():
            raise RuntimeError("MDA недоступна или принадлежит другому пользователю")
        self._spawned = subprocess.Popen(
            [str(executable), "--service"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={**session_env(), "QT_QPA_PLATFORM": "offscreen", "MDA_BROWSER_PLAYER": "1"},
        )

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        self._request_id += 1
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(
                str(socket_path()), limit=MAX_REPLY + 1
            ),
            timeout=5,
        )
        request = {
            "version": API_VERSION,
            "id": self._request_id,
            "method": method,
            "params": params,
        }
        try:
            writer.write(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=10)
            if not raw or len(raw) > MAX_REPLY:
                raise RuntimeError("Служба MDA не ответила")
            response = json.loads(raw.decode("utf-8"))
            if not isinstance(response, dict) or not response.get("ok"):
                raise RuntimeError(str(response.get("error") or "Ошибка службы MDA"))
            return response.get("result")
        finally:
            writer.close()
            await writer.wait_closed()
