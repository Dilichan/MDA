"""Установка и снятие сервера комнат на настоящей машине по SSH.

Заглушкой такое не поймать: настоящий SSH, настоящий SFTP, настоящий apt и
настоящий systemd на той стороне. Проверка ставит сервер, читает адрес и
отпечаток, а потом стучится по этому адресу — тем же способом, что и
приложение.

Снятие проверяется тем же путём и с той же строгостью: мало услышать
«снято» — после него порт обязан замолчать, а на машине не должно
остаться ни файлов, ни службы, ни сертификата.

Пароль в аргументы не берётся: он остался бы в истории оболочки. Либо
переменная среды, либо ввод с клавиатуры::

    $env:MDA_VPS_PASSWORD = "..."
    .venv\\Scripts\\python.exe -m checks.vps 203.0.113.7 root
    .venv\\Scripts\\python.exe -m checks.vps 203.0.113.7 root --remove
    .venv\\Scripts\\python.exe -m checks.vps 203.0.113.7 root --room 1500 --server-port 8444
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from checks.common import Report

from mediadl.watch import pinned_http, servers  # isort: skip

from mediadl.services.vps_install import (  # isort: skip
    AUTO_PORT,
    InstallError,
    KnownHosts,
    Target,
    VpsConfigure,
    VpsInstall,
    VpsRemove,
)
from mediadl.utils import paths  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Нужна машина, пароль от неё и несколько минут.
BUILD_CHECK = "manual"

# Что не должно остаться на машине после снятия.
LEFTOVERS = (
    "/opt/watchsync",
    "/var/lib/watchsync",
    "/etc/watchsync",
    "/etc/nginx/watchsync.d",
    "/etc/systemd/system/watchsync.service",
)


def fingerprint_of(host: str, port: int) -> str:
    """Отпечаток сертификата, каким его увидит приложение — его же функциями."""
    return servers.certificate_fingerprint(pinned_http.peer_certificate(host, port, timeout=10))


def port_of(address: str) -> int:
    """Порт из адреса, который назвал установщик. Он мог его и подобрать."""
    return urlsplit(address).port or 443


def install(arguments, password: str, report: Report) -> int:
    report.section("Установка")
    keys = KnownHosts(arguments.keys) if arguments.keys else None
    setup = VpsInstall(
        Target(arguments.host, arguments.user, arguments.ssh_port),
        port=arguments.server_port,
        known_hosts=keys,
        say=lambda line: print(f"   {line}"),
    )
    try:
        installed = setup.run(password)
    except InstallError as error:
        report.check("сервер поставлен", False, str(error))
        return report.finish()

    report.check("сервер поставлен", True)
    report.note(f"адрес: {installed.address}")
    report.note(f"отпечаток: {installed.fingerprint}")

    report.section("Сервер отвечает")
    seen = ""
    port = port_of(installed.address)
    try:
        seen = fingerprint_of(arguments.address or arguments.host, port)
    except OSError as error:
        report.check("порт открыт снаружи", False, f"порт {port}: {error}")
        return report.finish()

    report.note(f"порт: {port}")
    report.check("порт открыт снаружи", True)
    report.check(
        "отпечаток совпал с обещанным",
        seen == installed.fingerprint,
        f"установщик обещал {installed.fingerprint}, сервер показал {seen}",
    )
    return report.finish()


def configure(arguments, password: str, report: Report) -> int:
    """Размер комнаты меняется на живой машине, и служба это переживает."""
    report.section("Размер комнаты")
    keys = KnownHosts(arguments.keys) if arguments.keys else None
    target = Target(arguments.host, arguments.user, arguments.ssh_port)
    setup = VpsConfigure(
        target, room_mb=arguments.room, known_hosts=keys,
        say=lambda line: print(f"   {line}"),
    )

    client = setup.connect(password)
    try:
        try:
            answer = setup.run(password, client=client)
        except InstallError as error:
            report.check("размер комнаты задан", False, str(error))
            return report.finish()

        wanted = arguments.room * 1024 * 1024
        report.check("размер комнаты задан", answer == wanted,
                     f"просили {wanted} байт, сервер назвал {answer}")

        # Скрипт отчитался сам — проверяем его же отдельно, как и снятие.
        report.section("Служба живёт с новым пределом")
        active = setup.run_command(
            client, "systemctl is-active watchsync 2>/dev/null"
        ).strip()
        report.check("служба работает", active == "active", f"systemd говорит: {active}")

        environment = setup.run_command(
            client, "systemctl show watchsync -p Environment --value"
        )
        report.check(
            "предел доехал до службы",
            f"WATCHSYNC_MAX_FILE_BYTES={wanted}" in environment,
            environment.strip(),
        )
    finally:
        client.close()

    report.section("Сервер отвечает и называет новый предел")
    port = arguments.server_port or 0
    if not port:
        report.note("порт не указан — снаружи проверять нечего")
        return report.finish()

    address = f"https://{arguments.address or arguments.host}:{port}/healthz"
    context = pinned_http.unverified_context()
    try:
        with urllib.request.urlopen(address, timeout=10, context=context) as answer:
            health = json.loads(answer.read().decode("utf-8"))
    except OSError as error:
        report.check("сервер ответил на /healthz", False, str(error))
        return report.finish()

    report.check("сервер ответил на /healthz", True)
    report.note(f"свободно на диске: {health.get('disk_free_bytes')} байт")
    report.note(f"всего на диске: {health.get('disk_total_bytes')} байт")
    # То, что увидит человек: место роликов, а не диск машины.
    report.note(f"наше место: {health.get('space_free_bytes')} из "
                f"{health.get('space_total_bytes')} байт")
    report.note(f"доля комнаты: {health.get('room_share_bytes')} байт")
    report.check(
        "наше место меньше свободного на диске",
        0 < int(health.get("space_total_bytes") or 0)
        <= int(health.get("disk_free_bytes") or 0),
        "часть тома не наша ни при каких обстоятельствах",
    )
    report.check(
        "приложение увидит новый предел",
        int(health.get("room_limit_bytes") or 0) == wanted,
        f"сервер отдаёт {health.get('room_limit_bytes')}",
    )
    return report.finish()


def remove(arguments, password: str, report: Report) -> int:
    report.section("Снятие")
    keys = KnownHosts(arguments.keys) if arguments.keys else None
    target = Target(arguments.host, arguments.user, arguments.ssh_port)
    taking_down = VpsRemove(
        target, known_hosts=keys, say=lambda line: print(f"   {line}")
    )

    client = taking_down.connect(password)
    try:
        try:
            taking_down.run(password, client=client)
        except InstallError as error:
            report.check("сервер снят", False, str(error))
            return report.finish()

        report.check("сервер снят", True)

        # Скрипт отчитался сам — проверяем его же отдельно. Один раз он уже
        # написал «службы не было», оставив службу работать.
        report.section("На машине ничего не осталось")
        for path in LEFTOVERS:
            answer = taking_down.run_command(client, f"test -e {path} && echo есть")
            report.check(f"нет {path}", "есть" not in answer)

        active = taking_down.run_command(
            client, "systemctl is-active watchsync 2>/dev/null"
        ).strip()
        report.check("служба не работает", active != "active", f"systemd говорит: {active}")
    finally:
        client.close()

    report.section("Порт замолчал")
    port = arguments.server_port or 0
    if port:
        answered = True
        try:
            fingerprint_of(arguments.address or arguments.host, port)
        except OSError:
            answered = False
        report.check(f"порт {port} больше не отвечает", not answered)
    else:
        report.note("порт не указан — снаружи проверять нечего")

    return report.finish()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("host", help="адрес VPS")
    parser.add_argument("user", nargs="?", default="root", help="имя пользователя")
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument(
        "--server-port", type=int, default=AUTO_PORT,
        help="порт сервера; без него приложение подберёт свободное",
    )
    parser.add_argument("--address", default="", help="адрес для сертификата")
    parser.add_argument("--keys", type=Path, default=None, help="файл известных ключей")
    parser.add_argument(
        "--remove", action="store_true", help="снять сервер вместо установки",
    )
    parser.add_argument(
        "--room", type=int, default=None,
        help="задать размер комнаты в мегабайтах вместо установки; 0 — без предела",
    )
    arguments = parser.parse_args()

    password = os.environ.get("MDA_VPS_PASSWORD") or getpass.getpass("Пароль: ")
    if arguments.room is not None:
        title = "Размер комнаты на VPS"
    elif arguments.remove:
        title = "Снятие сервера с VPS"
    else:
        title = "Установка сервера на VPS"
    report = Report(title)
    report.note(f"машина: {arguments.user}@{arguments.host}:{arguments.ssh_port}")
    report.note(f"исходники сервера: {paths.server_sources()}")

    if arguments.room is not None:
        return configure(arguments, password, report)
    if arguments.remove:
        return remove(arguments, password, report)
    return install(arguments, password, report)


if __name__ == "__main__":
    sys.exit(main())
