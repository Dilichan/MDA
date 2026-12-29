"""Финальный критик 2, блок 1: страница веб-плеера Gaming Mode и её служба.

Скрипт страницы (`watch/browser_player._PLAYER_HTML`) выполняется настоящим
движком JavaScript (`node`) против настоящего HTTP-сервера `BrowserPlayer`:
настоящие `fetch`, таймеры и номера команд. Подделан только `<video>`, и он
повторяет договор HTML («Playing the media resource»), а не удобство:
`play()` у неостановленного элемента без данных впереди
(`readyState < HAVE_FUTURE_DATA`) возвращает обещание, которое ждёт
события `playing`; `pause()` и `load()` отклоняют ждущие обещания
(`AbortError`). Данные ролика, который ещё качается, кончаются на краю
скачанного — тогда `readyState` падает до `HAVE_CURRENT_DATA`.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from mediadl.watch import browser_player
from mediadl.watch.browser_player import BrowserPlayer

NODE = shutil.which("node")

# Видео по договору HTML. Ролик, который ещё качается (адрес шлюза),
# проигрывается секунду и упирается в край скачанного: дальше данных нет,
# потому что загрузка сорвалась. Готовый файл отдаёт данные сразу и всегда.
_HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const page = fs.readFileSync(process.argv[2], 'utf8');
const pageUrl = new URL(process.argv[3]);
const stalledSource = process.argv[4];

const HAVE_NOTHING = 0, HAVE_METADATA = 1, HAVE_CURRENT_DATA = 2,
      HAVE_FUTURE_DATA = 3, HAVE_ENOUGH_DATA = 4;

class Video {
  constructor() {
    this.src = ''; this.currentTime = 0; this.duration = NaN; this.paused = true;
    this.readyState = HAVE_NOTHING; this.seeking = false; this.ended = false;
    this.volume = 1; this.playbackRate = 1; this.pending = []; this.playedFor = 0;
    this.generation = 0;
  }
  rejectPending() {
    const taken = this.pending.splice(0);
    queueMicrotask(() => taken.forEach(p => p.reject(new Error('AbortError'))));
  }
  resolvePending() {
    const taken = this.pending.splice(0);
    queueMicrotask(() => taken.forEach(p => p.resolve()));
  }
  // Media element load algorithm: ждущие обещания отклоняются, элемент на паузе.
  load() {
    this.rejectPending();
    this.paused = true; this.readyState = HAVE_NOTHING; this.duration = NaN;
    this.currentTime = 0; this.playedFor = 0; this.ended = false;
    const generation = ++this.generation;
    if (!this.src) return;
    setTimeout(() => {
      if (generation !== this.generation) return;
      this.duration = 600; this.readyState = HAVE_ENOUGH_DATA;
      if (!this.paused) this.resolvePending();
    }, 50);
  }
  play() {
    return new Promise((resolve, reject) => {
      if (!this.src) { reject(new Error('NotSupportedError')); return; }
      this.pending.push({ resolve, reject });
      if (this.paused) {
        this.paused = false;
        if (this.readyState >= HAVE_FUTURE_DATA) this.resolvePending();
      } else if (this.readyState >= HAVE_FUTURE_DATA) {
        this.resolvePending();
      }
      // Иначе — «waiting»: обещание ждёт события «playing».
    });
  }
  // Internal pause steps: ждущие обещания отклоняются с AbortError.
  pause() {
    if (!this.paused) { this.paused = true; this.rejectPending(); }
  }
  tick(ms) {
    if (this.paused || this.readyState < HAVE_FUTURE_DATA) return;
    this.currentTime += ms / 1000 * this.playbackRate;
    this.playedFor += ms;
    if (this.src === stalledSource && this.playedFor >= 1000) {
      // Край скачанного: дальше данных нет — загрузка сорвалась.
      this.readyState = HAVE_CURRENT_DATA;
    }
  }
}

const video = new Video();
setInterval(() => video.tick(50), 50);

const context = vm.createContext({
  location: { pathname: pageUrl.pathname },
  document: { getElementById: () => video },
  fetch: (url, options) => fetch(new URL(url, pageUrl.origin), options),
  setInterval, setTimeout, clearInterval, clearTimeout,
  console, JSON, Math, Number, Boolean, Promise,
});
vm.runInContext(page, context);
setTimeout(() => process.exit(0), Number(process.argv[5]));
"""

