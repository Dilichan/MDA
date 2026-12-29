"""Финальный критик 3: страница веб-плеера Gaming Mode и её служба.

Скрипт страницы (`watch/browser_player._PLAYER_HTML`) выполняется настоящим
движком JavaScript (`node`) против настоящего HTTP-сервера `BrowserPlayer`:
настоящие `fetch`, таймеры и номера команд. Подделан только `<video>`, и он
повторяет договор HTML: запись `currentTime` — это перемотка («seeking»),
у готового локального файла данные есть сразу (`HAVE_ENOUGH_DATA`), пока
элемент не на паузе, время идёт со скоростью `playbackRate`.

Каждая запись в `currentTime` пишется в журнал перемоток — по нему видно,
перематывала ли страница видео без приказа службы.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from mediadl.watch import browser_player
from mediadl.watch.browser_player import BrowserPlayer

NODE = shutil.which("node")

_HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const page = fs.readFileSync(process.argv[2], 'utf8');
const pageUrl = new URL(process.argv[3]);
const seeksLog = process.argv[4];

const HAVE_NOTHING = 0, HAVE_ENOUGH_DATA = 4;
const started = Date.now();

class Video {
  constructor() {
    this.src = ''; this._time = 0; this.duration = NaN; this.paused = true;
    this.readyState = HAVE_NOTHING; this.seeking = false; this.ended = false;
    this.volume = 1; this.playbackRate = 1; this.generation = 0;
  }
  // Запись currentTime по HTML — перемотка: «seeking», затем «seeked».
  get currentTime() { return this._time; }
  set currentTime(value) {
    fs.appendFileSync(seeksLog, JSON.stringify(
      { at: Date.now() - started, from: this._time, to: value }) + '\n');
    this._time = value; this.seeking = true;
    setTimeout(() => { this.seeking = false; }, 30);
  }
  // Media element load algorithm: элемент на паузе, данных ещё нет.
  load() {
    this.paused = true; this.readyState = HAVE_NOTHING; this.duration = NaN;
    this._time = 0; this.ended = false;
    const generation = ++this.generation;
    if (!this.src) return;
    setTimeout(() => {
      if (generation !== this.generation) return;
      this.duration = 1500; this.readyState = HAVE_ENOUGH_DATA;
    }, 50);
  }
  play() {
    if (!this.src) return Promise.reject(new Error('NotSupportedError'));
    this.paused = false;
    return Promise.resolve();
  }
  pause() { this.paused = true; }
  tick(ms) {
    if (this.paused || this.seeking || this.readyState < HAVE_ENOUGH_DATA) return;
    this._time += ms / 1000 * this.playbackRate;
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
def test_dragging_the_volume_slider_does_not_throw_the_room_video_back(qapp, tmp_path: Path):
    """CF3-1. Ключевое требование: громкость меняется, а видео комнаты идёт дальше.

    Что видит человек на Steam Deck: в Gaming Mode идёт ролик комнаты. Он
    открывает панель MDA и ведёт ползунок громкости. Пока палец едет,
    видео в Steam прыгает назад — к месту, где он взялся за ползунок, — и
    снова, и снова; отпустил — комната перематывает его вперёд, догоняя.

    Причина: `watch/browser_player.py` — решение «перемотать» страница
    принимает по разнице во времени, а не по факту приказа. Каждая команда
    службы, даже громкость (`set_volume` → `_bump`), несёт `position`, и
    страница при любой новой команде ставит `v.currentTime=s.position`,
    если разница больше 0,75 с (`_PLAYER_HTML`, `browser_player.py:467`).
    А `position` службы — из последнего ПРИНЯТОГО отчёта: отчёт с прежним
    номером команды отвергается (`_accept_report_locked`,
    `browser_player.py:288-297`), и пока команды
    идут чаще опроса (ползунок шлёт `room.volume` на каждое движение,
    `linux/decky/src/index.tsx`), ни один отчёт не принимается — место
    службы застывает на начале движения, и страница возвращает видео туда.
    Факт, который должен решать, — приказ перемотать (сама перемотка
    службы), а не расхождение доклада, который старше команды.
    """
    clip = tmp_path / "серия.mp4"
    clip.write_bytes(b"\x00" * 4096)

    player = BrowserPlayer()
    assert player.start()
    page = tmp_path / "page.js"
    page.write_text(_page_script(), encoding="utf-8")
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    seeks_log = tmp_path / "seeks.jsonl"
    seeks_log.write_text("", encoding="utf-8")
    node = subprocess.Popen(
        [NODE or "node", str(harness), str(page), player.page_url, str(seeks_log), "12000"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        # Комната включила скачанный ролик и играет его.
        player.load(str(clip))
        assert _wait(lambda: player.ready_to_play, 5), "страница не открыла ролик"
        player.set_paused(False)
        assert _wait(lambda: player.position >= 2.0, 6), "ролик не пошёл"

        # Человек ведёт ползунок громкости в панели: команда на каждое
        # движение, по десять в секунду, две с половиной секунды.
        seen_before = len(seeks_log.read_text(encoding="utf-8").splitlines())
        position_at_grab = player.position
        for step in range(25):
            player.set_volume(60 - step)
            time.sleep(0.1)
        # Отпустил: ещё полсекунды на последние обмены.
        time.sleep(0.5)

        lines = seeks_log.read_text(encoding="utf-8").splitlines()[seen_before:]
        thrown_back = [
            entry for entry in map(json.loads, lines)
            if entry["to"] < entry["from"] - 0.5
        ]
        assert not thrown_back, (
            "служба не приказывала перематывать — только меняла громкость, а "
            f"страница отмотала видео назад {len(thrown_back)} раз(а): "
            + ", ".join(f"{e['from']:.2f} → {e['to']:.2f} с" for e in thrown_back[:5])
            + f". Взялся за ползунок на {position_at_grab:.2f} с. Каждая команда "
            "несёт место из последнего принятого отчёта, а отчёты с прежним "
            "номером команды отвергаются — место службы застыло"
        )
    finally:
        node.kill()
        node.wait(timeout=5)
        player.stop()
