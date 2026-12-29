"""Точка входа MDA."""

from __future__ import annotations

import logging
import os
import sys
import traceback
from collections.abc import Callable
from pathlib import Path


def _ensure_src_on_path() -> None:
    """Позволяет запускать ``python src/mediadl/app/main.py`` без установки пакета."""
    src = Path(__file__).resolve().parents[2]
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))


_ensure_src_on_path()

from mediadl.watch.player_ipc import PLAYER_HOST_FLAG  # noqa: E402


def _run_player_if_requested(arguments: list[str]) -> int | None:
    """Dispatch the native child before application imports or profile writes."""
    if PLAYER_HOST_FLAG not in arguments:
        return None
    from mediadl.watch.player_host import main as player_host_main

    index = arguments.index(PLAYER_HOST_FLAG)
    return player_host_main(arguments[index + 1:])


if __name__ == "__main__":
    # The actual self-exec must not import the GUI core, database, updater or
    # installer just to run its decoder. Keep ordinary module exports below
    # for application startup; programmatic main() uses this same dispatcher.
    _player_exit_code = _run_player_if_requested(sys.argv)
    if _player_exit_code is not None:
        raise SystemExit(_player_exit_code)

from PySide6.QtCore import QCoreApplication, QTimer  # noqa: E402

from mediadl.app.application import Application  # noqa: E402
from mediadl.app.bootstrap import bootstrap  # noqa: E402
from mediadl.app.hardening import block_foreign_injections  # noqa: E402
from mediadl.app.single_instance import SingleInstance  # noqa: E402
from mediadl.services import crash_reports, installer  # noqa: E402
from mediadl.utils import paths  # noqa: E402
from mediadl.utils.logging import install_excepthook  # noqa: E402

log = logging.getLogger(__name__)

SERVICE_FLAG = "--service"
# Сколько окно ждёт владельца, который ещё жив: отклика на просьбу или
# освобождённого замка. Решают эти факты; предел — только от зависшего.
HANDOVER_LIMIT_SECONDS = 30.0
# То же для службы Gaming Mode. Замок она берёт до подготовки, а холодный
# старт AppImage на Steam Deck плагин Decky терпит до 90 с
# (`SERVICE_START_LIMIT`), и ещё до 8 с она останавливает загрузки, уходя.
# Предел короче этого объявлял бы зависшей службу, которая просто готовится.
SERVICE_HANDOVER_LIMIT_SECONDS = 120.0


def main(argv: list[str] | None = None) -> int:
    arguments = list(argv if argv is not None else sys.argv)
    player_exit_code = _run_player_if_requested(arguments)
    if player_exit_code is not None:
        return player_exit_code

    install_excepthook()

    # Первым делом, до любого окна: чужие библиотеки внедряются в процесс,
    # как только у него появляется окно, и роняют его.
    block_foreign_injections()

    # До первого обращения по HTTPS: OpenSSL внутри сборки не знает, где
    # сертификаты у этой системы. Указанное человеком не переписываем.
    bundle = paths.system_ca_bundle()
    if bundle is not None:
        os.environ.setdefault("SSL_CERT_FILE", str(bundle))

    if "--recover-files" in arguments:
        return _recover_files_headless()
    service_mode = SERVICE_FLAG in arguments
    if service_mode:
        # До QGuiApplication: службе Gaming Mode экран не нужен.
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ["MDA_BROWSER_PLAYER"] = "1"

    # Просьба деинсталлятора Linux: до замка и Qt — само приложение к этому
    # времени уже закрыто, а окно для этого не нужно.
    if installer.REMOVE_DECKY_PLUGIN in arguments:
        from mediadl.services import decky_install

        try:
            decky_install.uninstall_plugin()
        except decky_install.DeckyInstallError as exc:
            print(f"MDA: {exc}", file=sys.stderr)
            return 1
        return 0

    # Запись падений — до Qt: под Linux чаще всего запуск обрывает сам Qt,
    # не загрузив платформенный модуль, и без этого не осталось бы ничего.
    crash_reports.start_fault_log()

    # Qt поднимается до подготовки: замок на каталог данных проверяется его
    # средствами, а подготовка уже убирает временные файлы — второй экземпляр
    # не должен успеть до них добраться.
    application = Application()
    application.create(arguments)

    guard = SingleInstance()
    if not guard.acquire():
        if service_mode:
            # Служба уже есть. Будить владельца нельзя: служба понимает
            # пробуждение как «уступи окну» и закрылась бы — вместе с
            # комнатой и загрузками, а окна так и не появилось бы.
            log.info("Служба уже запущена, второй экземпляр не нужен")
            return 0
        # В Gaming Mode владельцем была служба без окна. Просьба показа
        # для неё означает передачу владения: она завершится, а этот запуск
        # должен дождаться замка и открыть настоящее окно, а не исчезнуть.
        # Службу узнаём до просьбы — по номеру владельца в файле замка: он
        # верен и пока служба готовится, и пока она уходит.
        owner_is_service = guard.owner_is_service()
        # Ответ — факт: отклик владельца, освобождённый им замок или его
        # смерть. Выходящая MDA просьбу уже не обработает, но замок отпустит.
        limit = SERVICE_HANDOVER_LIMIT_SECONDS if owner_is_service else HANDOVER_LIMIT_SECONDS
        verdict = guard.ask_owner(limit)
        if verdict == "shown" and owner_is_service:
            # Служба приняла просьбу и уходит — ждём её замок, пока она жива.
            if guard.wait_for_release(limit):
                verdict = "released"
            elif guard.owner_is_service():
                verdict = "silent"
            else:
                # Служба ушла, а замок первым занял другой щелчок по ярлыку:
                # окно открывает он — спрашиваем его, а не отказываем.
                verdict = guard.ask_owner(HANDOVER_LIMIT_SECONDS)
        if verdict == "shown":
            return 0
        if verdict == "refused":
            _refuse_second_start("служба ещё передаёт комнату; повторите запуск")
            return 1
        if verdict == "released":
            log.info("Прежний владелец ушёл — окно открывает этот запуск")
        else:
            # Владелец жив, но не откликнулся и не ушёл: приложение зависло
            # или его сняли не до конца. Это честный отказ — строка в журнал,
            # видимое сообщение и ненулевой код, иначе человек щёлкал бы по
            # ярлыку и не получал ничего.
            _refuse_second_start(
                "служба не уступила место окну"
                if owner_is_service
                else "владелец замка не ответил"
            )
            return 1

    try:
        boot = bootstrap()
    except Exception as exc:
        # В собранном виде окна консоли нет, и stderr уходит в никуда: без
        # системного окна пользователь щёлкал бы по ярлыку и не получал
        # вообще ничего — ни запуска, ни объяснения. Так выглядела бы
        # повреждённая база данных или каталог данных только для чтения.
        log.critical("Не удалось подготовить приложение: %s", exc, exc_info=True)
        traceback.print_exc()
        from mediadl.services.statistics import close_archive

        close_archive()
        _show_fatal_dialog(str(exc))
        return 2

    try:
        application.attach(boot)
        if sys.platform != "win32":
            from mediadl.services.linux_integration import remember_launcher

            remember_launcher()
        qt_app = application.qt_app
        if qt_app is None:
            raise RuntimeError("Qt-приложение не создано")
        guard.setParent(qt_app)
        if service_mode:
            # Обычный запуск просит владельца освободить ядро; после этого
            # Decky при необходимости поднимет службу снова.
            def hand_over_to_window() -> None:
                try:
                    prepared = application.prepare_room_handoff()
                except Exception:
                    # Отклик ANSWER значил бы «ухожу», а служба осталась бы:
                    # окно ждало бы её до предела. Честнее отказать сразу.
                    log.exception("Служба не подготовила передачу окну")
                    prepared = False
                if prepared:
                    # Выход — после отклика. `quit()` в Qt 6 сразу испускает
                    # aboutToQuit, и вся остановка службы (до 8 с загрузок)
                    # прошла бы раньше, чем `_on_connection` запишет ANSWER.
                    QTimer.singleShot(0, qt_app.quit)
                else:
                    guard.refuse_activation()

            guard.activated.connect(hand_over_to_window)
            return application.run_service(arguments)
        guard.activated.connect(application.show_window)
        return application.run(arguments)
    except Exception as exc:
        log.critical("Критическая ошибка при запуске: %s", exc, exc_info=True)
        if not application.shutdown():
            log.critical("Аварийный запуск завершён без подтверждения освобождения ресурсов")
        _show_fatal_dialog(str(exc))
        return 1


