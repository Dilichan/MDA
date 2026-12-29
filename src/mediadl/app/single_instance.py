"""Одиночный запуск: второй экземпляр показывает окно первого и уходит.

Два процесса с одним каталогом данных мешали друг другу по-крупному.
Второй на старте убирал временные файлы первого — вместе с фильмом,
который тот прямо сейчас смотрел; оба на выходе писали ``settings.json``,
и настройки оставались от того, кто закрылся последним. Заметить это
пользователю было нечем: приложение живёт в трее, и повторный запуск с
ярлыка выглядел как обычное открытие окна.

Замок — именованный мьютекс Windows. Именованный канал Qt для этого не
годится: на Windows он допускает несколько экземпляров с одним именем, и
второй запуск занимал бы его наравне с первым. Мьютекс же освобождает сама
система, когда процесс умирает, — упавшее приложение не оставляет
«залипшего» замка, из-за которого следующий запуск считал бы себя вторым.

Канал остаётся, но только ради передачи окна: по нему второй экземпляр
просит первый показаться.

Имя считается от каталога данных: делят каталог — делят и замок.
Портативная версия рядом с установленной живёт своей жизнью.
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from mediadl.utils import paths

log = logging.getLogger(__name__)

# Мьютекс с таким именем уже создан другим процессом.
_ERROR_ALREADY_EXISTS = 183

# Имя, по которому установщик узнаёт, что приложение сейчас работает.
#
# У замка на каталог данных имя считается от пути к нему, и установщику
# такое имя не посчитать: ни каталога, ни способа его свернуть в строку он
# не знает. Поэтому рядом живёт второй мьютекс — с именем-константой и
# ровно одним читателем: `AppMutex` в packaging/installer.iss. Совпадение
# имён проверяется тестом.
#
# Зачем он нужен: пока приложение работает, оно держит свой exe и десятки
# DLL. Деинсталлятор, запущенный из меню «Пуск» в этот момент, убирал что
# мог и заканчивал словами «часть элементов не удалось удалить». Теперь
# вместо этого человек читает понятное «закройте MDA».
INSTALLER_MUTEX = "MDA-app-is-running"

# Он же, но живущий отдельно от объекта замка: отпустить его должен и тот,
# кто про замок ничего не знает, — кнопка удаления в настройках.
_installer_mutex: int | None = None


def tell_the_installer_we_are_here() -> None:
    """Заявить установщику, что наши файлы заняты."""
    global _installer_mutex

    if sys.platform != "win32" or _installer_mutex is not None:
        return
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, INSTALLER_MUTEX)
    if handle:
        _installer_mutex = handle


def stop_telling_the_installer() -> bool:
    """Снять заявление: мы собрались удаляться сами.

    Кнопка «Удалить приложение» запускает деинсталлятор из работающего
    приложения. Не сняв заявление, оно получило бы от него собственное
    «закройте MDA» — про себя же. Ждать нашего выхода деинсталлятор всё
    равно будет, но по номеру процесса, а не по этому мьютексу.
    """
    global _installer_mutex

    if _installer_mutex is None or sys.platform != "win32":
        return False
    ctypes.windll.kernel32.CloseHandle(_installer_mutex)
    _installer_mutex = None
    return True

# Сколько ждать ответа уже запущенного экземпляра. Он может быть занят
# отрисовкой, но не настолько, чтобы пользователь успел решить, что
# ничего не произошло.
CONNECT_TIMEOUT_MS = 1500

# Просьба показать окно. Содержимое неважно, важен сам факт подключения.
WAKE = b"show\n"

# Отклик владельца: просьбу принял, окно показал. Подключение к слушающему
# каналу принимает ядро, не спрашивая владельца, — зависший или уже
# выходящий владелец «отвечал» бы на него всегда. Отклик пишет только живой
# цикл событий владельца.
ANSWER = b"ok\n"
BUSY = b"busy\n"


def _socket_path(name: str) -> str:
    """Где слушать канал. На Linux — в своём каталоге внутри каталога сессии.

    Без пути Qt кладёт Unix-сокет в общий временный каталог. Свой каталог с
    правами 0700 закрывает канал от других пользователей ещё и правами
    каталога, а не только правами самого сокета. Каталога не создать — как
    раньше, по одному имени.
    """
    if sys.platform == "win32":
        return name
    runtime = paths.runtime_dir()
    if runtime is None:
        return name
    folder = runtime / "mda"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.chmod(0o700)
    except OSError as error:
        log.warning("Каталог канала %s не создан: %s", folder, error)
        return name
    return str(folder / name)


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class SingleInstance(QObject):
    """Замок на каталог данных и связь между экземплярами."""

    # Другой экземпляр попросил показать окно.
    activated = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._server: QLocalServer | None = None
        self._mutex: int | None = None
        self._lock_file: int | None = None
        self._name = self._key()
        self._activation_refused = False

    def refuse_activation(self) -> None:
        """Живой владелец не может уступить комнату прямо сейчас."""
        self._activation_refused = True

    @staticmethod
    def _key() -> str:
        """Имя канала — по каталогу данных, а не по имени приложения.

        Делят каталог — делят и замок. Портативная версия со своим
        каталогом запускается рядом с установленной и никому не мешает.
        """
        digest = hashlib.sha256(str(paths.app_data_dir()).encode("utf-8")).hexdigest()
        return _socket_path(f"mda-single-{digest[:16]}")

    @property
    def name(self) -> str:
        return self._name

    @property
    def owns_profile(self) -> bool:
        """A kernel lease is required for destructive headless maintenance."""
        return self._mutex is not None or self._lock_file is not None

    def acquire(self) -> bool:
        """Занять замок. ``False`` — приложение уже запущено."""
        if self._already_running():
            log.info("Приложение уже запущено, передаю окно ему")
            return False

        server = QLocalServer(self)
        # Канал не должен быть доступен другим учётным записям: показать
        # чужое окно — мелочь, но это чужой рабочий стол.
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if sys.platform != "win32" and self._lock_file is None:
            # Резервный путь без fcntl (в том числе тест Linux-ветки на
            # Windows): сначала пробуем атомарно занять сам сокет. Чужой
            # живой канал никогда не удаляем после отдельной проверки.
            if not server.listen(self._name):
                server.deleteLater()
                return False
            server.newConnection.connect(self._on_connection)
            self._server = server
            return True

        # Windows защищён мьютексом, Linux — flock-файлом. Только владелец
        # отдельного замка вправе убрать осиротевший сокет прошлого падения.
        QLocalServer.removeServer(self._name)
        if not server.listen(self._name):
            log.warning("Канал для передачи окна не открыт: %s", server.errorString())
            server.deleteLater()
            return True   # замок наш; без канала переживём, работать можно

        server.newConnection.connect(self._on_connection)
        self._server = server
        return True

    def _already_running(self) -> bool:
        """Есть ли живой экземпляр с тем же каталогом данных."""
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            # ``Local\`` — в пределах сеанса пользователя: чужой рабочий
            # стол на том же компьютере нам не помеха и не помешает нам.
            handle = kernel32.CreateMutexW(None, False, f"Local\\{self._name}")
            if not handle:
                log.warning("Замок не создан, продолжаю без него")
                return False
            if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return True
            self._mutex = handle
            tell_the_installer_we_are_here()
            return False

        # На Unix сокет нельзя безопасно использовать одновременно как
        # канал и замок: проверка «жив ли он» и последующий listen образуют
        # гонку. flock атомарно выбирает единственного владельца, а файл не
        # удаляется — новый inode снова открыл бы ту же гонку.
        try:
            import fcntl
        except ImportError:
            # Позволяет проверять Linux-ветку на Windows; там окончательным
            # арбитром ниже служит атомарный listen без removeServer.
            probe = QLocalSocket()
            probe.connectToServer(self._name)
            alive = probe.waitForConnected(CONNECT_TIMEOUT_MS)
            probe.abort()
            return alive

        # Канал можно размещать в XDG_RUNTIME_DIR, но замок владельца обязан
        # иметь одно имя и для GUI-сеанса, и для systemd/recovery-запуска с
        # урезанным окружением. Каталог данных — именно тот ресурс, который
        # нельзя одновременно отдавать двум процессам.
        lock_path = self._lock_path()
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(descriptor)
                return True
        except OSError as error:
            log.error("Замок одиночного запуска не создан: %s", error)
            return True
        self._lock_file = descriptor
        # Номер владельца — для того, кто ждёт передачи: ждать он должен,
        # пока владелец жив, а не угаданный срок.
        try:
            os.ftruncate(descriptor, 0)
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, str(os.getpid()).encode("ascii"))
        except OSError as error:
            log.warning("Номер владельца не записан в замок: %s", error)
        return False

    @staticmethod
    def _lock_path() -> Path:
        return paths.app_data_dir() / ".mda-single-instance.lock"

    def _owner_pid(self) -> int:
        """Номер процесса-владельца из файла замка; 0 — неизвестен."""
        try:
            text = self._lock_path().read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            return 0
        return int(text) if text.isdigit() else 0

    def owner_is_service(self) -> bool:
        """Замок держит служба Gaming Mode — процесс с ключом `--service`.

        Служба открывает API только в конце подготовки и закрывает его
        первым при выходе, а файл сокета переживает её аварию: ни то ни
        другое не говорит, кто владелец, на всём его пути. Номер процесса в
        файле замка и его командная строка — говорят. Файл замка после
        выхода владельца остаётся, поэтому номер сверяется с живым
        процессом.
        """
        if sys.platform == "win32":
            return False
        pid = self._owner_pid()
        if not pid:
            return False
        try:
            arguments = Path(f"/proc/{pid}/cmdline").read_bytes().split(bytes(1))
        except OSError:
            return False
        # Тот же ключ, что `app.main.SERVICE_FLAG`.
        return b"--service" in arguments

    def wait_for_release(self, limit: float) -> bool:
        """Занять замок, когда владелец уйдёт; ждать, пока он жив.

        Служба, уступая окну, останавливает загрузки и выходит из комнаты —
        это секунды, и сколько именно, знает только она. Угаданный срок
        оставлял человека без службы и без окна. ``limit`` — только от
        зависшего владельца.
        """
        owner = self._owner_pid()
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if self.acquire():
                return True
            if owner and not _process_alive(owner):
                return self.acquire()
            time.sleep(0.1)
        return False

    def _knock(self) -> QLocalSocket | None:
        """Подключиться к каналу владельца и передать просьбу показаться."""
        socket = QLocalSocket()
        socket.connectToServer(self._name)
        if not socket.waitForConnected(CONNECT_TIMEOUT_MS):
            log.warning("Запущенный экземпляр не ответил: %s", socket.errorString())
            return None
        socket.write(WAKE)
        socket.waitForBytesWritten(CONNECT_TIMEOUT_MS)
        return socket

    def wake_running_instance(self) -> bool:
        """Попросить запущенный экземпляр показать своё окно."""
        socket = self._knock()
        if socket is None:
            return False
        socket.disconnectFromServer()
        return True

    def ask_owner(self, limit: float) -> str:
        """Попросить владельца показаться и дождаться факта, а не срока.

        ``"shown"`` — владелец откликнулся (`ANSWER`); ``"refused"`` —
        владелец сохранил комнату и попросил повторить позже; ``"released"`` —
        владелец ушёл и замок теперь наш; ``"silent"`` — владелец жив, но не
        откликнулся и не ушёл до ``limit`` секунд. Выходящая MDA просьбу уже
        не обработает, но замок отпустит — тогда этот запуск открывает окно
        сам, а если замок первым занял другой запуск, спрашивает уже его.
        Срок — предохранитель от зависшего владельца.
        """
        socket = self._knock()
        owner = self._owner_pid()
        deadline = time.monotonic() + limit
        try:
            while time.monotonic() < deadline:
                connected = (
                    socket is not None
                    and socket.state() == QLocalSocket.LocalSocketState.ConnectedState
                )
                if connected and socket is not None and not socket.bytesAvailable():
                    socket.waitForReadyRead(100)
                elif not connected:
                    time.sleep(0.1)
                # Владелец пишет отклик и сразу закрывает соединение: отклик
                # остаётся в буфере и после разрыва — читаем его всегда.
                if socket is not None and socket.bytesAvailable():
                    response = bytes(socket.readAll().data())
                    if response.startswith(ANSWER):
                        return "shown"
                    if response.startswith(BUSY):
                        return "refused"
                if self.acquire():
                    return "released"
                if (owner and not _process_alive(owner)) or not connected:
                    # Прежний владелец ушёл, не ответив, а замок занял другой
                    # запуск (второй щелчок по ярлыку): спрашиваем нового.
                    # Без номера владельца (Windows) уход виден по разрыву.
                    if socket is not None:
                        socket.abort()
                    socket = self._knock()
                    owner = self._owner_pid()
            return "silent"
        finally:
            if socket is not None:
                socket.abort()

    def release(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server.deleteLater()
            self._server = None
            QLocalServer.removeServer(self._name)
        if self._mutex is not None and sys.platform == "win32":
            ctypes.windll.kernel32.CloseHandle(self._mutex)
            self._mutex = None
        if self._lock_file is not None:
            # Закрытие descriptor само снимает flock; файл намеренно остаётся,
            # иначе другой процесс мог бы запереть уже новый inode.
            os.close(self._lock_file)
            self._lock_file = None
        stop_telling_the_installer()

    def _on_connection(self) -> None:
        server = self._server
        if server is None:
            return
        socket = server.nextPendingConnection()
        if socket is None:
            return
        socket.disconnected.connect(socket.deleteLater)
        # Читать нечего: подключение и есть просьба.
        log.info("Второй запуск: получена просьба владельцу")
        self.activated.emit()
        # Отклик — после обработки просьбы: это факт, что цикл событий жив.
        # Соединение закрывает спросивший, прочитав отклик: закрой его
        # владелец сразу, запись просьбы на той стороне могла бы оборваться
        # раньше, чем отклик дочитан, и второй запуск счёл бы владельца
        # молчащим.
        response = BUSY if self._activation_refused else ANSWER
        self._activation_refused = False
        socket.write(response)
        socket.flush()
