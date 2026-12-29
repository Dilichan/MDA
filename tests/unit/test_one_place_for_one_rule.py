"""Одно правило живёт в одном месте.

Просьба хозяина проекта дословно: «чинишь или вводишь одно — оно ломает
другое; нет централизованных классов, функций или файлов, которые
объединили бы, и изменения в них сразу меняло бы и не ломало всё».

Здесь закреплены места, куда сведено то, что раньше жило в двух-трёх
копиях. Проверка не про красоту: каждая пара копий в этом списке уже
расходилась и стоила вечера людям.

Что именно ловится — не сам повтор (его ловит `check_conventions.py` по
телам функций), а возвращение второй копии туда, откуда её убрали.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
QML = ROOT / "src/mediadl/ui/qml"
SRC = ROOT / "src/mediadl"


def text(relative: str) -> str:
    return (SRC / relative).read_text(encoding="utf-8")


def markup(relative: str) -> str:
    return (QML / relative).read_text(encoding="utf-8")


class TestWordsAboutTheRoom:
    """Слова о том, что происходит с роликом и с людьми, — у контроллера.

    Разметка собирала их сама: у строки очереди ролик «готовится», у
    подписи участника тот же ролик «загружается», а «скачивает»
    доставалось каждому, кто ещё не начал.
    """

    def test_the_page_does_not_build_them(self):
        page = markup("pages/WatchPage.qml")

        assert "modelData.statusText" in page
        assert "modelData.detailText" in page
        assert '"ждёт очереди"' not in page, "словарь состояний вернулся в разметку"
        assert '"скачивает' not in page

    def test_the_controller_keeps_both_dictionaries_together(self):
        """Подписи две — про ролик и про человека, — но лежат рядом."""
        controller = text("ui/controllers/watch_controller.py")

        assert "_ITEM_WORDS" in controller
        assert "_MEMBER_WORDS" in controller
        assert "_STATES_WITH_SHARE" in controller


class TestTheTitleOfARefusalIsOneString:
    """Заголовок отказа выбирает совет человеку — и живёт в одном месте.

    Клиент комнаты пишет заголовок, контроллер по нему решает, что делать:
    «Версия сервера» — совет про переустановку, «Нет связи с сервером» —
    вопрос самой машине. Пока сравнение шло по строке, набранной в двух
    файлах, любая правка слов молча отключала ветку: контроллер перестаёт
    узнавать отказ, а ошибки нет ни одной.
    """

    def test_the_controller_compares_by_the_constant(self):
        controller = text("ui/controllers/watch_controller.py")

        assert "room_client.FAILED_VERSION" in controller
        assert "room_client.FAILED_NO_CONNECTION" in controller
        assert '"Версия сервера"' not in controller, "заголовок снова набран строкой"
        assert '"Нет связи с сервером"' not in controller

    def test_the_client_writes_them_from_the_same_place(self):
        client = text("watch/room_client.py")

        assert client.count('"Версия сервера"') == 1, "заголовок объявлен не один раз"
        assert client.count('"Нет связи с сервером"') == 1


class TestWordsAboutTheServerInTheList:
    """Что с сервером в списке — решает контроллер, разметка показывает.

    Сервер комнат стоит на чужом VPS, и снести его могут мимо приложения.
    Молчащую машину ждут, а снятый сервер ставят заново — это разные
    советы, и выбирает их приговор, а не разметка по числу людей.
    """

    def test_the_page_shows_a_ready_line(self):
        page = markup("pages/ServersPage.qml")

        assert "modelData.stateText" in page
        assert "сейчас на сервере" not in page, "строка снова собирается в разметке"
        assert "не отвечает" not in page, "слова о сервере вернулись в разметку"

    def test_the_controller_keeps_the_words(self):
        controller = text("ui/controllers/watch_controller.py")

        assert "_SERVER_WORDS" in controller
        assert "поставьте заново или уберите из списка" in controller

    def test_room_quota_is_rendered_in_the_room_and_on_the_server_card(self):
        """Оба экрана получают одну модель квоты, а не считают её в QML."""
        room = markup("pages/WatchPage.qml")
        servers = markup("pages/ServersPage.qml")
        usage = markup("components/StorageUsage.qml")

        assert "watchController.serverStorage" in room
        assert "StorageUsage" in room
        assert "modelData.storage" in servers
        assert "StorageUsage" in servers
        assert "свободно" not in room, "числа про место собираются в разметке"
        assert "def _storage_of" in text("ui/controllers/watch_controller.py")
        assert "storage.totalText" in usage
        assert "storage.summary" not in usage
        assert "Место комнаты" not in usage


class TestOneAnswerAboutTheClip:
    """«Есть что качать» — один вопрос и одна функция.

    Он же решает, кого ждать, что написано у участника и как называется
    кнопка старта. Раньше это были три разных выражения.
    """

    def test_nobody_asks_the_session_directly(self):
        """Вопрос задаётся ровно в одном месте — в самой функции."""
        controller = text("ui/controllers/watch_controller.py")

        assert controller.count("self._session.source_url") == 1, (
            "кто-то снова спрашивает сеанс напрямую, минуя _clip_ready()"
        )
        assert "def _clip_ready" in controller


class TestOneAnswerAboutALink:
    """Негодная ссылка объясняется одними словами во всех трёх местах."""

    def test_the_message_lives_once(self):
        shared = text("ui/controllers/playback_controller.py")

        assert "BAD_LINK = " in shared
        for module in ("ui/controllers/player_controller.py",
                       "ui/controllers/watch_controller.py"):
            assert "http:// или https://" not in text(module), module
            assert "_clean_link(" in text(module), module


class TestOneAnswerAboutTheMissingPlayer:
    """«Проигрывателя нет» — одни слова у библиотеки, контроллера и страницы."""

    def test_the_sentence_lives_in_components(self):
        assert "NO_PLAYER = (" in text("services/components.py")

    def test_nobody_repeats_it(self):
        for place in ("watch/player.py", "ui/controllers/playback_controller.py"):
            assert "libmpv входит в установщик" not in text(place).replace(
                'NO_PLAYER = (\n    "Проигрыватель не найден. Переустановите приложение — "\n'
                '    "libmpv входит в установщик."\n)', ""
            ), place
        assert "libmpv входит" not in markup("pages/WatchPage.qml")


class TestOneMemoryOfWhereThePlayerIs:
    """Место после перемотки помнит один — сам проигрыватель.

    Сеанс держал своё «намерение» со своим сроком годности, пока плеер не
    догонит. Тот же вопрос решает процесс проигрывателя: место после
    команды — заказанное, а доклад, отставший от команды, его не
    переписывает. Два механизма с разными сроками — это и есть «починил
    одно, сломалось другое».
    """

    def test_the_session_keeps_no_intent_of_its_own(self):
        session = text("watch/session.py")

        assert "_intent" not in session, "сеанс снова помнит своё намерение"
        assert "INTENT_TTL" not in session

    def test_the_player_remembers_it_instead(self):
        proxy = text("watch/player_proxy.py")

        assert "self._position = protocol.clean_position(position)" in proxy
        assert "COMMAND_NUMBER" in proxy


class TestWordsAboutAFinishedTask:
    """Как называется вид записи — знает модель, а не разметка.

    Списки отбора в истории были написаны заново: у одной и той же
    записи в отборе стояло «Отдельные дорожки», а в самой строке —
    «Видео и аудио отдельными файлами».
    """

    def test_the_page_asks_the_controller(self):
        page = markup("pages/HistoryPage.qml")

        assert "historyController.mediaTypeFilters" in page
        assert "historyController.statusFilters" in page
        assert '"Отдельные дорожки"' not in page
        assert 'label: "Завершено"' not in page

    def test_the_filters_come_from_the_model(self, settings):
        """Ключевое требование: подпись в отборе — та же, что у записи."""
        from PySide6.QtCore import QCoreApplication

        from mediadl.core.models import DownloadMode, TaskStatus
        from mediadl.ui.controllers.history_controller import HistoryController

        QCoreApplication.instance() or QCoreApplication([])
        controller = HistoryController(settings)

        kinds = {row["value"]: row["label"] for row in controller.mediaTypeFilters}
        states = {row["value"]: row["label"] for row in controller.statusFilters}

        for mode in DownloadMode:
            assert kinds[mode.value] == mode.label, mode.value
        for status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            assert states[status.value] == status.label, status.value


class TestWordsAboutFfmpeg:
    """«Операция отменена» и «Файл не найден» — по одному разу на проект.

    Их было одиннадцать копий на два файла: склейку и преобразование.
    """

    def test_the_two_answers_live_in_the_service(self):
        service = text("media/ffmpeg_service.py")

        assert "CANCELLED = " in service
        assert "def missing_file(" in service

    def test_nobody_writes_them_again(self):
        for module in ("media/converter.py",):
            body = text(module)
            assert '"Операция отменена"' not in body, module
            assert "Файл не найден:" not in body, module


class TestWordsAboutPreparing:
    """«Подготовка видео на этом компьютере» — одна строка на полосу и доклад."""

    def test_it_lives_where_the_work_happens(self):
        assert 'PREPARING_STAGE = "Подготовка видео' in text("watch/personal_video.py")

    def test_the_queue_takes_it_from_there(self):
        queue = text("watch/upload_queue.py")

        assert "PREPARING_STAGE" in queue
        assert '"Подготовка видео' not in queue


class TestWordsAboutWaitingForTheServer:
    """Почему готовый ролик ждёт отправки, решает сервер — словом из ``ITEM_WAITS``.

    Пока слова были одни на всё, человек читал «ждёт места на сервере»
    рядом с десятью свободными гигабайтами на полосе комнаты: ролик ждал
    не места, а конца текущего — в комнате лежали два ролика. Причина
    приходит от сервера, слова к ней — у владельца в ``upload_queue``, у
    всех остальных в ``watch_controller``.
    """

    def test_every_reason_has_words_for_the_owner(self):
        from mediadl.watch import protocol, upload_queue

        assert set(upload_queue.WAIT_STAGES) == set(protocol.ITEM_WAITS)
        assert len(set(upload_queue.WAIT_STAGES.values())) == len(protocol.ITEM_WAITS)

    def test_every_reason_has_words_for_the_room(self):
        from mediadl.ui.controllers import watch_controller
        from mediadl.watch import protocol

        for words in (watch_controller._ITEM_WORDS, watch_controller._MEMBER_WORDS):
            said = [words[reason] for reason in protocol.ITEM_WAITS]
            assert len(set(said)) == len(said), said

    def test_the_words_live_where_the_waiting_happens(self):
        queue = text("watch/upload_queue.py")

        assert 'NO_SPACE_STAGE = "Ждём места на сервере"' in queue
        assert queue.count('"Ждём места на сервере"') == 1

    def test_the_reason_is_the_servers_not_a_guess(self):
        """Не влез готовый файл — показывается причина из ответа сервера."""
        queue = text("watch/upload_queue.py")
        block = queue[queue.index("# Файл уже готов"):][:700]

        assert "self._on_must_wait(waits)" in block
        assert "_on_must_wait(protocol.ITEM_NO_SPACE)" not in block

    def test_a_full_server_is_not_a_failure(self):
        """Ноль от сервера — очередь, а не потеря файла."""
        queue = text("watch/upload_queue.py")
        block = queue[queue.index('if self._phase == "ceiling":'):][:700]

        assert "_on_must_wait(protocol.ITEM_NO_SPACE)" in block
        assert "не принимает личные видео" not in queue


class TestWordsAboutAudioFormats:
    """Подписи форматов звука — один список на загрузку и конвертер.

    Порядок у них свой: в конвертере первым идёт то, ради чего туда
    приходят. А подписи общие — иначе «OGG (Vorbis)» на одной странице и
    «OGG» на другой.
    """

    def test_the_converter_takes_labels_from_defaults(self):
        from mediadl.config.defaults import AUDIO_FORMATS
        from mediadl.ui.controllers.converter_controller import FORMAT_OPTIONS

        known = dict(AUDIO_FORMATS)
        for value, label in FORMAT_OPTIONS:
            assert known[value] == label, value

    def test_the_converter_offers_no_original(self):
        """Конвертер всегда перекодирует: «как есть» там ничего не значит."""
        from mediadl.ui.controllers.converter_controller import FORMAT_OPTIONS

        assert "original" not in dict(FORMAT_OPTIONS)


class TestWordsAboutADuplicateLink:
    """Почему ссылка отвергнута, объясняет тот, кто это решил.

    Случая два: та же ссылка с теми же параметрами и та же с другими.
    Разбирается в них `DuplicateMatch`, а окно держало свою фразу — одну
    на оба случая.
    """

    def test_the_dialog_shows_what_it_was_told(self):
        dialog = markup("dialogs/DuplicateDialog.qml")

        assert "property string reason" in dialog
        assert "text: root.reason" in dialog
        assert "уже находится в очереди" not in dialog

    def test_the_words_travel_with_the_signal(self):
        """Объяснение едет вместе с задачей, а не пишется на месте."""
        from mediadl.queue.manager import QueueManager
        from mediadl.ui.controllers.queue_controller import QueueController

        for owner, name in (
            (QueueManager, "duplicateFound"),
            (QueueController, "duplicateDetected"),
        ):
            meta = owner.staticMetaObject
            signatures = {
                meta.method(index).methodSignature().data().decode()
                for index in range(meta.methodCount())
            }
            assert f"{name}(QString,QString,QString)" in signatures, (
                f"{name} снова несёт меньше, чем нужно: {sorted(signatures)}"
            )

    def test_both_cases_have_their_own_words(self):
        """Ключевое требование: у двух случаев разные объяснения."""
        from mediadl.queue.deduplication import DuplicateMatch

        same = DuplicateMatch(task_id="a", title="Ролик", same_options=True)
        other = DuplicateMatch(task_id="a", title="Ролик", same_options=False)

        assert same.message != other.message
        assert "другими параметрами" in other.message


class TestEveryDownloadModeIsOffered:
    """Новый вид загрузки не должен потеряться на главной.

    Переключатель на «Загрузке» подписан коротко: «Видео», «Аудио»,
    «Дорожки отдельно» — рядом со значками и в узкой строке длинным
    подписям места нет. Это не копия слов модели, а другой текст под
    другое место, и сводить их в одно значило бы испортить обе стороны.

    Опасно тут другое: добавили вид загрузки — и забыли переключатель.
    Молча, потому что разметка перечисляет виды руками. Это и ловится.
    """

    def test_the_selector_knows_them_all(self):
        from mediadl.core.models import DownloadMode

        page = markup("pages/HomePage.qml")
        selector = page[page.index("id: modeSelector"):]
        selector = selector[:selector.index("]")]

        for mode in DownloadMode:
            assert f'value: "{mode.value}"' in selector, (
                f"вид загрузки «{mode.value}» есть в модели, но не предлагается"
            )


class TestTimeOnScreenIsWrittenOneWay:
    """Как пишется время, знает `utils/formatting`, и только он.

    Лента перемотки считала часы и минуты сама, на JavaScript. Копии
    разошлись: у ролика в 65 секунд под лентой было `1:05`, а в истории
    у той же записи `01:05`.
    """

    def test_the_bar_asks_the_controller(self):
        bar = markup("components/PlaybackBar.qml")

        assert "controller.timeText(" in bar
        assert "function formatTime" not in bar, "счёт времени вернулся в разметку"

    def test_no_markup_counts_hours_and_minutes_itself(self):
        counting = sorted(
            path.name
            for path in QML.rglob("*.qml")
            if "% 3600" in path.read_text(encoding="utf-8")
        )

        assert counting == []

    def test_the_controller_takes_the_words_from_formatting(self):
        controller = text("ui/controllers/playback_controller.py")

        assert "def timeText" in controller
        assert "format_duration(max(0.0, seconds))" in controller


class TestTheClipboardHasOneDoor:
    """К буферу обмена ходят через `services/clipboard`, и только так.

    Служба проверяет живое приложение и ловит `RuntimeError` от снесённого
    объекта. Контроллеры звали Qt напрямую и без этих проверок — а ещё
    писали «Ссылка скопирована» независимо от того, вышло ли положить.
    """

    def test_no_controller_reaches_for_qt_itself(self):
        reaching = sorted(
            path.name
            for path in (SRC / "ui/controllers").glob("*.py")
            if "QGuiApplication.clipboard" in path.read_text(encoding="utf-8")
        )

        assert reaching == []

    def test_the_words_about_copying_are_one_string(self):
        service = text("services/clipboard.py")
        history = text("ui/controllers/history_controller.py")
        queue = text("ui/controllers/queue_controller.py")

        assert 'COPIED = "Ссылка скопирована"' in service
        for controller in (history, queue):
            assert "clipboard.COPIED" in controller
            assert '"Ссылка скопирована"' not in controller

    def test_the_notice_waits_for_a_yes(self):
        """Сказать «скопировано», ничего не скопировав, — худший исход."""
        for name in ("history_controller.py", "queue_controller.py"):
            controller = text(f"ui/controllers/{name}")

            assert "if clipboard.set_text(" in controller, name


class TestTheMarkupDoesNotRepeatItself:
    """Три правила разметки, каждое из которых было написано трижды."""

    def test_only_the_main_window_looks_at_the_window_state(self):
        """«Видно ли окно» считает главное окно и кладёт в `Theme`.

        Правило про анимации («идёт, только пока её видно») чинили один
        раз. Во второй раз чинить пришлось бы в трёх местах: `Main.qml`,
        `ProgressLine` и `ToastArea` считали одно и то же по-своему.
        """
        counting = sorted(
            path.name
            for path in QML.rglob("*.qml")
            if "Window.Minimized" in path.read_text(encoding="utf-8")
        )

        assert counting == ["Main.qml"]

    def test_no_page_hunts_for_the_toast_area(self):
        """Область уведомлений даёт рама страницы, а не обход родителей.

        Обход был написан в трёх страницах слово в слово и выполнялся один
        раз при создании: странице, созданной раньше окна, доставался
        `null` — молча и навсегда.
        """
        hunting = sorted(
            path.name
            for path in QML.rglob("*.qml")
            if "!root.toasts" in path.read_text(encoding="utf-8")
        )

        assert hunting == []
        assert "Window.window.toasts" in markup("components/PageShell.qml")

    def test_the_refusal_of_a_machine_looks_the_same_in_all_three_windows(self):
        """Пароль стирается и причина пишется в журнал — в одном месте.

        Три окна установки, снятия и настройки сервера несли этот
        обработчик каждое своё, вместе с решением, как выглядит строка
        отказа.
        """
        assert "function fail(message)" in markup("components/ProgressLog.qml")

        for name in ("InstallServerDialog", "RemoveServerDialog", "ServerSettingsDialog"):
            dialog = markup(f"dialogs/{name}.qml")

            assert "secretField: credentials.passwordField" in dialog, name
            assert "function onFailed" not in dialog, name
            assert "function onLine" not in dialog, name


class TestSmallThingsDriftJustAsQuietly:
    """Мелочь, которая расходится молча и потому опаснее крупного."""

    def test_the_words_about_a_missing_sound_track_are_one_string(self):
        """Конвертер отказывается работать, экран предупреждает заранее.

        Слова были написаны дважды — и человек прочёл бы про одно и то же
        двумя разными способами, если бы поправили только одну копию.
        """
        assert 'NO_AUDIO = "В выбранном файле нет аудиодорожки"' in text("media/converter.py")

        controller = text("ui/controllers/converter_controller.py")
        assert "NO_AUDIO" in controller
        assert '"В выбранном файле нет аудиодорожки"' not in controller

    def test_the_last_resort_words_come_from_the_catalogue(self):
        """«Не удалось выполнить операцию» живёт в `_CATALOG`, и только там.

        Правило проекта: новая причина отказа — это `ErrorCode` **и**
        запись в каталоге. Запасной текст, набранный строкой мимо
        каталога, — та же вторая копия, только незаметная.
        """
        controller = text("ui/controllers/converter_controller.py")

        assert "error_info(ErrorCode.UNKNOWN)" in controller
        assert '"Не удалось выполнить операцию"' not in controller


class TestFolderSizeIsCountedOnce:
    """Размер каталога — services/cleanup.directory_size, и только он."""

    def test_the_copy_cache_uses_the_shared_function(self):
        """Ключевое требование: правило «занятый файл не обнуляет каталог» одно.

        У local_copy была своя folder_size: первый же недоступный файл
        превращал весь каталог в «ноль байт», и бюджет копий считался
        мимо него — хотя модуль уже импортировал cleanup ради уборки.
        """
        copy = text("watch/local_copy.py")

        assert "def folder_size" not in copy
        assert "cleanup.directory_size(" in copy


class TestLocalPathIsReadOnce:
    """Путь из QML разбирает utils/paths.local_path — и только он."""

    @pytest.mark.parametrize("module", ["ui/controllers/settings_controller.py",
                                        "ui/controllers/theme_controller.py"])
    def test_nobody_unwraps_a_url_by_hand(self, module):
        """Ключевое требование: починки local_path достаются всем.

        Две ручные копии проверяли `startswith("file:")` вместо
        `QUrl.isLocalFile` и расходились с ней на «FILE:» и qrc:.
        """
        assert ".toLocalFile()" not in text(module), module


class TestResolutionIsWrittenOnce:
    """«1080 × 1920» пишет utils/formatting.format_resolution — и только он."""

    def test_no_module_assembles_it_by_hand(self):
        """Ключевое требование: очередь и история подписывают ролик одинаково.

        Очередь собирала строку сама и для ролика с одной высотой давала
        пустоту там, где история писала «720p».
        """
        offenders = [
            path.relative_to(SRC).as_posix()
            for path in SRC.rglob("*.py")
            if path.name != "formatting.py" and "} × {" in path.read_text(encoding="utf-8")
        ]

        assert offenders == []


class TestBitrateIsWrittenOnce:
    """Единицу битрейта пишет utils/formatting.format_bitrate — и только он."""

    def test_no_module_spells_the_unit_itself(self):
        """Ключевое требование: «320 кбит/с» одинаково в списке и в описании.

        Список битрейтов писал «Кбит/с», описание формата — «кбит/с», а
        format_bitrate ещё и переходит в Мбит/с; копии этого не знали.
        """
        offenders = [
            path.relative_to(SRC).as_posix()
            for path in SRC.rglob("*.py")
            if path.name != "formatting.py"
            and re.search(r'[Кк]бит/с"', path.read_text(encoding="utf-8"))
        ]

        assert offenders == []


class TestTheMp4FamilyIsOneSet:
    def test_the_converter_asks_one_set(self):
        """Ключевое требование: «это контейнер MP4» — один набор расширений.

        Их было два: с .m4v и без, — и .m4v получал mov_text, но не faststart.
        """
        converter = text("media/converter.py")

        assert converter.count('".mov"') == 1
        assert "MP4_FAMILY = frozenset" in converter


class TestTheOutputFolderIsDecidedOnce:
    def test_free_space_is_checked_where_the_file_will_land(self):
        """Ключевое требование: место проверяется на том диске, куда ляжет файл.

        Папку вычисляли дважды; смена правила в одном месте оставила бы
        проверку места смотреть на прежний диск.
        """
        worker = text("downloader/download_worker.py")
        start = worker.index("def _verify_free_space")
        body = worker[start:worker.index("\n    def ", start + 1)]

        assert "output_directory" not in body
        assert "self._output_dir()" in body


class TestSecureIsAskedOfTheServer:
    def test_the_controller_does_not_recompute_it(self):
        """Ключевое требование: «связь шифруется» решает Server.secure.

        Контроллер повторял правило строкой: изменись оно у сервера,
        карточка продолжила бы показывать замок по-старому.
        """
        controller = text("ui/controllers/watch_controller.py")

        assert 'startswith("wss://")' not in controller
        assert "_server_of(entry).secure" in controller


class TestFfmpegOutcomeIsTranslatedOnce:
    def test_every_operation_asks_convert_result_of(self):
        """Ключевое требование: «отмена / отказ / успех» переводится в одном месте.

        Блок был переписан восемь раз, и одна копия уже отстала.
        """
        converter = text("media/converter.py")

        # Отказы до запуска FFmpeg («нет аудиодорожки») остаются своими:
        # правило — про перевод итога самого FFmpeg.
        assert "error=CANCELLED" not in converter.split("def of(")[1].split("def ")[1]
        assert "ConvertResult(False, error=short_ffmpeg_error(" not in converter
        assert converter.count("ConvertResult.of(") >= 7


class TestFfmpegFailureIsClassifiedOnce:
    def test_both_workers_ask_exceptions(self):
        """Ключевое требование: «что за отказ у FFmpeg» — одна функция."""
        assert "def _transcode_error" not in text("downloader/download_worker.py")
        assert "transcode_error(" in text("media/conversion_worker.py")
        assert "def transcode_error(" in text("downloader/exceptions.py")


class TestTheWorkerDoesNotRunFfmpegItself:
    def test_every_ffmpeg_command_goes_through_media(self):
        """Ключевое требование: в downloader/ нет прямых вызовов FFmpeg (таблица слоёв).

        Обложку WebP → JPEG воркер переводил своей командой — второй копией
        «файл в файл» из конвертера.
        """
        worker = text("downloader/download_worker.py")

        assert "self._ffmpeg.run(" not in worker
        assert "remux_plain(" in worker


class TestTheRoomRefusalLivesInOnePlace:
    def test_the_quality_table_asks_the_application(self):
        """Ключевое требование: порог отказа не переписан в таблице качества.

        Таблица сравнивала битрейт с порогом сама — второй экземпляр
        правила, который отстал бы на первой же правке лестницы.
        """
        table = (ROOT / "checks" / "quality.py").read_text(encoding="utf-8")
        preparation = text("watch/personal_video.py")

        assert "MIN_VIDEO_BITRATE_KBPS" not in table
        assert "plan_encode(" in table
        assert preparation.count("< MIN_VIDEO_BITRATE_KBPS") == 1


class TestChoiceListsComeFromOneSource:
    def test_theme_and_language_validators_accept_every_listed_value(self):
        """Ключевое требование: тема из списка настроек не откатывается валидатором.

        Валидатор и контроллер держали свои множества {"system", "light",
        "dark"}: новая тема появлялась на странице, а при загрузке молча
        превращалась в «Как в Windows».
        """
        from mediadl.config.defaults import LANGUAGES, THEMES
        from mediadl.config.settings import GeneralSettings

        for key, _label in THEMES:
            assert GeneralSettings(theme=key).theme == key
        for key, _label in LANGUAGES:
            assert GeneralSettings(language=key).language == key
        assert '"light", "dark"' not in text("config/settings.py")
        assert '"light", "dark"' not in text("ui/controllers/app_controller.py")

    def test_conflict_choices_and_dialog_answers_are_the_policy(self):
        import re

        from mediadl.config.defaults import CONFLICT_POLICIES
        from mediadl.utils.filename import ConflictPolicy

        assert tuple(key for key, _label in CONFLICT_POLICIES) == ConflictPolicy.ALL
        dialog = text("ui/qml/dialogs/ConflictDialog.qml")
        answered = set(re.findall(r'root\.finish\("(\w+)"\)', dialog))
        assert answered == set(ConflictPolicy.ANSWERS)
        assert "ConflictPolicy.ANSWERS" in text("ui/controllers/queue_controller.py")


class TestSideFilesHaveOneListOfSuffixes:
    def test_the_worker_reads_the_lists_from_defaults(self):
        """Ключевое требование: .ttml, найденный как субтитры, собирается как субтитры.

        Три набора расширений в воркере расходились: поиск результата знал
        семь форматов, сбор — три, и остальные удалялись с каталогом.
        """
        worker = text("downloader/download_worker.py")

        assert worker.count("SUBTITLE_SUFFIXES") >= 3   # импорт, поиск, сбор
        assert worker.count("COVER_SUFFIXES") >= 4      # импорт, поиск, обложка ×2
        assert '{".srt", ".vtt"' not in worker
        assert '(".jpg", ".jpeg"' not in worker

    def test_messages_format_sizes_and_time_through_formatting(self):
        assert "// 1024 // 1024" not in text("downloader/download_worker.py")
        assert "_STALL_TIMEOUT // 60" not in text("media/ffmpeg_service.py")


class TestTheWireHasOneListOfRoomMessages:
    def test_the_client_reads_the_list_from_the_protocol(self):
        client = text("watch/room_client.py")

        assert "protocol.ROOM_MESSAGES" in client
        assert "room_commands = {" not in client
        assert "upload_max_bytes" not in client

    def test_personal_video_suffixes_and_room_minimum_come_from_the_protocol(self):
        from mediadl.services import vps_install
        from mediadl.watch import personal_video, protocol

        assert personal_video.DIRECT_SUFFIXES is protocol.PERSONAL_VIDEO_SUFFIXES
        assert vps_install.MIN_ROOM_MB == protocol.MIN_ROOM_MB
        server = (ROOT / "server" / "app" / "media_storage.py").read_text(encoding="utf-8")
        assert "protocol.PERSONAL_VIDEO_SUFFIXES" in server
        assert "protocol.MIN_ROOM_MB" in server

    def test_counts_from_foreign_json_are_cleaned_in_one_place(self):
        from mediadl.watch import protocol

        assert protocol.clean_count(float("inf")) == 0
        assert protocol.clean_count("12") == 12
        assert protocol.clean_count(-3) == 0
        for rel in ("watch/server_load.py", "watch/room_client.py", "watch/personal_video.py"):
            assert "max(0, int(" not in text(rel), rel
