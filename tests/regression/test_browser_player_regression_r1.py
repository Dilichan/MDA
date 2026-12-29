"""Исправления финального критика 1: веб-плеер Gaming Mode.

`BrowserPlayer` — проигрыватель службы MDA без окна: видео показывает
Chromium внутри Steam по локальной странице. Проверяется, что страница
получает ролик, который ещё качается (адрес шлюза фрагментов на loopback),
но никогда — чужой адрес, и что страница без ролика не дёргает службу пять
раз в секунду.

Скрипт страницы выполняется настоящим движком JavaScript (`node`) с
поддельными `fetch`, таймерами и элементом `<video>`; время виртуальное.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from mediadl.watch import browser_player
from mediadl.watch.browser_player import BrowserPlayer

STREAM = "http://127.0.0.1:43210/media/0123456789abcdef/serial.mp4"


@pytest.fixture
def player(qapp):
    made = BrowserPlayer()
    assert made.start()
    try:
        yield made
    finally:
        made.stop()


def test_a_clip_still_downloading_is_shown_from_the_loopback_gateway(player):
    """Ключевое требование: ролик комнаты, который ещё качается, страница открывает сама.

    Что видит человек на Steam Deck: участник загрузил ролик в комнату,
    служба качает его фрагментами и отдаёт плееру адрес шлюза
    (`http://127.0.0.1:<порт>/…`) — а окно в Steam пустое и «Локальная
    копия ролика не найдена». Где правка: `watch/browser_player.load`,
    `loopback_stream`.
    """
    failures: list[str] = []
    player.failed.connect(failures.append)

    player.load(STREAM)

    assert failures == [], f"адрес шлюза фрагментов отвергнут: {failures}"
    assert player.has_source
    assert player.web_state()["source"] == STREAM

    player.unload()

    assert not player.has_source
    assert player.web_state()["source"] == "", "после выгрузки страница всё ещё видит ролик"


@pytest.mark.parametrize(
    "address",
    [
        "http://example.com/media/serial.mp4",
        "https://127.0.0.1:43210/media/serial.mp4",
        "http://localhost:43210/media/serial.mp4",
        "http://192.0.2.10:43210/media/serial.mp4",
    ],
    ids=["чужой сайт", "https на loopback", "localhost", "адрес в сети"],
)
def test_the_page_is_never_pointed_at_anything_but_our_loopback(player, address):
    """Ключевое требование: страница Steam открывает только loopback этой машины.

    Chromium Steam сам пойдёт по любому адресу, который получит страница.
    Чужой адрес — это запросы с Steam Deck туда, куда человек не просил,
    `localhost` может разрешиться не в 127.0.0.1, а https шлюз не отдаёт.
    Где правка: `watch/browser_player.loopback_stream`.
    """
    failures: list[str] = []
    player.failed.connect(failures.append)

    player.load(address)

    assert failures, f"адрес {address!r} принят как источник страницы"
    assert not player.has_source
    assert player.web_state()["source"] == ""


# ------------------------------------------------- частота опроса страницы

_HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const page = fs.readFileSync(process.argv[2], 'utf8');

let now = 0;
let nextId = 1;
const timers = [];
const addTimer = (fn, ms, repeat) => {
  const period = Math.max(1, Number(ms) || 0);
  const id = nextId++;
  timers.push({ id, fn, period, at: now + period, repeat });
  return id;
};
const clearTimer = (id) => {
  const index = timers.findIndex((t) => t.id === id);
  if (index >= 0) timers.splice(index, 1);
};

// Служба: снимок, который отдаёт /report/<token>.
const service = { command: 1, sourceRevision: 1, source: '', position: 0,
  paused: true, speed: 1, volume: 0.6, visible: false };
const polls = [];
const fetchFake = async (url, options) => {
  polls.push({ at: now, url: String(url), method: (options && options.method) || 'GET' });
  const snapshot = JSON.parse(JSON.stringify(service));
  return { json: async () => snapshot };
};
const video = { currentTime: 0, duration: NaN, paused: true, readyState: 0,
  seeking: false, ended: false, volume: 1, playbackRate: 1, src: '',
  load() {}, pause() { this.paused = true; },
  play() { this.paused = false; return Promise.resolve(); } };

const context = vm.createContext({
  location: { pathname: '/room/TOKEN/' },
  document: { getElementById: () => video },
  fetch: fetchFake,
  setInterval: (fn, ms) => addTimer(fn, ms, true),
  setTimeout: (fn, ms) => addTimer(fn, ms, false),
  clearInterval: clearTimer,
  clearTimeout: clearTimer,
  console, JSON, Math, Number, Boolean, Promise,
});

const flush = async () => {
  for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve));
};
const runUntil = async (end) => {
  await flush();
  for (;;) {
    timers.sort((a, b) => a.at - b.at);
    const timer = timers[0];
    if (!timer || timer.at > end) { now = end; return; }
    now = timer.at;
    if (timer.repeat) timer.at += timer.period; else timers.shift();
    timer.fn();
    await flush();
  }
};

(async () => {
  vm.runInContext(page, context);
  await runUntil(10000);
  const idle = polls.filter((p) => p.at <= 10000).length;

  // Служба получила ролик: страница должна заметить его и ускориться.
  service.sourceRevision = 2;
  service.source = process.argv[3];
  service.command = 2;
  await runUntil(20000);
  const after = polls.filter((p) => p.at > 10000);
  const noticed = after.find((p) => p.at > 10000);
  const busy = polls.filter((p) => p.at > 11000 && p.at <= 20000).length;
  console.log(JSON.stringify({
    idle,
    firstAfterSource: noticed ? noticed.at - 10000 : null,
    busy,
    shown: video.src,
    targets: [...new Set(polls.map((p) => `${p.method} ${p.url}`))],
  }));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _page_script() -> str:
    html = browser_player._PLAYER_HTML.decode("utf-8")
    found = re.search(r"<script>(.*?)</script>", html, re.S)
    assert found, "в странице плеера нет скрипта"
    return found.group(1)


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node, чтобы выполнить скрипт страницы")
def test_the_page_without_a_clip_asks_the_service_once_a_second(tmp_path: Path):
    """Ключевое требование: страница без ролика опрашивает службу раз в секунду, а не пять.

    Что видит человек: Steam Deck в Gaming Mode с открытым плагином MDA и
    пустой комнатой — Chromium Steam и служба MDA просыпаются пять раз в
    секунду ради ответа «ролика нет», батарея тает впустую. С роликом
    опрос остаётся частым (пауза и перемотка доходят за доли секунды), и
    появившийся ролик страница замечает не позже чем через секунду. Где
    правка: `watch/browser_player._PLAYER_HTML`.
    """
    page = tmp_path / "page.js"
    page.write_text(_page_script(), encoding="utf-8")
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")

    result = subprocess.run(
        [shutil.which("node") or "node", str(harness), str(page), STREAM],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.strip().splitlines()[-1])

    assert seen["targets"] == ["POST /report/TOKEN"], seen["targets"]
    assert 10 <= seen["idle"] <= 12, (
        f"без ролика страница опросила службу {seen['idle']} раз за 10 секунд "
        "вместо раза в секунду"
    )
    assert seen["firstAfterSource"] is not None and seen["firstAfterSource"] <= 1000, (
        f"появившийся ролик страница заметила через {seen['firstAfterSource']} мс"
    )
    assert seen["shown"] == STREAM, "страница не открыла появившийся ролик"
    assert seen["busy"] >= 40, (
        f"с роликом страница опрашивает службу только {seen['busy']} раз за 9 секунд: "
        "пауза и перемотка дойдут с опозданием"
    )