GATEWAY = "http://127.0.0.1:43210/AbCdEf0123456789/media"


def _page_script() -> str:
    html = browser_player._PLAYER_HTML.decode("utf-8")
    found = re.search(r"<script>(.*?)</script>", html, re.S)
    assert found, "в странице плеера нет скрипта"
    return found.group(1)


def _wait(predicate, seconds: float) -> bool:
    from PySide6.QtCore import QCoreApplication

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


@pytest.mark.skipif(NODE is None, reason="нужен node, чтобы выполнить скрипт страницы")
def test_page_stuck_at_the_download_edge_still_opens_the_next_clip(qapp, tmp_path: Path):
    """CF2-3. Ключевое требование: страница, вставшая на краю скачанного, продолжает слушать службу.

    Что видит человек на Steam Deck: ролик комнаты ещё качается, просмотр
    дошёл до края скачанного, и видео встало («буферизация»). Сверка
    комнаты в этот момент снимает догоняющую скорость (`set_speed(1.0)` в
    `session._can_sync`) — это новая команда странице. Потом загрузка
    срывается (сон Steam Deck, обрыв Wi-Fi): служба выгружает ролик и по
    «Попробовать снова» или со следующим роликом комнаты открывает новый.
    А в Steam навсегда остаётся застывший кадр — ни повтор, ни следующий
    ролик не показываются, пока человек не выйдет из комнаты.

    Причина: `watch/browser_player.py:468` — `try{await v.play()}catch(_e){}`
    внутри `sync()` под флагом `syncing`. Обещание `play()` у вставшего
    видео ждёт данных, которых уже не будет, а пока оно ждёт, каждый
    следующий тик выходит на `if(syncing)return` (`browser_player.py:458`):
    страница не отправляет отчётов и не видит ни выгрузки, ни нового
    источника.
    """
    following = tmp_path / "следующий.mp4"
    following.write_bytes(b"\x00" * 4096)

    player = BrowserPlayer()
    assert player.start()
    reports: list[dict] = []
    exchange = player.exchange_report

    def counted(report):
        reports.append(dict(report))
        return exchange(report)

    player.exchange_report = counted  # type: ignore[method-assign]

    page = tmp_path / "page.js"
    page.write_text(_page_script(), encoding="utf-8")
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    node = subprocess.Popen(
        [NODE or "node", str(harness), str(page), player.page_url, GATEWAY, "30000"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        # Комната включила ролик, который ещё качается: страница его открыла.
        player.load(GATEWAY)
        assert _wait(lambda: player.ready_to_play, 5), "страница не открыла ролик со шлюза"
        # Все готовы — комната играет; сверка догоняет комнату скоростью.
        player.set_paused(False)
        player.set_speed(1.05)
        # Просмотр дошёл до края скачанного — страница докладывает буферизацию.
        assert _wait(lambda: player.buffering, 5), "страница не доложила о буферизации"
        # Сверка видит буферизацию и снимает догоняющую скорость.
        player.set_speed(1.0)
        time.sleep(1.0)
        # Загрузка сорвалась: служба выгружает ролик (`_on_download_failed`).
        player.unload()
        time.sleep(0.5)
        # «Попробовать снова» / следующий ролик комнаты: файл уже на диске.
        reported_before = len(reports)
        player.load(str(following))
        revision = player.web_state()["sourceRevision"]

        opened = _wait(lambda: player.ready_to_play, 5)
        later = reports[reported_before:]
        assert opened, (
            "служба выгрузила застрявший ролик и открыла следующий, а страница "
            f"так его и не открыла: за 5 с отчётов {len(later)}, последний о "
            f"источнике {reports[-1].get('sourceRevision') if reports else '—'} "
            f"при нынешнем {revision}. Страница ждёт `await v.play()` у вставшего "
            "видео и выходит из каждого тика на `if(syncing)return`"
        )
    finally:
        node.kill()
        node.wait(timeout=5)
        player.stop()
