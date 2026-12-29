# Завершённые задачи MDA

Единственный реестр закрытых задач. Кодовая задача попадает сюда только
после реализации, независимой проверки сценария и успешного прогона.
Проверка существующего поведения закрывается измерением или воспроизведением
без изменения кода.
Отменённые владельцем задачи хранятся с явной отметкой «Отменено»;
это не означает реализацию функции.
Результаты автоматических проверок находятся в записях ниже и evidence.
Исторические ожидания ручного прогона больше не являются задачами;
очередь устройств упразднена решением владельца 26.10.2026.
История подробно хранится в Git; здесь записан итог и способ
повторить доказательство. Актуальная очередь — в [TASKS_OPEN.md](TASKS_OPEN.md).

## FFmpeg: изоляция кодирования скачанного видео — 29.12.2026

`DownloadWorker` изолирует программное кодирование MP4 (`a3d1371`),
WebM, MKV и MOV (`dce3074`). Отказ VP9 завершает преобразование после
одной попытки. Независимый сценарий на `2d00da8` и `a3d1371` подтвердил
запуски вне песочницы и повтор после реального отказа VP9. На снимке
`5ffccaa` все девять вариантов получили точный вход и отдельный выход
по нативной политике. Подтверждены LPAC-токен с нулём capabilities и Job
на Windows, дополнительный seccomp-фильтр на Linux, полное декодирование,
размеры, кодеки, `faststart` и идентичность декодированных кадров при
копировании видео. Отказ и отмена живого FFmpeg сохранили старые файлы.

В Windows AMD AMF использует профиль LPAC с `registryRead` (`2753ed9`).
На `5ffccaa` аппаратные попытки с масштабированием и без него запускались
без LPAC. Обе ветки на `2753ed9` использовали одну capability и дали
декодируемый результат. При отказе реального AMF из-за заведомо неверного
имени устройства последовал один LPAC cap0 запуск libx264. На 192×108
драйвер отказал на обеих ревизиях. На проверяемой сборке файл сохранил
защищённый CPU-повтор.

Независимый прогон: Windows 5 PASS, Linux Docker 3 PASS и 2 SKIP для
Windows AMF. Регрессии: по 191 PASS и 2 SKIP на каждой платформе, сценарии
с `MDA_REGRESSION_AUDIO_SOURCE` требуют исходный VFW/MKV. Сценарий
`build/qa-media-containers/test_media_qa.py` запускается штатными runner.
Для повтора разложите `git archive` ревизий `2d00da8`, `a3d1371`, `5ffccaa`
и `2753ed9` в одноимённые подкаталоги `build/qa-media-containers`.

## Остатки среды разработки после переноса — 29.12.2026

- Устаревшая metadata editable-пакета. `src/media_downloader.egg-info`
  отсутствует. `python -m pip check` в окружении `MDA_git` подтвердил
  согласованность установленных зависимостей.
- Кеш deployment helper. Проверка точного пути
  `server/deploy/__pycache__/runtime.cpython-312.pyc` подтвердила его отсутствие.
- Остатки сборочных копий. Каталоги `.claude/worktrees/sec1322` и `r1331`
  отсутствуют. `git worktree list --porcelain` показывает только `MDA_git`.

Точные пути проверены также в остатке старой папки `download_all`. Временные
архивы миграции удалены по команде владельца.

## Исходники и выпуски в Dilichan/MDA — 29.12.2026

В корень основной рабочей копии импортирован снимок `a640bfc` из
`MDA_git/source` поверх истории выпусков `Dilichan/MDA` (`7c39ec1`). README,
метаданные пакета и шаблон обращения ведут в `Dilichan/MDA`. Publisher
помещает ссылки на установщики и контрольные суммы в заметки выпуска.
Проверки обновлений на Windows дали 28 PASS и 1 SKIP для локального ключа
издателя. История `download_all` со всеми ветками и четырьмя stash сохранена
в локальном bundle. Выпуск 1.35.0 (сборка 142) сохранил свои файлы.

## Перенос рабочей копии в MDA_git — 28.12.2026

В `MDA_git/source` создан отдельный локальный Git без remote. Дерево
начального коммита `3c7b07b` совпадает со снимком 895 файлов на `73f91ea`.
Прежние коммиты в новый Git не импортированы. Проверка Gitleaks с
отключённой сетью нашла одну тестовую строку проверки маскировки журналов.

Публичная копия релизов локально исключает `/source/`. Из вложенной
копии publisher выбирает родительский репозиторий и отклоняет путь
к исходникам до загрузки ключа. Из прежней папки перенесены четыре
готовых файла сборки со сверкой SHA-256. Прогон Wayland, плеера и
обновлений в новой папке дал 82 PASS и 1 SKIP для локального ключа
издателя, который не монтируется в контейнер. Выпуск не публиковался.

## Тестовый стенд Wayland без Steam Deck — 28.12.2026

К `scripts/test_linux.ps1` добавлен `-Wayland`. Опциональный Docker target
поднимает Weston с программным рендером, XWayland и виртуальный выход
PulseAudio. Рабочая копия монтируется только для чтения. Готовность
проверяется подключением к XWayland и звуковому устройству. Абсолютный
путь Wayland-сокета сохраняет подключение после смены `XDG_RUNTIME_DIR`
в проверках приложения.

Адресный прогон окна, горячих клавиш и медиаканала дал 50 PASS.
Отдельное живое воспроизведение подтвердило Qt Wayland на стороне
приложения, видимое окно плеера в XWayland, аудиопоток PulseAudio и
завершение принадлежащего приложению процесса с кодом 0. Логи в
`build/codex-dependencies/wayland-runner-final.log` и
`wayland-player-audio-smoke.log`. Команда в [STEAM_DECK_DEV.md](STEAM_DECK_DEV.md).

Расширенный прогон Wayland и Decky дал 79 PASS и 1 SKIP из-за
отсутствия необязательного снимка старого клиента. Сценарии текущего
плагина с подменой Steam API прошли. Стандартный Docker-прогон Xvfb
для службы Decky и медиаканала дал 41 PASS.

## FFmpeg: изоляция локальной аудиоконвертации — 28.12.2026

Baseline `b112503`. `ConversionWorker` извлекает звук через точный вход и
выход native FFmpeg. Явные muxer сохраняют MP3, M4A, AAC, Opus, Ogg, WAV и
FLAC. FFmpeg пишет в отдельный временный файл приложения. Затем родитель
копирует готовый результат в удерживаемый inode, который зарегистрирован
для восстановления и публикации. Отмена действует между блоками копирования.

Все семь форматов полностью декодированы в Windows LPAC и Linux Docker.
Реальный worker на обеих ОС опубликовал MP3 и сохранил идентификатор
зарезервированного файла до публикации. Временный выход был убран.
Адресный набор конвертации, публикации и FFmpeg: Windows 104 PASS / 4 SKIP,
Linux 106 PASS / 2 SKIP. Диагностика в `build/codex-dependencies/`:
`native-audio-output-formats.py` и `local-conversion-audio-boundary.py`.

## FFmpeg: изолированный AMD AMF на Windows — 28.12.2026

Baseline `f42e1b6`. На этой машине обычный AMD D3D11/AMF работал, а cap0
LPAC не видел адаптер. Нативный Windows AMF для подготовки комнаты теперь
получает один `registryRead`, явный AMD D3D11 device и загрузку кадра NV12.
Проверен фактический LPAC токен и запрет дочерних процессов. FFprobe,
программный CPU-повтор и copy-remux используют cap0.

- Реальный AMD AMF подготовил 12 секунд 4K→1440p с аудио и `mov_text`.
  Отдельный HEVC Main10 HDR→H.264 SDR подтвердил BT.709, faststart и полный
  декод. При контролируемом отказе настройки AMF программа повторила
  подготовку через изолированный libx264.
- С `registryRead` чёрный ящик отказал в чтении и записи чужого файла и
  запуске потомка. Loopback вернул Winsock 10013, запрос до сервера не
  дошёл. Нативный процесс получил отказ COM до получения интерфейса
  микрофона. Корень и вложенный раздел private registry разрешали чтение,
  операции записи, удаления и смены прав получили WinError 5. Исходная
  проверка реестра отдельно ожидает cap0, её ожидание сохранено.
- Регрессии: Windows 91 PASS, Linux 69 PASS / 2 SKIP. Диагностика в
  `build/codex-dependencies/room-publisher-amf-windows-*.log`,
  `room-amf-hdr-windows.log` и `room-amf-registry-only-*.log`.

## FFprobe: изоляция локальных входов приложения — 28.12.2026

Baseline `566b6f9`. Локальный выбор дорожек, анализ конвертации, worker
конвертации, default `Converter` и `DownloadWorker` используют уже проверенную
нативную политику `LocalMediaProbe`. FFprobe получает точный seekable
readonly файл и ограниченный JSON. На Windows подходит cap0 LPAC, в Linux —
Landlock/seccomp. Поиск данных комнаты продолжает использовать тот же guard.

Пять реальных путей и выборка битрейтов на Windows и Linux передали
точный дескриптор, получили полные метаданные и освободили процессы.
Прогон владения, конвертера, загрузчика, дорожек и FFmpeg: Windows 168
PASS / 4 SKIP, Linux 170 PASS / 2 SKIP. Сценарий в
`build/codex-dependencies/local-app-ffprobe-boundary.py`.

## FFmpeg: изолированное перекодирование звука комнаты — 28.12.2026

Baseline `1717b50`. Подготовка видео комнаты с копированием H.264 и
перекодированием выбранной аудиодорожки теперь запускает тот же native
encode режим с точным входом, точным выходом и CPU-бюджетом. Для AAC
ввод не получает CPU-фильтры и ограничения потоков libx264.

На Windows и Linux реальный `PersonalVideoPublisher` с E-AC-3 5.1
собрал stereo AAC, сохранив хэш копируемых видеопакетов. Проверены
оба варианта, без субтитров и с коротким ASS в `mov_text`, при полной
длительности звука и видео. Результаты декодированы целиком. Адресный
набор FFmpeg и подготовки: на каждой ОС 94 PASS / 2 SKIP. Сценарий
в `build/codex-dependencies/room-publisher-cpu-encode.py`, журналы
`room-publisher-aac-*.log`.

## FFmpeg: раздельные демультиплексоры для субтитров в песочнице — 28.12.2026

Baseline `b28c0e3`. Два Windows входа через один `fd:` делили позицию,
второй вход завершался `Invalid data found`. Родитель теперь открывает
тот же файл дважды и передаёт stderr для прогресса и диагностики.
Windows проверяет равенство identity файла и различие файловых объектов
перед запуском cap0 LPAC, затем наследует только права чтения. На Linux
оба входа отдельно открывают разрешённый `/proc/self/fd/0`. Каждый
demuxer читает один и тот же файл с собственной позицией.

- Реальное приложение на Windows и Linux: `libx264` и copy-remux
  сохранили `mov_text` на выбранном языке и 12 секунд звука и видео при
  более коротком субтитре. Оба результата полностью декодированы.
- Windows отклонил другой файл и дубликат общего курсора до создания
  выходного файла. В двух сценариях с отдельной папкой результата
  родитель переносит готовый MP4 из принадлежащего заданию native stage.
  Оба сценария прошли после исправления размещения временного файла.
- Windows 113 PASS / 2 SKIP, Linux Docker 139 PASS / 2 SKIP.
- Диагностика в `build/codex-dependencies/room-publisher-cpu-encode.py` и
  `windows-media-second-input-check.py`. Пользовательский VFW/MKV из
  штатной проверки `MDA_REGRESSION_AUDIO_SOURCE` в этом прогоне недоступен.

## FFmpeg: изолированная CPU-подготовка видео комнаты — 28.12.2026

Baseline `b46f7e4`: обычный `PersonalVideoPublisher` завершил кодирование
синтетического ролика, вызов изолированной политики отсутствовал. Теперь
подготовка через libx264 с одним входом и без выбранных субтитров использует
защищённый `FFmpegService`. Бюджет масштабируется с длительностью: 16 секунд
процессорного времени на секунду входа, минимум 60 секунд, в допустимом
диапазоне нативного launcher. При отказе аппаратной попытки CPU готовит
другой точный файл внутри каталога задания, выдаётся исходное имя MP4.

- Реальный `PersonalVideoPublisher` на Windows и Linux: обычный CPU-путь
  и CPU-повтор после смоделированного отказа NVENC с недописанным выходом.
  Обе платформы подтвердили готовый H.264, вторую аудиодорожку, полное
  декодирование и завершение worker. Файлы на сервер не отправлялись.
- Отдельно Linux подготовил 48 секунд из 4K в 1440p, 254849863 байта
  из 327702878, обе дорожки полной длительности.
- Регрессии подготовки и очереди: 125 PASS на Windows и 125 PASS в Docker
  Linux. Диагностика `build/codex-dependencies/room-publisher-cpu-encode.py`,
  журналы `room-publisher-cpu-*.log`. Остальные native ветки ведутся в OPEN.

## FFmpeg: защищённый режим в сервисе кодирования — 28.12.2026

Baseline `0d26ad2`. `FFmpegService.run` принимает явный ресурсный предел
программного кодирования для одного ввода и одного MP4 без субтитров.
На Linux helper применяет отдельный `RLIMIT_CPU` и точный `RLIMIT_FSIZE`.
На Windows Atomic Job применяет предел CPU, а сервис сверяет конечное
user time по дескриптору своего процесса. Контроль с одним CPU-секундным
бюджетом воспроизвёл код 0 между периодическими проверками Windows Job;
теперь результат такого процесса отклоняется. Слишком большой MP4 также
отклоняется после выхода Windows процесса. Остановка остаётся у прежнего
владельца FFmpeg.

- На обеих платформах 4K HEVC Main10 PQ преобразован в H.264 1440p SDR
  с AAC, подтверждены `moov` перед `mdat`, BT.709 и полный декод.
- Linux снял процесс на CPU-пределе и на потолке файла 4096 байт. Windows
  вернул отказ при превышении CPU и размера файла. Отмена на первом
  событии прогресса удержала результат у сервиса до завершения процесса.
- Регрессии FFmpeg и native sandbox: Linux 105 PASS / 2 SKIP, Windows
  79 PASS / 2 SKIP.
- Сценарии в `build/codex-dependencies/room-cpu-encode-boundary.py`, журналы
  `room-cpu-encode-*-service-*.log`. Автоматический выбор в приложении
  и повтор после аппаратного кодировщика ведутся в OPEN.

## FFmpeg: нативный режим программного кодирования — 28.12.2026

Baseline `b27cd66`. Реальное кодирование H.264 и stereo AAC с выбранной
аудиодорожкой через текущий Linux file-output guard исчерпало память.
При 512 МиБ прежний путь отказал на открытии libx264 или на выделении
памяти после открытия. Две арены glibc помогли на малом кадре. На 4K→1440p
768 МиБ не хватило, 1024 МиБ хватило при двух потоках. Явный Linux режим
`--encode` ограничивает glibc двумя аренами и адресное пространство 1536
МиБ. Прежние пределы probe/copy-remux сохранены. Landlock, seccomp,
точный readonly input, отдельный точный output и CPU limit сохраняются.

- Linux Docker: H.264 320×180 и 2560×1440, stereo AAC, шесть секунд
  звука и видео, `moov` перед `mdat` и полное декодирование. При потолке
  4096 байт процесс завершился ошибкой в пределах точного файла.
- Windows LPAC cap0 и Atomic Job: H.264 2560×1440 из 4K с теми же
  проверками контейнера и дорожек. Процесс завершился с кодом 0.
- Штатный Linux набор FFmpeg и native sandbox: 105 PASS / 2 SKIP.
- Наблюдения в `build/codex-dependencies/room-cpu-encode-boundary.py`
  и `room-cpu-encode-*.log`. Режим пока проверен отдельно от обычной
  подготовки видео комнаты.

## Плеер: проверка звуковых разрешений Windows LPAC — 27.12.2026

Baseline `00fe5e6`. Запуски одной и той же собранной версии из readonly
копии отделили три зависимости. Без `registryRead` PyInstaller не
загружает python312.dll. Без `lpacCom` WASAPI не инициализирует COM. Без
`lpacMedia` WASAPI не видит устройств вывода. Два последних варианта
показывают видео с субтитрами без звука. Все три capabilities обязательны
для проверенной конфигурации Windows, CPython и поставляемого libmpv.

По фактическому токену собранного MDA.exe подтверждены LPAC, три
capabilities, restricted packages и запрет дочерних процессов. Проба
открыла ролик со звуком и субтитрами, затем процесс вернул код 0.
Отдельный нативный контроль с той же политикой LPAC получил доступ к default
capture endpoint: `Initialize` и `GetService(IAudioCaptureClient)` оба
вернули S_OK. Начало потока и чтение сэмплов не выполнялись. Результат
исключает внедрение этого набора как границы, запрещающей доступ к микрофону.

Данные в `build/codex-dependencies/player-lpac-caps-*.log`,
`player-lpac-production-policy.log`, `player-lpac-audio-diagnostic.log` и
`player-lpac-three-capabilities-experiment.patch`. У штатных запусков
FFprobe/copy-remux и Windows player factory набор по-прежнему cap0.
Windows: 56 PASS для FFprobe/copy-remux sandbox и player diagnostics
на пробном diff, ещё 5 PASS для реального оконного загрузчика диагностики.

## Плеер: неблокирующий stderr в Windows LPAC — 27.12.2026

Baseline `d7914be`. В собранном Windows MDA.exe Python падал при
настройке stderr после входа в player host. CPython перед сменой режима
запрашивает состояние pipe, для чего write-only дескриптор sandbox
не имеет прав. При WinError 5 Windows настраивает байтовый режим PIPE_NOWAIT
напрямую. Тот же дескриптор остаётся write-only, запись bounded, отдельный
поток для логов не требуется.

- Контроль с фактической маской доступа stderr воспроизвёл WinError 5.
  После изменения принята настоящая запись, заполненный pipe не заблокировал
  отправителя и сработал прежний предел буфера. Диагностика в
  `build/codex-dependencies/player-writeonly-stderr.py`.
- Windows: 31 PASS для transport и LPAC. Linux: 12 PASS для transport.
- Собранный MDA.exe под LPAC повторно запущен из readonly копии: READY,
  воспроизведение по private broker и завершение с кодом 0. Дальнейшая
  интеграция политики в обычный запуск ведётся в OPEN.

## Плеер: два двусторонних канала в Windows LPAC — 27.12.2026

Baseline `71e34b9`. Прежний Windows LPAC factory отклонял pipe в stdin,
поскольку probe читает regular file. Новый явный контракт принимает два
различных родительских CRT-дескриптора stdin/stdout и отдельный
захваченный stderr. Перед дублированием проверяется двусторонний доступ
обоих pipe handles, наследуются только они и stderr. Atomic Job и
no-child policy сохраняются. FFprobe и copy-remux используют прежний
контракт файла.

Нативный процесс Windows с cap0 LPAC принял и вернул данные через каждый
канал, отправил отдельную запись в stderr и завершился с кодом 0. Два
контроля с однонаправленным концом отклонены. Адресный набор Windows:
66 PASS, включая LPAC probe, ограничения ресурсов, atomic Job и IPC.
Диагностика `build/codex-dependencies/player-lpac-channel-diagnostic.py`.
Пакет относится к stdio. Runtime и подключение политики к настоящему
`PlayerProcess` ведутся в OPEN.

## Плеер: штатное закрытие медиаканала — 27.12.2026

Baseline `fa1d35e`. При явном QUIT родитель ожидает EOF на границе
кадров. Прерванные заголовок и тело, неверный кадр и неожиданный EOF
остаются отказами протокола. Windows и Linux приводят окончание локального
потока к одному результату. Чтение, отмена и физический drain остались
у прежнего владельца.

- Реальные локальные пары на Windows и Linux: 2 поведенческих FAIL на
  исходной версии для `stop` и `begin_shutdown`, три контрольных случая
  прошли. После изменения 5 PASS на каждой платформе.
- Windows: 75 PASS / 4 SKIP. Linux Docker: 60 PASS, включая проверку
  фактического дочернего процесса и адресные сценарии владения источником.
- Диагностика проверки в `build/codex-dependencies/player-media-eof-diagnostic.py`.
  Резерв времени остановки процесса ведётся в OPEN.

## Плеер Windows: штатный выход — 27.12.2026

Baseline `a5fdc40` с рабочим diff этапа 2 и PySide6 6.12.1. В живом
`checks.player_hidden --rounds 3` до исправления 23 PASS / 9 FAIL, включая
смену ролика и `0xC0000005` при остановке. CDB локализовал сбой выхода в
`qwindows.dll` при очистке `QWinRTFactoryCacheRegistration` из деструктора
`QGuiApplication`. Проба с реальным libmpv воспроизвела его с Windows QPA,
D3D11 и WASAPI. Контроли с одним активным выходом и с QCoreApplication
завершились с кодом 0. Удержание WndProc и явный Qt shutdown сбой не сняли.

Windows host запускает Qt с явным `offscreen`. Mpv сохраняет собственное
окно, D3D11 и WASAPI. `player_host.py` включает per-monitor DPI и передаёт
в `overlay.py` мониторные и рабочие прямоугольники Win32. При показе
`HWND_TOPMOST` устанавливает слой, `HWND_TOP` поднимает окно внутри слоя.
Обратный ход для z-order: при одном `HWND_TOPMOST` проверочный topmost HWND
оставался выше fullscreen на частном рабочем столе. После правки
независимый сценарий `test_native_fullscreen_survives_new_video_aspect`
прошёл с прежним требованием к z-order.

- Живой Windows smoke с `QT_QPA_PLATFORM=windows` в окружении: 36 PASS,
  три штатных выхода за 0.143–0.150 с, предел 0.50 с и двукратный запас
  сохранены. Окно оставалось скрытым, смена роликов прошла.
- В onedir по обычному `packaging/mda.spec` проверены `qoffscreen.dll` и
  наличие финального `HWND_TOP` в архиве кода. Самозапуск MDA.exe, открытие
  обоих роликов и три выхода с кодом 0 подтверждены. Итог 33 PASS / 3 FAIL:
  0.412–0.433 с укладывались в предел 0.50 с, двукратного запаса не было.
  Резерв времени вынесен в OPEN.
- Windows: 117 PASS, включая реальные HWND и монитор 2560×1440 с рабочей
  областью 2560×1392. Раскладки смешанного DPI проверены на моделях
  мониторов. Linux Docker/Xvfb: 44 PASS, включая Qt xcb и реальную libmpv.
- Evidence: `build/codex-dependencies/player-winrt-probe.log`,
  `player-cdb-20261227-stack.log`, `player-hidden-20261227-native-monitor.log`
  `player-hidden-20261227-packaged-final.log` и
  `player-native-monitor-final-windows.xml` в том же каталоге.

## Обновление зависимостей сервера и сборки Decky — 27.12.2026

Baseline `a5fdc40` с обновлениями от 23.12. Перенесены pytest-asyncio 1.5.0
и vermin 1.9.3. Windows, Python 3.12.10:
648 PASS / 6 SKIP, `pip check` прошёл. Проверка совместимости серверного
кода с Python 3.10 через vermin вошла в этот прогон. [PR #32](https://github.com/Dilichan/Didi_Blud/pull/32)

Перенесены Rollup и его Linux musl пакет 5.2.1, а также TypeScript 7.1.2 для
проверки типов. Для Rollup используется API TypeScript 6.0.3, поскольку
главный экспорт TypeScript 7.1.2 не предоставляет `createProgram`.
Decky UI 4.16.5 и API 1.1.3 сохраняют поддержку Steam на webpack.
Диапазон `peerDependencies` у `rollup-plugin-external-globals` 0.13.0
заканчивается веткой Rollup 4. Сборка с Rollup 5 на Windows дала побайтово
тот же `dist/index.js`, что и предыдущая сборка. [PR #33](https://github.com/Dilichan/Didi_Blud/pull/33)
Windows и Linux с Node.js 22.24.0 и pnpm 9.15.9 прошли установку по
lockfile, typecheck, build и аудит с нулём известных уязвимостей. В Alpine
Linux отдельно прошли установка, typecheck и сборка с пакетом musl.

## Обновление Python, Decky и GitHub Actions — 23.12.2026

Baseline `a5fdc40`. В рабочую копию перенесены зависимости из PR #20, #27,
#30 и совместимые обновления из #31. Actions закреплены по полным SHA.
PR #9 относится к удалённому Android. Decky использует `@decky/ui` 4.16.5
и `@decky/api` 1.1.3 для совместимости со Steam на webpack. В `@decky/ui`
5 эта поддержка снята, а `@decky/api` 1.2 требует ветку UI 5.
Rollup 4.71.1 собирается через TypeScript 6.0.3. Пакет TypeScript 7.0.2
запускает проверку типов, его Node.js export не предоставляет `createProgram`.

- Decky: pnpm 9.15.9 `install --frozen-lockfile`, `typecheck` и Rollup
  `build` прошли на Windows и на Linux с Node.js 22.24.0.
  `pnpm audit` проверил 92 записи, предупреждений 0.
- Windows, Python 3.12.10: окружение с PySide6 6.12.1, Pydantic 2.14.4,
  settings 2.16.4 и pytest-asyncio 1.5.0 прошло `pip check`. Для проверки
  использована установка из wheel в отдельном venv, чтобы старая ignored
  editable metadata не участвовала в разрешении версий.
- Штатный аудит на Windows и Linux проверил desktop, сервер, сборку и
  зависимости внутри закреплённых платформенных сборок yt-dlp. Известных
  уязвимостей в PyPI-отчётах 0. Нативные библиотеки и Qt CVE в этот охват
  не входят. `pip check` в чистом Linux-контейнере тоже прошёл.
- Серверный набор Windows дал 648 PASS, 6 SKIP. Адресные проверки
  зависимостей, Decky, настроек и VPS дали 162 PASS, 11 SKIP. Ruff, mypy
  (158 файлов) и актуальность карты кода прошли. Общий conventions gate
  сохранил прежние 4 группы имён и 6 повторных строк из OPEN. Отчёты
  находятся в `build/codex-dependencies`.

## Плеер: ранний вход и выбор библиотеки на Windows — 23.12.2026

Baseline `a5fdc40` и рабочий diff приватного медиаканала. Самозапуск
`--player-host` выбирает дочернюю ветку до загрузки основного приложения
и доступа к профилю. До создания Qt host применяет mitigation только
к своему процессу. Для раннего dispatch прежний код дал 6 FAIL и 1 PASS.
В финальной реализации адресные проверки подтвердили также программный
вызов `main()` и обычную загрузку приложения.

`PlayerProcess` на Windows выбирает libmpv перед созданием каналов.
Абсолютный путь доходит до `ctypes.CDLL` в дочерней ветке. Отсутствующая,
относительная или неподходящая библиотека приводит к отказу до открытия
каналов. Отдельная проверка с подменённым нативным загрузчиком дала
7 FAIL / 1 PASS на предыдущем коде и 8 PASS на исправленном, включая
запуск из исходников и собранного приложения на уровне аргументов.

Общий адресный прогон Windows дал 90 PASS / 2 POSIX SKIP. С PySide6 6.12.1
адресный повтор дал 24 PASS / 1 POSIX SKIP. Ещё 68 тестов исправленных
заглушек запуска и 5 проверок эпохи состояния плеера в истории прошли
с теми же обновлёнными зависимостями. Linux Docker/Xvfb дал 105 PASS /
22 Windows SKIP в адресном наборе, включая реальную libmpv и приватный
медиаканал. Оставшиеся проверки P0 ведутся в OPEN.

## Плеер: IPC без TCP через частный канал на stdin — 07.11.2026

Baseline `d1fc941`. Первый этап изоляции плеера из P0: приложение больше
не слушает петлевой порт для плеера. Весь P0 остаётся в OPEN, включая
источник медиа без URL/loopback и OS-изоляцию самого декодера.

- `watch/player_channel.py`: `create_pair()` даёт соединённую пару.
  Linux — `socketpair(AF_UNIX, SOCK_STREAM)` без адреса. Windows —
  одноэкземплярный overlapped named pipe со случайным именем,
  `PIPE_REJECT_REMOTE_CLIENTS`, защищённый DACL владельца; родитель сам
  открывает клиентский конец и требует `GetNamedPipeClientProcessId ==
  os.getpid()`. Конец ребёнка передаётся как `stdin=` в прежний
  `processes.popen_owned`, копия родителя закрывается сразу после запуска.
- Обе стороны принимают свой конец через `QLocalSocket.setSocketDescriptor`.
  `QTcpServer`, порт, `_on_connection` и таймер подключения host удалены;
  argv `--player-host stdio <пропуск>`, прежний вызов с портом — выход 2.
  `take_child_channel()` в ребёнке проверяет тип потока, берёт
  ненаследуемую копию и направляет stdin на NUL.
- Формат JSON, лимиты `player_ipc`/ReadBudget, HELLO/пропуск, `n`/`applied`/
  `load_n`, диагностика на stderr и `retire_owned` не менялись.
- Изменение поведения: обрыв канала или неверный HELLO снимает процесс и до
  предъявления пропуска (частный канал не переподключить), далее обычный
  перезапуск.

Проверка (независимый тестировщик; evidence
`Windows/work/player-isolation-20261107/FINAL.md`). Новый
`tests/integration/test_player_channel.py` — сценарии T1–T11 на настоящей
ОС: production `PlayerProcess.start`, настоящий `take_child_channel()` в
актёре без окна. Около 28 файлов тестов переведены с TCP на канал без
ослабления утверждений; TCP-only проверки заменены канальными аналогами.

- Обратный ход на `d1fc941`: 5 сценариев падают утверждением на обеих ОС —
  неверный пропуск (ребёнок остаётся жить), T6 старое поколение достаёт
  новое, T7 LISTEN/ESTABLISHED и чужое подключение, T8 внук достаёт порт,
  T11 канал не на stdin. Linux дополнительно T5: через петлевой TCP ребёнок
  поставил в очередь 4,76 МБ за 3 с (наблюдение baseline).
- Пакет: 19/19 на Windows и Linux. Windows: ровно один новый
  `mda-player-*` на запуск, DACL `D:P(A;;FA;;;OW)`, 1 экземпляр, чужое
  открытие — ошибка 231; EOF у родителя ≈2 мс после смерти ребёнка;
  handles ровные за 50 перезапусков. Linux: безымянный AF_UNIX, open через
  procfs — ENXIO, fd ровные.
- Модули плеера (67 файлов): Windows 1226 — 1140 PASS / 86 SKIP / 0 FAIL;
  Linux 1178 PASS, 2 FAIL ошибок адаптации тестов исправлены, повтор 75/75.
- Полные: Windows `-SkipServer` 6392 — 5943 PASS / 3 FAIL / 446 SKIP;
  Linux 6392 — 6039 PASS / 5 FAIL / 347 SKIP / 1 XFAIL. FAIL — три
  известных conventions из OPEN, на Linux ещё известный
  `test_local_copy_cancel_rounds_keep_handles_flat` и гонка `ready.json`
  теста загрузки (новый пункт OPEN); оба повторно зелёные отдельно.
- `checks.player_hidden --rounds 3` на настоящем mpv: до и после пакета
  одинаково 29 OK / 4 FAIL; тестировщик исправил устаревшее условие
  одного `wait()` → 34 OK / 1 FAIL, остаётся известный `0xC0000005`
  первого выхода (P2 в OPEN). Окно не появлялось на мониторах.
- После проверки исправлены только два устаревших комментария
  (`player_host.py`, `player_ipc.read_messages`); повторены канал,
  диагностика, graceful exit и resilience на Windows — PASS; ruff, mypy.

Пределы: настоящий `--player-host`/mpv в pytest на Windows не запускается
(сторож), реальный host — только `checks.player_hidden`; Linux — Docker/Xvfb,
это механизм X11, не KWin/gamescope. `PIPE_REJECT_REMOTE_CLIENTS` без второй
машины не проверен; отказ «захватчику» имени pipe между созданием и
открытием не воспроизводим без правки кода. Процесс того же пользователя
всё ещё может дублировать handles — до OS-изоляции (этап AppContainer).
`tests/manual/deck_player_quit.py` адаптирован, но без Deck не запускался.
Ранние прогоны тестировщика перезаписали `*-current.json` evidence
`player-owned-20261106` (FINAL и `*-eb7f362.json` целы).

## Отменено: жёсткая byte quota выхода FFmpeg на Windows — 07.11.2026

**Отменено решением владельца 07.11: принят предел ОС.** Функция не
реализована. Linux сохраняет kernel `RLIMIT_FSIZE` в helper; на Windows
output ceiling и Job budgets не защищают от заполнения диска.

- Read-only разбор04.11 (`Windows/work/windows-resource-boundary-20261104/NEXT_STAGE_PLAN.md`):
  в просмотренных API без прав администратора hard ceiling seekable output
  не найден (byte locks обходятся mapping, Job byte limits уведомляют).
- Единственный кандидат — append-only parent broker с fragmented MP4
  `+empty_moov+delay_moov+frag_keyframe+default_base_moof`
  (`FRAGMENTED-FINAL.md`, 05.11): все 16010 decoded records и 3/3 seek
  совпали, duration +23.220 мс.
- Chromium 07.11 (`CHROMIUM-FINAL.md`, Chrome 156 headless, plain
  `<video src>`, существующий partial gateway, 3 прогона, 4/4 маршрута
  PASS): полный файл — duration, seek и EOF верны. Но через partial
  gateway до `loadedmetadata` запрошено 57 из 58 недостающих чанков
  (~98% байтов) против 1 у canonical faststart. Для комнаты, которая
  смотрит во время докачки, старт ждал бы почти весь файл; global_sidx
  требует записи назад. Поэтому broker отвергнут.

Пределы: один sample 4 МБ/219 с, Windows Chrome, не Steam CEF; libmpv
поверх gateway не измерялся — решению он не нужен. Evidence в
`Windows/work/p0-encode-boundary-20261105/`.

## Плеер под общим владельцем процессов — 07.11.2026

Baseline `eb7f362`. Закрывает остаток player lifecycle из P0: raw Popen
плеера и риск осиротевшего дерева на Windows при смерти GUI. Весь P0
остаётся в OPEN, включая OS-изоляцию самого декодера плеера.

- `processes.retire_owned` — строгое завершение тем же `_ProcessOwner`.
  Windows: ActiveProcessLimit=1 замораживает рождение членов Job (1816),
  exact handles из списка Job, TerminateJobObject, ожидание каждого handle.
  Linux: pidfd каждого процесса с меткой, SIGKILL, ожидание readable.
  Отказ оставляет владельца для явного повтора.
- `PlayerProcess.start` идёт через `popen_owned`. Одна квитанция на exact
  process в `_release_jobs` (retire + file release); PID, диагностика,
  source leases и новый backend освобождаются только после ACK.
- Исправлены находки проверки: D1 — `stop()` отменяет запуск, отложенный
  за квитанцией (регрессия черновика: после ACK поднимался новый плеер,
  источник A не освобождался); D2 — выход, как и `stop()`, один раз
  повторяет отказанную квитанцию и доходит до drained.

Проверка (независимый тестировщик; evidence
`Windows/work/player-owned-20261106/FINAL.md`). Тесты плеера адаптированы
к общему владельцу без ослабления утверждений (`tests/unit/player_fakes.py`
`OwnedProcesses`); новый `tests/integration/test_player_owned_tree.py`,
10 сценариев на настоящей ОС.

- Обратный ход на `eb7f362`: Windows 9 FAIL / 1 SKIP, Linux 8 FAIL /
  1 SKIP / 1 XFAIL; все отказы — утверждения сценария, без ошибок импорта.
- Текущий код: смерть GUI-создателя на Windows снимает root и потомка;
  root, вышедший раньше потомка, — потомок снят до замены, при LOAD B→C
  восстановлен только C, A и B освобождены после ACK; resume; повторные
  stop/quit — одна квитанция; отказ retire и закрытия диагностики —
  `drained=False`, одно сообщение, явный повтор; рождение во время retire
  не ускользает (Windows: 14 отказов 1816 в окне заморозки).
- До D1/D2 (src diff `f215e11c…`): Windows full `-SkipServer` 5913 PASS /
  5 FAIL / 454 SKIP; Linux full 6019 PASS / 5 FAIL / 347 SKIP / 1 XFAIL.
  FAIL — D1, D2 и три известных conventions из OPEN.
- После D1/D2 повторён затронутый модуль плеера (44 файла): Windows
  888 PASS / 12 SKIP / 0 FAIL; Linux 883 PASS / 16 SKIP / 1 XFAIL / 0 FAIL
  (`fix-d1d2-*-player-modules.log` рядом с FINAL). ruff, mypy обеих ОС
  (Linux — прежние 6 ошибок baseline), карта кода актуальна.

Пределы: на Linux при внезапной смерти GUI PDEATHSIG снимает только root,
отделившийся потомок выживает (XFAIL, как на baseline) — остаток в OPEN.
Настоящий `--player-host`/mpv на Windows не запускается (сторож), Linux
libmpv — прежняя Docker-интеграция. Потомок, снявший метку на Linux, и
переполнение 64 членов Job не проверялись. Окно заморозки в production —
микросекунды; рождения видны, потому что тест расширяет его внутри owner.

## Удаление профиля Windows не идёт по ссылке реестра — 06.11.2026

Baseline — registry-этап ниже (sandbox `6597ed78…`, commit object
`df863f4e`); закоммичено одним коммитом с ним. Весь P0 остаётся в OPEN.

- Факт ОС (feasibility05.11): DeleteAppContainerProfile профиля A с
  REG_LINK на корень B вернул0 и удалил ключ B (чтение1018). Штатный
  путь после отказа печати из-за link/переполнения сам вызывал этот API;
  прежний тест скрывал это, удаляя link до production-вызова.
- Receipt с child получает `"retained": true` пессимистично при binding;
  `registry_sealed()` снимает отметку только после полного link-free обхода
  и наложенной печати. Link, бюджет128/8 и любая ошибка обхода —
  `_UnsafeRegistryError`: запуск отклонён до resume, профиль ОС не удаляется
  ни close, ни recovery; output grant и receipt снимаются. Значение
  `retained` не `true` — невалидная запись. Отказы identity/второй view до
  обхода при штатном close удаляют профиль: child не исполнялся.
- Цена: одна дополнительная durable-запись на запуск native media; сбой
  между binding и `registry_sealed()` оставляет профиль на диске.

Независимая проверка, два раунда, `Windows/work/windows-registry-retention-20261106/FINAL.md`:
раунд1 (sandbox `722957af…`) — baseline `df863f4e` **8 поведенческих RED**
(для link удаление A стёрло живой корень B), текущий8/8. Тот же тестировщик
нашёл, что fatal RevertToSelf после небезопасного обхода выходил126 до
отметки и recovery удалял по ссылке (3/3) — исправлено пессимистичной
отметкой. Раунд2 (sandbox `8de62bb7ccee59825707f6bba72d99b9b945de901c7b0c014349af5baa5f78ed`):
baseline `342c68d1` **5 RED**, текущий13/13, включая настоящий отказ ОС5
внутри обхода и отсутствие `retained` после печати на обычном probe/remux.
Шесть Windows native модулей **127 PASS**,136с. Полный `test.ps1 -SkipServer`:
**5918 PASS / 5 FAIL / 439 SKIP**, 2053с; карта кода актуальна. FAIL: 3
известных conventions (`.pyc`, повторы server/statistics — OPEN «Среда
разработки») и2 в local copy, которую пакет не менял — внесены в OPEN.
Тестировщик также исправил утечку профиля в
`test_parent_exit_closes_existing_owned_job_and_kills_real_sandbox`. Свои
остатки0; два старых профиля05.11 записаны в OPEN. VPS/remote не менялись.
Журнал: WARNING при сохранении профиля; статистика не нужна — это редкий
отказ защиты, а не пользовательская операция.

## Частный реестр Windows native media — 05.11.2026

Baseline `4f0ca7c`; закрыт ограниченный этап P0, весь P0 остаётся в OPEN.
Закоммичено06.11 вместе с этапом удаления профиля выше после общего
Windows full (результаты там); между ACL-правками полные прогоны не шли.

- До resume прежний launcher проверяет package SID exact child и временного
  thread token, получает обе registry views через supported userenv API и
  пинит bounded inventory:128 ключей, глубина8, без следования REG_LINK.
  После checked revert parent накладывает protected DACL children-first:
  parent TokenUser KA, OWNER RIGHTS RC, Package KR. Чужие HKCU не обходятся.
- Отказ identity/API запрещает resume. При невозможности вернуть identity
  creator безусловно завершается126, даже если critical logging бросает.
  Прежние atomic Job, durable lease и recovery сохраняют владение child и
  снимают output grant; второго process/cleanup owner нет.
- Native oracle использует имя именно API-returned HKEY, полученное через
  NtQueryKey, а не предполагаемый HKCU path. Unsealed control действительно
  читает и меняет свой ключ; sealed child читает seed, но set/create/delete,
  rename и DACL mutations получают access denied во всех трёх views.
  Проверены protected descendants, чужой живой профиль и normal parent write.
  Отказ convenience API внутри LPAC не использован как доказательство deny.

Независимый native модуль: **8 PASS**,44.17с,0 SKIP/ERROR; immutable baseline:
**5 ожидаемых behavioral FAIL /3 PASS**,44.70с,0 ERROR. Границы wide/deep/link
дают отказ до исполнения, exact child физически завершён, соседний профиль
не меняется и следующий настоящий probe работает. Реальный FFmpeg сохраняет
faststart и все16010 decoded records. Существующий lifecycle-модуль целиком:
**31 PASS**,44.369с,0 SKIP; четыре новых fault/crash сценария на baseline:
**4 ожидаемых behavioral FAIL**,4.983с,0 ERROR. Wrong primary/thread identity,
вторая registry view и actual creator death проверены с exact handles до
fixture cleanup; throwing logger не отменяет exit126 и durable recovery.
Предыдущий actual probe/remux smoke2 PASS используется повторно, числа
пересекающихся наборов не складываются.

Production SHA256 `6597ed78d441086b0b21f83f5241b3c05d169014014661e11b5844d0b470ce74`;
lifecycle14 SHA до/после одинаковы. Evidence:
`Windows/work/windows-resource-boundary-20261104/private-registry/` и
`Windows/work/windows-registry-20261105/LIFECYCLE-FINAL.md`.
Новые финальные сценарии убрали свои profiles/keys/receipts/processes.
Один **старый ошибочный test-only seed** оставил защищённый registry key;
его exact receipt и незавершённая очистка сохранены в OPEN. Это не скрывается
за последующим green и не считается product vulnerability без воспроизведения.

Readonly касается проверенного нового profile registry. Hard disk quota,
остальные OS-private области, encoder и player isolation этим не закрыты.
Внутренний шаг пишет DEBUG; отдельной пользовательской статистики не требует.
VPS/source remote не менялись; сборка и публикация после всего P0.

## Общее владение Windows tools: атомарный запуск и отказ setup — 05.11.2026

Baseline `8e092b1`; production, независимые проверки и документы — коммит
этой записи. Закрыт этап P0 общего launcher, но не весь P0 и не raw player.

- Обычные Windows tools получают прежний Job прямо в CreateProcessW через
  JOB_LIST; membership проверяется до resume. Общие native структуры,
  attribute-list lifetime и handle transfer вынесены в
  `utils/windows_process_creation.py`. LPAC сохраняет свои policy/leases;
  второй Job/reaper и post-hoc fallback не добавлены. Custom Windows factory
  требует явного atomic contract до allocation.
- Независимый abrupt-creator RED на baseline: exact child оставался жив вне
  Job после suspended CreateProcess. Current creator crash в этом же месте
  и после возврата owned launch закрывает child; exact handles проверены до
  fixture cleanup. Сохранились stdio/env/cwd/quoting, cancel/next launch,
  реальные probe/remux/private/profile и setup refusal без fallback.
- Реальный membership-failure обнаружил ранний cached Popen returncode при
  ещё nonsignaled native handle. Setup cleanup теперь использует прежний
  Job.stop, ждёт exact process handle в общем2с deadline и закрывает свой
  Popen handle после подтверждения; timeout явно не считается physical reap.
- Linux partial-setup RED: отказ pidfd до регистрации owner оставлял detached
  потомка. Except теперь снимает его через прежний token owner после лидера.
  Тот же real-root/descendant сценарий GREEN до fixture cleanup; normal Linux
  launch policy, native helper и пределы не менялись.
- Завершающий Windows full выявил production несовместимость PATH/Path.
  Окружение теперь нормализуется как CPython3.12: stable invariant-case sort
  и native comparison оставляют последнюю запись; caller mapping не меняется.
  Actual native controls проверяют оба порядка PATH, кириллицу и разные ß/ss.
  Все4 дали behavioral RED до исправления и GREEN после него.
- Старые тестовые Popen-подмены переведены независимым автором на общий
  argv interception helper; реальные процессы, Job/pidfd, отмена и прежние
  assertions/таймауты сохранены. Ночная calendar проверка теперь учитывает
  намеренное сохранение selected day при переходе UTC watch → local downloads.
  Early-assert cleanup кешевого сценария регистрируется до fetch: worker
  больше не обязан дожить до чужого QML-теста. Причина исходной потери своей
  копии не установлена и отдельно сохранена в OPEN.

### Проверки и пределы

Windows atomic module19 PASS; remux/profile/private compatibility65 PASS.
Linux общий lifecycle96 PASS после чистого partial-setup RED; ранее166 PASS/
4 SKIP и адресная дельта9 PASS покрывают normal paths. Наборы пересекаются,
их числа не складываются. Повтор53-минутного Linux full не требовался:
изменённый Linux отказ и взаимодействия отмены/timeout/reap проверены адресно.

Один Windows full: **5875 PASS /19 FAIL /439 SKIP**,6333 случая,2156.46с;
все736 source/test/script SHA до/после одинаковы, atomic19 PASS.
После разбора10 отказов adapter/env и4 новых env controls:
Windows addressed union **57 PASS /2 POSIX SKIP**. Два промежуточных отказа
test-only lazy import устранены и проверены2/2, production не менялся.
Calendar/cache delta: Windows11 PASS, Linux18 PASS, включая7 смежных
native actor сценариев. Midnight baseline8e092b1: same-day4 PASS, split-day
4 behavioral FAIL старого ожидания; исправленный oracle проверяет все8
actual QML вариантов с прежними mouse/key/touch взаимодействиями.
736 SHA до/после Linux delta одинаковы. Evidence —
`full-delta-classification/FINAL.md`; исходный full не переименован в all-green.
Три прежних conventions FAIL и неустановленная cache причина остаются OPEN.

Ruff трёх production файлов и mypy155 GREEN; карта141/2453 обновлена.
Исходный full runner92248 завершён, его canonical root удалён штатной уборкой;
addressed авторы подтвердили cleanup своих actors/handles/profiles/roots.
Новые события статистики/награды для внутреннего launcher не требуются.

Evidence: `Windows/work/windows-owned-creation-20261105/FINAL.md`,
`DELTA_FINAL.md`, `full-windows.xml`, frozen manifests и
`Windows/work/windows-owned-creation-20261104/compatibility/FINAL.md`.
Final production SHA: common `5d219496…`, sandbox `10ded5d5…`, processes
`4252b87b…`; полные значения и intentional env delta сохранены в receipts.
Raw PlayerProcess, strict whole-tree ACK, native player/encode isolation,
private registry и output quota не объявляются закрытыми. Сборка/публикация
следуют после всего P0 по команде05.11; VPS/source remote не менялись.

## Плеер: один канал диагностики и ограниченный IPC — 05.11.2026

Baseline `4e3c0e5`; production, независимые тесты и документы — коммит этой
записи. Закрыт prerequisite изоляции плеера; весь P0 остаётся в OPEN.

- Child logging передаёт bounded JSON и native stderr родителю без
  файлового обработчика, ArchiveHandler или SQLite worker. Родитель один
  пишет обычный `mda.log` и прежний архив; legacy `player.log` остаётся
  допустимым входом выгрузки старых журналов. Typed playback analytics
  по-прежнему принадлежит приложению; дополнительных наград этот внутренний
  транспорт не вводит.
- Parent receipt задаёт фиксированный logger, время и `task=player:<PID>`;
  произвольные child fields не становятся LogRecord/ResourceMonitor events.
  Два настоящих child дают14 строк архива,7 на каждый exact task, без дублей.
  Native/Python/Qt сообщения, ранний отказ main и финальный QUIT сохраняются
  через тот же pipe. Windowed Windows использует GetStdHandle и
  QT_FORCE_STDERR_LOGGING до импорта Qt, без file fallback.
- Прежний PlayerProcess читает/закрывает exact stream; нет нового worker,
  process owner или ожидания чужого EOF. Close failure удерживает владельца
  до подтверждённого закрытия; поздний callback не закрывает замену.
  Запись неблокирующая, short write сохраняет суффикс, pending до64КиБ;
  давление даёт ограниченный drop с отчётом, а не бесконечную очередь.
- Обе стороны ограничивают Qt read buffer128КиБ, read/строку64КиБ,
  batch64 и окно512КиБ/256кадров в секунду; pending write256КиБ.
  Один continuation принадлежит current connection и снимается при выходе.
  Повреждённый JSON отклоняет batch целиком до публикации соседних кадров.

### Независимая проверка и полный прогон

Immutable baseline:12 ожидаемых behavioral FAIL/1 retained PASS/0 ERROR;
это воспроизведение потери сообщений/неограниченных буферов, не missing API.
Windows module260 PASS. Linux module445 PASS/2 устаревших timer-fake FAIL/
15 SKIP; адресная дельта с исправленными fake и task provenance13 PASS.
Actual windowed PyInstaller transport17 PASS, включая5 frozen/native случаев;
смежные журнал/ротация/маскирование30 PASS на каждой ОС. Эти наборы
пересекаются; их результаты не суммируются.

Один полный прогон на каждой ОС при замороженных source/tests/scripts:

- Windows:5850 PASS/31 FAIL/27 ERROR/437 SKIP,6345 записей JUnit,
  pytest1999.024с. Native sandbox95 PASS и windowed transport5 PASS.
- Linux Docker:6005 PASS/5 FAIL/1 ERROR/308 SKIP,6319 записей JUnit,
  pytest3204.311с. Manifest739 файлов до/после одинаков; Windows734 SHA
  до завершающей test-only дельты также одинаковы.

Все отказы текущего пакета сведены к трём старым test contracts: r4/r5 Mpv
не предоставлял captured stderr, а общий geometry Socket не предоставлял
setReadBufferSize/bytesToWrite. Их независимые авторы добавили настоящие EOF
pipe/контракт синхронного сокета, сохранив прежние assertions и таймауты.
Итоговая дельта: r4/r5 по2 PASS на Windows/Linux; geometry/multimonitor31 PASS
на Windows. Source при этих правках не менялся, полный повтор не требовался.
Остальные3 FAIL на каждой ОС — прежние conventions4 names/6 texts и ignored
deployment PYC с ранее отклонённой очисткой; они остаются OPEN. Полный gate
не объявляется all-green.

В коротком actual GUI control (~0.31с) одновременно STATE/SEEK и stderr:
Windows31 ticks/max interval16мс, Linux31 ticks/10.90мс против10.65мс healthy;
RSS delta0, QTimer7→7. Это контроль progress, не общий benchmark или peak RAM.
Ruff/mypy154 GREEN, карта140/2444 обновлена. Собственные canonical roots,
actors и контейнеры убраны. Deck/KWin/AppImage недоступны — явный skip;
реальный Linux libmpv/native gate пройден, физическая среда не подменялась Xvfb.

Evidence: `Windows/work/player-diagnostics-20261104/MODULE-FINAL.md`,
`full-{windows,linux}.xml`, `R4-R5-DELTA.md`,
`Windows/work/windows-player-diagnostics-20261104/FINAL.md` и
`Windows/work/windows-geometry-contracts-20261105/FINAL.md`.
Шесть source SHA и test/cleanup receipts сохранены рядом. Read sandbox,
TCP/audio/X11 isolation, Windows parent-crash/descendants и disk quota
этим этапом не закрываются. Сборка/публикация последуют после всего P0
по команде05.11; VPS и source remote не менялись.

## Windows LPAC и readonly private AC-дерево — 04.11.2026

Baseline `c0677d7`; production и независимые проверки — коммит этой записи.
Закрыт следующий узкий этап P0 для FFprobe и copy-only FFmpeg без субтитров.
Полный P0, player/encoding, private registry и kernel output quota остаются OPEN.

- Supported LPAC AAPP opt-out включён при native creation без capabilities
  и insecure fallback. Настоящий FFprobe больше не читает файл с одним
  ALL APPLICATION PACKAGES grant, но читает inherited RO input; FFmpeg
  сохраняет exact output, faststart и все16010 decoded audio/video records.
- Новый unique profile до child получает readonly DACL своего API AC tree.
  Максимум128 объектов/глубина8 проверяются при обходе; reparse/hardlinks
  отклоняются до запуска. Все объекты закреплены handle, seal идёт от children
  к parents. Parent administration — actual TokenUser, не потенциальный
  Package SID owner; OWNER RIGHTS RC не позволяет вернуть WRITE_DAC.
  Отказ setup использует прежний lease/Job cleanup и запрещает запуск.
- Независимый тест нашёл реальный metadata-only pin defect: rename проходил
  при0x60080 без DELETE share. READ_DATA/LIST_DIRECTORY0x60081 закрыл его
  с WinError32. Смежный output directory rename уже запрещён5 старым кодом:
  там отдельный дефект по аналогии не объявлялся, source не менялся.
- Не запускающийся при LPAC CLR actor заменён общим native C oracle,
  без broad runtime/Windows grants. Portable Zig0.15.2 — только тестовый
  инструмент, explicit `MDA_ZIG`, без загрузок из pytest/установки в систему.
  Archive SHA256 из primary ziglang.org:
  `3a0ed1e8799a2f8ce2a6e6290a9ff22e6906f8227865911fb7ddedc3cc14cb0c`.
  Reusable compiler сохранён в ignored tools намеренно; runner cache очищается.
- README исправлен по реальному consent gate: статистика локальная,
  согласованные диагностические отчёты могут уходить на выбранный сервер.
  Договоры и карта139/2426 обновлены; награды за сам sandbox не добавлялись.

### Проверка пакета и пределы

Независимый native module:78 уникальных сценариев —75 PASS и адресная
дельта3 PASS после исправления старых кодировочных/network-stage ожиданий.
Сохранены positive controls, peer/host process/thread/token/handle deny,
child creation, AAPP access, actual codec/faststart, отмена, setup/crash/recovery
и следующий запуск. Baseline AAPP-read дал реальный expected RED (код0/streams).
LPAC WinSock отказал10107 ещё до connect; это не direct WFP-hit. Отдельный
ordinary cap0 AC control достигает сетевого отказа при успешном startup,
обычный процесс до/после подключается к trap. Ошибка native child creation367
и bounded codec initialization warning сохранены, не спрятаны broad grants.

Private FS:12 PASS, финальный native replay2 PASS; baseline6 expected FAIL
с настоящей записью/изменением DAC и запуском child, не missing API.
Current read успешен,11 mutation операций получают5. Production-equivalent
LOCALAPPDATA/TEMP/GetTempPath create и known-folder default/create получают5;
package parent mutation и создание4 named sibling directories также5.
Существующих populated siblings не было: их readonly не доказан отсутствием.
Setup3, unsafe inventory4, pin и abrupt creator exit/recovery проверены.

Один полный Windows клиентский gate: **5842 PASS / 3 FAIL / 437 SKIP**,
6282 случая,1798.74с, CPU включён; native integration95 PASS/0 SKIP.
Все720 source/test/script SHA до/после совпали. Три отказа прежние:4 duplicate names,
6 repeated texts и ignored deployment PYC с ранее заблокированным удалением;
full не all-green. Fragment discard в этом прогоне прошёл, но причина
предыдущего отказа не установлена — отдельный P2 не объявляется исправленным.
Ruff и mypy153 GREEN. Linux production в этом пакете не менялся, нового
Linux full не заявляется. Source `windows_media_sandbox.py`:
`fe5254e28f8001eda845c35a477d312256387f25043b38208586e66f358658bc`.

Evidence: `Windows/work/windows-lpac-20261104/PACKAGE_FINAL.md`,
`FULL_CURRENT.json`/`full-windows.xml` и
`Windows/work/windows-resource-boundary-20261104/production/FINAL.md`.
Полная сверка frozen source/tests и финальная очистка записаны в evidence:
собственные test profiles/receipts/runner roots/native children0. Прежний
fixed legacy profile другого запуска сохранён, не удалялся по одному имени.
Доказательства ограничены проверенным API AC tree и текущим Windows/vendor
pair: не всеми writable private областями/registry, disk quota, плеером или
произвольными codec ветками. Сборка, выпуск, работающий VPS, установленная
MDA и source remote этим пакетом не изменялись.

## Windows copy-remux: exact output и аварийная очистка — 04.11.2026

Baseline `a18ac192`; production и независимые тесты — коммит этой записи.
Закрыт следующий этап P0 для copy-video/copy-audio комнаты **без субтитров**.
Полный P0, encoding/player и Windows kernel disk quota не объявляются готовыми.

- Windows `media_remux_policy` использует unique cap0 profile/atomic Job
  прежнего process owner. Источник — parent-opened RO fd0; progress и
  diagnostics — captured bounded pipes. Linux сохранил stdout-file/combined
  stderr по одному routing fact, без разнесённых проверок ОС в service.
- CREATE_NEW создаёт только выбранный exact файл внутри owned temp staging.
  Parent file/directory pins запрещают замену до physical exit; они не
  наследуются. Проверяются local path, reparse, ordinary object, link count
  и volume/file ID. Protected DACL нового файла: parent administration,
  OWNER RIGHTS RC, unique Package SID RW; ACL каталогов/исходника/runtime
  не меняются. Реальные DAC/OWNER/execute/self-grant операции child denied.
- Exact output ownership сохраняется/fsync в прежнем profile intent **до**
  grant. После native drain удаляется только своя SID из текущего DACL,
  чужая конкурентная ACE сохраняется. Revoke failure сохраняет intent и
  запрещает успешную публикацию, даже при первом release из watchdog.
  Startup recovery не меняет подменённый объект/живого владельца.
- Независимый native child подтвердил дополнительный READONLY дефект:
  атрибут33 переживал retirement и штатный rmtree оставлял staging.
  Теперь после exit metadata проверяется по exact handle, снимается только
  READONLY (ARCHIVE32 сохранён), включая real creator-crash recovery.
  Ошибка этого шага не выдаётся за успешную очистку/публикацию.

### Независимые доказательства пакета

- Immutable baseline: настоящий FFmpeg успешно перепаковывал sample,
  но ordinary token/appcontainer0 и atomic_jobFalse дали ожидаемый RED.
  Это проверка поведения, не отсутствующий новый API.
- Итоговый native модуль: **24pass/0skip**,20.47с. Actual shipped FFmpeg,
  faststart с moov до mdat, **16010 одинаковых decoded audio/video records**;
  actual source/sibling/host/peer/output rights deny с ordinary controls,
  закрытые сеть/child, pin inheritance, cancel/next,7admission/5setup faults,
  current-ACE preservation, revoke/watchdog failure, creator crash/подмена
  и READONLY recovery. Ранние пять oracle/две compile ошибки не выдаются
  за продуктовые дефекты; отдельные настоящие RED сохранены.
- Один полный Windows клиентский gate: **5824pass/5fail/437skip**,28:00,
  CPU case включён,686 source/test/script SHA стабильны. Все24 новых и55
  прежних profile/atomic/sandbox/limits cases прошли. Full не all-green.
- Адресная hygiene дельта после full: **Windows23pass**, **Linux22pass/1skip**.
  Независимый автор добавил native producer в ledger вместе с actual
  profile/output retirement → cancelled PrepareWorker cleanup и сохранением
  чужого staging canary bytes/DACL и исходника; не просто whitelist.
- Linux общий медиатракт: **184pass/2skip**,116.653с (native70/70);
  финальная cleanup-status дельта **48pass/0skip**,21.573с. RLIMIT/FSIZE,
  full frame hashes/faststart, bounded diagnostics/ENOSPC/empty output,
  cancellation/physical ownership/next launch сохранены. Неизменённый native
  набор после узкого terminal-status изменения повторно не гонялся;
  нового Linux full нет, эти числа не суммируются с полным Windows gate.

Остались3 прежних conventions отказа (4имени/6текстов и blocked ignored PYC),
новых нарушений0. Ещё один full отказ — fragment discard terminal3s timeout —
сохранён отдельным P2 OPEN: current14/14 и coherent baseline14/14 прошли,
причина исходного наблюдения не доказана. Это не flaky classification,
не исправление и не основание увеличить3с. Independent baseline fixture
связывает archived process owner с downloader; assertions/таймаут сохранены.

Финальные Ruff/mypy153 и diff/map GREEN; карта139/2422 актуальна.
Evidence: `Windows/work/windows-remux-native-20261104/FINAL.md`,
`linux-routing/FINAL.md`, `linux-routing/cleanup-delta/FINAL.md`.
Exact-own profile directories, процессы, canonical roots и журнал очищены;
чужие активные resources следующей feasibility не затрагивались.

Границы: обычный AppContainer не LPAC; private AppData/registry и Windows
output byte ceiling остаются OPEN. Ни родительский size monitor, ни Job
memory/CPU не являются disk quota. Кодирование, внешние субтитры и плеер
не получили эту policy. Startup/cleanup события достаточны для диагностики;
новые награды за сам факт sandbox не нужны. Сборка/выпуск, установленные
программы, работающий VPS и source remote этим пакетом не изменялись.

## Windows native profiles, удаление Android и метаданные — 04.11.2026

Baseline `30aae76`; код и независимые проверки — коммит этой записи.
Общий клиентский gate завершён для всего пакета; последующие изменения
проверены адресно без повторения неизменённого native набора.

### Отдельная Windows identity на каждое native задание

- Прежняя общая Package SID позволяла соседнему native job открыть process,
  thread, token и duplicate handle даже с разными custom capabilities.
  Реальный baseline RED сохранён; derive-only SID также реально отказал
  CreateProcess с error2. Эти варианты отвергнуты, не повторять исследование.
- Atomic native job получает зарегистрированный profile без capabilities.
  Exclusive/fsync intent предшествует OS allocation; прежний process owner
  удерживает exact non-inherited child handle и удаляет profile после Job
  termination/physical drain. Отказ сохраняет intent для startup/uninstall.
  Recovery ограничен128 записями по4КиБ, проверяет signature/name/PID+birth,
  reparse, identity заменённого файла и JSON/TMP вместе. Чужие/живые/битые
  записи не удаляются и не дают считать recovery успешным.
- Исправлен signed Windows LONG HRESULT: реальный E_INVALIDARG раньше
  вызывал OverflowError вместо OSError, нарушая failure cleanup.
- Независимый native gate **27pass/0skip**: actual peer/host deny с ordinary
  positive control, durable intent/реальные OS directories,4setup faults,
  delete failure/recovery, json/tmp veto, collision/replacement/reparse/bounds,
  creator crash после profile allocation и настоящего CreateProcessW.
  DeleteProfile сохранил внешний canary за hostile junction; это локальное
  наблюдение, не универсальная гарантия Windows.
- Evidence: `Windows/work/windows-profiles-20261104/FINAL.md` и отчёты
  `windows-capability-identity-20261104`, `windows-derived-sid-20261104`.
  В итоговом полном Windows gate все55 native profile/atomic/sandbox/limits
  cases прошли, включая CPU budget без deselect; Linux55 platform skips.

Граница: это probe policy, не полный P0. Windows remux/player, ordinary Popen
startup gap, private writable AppData/registry и disk quota остаются в OPEN.
AppContainer не LPAC; public/AAPP чтение не считается секретностью host FS.

### Полное удаление неподдерживаемого Android

Прямая команда владельца заменила прежнее решение08.10 сохранять код на
паузе. Android дерево удалено пользователем после отказа automatic review;
проверены отсутствие каталога/локальных build caches и82 tracked deletions.
Убраны builder, APK CLI/publisher/manifest/certificate metadata, отдельная
документация, действующие правила/ссылки. Исторические DONE/release notes
и транзитивные esbuild platform packages сохраняют исторический смысл.

Отменены11 задач, а не объявлены исправленными: JS/yt-dlp, overlay,
FFmpeg/конвертер, личное видео, UI, приглашения, health, stale queuedIds,
cancel публикации, вытеснение загрузки историей и physical worker barrier.
Независимый автор убрал Android-only tests и сохранил desktop assertions
смешанных тестов. Actual publisher CLI baseline принимал APK до controlled
verifier, current отказывает до key/network; изолированный подписанный
Windows/Linux dryrun и отсутствие старых source/build путей проверены.
Исходный semantic набор38pass/1skip наОС (нет внешнего signing key),
отдельный absence1pass наОС; desktop release4pass наОС входит в дельту ниже.

### Согласованные метаданные 1.36.0

Версия приложения и `packaging/release.json` —1.36.0, settings17,
protocol23. Добавлена заметка04.11 с проверенными изменениями, без отката
формата данных. Version contract6pass и release notes8pass на каждойОС.
Это подготовка metadata; сборка/публикация этим пакетом не выполнялись.

### Общий результат, обнаруженные ошибки проверок и границы

Итоговые canonical full gates собрали6242case без deselect:
**Windows5799pass/6fail/437skip**, **Linux5973pass/6fail/263skip**,
без errors/xfail;28:08 и1:04:13.772 source/test hashes совпали до/после.
Это не all-green. Неизменённые native источники повторно не гонялись.

Независимый автор исправил только устаревшие fixture contracts:
подмена native factory в personal publication снимает вместе с ней private
atomic flag; Linux packaging positive fixture предоставляет обязательный
native guard. Production guards/Job/cancel/physical-owner assertions
сохранены. Achievement rollback oracle отдельно отличает законный пустой
initializer callback от award; та же ошибка воспроизведена на baseline,
реальный rollback/нет дубликатов/ACK сохранены. Achievement6pass наОС.
Адресная итоговая дельта после full: **39 разных green cases наОС**
(personal6/security15/version6/desktop4/notes8), не прибавляется к full totals.

Остались3 существующих conventions отказа (4имени/6текстов и blocked ignored
PYC), новых совпадений0. Linux pages timeout разобран независимо: current читал QML через Windows
bind mount, baseline — из tmpfs.253 побайтно тех же current файлов в tmpfs
прошли исходные assertions/60с за29.511с (baseline30.967с). Автор уравнял
stage src и включил unbuffered stdout; deadline/assertions не ослаблены.
Полный адресный модуль **3pass/0skip наОС**, включая реальные страницы,
startup modal priority и controlled timeout/cleanup. Production не менялся.
Отчёт — `Windows/work/android-removal-20261104/statistics-focused/FINAL.md`.
Исходные full отказы сохранены; их дельты не выданы за новый full green. Полные результаты,
хеши и cleanup0 roots/profiles/containers:
`Windows/work/android-removal-20261104/FINAL.md`.
Финальные Ruff/mypy153 и diff green; карта139 modules/2408 symbols обновлена.
Работающий VPS, remote, установки и публикация не затрагивались.

## Windows native: атомарное владение Job при создании — 04.11.2026

Baseline `51737be`; код и независимые проверки — коммит этой записи.
Закрыто окно между реальным CreateProcessW и последующим назначением Job
для native probe policy. Прежний owner, budgets, cancel/reap сохранены.

- `MediaFilePolicy.atomic_job=True` на Windows передаётся через FFprobe
  (и общий FFmpeg policy bridge). Job настроен до создания и указан в
  STARTUPINFOEX JOB_LIST; membership в точном Job проверяется до resume.
  Отказ attribute API/отсутствие membership не вызывает post-hoc fallback.
- Observer получает duplicated handle **точного** дочернего процесса до
  os._exit создателя, сразу после настоящего CreateProcessW и до возврата
  factory. На baseline этот handle остаётся WAIT_TIMEOUT258 через3с
  до cleanup (suspended orphan); новый процесс получает WAIT_OBJECT_0.
  Членство и512МиБ/60CPUс уже видны внутри возврата CreateProcessW.
- Native gate **6pass**, baseline **2 ожидаемых поведенческих RED**,
  не отсутствующий параметр/API. Проверены4 повторных native setup failure
  без утечки handles, stripping Job отказ до resume, FFprobe metadata/sample,
  cancel/next и обычный owned control.
- Смежные отдельные gates: **Windows101pass/2skip**, **Linux83pass/4skip**.
  Это не единый полный клиентский прогон; Windows-only/Linux-only skip
  отражают платформы. Прежний CPU quota gate не повторялся. Native probe,
  bounded capture, процессы, отмена, FFmpeg reader и real Linux remux green.
  Ruff/mypy153 и diff/map green;139 modules/2399 symbols. Conventions —
  прежние10 находок и blocked ignored pyc, без новых нарушений.

Первый независимый тестировщик достиг лимита после native/baseline gates.
Другой независимый автор завершил только недостающие смежные проверки,
переиспользовав сохранённые XML. Exact PID+creation identities прежних
children уже не живы, profile leases и собственные runner roots убраны.
Evidence — `Windows/work/windows-atomic-job-20261104/FINAL.md`.

Граница: ordinary Popen без atomic policy ещё использует post-hoc assign;
его startup gap оставлен в OPEN. Shared Package SID между заданиями также
ещё не исправлен. Этот этап не объявляет Windows remux/player безопасными.
VPS/remote/установленная MDA не менялись, выпуск не запускался.

## Windows: отвергнуты общая identity и SID без profile — 04.11.2026

Baseline `51737be`; независимая native feasibility, не исправление
production isolation. Проверки — коммит этой записи.

- Новый derived SID без CreateAppContainerProfile не запустил настоящий
  FFprobe: CreateProcessW error2 до child creation. Этот вариант не принят
  и не является документированным profile-backed API contract. Падающий
  исследовательский тест архивирован в evidence, не оставлен в default suite.
- Два child с общей Package SID и разными custom capability SID A/B
  корректно ограничили прямой CreateFile к файлу B. Но реальный child A
  получил VM/process/thread/token права к живому B, WRITE_DAC/WRITE_OWNER
  и действительно скопировал его event handle. Обычный положительный
  контроль подтвердил те же реальные объекты. Injection/impersonation
  не выполнялись: успешного доступа достаточно для отклонения схемы.
- **1pass эксперимента означает воспроизведение опасного поведения**,
  не security green. Исправление — отдельная зарегистрированная package
  identity или доказанное ограничение peer kernel objects — остаётся OPEN.
  Общий profile одновременных probe jobs также входит в этот остаток.

Test-only oracle `tests/fixtures/windows_media_peer_probe.cs` собран
существующим системным csc.exe; новый стек/пакеты не устанавливались.
Canonical runner, собственные target процессы/файлы, заранее настроенная
очистка: handles/SID arrays освобождены, ACL восстановлены, profiles убраны.
Отчёты — `Windows/work/windows-derived-sid-20261104/FINAL.md` и
`Windows/work/windows-capability-identity-20261104/FINAL.md`.

## Linux: изоляция copy-remux комнаты — 04.11.2026

Baseline `3d10770`; код и независимые проверки — коммит этой записи.
Закрыт отдельный этап P0: copy-video/copy-audio без subtitle track.

- `_PrepareWorker` включает policy у существующего FFmpegService owner.
  Exact readonly stdin и исключительно созданный RW stdout — разные inode;
  Landlock разрешает запись только в output. `/proc/self/fd/1` сохраняет
  самостоятельный read description второго прохода faststart. Размер
  ограничивает kernel RLIMIT_FSIZE: min(room ceiling, actual input+запас).
- Helper допускает только pthread clone с проверкой flags; fork/process,
  сеть, IPC, ptrace, чужие сигналы и лишние FD запрещены. Probe остаётся
  без потоков. Сохраняются AS512МиБ/CPU60с/FD32, очищенное окружение и
  parent-death kill; stderr и probe stdout проверяются как write-only pipes.
- Один bounded stderr reader обслуживает progress и diagnostics;
  неизвестные `KEY=value` не теряются, truncated tail не становится
  командой. 100% выдаётся после успешного wait, precreated пустой output
  не считается успехом. Существующие cancel/watchdog/reap/release сохранены.
- Полный поставочный sample после raw native и интегрированного remux
  декодируется с тем же хешем видео/звука:1281124 bytes framemd5,
  SHA256 `e86219b24ffbd6e10d67e30356a081173f3f17b7ff204be3d704089fa62281da`.
  Output4169018 bytes, moov перед mdat. Проверены actual EACCES чужого
  файла, EPERM сети/процесса, EFBIG на4096 bytes, отмена/следующий запуск,
  missing guard без обычного retry, сохранение existing/symlink/hardlink.

Независимое покрытие через штатные runners: итоговое **объединение**
Linux177pass/2skip, Windows107pass/2skip; это не один непрерывный green.
Основной Linux gate дал172pass/3fail/2skip: два ошибочных ожидания terminal
progress исправлены тестировщиком; настоящий дефект потери `KEY=value`
исправлен в reader. Финальная дельта affected reader modules +3 remux cases:
Linux36pass, Windows33pass. Непересекающиеся старые успешные сценарии
переиспользованы, counts прогонов не суммируются. Skip — отсутствующий
исходный VFW/MKV, не подтверждение этого пользовательского файла.
Immutable baseline старым supported API реально читает private canary и
даёт RED; новый protected process получает EACCES. Не missing-symbol test.
Evidence/исходники/исходные отказы/cleanup —
`Windows/work/linux-remux-sandbox-20261104/FINAL.md`.

Ruff изменённых production, mypy153 files и affected-file delta green;
карта139 modules/2399 symbols. Conventions — прежние10 совпадений и blocked
ignored pyc, новых нет. Docker проверяет native boundary, не SteamOS UI.
Windows remux, encoding/subtitles/GPU/player, sandbox AppData disk quota
и отдельное ограничение числа Linux kernel threads остаются P0 в OPEN.
Протокол/сервер/установленная MDA/remote не менялись, сборка не запускалась.

## Совместимость FFmpeg faststart и точного output grant — 04.11.2026

Baseline `3d10770`; independent experiments, не внедрение Windows remux
sandbox. Код проверок — коммит этой записи.

- Отвергнут `fd:` output: обычная перепаковка работает, но `+faststart`
  на обеих ОС даёт exit0/metadata success с повреждённым MP4. Перестановка
  stdin/stdout тоже даёт повреждение на полном sample. Нужны независимые
  open descriptions второго прохода; результат проверяется полным decode,
  не одним exit code/probe. Доказательства и точные команды сохранены в
  `Windows/work/ffmpeg-feasibility-20261104/FINAL.md`.
- Shipped Windows FFmpeg с одним exact-file ACE и pinned выходным файлом
  успешно выполняет faststart: **16010 decoded video/audio records**
  совпали с исходником, moov перед mdat. До ACE и для соседнего файла —
  отказ. Directory/input/sibling ACL и integrity label не менялись;
  protected DACL собственного output восстановлен побайтово.
- Полный Windows native module: **18pass**, 0 ошибок/skip,25.767с.
  Source manifests до/после равны, профиль/процессы/временные roots убраны.
  Evidence — `Windows/work/windows-remux-exact-file-20261104/FINAL.md`.

Production Windows remux этим не изолирован. Отдельная идентичность launch,
peer process/token/handle access, crash cleanup и disk quota остаются P0.
Custom per-launch capability SID — возможное продолжение исследования,
не доказанная замена отдельной идентичности child. Повторять эксперименты
`fd:` или менять технологический стек для faststart не требуется.

## Windows FFprobe: квоты памяти и процессорного времени — 03.11.2026

Baseline `6f6d7a6`; source/tests — коммит этой записи. Закрыт отдельный
ресурсный этап P0. Прежние AppContainer, handles, отмена и единственный
`popen_owned`/Job owner сохранены.

- `MediaProbePolicy` передаёт frozen `ProcessLimits` в существующий owner.
  Job настраивается до CreateProcess/assign/resume: committed memory всего
  Job512МиБ и user CPU60с на процесс. Создание потомков FFprobe запрещено
  отдельной AppContainer policy. Квота CPU проверяется ОС периодически,
  поэтому штатный wall deadline FFprobe остаётся обязательным.
- Это не RSS, процент CPU или обещание мгновенного завершения на60-й CPU
  секунде. Generic owned tree не получает обещания общего cumulative CPU
  budget; обычные запуски без policy не ограничены этими новыми значениями.
  Linux probe сохраняет свой native helper/AS/CPU policy; явный запрос
  неподдерживаемого общего resource_limits завершается до spawn.
- Некорректные типы/ноль/отрицательные/переполнение tick/pointer проверяются
  до native allocation. Отказ установки Job limits закрывает его handle
  и не запускает кодек обычным способом.

Независимое адресное покрытие: **Windows16pass/2 Linux-only skip**, Linux Docker
**13pass/5 Windows-only skip**. Windows — объединение15 успешных/2 skip
основного прогона и одной исправленной CPU-проверки; не единый непрерывный
green18. Пересекающиеся CPU delta/gate не суммируются.
Memory proof: обычный VirtualAlloc96МиБ без touch успешно commit/free;
тот же child с Job64МиБ получает native отказ. Проверены реальные Job
flags/values, обычный owned launch, настоящий поставляемый FFprobe
metadata/sample, отмена/следующий выбор и native setup failure до spawn.

CPU proof отделён от EOF pipes: exact busy PID равен Popen.pid, перед
циклом1.3с sleep, Job PROCESS_TIME1с. До cleanup ОС завершила его с
`STATUS_QUOTA_EXCEEDED` при6.390625с user CPU/9с wall. Sleep не расходовал
user CPU. Это реальное **периодическое превышение**, не строгий1с cutoff.
Первые6с capture timeouts не доказывают поломку ОС или её причину;
первоначальный2.5с верхний порог тоже отсутствует в Win32 контракте.
Итоговый тест ждёт native termination с отдельным30с safety deadline,
сохраняя workload/PID/query/exit-status. Продуктовый deadline не увеличен.
Immutable baseline без квоты проверяется тем же поведением; память,
CPU и отсутствие default Job flags дают реальные RED, не missing symbol.

Адресные `test_windows_probe_limits.py` и `test_process_limits.py` идут
через штатные платформенные runners. Отчёт, первоначальные отказы,
baseline, XML/source manifests/cleanup —
`Windows/work/windows-probe-limits-20261103/FINAL.md`.
После runtime gate исправлен только поясняющий comment в production;
исполняемые операции не менялись. Ruff изменённых production файлов,
mypy153 source files и diff check green; карта139 modules/2398 symbols.
Conventions сохраняет прежние10 находок и blocked ignored pyc, без новых.
Пределы Win32 описаны в
[техническом договоре](../PROJECT_RULES.md#протокол-комнаты-и-серверы).
Полная native RCE защита FFmpeg/player и disk quota sandbox остаются OPEN;
VPS, установленная MDA и remote не менялись.

## FFmpeg/yt-dlp: ограниченное чтение строк и безопасный прогресс — 03.11.2026

Baseline `b59ffd2`; source/tests — коммит этой записи. Закрыта конкретная
parent-memory граница P0; это не OS-изоляция самого FFmpeg/yt-dlp.
Раньше `for line in stream` выделял всю строку до последующего срезания.

- Общий `processes.iter_bounded_lines` использует ограниченный readline,
  хранит только последние max_chars физической строки и возвращает
  truncation flag после newline/EOF. Порция≤64Ки символов, память линейна
  установленному лимиту, не полной длине вывода. Новых потоков/owners нет.
- FFmpeg progress≤4096, stderr≤16000 символов; yt-dlp обе pipes≤4096.
  Обрезанный tail никогда не разбирается как progress/stage. Обычные
  записи и ограниченная частота callbacks сохранены; diagnostic tails
  содержат конец фактического вывода. Число сохраняемых строк не выросло.
- FFmpeg микросекунды ограничены неотрицательным qint64; yt-dlp использует
  общий finite numeric helper и qint64 boundary. NaN/inf/отрицательные и
  чрезмерные counters не приводят к ValueError/OverflowError или ложному
  подтверждению полученных байтов. Неизвестные numeric поля остаются0,
  как прежние NA; серверный commit по прогрессу не выдумывается.

**Независимый общий модуль:57/57 Windows и57/57 Linux, без skip.**
Включены новые real-child/stdout/stderr/no-newline случаи обоих владельцев,
ложные progress/stage в обрезанном хвосте, плохие complete numeric записи,
живые cancel при заполненных обеих pipes, ENOSPC, физический reap/release,
следующий запуск и настоящий соседний room codec. Прежние progress,
watchdog и output-tail assertions сохранены. Immutable baseline даёт
9 RED на каждой ОС:4 фактических `readline(-1)` с возвратом2097162 символов
и5 scalar/progress ошибок, без missing-symbol доказательств.

Тестовые iterable-only pipes приведены к реальному lazy bounded TextIO
контракту общим `tests/unit/controlled_text.py`; production fallback к
неограниченному iterator не добавлен. В длинных диагностических fixture
ID сохранены в хвосте, а assertions количества/recent/old/error/memory
не ослаблены ради изменения prefix→tail.
Новые проверки — `tests/unit/test_bounded_tool_lines.py`, штатные gates
через `scripts/test.ps1 -OnlyPytest`/`scripts/test_linux.ps1 -PytestArgs`.
Отчёт, команды, RED/green XML, source manifest и cleanup —
`Windows/work/bounded-tool-lines-20261103/FINAL.md`.

Результаты предыдущих native/probe gates использованы повторно: в их
функциях capture/launch изменений нет, добавлен общий line reader и его
клиенты FFmpeg/yt-dlp. Безопасность дочернего RCE, его CPU/RAM/disk quota
и остальные decoder-полномочия остаются P0 в OPEN. Журналы сохраняют
прежние уровни и privacy sanitation; отдельные достижения не вводятся.

## FFprobe: изоляция Linux и недоверенный ответ дочернего процесса — 03.11.2026

Baseline `b59ffd2`; source/tests — коммит этой записи. Закрыт следующий
этап P0, **не вся защита от взломанного сервера**. FFmpeg и плеер остаются
в OPEN. Существующий `popen_owned` владеет временем жизни процесса;
`MediaProbePolicy` выбирает платформенный launcher и seekable input.

- Linux x86_64: native helper накладывает Landlock ABI3+ и default-deny
  seccomp до запуска FFprobe. Только selected readonly input и public
  runtime; нет сети, новых процессов/потоков, IPC/ptrace/device ioctl.
  Лишние FD закрываются, capability sets0, NNP1, пять значений окружения
  очищаются **до загрузчика helper**, parent-death SIGKILL проверяет
  ожидаемый PID до/после установки. `fcntl` не разрешает F_SETOWN/F_SETSIG/
  O_ASYNC; чтение флагов и дублирование descriptor сохраняются.
- Hard limits: AS512МиБ, CPU60с, FD32, core0, file size0. Отказ Landlock/
  helper/контракта входа завершает попытку без обычного Popen fallback.
  C собирается общим `linux/build_media_probe.py`; тестовый Dockerfile,
  образ сборки и PyInstaller spec используют этот же helper. В GUI нет
  компиляции или Python preexec_fn. PyInstaller pin сборочного образа
  согласован с текущим6.22.3.
- Родитель читает binary stdout/stderr одним `capture_bounded` без reader
  threads: соответственно16МиБ/64КиБ, максимум64КиБ за чтение и лишь первый
  лишний байт; общий deadline/отмена действуют и после EOF обеих pipes,
  пока child ещё жив. Ошибка приводит к kill/reap/release, не ко второму
  communicate. Закрываются оба read ends, в том числе при ошибке параметров.
- JSON остаётся недоверенным: проверяются форма consumed fields,
  коллекции streams≤1024/packets≤131072, индексы≤65535 и packet size≤qint64.
  Повреждённый/слишком глубокий JSON, огромные int и вложенные объекты
  вместо скаляров возвращают None/{}; FPS не становится NaN/Infinity.
  Общие numeric helpers теперь обрабатывают OverflowError. Диагностика
  ограничена, содержимое полного hostile output в журнал не копируется.

**Независимые результаты; пересекающиеся totals не суммируются:**

| Gate | Windows | Linux Docker |
|---|---|---|
| Bounded capture, отмена, прежние process-owner/native boundaries |48pass|39pass/4 Windows-only skip|
| Linux native policy, factory, service, frozen-path и3 HTTP traps |40 Linux-only skip|43pass|
| Последующая JSON/numeric дельта + fresh real probe/sample/native positive |27pass|27pass|
| Поставляемый Linux FFprobe9.0.2: metadata/sample и trailing-moov seek |—|2pass|
| Точная пара OS adapters в conventions; запрет третьего/дубликата body |5pass|5pass|
| Подготовка файла в комнату: защищённые probe/sample, cancel и publication |40pass|40pass|

Capture RED на неизменяемом `b59ffd2`: stdout16МиБ+1 и stderr64КиБ+1
раньше принимались на обеих ОС. JSON RED загружает **оба** старых модуля
service/numbers:19fail/3 прежних passing controls из22 на каждой ОС.
У native helper hash-verified ранний prototype воспроизводит2 дефекта:
утечка preopened FD и переживание смерти parent; отдельный третий RED
показывает разрешённый раньше F_SETOWN(self). Обычные безопасные OS controls
с теми же canary/кодеком проходят; fail не имитируется отсутствующим symbol.

Linux43 проверяет настоящий H264/AAC, trailing-moov seek, native запреты,
resource queries/600МиБ allocation/FD exhaustion, отмену с физическим reaping,
следующий файл, отказ Landlock через реальный seccomp ENOSYS и окружение
через безвредный LD_PRELOAD/LD_AUDIT canary. Собран маленький настоящий
PyInstaller onedir artifact: `_internal/mda-media-probe` найден frozen
factory и успешно запускает FFprobe. Полный AppImage этим не проверен.

`watch/personal_video.py::_PrepareWorker` применяет ту же flat/native policy
к metadata и sample подготовки личного файла в комнату. Независимый
настоящий preparation сценарий воспроизводит прежний обход policy на
неизменяемом `b59ffd2` на обеих ОС; после исправления проверяет реальные
FFprobe metadata/packets, отмену на обоих этапах и следующий выбор. В40/40
вошли прежние worker/publication regression cases. Их контролируемый
Python stand-in проверяет physical ownership/Application epilogue, поэтому
не выдаётся за запуск кодека в sandbox: fake снимает только codec policy
при подмене binary и сохраняет реальные RO stdin и process owner.
Три новых real codec cases отдельно доказывают OS policy. Отчёт
`Windows/work/personal-probe-policy-20261103/FINAL.md`; cleanup завершён.

Команды — адресные файлы через `scripts/test.ps1 -OnlyPytest` и
`scripts/test_linux.ps1 -PytestArgs`: `test_bounded_process_capture.py`,
`test_ffprobe_cancellation.py`, `test_numbers.py`,
`test_linux_media_sandbox.py`, `TestNativeAdapterNameScope`, затронутые
Windows native/process-owner случаи и3 прежних remote reference traps. Точные selections, XML,
неизменяемые baseline и before/after hashes — в отчётах:

- `Windows/work/bounded-probe-20261103/INDEPENDENT.md` и `JSON_DELTA.md`;
- `Windows/work/linux-media-sandbox-20261103/evidence/FINAL.md` и checkpoint.

Linux43 относится к прежнему parser hash; отдельные27/27 подтверждают
последующую JSON-правку и реальные codec/native positives. Общий полный
клиентский gate из предыдущего пакета не повторялся без новой причины.
Ruff изменённых production файлов и mypy153 source files green; карта
обновлена139 modules/2396 symbols. Independent cleanup: свои процессы,
pidfds/pipes/IPC, временные runner roots и контейнеры отсутствуют.

Пределы: Linux — kernel6.6.87.2WSL2 в Docker, не SteamOS/полный AppImage;
Landlock не скрывает всю pathname metadata, public runtime читается.
Основной native gate использовал system FFprobe; отдельная дельта2/2
прошла с настоящим `vendor-linux/ffmpeg/ffprobe`9.0.2
(SHA256 `a5bd5e9f8d74ab2c6d7d9e2e2738ff6d67bf9613e7143e143ba8ebe9b06385fb`).
Исключение conventions относится только к двум точным OS adapter paths с
разными bodies; одноимённый третий модуль и копия тела по-прежнему дают
отказ. Прежние10 находок и blocked ignored deployment pyc остаются в OPEN.
Windows сохраняет ранее
описанные public/AAPP/private sandbox пределы. Byte budgets ограничивают
capture, а не точный RSS Python JSON. Настоящая60с CPU exhaustion не
гонялась. События отказа остаются диагностическими; отдельные достижения
за блокировку атак не вводятся. VPS, source remote и установленная MDA
не менялись; новый выпуск ещё не подготовлен.

## Windows: изоляция FFprobe комнаты средствами ОС — 03.11.2026

Baseline `0fd42fc`; source/tests — коммит этой записи. `flat_media=True`
запускает Windows FFprobe в AppContainer до первой инструкции кодека.
Существующий `popen_owned` сохраняет единственное владение Job, resume,
отменой, физическим завершением и release. Linux этим этапом не изолирован.

- Capabilities0, запрет дочерних процессов, ровно3 stdio handles; input —
  readonly regular fd0, остаётся seekable. Родитель передаёт выбранный
  executable, медиа не выбирает запускаемую программу. Нет PATH/cookies/
  proxy/FFREPORT/секретов родительского окружения.
- Read/execute handle удерживает executable при создании процесса. ACL
  файлов и каталогов не меняются, WRITE_DAC и запрос администратора не нужны.
  Неподдерживаемая ОС/API/отказ setup завершают попытку без обычного Popen fallback.
- Loader trace доказала ConsoleAllocate STATUS_CHILD_PROCESS_BLOCKED:
  скрытый console host конфликтовал с запретом потомков. Явный DETACHED
  устранил причину, не отключая запрет. Контроли с тем же окружением,
  без AppContainer и без ACL grant сохранили различие, а обычный codec прошёл.
- Независимые реальные проверки: h264/aac и MP4 с trailing moov; запрет
  чтения/изменения чужого файла, записи в input, loopback-сети и создания
  потомка; отсутствие лишнего наследуемого handle и parent secret.
  Проверены Job assignment failure, cancel, parent `os._exit`, kernel kill,
  поздний выбор после физической отмены и10 повторных запусков без утечки.
  Первоначальный прирост handles оказался удержанием уже закрытых Popen
  тестовой fixture; ordinary control показал ту же причину, cleanup исправлен.

**Итог:** Windows **35/35** (17 native+18 adjacent), Linux общий модуль
**14pass/21 честный Windows-only skip**; отдельная existing publication/
application boundary **1/1**. Native cleanup:0 profiles/leases/processes/
runner roots/own containers; source fingerprints до/после совпали.
Отчёт `Windows/work/windows-sandbox-20261102/FINAL.md` и XML `final-*-module`.
Точная новая платформенная граница внесена независимым тестировщиком в
conventions scanner; прежние нарушения и pin assertions не отключались.

Пределы: это обычный AppContainer, не LPAC; уже общедоступные AAPP-ресурсы и
свой private AppData/registry доступны. Изоляция player/FFmpeg, Linux и
родительский bounded capture остаются P0 в OPEN. Новые квоты Windows Job,
Win32k lockdown и защита от произвольной kernel RCE этим этапом не заявлены.

## Клиентские contracts и готовность архива SQLite — 03.11.2026

Baseline `0fd42fc`; source/tests — коммит этой записи. Продолжение общего
gate из предыдущей записи: Windows remainder2976pass/237skip/10fail;
Linux remainder3109pass/146skip/3fail. Linux collection выросла3223→3258
из-за добавленных во время прогона35 случаев (URL6/source28/provenance1),
поэтому totals не складываются и не выдаются за frozen полный green.

- Независимо восстановлены фактические contracts шести test modules:
  ровно3 pinned TLS transport и6 real SHA256 current/stale/trust случаев;
  schema9 и54/48 awards с прежними threshold/replay/reopen/integrity
  assertions;4 owner-карточки с неизвестными удалёнными значениями;
  handoff fake с действительным revoke consent. Server fixture теперь
  выполняет AppRunner cleanup и закрывает analytics SQLite до удаления.
- Native Windows flags0 для Downloads в изолированном профиле возвращал
  тот же точный отказ, что helper, даже после создания каталога; registry
  expansion не был положительным OS-контролем. Native agreement и2 ABI
  scenarios проверяют GUID/flags/result/exact allocated-pointer release/
  error logging; реальные пользовательские каталоги и реестр не менялись.
- **138 адресных случаев:** Windows137pass/1skip, Linux135pass/3skip.
  Отчёт `Windows/work/dependency-feedback-20261102/STALE_CLIENT_CONTRACTS_FINAL.md`.
  Recovery убитого runner и diagnostics idle отдельно прошли в root gate;
  повторять их без новой причины не потребовалось.
- Linux обнаружил настоящую гонку `ArchiveHandler`: file creation не
  означал commit таблиц. Ранний notification read теперь nonblocking empty;
  первый commit будит существующий listener даже без admitted события.
  Ошибки готовой БД не скрываются; прежний snapshot read сохранённых
  данных не ограничен готовностью нового writer. Независимый barrier
  держит настоящий sqlite connect до schema commit, проверяет fresh/saved
  inbox, readiness listener без событий, настоящую A53 без потери/повтора.
  Проверены прежние retention/reopen и все4 stale lease boundaries.
- Archive/achievement/playback module **119/119 на каждой ОС**. Pages
  **3/3 на каждой ОС**, прежний предел60с сохранён (полная страница41.28с
  Windows/57.26с Linux). Исходный timeout общего прогона не воспроизведён;
  это не объявлено исправленным production дефектом. При новом timeout
  тест сохранит last phase и bounded stdout/stderr после cleanup; это
  отдельно проверено controlled timeout. Отчёт `LINUX_INTEGRATION_FOLLOWUP_FINAL.md`
  в том же evidence root; исходные RED и manifests сохранены.

Проверенные закрытые пункты убраны из OPEN. Остаются только согласование
release settings16/17 при минорной сборке и отдельные прежние conventions
находки; ни версия схемы, ни проверки для этого не понижались. Установленные
приложения, работающий VPS и source remote не менялись.

## Docker сервера: установка, обновление и аварийное восстановление — 02.11.2026

Baseline `e407e9e`; source/tests — коммит этой записи. Поддерживаемые
install/update/configure/uninstall, backup/restore, owner analytics и экспорт
журнала используют один Docker deployment; старый venv мигрирует с прежними
UID/GID, сертификатом, данными, квотой и resource overrides.

- Контейнер: непривилегированный UID, readonly image/TLS, cap-drop,
  no-new-privileges, private PID/IPC, bounded tmpfs и журналы3×5МиБ.
  Прежние defaults128МиБ/0.4CPU/64pids сохранены. Нет host Docker socket,
  home/SSH/runtime mounts. Host networking нужен прежнему nginx/UFW и
  **не даёт сетевой изоляции** от localhost и исходящих соединений.
- Один restart owner — systemd; готовность подтверждает actual health с
  текущими protocol/status. Образ отката связан с фактическим Docker image
  ID, а не подвижным source tag. Соседние контейнеры и общий кеш не чистятся.
- Private durable journals установки, backup и restore сохраняют PID/start
  и identity файлов. SIGKILL между rename восстанавливается до следующего
  build; unknown/failed stop сохраняет данные/TXN. Уборка удаляет только
  записанный partial/резерв с той же identity. Общий lock исключает
  concurrent admin operations; supervisor не ждёт start/stop собственного unit.
- Исправлены первый stop failure, nginx rollback, отсутствующий UNIT при
  uninstall и недоступный Docker daemon. Fresh failure до создания unit
  больше не блокирует последующий install. Без аргумента размера upgrade
  сохраняет прежние **точные байты**, включая некратные МиБ; fresh default
  остаётся1024МиБ, явные0/размер применяются как раньше.

**Независимая проверка:** общий Linux gate **195/195** (34 новых lifecycle
и161 VPS/SSH/owner), затем только затронутые дельты **8/8 fresh recovery** и
**6/6 сохранение квоты**. Постоянный lifecycle module теперь содержит36
сценариев; реальные filesystem/SIGKILL/cleanup, command adapters для
systemd/Docker/nginx. Старый deploy contract обновлён по фактическому
runtime/Compose — **36/36 на каждой ОС**; три соседних server security
contracts — **3/3 на каждой ОС**. Полные исходные RED и manifest —
`Windows/work/docker-lifecycle-20261102`; остальные compatibility результаты —
`Windows/work/dependency-feedback-20261102/SERVER_COMPATIBILITY.md`.

Actual production image smoke отдельно подтвердил TLS health, непривилегированные
права, readonly/capability/resource policy, сохранение analytics identity и
graceful SIGTERM. Evidence `Windows/work/docker-server-20261102/FINAL.md`
относится к образу, а не к поздним journal deltas. Это Docker Desktop/Linux
с изолированными данными; настоящая systemd/nginx VM не проверялась.
Работающий VPS, установленная MDA и remote не изменялись. Остаточный риск
материализации больших backup/restore индексов записан отдельно в OPEN.

## Сведение общего прогона и URL-совместимость — 03.11.2026

Baseline `e407e9e`; source/tests — коммит этой записи. Полный серверный gate
после актуализации Docker contracts: Windows **648pass/6skip**, Linux
**653pass/1skip**,654 случая наОС. Новая HTTP verification, media cleanup,
очередь, аналитика, безопасность, два режима TLS и протокол включены.
Evidence `Windows/work/dependency-feedback-20261102/full-server-final-*`.

Общий клиентский gate обнаружил ошибку нового тестового окружения, а не
доказанный production crash: оно повторно закрывало переданный FD и оставляло
динамические Qt watchers на DeferredDelete после снятия fake. Независимый
автор воспроизвёл оба дефекта, исправил только тестовую очистку и проверил
порядок192 случаев: Windows189pass/2skip/1 старый card-count fail,
Linux191pass/1 тот же fail. Отдельные25 реальных TCP/TLS/Qt ACK-сценариев
на каждойОС подтверждают физический abort, bounded body, единственного
владельца и GET без повторного PATCH после потерянного финального ACK.

URL raw controls проверяются до trim. Исправлен реальный побочный отказ
безопасного внешнего NBSP: user-input cleaner обрезает Unicode Zs,
но CR/LF/NEL/TAB/Zl/Zp не принимает даже по краям. SOURCE/ROOM должны
содержать уже канонический URL; receipt публикует очищенный результат.
Сохранены interior/control/bidi/UTF8 bounds, LAN policy и отказ до изменения
RoomClient/WatchSession. Независимый итоговый клиентский URL/provenance gate
**297/297 на каждойОС**, server protocol/frames **23/23 на каждойОС**;
179 прежних protocol cases входят в297 и не суммируются с ними.

Decky reservation и diagnostics fixtures восстановлены по реальному API,
без удаления assertions. Для SOURCE_REFUSED отдельно проверены trusted
CookieService и room/no-cookie: только первый советует cookies, второй —
скачать и добавить файл. Отчёты `CRASH_ACK_FINAL.md`,
`URL_PROVENANCE_FINAL.md`, `CLIENT_EARLY_TRIAGE.md` в том же evidence root.
Общий клиентский результат остаётся негрин: предшествующие отказы и точная
передача сохранены в OPEN. Они не выданы за успешный полный прогон.

## Передача видео, подготовка и автоматический сон — 02.11.2026

Baseline `e407e9e`; source/tests — коммит этой записи. Закрытая часть
обратной связи 30–31 октября; сложное оформление ASS в MP4 остаётся в OPEN.

- Передача и SHA разделены optional HTTP `Upload-Finalize: async-v1`:
  final PATCH/status202 подтверждает все байты, UI показывает проверку,
  GET восстанавливает неизвестный результат без повторной передачи.
  Старый клиент без заголовка сохраняет синхронный200, core23 не менялся.
  Две физические hash-работы/32 pending jobs; отмена/quit удерживают
  reservation до завершения дискового owner, не блокируют WS-команды.
- Prepared cache переживает потерянный ACK и SOURCE-first. Optional item_id
  связывает подтверждение с той же отправкой; физическая публикация кеша
  заканчивается до fetch. Без item_id используется HTTP ACK. Частичный
  серверный offset возвращает UI в передачу только недостающего хвоста.
- Логи подтвердили две разные операции: подготовленные14.11ГБ удалены
  пользователем из очереди; другой исходник дал2.32ГБ, передан целиком.
  SHA сервера занял41.755с; клиент отказал за14с до успешного commit.
  Это не обрезание большого файла до2ГБ. В трёх ранних подготовках код
 4294967268=−28 и параллельный Errno28 подтверждают ENOSPC; тип stream3
  и единственная timestamp-причина не доказаны.
- FFmpeg сохраняет bounded конец stderr и полный sanitized command с
  maps/filters; ENOSPC не запускает бессмысленный CPU fallback. Прогресс
  monotonic, незавершённый процесс не даёт100%; faststart/финализация
  показываются отдельно. Timeout действует и до EOF stdout. Disk preflight
  суммирует будущие копии на одном фактическом filesystem; неизвестный
  размер не объявляется гарантированно помещающимся.
- Для MKV ASS/SSA сохраняется native ASS. Независимые real FFmpeg кадры на
  основном sample воспроизвели потерю PlayRes/координат и увеличение ширины
  надписи примерно2.5× до исправления; теперь bbox совпадает с исходным.
  SRT/VTT, remux/resize и libass burn измерены отдельно. MP4 mov_text не
  сохраняет всё сложное оформление ASS — этот остаток не закрыт.
- Один PlaybackInhibitor удерживает экран/idle sleep во время фактического
  play обоих плееров. Pause/end/suspend/quit освобождают Windows execution
  state, private Linux D-Bus connections/login1 FD. Старый ответ не
  восстанавливает удержание. Ручной сон и планы питания не изменяются.

**Проверки.** Независимые тесты и неизменяемый RED сохранены в
`Windows/work/upload-finalization-20261102/INDEPENDENT.md`:
267 client +190 server scenarios; после обновления Qt6.12/aiohttp3.14.5
весь этот модуль повторён — **267/267 и190/190 на каждой ОС**
(`Windows/work/dependency-feedback-20261102/upload-*-new-deps*`).
Media regression: Windows223pass/4skip, Linux225pass/2skip, evidence
`Windows/work/media-feedback-20261102/MEDIA.md`; отдельный subtitle visual
gate после исправления — **11/11 обе ОС**, `subtitle-geometry-green-*`.
Inhibit — **14pass/1Linux-only skip Windows,15/15 Linux**, old app hook RED;
новый `tests/unit/test_playback_inhibit.py` с настоящими runner-owned FD и
подменённым power transport, без изменения питания устройства.
Окружения принадлежат каноническим runners; работающий VPS не обновлялся.

## P0: границы недоверенного медиа — первый этап, 02.11.2026

Baseline `e407e9e`; source/tests — коммит этой записи. **Закрыт этот этап,
полная OS-изоляция native decoder остаётся P0 в OPEN.**

- Комната не получает CookieService; личный плеер сохраняет выбранные
  пользователем authenticated downloads. Конфигурации, script loader,
  nested references, unsafe playlists и cookies libmpv выключены после
  всех overrides; обязательный отказ приводит к закрытию handle.
- Общая flat-file policy запрещает HLS/concat в FFprobe комнаты и локальных
  postprocessor inputs yt-dlp. Сеть и manifests остаются у PublicEgress.
  SOURCE/ROOM и upload receipt принимают только bounded HTTP URL без
  credentials/управляющих знаков; validation предшествует изменению модели.
  Все Python protocol copies побайтово одинаковы, core23 сохранён.
- На baseline настоящие HLS/M3U с расширением MP4 достигали HTTP-ловушки
  из libmpv; concat открывал соседний media-файл. Исправление блокирует эти
  обращения, обычный sample успешно открывается тем же реальным libmpv.
  FFprobe HLS HTTP уже ограничивал upstream; новой старой дырой это не названо.
- Независимый media gate138 scenarios: Windows136pass/2Linux-only skip,
  Linux136pass/2Windows-only skip. Последняя URL delta — **179/179 обе ОС**;
  baseline70cases →52fail/18pass. Server protocol fixtures23/23 обе ОС;
  optional item_id добавлен native build_frames с фиксированным sample id.
  Evidence `Windows/work/hostile-media-*`, `hostile-source-*`; исходные
  HTTP/файловые ловушки не содержали настоящих секретов.

Формат и argv не изолируют выполнение native кода. Job/pidfd — владельцы
процессов; прямой IP остаётся виден своему серверу, состояние комнаты всё
ещё авторитетно задаёт сервер. TLS pinning и выданный этим же сервером hash
не доказывают честность скомпрометированного endpoint. Эти пределы и план
AppContainer/bwrap/broker записаны в OPEN и техническом договоре.

## Цвет действий отмены, возврата и выхода — 02.11.2026

Baseline `e407e9e`; source/tests — коммит этой записи. AppButton и закрывающие
IconButton используют существующий danger variant; действия остановки,
выхода из комнаты и отказа от скачивания оформлены так же. Decky сохраняет
нативный ButtonItem/геймпад, меняется цвет подписи. Системный OS menu не
получает несуществующих QML-свойств. Общий компонент не угадывает смысл по
тексту кнопки.

Existing UI gate165pass/2fail/2skip; два отказа устаревшей PlayerPage fixture
независимо исправлены по фактическому collections API уже готового
контроллера, strict QML warning assertions сохранены; дельта17/17 Windows.
Остальные успешные сценарии переиспользованы. Evidence
`Windows/work/dependency-feedback-20261102/qml-theme.*`,
`Windows/work/docker-lifecycle-20261102/qml-fake-green.*`.
TypeScript7 native typecheck и Rollup/TypeScript6 compiler API bundle прошли;
adjacent protocol/Decky gate159pass/15 environment skips на Windows.
Новых ручных требований нет.

## Предложения бота зависимостей и совместимость — 02.11.2026

После P1 исправлений прочитаны и применены PR5/11/15/16/9 с manifest/lock,
без merge/push в исходный remote. Source — коммит этой записи.

- Python: Qt6.12, aiohttp3.14.5, Paramiko5.1, Pydantic2.14/settings2.16,
  platformdirs4.14; pytest9.2/asyncio1.4.1, Ruff0.17, mypy2.4,
  PyInstaller6.22.3 и hooks2026.9. Серверный aiohttp security bound сохранён.
- Decky: зависимости/lock обновлены; TypeScript7 не предоставляет старый
  compiler API для Rollup. Native checker7 сохранён отдельным dev alias,
  совместимый compiler API6 используется Rollup и его harness. Bundler
  resolution/rootDir приведены к актуальному TypeScript; typecheck и
  bundle green, инструменты не попадают в runtime plugin.
- GitHub Actions сохраняют SHA pins, версии обновлены из предложений бота.
  Удалённые workflows не запускались и исходные коммиты не отправлялись.
- Поддержка Android остаётся приостановленной. Обновлены Gradle9.8/AGP9.4,
  Kotlin/Compose compiler2.4.20 и предложенные библиотеки; исправлены
  built-in Kotlin DSL/SourceSet API, compile SDK37 при прежнем target/min.
  SHA verification metadata расширена без отключения проверки; strict
  lint прошёл. Android-код компилируется, **103/105 unit проходят**, два
  существующих parity tests честно показывают frozen Android16 против
  server23. Номер не поднимался без реализации нового протокола, APK нет.
  Local SDK property escape исправлен; lint требовал реального rerun из-за
  устаревшего incremental report, после него strict gate зелёный.

**Проверки:** полный P1 модуль267 client+190 server на обеих ОС после
обновления; независимые новые P0/inhibit/subtitle/protocol проверки тоже
на новых библиотеках. `mypy src/mediadl`151 files и Ruff src/server green.
Общий conventions gate имеет только10 предшествующих нарушений, независимо
сравнённых с `e407e9e`, без новых. Его разбор и старая ignored editable
metadata, мешающая локальному `pip check`, отдельно сохранены в OPEN;
они не выданы за зелёные проверки. Evidence/версии/полные команды —
`Windows/work/dependency-feedback-20261102` и независимые module reports.
Ни установленный desktop, ни работающий VPS этим обновлением не заменялись.

## Аналитика своего сервера: долговечный архив и интерфейс — 02.11.2026

Baseline `e99ff7f`, source/tests — коммит этой записи. Закрыты **16 ID**:
**S01/S04/S07/S09/S15/O01/O02/O03/O08** и **A65–A69/A71/A72**.
Остаток K9/K10 сохранён в OPEN; следующий пакет не начат по команде владельца.

- Атомарный read_owner и единый UTC cutoff: sequence/метрики/итоги не
  смешиваются с concurrent commit. Текущий epoch не зависит от перестановки
  настенных часов. Caller transaction и readonly доступ сохранены.
- Защищённый SSH snapshot получает локально подтверждённую identity;
  общий pure parser сохраняет provenance, bounded daily dimensions и
  histogram counts. Legacy без provenance показывается, но не записывается
  как доказательство. Malformed/duplicates/truncated не становятся «чистыми».
- Archive9 использует существующие writer/transaction/общий admission.
  Receipts, положительные cumulative deltas, restore maxima и whole-batch
  overflow не дают повторно засчитать rolling snapshots или потерять worker.
  Итоги,7 наград и inbox переживают restart/rollup; gauges/p95 не складываются.
- CPU/активные sockets/reserved peers получают общий eligible интервал;
  длинные gaps не искажают средние. Отдельные показатели времени/готовности,
  shared rooms/viewer-hours, CPU/RSS/системной памяти, loop p50/p95,
  media/part места, committed/transport bytes показаны с охватом и unknown.
- В группе «Мои серверы» сохранённые карточки и подробности lazy,
  соблюдаются INFO/DEBUG/расширенный режим. Навигация не делает SQL;
  скрытая страница не читает БД и не удерживает details/анимации.
  Исправлен выход строк за край400px на Linux. Декоративные анимации
  кнопок/глифов убраны, анимации dashboard/ожидания сохранены.

| Договор | Независимые проверки |
|---|---|
| S01/S04/S07/S09/S15/O01–O03/O08 | Server atomic/epoch/sampler + durable storage/controller: конкретные значения, знаменатели, unknown, current period против cumulative |
| A65–A69 | Положительные/отрицательные пороги, same-server probe/local ready, max одного сервера для времени |
| A71/A72 | Настоящий HTTP upload/hash commit и повтор потерянного ACK; durable1/10 commits и inbox |
| Жизненный цикл | Общие Application/VpsInstaller/SSH task/archive/QML, delayed callbacks, отзыв SSH, hidden SQL, quit/drain |
| Хранение | Повтор/переупорядочивание/restore/overflow, отказ transaction и retry/reopen, shared bounded queue |

Сервер: Windows **65pass/1skip**, Linux **66pass**. Desktop: **209 сценариев
наОС**, результат сведён из module/delta прогонов с повторением только
затронутых проверок. Финальные UI9/9 на каждойОС включают настоящий Qt,
400/900px, темы, скрытие/сворачивание и раскрытие owner деталей.
Ruff9/mypy7 desktop+2 server GREEN, qmllint4 QML exit0, карта135/2357 обновлена.

Проверки подготовили независимые тестировщики. После лимита последнего
основной агент исправил QML и выполнил готовые проверки без их изменения;
это явно отмечено в итоговой консолидации. RED atomic/sampler и отсутствие
нового storage/UI договора на baseline сохранены. Матрица, команды, SHA13
source и границы — `Windows/work/owner-statistics-20261029/FINAL.md`.
Source tar SHA256 `203710794d870fe1fec6fddd2d6c47d40e81be968f7fac78e2c7fd6c3479dff6`.
Это Windows и Linux Docker, без заявления проверки KWin/gamescope/VPS.
Своих тестовых процессов/runner roots/контейнеров не осталось.
Сборка, публикация и обновление работающего VPS не выполнялись.

## Подтверждённая аналитика комнат: плеер и архив — 29.10.2026

Baseline `82cbd47`, runtime — коммит этой записи. Закрыты **R01/R02** и
**A17–A23/A25–A28**:13 точных ID. Остаток K2/K3/K9/K10 сохранён в OPEN.

- Настройки17: отдельное default-off согласие, связанное с адресом и
  сертификатом. Смена назначения не переносит псевдоним. INFO/DEBUG
  допускают сбор после подтверждения сервера; WARN/ERROR прекращают его,
  сохраняя предпочтение. Старый сервер без capability остаётся доступен
  для обычного просмотра и не даёт подтверждённых данных.
- Проверенный producer подключён к существующим physical samples после
  точного LOAD. Ранний loaded_revision, старый backend/generation и
  похожий URL не создают доказательство просмотра. Clock mapping относится
  к времени sample. Сон/transport/membership/revoke обрывают adjacency;
  resume сохраняет лишь подтверждённый тот же LOAD/source/peer/room.
  Local lease захвачен до Qt signal delivery, поздний callback не меняет
  новый сеанс. Нового poll, таймера и покадровой записи нет.
- Archive8: bounded admission через единственного writer, receipts и
  cumulative deltas в общей транзакции, max по scope защищает от restore.
  Gauges/p95 не суммируются, room-wide время не выдаётся за собственное.
  Неверные/противоречивые DTO и переполнение отклоняются до SQL writes.
  Независимый RED воспроизвёл убийство writer производной суммой population;
  GREEN подтверждает отказ и обработку следующего здорового отчёта.
- Карточки совместных сеансов/времени, играющей компании, своей очереди
  и организованных вечеров; роли и финалы по комнатам — расширенные.
  Нет наблюдения — «—»; участие в роли включает паузы. Получение11 наград
  и inbox атомарно, запись работает при закрытом dashboard. Чтение БД
  остаётся у видимой страницы; уровень приглушает карточки без потери итога.

| Проверенный договор | Независимый сценарий |
|---|---|
| R01/R02, A17–A23 | Cumulative own evidence, company thresholds3/5/10, negatives и durable финал с покрытием |
| A25/A26/A27/A28 |20min созданные комнаты и5 таких комнат;1/10 собственных substantial queue items, без сложения коротких scope |
| LOAD/lease/согласие | Accepted native/browser reports, early loaded revision, reentrant LOAD/source, HTTP revoke/late ACK, queued callbacks4 границ |
| Сон и restart | Suspend/resume owners, pending tail discarded, тот же LOAD после подтверждения; другая room не наследует его |
| Хранение и интерфейс | Duplicate/reorder/epoch/restore/overflow/rollback/reopen/rollup, hidden SQL, real QML420px/focus/dirty edit/Tab/advanced |

Windows **501pass**, Linux Docker **500pass/1skip** (Windows-only autostart).
Новые82 случая входят в этот состав. После правки прежних exact ID/card/
schema ожиданий повторены только6 затронутых сценариев наОС;495/494
неизменённых успешных результатов переиспользованы. Дополнительный
адресный consent-owner alias сценарий —1/1 наОС. Runtime не менялся после
freeze;10 SHA сверены. Исходники frozen tar SHA256
`3bf6d5a9941f80a4c722a774db775e7997092dbfa949794bfea3add2f142b418`.
Отчёт/матрица/команды/границы: `Windows/work/room-statistics-20261029/INDEPENDENT.md`.
Cleanup:0 своих Python процессов/runner roots/контейнеров.

Ruff/mypy изменённых владельцев прошли, карта133 модулей обновлена.
Conventions сообщил прежние одинаковые общие имена функций и короткие
UI-слова; новая реализация валидатора единая. Проверка не заявляет KWin/
gamescope или установленную сборку. VPS/source remote не менялись,
новые установщики этим этапом не выпускались. R05 connected/reserved,
R08 все meaningful созданные сеансы, уникальные финалы A24 и полный
queue/owner пакет остаются в OPEN.

## K2/K3: приём motion и управление без ожидания аналитики — 29.10.2026

Baseline `f0fa179`, независимые tests `2757ca2`. Закрыты воспроизведённые
дефекты инфраструктуры extension, без заявления полного K2/K3/K9/K10:

- Поздний подтверждённый интервал принимается после pause/source только
  внутри своего immutable playing окна. Source/item/revisions не берутся
  из нового ролика; membership/join/rejoin/takeover/consent guards сохранены.
- История ограничена120с/max256 окон. Overflow отмечается; после
  освобождения capacity текущий play получает окно от recovery now,
  пропущенное время не восстанавливается задним числом.
- CONTROL/NEXT больше не ждут analytics SQLite. `sequenced/v1` использует
  highwater/128 receipts для точного lease, один HTTP/WS command lock и
  прежние core handlers. Повтор/evicted/cancel не исполняет команду снова.
  Неизвестный исход закрывает stream и запускает обычное resume.
  Этот этап заменяет ещё невыпущенный disk-reserve путь предыдущего
  source-подэтапа: доставка честно названа `lease_at_most_once`, audit
  queued/unavailable отдельно от исполнения. Core23 не менялся.
- Клиент прерывает только фоновый summary/interval ради команд, сохраняет
  ID/bytes/deadline и максимум2 повтора. Consent не теряется; exhaustion
  явно учитывается как gap. Бюджет32 запроса/256КиБ включает active,
  фон оставляет4 места/32КиБ для управления.
- Повторный/concurrent/cancelled `AnalyticsStore.close` ждёт один terminal
  future; SQLite закрывается и при ошибке final flush, pool не остаётся жить.

Независимо: полный server Windows628pass/6skip, Linux633pass/1skip;
desktop affected120/120 наОС. Реальный Qt→aiohttp сценарий меняет комнату,
пока одновременно удерживаются summary и SQLite writer. RED на baseline,
изменённый договор и границы описаны в
`Windows/work/room-evidence-20261029/FINAL.md`; frozen6 source hashes
сохранены. Неверные первые server runs с корневым async config исключены.
После Ruff-only правок тестировщика повторены только затронутые38 server
и18 transport cases на каждойОС, без изменения runtime.

Также проверен pure `watch/room_motion.py`:82 случая наОС (81 общий+1
cross-source). Existing reports, bounded3 spans,≈5с batches и≥1с реального
EOF tail, clock envelope/trim, source/lease boundaries, explicit drop,
без нового poll/timer/clock/I/O. Независимый RED нашёл повторный EOF storm;
terminal guard убирает повторные gap callbacks до нового воспроизведения.
Это фундамент, ещё **не подключённый** к LOAD/opt-in/archive/UI; root
integration остаётся в OPEN и не выдаётся за готовую статистику комнаты.

Тестировщики достигли лимита после green, до финального commit/report.
Основной агент сохранил их неизменённые тесты коммитом `2757ca2`, сверил
runtime SHA, собрал сводку по сохранённым XML/logs; проверки не писал.
Остатков runner roots/test processes/owned containers нет.
Ruff и целевой mypy затронутых владельцев прошли;8 прежних ошибок mypy
`server/app/main.py` подтверждены одинаково на baseline и текущем коде,
выводы сохранены. Карта131 модулей обновлена. KWin/gamescope, установленная
сборка и работающий VPS этим пакетом не проверялись; выпуск не выполнялся.

## K1: логическая история, календарь, дорожки и коллекции — 29.10.2026

Исходники `ba75c67`, baseline `3d70b64`/`f0fa179`, независимые tests `a37f6ea` и `b61a6f8`.
Закрыты P06/P07/P08/P10/P11/P12/P13/P16/P17/P18 и точные A08–A16.
Это19 ID, не весь каталог и не остаток K1.

Schema3 связывает session/visit с точным physical LOAD; restart/handoff
того же просмотра не создаёт повтор. Архив7 сохраняет logical time/coverage,
историю100 последних источников, отдельные неизвестные длительности/даты,
локальные дни/часы/UTC offset, сеансы p50/p95 и фактически применённые
аудио/субтитры. Скачок часов сохраняет известное время без выдуманной даты.
EOF без покрытия не выдаёт досмотр; повторный EOF без новых данных не
создаёт поток записей. Избранное, явные коллекции и открытие recap имеют
commit ACK; поздний ACK/таймаут/смена плейлиста не меняют новый выбор.
Запись продолжается вне dashboard, чтение/дополнительные блоки — только
на показанной странице; настройки уровня и скрытые условия сохранены.

| Проверяемое поведение | Независимое доказательство |
|---|---|
| P06/P07/P08/P10, A08–A11 | Union/EOF/unknown, разные visits и physical reload, переупорядоченные продолжения; точные полные и отрицательные условия |
| P11/P12/P13 | Logical p50/p95, неизвестная календарная дата, midnight/DST/скачок часов, seek/sleep |
| P16, A12/A15 | Durable коллекция, настоящий UI,15с ACK/retry/stale selection/shutdown; recap только после onOpened |
| P17/P18, A13/A14/A16 | Applied track epoch/refused/delayed selection, реальный Linux libmpv, реальные local/url substantial visits |
| Жизненный цикл и миграция | Rollup/reopen, несколько writers, rollback, main UI и прежний bookmark; repeated EOF не создаёт SQL storm |

Общий40-файловый модуль: Windows823pass/10skip, Linux Docker833pass/0skip.
Прежние exact ID-set/schema/card-count ожидания исправлены тестировщиком;
после этого повторены только4 затронутых случая наОС, остальные успешные
результаты переиспользованы на неизменном production. Windows skips —
Linux-only/native player и недоступный symlink; нативный плеер проверен
в Linux/Xvfb, не в KWin/gamescope. Адресные43 backend/awards green и
реальные baseline RED сохранены. Найденные contradictory totals, потеря
unknown calendar/logical time, late chronology/overlap и повторные EOF
исправлены до финального gate.

Отчёт: `Windows/work/k1-history-20261029/independent-final.md`;
результаты `module-final-results.json`, исходники `module-tested-source.tar`
SHA256 `a46305afa984ebd3c9f4dea29d6ff956f734e644bcdb045e2196a8c1a317898e`,
manifest SHA256 `fbc40a0c4d9eb32b4aa08bb05fe4751179e5e3b65ef9bd732a7c4b8fae39f91d`.
Все231 source hashes сохранены; cleanup:0 runner roots/processes/containers.
Ruff/mypy13 изменённых Python файлов и карта130 модулей обновлены.
Члены коллекций/полное продолжение, personal/cache origin, авторы и
расширенный recap/сочетания остаются в OPEN; сервер/VPS не обновлялся,
новые установщики ещё не собирались.

## Серверные владельцы аналитики и optional transport — 29.10.2026

Baseline `249d852`, независимые tests `1473719`. Закрыт source-подэтап
K2/K3/K9/K10: optional `/analytics/v1`, отдельное согласие, exact socket/
peer/room/membership lease, motion receipts и120с raw-window с atomic
lifetime rollup, совпадающие source/revisions/pair для overlap/финалов.
Core protocol23 сохранён, две копии побайтово равны. Команды проходят
существующие core handlers через durable reserve/receipt; retry не
переисполняет, незавершённая reservation остаётся indeterminate.
Qt FIFO хранит frozen bytes, active входит в256КиБ, reply≤64КиБ,
общий deadline30с/максимум2 повтора; revoke/reset и reentrant abort ограждены.

Owner history доступна только trusted SSH/read-only CLI; тариф/backup/
изолированная проверка restore/revocation — отдельные явные admin-команды.
Traffic измеряет завершённые записи, не Content-Length. Новые отказные
проверки нашли Windows fsync, утечки/остатки failed backup и перезапись
чужой SQLite при гонке. Исправлено private staging→fsync→atomic no-replace
link; источники/target закрываются при отказе, чужой файл сохраняется
побайтово, готовый backup не удаляется при одном отказе audit receipt.

Полный server gate: Windows588pass/7skip(141,89с), Linux594pass/1skip
(58,41с); affected desktop owners88/88 на каждойОС; дополнительная
recap граница29→30наблюдаемых дней1/1 наОС. Всего добавлены53 server и12
Qt transport случаев, включая реальный local HTTP и core RoomClient path,
2–10peers/jitter, rollback/fold/restart/lostACK, queue и consent/stale leases.
Отчёт, команды, SHA и cleanup:
`Windows/work/server-analytics-20261029/independent-report.md`.
16 runtime/protocol hashes неизменны после прогона; Ruff и mypy4новых
server-модулей с Python3.10 target прошли. Runtime — Python3.12;
реальный Python3.10/KWin/gamescope этим прогоном не заявляется.
Временных runner roots, Python и Docker containers не осталось.

Это не завершение всех ID каталога: root interval/snapshot ingestion,
opt-in UI, owner dashboards и награды ещё в OPEN. Установщики не собраны,
работающий VPS и remote не изменены.

## Периоды, порядок разделов и уведомления достижений — 29.10.2026

Исходники `249d852`, baseline `3d70b64`, независимые tests/checks `a106e48`. Закрыта обратная
связь владельца28.10: «Общее» первым и по умолчанию;7/30 дней,
«3 месяца»(90 дней), «Полгода»(180), «Год»(365), «Всё время»;
новые достижения показываются существующим модальным AppDialog,
полученные скрытые награды выделены золотистым цветом и знаком✦.
Стабильные ID сохраняют связь карточек/наград с разделами.

SQL читает все сохранённые дневные итоги, а не последние30 дней.
Многолетний график рисует максимум60 календарных столбцов, сохраняет
точные суммы и выбор дня внутри интервала. Выбор периода использует
готовый снимок; скрытая страница не читает БД и не продолжает анимации.
Удаление raw/истории загрузок не удаляет дневные итоги.

Main DB6→7/archive5→6 создают durable inbox в транзакции открытия награды;
прежние награды не превращаются в новые уведомления при обновлении.
Очередь работает независимо от страницы статистики; ACK переживает
скрытие/закрытие, повтор/устаревший ACK не открывает окно заново.
Модальные окна и ожидающий settings ACK стартовых заметок имеют приоритет:
реальный RED наложения ReleaseNotes/Achievement исправлен явным состоянием
старта, без ожидания произвольных секунд. Закрытые скрытые награды
по-прежнему не выдают условия или процент.

Независимо: Windows203/203 + дополнительная проверка hidden1/1;
Linux Docker/Xvfb203/203 + hidden1/1, без skips. Windows JUnit145,194с;
для Linux сохранён полный успешный log, JUnit не был сохранён.
Отчёт `Windows/work/analytics-complete-20261028/ui-independent-report.md`,
точные203 node IDs — `ui-module-nodeids.json`. Нужные отказы воспроизведены
на baseline; устаревшая проверка формата числа байт явно исключена как
ложный RED. Static Ruff/mypy проверены для изменённых UI владельцев.

Прогоны относятся к14 файлам `ui-tested-source.tar`, SHA256
`12bbb97315d80f50a5e82458414c97b6748a0b9ca88896058ca4d4e757564110`;
SHA256 описи `45c3c081a313c1d40cdd0dfd27d035df12900842acad6380c29d1fed952b9942`.
Этот UI срез фиксируется отдельно от последующих, пока непроверенных
K1/server правок. Оба прежних субагента достигли лимита после UI gate;
новый независимый тестировщик восстановил доказательства без повторного
прогона и подтвердил очистку:0 task Python/FFmpeg/mpv,0 runner containers,
временный root отсутствует. Пользовательские процессы не тронуты.
Нативный Deck/KWin/gamescope этим прогоном не проверялся. Весь каталог
аналитики не закрыт; новый выпуск пока не собирался и не публиковался.

## Выпуск 1.35.0.142 / Linux 0.13.0.33 — 28.10.2026

Опубликован [v1.35.0.142](https://github.com/Dilichan/MDA/releases/tag/v1.35.0.142).
Исходники `b406fbf`, независимые source-тесты `784ba24`, финальные
проверки упаковки/fixtures `10e9eba`, метаданные сборки `9941a8d`.
Включены проверенные после141/32 локальный прогресс, постоянные/скрытые
достижения, группировка и интерактивные графики, content-учёт K1a.
Добавлены семь content-карточек и четыре награды; всего41 карточка и27
определений наград. Остаток каталога —285 неполностью покрытых ID —
сохранён в OPEN, весь K1 и каталог этим выпуском не закрываются.
Settings16/protocol23 сохранены, main DB6/archive5 мигрируют прежние данные.

Сборка штатными `build.ps1 -SkipTests -KeepComponents` и
`build_linux.ps1 -SkipTests` из существующего cache r1331. До сборки
223 runtime-файла сверены с зафиксированными исходниками; Windows smoke
подтвердил готовое окно и активацию первого экземпляра вторым запуском.
После сборки production не менялся. Карту кода и static gate прошли:
Ruff, mypy139, conventions3508, index125 модулей/2251 символ.

Независимый отчёт и команды:
`Windows/work/content-history-20261028/INDEPENDENT_REPORT.md`.
Полный Windows gate:5091 pass/29 fail/1 teardown error/325 skip
(5446 случаев,1353,190с); полный Linux:5211 pass/25 fail/209 skip
(5445 случаев,3111,482с). Все отказы разобраны: прежние тесты не ждали
async LOAD, API stubs/AST отстали от общего helper, PlainText scanner
ограничивался четырьмя строками, startup fixture предполагала70мс работы
cookie worker. Assertions продукта сохранены; scanner усилен, ожидания
привязаны к событиям. Первый Windows delta:96 pass/18 fixture fail
(17 ошибочных обращений к `.source` при адаптации и старый scanner);
исправленный ownership/scanner:74/74 pass, startup:3/3 pass.
Свежий Linux affected module:123/123 pass. Полный набор повторно не запускали;
первичные отказы закрыты этими адресными результатами на прежнем runtime.

Фактические пакеты: Windows frozen2/2 pass (60,784с), Linux frozen2/2 pass
(121,338с). Проверены17 PYZ code objects,75 QML файлов, номера142/33,
выполнение извлечённого frozen union/ledger,27 определений наград,
main6/archive5 и сохранение legacy raw2000. Recovery восстановил исходный
файл побайтово, сохранил чужой файл, удалил свой журнал и завершился с0;
обычный запуск также завершён с0 без потомков. В Docker/NTFS cold extraction
до первого sample заняла42,982с: вместо прежних общих65с/30с ожидание startup
отделено от sampling/recovery. Фактический интервал samples30,012с остаётся
в строгой границе29–40с. Sampling0,735мс, CPU0,033%, RSS109285376байт —
короткий замер Linux service/offscreen, не физического Deck/KWin/gamescope.
Итоговый cleanup:0 собственных Windows roots,0 test containers,0 task processes.

GitHub latest — nondraft/nonprerelease142; размеры и GitHub-computed SHA
всех трёх payload совпали с локальными пакетами и скачанной описью.
Настоящие `releases/latest/download/latest.json` и `.sig` проверены
клиентским Ed25519 verifier: Windows1.35.0/build142, Linux0.13.0/build33,
вложенный `.run` совпали. Публичный README побайтово совпал с описью;
remote main и чистый clone имеют commit `7c39ec1e1da094d42b37873c0a2a94af450dc0ef`.
Windows188706446байт, SHA
`2da24b41a8a697e04a059e7e0c6ccbd50abb4d0dced5fe4c14c3e4d118d9f798`;
AppImage/.run340797944байт каждый, SHA
`cd4d942d743d27c2223a61f322d19237668e8f25fb3a9c689ee607135147d926`.
Evidence сборки/публикации: `Windows/work/release-1350`, включая
`published-verification.json` и скачанную опись/подпись. Работающий VPS,
исходный remote и профиль пользователя не менялись.

## K1a: покрытие между открытиями и разные финалы — 28.10.2026

Исходная ревизия `0c9f47c`. Закрыты **P03/P04/P14** нового устойчивого
учёта и точные условия **A01/A04/A06/A07**. Весь K1 не закрыт: личная
история/срезы, logical sessions, локальный календарь, дорожки, подборки и
recap остаются в OPEN. P06 требует отдельного unknown duration, P08 —
отличать возвращение от нового физического LOAD внутри одного просмотра.

- Общий LOAD-владелец связывает content ID с exact player, физическим
  source/generation/backend и ревизией вызова. Синхронные reports внутри
  LOAD пропускаются; reentrant LOAD, stop и retire снимают прежнюю привязку.
  Изменившийся заранее playlist.current не переименовывает старый report.
  Локальная identity — готовый bookmark ID, ссылка — исходный URL LocalCopy
  через прежний normalize_url. Local/url разделены; временный файл и
  loopback не используются как устойчивая identity.
- Schema2 добавляет content_id и независимый EOF/final. Старые schema1
  принимаются как неизвестный источник. Archive schema4→5 создаёт
  viewing_content/viewing_totals в транзакции миграции; main6/settings16/
  protocol23 прежние. Новых worker, polling, сетевых сообщений и GUI I/O нет.
- Один SQLite writer атомарно обновляет receipt, итоги открытий, union
  источника и ledger наград. Повтор/reorder не прибавляет время;
  source/backend/content/schema receipt неизменны, интервалы не теряются.
  Union ограничен4096 интервалами на источник; при превышении остаётся
  доказанная нижняя граница, остальное медиавремя неизвестно, а не повтор.
  EOF и90% union дают один досмотр источника даже через разные открытия.
- В «Мой просмотр» добавлены семь INFO-карточек: разные источники,
  уникальное покрытие, повторные участки между открытиями, разные финалы,
  повторно открытые источники, медиавремя без точного учёта повторов и
  ограниченная детализация. Технические поля скрываются общим расширенным
  видом; при недоступном уровне карточки приглушены. Прежний opening-repeat
  сохранён как расширенный показатель «Повторы в одном открытии».
  Старая история остаётся в прежних общих итогах, не получает вымышленные
  identity; граница нового учёта объяснена на странице.
- Четыре новые постоянные награды: A01 —60 секунд одного подтверждённого
  открытия, A04 —100 часов суммарно, A06/A07 —10/50 разных финалов.
  Прежние23 ID/заработанные условия сохраняются, всего27 определений.
  A05 версии2 принимает также первый content-финал, набранный через
  несколько открытий; уже полученная версия1 сохраняет прежние доказательства.
  Сбор продолжает работать вне страницы и использует выбранный INFO/DEBUG.

Независимые evidence: `Windows/work/content-history-20261028/INDEPENDENT_REPORT.md`,
source/test SHA, XML/журналы и cleanup рядом.
Тестовый коммит `784ba24`; SHA манифеста11 production-файлов —
`27812f4dded130f76db2a4f929b64873f230e2454ed2c7e28f3b59b6e51469f3`.
Обратный ход использует
согласованные старые core/database/observer/archive/controller из git archive,
без подмешивания новых наград. Baseline показывает отсутствие schema2,
content-истории и новых условий наград.

Windows общий модуль: **322 passed /1 symlink skipped (80,427 с)**;
Linux Docker: **324/324 passed (99,165 с)**. Последний Windows delta
content+настоящий QML: **24/24 passed**; повтор общего модуля после
поясняющего Text не требовался. Покрыты retry/reorder/изменение receipt,
90%+EOF, cap/unknown, два SQLite writer и очистка download-истории,
rollback/retry/reopen/rollup,60 отдельных секунд против одного открытия,
уникальность10/50 финалов, future selection/late epoch/reentrant LOAD,
110 серий и настоящие страницы/карточки/награды/hidden cancellation.
После находки A05 отдельно проверены10 финалов через разделённые открытия
и неизменность earned A05v1; результаты финальной дельты находятся в отчёте.
Финальная дельта A05: по40 passed на обеих ОС и по1 адресному green после
исправления ожидания отсутствующего нулевого счётчика в fixture. Контракт
заметки/установщика:24 passed Windows,25 Linux вместе с адресным A05.

Ruff/mypy10 исходников, conventions3508 и карта125 модулей/2251 символ
пройдены. Raw100000/legacy64MB границы прошли в общем модуле и не
повторялись в последней адресной дельте. Собственных тестовых каталогов,
контейнеров и Python-процессов не осталось. Linux — Docker/offscreen;
физический Deck/KWin/gamescope этим пакетом не заявляется. URL обозначает
источник, не полную проверку его байтов; новые личные публикации с другими
media ID автоматически не объединяются. Установщики этого пакета включены
в проверенный выпуск1.35.0.142/Linux0.13.0.33, см. запись выше.

## Группировка статистики и интерактивные дневные графики — 28.10.2026

Закрыта обратная связь владельца со снимком графика. Исходная ревизия
`bf660a9`; исходники и этот результат фиксируются общим коммитом.

- «Загрузки»: количество, объём и длительность сохранённых файлов.
  Время работы приложения, CPU и RSS перенесены в «Общее»; технические
  поля по-прежнему требуют расширенного вида и DEBUG. Прежние ID групп
  достижений сохранены. Выводы и награды относятся к своей группе.
- Графики есть только в загрузках и личном просмотре. Периоды 7/30 дней,
  итог периода, максимум за день, дата, точные значения и единицы;
  у загрузок также объём. Можно выбрать день мышью или касанием,
  пользоваться стрелками/Home/End в графике и кнопками соседних дней.
  Подсказка и постоянная панель показывают подробности выбранного дня.
- ISO-дата сохраняется при обновлении, если остаётся в периоде. Нулевые
  дни доступны; пустой ряд и отсутствие INFO объясняются явно. Просмотр
  показывает даты UTC и не округляет положительные доли минуты до нуля.
  Длительный итог дополнен временем до секунды.
- Выбор дня/периода не читает БД и сеть. Скрытая страница отменяет pending
  чтение, останавливает обновления и скрывает подсказку; сбор событий
  продолжает работать по выбранному уровню. Новые события для этой задачи
  не нужны: используются существующие дневные агрегаты загрузок/просмотра
  и измерения ресурсов. Схема БД и протокол не меняются.

Независимая проверка: `Windows/work/statistics-ui-20261028/INDEPENDENT_REPORT.md`,
SHA исходников, XML/журналы, снимки 400px dark/900px light и очистка рядом.
Тестовый коммит — `8df6a80`; SHA манифеста трёх проверенных исходников —
`3cf3132b1f9a120756d7d35fe3bedbfaa31844d5ed44f22159aa62e78370504f`.
Baseline: два red — отсутствовали общая группа и интерактивный компонент.
Windows: **12/12 passed (42,056 с)**; Linux Docker:
**12/12 passed (55,511 с)**. Настоящие QML/страницы приложения: обе темы,
400/900px без выхода содержимого за окно, mouse/touch/keyboard/Tab и
accessibility, точные значения/нулевые дни, сохранение выбора, уровни и
одновременная запись с удержанным/отменённым чтением. Скрытое чтение и
выбор дня/периода дают ноль дополнительных dashboard reads.

Проверки Ruff и mypy контроллера пройдены; conventions — 3498 функций,
карта — 123 модуля / 2244 символа. Собственных временных тестовых каталогов,
контейнеров и Python-процессов не осталось. Linux — Docker/offscreen,
физический Deck/KWin/gamescope не заявляется.
Новой сборки или публикации этого исходного пакета не было; оставшиеся
пакеты каталога аналитики сохраняются в OPEN.

## Локальный просмотр: папка, серия и постоянная позиция — 28.10.2026

Исходная ревизия `675d83e`. Закрыта задача восстановления локального
просмотра; main schema5→6, archive4/settings16/protocol23 без изменений.
Функциональные bookmarks записываются при любом уровне логирования.

- БД хранит последний выбранный каталог, эпизод/позицию и завершённость.
  Повторное добавление110серий выбирает прежнюю87-ю и возвращает таймкод;
  повтор той же папки не создаёт ещё110строк плейлиста. Старт приложения
  лишь восстанавливает папку диалога и сам видео не включает.
- Device/inode, размер/mtime и ограниченный отпечаток поддерживают обычный
  rename/move, symlink и однозначный перенос между файловыми системами.
  При неоднозначности либо изменившемся same-inode содержимом автоматический
  возврат не применяется. Отпечаток96КиБ — не полная проверка всех байтов.
- Один ленивый I/O owner имеет два независимых latest lookup и ограниченные
  coalesced checkpoint. Stat/hash/SQL вне GUI; сохранение каждые10с по
  существующим reports и при pause/switch/sleep/stop/closing, с drain перед
  закрытием БД. Ошибка хранения даёт явное уведомление и сохраняет прежнюю
  запись; просмотр может продолжаться без предполагаемой позиции.
- Один source epoch защищён source/generation/backend и монотонной границей
  принятых timestamp. До настоящего seek ACK ноль не заменяет закладку;
  ручная перемотка отменяет автовозврат. Завершённая серия уступает следующей,
  последний завершённый эпизод не стартует сам, добавлена кнопка «Сначала».
  Комната личную позицию не использует.
- INFO-счётчик `local_resumes` и расширенная карточка учитывают подтверждённый
  возврат и последующее движение, не одно намерение seek. Это источник для
  K1; полная личная история/unique session/остальные условия K1 не заявляются.

Независимая проверка: `Windows/work/local-progress-20261028/INDEPENDENT_REPORT.md`,
source/test manifests, журналы/XML и cleanup рядом. Baseline: настоящий
контроллер после переоткрытия выбирал1-ю серию вместо87-й и не отправлял
seek137с (два red). Тестовый коммит `dffc988`; manifest9 исходников
`aee7daf8d24346a01dbe39d5b9c6fa629d7c974490a518696254c17764b5f018`.
Проверкой найдены
и исправлены late timestamp (11с поверх137с) и18 Windows-регрессий регистра
пути/звука/субтитров. Assertions названий/дорожек сохранены; alias принадлежит
существующему Choices, без второго владельца выбора.

Модуль Windows: **370 passed/1 skipped (75,198с)**; Linux Docker:
**372/372 passed (117,067с)**. Финальные адресные сценарии Linux34/34
(61,332с); Windows28 passed плюс5 адресных green после исправления ожидания
живущего idle worker в тесте. Наборы пересекаются. Покрыты110серий,
перенос/замена/неоднозначность, rollback/retry, pending lookup/track question
и быстрые команды,10с/сон/закрытие, настоящий SQLite counter/dedup/rollup/
reopen и настоящий QML папки/карточки. Linux с настоящим libmpv/IPC:
возврат1,3667с→свежий1,7333с→ещё5,4с без самопаузы; durable counter=1.

Ruff и mypy137 исходников пройдены, conventions3498, карта123модуля/
2244символа. Собственных runner-корней/контейнеров/тестовых Python0.
Windows symlink пропущен из-за прав, тот же сценарий пройден Linux.
Физический Deck по настроенному SSH недоступен; он не заявляется проверенным.
Новой сборки/публикации этого исходного пакета не было; независимые проверки
не затрагивали установленные профили. Новый неподключённый Timeline относится
к следующему UI-пакету и не входит в данное закрытие.

## Расширенная статистика и долговечные скрытые достижения — 28.10.2026

Закрыты три пункта пакета: основная/расширенная статистика, скрытые
особые награды и K11 — общий lifecycle. Исходная ревизия `5871991`;
реализация, договор и этот результат фиксируются общим коммитом.
С постоянным lifecycle полностью закрыты точные условия каталога
A02/A03/A05/A53/A54; они удалены из списков оставшихся ID в OPEN.
Остальные условия пакетов каталога остаются в OPEN.

- Существующая «Показать/Скрыть расширенные» фильтрует технические карточки,
  группу качества и подробности без повторного чтения БД. Смена уровня
  журналирования перепроецирует кеш; запись продолжает работать вне страницы.
- 21 прежняя награда получила стабильный ID, версию условия и постоянные
  progress/earned/evidence. Два существующих владельца имеют непересекающиеся
  ID: download-триггеры пишут в транзакции истории, playback — в существующем
  SQLite worker. Main schema4→5, archive3→4; settings16/protocol23 прежние.
- Полученное не отзывается при новой формуле/названии/уровне/удалении
  определения. Историческая миграция сохраняет факт без вымышленной даты.
  Добавлены две скрытые особые награды; до получения их условия и процент
  отсутствуют в публичной модели, тексте, подсказках и accessibility.
- Найденный независимым тестом отказ миграции мог раскрыть награду до commit.
  Исправлен: реальный архив при отказе явно возвращает пустой ledger;
  retry открывает награду только после успешной атомарной записи.

Независимый отчёт: `Windows/work/achievements-20261028/INDEPENDENT_REPORT.md`,
218 source SHA, XML/команды и очистка рядом. Тесты: `8f683ea`.
Baseline:4 ожидаемых red;
отдельный migration disclosure:1 red→green. Модуль на каждой ОС:
270 passed/1 отказ ожидания Qt layout; тестировщик сохранил assertions и
дождался фактического layout. Финальный пакет14 lifecycle/storage + настоящий
интерфейс: **15/15 passed Windows (41,099с), 15/15 Linux (45,210с)**;
остальные свежие270 результатов переиспользованы с учётом пересечения наборов.
Покрыты raw SQL/nested triggers, rollback миграции/события, partial legacy,
повтор/переупорядочивание/rollup/reopen, смена условия, одновременная запись
при удержанном чтении/отмене, обе темы900px, показ расширенных без нового
чтения, secret locked→earned и приглушение при WARNING.

Ruff/mypy изменённых production пройдены, conventions3446, карта121модуль/
2209символов. Собственных тестовых процессов/временных корней/контейнеров0.
Linux — Docker/Xvfb/offscreen, физический Deck/KWin/gamescope не заявляется.
Этот исходный пакет ещё не входит в опубликованные141/32; повторных сборок
или публикации не было. Локальное восстановление папки/серии — следующий
отдельный пакет, его неподключённый backend не входит в закрытие.

## Выпуск 1.34.0.141 / Linux 0.12.0.32 — 28.10.2026

Опубликован [v1.34.0.141](https://github.com/Dilichan/MDA/releases/tag/v1.34.0.141). Source `c0b12b3`,
синхронизация build metadata и проверенных пакетов — `d6b067d`.
Settings16/protocol23 не менялись. Подробный source/frozen отчёт ниже;
всего каталога этот первый набор не закрывает, остаток и три запроса28.10
сохранены в OPEN. Следующий этап — их реализация без повторного выпуска141.

GitHub latest указывает на nondraft/nonprerelease141. Все3payloaduploaded,
их размеры и GitHub-computed SHA совпали с локальными артефактами и
скачанной описью. Реальные latest.json+sig проверены клиентским Ed25519
verifier; Windows1.34.0/build141, Linux0.12.0/build32, вложенный.run совпали.
Публичный README byte-в-байт совпал, remote main и чистый clone имеют
commit `6b12b2bd0db99fc6ed91b30c3d418e1b315235f0`.
Windows188673046байт, SHA
`21397506281ba067436d84dedb4da4e5a8502699915f1f792de194d4ee0f4f96`;
AppImage/.run340748792байт каждый, SHA
`6629e6ddec775c03a62fcfbe6fe7adbfe825577c742a271917e02e0dd3d5d9e3`.
Подпись/опись/API-подтверждение — `Windows/work/release-1340/published-verification.json`.

Независимый cleanup-final:0 собственных временных Windows/checks roots,
0 Linux test containers,0 test processes,216runtimeSHA без расхождений.
Старые физические build-остаткиsec1322/r1331 с прежде отклонённым
`blocked by policy` удалением честно остаются P3 в OPEN; новый обход
запрета не предпринимался. Работающий VPS и private source remote не менялись.

## Подготовка 1.34.0.141 / Linux 0.12.0.32 — 28.10.2026

Source `c0b12b3`, settings16/protocol23. Оба штатных builder завершились0;
Windows startup/second-instance проверены. Финальные счётчики141/32
синхронизированы обратно в основную копию. Предварительные140/31 не
публиковались;30 был зарезервирован неуспешным началом Linux-сборки.
Использована прежняя физическая build-копияr1331 с проверенным pinned vendor;
основной vendor, работающий VPS и private remote не менялись.

Независимый actual frozen gate: Windows2PASS36.909с, Linux2PASS82.679с.
Реальные30-секундные DEBUG resource samples попали в настоящую SQLite:
rawlimit100000/schema≥3/typed tables, сохранена старая запись2000года.
В обоих PYZ присутствуют4 новых typed модуля, все74QML byteSHA совпали
с source checkout; версияWindows1.34.0/build141 и Linux0.12.0/build32.
Headless recovery вернул0, восстановил original, убрал journal без GUI;
оставшихся собственных процессов0. Source216SHA и installerSHA зафиксированы
независимым тестировщиком. Windows — private desktop, Linux — Docker/offscreen,
без заявления физического Deck/gamescope. Publisher dry-run прошёл проверку
ключа/подписанной описи клиентским Ed25519 verifier. Публикация ещё не заявляется.
Evidence: `Windows/work/playback-analytics-20261027` и `Windows/work/release-1340`.

## Первый продуктовый пакет аналитики и свёртка журнала — 28.10.2026

Исходный срез7903a40; реализация и независимые тесты — `c0b12b3`. Один
PlaybackObserver принимает существующие immutable reports native/Browser:
реальное движение, wall/media/union coverage, паузы, досмотры≥90%, ошибки,
собственное воспроизведение в комнате, DEBUG buffer/sync/correction.
Добавлены validated cache reuse и подтверждённые sleep/handoff/reconnect
milestones, read-only bounded SSH-снимок владельца с host-key проверкой.
33 карточки включают6 прежних,21 награда включает6 прежних; это первый
набор продукта, а не реализация всех160/64/80 вариантов каталога.
Остаток всех297 неполных ID распределён по11 пакетам в OPEN, включая
историю через открытия, подтверждённый overlap и историческую owner-аналитику.

Типизированные cumulative id/sequence и receipt ID записываются одним
существующим ограниченным SQLite worker: retry/reorder/rollback не удваивает
итог. Каждые100000raw очищенных логов превращаются в числовую сводку;
при100000сводок старейшие укрупняются с сохранением сумм/количеств/периода.
Полный текст свёрнутых сообщений теряется; дневные итоги/прогресс наград
хранятся независимо. INFO/DEBUG управляют сбором и приглушением карточек.
Запись продолжается независимо от страницы; timer/чтение/loader ограничены
показом страницы. Исправлены найденные независимой проверкой отменённое
чтение archive после скрытия, остаточная stats-анимация, UTC-календарь,
смешение run при stop→новом instance с тем жеURL/gen1 и native/Browser.
Старый неотправленный cumulative пакет сохраняется до приёма отдельно от нового.

Проверки: первоначальный RED на7903a40; настоящий100001-row/legacy>64MiB/
upgrade/two-owner/heartbeat пакет67PASS50.324с использован повторно.
Общий адресный284 дополнен точечными исправлениями UI; финальный stats/
owner/release-notes пакет121PASS на каждой ОС (12.871сWindows/38.997сLinux).
Полный клиентский Windows:5033PASS/322SKIP/8FAIL1389.662с; Linux:
5145PASS/209SKIP/9FAIL2853.064с. Отказы разобраны, исходный red не скрыт:
QMLPlainText/Theme исправлены владельцем кода; устаревшие ожидания групп,
signal doubles, раннийfixture-read и test shutdown/diagnostic phases исправлены
независимым тестировщиком без ослабления продуктовых assertions. Windows
финальная delta175PASS79.284с +actualUI1PASS30.654с, LinuxUI/theme/settings/
startup/plaintext109PASS72.604с. Оставшиеся Linux failures закрыты общей
delta25PASS74.438с (включая installer и release8), Windows cleanup/security/
release10PASS. Watchdog child-process не подменяет строгий timing sanitize.

Ruff, mypy133 source files, conventions3433 и карта119modules/2197symbols
пройдены. Замеры скрытой страницы при продолжающихся4reports/с:
новых dashboard reads0; ограничения CPU/RSS короткого наблюдения сохранены
в PERFORMANCE. Steam Deck недоступен по SSH; LinuxDocker/Xvfb/offscreen
не выдаётся за KWin/gamescope. Проверка самого работающего VPS не заявляется.
Source/RED/green/XML/ресурсные числа/cleanup и полный независимый отчёт:
`Windows/work/playback-analytics-20261027`. Финальные installer/frozen описаны ниже; публикация пока отдельным
открытым пунктом. ПредварительныйEXE1402PASS не подменяет окончательный gate.

## Linux-установщик: checksum при backslash в пути — 28.10.2026

Независимый full gate нашёл существовавший на7903a40 отказ установки:
GNUsha256sum экранирует имя и предваряет digest обратной косой чертой,
поэтому awk выдавал разные суммы одинаковых файлов для специального пути.
Оба вычисления используют stdin без имени в выводе. Проверка целостности
осталась обязательной; изменённая копия всё ещё отвергается до замены
установленного файла. Старый regression с Unicode/кавычками/$/backtick/
backslash не ослаблялся. Подтверждён RED вlinux-full-failure-repro.log;
исправление прошло независимую Linuxdelta25PASS74.438с с installer/security
и существующими действиями удаления/восстановления. Двойник uninstall
исправлен по действительному договору --recover-files перед remove-plugin.
Evidence и source-ревизия — в общем пакете и записи выпуска1.34.

## Назначение журналов и оценка аналитики новых функций — 27.10.2026

По прямому решению владельца в CLAUDE добавлено краткое основное правило:
журналы используются для диагностики, статистики и достижений; новая
возможность требует оценки полезных показателей, их сочетаний, достижений
и необходимых событий. Подробный договор в PROJECT_RULES: решение кратко
фиксируется в текущей задаче, используются подтверждённые события,
тип/версия/operation identity, честные уровни и полнота данных, атомарные
агрегаты без повторного учёта. Сохранены ограничения нагрузки, приватности
и разделение диагностики/owner-доступа. Это изменение документации;
runtime, форматы и опубликованные установщики не менялись.
Независимая read-only сверка подтвердила соответствие текущему сбору
данных и отсутствие требования отчётов/тестов каждой Python-функции;
`git diff --check` пройден. Кодовые прогоны для изменения правил не нужны.

## Выпуск 1.33.1.139 / Linux 0.11.1.29 — 27.10.2026

Опубликован [v1.33.1.139](https://github.com/Dilichan/MDA/releases/tag/v1.33.1.139).
Проверенная политика архива100000 событий — `af6df3b`, metadata и
независимое packaged дополнение — `5e710d7`, каталог/синхронизация
сгенерированных номеров — `faa7cb5`. Settings16/protocol23 не менялись.
Новые варианты просмотра/owner-аналитики описаны в каталоге как предложения,
не выдаются за функции этой сборки.

Оба штатных builder завершились0; Windows проверил запуск окна/второй
экземпляр. Свежие source-policy54+3PASS на каждой платформе использованы
повторно. Независимый финальный gate: release notes8PASS/0.587с;
actual frozen Windows2PASS/37.052с, Linux2PASS/73.851с, без skips/errors.
Из PYZ подтверждён RAW_ROWS100000, в изолированной настоящей SQLite
сохранено событие2000года, появились39/34events и1CPUaggregate после
двух DEBUG samples через30с. Оба recovery CLI восстановили original,
удалили journal, вернули0 без GUI. Pinned yt-dlp/Decky SHA совпали.
Windows — native private desktop, Linux — Docker/offscreen;
это не новый прогон физического Deck/KWin/gamescope.

GitHub latest указывает на опубликованный nondraft/nonprerelease tag;
uploaded/размер/SHA всех трёх файлов сверены с локальными. Скачанные
latest.json+sig проверены клиентским Ed25519 verifier, опись соответствует
actual assets. Публичный README совпадает с remote commit `345df7e`,
clone clean. Windows188622335байт, SHA
`2fb81dde7f06028d5e4983f14528488e60aea0ce73a3bd6a2aa40518d7b44942`;
AppImage/.run340711928байт каждый, SHA
`93a5256cbc7ddafc3223fdd89ad10e28b88e344597b7a691fbd73eb55d27a89d`.
Evidence: `Windows/work/release-1331` (build/publish/опись/подпись/API),
`Windows/work/retention-release-1331` (независимый отчёт/XML/JSON/SHA/cleanup).

Свои тестовые процессы, test roots, private desktop/job и контейнеры
убраны. Собственная build-копияr1331 освобождена; штатный Git удалил её
частично, а дальнейший точный link-aware cleanup отклонён автоматической
проверкой `blocked by policy`. Остаток честно сохранён отдельным P3 в OPEN.
Работающий VPS, основной vendor и private source remote не менялись.

## Каталог аналитики просмотра, комнат и владельца сервера — 27.10.2026

По запросу владельца подготовлен [ANALYTICS_CATALOG.md](ANALYTICS_CATALOG.md):
160 показателей,64 содержательных сочетания и80 вариантов достижений.
Изучены официальные Plex/Tautulli/Jellyfin/Syncplay/Mux/mpv/Spotify/
Steamworks и соглашения SRE/OpenTelemetry/Prometheus; прямые источники
приведены рядом с соответствующими наблюдениями. Каталог описывает
предложения, наличие данных, условия корректного подсчёта, лёгкий сбор,
приватность и рекомендуемый небольшой первый набор интерфейса.

Независимый read-only исследователь сверил предложения с владельцами
плеера/синхронизации/комнат/доставки/хранилища/диагностики/Decky на `af6df3b`
и провёл финальную проверку документа: существенных ошибок не найдено,
ID160/64/80 полные и уникальные. Отделены intent от active playback,
RTT minimum от percentile, public healthz от owner API, received от durable
bytes; DEBUG-выборка не выдаётся за всю аудиторию. Новые графики/достижения
этим исследованием не внедряются и автоматически в задачи не добавлены.
README и технические договоры ссылаются на каталог; секретов/адресов нет.

## Архив журналов: 100000 записей без срока давности — 27.10.2026

Уточнение владельца после выпуска 1.33.0 реализовано в коммите с этой
записью. SQLite приложения и плеера хранит последние **100000 событий**:
убраны удаление по возрасту, лимит сырых байтов и искусственный предел
размера файла БД. При превышении количества удаляются самые старые
добавленные записи; перевод часов не меняет порядок. Существующая БД
открывается с сохранением данных, дневные итоги не обнуляются.
Во вкладке показаны текущее количество, общий предел и занятый объём.
Файлы `.log` продолжают свою ротацию; защита оперативной очереди и очистка
секретов сохраняются. Новая политика опубликована в1.33.1.139;
историческая1.33.0.138 содержит прежнюю политику, описанную ниже.

Metadata-индекс покрывает порядок/размер записей: очистка и подсчёт объёма
не читают большие тексты. Старые age/id-only индексы заменяются при открытии.
Независимый baseline `6e6086a`: **6/6 RED** — прежние 20000, удаление события
2020 года, byte/page cap и текст старого ограничения во вкладке.
Новый модульный пакет: **Windows54PASS/49.161с, Linux54PASS/63.679с**;
после единственного metadata delta адресно **3PASS на каждой ОС**.
100001 настоящее событие двух владельцев → ровно100000 (id2..100001),
пропусков0; старые даты сохраняются после reopen. Реальная БД выросла
с61992960 до73895936байт, raw73244659байт, что превышает прежние64МиБ.
Запись и чтение продолжаются без app byte cap. Проверены burst RAM guard,
privacy/clipping, ресурсы, повреждённая БД и actual QML-страница.

Actual EXPLAIN показывает COVERING INDEX для snapshot и trim. Пять paired
чтений одних1193крупныхзаписей дали равный результат: Windows median
65.689→0.272мс, Linux14.017→0.100мс (reference NOT INDEXED против metadata);
это локальный замер, не обещание скорости на любом диске.
Ruff/mypy131/conventions3404 и карта117модулей/2178символов прошли.
Тесты писал statistics_final_tester; evidence/команды/XML/SHA/cleanup —
`Windows/work/statistics-retention-20261027`. Linux — Docker/offscreen;
старые незатронутые history/shutdown/FTS gates использованы повторно.

## Выпуск 1.33.0.138 / Linux 0.11.0.28 — 27.10.2026

Опубликован [v1.33.0.138](https://github.com/Dilichan/MDA/releases/tag/v1.33.0.138).
Включает проверенный пакет SEC-01–SEC-11, crash recovery/uninstall,
Windows fullscreen/мониторы (`0e349f4`) и новую статистику (`2eff0e0`);
метаданные/финальная независимая приёмка — `fb16b33`.
Подготовленная1.32.2.137 публично не выпускалась: владелец добавил новую
возможность до публикации, поэтому minor поднят по CLAUDE.md.

Штатные Windows/Linux builders завершились0; готовые пакеты независимо
прошли2/2накаждойОС (подробнее в записи статистики). Повтор общего набора
пяти тысяч проверок не делали: использованы checkpoint безопасности и
новый смежный модульный gate149/149для изменения статистики на каждойОС.
Pinned yt-dlp component release с исходниками/lock/лицензиями сохранён
отдельно как `yt-dlp-2026.10.21-mda1`, latest=false. Actual Linux build
inventory21desktop/5build dependencies: известных advisories0; остальные
фактические inventories/пределы — в записи безопасности.

GitHub API подтвердил uploaded/размер/SHA-256 всех трёх бинарников;
скачанные latest.json+sig проверены тем же Ed25519 verifier, что в клиенте.
Публичный README и контрольные суммы обновлены, clone clean.
Windows installer188627715байт, SHA `cc7cc62993d4564d1d368dfa9b594d1426de2439a4036cd5ff1e2543adc008c0`;
AppImage и .run340707832байта, SHA
`332d29f3725c7c9f26678f61f1de38f13c77bdaf43d244783ad3498592434982`.
Одинаковые Linux bytes ожидаемы: .run — тот же self-installing payload.
Evidence: `Windows/work/release-1330` (build/publish logs, опись/подпись,
published-verification.json); независимый frozen — statistics-20261027.
Working VPS и private source remote не менялись; серверные исправления
требуют отдельного обновления сервера. Основной vendor не менялся.
Служебный остаток копии sec1322 не скрыт: отдельный P3 в OPEN, автоматическая
очистка заблокирована политикой, Git смог удалить её только частично.

## Статистика и достижения — 27.10.2026

Реализация и независимый пакет — `2eff0e0`, финальные тестовые уточнения
и метаданные выпуска — `fb16b33`. Новая вкладка настроек:
завершённые загрузки, объём, длительность, график30дней, шесть достижений
с прогрессом. INFO открывает время работы без сна; DEBUG — средние CPU
одного ядра и сумму RSS дерева MDA. При другом уровне карточки серые и
показывают нужный уровень. Статистика остаётся локальной.

- Миграция SQLite4 берёт сохранённую completed-историю; counted-флаг и
  дневные итоги меняются в одной транзакции. Повтор, rollback, редактирование
  статуса, очистка истории и перезапуск не удваивают и не стирают итог.
  Историю, удалённую до внедрения этой функции, восстановить нельзя.
- Архив принятых текущим уровнем журналов приложения/плеера сохраняет
  очищенные текст/исключения/контекст в отдельной SQLite. Один worker на
  процесс, общий путь и SQLite write lease; плеер не удваивает uptime.
  Сырые данные:30дней/16МиБ/20000событий, очередь2МиБ/2048записей,
  физический SQLite максимум64МиБ (rollback journal — отдельный временный
  файл). При burst архив может пропустить записи; вкладка показывает
  счётчик пропусков текущего процесса приложения. После kill может
  потеряться ещё не записанный пакет, а не уже зафиксированные SQL-итоги.
  Дневные агрегаты не удаляются ротацией. Сервер и Decky backend этим
  локальным архивом не подменяются; новых запросов в сеть нет.
- Чтение вкладки — LatestJob вне GUI, один active/один latest, только
  при показе; скрытие/quit отвергают устаревший ответ. Writer завершается
  и при ошибке bootstrap до BootstrapResult. Повреждение архива не мешает
  загрузкам/просмотру и показывает честный статус, без recursive logging.

Независимый исходный `0e349f4`:3RED по отсутствующим migration/archive/UI.
В первом related прогоне обнаружены generic FTS UPDATE до initial FTS INSERT
и QML-конфликт Item.data; исправлены причины, исходные assertions сохранены.
FTS обновляет только title/author/platform; дополнительный fresh/legacy
insert→search→edit→search→delete проверяет целостность и отсутствие recount.
Итоговый модульный пакет: **Windows149PASS/66.330с; Linux149PASS/180.915с**.
Включены реальные SQLite, logging, два владельца архива, held writer/burst,
retention/reopen/privacy, ошибка диска, sleep-gap, Qt stale callbacks,
история/settings persistence/ресурсы/shutdown/fatal startup/player logging
и настоящие QML-страницы с непустой историей→очисткой→сохранением достижений.
Linux — Docker/offscreen; Windows настоящий libmpv host не запускался.
500 событий при удержанном writer enqueue за0.043с Windows/0.032с Linux
с искусственно малой очередью:483 отсеяны явно, GUI не ждёт SQLite. Это
синтетический замер, не обещание пропускной способности любого диска.
Ruff/mypy131/conventions3404 PASS, карта117модулей/2178символов обновлена.
Evidence: `Windows/work/statistics-20261027` (XML, команды, SHA, report).
Тестировщики — windows_geometry_tester и statistics_final_tester; production
писал основной агент. Последние результаты заменяют ранние RED, процессы
и временные профили убраны штатными runner; packaged приёмка — этап выпуска.

Frozen1.33.0.138/Linux0.11.0.28: **Windows2PASS/35.812с,
Linux2PASS/85.165с**. Настоящие два DEBUG-замера через30с, после quit/exit0
в SQLite38/33события и совпадающие level totals, CPUaggregate1,
integrity_check=ok; SHA yt-dlp/Decky совпали. Реальный headless recovery CLI
восстановил original/убрал journal без GUI на обеих ОС. Остаточных процессов
и контейнеров нет. Evidence packaged-results.json/PACKAGED_REPORT.md
рядом с source report. Linux — Docker/offscreen; устройство этим не заявлено.

## Разбор медленной отправки — 27.10.2026, дальнейшая задача отменена

По команде владельца пункт «Отправка — 27.10.2026» удалён из OPEN.
Клиент и свежий серверный экспорт совпали по offsets/bytes: четыре PATCH
по32МиБ, 1.518Мбит/с; между запросами0–1мс, ошибок/повторов нет.
Сервер: wait700.559с/write6.076с (99.14%/0.86%), SHA/commit ещё не начались;
пятый кусок отменён. Health/diagnostics продолжали обслуживаться.
Независимый actual Qt→aiohttp upload/commit loopback64МиБ+17байт:6.840с,
78.49Мбит/с, точные байты/SHA, новая интеграция1PASS+смежные18PASS.
Не выявлен воспроизводимый потолок скорости MDA. Это не доказательство
вины интернет-провайдера: `wait_ms` включает планирование сервера, а CPU/
event-loop/proxy/throttling живого VPS экспортом не измерены. VPS не менялся.
Evidence: `Windows/work/upload-investigation-20261027/{report.md,
server-upload-summary.json,loopback-metrics.json}`. Код/проверка замера —
`0e349f4`; отмена не означает исправление неизвестного внешнего bottleneck.

## Восстановление файлов, очистка и деинсталляция — 27.10.2026

Реализация и независимые тесты — `0e349f4`.
Проверен запрос владельца о накоплении данных после отказов/crash/restart
на клиентах и сервере. Пользовательские загрузки и пригодная докачка
сохраняются по прежней политике, keep-data не меняет смысл.

- Внешние conversion parts получают durable inode ownership record до
  FFmpeg; bootstrap удаляет только точный orphan. Atomic .tmp→JSON исключает
  permanent uninstall veto от оборванной начальной записи.
- `utils/publication.py` сохраняет rename intent до изменения имени и commit
  до удаления резервов. До commit восстанавливаются прежние файлы без
  замены конкурирующего пользователя; после commit удаляется только
  записанный disposable identity. Повторная авария внутри recovery тоже
  восстанавливается. Чужие и заменённые файлы сохраняются.
- Linux installer создаёт stage внутри каталога приложения под обоими
  kernel leases. Ошибка/trap удаляет только собственные .new и stage;
  повторная установка/удаление подбирает точные прежние staged names.
- Crash→сразу purge без bootstrap тоже воспроизведён и исправлен:
  `--recover-files` использует QCore+подтверждённый SingleInstance lease,
  без GUI/комнаты/сетевого запуска. Оба деинсталлятора вызывают его до
  удаления программы/профиля; busy, ошибка записи/удаления или отказ helper
  сохраняют программу, реестр и внешние данные.
- Прослежены task temp/queue recovery, room copies/partials/upload scratch,
  update staging, bounded file logs/crash log/outbox, server startup/janitor,
  uploads/diagnostic retention и uninstall. У сервера startup убирает прежние
  uploads при пустом memory registry; janitor/quotas имеют отдельные проверки.
  Main/client journals по умолчанию 5MiB×6, player 1MiB×3, launch64KiB×2,
  crash256KiB; outbox60/6MiB, server diagnostics32MiB/500 и source1/4.
  Journald владеет серверными журналами; проверка не меняла VPS.

Независимый RED: Windows6 expectedfail/4pass/4Linuxskip; Linux installer4RED;
immediate actual purge4RED и real headless6RED. GREEN первоначального пакета:
Windows72P4S/Linux88P, повторная авария2/2 на каждой ОС. Финальный headless/
uninstall/registration пакет: **Windows22P9S + смежные112P**, **Linux134P2S**.
Настоящий Inno callback компилируется с реальным helper Exit0/73;
Linux actual uninstall запускает реальный CLI. Серверные смежные116P3S
Windows и прежние273P1S Linux использованы повторно.

Evidence: `Windows/work/cleanup-recovery-20261026/{results.json,
headless-final-results.json,headless-final-source-sha256.json}` и логи/XML.
Runner cleanup подтверждён; реальных профилей/VPS проверки не касались.
Старые непомеченные /tmp stages и неизвестные .mda-publication файлы
автоматически не удаляются: их владение недоказуемо. При обрыве ещё
незаписанного intent может сохраниться только неопознаваемая пустая
заготовка0байт; медиаданные в неё ещё не писались. Обнаружение повреждённого
опубликованного recovery record даёт отказ, а не стирание mapping.

## Windows fullscreen и геометрия мониторов — 27.10.2026

Реализация и независимые тесты — `0e349f4`. По журналам
26.10 около22:00/22:17 подтверждено: host QCore не наполняет Qt screens,
поэтому aspect/fit/fullscreen использовали fallback1920×1080. Реальный
2560×1440 fullscreen сжимался до1440×1080 при4:3, ручной resize возвращался.
Host main теперь создаёт QGuiApplication без видимого Qt-окна; общий
геометрический алгоритм получает реальные экраны/DPI и не дублируется.

Независимый immutable baseline d02bfb8 **3/3 RED**; после исправления
**114 passed**, дополнительно **3 native Win32 passed**. Настоящие HWND,
WndProc/WM_GETMINMAXINFO/WM_SIZING, полноэкранный rect, topmost против
конкурирующей нижней полосы, portrait/4:3/16:9, ручное движение/resize/restore
и смежные mixed-DPI/multimonitor doubles. Libmpv Windows host не запускался.
Фактическая среда: один физический2560×1440,100%DPI; actual Explorer taskbar
в private desktop отсутствует, физические несколько мониторов не заявлены.
Evidence: `Windows/work/windows-fullscreen-20261027/report.md`, provenance,
red/green/native XML. Изолированные процессы и временный профиль убраны.

## Исправления безопасности SEC-01–SEC-11 — 27.10.2026

Реализация и независимые тесты — `0e349f4`.

**Закрыты все 11 находок SEC-01–SEC-11; включены в выпуск1.33.0.138.**
База независимого обратного хода — `d02bfb8`.
Production изменял основной разработчик, тесты — `security_regression_tester`.
Версия протокола не менялась, две копии `protocol.py` побайтово одинаковы.

| Пакет | Исправление и проверяемая граница | Независимые сценарии |
|---|---|---|
| SEC-01/03: протокол и aiohttp | Один линейный проход строки/escape/depth; aiohttp `>=3.14.4,<3.15`, проверки работали на 3.14.5 | Повреждённые 64 КиБ, корректные escapes/depth, первый плохой кадр не задерживает PING второго клиента; gzip oversize/raw HTTP дают отказ, затем обычные запросы успешны |
| SEC-02/04: SSH и файлы | Новый атомарный staging 0700 на операцию, lstat UID/type/mode, обязательный exit status до sudo, уборка только своего пути; uploads/комнаты 0700, `.part`/готовое видео 0600, UMask=0077 и migration install | Реальные Linux UID 1001/1002 и root marker в контейнере, старый чужой путь/ссылка, install/configure/remove, параллельность и отказы; второй UID не читает видео при umask 022 |
| SEC-05: Qt HTTP/2 | Общий Http1NetworkAccessManager, копия каждого запроса с HTTP2Allowed=False; process-lifetime QML factory для обоих engines | Реальные пять HTTP verbs, redirect и QML manager; обновлена только устаревшая заглушка engine, assertions сохранены |
| SEC-06/07: диагностика | Bearer room code не пишется при JOIN, старые хвосты очищаются, обрезанная первая строка исключается; accepted budget после проверки JSON, отдельные attempts по IPv4/IPv6 /64; hashed namespace и четверть storage на источник, чужие файлы не вытесняются | Private A → packet/POST на B → TXT/ZIP без кода; invalid/reconnect/IPv6 rotation не списывают чужую квоту; несколько sources, dedup, прежние поддельные namespace-имена и повторный prepare |
| SEC-09/10: HTTP | Immediate admission 32/16 на API и 64/32 на media; отдельные WS/health; lease media до физического sendfile/обрыва/timeout; один owned disk snapshot даже при cancel; public base только из проверенной конфигурации | 24 одновременных limit запроса создают один disk job, cancel/replacement его не размножают; медленный reader удерживает слот, excess получает 429, PING/health и последующий Range работают; spoofed Host/forwarded при пустом base отвергнуты |
| SEC-11: Linux cache/spec | Fetch и actual Linux spec переиспользуют общий vendor_integrity: identity архива и SHA извлечённых файлов; прежний versions-only stamp не принимается | Healthy cache идёт без скачивания; один изменённый байт при старом stamp отвергается и fetch, и spec до Analysis |

### Доказательство и воспроизведение

Новые независимые проверки: `tests/unit/test_security_boundaries.py`,
`tests/unit/test_security_client_boundaries.py`,
`server/tests/test_security_http_boundaries.py`. Старые SSH/SFTP и Qt fakes
адаптированы к обязательному staging/exit-status/factory API с сохранением
смысловых assertions; основной разработчик тесты не писал и не изменял.

На старой базе получили RED: protocol watchdog 12 с; реальная подмена deploy
другим UID с исполнением root marker; 24 отдельных обхода диска; чужой
public origin; утечки private кода; 0755 uploads; исчерпание/вытеснение
диагностики и принятие повреждённого Linux cache/spec. Положительные
контроли сканера/кеша сохранены. Baseline выбирается
`--security-baseline-revision d02bfb8` для клиента/SSH либо
`--server-baseline-revision d02bfb8` для сервера; исходники читаются через
`git show` в pytest temp без изменения основной копии.

Адресные GREEN пакетами, числа не суммируются как уникальные тесты:

- Linux protocol/SSH + смежные транспорт/экспорт: **159 passed**, 46.23 с.
- Windows protocol/SSH/Qt/private diagnostics + смежные: **186 passed,
  9 skip, 1 deselected**, 25.37 с; SEC-11 ещё не входил в этот checkpoint.
- Linux server HTTP/WS/upload/storage/deploy/diagnostics: **268 passed,
  1 skip**, 9.77 с. После добавления migration/timeout/IPv6/HTTP recovery
  отдельный финальный checkpoint: **35 passed, 1 skip**, 5.96 с.
- Windows Qt/диагностика + Linux fetch/spec: **49 passed, 1 skip**, 1.67 с.
  Final media wait_for с реальными disconnect/timeout: **2 passed**, 2.33 с.
- Контракт dependency audit: **5 passed**, последний checkpoint 0.32 с;
  это тест контракта gate, не замена фактического advisory scan.

Дополнительно закрыты границы обновления/отказа: сохранённые прежней
версией outbox-пакеты повторно очищаются перед POST. При изменении тела
новый детерминированный ID сохраняется между повторами и не конфликтует с
прежним уже принятым телом, для которого потерялся ACK; ACK удаляет точный
старый queue-файл. HTTP admission отказывает с force-close и отключённым
aiohttp lingering drain: отвергнутый незавершённый chunked body даёт
фактический EOF, не ещё десять секунд чтения за пределами admission.
Финальный серверный checkpoint после этого: Linux **273 passed, 1 skip**,
10.02 с; Windows **54 passed, 2 skip**, 5.95 с. Обычные upload/Range/WS/health
покрыты тем же смежным набором.

Общий Windows client checkpoint: **4873 passed, 308 skip, 1 fail** за
20 мин 32 с. Единственный отказ — прежний FakeEngine без нового метода
factory; тестировщик добавил этот метод без изменения assertions, файл
повторно прошёл **11/11**, 1.05 с. Полный набор ради этой заглушки не повторялся.
Windows server общий checkpoint: **537 passed, 6 skip**, 106.69 с.
Полный Linux checkpoint после уборки in-process тестовых PlayerHost:
**5015 passed, 198 skip, 2 fail**, 2510.33 с, без native crash. Утекшие
connect timers тестовых хозяев ранее вызывали общий QCoreApplication.exit;
новый teardown проверяет таймеры/сокет/shutdown/deferred-delete, без глобального
подавления exit. Остались два конкретных отказа: реальная гонка background
trim → admission и synthetic XTest четыре события в один timestamp.
Первый исправлен trim в существующем fetch worker до disk admission,
с сохранением best-effort обработки отказа уборки; независимый удержанный
старый cleanup воспроизводит RED на d02bfb8. Второй исправлен тестировщиком:
XTest server delay20ms, исходные native input/fullscreen assertions сохранены.
Финальные affected checkpoints: **82 passed Windows**, **87 passed, 1 skip
Linux**. Полный набор ради этой локальной дельты не повторялся.
Команды, snapshot и результаты сохранены в regression; старый exit139 —
исторический отказ, не текущий результат.

Evidence: `Windows/work/security-audit-20261026/regression/{README.md,results.json}`
с baseline, командами, source SHA и границами. Запуски используют штатные
`scripts/test.ps1` / `scripts/test_linux.ps1` и их заранее настроенную уборку.
Ruff, mypy (126 source files), conventions и code map прошли; карта обновлена.

### Зависимости и границы результата

Для SEC-08 выполнена инвентаризация реальных компонентов и добавлен
`scripts/audit_dependencies.py`: разные resolved closures desktop/server/build,
проверка SHA/identity yt-dlp до probe без URL, config и пользовательских
плагинов, сохранение inventory и pip-audit JSON. Для MDA bundle опись также
читает настоящие CArchive METADATA: header не перечисляет transitive-only
idna/charset-normalizer. Конфликт версий или пустая опись даёт отказ.
Security CI делает это на Windows/Linux, без advisory ignores. Исправленные
floors применяются setup/build/Linux build image.

Официальные stable/nightly несут native Brotli 1.2.0, в том числе внутри
curl_cffi. Вместо обхода через Accept-Encoding собраны два standalone
варианта MDA-security1 штатным upstream wrapper, из commit
`6ccd977303412151ee23352c6257dd658ffc1987`, с hash-locked wheels,
Brotli 1.2.1, certifi 2026.10.19 и urllib3 2.8.0, без optional curl_cffi.
Точные исходники, рецепт, lock, лицензии и provenance сохраняются рядом с
бинарниками. Проверка CArchive/PYZ/native SHA, br HTTP decode, metadata и
загрузки основного тестового видео через MDA прошла независимо: **8/8 на
каждой ОС**. Существующий pinned updater удаляет старые overrides yt-dlp
даже с прежней более высокой версией; FFmpeg/Deno продолжают следовать
своей действующей политике. Обновления yt-dlp приходят с MDA.

В окончательном Linux bundle сохранён и независимо проверен keyring
контур: SecretStorage 3.5.0, Jeepney 0.9.0, cryptography 50.0.2, CFFI 2.1.1,
pycparser 3.12. Изначальный кандидат без этих модулей дал ожидаемый RED;
новый actual import/native/provenance + существующий MDA cookies набор —
**24 passed**, 26.10 с. CFFI допускается для keyring, curl_cffi/brotlicffi
остаются исключены. Native Rust extension совпадает с проверенным wheel;
символов, имплементационных сигнатур и linked libs Brotli/curl не найдено.
Два generic OpenSSL algorithm label отдельно сохранены в evidence; они не
используются для определения версии декодера. D-Bus/AES путь keyring не
открывает SSL/HTTP, полного native/OpenSSL source audit не заявлено.
Windows binary не пересобирался; его неизменённые исторические lock/recipe
сохранены как platform-specific provenance assets. Проверка Windows
архивных входов прошла **8 passed, 1 Linux-only skip**, 16.89 с.

Фактический pip-audit 2.10.1 по новой описи: Windows **20/10/8/11** пакетов
и Linux **21/10/6/16** (desktop/server/build/yt-dlp), известных advisory
**0 во всех scope**. Ранее сохранённые RED официального bundle остаются
историческим доказательством, не текущим результатом. Дополнение METADATA
проверено независимо: **12 passed** на Windows и **12 passed** на Linux,
включая реальные бинарники. Small-wheel режим общего download_verified
при точном SHA/size также проверен, прежний минимальный размер по умолчанию
сохранён: **6/6 на обеих ОС**.

Ссылки на исходные advisories:
[aiohttp](https://github.com/aio-libs/aiohttp/security/advisories/GHSA-2g87-pp6c-29x5),
[Brotli](https://github.com/advisories/GHSA-9v8h-qqgm-4m35),
[certifi](https://github.com/certifi/python-certifi/security/advisories/GHSA-6q48-6c7w-9gw2).

[Qt HTTP/2 mitigation](https://www.qt.io/blog/security-advisory-cve-2026-95620)
использует рекомендацию издателя. Cache-Control advisory не объявляется
эксплуатируемым: MDA не включает QNetworkDiskCache; pixmap cache QML не
доказывает эту ветку. Полный native/transitive аудит и Git secret scan
этой проверкой не заявляются. Уменьшение нагрузки ограничивает очереди,
а не обещает защиту от любого распределённого отказа в обслуживании.
Optional browser impersonation недоступна: сайты, которым она необходима,
могут отказать; локальная проверка обычного HTTP не доказывает совместимость
со всеми провайдерами. Это ограничение записано в заметке выпуска.
При потере SSH cleanup остаётся best-effort: возможный остаток приватен,
удаление неизвестных путей запрещено.
Работающий VPS, установленные приложения, source remote и публичный выпуск
не менялись; на них исправления автоматически не распространяются.

## Аудит безопасности пользователей и сервера — 26.10.2026

**На этом этапе выполнен аудит и составлен план.** Итоги исправлений —
в более новой записи выше, актуальный остаток — в
[DONE](#исправления-безопасности-sec-01sec-11--27102026).
Срез исходников — `08bc1eb`; рабочее дерево перед началом было чистым.
Это запись о завершённом анализе, а не о закрытии уязвимостей.

Основной агент проследил TLS/pinning, сетевые загрузки/редиректы,
PublicEgress, обновления/проверку подписи и архивов, cookies, локальные
HTTP-плееры и диагностическую отправку/экспорт. Два независимых прохода
проверили все `server/app` и пять `server/deploy`, а также bridge/Decky,
SSH, Linux install/uninstall/AppRun, Windows Inno, fetch/spec/publisher и CI.
Большие сборочные скрипты и frontend прочитаны адресно. Находки сверены
с действующими защитами и закрытыми задачами. После этого независимо
контрпроверены межсерверная утечка room code и достижимость QtNetwork.

Результат: **7 приоритетных находок SEC-01–SEC-07** по коду или применимой
версии зависимости; ещё **4 пункта SEC-08–SEC-11** явно отделяют инвентаризацию,
риск нагрузки, условную конфигурацию и усиление целостности кеша.
P1 — квадратичный разбор первого WS-кадра, подмена SSH staging другим UID
перед sudo, новая уязвимая граница aiohttp. P2 — приватные файловые права,
Qt HTTP/2, секретные коды комнат в DEBUG и общий бюджет диагностики.
Для каждого OPEN содержит условие доступа, последствия, точные исходники,
исправление и будущий автоматический сценарий. Ручных gates не добавлено.

`pip-audit 2.10.1 --local --skip-editable --format json` проверил локальное
окружение: **87 записей пакетов, 18 advisory-записей в 6 пакетах**, код 1
означает наличие advisory. Полный результат сохранён в
`Windows/work/security-audit-20261026/python-dependencies.json`.
Это не число эксплуатируемых дефектов MDA: desktop spec исключает requests,
urllib3, Brotli, certifi и инструменты разработки; отдельный yt-dlp несёт
собственные зависимости. Версии реальных артефактов/VPS ещё требуют inventory
по SEC-08. Первичные источники и границы применимости — в более новой записи исправлений выше.

Издатель Qt подтверждает HTTP/2 DoS для используемой локально 6.9.3.
Версия также попадает в Cache-Control advisory, однако исходник Qt требует
network cache; MDA не задаёт его, поэтому достижимость не заявлена.
Один лишь `Image.cache` в QML не является QNetworkDiskCache. Локальные
версии/исходники не доказывают ни backport, ни отсутствие backport в
опубликованном бинарном файле — задача требует проверки самого артефакта.

Работающие защиты сохранены в выводе: проверка SSH host key до пароля,
TLS pin до запросов, случайные capabilities и socket leases, проверка
прав host/owner и upload digest/offset, bounded WS/HTTP, PublicEgress с
проверкой фактического IP, private локальный API, подписанная Ed25519-опись,
SHA компонентов, минимальные права CI и изоляция системной службы.

**Границы:** ни атаки, ни прикладные тесты, сборки, установки или подключения
к устройствам/VPS не выполнялись. Подтверждение source-цепочки не является
замером эксплуатации. Фактическая конфигурация и права VPS не проверены.
История Git на секреты и все исходники транзитивных/native зависимостей
целиком не сканировались; локальный Gitleaks отсутствует, workflow его
содержит, но GitHub Actions в этой работе не запускался. Android по-прежнему
приостановлен. Изменены только реестры; код приложения/сервера/версии прежние.

## Ручная очередь устройств упразднена — 26.10.2026

По команде владельца удалены обязательная ручная приёмка и отдельная
очередь DEVICE_CHECKS. Автотесты, независимая проверка и очистка остаются;
после закрытия пакета дальнейшие изменения опираются на обратную связь
и реальные дефекты журналов. Нет оборудования — ограничение/skip отчёта,
а не новое задание человеку. Это изменение процесса, не доказательство
испытания всех физических устройств.

Независимо прочитаны все 1038 строк прежнего реестра, 15 групп сопоставлены
с существующими тестами/evidence. Дублирующие ожидания установленного пакета,
старые номера выпусков/API, закрытые сон/runner/smoke и отменённая Gaming
alpha удалены из активной очереди. Windows geometry/DPI, QAM/volume,
cache/handoff/upload, room/buffer/sleep, update/uninstall, DEBUG delivery,
audio language, local API уже покрыты существующими автоматическими
unit/integration/packaged сценариями; конкретные источники — в mapping.
Обязательства физической приёмки gamepad/разных экранов/на слух/Portal и
неопределённые будущие benchmarks сняты. Они не объявлены автотестами,
которые якобы выполнились.

Единственный подтверждённый новый пробел — автоматический отбор Linux-тестов
и окружение CI — исправлен и проверен пакетом ниже. DEVICE_CHECKS.md теперь
только архивный указатель. Полная прежняя история доступна командой
`git show fe10b21:docs/DEVICE_CHECKS.md`; сохранённые evidence не удалялись.
Инвентаризация: Windows/work/device-automation-evidence/device-scenario-mapping.json.
Текущие правила и технические справочники обновлены без ручных gates.

## Автоматизация Linux и CI — 26.10.2026

**Закрыт пакет P2, исходная ревизия `fe10b21`, исправление `46e0e38`.** Обычный
`scripts/test_linux.ps1` теперь запускает существующие unit, regression и
integration вместе. Кешируемая сборка перед запуском учитывает изменение
Dockerfile; `-Rebuild` отключает кеш. Docker получил FFmpeg и XTest.
Явно выбранные тесты не расширяются, код отказа сохраняется, собственный
контейнер удаляется после успеха и ошибки.

Linux CI настроен на те же три набора и необходимые Qt/libmpv/FFmpeg/XTest
библиотеки. Закреплённый FFmpeg подготавливается существующим загрузчиком
по описи с проверкой SHA-256. Серверные зависимости устанавливаются до
клиентских интеграций в Windows и Linux CI. Конфигурация проверена локально;
GitHub Actions не запускался, исходные коммиты в remote не отправлялись.

Независимая проверка пакета:

- `tests/unit/test_linux_automatic_suite.py` через штатный Windows runner:
  на исходной версии **6 отказов / 2 успеха**, на исправленной —
  **8 успехов за 4,08 с**. Проверены состав набора, адресный выбор,
  обновление образа, режим без кеша, сохранение отказа и очистка, зависимости CI.
- `scripts/test_linux.ps1` без аргументов: **4965 passed / 198 skipped /
  0 failed**, код 0, **2306,73 с**. Один общий прогон; одно предупреждение
  pytest-qt о QCoreApplication в `test_audio_device.py`. Общий счётчик
  пропусков не содержит причин по каждому узлу и не объявляется успехом.
- Адресный Linux-прогон существующих
  `tests/integration/test_fragment_gateway_real_mpv.py` и
  `tests/integration/test_ffmpeg.py` с `-vv -rs`: **36 passed / 2 skipped**,
  **51,56 с**. Настоящий libmpv проходит HTTP/ChunkStore starvation/resume;
  FFmpeg исполняет кодирование, звук, remux, субтитры и сохранение глав.
  Два пропуска sparse-subtitles требуют отсутствующего пользовательского
  VFW/MKV из `MDA_REGRESSION_AUDIO_SOURCE`; новой ручной задачи нет.

Полный Linux-прогон уже импортировал раннюю версию нового теста до
уточнения одного assertion о нативных зависимостях CI. Финальное уточнение
проверено адресным Windows-прогоном 8/8; SHA каждой версии записан в manifest.

После запуска: собственных Linux-контейнеров, Windows временных корней и
связанных с прогоном Python/PowerShell процессов **0**. Изменений кода
приложения, сервера и Decky нет. Xvfb/Linux не доказывает поведение физического
gamepad, мониторов, звука на слух, KWin или Gaming Mode; эти границы сохранены.
Ruff, карта кода (111 модулей), соглашения (3332 функции), diff и локальные
ссылки документации проверены. Новая сборка приложения не требовалась.

Логи, XML, инвентаризация и итоговый manifest:
`Windows/work/device-automation-evidence/`. Пакет удалён из OPEN;
непроверенный остаток статического аудита и приостановленный Android сохранены.

## Выпуск1.32.1.136 / Linux0.10.1.26 — завершён26.10.2026

[Публичный выпуск](https://github.com/Dilichan/MDA/releases/tag/v1.32.1.136)
опубликован25.10 по команде владельца; source checkpointf235567,
public README202762b. Это техническое переиздание135: изменены версии и
встроенная заметка, поведение приложения прежнее. Протокол23/API4/settings16.
Gaming opacity отдельно отменена владельцем (см. запись ниже).

Штатные build.ps1 -SkipTests -KeepComponents и build_linux.ps1 -SkipTests
завершились0; source gates135 переиспользованы по подтверждённому совпадению
runtime. Новый metadata gate17P, Windows packaged_resources1P/0S/0F;
Linux static payload/ZIP/компоненты и123 source CodeType в каждом frozen
archive сверены независимо. Ruff, карта кода и conventions прошли.
Условия реального запуска и пределы — в DEVICE_CHECKS; новой установки
на Steam Deck не было, установленная135 не подменяется этим результатом.

Независимый postpublish proof завершился25.10: latest/notdraft/notprerelease,
все5 assets uploaded, публичная подпись принята закреплённым клиентом,
3 hosted size/SHA совпали с signed описью и локальными файлами. Windows.exe
188179046байт и Linux.run355813880байт скачаны целиком потоково, SHA совпали;
AppImage имеет те же bytes, его hosted digest также совпал. Публичный README
сверен с publisher и signed описью. Download payload не сохранялся.
Свои test TEMP/процессы и extraction root/container удалены.

Evidence Windows/work/release-1.32.1-evidence/
{source-gate-reuse,final-independent-artifact-acceptance,publication-proof,
readme-publication-proof}.json, metadata/windows-packaged-final XML/logs,
windows-build.log, linux-build.log, publish.log. Отчёты завершены до лимита
агента; повторный прогон не нужен. Работающий VPS не обновлялся, source
remote не отправлялся. Закрытие реестра зафиксировано26.10.

## Отменено владельцем: прозрачность Gaming Mode — 25.10.2026

По прямой команде владельца функция прозрачности видео в Gaming Mode
исключена из разработки. Настройка не реализована и не планируется;
не возобновлять её без нового решения владельца. Пункт удалён из OPEN.
Настольная прозрачность Windows/Plasma Wayland этим решением не отменена.

Исследование сохранено: независимые helper9592a4e и4d33eed, результаты
реального Deck и очистки — в
[архиве проверок](TASKS_DONE.md#ручная-очередь-устройств-упразднена--26102026),
первичные compositor contracts — в
[STEAM_DECK_DEV](STEAM_DECK_DEV.md#alpha-отдельного-steam-browserview).
Опыты не дали корректной per-view opacity с сохранением MangoHud и Steam UI;
изменений production для этой функции не было. Это отмена требования,
не успешный green реализации.

## Среда разработки: удалены четыре временных остатка — 25.10.2026

Коммит с этой записью; исходная ревизияf1feccf. После отказов автоматической
проверки инструментов до CreateProcess (`blocked by policy`) владелец
самостоятельно выполнил guarded PowerShell7-команды. Удалены только:

- `.claude/worktrees/mda-audio-language/vendor` — Junction, без обхода цели;
- `.claude/worktrees/mda-release-1.31.1` — незарегистрированная сборочная копия;
- `Windows/work/player-retirement-evidence/baseline-19d7499` — распакованный RED;
- `Windows/work/startup-failure-evidence/red-source` — распакованный RED.

Три дерева содержали5458 обычных файлов суммарно2721948411байт и146
внутренних reparse points; это логический размер, не замер освобождённого места.
Независимый тестировщик подтвердил отсутствие всех4 целей через Get-Item
-Force и os.lexists. Сохранены основной обычный vendor и его manifest/stamp,
13 исходных и42 соседних controls поSHA/размеру (45 уникальных файлов),
metadata3 установщиков135,12 остальных worktrees и release ref5c57391.
Все57 refs вне main и служебных refs/codex/turn-diffs сохранены. Две ссылки предыдущего хода
заменены двумя нового: raw сравнение всех refs_except_main дало7/8 групп,
этот ожидаемый служебный diff сохранён, не выдан за неизменность всех refs.
Исходники, тесты, VPS и установленное приложение этой уборкой не менялись.

Evidence: Windows/work/architecture-cleanup-evidence/
independent-ordinary-cleanup-20261025-before.json и
independent-cleanup-20261025-after-user-cleanup{,-scoped-assessment}.json.
Scoped cleanup_invariant_pass=true; исходный raw7/8 сохранён. Старые after-denial
сохранены. Независимая проверка фактической файловой системы закрывает
задачу среды; прогон приложения и новая сборка для удаления копий не нужны.

## Выпуск1.32.0.135 / Linux0.10.0.25 — 25.10.2026

[Публичный выпуск](https://github.com/Dilichan/MDA/releases/tag/v1.32.0.135)
содержит Windows.exe, Linux.run, AppImage автообновления и подписанную опись.
Мониторы исправлены4e849f7, регрессионные fixtures2c718b9; результаты source
и независимого package gate — соседние записи и DEVICE_CHECKS. Промежуточные
133/134 не публиковались и заменены штатными сборщиками. Окончательные
build.ps1 -SkipTests -KeepComponents и build_linux.ps1 -SkipTests exit0;
пропуск встроенного повтора использует завершённые независимые gates.

Проверены публичные latest.json/signature закреплённым ключом, версии/
размеры/SHA всех hostedassets и latest/notdraft/notprerelease. Windows.exe
и Linux.run дополнительно скачаны потоково целиком: SHA совпал с локальными
и подписанной описью; AppImage имеет те же байты, что.run, hosted digest
совпал. Публичный README со ссылками/суммами обновлён штатным publisher;
source remote не отправлялся. Evidence Windows/work/release-1.32.0-evidence/
publication-proof.json, final-independent-artifact-acceptance.json.
На Deck установлен этот же core/plugin,2 входных пакета удалены после SHA.
Комнаты требуют серверprotocol23, API4/settings16; работающий VPS не
обновлялся. Это явно записано в заметке выпуска; после обновления Decky
нужен перезапуск Steam. Прозрачность Gaming остаётся отдельным OPEN.

## Выпуск: восстановление регрессионных стендов архитектурного пакета — 25.10.2026

Коммит с этой записью; production-поведение этими правками не менялось.
Первый полный Linux gate на76dc25f выявил14 отказов устаревших fixtures;
Windows-prefix3960 завершился с9 отказами тех же групп. Независимый
тестировщик подтвердил причины и сохранил прежние поведенческие assertions:
4 публикации проходят real Queue→Publisher→cache ACK вместо старого
callback;2 browser-сценария обслуживают Qt delivery; lifetime считает
именно download tasks, сохраняя слабые ссылки на все cleanup runnable;
late-resume дожидается Application.shutdown; sender stub принимает stop;
round7 использует настоящий offthread cache lookup и physical drain;
uninstall сохраняет оба flock inode; shared-start oracle проверяет
фактическое наследование. Manual packaged_resources использует API_VERSION,
ограниченный ACK deadline и явный отказ на EOF вместо зависания.

Один общий адресный пакет10 изменённых файлов+release notes/optional Android:
Windows70P/9S, Linux79P. Неисполненный Windows-tail1175 завершён отдельно
(1152P/23S), предыдущие3960 не повторялись;65 незасчитанных частичных cases
попали в tail повторно. Составное покрытие исходного набора: Windows4849P/
286S (5135), Linux4898P/154S (5052); это объединение проверенных сценариев,
не выдуманный новый единый полный запуск. Серверный полный526P/4S (530).
Новый production-пакет геометрии проверен отдельно, см. соседнюю запись.
Тестировщики работали штатными Windows/Linux runners с заранее cleanup;
два прежних агента прервались по лимиту, результаты сверены по XML/логам.
Evidence Windows/work/release-1.32.0-evidence: repair-results.json,
repair-coverage.json, source-gate-summary.json, windows-tail.xml и server XML.
Нативный Windows player-host и VPS не запускались этим пакетом.

## Windows: перенос окна между мониторами — 25.10.2026

Коммит с этой записью, исходная ревизия76dc25f. Обратная связь владельца
25.10; архив mda-server-20261024-220545-c73381.zip содержит434 отчёта,
но не раскладку экранов. Диагноз подтверждён независимым воспроизведением.
Устранены притягивание окна к одному монитору на каждом STATE/после жеста
и умножение физического QScreen origin на DPR. Масштабируются размер и
локальный offset рабочей области; правильный размер не меняет положение.
QRegion проверяет покрытие реальными рабочими областями: окно на стыке и
широкое окно на двух экранах сохраняются при resize, смене ролика и reload
настроек. Настоящие пустоты раскладки и отключённый монитор восстанавливаются.

Независимая проверка: исходный RED11F/3P; дополнительный wide RED1F
(3000×1000 ошибочно уменьшались до2560×853). Финальный Windows модуль —
145P/42 платформенныхS, в том числе20 новых сценариев; Linux тот же пакет
до Windows-only wide-правки154P/32S, после неё общие границы30P/20S.
Покрыты отрицательные origins, разные DPI и высоты, перенос/resize, новый
ролик, Settings.save/load,_FULLSCREEN/restore, отключение экрана и дырки
раскладки. Команды — штатные test.ps1/test_linux.ps1; сценарии/точные SHA,
XML/логи/cleanup: Windows/work/multimonitor-release-evidence. На Windows
native player-host не запускался. Ruff/mypy2 source/conventions3332/map111
прошли. Договор обновлён по [Qt High DPI](https://doc.qt.io/qt-6/highdpi.html#device-independent-screen-geometry).
Реальные несколько физических мониторов установленного пакета — DEVICE_CHECKS.

## Живые проверки: плейлист, очистка кеша и preview темы — 24.10.2026

Коммит с этой записью; закрыты последние3 находки аудита checks на базе
`9ab9b1f`. Аудитор прочитал все27 Python-файлов checks, включая helpers;
полный аудит UI/QML showcase и сторонних библиотек этим не заявляется.

- Player требует>=3 кандидатов через существующий playlist.scan_folder до
  создания QGui/controller/host; relative folder нормализуется один раз.
  После настоящего metadata проверяется достаточное число names. При отказе
  зарегистрированный closer ждёт физический drain. Продуктовый autoplay
  не подменяется и остаётся предметом живого сценария; при позднем отсеивании
  файлов первый кадр уже мог показаться, затем owner корректно закрывается.
- Leaks ждёт actual PlayerController/LocalCopy.drained перед финальным замером
  и при раннем выходе. Ноль fetch workers больше не принимается за завершение
  cleanup jobs/streams/terminal signals. Общий register_shutdown_cleanup
  регистрирует и возвращает один барьер; прежний upload helper только forwards.
  Дополнительных pools/таймеров/очередей нет.
- Theme проверяет принятый pack до preview и после exec. Missing/битый custom
  pack и valid→битый file→reload→quit в --watch дают ненулевой итог. Штатный
  fallback приложения сохраняется; builtin/валидный custom — успешные controls.

Независимые11 body journeys используют actual Qt/контроллеры/LocalCopy и
held cache trim. Native player start — контролируемая граница, настоящий
Windows --player-host/installer/SSH не запускались. Theme использует реальный
controller/QML; внешний пользовательский профиль не используется.
Составной immutable old RED — **9F/2P на каждой ОС**; watcher добавлен до
финального freeze, его RED получен отдельно. Авторский Windows11 uniqueP
с reuse — лишь предварительный smoke, не итог независимой проверки.

Другой тестировщик отдельно проверил source/assertions и один final whole
пакет: **Windows54P/0S, Linux54P/0S**, failures0 (155,78/100,91с). Состав:
new11 + previous bodies11 + registry25 + infra7; старые bodies повторены,
так как общий cleanup helper изменился. Review findings0. Frozen6 файлов
одинаковы до/после, testd33f884e…/theme076a711e…. Команды, source SHA,
архив9ab9b1f, RED/reuse, review, stdout/XML и cleanup —
Windows/work/checks-remaining-evidence/. Author manifest594ffe79…;
independent-manifest.json SHA3e950347… содержит финальный результат. Собственные PID,
containers и TEMP0. Ruff5py, conventions3331, map111 и diff GREEN;
карта src/mediadl не меняется. Основной агент checks/tests не писал;
production/установленные пакеты/VPS этим пакетом не менялись.

## Decky lockfile: проверка известных advisories — 24.10.2026

Штатная `corepack pnpm@9.15.9 audit --json --registry=https://registry.npmjs.org`
в linux/decky завершилась exit0: граф98 зависимостей, advisories/muted пусты,
все5 категорий уязвимостей0. Package manifest/lock совпали с HEAD9ab9b1f;
изменений зависимостей или исправлений по этому результату не потребовалось.
Команда проверяет [известные проблемы пакетов](https://pnpm.io/cli/audit),
не заменяет чтение стороннего кода/проверку подписей и не доказывает отсутствие
неизвестных ошибок. Результат относится к этим версиям на указанную дату.
JSON результата, command/cwd, UTC и source SHA сохранены в
Windows/work/dependency-audit-20261024/{pnpm-audit,manifest}.json.

## Живые проверки: реальные результаты и завершение ресурсов — 24.10.2026

Коммит `9ab9b1f`, база checks `5e2aba4`. Закрыты5 находок независимого
аудита тел checks; остаточные player/leaks/theme пункты сохраняются в OPEN.

- Quality использует текущий _PrepareWorker без удалённого subtitles signal,
  фиксирует success/refusal и даёт ненулевой exit при отказе. Dry-run FFmpeg
  остаётся границей, исходное видео не меняется; temp удаляется в finally.
- Room принимает только явный FAILED_WRONG_SERVER; timeout и другой сетевой
  отказ больше не становятся доказательством правильной проверки сертификата.
- Локальный server хранит uploads/diagnostics внутри подписанного sandbox.
  Внешние/nonempty/пересекающиеся пути отвергаются до serve; --uploads теперь
  относительный child. README описывает один testenv с client+server deps,
  без Qt/psutil в production зависимостях сервера.
- Room/media/room_space регистрируют закрытие RoomClient и физический
  UploadQueue.begin_shutdown/drained до удаления sandbox, включая early return.
  Один общий closer сохраняет owner и прокачивает Qt loop; deadline — отказ.
- Поиск per-user Inno использует единственный inherited USERPROFILE snapshot
  до перенаправления checks/sandbox. Это только read-only tool discovery,
  не обход изоляции внешнего платформенного runner.

Автор checks подготовил11 совместных cases с actual PrepareWorker,
create_app Storage/DiagnosticStorage и Qt UploadQueue/pool. Metadata/FFmpeg
preview, network admission/serve и ISCC sentinel контролируются; настоящие
SSH, installer и Windows --player-host не запускаются. Immutable old:
**10F/1P обе ОС**; изменённый positive quality fixture отдельно RED обе ОС.
Промежуточные ошибки fixture сохранены и не объявлены source defects.

Другой тестировщик отдельно проверил frozen diff и assertions. Итоговый
составной gate **43 unique P на каждой ОС**, failures/skips0: runtime18
(new11+infra7) переиспользован, affected whole registry25P повторён после
исправления устаревшего AST oracle. Старый oracle искал прежний literal dict,
тогда как startup b7c1b0b регистрирует self._controllers постепенно. Новый
читает assignments только Application.build_controllers; strict subset/
nonempty сохранены и добавлен unknown-controller negative sentinel.
Первый whole42=41P/1F честно указан, green не получен снятием assertions.

Freeze8py+README+new11 неизменён, testae6ca4e9…/registry5f09cf33….
Полная история, source SHA, команды, origins, stdout/XML, independent review
и cleanup — Windows/work/checks-body-evidence/. Author manifest52157df6…;
independent-manifest.json SHAe6610c0e… содержит итог и composition. Все owned runner PID,
Python children, containers и TEMP0. Ruff9py, conventions3330, map111 и diff
прошли; карту не требуется менять, src/mediadl не менялся. Основной агент
не писал checks/tests; установленное приложение, пользовательские каталоги
и VPS не трогали. Это проверка стендов, не новый результат на Steam Deck.

## Зависимость сервера: исключены старые уязвимые aiohttp — 24.10.2026

Коммит `b416c3b`; server/requirements.txt теперь разрешает
`aiohttp>=3.14.3,<3.15`. Раньше уже установленная3.14.0–3.14.2 удовлетворяла
требованиям и могла сохраняться при обновлении. Нижняя граница исключает
известный response-parser DoS из первичного
[GHSA-cq5v-8q36-5273](https://github.com/aio-libs/aiohttp/security/advisories/GHSA-cq5v-8q36-5273).
В server/app нет ClientSession, эксплуатация этого client-parser дефекта
в MDA не воспроизводилась; это граница поддерживаемой зависимости.
Локальные проверки уже работали на3.14.3. Изменение не обновляет живой VPS.

Отдельный тестировщик: immutable tiny archive требований `5e2aba4` дал
**1F на обеих ОС** — разрешена уязвимая3.14.0. Semantic guard отвергает
0/1/2 и3.15, принимает3.14.3 и последующие patch этой ветки. Whole deploy
модуль: **Windows36P/0S, Linux36P/0S**, failures0; прежние assertions сохранены.
SHA requirements8dc4f605…/test9f26a48b… совпали до/после.

Проверены [метаданные издателя3.14.3](https://pypi.org/project/aiohttp/3.14.3/)
и cp310 manylinux x86_64 wheel: SHA48d67b87… совпадает с PyPI,
METADATA Requires-Python>=3.10. Wheel не устанавливался/не исполнялся;
это не новый runtime-прогон Python3.10. Сеть тестов — только получение
публичного артефакта, SSH/VPS не запускались. Команды, origin/source SHA,
stdout/XML, metadata и уборка — Windows/work/server-dependency-evidence/
manifest.json (SHA7437cc83…) и completed-status.json. Own PID/container/TEMP0.
Карта кода не изменяется: production Python/QML этим пакетом не менялись.

## Загрузки: ответ не закрывает следующий конфликт имён — 24.10.2026

Коммит `471afb7`, база `5e2aba4`. Main захватывает ID ответа A, очищает
его и закрывает A до resolveConflict; onClosed также очищает ID до внешнего
вызова. У ConflictDialog.finish больше нет позднего close после resolved.
Единственный FIFO остаётся в QueueController. Ни новых задержек, ни второго
владельца очереди нет. Старый код синхронно показывал B, затем стирал его ID
и закрывал окно — worker ждал300с вместо доступного человеку вопроса.

Независимый стенд использует настоящий ConflictDialog/QueueController и
целые непереписанные Main callback/Connections blocks с fragment SHA;
manager boundary удерживает ответы/settled, Settings file настоящий.
Пять journeys: A/B/C все решения, D/E/F повтор, Escape, cancel+поздний
settled A, remember с durable reload и одиночный контроль. После каждого
шага выжидаются настоящие Theme exit/normal transitions+100мс; heartbeat
и QML warnings контролируются. Immutable old **4F/1P на каждой ОС**:
в частности A=rename получен один раз, B после анимации пуст и закрыт.

Whole3 (new5, existingconflict15, QMLbuttons26): **Windows46P/0S,
Linux46P/0S**, failures/warnings0. Source2 до/после одинаков:
Main a620a0d8…, Conflict80adb4b3…; new test3cedbeea…. Команды, source roots,
исходные fragments, stdout/XML и cleanup — Windows/work/conflict-dialog-evidence/
green-manifest.json (SHA366f0b60…) и completed-status.json. Собственные
PID/children/containers/TEMP0. Тесты написаны отдельным тестировщиком;
существующие tests не менялись. Карта кода и diff прошли, чистый FIFO Python
не менялся. Сеть/плеер не запускались, установленная версия не менялась.

## Desktop VPS: цель операции неизменна до фиксации результата — 24.10.2026

Коммит `5e2aba4`, база `de6cd15`. Старый RemoveServerDialog позволял
закрыть окно Escape и открыть сервер B во время SSH удаления A. Поздний
успех A читал новый serverId и забывал B в private settings.json. Install,
update и configure имели такую же потерю контекста; busyChanged до terminal
сигнала допускал повторное открытие даже без Escape.

Четыре operation dialogs запрещают auto-close/show во время busy. Единственный
VpsInstaller освобождает занятость в finally ПОСЛЕ terminal handlers, включая
локальную фиксацию; busyChanged/новое принятие идут последними, без старых
записей после них. HostKeyDialog остаётся доступен для текущей операции.
Новых DTO/FSM, transport и серверных изменений нет.

Независимый actual QGui/QML/Watch/RoomClient/VpsInstaller стенд воспроизвёл
**13F на каждой ОС** immutable `de6cd15`: success/failure remove/install/
update/configure, cross-dialog отказ и reentrant busyChanged. Первый remove
действительно терял B в runtime и повторно прочитанных settings. После
исправления whole5 — **Windows135P/0S, Linux135P/0S**, failures0. Held worker
не блокирует GUI heartbeat; повтор/отказ/quit и обе записи проверены.
SSH/VPS граница контролируется, сетевой transport не менялся и не проверялся
этим сценарием. Legacy test намеренно адаптирован к terminal-before-idle:
точные3 events, Qt threads и assertions сохранены, busy включает local commit.

Freeze5 до/после одинаков. New test SHA0d88a2f8…, legacy SHA bbec1b75…;
команды, baseline, source SHA, stdout/XML, legacy diff и уборка —
Windows/work/vps-context-evidence/red-manifest.json, green-manifest.json
(SHA6e59453e…) и cleanup-audit.json. Owned PID/children/container/RED TEMP0.
Ruff/mypy модуля, conventions3329, diff и карта кода прошли. Новые тесты
писал независимый агент. Установленный MDA, VPS и remote не менялись.

## Gaming: штатные элементы QAM и устойчивое управление громкостью — 24.10.2026

Коммит `320c28a`, база `de6cd15`. По отзыву владельца громкость и размер
приведены к одному штатному SliderField Decky: проценты, шаг1, Dpad5;
privacy — ToggleField, четыре поля ввода — TextField с явными подписями.
Сохранены существующие команды, fullscreen/host/reservation ограничения.
Решение сверено с первичными реализациями двух Volume Mixer plugins;
ссылки и контракт — в STEAM_DECK_DEV. Собственной gamepad-навигации нет.

Общий status store показывает громкость сразу и владеет одним физическим
RPC и одним latest pending. Старый poll не откатывает preview; после ACK
читается свежий статус. Ошибка допускает ручной повтор, не создаёт retry loop.
Смена комнаты и полный unmount инвалидируют результат, но не освобождают
flight до фактического ACK. Новых сетевых полей, таймеров и backend owners нет.

Независимые4 React journeys проверили controls/команды, burst+held RPC,
pre-ACK poll, failure/retry, смену комнаты, несколько QAM mounts и поздний
RPC после полного unmount/remount. Immutable `de6cd15`: **4F на каждой ОС**;
final new4 GREEN на обеих. Whole10: **Linux70P/0S; Windows68P/2S**, failures0.
Windows итог составной: whole10, затем affected7 whole55P/2S плюс13 cases
из трёх неизменённых файлов; не считать повторённые cases дважды.
Два Windows skip — Unix caller cases, выполненные Linux. Проверки используют
настоящий React19.1.1/TypeScript5.9.3 и rendered Content; native Decky UI/RPC
граница контролируется, фактическую gamepad-навигацию это не доказывает.

Для действительного Linux gate в тестовый образ добавлены Node/npm;
штатный runner передаёт только явный React tooling opt-in в свой TEMP.
Тестовый resolver единожды находит читаемую физическую TypeScript копию
в pnpm store вместо неработающего Windows Junction и отказывает при
неоднозначности. Первые Linux skips до этой настройки не считаются GREEN.
Источник freeze2 одинаков до/после прогонов. Команды, source/test SHA,
история адаптаций и cleanup — Windows/work/gaming-native-controls-evidence/manifest.json
(SHA7772d587…). Conventions3329 также GREEN.
TypeScript noEmit, Rollup bundle, Ruff тестов и PowerShell AST прошли.
Установленный MDA/Steam и VPS не менялись. Реальные устройства — DEVICE_CHECKS.

## Архитектурный пакет20.10: закрытие кодовых пунктов — 24.10.2026

Проверенные кодовые пункты пакета из команды20.10 закрыты; ранее OPEN
ошибочно удерживал весь раздел ради P3 очистки среды. Этот P3 сохранён
отдельно в OPEN и не объявляется завершённым. Дальнейший статический аудит
также остаётся отдельной работой; закрытие известных пунктов не означает
отсутствия любых иных ошибок в проекте.

- Базовые A1–A8: typed state/поколения команд и членства, физическое завершение
  фрагментов и общих owners, queue/cookie/settings persistence — интеграция
  `748a9d0`, полный составной Windows/Linux gate от22.10 в отчёте ниже.
- Хвосты источников/сигналов и POST diagnostics: `f9bd30e`, `cbefa84`;
  обычный stop/player lease и отказ неполного startup: `d01c684`, `b7c1b0b`.
- Maintenance/cache owners: `eeaaab8`; updater commit permit: `b1e5c4d`;
  scoped cache cleanup: `0c92354`; serial handoff file: `f49129e`;
  personal video publication/retirement: `6b9eb84`.

Независимая readonly сверка24.10 старых рабочих копий подтвердила перенос:
членство/fragment source и tests совпали с `9a2bfb4`/integration checkpoints,
cookie shutdown test — с `1930cfe`/`748a9d0`/main. Старые baseline flags уже
есть в main; уникальные handoff metadata/draft docs сохранены на месте.
Новой незавершённой production/test правки в этих копиях не найдено.
Опись refs, SHA/equivalence и сохранённых уникальных metadata —
Windows/work/architecture-cleanup-evidence/independent-comparison.json
(SHA0a43ba8f…).

Каждый срез имеет свой independent RED/GREEN, source SHA, команды, численный
результат и границы в соответствующей записи DONE. Последний связанный gate
personal/Watch/handoff/cache —414 unique cases: Windows413P/1S,
Linux412P/2S, отказов0. Эти свежие результаты использованы повторно;
документальная сверка24.10 не запускала приложение/тесты/сборку. Карта кода
не меняется: production/test правок этим итогом не внесено. Проверки
установленной версии и настоящего устройства остаются в DEVICE_CHECKS.

## Личное видео: единый владелец публикации и физического завершения — 24.10.2026

Коммит `6b9eb84`; закрыт P2 на базе `f49129e`. UploadQueue владеет одним pool max1 для
prepare/digest/cache/cleanup; retiring publisher блокирует следующий native
job после cancel/leave. Владение prepared/target сохраняется до возврата
sent listeners, local ACK и physical exit; queued target удерживает lease. Stale результат
не меняет новую комнату и убирается через обычный eviction claim. Файл
пользователя ours=False не двигается. Необязательный cache отказ не повторяет
уже принятый сервером upload. GUI использует size snapshot; digest/stat и
файловая публикация выполняются вне GUI. Probe и bitrate sampler используют
общий отменяемый owned child. Watch/Application ждут весь UploadQueue owner.
Новых сетевых полей, постоянного polling или global pool нет.

Независимые6 совместных journeys с настоящими Queue/Publisher/Watch/Qt,
LocalCopy и Application: held move/GUI heartbeat, queued-result cancel,
room A→B с trim, ours=False/mark fault, native FFprobe→quit, digest/reconnect
и unrelated global job. Immutable `f49129e` дал **6F на каждой ОС**.
Добавленные standalone/reentrant cancel и timer controls также RED; final6
прошли в общем gate обеих ОС. Все5 source SHA до/после совпали, new test
SHA544a804d…. Старые7 модулей адаптированы к async ACK/stop: byte/cache,
состояния очереди и уведомления сохранены, legacy publication идёт через
реальный HTTP accepted→Queue/Publisher, а не forged completion.

Whole18:414 unique cases. Единственный оставшийся старый direct-probe double
TypeError устранён явным stop; весь worker-модуль31P повторён на обеих ОС.
**Итог составного gate: Windows413P/1S, Linux412P/2S, failures0**; прежние17
неизменных модулей и cases не пересчитывались дважды. Команды, SHA, RED mapping,
история прогонов и legacy diff — Windows/work/personal-publication-evidence/
manifest.json и legacy-adaptations.diff. Использованы `scripts/test.ps1
-OnlyPytest ...` и `scripts/test_linux.ps1 ...`, immutable extraction только
в runner TEMP. Ruff5/mypy5, Ruff8 тестов, conventions3329 и map111/2134
пройдены. Runner roots/containers, own children/pools/cache leases очищены.
HTTP контролируется; encoder/player и установленный пакет не запускались.
Native cancellation проверена через probe; sampler использует тот же helper,
отдельного held sampler child сценария нет. Живые проверки — DEVICE_CHECKS.

## Handoff: serial protected ticket и подтверждённая файловая передача — 24.10.2026

Коммит `f49129e`; закрыт P2 ticket I/O на базе `0c92354`. HandoffFile использует один serial
LatestJob; read/save/clear вне GUI, immutable snapshots и generation fencing.
Prepare сохраняет bool-контракт через живой Qt loop/durable ACK. Pending
clear нельзя вытеснить чтением. Timeout/cancel не освобождают copy lease
под физической записью; final copy cleanup ждёт file owner. Rotated ticket
отправляет HANDOFF_COMPLETE только по актуальному ACK/identity. Failed save
сохраняет прежние байты; failed clear не оживляет отменённый билет и даёт
явный неуспех Application.shutdown после physical drain. На Windows без
protected runtime tickets clear — честный no-op, обычный quit успешен.

Независимый actual Watch/RoomClient/LocalCopy/Application/file/Qt module:
initial8 immutable RED, дополнения immediate-restore/clear-failure и native
platform control дали итог **9F +1P на обеих ОС**. На Linux fsync seam сначала
был ошибочно global os и удерживал Settings; тестировщик сделал namespace
локальным handoff, сохранив actual UID/mode/files. Affected6 baseline Linux
повторно6F19,93с. Windows protected metadata моделируется, обычный Windows
quit отдельно проверен без proxy. Source3 final SHA505d29b6…/13bfb398…/
8d0399dc… до/после совпал; final new test SHA cfd0762c….

Initial whole8 Windows76P/1S на прежнем daf1404… не выдаётся за final.
После поправки no-ticket revoke final whole4: Windows51P/1S29,44с,
Linux52P119,83с; final ticket10 на Windows ещё10P15,06с после коррекции
Linux-only seam. Неизменные4 cache/retirement modules26P обеОС reuse.
Review обнаружил искусственный Event-wait старого fake clear, удерживавший
несуществующий total order. Тестировщик заменил узел настоящими clear и
RoomClient.cancel_handoff, saved/restored×disk-first/server-first: одна
команда, один unlink, local flags отозваны до externalcall, no early drain.
Этот узел + целый Watch lifecycle дали **57P** Win1,56с/Linux9,86с.
**Финальный unique9 модулей: Windows133P/1S, Linux134P, failures0.**
Новые10 прошли на обеих; повторяющиеся старые cases не посчитаны дважды.

Охвачены cancel/leave/normal quit/deadline во held fsync, latest clear,
late read→new server, rotation cancel/failure/retry, cached preservation,
physical Qt epilogue и Windows capability. Контролируемый QWebSocket
заменяет внешнюю сеть; native player LOAD/реальный mode transition/VPS
не запускались. Миграция fixtures к actual owner/ACK сохраняет исходы.
Ruff/mypy3, Ruff tests, conventions3307, карта111/2121 и diff GREEN.
Exact args/source/test history/reuse/limits/cleanup —
Windows/work/handoff-ticket-evidence/{red-manifest,green-manifest,
completed-status,legacy-ack-review}.json. Own Python/containers0, TEMP
отсутствует, новых blocked остатков нет. Личный publisher остаётся OPEN;
этот пакет не объявляет его global workers управляемыми. Живой mode
transition следующей установленной версии — DEVICE_CHECKS.

## LocalCopy: снимок публикации и уборка прежней комнаты вне GUI — 24.10.2026

Закрыт lifecycle P2 коммитом `0c92354` на базе `eeaaab8`, поверх `b1e5c4d`. Успешный worker
передаёт validated Copy; handoff_copy_name/preserve_for_handoff используют
этот снимок без чтения описи в Qt. Завершённый partial после неудачного
publish не становится фиктивной готовой копией. При discard GUI резервирует
exact partial registry owner/gate без I/O, физическое удаление выполняет
существующий cleanup LatestJob; новый writer того же URL ждёт за claim.
Обязательные claims живут вне coalesced closures, exception release снимает
users/gate. Финальный shutdown обрабатывает их тем же владельцем.

Unshown mark хранит optional process-local room scope (прежние марки0);
Watch увеличивает scope до внешних сигналов stop. Worker удаляет только
копии до закрытого scope, а не новые файлы следующей комнаты. Нового pool,
таймера, серверного поля или параллельной реализации уборки нет.

Независимый test_local_copy_lifecycle_ownership.py:7 совместных journeys
с actual Qt/LocalCopy/LatestJob/FragmentedMedia/Watch, held I/O и real cache.
Итог immutable RED на `eeaaab8` — **6F/1P на обеих ОС**; shared writer —
контроль. Первоначальные Win15,43с/Linux23,52с сохранены. Тестировщик уточнил
2 seams: complete(path) вместо HTTP playback path и GUI-only read gate,
не удерживающий worker cache scan при поиске B. Affected3 повторно RED:
Windows3F8,23с/Linux3F11,49с; bodies остальных4 побайтово сохранены.
Final test SHA919f6e5b… одинаков для corrected RED/GREEN.

Whole9: Windows123P/1S/53F48,00с, Linux123P/1S/53F186,20с. Все53 отказа —
одна старая FakeCopy без нового discard_unshown. Тестировщик добавил scoped
forwarder без правки assertions; весь Watch затем56P на каждой ОС
(1,12с/6,24с). Остальные8 whole files120P/1S на тех же source2 переиспользованы.
**Финальный unique модуль177: Windows176P/1S, Linux176P/1S, failures0.**
Новые7 прошли на обеих; QCoreApplication/qapp_cls warning в старом Watch
модуле не выдаётся за проверку нативного GUI/Wayland.

Проверены heartbeat, A/B/C discard при coalescing/quit, shared writer,
same-URL retry и fault, stale snapshot, failed fragment publish и старая
комната→новая personal copy. Source2c8db8584…/8f2a1924… до/после совпали;
Ruff/mypy2, Ruff2 tests, conventions и карта GREEN. Exact args/SHA/cleanup:
Windows/work/local-copy-lifecycle-evidence/{red-manifest,green-manifest,
completed-status}.json. Own processes/containers0, runner TEMP убран,
новых blocked остатков нет. Ticket save/read/clear и personal publication
остаются отдельными OPEN; этот пакет не заявляет отсутствие любого I/O
в Watch GUI. Установленный пакет/файловая система — DEVICE_CHECKS.

## Обновление: фоновая подготовка и один допуск к установке — 24.10.2026

Закрыт P2 GUI-копирования AppImage коммитом `b1e5c4d` на базе `eeaaab8`. Существующий owned
pool UpdateController выполняет подготовку/запуск вне Qt, copy_capped
получает отмену. Один Future pending→running/cancelled связывает GUI permit
с commit: поздний callback не оживляет отменённую установку. До permit
quit сохраняет прежний image; после permit публикация/restart завершают
принятую транзакцию. drained включает physical worker и queued installed
ACK. Windows busy guard снимается при permit, при отказе восстанавливается
только если эта попытка его действительно сняла. Stage убирается внутри
maintenance lease на всех исходах, refused parallel attempt его не удаляет.
Общие helpers получили public имена без дублирующих реализаций.

Независимый test_update_install_ownership.py первоначально7 journeys
(SHA2bf37ec8…) на immutable `eeaaab8` дал **Windows2F/1P/4S, Linux6F/1P**. Отказы
доказывают GUI affinity/heartbeat, premature guard, late admission,
pre-permit publication и ранний drain; stale reply — положительный контроль.
GREEN7: Windows3P/4S4,86с, Linux7P47,28с. При review добавлены accepted
permit→launch exception с однократным GUI restore busy guard и raw copy
ValueError/RuntimeError после реального partial stage. Selective RED
добавлений: Windows1F/2S, Linux3F. Финальные10 GREEN: Windows4P/6S,
Linux10P. Assertions прежние; тестировщик исправил только преждевременное
ожидание ACK после log.exception, повторил affected raw3 Linux3P21,03с.
Final test SHA6e076f82…; история двух test SHA сохранена в manifest.
Actual raw Linux restart использует
настоящий kernel maintenance lease, fd>=64, quoted path и безопасный child;
нет запуска реального Windows installer или --player-host.

Общий11 whole files + parametrized Qt cancel node: **Windows200P/8S**
(33,17с), **Linux206P/2S** (141,77с). С повторно используемым GREEN10 на
точно тех же source4 итог218 уникальных: **Windows204P/14S,
Linux216P/2S**, failures0. Whole6 UpdateController дополнительно прошёл
после расширения journey; неизменённые208 не гонялись повторно. Проверены updater/component publication,
startup/shutdown ownership, busy guard/uninstall, Linux maintenance и tar.
Старые4 fixtures адаптированы к public helper/actual ACK/physical drain;
исходные behavioral assertions сохранены. Full5000 и неизменённые долгие
resilience transport/build/Inno группы не запускались; настоящая установка
на устройстве остаётся DEVICE_CHECKS.

Source4 SHA до/после gates совпали, Ruff/mypy4 и Ruff5 tests GREEN; карта
и договор обновлены. Evidence/точные команды/границы:
Windows/work/update-install-owner-evidence/{red-manifest,green-manifest,
completed-status,added-failures-manifest}.json. Runner TEMP/containers/own helper processes убраны;
новых extracted-source остатков нет. VPS и remote исходников не менялись.

## Gaming: четыре угла и один владелец fullscreen — 24.10.2026

Закрыт кодовый P2 положения окна коммитом `eeaaab8` на базе `b7c1b0b`;
отдельная прозрачность Gaming позже отменена владельцем25.10 (см. запись выше).
Цикл BR→BL→TL→TR; legacy top/bottom/left/right
переходят в TR/BR/BL/BR, размер сохраняется. Existing geometry/store/key
и native bounds остаются единственными владельцами; новый store не создан.
Независимый actual React QAM+global host выявил второй publisher: эффект
Content повторял fullscreen=true после host exitRevision. Этот effect
удалён; QAM читает store и отправляет явные действия, постоянный Host
применяет snapshots. Выход снова возвращает PiP bounds и доступные controls.

Переиспользована подготовка layout tests из прежней worktree/eaeaf03;
geometry/index/roomWindow на `b7c1b0b` были идентичны. Immutable whole2 RED
**12 failed/21 passed** (29,67с) включает4-corner cycle, legacy и actual QAM
с direct/wrapped BrowserView. Node stdout boundary ошибочно декодировал
UTF8 в cp1251 на Windows: тестировщик задал encoding=utf-8, сохранив
ожидаемые строки/assertions. Чистый baseline QAM2 дал2F (4,94с), current
после одной geometry-правки дал2F (4,85с) на реальном exit bounds/controls.
После устранения второго publisher финальный whole9 — **Windows64P/2S**
(25,11с). Linux initial whole9 —21P/45S (нет Node); финальные non-Node
resilience/linux_decky — **21P/3 deselected** (9,11с). Executable TS/React
сценарии прошли Windows, это не proof Steam gamescope/alpha/click-through.

Проверены QAM→общий store→native SetBounds,8 legacy/corner records,
сохранение/reload размера, повторный QAM, nav+QAM+keyboard, fullscreen exit
и поздний status, один native owner без утечек. Source2 final SHA
edfc0565…/291c320c… до/после совпали; tsc --noEmit/Ruff3/node --check GREEN.
Exact commands/SHA/RED snapshots/JSON traces/cleanup:
Windows/work/gaming-corners-evidence/{red,green}-manifest.json,
completed-status.json. Own Python/Node/контейнеры0, TEMP/mda-t отсутствует,
новых policy-blocked остатков нет. Живой installed workflow — DEVICE_CHECKS.

## LocalCopy: фоновый кеш и атомарное владение копией — 24.10.2026

Закрыт P2 кеша коммитом `eeaaab8` на базе `b7c1b0b`. Lookup/touch/stat выполняет существующий
fetch worker до сети; cached reply передаёт validated Copy+lease, stale Qt
receiver закрывает его. Eviction claim атомарен с приобретением lease,
rmtree не держит общий lock. Runtime/final trim используют прежний owned
LatestJob, quit ждёт physical exit. Ready/complete получают готовый размер
из worker. Отказы trim сохраняют ready, пишут warning/traceback и не
блокируют следующую уборку. Опись публикуется unique tempfile через общий
state_file.replace/read_text; два publisher не делят temp и не открывают
reader промежуточный JSON. keep_as_copy держит lease ещё до mkdir/move
и до публикации. Новых pool/периодических таймеров/сетевых полей нет.

Независимый cache test расширен по реальным находкам в одном модуле:
первые5 immutable RED Windows4F/1P8,30с и Linux4F/1P12,19с; lease-first —
положительный контроль. Шестой отказ trim дал RED1F (2,37с/6,54с).
Публикации mark/personal дали RED2F Windows3,90с/Linux5,33с. Bodies прежних
scenarios не переписывались, snapshots5/6/8 и SHA сохранены. Финальные8
SHA afc079eb47de16d307d369e4197062a855c842c2570b84ae3fc09c54fcbffde8.
Real Qt/LocalCopy/FragmentedMedia, disk bytes/marks/atomic replace работают
в одной среде; внешние I/O/native downloader удержаны. Есть heartbeat,
A→cancel→B, sibling eviction/adopt, ошибки/повтор и physical shutdown.

Initial whole12+identity: Windows319P/1S/12F59,62с, Linux318P/3S/11F154,09с.
Все отказы — прежние synchronous fixtures: pool interception запрещал новый
cache lookup, immediate deletion/ready ожидались до physical ACK; одна
непринадлежащая процессу fake folder и неполный fake FragmentedMedia UI.
Тестировщик сохранил behavioral assertions, перенёс no-network guards к
native boundary и ждёт actual ready/drain, fake folder теперь own_name.
Финальный whole4+identity (cache8/LocalCopy/handoff/shutdown):
**Windows92P/1S25,91с, Linux92P/1S113,16с** на final9987a717….
Составное unique покрытие335: **Windows334P/1S, Linux332P/3S**.
Предел свежести: остальные8 initial-файлов прошли наbc33f298…, до добавления
error logging9f49… и atomic mark/personal lease9987…; они не объявляются
повторно прогнанными на final. Финальный gate охватывает все изменённые
cache/publication/lease/Qt/handoff/shutdown boundaries. OS skips прошли
применимую платформу. Устройства/установленные пакеты не проверялись.

Ruff/mypy1 GREEN, карта/договор обновлены. Exact file lists/args/source7/test
SHA, immutable archive, fixture snapshots и cleanup —
Windows/work/local-copy-cache-evidence/, red/green/final manifests.
Baseline извлекался только в runner TEMP, новых extracted source остатков нет.
Оставшийся lifecycle I/O handoff/partial/drop_unshown выделен в OPEN;
этот пакет не заявляет отсутствие любых дисковых операций в GUI.

## Gaming: обновление исключает восстановление прежней службы — 24.10.2026

Закрыт P2 коммитом `eeaaab8` на базе `d01c684`. Один kernel maintenance lease объединяет
реальные install/uninstall/raw AppImage и Decky recovery. Recovery получает
shared lease до check/start/wait; installer — exclusive до stop/physical exit
и commit. Неудача/смерть установщика снимает lease без stale busy-флага.
Purge сохраняет оба исходных lock inode. У raw обновления родитель передаёт
exclusive fd existing detached waiter без промежутка; после old PID exit
он закрывает fd перед новым exec. Путь/пид — positional args, не shelltext.
Реальный POSIX sh отказал на close fd64 (exit127); штатный /bin/bash
закрывает fd>80, проверяется до замены image. Windows поведение не изменено.

Независимый неизменный test_gaming_maintenance_ownership.py (7 случаев,
SHA `d90c0de5960164b0db18c259dd773be7a4f55f43d7a90f399ce9a3cc5e8ac64d`)
дал immutable RED **7 failed** (8,82с). Настоящие shell owners,
main/SingleInstance/Qt LocalApiBridge, Unix socket/kernel flock и Plugin
status/call воспроизводят stop→start во время held stop и installer busy.
Native systemctl peer контролируем, исторический start8982 не атрибутируем.
GREEN7 Linux включает failed/dead installer, admitted recovery ready/unload,
actual raw updater/exec с fd>80, пути с кавычками/$()/; и отсутствие fd-leak.

Общий19-file модуль: **Windows130 passed/38 skipped** (39,35с),
**Linux157 passed/11 skipped** (412,92с). Новые7 POSIX прошли Linux;
Node/TypeScript/Windows-specific cases — Windows. Publisher-key case
пропущен на обеих ОС, live Steam/systemctl/Deck/VPS не проверялись.
Изменение существующего purge test сохраняет2 empty lock inode и усиливает
same-inode assertions, остальные проверки не ослаблялись. Source6 before/
after обоих gates совпали; test19 SHA фиксированы, Ruff4/mypy3 GREEN.
Exact args/archive/test+source SHA/cleanup —
`Windows/work/gaming-maintenance-evidence/{red,green}-manifest.json`,
green-files.json и completed-status.json. Own Python/containers0,
TEMP/mda-t отсутствует; baseline только в runner-owned temp, новых остатков нет.
Карта/договор обновлены. Живой установленный workflow — DEVICE_CHECKS.
Отдельный прежний GUI disk copy raw update записан в OPEN; gate7 проверяет
maintenance/physical ownership и не заявляет отсутствие этого ожидания Qt.

## Запуск: общий shutdown для незавершённого графа — 23.10.2026

Закрыт P2 коммитом `b7c1b0b`, на базе `19d7499` (startup совпадает с `d01c684`). Существующие
контроллеры/сервисы попадают в dictionaries сразу после конструктора,
до создания следующей зависимости; второй registry/cleanup в main не нужен.
При отказе run/run_service `main` вызывает общий Application.shutdown
до сообщения пользователю и return1. Seal/drain/settings ACK/закрытие SQLite
в worker сохраняют прежний договор. Поздний diagnostics callback не создаёт
RoomClient в закрывающемся приложении. Соседний player-пакет — `d01c684`.

Независимый неизменный `test_startup_failure_ownership.py` (3 случая, SHA
`778477ff83ade2d114a1c105db2f7eade5e2f049f08f2fd11982fbef22699b63`):
RED **3 failed** Windows (6,77с), Linux (32,38с). Настоящие main/Application,
SettingsController/CookieService/QueueManager/SettingsPersistence работают
в isolated QGui child. Failure Watch constructor в window/service и поздний
VpsInstaller failure после reporter/resources воспроизводят живые partial
owners, открытую БД и потерянную финальную запись при return1.
GREEN доказывает heartbeat, отзыв допуска/late callback/repeat quit,
физический выход удержанных cookie/SQL/settings/reporter jobs до DBclose.

Общий пакет10 целых startup/shutdown/cookie/settings/queue файлов:
**Windows149 passed/1 skipped**, **Linux150 passed/0 skipped**.
Windows initial44,43с; Linux initial149P/1F156,10с. Единственный старый
LateMedia fake отдавал ownership до старта gateway; Linux мог законно
закрыть ещё не начавшийся сервер мимо ожидаемого fake close hook. Тестировщик
запустил реальный идемпотентный gateway до публикации ownership, сохранив
assertions. Целый shutdown17+identity дал18P Windows (13,20с) и Linux
(56,83с); остальные9 файлов не повторялись. POSIX0600 skip прошёл Linux.

Source7 SHA проверены до/внутри/после; Ruff/mypy2, Ruff tests, conventions
и карта GREEN. Exact args, test10/source7 SHA, архив базы и результаты —
`Windows/work/startup-failure-evidence/{red,green,followup}-manifest.json`
и completed-status.json. Own Python/containers0, TEMP/mda-t отсутствует.
Автоматическая проверка отклонила удаление extracted red-source;
конкретный остаток записан в OPEN, обходов нет. Установленные приложения,
Steam Deck и VPS этим gate не проверялись и не обновлялись.

## Плеер: асинхронная обычная остановка и lease источника — 23.10.2026

Закрыт P2 коммитом `d01c684`, на базе `19d7499`: stop/leave отзывают receiver и передают backend
существующему begin_shutdown/drained без ожиданий GUI. Новый current proxy
хранит последний LOAD, native/HTTP start ждёт физический выход прежнего.
Пустой native intent не создаёт чёрное окно. Общий SourceLeases удерживает
точную копию A при LOAD, даже когда LocalCopy уже принимает B. Обычный
APPLIED не освобождает A: только новый ready или physical drain PID,
file-release/HTTP workers. Неудачный start тоже проходит retirement.
Сетевой протокол и частота сообщений не менялись.

Независимый неизменный `test_player_retirement.py` (10 случаев, SHA
`413ed997bca8d5947a7290e3e88d930197f6df6000e2dda8a9789ae5fafe1c3f`):
immutable `19d7499` дал RED **9 failed/1 control passed** на Windows
(7,17с) и Linux (12,87с). Проверены удержанные PID/file-release и heartbeat,
stop→B→C без лишнего backend, повтор stop→quit native/Browser, настоящие
Watch/LocalCopy A-ready→fetchB→leave→quit, LOAD B с APPLIED без ready.
Все10 прошли на обеих ОС; native stop→quit — положительный контроль.

Общий gate27 целых модулей: **Windows573 passed/1 skipped**,
**Linux570 passed/4 skipped**. Initial Windows572P/1S/1F (66,17с),
Linux569P/4S/1F (187,70с): единственный старый fixture пытался передать
HELLO до фактического старта deferred native. Независимый тестировщик
добавил ожидание `_process`, сохранив assertions; целый report_ownership
дал56P Windows (28,07с) и Linux (34,39с). Повтор остальных файлов не требовался.
Windows skip — Linux handoff; Linux skips —3 Windows locks и1 Node.
Соответствующие случаи прошли на другой ОС. GUI и реальные owners общие,
внешний media child/физические задержки управляемы; native Windows host
не запускался. Steam Deck/Wayland и установленные пакеты не проверялись.

Ruff/mypy5 и diff-check GREEN; карта кода и договор обновлены. Exact args,
source/test SHA, архив исходной ревизии, RED/GREEN и cleanup —
`Windows/work/player-retirement-evidence/` (green-manifest.json,
green-files.json, completed-status.json). Штатные Windows/Linux runners.
Оставшийся файловый I/O вытеснения LocalCopy выделен отдельно в OPEN;
этот результат не означает отсутствие любой дисковой задержки в GUI.

## Decky: явный перезапуск Steam после установки плагина — 23.10.2026

Закрыт P2 подтверждения обновления frontend на базе `f9bd30e`.
После подтверждения файлов на диске MDA явно просит перезапустить Steam:
успешный диалог остаётся до «Понятно», результат также виден в настройках.
Подтверждение закрывает диалог, повторную установку не запускает; исчезающий
дублирующий toast убран. Автоматического restart/CEF probe, новых сетевых
полей или сохранённого флага runtime-ready нет. Установленная версия
означает файлы; фактический загруженный bundle проверяется отдельно.
Договор и памятка обновлены; устаревший API3 в PROJECT_RULES исправлен
на фактический API4 main (у maintenance1.31.1 остаётся API3).

Независимый неизменный `test_decky_restart_acknowledgement.py`:
immutable archive `f9bd30e` дал RED **3 failed/2 control passed** (35,270с).
Три install/update/reinstall подтвердили отсутствие restart detail,
неверный title/кнопки, auto-close/toast и скрытый результат в настройках;
отказ и cancel/late success — положительные контроли. Настоящие Application,
AppController, worker, Main/Settings QML работают в isolated GUI child,
внешний Decky installer удержан Event. Есть heartbeat/off-GUI/doubleclick;
каждый child подтверждает физический shutdown и exact source/QML origins.

Общий модуль: **Windows25 passed/0 skipped** (45,376с), **Linux25 passed/0 skipped**.
Linux -qq:25 passed-точек и exit0, outcomes GUI children подтверждены их
JUnit. Состав: новые5, существующие decky_install5/settings management11
и4 адресных AppController ownership cases. Сохранены прежние проверки
WS-loss-after-confirm и correlation, общий Application gate не повторялся.
Test SHA RED/GREEN `d1983e7b933f5daf0beeb2bbe775ff1d4a6ce53ec138d3c84641036fd9b3ed13`.
Source4 freeze проверен до/после; Ruff/mypy1, Ruff test и conventions GREEN,
карта обновлена. Exact commands/SHA/исходный tar/cleanup —
`Windows/work/decky-restart-evidence/`: `red-manifest.json`,
`green-windows-manifest.json`, `completed-status.json`, логи/JUnit.
Штатные Windows/Linux runners; своих процессов/контейнеров0,
TEMP/mda-t отсутствует, worktree/vendor links не создавались.
Живой workflow ближайшего установленного пакета — DEVICE_CHECKS.

## Плеер: старые доклады и сигналы не управляют новым источником — 23.10.2026

Закрыт P2 native/Browser/controller signal ownership на базе `9e23c7a`.
Native STATE целиком применяется до subtitles/state callbacks; логическая
source/seek revision различает и повтор того же LOAD до socket. Новый
источник, unload, seek, suspend/stop инвалидируют хвост старой публикации.
Browser HTTP только сохраняет один latest доклад; Qt повторно проверяет
source/command перед применением, source/seek — после внешнего callback.
Volume/speed не теряют законный ready/EOF; свежий EOF после seek
публикуется ровно один раз. Сетевых полей, запросов и таймеров не добавлено.

Один QObject receiver на current player сохраняет Qt AutoConnection
affinity и отсекает10 видов queued-сигналов снятого владельца. Autoplay
PlayerController проходит через тот же приёмник, без второго подключения.
Обычный async stop/file lease этим пакетом **не закрыт**, остаётся в OPEN.

Независимый RED56 на immutable `9e23c7a`: **46 failed/10 control passed**
(24,44с). Сценарии: native14, Browser14, delayed HTTP7, retired controller10,
Browser HTTP→stop→новый native playlist1;10 положительных volume/speed.
Все56 прошли на обеих ОС. После RED добавлены6 строк положительного
rearm-after-seek и явная очистка Qt-деревьев/strong session QCore; прежние
failing assertions сохранены, точный RED test архивирован с SHA.

Общий gate25 целых test-модулей+source identity: Windows **565 passed/5 skipped**
(75,03с); Linux сначала564P/1S/5F — два прежних interleaved sender fake
имели4 аргумента до изменения diagnostics transport. Независимый тестировщик
добавил optional stopped, сохранив assertions. Целые два interleaved файла
+identity дали **13 passed** (138,90с); итог уникального Linux-покрытия
**576 passed/1 skipped/0 failures**. Остальной module не повторялся.
Windows5 skips — настоящий libmpv, все5 прошли в Linux Xvfb; Linux1 skip —
нет Node, тот же browser JS case прошёл на Windows. Native Qt crash
промежуточного Browser устранён упрощением HTTP boundary: baseline prefix127P,
прежний boundary AV, финальный тот же короткий prefix23P и общий gate GREEN.
Это сравнение не заявляет доказанный дефект самой библиотеки Qt.

Штатные `scripts/test.ps1`/`scripts/test_linux.ps1 -PytestArgs ...`;
exact args, source4/test SHA, RED snapshot, сравнение crash и cleanup —
`Windows/work/player-signals-evidence/{gate,gate-followup}-manifest.json`
и `completed-status.json`; логи/JUnit — `player-signals-*` в Windows/work.
Source Browser6e825b7b…, native79c35d58…, playback00930f5c…, player2465cae9…
проверены внутри gates и после выхода. Ruff/mypy4 GREEN, conventions3262,
карта110/2091 обновлена. Своих процессов/контейнеров0, TEMP/mda-t отсутствует,
обе собственные worktree удалены штатно без policy rejection. Установленные
копии, Steam Deck/Wayland и VPS этим gate не проверялись и не обновлялись.

## Среда тестирования: параллельный старт Windows runner — 23.10.2026

Закрыт P3 `scripts/test.ps1`: общий TEMP/mda-t создаётся идемпотентно.
Два запуска, одновременно увидевшие absent parent, получают разные
изолированные run-root. Проверки типа родителя, запрет Junction, marker,
lease и очистка только своего каталога сохранены. У PowerShell-файла
сохранён UTF-8 BOM. Кодовая карта не включает PowerShell.

Независимый неизменный `test_test_runner_concurrency.py`:
immutable база `cbefa84` дала RED **1 failed/3 control passed** (6,863с).
Два настоящих PowerShell в одном isolated TEMP прошли барьер после двух
реальных absent checks; один отказал до pytest с ошибкой существующего
каталога. GREEN общего runner-модуля: **14 passed/0 skipped** (13,528с):
новые4, прежние arguments6/environment4. Проверены сохранность живого B
при очистке A, unowned sentinel, отказ для file/Junction без изменения
target, прежние аргументы и восстановление окружения. Assertions и test
SHA одинаковы RED/GREEN, Ruff3 GREEN.

Штатный `scripts/test.ps1 -PythonExecutable <main-venv>/python.exe
-OnlyPytest -PytestArgs <3 files>`; exact args/SHA/cleanup —
`Windows/work/runner-parent-evidence/{red,green}-manifest.json` и
`completed-status.json`, логи/JUnit — `{red,green}.{log,xml}`.
Для исходного русского текста RED основное доказательство — XML.
Production SHA `5c80054f542e50fa18fbd721278f616c941b631769c0de9d2df6849d5dfac09c`;
test SHA `6cbdce64b8f76a6a155ec2747325ba72ae5247cd9ebf37cd6a8c2325f7ca28b6`.
Своих процессов0, TEMP/mda-t отсутствует. Это Windows-only механизм;
Linux и установленная MDA не менялись.

## Диагностика: отмена и общий срок POST — 23.10.2026

Закрыт P2 сетевого transport. `post_diagnostics` использует существующий
HttpTransfer от DNS/TLS до POST и ограниченного ACK4КиБ, без redirect/proxy;
TLS pin проверяется до первого HTTP-байта. Quit/отзыв/смена назначения
отменяют физический I/O по current generation. Обычная смена приоритета
запрещает следующий POST, но сохраняет правильный ACK уже начатого.
Неуспешный HTTP status обрабатывается до чтения body, сохраняя401/507/429
retry policy. Отмена владельца не добавляет ошибочный backoff и не удаляет
неподтверждённый ID (явный revoke сохраняет свой отдельный purge).

Независимая immutable база `eaeaf03`: новые20 real-TLS сценариев дали
RED11 failed/9 control passed, GREEN20 passed побайтно тем же тестом.
Общий модуль: Windows259P/5S/1F иLinux252P/12S/1F; один прежний4-arg
sender fake в shutdown_ownership не допускал входа в сценарий. После его
адаптации целый shutdown_ownership+source identity дал18P на каждой ОС;
итог уникального покрытия Windows260P/5S, Linux253P/12S, отказов0.
Остальные19 файлов не повторялись. Windows skips — платформенные;
Linux дополнительно пропускаетWindows/browser tooling, точные nodeids
в evidence. Старые ACK/status/redirect/retry assertions сохранены, pin
иwrong-pin теперь идут через настоящий TLS peer. Новые20 не переписывались.

Runner: `scripts/test.ps1 -PythonExecutable <main-venv>/python.exe
-OnlyPytest -PytestArgs ...` и `scripts/test_linux.ps1 -PytestArgs ...`.
Точные19 файлов+identity helper/args/SHA: `Windows/work/diagnostics-post-evidence/
gate-{manifest,followup-manifest}.json`; итог/cleanup — `completed-status.json`.
Новый test SHA `9695f3cf6695f9e068bc24a0117a22a1fddbb455b10af9aab3876a78be3c3526`.
Production freeze: network6660421f…, pinned_http130167a2…, diagnostics544d10cb…;
полные SHA проверены внутри каждого gate, импортировался нужный checkout.
Ruff/mypy3 на тех же source SHA переиспользованы; Ruff изменённых тестов
и карта110 modules прошли. TEMP/mda-t отсутствует, своих процессов0,
оба Linux --rm контейнера и их tmpfs удалены. Живая доставка на VPS и
установленный клиент этим пакетом не обновлялись; device gate отдельно.

## Steam Deck: проверка исправления возврата после сна — 23.10.2026

Установленная1.31.1.132/Linux/plugin0.9.1.22 с `d35cb79` прошла один
настоящий sleep/wake в gamescope: видео и звук вернулись самостоятельно.
До перезапуска Steam оставался старый frontend; после него независимый
CDP подтвердил побайтно новый bundle и правильный URL/готовый видеокадр.
Полный результат, хронология, evidence и пределы —
[архиве проверок](TASKS_DONE.md#ручная-очередь-устройств-упразднена--26102026).
Остаток применения обновления и stop/recovery остаётся в TASKS_OPEN.

## Синхронизация: порционная загрузка без лишних общих пауз — 23.10.2026

База `eaeaf03`. После живого отзыва23.10 закрыт P1: нулевой мгновенный
приход между порциями больше не запускает общий pause/play за несколько
секунд до исчерпания. Горизонт CATCH_UP_SECONDS ограничивает разгон;
порог общей паузы использует запас на реакцию, доставку/исполнение и slew.
Нулевой запас, настоящая буферизация, RTT/command delay, полная копия и
проверки source/intent сохранены. Новых таймеров, состояний и запросов нет.
INFO запроса общего запаса содержит buffering/ahead/arrival, без секретов.

Независимый RED на неизменном eaeaf03: **2 failed/8 control passed**.
Здоровый56-секундный burst pipe не голодал, но создавал6 ложных барьеров
при drift0 и14 при drift0,5с. Тот же неизменный тест после исправления:
**10 passed**,0 ложных барьеров. В одном Qt исполняются WatchSession и
AdaptiveSpeed; запрос получает обычные PAUSE/PLAY, меняющие intent.
Порции и неравномерная cadence близки к численному живому журналу;
проверяются реальные остановленные входы с задержкой и остальные guards.

Общий пакет10 целых sync/session/buffer/client-server файлов: Windows
**263 passed/0 skipped** (4,29с); Linux **258 passed/5 skipped** (27,27с).
Все5 skips требуют Node для существующего browser-page script; на Windows
они прошли. Тестировщик обновил2 прежних setup: сначала подтвердил отсутствие
запроса от одного speed cap, затем включил настоящий player.buffering.
Прежние barrier/ACK/exact seek/manual pause/READY/source fencing assertions
сохранены. Свежий полный gate eaeaf03 и результаты прежних модулей
переиспользованы для неизменного кода.

Штатные команды `scripts/test.ps1 -PythonExecutable <main-venv> -OnlyPytest
-PytestArgs <10 files>` и `scripts/test_linux.ps1 -PytestArgs <10 files>`.
SHA, исходный тест, численный срез живого журнала, exact commands/cleanup —
`Windows/work/buffer-predictor-evidence/`; логи
`buffer-predictor-{red,green-new,green-windows-module,green-linux-module}.log`.
Ruff/mypy2, conventions3245, карта110/2078,8 тестов заметки и diff GREEN;
свои TEMP, TLS peers/threads и контейнеры убраны.
Результат установленного приложения и реального сна — DEVICE_CHECKS;
работающий VPS/протокол этим исправлением не меняются.

## Windows: формат нового ролика без ручного resize — 23.10.2026

Коммит `eaeaf03`, база `ad80269`, тот же PlayerHost в `d35cb79`. Закрыт P2: сохранённый
прямоугольник больше не отключает подгонку под новый кадр на Windows.
После положительных dwidth/dheight и READY сохраняются текущие x/y и
ширина; высота соответствует формату, окно уменьшается/сдвигается только
для границ экрана. Предел80% Linux не применяется к выбранному Windows
размеру. Во время drag и fullscreen окно не меняется; отпускание и выход
из fullscreen сразу применяют последний готовый формат. Повтор GEOMETRY
не возвращает прежнюю высоту при уже известном aspect. WINDOW после
жеста сообщает один окончательный прямоугольник для сохранения настроек.

Независимый неизменный тест `test_windows_video_aspect_lifecycle.py`:
RED на ad80269 **10 failed/1 control passed**, GREEN **11 passed/0 skipped**.
Положительный контроль воспроизвёл прежний ручной ремонт через настоящий
WM_SIZING без обращения к mpv из потока окна. Controller, IPC, PlayerHost,
Qt delivery и callback WndProc настоящие; подменены transport/mpv/Win32,
настоящие окна и `--player-host` на Windows не запускались.
Сценарии покрывают saved/manual/default, A→B, позднюю готовность/нулевые
параметры, B→C во время drag/fullscreen, повтор GEOMETRY и границы экрана.

Общий пакет14 целых файлов: **Windows342 passed/16 skipped** (5,85с),
**Linux346 passed/12 skipped** (50,77с). Windows пропускает16 Linux cases;
Linux —11 новых Windows и один прежний Windows case. Все4 Linux manual
контроля,6 XWayland doubles и6 overlay integration cases прошли
(изолированные QGui children и один явный отказ при QCore без GUI).
Прежний Windows auto-fit тест приведён независимым тестировщиком к новому
договору с точными geometry/count assertions; guards и Linux assertions
сохранены. Свежий полный gate ad80269 переиспользован для неизменного кода.

Команды: `scripts/test.ps1 -PythonExecutable <main-venv> -OnlyPytest
-PytestArgs <14 files>` и `scripts/test_linux.ps1 -PytestArgs <14 files>`.
Исходный тест/SHA, точные команды, XML, source manifest и cleanup —
`Windows/work/windows-aspect-evidence/{red,green}-evidence.json`;
логи `windows-aspect-red.log`, `windows-aspect-green-new.log` и
`windows-aspect-green-{windows,linux}-module.log`. Ruff, mypy host,
conventions3245, карта110/2078,8 тестов заметки и diff GREEN. Свои
процессы, TEMP и контейнеры удалены. Настоящие HWND/DPI и
установленный плеер остаются в DEVICE_CHECKS, Linux manual contract не менялся.

## Decky: новый BrowserView получает свой URL — 23.10.2026

Коммит `d35cb79`, база `ad80269`; исходный `roomWindow.tsx` совпадает с `73eafc1`.
Закрыта воспроизведённая причина пустого окна после смены URL при resume:
последующий эффект React загружал новый адрес в старую сессию, которую
уже собирались уничтожить; новый BrowserView оставался без документа.
Теперь URL принадлежит BrowserSession. Загрузка, показ и bounds применяются
только к совпавшему владельцу; прежняя сессия освобождается штатно.
Новых таймеров, очередей и сетевых запросов нет.

Независимый RED на неизменной базе: 2 failed/5 control passed. Прямой
BrowserView и wrapper.GetBrowser одинаково теряли LoadURL новой сессии.
Те же тесты после исправления: **7 passed/0 skipped** на настоящем
React/react-test-renderer19.1.1, совпадающем с загруженным Steam на Deck.
Проверены также порядок passive cleanup/setup, повтор того же URL,
видимость и поздний ответ после unmount без оживления прежнего владельца.

Общий пакет20 Decky/browser/local-API файлов: Windows131 passed/25 skipped;
Linux118 passed/38 skipped. В Linux37 skips требуют отсутствующий Node/TS
(включая новые7), ещё один относится к Windows. Они не считаются Linux
доказательством React: новые7 реально выполнены на Windows. Core/backend
Linux и recovery/service/uninstall прошли. Typecheck и сборка TS GREEN.
Заметка выпуска проверена8 тестами; Ruff, conventions3245, карта110/2078
и `git diff --check` GREEN после обновления реестров.

Команды: `scripts/test.ps1 -PythonExecutable <main-venv> -OnlyPytest
-PytestArgs <20 files> -q -ra` с `MDA_REACT_TEST_INSTALL=1` и
`scripts/test_linux.ps1 -PytestArgs <20 files> -q -ra`.
`tests/unit/test_decky_browser_view_lifecycle.py` и соседний `.cjs`
перенесены от тестировщика побайтно. SHA исходника/тестов, точные аргументы
и результаты — `Windows/work/gaming-wake-proof.json`; логи
`gaming-wake-{red,green,module-windows,module-linux}.log`.
Проверенный полный gate `ad80269` переиспользован для неизменных модулей.

Runner TEMP/npm cache, свои Node и контейнер удалены. Дополнительное
удаление игнорируемых кэшей из отдельной неизменной worktree отклонено
автоматической проверкой (`blocked by policy`); обходов не было.
На установленном Deck остаётся предыдущий выпуск: реальный сон с роликом,
звук и native окно после установки исправления — в DEVICE_CHECKS.
Работающий VPS и source remote не менялись.

## Комната: продолжение без уснувшего хозяина — 23.10.2026

Коммит `ad80269`, база `73eafc1`. Закрыт P1 «ушедший участник удерживает просмотр»:
desktop и Decky вызывают одну атомарную серверную команду. При недоступном
хозяине готовый подключённый участник получает узкое право продолжить
текущий ролик, сохраняя комнату; роль хозяина и canControl не передаются.
Разрешение canStartAnyway вычисляет сервер в существующем составе комнаты,
без новых опросов. Единственный список исключений — buffer_skipped.

BUFFER_OVERRIDE несёт room/source_revision/revision/intent и флаг start.
Явное действие исключает неготовых и резервирует общий PLAY до первого
await; автоматическое хозяйское исключение не снимает ручную паузу.
Задержанные seek/pause/source/room context и повтор не запускают старую
команду. Возвращение пропущенного не останавливает остальных: готовность
частичной копии относится к актуальному барьеру. API честно сообщает
отказ отправки, локальный плеер не стартует оптимистично.

**Независимое доказательство:**

- Неизменная база73eafc1: сервер27 failed/13 control passed, клиент/QAM13
  failed. Усиленный new-room guard с настоящим announce_source/reset_download
  и совпавшими numeric IDs дал ещё отдельный meaningful RED1; затем GREEN.
- Первоначальный общий модуль: server304 passed, client169 passed/4 skipped.
- Составной полный gate: Windows4622 passed/273 skipped/10 failed,
  Linux4617 passed/177 skipped/28 failed; Windows server524/4/1.
  Все отказы разобраны и закрыты целыми файлами, общий набор не повторялся.
- Финальные21 клиентский файл: Windows343 passed/23 skipped (22с),
  Linux364 passed/2 skipped (321с); новые server+frames42 passed.
  Полный Linux server528 passed/1 skipped (26с).
- Исправлены Qt fake/capability seeds, переносимый путь настоящего FFprobe,
  и ожидание queued started текущей попытки перед spy старых событий.
  Native HLS/subprocess, strict stale-event и QML assertions сохранены.
  Заметка выпуска разделена на три смысловые группы, бизнес-логика после
  full не менялась. Source/test SHA и классификация каждого full refusal —
  `Windows/work/room-sleep-evidence/tail-gate-evidence.json`,
  `tail-manifest.json` (41 путь); исходные RED архивы сохранены отдельно.

Команды: штатные `scripts/test.ps1 -PythonExecutable <main-venv> -SkipServer`,
`-OnlyPytest -PytestArgs ...` и `scripts/test_linux.ps1 -PytestArgs ...`;
точные аргументы и XML записаны в evidence. Ruff src/tests/server,
mypy124 в full и заметка отдельно, conventions3245, карта110/2078 и diff
GREEN. Собственные TEMP, процессы и контейнеры отсутствуют.

Протокол23/API4, настройки16; версия исходников1.32.0/Linux0.10.0,
build-номера не менялись. VPS и source remote не обновлялись, новый пакет
не публиковался. Совместимость развёрнутого сервера и живой сон с роликом —
в DEVICE_CHECKS; исправление отдельной гонки Gaming BrowserView описано выше.

## Интеграция проверенных архитектурных срезов — 22.10.2026

Коммит интеграции: `748a9d0` (локальный main).
Сборка и публикация1.31.0.131/Linux0.9.0.21 проверены22.10;
файлы, суммы и оставшиеся проверки установленных копий — в DEVICE_CHECKS.
Интегрированы checkpoint `945100c` (A8), `1930cfe` (Application/cookies)
и main `f8a280f` с выбором языка звука. Сохранены прежние независимые
RED/GREEN A1–A8; queue/cookie/settings используют единственных owners.
Настройки16 и сетевой протокол22 не менялись. Локальные данные сохраняются;
обновление работающего VPS не выполнялось и для клиента не требуется.

Дополнительно устранено удержание FragmentedMedia живым idle LocalCopy.
Обычный release/cancel и поздний owned callback запускают существующий
таймер ожидания physical exit; после освобождения timer выключается.
Независимый real-gateway held-close сценарий дал RED1/1 на обеих ОС и
GREEN полного LocalCopy модуля/связанных границ. SHA исправления:
`c0b0dee8b356b57a579c3b64d74423ec60abebc32fac8a7eae2f853b9655169d`.

**Общий gate составной, не один непрерывный зелёный full:**

- Windows full:4573 passed/302 skipped/15 failed. Старые doubles и
  синхронные ожидания адаптированы; целые affected files216/9/1, затем
  early3 и четыре physical-drain/lease boundary files81 passed/1 skipped.
  Все15 исходных отказов закрыты. Последний QML/SSH/notes пакет30 passed.
- Linux full:4600 passed/204 skipped/4 failed,1293с. Целые sleep/restart,
  QML, SSH и заметка после test-only адаптации:32 passed,70с; оба native
  player seed7/23 прошли. Четыре отказа закрыты без нового source fix.
- Прежний SIGSEGV воспроизведён minimal Core→Theme order с native trace:
  тест подставлял QCore вместо настоящего QGui startup. Нативный граф
  переведён в штатный isolated GUI child с прежними assertions; ordered
  pair+LocalCopy62 passed/1 skipped, затем full дошёл до конца без crash.
- SSH проверяет Qt heartbeat во время удержанного physical worker drain,
  actual pool exit, shutdown_complete и прежние late-result invariants.
  Порог0,1с не расширялся: прежнее измерение всей nested quit-функции
  заменено проверкой отзывчивости Qt до фактического выхода ресурса.

Команды: `scripts/test.ps1 -PythonExecutable <main-venv> -SkipServer`
для исходного full и `-OnlyPytest -PytestArgs ...` для целых affected files;
`scripts/test_linux.ps1 -PytestArgs tests/unit tests/regression --capture=sys
-vv --maxfail=0 -o faulthandler_timeout=90`, затем целые четыре tail files.
Серверный source не менялся после проверенного9a2bfb4; его485/4 и488/1
переиспользованы по SHA. Нового запуска/обновления VPS не было.

Все7 штатных fast checks прошли: accent11, monkey200 —20, pages900 —60,
hidden real player36, release notes9, theme6, yt-dlp51. Первый ошибочный
PATH-run не включён в GREEN. Ruff src/tests, mypy123, conventions3243,
карта110 модулей/2077 символов и diff GREEN. Source/tests заморожены на
каждом runtime, собственные процессы/профили/контейнеры убраны.
Evidence в `tests/.pytest_cache/integration-gate-{final,final-tail}-manifest.json`,
full/affected/tail logs и `integration-fast-corrected-*`; manifests содержат
команды, SHA и соответствие15+4 failures конечным GREEN.

На момент интеграции22.10 player STATE/обычный stop, fatal startup,
transport diagnostics и Gaming/sleep/geometry оставались открыты. Кодовые
пункты закрыты отдельными проверенными пакетами23–24.10 (см. итог выше);
прозрачность Gaming позже отменена владельцем25.10. Установленный выпуск и реальные переходы
SteamOS ведутся в DEVICE_CHECKS, не доказываются одной интеграцией исходников.

## A8: общее завершение приложения и handoff lease — 21.10.2026

Проверенный checkpoint `945100c`, база491c67b;29 source SHA
сохранены в tests/.pytest_cache/shutdown-source-final-manifest.json.
Application сначала закрывает приём у всех owners без внешних сигналов,
затем запускает отмену и ждёт физического выхода при работающем Qt.
Повторный quit не обрывает nested drain. Последний settings ACK и выход
queue/jobs/pools/threads/HTTP/player предшествуют worker Database.close;
ошибка/срок явно не считаются чистым выходом. БД не закрывается под writer.
Retired owners удерживаются до фактического завершения, поздний stream
тоже учитывается. Старые Qt children не кешируются после их удаления.

Application владеет единственным handoff lease до конца обоих playback
контроллеров и поздней глобальной очистки. Независимо проверены ready bytes,
adoption без HTTP и обычный quit без сохранения. Это закрывает конкретную
гонку cross-controller trim; единственная причина журнала20.10 и установленный
Desktop→Gaming этим не доказаны, дальнейшая проверка — DEVICE_CHECKS.

Независимые17 новых сценариев: первые16 RED491c67b дают15 failed/1 control
на обеих ОС;17й воспроизвёл удалённый Qt child на intermediate draft.
Общие22 файла: Windows501 passed/2 skipped, Linux503 passed.
Реальные SQLite/fsync, Qt heartbeat/reentrant quit, native child reap,
HTTP handler epilogue, fragment gateway, diagnostic/resource threads и
portal retirement проверены вместе. Прежний native Qt crash в legacy
teardown устранён ожиданием реального cleanup drain; финальные общие
прогоны на обеих ОС прошли без него. Двойники приведены к новым договорам,
прежние business assertions сохранены. Source29 SHA совпали независимо.

Evidence: tests/.pytest_cache/shutdown-independent-report.json и source/
test manifests; outer runner+argv восстанавливаются из сохранённого
shutdown-module-args.json, исторический shell transcript не сохранён.
Ruff src/tests, mypy122, conventions3217, maps109/2062, diff GREEN.
Общая интеграция проверена22.10 (отчёт выше); установленная версия
остаётся отдельной проверкой. Быстрая отмена сетевого diagnostic POST — отдельный
P2 в OPEN, одним drain она не реализована.

## Cookies: владение файлами и подтверждение настроек — 21.10.2026

Проверенный checkpoint `7d6b545` в `task/cookie-storage`/`mda-cookie-storage`,
база `491c67b`, четыре production-файла. Подключение к единственному writer
Application добавлено в `1930cfe`: независимый совместный shutdown case
прошёл1/1 на Windows/Linux. Общая интеграция с A8 и языком звука
проверена22.10 (отчёт выше).

Один существующий LatestJob выполняет import/read/stat/fsync/replace/unlink
вне GUI. Immutable источник и отдельный private target не позволяют старому
импорту заменить новый. Общий sync/async validator сохраняет прежний рабочий
файл при отказе; источник пользователя не меняется. Успех появляется после
фактических settings/cleanup ACK. SettingsPersistence передаёт снимок реально
записанных настроек; текущий, durable и ещё публикуемые файлы защищены.
Ожидающие записи ограничены32, cleanup obligations ограничены и не теряются
при latest-wins. После физического выхода writer неприменимые waiting paths
освобождаются даже при отказе последней записи. Seal не отправляет Qt-сигнал
до закрытия других owners. Final cleanup и worker exit входят в drained.

Независимые32 boundary-сценария; RED491c67b — Windows25 failed/6 controls/
1 POSIX skip, Linux26 failed/6 controls (последний native-child case проверен
отдельно). Общие10 файлов — Windows196 passed/2 skipped/5 deselected,
Linux196/2/5. Пять уже проверенных неизменённых Looker-сценариев исключены.
Проверены удержанные реальные read/stat/fsync/replace/unlink, heartbeat,
reentrant выбор/forget/quit, отказ final settings, native child cancel/reap.
Два дефекта draft (сигнал во время seal и потерянная terminal cleanup)
исправлены root по независимому воспроизведению и подтверждены GREEN.

Evidence: `tests/.pytest_cache/cookie-storage-independent-manifest.json`
с командами, source/test SHA и соответствием RED сценариям. Контроллер
runtime SHA `7082a976f4bb64a73a399ca20f6aeb7beeba7a9f37303486a102a51a2580ab8a`.
После GREEN общая строка отключения вынесена в константу service:
независимая инверсия трёх замен восстановила прежние source SHA побайтно.
Это static proof reuse;196 проверок на новых байтах не запускались.
Собственные процессы/TEMP/контейнеры —0. Sweep читает до64 entries private
cookies-каталога; полная уборка внешнего загрязнения не обещается. Проверки
не доказывают работу браузерного шифрования, установленного UI или Deck.

## Асинхронное хранение очереди — 21.10.2026

Проверенный checkpoint `40e2291` в `task/queue-storage`/`mda-queue-storage`,
база `9a2bfb4`. Шесть source перенесены в primary
для A8; их самостоятельный local drain не доказывает общий Application drain.

QueuePersistence имеет один serial writer, immutable snapshots и bounded
1024 attempt leases, latest state и независимый terminal FIFO. Загрузка
начинается только после актуального ACK, cancel/remove/Retry не оживляются
старым ответом. History INSERT + queue_state DELETE — одна транзакция.
Restore/SQL/stat/cleanup вне GUI, restore выдаёт фактический count пачками,
избыточные строки/partials остаются на диске. HistoryController обновляется
только после historyPersisted. Новый порядок ACK не меняет прежний FIFO;
отказ головной записи ставит её на паузу и выпускает следующую durable задачу.

Независимые16 новых сценариев: RED `9a2bfb4` — 14 failed/2 controls обе ОС.
Общие14 файлов: Windows249 passed/2 skipped, Linux246 passed/5 skipped.
После общего прогона тестировщик усилил полный assert порядка трёх
терминальных сценариев; эти три отдельно прошли обе ОС на тех же source.
Это составное доказательство, не непрерывный full финальных test bytes.
Две найденные проверками регрессии (FIFO и остановка после head save failure)
исправлены root. Native skips явно перечислены в evidence, не скрывают
проверки persistence. Общий A8 и установленная версия этим не проверены.

Evidence: `tests/.pytest_cache/queue-{independent-report,source-final-manifest}.json`
в `mda-queue-storage` и primary; SHA manifest
`d4f8af82a9d90e5da47ef71a5c7853fdfafe9f83e7205af3c9550e17c53144af`.
Десять тестовых файлов перенесены побайтово, conftest объединяет независимый
тестировщик с прежними baseline options. Свои TEMP/process/container — 0.

## Снимки настроек и ограниченный выбор дорожек — 21.10.2026

Локальный checkpoint `491c67b` в `task/state-architecture`; исходная
ревизия `a730ae2`. На момент самостоятельной проверки код ещё не переносился в main;
общая интеграция закрыта22.10 (отчёт выше). Закрыты только
самостоятельные договоры ниже; подключение SettingsPersistence в Application,
общий drain и синхронный cookie file I/O остаются A7/A8 в OPEN.

- SettingsSnapshot захватывает immutable JSON/путь в GUI. Один
  SettingsPersistence выполняет атомарную запись вне GUI, с одним active и
  одним latest pending; ACK означает фактическую публикацию. standalone
  AppSettings.save совместим, параллельные записи одного PID используют
  разные temp-файлы. Модель не принимает второго владельца или чужой snapshot.
- Runtime callers используют request_save; заметка выпуска при подключённом
  owner открывается после durable ACK, прежний отказ не откатывает новое
  намерение. Final snapshot и physical drained проверены отдельно от общего
  завершения приложения; failed write не объявляется saved.
- LatestJob один в services с прежним UI re-export. Looker использует один
  active/один latest, отбрасывает старые ответы, закрывает приём при shutdown;
  удержанный probe не накапливает QRunnable/QObject. Отмена настоящего FFprobe
  подтверждена завершением и reap дочернего PID на обеих ОС.

Независимый пакет: 27 новых случаев, все GREEN обеих ОС. RED на `a730ae2`:
24 failed/3 controls обеих ОС; пять отказов воспроизводят прежнее поведение,
19 — отсутствие нового API. Общие20 файлов: Windows420 passed/4 skipped,
Linux397 passed/27 skipped. Новые27 не имеют skip. Ruff/mypy121/diff GREEN;
11 source и четыре тестовых файла сверены SHA. Native player-host Windows
не запускался, Steam Deck/Wayland UI этим не проверялись.
Evidence: `tests/.pytest_cache/settings-{test-report,final-source-manifest,
permanent-tests-manifest,red-mapping,test-commands}.json` в рабочей копии.
Собственные процессы/TEMP/контейнеры убраны; baseline и проверенный FFprobe
оставлены в ignored evidence. Общий full архитектуры — после A7/A8.

## Состояния комнат, startup и история — 21.10.2026

Проверенный локальный checkpoint `9a2bfb4` ветки `task/state-architecture`, база
`d63e961`. Код и независимые tests собраны в
`.claude/worktrees/mda-state-architecture`; общая интеграция с main проверена22.10 (отчёт выше).
Срезы проверялись вместе с соответствующими смежными модулями, один и тот
же свежий результат после побайтового переноса не запускался заново.

### A4/A5 — членство клиента и серверный lease

RoomClient имеет одну typed модель намерения, поколения транспорта и
барьер LEAVE/CANCEL→обычный PING/PONG. Поздние события прежнего членства
не создают ресурсы; autoROOM после resume не вызывает повторный JOIN.
Сервер завершает логическую транзакцию до await; единый writer проверяет
peer/epoch/room/socket перед send. WELCOME+ROOM резервируются одной batch,
HTTP-публикация повторно проверяет room/item/reservation после I/O/SHA.
Wire-протокол22 сохранён. Пустая рассылка не кодирует кадр.

Независимые `tests/integration/test_membership_architecture.py`:
25 сценариев; immutable RED `d63e961` —20 fail/5 положительных контролей
на обеих ОС. Общий клиент/room/cowatch/upload/sync — Windows748 pass/22 skip,
Linux746/24; весь сервер Windows485/4, Linux488/1. Held writer/cleanup,
A→leave→A, resume→C/READY, stale transport, READY reentrancy, HTTP I/O и
ротация токена проверены настоящими Qt/WebSocket/HTTP. Production diff
hash `3838b446d2c7e48f58e6f8e135e5e8b98b915160`. Evidence сначала в
`mda-membership-architecture/.pytest_cache/membership-evidence.json` и
`membership-*.log`; permanent tests перенесены в общий checkpoint.

### A6 — отмена startup/components/Decky и владение процессами

Lifecycle установлен до первой фоновой работы. Startup/optional updates
используют existing LatestJob; отмена проходит lookup/download/unpack/
validation. Частично опубликованный набор компонентов откатывается как
целая операция. Decky не начинает reinstall после закрытия; отмена сокета
не превращается в reconnect. Plugin recovery принадлежит плагину,
разделяется RPC-awaiters и отменяется на unload без остановки службы.
Owned tool runner после остановки обязательно reap прямого child до
освобождения lease; сохранённая трасса не оставляет zombie.

`tests/unit/test_startup_component_ownership.py`:36 независимых сценариев.
RED `d63e961`: Windows31 fail/5 контролей, Linux32/4. Общие20 файлов:
Windows200 pass/19 skip; Linux213/6,342.98с. Реальные child/grandchild,
строгое исчезновение PID, отмена/дедлайн, Qt reentrancy и совместный quit
optional component + Decky проверены. Служба/профиль пользователя не
затрагивались. Evidence `tests/.pytest_cache/startup-*` в общей копии.
Общий неблокирующий app drain A8 этим не закрыт.

### История — согласованный снимок и I/O вне GUI

Страница/итоги/платформы читаются одной SQL-транзакцией; stat и SQL идут
в LatestJob с immutable criteria и поколением, свойства читают кеш.
Удаление/очистка принимаются по одной без pending/destructive latest-wins;
успех — только после ACK. Старый read не возвращает удалённые строки.
QML выключает повторные действия до результата.

`tests/unit/test_history_async_ownership.py`:12 независимых сценариев,
RED `d63e961`11 fail/1 контроль обе ОС; общий пакет6 файлов —158 pass на
каждой ОС. Проверены реальный WAL concurrent commit (раньше rows1/count2),
Qt heartbeat при SQL/stat, burst фильтров, ACK/ошибка/quit и отсутствие
SQL при20 чтениях свойств. Evidence `tests/.pytest_cache/history-*`.
Очередь, runtime settings и физический app drain остаются в OPEN.

## Wayland — корректный тип shortcut для D-Bus — 21.10.2026

В том же локальном checkpoint исправлена конструкция tuple→list для
каждого STRUCT BindShortcuts. Новое наблюдение1.30.2.128 из журнала20.10:
`SignatureBodyMismatchError`. SSH-чтение подтвердило сигнатуру реального
Plasma portal `a(sa{sv})` и требование list в установленном dbus-next.

Независимый `tests/unit/test_wayland_shortcuts_marshalling.py` использует
настоящий `Message._marshall`: Linux RED на `d63e961` с тем же исключением,
GREEN вместе с прежними portal tests11 pass. Windows9 pass/2 skip
(dbus-next недоступен; пропуск не доказывает Linux-путь). Source SHA256
`4464fbd828e5887d92e9b4fb113af50f2f2237c8815a81c42cea9265aee66926`.
Permission dialog/реальное назначение сочетаний этим не проверены и
перенесены в DEVICE_CHECKS. Evidence `tests/.pytest_cache/wayland-*`.

## Выбор языка звука в загрузках — 20.10.2026

База `680b8114`, ветка `fix/download-audio-language`; реализация и
независимый тест — `b5e0874`. Установщик **1.31.0.130**
собран локально, **не опубликован**; сервер/remote не менялись.

- Поле «Язык звука» показывает реальные языки, русский выбирается при
  наличии; поддержаны видео, аудио и отдельные дорожки. При смене языка
  сохраняется выбранное разрешение, если оно есть у другой дорожки.
- Общий `FormatSelector` учитывает язык отдельного и совмещённого файла;
  повтор и восстановление сохраняют выбор, дедупликация различает языки.
  Пропавший язык/пустой ID не превращаются в произвольный `best`.
- В режиме отдельных дорожек устранён обход фильтра: совмещённое видео
  выбранного языка не дополняется звуком другого. Если отдельного аудио
  этого языка нет, прежний явный warning сообщает сохранение только видео.
- Живой запрос метаданных именно ролика из журнала подтвердил причину:
  прежние `270+140-0` дают en-US, выбранные `270+140-1` — ru. Видео ради
  проверки не скачивалось. Settings16 и протокол22 не менялись.

Независимый `tests/unit/test_download_audio_language.py`: **30 случаев**,
RED на неизменном `680b8114` — **26 failed/4 положительных контроля**;
GREEN30/30 на Windows/Linux, в том числе реальный скрытый QML→очередь→
worker CLI, unavailable/no-ID, mixed, отдельные дорожки и stale metadata.
Общий модуль229: Windows227 passed/2 skipped, Linux224/5. После последней
правки отдельных дорожек затронутый пакет145: Windows143/2, Linux137/8.

Полные клиентские команды: `scripts/test.ps1 -PythonExecutable <main-venv>
-SkipServer` и `scripts/test_linux.ps1` без аргументов. Windows:
**4376 passed/298 skipped/3 failed**, Linux: **4414/204/1**. Это не
непрерывный зелёный прогон: catalog-fail устранён в заметке и проверен
8/8 на обеих ОС; два Windows-отказа глав вызваны старым FFmpeg из PATH
(сдвиг20 мс), тогда как комплектный9.0.2 + конечные заметки дали
**43 passed/2 skipped** общим пакетом45. Native inputs изменились при
подготовке изолированной сборки; этот предел явно учтён, flakiness не
заявляется. Остаточных отказов проверенного пакета нет.
Ruff, mypy120 файлов, соглашения3071 и карта107 модулей прошли.

`scripts/build.ps1 -SkipTests -KeepComponents`, без `-Publish`: новый
установщик130, запуск offscreen9 с и передача вторым запуском прошли.
Повторная сборка нужна только для уточнённой заметки, код выбора языка
в предварительной129 тот же. Runner TEMP/контейнеры/процессы убраны;
временный диск сборки и ссылка на venv сняты. Проверка владельцем
установленного пакета не заменяется модульным результатом.

## Физическое завершение фрагментных writers — 20.10.2026

Архитектурный этап2, A3; база `d63e961`. Исходники разработчика и
независимые tests перенесены в `task/state-architecture`, локальный
checkpoint `a82c0b7`. Общая интеграция с main проверена22.10
(отчёт выше).

Scheduler сообщает завершение после выхода всех fragment threads,
включая cancel/error/fsync. LocalCopy держит lease partial до этого
барьера; два разных pools одного процесса не открывают один partial
параллельно. Discard и trim не удаляют файлы живого writer; GUI только
запрашивает остановку, join выполняется у владельца FetchTask.

Независимые14 сценариев `test_fragment_quiescence.py`: обратный ход
`d63e961` —13 RED/1 положительный контроль на Windows/Linux; GREEN14/14.
Общий пакет195: Windows194 passed/1 skipped, Linux191/4, без отказов.
Покрыты cancel/discard/shutdown, held fsync/close, retry двух pools,
queued cancel, trim, partial thread-start failure и неожиданное
исключение child. Строгое сравнение всех PAYLOAD-байтов идёт через
настоящий loopback HTTP gateway: `LocalCopy.path` является URL, а не
именем локального файла. Исправление этого test-контракта не затронуло
более ранний RED по факту двух одновременно живых writers.

Source SHA256: fragmented `2fe9ba943ce2599f560bf5214491951727cd89e129e31e3db90209aa94d201e5`,
local_copy `f19b7a7492f462a4fe0fb3c62200b22068653a947435fbba16175ceacb86fa3d`.
Ruff/mypy2 прошли. Runner TEMP/контейнеры/процессы убраны.
Это процессный барьер; передача между двумя процессами/режимами и
восстановление установленного Deck остаются отдельными вопросами.

## Владение попытками очереди и конвертера — 20.10.2026

Архитектурный этап1, A1+A2; база `d63e961`, ветка
`task/state-architecture`. Реализация и независимые тесты — локальный
checkpoint `a82c0b7`. Общая интеграция с main проверена22.10 (отчёт выше).

- Очередь хранит физический слот до terminal после освобождения файлов,
  даже если карточка удалена. Повтор одного ID не запускается параллельно.
  Допустимые переходы явны; события и wake callbacks относятся к попытке.
- Работник получает глубокий снимок задачи; видимую модель меняет GUI.
  Приёмники Qt не держат сильную обратную ссылку на родителя/работника.
- Конвертер публикует terminal после cleanup своего уникального partial;
  поздние сигналы не затрагивают повтор. Reentrant cancel/shutdown/select
  видят уже зарезервированное актуальное состояние.

Независимые `tests/unit/test_execution_ownership.py`: **33 сценария**;
обратный ход `--execution-baseline-revision=d63e961` на Windows/Linux —
**31 RED и 2 положительных контроля**. Общий пакет очереди/конвертера,
SQLite и сна — **163 уникальных сценария**: Windows **159 passed/4 skipped**,
Linux **157 passed/6 skipped**, оставшихся отказов нет. Это составной
результат: успешные неизменённые случаи использованы повторно, адресно
перепроверены адаптированные fixtures. Команды — платформенные
`scripts/test.ps1 -OnlyPytest` и `scripts/test_linux.ps1 -PytestArgs`.
Точное соответствие diff, SHA и прогонов сохранено в ignored evidence
`tests/.pytest_cache/execution-test-report.json` и
`execution-source-final-manifest.json` этой рабочей копии.

При Linux GREEN обнаружен и исправлен нативный SIGSEGV от сильного цикла
в новом Qt relay. Диагностика отдельно подтвердила причину; постоянные
тесты не содержат принудительного GC или ожидания, скрывающего дефект.
Ruff/mypy четырёх исходников и Ruff пяти тестовых файлов прошли.
Физические задержки сети/устройства и общий app shutdown здесь не
объявляются проверенными: это следующие этапы и DEVICE_CHECKS.

## Гонки psutil в тестах завершения процессов — 20.10.2026

Коммит: `2850416` — `Treat a process that vanished between psutil calls as stopped`;
база `408274f`. Только тесты, независимый тестировщик. Последний пункт
раздела 12 удалён из OPEN; разделы 6 и 12 пусты.

- `test_download_module_resilience.py::test_tool_cancel_cleans_descendant_after_leader_has_exited`:
  `NoSuchProcess` между `is_running()` и `status()` считается завершением
  потомка. Живой не-зомби по-прежнему роняет тест, `AccessDenied` не
  скрыт.
- `test_infrastructure_resilience.py::_stop_owned`: `terminate()` и
  `kill()` подаются тому же объекту, у которого сверено рождение.
  Исчезнувший процесс не останавливается повторно, прочие ошибки доходят
  до вызывающего.
- Тот же шаблон в остальных `tests/`, `checks/`, `scripts/` проверен:
  других случаев нет.

RED на `408274f` подменой psutil по договору `NoSuchProcess`, вне git
(`tests/.pytest_cache/psutil-race-evidence-20261020/`):
- потомок — 2 failed из 2 на Windows и Linux;
- профиль — ERROR в teardown;
- повторы без подмены на Windows — 3 из 10 запусков с отказом.

GREEN:
- с подменой проходят; отрицательные контроли (`descendant_alive`,
  `*_denied`) падают как должны;
- повторы: Windows 40/40 и 10/10, Linux 30/30;
- оба файла: Windows 64 passed/12 skipped, Linux 54 passed/22 skipped.

Общий полный прогон вместе с пакетом владельцев файлов состояния:
**Windows: Ruff, mypy, соглашения и карта кода прошли, pytest 4376 passed/271 skipped/0 failed; Linux 4413 passed/176 skipped/0 failed** (логи — `tests/.pytest_cache/final-evidence-20261020/`).

## Владельцы файлов состояния на `utils/state_file` — 20.10.2026

Коммит: `6002b8c` — `Keep settings, trusted keys and fragment maps through sharing races`;
база `1291d19`, ветка `fix/state-file-owners`. Исходники правил основной
агент, тесты писал независимый тестировщик. Пункт «Остальные файлы
состояния заменяются без `utils/state_file`» удалён из OPEN, раздел 6
пуст.

**Переведены** три места, где временный отказ совместного доступа Windows
портил данные человека:
- **`config/settings.py`.** При любом `OSError` чтения `load()`
  переименовывал `settings.json` в `.broken.json` и писал умолчания.
  Отказ замены терял запись.
- **`services/vps_install.py`.** Отказ чтения доверенных SSH-ключей давал
  `InstallError` «повреждён или недоступен», отказ замены — `InstallError`.
- **`watch/fragmented.py`.** Отказ чтения карты фрагментов удалял карту и
  скачанную часть копии комнаты, отказ замены ронял загрузку.
  `saved_fragments()` тоже читает через помощника.

**Остались со своей причиной** (разбор в истории OPEN):
- `crash_reports` — журнал открыт faulthandler'ом другого процесса;
- публикация данных `fragmented` — свой повтор на условии замка;
- `app_update`, `component_update` — большие и исполняемые файлы;
- `diagnostic_export` — транзакция с копиями;
- `player_proxy` — проба освобождения файла;
- Linux-only модули.

**Правка помощника.** `_posix_rename` открывает источник с
`FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT`, как Rust:
каталог переименовывается, ссылка переименовывается сама, без своей
цели, как у `os.replace`.

**Тесты.** Новый `tests/unit/test_state_file_owners.py` (28 случаев) и
опция `--state-owners-baseline-revision`. В `tests/unit/sharing_holds.py`
— удержание `rename_in_progress`. В `test_state_file.py` — каталог и
ссылка. `test_errors_and_settings` и `test_vps_install` подменяют теперь и
`state_file.replace`: на Windows замена идёт мимо `Path.replace`.

**RED на `1291d19`, 11 сценариев** при удержаниях: замена, переименование,
чужой `open()`.
- settings: умолчания (0, '') вместо (777, 'firefox'), файл уехал в
  `.broken`; запись потеряна с WinError 5.
- vps: `InstallError` при чтении и записи.
- fragmented: `PermissionError` в конструкторе, сброшенная карта
  `set()` вместо `{0, 1}` с удалением скачанного, `DownloadError` при
  записи, `saved_fragments()` → `False`.
- Постоянные отказы (каталог, ACL, «только чтение») дают прежнее честное
  поведение сразу — на обеих ревизиях.

**На первом варианте** тестировщик нашёл регрессию: каталог на месте
`settings.json` больше не отодвигался в `.broken`. Новые проверки
каталога и ссылки красные на прежнем помощнике. Мутант без
`OPEN_REPARSE_POINT` переносил настоящий каталог вместо ссылки.

**GREEN на `0eed7a5`:** **Windows 411 passed/6 skipped, Linux 357
passed/28 skipped, 0 failed** по пакету и смежным.
- Linux: замена — ровно один `os.replace`, путь не изменился.
- Полный прогон, общий с гонками psutil: **Windows: Ruff, mypy, соглашения и карта кода прошли, pytest 4376 passed/271 skipped/0 failed; Linux 4413 passed/176 skipped/0 failed** (логи — `tests/.pytest_cache/final-evidence-20261020/`).

**Пределы:**
- без двух живых экземпляров MDA;
- ACL на Linux под root пропущены;
- ссылка на файл на Windows без прав на symlink пропущена (флаг проверен
  соединением каталогов);
- каталог поверх существующего `.broken` не проверялся.
## Seed 43 и сторож против настоящего плеера — 20.10.2026

Коммит: `e3d4677` — `Wait for the room to resume after a seek and refuse real players in Windows tests`;
база `1291d19`. Только тесты, независимый тестировщик. Два пункта
удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P3: тест чередования плеера иногда видит паузу после SEEK (seed 43) | `WatchSession.host_seek` сам ставит плеер на паузу до барьера буферизации комнаты. Тест теперь ждёт её возобновления: кадр комнаты от этого барьера без паузы и ожидания, плеер не на паузе, растёт `play_confirmed_at_mono_ms`. Предел 8 с; если не дождался — отказ с трассой и всеми кадрами PLAYBACK. Ожидание берётся из сценария, а не из `room_running`. Новый вариант `[43-late-resume]` задерживает кадры комнаты после SEEK до применения плюс 0,5 с |
| P3: сторож против настоящего плеера в тестах Windows | `tests/real_player_guard.py` ставится из `tests/conftest.py`, поэтому действует и в дочернем pytest. Audit-события создания процессов разбираются по правилам C runtime и cmd. `--player-host` отдельным аргументом даёт `RealPlayerLaunchRefusedError` до создания процесса; аргументы после флага скрыты. Проглоченный отказ роняет тест autouse-фикстурой |

**RED на `1291d19`:**
- старый тест под `[43-late-resume]` — **10 из 10** отказов на прежней
  проверке `assert not watch._player.paused`;
- без подключения сторожа 5 образцов с заглушкой-исполнимым файлом
  прошли молча («stub started: True»), наблюдатель видел 10 процессов с
  флагом.

**GREEN:**
- Linux Docker: весь файл 5 из 5; 30 запусков по три варианта seed 43 —
  **90 из 90**, комната возобновлялась всегда, дефекта приложения нет.
- Сторож: Windows 27 passed, Linux 32 passed/1 skipped. Упоминание флага
  как текста (`-c`, `--player-host=1`, cmd) отказа не даёт.
- **Полный Windows:** pytest 4348 passed/267 skipped/1 failed/1 error,
  0 срабатываний сторожа. Наблюдатель окон — **0 видимых окон, 0
  процессов плеера** за 924 с, положительный контроль пойман. Отказ и
  ошибка — гонки psutil в коде тестов, новый P3 в OPEN.
- **Полный Linux:** 4400 passed/158 skipped/0 failed.

**Пределы:**
- Сторож не видит `QProcess`, `CreateProcessW` через ctypes и внуков без
  pytest.
- Из cmd разобраны `/c` и `/k`.
- Задержка `late-resume` сделана на клиенте.

## Файлы состояния без гонки Windows — 20.10.2026

Коммит: `183d332` — `Read and replace state files without Windows sharing races`;
база `afb8923`. Исходники правил основной агент, тесты писал независимый
тестировщик. Пункт «Чтение `graphics.json` во время атомарной замены
отказывает на Windows» удалён из OPEN.

**Причина (замер, Windows 11, NTFS):** переименование держит дескриптор с
доступом DELETE, а `open()` Python не разрешает `FILE_SHARE_DELETE`.
- Читатель с обычным `open()` получал `PermissionError` примерно в 10%
  чтений.
- Писатель получал ошибку 5 (`os.replace`) или 32 (POSIX-замена), пока
  читатель держит файл.
- `graphics._read_state` считал отказ пустым состоянием. Лестница
  отрисовки шла наверх и могла снова включить способ, на котором падал
  драйвер. `_write_state` терял запись с `log.debug`.

**Правка:** `utils/state_file.py` (`read_bytes`, `read_text`, `replace`).
- Замена с `FILE_RENAME_FLAG_POSIX_SEMANTICS` (как Rust `std::fs::rename`)
  и откатом на `os.replace` при кодах 1/50/87.
- Чтение с `FILE_SHARE_DELETE`.
- Ошибка 32 повторяется. Ошибка 5 — только если атрибуты пути тоже не
  читаются (файл удаляется) или на откате, где чужой читатель
  неотличим от ACL. Каталог, «только чтение» и ACL на основном пути
  отказывают сразу.
- Предел-предохранитель 2 с, затем последний отказ, как
  `cmd/go/internal/robustio`.
- Отсутствующий файл не повторяется.
- `graphics.py` переведён на помощника.

**Независимые проверки:** `tests/unit/test_state_file.py`,
`tests/unit/sharing_holds.py` (настоящие чужие дескрипторы через ctypes),
сценарии графики в `tests/unit/test_ui_resilience.py`, опция
`--ui-baseline-revision`.

**RED на `afb8923`, детерминированно:**
- чужой `open()` держит файл, поэтому замена отказывает с ошибкой 5 и
  запись теряется: `failures` 1 вместо 2 при попытке, 1 вместо 0 при
  подтверждении;
- во время замены `choose()` вернул `d3d11` вместо закреплённого
  `opengl`;
- бывший нестабильный тест упал в 3 из 10.

**На первом варианте правки тестировщик нашёл два дефекта, оба
исправлены:**
- длина имени для POSIX-замены считалась в символах Python, а не в
  UTF-16: путь с эмодзи давал `ValueError` или мусорные файлы;
- постоянная ошибка 5 повторялась 2 с.

**GREEN:**
- Windows 135 passed/2 skipped, Linux 122 passed/15 skipped по 8 файлам;
- бывший нестабильный тест — **35 из 35** на Windows: его читатель —
  путь чтения приложения, проверка целостности усилена.
- Полный прогон: **Windows pytest 4321 passed/266 skipped/0 failed, Linux
  4372 passed/157 skipped/0 failed**.
- В том же прогоне Windows не прошли соглашения и карта кода: новый
  модуль не был внесён в `PLATFORM_MODULES`, индекс не перегенерирован.
  Исправлено, отдельно — соглашения, карта кода и
  `test_conventions_checker` с `test_state_file` на Windows прошли.

**Пределы:**
- Два экземпляра моделируются потоками одного процесса.
- FAT и сетевые тома — только заглушкой по договору API.
- В Linux-контейнере root, проверки прав пропущены.
- На откате ACL ждёт до 2 с, это задокументировано.
- Остальные владельцы — P3 в OPEN.

## Тесты без окон — 20.10.2026

Коммит: `0090ffc` — `Keep test runs off the desktop and count skipped children`;
база `07d6663`. `scripts/test.ps1` правил основной агент, тесты —
независимый тестировщик. Три пункта удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P2: `test.ps1` принимает первый файл теста за путь к Python | `[CmdletBinding(PositionalBinding = $false)]`: свободные аргументы уходят только pytest. `-PythonExecutable` должен быть `.exe`, иначе код 1 без запуска. Раньше документированный вызов отдал файл теста ассоциации Windows и открыл VS Code |
| P2: тест чередования плеера открывает окно mpv на Windows | `player_host` задаёт mpv `force-window=yes` и `window-minimized=yes`, окно появляется до `SW_HIDE`, поэтому честного скрытого старта нет. Метка `real_player_off_windows` даёт явный skip на Windows; настоящий libmpv гоняет Linux Docker |
| P3: пропуск в дочернем pytest засчитывался как PASSED | Общий `tests/unit/isolated_child.run_isolated_child` читает junit-xml: отказ — FAILED, пропуск — SKIPPED с причиной ребёнка, нет отчёта или ненулевой код — FAILED. Таймаут и прерывание снимают дерево ребёнка. На него переведены четыре теста с дочерним pytest |

Тестировщик нашёл ещё три теста, которые показывали окна в штатном
прогоне, и закрыл их:
- `test_player_lifecycle.py`, 3 теста, запускал настоящий `--player-host`.
  Теперь процесс плеера подменяет фейковый процесс.
- `test_minimized_window.py` показывал свёрнутое Qt-окно с кнопкой на
  панели задач. Теперь родное окно создаётся сразу свёрнутым и невидимым.
- `test_player_window_parking.py` показывал служебное окно стоянки.
  Теперь поток ребёнка работает на своём невидимом рабочем столе
  (`tests/unit/private_desktop.py`).

Обратный ход на `07d6663`:
- (а) 3 failed/3 passed: позиционный файл запускался как интерпретатор,
  не-`.exe` запускался.
- (б) Перехват audit-hook поймал 6 запусков `--player-host`. Плюс 3 в
  `test_player_lifecycle`, 1 показ окна стоянки и 1 свёрнутое Qt-окно на
  отдельном рабочем столе. Само окно на столе человека для доказательства
  не показывалось.
- (в) `test_interleaved_sleep_restart` [7, 23] у родителя PASSED при
  SKIPPED в ребёнке.

GREEN:
- (а) 6 passed, плюс `test_test_runner_environment` 4 passed.
- `test_isolated_child.py` — 7 passed на Windows и Linux.
- Linux Docker с настоящим libmpv: player_debug 4/4, sleep_restart 2/2.
  Итоговый адресный прогон — 53 passed/2 skipped.

**Полный клиентский прогон Windows** из основной копии с `vendor/mpv`:
Ruff, mypy, соглашения и карта кода прошли, **pytest 4309 passed/258
skipped/1 failed**. Наблюдатель окон: **0 видимых окон и 0 процессов
плеера от прогона**. Упал известный P3 «Чтение `graphics.json`…» из OPEN,
отдельно 2 из 3. Наблюдатель проверялся на невидимом контрольном окне.
7 чужих событий — от программ человека.

Пределы:
- Чередование с настоящим плеером на Windows покрывают только Linux
  Docker (Xvfb, не Wayland) и ручной `checks.player_hidden`.
- Путь показа свёрнутого окна через Qt не покрыт.
- Страховка от новых тестов с настоящим плеером — P3 в OPEN.

## Фоновые потоки Qt — 19.10.2026

Коммит: `020aa63` — `Release finished pool tasks and dead foreign thread objects`;
база `e6b2e68`. Исходники правил основной агент, тесты писал независимый
тестировщик. Два пункта удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P2: задачи QThreadPool с `setAutoDelete(False)` живут до разрушения пула | Причина в typesystem PySide 6.9.3: у `QThreadPool.start(QRunnable*)` стоит `<parent index="this" action="add"/>`, и связь снимается, только когда Qt удаляет задачу. Пять задач — `local_copy._FetchTask`, `DownloadWorker`, `ConversionWorker`, `server_load._Ask`, `track_choice._LookTask` — переведены на `setAutoDelete(True)`, ссылку держит владелец. Снятие до старта — `utils/threads.take_queued`: на удалённой задаче отвечает «не снята», снятую освобождает `shiboken6.delete`. Правило `scripts/check_conventions.py` «Задачи пула потоков Qt» запрещает `setAutoDelete(False)` и голый `tryTake` |
| P2: объект чужого потока в `threading` не удаляется (CPython 3.12) | Перенос CPython gh-114423 / PR GH-114424 в `utils/threads.py` для Python < 3.13. Ставится импортом `mediadl` до первого потока, без Qt; признак установки хранится на классе, поэтому `reload` безопасен |

Независимые проверки:
- `tests/unit/test_foreign_thread_cleanup.py` — сценарии 1–5, каждый в
  изолированном дочернем процессе с чтением junit-xml;
- класс `TestPoolTasksBelongToQt` в `tests/unit/test_conventions_checker.py`
  — сценарий 6;
- опция `--foreign-thread-baseline-revision`.

Обратный ход на `e6b2e68`: **Windows 20 failed/2 passed/1 skipped, Linux
22 failed/1 skipped**.
- Пять владельцев оставляли задачи живыми: LocalCopy — 4 задачи и 4
  `FragmentedMedia`, очередь — 3 `DownloadWorker`, конвертер — 2,
  ServerLoad — 4, Looker — 3.
- Круг «загрузка и отмена»: +15 описателей и +108 объектов `threading` за
  круг.
- Новые потоки пула на Windows: +24 `_DummyThread` и +24 описателя на 24
  потока. На Linux 29 из 30 новых потоков получили объект с чужим
  `native_id`.
- На первом варианте правки тестировщик нашёл два дефекта, оба
  исправлены: `reload` модуля убирал объект живого потока, а причиной
  +15 оказались задачи пула, а не `_DummyThread`.

GREEN на замороженных исходниках:
- **Windows** 54 passed/1 skipped по двум файлам, со смежными 42 файлами
  — 779 passed/3 skipped;
- **Linux** — 793 passed/4 skipped.
- Круг «загрузка и отмена»: 0 прироста описателей за круг.
- Полный прогон: **Windows 4261 passed/293 skipped/1 failed**, без libmpv,
  из временной worktree, чтобы не открывать окна mpv; **Linux 4355
  passed/141 skipped/1 failed**.
- Оба отказа существовали до пакета. На Windows — гонка чтения
  `graphics.json`: на чистой базе 4 отказа из 10, с пакетом 3 из 10;
  новый P3 в OPEN. На Linux — пауза после SEEK на seed 43, P3 в OPEN
  с прежних прогонов.

Пределы:
- Потоки libmpv, плеер и `checks.leaks` с плеером на Windows не
  запускались (окно).
- Очередь проверена ранним отказом до сети, конвертер — успешным
  завершением.
- «Отмена после завершения не снимает чужое» детерминированно не
  проверить: адрес удалённой задачи не обязательно получит новая.
- `-Full` leaks — в DEVICE_CHECKS при следующей разрешённой сборке.
- Логи: `tests/.pytest_cache/threads-evidence-20261019/`.

## Тестовая инфраструктура — 19.10.2026

Коммит: `51cb44a` — `Isolate live checks and own Deck check descendants`;
черновик прежней передачи (база `dcd4c5c`) перенесён на `636c819` без
конфликтов и доведён. Исходники `checks/` дорабатывал отдельный агент,
тесты писал независимый тестировщик, `scripts/` правил основной агент.
Шесть пунктов пакета и найденная им гонка тестов DEBUG удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P2: runner Deck оставляет потомков | `deck_check.sh` запускает каждый файл под `scripts/deck_check_session.py`: лидер своей сессии и `PR_SET_CHILD_SUBREAPER`, после pytest TERM 3 с, затем KILL 3 с всем потомкам по сессии и дереву родителей с проверкой времени старта. Отсоединённые через `setsid`/двойной fork тоже. `deck_remote.ps1` доставляет совпадающий supervisor base64 для старой копии Deck; текст убирается из окружения проверяемых процессов |
| P2: checks не изолируют Linux и portable | `checks/sandbox.py` импортируется первым и до MDA направляет HOME/USERPROFILE/APPDATA/LOCALAPPDATA/XDG_*/TEMP/MDA_INSTALL_ROOT в `<TEMP>/mda-check-runs-v1/run-*`; кэш путей сброшен; portable marker и открытая SQLite — отказ |
| P3: уборка временных профилей checks | Аллокация транзакционна: эксклюзивный mkdir, атомарная подпись (tmp+fsync+replace), откат только своего, громкий отказ отката. Уборка после закрытия Qt/SQLite/журналов, подпись удаляется последней, отказ виден в итоге и даёт код ≠0. Следующий запуск убирает только подписанные каталоги мёртвых запусков. Прежние `mediadl-check-*` не трогаются |
| P3: release gate утечек пуст | `checks.leaks` без аргументов: настоящий плеер на `tests/media/mda_room_sample.mp4` (child обязан выйти) и локальная загрузка с медленного loopback-источника с ETag/If-Match и отменой. Несостоявшееся ожидание — отказ. Метрики через psutil на обеих ОС |
| P3: smoke gate без готовности и кода | Нет отметки готового окна — отказ; второй запуск с кодом ≠0 — отказ; нет новой записи активации у первого экземпляра — отказ. Описатель процесса берётся сразу после Start-Process |
| P3: runner Deck отвергает regression | Оба валидатора принимают `tests/{unit,integration,manual,regression}`; абсолютный, внешний и traversal-путь отвергаются |

Независимые проверки — `tests/unit/test_infrastructure_resilience.py`
(42 сценария с параметрами). Обратный ход на `636c819`: **Windows
20 failed/12 passed/10 skipped, Linux 17 failed/3 passed/22 skipped**.
Проходят только ожидаемые контроли: здоровые случаи smoke и отказ
внешних путей. Транзакционная аллокация отдельно красная на черновике
`0cbab2f`: на обеих ОС оставался неподтверждённый `run-*`. На
замороженных исходниках: **Windows 32 passed/10 skipped, Linux 20
passed/22 skipped**. Linux-only: supervisor, TERM и настоящий плеер;
только Windows: PowerShell и smoke на powershell 5.1 и pwsh 7.

Что показали сценарии:
- **Supervisor (Linux).** Потомки, игнорирующие TERM, — в сессии и
  отсоединённый — завершены при коде pytest 0 и 1 и при TERM runner'а:
  код 143, около 4 с. Чужой процесс, чужой `run.*` и профиль целы.
- **Изоляция.** Внешний профиль с sentinel-файлами побайтно не изменился в
  режимах plain, cached, portable-env и portable-marker.
- **Сбой аллокации.** ENOSPC через audit hook не оставляет каталога.
- **Утечки (Linux, 10 кругов).** 11 запусков player-host открыли ролик,
  22 loopback-передачи, `num_fds` стабилен, память 76,2→76,4 МБ.
- **Smoke.** Отдельный C# GUI-exe без окон прошёл шесть случаев: `no-ready`,
  `exit-23`, `handoff-exit-one`, `no-activation` — отказ; `healthy` и
  `fast-healthy` — успех. Мутационный прогон без `$p.Handle` код не
  потерял: строка оставлена как защита, потеря на этой машине не
  воспроизведена.

Полный прогон ветки: **Windows 4235 passed/286 skipped/7 failed,
Linux 4306 passed/157 skipped/7 failed**. Все 7 отказов — гонка в тестах
чередования DEBUG; они так же падают на нетронутом `636c819` в отдельной
worktree. Причина — гонка в самих тестах: `sendDiagnosticNow()`
возвращает зарезервированный id, снимок пишет поток
`mda-diagnostic-snapshot`, а тест читал `outbox.pending()` раньше записи.
Приложение пакеты не теряло и не дублировало.

**Гонка DEBUG (P2) закрыта тем же коммитом.** Тестировщик правил только
`tests/unit/test_interleaved_room_{download,player}_debug.py`:
- `SnapshotLedger` ждёт подтверждения сохранения каждого заказанного снимка
  через `set_save_callback`, не заменяя колбэк приложения. Только после
  этого фиксируется очередь.
- Проверки потери, дублирования и закрытого шлюза усилены.
- Добавлены случаи `-slow-save` с записью на 0,3 с медленнее.
- `run_isolated_child` читает junit-xml, поэтому пропуск child виден
  как SKIPPED.

RED старых тестов, где запись №3 ждёт следующего чтения: **Linux 7 failed
из 7, Windows 5 failed/2 passed** (player без libmpv пропущен) — ровно
отказ «Left contains one more item». Мутанты нового теста без одного из
ожиданий: 14 failed из 14. GREEN: **Windows 9 passed/4 skipped** вместе с
`test_interleaved_sleep_restart.py`; то же и с задержкой. **Linux 11
passed**, sleep_restart 2 passed, повторы зелёные. Остальной полный
прогон не повторялся: исходники и прочие тесты не менялись. Находки
тестировщика — видимое окно mpv на Windows, редкая пауза после SEEK на
seed 43, пропуск child как PASSED — новые пункты OPEN.

Пределы:
- Настоящий плеер на Windows намеренно не запускался: окно и звук на
  рабочем столе владельца. На Windows доказано лишь, что gate падает без
  плеера.
- `-Full` leaks на Windows упадёт по описателям, пока не исправлена P2
  «Каждый новый поток QThreadPool…» в OPEN; пределы не ослаблялись.
- Graceful CTRL_BREAK на Windows и SIGKILL самого supervisor не покрыты.
  Portable проверен в source-раскладке, не в собранном exe.
- Steam Deck и настоящий smoke собранного приложения — в DEVICE_CHECKS.

**Происшествие:** при первом обратном ходе и при пробе разработчика
(19.10, около 13:57 и 13:59–14:01) на Windows на секунды–минуты
запускался настоящий плеер mpv с окном. Перехват запуска в тесте не видел
строковую командную строку Popen. Исправлено: отказ по подстроке и
preflight с отрицательным контролем, дальше `players == {}`.

В TEMP машины сборки остались каталоги прежнего формата `mediadl-check-*`:
на 19.10.2026 их 1178 (6,1 МБ, 12.08–16.10, без ссылок и живых
процессов). Семь из них, из выпусков 1.30.0/1.30.1, автоматическая
политика инструментов запретила удалять агенту. Новый код их не трогает;
владелец удаляет их вручную. Логи — `tests/.pytest_cache/infrastructure-evidence-20261019/`
(`final-{red,green}-*.log`, `full-*-infra.log`); входы обратного хода —
`tests/.pytest_cache/infrastructure-baseline-{636c819,0cbab2f}.tar`
основной копии.

## Обновление и установщики — 19.10.2026

Коммит: `a9d88fe` — `Make updater cancellation and installer ownership explicit`;
база `6075e6e`, 13 исходников перенесены поверх `f227e40`.
Шесть пунктов удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P2: публичный Linux signing key | Exclusive O_NOFOLLOW/0600 с первого байта в 0700 каталоге; существующий ключ проверяет regular file, владельца и private modes. Windows использует штатный ACL |
| P2: updater живёт после quit | Общий отменяемый HttpTransfer охватывает DNS/headers/body и общий deadline всех HTTPS-only redirects. Shutdown отменяет check/download, partial убирается, поздняя установка отсечена |
| P2: Linux uninstall не владеет профилем | Flock того же inode удерживается до конца destructive steps; busy отказывает до удаления. Purge сохраняет пустой lock, тестовый MDA_INSTALL_ROOT не управляет обычной службой |
| P2: Windows timeout принимается за exit | Setup/Uninstall продолжают только после WAIT_OBJECT_0 либо подтверждённо отсутствующего PID; timeout/WAIT_FAILED/access denied отказывают, handle закрывается |
| P2: stale vendor считается готовым | Общий vendor_integrity проверяет pinned identity и extracted SHA, stamp только после проверки архива. Fresh с неизменным latest, KeepComponents и прямой spec не принимают старый/изменённый vendor |
| P3: python без py не найден | Find-Python проверяет launcher перед вызовом и доходит до python fallback; явный путь сохранён |

Независимые33 новых сценария: Windows30passed/3skip, Linux22passed/11skip.
Обратный ход на неизменённой базе: Windows21 expected failures/9 healthy
guards/3skip, Linux17 failures/5 guards/11skip. Проверены настоящий TLS
с задержками DNS/headers/body/drip и отменой, настоящий Qt shutdown,
POSIX права/конкурентное создание ключа, native flock/конкурирующий
владелец, TEMP vendor и реальный PowerShell fallback. Малый Inno stub
с уникальным AppId действительно исполнял Setup и Uninstall: живой PID
дольше30с и access denied(5) давали RED, exit и отсутствующий PID(87)
были controls. Рабочий ключ, vendor и установленная MDA не трогались.

Общий пакет234 разных сценария с адресным обновлением устаревших fixtures:
**Windows220passed/14skip, Linux219passed/15skip**. Тестировщик сохранил
UI HardwareEncoderDetector._run seam; API fakes поддерживают cancel.
TLS fixture использует свой IPv4/certificate, PS5 harness очищает
несовместимый PS7 module path, KeepComponents получает настоящий
PSScriptRoot. Условия проверки безопасности не ослаблялись.

Дополнительная реальная граница: SingleInstance после release оставлял
PID в lock. На новом uninstall purge был RED1/keep-data control1; truncate
под удерживаемым lock сохранил inode и очистил PID — Linux3 affected passed.
SHA helper publisher/vendor объединён после находки conventions.
Финальный main gate31: **Windows30passed/1skip(18.95s),
Linux31passed(50.36s)**: CLI publisher --help и независимая SHA сверка
артефактов, check/download quit, общий shutdown link/settings/update,
interleaved sleep/restart, DEBUG/updater traffic gate и UI component seams.
Точные неизменённые Inno/TLS/vendor результаты использованы повторно.

Main13 source manifest:
`ceb9214277d56fd4e3fa5d7961eed7c41b316335237cbeb5a844357f0f388fb3`.
Ruff/mypy118, PowerShell parser/BOM, соглашения3031 и индекс104/1948 прошли.
Логи/опись: `tests/.pytest_cache/update-test-report.json`,
`update-main-*.log` и `update-worktree-evidence/`.
Свои процессы/TEMP/контейнеры убраны. Полный прогон неизменённых областей
повторно не выполнялся; финальная общая граница остаётся после последнего
пакета инфраструктуры. Установленные пакеты — DEVICE_CHECKS, VPS/remote
и выпуск установщиков здесь не менялись.

## DEBUG-диагностика без блокировки интерфейса — 19.10.2026

Коммит: `f227e40` — `Collect diagnostic snapshots asynchronously and honor transfer ownership`;
база `6075e6e`, перенос трёх исходников поверх `dcd4c5c`.
Два пункта удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P2: tail/JSON/fsync в вызывающем потоке | Один snapshot-worker и один последний ожидающий запрос; sender отдельный. UI различает запрос, сохранение после fsync и доставку. Замена ожидающего снимка сообщает отмену, отзыв согласия прерывает публикацию и очищает очередь вне GUI |
| P2: DEBUG конкурирует с updater | DOWNLOADING обновления удерживает отправку через существующий idle gate. Снимок сохраняется локально; после завершения обновления очередь получает обычный допуск |

Callback сохранения вызывается вне lock ровно один раз. Close ограниченно
ждёт collector одну секунду и отсекает поздние callbacks. Отзыв согласия,
смена назначения и quit инвалидируют владельца POST; его поздний ACK не
меняет UI/очередь. Начало обычной занятости во время POST не отменяет
корректный ACK и не вызывает повторную отправку. Ошибка запуска потока
не оставляет вечный busy; неуспешный purge повторяется обычным pulse.

Независимый baseline: **9 failed**, затем **2 дополнительных RED** для
потерянного результата coalesced manual request и позднего ACK. Реальные
held tail/fsync/POST, Qt heartbeat, revoke/quit, burst, ошибка Thread.start,
смена DEBUG/INFO, обновление и приоритет комнаты/очереди проверены вместе.
Общий пакет 13 файлов с адресным исправлением старых async fixtures:
**Windows134 passed/1 Linux-only skipped, Linux135 passed**. Свежие
прошедшие сценарии повторно не запускались. Отдельный финальный набор
ownership/low-priority: **20 passed на обеих ОС**.

После переноса в main — **37 passed Windows19.05s, Linux55.46s**:
новые15, реальные статусы Watch/save failure, Application signal wiring,
приоритет отправки, два interleaved sleep/restart seed и все9 app.quit
transport cases. Низкоприоритетный ACK/remove договор сохранён; старые
sender doubles получили новый current callback. Логи:
`tests/.pytest_cache/diagnostics-main-green-*.log` и
`tests/.pytest_cache/diagnostics-worktree-evidence/`.
Ruff/mypy118, соглашения3023 и индекс104/1949 прошли.

Свои процессы/контейнеры и TEMP убраны. Пустой
`tests/.pytest_cache/diagnostics-merge` оставлен после запрета автоматической
проверки `blocked by policy`; обход не предпринимался. Установленное
приложение и VPS не менялись; живую доставку после обновления проверять
в DEVICE_CHECKS.

## Decky и локальный API — 19.10.2026

Коммит: `dcd4c5c` — `Bound Decky snapshots and share room status polling`; база `b46c31b`,
семь исходников перенесены поверх `e20753f`. Четыре пункта удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P2: ошибка status уничтожает окно | Общий store сохраняет последний рабочий снимок при отказе; валидная пустая комната закрывает BrowserView. Реальный TS renderer различает эти исходы |
| P2: несколько полных сериализаций очереди | API3 hello минимален; state whitelist/paged с downloads6/servers10/rooms20 и отдельным выбранным сервером. Полный encoded reply+newline ограничен 1 МиБ. У QAM и постоянного host один poller с отсечением поздних epoch/page ответов и cleanup |
| P2: ping/drip обходят срок установки | Monotonic deadline действует внутри каждого recv/send/frame и handshake; token HTTP ограничен 3 с/4096 байт. Собственные соединения закрываются при отказе |
| P3: пустая подпись загрузки QAM | Отрисовываются statusLabel/stageLabel/progress/speedText/etaText из DTO модели; проверена фактическая строка JSX |

Независимый baseline `b46c31b`: **10 failed / 3 healthy controls**.
Каждый пункт воспроизведён реальным поведением старого frontend, Qt IPC,
WebSocket и HTTP. SEND-control уточнён до настоящей TCP backpressure
(малые буферы, EWOULDBLOCK до RPC); его исходный RED сохранён.
Маскирование большого payload на CPU не считается сетевым зависанием.

Общий адресный пакет 12 файлов/91 сценарий со свежими результатами
и адресным закрытием устаревших fixtures: Windows **87 passed / 4 Unix
skipped**, Linux **62 passed / 29 Node/TS skipped**. Тот же main gate
на обеих ОС завершён без отказов; логи `tests/.pytest_cache/decky-main-green-*`.
Реальный TS/JSX исполнялся на Windows: 10 hung ticks не создают второй
запрос; ответ/отказ/пагинация/выбранный сервер/last-good/valid-empty/
unmount проверены вместе, cleanup и unhandled rejections равны нулю.

Поиск всех API callers нашёл `scripts/deck_state.py` со старой версией2;
скрипт и cap согласованы с API3. Дополнительный native Linux roundtrip
скрипта через изолированный Unix QLocalServer: **2 passed**; неизменённый
старый caller получает `unsupported_api`, новый — `ready`. Windows
пропускает эти два Unix-only случая. Экспорт старого caller является
необязательным reverse-control; актуальный caller проверяется всегда.

Ruff/mypy/TypeScript, соглашения3016 и индекс104/1947 прошли. Шесть
основных исходников перенесены 1:1 из проверенного worktree; скрипт
проверен отдельно. Свежий полный UI scope использован для неизменённых
областей, новый полный прогон не выполнялся. Само построение исходных
UI rows большого discovery-списка остаётся O(n); измерений CPU/трафика
установленного Decky эта проверка не даёт.

Evidence: `tests/.pytest_cache/decky-worktree-evidence/` и main логи.
Свои процессы/TEMP/контейнеры убраны. Core и плагин требуют согласованного
обновления; установленный Gaming Mode проверяется в DEVICE_CHECKS.
VPS, установленная MDA, remote и сетевой протокол комнаты не изменялись.

## Интерфейс и фоновые службы — 19.10.2026

Коммит: `e20753f` — `Keep superseded UI work bounded and move maintenance off the GUI`;
база `28d4b07`, перенос 17 исходников поверх `6075e6e` с сохранением
SSH shutdown, media cancellation и записей плейлиста. Пять пунктов
удалены из OPEN после независимой проверки.

| Закрытая задача | Результат |
|---|---|
| P2: очередь устаревших анализов | LatestJob хранит одну активную и одну последнюю работу; edit/clear/новый выбор/quit отменяют metadata, FFprobe и cookie-check, останавливают свой native child и отсекают старый ответ |
| P2: обслуживание в GUI | Folder scan/stat/sort, кеш и hardware checks работают вне GUI; поколения выбора и shutdown защищают поздние ответы. Очистка не удаляет task-каталоги QueueManager и динамически созданные заготовки комнаты |
| P2: публичные права cookies Linux | Данные/каталог 0700, свой cookie-файл 0600 с первого байта, миграция прежних прав; ограниченный 4 МиБ импорт/fsync/atomic replace не меняет исходный файл пользователя |
| P2: перезапись graphics state | Общая RLock-транзакция и атомарный JSON сохраняют оба конкурирующих изменения и прежний файл при отказе записи |
| P3: накопление Qt fonts | Реальные font ID разделяются по SHA256 содержимого и владельцам; новая версия регистрируется до снятия старой, последний владелец освобождает её; touch не создаёт дубль |

Независимые `tests/unit/test_ui_resilience.py`: **27 сценариев**, включая
взаимодействие быстрых замен, отмены native children, held I/O и Qt
heartbeat, параллельные graphics-события, новые задачи во время очистки,
реально разные валидные SFNT-версии/два живых владельца/revert/dispose.
Baseline: Windows **24 RED / 1 control / 2 POSIX skip**, Linux
**26 RED / 1 control**. Исправление: Windows25passed/2skip, Linux27passed.
Общий адресный worktree gate и его исправленные fixtures покрыли 494
разных сценария: Windows491passed/3skip, Linux493passed/1skip.

Один полный main-прогон на каждой ОС прервался в новом native font case:
старый тест оставлял QCoreApplication, pytest-qt не заменяет его на
QGuiApplication. Диагностика подтвердила неверный тип приложения;
font case перенесён в настоящий QGuiApplication child с прежними native
assertions и сохранённым RED. Код продукта для обхода этого не менялся.
Прежние hardware fakes и async folder expectations исправил тестировщик.

Завершён непройденный suffix вместе с 14 отказавшими сценариями;
успешный prefix на том же source использован повторно. После дедупликации
nodeid весь scope покрыт: **Windows 4177 passed / 244 skipped / 0 failed**
(4421 unique), **Linux 4258 passed / 105 skipped / 0 failed** (4363 unique).
Continuation: Windows651passed/7skip,73,18с; Linux988passed/45skip,720,74с.
Первоначальные аварийные full не объявляются успешными. SHA256 manifest
исходников до/после: `a8a4cf992ba61a5419f7412290c49a9fa4a3997ad3ea1c05cee6e9e6d747974f`.

Ruff, mypy118, соглашения3011 и индекс104/1947 прошли. Логи/JSON nodeid
coverage/source manifest: `tests/.pytest_cache/ui-full-*`;
worktree evidence сохранён в `tests/.pytest_cache/ui-worktree-evidence/`.
Свои TEMP, процессы и контейнеры убраны. Установленные приложения,
настоящий Wayland/Decky, VPS и remote не изменялись.

## SSH и управление VPS — 18.10.2026

Коммит: `6075e6e` — `Bound SSH work and cancel VPS operations on shutdown`; база `28d4b07`,
перенос поверх `b46c31b`. Два пункта удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P2: отказ connect оставляет Transport | Созданный SSHClient закрывается при любом неуспешном connect; успешное владение передаётся session. Auth, host-key, connect и позднее появление Transport проверены |
| P2: SFTP не ограничен и переживает quit | Владелец работы отменяет свой канал/клиент вне GUI; subsystem и кадр ответа ограничены сроком, idle отправки продлевается только фактическим продвижением. Quit отменяет installer, поздние сигналы не меняют UI |

Один I/O watchdog владеет отменой и границами ожидания; параллельный
Channel.recv timeout не конкурирует с ним. Частичные send/recv и настоящий
WINDOW_ADJUST учитывают медленную живую передачу до callback 32 КиБ;
продление ограничено реально отправленными байтами. Pipeline ACK имеет
отдельный срок каждого кадра. В GUI нет close/join сетевого транспорта.

Независимый `tests/unit/test_ssh_resilience.py`: 21 native Paramiko/SFTP
сценарий. Итоговый baseline RED: **19 failed / 2 controls passed** на обеих
ОС, включая молчащий subsystem/stat/put, drip ответа, отмену/выход и
живую передачу 98 304 байт через малое окно. Новый код: **21 passed**
Windows/Linux; со свежими business cases покрыты **123** на каждой ОС.

Пересечения в main: новый SSH и прежние VPS, local API/app.quit,
совместные sleep/restart/diagnostics сценарии, восемь файлов:
**Windows 153 passed / 4 Unix-socket skipped**, 48,07 с;
**Linux 157 passed**, 79,55 с. Свежие полные результаты плеера и
сетевого пакета на неизменённых областях использованы повторно;
новый полный прогон не выполнялся. Ruff/mypy, соглашения и индекс прошли.
Source blobs: vps_install `3bf8d3fe7d728fbc842a3c6bef06ce27259bf02c`,
application `a0e9dfc75eb627a56d4775a3f26644fb50d53823`.

Логи: `tests/.pytest_cache/ssh-main-green-*.log` и
`tests/.pytest_cache/ssh-worktree-evidence/`. Своих процессов, TEMP и
контейнеров нет. Работающий VPS, установленный пакет, remote и протокол
не затрагивались; эти проверки используют только собственный SSH peer.

## Числовой IP не ждёт занятый DNS — 18.10.2026

Коммит: `b46c31b` — `Resolve numeric addresses without consuming DNS capacity`;
исходный network blob `e231f4779146adb700c144ed6bc8bca611217a9b` (`2e81739`),
исправленный `9701f2824ceecff28f3545472183014a264537fd`.

Независимые `tests/unit/test_network_dns_capacity.py`: два настоящих
native lookup удерживаются на Event; третий hostname не создаёт третий
lookup, а literal IPv4/IPv6 должен получить адрес без ожидания DNS.
Старый код дал **2 RED**, исправленный прошёл Windows/Linux. Отмена и
истёкший deadline остаются отказом; finally освобождает и дожидается
своих callers/native lookup, затем проверяет возврат capacity.

IP проверяется `ipaddress`, ОС получает `AI_NUMERICHOST|AI_NUMERICSERV`
без общего DNS-slot; family/scope формирует ОС. Для hostname прежний
предел двух lookup сохранён, отмена не освобождает ещё работающую ОС.
Это устраняет подтверждённую зависимость loopback от чужих DNS запросов;
утечка прежних native lookup полным прогоном не доказана.

Общий resolver/thumbnail/health/probe/cache/egress gate:
**Windows 194 passed / 2 POSIX skipped**, 85,55 с;
**Linux 249 passed / 5 platform skipped**, 79,58 с (также player fixtures).
Остальные неизменённые области покрыты свежими полными прогонами плеера;
новый полный прогон для локальной numeric-ветки не выполнялся.
Ruff/mypy, соглашения и индекс прошли; TEMP/процессы/контейнеры убраны.
Сервер и протокол не менялись.

## Плеер: IPC, геометрия и плейлист — 18.10.2026

Коммит: `cb8f04f` — `Recover stalled player IPC and preserve window coordinates`;
база `28d4b07`, перенос в main поверх `2e81739` с проверкой SHA трёх исходников.
Четыре пункта удалены из OPEN.

| Закрытая задача | Результат |
|---|---|
| P2: IPC sockets остаются QObject | Конкретный socket во всех reject/auth/disconnect/stop/resume/death исходах получает abort/deleteLater; старый sender не меняет новое соединение, signal lambdas не удерживают wrapper |
| P2: живой PID без IPC после READY | STATE служит heartbeat даже idle/paused; возраст STATE/прогресса APPLIED ограничен 10 с, исходящий буфер 256 КиБ; отказ использует существующий terminate/kill и максимум три restart с восстановлением; suspend не считается отказом |
| P2: Linux geometry смешивает DPR | Один владелец экранных единиц: native Windows physical, Linux QWindow logical; default/move/fullscreen/restore и несколько экранов при DPR1.5/2 проверены, render DPR сохранён |
| P3: сортировка теряет повторный файл | Стабильно сортируются записи, сохраняются оба UUID и current_id одинакового source |

Независимый `tests/unit/test_player_resilience.py`: **14 сценариев**.
RED `28d4b07`: **11 failed / 3 controls passed**; два уточнённых
сценария дополнительно дали RED по реальным socket/ACK-дефектам.
Общий сценарий совмещает настоящий IPC, command flood, restart, stale
callbacks, паузу и изменение плейлиста; каждый закрытый пункт покрыт.
Адресный worktree gate 23 файлов: **Windows 365 passed / 10 Linux skips**
(после адресной адаптации 6 старых doubles), **Linux 373 passed / 2 Win skips**.

Один полный main gate: **Windows 4110 passed / 242 skipped / 13 failed /
4 errors**, 635,44 с; **Linux 4197 passed / 105 skipped / 9 failed**,
1143,90 с. Девять общих отказов — старые socket doubles в chapters и
sync ACK; четыре Windows runner errors — fixture ожидала прежний текст
VENV assignment. Независимый владелец адаптировал к настоящему контракту,
используя новый параметр `-PythonExecutable` штатного runner вместо
переписывания его присваивания. Проверки env/git/изоляции сохранены.
PID-marker теперь ожидает полное число, не только появление пустого файла.
Три Windows thumbnail не достигли HTTP из-за занятых DNS slots;
числовой resolver разобран отдельной задачей и коммитом.

Адресное закрытие full-отказов: Windows **90 passed / 2 skipped** до
numeric-fix; затем общий resolver/thumbnail/health/probe/egress gate
**Windows 194 passed / 2 skipped**, 85,55 с,
**Linux 249 passed / 5 skipped**, 79,58 с, включая Linux chapters/ACK.
Остальные успешные full-результаты на неизменённом коде использованы
повторно; второй полный прогон не выполнялся.

Ruff, mypy118, соглашения2970 и индекс104 прошли; BOM runner сохранён.
Параметр `-PythonExecutable` позволяет проверять checkout без junction.
Своих процессов, контейнеров и TEMP нет; подтверждённый orphan удалён
штатным runner с `--version`, без повторного запуска тестов.
Logs: `tests/.pytest_cache/player-*.log`. Установленный пакет и настоящий
Wayland/Steam Deck не проверялись: отдельная строка DEVICE_CHECKS.

## Медиасеть, кеш и владение HTTP — 18.10.2026

Коммит: `2e81739` — `Bound media requests and preserve shared cache ownership`; база `28d4b07`.
Шесть задач модуля удалены из OPEN после общей независимой проверки.

| Закрытая задача | Исправление и доказательство |
|---|---|
| P2: брошенные Range занимают reader-квоту | Новый запрос при полной квоте отзывает старейший ожидающий reader с закрытой входящей половиной TCP; 3×40 FIN после headers не дают 503 следующему; slow/paused/half-close сохраняют точные байты |
| P2: URL склеивает разные источники | Сохранены origin, нестандартный порт, произвольные path/query/userinfo; aliases только известных сервисов; старый неоднозначный cache mark не переиспользуется, восстановленная очередь пересчитывает ключ |
| P2: один LocalCopy снимает защиту другого | Отдельные идемпотентные leases UI/worker/handoff; release/cancel/смена одного владельца не разрешает trim папки второго |
| P2: loopback close оставляет принятые сокеты | Остановка запрещает admission, прерывает все свои accepted transports; stalled writer освобождает handler, файл и сокет |
| P2: Qt upload JSON накапливается до finished | Общая граница 64 КиБ/30 с для четырёх endpoints; ранний Content-Length и bounded readyRead; медленное тело PATCH не расходует срок ACK; смена trust требует нового TLS, старые SSL callbacks не отравляют текущий reply |
| P2: health/probe не имеют общего срока и отмены | HttpTransfer ограничивает DNS/TCP/TLS/headers/body; probe читает ровно Range0–0; remove/replace/shutdown отменяют discovery и начальный probe, stale same-id worker не меняет новую работу |

Независимый `tests/unit/test_media_cache_resilience.py`: **48 сценариев**.
На неизменяемой базе: **36 RED / 12 защитных passed** на Windows/Linux;
включая три TLS-сценария: прежнее соединение принимало новый неверный pin
и два старых callback меняли текущий verdict. Общий сценарий совмещает
discovery, удержанный HTTP и замену LocalCopy.

Первый общий прогон затронутых 30 файлов дал 614 Windows / 632 Linux
успешных проверок; обнаруженный регресс Unicode URL исправлен через
существующий `_request_path`, сохранена классификация TLS-ошибок.
После адаптации старых read/lease doubles: **85 passed Windows**, 60,86 с,
**85 passed Linux**, 35,37 с; прочие успешные результаты использованы повторно.

Полный клиент (`scripts/test.ps1 -SkipServer`, `scripts/test_linux.ps1`):
**Windows 4103 passed / 242 skipped / 10 failed**, 512,77 с;
**Linux 4184 passed / 105 skipped / 8 failed**, 1037,97 с.
Восемь общих отказов — fixture старой identity reply/Ask и handoff setup;
независимый владелец адаптировал их без ослабления assertions.
Два Windows thumbnail-сценария не достигли server.started, отмена ещё
не вызывалась; добавлены захват стека при отказе setup и безусловный
worker.cancel в уборке. Четыре blocked/header cancel/suspend отдельно
прошли за 2,68 с; двухсекундная граница после фактической отмены сохранена.
Общий адресный повтор всех затронутых full-fixtures и новых сценариев:
**Windows 122 passed / 3 POSIX skipped**, 35,13 с;
**Linux 125 passed / 0 skipped**, 52,50 с. Все full-отказы закрыты этим
повтором; второй полный прогон неизменённых случаев не выполнялся.

Ruff, mypy 118 исходников, соглашения 2967 функций и карта прошли.
Штатные runners убрали свои TEMP, процессы и контейнеры; маленькие
gitignored evidence logs сохранены в `tests/.pytest_cache/media-*.log`.
FIN не различает disconnect и half-close: отзыв при полной квоте —
политика актуальности с явным обрывом ответа, без ложного EOF.
Kernel TCP FIN_WAIT с fd=-1 не считается принадлежащим приложению сокетом.
Устройства и установленный пакет не проверялись; VPS и протокол не менялись.

## История и сохранение очереди — 18.10.2026

Коммит: `28d4b07` — `Repair history search and preserve queue metadata`; база `56b0e4f`.
Три пункта модуля БД удалены из OPEN после независимой проверки.

| Закрытая задача | Результат и проверка |
|---|---|
| P2: миграция не индексирует прежнюю историю | Миграция 003 разово делает rebuild для новых и уже обновлённых БД v2; повторное открытие не повторяет работу; при отказе версия и история сохранены; без FTS работает LIKE |
| P2: поиск собирает все ID и превышает лимит SQL | MATCH в подзапросе одного SELECT с фильтрами, сортировкой и страницей; 160 совпадений при лимите bind-параметров 32 дают верные LIMIT/OFFSET без materialize списка ID в Python |
| P3: очередь теряет полученные сведения | UPSERT обновляет media_json; title/duration/preview/разрешение сохраняются после shutdown/reopen, старый title читается; истёкшие formats/audio_formats не переиспользуются, анализ обновляется один раз перед скачиванием |

Независимый `tests/unit/test_database_resilience.py`: **11 сценариев**;
RED на `56b0e4f` — **10 failed / 1 контрольный passed**. Общий сценарий
использует одну SQLite: миграция, фоновая запись истории, поиск, сохранение
очереди и повторное открытие. Проверен откат неудачного rebuild.

Первый GREEN в изолированном worktree: Windows **115 passed**, 24,33 с;
Linux **112 passed / 3 vendor skips**, 19,38 с. Четыре исходника перенесены
побайтово с проверкой SHA, тесты перенёс их независимый владелец, оба
baseline-option сохранены. Общий пакет БД/очередь/download после переноса:
**Windows 147 passed / 2 POSIX-only skipped**, 40,51 с;
**Linux 149 passed / 0 skipped**, 70,19 с. Все три реальные yt-dlp-проверки,
пропущенные без vendor в worktree, выполнены в основном checkout.

Команды: штатные `scripts/test.ps1 -OnlyPytest -PytestArgs @(...)` и
`scripts/test_linux.ps1 -PytestArgs @(...)`; для обратного хода
`--database-baseline-revision=56b0e4f` (host Git). Неизменённые остальные
модули покрыты свежими полными прогонами `e020ac4`; БД и пересечения
перепроверены адресно после переноса. Ruff, mypy 118 исходников, соглашения
и индекс прошли. Временные корни и контейнеры убраны; отдельный worktree
и его junction удалены без удаления основной `.venv`.
Миграция локальная; сетевой протокол и VPS не менялись.

## Загрузка, конвертация и владение процессами — 18.10.2026

Коммит: `e020ac4` — `Make downloads and conversions cancellation-safe` (код, проверки,
карта и запись вместе). Исходная ревизия — `f046d8a`; семь пунктов удалены
из OPEN после независимой пакетной проверки.

| Закрытая задача | Исправление и доказательство |
|---|---|
| P1: конвертер затирает параллельную загрузку | Один publisher с атомарным no-replace; обе задачи получают собственный фактический путь и верное содержимое, поздний чужой файл сохранён |
| P2: отмена FFmpeg блокирует Qt или оставляет процесс | UI только запрашивает отмену; фоновый TERM/KILL/reap снимает TERM-ignoring child и потомков умершего лидера; исключение callback также закрывает pipes, helpers и lease |
| P2: обложка не отменяется/обрезается по лимиту | HTTP transport отменяется до headers и во время тела, общий deadline 30 с, предел 12 МиБ с отказом вместо усечённой обложки; cancel/suspend и slow-drip проверены |
| P2: две дорожки не имеют общего завершения | Обе готовятся до commit, ошибка второй откатывает первую и прежние OVERWRITE-файлы; внешняя замена не удаляется, прежний файл при занятом имени восстанавливается рядом |
| P2: audio-only оставляет видео/пропускает normalize | Настоящие FFmpeg/FFprobe подтверждают отсутствие видеопотока и применение loudnorm, включая original; fast-copy разрешён только проверенному audio-only без нормализации |
| P2: Retry получает папку до окончания cleanup | Terminal после уборки; при удержанной cleanup повтор отклонён, следующее поколение не теряет файлы; keep_partial и параллельная конвертация проверены; shutdown видит уже сохранённый result до terminal |
| P2: stop_tree теряет потомка умершего лидера | Native Windows Job до исполнения и Linux marker/pidfd сохраняют владение после выхода leader; собственный потомок/pipe снимается, посторонний процесс и повторно выданный PID не затронуты |

Независимый `tests/unit/test_download_module_resilience.py`: **34 сценария**
(включая платформенные guards). Исходные 19 Linux-сценариев дали RED на
`f046d8a`; Windows первоначально 18 failed / 2 POSIX-only skipped.
Добавленные deadline, callback и bundle-failure проверки отдельно
подтвердили дефекты на той же неизменяемой базе; safety-контроли могут
проходить и на старом коде. Исторические исходники извлекает
`--download-baseline-revision=f046d8a` в собственный runner TEMP.

После устранения подтверждённых отказов адресный пакет с существующими
filename/pinned HTTP/fragment/queue/process/egress-регрессиями:
**Windows 161 passed / 2 skipped**, 48,70 с;
**Linux 162 passed / 1 skipped**, 33,73 с.
Общий живой сценарий: одна QueueManager/SQLite, задержанная уборка после
Cancel/Finished, ранний Retry, одновременная конвертация в тот же каталог,
затем реальный повтор с проверкой двух результатов и сохранённых partial.

Полный клиент: **Windows 4053 passed / 242 skipped / 1 failed**, 450,25 с;
**Linux 4132 passed / 105 skipped / 1 failed**, 1113,87 с.
Оба отказа — одна старая fixture
`test_cowatch_scenario_early1.py::test_external_copy_times_out_only_before_its_first_progress`:
она подменяла прежнего владельца Popen. Независимый тестировщик перенёс
adapter к native factory, сохранив настоящий Job/ownership и assertions;
адресный повтор: **1 passed Windows**, 1,64 с, **1 passed Linux**, 3,06 с.
Неизменённые успешные результаты полных прогонов повторно не запускались.
Старые fake-процессы и I/O fault-injection приведены к настоящим границам;
qapp заменяет ручной QCoreApplication в исправленном сценарии.

Команды: `scripts/test.ps1 -OnlyPytest -PytestArgs @(...)` и
`scripts/test_linux.ps1 -PytestArgs @(...)`; полные — Windows
`scripts/test.ps1 -SkipServer`, Linux без аргументов.
Ruff, mypy 118 исходников, соглашения и актуальность карты прошли.
Карта отдельно пересоздана/проверена после последней правки импортов;
её промежуточный отказ не требовал повторения pytest.
Установленные приложения, VPS, remote и выпуск не затронуты.
Контейнеры и временные данные принадлежащих runner прогонов убраны.

## Защита источников и состояния клиента комнаты — 18.10.2026

Коммит: `56b0e4f` — `Protect room sources and bound client protocol state` (код,
независимые проверки, карта и эта запись вместе). База — `f046d8a`;
клиентские дефекты воспроизведены на `32580c1` без изменения checkout.
Все пять пунктов удалены из OPEN.

| Закрытая задача | Исправление и независимая проверка |
|---|---|
| P1: DNS/redirect SSRF внешнего источника | PublicEgress проверяет все DNS-ответы и соединяется с числовым публичным IP; private/mixed/transition адреса и redirect в LAN отвергаются. На старом коде запрос достигал тестовой локальной службы |
| P2: зависший WELCOME/PONG и исходящий буфер | Настоящий QWebSocketServer: deadline вызывает один abort/backoff с сохранением намерения комнаты; RTT 3 с согласует часы; переполненный Qt buffer не пополняется |
| P2: чрезмерные числовые поля | Общая граница qint64 и отдельная int32 для discovery; плохой DOWNLOAD_REPORT/queue_move явно отвергается. Старый общий PEERS_STATE занимал 92 333 байта при пределе 65 536, health вызывал Qt OverflowError |
| P2: повреждённые вложенные snapshots | ROOM/SOURCE/PLAYBACK проверяются до мутации; шесть прежних AttributeError заменены атомарным отказом, следующая корректная ревизия принимается |
| P3: пустой SOURCE сохранял playback | Одновременно сбрасываются anchor, назначенный старт и удержание DEBUG; PLAY и запланированный старт после удаления не продолжаются |

`tests/unit/test_client_protocol_resilience.py` и
`tests/unit/test_public_egress_security.py`: **17 + 28 новых сценариев**
прошли на Windows/Linux. Серверная граница —
`server/tests/test_protocol_numeric_resilience.py`. Дополнительно настоящие
поставочные yt-dlp/FFmpeg подтвердили защитные CLI-параметры на обеих ОС:
HTTPS/HLS/DASH принимаются, RTMPE и сетевой FFmpeg fallback отвергаются,
локальная склейка сохранена. Проверены auth, предел соединений, force IPv4,
отмена, два удержанных DNS lookup и третий ожидающий. Нет внешних запросов:
public dial моделируется числовым адаптером, HTTP-службы принадлежат runner.

Полные исходные результаты: Windows client **3965 passed / 240 skipped /
54 failed / 15 errors**, 425,46 с; Linux client **4042 passed / 105 skipped /
54 failed / 15 errors**, 1132,24 с. Все новые 45 сценариев прошли.
Все отказы локализованы в старых Qt-фейках (нет bytesToWrite или возврат
None вместо int) и прежних ожиданиях exact selector / ping 2 с.
Независимый тестировщик исправил только эти тестовые договоры, сохранив
assertions поведения. Общий затронутый набор: **107 passed Windows**,
8,49 с, **107 passed Linux**, 39,78 с. Дополнительных дефектов production
не найдено; прочие неизменённые успешные результаты повторно не запускались.
Осталось одно прежнее предупреждение pytest-qt о QCoreApplication.

Полный сервер: Windows **485 passed / 4 skipped**, Linux **488 passed /
1 skipped**. Ruff всего дерева, mypy, соглашения и карта прошли;
исправлены два замечания Ruff старого серверного тестового helper,
после них его 23 сценария перепроверены. Исторический код egress извлекает
`--egress-baseline-revision=32580c1` в собственный временный корень.
Адресные проверки выполнялись через `scripts/test.ps1 -OnlyPytest
-PytestArgs @(...)` и `scripts/test_linux.ps1 -PytestArgs @(...)`;
полные — через те же runner, Windows без аргументов, Linux client без
аргументов и отдельный server `-c server/pytest.ini server/tests`.
Оставшихся собственных Windows-каталогов и Linux-контейнеров нет.

Протокол **22** сохранён: допустимые сообщения не поменялись, отказ стал
явным для повреждённых данных. Android остаётся на паузе. VPS, remote,
установленные приложения и выпуск не затрагивались. Граница PublicEgress —
штатный медиатракт, не OS sandbox для подменённой сторонней программы.

## Устойчивость сервера комнат — 18.10.2026

Коммит: `f046d8a` — `Harden room server admission and resource lifecycle` (код,
независимые проверки и эта запись одним локальным изменением).
Исходная ревизия — `32580c1`; находки аудита `af34662`/`32580c1`.
Все семь пунктов удалены из OPEN после независимого RED/GREEN пакета.

| Закрытая задача | Исправление и доказательство |
|---|---|
| P1: перебор кодов после исчерпания бюджета | Допуск до lookup; верный и неверный код блокируются, новый socket того же IP не обходит лимит; после окна вход восстанавливается |
| P2: DEBUG читает тело до ограничения | Ранние rate/concurrency gates, idle/total deadlines; медленные тела, cancel и занятый fsync не создают очередь writers; обычный отчёт принимается |
| P2: потеря retry удаления при уступании места | Обязанность удаления заранее передаётся retiring и снимается после завершения; OSError/cancel при yield, remove, удалении очереди и пакета retiring не теряют ID |
| P2: позднее закрытие WS | on_shutdown закрывает приветствованные и pre-HELLO sockets до runner timeout; реальные handlers снимают токены/leases, поздний handshake отвергается |
| P2: nginx identity для healthz | Все proxied API заменяют X-Real-IP; настоящий nginx проверяет два независимых quota и подложный заголовок, прямой режим сохраняет peer IP |
| P2: исходящий буфер медленного WS | Один writer, общий предел pending/transport, bounded close после timeout/reset/overflow; здоровый участник получает команды |
| P3: upload-status повторно захватывает свой lock | Ветка abort под существующим lock; oversized part возвращает 409, освобождает бронь и допускает retry/cancel |

Независимый `server/tests/test_server_module_resilience.py`: **23 RED**
на неизменяемом `32580c1` (22 исходных + поздний batch queue cancellation),
**23 GREEN Linux**, **22 GREEN / 1 nginx skip Windows**. Общий живой
сценарий использует одну комнату, двух участников, slow DEBUG, повреждённую
отправку, PING и завершение; отдельная shutdown-проверка включает pre-HELLO.

Команды через платформенные runner:

- Windows: `scripts/test.ps1 -OnlyPytest -PytestArgs @('-c','server/pytest.ini','server/tests','--tb=short','-q')`.
- Linux: `scripts/test_linux.ps1 -PytestArgs @('-c','server/pytest.ini','server/tests','--tb=short','-q')`.
- Для обратного хода адресного resilience suite: `--server-baseline-revision=32580c1`;
  sources извлекаются в собственный временный корень, checkout не меняется.

Полный серверный Windows: **482 passed / 4 skipped**, 100,83 с;
после последней трёхстрочной правки владения очередью затронутый пакет
и deploy fixture: **34 passed / 1 skipped**, 1,75 с.
Полный Linux: **484 passed / 1 skipped / 1 failed**, 26,80 с;
единственный отказ — старая fixture создавала bash-заглушки без executable
bit. Независимый тестировщик исправил chmod только собственных заглушек:
**12/12 GREEN**, 0,95 с; после последней правки resilience **23/23 GREEN**,
1,49 с. Остальные неизменённые результаты повторно не запускались.

Ruff изменённых серверных исходников прошёл; vermin подтвердил минимум
Python **3.10**. Карта кода пересоздана, индекс desktop не изменился.
Для настоящего proxy-теста в Docker-образ тестов добавлен nginx.
Временные корни Windows, тестовые контейнеры и nginx после проверок убраны.

Сетевая схема/протокол 22 не менялись. Работающий VPS не обновлялся:
проверено поведение исходников и поставочной конфигурации в изоляции,
а не применение настроек на опубликованной машине.

## Группировка задач и пакетная проверка — 18.10.2026

Очередь аудита сгруппирована по 12 владельцам модулей без потери 56 активных
описаний; 11 приостановленных Android-пунктов сохранены отдельно. CLAUDE
и PROJECT_RULES задают один независимый RED/GREEN на связанный пакет,
покрытие каждого закрываемого дефекта и повторное использование свежего
результата на том же коде. Отдельный прогон каждой функции не требуется.
Независимый reviewer проверил согласованность правил; diff и навигационные
ссылки сверены, документация сама по себе не запускала приложения.

## Запуск установленного плагина Decky — 16.10.2026

Коммит: `ce3e50d` — `Fix Decky backend imports in the installed sandbox`
(код, независимые тесты, версии и реестры одним локальным изменением).

Источник — новый отказ владельца и выгрузка
`mda-server-20261016-054649-f3958c.txt`/ZIP. Настоящий Decky загружал
backend 0.8.0.18 через `exec_module` без каталога плагина в `sys.path`.
Соседний helper присутствовал, но ни `bounded_logging`, ни fallback
`mediadl` не находились. Backend теперь загружает собственный файл по
абсолютному пути рядом с `__file__`, без изменения глобального поиска
и без подмены модулем другого плагина. Checkout fallback остаётся только
при отсутствии поставочного файла. Общий исходник ротации один.

Независимый `tests/unit/test_decky_log_storage.py` больше не добавляет
каталог плагина в sys.path. Настоящий ZIP импортируется как в Decky
в Python `-I -S`: проверены чистое окружение, чужой одноимённый модуль,
`_main/status/_unload` и ограничение журналов. На `af34662` по два RED
в Windows/Linux; после исправления GREEN, повторный обратный ход —
снова два RED. Адресные Windows **79 passed / 19 skipped**, Linux
**71 passed / 27 skipped**; готовый ZIP Windows **5 passed**, native
Deck **2 passed**. Независимо сверены установленные main/helper и свежая
запись настоящего Decky о готовом backend без новых ошибок импорта.

Полный клиентский Windows-прогон **3977 passed / 240 skipped**, сервер
**461 passed / 3 skipped**, полный Linux **4054 passed / 105 skipped**;
семь fast живых проверок Windows прошли. Версии патча — Windows 1.30.1,
Linux 0.8.1; протокол 22 и настройки 16 не менялись. На настоящем Gaming
проверены API Decky, создание своей комнаты и воспроизведение BrowserView;
результаты, границы, пакеты и публикация — в `DEVICE_CHECKS.md`.
Статический аудит остановлен по команде владельца; уже найденное сохранено
коммитом `ffb62f6` в открытом реестре, остальные пункты не закрывались.

## Соединения worker докачки — 16.10.2026

Коммит: `47f74b9` — `Reuse range connections and make room catch-up buffer-aware`
(код, независимые тесты и документация одним локальным изменением).

`RangeSession` принадлежит одному из двух существующих worker. Следующий
Range использует проверенное соединение только при совпадении URL, pin,
размера и ETag; простой 30 с, ошибка и reset закрывают его. Новый TLS-сокет
проходит прежнюю проверку до запроса, скрытый reconnect `http.client`
отключён. Неполный ответ не возвращается в reuse, прямой `read_range`
остаётся one-shot. Stop закрывает транспорт даже при молчащих headers,
удержанном теле и `Connection: close`; найденное удержание Windows
makefile устранено через shutdown/detach/закрытие дескриптора.

Независимый `tests/unit/test_range_connection_reuse.py`: четыре red на
`37ce285` (TCP/TLS × задержка установки), **79 passed на Windows и Linux**
вместе с pinned/adversarial/channel проверками (19 новых + 60 смежных).
Проверены identity/idle/reset, неправильные pin/ETag/Range, обрыв без
скрытых повторов, шесть сочетаний отмены TCP/TLS и очистка worker/сокетов.
Стенд 1 МиБ / 16 Range: **16 → 2 соединения**. Искусственная стоимость
установки 40 мс сократила Windows TCP 0,492 → 0,264 с и TLS 0,552 →
0,272 с; на локальном TCP без неё ускорения нет. Условия стенда
и пределы — в `PERFORMANCE.md`; это не обещание скорости Интернета.

## Достоверный запас видео при плавной коррекции — 16.10.2026

Коммит: `47f74b9` — `Reuse range connections and make room catch-up buffer-aware`.

Native и BrowserView передают секунды непрерывного запаса, время и
доступность. Неизвестный/старый/неверный замер отличается от нуля;
пауза, seek, сон и смена источника обесценивают его. Полную копию сообщает
её владелец. Один `AdaptiveSpeed` ограничивает ускорение по запасу и
приходу медиа, учитывая шаг, возраст, RTT, задержку исполнения и плавное
торможение. Slew limit, гистерезис и pitch correction сохранены.
Новой периодической WAN-нагрузки нет.

Протокол **22** добавляет одно событие `BUFFER_NEEDED` на revision/intent:
сервер удерживает свою позицию и использует прежний барьер готовности.
Нехватка ресурса для догоняния не оставляет гостя навсегда отставшим;
просивший точно встаёт на опорную позицию. Ручная пауза отменяет
автозапуск и не теряет свой ACK из-за системной паузы. Старый источник,
полная копия, сон, seek и неподтверждённый первый кадр не создают ложных
барьеров. Версии исходников согласованы: Windows **1.30.0**, Linux
**0.8.0**, настройки 16; номера сборок не увеличивались.

Независимые `test_buffer_aware_sync.py`, `test_buffer_telemetry.py` и
`test_buffer_room_wiring.py`: обратный ход на `e9083b9` даёт четыре
поведенческих red и контрольный pass. Модель 80 × 0,5 с, приход 1,01,
запас 0,10 с, ошибка 0,50 с: исчерпание на **24 → 0 шагах**, без роста
ошибки. Это модель, не измерение остановок на устройстве. Общий сценарий
с настоящими RoomClient/WatchSession/Connection в одном create_app и
общей JSON-очереди проверяет весь барьер, numeric progress, пересекающуюся
ручную паузу, новый PLAY и смену источника перед запоздалым запросом.
PLAYBACK создаёт сам сервер, а не заглушка. Проверены также native/proxy
телеметрия и настоящий JS страницы BrowserView.

Серверные новые и смежные сценарии — **72 passed на каждой ОС**;
`test_runtime_buffer_needed.py` включает 13 новых проверок и обратный
ход на прежнем сервере. Полный сервер — **461 passed, 3 skipped**.
Финальные клиентские адресные проверки независимого тестировщика:
Windows **394 passed**, Linux **389 passed, 5 skipped**; пропущены только
JS-тесты из-за отсутствия Node в Docker, все пять прошли на Windows.
Основной агент перепроверил 13 затронутых файлов — **308 passed**.

Общие клиентские прогоны группы: Windows 3970 passed / 240 skipped,
Linux 4047 passed / 105 skipped, по два отказа. Один ловил подстроку
`_intent` в имени локальной переменной, второй — ещё не согласованную
версию приложения с протоколом 22. Имя и версии исправлены; оба отказа,
финальные исправления барьера и смежные сценарии входят в итоговые
адресные green выше. Повтор всего набора после этих точных правок не
проводился. Ruff, mypy (115 файлов), соглашения (2861 функция), серверный
Python 3.10/vermin, совпадение протоколов, карта и diff-check прошли.
Собственные runner-каталоги, процессы и контейнеры убраны.

Оба пункта закрыты как кодовые задачи и вошли в Windows 1.30.0.126 /
Linux 0.8.0.18. Результаты сборки и проверок готовых пакетов — в
`DEVICE_CHECKS.md`. Клиент 22 несовместим с сервером 21; работающий VPS
не обновлялся. Проверки реального RTT, плавности/звука на Windows и
Wayland/Gaming Mode и работающего VPS также ведутся в `DEVICE_CHECKS.md`.

## Объединение прогресса комнаты и общая сериализация — 16.10.2026

Коммит: `e9083b9` — `Coalesce room download progress and encode broadcasts once`.

Сервер применяет каждый доклад сразу; изменяющиеся числовые поля объединяет
с интервалом 0,5 с. На комнату не более одной задачи и отметки изменений,
без очереди докладов. Смена состояния, готовность нового intent, ошибка,
состав/права и управление не ждут этого интервала. Барьер принимается
параллельно срочной сводке, без ожидания медленного сокета. Срочный кадр
отменяет незавершённую старую числовую отправку; новый снимок строится
из актуальных данных. Последний выход, удаление комнаты и остановка
сервера освобождают задачу. `broadcast` кодирует общий кадр один раз;
адресные ответы сохраняют свои поля. Протокол 21 и форма кадров сохранены.

Независимый `server/tests/test_download_report_coalescing.py`: два red на
`37ce285`, **21 green на Windows и Linux**, включая настоящую комнату с
перемежением докладов/seek/источника/выхода/возврата (seeds 31/97/211),
медленного получателя, барьер, актуальность и очистку. Проверены запуски
из корня и каталога сервера. Linux-образ проверок теперь устанавливает
`server/requirements-dev.txt`: прежде в нём отсутствовал pytest-asyncio.

В контрактном стенде 120 числовых докладов / 10 участников: encode
**1200 → 1**, кадров **1200 → 10**, JSON **3 089 790 → 25 920 байт**.
Это модель всплеска, без WebSocket/TLS и измерения общей скорости MDA.
Полный серверный прогон: 442 passed / 3 skipped и три отказа нового
тестового импорта; тестировщик исправил импорт, все новые сценарии
перепроверены. Финальный адресный прогон основного агента — **28 passed**
(21 новых и 7 смежных). Смежный end-to-end — **142 passed**; найденный
при нём отказ корректирующего ответа на неверный state исправлен в коде.
Ruff, Python 3.10/vermin, карта кода и `git diff --check` прошли.
Работающий VPS не обновлялся; проверка его версии — в `DEVICE_CHECKS.md`.

## Ресурсы, читаемый экспорт и завершение локального API — 15.10.2026

Коммит исходников: `e7cb14d`.

Закрыты два оставшихся пункта отзыва владельца 15.10 и гонка, найденная
общим прогоном. Код входит в Windows 1.29.0 / Linux 0.7.0; протокол 21 и
настройки 16 сохранены.

- `ProcessSampler` читает только своё дерево процессов (до 64 PID): CPU,
  RSS, потоки, дескрипторы/handles и I/O. `ResourceMonitor` делает это одним
  фоновым worker раз в 30 с при DEBUG; INFO прекращает сбор, close
  отбрасывает запоздалый результат. PID проверяется до/после чтения;
  повторный PID, сон, пропавший или недоступный процесс не дают ложных
  дельт. Аргументы команд, окружение и данные чужих приложений не читаются.
  Метрики входят в прежнюю очередь снимков без дополнительных запросов.
- Выгрузка VPS создаёт читаемый TXT: обзор ошибок/ресурсов, версии,
  время и оглавление, обычные многострочные журналы/стеки. Соседний ZIP
  содержит полные очищенные JSON, индекс и server.log; повторы сокращаются
  только в обзоре/тексте. Старые отчёты читаются; новые снимки содержат
  UTC/session/tz внутри прежнего payload. Исчезнувший, повреждённый или
  чрезмерный report не обрывает остальные; symlink не открывается.
  Оба файла полностью готовятся до публикации, ZIP публикуется первым.
  При отказе возвращается прежняя пара, при отказе отката сохраняются
  backups с явным путём восстановления. Секреты скрываются, лимит 40 МиБ
  действует после очистки.
- `app.quit` больше не полагается на singleShot(0) после write/flush:
  Qt сначала дописывает сокет через disconnectFromServer, и только его
  завершение разрешает выход. Предельный таймер служит отказу, а не
  задержке успешной команды. Это устранило воспроизведённую потерю ответа
  Windows named pipe; проверены повтор команды и раннее закрытие клиента.

Независимый экспорт/header дал 9 red до реализации; ресурсные тесты
поймали неполное дерево и reset во время close. На исправленном коде
общий адресный набор — по 78 passed Windows/Linux. API/pixel — Windows
27 passed / 4 skipped, Linux 31 passed; pixel-тест теперь ждёт Image.Ready
в прежнем deadline, код интерфейса не менялся. Полный Windows после правок:
**3904 passed, 240 skipped**, сервер **427 passed, 3 skipped**. Первый
полный Linux: 3965 passed / 100 skipped и 7 отказов начальной версии;
все семь и смежные сценарии независимо закрыты адресно — **168 уникальных
проверок green**. Повтор целого Linux-набора после точных исправлений
ожиданий не потребовался. Ruff, mypy, соглашения и карта кода прошли.

Настоящая legacy-выгрузка 33,9 МБ: все 402 отчёта сохранены за 11,53 с,
TXT 33,5 МБ / ZIP 2,4 МБ, исходный файл не изменён. По 100 native samples
на Windows и Deck показали около 0,097% и 0,029% одного ядра при шаге
30 с, без роста handles/fd и потоков; это короткий замер сборщика, не
длительная проверка утечек. Подробные условия — в `PERFORMANCE.md`.
Результаты готовых пакетов и публикации — в `DEVICE_CHECKS.md`.

## Конечные журналы и уборка тестовых остатков Deck — 15.10.2026

Коммит исходников: `e7cb14d`.

`BoundedRotatingFileHandler` ограничивает итоговые UTF-8 байты события и
файла, включая стеки и кириллицу. Начало/конец огромной записи сохраняются
с меткой усечения; Windows использует LF, поэтому перевод строки не
обходит квоту. По умолчанию `mda.log` — 5 МиБ × 6 файлов, `player.log` —
1 МиБ × 3; неверные ноль/отрицательные настройки не выключают ротацию,
верх настройки — 20 МиБ / 10 резервных файлов. Общий исходник обработчика
упаковывается и в Decky: одна цепочка 1 МиБ × 5, хвосты прежних timestamp
логов переносятся; stdout и чужие файлы сохраняются.

Вторые запуски сериализуют только свой `launch.log` (64 КиБ × 2) OS-замком.
Активный `mda.log` не дописывается и не переименовывается; отсутствующий
создаётся одной строкой атомарно. Это устранило гонку двух second-launch
процессов у границы файла без блокировок основного DEBUG-журнала.
Для `launch.log` зарезервировано место в диагностическом снимке.
Новые временные диагностические пакеты содержат PID: остатки неживого
writer убираются, живые/неизвестные PID, symlink и посторонние файлы
сохраняются. Квоты очереди 6 МиБ / 60 пакетов и сервера 32 МиБ / 500
отчётов / 14 дней сохранены. `crash.log` — только фатальный стек;
следующий ранний запуск оставляет хвост до 256 КиБ, непрерывной записи в
него нет. Фактические квоты journald устройств/VPS проверены в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md).

Независимые `test_log_storage_bounds.py`, `test_diagnostic_orphan_storage.py`,
`test_decky_log_storage.py` и серверный orphan-тест воспроизводят старый
код: 19 клиентских отказов и серверный отказ. Пойманы и исправлены CRLF,
конкурирующий append и потеря launch tail. После правок Windows 49 passed /
1 skipped, Linux 56 passed; серверный смежный набор Windows 21 passed /
2 skipped, Linux orphan 2 passed / 1 skipped. В общем окружении проверены
ERROR capture, ротация и вытеснение outbox с двумя seed, восемь рестартов
Decky и упаковка единственного logging helper. Ruff и mypy прошли.

Независимый аудит Steam Deck не нашёл экспериментальных system/user units,
autostart или живых тестовых процессов. Удалены только восемь подтверждённых
Qt-кешей тестов 11.10: 134 файла, 1 869 721 байт. Предварительно проверены
абсолютные пути, владельцы, отсутствие ссылок/монтирований и активных
тестов; после — отсутствие каталогов и неизменность рабочей службы,
монтирования и хешей конфигурации. Все собственные worktree и runner roots
тестировщика убраны. Детали устройства — в `DEVICE_CHECKS.md`.

## Копия ролика при передаче режима и выход плеера Linux — 15.10.2026

Коммит исходников: `1cb6ead`, выпуск `v1.28.1.124`.

Источник — отзыв владельца и журналы установленной 1.28.0.123 / Linux
0.6.0.15: переходы Desktop ↔ Gaming заново скачивали готовый ролик,
а выход каждый раз принудительно снимал плеер.

- Защищённый билет передачи содержит имя только готовой текущей копии.
  Старый процесс удерживает её через все шаги закрытия, новый принимает
  каталог под своей меткой запуска до уборки осиротевших копий и использует
  файл без сетевого скачивания. Обычный выход, посторонние и недокачанные
  копии сохраняют прежнюю очистку; путь вне корня билетом не задаётся.
- Причиной зависания оказался `QCoreApplication.quit()`, который на
  настоящем XWayland возвращался без выхода из `app.exec()`, пока IPC ещё
  открыт. Теперь QUIT и отказы запуска/вывода вызывают `exit(0)`, как уже
  работавший обработчик разрыва IPC. Предел родителя **0,5 с не увеличен**.

Независимые `test_mode_handoff_copy.py`: red на старом коде, Windows
6 passed / 1 skipped, Linux 7 passed; проверены создание настоящего билета,
готовый фрагментный ролик, принятие новым запуском без сети, обычный выход,
нет билета, недокачанный файл и недопустимый путь. Проверки выхода
`test_linux_player_graceful_exit.py`: 5 passed на каждой ОС; вместе обе
задачи в одном Linux-процессе — 12 passed. Старые проверки XWayland
сохранены с точным fake API `exit(0)` — смежный Linux-набор 11 passed.
Полный клиентский прогон Windows прошёл после исправления обычного выхода;
сервер 426 passed / 1 skipped. Полный Linux — 3912 passed / 100 skipped и
три отказа старого fake Qt, затем все три и связанные сценарии прошли
адресно. Ruff, mypy, соглашения и карта кода прошли. Проверка готового
AppImage на настоящем Deck записывается в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Исправления по журналам Windows и Steam Deck — 15.10.2026

| Закрытая задача | Результат |
|---|---|
| Комната шла без участника при обрыве связи или передаче сеанса | Сервер ставит идущий ролик на паузу, ждёт того же участника и его окно, затем запускает всех вместе. При истечении льготы продолжает без него; явный выход паузу не создаёт, хозяин может пропустить ожидание. Пауза и состав рассылаются до завершения обработчика даже при его отмене. Протокол кадров не менялся. |
| После принятия своего ролика приходил ложный `queue_item_not_found` | Запоздалый `QUEUE_PROGRESS` для уже убранного из очереди ролика пропускается. Если сервер всё же прислал отказ без подробностей, журнал клиента пишет понятный текст вместо пустой строки. Уведомление уже имело запасной текст; прежняя формулировка об его пустоте не подтвердилась. |
| Докачка уведомляла удалённый Qt-объект | По завершении задачи её слушатели отписываются под замком рассылки; фрагментное медиа продолжает жить для плеера без `Signal source has been deleted`. |
| Глобальные клавиши Plasma Wayland падали при интроспекции портала | Для `GlobalShortcuts` используется точное описание его интерфейса; постороннее свойство `PowerProfileMonitor` с дефисом больше не разбирается `dbus-next`. Физическое нажатие на Steam Deck ещё проверяется в `DEVICE_CHECKS.md`. |
| Отказ запуска службы Decky давал трассу необработанной задачи | `_main` пишет одну строку с причиной и завершает запуск. |
| DEBUG-снимки задерживались до выхода из комнаты | Передача идёт и на паузе/после ролика; при воспроизведении, загрузке и восстановлении связи сохраняется приоритет трафика комнаты. |
| `app.quit` закрывал локальный API до ответа | Выход планируется на следующий оборот Qt после отправки ответа на запрос. |

Независимый тестировщик воспроизвёл 17 отказов из 21 нового серверного
сценария на старом коде, затем ещё два отказа `PEERS_STATE` при отмене
обработчика; на исправленном коде 165 адресных проверок и весь серверный
набор: **426 passed, 1 skipped**. Клиентский обратный ход проверен в
`test_fragmented_playback_adversarial.py`, `test_local_copy.py`,
`test_diagnostics_watch_integration.py`, `test_wayland_hotkeys.py`,
`test_decky_startup.py`, `test_local_api_bridge.py` и
`test_server_switching.py`: на старом коде пять независимых отказов и обе
ошибки удалённого Qt-сигнала, на исправленном 190 passed, 5 skipped в
смежном наборе Windows; Linux Docker для портала, API и Decky — 29 passed.
`scripts/test.ps1` целиком: Ruff, mypy, соглашения и карта кода прошли;
клиент **3822 passed, 238 skipped** (одно прежнее предупреждение pytest-qt
о `QCoreApplication`), сервер **426 passed, 1 skipped**. Работающий VPS и
установленные клиенты остаются прежними; их проверка
после отдельного обновления ведётся в `DEVICE_CHECKS.md`.

## Окно Linux держит формат кадра при ручном растягивании — 15.10.2026

Отзыв владельца 15.10: на Windows окно при растягивании подстраивается под
формат видео, на Steam Deck — нет. Журнал Deck: ролик 4:3, растягивание дало
515×380, 560×434, 778×591, 824×617, вокруг кадра поля. На Windows каждый шаг
подгоняет `WM_SIZING` функцией `player_host.fit_to_aspect`. Окно Linux —
X11-клиент Qt `xcb` под XWayland в сеансе Plasma Wayland (нативный Qt Wayland
не дал прозрачности и сквозных кликов), и растягивание отдавалось KWin
(`startSystemResize`). KWin 6.4.3 пропорции X11-окна не держит:
`X11Window::constrainClientSize` проверяет лишь min/max (исходник сверен). В
протоколе окон Wayland (xdg-shell) подсказки пропорций нет вовсе, поэтому
подгонять должна сама программа при любом пути.

Теперь `LinuxOverlayWindow` с подгонкой (`fit_resize`) растягивает себя сама:
нажатие у края запоминает исходную геометрию, каждое движение с зажатой
кнопкой считает прямоугольник от смещения указателя и подгоняет его тем же
`fit_to_aspect`, что Windows (`wmsz_for_edges` переводит края Qt в коды
`WMSZ_*`). Если подгонка уводит сторону ниже минимума, обе стороны растут в
той же пропорции от закреплённых краёв (4:3 у минимума — 240×180, не
180×135). Жест кончается, когда пришло событие о последнем запрошенном
размере: `geometry()` Qt меняет сразу, а событие X11 приходит позже, и
быстрое отпускание теряло последний шаг. Неизвестный формат — свободное
растягивание, полный экран не растягивается. Ручное изменение, как и
прежде, пишется в `player.log` («Окно передвинуто человеком») и выключает
автоподгонку.

Независимый тестировщик добавил `tests/regression/test_linux_aspect_resize_regression.py`
(34 проверки на настоящих `PlayerHost` и `LinuxOverlayWindow` под Qt xcb в
отдельном процессе: края и углы 4:3 и 16:9, неизвестный формат, полный экран,
минимум для четырёх форматов, пауза дольше сторожа жеста, выключение
автоподгонки, быстрое отпускание, перевод краёв в `WMSZ`) и привёл заглушки
`test_xwayland_player_host.py` и `test_r3_player_time.py` к новому договору.
Red на старом коде — 35 отказов (жест уходил KWin). На первом варианте
правки тестировщик нашёл два дефекта (окно ниже минимума и потеря последнего
шага при быстром отпускании) — оба исправлены. Итог в Docker: 83 passed,
1 skipped по девяти файлам окна; Windows — Ruff, mypy, соглашения, карта
кода и проверки окна прошли. Xvfb без оконного менеджера не заменяет
проверку жестом мыши и тачем на Deck — она в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Окно комнаты Decky: панель Steam не уводит видео, место и размер выбираются — 15.10.2026

Отзыв владельца 15.10 после 1.28.0.123 (Gaming Mode): при открытой панели
быстрого доступа (кнопка «…») видео «уезжает вниз», а положения окна в
плагине не настроить. `roomWindowBounds` считал ширину картинки как 42%
СВОБОДНОЙ ширины и прижимал её к нижнему правому углу: открытая панель
сужала свободную область, картинка уменьшалась (на 854×534 — до 240×135
вместо 359×202), и её верх опускался.

По образцу рабочего плагина decky-pip размер картинки теперь задаёт доля
ширины ЭКРАНА (0,3–0,6, по умолчанию прежние 0,42), а место — одно из восьми
(углы и середины сторон, по умолчанию внизу справа) внутри свободной
области. Панель лишь сдвигает картинку; уменьшается она, сохраняя 16:9,
только если свободная область меньше неё. В QAM в комнате — кнопка «Окно:
<место>», переключающая место по кругу (выпадающий список закрывало бы
окно видео, оно рисуется поверх меню Steam), и ползунок «Размер окна»; в
полноэкранном режиме оба выключены. Выбор хранится в `localStorage` общего
JS-контекста Steam (`mda.roomWindow.layout`) и проверяется при чтении;
без хранилища действует выбор по умолчанию. Без открытых панелей с
раскладкой по умолчанию окно стоит там же и того же размера, что прежде.

Независимый тестировщик добавил `tests/unit/test_decky_room_layout.py`
(16 проверок на настоящих `geometry.ts`, `roomWindow.tsx` и `index.tsx` в
Node VM, экран 854×534) и привёл заглушки двух соседних файлов к новому
договору модуля. На HEAD — 11 отказов из 16, ключевой: с открытой QAM
картинка 240×135 вместо 359×202, `SetBounds` `[294,379,240,135]` вместо
`[175,312,359,202]`; с правкой 16/16. Три намеренные порчи правки (ползунок
сбрасывает место, `setRoomWindow` сбрасывает раскладку, окно не видит
раскладку) ловятся. Основной прогон: 37 проверок Decky на Windows (Node),
`tsc --noEmit` без ошибок. Проверка на Deck — в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## `test.ps1` восстанавливает окружение вызывающего процесса — 14.10.2026

Выпуск 1.28.0.123 выложился, но коммит README в копии открытого репозитория
упал: «Author identity unknown». `test.ps1` возвращал переменные через
`[Environment]::SetEnvironmentVariable($name, $savedEnv[$name])`, а PowerShell
передаёт `$null` в строковый параметр .NET пустой строкой. Прежде
отсутствовавшие `HOME`, `TMPDIR`, `RUFF_CACHE_DIR` и `MYPY_CACHE_DIR`
оставались пустыми, и git в том же процессе (`build.ps1` → `publish_release.py`)
искал `/.gitconfig`. Пришло с изоляцией прогонов `c36d118`. Теперь такие
переменные удаляются (`Remove-Item Env:`), остальные получают прежние
значения. README выпуска обновлён вручную тем же содержимым.

Независимый тестировщик добавил `tests/unit/test_test_runner_environment.py`
(только Windows): дочерний `pwsh` с окружением обычной сессии и автором git
только в `USERPROFILE\.gitconfig` запускает копию текущего `test.ps1` с
крошечным проб-тестом и записывает переменные и `git var GIT_AUTHOR_IDENT`
до и после в одном процессе; проба внутри прогона подтверждает изоляцию
`HOME`/`USERPROFILE`/`TEMP`/кэшей во временном корне. На старом сценарии
2 из 4 отказа (пустые переменные, git — код 128), с правкой 4/4. Основной
прогон: файл 4/4 через `test.ps1 -OnlyPytest`, после него `HOME` и `TMPDIR`
в процессе отсутствуют; Ruff прошёл.

## Decky не запускает systemctl без конца при зависшей службе — 14.10.2026

Источник — статический аудит 13.10. Замер на Steam Deck 14.10 (Desktop,
настоящий `linux/decky/main.py`, изолированные XDG, подменный `systemctl`):
служба «активна», сокета API нет — 198 процессов `systemctl` за 200 с
(3 `start`, 195 `is-active`), первый отказ виден через 90 с, вторая
опрашивающая сторона ждёт 180 с; сокет принимает и молчит — 19 процессов и
20 висящих соединений за 200 с. После отказа следующий опрос сразу начинал
новый 90-секундный цикл. Настоящий `systemctl --user is-active` стоит
≈6,7 мс CPU. Журнал Decky показал, что в Desktop Mode панель не опрашивает
службу, но `_main` при загрузке плагина может получить отказ, пока окно
держит замок.

Теперь после неудачного цикла восстановления плагин запоминает владельца
замка каталога данных (`data_lock_owner()`: номер процесса и признак
`--service`). Пока владелец тот же, `status()`/`call()` после одной быстрой
проверки сокета сразу получают тот же честный отказ без новых процессов;
следующий цикл — после паузы 30 с с удвоением до 300 с (как CrashLoopBackOff
у Kubernetes). Сменился владелец — окно закрылось при переходе в Gaming
Mode или зависшая служба умерла — восстановление начинается сразу, и
передача комнаты не ждёт паузы. Ответ службы сбрасывает счёт. Пауза идёт по
монотонным часам; сон её не сокращает, а смена фактов отменяет.

Независимый тестировщик добавил `tests/regression/test_decky_recovery_regression_r5.py`
(6 проверок: сокета нет, сокет молчит, два опроса внахлёст, смена владельца —
окно закрылось и служба умерла, сброс после ответа). На HEAD 6 из 6 отказов
(«после отказа №1 следующий же вопрос снова начал цикл…»), с правкой 6/6, при
трёх повторах 18/18. Основной прогон: Linux Docker — 56 passed, 4 skipped
(Decky, r2/r3/r5, `test_linux_decky`, `test_decky_room_reservation`);
Windows — Ruff, mypy, соглашения, карта кода, 17 passed, 6 skipped.
Проверка установленного плагина — в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Linux-регрессии снова зелёные и входят в полный Linux-прогон — 14.10.2026

На HEAD в Docker падали 11 Linux-проверок `tests/regression`: на Windows они
пропускаются, а `scripts/test_linux.ps1` по умолчанию гонял только
`tests/unit`. Стенды уже чинили 13.10 (`b29dc44`), и к 14.10 они снова
устарели. Независимый тестировщик назвал причину каждого отказа; дефектов
продукта среди них нет:
- 8 отказов — стенд `_watch()` без поля `fullscreenExitRevision`, которое
  `LocalApiBridge.snapshot()` читает с `3281015`. Служба отвечала
  `AttributeError`. У r2 подменный `systemctl` к тому же не знал `is-active`;
- 3 отказа деинсталлятора под root — дерево в каталоге прогона с правами 0700
  (`c36d118`) недоступно пользователю `nobody`; теперь оно в общем `/tmp`
  контейнера.

Поле добавлено во все пять стендов, `systemctl` отвечает на `is-active` по
договору systemd, заглушки `decky.logger` заменены настоящим
`logging.getLogger`. Чтобы стенды больше не устаревали незаметно,
`scripts/test_linux.ps1` без аргументов теперь идёт по `tests/unit` и
`tests/regression`; правило записано в `PROJECT_RULES.md`. Прогон: 9 файлов
Linux-регрессий Decky, службы и передачи в Docker — 72 passed, 3 skipped.

## Очередь DEBUG-пакетов сохраняет порядок на Linux — 14.10.2026

Полный Linux-прогон 14.10 дал 5 отказов проверок диагностики, 4 из них
стабильно и на `472c68e`; на Windows они проходят. `DiagnosticOutbox`
сортировал `<uuid>.json` по времени изменения, а Linux ставит его по грубому
таймеру ядра: пакеты, записанные подряд, получали одну отметку, и отправка и
вытеснение при переполнении шли в случайном порядке. На Steam Deck отчёты
сна, обрыва сети и ручной кнопки могли уйти не по порядку, а переполнение —
удалить свежий пакет вместо старого.

Теперь `_stamp_after_newest` перед публикацией файла делает его отметку
строго новее самого свежего пакета: шаг от 1 мс удваивается, пока файловая
система не сохранит отметку новее (точность от наносекунд до 2 с у FAT,
предел 4 с). `_trim` и `pending` сортируют по `st_mtime_ns`. Имена `<id>.json`
и порядок «по времени изменения» сохранены — лежащие у людей файлы читаются
как прежде. Если часы впереди очереди, отметка не трогается.

Независимый тестировщик добавил `tests/unit/test_diagnostic_outbox_order.py`
(отметки прежних пакетов в будущем, вытеснение при пределе 3, файловая
система с шагом 2 с, страж против лишнего сдвига). Red на HEAD: в Docker
9 отказов из 47 вместе с пятью файлами диагностики, на Windows — 3. С
правкой 47/47, в Docker трижды подряд. Основной прогон: Ruff, mypy,
соглашения, карта кода, 47 проверок на Windows и 47 в Linux Docker.

## Проверка замка не трогает каталог сессии хоста — 14.10.2026

`test_linux_lock_identity_does_not_change_with_runtime_environment` создавал
второй `SingleInstance` без `XDG_RUNTIME_DIR`; `paths.runtime_dir()` брал
`/run/user/<uid>`, и на Steam Deck проверка выполняла `mkdir`/`chmod 700`
над `/run/user/1000/mda` рядом с настоящим сокетом службы. Код продукта не
менялся. Независимый тестировщик подменил `os.getuid` на номер без каталога
сессии (как `tests/unit/test_linux_platform.py`) и записывает каждый
`os.mkdir`/`os.chmod`: всё должно лежать внутри `tmp_path`, а сама запись
обязана увидеть `tmp_path/runtime/mda`. Добавлена проверка, что каналы двух
запусков различны, а замок один.

Red в Docker на старом тексте: после проверки появился `/run/user/0/mda`.
Исправленный тест каталог не трогает; без подмены uid он падает своим
сообщением о `/run/user/0/mda`. Мутация «замок зависит от
`XDG_RUNTIME_DIR`» по-прежнему ловится. Основной прогон: файл 3/3 в Linux
Docker и 3/3 на Windows, Ruff прошёл.

## Служба отвечает окну до своей остановки — 14.10.2026

Служба, уступающая окну, вызывала `qt_app.quit()` прямо в слоте
`SingleInstance.activated`. В Qt 6 `QCoreApplication::exit()` испускает
`aboutToQuit` синхронно (qtbase 6.9, флаг `aboutToQuitEmitted`), поэтому вся
остановка службы — до 8 с загрузок — шла внутри слота, раньше записи ANSWER
в `_on_connection`. Опыт в Docker (PySide6 6.9.3, настоящие `SingleInstance`
и `QCoreApplication`, уход 8 с): `ask_owner(5)` давал `silent` 3 из 3,
`quit()` возвращался через 8,9 с. Окно открывалось лишь по ветке
`released`. Если `prepare_room_handoff` бросал исключение, служба всё равно
отвечала ANSWER и оставалась, а окно ждало до предела.

Теперь `hand_over_to_window` откладывает выход `QTimer.singleShot(0, quit)`:
ANSWER уходит первым, затем идёт штатная остановка. Исключение подготовки
передачи пишется в журнал и даёт BUSY — окно сразу показывает отказ.

Независимый тестировщик добавил `tests/regression/test_handover_answer_regression.py`
(настоящий `app/main.py`, `SingleInstance`, `LocalApiBridge` и журнал в
процессе `--service`; окно — те же вызовы, что у ярлыка). На старом коде
2 из 2 отказа: `silent` вместо `shown` при уходе 8 с и `shown` при
сорвавшейся подготовке. С правкой окно получает `shown`, пока служба ещё
жива, и занимает замок после её ухода; при исключении — `refused`, служба
отвечает на API, ошибка в журнале. Основной прогон: Ruff, mypy, соглашения,
карта кода; Windows — 17 passed, 4 skipped; Linux Docker — 28 passed
(`test_handover_*`, `test_r5_single_start`, `test_single_start_regression_r4`,
`test_service_sigterm_regression`, `test_handoff_regressions`).
Полный прогон после группы правок жизненного цикла (`f6b7c44`): Windows
`scripts/test.ps1 -SkipServer` — 3785 passed, 203 skipped, Ruff, mypy,
соглашения и карта кода прошли; Linux Docker `tests/unit` — 3553 passed,
36 skipped, 5 failed. Все 5 отказов — существующий дефект порядка очереди
диагностики на Linux (4 воспроизводятся на `472c68e`), он заведён отдельным
пунктом `TASKS_OPEN.md`.

## Служба Linux сразу обрабатывает SIGTERM — 14.10.2026

Пункт открывался как «служба выходит ≈5 с после „MDA завершил работу“».
Замер опроверг это: после строки о завершении процесс выходит за
0,06–0,11 с. Задержка стояла *до* начала завершения: обработчик SIGTERM
службы — Python-функция, а Python получал управление только при следующем
Python-слоте Qt. Служба из исходников в изолированном профиле, SIGTERM
через 0,5/2/4/7 с после готовности API: «MDA завершил работу» через
4,7/3,2/1,2/53 с в Docker; на Steam Deck (Plasma Wayland, `.venv` копии
исходников) при 7 с — 52,9 и 53,0 с. Всё это время ждали `systemctl --user
stop` и окно, которому служба уступает замок.

`run_service` теперь будит цикл Qt сигналом: `_wake_qt_on_signals` ставит
неблокирующий канал в `signal.set_wakeup_fd` и `QSocketNotifier` на его
чтение — приём qutebrowser (`misc/crashsignal.py`). С правкой SIGTERM →
«завершил работу» 0,01 с, выход процесса через 0,06 с в Docker и 0,11 с на
Deck при любой паузе. На Windows служба не используется, функция там
ничего не делает.

Независимый тестировщик добавил `tests/regression/test_service_sigterm_regression.py`:
настоящая служба `--service` в изолированных HOME/XDG, SIGTERM после ранних
таймеров (`DIAGNOSTIC_IDLE_DELAY_MS` + 2 с); решают код 0, строка журнала и
свободный flock-замок. На старом коде 2 из 2 отказа: служба не вышла за
15 с; с правкой выход через 0,10 с. Основной прогон: Ruff, mypy,
соглашения, карта кода; Windows — 28 passed, 3 skipped; Linux Docker —
41 passed, 4 skipped (в контейнере нет `systemctl`). Проверка установленной
сборки — в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Установка VPS вычитывает stderr вместе со stdout — 14.10.2026

`Remote._execute` читал stdout удалённого скрипта и stderr — только после
кода возврата, `run_command` stderr не читал вовсе. Окно SSH-канала общее:
многословный stderr (`pip`, `apt`) останавливал удалённую команду на
записи, установка висела до срока тишины и кончалась сырым «timed out».
Теперь `_StderrTail` в отдельном потоке читает stderr блоками
`read(4096)` и хранит хвост до 16 КиБ. Срок канала не обрывает это чтение:
по договору paramiko полученное остаётся в буфере файла, а stderr исправной
команды может молчать дольше срока. Текст отказа берёт три последние
строки, каждую не длиннее 300 знаков. Тишина канала дольше срока даёт
понятный отказ «… Сервер ничего не сообщал N мин.» или «Сервер не
ответил на команду за 30 с.» и закрывает канал (`_silence_is_refusal`). Это
освобождает и поток чтения stderr. stderr по-прежнему не выводится
человеку построчно. Черновик из stash `audit-fixes-13.10` взят только для
этого файла и доработан; другие правки того stash уже закрыты отдельными
коммитами и для текущего кода устарели.

Независимый тестировщик привёл заглушку `FakeStream.read` к договору
paramiko (`read(size=None)`), научил проверку построчного вывода считать
только stdout и добавил модель SSH-канала с общим окном 32 КиБ
(`TestTheErrorStreamIsReadAlongTheOutput`). Сценарии: stderr в 4 окна у
скрипта и у короткой команды; stderr молчит дольше срока, затем пишет
много; тишина stdout у скрипта и у короткой команды на заимствованном
соединении; ограничение хвоста и длинных строк. Red на старом коде —
9 отказов из 73, на первом варианте правки — 4; с итоговой правкой 73/73,
трижды подряд. Основной прогон: Ruff, mypy, соглашения, карта кода и
102 проверки `test_vps_install`, `test_vps_server_logs`,
`test_vps_installer_qt`. Ограничение: закрытый канал не гарантирует
остановку удалённого процесса, который завис молча; человек получает
понятный отказ и совет повторить. На настоящем VPS правка не проверялась.

## Смена сервера отменяет восстановление передачи без отказа — 14.10.2026

`RoomClient.open` с другим адресом или отпечатком забывал пропуск, но
оставлял ожидание восстановления комнаты прежнего сервера. WELCOME нового
сервера с другим peer вызывал `_fail_handoff()`: только что открытое
соединение закрывалось, переподключение выключалось, человек видел ложный
отказ передачи. Теперь билет передачи (`_handoff_restore_expected`,
`_handoff_ticket_token`) и подготовленная передача (`_handoff_prepared`)
забываются в `_forget_connection_identity()` вместе с пропуском — и при
`close()`, и при смене сервера. Подготовленная на прежнем сервере передача
больше не заставляет `close_for_handoff()` пропустить LEAVE на новом.

Независимый тестировщик закрепил сценарий в `tests/unit/test_room_handoff.py`
(`TestServerChangeDuringRestore`, поддельный сокет с записью кадров по
серверам): на старом коде 3 отказа из 19 — `handoffFailed` и закрытое
соединение при другом адресе и при том же адресе с другим отпечатком,
пропущенный LEAVE на новом сервере; с правкой 19/19. Обратные проверки:
повторный `open()` того же сервера продолжает восстановление, `close()`
по-прежнему его отменяет, билет прежнего сервера не уходит новому ни в
одном кадре. Основной прогон: Ruff, mypy, соглашения, карта кода и
77 адресных проверок (`test_room_handoff`, `test_room_client`,
`test_handoff_regressions`) прошли. Сетевой договор не менялся.

## Запоздалые кадры комнаты не откатывают ролик и просмотр — 14.10.2026

Протокол 21 вводит отдельный порядковый номер каждого изменения
воспроизведения и привязку `PLAYBACK` к ревизии источника. Сервер собирает
кадр до первой асинхронной отправки. Клиент отбрасывает устаревшие
`SOURCE`, `ROOM` и `PLAYBACK`; команду для ещё не пришедшего источника
кратко удерживает и применяет после него. Очистка источника сохраняет
свою ревизию, а новый экземпляр сервера начинает отсчёт заново.
Версия исходников стала Windows 1.28.0 / Linux 0.6.0; две копии
`protocol.py` побайтово одинаковы.

Независимая проверка воспроизвела четыре исходных отказа на старом коде.
После исправления прошли 7 новых сценариев, включая локальный сервер
aiohttp с двумя WebSocket участниками и конкурентными `PAUSE`/`SEEK` и
`SOURCE`/`PAUSE`; смежные 142 и затем 36 адресных проверок прошли.
Полный Windows `scripts/test.ps1`: 3770 passed, 200 skipped; сервер:
403 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли.
Адресный Linux Docker: 7/7. Временные каталоги и контейнеры тестов
удалены сценариями запуска. Живой VPS и установленные клиенты ещё
работают по прежнему протоколу; их совместное обновление и проверка
ведутся в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Адресные проверки и один полный прогон на группу задач — 14.10.2026

По решению владельца `CLAUDE.md` и `PROJECT_RULES.md` больше не требуют
полного клиентского и серверного набора после каждой отдельной правки.
Каждую задачу по-прежнему закрывает независимый red/green и проверка
затронутой области; полный прогон нужен перед выпуском, групповым
коммитом либо сразу при изменении общего жизненного цикла или протокола.
Серверный набор запускается при изменении сервера или сетевого договора.
Для клиентского полного прогона в `scripts/test.ps1` добавлен `-SkipServer`.
Проверка команды `-Fast -SkipServer tests/unit/test_crash_reports.py -q`:
Ruff, соглашения, карта кода и 14 тестов прошли, сервер не запускался.

## Ограничены соединения локальных HTTP-плееров — 14.10.2026

`ThreadingHTTPServer` прежде создавал поток на каждое loopback-соединение
до проверки токена. Общий `watch/loopback_http.py` теперь закрывает лишнее
соединение до запуска обработчика: предел 32 для BrowserPlayer и 64 для
фрагментного шлюза. Ожидание строки запроса и заголовков ограничено 30 с;
незаконченный POST-отчёт браузера тоже освобождает поток по сроку.
После разбора запроса срок снимается: долгий ответ шлюза при паузе
плеера не превращается в ранний EOF.

Независимый red на старом коде: 7 отказов и 1 контрольный успех на
Windows и Linux (40/32 и 72/64 потоков, зависшие неполные запросы).
После правки адресные 8/8 прошли на обеих системах, смежные — 126/126
на Windows и 124 passed/2 skipped в Linux Docker. Проверены освобождение
слотов после шквала, закрытие сервера и полный отложенный ответ. Полный
клиентский `scripts/test.ps1 -SkipServer` перед групповым коммитом:
3763 passed/200 skipped; Ruff, mypy, соглашения и карта кода прошли.
Серверный код и договор не менялись, поэтому серверный набор не запускался.
Проверка установленного клиента с настоящей libmpv на Deck ведётся в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Единые сценарии тестов и автоматическая уборка — 14.10.2026

По замечанию владельца в `CLAUDE.md` и `PROJECT_RULES.md` закреплён один
повторно используемый сценарий на каждую среду: `scripts/test.ps1` для
Windows, `scripts/test_linux.ps1` для Docker Linux и `scripts/deck_check.sh`
через `scripts/deck_remote.ps1` для Steam Deck. Адресные тесты передаются
аргументами. Каждый запуск изолирует временные данные; уборка регистрируется
до теста и проверяет владельца, путь и активность процесса. После аварийного
обрыва следующий запуск удаляет только подтверждённые осиротевшие данные.

Независимый тестировщик подтвердил: Windows 6/6, включая жёсткий обрыв с
живым Python и последующую уборку; Docker 6/6, сохранение контейнера живого
владельца и остановку осиротевшего после обрыва; Deck 48/48, отсутствие
остатков после обычного выхода и `TERM`, удаление старого корня следующим
запуском. Полный Windows `scripts/test.ps1`: 3727 passed, 195 skipped;
сервер 403 passed, 1 skipped, Ruff, mypy, соглашения и карта кода прошли.
При `SIGKILL` немедленная уборка невозможна: следующий запуск проверяет
оставшееся, а сомнительные или ещё используемые каталоги сохраняет.

С Windows удалены 282 старых тестовых каталога и три оставшихся каталога
прошлых прогонов; на Deck — 17 временных объектов и чистая тестовая
worktree с сохранением её Git-ветки. После итоговых проверок собственных
временных каталогов и контейнеров runner не осталось. Установленная MDA и
её действующий AppImage mount не затронуты.

При параллельной работе `scripts/test.ps1` ошибочно считал любой новый
Python/PowerShell своим дочерним процессом и сохранял уже свободный каталог.
Теперь принадлежность определяется командной строкой с путём тестового
корня либо прямой связью с PID запуска. Независимая проверка 20/20 запустила
посторонний Python одновременно с тестами: он остался работать, а тестовый
каталог был убран.

Повторный Linux-прогон обнаружил ложное предупреждение уборки:
`docker run --rm` уже удалил контейнер, а runner всё равно пытался его проверить.
Теперь проверка выполняется только для ещё существующего контейнера;
адресный Docker-прогон 4/4 завершился без предупреждения и без остатка.

## Журнал ранних падений Linux ограничен — 14.10.2026

`start_fault_log()` прежде дописывал в `crash.log` до инициализации журнала,
а `_carry_over()` загружал весь файл и показывал первое из нескольких
падений. Перед новым запуском файл свыше 256 КиБ теперь заменяется
ограниченным хвостом через уникальный временный файл; открытый дескриптор
другого процесса не обрезается. Перенос читает не более 256 КиБ и
показывает последнюю полную запись `Fatal Python error` с числом прежних
записей в сохранённом хвосте. Повреждённые байты не увеличивают файл при
сжатии и не могут скрыть заголовок последней аварии после длинной строки.

Независимый red на прежнем коде: 3 отказа из 5 сценариев — файл 1,59 МБ,
пиковое выделение 42,63 МБ при чтении >8 МБ и старый стек вместо нового.
Дополнительный тест обнаружил потерю заголовка в промежуточной правке.
После исправления 30 адресных и смежных тестов прошли на Windows, 33 — в
Linux Docker, включая серию ранних запусков и соседний открытый
дескриптор. Полный `scripts/test.ps1`: клиент 3755 passed/200 skipped,
сервер 403 passed/1 skipped; Ruff, mypy, соглашения и карта кода прошли.

## Зависший дочерний плеер снимается после тайм-аута — 14.10.2026

После 20 с ожидания старта и после потери IPC прежний дочерний процесс
раньше получал только `terminate()`. Если он игнорировал запрос, живой PID
навсегда блокировал перезапуск. В `player_proxy.py` добавлен принадлежащий
прокси таймер: через 5 с он принудительно завершает тот же процесс;
сторож затем применяет прежний предел `MAX_RESTARTS`. Ручная остановка
отменяет ожидаемый таймер, поэтому он не может снять следующий процесс.
Восстановление после сна использует тот же ограниченный путь.

Независимый тест `test_player_startup_escalation.py`: на старом коде
2 отказа из 4 сценариев (зависший старт и потеря IPC), на исправленном
4/4 и ещё 141 смежная проверка прошли. Проверены предел повторов,
медленный успешный старт и отмена таймера при `stop()`. Linux Docker:
4/4. Полный `scripts/test.ps1`: клиент 3749 passed/199 skipped, сервер
403 passed/1 skipped; Ruff, mypy, соглашения и карта кода прошли.
Установленный пакет после следующей сборки проверяется отдельно по
[DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Ошибка SQLite не обрывает завершение загрузки — 14.10.2026

Ранее отказ `remove_task` после завершения задачи прерывал сигналы и запуск
следующей загрузки; отказ `save_task` оставлял принятую задачу без записи
на диск и без предупреждения человеку. В коммите с этой записью очередь
сохраняет ход работы после ошибки удаления, повторяет его после следующей
успешной записи или при выходе, а при неудаче сохранения один раз
предупреждает о потере задачи после перезапуска. Метка несохранённой задачи
удаляется при её завершении. Контроллер больше не перекрывает это
предупреждение немедленным сообщением об успешном добавлении.

Независимые red/green: шесть исходных отказов SQLite на старом коде;
дополнительный red на 30 оставшихся в памяти ID закрытых задач;
три red для порядка уведомлений. После исправления 14 новых сценариев
и 181 смежный тест прошли, Linux Docker 14/14. Полный `scripts/test.ps1`:
клиент 3745 passed/199 skipped, сервер 403 passed/1 skipped;
Ruff, mypy, соглашения и карта кода прошли. При длительной недоступности
самой базы запись остаётся для последующей попытки; новая задача на диск
до восстановления базы не попадёт.

## Ограничен вывод yt-dlp во время загрузки — 14.10.2026

`_run_download` прежде копил весь stdout и stderr до конца долгой загрузки;
при многословном выводе память росла без предела, а предупреждение stderr
попадало в журнал только после выхода yt-dlp. В коммите с этой записью
каждый поток удерживает последние 400 строк длиной не более 4096 знаков;
последняя строка `ERROR` сохраняется отдельно для `explain()`. Stderr
пишется в очищенный журнал при чтении. Прогресс и стадии остаются
оперативными, путь готового файла берётся из отдельного отчёта.

Независимый тест: старый код красный 4/4, в том числе около 4,97 МБ
удерживаемого вывода во время продолжающейся загрузки; исправленный код
прошёл 4/4, расширенный набор yt-dlp/загрузки/локальной копии — 192.
Проверены отмена, вытесненная причина ошибки, журнал без секрета и отчёт
о файле. Linux Docker: 4/4. Полный `scripts/test.ps1`: клиент 3731 passed,
199 skipped; сервер 403 passed, 1 skipped; Ruff, mypy, соглашения и карта
кода прошли.

## Приём DEBUG после заполнения квоты — 14.10.2026

Сервер прежде отвечал 507 после 500 файлов или 32 МиБ, поскольку удалял
только отчёты старше 14 дней. В `3281015` он вытесняет старейшие отчёты
после записи нового во временный файл; независимые тесты квоты и точного
подтверждения прошли. Клиент прежде повторял один и тот же пакет после
507/401 почти при каждом `pulse`. В `a2a9290` статусы разделены:
507 — пауза от 30 минут до 4 часов, 401 — от 15 минут до 4 часов с новой
попыткой после смены токена, сетевой сбой — от минуты до 15 минут. Очередь
и идентификатор пакета сохраняются. Независимые red/green проверки дали
43 адресных успешных сценария на Windows и Linux Docker. После изменения
полный `scripts/test.ps1` прошёл: 3728 passed/194 skipped, сервер
403 passed/1 skipped, Ruff, mypy, соглашения и карта кода.

Проверка доставки на установленном клиенте после 507/401 и обрыва сети,
а также заполнения работающего VPS записана в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md). Работающий VPS этим кодовым
исправлением не обновлялся.

## Дочерний плеер завершается вместе с приложением — 14.10.2026

В установленной Linux 0.5.2.12 после SIGTERM родителю дочерний libmpv
оставался с видео более минуты. Независимый тест на настоящем Steam Deck
Plasma Wayland/XWayland воспроизвёл отказ старого кода: IPC обработчик
вернулся, но `QGuiApplication.exec()` не закончил работу. В этом коммите
Linux-родитель передаёт свой PID дочернему процессу; дочерний процесс
регистрирует `PR_SET_PDEATHSIG` и проверяет гонку выхода родителя при
запуске. При разрыве IPC живого родителя Qt-цикл завершается через
`exit(0)`, после чего вызывается штатное закрытие libmpv и окна.

Независимый red/green на Deck: 4/4, пауза, воспроизведение и полный экран
после SIGTERM — выход за 0,01–0,02 с; отдельный разрыв IPC — штатный выход
за 0,20 с. Полный `scripts/test.ps1`: 3727 passed/199 skipped на клиенте,
403 passed/1 skipped на сервере; Ruff, mypy, соглашения и карта кода прошли.
Проверка установленной сборки и выхода на настоящем устройстве остаётся в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Ручной размер видео и полный экран KWin — 14.10.2026

Коммит `730a1c7`. `PlayerHost` раньше повторно включал автоподгонку при
каждом `LOAD`: сохранённые вручную (22,23), 383×203 превращались в 383×287
при открытии 4:3 ролика. Теперь ручной режим переживает смену ролика, а
заводской режим продолжает подгонять новые форматы; на полном экране
автоподгонка не меняет размер. Независимые тесты
`test_player_host_auto_fit.py` и `test_linux_player_auto_size.py` проверили
старый отказ и обе ветки после исправления. На установленной Linux 0.5.2.11
кадр, скрытие и показ сохранили ручную геометрию.

На KWin Wayland XWayland-окно типа `Qt.Tool` ограничивалось рабочей
областью 1280×750 вместо экрана 1280×800. В полном экране окно временно
становится `Qt.Window`, возвращаясь к `Qt.Tool` при выходе. После
фактического resize Qt/Xcb повторно обновляет Input Shape: прежде
полноэкранное видео оставалось кликабельным только в прежних 383×203.
Независимый `test_linux_overlay_window.py` воспроизвёл старую форму
ввода и прошёл прямой/обратный цикл 6/6 на исправленном коде. Установленная
Linux 0.5.2.14 с настоящим роликом заняла 1280×800, имела Input Shape
1280×800 и вышла по глобальному двойному щелчку (600,400) в прежние
383×203 без смены X11 id. Основной процесс для удалённого ввода запускался
через `xcb` внутри настоящего Wayland-сеанса.

Перед коммитом прошли `scripts/test.ps1` (3722 passed, 194 skipped;
сервер 403 passed, 1 skipped), полный Linux Docker-прогон (3494 passed,
36 skipped), карта кода, Ruff, mypy и `git diff --check`. Windows
установщик 1.27.2.122 и Linux 0.5.2.14 собраны локально; Linux установлен
на Deck с совпавшим SHA-256. 14.10.2026 по команде владельца опубликован
выпуск `v1.27.2.122` с обоими установщиками, Linux AppImage и подписанной
описью обновления. GitHub показал для трёх пакетов те же размер и SHA-256,
что локальные файлы; публичный README обновлён. Исходные коммиты в remote
не отправлялись, работающий VPS не обновлялся.
Физический жест размера, Esc, кнопка B и Gaming Mode остаются в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Подготовка видео в Gaming Mode и окно BrowserView — 13.10.2026

Два последовательных отказа мешали просмотру после перехода из Desktop:
`BrowserPlayer.set_geometry` не принимал `auto_size` от контроллера, затем
Decky не находил главное окно в обновлённом Steam
`SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance`. Первый исправлен в
`3281015`, второй — в `ee149d8`; прежние пути Steam сохранены. Независимые
тесты воспроизвели отказ на старом коде и прошли на новом, включая создание
единственного BrowserView, загрузку страницы и старые варианты окна.
Контейнерный Linux-прогон: 3490 passed, 36 skipped; Windows `test.ps1`:
3719 passed, 191 skipped для приложения и 403 passed, 1 skipped для сервера;
Ruff, mypy, соглашения, карта кода и TypeScript прошли.

На настоящем Deck с MDA 1.27.1.121 и Decky 0.5.1.10 переход Gaming →
Desktop → Gaming сохранил комнату хозяина и паузу. CEF показал готовую
страницу с декодированным кадром, аудиоданными, работающими play/pause и
нулевым кодом ошибки. Итоговый Linux 0.5.1.10 установлен с проверкой SHA-256,
Windows и Linux опубликованы как `v1.27.1.121`. Физический экран, слышимый
звук, QAM, наложение поверх игры и обратный переход со вторым участником
остаются в [DEVICE_CHECKS.md](DEVICE_CHECKS.md); этот кодовый итог их не
подменяет.

## Новый TLS-отпечаток при том же адресе сервера — 13.10.2026

Аудит кода: `RoomClient.open` записывал новый отпечаток до сравнения адресов
и при том же URL сохранял живое соединение, TLS которого проверяли по
прежнему отпечатку, вместе с пропуском и комнатой прежнего узла. Теперь
сервер — пара адреса и отпечатка: смена любой части шлёт LEAVE по старому
проверенному соединению, забывает пропуск и комнату, обрывает транспорт, и
новое подключение заново проходит проверку сертификата. Тот же адрес и тот
же отпечаток сохраняют соединение. Тестировщик нашёл, что LEAVE и раньше
не доходил: `abort()` выбрасывал буфер сокета, и прежний участник висел
призраком 20 с; `_send_leave_if_possible` теперь вызывает `flush()`.

Независимый тестировщик добавил `tests/unit/test_room_pin_change.py`
(18 проверок): заглушка сокета повторяет снятый с настоящего Qt 6.9 порядок
сигналов, проверка сертификата идёт настоящим `qt_pinning.peer_trusted`,
плюс сценарии на настоящем `QWebSocketServer` в SecureMode с двумя
сертификатами. Старый код: 13 failed на Windows и в Linux Docker (в том
числе HELLO нёс старый `resume_token` после смены отпечатка при
переподключении); новый — 18 passed, вместе с соседними проверками комнаты,
закрепления, передачи и переключения серверов — 177 passed. Остаток —
смена сервера во время восстановления передачи — в `TASKS_OPEN.md`.
Полный `scripts/test.ps1` 13.10.2026 после исправления тестового TLS
сертификата: 3718 passed, 191 skipped для приложения, 403 passed и 1 skipped
для сервера; Ruff, mypy, соглашения и карта кода прошли. Старый код
адресно красный, новый — зелёный. Настоящее подключение к сменившему
сертификат VPS здесь не проверялось. Семь быстрых живых проверок
интерфейса/плеера также прошли без сбоев.

## Выпуск 13.10.2026

По команде владельца собраны и опубликованы Windows `1.27.0.120` и
Linux/SteamOS `0.5.0.8` в
[`Dilichan/MDA`](https://github.com/Dilichan/MDA/releases/tag/v1.27.0.120):
передача комнаты Desktop ↔ Gaming (протокол 20), окно видео Linux,
остановка службы без SIGBUS, однозначные окна обновления и прочие
исправления 12–13.10. Подписанная опись скачана и проверена кодом
приложения: размеры и SHA-256 установщика и AppImage совпали с локальными,
1.26.0.119 и Linux 0.4.0.7 получают предложение обновления. README
открытого репозитория обновлён. Windows: `test.ps1` (3692 passed/191
skipped, сервер 402 passed) и живые проверки сборки прошли. Первая
Linux-сборка остановилась на `test_wayland_hotkeys`: сужение
`sys.platform` в `hotkeys.py` ломало эмуляцию Windows на Linux; прежняя
проверка по `_IS_WINDOWS` возвращена в `0884d8a`, после чего Linux-набор
в сборке дал 3467 passed/32 skipped. Windows-установщик собран до этой
правки; на Windows охранное условие всегда истинно, поведение то же.
Пользовательский VPS не обновлялся: владелец обновит его сам. Проверки
на устройствах — в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Воспроизводимые проверки на Linux-хосте Steam Deck — 13.10.2026

Исходный общий прогон 12.10 на Deck шёл по профилю владельца и давал отказы
установщика, глав, сокета, браузера и клавиш, Qt abort в интеграции и 28
ошибок Linux mypy. Установщик и главы закрыты 12.10 отдельными пунктами.
13.10 полный прогон исходников на Deck повторён в изоляции (временные
HOME/XDG_*/`MDA_INSTALL_ROOT`, без `DISPLAY`, `WAYLAND_DISPLAY` и шины
сессии; долгие прогоны — через `systemd-run --user`, потому что logind Deck
с `KillUserProcesses=True` снимает процессы SSH-сеанса).

- `tests/unit`: 3443 passed, 2 failed. Оба отказа — дефекты тестов:
  проверка канала без `XDG_RUNTIME_DIR` не учитывала договорный запасной
  `/run/user/<uid>` и открывала сокет в настоящем каталоге сессии;
  проверка шрифтов флажка требовала настоящую платформу Qt без дисплея.
- `tests/regression`: 266 passed, 16 failed. Заглушки служб в пяти
  Linux-файлах отстали от договоров 12.10 (`roomReserved` в снимке API,
  `prepare_room_handoff` при передаче окну) — на Windows эти проверки
  пропускаются; `test_r3_player_time` не знал договора render-окна xcb;
  два теста зависели от `DISPLAY`/`XDG_CONFIG_HOME`; `test_r1_linux`
  обращался к сокету настоящей службы в `/run/user/1000`. Дефектов
  продукта не найдено. `test_r3_linux` прежде проходил вхолостую за 140 с.
- Интеграция с FFmpeg 9.0.2 из установленной AppImage: `test_ffmpeg` 33
  passed, `test_linux_player_backend` 5 passed, `test_room_client_reconnect`
  3 passed; Qt abort не повторился; оконные X11-сценарии без дисплея
  пропускаются честно.
- Linux mypy: вызовы Windows API получили сужение `sys.platform`,
  D-Bus — полные имена PySide, портал Wayland — типы dbus-next. Итог —
  0 ошибок `mypy src` на Deck (было 28) и `mypy --platform linux src` на
  Windows (было 15); Windows mypy — 0.

Независимые тестировщики исправили проверки и показали обратный ход:
старые варианты падают в условиях Deck (в Docker они воспроизведены с
`/run/user/0`, без Xvfb и с внешним `XDG_CONFIG_HOME`), новые проходят;
для каждой группы заглушек откат продукта в копии кода делает проверку
красной. На Deck после правки: полный `tests/regression` — 281 passed,
40 skipped, 0 failed за ≈5 мин; `tests/unit` исходных отказов — зелёные.
Linux Docker: 31 passed/1 skipped по изменённым regression-файлам.
`/run/user/1000/mda` владельца до и после прогонов содержит только его
сокеты. Наблюдения тестировщиков вынесены в `TASKS_OPEN.md`.
Полный `scripts/test.ps1` 13.10.2026: Ruff, mypy, соглашения, карта кода;
клиент 3692 passed/191 skipped, сервер 402 passed.

## Однозначные окна обновления приложения и плагина Decky — 13.10.2026

Владелец после обновления AppImage 1.24.0 → 1.26.0 видел «повторное
предложение обновления». Журнал Deck содержит одно предложение MDA (1.24.0,
03:56 10.10), замену AppImage и 16 запусков 1.26.0 без находки выпуска;
других копий MDA не было. До 04:15 запуски 1.26.0 предлагали «Обновить
плагин Decky» (стоял 0.4.0.6, встроен 0.4.0.7) без версий и без записи в
журнал. Окно MDA на Linux писало «Вышла версия 0.4.0» и «Сейчас у вас
1.24.0» — Linux-версию без сборки против номера ядра. Различить окна по
журналу было нельзя.

Теперь номера окна обновления дают `app_update.release_label`/`running_label`
в той же системе, в которой их сравнивает `find_newer_release`: на Linux
«Linux 0.4.0.7» и «Linux 0.4.0.6 (MDA 1.24.0)», на Windows — как прежде.
Окно плагина называет установленную и встроенную версии. Находка выпуска,
показ окна плагина и «Позже» в обоих окнах пишутся в журнал. Независимый
тестировщик нашёл, что при плагине новее встроенного (запуск более старой
копии) MDA предлагала «Обновить», то есть откат, при каждом запуске:
`decky_install.needs_plugin` теперь сравнивает версии численно, предложение
даётся только отсутствующему, нечитаемому или более старому плагину;
переустановка из настроек осталась.

Тестировщик добавил `tests/unit/test_update_windows_versions.py` (окно на
Deck и Windows, отсутствие повторного предложения той же версии, версии и
журнал окна плагина, плагин новее встроенного, нечитаемый номер). Старый код:
3 failed из 5 исходных проверок на Windows, в Docker и на Deck; копия со
сравнением на равенство — 2 failed, со строковым сравнением — 2 failed.
Текущий код: Windows 26 passed в трёх файлах окна и Decky, 114 passed/23
skipped со смежными; Linux Docker 26 passed; Deck 146 passed/3 skipped для
исходных проверок окна. Мутации — удаление любой из новых записей журнала
или сборки из метки — ловятся.
Полный `scripts/test.ps1` 13.10.2026: Ruff, mypy, соглашения, карта кода;
клиент 3692 passed/191 skipped, сервер 402 passed. Осталось прежнее
предупреждение pytest-qt о `QCoreApplication`.
Какое окно появляется при обновлении 1.26.0 → 1.27.0, проверяется по
журналу владельца в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Штатная остановка службы AppImage без SIGBUS — 13.10.2026

`systemctl --user stop mda.service` давал `Result=core-dump`, сигнал 7.
Стек прежнего падения указывал на `Database.close()` → `self._conn.close()`.
Причина: запущенная AppImage — это MDA и отдельный FUSE-демон образа в
том же cgroup. `KillMode=control-group` слал SIGTERM обоим; демон
отмонтировал образ, пока MDA закрывалась, и первая неподгруженная страница
кода давала SIGBUS. На Deck установленная AppImage 1.26.0 во временных
user-unit с изолированным профилем падала 3/3; `KillMode=mixed` оставлял
мёртвые монтирования, `KillMode=process` — процессы после остановки.
Юнит из `linux_integration._install_service` получил два `ExecStop`:
SIGTERM только `$MAINPID` и ожидание его выхода через `tail --pid`; затем
systemd гасит остальное cgroup, SIGKILL по `TimeoutStopSec` сохранён.
Живые пробы: 4/4 `Result=success` без процессов и монтирований,
самостоятельный выход MDA не задерживает остановку. Юнит перезаписывается
при следующем запуске обновлённой копии.

Независимый тестировщик добавил `tests/regression/test_service_stop_order.py`:
модель остановки по systemd.service(5)/systemd.kill(5), сверенную с пробами
Deck, и живые сценарии с настоящим systemd пользователя и поддельной
двухпроцессной AppImage (штатная остановка, выход во время остановки,
самостоятельный выход, зависание до `TimeoutStopSec`). Старый код: Windows
1 failed, Linux Docker 1 failed, Deck (systemd 257) 3 failed в 4 прогонах
из 4, systemd 249 — 3 failed. Новый: Windows 8 passed/4 skipped, Docker
63 passed/34 skipped со смежными файлами, Deck 12 passed (живые повторены
5 раз), systemd 249 — 12 passed; `systemd-analyze verify` юнита прошёл.
Реальная служба Deck при проверках не затрагивалась.
Полный `scripts/test.ps1` 13.10.2026: Ruff, mypy, соглашения, карта кода;
клиент 3692 passed/191 skipped, сервер 402 passed. Осталось прежнее
предупреждение pytest-qt о `QCoreApplication`.
Проверка обновлённого юнита на установленной сборке — в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Совместные проверки непредсказуемых действий — 13.10.2026

По замечанию владельца отдельные пошаговые тесты дополнены тремя
совместными сценариями. В каждом child-процессе Qt работают один
временный профиль MDA, локальный сервер комнат, реальный RoomClient,
очередь/QThreadPool и DEBUG. `test_interleaved_room_download_debug.py`
совмещает загрузку, ручной отчёт и обрыв WebSocket (5 seed).
`test_interleaved_room_player_debug.py` добавляет настоящий libmpv,
тестовый ролик, PAUSE и SEEK (2 seed). Новый
`test_interleaved_sleep_restart.py` проверяет сон/пробуждение при
незавершённой загрузке, новый PID плеера, восстановление комнаты,
сохранение `.part`, однократное завершение задачи, штатный выход и
повторный запуск с тем же профилем (2 seed). После рестарта комната и
видео сами не открываются, незавершённая задача остаётся на паузе, а
пакеты DEBUG доставляются по сохранённым id без дублей на уровне INFO.
Порядок действий и контрольные состояния записываются в trace каждого
запуска. Первый сценарий нашёл и закрыл прежнее нарушение приоритета
DEBUG при `roomReserved=true`; второй выявил гонку PAUSE→SEEK, закрытую
отдельным пунктом ниже. Третий нового продуктового дефекта не выявил.

Независимый тестировщик повторил все 9 seed три раза на каждой платформе:
Windows 27/27 passed за 92,85 с, Linux Docker/xcb 27/27 passed за
295,84 с, без нестабильности. Внешний TLS POST и yt-dlp заменены на
границе теста, сон вызван через обработчик приложения; установленная
сборка, реальный сон и KWin Wayland проверяются по
[DEVICE_CHECKS.md](DEVICE_CHECKS.md).
Полный `scripts/test.ps1` после третьего сценария: клиент 3673 passed/186
skipped, сервер 401 passed/1 skipped; Ruff, mypy, соглашения и карта кода
прошли. Осталось прежнее предупреждение pytest-qt о `QCoreApplication`.

## Поздний ответ комнаты больше не откатывает перемотку — 13.10.2026

При быстром PAUSE→SEEK(31) старый ответ `PLAYBACK pause` раньше отправлял
libmpv назад к ~0,2 с. Ответ на собственный SEEK считался дубликатом, и
плеер оставался там, хотя сервер уже стоял на 31 с. `WatchSession` теперь
помнит порядок отправленных локальных команд: ответ, вытесненный более
новой командой, не меняет опорную точку и плеер. Подтверждение актуального
SEEK не повторяет уже исполненный seek; если его заменила другая
перемотка, позиция восстанавливается. Пока ответ не пришёл, сверка не
снимает локальную паузу. Отказ без ответа ограничен 30 с с предупреждением
и возвратом к подтверждённому состоянию сервера; разрыв, новый снимок
комнаты и смена ролика очищают ожидание. `RoomClient` сообщает, удалось
ли вообще отправить команду.

Независимый тестировщик на старом коде получил красные PAUSE→SEEK,
два быстрых SEEK, сверку до ответа и пропущенный ответ; живой сценарий
Windows/Linux с настоящим libmpv оставался на ~0,2 с при якоре 31 с.
После исправления `test_watch_session.py` и совместный
`test_interleaved_room_player_debug.py` дали по 84 passed на Windows и
в Linux Docker/xcb. Второй сценарий в одном процессе MDA совмещает
комнату, настоящий плеер, загрузку, DEBUG-очередь и разрыв WebSocket;
два seed меняют порядок действий. Проверка установленной копии на Deck
остаётся в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).
Полный `scripts/test.ps1`: клиент 3671 passed/186 skipped, сервер 401
passed/1 skipped; Ruff, mypy, соглашения и карта кода прошли. Осталось
прежнее предупреждение pytest-qt о `QCoreApplication` в другом тесте.

## Основной тестовый ролик — 12.10.2026

Ролик владельца сохранён целиком как
[`tests/media/mda_room_sample.mp4`](../tests/media/mda_room_sample.mp4)
для проверок плеера, комнаты и окна на Windows/Deck. FFmpeg перекодировал
исходные 12 808 093 байта VP9/AAC в 4 168 966 байт H.264/AAC, сохранив
480×360, 30 кадров/с и 219,15 с; исходник остался локально в игнорируемом
`Vidio test/`. Независимый тестировщик проверил потоки, размеры и полный
декод с `ffmpeg -xerror -map 0 -f null NUL`: ошибок нет. Основной полный
прогон после добавления ресурса: клиент 3657 passed/186 skipped, сервер
401 passed/1 skipped; Ruff, mypy, соглашения и карта кода прошли.

## Место сервера и ручной DEBUG-отчёт — 12.10.2026

Легенда квоты переносит подписи и растёт по высоте вместо горизонтальной
прокрутки. В настройках DEBUG у выбранного сервера есть кнопка отправки:
она сохраняет свежий снимок в общую устойчивую очередь и показывает
«Сохранено», затем «Отчёт отправлен» только по совпавшему id ответа.
Отправка ждёт завершения загрузки и синхронизации; при reconnect она ждёт
и тогда, когда `inRoom=false`, но `roomReserved=true`.

Независимый тестировщик проверил старый код: легенда выходила за видимую
ширину (1206 против 178 px), кнопка, ручной снимок и сигнал отсутствовали,
а старый gate разрешал отправку при зарезервированной комнате. На текущем
коде адресно прошли 27 сценариев QML, очереди, перезапуска, доставки по id
и восстановления комнаты; Ruff прошёл. Полный `scripts/test.ps1`: клиент
3657 passed/186 skipped, сервер 401 passed/1 skipped; Ruff, mypy,
соглашения и карта кода прошли. Реальную сборку Windows и Deck, нестабильную
сеть и приоритет трафика проверять по [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Создание комнаты в Decky при действующей комнате — 12.10.2026

При разрыве связи прежняя комната сохранялась для восстановления, но QAM
смотрел только на `inRoom=false` и предлагал создать новую; локальный API
принимал команду. Теперь RoomClient передаёт состояние `reserved`, QAM
скрывает создание и вход, локальный API и контроллер запрещают замену
до явного выхода или серверного отказа. Ожидающий пользователь видит
отмену ожидания, после отказа действия снова доступны.

Независимый тестировщик подтвердил существующие проверки RoomClient,
локального API и контроллера и добавил сценарий фактических условий QAM:
активная, восстанавливаемая и ожидающая комнаты, старый снимок с кодом,
отказ и выход. На коде до `f0c97ca` сценарий красный; на текущем с
адресными проверками — 117 passed/4 skipped, Ruff прошёл. После добавления
теста полный `scripts/test.ps1` прошёл: Ruff, mypy, соглашения, карта кода;
клиент 3654 passed/186 skipped, сервер 401 passed/1 skipped; TypeScript
`tsc --noEmit` прошёл. Осталось прежнее предупреждение pytest-qt о
`QCoreApplication`. Прямой сырой
`CREATE_ROOM` остаётся отдельным серверным действием; этот результат
относится к штатному пути Decky через локальный API. Установленный QAM
и переход Gaming Mode остаются в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Размер, ручное изменение и автоскрытие окна Linux — 12.10.2026

Для заводского положения окно подгоняется под реальные `dwidth/dheight`
ролика в пределах рабочей области; после ручного перемещения или изменения
размера автоподгонка отключается. Зоны изменения размера расширены до
14 px по всем сторонам. Таймер паузы скрывает управляемое Qt-окно с кадром.
Проба исходников на KWin получила расчётный размер 800×600 для видео 4:3.

Независимый тестировщик подтвердил существующие сценарии автоподгонки,
ручного размера и паузного таймера, затем добавил Qt-проверку кликов по
четырём сторонам и центру окна. На старом коде клик в 10 px от края
ошибочно вызывал перемещение (red); текущий код вызывает системный resize
(green). Основной Linux Docker прогон: 183 passed, включая живой X11
render-window и оба таймера паузы. Мышь/тач и автоскрытие на установленной
сборке остаются в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).
Полный `scripts/test.ps1` после добавления теста прошёл: Ruff, mypy,
соглашения, карта кода; клиент 3653 passed/186 skipped, сервер 401
passed/1 skipped. Осталось прежнее предупреждение pytest-qt о
`QCoreApplication`.

## Одно окно видео на Steam Deck — 12.10.2026

На Steam Deck поставленная libmpv отвергала X11 `wid` с
`gpu-context=x11egl` и показывала видео в отдельном окне: Qt-оверлей
оставался пустым, поэтому его hide не скрывал кадр. Код после `f0c97ca`
использует render API libmpv в единственном Qt `xcb`-окне XWayland.
На настоящем KWin Wayland/XWayland исходники дали кадр, один READY без
FAILED, правильную геометрию, hide/show, прозрачность 0,4 и пустую область
ввода при сквозных кликах. Установленная AppImage содержит прежний код.

Независимый тестировщик проверил существующие сценарии и нашёл, что
живой интеграционный тест ещё использовал старый X11 вывод. Новый тест
настоящей libmpv рисует цветной кадр в одном Qt XID без дочернего X11
окна, проверяет hide/show, геометрию, прозрачность и сквозной ввод.
На старом коде тест даёт ожидаемый red, на текущем в Linux Docker/Xvfb
штатный `scripts/test_linux.ps1` прошёл: 73 passed/1 skipped, Ruff прошёл.
Три живых X11-сценария изолированы в дочерних GUI-процессах с `xcb`:
иначе предшествующий `QCoreApplication` или Docker `offscreen` приводили
к native abort либо недействительному XID, зависевшим от порядка тестов.
После добавления проверки полный `scripts/test.ps1` прошёл: Ruff, mypy,
соглашения, карта кода; клиент 3653 passed/185 skipped, сервер 401
passed/1 skipped. Осталось прежнее предупреждение pytest-qt о
`QCoreApplication`.
Жесты и автоскрытие в новой
разрешённой сборке остаются в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Пустое окно плеера при входе в комнату — 12.10.2026

При входе в пустую комнату старый путь запускал дочерний mpv с
`force-window=yes`, поэтому человек видел чёрное окно до появления ролика.
Теперь объект плеера обслуживает комнату без дочернего процесса; первый
настоящий `LOAD` запускает его и восстанавливает настройки. Отдельная
ошибка `Cannot open file ''` возникала от пустого элемента списка
`audio-files`; список очищается командой mpv и пополняется лишь для
непустого отдельного звукового URL.

Независимый тестировщик получил два ожидаемых отказа на коде до `75be9e7`:
ранний старт mpv и пустой элемент `audio-files`. С текущим кодом новый
сценарий прошёл 2/2, вместе со смежными проверками — 120/120, Ruff прошёл.
После добавления проверки полный `scripts/test.ps1` прошёл: Ruff, mypy,
соглашения, карта кода; клиент 3653 passed/184 skipped, сервер 401
passed/1 skipped. Осталось прежнее предупреждение pytest-qt о
`QCoreApplication`.
Реальное окно Windows и первый ролик на установленной сборке остаются в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md); публикация требует отдельной команды.

## Передача комнаты между Desktop и Gaming Mode — 12.10.2026

Старая установленная версия теряла комнату при переходе: закрытие Desktop
посылало `LEAVE_ROOM`, а служба через 38 секунд запускалась без пропуска
восстановления. При этом хозяин терял роль. Код протокола 20 теперь явно
подтверждает подготовку перехода на сервере, сохраняет закрытый локальный
билет и восстанавливает того же участника в новом процессе. Роль, очередь,
пауза и источник берутся из серверной комнаты. После снимка `ROOM` билет
атомарно обновляется до подтверждения завершения перехода. Обычный выход
отменяет резерв; 15 минут служат лишь пределом для осиротевшего места.
При отказе клиент не входит в комнату под новым именем автоматически.
Протокол 20 несовместим с опубликованным 19, поэтому работающий VPS и
установленные клиенты ещё не обновлялись.

Независимый тестировщик воспроизвёл отказ прежнего пути и проверил обратный
ход: падение до `ROOM`, после записи нового билета и после
`handoff_complete`; также отзыв старого пропуска, срок резерва, паузу,
источник, обычное переподключение и явный выход. Прошли 19 адресных
клиентских и 11 серверных тестов. Основной прогон: Linux Docker — 40
затронутых проверок; `scripts/test.ps1` — Ruff, mypy, соглашения, карта
кода, 3651 passed/184 skipped на клиенте и 401 passed/1 skipped на сервере.
Осталось прежнее предупреждение pytest-qt о `QCoreApplication`.
Живой переход на новой сборке, сон, Decky и команды хозяина остаются в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md); обновление сервера, сборка и выпуск
требуют отдельной команды владельца.

## Причина сдвига меток глав в исходных тестах Deck — 12.10.2026

Два сценария `tests/integration/test_ffmpeg.py` расходились на 0,02 с при
системном FFmpeg 7.1.1: в копии исходников Deck нет `vendor-linux`, поэтому
поиск брал `/usr/bin/ffmpeg`. Тот же полный файл прошёл на том же Deck в
изолированном профиле с FFmpeg 9.0.2 из запущенной AppImage (код 0);
Windows и Linux Docker с закреплённым 9.0.2 тоже проходили. Это различие
тестового бинарника; менять код приложения или допуск теста не требуется.
Проверка готовой AppImage с реальным файлом по-прежнему ведётся в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Изоляция Linux-установщика на Steam Deck — 12.10.2026

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| `--yes --no-launch` пропускал вопрос, но оставлял модальный `kdialog` об успехе; четыре тестовых окна висели после тайм-аутов. Теперь неинтерактивный результат печатается в stdout, ошибка в stderr, графический диалог не открывается. Обычная установка сохраняет подтверждение и сообщение об успехе | коммит с этой записью, `linux/installer/mda-installer.sh` | Отдельный тестировщик: red на прежнем скрипте (подменный `kdialog` блокировал `--msgbox`), green на новом и проверка интерактивного обратного пути. Основной прогон на Deck: 23 адресных проверки установщика/удаления и одна смежная регрессия прошли; `sh -n`, Ruff, соглашения и карта кода прошли. `scripts/test.ps1` недоступен без PowerShell; Linux mypy оставил прежние 28 ошибок платформенных типов в 10 неизменённых файлах. Запуск готового `.run` через Dolphin — в [DEVICE_CHECKS.md](DEVICE_CHECKS.md) |
| Тестовое удаление с временным `MDA_INSTALL_ROOT` вызывало настоящий `systemctl --user stop/disable/daemon-reload` и могло затронуть службу MDA. Теперь изолированное удаление не управляет пользовательским unit; обычное удаление сохраняет прежние действия | тот же коммит, `linux/installer/uninstall.sh` | Отдельный тестировщик: red на прежнем скрипте (три лишних вызова подменного `systemctl`), green на новом, обычный путь проверен. После адресного прогона на Deck unit остался `inactive/disabled`, новых процессов MDA или `kdialog` не было. Предыдущее состояние unit до старых тестов неизвестно; связь с SIGBUS не доказана |

## Локальный API Decky не удаляет сокет живой службы — 12.10.2026

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| После host pytest на Steam Deck служба установленного AppImage оставалась жива, но её `control.sock` исчез: `LocalApiBridge.close()` удалял путь даже без успешного `start()`, а `start()` удалял прежний сокет без проверки владельца. Новый мост проверяет живой Unix-сокет **до** Qt `listen()`, очищает только осиротевший и закрывает только собственный endpoint. Тесты используют временный путь | коммит с этой записью | Отдельный тестировщик: 3 red на старом коде, 4 green на новом; весь `test_local_api_bridge.py` — 16 passed. Основной прогон смежных API/handoff/Decky notice — 31 passed в изолированных HOME/XDG-каталогах; Ruff, соглашения и карта кода прошли. Linux mypy сохранил 28 прежних ошибок в 10 других файлах; полный PowerShell-прогон недоступен на Deck. Одновременный старт между проверкой пути и `listen()` отдельно не моделировали; рабочая служба дополнительно защищена `SingleInstance`. Проверка нового установленного AppImage и Gaming Mode остаётся в [DEVICE_CHECKS.md](DEVICE_CHECKS.md). Этот дефект не доказывает причину проблем перехода 10.10 |

## Выпуск 10.10.2026

По отдельной команде владельца собраны и опубликованы Windows
`1.26.0.119` и Linux/SteamOS `0.4.0.7` в
[`Dilichan/MDA`](https://github.com/Dilichan/MDA/releases/tag/v1.26.0.119).
README открытого репозитория содержит ссылки и SHA-256 установщиков;
локальные хеши совпали. Подписанные `latest.json` и `latest.json.sig`
проверены тем же кодом, которым приложение проверяет обновления. Windows:
Ruff/mypy/соглашения, клиент 3619 passed/158 skipped, сервер 392 passed/1
skipped, живые проверки интерфейса и запуск готового приложения прошли;
Linux: клиент 3619 passed/66 skipped, TypeScript Decky и контейнерная сборка
прошли. Физические проверки Steam Deck/других систем — в
[DEVICE_CHECKS.md](DEVICE_CHECKS.md). Пользовательский VPS не обновлялся по
уточнению владельца; приватные исходники в remote не отправлялись.

## Уборка временных рабочих деревьев и тестов — 10.10.2026

После выпуска проверены и штатно удалены 18 временных Git worktree: 14
рядом с проектом и 4 в `.claude/worktrees`. Два внешних дерева и одно
внутреннее содержали незавершённые материалы: они сопоставлены с основными
проверками и сохранены в трёх Git stash для восстановления при необходимости.
Другие проекты в соседнем каталоге не затронуты. В `tests/regression`
перенесены и тематически названы 55 действующих проверок из каталогов
исторических критиков и `tests/unit`; их сценарии сохранены. Старые пустые
каталоги критиков с кэшем Python удалены. Точных дубликатов файлов тестов не
обнаружено. Полный `scripts/test.ps1` после переноса прошёл: Ruff, mypy,
соглашения и карта кода; клиент **3619 passed, 158 skipped**, сервер
**392 passed, 1 skipped**. Осталось прежнее предупреждение pytest-qt о
`QCoreApplication` в интеграционном тесте.

## Окно ожидания до первого кадра

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| Заставка ждёт первый кадр видимого главного окна; через 10 с без кадра показывает понятный отказ и кнопку «Закрыть MDA», а не исчезает в пустоту. Поздний кадр закрывает её; скрытое или свёрнутое окно не удерживает заставку. Выход после отказа не помечает графику исправной | коммит с этой записью | `aa5f9a0` (`24c2ad4` в отдельном дереве): пять red на старом коде, 19 адресных green на новом, включая QML и возврат кадра. `scripts/test.ps1` 09.10.2026: клиент 3619 passed, 158 skipped, одно предупреждение pytest-qt о `QCoreApplication`; сервер 392 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Физический запуск — в `DEVICE_CHECKS.md` |

## Опрос и ошибки действий в Decky

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| Глобальное окно BrowserView использует постоянную функцию чтения комнаты, поэтому повторная отрисовка панели не перезапускает опрос. Отказы команды и опроса обрабатываются без необработанного Promise, человеку показывается короткое сообщение; подтверждение удаления сервера закрывается только после успеха | коммит с этой записью | `cf6a2a4` (`3505564` в отдельном дереве): четыре новых сценария red на старом коде, 14 адресных green на новом, включая прежнюю проверку единственного запроса при зависшей службе. TypeScript `tsc --noEmit` прошёл. `scripts/test.ps1` 09.10.2026: клиент 3615 passed, 158 skipped, одно предупреждение pytest-qt о `QCoreApplication`; сервер 392 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Живой Gaming Mode — в `DEVICE_CHECKS.md` |

## Запоздалый отказ плеера после смены ролика

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| IPC `FAILED` действующего источника содержит номер его `LOAD`; клиент отвергает запоздалый отказ после нового `LOAD` или `UNLOAD`, но показывает отказ текущего ролика и ошибку запуска до `READY` | коммит с этой записью | `a87e06d` (`9085e19` в отдельном дереве): на старом коде три сценария red, с новым — 98 адресных green; Ruff прошёл. `scripts/test.ps1` 09.10.2026: клиент 3611 passed, 158 skipped, одно предупреждение pytest-qt о `QCoreApplication`; сервер 392 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Проверка с настоящей libmpv — в `DEVICE_CHECKS.md` |

## Удаление своего текущего ролика из комнаты

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| «Убрать мои» снимает текущий собственный ролик и остаток очереди одним действием; чужой текущий ролик остаётся, следующий готовый выбирается автоматически, кнопка обновляется при смене источника. Смысл `QUEUE_CLEAR_MINE` закреплён протоколом 19; файлы освобождаются после подтверждения перехода участников | коммит с этой записью | `508d271` (`78c7ecb` в отдельном дереве): прежний код дал red в трёх серверных сценариях, кнопке и версии; новый прошёл адресные 144 серверных и 73 клиентских проверки. `scripts/test.ps1` 09.10.2026: клиент 3607 passed, 158 skipped, одно предупреждение pytest-qt о `QCoreApplication`; сервер 392 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Живая комната — в `DEVICE_CHECKS.md` |

## Потоки Qt при работе с VPS

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| `VpsInstaller` больше не меняет состояние `QObject` и не выдаёт финальный сигнал из фонового `QRunnable`: пароль очищается до результата, результат доставляется в поток владельца через очередь Qt | `5e4c1aa` | `0ee3444`: оба сценария success/failure были red на старом коде и green на новом; адресные 15 passed. После двух прежних native `access violation` в `Qt6Core.dll` два обычных полных `scripts/test.ps1` 09.10.2026 прошли: каждый — клиент 3587 passed, 155 skipped; сервер 387 passed, 1 skipped; Ruff, mypy, соглашения, карта кода прошли. Точный источник прежнего native падения не доказан; при повторе открыть новую задачу со стеком |

## Установка Linux `.run` при работающем приложении

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| Повторная установка проверяет тот же `flock`, что держит MDA, до замены AppImage; занятый замок даёт понятный отказ, настройки и текущая работа не прерываются, файл замка после аварии не блокирует повтор, новая копия не наследует замок установщика | `ddf3a7c` | `751d799`: red на старом установщике, green на новом; адресные Linux-тесты в Docker — 8 passed. Общий `scripts/test.ps1` 09.10.2026: клиент 3587 passed, 155 skipped; сервер 387 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Запуск `.run` через Dolphin и живое сообщение об отказе — в `DEVICE_CHECKS.md` |

## Компактные приглашения на сервер

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| Desktop выдаёт `mda://join/v1/…`: URL и имя в UTF-8, отпечаток SHA-256 в 32 байтах, контрольная сумма повреждения; старый `mda://join?server=…` и прямой `wss://` продолжают читаться, код комнаты не включён. На примере IPv4 ссылка сократилась со 145 до 102 знаков; кодировка не скрывает адрес от получателя | `64f8e4b` | `e803d6e`: 6 red на старом коде, 104 адресных green на новом; проверены имя кириллицей, отпечаток, повреждения, неверная версия и совместимость. `scripts/test.ps1` 09.10.2026: клиент 3598 passed, 158 skipped; сервер 387 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Android на паузе пока читает прежний формат; возобновление — в `TASKS_OPEN.md` |

## Личный предел папки при текущем ролике

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| В ROOM/SOURCE сервер сообщает владельца текущего ролика; клиент хранит владельца и ревизию, не откатывает их запоздалым ROOM и учитывает играющий свой ролик в пределе 30 перед предложением папки. Две копии протокола и локальная опись — версия 18 на момент исправления; Android остаётся на паузе | `c5f10f6` | `0510fa5`, `44cf180`: старый код red (5 клиентских и 3 серверных сценария), новый код прошёл адресные 107 клиентских и 5 серверных проверок; версия протокола независимо проверена. `scripts/test.ps1` 09.10.2026: клиент 3605 passed, 158 skipped; сервер 390 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Работа с живой комнатой — в `DEVICE_CHECKS.md` |

## Диагностика после тестов 09.10.2026

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| Отчёты DEBUG: выбор защищённого сервера и удаление выбора в настройках, отдельное согласие, снимок каждые 3 минуты без входа в комнату, один внеочередной снимок вместо дублирующего ERROR; журнал плеера следует уровню приложения. Очередь до 60 пакетов/6 МиБ переживает сон, обрыв сети и выход, отдаёт по 4 пакета после 5 секунд простоя с паузой 10 секунд; загрузка и просмотр имеют приоритет. Сервер принимает накопленные 60 пакетов с лимитом 90 на подключение за час | `9d5164e` | Независимые тестовые коммиты `def16af`–`7605698`: обратный ход для фоновой очереди, интерфейса, жизни соединения и серверного лимита; адресные клиентские 31 passed, серверные 18 passed. `scripts/test.ps1` 09.10.2026: клиент 3581 passed, 155 skipped; сервер 387 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Живой приём и выгрузка с VPS — в `DEVICE_CHECKS.md` |

## Закрытие окна без системного трея

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| При недоступном `SystemTrayIcon.available` страница настроек скрывает выбор сворачивания, сохранённое старое значение показывает фактический выход, диалог не предлагает свёртывание; закрытие окна завершает приложение | `9c5ba77` | `e49a713`: живые QML-сценарии и ветка закрытия с обратным ходом на старом коде; адресные 39 passed. `scripts/test.ps1` 09.10.2026 с подробным pytest: клиент 3585 passed, 155 skipped; сервер 387 passed, 1 skipped; Ruff, mypy, соглашения и карта кода прошли. Реальный значок Plasma Wayland — в `DEVICE_CHECKS.md` |

## Исправления после журналов Steam Deck от 06.10.2026

| Задача | Реализация | Независимая проверка и результат |
|---|---|---|
| Аудит выбора звукового устройства Linux после строки журнала «0 устройств»: подтверждено, что Linux не опрашивает опасный `audio-device-list`, а UI показывает «Как в системе» и помечает сохранённое отсутствующее устройство как недоступное; нового дефекта кода не найдено | Существующий код `player.py` и `playback_controller.py`, аудит 09.10.2026 | `tests/unit/test_audio_device.py` проверяет пропуск Linux-опроса, системный вариант и недоступный сохранённый выбор; общий `scripts/test.ps1` прошёл. Проверка живого PipeWire осталась в `DEVICE_CHECKS.md` |
| Синхронизация комнаты: четыре монотонные метки, RTT/джиттер/дрейф, возраст позиции libmpv и BrowserView, ограниченная ступенчатая коррекция, адаптивный ping, общий старт и подтверждённая задержка исполнения; desktop/серверный протокол 17, Android-код сохранён с версией 16 на паузе | `e36bb2d` | Независимые красные ходы: `c5efeeb`, `8a93694`, `81c5f72`, `60a3b61`, `389328b`, `fa73b44`, `e85778a`. `scripts/test.ps1` 09.10.2026: клиент 3558 passed, 155 skipped; сервер 386 passed, 1 skipped, Ruff/mypy/соглашения/карта кода прошли. Физическая точность кадра и звука, нагрузка и p95/p99 — в `DEVICE_CHECKS.md` |
| Плавная адаптивная коррекция скорости: обычный предел ±2,5%, изменение до 0,6% на штатной сверке 500 мс, плавный возврат к 1.00×, учёт тренда и неопределённости, аварийное расширение до ±10% через тот же ограничитель; сохранение высоты тона в libmpv и BrowserView | `ad00f12` | `576d007`: 6 независимых сценариев, на старом коде 6 failed, на новом 6 passed; `scripts/test.ps1` 09.10.2026: клиент 3564 passed, 155 skipped, сервер 386 passed, 1 skipped, Ruff/mypy/соглашения/карта кода прошли. Реальная заметность для зрения и слуха — в `DEVICE_CHECKS.md` |
| Приостановлена активная поддержка Android без удаления исходников и тестов: CI и автоматический выпуск APK отключены, ручной путь сохранён | `ac8c532` | `4be15edd`: независимые сценарии с обратным ходом, desktop-выпуск без APK и сохранённый явный APK-путь; адресные 34 passed. `scripts/test.ps1`: клиент 3531 passed, 155 skipped; сервер 382 passed, 1 skipped. Исходники, Gradle и отдельная сборка остаются в репозитории |
| Комната до 10 участников на сервере, desktop и Android; протокол 16 на момент изменения | `05da516` | `fcec6a1`, `1619376`: независимые тесты границы 10/11, WebSocket, полного состава, обнаружения и размеров кадров; старый код отклонял десятого. `scripts/test.ps1`: 3528 passed, 155 skipped; сервер 382 passed, 1 skipped. `Android :app:testDebugUnitTest` прошёл. Живая проверка — в `DEVICE_CHECKS.md` |
| Глобальные клавиши Plasma Wayland через портал GlobalShortcuts: разрешение, отказ, частичное назначение, переназначение и жизненный цикл сессии | коммит с этой записью | `4cdfcc3`: 8 независимых сценариев с обратным ходом, включая Windows/X11; целевые тесты 70 passed; `scripts/test.ps1`: 3527 passed, 155 skipped, сервер 379 passed, 1 skipped. Живая проверка — в `DEVICE_CHECKS.md` |
| Восстановление после сна Windows/SteamOS: системные события, очередь с partial и ограниченным сетевым повтором, комната, плеер, Decky и безопасное закрытие его сокетов | коммит с этой записью | `b193930`, `c25ae53`, `62aa430`, `44ed2dd`: 25 независимых сценариев и обратный ход; `scripts/test.ps1`: 3519 passed, 155 skipped; сервер 379 passed, 1 skipped; Linux адресные тесты и TypeScript прошли |
| `BrowserPlayer.volume`: снимок Decky перестал падать | `c132df1` | контракт `BrowserPlayer` с контроллером, проверки проекта |
| Скорость после перезапуска плеера, маскировка `player.log`, правило поиска токена и отказ второго запуска | `c3d5b37` | `2b10e2d`, обратный ход по находкам критика |
| Плеер Linux: встраивание настоящего libmpv в Qt `QWindow`, скрытие, геометрия, прозрачность и сквозные клики в X11/XWayland | `72eb44d` | `7b2ad7b`, `9fecbe2`: настоящая libmpv/Xvfb, отказ без XWayland и защита от `QCoreApplication` |
| Ложный переход графики приложения в software при запуске службы или второго экземпляра | `8fafe03` | независимые тесты графической лестницы |
| Ложный EOF при фрагментной докачке ролика | `b5156c2` | `6c55f87`: libmpv 0.35.1, задержка 5 с, 12 с доиграно; старый код дал EOF через 2,29 с |
| Убраны неподдерживаемые `ytdl`, `osc`, `auto-window-resize` у Linux-libmpv | `1ecc128` | `e7b9629` |
| Установленный Decky-плагин можно переустановить и удалить из настроек; кнопка удаления приложения доступна установленной копии | `ce0b5c2` | `8f71ab5`, включая установленный и переносимый AppImage |
| Место удалённой комнаты освобождается сразу | `7481c1a` | `bba9b02`, обратный ход |
| Выгрузка журнала своего VPS по SSH с проверкой ключа и маскировкой | `66eb074` | `71dba07`, проверены отказ, запись и доступ только владельцу |
| Диагностические пакеты с отдельным согласием для каждого сервера и SSH-выгрузкой | `21785a1` | `9621be1`, `8a78f4b`, `d751b75`, `f244835`, `6a9c5fb`, протокол 15 |
| Финальный PATCH своего видео не теряет локальную копию при раннем ответе сервера | `28326ad` | `10078e8`, `1de5e25`: старый код терял копию, новый ждёт ответ; `0a766a8` проверяет числовые метрики PATCH |
| Выход Plasma Wayland закрывает приложение штатно вместо ухода в трей | `051239a` | `0c42043`, обратный ход |
| «Открыть папку журналов» очищает переменные Qt для внешнего `kde-open` | `d30417b` | `c3d5b37`, системные пути Qt сохранены |
| Linux `.run` определяется как ELF AppImage и запускает встроенный установщик | `f4b5ecb` | `06af2ca`: обратный ход, SHA-256 копии, синтаксис shell и MIME ELF |

Кодовая задача Linux-окна закрыта **только в объёме проверенного X11/Xvfb
механизма**. Проверка Wayland — в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).

## Реализованные возможности, вынесенные из старых планов

| Область | Подтверждённая часть | Источник проверки |
|---|---|---|
| Свой VPS | TLS-сервер без nginx, SSH-установка/снятие, проверка ключа хоста, список серверов, приглашение и сверка отпечатка | `server/tests/`, `tests/unit/test_vps_install.py`, `tests/unit/test_servers.py`; старый план в истории Git |
| yt-dlp как внешний компонент | Публичный CLI, обновление компонента, удаление зависимости от внутренних API пакета | `downloader/ytdlp_cli.py`, `tests/unit/test_ytdlp_cli.py`, `scripts/test.ps1` |
| Android-каркас, комната и личный плеер | Kotlin/Compose, протокол комнаты, Media3, полный экран, PiP, восстановление связи | `Android/app/src/test/`, `Android :app:testDebugUnitTest` 07.10 |
| Android-прямые загрузки | HTTP(S), служба, пауза/повтор, файл в `Download/MDA`, экран файлов | `Android/app/src/test/`, `Android :app:testDebugUnitTest` 07.10 |
| Android-обновление | Проверка подписанного выпуска и запуск системной установки APK | `42cbbe8`, Android unit tests |
| Linux-основа | XDG-пути, компоненты, AppImage, служба и локальный API, Decky/BrowserView, режимы запуска | независимые Linux-тесты и проверки Xvfb/systemd |
| Оптимизации | Битовая карта фрагментов, индекс строки очереди, обратный индекс дедупликации, пакетный опрос Decky | измерения и инварианты в [PERFORMANCE.md](PERFORMANCE.md), тесты соответствующих модулей |
| Подготовка открытого репозитория | Лицензия, notice, правила участия и уязвимостей, CI, Dependabot, исключение локальных данных | файлы корня и `.github/`; раскрытие исходников отдельно открыто |

## Исторический полный прогон

На 08.10.2026 после `28326ad`: `scripts/test.ps1` — Ruff, mypy,
соглашения и карта кода прошли; клиент: **3494 passed, 155 skipped**;
сервер: **379 passed, 1 skipped**. Адресные Linux-тесты в Docker/Xvfb
прошли. Проверки реальных устройств — в [DEVICE_CHECKS.md](DEVICE_CHECKS.md).
Результаты последующих прогонов записывайте
рядом с закрываемой задачей, а не обновляйте эти исторические числа.

# Закрытые проверки без изменения кода — 09.10.2026

| Проверка | Подтверждение | Итог |
|---|---|---|
| Раздельные дорожки yt-dlp в комнате | `queue_add_link` передаёт страницу ролика, а `LocalCopy` каждого участника выбирает `bestvideo+bestaudio`, указывает FFmpeg и открывает готовый локальный файл. Существующие 59 тестов `tests/unit/test_local_copy.py` прошли. На короткой живой ссылке выбраны дорожки `133+140`, скачанный файл 744 412 байт содержит H.264-видео и AAC-звук по `ffprobe` | Дополнительные ссылки на видео и звук в договоре комнаты не нужны. Запасной единый формат на этом ролике отсутствует; проверка `checks.formats` поэтому завершилась с 1 отказом из 6, хотя три ступени с раздельными дорожками скачались. Это свойство ссылки, а не дефект склейки. |
| Низкая скорость отправки своего видео на VPS (закрыто 13.10.2026) | Эпизод 06.10: 323 482 527 байт за ~40 минут, десять PATCH 200 без ошибок сервера и нехватки диска. Журналы 10.10 на том же VPS: 546 582 026 и 1 246 058 419 байт за ~81,67 и ~170,02 с (~6,4–7,0 МиБ/с), все 17 и 38 PATCH и контрольные суммы подтверждены | Владелец установил причину прежнего эпизода: низкая скорость интернет-канала. Код отправки не менялся, задача снята из очереди по решению владельца. |
| Фоновый discovery | Таймер desktop/службы — 30 с, один `/healthz` на сохранённый сервер за тик; параллельность ограничена четырьмя потоками, повторный одинаковый запрос объединяется. Decky опрашивает локальную службу примерно дважды в секунду: QAM и глобальное окно по одному разу; это не два дополнительных обращения к VPS. На локальном пустом сервере тело `/healthz` — 393 байта, 30 последовательных ответов заняли в среднем около 0,52 мс процессорного времени на ответ (клиент и сервер в одном процессе) | Базово 2 сетевых запроса в минуту на сервер, или 120 в час; без TLS и заголовков это около 47 КиБ тела в час. Признака существенной нагрузки в такой модели нет. CPU/FPS Decky и расход службы на Steam Deck — отдельный замер в `DEVICE_CHECKS.md`. |

После обновления заметки выпуска `scripts/test.ps1` 09.10.2026 прошёл:
Ruff, mypy, соглашения и карта кода; клиент **3619 passed, 158 skipped**,
сервер **392 passed, 1 skipped**. В клиентском прогоне осталось прежнее
предупреждение pytest-qt о `QCoreApplication` в тесте Linux.
