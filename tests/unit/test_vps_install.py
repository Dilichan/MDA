"""Установка сервера комнат на чужой VPS одной кнопкой.

Самая ответственная часть приложения: человек отдаёт ему root-пароль от
своей машины. Поэтому проверяется не только «получилось ли поставить», но
и то, чего делать нельзя ни при каких условиях — отправить пароль серверу,
чей ключ сменился, или сохранить его куда-нибудь «на потом».

Сеть подменена целиком: настоящая установка проверяется живьём
(`checks/vps.py`), а здесь — решения вокруг неё.
"""

from __future__ import annotations

import collections
import inspect
import logging
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mediadl.services import vps_install
from mediadl.utils import state_file

from mediadl.watch import protocol  # isort: skip
from mediadl.services.vps_install import (
    AUTO_PORT,
    InstallError,
    KnownHosts,
    Remote,
    Target,
    UntrustedHostKeyError,
    VpsConfigure,
    VpsInstall,
    VpsRemove,
    busy_ports,
    configure_command,
    install_command,
    installed_port,
    key_fingerprint,
    parse_result,
    parse_room,
    pick_port,
    removal_files,
    remove_command,
    server_files,
    settings_files,
    system_name,
)

ROOT = Path(__file__).resolve().parents[2]
TEST_STAGING = "/tmp/mda-server-ABCDEFGHIJ"

GOOD_OUTPUT = """
== Проверка ==
   сервер отвечает по TLS

MDA-SERVER-ADDRESS wss://203.0.113.7:8443/ws
MDA-SERVER-FINGERPRINT sha256:c3a8b37a87c085640041d19ec384add6
"""

REMOVED_OUTPUT = """
== Проверка ==
   ничего нашего на машине не осталось

MDA-SERVER-REMOVED
Снято полностью.
"""

ROOM_OUTPUT = """
   размер комнаты: 1500 МБ
   служба перезапущена и работает

MDA-SERVER-ROOM 1572864000
"""

# Вывод `ss -ltn` с занятым 8443 — так выглядит машина с VPN.
LISTENING = """State  Recv-Q Send-Q Local Address:Port   Peer Address:Port
LISTEN 0      4096   172.17.0.1:8443      0.0.0.0:*
LISTEN 0      4096   127.0.0.1:8443       0.0.0.0:*
LISTEN 0      128    0.0.0.0:22           0.0.0.0:*
LISTEN 0      511    [::]:80              [::]:*
"""

UNIT = """[Service]
Environment=WATCHSYNC_HOST=0.0.0.0
Environment=WATCHSYNC_PORT=8444
Environment=WATCHSYNC_LOG=INFO
"""


class FakeKey:
    """Ключ хоста: paramiko отдаёт объект, у которого спрашивают байты."""

    def __init__(self, material: bytes = b"host-key") -> None:
        self._material = material

    def asbytes(self) -> bytes:
        return self._material


class FakeChannel:
    def __init__(self, status: int = 0) -> None:
        self._status = status

    def recv_exit_status(self) -> int:
        return self._status

    def exit_status_ready(self) -> bool:
        return True


class FakeStream:
    def __init__(self, text: str = "", status: int = 0) -> None:
        self._data = text.encode("utf-8")
        self._offset = 0
        self.channel = FakeChannel(status)
        self.written: list[str] = []

    def read(self, size: int | None = None) -> bytes:
        """Как у paramiko: без размера — всё до конца, `read(n)` — до n байт.

        Пустые байты — конец потока.
        """
        end = len(self._data) if size is None or size < 0 else self._offset + size
        chunk = self._data[self._offset:end]
        self._offset += len(chunk)
        return chunk

    def readline(self) -> bytes:
        """Как у paramiko: по строке, пустая — конец потока."""
        newline = self._data.find(b"\n", self._offset)
        end = len(self._data) if newline < 0 else newline + 1
        line = self._data[self._offset:end]
        self._offset = end
        return line

    def write(self, value: str) -> None:
        self.written.append(value)

    def flush(self) -> None:
        pass


class FakeSftp:
    def __init__(self, channel=None) -> None:
        if channel is not None:
            self.__dict__ = channel.sftp.__dict__
            return
        self.sent: list[tuple[str, str]] = []
        self.folders: list[str] = []
        self.closed = False

    def stat(self, path: str) -> Any:
        if path not in self.folders:
            raise FileNotFoundError("нет такого каталога")
        return SimpleNamespace(st_uid=1001, st_mode=stat.S_IFDIR | 0o700)

    lstat = stat

    def mkdir(self, path: str, mode=0o700) -> None:
        assert mode == 0o700
        self.folders.append(path)

    def chmod(self, path, mode):
        assert mode == 0o600

    def put(self, source: str, remote: str, callback=None) -> None:
        self.sent.append((source, remote))

    def close(self) -> None:
        self.closed = True


class FakeSftpChannel:
    def __init__(self, sftp) -> None:
        self.sftp = sftp

    def settimeout(self, timeout) -> None:
        pass

    def invoke_subsystem(self, name) -> None:
        assert name == "sftp"

    def close(self) -> None:
        self.sftp.close()


@pytest.fixture(autouse=True)
def business_sftp_boundary(monkeypatch):
    import paramiko
    monkeypatch.setattr(paramiko, "SFTPClient", FakeSftp)


