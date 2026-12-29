"""Решения, которые разметка принимала сама, теперь принимают контроллеры и модели."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "mediadl"


def text(rel: str) -> str:
    return (SOURCE / rel).read_text(encoding="utf-8")


class TestHotkeysHaveOneTable:
    def test_the_controller_reads_fields_from_the_table(self):
        """Ключевое требование: новая клавиша — одна строка в defaults, не три словаря."""
        from mediadl.config.defaults import HOTKEY_ACTIONS, hotkey_fields

        assert all(len(row) == 4 for row in HOTKEY_ACTIONS)
        assert hotkey_fields()["toggle"] == "hotkey_play_pause"
        controller = text("ui/controllers/playback_controller.py")
        assert "watch.hotkey_play_pause" not in controller
        assert "hotkey_fields()" in controller
        assert "short.format(step=step)" in controller

    def test_the_short_captions_are_not_a_second_copy_anymore(self):
        conventions = (ROOT / "scripts" / "check_conventions.py").read_text(encoding="utf-8")
        assert '"Сквозные клики"' not in conventions


class TestHistoryRowsCarryDecisions:
    def test_the_icon_is_decided_by_the_mode_not_the_label(self):
        page = text("ui/qml/pages/HistoryPage.qml")
        assert 'indexOf("удио")' not in page
        assert "recordCard.isAudio" in page
        assert 'recordCard.status === "' not in page
        assert '!== "—"' not in page

    def test_totals_are_counted_once_per_refresh(self, database, settings, qtbot):
        from mediadl.ui.controllers.history_controller import HistoryController

        statements, replies = [], []
        database._require().set_trace_callback(statements.append)
        controller = HistoryController(settings)
        controller.statsChanged.connect(lambda: replies.append(True))
        try:
            qtbot.waitUntil(lambda: len(replies) == 1, timeout=3000)
            def totals():
                return sum(sql.upper().startswith("SELECT COUNT(*)") for sql in statements)
            assert totals() == 1
            before = list(statements)
            for _read in range(20):
                assert controller.totalCount == 0 and controller.totalSizeText == "—"
            assert statements == before, "reading cached totals performed another SQL query"
            controller.refresh()
            qtbot.waitUntil(lambda: len(replies) == 2, timeout=3000)
            assert totals() == 2
        finally:
            controller.shutdown()
            assert controller._reads._pool.waitForDone(3000)
            database._require().set_trace_callback(None)


class TestErrorDialogAsksTheCatalog:
    def test_needs_cookies_comes_from_the_error(self):
        """Ключевое требование: кнопка «cookies» появляется у всех отказов с такой подсказкой."""
        from mediadl.downloader.exceptions import COOKIE_CODES, DownloadError, ErrorCode

        assert ErrorCode.COOKIES_UNREADABLE in COOKIE_CODES
        assert DownloadError(ErrorCode.AUTH_REQUIRED).to_dict()["needsCookies"] is True
        assert DownloadError(ErrorCode.NO_SPACE).to_dict()["needsCookies"] is False
        dialog = text("ui/qml/dialogs/ErrorDialog.qml")
        assert 'root.code === "auth_required"' not in dialog
        assert "visible: root.needsCookies" in dialog


class TestWordsAndFiltersLiveInPython:
    def test_startup_warnings_are_filtered_by_identity(self):
        from types import SimpleNamespace

        from mediadl.app.bootstrap import NO_FFMPEG_WARNING
        from mediadl.ui.controllers.app_controller import AppController

        shown = AppController.startupWarnings.fget(  # type: ignore[attr-defined]
            SimpleNamespace(_boot=SimpleNamespace(warnings=[NO_FFMPEG_WARNING, "Другое"]))
        )

        assert shown == ["Другое"]
        assert 'indexOf("FFmpeg")' not in text("ui/qml/Main.qml")

    def test_untitled_is_decided_by_the_models(self):
        from mediadl.core.models import NO_TITLE
        from mediadl.watch.playlist import PlaylistItem

        row = PlaylistItem(id="a", kind="file", source="", title="").payload()

        assert row["title"] == NO_TITLE
        assert "isLink" in row
        for rel in ("ui/qml/components/TaskCard.qml", "ui/qml/components/PlaylistRow.qml"):
            assert NO_TITLE not in text(rel), rel

    def test_the_copied_notice_comes_from_the_clipboard(self):
        assert "Скопировано" not in text("ui/qml/pages/QueuePage.qml")
        assert "function onCopied" in text("ui/qml/Main.qml")
        assert "self.copied.emit(COPIED_TEXT)" in text("services/clipboard.py")

    def test_no_server_words_point_to_the_servers_page(self):
        from mediadl.ui.controllers.watch_controller import NO_SERVER_WORDS

        assert "«Серверы»" in NO_SERVER_WORDS
        page = text("ui/qml/pages/WatchPage.qml")
        assert "«Настройки»" not in page
        # Слова видны только в одном взаимоисключающем состоянии. Пока
        # они стояли ещё и под формой входа, пользователь одновременно
        # видел «войдите по коду» и «сначала добавьте сервер».
        assert page.count("watchController.noServerWords") == 1

    def test_version_line_and_plural_come_from_python(self):
        assert 'appController.buildNumber === "dev"' not in text("ui/qml/Main.qml")
        assert "mod100" not in text("ui/qml/dialogs/PlaylistDialog.qml")
        assert "def itemsWord" in text("ui/controllers/link_controller.py")

    def test_bitrate_unit_is_converted_once(self):
        from mediadl.media.ffprobe_service import StreamInfo

        assert StreamInfo(kind="audio", codec="aac", bitrate=128_000).bitrate_kbps == 128
        assert "// 1000" not in text("media/converter.py")
        assert "/ 1000" not in text("ui/controllers/converter_controller.py").replace("// 1000} кГц", "")


class TestRolesInsteadOfLiterals:
    def test_status_decisions_come_with_the_row(self):
        """Ключевое требование: разметка не сравнивает статус со словами."""
        from mediadl.core.models import DownloadTask, TaskStatus
        from mediadl.queue.task import task_to_view

        row = task_to_view(DownloadTask(url="https://example.test/v", status=TaskStatus.RUNNING))

        assert row["isActive"] and row["showsProgress"] and not row["isFailed"]
        assert row["speedText"] == "" and row["etaText"] == ""
        card = text("ui/qml/components/TaskCard.qml")
        assert 'status === "running"' not in card
        assert '!== "—"' not in card
        assert "task.showsProgress" in card

    def test_member_tone_and_item_kind_are_decided_by_the_controller(self):
        page = text("ui/qml/pages/WatchPage.qml")
        assert 'modelData.download === "' not in page
        assert 'modelData.kind !== "personal"' not in page
        assert "statusTone" in text("ui/controllers/watch_controller.py")
        assert 'modelData.kind === "link"' not in text("ui/qml/pages/PlayerPage.qml")

    def test_no_dash_is_compared_in_markup(self):
        for rel in ("ui/qml/pages/QueuePage.qml", "ui/qml/pages/HomePage.qml"):
            assert '"—"' not in text(rel), rel

    def test_ssh_defaults_come_from_vps_install(self):
        from mediadl.services.vps_install import DEFAULT_SSH_PORT, DEFAULT_SSH_USER, Target

        assert Target("h").user == DEFAULT_SSH_USER and Target("h").port == DEFAULT_SSH_PORT
        for name in ("InstallServerDialog", "RemoveServerDialog", "ServerSettingsDialog"):
            dialog = text(f"ui/qml/dialogs/{name}.qml")
            assert '"root"' not in dialog, name
            assert ", 22" not in dialog, name
            assert "root.installer.defaultSshPort" in dialog, name

    def test_home_reads_the_current_option_from_the_controller(self):
        home = text("ui/qml/pages/HomePage.qml")
        assert 'formatModel.indexOf("key"' not in home
        assert "linkController.qualityDetail" in home

    def test_stands_borrow_app_rules(self):
        leaks = (ROOT / "checks" / "leaks.py").read_text(encoding="utf-8")
        assert "rglob" not in leaks
        assert "cleanup.directory_size(" in leaks
        uninstall = (ROOT / "checks" / "uninstall.py").read_text(encoding="utf-8")
        assert '"/KEEPDATA"' not in uninstall and '"/AFTERPID=' not in uninstall

    def test_icon_font_is_picked_by_the_theme(self):
        icons = text("ui/qml/themes/Icons.qml")
        assert "Theme.pick(" in icons
        assert "Qt.fontFamilies();" not in icons


class TestModelsAnnounceEveryRoleTheRowsCarry:
    """Роль, которой нет в списке модели, для разметки не существует.

    Стенд «обезьяна» поймал это первым: делегат истории требовал
    isCompleted, а модель такой роли не объявляла — строки не строились.
    """

    def test_queue_rows_fit_the_queue_model(self):
        from mediadl.core.models import DownloadTask
        from mediadl.queue.task import task_to_view
        from mediadl.ui.models.list_models import QueueListModel

        row = task_to_view(DownloadTask(url="https://example.test/v"))

        assert set(row) <= set(QueueListModel.ROLES), set(row) - set(QueueListModel.ROLES)

    def test_history_rows_fit_the_history_model(self):
        from types import SimpleNamespace

        from mediadl.ui.controllers.history_controller import HistoryController
        from mediadl.ui.models.list_models import HistoryListModel

        record = SimpleNamespace(
            id=1, title="", author="", platform="", media_type="audio_only",
            selected_format="", resolution="", file_path="", file_size=0, duration=0.0,
            status="completed", created_at="", thumbnail_path="", source_url="", error="",
            file_exists=False,
        )
        row = HistoryController._to_view(record)

        assert set(row) <= set(HistoryListModel.ROLES), set(row) - set(HistoryListModel.ROLES)


class TestOneSshFormForThreeDialogs:
    def test_the_dialogs_share_the_form(self):
        """Ключевое требование: адрес, пользователь и пароль написаны один раз."""
        assert (SOURCE / "ui/qml/components/SshCredentialsForm.qml").is_file()
        for name in ("InstallServerDialog", "RemoveServerDialog", "ServerSettingsDialog"):
            dialog = text(f"ui/qml/dialogs/{name}.qml")
            assert "SshCredentialsForm {" in dialog, name
            assert 'text: "Пользователь"' not in dialog, name
            assert "id: secret\n" not in dialog, name
            assert "credentials.passwordField" in dialog, name