def _refuse_second_start(reason: str) -> None:
    """Второй запуск не дождался владельца замка: журнал и слова человеку.

    Журнал второго запуска не настроен — это делает подготовка, до которой
    он не доходит, — а поддержка ищет причину в `mda.log`.
    """
    from mediadl.utils.logging import write_once

    try:
        write_once(log, logging.ERROR, "Второй запуск не получил приложение: %s", reason)
    except OSError as error:
        # Каталог журнала недоступен — человеку всё равно надо сказать.
        print(f"Журнал недоступен: {error}", file=sys.stderr)
    _show_fatal_dialog(
        "Приложение уже запущено, но не отвечает.\n"
        "Закройте MDA через диспетчер задач и запустите снова."
    )


# Чем Linux показывает человеку окно ошибки: KDE (SteamOS Desktop Mode),
# GNOME и уведомление любого рабочего стола. Нет программы — следующая.
_LINUX_MESSENGERS: tuple[Callable[[str], list[str]], ...] = (
    lambda text: ["kdialog", "--title", "MDA", "--error", text],
    lambda text: ["zenity", "--error", "--title=MDA", f"--text={text}"],
    lambda text: ["notify-send", "MDA", text],
)


def _tell_linux_desktop(message: str) -> None:
    """Ярлык рабочего стола запускает MDA без терминала: stderr никто не видит."""
    # Служба Gaming Mode окон не показывает: её слова доходят через Decky.
    if os.environ.get("MDA_BROWSER_PLAYER") == "1":
        return
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    from mediadl.utils import processes

    for messenger in _LINUX_MESSENGERS:
        try:
            processes.launch_detached(messenger(message))
        except OSError:
            continue
        return


def _show_fatal_dialog(message: str) -> None:
    """Показать системное окно, если интерфейс не удалось создать."""
    if sys.platform != "win32":
        print(f"Критическая ошибка: {message}", file=sys.stderr)
        _tell_linux_desktop(message)
        return
    try:
        import ctypes

        from mediadl.utils import paths

        text = (
            f"Не удалось запустить MDA.\n\n{message}\n\n"
            f"Подробности в журнале:\n{paths.logs_dir()}"
        )
        ctypes.windll.user32.MessageBoxW(None, text, "MDA", 0x10)
    except Exception:
        print(f"Критическая ошибка: {message}", file=sys.stderr)


def _recover_files_headless() -> int:
    """Restore before uninstall without GUI, networking, or unleased deletion."""
    _application = QCoreApplication.instance() or QCoreApplication([])
    guard = SingleInstance()
    try:
        if not guard.acquire() or not guard.owns_profile:
            return 1
        from mediadl.app.bootstrap import recover_files
        from mediadl.utils.logging import setup_logging

        setup_logging(to_console=False)
        return 0 if recover_files() else 1
    except Exception:
        log.exception("Не удалось восстановить файлы перед удалением MDA")
        return 1
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
