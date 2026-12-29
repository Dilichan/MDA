"""Невидимые зоны управления безрамочным окном плеера."""

from __future__ import annotations

import ast
import itertools
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch.player_host import (
    CS_DBLCLKS,
    HTBOTTOM,
    HTBOTTOMRIGHT,
    HTCAPTION,
    HTLEFT,
    HTRIGHT,
    HTTOPLEFT,
    SWP_FRAMECHANGED,
    SWP_HIDEWINDOW,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    SWP_NOZORDER,
    SWP_SHOWWINDOW,
    WINDOW_OPTIONS,
    out_of_place,
    should_keep_in_place,
    user_finished_moving,
    user_started_moving,
    virtual_screen,
    wants_full_screen,
    wants_out_of_full_screen,
    window_hit_test,
)


def _parking():
    """Сторож и стоянка — импортом внутри проверок, а не в шапке модуля.

    На коде до исправления их нет вовсе. Импорт в шапке уронил бы сбор
    всего файла, и упали бы заодно чужие проверки, по чужой причине.
    """
    from mediadl.watch.player_host import PARKING_SPOT, keep_out_of_sight

    return keep_out_of_sight, PARKING_SPOT


class TestTheHiddenWindowIsParkedNotForbidden:
    """Спрятанное окно mpv не видно человеку, но показ ему не запрещён.

    На этом месте раньше стояла `test_hidden_window_rejects_mpv_show_before_drawing`.
    Она требовала, чтобы при скрытом оверлее сторож снимал с WINDOWPOS флаг
    показа и добавлял флаг скрытия. Требование было неверным, и это оно
    роняло проигрыватель. mpv после ShowWindow проверяет, видно ли окно
    (`window_resize` в `video/out/w32_common.c`). Если окна не видно, он
    показывает его снова и вызывает сам себя («ещё один принудительный
    ресайз»). Запрещённый показ делал этот круг вечным: около семи тысяч
    вложенных вызовов при каждом открытии файла под скрытым окном, затем
    кончался стек потока окна и процесс падал с 0xC0000005 в USER32.dll.
    Это журналы 04.10.2026 и 05.10.2026 и ещё семь дампов 2–5 октября.
    Проверка закрепляла поломку как правильное поведение и была зелёной.

    Настоящее требование двойное: человек не видит окна, которое приложение
    спрятало, а сам mpv видит своё окно видимым. Выполняется оно так: показ
    пропускаем, а окно ставим на стоянку за экранами.
    """

    # Так Windows оформляет в WINDOWPOS показ через ShowWindow без активации.
    SHOW = SWP_SHOWWINDOW | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE

    def test_mpv_may_show_the_window_but_it_lands_off_screen(self):
        """Ключевое требование: показ проходит, а окно уезжает за экраны."""
        keep_out_of_sight, parking = _parking()

        flags, x, y = keep_out_of_sight(
            self.SHOW, 0, 0, wanted=False, shown=False, iconic=False
        )

        assert flags & SWP_SHOWWINDOW, "показ снят: mpv покажет снова и вызовет сам себя"
        assert not flags & SWP_HIDEWINDOW, "показ превращён в скрытие"
        assert not flags & SWP_NOMOVE, "с SWP_NOMOVE Windows оставит окно на месте"
        assert (x, y) == parking
        # Размер, слой и фокус в просьбе mpv остаются его.
        kept = SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
        assert flags & kept == kept

    def test_the_parking_spot_is_on_no_monitor(self):
        """Стоянка не задевает ни один монитор даже окном во все мониторы."""
        _keep, parking = _parking()
        left, top, width, height = virtual_screen()

        assert parking[0] + width <= left
        assert parking[1] + height <= top

    def test_a_shown_window_moved_without_a_show_is_parked_too(self):
        """Окно, которое уже видно, двигают без показа — оно тоже на стоянку.

        Двигает mpv при смене вывода, двигает и приложение своим
        MoveWindow. Без стоянки окно встало бы туда, куда просили, то есть
        на глаза человеку.
        """
        keep_out_of_sight, parking = _parking()

        flags, x, y = keep_out_of_sight(
            SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE, 300, 200,
            wanted=False, shown=True, iconic=False,
        )
        assert (x, y) == parking
        assert not flags & SWP_HIDEWINDOW

        # Без перемещения ответ тот же: окно останется видимым, значит, и
        # стоять ему за экранами.
        flags, x, y = keep_out_of_sight(
            SWP_NOMOVE | SWP_NOSIZE | SWP_FRAMECHANGED, 300, 200,
            wanted=False, shown=True, iconic=False,
        )
        assert (x, y) == parking
        assert not flags & SWP_NOMOVE

    def test_a_window_being_hidden_is_left_alone(self):
        """Скрываемое окно человек и так не увидит."""
        keep_out_of_sight, _parking_spot = _parking()
        request = (SWP_HIDEWINDOW | SWP_NOMOVE | SWP_NOSIZE, 300, 200)

        assert keep_out_of_sight(
            *request, wanted=False, shown=True, iconic=False
        ) == request

    def test_a_hidden_window_moved_without_a_show_keeps_its_place(self):
        """Спрятанное окно, которое двигают без показа, встаёт куда просили.

        Так приложение возвращает спрятанное окно на место человека
        (`_keep_window_in_place`), чтобы «Показать» открыло его там же.
        Увози сторож такое окно на стоянку, место человека терялось бы при
        каждом опросе.
        """
        keep_out_of_sight, _parking_spot = _parking()
        request = (SWP_NOZORDER | SWP_NOACTIVATE, 300, 200)

        assert keep_out_of_sight(
            *request, wanted=False, shown=False, iconic=False
        ) == request

    def test_a_minimised_window_is_left_alone(self):
        """Свёрнутое окно Windows сама держит за экранами.

        mpv создаёт окно свёрнутым (`window-minimized`) и свёрнутым же его
        показывает.
        """
        keep_out_of_sight, _parking_spot = _parking()

        for request, shown in (((self.SHOW, 0, 0), False), ((SWP_NOSIZE, 300, 200), True)):
            assert keep_out_of_sight(
                *request, wanted=False, shown=shown, iconic=True
            ) == request

    def test_a_wanted_window_passes_as_is(self):
        """Окно, которое человек попросил показать, принадлежит ему."""
        keep_out_of_sight, _parking_spot = _parking()

        for flags in (self.SHOW, SWP_NOSIZE | SWP_NOZORDER, SWP_HIDEWINDOW | SWP_NOMOVE):
            for shown, iconic in itertools.product((False, True), repeat=2):
                request = (flags, 300, 200)
                assert keep_out_of_sight(
                    *request, wanted=True, shown=shown, iconic=iconic
                ) == request, (hex(flags), shown, iconic)

    def test_a_show_is_never_turned_into_a_hide(self):
        """Ключевое требование: ни при каком сочетании показ не отбирается.

        Сторож вправе только увезти окно, то есть снять SWP_NOMOVE и
        поменять x и y. Отобрать показ или добавить скрытие значит снова
        замкнуть круг mpv.
        """
        keep_out_of_sight, _parking_spot = _parking()
        bits = (
            SWP_SHOWWINDOW, SWP_HIDEWINDOW, SWP_NOMOVE, SWP_NOSIZE,
            SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED,
        )

        for mask in range(1 << len(bits)):
            flags = sum(bit for index, bit in enumerate(bits) if mask >> index & 1)
            for wanted, shown, iconic in itertools.product((False, True), repeat=3):
                result, _x, _y = keep_out_of_sight(
                    flags, 300, 200, wanted=wanted, shown=shown, iconic=iconic
                )
                case = (hex(flags), wanted, shown, iconic)
                assert result | SWP_NOMOVE == flags | SWP_NOMOVE, case

    def test_mpv_sees_its_window_after_the_first_show(self):
        """Круг mpv, который ронял процесс, на модели окна Windows.

        Так устроен `window_resize` в `video/out/w32_common.c`: показать
        окно и спросить, видно ли оно; если не видно, показать снова и
        вызвать себя. Модель делает с WINDOWPOS то же, что Windows:
        SWP_SHOWWINDOW показывает, SWP_HIDEWINDOW прячет, без SWP_NOMOVE
        окно встаёт в (x, y). С прежним сторожем круг не кончался.
        """
        keep_out_of_sight, parking = _parking()
        limit = 50

        # Окно спрятано нашим SW_HIDE — развёрнутым или так и не развёрнутым
        # после создания свёрнутым.
        for iconic in (False, True):
            window = {"shown": False, "place": (300, 200)}
            calls = 0

            def window_resize(window=window, iconic=iconic) -> None:
                nonlocal calls
                calls += 1
                flags, x, y = keep_out_of_sight(
                    self.SHOW, 0, 0,
                    wanted=False, shown=window["shown"], iconic=iconic,
                )
                if not flags & SWP_NOMOVE:
                    window["place"] = (x, y)
                if flags & SWP_SHOWWINDOW:
                    window["shown"] = True
                elif flags & SWP_HIDEWINDOW:
                    window["shown"] = False
                if not window["shown"] and calls < limit:
                    window_resize()

            window_resize()

            assert calls == 1, f"mpv показывал окно {calls} раз и не увидел его"
            if not iconic:
                assert window["place"] == parking, "показанное окно осталось на глазах"

    def test_the_window_procedure_corrects_windowpos_after_mpv(self):
        """Сторож стоит в оконной процедуре и правит итог, а не просьбу.

        Проверяется по исходнику: процедура живёт в потоке чужого окна mpv.
        Настоящее окно — в `test_player_window_parking.py`.
        """
        branch = next(
            (
                node for node in ast.walk(_window_procedure_node())
                if isinstance(node, ast.If)
                and "WM_WINDOWPOSCHANGING" in ast.unparse(node.test)
            ),
            None,
        )
        assert branch is not None, "в процедуре нет ветки WM_WINDOWPOSCHANGING"
        inside = [node for statement in branch.body for node in ast.walk(statement)]

        guards = [
            node for node in inside
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "keep_out_of_sight"
        ]
        assert len(guards) == 1, "ветка WM_WINDOWPOSCHANGING не зовёт keep_out_of_sight"
        guard = guards[0]

        written = [
            node for node in inside
            if isinstance(node, ast.Assign) and node.value is guard
        ]
        assert written, "ответ сторожа никуда не записан"
        target = written[0].targets[0]
        names = [ast.unparse(item) for item in getattr(target, "elts", [target])]
        assert names == ["position.flags", "position.x", "position.y"], (
            f"ответ сторожа записан не в WINDOWPOS: {names}"
        )

        # Сначала свой обработчик mpv, потом правка: иначе он вправе вернуть
        # своё место поверх нашего.
        originals = [
            node.lineno for node in inside
            if isinstance(node, ast.Call) and "CallWindowProcW" in ast.unparse(node.func)
        ]
        assert originals, "ветка не отдаёт сообщение обработчику mpv"
        assert min(originals) < guard.lineno, "правка до обработчика mpv"

        arguments = {keyword.arg: ast.unparse(keyword.value) for keyword in guard.keywords}
        assert "IsWindowVisible" in arguments.get("shown", ""), arguments
        assert "IsIconic" in arguments.get("iconic", ""), arguments

        assert "~SWP_SHOWWINDOW" not in ast.unparse(branch), "ветка снова отбирает показ"


