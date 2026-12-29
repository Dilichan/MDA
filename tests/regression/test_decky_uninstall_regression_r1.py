"""Исправления финального критика 1: плагин Decky снимается руками Decky.

Каталог плагина Decky Loader отдаёт root, и деинсталлятор приложения
правами пользователя стереть его не может. Поэтому деинсталлятор зовёт
AppImage с ключом `--remove-decky-plugin`, а приложение просит Decky по его
WebSocket-API: `{"type": 0, "route": "utilities/uninstall_plugin", ...}`.

Decky здесь поддельный, но повторяет договор настоящего `_DeckySocket`:
`send_json`, `receive_json(timeout)` и `close`; молчание до истечения срока
и потеря соединения приходят как `_DeckyConnectionLostError` — ровно так их
отдаёт настоящий сокет. Типы сообщений — из `decky_loader/wsrouter.py`:
ERROR=-1, CALL=0, REPLY=1, DISCARD=2, RECEIVED_RESPONSE=3, EVENT=5. Часы
модуля подменены: предел в 15 секунд проверяется без 15 секунд ожидания.
"""

from __future__ import annotations

import inspect
import shutil
import sys
import types
from pathlib import Path

import pytest

from mediadl.services import decky_install

ERROR, CALL, REPLY, DISCARD, RECEIVED_RESPONSE, EVENT = -1, 0, 1, 2, 3, 5
LOST = object()  # Steam UI забрал у Decky единственное подключение


