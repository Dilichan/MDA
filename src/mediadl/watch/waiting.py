"""Кого комната ждёт перед стартом — и кто из ждущих завис.

Комната не начинает, пока кто-то ещё качает: присоединившемуся через
десять минут смотреть будет нечего, а перематывать назад ради него —
значит испортить вечер остальным. Плата за это правило известна: один
зависший участник останавливает всех.

Кого ждать, решает сервер: его барьер не запустит комнату, пока у
участника нет окна нынешней позиции, и он же помнит, кого хозяин велел не
ждать. Приложение показывает его ответ — поле ``awaited`` у участника — и
своего списка не сочиняет. Пока оно считало ожидание само, списки
расходились с барьером: после перемотки сервер снова ждал отставшего, а
хозяин его не видел и сдвинуть комнату не мог.

Своё у приложения одно — терпение. Делить приходится не на быстрых и
медленных, а на идущих и вставших. Медленный интернет не наказывается:
пока доля растёт хоть на процент, ждём сколько угодно. Перестаём ждать
того, у кого она не сдвинулась за полторы минуты, — это уже не медленно,
это никак. Перестать ждать может только хозяин, поэтому его приложение
говорит серверу «не ждать» (`release`), когда кроме вставших ждать некого.

Часы идут, только пока есть что качать. Хозяин пережимает свой файл
минутами, и всё это время у остальных ноль скачанного — не потому что
они встали, а потому что файла ещё нет на сервере.

Модуль не знает ни про Qt, ни про сеть: на входе список участников, каким
его прислала комната, на выходе — кого ждём и пора ли отпустить вставших.
"""

from __future__ import annotations

from typing import Any

from mediadl.watch import protocol

# Сколько терпеть участника, у которого доля стоит на месте. Полторы
# минуты — это заметно больше любой заминки: пауза между попытками
# скачивания, разбор страницы, переход к следующей ступени формата.
STALL_LIMIT_SEC = 90.0


class WaitList:
    """Кого ждёт сервер и кто из них при этом завис."""

    def __init__(self, limit: float = STALL_LIMIT_SEC) -> None:
        self._limit = limit
        # Участник → его доля и когда она в последний раз менялась.
        self._seen: dict[str, tuple[float, float]] = {}
        # У кого доля стоит дольше предела.
        self._given_up: set[str] = set()
        # Кого уже отпустили у сервера: второе «не ждать» тем же не шлём.
        self._released: set[str] = set()
        # Барьер, для которого отпускали: у нового их придётся отпустить снова.
        self._barrier = 0
        self._me = ""
        self._awaited: list[dict[str, Any]] = []

    @property
    def awaited(self) -> list[dict[str, Any]]:
        """Участники, которых комната ждёт прямо сейчас — со слов сервера."""
        return self._awaited

    @property
    def stalled(self) -> frozenset[str]:
        """Те, у кого доля стоит дольше предела, — ещё до того, как их отпустили."""
        return frozenset(self._given_up)

    @property
    def release_due(self) -> bool:
        """Ждём одних вставших — пора сказать серверу «не ждать».

        Пока кто-то ещё качает, отпускать нельзя: «не ждать» у сервера одно
        на всех неготовых и отпустило бы заодно и того, кто качает.
        """
        waiting = {str(member.get("id")) for member in self._awaited}
        return bool(waiting) and waiting <= self._given_up and not waiting <= self._released

    def release(self) -> list[str]:
        """Отпустить вставших. Возвращает имена — кроме своего — для объявления."""
        names = [
            str(member.get("name") or protocol.DEFAULT_NAME)
            for member in self._awaited
            if str(member.get("id")) not in self._released and member.get("id") != self._me
        ]
        self._released |= {str(member.get("id")) for member in self._awaited}
        return names

    def update(
        self,
        members: list[dict[str, Any]],
        now: float,
        *,
        clip_ready: bool = True,
        me: str = "",
        counting: bool = True,
        barrier: int = 0,
    ) -> list[str]:
        """Принять свежий список. Возвращает имена тех, у кого загрузка встала.

        ``me`` — свой идентификатор. О себе в этом списке не говорим: свою
        загрузку человек видит на своей полосе, а «Больше не ждём» с его
        же именем читается как «от ролика отказались» — и он отказывался.

        Вызывается и по приходу списка, и по таймеру: участник, у которого
        всё встало, новых сообщений не шлёт — и без часов его зависание
        осталось бы незамеченным ровно до конца вечера.

        ``clip_ready`` — есть ли что качать. Пока владелец пережимает файл
        у себя, на сервере его нет: все стоят на нуле не потому, что
        зависли, а потому что качать нечего. Часы в это время не идут —
        иначе комната объявляла «загрузка стоит на месте» за пять минут
        до того, как появлялось, чему стоять.

        ``counting`` — связь с сервером есть. Без неё доли не обновляются,
        и застывшая доля ничего не говорит: список показывается, но
        встать не может никто. Когда связь вернётся, часы пускают заново
        (`restart_clocks`).

        ``barrier`` — номер нынешнего барьера. «Не ждать» сервер применяет
        только к своему барьеру: отпущенные для прежнего ждутся снова, и
        отпускать их надо заново — иначе комната стояла бы вечно, а
        хозяину уже сказали «больше не ждём».
        """
        if not clip_ready:
            self.reset()
            return []
        if barrier != self._barrier:
            self._barrier = barrier
            self._released.clear()

        self._me = me
        alive: set[str] = set()
        stopped: list[str] = []
        awaited: list[dict[str, Any]] = []

        for member in members:
            peer_id = str(member.get("id") or "")
            if not peer_id:
                continue
            alive.add(peer_id)

            if not member.get("awaited"):
                # Готов, отказался, пропущен хозяином — сервер его не ждёт,
                # и отсчёт для него начнётся заново, если ждать снова придётся.
                self._forget(peer_id)
                continue

            share = float(member.get("downloadShare") or -1.0)
            known = self._seen.get(peer_id)
            if known is None or known[0] != share:
                self._seen[peer_id] = (share, now)
                self._given_up.discard(peer_id)
                self._released.discard(peer_id)
            elif counting and now - known[1] >= self._limit and peer_id not in self._given_up:
                self._given_up.add(peer_id)
                if peer_id != me:
                    stopped.append(str(member.get("name") or protocol.DEFAULT_NAME))
            awaited.append(member)

        # Вышедшего ждать нечего, а вернувшийся начинает с чистого листа.
        self._seen = {key: value for key, value in self._seen.items() if key in alive}
        self._given_up &= alive
        self._released &= alive
        self._awaited = awaited
        return stopped

    def restart_clocks(self, now: float) -> None:
        """Связь вернулась: сколько доли стояли без нас, мы не видели.

        Без связи доли не обновляются, и по часам встали бы все сразу —
        и те, кто всё это время качал. Отсчёт идёт заново с этой секунды.
        «Не ждать», ушедшее в умиравшее соединение, могло не дойти: кого
        отпустили до обрыва, отпустим снова, если сервер их ещё ждёт.
        """
        self._seen = {peer_id: (share, now) for peer_id, (share, _since) in self._seen.items()}
        self._released.clear()

    def reset(self) -> None:
        """Новый ролик — новый отсчёт для всех."""
        self._seen.clear()
        self._given_up.clear()
        self._released.clear()
        self._awaited = []

    def _forget(self, peer_id: str) -> None:
        self._seen.pop(peer_id, None)
        self._given_up.discard(peer_id)
        self._released.discard(peer_id)