def test_borderless_window_middle_moves_and_edges_resize():
    rect = (100, 200, 600, 500)

    assert window_hit_test(rect, 300, 350) == HTCAPTION
    assert window_hit_test(rect, 101, 350) == HTLEFT
    assert window_hit_test(rect, 599, 350) == HTRIGHT
    assert window_hit_test(rect, 300, 499) == HTBOTTOM
    assert window_hit_test(rect, 101, 201) == HTTOPLEFT
    assert window_hit_test(rect, 599, 499) == HTBOTTOMRIGHT


def test_mpv_does_not_manage_the_window_size_itself():
    """Ключевое требование: размером оверлея распоряжается пользователь.

    Без этих опций mpv подгоняет окно под каждое открытое видео и держит
    его пропорции — заданный размер применялся лишь частично, а оверлей
    превращался в полоску под соотношение ролика.
    """
    assert WINDOW_OPTIONS["auto-window-resize"] == "no"
    assert WINDOW_OPTIONS["keepaspect-window"] == "no"


def test_window_is_born_hidden():
    """Иначе плеер выскакивает поверх всего сразу при входе в комнату."""
    assert WINDOW_OPTIONS["window-minimized"] == "yes"


class TestWhoMovedTheWindow:
    """Окно двигают двое: mpv при открытии файла и человек мышью.

    Раньше их различали по времени: полторы секунды после открытия файла
    окном распоряжается mpv, дальше — пользователь. Крупный файл
    открывается дольше, и всё, что mpv делал с окном после этого срока,
    приложение считало выбором человека: окно уезжало в угол mpv, а
    приложение запоминало этот угол как желанный и возвращало туда же на
    следующем ролике.

    Windows отвечает точно: перетаскивание мышью — это цикл сообщений,
    который кончается WM_EXITSIZEMOVE. Программное MoveWindow его не
    порождает.
    """

    WANTED = (40, 40, 480, 270)

    def test_only_the_end_of_a_drag_counts_as_the_user(self):
        """Ключевое требование: место запоминается по действию человека."""
        from mediadl.watch.player_host import WM_EXITSIZEMOVE

        assert user_finished_moving(WM_EXITSIZEMOVE)

    def test_the_messages_mpv_causes_do_not_count(self):
        """MoveWindow из mpv шлёт WM_MOVE и WM_SIZE — но не EXITSIZEMOVE.

        Считать их выбором человека и значило запомнить угол mpv.
        """
        from mediadl.watch.player_host import WM_SIZING

        # WM_MOVE, WM_SIZE и WM_WINDOWPOSCHANGED — то, что шлёт сама
        # Windows после любого перемещения, чьего угодно.
        for message in (0x0003, 0x0005, 0x0047, WM_SIZING):
            assert not user_finished_moving(message), hex(message)

    def test_a_window_where_we_asked_is_left_alone(self):
        assert not out_of_place(self.WANTED, self.WANTED)

    def test_a_window_moved_by_anyone_else_goes_back(self):
        assert out_of_place((0, 0, 640, 360), self.WANTED)

    def test_nothing_is_restored_before_the_app_asked_for_a_place(self):
        """До первой команды приложения возвращать окно некуда."""
        assert not out_of_place((0, 0, 640, 360), ())
        assert not out_of_place((0, 0, 640, 360), (None, None, None, None))

    def test_the_window_is_not_torn_out_of_the_hand(self):
        """Ключевое требование: пока окно держат мышью, оно принадлежит руке.

        Место проверяется четыре раза в секунду. Не спроси мы Windows, кто
        сейчас держит окно, — возврат на место дрался бы с перетаскиванием
        и окно нельзя было бы сдвинуть вовсе.
        """
        from mediadl.watch.player_host import WM_ENTERSIZEMOVE

        assert user_started_moving(WM_ENTERSIZEMOVE)
        assert not should_keep_in_place(
            (0, 0, 640, 360), self.WANTED, user_moving=True
        )
        assert should_keep_in_place(
            (0, 0, 640, 360), self.WANTED, user_moving=False
        )

    def test_the_place_is_reported_only_from_the_drag(self):
        """Доклад приложению уходит из одного места, и это конец жеста.

        Проверяется по исходнику: сам доклад идёт из окна mpv, живого
        окна здесь нет. Живая проверка — `checks/player.py`.
        """
        source = (
            Path(__file__).resolve().parents[2]
            / "src/mediadl/watch/player_host.py"
        ).read_text(encoding="utf-8")

        assert source.count("ipc.WINDOW") == 1
        sending = source.index("ipc.WINDOW")
        remembering = source.index("def _remember_user_geometry")
        keeping = source.index("def _keep_window_in_place")

        assert remembering < sending, "доклад ушёл не из обработчика жеста"
        assert keeping < remembering, "проверка места докладывает сама"