class _Clock:
    """`time` модуля decky_install: секунды идут, только когда их ждут."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.alarms: list[tuple[float, object]] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        due = [alarm for alarm in self.alarms if alarm[0] <= self.now]
        self.alarms = [alarm for alarm in self.alarms if alarm[0] > self.now]
        for _when, action in due:
            action()  # type: ignore[operator]

    def at(self, delay: float, action) -> None:
        self.alarms.append((self.now + delay, action))


class _Decky:
    """Decky Loader на SteamOS: root-служба с одним WebSocket-клиентом.

    ``answer`` — как он отвечает на `utilities/uninstall_plugin`:
    ``"reply"`` — снял плагин и ответил; ``"discard"`` — ответ без
    результата, каталог исчезает чуть позже; ``"error"`` — отказ;
    ``"lost-removed"``/``"lost-kept"`` — подключение забрал Steam UI
    (плагин при этом снят или нет); ``"silent"`` — не отвечает вовсе;
    ``"down"`` — не принимает подключение.
    """

    def __init__(self, plugin: Path, clock: _Clock, answer: str, *, noise=()) -> None:
        self.plugin = plugin
        self.clock = clock
        self.answer = answer
        self.noise = list(noise)
        self.connections: list[_Socket] = []

    def remove_plugin(self) -> None:
        shutil.rmtree(self.plugin, ignore_errors=True)

    def socket_class(self):
        decky = self

        class Socket(_Socket):
            owner = decky

        return Socket

    def on_call(self, connection: _Socket, call: dict) -> None:
        if call.get("route") != "utilities/uninstall_plugin" or call.get("args") != ["MDA"]:
            return
        call_id = call["id"]
        connection.inbox.extend(self.noise)
        if self.answer == "reply":
            self.remove_plugin()
            connection.inbox.append({"type": REPLY, "id": call_id, "result": None})
        elif self.answer == "discard":
            connection.inbox.append({"type": DISCARD, "id": call_id})
            self.clock.at(0.6, self.remove_plugin)
        elif self.answer == "error":
            connection.inbox.append({
                "type": ERROR,
                "id": call_id,
                "error": {"name": "Exception", "message": "Плагин MDA сейчас занят"},
            })
        elif self.answer == "lost-removed":
            self.remove_plugin()
            connection.inbox.append(LOST)
        elif self.answer == "lost-kept":
            connection.inbox.append(LOST)


class _Socket:
    """Договор настоящего `decky_install._DeckySocket`."""

    owner: _Decky

    def __init__(self, token: str, *, stop=None) -> None:
        self.token = token
        self.sent: list[dict] = []
        self.inbox: list[object] = []
        self.closed = False
        self.owner.connections.append(self)
        if self.owner.answer == "down":
            raise ConnectionRefusedError(111, "Connection refused")

    def send_json(self, value: dict) -> None:
        if self.closed:
            raise decky_install._DeckyConnectionLostError("Decky Loader закрыл подключение")
        self.sent.append(value)
        if value.get("type") == CALL:
            self.owner.on_call(self, value)

    def receive_json(self, timeout: float) -> dict:
        if self.inbox:
            item = self.inbox.pop(0)
            if item is LOST:
                raise decky_install._DeckyConnectionLostError("Decky Loader прервал подключение")
            return item  # type: ignore[return-value]
        # Настоящий сокет ждёт весь срок и отдаёт таймаут как потерю связи.
        self.owner.clock.advance(timeout)
        raise decky_install._DeckyConnectionLostError(
            "Decky Loader прервал подключение во время установки"
        )

    def close(self) -> None:
        self.closed = True


def _plugin(homebrew: Path, manifest: str | None) -> Path:
    plugin = homebrew / "plugins" / "MDA"
    (plugin / "dist").mkdir(parents=True)
    (plugin / "dist" / "index.js").write_text("// frontend\n", encoding="utf-8")
    (plugin / "main.py").write_text("# backend\n", encoding="utf-8")
    if manifest is not None:
        (plugin / "plugin.json").write_text(manifest, encoding="utf-8")
    return plugin


OURS = '{"name": "MDA", "author": "Dilichan", "flags": ["_root"]}'


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    made = _Clock()
    monkeypatch.setattr(
        decky_install, "time", types.SimpleNamespace(monotonic=made.monotonic, sleep=made.sleep)
    )
    return made


def _decky(monkeypatch, clock: _Clock, plugin: Path, answer: str, **kwargs) -> _Decky:
    decky = _Decky(plugin, clock, answer, **kwargs)
    monkeypatch.setattr(decky_install, "_DeckySocket", decky.socket_class())
    monkeypatch.setattr(decky_install, "_read_auth_token", lambda: "decky-token")
    return decky


def _the_call(decky: _Decky) -> dict:
    assert len(decky.connections) == 1, "к Decky подключаются ровно один раз"
    calls = [message for message in decky.connections[0].sent if message.get("type") == CALL]
    assert len(calls) == 1
    return calls[0]


def _acks(decky: _Decky) -> list[dict]:
    return [
        message for message in decky.connections[0].sent
        if message.get("type") == RECEIVED_RESPONSE
    ]


def test_the_fake_decky_socket_keeps_the_real_contract():
    """Защита самих проверок: заглушка сокета разошлась с настоящим — проверки описывают несуществующее."""
    for name in ("__init__", "send_json", "receive_json", "close"):
        real = inspect.signature(getattr(decky_install._DeckySocket, name))
        fake = inspect.signature(getattr(_Socket, name))
        assert [(p.name, p.kind) for p in fake.parameters.values()] == [
            (p.name, p.kind) for p in real.parameters.values()
        ], f"заглушка _DeckySocket.{name} разошлась с настоящей: {fake} против {real}"
    assert issubclass(decky_install._DeckyConnectionLostError, decky_install.DeckyInstallError)


# ------------------------------------------------- чужой и отсутствующий плагин


def test_without_the_plugin_decky_is_not_disturbed(monkeypatch, clock, tmp_path):
    """Ключевое требование: плагина нет — к Decky не подключаемся вовсе.

    Decky принимает одного WebSocket-клиента: лишнее подключение отбирает
    его у Steam UI, и меню Decky на Steam Deck на секунды перестаёт
    отвечать. Где правка: `services/decky_install.uninstall_plugin`.
    """
    homebrew = tmp_path / "homebrew"
    (homebrew / "plugins").mkdir(parents=True)
    decky = _decky(monkeypatch, clock, homebrew / "plugins" / "MDA", "reply")
    asked_token: list[str] = []
    monkeypatch.setattr(
        decky_install, "_read_auth_token", lambda: asked_token.append("token") or "t"
    )

    decky_install.uninstall_plugin(homebrew)

    assert decky.connections == [] and asked_token == []


@pytest.mark.parametrize(
    "manifest",
    [
        '{"name": "MDA", "author": "Someone Else", "flags": []}',
        '{"name": "MDA Tools", "author": "Dilichan", "flags": []}',
        '{"name": "MDA"}',
        "{not json",
        None,
    ],
    ids=["чужой автор", "чужое имя", "без автора", "битый manifest", "без manifest"],
)
def test_a_foreign_plugin_named_mda_is_left_alone(monkeypatch, clock, tmp_path, manifest):
    """Ключевое требование: удаляя MDA, чужой плагин в каталоге MDA не трогаем.

    Что видел бы человек: деинсталлятор MDA снёс бы в Decky чужой плагин,
    который случайно лежит в каталоге с тем же именем. Снимаем только
    каталог, чей manifest называет и MDA, и автора проекта. Где правка:
    `services/decky_install._our_plugin`.
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, manifest)
    decky = _decky(monkeypatch, clock, plugin, "reply")

    decky_install.uninstall_plugin(homebrew)

    assert decky.connections == [], "к Decky подключились ради чужого плагина"
    assert (plugin / "main.py").exists()