class FakeClient:
    """Сервер на том конце: отвечает заранее заготовленным."""

    def __init__(self, release: str = 'ID=ubuntu\n', output: str = GOOD_OUTPUT,
                 status: int = 0, listing: str = "", unit: str = "",
                 removal: str = REMOVED_OUTPUT, removal_status: int = 0,
                 room: str = ROOM_OUTPUT, room_status: int = 0) -> None:
        self.release = release
        self.output = output
        self.status = status
        self.listing = listing
        self.unit = unit
        self.removal = removal
        self.removal_status = removal_status
        self.room = room
        self.room_status = room_status
        self.commands: list[str] = []
        self.sftp = FakeSftp()
        self.closed = False
        self.stdin = FakeStream()

    def exec_command(self, command: str, timeout: float = 0):
        self.commands.append(command)
        if "mktemp -d" in command:
            self.sftp.folders.append(TEST_STAGING)
            return self.stdin, FakeStream(f"1001\n{TEST_STAGING}\n"), FakeStream()
        if "os-release" in command:
            return self.stdin, FakeStream(self.release), FakeStream()
        if command.startswith("ss "):
            return self.stdin, FakeStream(self.listing), FakeStream()
        if "watchsync.service" in command:
            return self.stdin, FakeStream(self.unit), FakeStream()
        if "configure.sh" in command:
            return (self.stdin, FakeStream(self.room, self.room_status),
                    FakeStream("беда\n"))
        # Сначала снятие: «install.sh» — часть слова «uninstall.sh».
        if "uninstall.sh" in command:
            return (self.stdin, FakeStream(self.removal, self.removal_status),
                    FakeStream("осталось: /opt/watchsync\n"))
        if "install.sh" in command:
            return self.stdin, FakeStream(self.output, self.status), FakeStream("беда\n")
        return self.stdin, FakeStream(), FakeStream()

    def open_sftp(self) -> FakeSftp:
        return self.sftp

    def get_transport(self):
        return self

    def open_session(self, timeout=0):
        return FakeSftpChannel(self.sftp)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def sources(tmp_path: Path) -> Path:
    """Комплект сервера в том виде, в каком он едет с приложением."""
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("сервер", encoding="utf-8")
    (tmp_path / "app" / "__pycache__").mkdir()
    (tmp_path / "app" / "__pycache__" / "main.pyc").write_bytes(b"cache")
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "install.sh").write_text("#!/bin/bash", encoding="utf-8")
    (tmp_path / "deploy" / "uninstall.sh").write_text("#!/bin/bash", encoding="utf-8")
    (tmp_path / "deploy" / "configure.sh").write_text("#!/bin/bash", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("aiohttp", encoding="utf-8")
    return tmp_path


def install_on(sources: Path, port: int = AUTO_PORT, **rest) -> VpsInstall:
    """Установка с ключами хоста во временном каталоге, а не в настройках."""
    return VpsInstall(
        Target("203.0.113.7"), sources=sources, port=port,
        known_hosts=KnownHosts(sources / "ключи.json"), **rest,
    )


class TestWhatWeSend:
    def test_only_what_the_server_needs(self, sources):
        names = [relative for _path, relative in server_files(sources)]

        assert "app/main.py" in names
        assert "deploy/install.sh" in names
        assert "requirements.txt" in names
        assert not any("__pycache__" in name for name in names), (
            "кеш Python весит больше самого сервера и там не нужен"
        )

    def test_root_needs_no_sudo(self):
        assert install_command("root", 8443, "203.0.113.7", 800, staging=TEST_STAGING).startswith("bash ")

    def test_a_plain_user_gets_sudo_with_the_password_from_stdin(self):
        """Приглашение sudo убрано: иначе оно уедет в журнал установки."""
        command = install_command("dima", 8443, "203.0.113.7", 800, staging=TEST_STAGING)

        assert command.startswith("sudo -S -p '' bash ")

    def test_the_address_cannot_smuggle_a_command(self):
        """Адрес приходит из поля ввода — значит это чужой ввод."""
        command = install_command("root", 8443, "203.0.113.7; rm -rf /", 800, staging=TEST_STAGING)

        assert "; rm -rf /" not in command.replace("'203.0.113.7; rm -rf /'", "")


class TestReadingTheResult:
    def test_address_and_fingerprint_are_taken_from_the_marks(self):
        result = parse_result(GOOD_OUTPUT)

        assert result.address == "wss://203.0.113.7:8443/ws"
        assert result.fingerprint.startswith("sha256:")

    def test_an_old_installer_is_named_as_the_reason(self):
        """Ключевое требование: молчаливого «готово» без адреса не бывает."""
        with pytest.raises(InstallError) as failure:
            parse_result("== Проверка ==\n   сервер отвечает\n")

        assert "прежней версии" in str(failure.value)

    @pytest.mark.parametrize(
        "release, expected",
        [('ID=ubuntu\nNAME="Ubuntu"', "ubuntu"), ('ID="debian"', "debian"), ("", "")],
    )
    def test_system_is_read_from_os_release(self, release, expected):
        assert system_name(release) == expected


class TestTheWholeRun:
    def test_a_normal_install_returns_address_and_fingerprint(self, sources):
        client = FakeClient()
        said: list[str] = []
        install = VpsInstall(
            Target("203.0.113.7"), sources=sources, say=said.append,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

        result = install.run("пароль", client=client)

        assert result.address == "wss://203.0.113.7:8443/ws"
        assert client.sftp.sent, "исходники не залиты"
        assert any("install.sh" in command for command in client.commands)
        assert any("Система: ubuntu" in line for line in said)

    def test_a_strange_system_is_refused_by_name(self, sources):
        """Угадывать чужой пакетный менеджер хуже, чем честно отказать."""
        client = FakeClient(release="ID=alpine\n")
        install = VpsInstall(
            Target("203.0.113.7"), sources=sources,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

        with pytest.raises(InstallError) as failure:
            install.run("пароль", client=client)

        assert "alpine" in str(failure.value)

    def test_a_failed_install_says_what_the_server_answered(self, sources):
        client = FakeClient(output="ставлю\n", status=1)
        install = VpsInstall(
            Target("203.0.113.7"), sources=sources,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

        with pytest.raises(InstallError) as failure:
            install.run("пароль", client=client)

        assert "беда" in str(failure.value)

    def test_the_temporary_folder_is_cleaned_up(self, sources):
        client = FakeClient()
        install = VpsInstall(
            Target("203.0.113.7"), sources=sources,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

        install.run("пароль", client=client)

        assert sum("mktemp -d" in command for command in client.commands) == 1
        assert sum("rm -rf" in command for command in client.commands) == 1


class TestChoosingAPort:
    """Занятый порт — не редкость, а обычная жизнь чужого VPS.

    8443 занимают VPN, панели управления и всё, что поставили до нас.
    Заметить это нужно **до** установки: занятый порт роняет службу уже
    после неё, и человек видит не «порт занят», а невнятный отказ с
    десятком строк из journalctl.
    """

    def test_listening_ports_are_read(self):
        assert busy_ports(LISTENING) == {8443, 22, 80}

    def test_a_silent_machine_hides_nothing(self):
        """Пустой ответ — не «всё свободно», а «узнать не вышло»."""
        assert busy_ports("") == set()

    def test_a_free_port_is_taken_when_the_usual_one_is_busy(self):
        assert pick_port(AUTO_PORT, {8443}) == 8444

    def test_the_usual_port_is_taken_when_it_is_free(self):
        assert pick_port(AUTO_PORT, {80, 443}) == 8443

    def test_a_named_port_that_is_busy_is_refused_not_replaced(self):
        """Ключевое требование: выбранный человеком порт не подменяется.

        Он выбирал его зачем-то — может, именно этот открыт у провайдера.
        Тихо переехать на соседний значит отдать ему сервер, к которому
        снаружи не достучаться.
        """
        with pytest.raises(InstallError) as failure:
            pick_port(8443, {8443})

        assert "8443" in str(failure.value)
        assert "занят" in str(failure.value)

    def test_a_reinstall_keeps_its_own_port(self):
        """Ключевое требование: адрес после переустановки остаётся прежним.

        Отпечаток и адрес уже розданы друзьям ссылкой. Переезд на соседний
        порт молча сломал бы все розданные ссылки.
        """
        assert pick_port(AUTO_PORT, {8444}, mine=8444) == 8444

    def test_our_own_port_is_not_someone_elses(self):
        assert pick_port(8444, {8444}, mine=8444) == 8444

    def test_all_taken_is_said_out_loud(self):
        with pytest.raises(InstallError) as failure:
            pick_port(AUTO_PORT, set(vps_install.PORT_LADDER))

        assert "Укажите порт сами" in str(failure.value)

    def test_the_installed_port_is_read_from_the_unit(self):
        assert installed_port(UNIT) == 8444

    def test_no_unit_means_nothing_is_installed(self):
        assert installed_port("") == 0

    def test_the_whole_run_walks_around_a_busy_port(self, sources):
        client = FakeClient(listing=LISTENING)
        said: list[str] = []
        install = install_on(sources, say=said.append)

        install.run("пароль", client=client)

        command = next(c for c in client.commands if "install.sh" in c)
        assert "--standalone 8444 " in command
        assert any("8444" in line for line in said), "человеку не сказали про порт"

    def test_the_whole_run_refuses_a_busy_port_the_person_named(self, sources):
        client = FakeClient(listing=LISTENING)
        install = install_on(sources, port=8443)

        with pytest.raises(InstallError) as failure:
            install.run("пароль", client=client)

        assert "8443" in str(failure.value)
        assert not any("install.sh" in c for c in client.commands), (
            "установка пошла на занятый порт"
        )

    def test_the_whole_run_keeps_the_port_of_a_server_already_here(self, sources):
        client = FakeClient(listing=LISTENING, unit=UNIT)
        said: list[str] = []
        install = install_on(sources, say=said.append)

        install.run("пароль", client=client)

        command = next(c for c in client.commands if "install.sh" in c)
        assert "--standalone 8444 " in command
        assert any("оставляю прежний" in line for line in said)


class TestTakingItDown:
    """Снятие сервера с чужой машины — тем же путём, что и установка."""

    def test_only_the_script_travels(self, sources):
        """Заливать сервер целиком ради его удаления незачем."""
        assert [name for _path, name in removal_files(sources)] == ["deploy/uninstall.sh"]

    def test_root_needs_no_sudo(self):
        assert remove_command("root", staging=TEST_STAGING).startswith("bash ")

    def test_a_plain_user_gets_sudo_with_the_password_from_stdin(self):
        assert remove_command("dima", staging=TEST_STAGING).startswith("sudo -S -p '' bash ")

    def test_the_script_runs_and_the_folder_is_cleaned_up(self, sources):
        client = FakeClient()
        said: list[str] = []
        remove = VpsRemove(
            Target("203.0.113.7"), sources=sources, say=said.append,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

        remove.run("пароль", client=client)

        assert any("uninstall.sh" in command for command in client.commands)
        assert sum("mktemp -d" in command for command in client.commands) == 1
        assert sum("rm -rf" in command for command in client.commands) == 1
        assert any("Снято полностью" in line for line in said)

    def test_a_script_that_did_not_report_is_a_failure(self, sources):
        """Ключевое требование: «снято» без метки не считается снятым.

        Этот самый скрипт однажды отчитался «службы не было», оставив
        службу в памяти с занятым портом. Код возврата был нулевой.
        Поэтому теперь метку он печатает последней — уже после того, как
        сам сверил, что на машине ничего не осталось.
        """
        client = FakeClient(removal="== Служба ==\n   службы не было\n")
        remove = VpsRemove(
            Target("203.0.113.7"), sources=sources,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

        with pytest.raises(InstallError) as failure:
            remove.run("пароль", client=client)

        assert "не отчитался" in str(failure.value)

    def test_leftovers_are_told_in_words(self, sources):
        client = FakeClient(removal="снимаю\n", removal_status=1)
        remove = VpsRemove(
            Target("203.0.113.7"), sources=sources,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

        with pytest.raises(InstallError) as failure:
            remove.run("пароль", client=client)

        assert "/opt/watchsync" in str(failure.value)

    def test_it_goes_through_the_same_door_as_the_install(self):
        """Проверка ключа хоста у снятия та же, а не её копия.

        Копия однажды разойдётся с образцом, и root-пароль уедет тому, кто
        встал посередине, — при снятии он такой же настоящий.
        """
        assert VpsRemove.connect is Remote.connect
        assert VpsInstall.connect is Remote.connect

    def test_the_password_is_not_kept_after_the_run(self, sources):
        remove = VpsRemove(
            Target("203.0.113.7"), sources=sources,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

        remove.run("очень секретный", client=FakeClient())

        assert "очень секретный" not in repr(vars(remove))


class TestTheHostKey:
    """Пароль не должен уехать тому, кто встал посередине."""

    def test_the_first_key_waits_for_explicit_confirmation(self, tmp_path):
        known = KnownHosts(tmp_path / "ключи.json")
        said: list[str] = []
        policy = vps_install._HostKeyPolicy(known, said.append)

        with pytest.raises(UntrustedHostKeyError) as question:
            policy.missing_host_key(None, "203.0.113.7", FakeKey())

        assert question.value.fingerprint.startswith("SHA256:")
        assert known.remembered("203.0.113.7") == ""
        assert any("Ключ сервера" in line for line in said)

    def test_the_same_key_passes_silently(self, tmp_path):
        known = KnownHosts(tmp_path / "ключи.json")
        policy = vps_install._HostKeyPolicy(known, lambda _line: None)
        known.remember("203.0.113.7", key_fingerprint(FakeKey()))

        policy.missing_host_key(None, "203.0.113.7", FakeKey())

        assert known.remembered("203.0.113.7").startswith("SHA256:")

    def test_a_changed_key_stops_everything(self, tmp_path):
        """Ключевое требование: при смене ключа пароль не отправляется.

        Так выглядит и переустановка машины, и чужой посередине. Во втором
        случае цена ошибки — root-пароль, поэтому решает человек.
        """
        known = KnownHosts(tmp_path / "ключи.json")
        policy = vps_install._HostKeyPolicy(known, lambda _line: None)
        known.remember("203.0.113.7", key_fingerprint(FakeKey(b"host-key")))

        with pytest.raises(UntrustedHostKeyError) as failure:
            policy.missing_host_key(None, "203.0.113.7", FakeKey(b"another-key"))

        assert "изменился" in str(failure.value)
        assert failure.value.previous.startswith("SHA256:")

    def test_the_fingerprint_looks_like_the_one_ssh_shows(self):
        """Человеку сверять его глазами — значит, вид должен быть привычный."""
        assert key_fingerprint(FakeKey()).startswith("SHA256:")
        assert "=" not in key_fingerprint(FakeKey())

    def test_keys_survive_a_restart(self, tmp_path):
        KnownHosts(tmp_path / "ключи.json").remember("203.0.113.7", "SHA256:абв")

        assert KnownHosts(tmp_path / "ключи.json").remembered("203.0.113.7") == "SHA256:абв"

    def test_a_corrupted_known_hosts_file_fails_closed(self, tmp_path):
        path = tmp_path / "ключи.json"
        path.write_text("{не json", encoding="utf-8")

        with pytest.raises(InstallError) as failure:
            KnownHosts(path).remembered("203.0.113.7")

        assert "повреждён" in str(failure.value)

    def test_failed_atomic_save_keeps_the_previous_key(
        self, tmp_path, monkeypatch
    ):
        path = tmp_path / "ключи.json"
        known = KnownHosts(path)
        known.remember("203.0.113.7", "SHA256:старый")

        def cannot_replace(original):
            def replace(source, target):
                if Path(source).name == f".{path.name}.mda-part":
                    raise OSError("диск недоступен")
                return original(source, target)
            return replace

        # Замена файла состояния идёт через utils/state_file (на Windows —
        # POSIX-переименованием, мимо Path.replace) или прямо через
        # Path.replace: отказ подставляется на обеих границах.
        monkeypatch.setattr(Path, "replace", cannot_replace(Path.replace))
        monkeypatch.setattr(state_file, "replace", cannot_replace(state_file.replace))

        with pytest.raises(InstallError):
            known.remember("203.0.113.7", "SHA256:новый")

        assert known.remembered("203.0.113.7") == "SHA256:старый"
        assert KnownHosts(path).remembered("203.0.113.7") == "SHA256:старый"
        assert not list(tmp_path.glob("*.mda-part"))


class TestThePassword:
    def test_it_is_never_written_to_the_log(self):
        """Ключевое требование: пароль не попадает в журнал ни одной строкой."""
        source = inspect.getsource(vps_install)

        for line in source.splitlines():
            if "log." in line:
                assert "password" not in line, line

    def test_it_is_not_kept_after_the_run(self, sources):
        """Он живёт в памяти вызова: ни поля, ни настройки, ни файла."""
        install = VpsInstall(
            Target("203.0.113.7"), sources=sources,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )
        install.run("очень секретный", client=FakeClient())

        assert "очень секретный" not in repr(vars(install))


class TestWhatStaysAfterTheWindowCloses:
    """Ход работы виден не только в окне.

    Окно установки закрывается вместе с последней строкой, а вопрос «что
    там было?» возникает уже после. Один раз так и вышло: человек увидел
    в окне ошибку, окно закрылось, и посмотреть стало негде — в журнале
    приложения о работе с VPS не было ни строчки.
    """

    def test_every_step_goes_to_the_log(self, sources, caplog):
        client = FakeClient(listing=LISTENING)

        with caplog.at_level(logging.INFO, logger="mediadl.services.vps_install"):
            install_on(sources).run("пароль", client=client)

        written = "\n".join(record.getMessage() for record in caplog.records)
        assert "Система: ubuntu" in written
        assert "Порт" in written
        assert "Сервер поставлен" not in written, "это дело обвязки Qt, а не установки"

    def test_the_host_key_is_written_down(self, tmp_path, caplog):
        """Ключ машины — самая важная строка: по ней узнают подмену."""
        known = KnownHosts(tmp_path / "ключи.json")
        install = VpsInstall(Target("203.0.113.7"), sources=tmp_path, known_hosts=known)

        with caplog.at_level(logging.INFO, logger="mediadl.services.vps_install"):
            with pytest.raises(UntrustedHostKeyError):
                vps_install._HostKeyPolicy(known, install._tell).missing_host_key(
                    None, "203.0.113.7", FakeKey()
                )

        assert any("Ключ сервера" in record.getMessage()
                   for record in caplog.records)

    def test_the_password_is_not_among_them(self, sources, caplog):
        with caplog.at_level(logging.INFO, logger="mediadl.services.vps_install"):
            install_on(sources).run("очень секретный", client=FakeClient())

        written = "\n".join(record.getMessage() for record in caplog.records)
        assert "очень секретный" not in written


class TestTheRoomSize:
    """Размер комнаты выбирает хозяин сервера, а не мы за него.

    Это потолок на один ролик: под него ролик и пережимается, из него же
    считается, влезет ли следующий. Ноль означает «без ограничения» — тогда
    потолок считает сам сервер по свободному месту.
    """

    def test_it_goes_to_the_installer(self):
        command = install_command("root", 8443, "203.0.113.7", 1500, staging=TEST_STAGING)

        assert command.endswith(f"--standalone 8443 203.0.113.7 1500 {protocol.MIN_ROOM_MB}")

    def test_an_empty_field_is_the_same_as_zero(self):
        """Ключевое требование: «ничего не указал» — это «без ограничения».

        Пустое поле раньше значило третье: «не трогать, оставить как на
        машине». Человек видел пустое поле и не мог сказать, что получит,
        а после установки размер оказывался не тем, что на экране.
        Молчаливой третьей возможности больше нет — из пустого поля
        разметка отдаёт ноль, и он доезжает до установщика как ноль.
        """
        dialog = (
            ROOT / "src/mediadl/ui/qml/dialogs/InstallServerDialog.qml"
        ).read_text(encoding="utf-8")

        assert "parseInt(roomSize.text) || 0" in dialog
        assert install_command("root", 8443, "s", 0, staging=TEST_STAGING).endswith(f" 0 {protocol.MIN_ROOM_MB}")

    def test_the_size_always_reaches_the_machine(self):
        """Размер уходит всегда: он показан человеку перед установкой."""
        command = install_command("root", 8443, "203.0.113.7", 1500, staging=TEST_STAGING)

        assert command.endswith(f"--standalone 8443 203.0.113.7 1500 {protocol.MIN_ROOM_MB}")

    def test_the_number_goes_to_the_machine_untouched(self):
        """Ключевое требование: приложение не подгоняет число молча.

        Задал триста — на машину уходит триста, а отказывает скрипт, и его
        отказ человек видит целиком. Подгонка здесь означала бы «задал 700,
        поставилось 1024, а на карточке 700».
        """
        assert install_command("root", 8443, "s", 300, staging=TEST_STAGING).endswith(f" 300 {protocol.MIN_ROOM_MB}")
        assert configure_command("root", 300, staging=TEST_STAGING).endswith(f" 300 {protocol.MIN_ROOM_MB}")

    def test_the_two_thresholds_are_the_same_number(self):
        """Порог у скрипта и умолчание приложения — одно число в двух мирах.

        Разъехавшись, они дадут отказ на ровном месте: приложение предложит
        по умолчанию то, что машина не примет.
        """
        from mediadl.services.vps_install import MIN_ROOM_MB

        for name, slot in (("configure.sh", 2), ("install.sh", 5)):
            script = (ROOT / "server/deploy" / name).read_text(encoding="utf-8")
            # Число приходит аргументом от приложения; умолчание для запуска
            # руками совпадает с ним.
            assert f'MIN_ROOM_MB="${{{slot}:-{MIN_ROOM_MB}}}"' in script, name
            assert '-lt "$MIN_ROOM_MB" ]]' in script, name
            assert "-lt 1024" not in script, name

        storage = (ROOT / "server/app/media_storage.py").read_text(encoding="utf-8")
        assert "MIN_ROOM_BYTES = protocol.MIN_ROOM_MB * MIB" in storage

    def test_the_whole_run_passes_it_on(self, sources):
        client = FakeClient()
        install_on(sources, room_mb=2000).run("пароль", client=client)

        command = next(c for c in client.commands if "install.sh" in c)
        assert command.endswith(f" 2000 {protocol.MIN_ROOM_MB}")


class TestChangingTheRoomSizeLater:
    """Размер комнаты меняют, не переставляя сервер.

    Задают его при установке, а место на машине кончается позже. Гонять
    ради одного числа всю установку — это pip, сертификат и минуты, в
    которые комната не работает.
    """

    def configure_on(self, sources: Path, room_mb: int = 1500) -> VpsConfigure:
        return VpsConfigure(
            Target("203.0.113.7"), room_mb=room_mb, sources=sources,
            known_hosts=KnownHosts(sources / "ключи.json"),
        )

    def test_only_one_script_goes_to_the_machine(self, sources):
        """Остального на чужой машине ради одной строки не нужно."""
        names = [relative for _path, relative in settings_files(sources)]

        assert names == ["deploy/configure.sh"]

    def test_the_size_reaches_the_script(self):
        command = configure_command("root", 1500, staging=TEST_STAGING)

        assert command.endswith(f"{TEST_STAGING}/deploy/configure.sh 1500 {protocol.MIN_ROOM_MB}")

    def test_zero_means_no_limit(self):
        assert configure_command("root", 0, staging=TEST_STAGING).endswith(f" 0 {protocol.MIN_ROOM_MB}")

    def test_a_plain_user_gets_sudo(self):
        assert configure_command("dima", 800, staging=TEST_STAGING).startswith("sudo -S -p '' bash ")

    def test_the_new_ceiling_comes_back(self, sources):
        client = FakeClient()

        answer = self.configure_on(sources).run("пароль", client=client)

        assert answer == 1572864000
        assert any("configure.sh" in command for command in client.commands)

    def test_silence_is_not_success(self, sources):
        """Ключевое требование: метку печатает тот, кто проверил.

        Нулевой код возврата говорит только о том, что скрипт закончился.
        Метку он печатает после того, как сам убедился: служба поднялась
        и работает именно с этим числом.
        """
        client = FakeClient(room="   что-то пошло не так\n")

        with pytest.raises(InstallError) as trouble:
            self.configure_on(sources).run("пароль", client=client)

        assert "переустановите" in str(trouble.value)

    def test_a_broken_mark_is_not_a_number(self):
        with pytest.raises(InstallError):
            parse_room("MDA-SERVER-ROOM много")

    def test_the_password_does_not_stay_in_the_log(self, sources, caplog):
        """То же правило, что у установки: пароль живёт один вызов."""
        with caplog.at_level(logging.INFO):
            self.configure_on(sources).run("очень секретный", client=FakeClient())

        written = "\n".join(record.getMessage() for record in caplog.records)
        assert "очень секретный" not in written

    def test_the_upload_directory_is_cleaned_up(self, sources):
        client = FakeClient()

        self.configure_on(sources).run("пароль", client=client)

        assert any(command.startswith("rm -rf ") for command in client.commands)


class TestTheOutputIsShownAsItComes:
    def test_each_line_is_told_before_the_next_is_read(self, sources, monkeypatch):
        """Ключевое требование: человек видит шаг сразу, а не весь журнал в конце.

        `read()` без размера у paramiko ждёт конца потока: пока install.sh
        шёл минуты, окно показывало одну строку «Ставлю сервер», а потом
        всё разом. Заглушка отдавала строки мгновенно и этого не ловила;
        теперь она отдаёт их по одной, и порядок «прочитал — показал»
        виден.
        """
        order: list[str] = []
        # Считаются только чтения stdout: stderr вычитывается рядом, своим
        # порядком, а stdin пишут. Их чтения ничего не говорят о том, когда
        # человек увидел строку вывода.
        outputs: list[FakeStream] = []
        original_exec = FakeClient.exec_command
        original = FakeStream.readline

        def remembering(self, command: str, timeout: float = 0):
            streams = original_exec(self, command, timeout)
            outputs.append(streams[1])
            return streams

        def counting(self):
            line = original(self)
            if any(self is output for output in outputs) and line.strip():
                order.append("read")   # пустые строки окно не показывает
            return line

        monkeypatch.setattr(FakeClient, "exec_command", remembering)
        monkeypatch.setattr(FakeStream, "readline", counting)
        install = install_on(sources, say=lambda _line: order.append("tell"))

        install.run("пароль", client=FakeClient())

        reads = [index for index, event in enumerate(order) if event == "read"]
        assert len(reads) >= 2, "вывод прочитан не построчно"
        assert "tell" in order[reads[0] + 1:reads[1]], "первая строка показана лишь после второй"


class TestTheThreeScenariosShareTheirScaffold:
    def test_the_connection_is_owned_in_one_place(self):
        """Ключевое требование: «своё соединение — закрыть» написано один раз.

        Блок был скопирован в три run() дословно; закрытие при отказе или
        уборка каталога правились бы в одном из трёх.
        """
        source = (Path(__file__).resolve().parents[2] / "src" / "mediadl" / "services"
                  / "vps_install.py").read_text(encoding="utf-8")

        assert 'getattr(connection, "close", None)' not in source
        assert source.count("connection.close()") == 1
        assert source.count("self._run_script(") == 3
        assert "def _launch" not in source

    def test_a_borrowed_connection_stays_open_after_removal(self, sources):
        client = FakeClient()

        VpsRemove(Target("203.0.113.7"), sources=sources,
                  known_hosts=KnownHosts(sources / "ключи.json")).run("пароль", client=client)

        assert not client.closed
        assert any("uninstall.sh" in command for command in client.commands)


# Окно канала в модели. У paramiko оно 2 МиБ; меньшее окно — тот же механизм
# без мегабайтов в проверке.
WINDOW = 32 * 1024
# Дольше удалённая команда в модели не ждёт места в окне или закрытия канала:
# зависший сценарий кончается отказом проверки, а не вечным pytest.
REMOTE_PATIENCE = 10.0


class SshChannel:
    """Канал SSH, как у paramiko: одно окно на stdout и stderr.

    Удалённая команда (``steps``) пишет в канал, пока непрочитанное в обоих
    потоках меньше окна, а дальше ждёт, пока читатель освободит место, —
    так настоящий сервер останавливает команду, чей вывод не читают.
    Читатель ждёт данных не дольше ``silence`` секунд и бросает
    ``TimeoutError``, как paramiko по сроку канала из
    ``exec_command(timeout=…)``. Срок в модели короче настоящего, чтобы
    зависание было видно за секунды. После ``close()`` чтение даёт пустые
    байты, а удалённая команда больше ничего не пишет.
    """

    def __init__(self, steps: list[tuple[str, Any]], silence: float) -> None:
        self.silence = silence
        self.closed = False
        self.window_filled = False
        self.stderr_timed_out = threading.Event()
        self.stderr_ended = threading.Event()
        self._steps = steps
        self._lock = threading.Condition()
        self._unread = {"stdout": bytearray(), "stderr": bytearray()}
        self._finished = False
        self._status: int | None = None
        self._remote = threading.Thread(target=self._run_remote, daemon=True)

    def start(self) -> None:
        self._remote.start()

    # ------------------------------------------------ удалённая сторона

    def _run_remote(self) -> None:
        for kind, value in self._steps:
            if kind == "exit":
                with self._lock:
                    self._status = int(value)
                    self._finished = True
                    self._lock.notify_all()
                return
            if kind == "hang":
                # Команда молчит, пока канал не закроют.
                with self._lock:
                    self._lock.wait_for(lambda: self.closed, timeout=REMOTE_PATIENCE)
                return
            if kind == "beat":
                # Строки stdout, пока stderr не промолчит дольше срока канала.
                gap, most = value
                for number in range(int(most / gap)):
                    if self.stderr_timed_out.is_set():
                        break
                    if not self._write("stdout", f"   жду пакеты {number}\n".encode()):
                        return
                    with self._lock:
                        if self._lock.wait_for(lambda: self.closed, timeout=gap):
                            return
                continue
            if not self._write(kind, value):
                return

    def _write(self, name: str, data: bytes) -> bool:
        view = memoryview(data)
        with self._lock:
            while view:
                if not self.closed and self._waiting() >= WINDOW:
                    self.window_filled = True
                    if not self._lock.wait_for(
                        lambda: self.closed or self._waiting() < WINDOW,
                        timeout=REMOTE_PATIENCE,
                    ):
                        return False
                if self.closed:
                    return False
                take = min(len(view), WINDOW - self._waiting())
                self._unread[name] += view[:take]
                view = view[take:]
                self._lock.notify_all()
        return True

    def _waiting(self) -> int:
        return sum(len(data) for data in self._unread.values())

    # ------------------------------------------------ сторона приложения

    def recv(self, name: str, size: int) -> bytes:
        """Как ``Channel.recv``/``recv_stderr``: прочитанное освобождает окно."""
        with self._lock:
            if not self._lock.wait_for(
                lambda: self._unread[name] or self._finished or self.closed,
                timeout=self.silence,
            ):
                if name == "stderr":
                    self.stderr_timed_out.set()
                raise TimeoutError("timed out")
            chunk = b""
            if not self.closed:
                chunk = bytes(self._unread[name][:size])
                del self._unread[name][:size]
                self._lock.notify_all()
        if not chunk and name == "stderr":
            self.stderr_ended.set()
        return chunk

    def recv_exit_status(self) -> int:
        with self._lock:
            if not self._lock.wait_for(
                lambda: self._status is not None or self.closed, timeout=REMOTE_PATIENCE
            ):
                raise AssertionError("удалённая команда так и не закончилась")
            return -1 if self._status is None else self._status

    def exit_status_ready(self) -> bool:
        with self._lock:
            return self._status is not None or self.closed

    def close(self) -> None:
        with self._lock:
            self.closed = True
            self._lock.notify_all()


class ChannelFile:
    """Файл канала, как ``paramiko.ChannelFile``: свой буфер поверх ``recv``.

    Как у paramiko, ``read(n)`` ждёт n байт или конца потока, а полученное до
    истечения срока остаётся в буфере и вернётся следующим чтением.
    """

    def __init__(self, channel: SshChannel, name: str) -> None:
        self.channel = channel
        self._name = name
        self._buffer = b""

    def read(self, size: int | None = None) -> bytes:
        if size is None or size < 0:
            result, self._buffer = self._buffer, b""
            while chunk := self.channel.recv(self._name, 8192):
                result += chunk
            return result
        while len(self._buffer) < size:
            chunk = self.channel.recv(self._name, size - len(self._buffer))
            if not chunk:
                break
            self._buffer += chunk
        result, self._buffer = self._buffer[:size], self._buffer[size:]
        return result

    def readline(self) -> bytes:
        while b"\n" not in self._buffer:
            chunk = self.channel.recv(self._name, 8192)
            if not chunk:
                break
            self._buffer += chunk
        end = self._buffer.find(b"\n") + 1 or len(self._buffer)
        line, self._buffer = self._buffer[:end], self._buffer[end:]
        return line


class ChannelClient(FakeClient):
    """Машина, у которой одна команда идёт через честный канал SSH."""

    def __init__(self, marker: str, channel: SshChannel, **rest) -> None:
        super().__init__(**rest)
        self._marker = marker
        self.channel = channel

    def exec_command(self, command: str, timeout: float = 0):
        if self._marker not in command:
            return super().exec_command(command, timeout)
        self.commands.append(command)
        self.channel.start()
        return (self.stdin, ChannelFile(self.channel, "stdout"),
                ChannelFile(self.channel, "stderr"))


def flood(size: int) -> bytes:
    """Многословный отказ apt/pip: строк больше, чем вмещает окно канала."""
    lines: list[bytes] = []
    total = 0
    while total < size:
        line = f"E: Не удалось получить python3-venv-{len(lines)}: 404 Not Found\n"
        lines.append(line.encode("utf-8"))
        total += len(lines[-1])
    return b"".join(lines)


def held_bytes(value: object) -> int:
    """Сколько текста держит поле объекта, включая списки и очереди строк."""
    if isinstance(value, (bytes, bytearray, str)):
        return len(value)
    if isinstance(value, (list, tuple, collections.deque)):
        return sum(held_bytes(item) for item in value)
    return 0


class TestTheErrorStreamIsReadAlongTheOutput:
    """stderr удалённой команды вычитывается одновременно с её stdout.

    У канала SSH одно окно на оба потока. Многословный stderr (pip и apt
    печатают десятки строк ошибок) занимал окно, пока приложение ждало
    stdout: удалённая команда вставала на записи, stdout не заканчивался, и
    установка висела до срока, а потом человек читал сырое «timed out».
    """

    @pytest.mark.parametrize(
        ("marker", "output", "told"),
        [
            ("install.sh", GOOD_OUTPUT, "сервер отвечает по TLS"),
            ("os-release", "ID=ubuntu\n", "Система: ubuntu"),
        ],
        ids=["скрипт установки", "короткая команда"],
    )
    def test_a_wordy_stderr_does_not_stall_the_command(self, sources, marker, output, told):
        channel = SshChannel(
            [("stderr", flood(4 * WINDOW)), ("stdout", output.encode("utf-8")), ("exit", 0)],
            silence=2.0,
        )
        said: list[str] = []
        try:
            try:
                result = install_on(sources, say=said.append).run(
                    "пароль", client=ChannelClient(marker, channel)
                )
            except (TimeoutError, InstallError) as exc:
                pytest.fail(
                    f"stdout не дошёл: непрочитанный stderr занял окно канала ({exc!r})"
                )
        finally:
            channel.close()

        assert channel.window_filled, "stderr не занимал окно — сценарий не воспроизведён"
        assert result.address == "wss://203.0.113.7:8443/ws"
        assert any(told in line for line in said)
        assert not any("E: " in line for line in said), "stderr показан построчно"

    def test_stderr_quiet_longer_than_the_limit_still_explains_the_failure(self, sources):
        """Срок канала — предел тишины stdout, а не stderr.

        У исправной команды stderr молчит всю установку. Чтение stderr, которое
        бросало бы дело по первому сроку, потеряло бы отказ в конце, а
        непрочитанный отказ снова занял бы окно.
        """
        last = [
            "E: Unable to locate package python3-venv",
            "E: Пакет python3-pip недоступен",
            "dpkg: ошибка при обработке пакета watchsync (--configure)",
        ]
        errors = flood(4 * WINDOW) + "".join(f"{line}\n" for line in last).encode("utf-8")
        channel = SshChannel(
            [("beat", (0.2, 4.0)), ("stderr", errors), ("exit", 100)], silence=1.0
        )
        said: list[str] = []
        try:
            with pytest.raises(InstallError) as failure:
                install_on(sources, say=said.append).run(
                    "пароль", client=ChannelClient("install.sh", channel)
                )
        finally:
            channel.close()

        text = str(failure.value)
        assert channel.stderr_timed_out.is_set(), (
            "stderr не молчал дольше срока — сценарий не воспроизведён"
        )
        assert channel.window_filled
        assert text.startswith("Установка не удалась.")
        for line in last:
            assert line in text
        assert "python3-venv-0:" not in text, "в отказ попал не хвост, а весь stderr"
        assert any("жду пакеты" in line for line in said)
        assert not any("E: " in line for line in said), "stderr показан построчно"

    def test_a_silent_server_is_explained_and_its_channel_closed(self, sources):
        """Тишина дольше срока — понятный отказ, а не «timed out».

        Срок у exec_command — предел тишины канала. Истёк — скрипт завис или
        пропала сеть: канал закрывается, чтение stderr заканчивается, а
        человек читает, что случилось и что делать.
        """
        channel = SshChannel(
            [("stdout", "   ставлю пакеты\n".encode()), ("hang", None)], silence=0.5
        )
        said: list[str] = []
        try:
            with pytest.raises(InstallError) as failure:
                install_on(sources, say=said.append).run(
                    "пароль", client=ChannelClient("install.sh", channel)
                )
            closed_by_install = channel.closed
            stderr_ended = channel.stderr_ended.wait(5)
        finally:
            channel.close()

        text = str(failure.value)
        assert "timed out" not in text
        assert text.startswith("Установка не удалась.")
        assert f"{round(vps_install.INSTALL_TIMEOUT_SEC / 60)} мин" in text
        assert closed_by_install, "канал зависшей команды оставлен открытым"
        assert stderr_ended, "чтение stderr не закончилось после закрытия канала"
        assert any("ставлю пакеты" in line for line in said)

    def test_the_tail_is_bounded_and_keeps_the_last_three_lines(self):
        """Для отказа нужен хвост: мегабайт stderr не держится в памяти."""
        lines = [f"E: Не удалось поставить пакет №{number}\n" for number in range(20_000)]
        stream = FakeStream("".join(lines))

        errors = vps_install._StderrTail(stream)
        tail = errors.tail(3)

        assert tail == [line.strip() for line in lines[-3:]]
        held = sum(held_bytes(field) for field in vars(errors).values())
        assert held <= 64 * 1024, f"в памяти {held} байт из {len(stream._data)}"

    @pytest.mark.parametrize("scenario", ["установка", "снятие"])
    def test_a_silent_short_command_is_explained_and_its_channel_closed(
        self, sources, scenario
    ):
        """Короткая команда, замолчавшая дольше срока, — понятный отказ.

        `cat /etc/os-release` или `rm -rf` зависают так же, как скрипт: сеть
        пропала, диск машины встал. Человек читает, что случилось, а не
        «timed out». Соединение здесь заимствованное (`client=`), его никто
        не закрывает: чтение stderr обязано закончиться от закрытия канала
        самой команды, а не от закрытия всего соединения.
        """
        marker = "os-release" if scenario == "установка" else "mktemp -d"
        channel = SshChannel([("hang", None)], silence=0.5)
        client = ChannelClient(marker, channel)
        if scenario == "установка":
            work: Remote = install_on(sources)
        else:
            work = VpsRemove(
                Target("203.0.113.7"), sources=sources,
                known_hosts=KnownHosts(sources / "ключи.json"),
            )
        try:
            with pytest.raises(InstallError) as failure:
                work.run("пароль", client=client)
            closed_by_command = channel.closed
            stderr_ended = channel.stderr_ended.wait(5)
        finally:
            channel.close()

        text = str(failure.value)
        assert "timed out" not in text
        assert f"{round(vps_install.COMMAND_TIMEOUT_SEC)} с" in text
        assert "Проверьте сеть" in text
        assert closed_by_command, "канал зависшей команды оставлен открытым"
        assert stderr_ended, "чтение stderr не закончилось после закрытия канала"
        assert not client.closed, "заимствованное соединение закрыто чужой рукой"

    @pytest.mark.parametrize(
        "last",
        [
            ["E: " + "ошибка " * 6_000],
            [f"E: строка {number} " + "пакет-" * 400 for number in (1, 2, 3)],
        ],
        ids=["строка длиннее хвоста", "три длинные строки"],
    )
    def test_long_stderr_lines_are_cut_in_the_failure(self, sources, last):
        """Отказ идёт человеку в окно: строка ошибки в нём не бесконечна.

        Одна строка stderr бывает в десятки килобайт (pip печатает трассу
        одной строкой). В отказе — те же последние строки, но каждая не
        длиннее 300 знаков и с «…» в конце обрезанной.
        """
        errors = "E: обычная ошибка\n" + "".join(f"{line}\n" for line in last)

        class LongErrors(FakeClient):
            def exec_command(self, command: str, timeout: float = 0):
                stdin, stdout, stderr = super().exec_command(command, timeout)
                if "install.sh" in command:
                    stderr = FakeStream(errors)
                return stdin, stdout, stderr

        with pytest.raises(InstallError) as failure:
            install_on(sources).run("пароль", client=LongErrors(output="ставлю\n", status=1))

        text = str(failure.value)
        trouble = "Установка не удалась. "
        assert text.startswith(trouble)
        assert len(text) <= len(trouble) + len(last) * (300 + len("…") + 1), (
            f"отказ длиной {len(text)} знаков"
        )
        assert text.endswith("…")
        if len(last) == 3:
            for line in last:
                assert f"{line[:300]}…" in text
