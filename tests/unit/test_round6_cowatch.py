"""Совместный просмотр глазами приложения: поломки шестого взлома.

Настоящие ``RoomClient`` и ``WatchSession``: кадры сервера подаются в разбор
клиента теми же строками, что пришли бы по сокету (обвязка из
``test_room_barrier_breaks``). Заглушки — процесс проигрывателя и копия
ролика, с договором настоящих. Каждая проверка описывает то, что видел
человек; на коде до исправления она падала.
"""

from __future__ import annotations

from mediadl.watch import protocol
from tests.unit.test_room_barrier_breaks import (
    BORYA,
    ME,
    enter_room,
    feed,
    member,
    now_ms,
    playback,
    wired_controller,
)
from tests.unit.test_watch_controller_lifecycle import FakeCopy, FakeProcess


def download_reports(wire: list[dict]) -> list[dict]:
    return [frame for frame in wire if frame["t"] == protocol.DOWNLOAD_REPORT]


# ------------------------------------------------ «готов» пять раз в секунду


class TestAReadyCopyIsNotReportedOnEveryPlayerTick:
    def test_a_finished_copy_is_reported_once_not_on_every_player_report(
        self, monkeypatch, settings
    ):
        """Ключевое требование: готовая копия не докладывается на каждый доклад плеера.

        Сценарий: обычный вечер. Хозяин кладёт в очередь свою серию; после
        отправки она остаётся у него копией (`keep_as_copy`), и когда
        комната её включает, копия готова сразу. Остальные докачивают фильм
        до конца через четверть часа. Дальше все смотрят.

        Процесс проигрывателя докладывает о себе пять раз в секунду, пока
        ролик идёт (`STATE_INTERVAL_MS = 200`, player_host.py:44), и дважды
        в секунду на паузе. На каждый доклад `WatchController._on_state_changed`
        (watch_controller.py:2005-2012) пересчитывает состояние копии и
        зовёт `_report_download`. Готовая копия — `ready`, а `ready` считается
        «окончательным» словом (`final`, watch_controller.py:2192-2196) и
        уходит мимо ограничения частоты — каждый раз. Каждый такой кадр
        сервер превращает в рассылку PEERS_STATE всей комнате
        (`handle_download_report` → `broadcast_members`, main.py:759).

        Итог: у каждого, кто докачал ролик, пять докладов в секунду весь
        фильм, а у комнаты из пятерых — двадцать пять рассылок в секунду
        каждому, в том числе телефону на мобильной сети. Правило самого
        доклада — «не чаще раза в секунду» (`_report_download`).
        """
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5, auto_resume=False)
        FakeCopy.instances[-1].finish("C:/temp/Фильм.mp4", "Фильм")
        process = FakeProcess.instances[-1]
        process.duration = 3600.0
        told = [frame["state"] for frame in download_reports(wire)]
        assert told and told[-1] == protocol.DOWNLOAD_READY, "исходно готовность доложена"
        before = len(download_reports(wire))

        # Одна секунда просмотра: пять докладов процесса проигрывателя.
        process.paused = False
        for _ in range(5):
            process.position += 0.2
            process.stateChanged.emit()

        extra = download_reports(wire)[before:]
        assert len(extra) <= 1, (
            f"за одну секунду просмотра серверу ушло {len(extra)} докладов «готов» — "
            "по одному на каждый доклад проигрывателя; каждый сервер рассылает всей комнате"
        )
        controller.shutdown()


# ------------------------------------ хозяин, у которого ролик ещё качается


def host_still_downloading(monkeypatch, settings):
    """Хозяин включил ролик; у Бори он уже готов, у самого хозяина ещё качается."""
    controller, wire, _reports = wired_controller(monkeypatch, settings)
    # Новый ролик: барьер открыт без автозапуска (`Room.restart_playback`).
    enter_room(controller, me_host=True, position=0.0, intent=5, auto_resume=False)
    feed(
        controller,
        protocol.PEERS_STATE,
        server_ms=now_ms(),
        peers=[
            {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_RUNNING,
             "downloadShare": 0.2, "downloadSpeed": 300_000, "awaited": True},
            {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_READY,
             "downloadShare": 1.0},
        ],
    )
    return controller, wire


