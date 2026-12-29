# Сторонние компоненты MDA

Исходный код MDA распространяется по лицензии [MIT](LICENSE). Готовые сборки
содержат независимые компоненты, которые остаются под собственными лицензиями.
Этот файл — указатель на версии, лицензии и соответствующие исходники; он не
заменяет условия самих лицензий.

## Компоненты настольных сборок

| Компонент | Используемая версия | Лицензия | Исходники и условия |
|---|---:|---|---|
| Python (интерпретатор внутри сборки) | 3.12 | PSF License 2.0 | https://github.com/python/cpython |
| PySide6 / Qt for Python | 6.7–6.9 | LGPL-3.0 / GPL | https://code.qt.io/cgit/pyside/pyside-setup.git/ |
| Material Symbols Outlined (подмножество шрифта значков) | 2.973 | Apache-2.0, текст рядом со шрифтом: `src/mediadl/resources/themes/default/fonts/LICENSE-material-symbols.txt` | https://github.com/google/material-design-icons |
| FFmpeg (Windows, Gyan essentials) | 9.0.2 | GPL-3.0-or-later для поставляемой сборки | https://github.com/FFmpeg/FFmpeg/tree/n9.0.2 |
| FFmpeg (Linux, BtbN `linux64-gpl`) | 9.0.2 | GPL-3.0-or-later для поставляемой сборки | https://github.com/BtbN/FFmpeg-Builds |
| libmpv / mpv (Windows) | закреплённая LGPL-сборка из `components.json` | LGPL-2.1-or-later | https://github.com/mpv-player/mpv |
| libmpv / mpv (Linux) | 0.35.1, собрана из исходников в `linux/build/Dockerfile` | GPL-2.0-or-later (сборка без `-Dgpl=false`) | https://github.com/mpv-player/mpv/tree/v0.35.1 |
| Библиотеки Linux-сборки: FFmpeg 4.4 для libmpv, libass, libva и другие из Ubuntu 22.04 | версии пакетов Ubuntu 22.04 | по пакетам Ubuntu (LGPL/GPL/MIT и др.) | исходники: `apt-get source <пакет>` в образе `linux/build/Dockerfile` |
| AppImage runtime type-2 и appimagetool (только упаковка Linux) | runtime 20251108, appimagetool 1.9.1 | MIT | https://github.com/AppImage/type2-runtime |
| yt-dlp | 2026.10.21, вариант MDA-security1 | Unlicense для yt-dlp; встроенные библиотеки — по своим лицензиям | https://github.com/yt-dlp/yt-dlp/tree/6ccd977303412151ee23352c6257dd658ffc1987 |
| Deno | 2.9.7 | MIT | https://github.com/denoland/deno |
| pydantic и pydantic-settings | диапазоны из `pyproject.toml` | MIT | https://github.com/pydantic/pydantic |
| platformdirs | диапазон из `pyproject.toml` | MIT | https://github.com/tox-dev/platformdirs |
| Paramiko | диапазон из `pyproject.toml` | LGPL-2.1 | https://github.com/paramiko/paramiko |
| cryptography (зависимость Paramiko) | разрешённая lock/installer версия | Apache-2.0 OR BSD-3-Clause | https://github.com/pyca/cryptography |
| PyInstaller (только упаковка) | диапазон из `pyproject.toml` | GPL-2.0-or-later с исключением для собранных приложений | https://github.com/pyinstaller/pyinstaller |

Точные URL, версии и SHA-256 внешних бинарных компонентов закреплены в
[`packaging/components.json`](packaging/components.json). Скрипты сборки
скачивают их из указанных источников и проверяют контрольные суммы.

У защищённой сборки yt-dlp точные wheels закреплены в
[`packaging/ytdlp-build.json`](packaging/ytdlp-build.json). Исполняемый файл
содержит `THIRD_PARTY_LICENSES.txt` и тексты лицензий встроенных библиотек;
те же уведомления, исходники yt-dlp и рецепт приложены к
[выпуску компонента](https://github.com/Dilichan/MDA/releases/tag/yt-dlp-2026.10.21-mda1).

## Сервер комнат

Код сервера (`server/`) — MIT. Приложение ставит его на VPS вместе с
единственной зависимостью aiohttp (Apache-2.0, https://github.com/aio-libs/aiohttp),
которая скачивается на сервере через pip и в сборки приложения не входит.

## Decky

Плагин MDA — MIT. Его JavaScript-зависимости и закреплённый lock-файл находятся
в [`linux/decky`](linux/decky); сведения об их лицензиях сохраняются пакетным
менеджером и соответствующими upstream-проектами.

Если вы распространяете изменённую сборку, проверьте лицензии выбранных вами
версий заново и приложите требуемые тексты лицензий и предложения исходного
кода. В частности, вариант FFmpeg с пометкой `gpl` нельзя описывать как чисто
LGPL-компонент.