class TestEscapeLeavesFullScreen:
    """Esc в окне плеера возвращает окно из полного экрана.

    Из полного экрана выходят им не задумываясь: кнопка живёт в окне
    приложения, а его в этот момент закрывает сам плеер.
    """

    def test_escape_asks_to_leave(self):
        from mediadl.watch.player_host import VK_ESCAPE, WM_KEYDOWN

        assert wants_out_of_full_screen(WM_KEYDOWN, VK_ESCAPE, False)

    def test_other_keys_are_left_alone(self):
        """Пробел и стрелки — не наше дело: их разбирает приложение."""
        from mediadl.watch.player_host import WM_KEYDOWN

        for key in (0x20, 0x25, 0x27, 0x0D):
            assert not wants_out_of_full_screen(WM_KEYDOWN, key, False), hex(key)

    def test_a_transparent_window_hears_nothing(self):
        """Сквозное окно не ловит ни мышь, ни клавиши — они уходят в игру."""
        from mediadl.watch.player_host import VK_ESCAPE, WM_KEYDOWN

        assert not wants_out_of_full_screen(WM_KEYDOWN, VK_ESCAPE, True)

    def test_releasing_the_key_is_not_a_press(self):
        """Иначе одно нажатие сработало бы дважды: WM_KEYUP — это 0x0101."""
        from mediadl.watch.player_host import VK_ESCAPE

        assert not wants_out_of_full_screen(0x0101, VK_ESCAPE, False)