class TestAHostWhoseCopyIsStillDownloadingCanStartTheOthers:
    def test_start_anyway_while_the_own_copy_downloads_starts_the_room(
        self, monkeypatch, settings
    ):
        """Ключевое требование: «Начать не дожидаясь» запускает комнату, даже если отстаёт сам хозяин.

        Сценарий: хозяин включает ролик по ссылке с видеосервиса. Ролик
        по ссылке качается целиком (yt-dlp), и у Бори на быстром интернете
        он готов через минуту, а у хозяина на медленном — через двадцать.
        Строка под кнопками: «Ждём Я · скачано 20 %», рядом «Начать не
        дожидаясь». Хозяин жмёт её, чтобы Боря не сидел двадцать минут.

        `startAnyway` (watch_controller.py:493-524) шлёт «не ждать» и дальше
        смотрит на свой плеер: плеера нет, а копия не «не скачалась» и не
        «отказались» (`_without_clip`, watch_controller.py:548-550), —
        значит, выходит, не отправив «играть». Барьер нового ролика без
        автозапуска (`Room.restart_playback`, rooms.py:327-335): «не ждать»
        само его не запускает (`commit_buffer_if_ready` требует
        `auto_resume`). Строка ожидания пропадает, кнопка «Играть» у хозяина
        погашена (`playbackReady || controlWithoutClip`, WatchPage.qml:614-617),
        и комната стоит, пока хозяин не докачает всё сам. На телефоне та же
        кнопка шлёт «не ждать» и следом «играть» (RoomViewModel.kt:274-281).
        """
        controller, wire = host_still_downloading(monkeypatch, settings)
        assert controller.waitText, "исходно хозяину показано, кого ждём"
        after = len(wire)

        controller.startAnyway()

        sent = [frame["t"] if frame["t"] != protocol.CONTROL else frame["action"]
                for frame in wire[after:]]
        assert sent == [protocol.BUFFER_OVERRIDE] and wire[after:][0]["start"] is True, (
            f"хозяин нажал «Начать не дожидаясь», а серверу ушло только {sent}: "
            "у Бори ролик готов, но комната стоит, пока хозяин не докачает свой"
        )
        controller.shutdown()

    def test_a_host_retrying_the_download_can_still_pause_the_watching_room(
        self, monkeypatch, settings
    ):
        """Ключевое требование: хозяин, повторивший загрузку, может поставить комнату на паузу.

        Сценарий: у хозяина ролик не скачался, остальные смотрят — хозяин
        управляет по часам комнаты (пятый взлом, `controlWithoutClip`). Он
        жмёт «Попробовать снова»: ролик по ссылке качается целиком, это
        минуты. Звонят в дверь — надо поставить всех на паузу.

        После «Попробовать снова» неудача забыта (`retryDownload`,
        watch_controller.py:2118-2131), своего плеера ещё нет — и
        `togglePlayback` отвечает «Сначала дождитесь загрузки видео»
        (watch_controller.py:1530-1533), кнопка «Играть/Пауза» погашена.
        Остановить комнату хозяин не может, пока не докачает ролик сам;
        остальные управлять не могут без его галочки.
        """
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5, auto_resume=False)
        FakeCopy.instances[-1].failed.emit("Видеосервис не отдал файл. Попробуйте позже.")
        # Комната смотрит без хозяина.
        feed(controller, protocol.PLAYBACK, action=protocol.PLAY, by="",
             **playback(0.0, 5, pending=False, paused=False, auto_resume=False))
        assert controller.roomRunning, "исходно комната смотрит"

        controller.retryDownload()
        assert controller.roomRunning, "комната по-прежнему смотрит"
        after = len(wire)

        controller.togglePlayback()

        paused = [
            frame for frame in wire[after:]
            if frame["t"] == protocol.CONTROL and frame["action"] == protocol.PAUSE
        ]
        assert paused, (
            "хозяин нажал «Пауза», пока его копия качается заново, а серверу не ушло "
            "ничего: остановить комнату нечем, пока ролик не докачается"
        )
        controller.shutdown()


# ------------------------------------- долгая буферизация выключает сверку


