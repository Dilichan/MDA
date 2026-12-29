"""Выбор устройства вывода звука.

По умолчанию звук идёт туда же, куда системный, — при смене устройства в
Windows он уходит следом. Выбранное пользователем устройство хранится и
переживает перезапуск приложения и падение процесса плеера.
"""

from __future__ import annotations

import inspect

from mediadl.config.settings import AppSettings
from mediadl.watch import player_ipc as ipc


class TestTheSetting:
    def test_system_default_out_of_the_box(self):
        """Пусто — значит «как в системе»: своего мнения у нас нет."""
        assert AppSettings().watch.audio_device == ""

    def test_choice_survives_restart(self, tmp_path):
        path = tmp_path / "settings.json"
        settings = AppSettings()
        settings.watch.audio_device = "wasapi/{0.0.0.00000000}.{abc}"
        settings.save(path)

        assert AppSettings.load(path).watch.audio_device == settings.watch.audio_device


class TestTalkingToThePlayer:
    def test_linux_uses_pulse_without_touching_pipewire(self, monkeypatch):
        from mediadl.watch import player

        assert player._output_options("linux")["ao"] == "pulse,alsa"
        assert "ao" not in player._output_options("win32")

        class Handle:
            alive = True

            def text(self, _name):
                raise AssertionError("Linux не должен опрашивать опасный audio-device-list")

        instance = player.MpvPlayer.__new__(player.MpvPlayer)
        instance._mpv = Handle()
        monkeypatch.setattr(player.sys, "platform", "linux")

        assert instance.audio_devices() == []

    def test_protocol_knows_the_commands(self):
        assert ipc.AUDIO_DEVICE in ipc.COMMANDS
        assert ipc.LIST_AUDIO in ipc.COMMANDS
        assert ipc.AUDIO_LIST in ipc.REPLIES

    def test_choice_is_restored_after_the_player_crashes(self):
        """Ключевое требование: звук возвращается туда же, куда шёл.

        Процесс плеера падает — ради этого он и вынесен отдельно. Новый
        процесс поднимается с чистыми настройками mpv, и без явной подачи
        звук ушёл бы в системное устройство посреди просмотра.
        """
        from mediadl.watch import player_proxy

        source = inspect.getsource(player_proxy.PlayerProcess)
        restore = source[source.index("def _restore_state"):] if "_restore_state" in source \
            else source

        assert "ipc.AUDIO_DEVICE, device=self._audio_device" in restore

    def test_garbage_from_the_process_does_not_reach_the_list(self):
        """Список приходит из дочернего процесса — разбираем как чужой ввод."""
        from mediadl.watch import player_ipc as ipc

        cleaned = ipc.clean_audio_devices([
            {"name": "auto", "description": "Автовыбор"},
            {"name": "", "description": "без имени"},
            "не словарь",
            {"description": "тоже без имени"},
        ])

        assert cleaned == [{"name": "auto", "description": "Автовыбор"}]

    def test_not_a_list_is_not_a_crash(self):
        from mediadl.watch import player_ipc as ipc

        assert ipc.clean_audio_devices(None) == []
        assert ipc.clean_audio_devices("устройства") == []


class TestWhatTheUserSees:
    def test_system_option_comes_first(self, tmp_path, qtbot):
        """Первым в списке — «Как в системе», и выбран он по умолчанию."""
        control = _controller(tmp_path)

        devices = control.audioDevices

        assert devices[0]["name"] == ""
        assert devices[0]["description"] == "Как в системе"
        assert control.audioDevice == ""

    def test_unplugged_device_stays_in_the_list(self, tmp_path, qtbot):
        """Наушники выключили — выбор нельзя молча забыть.

        Иначе звук ушёл бы в колонки, а пользователь увидел бы в списке
        «Как в системе» и решил, что настройка не сохранилась.
        """
        control = _controller(tmp_path)
        control.setAudioDevice("wasapi/наушники")

        names = [item["name"] for item in control.audioDevices]

        assert "wasapi/наушники" in names
        assert any("недоступно" in item["description"]
                   for item in control.audioDevices if item["name"] == "wasapi/наушники")

    def test_choosing_writes_the_setting(self, tmp_path, qtbot):
        control = _controller(tmp_path)

        control.setAudioDevice("wasapi/колонки")

        assert control._settings.watch.audio_device == "wasapi/колонки"
        assert control.audioDevice == "wasapi/колонки"

    def test_returning_to_system_clears_the_choice(self, tmp_path, qtbot):
        control = _controller(tmp_path)
        control.setAudioDevice("wasapi/колонки")

        control.setAudioDevice("")

        assert control._settings.watch.audio_device == ""


def _controller(tmp_path):
    """Контроллер просмотра с настройками во временном каталоге."""
    from types import SimpleNamespace

    from mediadl.ui.controllers.playback_controller import PlaybackController

    settings = AppSettings()
    settings.save(tmp_path / "settings.json")
    boot = SimpleNamespace(settings=settings, ffmpeg_path=None, ffprobe_path=None,
                           database=None, data_dir=tmp_path)
    control = PlaybackController(settings, None, boot)
    control._settings = settings
    return control