class TestTheDoubleClick:
    """Двойной щелчок по окну разворачивает его на весь экран и обратно.

    Из полного экрана нужно чем-то выйти: кнопка «Во весь экран» живёт в
    окне приложения, а его в этот момент закрывает сам плеер. Клавиша
    есть, но двойной щелчок по видео — то, что пробуют первым.
    """

    def test_both_kinds_of_double_click_count(self):
        """Середина окна отвечает «это заголовок» — щелчок по ней нечистый.

        Windows шлёт тогда WM_NCLBUTTONDBLCLK, а не WM_LBUTTONDBLCLK.
        Ждать только второе значило бы не поймать ни одного щелчка по
        середине видео.
        """
        from mediadl.watch.player_host import WM_LBUTTONDBLCLK, WM_NCLBUTTONDBLCLK

        assert wants_full_screen(WM_LBUTTONDBLCLK, click_through=False)
        assert wants_full_screen(WM_NCLBUTTONDBLCLK, click_through=False)

    def test_a_transparent_window_catches_nothing(self):
        """Сквозное окно мышь не ловит: щелчок уходит в игру под ним."""
        from mediadl.watch.player_host import WM_NCLBUTTONDBLCLK

        assert not wants_full_screen(WM_NCLBUTTONDBLCLK, click_through=True)

    def test_other_messages_are_not_touched(self):
        from mediadl.watch.player_host import WM_NCHITTEST, WM_SIZING

        assert not wants_full_screen(WM_NCHITTEST, click_through=False)
        assert not wants_full_screen(WM_SIZING, click_through=False)

    def test_the_window_class_is_asked_for_double_clicks(self):
        """Не попросив у класса окна, получишь два одиночных нажатия.

        Проверяется по исходнику: сам вызов идёт к чужому окну mpv, и без
        живого проигрывателя его не сделать. Живая проверка —
        `checks/player.py`.
        """
        from pathlib import Path

        source = (
            Path(__file__).resolve().parents[2]
            / "src/mediadl/watch/player_host.py"
        ).read_text(encoding="utf-8")

        assert CS_DBLCLKS == 0x0008
        assert "SetClassLongPtrW" in source
        assert "style | CS_DBLCLKS" in source


