"""Одиночный запуск: второй экземпляр показывает окно первого и уходит.

Два процесса с одним каталогом данных портили друг другу файлы: второй на
старте убирал временные копии первого — вместе с фильмом, который тот
смотрел, — и оба на выходе писали настройки поверх чужих.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.app.single_instance import SingleInstance


@pytest.fixture(autouse=True)
def application():
    QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def own_data_dir(tmp_path, monkeypatch):
    """Свой каталог данных: имя замка считается от него."""
    from mediadl.app import single_instance

    monkeypatch.setattr(single_instance.paths, "app_data_dir", lambda: tmp_path)
    return tmp_path


class TestTheLock:
    def test_second_instance_does_not_get_the_lock(self, own_data_dir):
        first = SingleInstance()
        assert first.acquire()

        second = SingleInstance()
        try:
            assert not second.acquire(), "второй экземпляр занял замок"
        finally:
            first.release()

    def test_lock_is_free_again_after_release(self, own_data_dir):
        """Закрытое приложение не должно мешать следующему запуску."""
        first = SingleInstance()
        assert first.acquire()
        first.release()

        second = SingleInstance()
        try:
            assert second.acquire()
        finally:
            second.release()

    def test_separate_data_dirs_do_not_block_each_other(self, tmp_path, monkeypatch):
        """Портативная версия рядом с установленной ничего с ней не делит."""
        from mediadl.app import single_instance

        monkeypatch.setattr(
            single_instance.paths, "app_data_dir", lambda: tmp_path / "установленная"
        )
        installed = SingleInstance()
        assert installed.acquire()

        monkeypatch.setattr(
            single_instance.paths, "app_data_dir", lambda: tmp_path / "портативная"
        )
        portable = SingleInstance()
        try:
            assert portable.acquire(), "разные каталоги данных не должны делить замок"
        finally:
            installed.release()
            portable.release()

    def test_second_instance_asks_the_first_to_show_its_window(self, own_data_dir):
        """Ключевое требование: повторный запуск возвращает окно, а не второй процесс."""
        first = SingleInstance()
        assert first.acquire()
        asked: list[int] = []
        first.activated.connect(lambda: asked.append(1))

        try:
            second = SingleInstance()
            assert not second.acquire()
            assert second.wake_running_instance()

            # Просьба приходит через цикл событий сокета.
            application = QCoreApplication.instance()
            for _ in range(50):
                if asked:
                    break
                application.processEvents()

            assert asked == [1]
        finally:
            first.release()


class TestTheFirstInstanceActuallyShowsUp:
    """Просьба дошла — окно обязано появиться.

    Раньше проверялось всё до этого места: замок занят, просьба доставлена,
    сигнал получен. А сам показ падал с ValueError прямо в обработчике:
    ``QMetaObject.invokeMethod`` в PySide 6.9 не подбирает перегрузку, если
    имя метода передано как ``bytes``. Пользователь запускал приложение с
    ярлыка второй раз, не видел ничего и уходил в диспетчер задач.
    """

    @staticmethod
    def _window_with_method():
        from PySide6.QtCore import QObject, Slot

        class Window(QObject):
            def __init__(self):
                super().__init__()
                self.calls = 0

            @Slot()
            def restoreFromTray(self):
                self.calls += 1

        return Window()

    def test_second_launch_brings_the_window_back(self):
        from mediadl.app.application import Application

        window = self._window_with_method()
        application = Application()
        application._window = window   # обычно его ставит load_qml

        application.show_window()

        assert window.calls == 1

    def test_window_without_the_function_is_shown_anyway(self):
        """Запасной путь: «ничего не произошло» — худший из ответов."""
        from PySide6.QtCore import QObject

        from mediadl.app.application import Application

        window = QObject()
        application = Application()
        application._window = window

        application.show_window()

        assert window.property("visible") is True

    def test_the_called_name_exists_in_qml(self):
        """Имя ищется в метаобъекте: опечатка молча превратится в отказ."""
        import re

        source = Path("src/mediadl/app/application.py").read_text(encoding="utf-8")
        called = re.search(r'getattr\(self\._window, "(\w+)"', source)
        assert called, "показ окна больше не зовёт функцию QML по имени"

        window_qml = Path("src/mediadl/ui/qml/Main.qml").read_text(encoding="utf-8")
        assert f"function {called.group(1)}(" in window_qml


class TestCleanupsKnowTheirOwn:
    """Уборка при старте идёт раньше интерфейса, и цена ошибки — чужой фильм."""

    def test_watch_copies_of_a_foreign_process_are_swept(self, tmp_path, monkeypatch):
        from mediadl.watch import local_copy

        root = tmp_path / "просмотр"
        root.mkdir()
        monkeypatch.setattr(local_copy, "copies_root", lambda: root)
        mine = local_copy.new_copy_dir()
        mine.mkdir()
        (mine / "Фильм.mp4").write_bytes(b"video")
        foreign = root / "999999-ddddeeeeffff"
        foreign.mkdir()

        removed = local_copy.sweep_orphans()

        assert removed == 1
        assert mine.exists(), "уборка стёрла копию своего же процесса"
        assert not foreign.exists()

    def test_upload_preparations_of_a_foreign_process_are_swept(self, tmp_path, monkeypatch):
        from mediadl.services import cleanup
        from mediadl.watch import personal_video

        monkeypatch.setattr(personal_video.paths, "temp_root", lambda: tmp_path)
        prefix = personal_video.UPLOAD_DIR_PREFIX
        mine = tmp_path / cleanup.own_name(prefix)
        mine.mkdir()
        foreign = tmp_path / f"{prefix}999999-bbbb"
        foreign.mkdir()

        removed = personal_video.sweep_upload_leftovers()

        assert removed == 1
        assert mine.exists()
        assert not foreign.exists()


def test_settings_temp_file_is_named_per_process(tmp_path):
    """Общий settings.tmp позволял опубликовать наполовину записанный файл."""
    from mediadl.config.settings import AppSettings

    target = tmp_path / "settings.json"
    AppSettings().save(target)

    assert target.exists()
    assert not list(tmp_path.glob("*.tmp")), "временный файл настроек не убран"
    assert str(os.getpid()) not in "".join(p.name for p in tmp_path.iterdir())


def test_broken_section_does_not_wipe_the_rest(tmp_path):
    """Ключевое требование: одно испорченное поле не стирает весь файл.

    Пользователь терял папку загрузок, прокси, оформление и подключённые
    cookies из-за числа, которое перестало проходить проверку.
    """
    import json

    from mediadl.config.settings import AppSettings, take_load_notes

    target = tmp_path / "settings.json"
    good = AppSettings()
    good.general.download_directory = str(tmp_path / "Мои видео")
    good.save(target)

    raw = json.loads(target.read_text(encoding="utf-8"))
    raw["download"] = {"speed_limit_kib": "совсем не число"}
    target.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    take_load_notes()
    restored = AppSettings.load(target)

    assert restored.general.download_directory == str(tmp_path / "Мои видео")
    assert restored.download.speed_limit_kib == AppSettings().download.speed_limit_kib
    notes = take_load_notes()
    assert any("download" in note for note in notes), notes


def test_load_notes_reach_the_log_after_it_is_configured():
    """Сообщение о сбросе настроек терялось: журнал настраивается позже."""
    source = Path("src/mediadl/app/bootstrap.py").read_text(encoding="utf-8")

    assert "take_load_notes()" in source
    assert source.index("setup_logging(") < source.index("take_load_notes()")