# --------------------------------------------------------------- ответы Decky


def test_decky_reply_is_acknowledged_and_the_folder_is_gone(monkeypatch, clock, tmp_path):
    """Ключевое требование: Decky ответил — подтверждаем ответ и уходим с пустым каталогом.

    Что видит человек: плагин MDA пропал из меню Decky вместе с
    приложением. Сообщение — ровно то, что ждёт `wsrouter` Decky; ответ
    подтверждается RECEIVED_RESPONSE, как это делает Steam UI. Где правка:
    `services/decky_install.uninstall_plugin`.
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, OURS)
    decky = _decky(monkeypatch, clock, plugin, "reply")

    decky_install.uninstall_plugin(homebrew)

    call = _the_call(decky)
    assert decky.connections[0].token == "decky-token"
    assert call == {
        "type": CALL,
        "route": "utilities/uninstall_plugin",
        "args": ["MDA"],
        "id": call["id"],
    }
    assert isinstance(call["id"], int) and 0 < call["id"] < 2**53
    assert _acks(decky) == [{"type": RECEIVED_RESPONSE, "id": call["id"]}]
    assert decky.connections[0].closed, "единственное подключение Decky возвращено"
    assert not plugin.exists()


def test_decky_discard_waits_until_the_folder_really_disappears(monkeypatch, clock, tmp_path):
    """Ключевое требование: ответ без результата — не итог, итог — пустой диск.

    DISCARD приходит раньше, чем Decky стёр каталог. Вернуть «готово»
    сразу значило бы, что деинсталлятор тут же увидит каталог на месте и
    скажет человеку «плагин остался». Где правка:
    `services/decky_install.uninstall_plugin`.
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, OURS)
    decky = _decky(monkeypatch, clock, plugin, "discard")

    decky_install.uninstall_plugin(homebrew)

    call = _the_call(decky)
    assert _acks(decky) == [{"type": RECEIVED_RESPONSE, "id": call["id"]}]
    assert not plugin.exists(), "вернулись раньше, чем Decky снял плагин"