def _make_host():
    from mediadl.watch.player_host import PlayerHost
    from tests.unit.player_fakes import detached_host

    QCoreApplication.instance() or QCoreApplication([])
    # Приложение на другом конце канала молчит: для проверки границы
    # потоков связь не нужна.
    return detached_host("проверка", PlayerHost)


def _player_host_source() -> str:
    return (
        Path(__file__).resolve().parents[2] / "src/mediadl/watch/player_host.py"
    ).read_text(encoding="utf-8")


def _window_procedure_node() -> ast.FunctionDef:
    """Разобранная вложенная функция `procedure` — обработчик окна mpv."""
    for node in ast.walk(ast.parse(_player_host_source())):
        if isinstance(node, ast.FunctionDef) and node.name == "procedure":
            return node
    raise AssertionError("в player_host.py нет обработчика окна procedure")


def _window_procedure_body() -> str:
    """Исходник вложенной функции `procedure` — обработчика окна mpv."""
    segment = ast.get_source_segment(_player_host_source(), _window_procedure_node())
    assert segment, "исходник procedure не извлёкся"
    return segment


@pytest.mark.usefixtures("player_host_owners")
class TestTheWindowThreadBorder:
    """Обработчик окна mpv исполняется в потоке mpv, а Qt живёт в своём.

    Из потока окна QTimer молча не срабатывает (там нет цикла событий
    Qt), а запись в QTcpSocket не уходит. Ровно так окно возвращалось на
    старое место после перетаскивания, а двойной щелчок и Esc не
    доходили до приложения — при зелёных тестах: ни один из них не
    проверял границу потоков.
    """

    def test_the_window_procedure_does_not_touch_qt(self):
        """Ключевое требование: из потока окна — только флаги и сигналы.

        Единственный разрешённый переход в поток Qt — `.emit()`: сигнал
        Qt перевозит своей очередью событий из любого потока.
        """
        body = _window_procedure_body()

        assert "QTimer" not in body, "QTimer из потока окна не срабатывает"
        assert "singleShot" not in body, "singleShot из потока окна не срабатывает"
        assert "_send(" not in body, "запись в сокет из потока окна не уходит"
        assert "_socket" not in body, "сокет живёт в потоке Qt"
        assert ".emit(" in body, "мост в поток Qt пропал вовсе"

    def test_the_flag_is_raised_in_the_window_thread_and_lowered_in_qt(self):
        """Взялись за окно — флаг сразу; отпустили — снимает поток Qt.

        Поднять флаг позже (через очередь) значило бы дать слежке тик,
        когда окно уже в руке, а флага ещё нет. Снять его раньше, чем
        место запомнено, — дать слежке вернуть окно на старое место.
        """
        body = _window_procedure_body()

        assert "self._user_moving = True" in body
        assert "self._user_moving = False" not in body, (
            "флаг снят до того, как поток Qt запомнил место"
        )

    def _host(self):
        return _make_host()

    def test_the_gesture_reaches_the_qt_thread_and_is_remembered(self):
        """Ключевое требование: место, выбранное рукой, запоминается.

        Жест приходит из потока окна. На прежнем коде QTimer.singleShot
        оттуда не срабатывал никогда: место не запоминалось, и слежка
        возвращала окно на старое место при первом же тике.
        """
        host = self._host()
        chosen = (620, 320, 520, 300)
        host._window_rect = lambda: chosen  # граница ОС: где окно стоит
        reports: list[tuple[str, threading.Thread]] = []
        host._send = lambda kind, **_fields: reports.append(
            (kind, threading.current_thread())
        )

        def gesture() -> None:
            # То, что делает обработчик окна: взялся — тащил — отпустил.
            host._user_moving = True
            host._userMovedWindow.emit()

        worker = threading.Thread(target=gesture)
        worker.start()
        worker.join()

        # Пока очередь событий не крутилась, окно всё ещё «в руке»:
        # слежка за местом не смеет вернуть его на старое место.
        assert host._user_moving is True
        assert not should_keep_in_place(
            (0, 0, 640, 360), (40, 40, 480, 270), user_moving=host._user_moving
        )

        QCoreApplication.instance().processEvents()

        assert host._geometry == {"x": 620, "y": 320, "width": 520, "height": 300}
        assert host._user_moving is False
        kinds = [kind for kind, _thread in reports]
        assert "window" in kinds, f"доклад о месте не ушёл: {kinds}"
        sender = next(thread for kind, thread in reports if kind == "window")
        assert sender is threading.main_thread(), "доклад ушёл не из потока Qt"

    def test_full_screen_requests_reach_the_qt_thread(self):
        """Двойной щелчок и Esc доезжают до приложения через поток Qt.

        На прежнем коде запись в сокет шла прямо из потока окна: Qt не
        обещает ей ничего, и просьбы терялись — двойной щелчок и Esc
        не выводили из полного экрана.
        """
        host = self._host()
        reports: list[tuple[str, threading.Thread]] = []
        host._send = lambda kind, **_fields: reports.append(
            (kind, threading.current_thread())
        )

        def clicks() -> None:
            host._fullScreenAsked.emit()
            host._leaveFullScreenAsked.emit()

        worker = threading.Thread(target=clicks)
        worker.start()
        worker.join()
        QCoreApplication.instance().processEvents()

        kinds = [kind for kind, _thread in reports]
        assert kinds == ["full_screen", "leave_full_screen"], kinds
        assert all(
            thread is threading.main_thread() for _kind, thread in reports
        ), "просьба ушла не из потока Qt"


