# Технические договоры MDA

Этот справочник дополняет [основные правила](CLAUDE.md). Здесь нет очереди:
задачи и автоматизация — в `docs/TASKS_OPEN.md`, результаты — в
`docs/TASKS_DONE.md` и evidence. Отдельной очереди ручных проверок нет.
Сверяйте формулировку с кодом и тестами.

## Границы модулей

| Слой | Ответственность |
|---|---|
| `utils/` | Чистые функции, пути, форматирование, процессы через отдельный платформенный модуль |
| `core/`, `config/` | Модели и настройки, без интерфейса и сетевых операций |
| `database/` | Хранение и миграции, без Qt |
| `downloader/` | yt-dlp, метаданные, выбор форматов; без прямого FFmpeg |
| `media/` | FFmpeg и FFprobe; без yt-dlp |
| `queue/` | Задачи и очередь; без разбора пользовательских ссылок |
| `watch/` | Плеер, комната, протокол, часы, передача видео; без QML |
| `ui/controllers/` | Тонкий мост к QML; логика остаётся ниже |
| `ui/qml/` | Представление и действия пользователя, без повторения решений Python |
| `server/` | Самостоятельный сервис на Python 3.10+, без Qt и зависимостей приложения |

Платформенные детали держите в существующем подходящем модуле; перед
созданием нового смотрите `docs/CODEMAP.md`. Низкие слои не должны знать
`sys.platform`, `winreg`, `ctypes.windll` или расположение `LOCALAPPDATA`.
Платформенная возможность может ответить «недоступно»; вызывающий слой
должен показать честный результат.

## Ошибки, журнал, файлы и процессы

- Публикацией файлов владеет `utils/publication.py`: durable rename intents
  записываются до изменения имён, commit — до удаления резервов. После аварии
  bootstrap восстанавливает pre-commit файлы без замены конкурирующего
  пользователя; после commit удаляет только recorded identity-matched резерв.
  Не подбирайте произвольные `.mda-publication-*` по одному имени.
- Внешняя часть конвертации получает inode ownership record до запуска FFmpeg.
  Recovery работает под SingleInstance; CLI `--recover-files` требует
  подтверждённый kernel lease, не создаёт GUI/комнату. Деинсталляторы вызывают
  его до удаления программы/профиля и сохраняют данные при отказе.

- Категория пользовательской ошибки живёт в `downloader/exceptions.py`:
  новое значение `ErrorCode` сопровождается записью `_CATALOG`.
- Пишите в журнал через `logging.getLogger(__name__)` и формат `%s`;
  cookies, пароли, токены и секретные части URL не логируйте. Адрес
  выбранного сервера допустим в журнале и согласованном DEBUG-отчёте:
  владельцу он нужен для диагностики. Экспорт скрывает секреты.
- Логируйте значимые переходы состояния, результат сетевого шага, отказ и
  фактически применённую команду. Частые замеры пишите в `DEBUG` с
  ограниченной частотой; каждую мелкую функцию отдельно не протоколируйте.
  Отдельный DEBUG-снимок на выбранный сервер работает без входа в комнату,
  а его локальная очередь сохраняется до подтверждения или явного отзыва
  согласия с учётом ограничений объёма.
- DEBUG/ERROR snapshot собирается вне вызывающего потока: один active и
  один latest pending, sender отдельный. Зарезервированный ID означает
  запрос; «сохранено» показывается только после fsync/публикации, затем
  отдельно «отправлено». Замена pending сообщает отмену ровно один раз.
  Revoke/purge не блокируют GUI; quit ждёт collector не более 1 с.
  Приоритет очереди, комнаты и DOWNLOADING updater запрещает новый POST,
  но не отменяет уже корректный ACK. Отдельная проверка владельца после
  ACK отсекает quit/отзыв согласия/смену назначения и поздние callbacks.
  Старая outbox повторно очищает текстовые поля при чтении перед POST;
  изменённое тело получает стабильный новый ID, чтобы не конфликтовать
  с прежним телом, для которого потерялся ACK. Файл удаляется после ACK.
  POST использует общий HttpTransfer deadline от DNS до ограниченного ACK;
  отмена привязана к generation владельца, не к обычной занятости трафика.
- Общий UTF-8 обработчик `utils/bounded_logging.py` ограничивает отдельную
  запись и файлы. Decky получает тот же исходник через `build_plugin.py`;
  не заводите независимую реализацию ротации. Второй запуск пишет
  `launch.log`, не дописывая журнал активного владельца.
- При DEBUG `ResourceMonitor` раз в 30 с читает только своё дерево процессов
  через `utils.processes.ProcessSampler`; один worker, максимум 64 процесса,
  без аргументов команд и окружения. CPU — процент одного ядра, RSS — не
  уникальная физическая память. После сна, смены PID или включения DEBUG
  первая дельта неизвестна. INFO прекращает сбор, закрытие обнуляет состояние.
- Снимок содержит UTC, смещение локального времени и случайную метку запуска
  внутри `log_tail`, без расширения сетевой схемы. Выгрузка VPS — читаемый
  TXT и соседний ZIP с полными очищенными JSON, индексом и журналом сервера;
  повторные события можно сокращать в TXT, но не терять в ZIP.
- Путь к данным берите через модуль `mediadl.utils.paths`, а размеры,
  скорости и длительности для интерфейса — через `utils/formatting.py`.
- Внешнюю команду передавайте массивом аргументов. Долгая работа не
  блокирует Qt: рабочий поток возвращает результат сигналом, прогресс
  ограничивается примерно пятью обновлениями в секунду.
- Долгие metadata/probe/cookie операции контроллеров используют `LatestJob`:
  одна активная работа с Event отмены и одна последняя ожидающая. Изменение/
  очистка источника и shutdown отменяют работу и инвалидируют результат;
  нативный child получает отмену, а завершение Qt обрабатывается сигналом.
- Application сначала закрывает приём у всех владельцев через `seal_shutdown`
  без внешних сигналов, затем запускает остановку. `begin_shutdown` не ждёт
  в GUI; `drained` означает фактический выход jobs/pools/threads/child и
  обработку завершающих ACK. До этого QObject владельца не удаляется.
  Qt продолжает обрабатывать события; повторный quit не обрывает барьер.
  Последний settings snapshot подтверждается до закрытия БД в worker.
  Deadline сообщает отказ, не завершение. Application владеет финальным
  lease подтверждённой handoff copy до конца общей очистки; файловая
  публикация отдельно удерживает свою точную копию до physical job exit.
  Контроллеры и сервисы регистрируются сразу после успешного создания,
  до следующего constructor/связывания сигналов. Отказ запуска до Qt exec
  вызывает тот же `Application.shutdown` до fatal dialog и ненулевого
  возврата. Поздний diagnostics callback не создаёт соединение при closing.
- Folder scan/stat/sort, расчёт/очистка кеша и hardware checks выполняются
  вне GUI. Результат относится к поколению выбора; очистка сохраняет
  каталоги задач QueueManager и динамически появляющиеся заготовки комнаты.
  Владельцем финальной уборки task-каталога остаётся QueueManager.
- Linux data/cookies имеют права 0700, импортированный cookie-файл 0600
  с первого байта, включая миграцию прежнего файла; исходник пользователя
  не меняется. Импорт ограничен 4 МиБ и публикуется атомарно.
- GUI-операции cookies используют один LatestJob и уникальный target
  попытки. Выбор меняется только по актуальному результату, успех — после
  settings/cleanup ACK. Cleanup сохраняет текущий и реально durable файлы,
  а также пути ещё публикуемых settings snapshots. После физического drain
  writer последние пути освобождаются; cancel не теряет обязанность очистки.
- Маленький файл состояния, который может одновременно читать другой
  процесс, читается и заменяется через `utils/state_file.py`. На Windows
  замена идёт с POSIX-семантикой и откатом на `os.replace`, чтение — с
  `FILE_SHARE_DELETE`. Ошибки совместного доступа 5/32 повторяются до
  предела-предохранителя. Обычный `open()` и `Path.replace` на Windows
  дают отказ читателя или потерю записи (замер в TASKS_DONE).
  Через помощника идут настройки, доверенные SSH-ключи, карта фрагментов
  и состояние graphics. Журнал падений, публикация скачанных данных,
  обновление компонентов и экспорт отчёта сохраняют свои пути; причины
  записаны в TASKS_DONE.