class TestALongBufferingDoesNotSwitchTheSyncOff:
    def test_the_player_that_resumed_after_buffering_is_still_chased(self, monkeypatch):
        """Ключевое требование: после долгой буферизации сверка догоняет комнату, а не сдаётся.

        Сценарий: Боря смотрит фильм, который ещё докачивается фрагментами.
        Сосед по квартире запускает загрузку, скорость у Бори проседает, и
        mpv упирается в недокачанный фрагмент: 25 секунд буферизации.
        Комната всё это время идёт. Фрагмент приехал — видео у Бори снова
        играет, но на 25 секунд позади остальных.

        Пока идёт буферизация, сверка не смотрит на плеер вовсе
        (`_can_sync` выходит раньше `_give_up_if_stuck`, session.py:461-471),
        и время последнего движения (`_moved_at`) остаётся от момента, когда
        буферизация началась. На первой сверке после неё плеер сдвинулся
        лишь на то, что успел проиграть с последнего доклада, — от нуля до
        полусекунды (сверка раз в 0,5 с, доклад плеера раз в 0,2 с). Если
        это меньше 0,2 с (`POSITION_EPSILON`), `_give_up_if_stuck`
        (session.py:577-614) видит «25 секунд без движения» и объявляет
        плеер вставшим: сверка выключается до следующей команды, а человек
        читает «Видео встало и не догоняет комнату… попросите хозяина
        перезапустить ролик» — глядя на идущее видео. Смотрит он при этом
        на 25 секунд позже всех до конца фильма. Сдвинься плеер на 0,3 с —
        ничего бы не случилось: исход решает фаза таймера, а не плеер.
        """
        from mediadl.watch import session as session_module
        from mediadl.watch.session import WatchSession
        from tests.unit.test_watch_session import FakePlayer, FakeRoom

        clock = [1000.0]
        monkeypatch.setattr(session_module.time, "monotonic", lambda: clock[0])
        room = FakeRoom()
        player = FakePlayer()
        session = WatchSession(room, player)
        stalled: list[bool] = []
        session.stalled.connect(lambda: stalled.append(True))

        def half_a_second(played: float) -> None:
            clock[0] += 0.5
            room.now += 500
            player.drift_to(player.position + played)
            session.tick()

        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY,
            position=100.0, paused=False, at_ms=room.now,
        ))
        # Десять секунд смотрим в ногу с комнатой.
        for _ in range(20):
            half_a_second(0.5)
        player.seeks.clear()

        # Двадцать пять секунд буферизации: плеер стоит, комната идёт.
        player.buffering = True
        for _ in range(50):
            half_a_second(0.0)
        # Фрагмент приехал, видео снова играет; первый доклад после этого.
        player.buffering = False
        half_a_second(0.1)
        # Дальше плеер идёт нормально.
        for _ in range(4):
            half_a_second(0.5)

        assert not stalled, (
            "видео у Бори снова играет, а сверка объявила его вставшим и больше не "
            "догоняет комнату: он смотрит на 25 секунд позже остальных"
        )
        assert player.seeks, "отставание в 25 секунд так и не исправлено"


# --------------------------- свой ролик больше двух гигабайт не остаётся копией


class TestTheOwnersBigClipStaysACopy:
    def test_a_prepared_clip_over_two_gigabytes_is_kept_for_its_owner(
        self, tmp_path, monkeypatch
    ):
        """Ключевое требование: свой ролик после отправки остаётся копией — и большой тоже.

        Сценарий: Аня кладёт в очередь фильм — MKV на 3 ГБ, 1080p. Комната
        на сервере большая, потолок ролика — вся доля комнаты
        (`file_ceiling`, media_storage.py:587-610), и файл уходит без
        пережатия, только переупаковкой в MP4 — это уже файл приложения
        (`ours=True`). После отправки `WatchController._on_published`
        оставляет его Ане копией (`keep_as_copy`), «иначе владелец скачивает
        с сервера ровно то, что минуту назад туда отправил».

        `keep_as_copy` (local_copy.py:345-376) сразу зовёт `trim_cache()` с
        бюджетом 2 ГБ на копии (`_CACHE_BYTES`, local_copy.py:91), и
        свежая копия в 3 ГБ в бюджет не влезает одна — её удаляют в ту же
        секунду (local_copy.py:431-441). Когда комната включает фильм, Аня
        качает свои 3 ГБ обратно с сервера и ждёт окна наравне со всеми.
        Фильм или длинная серия в 1080p весят больше двух гигабайт почти
        всегда.
        """
        from mediadl.utils.sparse import mark_sparse
        from mediadl.watch import local_copy

        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
        prepared = tmp_path / "prepared" / "Фильм.mp4"
        prepared.parent.mkdir()
        # Разреженный файл: три гигабайта по размеру, почти ноль на диске.
        with prepared.open("wb") as output:
            mark_sparse(output)
            output.seek(3 * 1024**3 - 1)
            output.write(b"\0")
        url = "https://example.com/media/ACDEFG/abc123/film.mp4"

        kept = local_copy.keep_as_copy(url, prepared, "Фильм", ours=True)

        assert kept is not None, "исходно файл принят в копию"
        assert local_copy.find_copy(url) is not None, (
            "свой фильм на 3 ГБ удалён сразу после отправки: владелец будет качать "
            "его с сервера заново"
        )