def test_decky_refusal_is_told_with_decky_words(monkeypatch, clock, tmp_path):
    """Ключевое требование: отказ Decky доходит до человека его же словами.

    Что видит человек: деинсталлятор говорит, что плагин остался, а
    приложение пишет в stderr причину Decky. Где правка:
    `services/decky_install.uninstall_plugin`.
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, OURS)
    decky = _decky(monkeypatch, clock, plugin, "error")

    with pytest.raises(decky_install.DeckyInstallError, match="Плагин MDA сейчас занят"):
        decky_install.uninstall_plugin(homebrew)

    call = _the_call(decky)
    assert _acks(decky) == [{"type": RECEIVED_RESPONSE, "id": call["id"]}]
    assert decky.connections[0].closed
    assert plugin.exists()


def test_answers_to_other_calls_are_not_taken_for_ours(monkeypatch, clock, tmp_path):
    """Ключевое требование: чужие ответы и события не подтверждаем и не принимаем за итог.

    Через тот же сокет Decky рассылает события и ответы на чужие вызовы.
    Подтвердить чужой ответ — сломать Steam UI его RPC. Где правка:
    `services/decky_install.uninstall_plugin`.
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, OURS)
    noise = [
        {"type": EVENT, "event": "loader/plugin_list_changed", "args": []},
        {"type": REPLY, "id": 999, "result": "чужое"},
        {"type": ERROR, "id": 998, "error": "чужая ошибка"},
    ]
    decky = _decky(monkeypatch, clock, plugin, "reply", noise=noise)

    decky_install.uninstall_plugin(homebrew)

    call = _the_call(decky)
    assert _acks(decky) == [{"type": RECEIVED_RESPONSE, "id": call["id"]}]
    assert not plugin.exists()


# ---------------------------------------------------- связь и предел ожидания


def test_steam_ui_taking_the_socket_still_ends_by_the_disk(monkeypatch, clock, tmp_path):
    """Ключевое требование: Steam UI отобрал подключение — итог решает диск.

    Decky держит одного клиента, и Steam UI возвращает его себе через
    секунды. Плагин при этом уже снят — значит, удаление удалось. Где
    правка: `services/decky_install.uninstall_plugin`.
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, OURS)
    decky = _decky(monkeypatch, clock, plugin, "lost-removed")

    decky_install.uninstall_plugin(homebrew)

    assert decky.connections[0].closed
    assert not plugin.exists()


@pytest.mark.parametrize("answer", ["lost-kept", "silent"])
def test_plugin_still_there_after_fifteen_seconds_is_an_error(
    monkeypatch, clock, tmp_path, answer
):
    """Ключевое требование: Decky не снял плагин за 15 секунд — это ошибка, а не вечное ожидание.

    Что видит человек: деинсталлятор не висит без конца, а через 15 секунд
    говорит, что плагин остался в Decky. Где правка:
    `services/decky_install.uninstall_plugin`, `_UNINSTALL_TIMEOUT`.
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, OURS)
    _decky(monkeypatch, clock, plugin, answer)
    started = clock.now

    with pytest.raises(decky_install.DeckyInstallError, match="не удалил плагин"):
        decky_install.uninstall_plugin(homebrew)

    waited = clock.now - started
    assert 15.0 <= waited <= 15.5, f"ждали {waited:.2f} с вместо 15"
    assert plugin.exists()