- Состояние graphics обновляется общей транзакцией под RLock и атомарной
  заменой файла через `utils/state_file.py`. Наборы оформления разделяют Qt font ID по SHA256 байтов;
  новая версия регистрируется до освобождения старой, последний владелец
  снимает ID. [Qt принимает неизменяемые данные шрифта](https://doc.qt.io/qt-6/qfontdatabase.html#addApplicationFontFromData).
- Загрузчик и конвертер публикуют готовые файлы через
  `utils/publication.py`: полная подготовка/fsync до короткой общей границы,
  атомарный no-replace при переименовании, фактический путь в результате.
  Раздельные дорожки имеют общую публикацию с откатом; прежний файл при
  OVERWRITE сохраняется до успеха всего набора. Если внешняя программа
  заняла имя во время отката, её файл сохраняется, прежний восстанавливается
  под видимым уникальным именем. Это не транзакция видимости файловой системы.
  `DownloadWorker.result` доступен после сохранения, terminal-сигнал — после
  уборки: повтор задачи не получает ещё занятую временную папку.
- yt-dlp, FFmpeg и FFprobe запускаются через `processes.popen_owned`;
  владелец освобождает lease в `finally`, включая исключение callback.
  На Windows прежний Job передаётся в CreateProcess через JOB_LIST;
  membership проверяется до resume. Обычные tools и LPAC используют общий
  `windows_process_creation`, без post-hoc fallback; custom Windows factory
  требует явного atomic contract. Ошибка setup завершает Job/child и ждёт
  точный native process handle: cached Popen.returncode не доказывает выход.
  Обычный launcher сохраняет Windows/CPython normalization окружения:
  последняя mixed-case запись побеждает без изменения caller mapping;
  Unicode имена сравниваются средствами Windows, не Python casefold.
  Linux использует наследуемую метку и pidfd, сохраняя принадлежность после смерти лидера.
  Старый PID/PGID сам по себе не разрешает снимать чужой процесс. Qt
  запрашивает отмену, ожидание TERM/KILL/reap выполняется в рабочем потоке.
- Процесс плеера (`PlayerProcess.start`) тоже идёт через `popen_owned`:
  смерть GUI на Windows закрывает Job и снимает всё дерево. Это владение,
  а не песочница декодера. Физическое подтверждение — только
  `processes.retire_owned` в рабочем потоке: Windows ставит
  ActiveProcessLimit=1 (новые члены получают 1816), захватывает exact handles
  списка Job, завершает Job и ждёт каждый handle; ActiveProcesses=0 или
  root.poll ACK не являются. Члены, вышедшие сами до заморозки, отдельно не
  ждутся. Linux держит pidfd каждого процесса с меткой, шлёт SIGKILL и ждёт
  readable; потомок, снявший метку, и смерть GUI для потомков без PDEATHSIG
  вне договора. Отказ оставляет владельца; явный повтор — `stop()` или
  выход, по одному разу на просьбу. `stop()` отменяет запуск, отложенный
  за квитанцией. Плеер держит
  одну квитанцию на exact process в `_release_jobs` (retire + file release);
  PID, диагностика, source leases и новый backend освобождаются после ACK.
- Обложка использует `utils/network.HttpTransfer`: общий срок 30 с,
  максимум 12 МиБ, отмена сокета до заголовков и при чтении тела. Незавершённый
  или превышающий лимит ответ не становится обложкой. Системный DNS имеет
  два общих слота; отменённый lookup удерживает слот до реального выхода
  ОС, а ожидающий worker прекращает ожидание по отмене или общему сроку.
  Числовые IPv4/IPv6 не занимают DNS-slot: ОС обрабатывает их с
  [AI_NUMERICHOST](https://docs.python.org/3.12/library/socket.html#socket.getaddrinfo)
  и AI_NUMERICSERV; отмена и общий deadline действуют до и после разбора.
- Небольшие health/probe используют тот же отменяемый HTTP transport с
  общим сроком от DNS до тела; pin проверяется до HTTP, redirects/proxy
  для этих запросов выключены. Health ограничен 2 МиБ, Range 0–0 требует
  ровно один байт. Discovery отменяет свои workers при удалении/замене
  сервера и выходе; поздний ответ не завершает новую работу с тем же ID.
- Ответы Qt upload API читаются через общую bounded readyRead-границу:
  максимум 64 КиБ, общий срок ответа 30 с. Для PATCH срок ACK начинается
  после отправки тела либо первых заголовков ответа, не от начала большого
  upload. Смена TLS trust сбрасывает connection cache этого publisher;
  запоздалый SSL-callback отменённого reply не меняет текущую проверку.
- Qt HTTP использует общий `services/qt_network.py`: HTTP/2 отключён
  на копии каждого QNetworkRequest, включая redirect и QML thumbnails.
  Оба QQmlEngine получают одну process-lifetime factory до загрузки QML.
  Новый сетевой потребитель Qt должен использовать тот же manager/policy.
- Личное видео имеет одного владельца UploadQueue: общий для её publishers
  pool max1 выполняет подготовку, digest, cache publication и cleanup.
  Standalone Publisher использует тот же lifecycle со своим pool. После
  server ACK sent listeners ещё видят prepared; файловый шаг начинается
  после возврата emit. Queue published(url,title,cached) означает отдельный
  local ACK, не просьбу GUI двигать файл. Current/retiring блокируют новый
  native job до terminal ACK и physical pool exit, включая cancel/leave/quit.
  Публикация держит cache lease до GUI ACK; отмена убирает точный target через
  eviction claim, не из-под читателя. Local-cache отказ не повторяет принятый
  сервером upload. Size snapshot и digest/stat не читаются в GUI; FFprobe probe
  и sample_bitrates используют общий owned/cancellable child. Watch shutdown
  ждёт этот owner до финальной очистки кеша. Сетевой протокол не расширяется.
- Идентичность произвольного HTTP-источника сохраняет scheme, host, port,
  userinfo, path и query; aliases/удаление tracking применимы только к
  известным сервисам. Неоднозначные прежние cache marks не переиспользуются.
  Каждый LocalCopy, worker и handoff имеет собственный идемпотентный lease
  папки; освобождение одного владельца не снимает защиту остальных.
  Cache lookup/touch/stat выполняет существующий fetch worker; queued cached
  передаёт проверенный снимок и lease, устаревший receiver закрывает lease.
  Eviction claim атомарен с приобретением lease, файловый I/O не держит
  общий lock. Runtime/final trim используют один owned LatestJob и physical
  drain. Описи публикуются через unique temp и state_file.replace/read_text,
  подготовка личной копии держит lease до публикации, включая ошибки.
  Handoff copy name использует validated publication snapshot worker, не
  читает диск в GUI; неудавшийся publish partial не даёт готовую копию.
  Discard частичной копии сначала атомарно резервирует прежний registry
  owner/gate без I/O; новый writer ждёт его физической уборки. Cleanup
  obligations живут вне LatestJob closures, release ошибки снимает users.
  Room scope в mark ограничивает deferred unshown sweep прежними комнатами
  данного процесса; новая комната увеличивает scope до внешних сигналов.
- Остановка loopback закрывает все свои принятые сокеты. У живого
  потокового ответа нет deadline на паузу. При заполненной reader-квоте
  новый Range может отозвать самый старый ожидающий reader с закрытой
  входящей половиной TCP: FIN не доказывает полный disconnect. Отзыв
  обрывает конкретный ответ явно, не выдаёт успешный EOF; остальные
  half-close и ожидающие ответы сохраняют точные обещанные байты.
- `server/ruff.toml` настроен на Python 3.10. На сервере перехватывайте
  `asyncio.TimeoutError`, а не встроенный `TimeoutError`: на 3.10 это
  разные классы. Перед развёртыванием выполняйте серверные проверки и
  `vermin --target=3.10- --violations app` в окружении сервера.
- `server/deploy` хранит LF. PowerShell-скрипты хранят UTF-8 с BOM для
  Windows PowerShell 5.1.

- Подготовка установки приложения использует existing owned pool updater.
  GUI выдаёт один атомарный Future permit; pending отменяется при seal/
  deadline, running commit завершается. Busy guard Windows меняется только
  в GUI при permit и возвращается при отказе, если был снят этой попыткой.
  drained ждёт physical worker и installed ACK. Raw AppImage stage убирается
  до release maintenance lease; отказ получить lease не удаляет чужой stage.

- Защищённым билетом комнаты владеет HandoffFile с одним serial LatestJob.
  Prepare ждёт durable ACK в живом Qt loop, не выполняя disk I/O в GUI;
  timeout/отмена не освобождают copy lease до физического выхода работы.
  Read не вытесняет принятый pending write/clear, late callbacks не меняют
  новую комнату. Rotated ticket подтверждается серверу только current ACK
  с той же identity; отказ сохраняет прежние байты. Final copy cleanup
  ждёт file drain, Application отдельно проверяет успех последней записи.
  На платформе без getuid revoke отсутствующего билета
  успешен; Linux ошибки закрытого runtime не превращаются в успех.

## Протокол, комнаты и серверы

Фактическая схема часов, исполнения команд и плавной коррекции описана в
[`docs/SYNC_PROTOCOL_RESEARCH.md`](docs/SYNC_PROTOCOL_RESEARCH.md), медиатракт
и границы оценки его производительности — в
[`docs/PERFORMANCE.md`](docs/PERFORMANCE.md). При изменении этих механизмов
обновляйте соответствующий раздел справочника вместе с кодом.

- `src/mediadl/watch/protocol.py` — источник для
  `server/app/protocol.py`; проверка требует равенства копий. При
  изменении сообщений одновременно обновляются сервер, Windows/Linux,
  образцы кадров и `PROTOCOL_VERSION`. Локальные миграции
  пользовательских данных сохраняются даже при отказе старым клиентам.
- Optional `analytics/v1` проверяется отдельно от core23. Отсутствующая
  capability не мешает комнате. Motion требует согласия и точного
  socket/membership lease;120с/max256 immutable playing окон сохраняют
  прежние source/item/revisions после паузы. Переполнение оставляет gap;
  восстановленное окно начинается от recovery, без backfill.
  Не считайте ранний `set_loaded_revision` доказательством physical LOAD.
- Согласие room analytics отдельно от диагностики, default-off, связано с
  точными адресом и сертификатом через существующий `handoff.server_binding`.
  Смена назначения не переносит согласие/псевдоним. WARN/ERROR отключают
  передачу интервалов, не стирая пользовательскую настройку; INFO/DEBUG
  допускают её после capability и подтверждения согласия на живом lease.
  Local provenance снимка фиксируется до signal delivery. Motion берётся
  из существующих samples точного LOAD, без нового опроса. Сон/transport/
  membership/revoke отбрасывают pending adjacency; сохранённый LOAD после
  resume перепривязывается только к той же комнате/peer/source/copy.
- Room summary записывает существующий ArchiveHandler: bounded
  admission, receipts server/scope/epoch/sequence и monotonic scope maxima
  защищают от повторов и restore. Свои active/together не складываются с
  room-wide viewer/shared; gauge и percentile не суммируются. Производные
  суммы и integer overflow проверяются до связанных SQL writes. Роли —
  время участия, включая паузы; финалы по комнатам не означают уникальные
  источники по всему архиву. Источник условий наград остаётся прежним.
- Owner-снимок читается только через прежний trusted SSH owner. Локальный
  hash SSH-ключа не принимается из remote JSON; public peer bearer не даёт
  этот доступ. `read_owner` использует один SQLite read snapshot и один
  UTC cutoff, не завершает transaction вызывающего. Текущий epoch задаётся
  порядком вставки, а не сортировкой меняющихся часов. Общий pure cleaner
  сохраняет provenance/ограниченные дневные dimensions/histogram counts и
  явно отмечает invalid/truncated; legacy DTO пригоден для показа, но без
  нужной provenance не поступает в durable archive.
- Owner ingestion идёт через тот же ArchiveHandler9: bounded1MiB DTO,
  общий2MiB admission, receipts server/epoch/sequence, lifetime maxima и
  положительные расширения cumulative дневных рядов. Повтор30-day снимка
  не добавляет30 дней заново; известный старый epoch не заменяет текущий.
  Gauge/тариф/профили заменяются, p95 разных окон не складываются. Детали
  выдаются с бюджетом1MiB/100 серверов; агрегаты заранее складываются в
  транзакции writer. Чтение и дополнительные QML details только при
  показанной статистике; инспекция SSH не привязана к чтению dashboard.
- CPU/topology ratios сервера используют общий eligible интервал:
  `eligible_cpu_seconds`, `eligible_socket_seconds`,
  `eligible_reserved_peer_seconds` / `eligible_sample_seconds`. Gap tick
  не добавляет числитель или знаменатель. Legacy CPU/uptime и sockets/
  uptime совместимы только при известном нулевом observation gap; при
  неполном наборе paired counters нельзя подмешивать legacy ряд.
- Optional команды используют `sequenced/v1`: scope точного lease,
  один stream, monotonic sequence и bounded128 receipts/highwater.
  FIFO команд имеет приоритет над summary/interval, согласие не прерывается.
  Аналитика SQLite не владеет исполнением: один lock и прежние core handlers
  изменяют комнату, audit ставится отдельно без ожидания диска.
  Доставка — `lease_at_most_once`, не disk-durable. Unknown outcome
  закрывает stream и восстанавливает соединение; повтор через core запрещён.
  Core fallback разрешён только до отправки, без sequenced capability.
- Обнаружение публичных комнат идёт через `public_rooms` ответа `/healthz`.
  Приватная комната исключается сервером до сборки ответа. Приглашение и
  отпечаток сертификата не заменяют код входа.
- Числовой прогресс скачивания объединяет серверный
  `MemberProgressBroadcaster`: одна ограниченная задача на комнату,
  готовность и срочные события обрабатываются сразу. Не создавайте
  очередь на каждый доклад; при закрытии отменяйте отложенные отправки.
  Общий неизменяемый кадр кодируется один раз для всех получателей,
  индивидуальный ответ сохраняет свои поля.
- Сервер проверяет бюджет неудачных входов до поиска комнаты; окно
  восстанавливает бюджет без продления отказами. Один WebSocket writer
  сериализует кадры, ограничивает ожидающие и transport-байты общим
  бюджетом 256 КиБ и отключает конкретное соединение при отказе доставки.
  Shutdown закрывает также сокеты до HELLO, сохраняя lease обработчику
  до его `finally`. Nginx заменяет `X-Real-IP` во всех proxied API.
- Членством клиента владеет одна модель IDLE/ENTERING/JOINED/RECOVERING/
  LEAVING/CLOSED. После явного выхода старые ROOM/SOURCE/PLAYBACK/QUEUE
  не подтверждают новый вход. Следующий CREATE/JOIN хранится как последнее
  намерение до ответа на отдельный обычный PING после LEAVE: сервер
  последовательно завершает dispatch команд этого WebSocket. Только его
  совпавший PONG снимает барьер; этот обмен не измеряет часы/RTT. Таймаут
  прерывает транспорт. HANDOFF_CANCEL использует такой же барьер перед
  повторным PREPARE. Каждое переподключение создаёт новый QWebSocket,
  callbacks проверяют его поколение. Успешный resume ждёт автоматический
  ROOM/NOT_IN_ROOM от HELLO; handoff требует прежних peer и кода комнаты.
- Сервер коммитит членство, сброс newcomer, барьер, права хозяина и
  отцепление очереди до первого await. Cleanup адресует захваченные файлы,
  не меняя новое членство. Внутренний membership_epoch различает даже
  A→leave→A; идемпотентный JOIN его сохраняет. Перед каждым send writer
  проверяет peer object, epoch, room object и socket lease. Резервирование
  порядка и бюджета исходящих кадров синхронно; HELLO-resume резервирует
  WELCOME+ROOM одной batch двух прежних JSON-кадров до I/O старого сокета.
  Автоматический переход комнаты проверяет её регистрацию, а принятый
  HTTP chunk сохраняет право завершиться после ротации HTTP-токена;
  публикация требует актуальных room/item/reservation после I/O и SHA.
- Приём DEBUG получает допуск до чтения тела: не более четырёх работ на
  сервере и одной на peer, idle 15 с, total 30 с, прежний предел 256 КиБ.
  Запись на диск удерживает допуск до фактического завершения даже при
  отмене HTTP. Удаляемое media остаётся в `room.retiring` до успешного
  завершения дисковой работы; отмена пакета не теряет остальные ID.
- `BUFFER_NEEDED` — просьба участника о запасе, не право управления:
  сервер удерживает собственную позицию и использует общий барьер.
  Запрос привязан к revision/intent; полная копия и неизвестная
  телеметрия не считаются исчерпанным сетевым буфером. Один клиентский
  `AdaptiveSpeed` сохраняет плавность и владеет ограничением темпа.
  Порции загрузки дают нулевой приход между refill. Ограничение ускорения
  действует локально; общий барьер запрашивается при реальной буферизации
  или угрозе исчерпания за время реакции/доставки/исполнения паузы.
  Горизонт коррекции скорости не задаёт раннюю общую остановку.
- `BUFFER_OVERRIDE` привязан к коду комнаты, ревизии источника, `intent`
  и ревизии playback. `start=False` — автоматическое хозяйское исключение
  из барьера без снятия ручной паузы; `start=True` — атомарное исключение
  и общий запланированный запуск. Сервер вычисляет `canStartAnyway` в
  обычном составе комнаты: доступному хозяину либо готовому подключённому
  участнику, пока хозяин disconnected/handoff. Это не передаёт роль или
  `canControl`. Единственный список исключений — `Room.buffer_skipped`;
  он живёт до нового seek/source/drop. Возвращение пропущенного не
  останавливает остальных: его плеер получает актуальную позицию, а прежняя
  частичная готовность не закрывает барьер новой позиции.
- Подключение к своему VPS принимает новый SSH-ключ только после явного
  подтверждения; смена сохранённого ключа останавливает действие до
  передачи пароля. TLS-отпечаток сервера проверяется во всех клиентах
  комнаты и при загрузке файла. Отказ проверки нельзя превращать в
  «продолжить на этот раз».
- VPS installer передаёт владение SSHClient только после успешного connect;
  каждый отказ закрывает клиент. Quit отменяет текущую работу, а закрытие
  канала/Transport выполняет её I/O worker, не GUI. SFTP имеет общий срок
  subsystem/кадра ответа и idle на отсутствие реального продвижения.
  Малое SSH-окно учитывается по фактическим send/recv/WINDOW_ADJUST до
  крупных progress callbacks; повтор того же счётчика не продлевает срок.
  Один watchdog владеет deadline и отменой, отдельный Channel.recv timeout
  с ним не конкурирует.
- Внешний источник комнаты скачивается через принадлежащий попытке
  `watch/public_egress.py`: аутентифицированный SOCKS5h проверяет все ответы
  DNS и открывает только проверенный числовой публичный IP. Следующее
  соединение и redirect проходят ту же границу; TLS остаётся сквозным.
  В выбранных форматах допустимы HTTP/HTTPS, native HLS и DASH. Сетевой
  fallback FFmpeg запрещён, локальная склейка разрешена; конфигурация,
  плагины и переменные окружения не обходят маршрут. Отдельный pinned
  room-server и capability loopback сохраняют своих владельцев транспорта.
  Это защита штатного медиатракта, а не OS sandbox подменённой программы.
  Основание публичного CLI — [yt-dlp: выбор форматов](https://github.com/yt-dlp/yt-dlp#filtering-formats)
  и [сетевые параметры](https://github.com/yt-dlp/yt-dlp#network-options).
- Сервер комнаты считается недоверенным даже после TLS pinning: взлом
  его контейнера не даёт права на cookies, пути, скрипты или команды ОС
  клиента. `WatchController` передаёт `remote_sources=True` общему playback
  владельцу: загрузчик не получает CookieService, а FFprobe принимает
  только однофайловые контейнеры. Политика `media/input_policy.py` общая для
  этого probe и локальных postprocessor inputs yt-dlp. Ссылки HLS/DASH
  разрешает сетевой downloader через PublicEgress; FFprobe/FFmpeg не должны
  повторно разбирать скачанный файл как manifest с новыми источниками.
- FFprobe комнаты (`flat_media=True`) запускается через единый
  `processes.media_probe_policy` внутри `popen_owned`; Job/pidfd, kill/reap
  и release сохраняют одного владельца. Windows — LPAC без
  capabilities/дочерних процессов; Linux x86_64 — native helper с Landlock
  ABI3+, seccomp default-deny, закрытием лишних FD, parent-death kill и
  hard limits. Вход — один regular readonly seekable descriptor; окружение
  очищается до загрузчика helper/codec. Недоступная policy означает отказ,
  не повтор обычным Popen. Helper собирается инструментами упаковки, не GUI.
  Доступные OS/shared ресурсы и metadata-пределы этих механизмов не выдавайте за
  полную секретность файловой системы или изоляцию плеера/FFmpeg.
  Windows probe policy передаёт `ProcessLimits` единственному Job owner:
  общий committed memory512МиБ и user CPU60с на процесс, настроенные до
  assign/resume. Создание потомков probe запрещено отдельно AppContainer.
  CPU проверяет ОС периодически; это не wall timeout/процент загрузки,
  commit — не RSS. Обычные запуски без policy не получают эти квоты;
  explicit unsupported-platform request завершается отказом. Семантика:
  [Job limits](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_limit_information)
  и [committed memory](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information).
- Windows native probe policy выбирает `atomic_job=True` у прежнего
  `popen_owned`: настроенный Job передаётся factory как native `_owned_job`
  и включается в STARTUPINFOEX `PROC_THREAD_ATTRIBUTE_JOB_LIST`. ОС назначает
  Job внутри CreateProcessW, до возврата factory. Owner проверяет членство
  в своём точном Job через IsProcessInJob и только затем разрешает resume;
  отсутствующее членство — отказ, без post-hoc назначения как fallback.
  Job handle не включается в унаследованные stdio handles. Это закрывает
  orphan window при аварии создателя до factory return; обычные tools через
  `popen_owned` используют тот же механизм. Raw/detached Popen в него не входят.
  Контракт Windows10+ — [Microsoft о назначении при создании](https://devblogs.microsoft.com/oldnewthing/20230209-00/?p=107812).
- Каждое Windows native задание с atomic policy получает отдельный
  зарегистрированный AppContainer profile без capabilities. Общая Package
  SID с разными custom capabilities не изолирует kernel process/thread/token
  objects соседних заданий. Durable intent в `recovery/media-profiles`
  сохраняется до CreateProfile; exact non-inherited child handle и profile
  lease передаются прежнему process owner, без второго reaper/watchdog.
  Owner закрывает Job и ждёт physical exit до удаления profile; отказ
  удаления/неподтверждённый выход сохраняет intent для startup/`--recover-files`.
  Recovery ограничен128 записями по4КиБ, проверяет name/signature/PID+birth,
  исключает reparse и сохраняет живых владельцев/children. JSON и TMP одного
  update проверяются вместе: live identity в любой версии запрещает удаление.
  Initial intent резервируется exclusive/fsync до OS allocation; updates
  используют общий atomic state-file replace. Повреждённые/чужие записи
  сохраняются, не дают считать uninstall recovery завершённым. Прямой legacy
  factory без Job сохраняет прежний fixed profile только как старый контракт,
  приложение использует atomic policy. Private sandbox AppData/registry
  пока не имеют disk quota. API — [CreateAppContainerProfile](https://learn.microsoft.com/en-us/windows/win32/api/userenv/nf-userenv-createappcontainerprofile),
  [повтор удаления после отказа](https://learn.microsoft.com/en-us/windows/win32/api/userenv/nf-userenv-deleteappcontainerprofile).
- Windows native creation включает supported LPAC AAPP opt-out attribute,
  без capabilities/fallback. Доступ только через ALL APPLICATION PACKAGES
  закрыт; другие системные grants не означают секретность всего host FS.
  До запуска unique profile получает readonly private filesystem DACL:
  путь только из GetAppContainerFolderPath своего SID, максимум128 объектов
  и глубина8, handle pins без DELETE sharing, отказ при reparse/hardlinks.
  Children seal предшествует parents; Package SID получает FR на файлы и
  FR/FX на каталоги, OWNER RIGHTS RC запрещает implicit owner WRITE_DAC.
  Администрирование сохраняет **actual parent TokenUser**, не object owner
  (им может быть Package SID). Ошибка setup запрещает native launch;
  pins закрываются до CreateProcess, cleanup остаётся у прежнего lease.
  Это только новые owned private files; не обещайте readonly всех OS-private
  областей или hard output byte quota.
  Контракты: [LPAC](https://learn.microsoft.com/en-us/windows/win32/secauthz/implementing-an-appcontainer),
  [private folder](https://learn.microsoft.com/en-us/windows/win32/api/userenv/nf-userenv-getappcontainerfolderpath).
- Частный registry unique Windows profile закрывается до resume, после
  durable child binding. GetAppContainerRegistryLocation вызывается только
  под exact verified child token; обе views и bounded inventory128 keys/depth8
  открываются/пинятся без следования REG_LINK. После checked RevertToSelf
  parent применяет protected DACL children-first: parent TokenUser KA,
  OWNER RIGHTS RC, Package KR. Долгая impersonation не выходит в pool;
  невозможность revert завершает creator даже при отказе logging, прежний
  Job/receipt отвечает за crash cleanup. Никаких guessed HKCU paths/правок
  shared user keys. Отказ convenience API у LPAC не доказывает запрета
  direct registry access; native oracle проверяет реальное чтение и мутации.
  DeleteAppContainerProfile следует REG_LINK (проверено05.11: ссылка A
  удалила корень B). Receipt с child получает `retained` пессимистично
  при binding и теряет его только после полностью пройденного link-free
  обхода и печати. Link, переполнение, любая ошибка обхода, сбой или
  fatal revert до этого — профиль не удаляется ни close, ни recovery;
  grant и receipt снимаются. Отказ до обхода (identity/view) без сбоя
  close удаляет: child не исполнялся, а после печати ссылку не создаст.
  [Registry API](https://learn.microsoft.com/en-us/windows/win32/api/userenv/nf-userenv-getappcontainerregistrylocation),
  [обязательный revert](https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-reverttoself).
- Вывод probe остаётся недоверенным после OS-изоляции. Единственный reader
  `processes.capture_bounded` читает обе binary pipes без reader threads:
  stdout до16МиБ, stderr до64КиБ, один deadline и отмена; превышение завершает
  попытку с kill/reap у владельца. Не запускайте communicate/другого reader
  на этих же pipes. Перед преобразованием JSON проверяются форма,
  bounded collections и диапазоны индексов/размера пакета; повреждённый
  JSON, вложенные значения вместо скаляров и слишком большие числа не
  должны падать в GUI/worker. Лимит байтов не является точным лимитом RSS
  разобранного Python JSON. Сырые полные ответы в журнал не попадают.
- Streaming progress/diagnostic FFmpeg и yt-dlp читаются через общий
  `processes.iter_bounded_lines`: ограниченный readline и bounded tail,
  с явным признаком обрезания. Не используйте `for line in stream` перед
  последующим срезанием: это не ограничивает первоначальное выделение.
  Обрезанный хвост не является progress/stage-командой. Complete counters
  тоже проверяются на finite/qint64 до вычислений и GUI. Отмена, timeout,
  physical reap и release сохраняются у прежних владельцев процессов;
  bounded reader не создаёт второй watchdog или очередь.
- Copy-video/copy-audio remux комнаты без субтитров на Linux использует
  `media_remux_policy` у прежнего FFmpegService/process owner: regular RO
  stdin и исключительно созданный regular RW stdout, разные inode;
  stderr совмещает bounded progress и diagnostics. Landlock разрешает
  запись/повторное чтение только выходного inode, RLIMIT_FSIZE ограничен
  минимумом room ceiling и actual input size с общим запасом контейнера.
  Helper разрешает pthread clone с проверенными flags, но не fork/new
  process/namespaces; clone3 получает ENOSYS для inspectable libc fallback.
  Probe сохраняет запрет потоков. AS/CPU/FD limits не являются отдельной
  квотой количества kernel threads. `/proc/self/fd/1` позволяет faststart
  открыть самостоятельный read description. `fd:` не подходит: FFmpeg
  [повторно открывает URL без options](https://raw.githubusercontent.com/FFmpeg/FFmpeg/n9.0.2/libavformat/mux_utils.c),
  а dup разделяет offset. Linux guard failure не допускает обычного
  повторного запуска. Кодирование использует отдельную `media_encode_policy`
  с собственным CPU-бюджетом и тем же способом передачи файлов.
- Windows copy-video/copy-audio remux без субтитров использует тот же
  `media_remux_policy`/FFmpegService и unique profile/atomic Job. Источник —
  readonly stdin; stdout/stderr — отдельные bounded progress/diagnostic
  pipes. Единственный named output создаётся CREATE_NEW внутри `temp_root`,
  без UNC/ADS/reparse ancestors/hardlinks; parent удерживает non-inherited
  file/directory pins без DELETE share до physical child exit. Protected
  DACL нового файла сохраняет parent administration, OWNER RIGHTS RC
  подавляет implicit owner WRITE_DAC, unique Package SID получает только
  file read/write. Каталог, исходник и runtime ACL не меняются.
  Exact volume/file identity публикуется в прежнем profile intent до grant.
  После physical exit metadata проверяется повторно по исходному pin;
  собственный READONLY снимается по handle до revoke/close, чтобы ошибка
  подготовки не оставила неудаляемый временный файл. Recovery делает тот
  же шаг только после проверки сохранённой file identity.
  После drain удаляется только ACE своей SID из **текущего** DACL: чужие
  ACE и текущий protected flag сохраняются, stale snapshot не возвращается.
  Detectable concurrent ACL change сохраняет intent; API не предоставляет
  CAS против произвольного внешнего WRITE_DAC writer. Recovery проверяет
  identity/reparse/живых владельцев до revoke и profile retirement; замена
  файла не разрешает менять его ACL. Неотозванный grant запрещает успех
  и публикацию через status прежнего resource stack, включая release из
  watchdog. Нет второго owner/reaper. Параметр output ceiling и Job budgets
  **не являются Windows disk quota**: запись в свой output/private AppData
  остаётся отдельной ресурсной границей. Решение владельца 07.11: жёсткой
  byte quota на Windows нет, это принятый предел ОС (Linux — `RLIMIT_FSIZE`
  helper). Append-only fragmented broker отвергнут: без sidx Chromium src=
  до metadata читает почти весь файл через partial gateway. Не выдавайте
  ceiling за защиту от заполнения диска. Windows encoding/player не входят
  в этот этап. API: [OWNER RIGHTS](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/manage/understand-security-identifiers),
  [CreateFile](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew),
  [SetSecurityInfo](https://learn.microsoft.com/en-us/windows/win32/api/aclapi/nf-aclapi-setsecurityinfo).
- Программное кодирование MP4, MKV, MOV и WebM в `DownloadWorker`
  использует одно читаемое медиа и один новый выход в каталоге задачи.
  В Windows H.264 AMF для MP4, MKV и MOV использует общий с подготовкой
  комнаты профиль LPAC с `registryRead`. Выбирается AMD D3D11, кадр
  переводится в NV12 и передаётся устройству после фильтров программы.
  При отказе кодировщика повтор libx264 остаётся в LPAC без capabilities.
  Подготовленный файл доступен для публикации после остановки процесса
  и отзыва прав на временный выход.
- При извлечении скачанного звука с одним входом `DownloadWorker`
  публикует результат из каталога нативной обработки. Локальный
  `ConversionWorker` заполняет inode, зарегистрированный для восстановления.
  Обе ветки проверяют отмену перед публикацией.
- libmpv применяет `SECURITY_OPTIONS` после output/window overrides:
  config/scripts/references/unsafe playlists/cookies отключены. Отказ
  обязательной опции закрывает handle и останавливает запуск; отсутствие
  `load-scripts` допускается только для сборки без script loader. Проверки
  URL/argv и отдельный PID не являются OS sandbox. Защиту от native decoder
  RCE нельзя объявлять готовой без запрета чтения внешних файлов/сети на
  уровне ОС и проверки на каждой выпускаемой платформе. Прямой IP виден
  принимающему серверу; серверный checksum не доказывает происхождение
  медиа при полном контроле сервера.
- Необязательный HTTP `Upload-Finalize: async-v1` отделяет приём всех
  байтов от SHA: final PATCH/status дают202 `state=verifying,size,offset`,
  после commit — URL. Старый запрос без заголовка сохраняет синхронный200.
  Unknown outcome после передачи проверяется GET, prepared-файл живёт до
  подтверждения/отмены/terminal deadline. Частичный durable offset снова
  включает передачу только хвоста. Optional SOURCE.item_id того же item
  подтверждает commit до HTTP ACK; публикация локального cache заканчивается
  до fetch. Без item_id клиент ждёт HTTP ACK, не выдумывает identity.
  Физический SHA удерживает reservation/lock/слот до завершения, даже при
  отмене; QUEUE_REMOVE не блокирует следующий WS PING/CONTROL на чтении диска.
- Поддерживаемый сервер устанавливается одним Docker deployment через
  `server/deploy/install.sh`; systemd — единственный restart owner.
  Persistent данные, readonly root/TLS, nonroot UID, лимиты и bounded logs
  описаны в [договоре deployment](server/deploy/README.md). Host network
  сохраняет host firewall/localhost nginx и не является сетевой изоляцией.
  Не монтируйте docker.sock, home/SSH или host runtime. Операции владельца
  идут через прежний подтверждённый SSH, не через публичный admin API.
- Клиент применяет ROOM/SOURCE/PLAYBACK после общей проверки вложенных
  типов и диапазонов. Размеры ограничены qint64, discovery-счётчики —
  границей 32-битного сигнала. Пустой источник одновременно сбрасывает
  playback, назначенный запуск и удержание DEBUG. У WELCOME есть deadline
  15 с, у подтверждённого PONG — 45–90 с по RTT/джиттеру; начальный ping
  ждёт 8 с, чтобы высокий RTT не вытеснял ответ до первого замера часов.
  Отказ liveness или переполнение Qt-буфера 256 КиБ вызывает один штатный
  abort/backoff, сохраняя намерение восстановления комнаты.

## Журналы, статистика и достижения

- Журналы MDA используются для диагностики, статистики и достижений.
  В настольном приложении и плеере события разрешённого уровня сохраняются
  в `.log` и локальном SQLite-архиве по существующему договору ниже.
  Назначение сбора не отменяет очистку
  секретов, выбранный уровень логирования и согласие на отправку данных.
- При добавлении новой возможности или существенном изменении сценария
  исследуйте, какие показатели и достижения полезны пользователю либо
  владельцу сервера. Рассмотрите сочетания с уже собираемыми показателями:
  результат/время/ошибки/ресурсы, совместный просмотр и восстановление.
  Используйте [каталог](docs/ANALYTICS_CATALOG.md), не создавая второй список.
  Кратко запишите в текущей задаче выбранные показатели, источник данных
  и требуемый уровень логирования либо причину отсутствия полезной аналитики.
  Отдельный отчёт для каждой функции Python не нужен. Согласованная
  реализация ведётся в OPEN/DONE; оценка не означает внедрение всего каталога.
- Для новых аналитических событий определяйте тип/версию, идентичность
  операции, origin, результат и причину, единицы и границы измерения.
  Храните UTC и наблюдавшееся смещение зоны для календаря, monotonic для длительности. Подтверждённое
  исполнение отличается от запроса, повтор — от новой операции, отсутствие
  наблюдения — от нуля. Время в комнате и позиция видео не равны просмотру.
- Долговечные итоги и прогресс достижений обновляйте из подтверждённых
  событий атомарно и без двойного учёта retry/resume/handoff. Переиспользуйте
  существующего владельца БД/агрегатов; не стройте критический подсчёт на
  свободном тексте сообщений. Ротация сырых журналов не стирает накопленный
  итог. Историю без достаточных данных не восстанавливайте предположениями.
- Условиями достижений владеет `core/achievements.py`, записью — общий
  SQLite ledger `database/achievements.py` внутри транзакции существующего
  владельца downloads/playback. Стабильный ID не переиспользуется для другой
  награды. Полученная награда хранит исходную версию условия и доказательство;
  переименование, новый порог, смена уровня и свёртка raw её не отзывают.
  У мигрированной истории без точного момента открытия дата неизвестна.
  Изменение download-условия сопровождается миграцией SQL-триггеров;
  чтение dashboard не является способом записи награды.
- `showAdvanced` фильтрует представление статистики из готового snapshot,
  сохраняя сбор по выбранному уровню. Скрытые особые награды до открытия
  показывают название без условия/процента/доказательства; публичная модель
  не передаёт эти сведения и во вложенном archive. Это игровая условность
  интерфейса, а не защита исходного условия от владельца локального файла.
  Общие uptime/CPU/RSS относятся к группе приложения, а не загрузкам.
  «Общее» стоит первым, группы имеют постоянные ID независимо от порядка.
  График получает сохранённую дневную историю и итоги7/30/90/180/365 дней
  и всего времени. Длинный период укрупняется максимум в60 календарных
  столбцов без потери сумм, с выбором конкретного дня. Выбор дня/периода
  не запускает SQL или сеть. В группе без
  соответствующего ряда данных не показывайте чужой график просмотра.
- Новая награда и durable inbox фиксируются одной транзакцией. У прежней
  истории миграция не создаёт уведомлений. AchievementController читает
  только короткую очередь по событию при видимом приложении, независимо
  от dashboard; ACK и его повтор обрабатывает существующий владелец БД.
  Модальное окно ждёт завершения startup settings ACK и других диалогов,
  а не таймера готовности. Открытые скрытые награды выделены особым цветом
  и знаком; закрытые сохраняют скрытое условие.
- Основные пользовательские достижения не должны требовать DEBUG только
  ради счётчика. Подробные технические показатели могут зависеть от уровня
  или возможностей backend; интерфейс кратко указывает требование и охват.
  Логируйте значимые переходы и результаты, частые измерения агрегируйте
  пакетно с ограниченной частотой. Дополнительный сбор не блокирует GUI,
  не создаёт покадровую запись и лишний сетевой опрос. Новое использование
  данных владельцем сервера требует соответствующего доступа и согласия.

## Локальная база и восстановление очереди

- Функциональные закладки локального плеера хранятся в основной БД,
  отдельно от логов/rollup и уровня журналирования. Один ленивый
  `LocalProgressOwner` владеет stat/hash/SQL, ограниченными запросами и
  coalesced checkpoint. До закрытия БД он дренирует принятые записи.
  PlayerController владеет одним source epoch: до свежего подтверждения
  восстановления нулевая позиция не заменяет закладку. Комната личную
  позицию не использует. Сканирование/отпечатки не выполняются в GUI.
  Device/inode и ограниченный отпечаток содержимого узнают обычный перенос;
  неоднозначное совпадение не возобновляется, same-inode rewrite с новой
  mtime считается новым источником. Отпечаток96КиБ не является полной
  криптографической проверкой файла. Открытие страницы лишь читает прошлую
  папку; воспроизведение запускается при явном добавлении/выборе файла.
- Статистика загрузок принадлежит транзакции истории: миграция сохраняет
  прежние completed, counted-флаг исключает повторный учёт, дневные итоги
  переживают удаление истории. FTS обновляется только при изменении своих
  title/author/platform, а не служебных флагов.
- Локальный архив журналов приложения/плеера использует общий
  `paths.statistics_path()`, отдельный bounded worker каждого процесса и
  транзакции SQLite. Очередь не блокирует GUI; переполнение учитывается явно.
  Каждые100000 сырых очищенных событий одной транзакцией сворачиваются
  в `log_rollups` и удаляются из raw. Сводка сохраняет период, количество,
  объём, распределение уровней и источников; неожиданные источники сверх255
  объединяются в прочие с сохранением общего количества. В сводках тоже
  максимум100000 строк: две самые старые укрупняются без усреднения сумм
  и потери количеств. Тексты свёрнутых сообщений не восстанавливаются.
  Срок давности и искусственный byte cap SQLite не заданы. Лимит RAM
  очереди остаётся отдельным предохранителем; дневные агрегаты переживают
  свёртку. Worker плеера не
  считает время работы повторно. Snapshot читает worker представленной вкладки, закрытие/fatal
  bootstrap освобождают архив; сеть/протокол этот сбор не использует.
  Каталог возможного развития просмотра/комнат/owner-аналитики —
  [`docs/ANALYTICS_CATALOG.md`](docs/ANALYTICS_CATALOG.md); предложения в нём
  не являются реализованными возможностями или второй очередью задач.
- Один `PlaybackObserver` родительского контроллера принимает существующие
  immutable reports native/Browser, не создавая второго poll/child collector.
  INFO учитывает только движение свежей позиции: пауза, seeking, buffering,
  сон, source generation и stale timestamps разрывают интервал. Покрытие —
  union пройденных участков одного открытия; EOF без90% покрытия не досмотр.
  Ключ открытия включает backend; stop инвалидирует его даже при повторе
  URL/generation новым экземпляром. Неотправленный cumulative пакет старого
  открытия сохраняется до приёма и не получает данные нового плеера.
  Прежние дневные playback-итоги и их график используют одну шкалу UTC;
  локальный календарь с offset не смешивается с ними задним числом.
  DEBUG отдельно учитывает buffer/sync/correction и свой знаменатель времени.
  Cumulative id/sequence и feature receipt ID обеспечивают атомарный подсчёт
  в том же SQLite worker без дублей retry/reorder/reopen. Сбор не зависит
  от открытой вкладки; только чтение dashboard/анимации зависят от её показа
  и `Theme.visibleNow`. Уровень логирования управляет сбором и доступностью
  карточек, сохраняя уже накопленные итоги.
- Время в комнате означает собственное подтверждённое воспроизведение при
  членстве, а не доказанный overlap устройств. Owner-снимок — явный bounded
  read-only SSH через существующего владельца VpsInstaller: no polling,
  отдельные INFO/DEBUG поля, неизвестное/неполное не выдаётся за ноль.
  История private комнат и viewer-hours из него не вычисляются.

- Устойчивую идентичность просмотра привязывает общий LOAD-владелец к
  точному player, физическому source, generation и backend. Текущий выбор
  плейлиста/комнаты может опережать LOAD и не является источником ID для
  позднего report. Локальный файл использует готовый ID bookmark, ссылка —
  исходный URL LocalCopy через существующий normalize_url. Пространства
  local/url раздельны; raw URL и путь в content-истории не хранятся.
  Личная история может хранить ограниченный очищенный заголовок; строка,
  похожая на URL или путь, заголовком не становится.
  URL определяет источник, не доказывает равенство всех байтов; повторные
  личные публикации с новыми media ID автоматически не объединяются.
- Schema2 playback сохраняет content_id и отдельное подтверждение финала.
  Schema1 совместима, но её hash временного пути не превращается в content ID.
  В архиве один writer атомарно обновляет receipt, opening totals, content
  union и награды. Source/backend/content/schema принятого receipt неизменны,
  counters/покрытие/финал не уменьшаются. Между открытиями хранится максимум
  4096 интервалов на источник; превышение сохраняет доказанную нижнюю границу.
  Неизвестное/ограниченное медиавремя не выдаётся за повтор. Разный источник
  считается досмотренным один раз после финала и не менее90% покрытия;
  opening milestones и logical sessions не подменяются этим счётчиком.

- Schema3 добавляет logical session/visit и наблюдавшиеся UTC/media
  интервалы с локальным смещением и фактическими языками дорожек.
  Physical LOAD/restart и handoff сохраняют visit только для того же
  подтверждённого источника; явная остановка завершает logical session.
  Монотонные интервалы visit исключают повторный учёт physical owners;
  скачок календарных часов не теряет известное время просмотра, но
  оставляет его календарную дату неизвестной. Не выводите день из времени
  получения пакета. Повторный EOF без новых данных не создаёт записи.
  Подтверждение дорожки приходит из backend, а не из намерения выбрать её.
- Коллекция создаётся явно из плейлиста. Имя/члены и стабильный action ID
  передаются существующему SQLite writer; UI и будущие LOAD связываются
  с коллекцией только после commit ACK и проверки актуального выбора.
  Таймаут означает неизвестный результат; повтор использует тот же ID,
  поздний ACK не меняет новый плейлист. Избранное и открытие recap также
  подтверждаются после commit. Чтение snapshot не выдаёт достижение recap.
  История/календарь/коллекции читаются только для показанной страницы,
  расширенные блоки создаются лениво. Сохранение наблюдений от страницы
  не зависит. Прежнюю историю без этих измерений не достраивайте.

- QueuePersistence сериализует SQL/stat/cleanup/restore вне GUI: bounded
  attempt leases, coalesced state и независимый terminal FIFO. Worker
  получает допуск только по актуальному ACK без изменения пользовательского
  FIFO. History INSERT и удаление queue_state одной транзакцией; failed save
  ставит задачу на паузу, не удерживая следующую durable. Restore сообщает
  фактический count через restoreFinished, история обновляется по
  historyPersisted после commit. drained включает физические download
  workers и выход serial writer; Application закрывает БД после этого.
- AppSettings.save остаётся синхронным для load/migration/standalone.
  Подключённый SettingsPersistence принимает request_save в потоке Qt,
  захватывает immutable SettingsSnapshot и пишет один active/один latest
  вне GUI. committed означает atomic publication; новая ревизия не
  откатывается старым отказом. При закрытии owner принимает последний
  snapshot, прекращает новые запросы и различает drained и saved.
  Конкурирующий финальный sync save при подключённом owner недопустим.
- Миграция 003 разово перестраивает FTS по прежней истории, включая БД
  схемы 2 с пустым индексом; ошибка откатывает миграцию и её номер.
  Повторное открытие не перестраивает индекс. Без FTS поиск использует LIKE.
- MATCH, фильтры, порядок и LIMIT/OFFSET выполняются одним SQL-запросом;
  не собирайте все совпавшие ID в Python или список bind-параметров.
- UPSERT очереди обновляет media_json вместе с названием. `queue/task.py`
  сохраняет сведения для интерфейса без formats/audio_formats, отдельно
  сохраняя разрешение; читает также старое название и прежний локальный
  формат. Перед запуском восстановленной задачи метаданные дорожек
  запрашиваются заново: их подписанные адреса могут истечь между запусками.
- Язык звука — опция конкретной задачи `audio_language`, пустая означает
  выбор источника. Языковой фильтр общий для UI и DownloadWorker в
  `FormatSelector`; он включает совмещённые форматы. Явный выбор не
  подменяется другим языком или произвольным `best` при повторном анализе.
  Старые задачи без поля сохраняют прежнее автоматическое поведение.

## Qt, QML и оформление

- Диалог SSH-операции сохраняет принятую цель до terminal callbacks и
  локальной фиксации результата: пока VpsInstaller.busy, нельзя закрывать
  operation dialog или менять его цель через show. Единственный finally
  освобождает busy последним, после terminal handlers; idle listener вправе
  начать следующую операцию, старый callback после release ничего не пишет.
  Подтверждение ключа SSH относится к текущей операции и остаётся доступно.

- Вызов контроллера из QML может синхронно открыть следующий вопрос.
  До него захватите ID текущего ответа, очистите и закройте старый диалог;
  после вызова не очищайте поля и не закрывайте уже переиспользованное окно.
  FIFO конфликтов имён остаётся в QueueController, без очереди/таймера в QML.
- У QML-свойства не должно быть имени `on` + заглавная буква;
  выражение привязки читает свойства с `notify`, не вызывает методы;
  подпись выпадающего списка получается через `control.textAt(index)`.
- Страница использует `PageShell`; длинное содержимое — `PageScroll`;
  список отдаёт высоту списку. `Card` получает `Layout.preferredHeight`.
  Избегайте циклических якорей. `Text` и поля ввода используют PlainText.
- Для списков с частыми изменениями используйте `QAbstractListModel` с
  обновлением строки на месте. Анимация работает лишь пока видно окно и
  открыта нужная страница. Ползунок — `AppSlider`, иконка — `AppIcon`
  с именем из `Icons.qml`; у наследника `Button` своё имя `iconName`.
- Новое значение оформления появляется вместе в `config/theme.py`,
  `resources/themes/default/theme.json`, `Theme.qml` и `docs/UI_KIT.md`.
  В QML нет случайных числовых цветов, отступов и кеглей; неполный набор
  перекрывает встроенный, ошибка набора возвращает встроенный без пустого
  интерфейса. Материалы дизайнера описаны в `docs/UI_KIT.md`.
- Регистрация Python-синглтона QML происходит до первого движка;
  `notify` свойства контроллера принадлежит его собственному классу.
  Функцию QML из Python вызывайте атрибутом, не `invokeMethod` с `bytes`.
  Прозрачность *окна* не анимируйте.
- Задача `QThreadPool` создаётся с `setAutoDelete(True)`: PySide делает
  пул Python-родителем задачи при `start()`, и с False она жила бы до
  разрушения пула со всем, на что ссылается. Пока работа идёт, ссылку
  держит владелец; после `start()` с задачей допустимы только
  Python-атрибуты. Снятие до старта — `utils/threads.take_queued`, голый
  `tryTake` и `setAutoDelete(False)` запрещает `scripts/check_conventions.py`.
- Поток, созданный Qt или libmpv, получает `threading._DummyThread` при
  первом `current_thread()`, `logging` или `join`. На Python < 3.13 его
  удаление при смерти потока обеспечивает `utils/threads.py`, перенос
  CPython gh-114423. Он ставится импортом `mediadl` до первого потока и не
  тянет Qt. Не храните объект чужого потока дольше задачи и не обходите
  `threading._active` своим кодом.
- Видимое состояние задачи не заменяет владение исполнением. Менеджер
  держит слот до terminal после release файлов/процессов, включая Remove;
  работник получает снимок входа. Сигналы и отложенные повторы проверяют
  конкретную попытку перед изменением модели. Получатель QObject принадлежит
  GUI-владельцу и не держит сильной обратной ссылки на него: disconnect
  сам по себе не отменяет уже поставленные в очередь события.

## Плеер, Linux и SteamOS

- Удержанием экрана/idle sleep владеет один `PlaybackInhibitor` приложения,
  общий для личного плеера и комнаты. Фактический play включает его,
  pause/end/suspend/quit освобождают. Windows использует continuous
  system/display state GUI-потока; Linux — асинхронные private D-Bus
  connections и login1 idle FD с generation guard. Ручной сон не запрещён,
  системные планы питания не меняются. Это не отдельный polling-процесс.
- При встраивании ASS/SSA в MKV сохраняйте native ASS, включая PlayRes,
  стили и координаты; преобразование в SRT меняет размер/положение текста.
  MP4 mov_text не выражает весь ASS: его нельзя выдавать за точное
  сохранение оформления. Наложение libass сохраняет оформление ценой encode.
- Decky проверяет типы TypeScript7 (`typescript-native`); Rollup пока
  требует compiler API TypeScript6 (`typescript`). Оба — только dev tools,
  в plugin bundle не входят. Не подменяйте API package на native7 до
  поддержки API в Rollup и независимых frontend harness.

- Gaming RoomWindowHost один применяет playback snapshots; QAM подписан
  на тот же store и отправляет явные действия. Effect панели не повторяет
  fullscreen из старого render после exitRevision. Положение — четыре угла
  BR→BL→TL→TR в existing localStorage; прежние edge centres нормализуются
  top→TR/bottom→BR/left→BL/right→BR без потери размера.
- Экранные команды, события и сохранённая геометрия используют единицы
  backend: физические Windows Win32, логические Linux QWindow. QScreen в
  Windows сохраняет физическое начало монитора: DPR применяется к размеру
  и локальному смещению рабочей области, не к началу экрана. DPR буфера
  render API не меняет договор геометрии. Сортировка плейлиста сохраняет
  отдельные UUID повторных файлов и текущий элемент.
  Windows player-host явно выбирает Qt `offscreen`. Окном, D3D11 и WASAPI
  владеет mpv. До Qt host устанавливает per-monitor DPI, а реальные bounds
  и рабочие области берёт из `EnumDisplayMonitors` и `GetMonitorInfoW`.
  Общие расчёты overlay работают с этими прямоугольниками. При показе
  Win32-окно получает `HWND_TOPMOST`, затем `HWND_TOP` без активации.
  На Windows сохранённое положение не отключает формат кадра: после READY
  положительные dwidth/dheight задают высоту по текущей ширине, сохраняя x/y
  в пределах подключённых экранов. Окно может лежать на стыке мониторов:
  покрытие проверяется объединением рабочих областей, а не их bounding box.
  Уже правильный размер не даёт повода менять выбранное положение.
  Drag и fullscreen откладывают подгонку до отпускания/
  выхода, повтор GEOMETRY проверяет итоговый rect даже при прежнем aspect.
  Linux сохраняет прежний договор ручного прямоугольника.
- После READY IPC подтверждается STATE даже без файла/на паузе и APPLIED
  при командах; предел тишины/отсутствия прогресса 10 с, буфер 256 КиБ.
  Отказ использует общий bounded restart, suspend подавляет liveness,
  resume заменяет процесс. Сокет освобождается своим владельцем через
  abort/deleteLater; callback старого соединения не закрывает новое.
- Транспорт IPC плеера — частный дуплексный канал на stdin ребёнка
  (`player_channel`), без TCP-порта и слушающего имени; argv
  `--player-host stdio <пропуск>`. В Windows родитель до открытия каналов
  добавляет абсолютный путь выбранной libmpv. При недоступном файле запуск
  прекращается, а ребёнок с переданным путём загружает только этот файл.
  Linux — AF_UNIX socketpair; Windows —
  одноэкземплярный overlapped pipe со случайным именем, без удалённых
  клиентов, DACL только владельца; родитель сам открывает клиентский конец
  и требует свой PID у клиента. Обе стороны принимают descriptor через
  `QLocalSocket.setSocketDescriptor`; stderr — диагностика. Ребёнок первым
  делом забирает канал и ставит stdin на NUL.
  Каждый запуск получает новую пару и пропуск; потерю канала и неверный
  HELLO не переподключают, а снимают процесс общим restart. Это подготовка
  к OS-изоляции, не сама изоляция: процесс того же пользователя может
  дублировать handle.
  Windows LPAC принимает контракт плеера с двумя явными duplex pipe на
  stdin/stdout и отдельным stderr на запись. Перед наследованием factory
  проверяет фактические READ_DATA и WRITE_DATA на обоих pipe handles.
  Запуск требует atomic Job и сохраняет no-child policy.
- Actual self-exec выбирает `--player-host` до импортов основного GUI,
  bootstrap/installer и доступа к профилю. Programmatic main использует тот
  же dispatcher; обычные module exports сохраняются. До Qt child ставит
  только собственную mitigation policy, FPSMonitor blacklist/scan ведёт parent.
- Байты native-плеера идут по отдельному private pair на stdout, который
  ребёнок также забирает и ставит на NUL до libmpv. `player_media` владеет
  bounded binary protocol:64 зарегистрированных источника,8 stream readers,
  один READ до1МиБ на stream, opaque случайный ID. Только родитель выбирает
  пути/свой ChunkStore; ребёнок не передаёт их и не просит сетевой fetch.
  FileSource открывается readonly с разрешением publication/rename;
  FragmentSource и HTTP gateway пользуются одним `read_available`, дырка
  ждёт durable chunk, а не становится EOF. Gateway остаётся BrowserPlayer.
  Metadata/sidecar discovery идут в LatestJob; epoch отбрасывает старый
  результат. Новый LOAD содержит каталог IDs; native host отказывает
  raw URL/path и выключает sub/audio/cover autoload, sidecars выбирает parent.
  Unicode/длинная подпись sidecar не исключает выбранный файл: wire tail
  заменяется коротким ASCII hash с прежним extension, URL regex не расширяется.
  Подтверждение прошлого файла не освобождает lease нового: нужны READY
  текущего LOAD, idle metadata job и physical ACK отменённых byte readers.
  Общий выход плеера дополнительно ждёт весь broker, не один root process.
  Failed close сохраняет ресурс и не повторяется от periodic READY, чужого
  READ/CLOSE или EOF; новый явный revoke/close вооружает одну попытку.
  После запроса QUIT родитель принимает EOF медиаканала на границе кадров
  как штатное закрытие. Неожиданный EOF и обрыв внутри кадра остаются отказами.
  `mpv_stream_cb_add_ro` требует API1.106+ с поддерживаемым ABI, callbacks
  не вызывают libmpv, cancel не блокируется на write; их ссылки живут до
  возврата terminate_destroy. Ошибка чтения не считается окончанием видео.
  Это ограничение входного интерфейса; до OS policy native RCE всё ещё
  имеет полномочия host process. Trusted diagnostic `MpvPlayer` вне host
  сохраняет прямой local-file режим, production host всегда получает client.
- Диагностика native-плеера идёт по унаследованному stderr pipe. Child
  не создаёт файловый обработчик или ArchiveHandler; обычный журнал и БД
  записывает только родитель с фиксированным logger origin и своим временем.
  Это удаляет writer из child, но само по себе не запрещает ему доступ к
  файлам: для защиты от RCE нужна отдельная OS policy. Qt в windowed Windows
  направляется в этот же pipe через QT_FORCE_STDERR_LOGGING до импорта Qt.
  Поток читает прежний владелец процесса без worker/ожидания EOF; закрытие
  exact stream подтверждается до drained/restart. Под давлением допускается
  явный bounded drop диагностики, но не неограниченная очередь или file fallback.
  IPC обеих сторон ограничивает Qt buffer до чтения, размер chunk и batch,
  число байтов/кадров за секунду и pending write. Продолжение чтения одно на
  current connection; прежний callback не работает с новым socket.
- Доклад плеера применяется целиком до публичных сигналов. LOAD (даже тот
  же URL до socket), unload/seek/suspend/retire инвалидируют оставшуюся
  публикацию; volume/speed не теряют законный ready/EOF. Browser HTTP
  передаёт один latest доклад в Qt с повторной проверкой source/command.
  Контроллер принимает сигналы только exact current player через QObject
  receiver: queued событие снятого владельца не управляет новым плеером.
- Обычный stop/leave использует тот же `begin_shutdown`/`drained`, что и quit:
  GUI не ждёт PID, socket или file-release. Новый current proxy хранит
  последний LOAD, но начинает native/HTTP backend только после physical
  drain прежнего. Lease закрепляется за точным источником при LOAD;
  обычный APPLIED не освобождает прежнюю копию. Её освобождает готовность
  нового источника либо фактическое завершение backend и release jobs.
- Локальный плеер на Windows и Linux использует общий договор частного канала управления; процесс
  libmpv отвечает кодом возврата, а не только последним запрошенным
  состоянием. Запоздалый доклад не перезаписывает команду с более новым
  номером. У `watch/fragmented` карта обещает только сброшенные на диск
  байты; ранний EOF во время докачки недопустим.
- Plasma Wayland — основной сеанс SteamOS Desktop Mode. XWayland нужен
  управляемому Qt `xcb`-оверлею для прозрачности и сквозных кликов;
  активный Linux-плеер рисует через render API libmpv без `wid`.
  `DISPLAY` сам по себе не признак X11-сеанса.
  `XGrabKey` управляет лишь X11-сеансом; глобальные клавиши Wayland
  требуют портала GlobalShortcuts. Xvfb не доказывает работу в KWin
  Wayland, gamescope или на Steam Deck. Практические границы описаны в
  [памятке разработчика](docs/STEAM_DECK_DEV.md).
- В Gaming Mode служба, Decky, BrowserView и собственный ярлык плеера
  проверяются отдельно. Внутренние API Steam меняются: отказ должен быть
  виден человеку. Совместимость проверяет доступный автоматический smoke;
  отсутствие стенда фиксируется как ограничение, без ручного gate выпуска.
  Установка плагина подтверждает файлы на диске; success-диалог и настройки
  явно просят перезапустить Steam. Закрытие диалога не повторяет установку,
  обновление загруженного frontend не объявляется по package.json.
- Локальный API Decky удаляет только осиротевший Unix-сокет после проверки;
  `close()` не владеющего сокетом экземпляра не трогает живую службу.
  Ответ `app.quit` дописывается через штатное завершение QLocalSocket до
  выхода Qt; возврат из `write()`/`flush()` не доказывает завершение
  асинхронной записи Windows named pipe. Таймер ограничивает только отказ.
  Регрессионные проверки API на Steam Deck используют временный
  `XDG_RUNTIME_DIR`, не пользовательский сокет службы.
- QAM использует родные SliderField/ToggleField/TextField Decky для всех
  регулировок и ввода. Громкость и размер показываются одинаково в процентах;
  одна shared volume intent очередь живёт в status store и не создаёт RPC
  на каждый промежуточный шаг. Навигация и границы описаны в STEAM_DECK_DEV.
- Локальный API4 согласуется между bridge, backend, frontend и
  `scripts/deck_state.py`. `hello` возвращает только api/version; `state`
  содержит whitelist DTO и страницы downloads6/servers10/rooms20, выбранный
  сервер передаётся отдельно. Весь JSON с newline ограничен 1 МиБ.
  Общий frontend store имеет один опрос для QAM и окна комнаты: ошибка
  сохраняет last-good, валидная пустая комната закрывает окно. QAM читает
  statusLabel/stageLabel/progress/speedText/etaText модели.
- Установка/удаление Decky проверяет абсолютный срок при каждом чтении/
  отправке кадра, включая ping и частичные блоки. Token HTTP имеет общий
  срок 3 с и предел 4096 байт; отказ не оставляет своё соединение открытым.
- User-unit службы AppImage при остановке сначала завершает главный
  процесс (`ExecStop` с `$MAINPID`), а FUSE-демон образа и прочее cgroup
  гасит после него: одновременный SIGTERM роняет MDA с SIGBUS.
- Linux `.run` — ELF AppImage с установщиком внутри. Пользователь получает
  `.run`; AppImage и архив Decky являются техническими файлами обновления.
  Artifact/integration проверки запускаются штатными платформенными
  сценариями. Наблюдения пользователя о MIME, Dolphin, звуке, сне,
  оверлее или плагине становятся задачей только при конкретном дефекте.

## Выпуски и безопасность обновления

- Текущий выпуск содержит Windows-установщик и Linux `.run`.
  Общий код лежит в `src/mediadl`; результаты сборок — в каталогах
  соответствующих платформ. `packaging/components.json` — источник
  списка компонентов. FFmpeg, Deno, yt-dlp и libmpv поставляются с
  приложением; отсутствие компонента даёт понятный отказ.
- Обновление компонентов загружает только выпуск с проверенным SHA-256
  по HTTPS, ограничивает размер и распаковку, проверяет пригодность для
  MDA, публикует файл атомарно и возвращает поставочную версию при
  отказе. Закреплённые libmpv и yt-dlp не обновляются на лету; прежний
  cached override такого компонента удаляется существующим updater.
- yt-dlp собирается штатным upstream `bundle.pyinstaller` через
  `scripts/build_ytdlp.py`; точные исходники и wheels закреплены SHA в
  `packaging/ytdlp-build.json`. Optional curl_cffi исключён из-за native
  Brotli; это отключает browser impersonation. Изменение этого ограничения
  требует проверки всего native closure, а не только Python binding.
  Linux сохраняет SecretStorage/Jeepney и криптографические зависимости
  для чтения cookies браузера из keyring; CFFI само по себе не означает curl.
  Публичный component release сохраняет оба бинарника, SHA, lock, provenance,
  точный использованный рецепт и лицензии. Более поздняя правка сборщика
  не меняет исторический recipe SHA. Такой выпуск имеет `latest=false`,
  чтобы не подменить последний выпуск установщиков MDA.
- Сетевой worker обновления отменяется при shutdown; DNS, заголовки, тело
  и HTTPS-only redirects разделяют общий срок HttpTransfer. Неполный
  установщик удаляется, поздние результаты не запускают установку.
  Фоновая проверка и уборка update-кеша не выполняются в GUI.
- Удаление/замена Windows принимает только подтверждённый exit процесса:
  TIMEOUT/WAIT_FAILED/Access denied запрещают продолжение. Linux uninstall
  удерживает тот же flock/inode профиля до конца destructive steps;
  purge сохраняет пустой lock-файл, а MDA_INSTALL_ROOT не управляет
  службой обычного профиля.
- Linux install/uninstall и прямое обновление AppImage владеют exclusive
  flock `.mda-maintenance.lock` профиля до физической остановки/commit.
  Decky держит shared lease на весь допущенный recovery; при maintenance
  не вызывает start/fallback. Исчезновение владельца освобождает lease,
  таймаут захвата означает отказ. При purge сохраняются оба lock inode.
  Raw AppImage передаёт fd detached waiter без разрыва владения; тот ждёт
  старый PID и закрывает fd перед exec. Для fd>=10 нужен `/bin/bash`,
  наличие проверяется до замены образа; путь передаётся positional argument.
- Windows и Linux vendor проверяются по identity закреплённой описи и SHA-256
  извлечённых файлов: общий scripts/vendor_integrity.py используется
  fetch и spec, включая -KeepComponents. Stamp создаётся после сверки
  архива; наличие файла само по себе не доказывает готовность компонента.
  Publisher использует тот же streaming SHA helper.
- `packaging/security-constraints.txt` задаёт минимальные исправленные
  версии разрешаемых зависимостей сборки; он не добавляет необязательные
  пакеты в приложение. `scripts/audit_dependencies.py` строит отдельные
  inventories фактических desktop/server/build зависимостей и встроенных
  библиотек проверенного yt-dlp. Security CI проверяет обе платформы и
  сохраняет JSON; известные уязвимости дают отказ, не молчаливое исключение.
  Python inventory не является проверкой всех native/Qt библиотек.
- На POSIX новый ключ выпуска создаётся exclusive 0600 в своём каталоге
  0700 до записи первого байта; загрузка существующего ключа проверяет
  тип, владельца и private modes. Проверки используют только временный ключ.
- Опись приложения подписывается ключом Ed25519, совместимым с уже
  установленными копиями. Установку новой версии начинает только
  согласие человека. `packaging/release.json`, версия Linux,
  заметки выпуска и протокол синхронизируются при соответствующей
  правке; номера сборок ставят скрипты, не агент вручную.
- Вытаскивать секреты из машины сборки, добавлять их в git или в
  документацию нельзя. Проверенные установщики можно собирать и публиковать
  по действующему разрешению владельца. Обновление VPS и отправка исходных
  коммитов в remote требуют отдельной команды (см. `CLAUDE.md`).
- `Dilichan/MDA` содержит исходники и выпуски. На машине сборки рабочая
  копия находится в `MDA_git`. README ведёт на последний выпуск, а
  publisher добавляет ссылки на установщики и SHA-256 в заметки выпуска.
  Публикация установщиков выполняется через GitHub Releases без коммита
  и push исходников.
- Публичная история исходников начинается со снимка. Для проверок,
  ссылающихся на старые коммиты, используйте приватную историю проекта.
  Перед публикацией дополнительных refs из неё проверьте их на секреты,
  личные данные, авторские адреса и лицензии включённых файлов.

## Проверки и скорость

- **Только автоматическая приёмка.** Не добавляйте ручные device-checklists
  и не ставьте выпуск в ожидание человека. Переиспользуйте существующие
  unit/integration/packaged сценарии; реальный дефект покрывайте регрессией.
  Проверка недоступного оборудования сообщает skip и границы покрытия,
  но не создаёт ручную задачу. Физический gamepad, несколько мониторов,
  окружение Steam и качество на слух уточняются по обратной связи/журналам,
  если автоматический стенд их не воспроизводит. Результаты — в DONE/evidence.
- **Единица проверки — пакет модуля.** Если открыто много связанных задач,
  исправляйте их вместе в одном модуле или вокруг общего договора. Не нужен
  отдельный тест каждой функции, отдельный запуск или полный цикл на каждый
  пункт. Не связывайте независимые модули ради большого пакета; P1 не должны
  ждать несвязанных P3. Одиночная задача следует тому же порядку.
- До правок запишите в открытом реестре состав пакета, исходную ревизию и
  краткое соответствие «задача → проверяемый сценарий и ожидаемый результат».
  Один сценарий может покрывать несколько задач. Независимый тестировщик
  готовит проверки поведения и отказов параллельно реализации; основной
  агент исправляет код и не меняет тесты. Заглушки соблюдают договор
  настоящей библиотеки, включая задержку и отказ; не пишите тесты,
  повторяющие внутреннее устройство каждой функции.
- **Один red/green на пакет.** Независимый тестировщик проверяет новые
  сценарии на исходной ревизии и затем выполняет общий прогон исправленного
  модуля: новые проверки, существующие регрессии и затронутые границы.
  Обратный ход входит в этот цикл; повторять его отдельным запуском для
  каждой правки не нужно. В отчёте должно быть видно, какой результат на
  старом коде доказывает каждый закрываемый дефект; одного случайного red
  для всего пакета недостаточно. Для новой возможности докажите отсутствие
  требуемого поведения на исходной версии. Статический риск, который не
  удалось воспроизвести или проверить напрямую, не закрывается общим green.
- Для функций, которые могут работать одновременно, одной проверки по
  шагам недостаточно. Независимый тестировщик запускает взаимодействующие
  части пакета в **одном изолированном окружении** с общими нужными им
  ресурсами. Меняет порядок затронутых действий, например: вход/выход из комнаты,
  воспроизведение, загрузка, ручная команда, DEBUG-отчёт, обрыв/возврат
  сети, сон и завершение. Незатронутые сценарии не добавляются автоматически.
  Действия могут приходить во время незаконченной операции; проверяйте
  конечное состояние, отсутствие потери/дублирования работы и приоритет
  трафика. Журнал событий и контрольные точки позволяют повторить гонку;
  при случайном порядке сохраняйте seed.
- Нативные проверки шрифтов/рендера требуют QGuiApplication с самого
  начала процесса. pytest-qt не повышает уже существующий QCoreApplication;
  используйте изолированный child с настоящим Qt и прежними assertions.
  Взаимодействующие владельцы одного сценария остаются в общей среде child.
- Windows LPAC rights oracle — общий нативный C helper из `tests/fixtures`,
  собираемый через `tests/integration/windows_native_oracle.py` в корне
  канонического запуска. `MDA_ZIG` задаёт абсолютный путь к заранее
  проверенному portable Zig (либо `zig` доступен в PATH); pytest ничего
  не скачивает. Компилятор не входит в продукт; его cache принадлежит
  runner. Отсутствие компилятора — явный skip, не доказательство изоляции.
  Managed CLR oracle не заменяет native actor: LPAC может отказать до Main;
  ради теста запрещено давать доступ ко всему .NET/Windows или capabilities.
- Unit-тесты сохраняют отдельные временные данные ради точной диагностики.
  Общим должно быть окружение **участников одного интеграционного
  сценария**, а не профиль человека или глобальное состояние всех тестов.
  Совместный сценарий затронутых пересечений входит в проверку пакета;
  отдельный стенд на каждый его пункт не нужен. На границе затронутого
  пакета выполняются автоматические интеграции и доступный packaged smoke;
  свежие результаты на том же коде переиспользуются. Версия, условия и
  непокрытая физическая среда указываются в отчёте, без ручной очереди.
- До запуска тестировщик настраивает очистку в существующем платформенном
  сценарии: Windows — `scripts/test.ps1`, Linux Docker —
  `scripts/test_linux.ps1`, Steam Deck — `scripts/deck_check.sh` через
  `scripts/deck_remote.ps1`. Адресные проверки передавайте этим сценариям
  аргументами; не размножайте одноразовые файлы запуска и уборки. Каждый
  запуск получает свой временный корень и изолированные `HOME`/`XDG_*` либо
  `TEMP`/`TMP` там, где это применимо. Сценарий регистрирует очистку до
  создания тестовых данных, выполняет её при обычном выходе и прерывании,
  а следующий запуск находит оставшееся после аварийного завершения.
  Удалять можно только собственный подтверждённый корень неактивного
  запуска после проверки абсолютного пути; работающие процессы, данные
  человека, установленная MDA и чужие временные каталоги не затрагиваются.
  Тестировщик проверяет отсутствие своих процессов и файлов после прогона.
- Живые проверки `checks/` изолируют себя сами: `checks/common.py` первым
  импортирует `checks/sandbox.py`, до любого модуля MDA. Тот направляет
  HOME, USERPROFILE, APPDATA, LOCALAPPDATA, `XDG_*`, TEMP и
  `MDA_INSTALL_ROOT` в свой подписанный каталог
  `<TEMP>/mda-check-runs-v1/run-*`. Portable-режим и уже открытая SQLite —
  явный отказ. Уборка закрывает Qt, SQLite и журналы до удаления; её отказ
  делает итог проверки ненулевым. Следующий запуск убирает только
  подписанные каталоги мёртвых запусков; прежние `mediadl-check-*` в TEMP
  автоматически не удаляются. `checks.leaks` без аргументов гоняет
  настоящий плеер на `tests/media/mda_room_sample.mp4` и локальную загрузку
  с отменой; несостоявшееся ожидание круга — отказ, а не пустой замер.
  Прямо созданные owners регистрируются в cleanup сразу после создания;
  до удаления файлов нужен shutdown/drained, а не busy/fetch-only счётчик.
  Для begin_shutdown/drained уже есть checks.common.register_shutdown_cleanup;
  возвращённый closer используют и перед финальными метриками.
  Локальный checks.server также использует sandbox для обеих папок данных;
  отсутствие соединения не подтверждает конкретную ожидаемую причину отказа.
- Runner Deck запускает каждый файл под `scripts/deck_check_session.py`.
  Supervisor — лидер своей сессии и subreaper: после выхода pytest он
  завершает оставшихся потомков (TERM, затем KILL), включая отсоединённых,
  и лишь затем отдаёт каталог уборке. `deck_remote.ps1` доставляет его
  вместе со сценарием. Допустимы файлы `tests/{unit,integration,manual,regression}`
  без абсолютного пути и `..`. Smoke gate сборки Windows требует отметку
  готового окна, код 0 второго запуска и новую запись активации у первого
  экземпляра; иначе упаковка запрещена.
- Штатный прогон тестов не показывает окна человеку. Настоящий процесс
  плеера (`--player-host`) unit-тесты на Windows не запускают: метка
  `real_player_off_windows`, настоящий libmpv — в Linux Docker. Служебные
  окна создаются невидимыми или на своём рабочем столе
  (`tests/unit/private_desktop.py`). Дочерний pytest запускается только
  через `tests/unit/isolated_child.run_isolated_child`: исход берётся из
  junit-xml, пропуск ребёнка не становится успехом. `test.ps1` принимает
  интерпретатор только по имени `-PythonExecutable` и только `.exe`.
  Сторож `tests/real_player_guard.py` из `tests/conftest.py` отказывает на
  Windows любому запуску процесса с отдельным аргументом `--player-host`.
- При проверке worktree укажите её cwd и явно `-c <worktree>/pyproject.toml`
  для pytest, если collecting включает внешние evidence helpers. Общий
  ancestor может незаметно выбрать главный config с другим `pythonpath`.
  Проверьте `mediadl.__file__` и пути изменённых модулей в самом gate.
  У скопированного venv существующий editable `.pth` должен указывать на
  эту worktree; не добавляйте конкурирующий второй `.pth`.
- **Повторные запуски — только при изменении кода или новом риске.** Основной
  агент использует сохранённый независимый результат на той же версии
  проверяемого кода (ревизия и diff исходников), не повторяет набор
  автоматически. После дальнейшей правки повторяется затронутая часть,
  а модуль целиком — если изменились
  общие состояния, ресурсы или договор. Карта кода и статические проверки
  затронутых файлов выполняются один раз после стабилизации пакета.
- **Полный прогон — на границе пакета.** Он нужен перед общим коммитом или
  выпуском и для изменений общего жизненного цикла либо протокола; один
  свежий успешный результат на том же коде покрывает эти поводы без повторов.
  Не запускайте полный набор между отдельными исправлениями пакета. Для
  клиентской группы используйте `scripts/test.ps1 -SkipServer`; серверный
  набор нужен при изменении `server/`, сетевого договора или совместном
  выпуске клиента и сервера. Windows/Linux выбираются по затронутым
  платформам, общая платформенная логика проверяется на обеих.
  `-OnlyPytest` принимает адресные файлы и не запускает остальные этапы;
  адресный серверный набор из корня получает `-c server/pytest.ini`
  внутри массива `-PytestArgs`: его async fixtures требуют `asyncio_mode=auto`.
  Клиентский и серверный `tests` не собираются одним pytest-процессом.
  `-Fast` пропускает mypy. Полный Linux-прогон —
  `scripts/test_linux.ps1` без аргументов: он идёт по `tests/unit`,
  `tests/regression` и `tests/integration`, включая настоящий libmpv/FFmpeg
  и локальный сервер. Кешируемый Docker build сам обновляет тестовое окружение.
  Документация сама по себе не требует
  запуска приложения, тестов или сборки: проверьте diff, ссылки и договоры.
  `checks.player`, `checks.pages`, `checks.idle`, `checks.hardware` и
  доступные платформенные smoke проверяют то, чего заглушки не видят;
  это автоматические сценарии, не обязательная ручная приёмка.
- **Закрытие пакета.** В общем отчёте в `docs/TASKS_DONE.md` сохраните
  ревизию/diff, команды, численный результат, соответствие задач сценариям
  и пределы проверки. Переносите доказанно закрытые пункты из OPEN в DONE
  вместе со ссылкой на
  этот отчёт; непроверенный остаток сохраняет свой статус в OPEN. Не надо
  повторять один отчёт целиком в каждой записи. Если пакет прерван, сохраните
  состав, готовые правки, результаты и следующий шаг, чтобы продолжить без
  нового исследования. Результаты пакетов/устройств/VPS хранятся в том же
  отчёте и evidence с фактическими границами, без отдельной ручной очереди.
- Оптимизируйте измеренный горячий путь. Запишите до/после для одинаковой
  нагрузки, объясните рядом с плотным кодом инвариант и сложность,
  сохраните проверку эквивалентности и границ. Измеренные примеры живут
  в `docs/PERFORMANCE.md`; они не заменяют новый замер.

## Изменения сразу в нескольких местах

| Изменение | Сверить одновременно |
|---|---|
| Смысл сообщения комнаты | Две Python-копии протокола, `PROTOCOL_VERSION`, образцы, версия выпуска |
| Поле настроек с миграцией | `SETTINGS_VERSION`, миграция, версия приложения |
| Новая категория отказа | `ErrorCode`, `_CATALOG`, видимый текст |
| Вид `latest.json` | `app_update`, `publish_release`, схема |
| Токен или иконка темы | Модель, JSON, QML, `docs/UI_KIT.md` |
| Поле контроллера | Сигнал `notify`, роли модели, QML-потребитель |
| Локальный API Decky | `ui/bridge.py`, бэкенд, фронтенд, `scripts/deck_state.py`, `API_VERSION` |
| Новое правило задачи | `docs/TASKS_OPEN.md` при находке/автоматизации; `docs/TASKS_DONE.md` после независимой автоматической проверки |

Не копируйте решение из соседнего слоя: карта владельцев решений — в
`docs/CODEMAP.md` и исходниках, проверка дубликатов — в
`scripts/check_conventions.py`. Если техническое правило здесь устарело,
исправьте его вместе с кодом и запишите причину в соответствующий реестр.