@pytest.mark.usefixtures("player_host_owners")
class TestTheVolumeWheel:
    """Колесо мыши над окном меняет громкость.

    Обещание жило в протоколе (``ipc.WHEEL``) и в контроллере
    (``volumeStep``) с самого рождения отдельного процесса, а отправителя
    у него не было ни одного дня: mpv свой ввод не разбирает
    (``input-vo-keyboard: no``), и сообщение умирало в окне. Ни один тест
    этого не видел — все смотрели на принимающую сторону.
    """

    def test_up_is_louder_and_down_is_quieter(self):
        from mediadl.watch.player_host import WM_MOUSEWHEEL, wheel_direction

        up = 120 << 16          # шаг колеса от себя
        down = 0xFF88 << 16     # −120 знаковым словом: к себе

        assert wheel_direction(WM_MOUSEWHEEL, up, False) == 1
        assert wheel_direction(WM_MOUSEWHEEL, down, False) == -1

    def test_a_transparent_window_hears_no_wheel(self):
        """Сквозное окно не ловит колесо — оно уходит в игру под ним."""
        from mediadl.watch.player_host import WM_MOUSEWHEEL, wheel_direction

        assert wheel_direction(WM_MOUSEWHEEL, 120 << 16, True) == 0

    def test_other_messages_and_a_zero_step_are_ignored(self):
        from mediadl.watch.player_host import WM_KEYDOWN, WM_MOUSEWHEEL, wheel_direction

        assert wheel_direction(WM_KEYDOWN, 120 << 16, False) == 0
        assert wheel_direction(WM_MOUSEWHEEL, 0, False) == 0

    def test_the_wheel_reaches_the_qt_thread(self):
        """Ключевое требование: у обещания появился отправитель.

        Путь тот же, что у жеста и щелчка: сигнал из потока окна, отправка
        из потока Qt.
        """
        host = _make_host()
        reports: list[tuple[str, dict, threading.Thread]] = []
        host._send = lambda kind, **fields: reports.append(
            (kind, fields, threading.current_thread())
        )

        worker = threading.Thread(target=lambda: host._wheelTurned.emit(1))
        worker.start()
        worker.join()
        QCoreApplication.instance().processEvents()

        assert [(kind, fields.get("direction")) for kind, fields, _t in reports] == [
            ("wheel", 1)
        ], reports
        assert reports[0][2] is threading.main_thread(), "отправка не из потока Qt"