def test_decky_not_running_is_a_clear_error(monkeypatch, clock, tmp_path):
    """Ключевое требование: Decky не запущен — понятный отказ, а не сырое исключение.

    Где правка: `services/decky_install.uninstall_plugin` (OSError
    подключения превращается в `DeckyInstallError`).
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, OURS)
    decky = _decky(monkeypatch, clock, plugin, "down")

    with pytest.raises(decky_install.DeckyInstallError, match="Decky Loader недоступен"):
        decky_install.uninstall_plugin(homebrew)

    assert len(decky.connections) == 1
    assert plugin.exists()


def test_decky_without_a_token_is_a_clear_error(monkeypatch, clock, tmp_path):
    """Ключевое требование: токен Decky не получен — тот же понятный отказ.

    `_read_auth_token` при выключенном Steam отвечает `DeckyInstallError`;
    он обязан дойти до деинсталлятора как есть. Где правка:
    `services/decky_install.uninstall_plugin`.
    """
    homebrew = tmp_path / "homebrew"
    plugin = _plugin(homebrew, OURS)
    decky = _decky(monkeypatch, clock, plugin, "reply")

    def no_token() -> str:
        raise decky_install.DeckyInstallError(
            "Decky Loader установлен, но сейчас не отвечает. Запустите Steam и повторите."
        )

    monkeypatch.setattr(decky_install, "_read_auth_token", no_token)

    with pytest.raises(decky_install.DeckyInstallError, match="не отвечает"):
        decky_install.uninstall_plugin(homebrew)

    assert decky.connections == []
    assert plugin.exists()


def test_default_homebrew_is_the_users_home(monkeypatch, clock, tmp_path):
    """Ключевое требование: без аргумента ищется `~/homebrew` — там его ставит Decky.

    Так зовёт `app/main.py` по ключу деинсталлятора. Где правка:
    `services/decky_install.uninstall_plugin`.
    """
    home = tmp_path / "home"
    plugin = _plugin(home / "homebrew", OURS)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    _decky(monkeypatch, clock, plugin, "reply")

    decky_install.uninstall_plugin()

    assert not plugin.exists()


# ------------------------------------------------- ключ деинсталлятора в main


_STARTED: list[str] = []


class _MustNotStart:
    """Замок одиночного запуска и Qt: по ключу деинсталлятора им не место."""

    def __init__(self, *_args, **_kwargs) -> None:
        _STARTED.append(type(self).__name__)
        raise AssertionError(
            f"по ключу --remove-decky-plugin создан {type(self).__name__}"
        )


class _Guard(_MustNotStart):
    pass


class _Application(_MustNotStart):
    pass


@pytest.fixture
def app_main(monkeypatch):
    from mediadl.app import main as module

    _STARTED.clear()
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    # main() дописывает SSL_CERT_FILE через setdefault: вернуть как было.
    monkeypatch.setenv("SSL_CERT_FILE", "")
    monkeypatch.delenv("SSL_CERT_FILE")
    monkeypatch.setattr(module, "block_foreign_injections", lambda: False)
    monkeypatch.setattr(module, "SingleInstance", _Guard)
    monkeypatch.setattr(module, "Application", _Application)
    monkeypatch.setattr(module, "bootstrap", lambda: pytest.fail("bootstrap по ключу удаления"))
    monkeypatch.setattr(module.crash_reports, "start_fault_log", lambda: False)
    return module


def test_uninstaller_flag_removes_the_plugin_without_lock_or_qt(app_main, monkeypatch):
    """Ключевое требование: `MDA.AppImage --remove-decky-plugin` снимает плагин и выходит с 0.

    Что видит человек: деинсталлятор зовёт AppImage, когда приложение уже
    закрыто; никакого окна и никакого «уже запущено». Замок одиночного
    запуска не берётся: работающая служба не должна ни мешать, ни
    уступать. Где правка: `app/main.py`.
    """
    asked: list[tuple] = []
    monkeypatch.setattr(
        decky_install, "uninstall_plugin", lambda *args: asked.append(args), raising=False
    )

    result = app_main.main(["MDA.AppImage", "--remove-decky-plugin"])

    assert _STARTED == []
    assert asked == [()], "плагин не просили снять (или искали не в ~/homebrew)"
    assert result == 0


def test_uninstaller_flag_reports_decky_failure_with_exit_code_one(
    app_main, monkeypatch, capsys
):
    """Ключевое требование: Decky не снял плагин — код 1 и причина в stderr.

    По коду деинсталлятор решает, говорить ли человеку «плагин остался в
    Decky». Где правка: `app/main.py`.
    """

    def refuse(*_args) -> None:
        raise decky_install.DeckyInstallError("Decky Loader не удалил плагин MDA")

    monkeypatch.setattr(decky_install, "uninstall_plugin", refuse, raising=False)

    result = app_main.main(["MDA.AppImage", "--remove-decky-plugin"])

    assert _STARTED == []
    assert result == 1
    assert "Decky Loader не удалил плагин MDA" in capsys.readouterr().err
