# Карта кода

Файл создаётся автоматически: `python scripts/index_code.py`.
Править вручную бессмысленно — изменения затрутся.

**Зачем нужен.** Прежде чем писать новую функцию, найдите её здесь —
скорее всего, она уже есть. Дубликаты потом невозможно сопровождать:
исправление уезжает в одну копию, а ошибка остаётся во второй.

Модулей: 144 · публичных символов: 2538

## Как искать

```bash
# по названию
grep -i "формат" docs/CODEMAP.md

# по имени функции
grep -n "format_size" docs/CODEMAP.md
```

## app

*Запуск приложения: подготовка окружения, Qt, загрузка QML*

### `mediadl/app/application.py`

Создание Qt-приложения, QML-движка и регистрация контроллеров.

- **class `_QuitGuard`** — Run the drain before Qt exits all nested loops; swallow repeat quit.
  - `__init__(owner, app)`
  - `eventFilter(watched, event)`
- `configure_high_dpi()` — Корректная работа при масштабировании 100 / 125 / 150 / 200 %.
- `configure_graphics()` — Выбрать способ отрисовки под здешнее железо. Возвращает вариант.
- `watching_qml_errors(engine)` — Копить жалобы Qt на разметку, пока окно собирается.
- **class `Application`** — Владелец Qt-приложения, движка QML и контроллеров.
  - `__init__(boot)`
  - `qt_app()`
  - `attach(boot)` — Отдать результат подготовки.
  - `create(argv)`
  - `build_controllers()` — Создать контроллеры и связать их между собой.
  - `theme()` — Оформление. Одно на оба окна: ожидания и главное.
  - `update_components()` — Обновить обязательные компоненты до запуска приложения.
  - `startup()` — Мост к окну ожидания. Живёт и без окна: слова уходят в никуда.
  - `open_startup_window()` — Показать окно ожидания. Оно одно на всё, что идёт до приложения.
  - `close_startup_window(*, immediate)` — Убрать окно ожидания. Главное окно к этому времени уже на экране.
  - `load_qml()`
  - `show_window()` — Показать окно по просьбе второго запуска.
  - `run(argv)`
  - `run_service(argv)` — Запустить ядро без QML для управления из плагина Decky.
  - `prepare_room_handoff()` — Уступить комнату новому процессу только с подтверждением сервера.
  - `shutdown()` — Drain owned resources, including a failed startup before Qt exec.

### `mediadl/app/bootstrap.py`

Инициализация приложения до создания окна.

- **class `BootstrapResult`**
  - `ffmpeg_available()`
  - `ytdlp_version_text()` — Версия для экрана. Её показывают «О программе» и «Настройки».
  - `refresh_tools(*, cancelled)` — Перечитать пути к FFmpeg и FFprobe и версию yt-dlp.
- `bootstrap()` — Подготовить окружение и вернуть общие объекты приложения.
- `recover_files()` — Finish owned filesystem intents while the caller holds the profile lease.
- `shutdown(result, *, save_settings)` — Корректное завершение: сохранить настройки, закрыть базу.

### `mediadl/app/hardening.py`

Защита процесса от внедрения чужого кода.

- **class `_ProcessEntry32W`** — PROCESSENTRY32W из Toolhelp32 API.
- `log_report(target)` — Записать в журнал, чем закончились обе ступени защиты процесса.
- `report()` — Чем закончился запрет внедрений — строкой для журнала.
- `requires_software_graphics()` — Нужна ли безопасная отрисовка только для нынешнего запуска.
- `block_foreign_injections(*, update_fps_monitor)` — Запретить загрузку чужих библиотек через устаревшие точки входа.

### `mediadl/app/main.py`

Точка входа MDA.

- `main(argv)`

### `mediadl/app/single_instance.py`

Одиночный запуск: второй экземпляр показывает окно первого и уходит.

- `tell_the_installer_we_are_here()` — Заявить установщику, что наши файлы заняты.
- `stop_telling_the_installer()` — Снять заявление: мы собрались удаляться сами.
- **class `SingleInstance`** — Замок на каталог данных и связь между экземплярами.
  - `__init__(parent)`
  - `refuse_activation()` — Живой владелец не может уступить комнату прямо сейчас.
  - `name()`
  - `owns_profile()` — A kernel lease is required for destructive headless maintenance.
  - `acquire()` — Занять замок. ``False`` — приложение уже запущено.
  - `owner_is_service()` — Замок держит служба Gaming Mode — процесс с ключом `--service`.
  - `wait_for_release(limit)` — Занять замок, когда владелец уйдёт; ждать, пока он жив.
  - `wake_running_instance()` — Попросить запущенный экземпляр показать своё окно.
  - `ask_owner(limit)` — Попросить владельца показаться и дождаться факта, а не срока.
  - `release()`

## config

*Настройки и справочники допустимых значений*

### `mediadl/config/defaults.py`

Справочники значений по умолчанию и наборы вариантов для интерфейса.

- `profiles_for_orientation(orientation)`
- `hotkey_fields()` — Действие → поле настроек, в порядке таблицы.

### `mediadl/config/settings.py`

Настройки приложения на Pydantic с сохранением в JSON (раздел 23 ТЗ).

- `take_load_notes()` — Забрать сообщения о чтении настроек и очистить список.
- **class `GeneralSettings`**
  - `resolved_download_dir()`
- **class `DownloadSettings`** — Что пользователь решает про загрузку.
- **class `VideoSettings`**
- **class `AudioSettings`**
- **class `SubtitleSettings`**
- **class `CookieSettings`**
- **class `NetworkSettings`**
- **class `AdvancedSettings`**
  - `diagnostic_logging()` — Подробности yt-dlp пишутся вместе с уровнем DEBUG.
- **class `ServerEntry`** — Один сервер комнат в списке пользователя.
  - `explicit_analytics_consent(value)`
  - `clean_analytics_pseudonym(value)`
  - `clean_analytics_destination(value)`
- **class `WatchSettings`** — Совместный просмотр: серверы, комната, оверлей, горячие клавиши.
  - `resolved_name()` — Имя, под которым нас видят в комнате.
- **class `WindowState`**
- **class `AppSettings`** — Корневая модель настроек.
  - `load(path)`
  - `save(path)` — Synchronous standalone/migration API; runtime uses request_save.
  - `save_snapshot(path)` — Capture values without letting a writer observe later mutations.
  - `bind_persistence(request)`
  - `request_save()` — Request runtime durability: positive revision, -1 rejected, 0 sync.
  - `get_path(dotted)` — ``settings.get_path("download.max_concurrent")``.
  - `set_path(dotted, value)` — Установить значение по пути. Возвращает ``True``, если оно изменилось.
  - `reset()` — Сбросить всё, кроме папки загрузок, cookies и серверов комнат.
- **class `SettingsSnapshot`**
  - `write()` — Publish one complete snapshot; False never acknowledges durability.

### `mediadl/config/theme.py`

Наборы оформления: палитра, типографика, метрики и иконки.

- **class `Surfaces`** — Цвета одной стороны темы — светлой или тёмной.
- **class `AccentPreset`**
- **class `Colors`**
- **class `Fonts`** — Семейства шрифтов по убыванию предпочтения.
- **class `Icons`**
- **class `TypeScale`**
- **class `Metrics`**
- **class `Shadow`** — Тень под карточками: размытие, смещение и заметность.
- **class `Motion`**
- **class `ThemePack`** — Полный набор оформления — то, что видит интерфейс.
  - `tokens()` — Плоское представление для QML.
- `builtin_dir()`
- `publish_guide()` — Положить в папку наборов инструкцию и образец встроенного набора.
- `available_packs()` — Наборы, готовые к применению. Встроенный всегда первый.
- `load_pack(name)` — Собрать набор: встроенный плюс, если просят, набор пользователя.

## core

*Модели данных, общие для всех слоёв*

### `mediadl/core/achievements.py`

Versioned achievement conditions. No Qt, storage, logging or side effects.

- **class `Achievement`**
  - `definition()`
- `counters_with_derived(counters)`
- `evaluate(item, counters)`
- `inferred_records(scope, counters)` — Read projection for legacy counter-only snapshots; never writes a DB.
- `achievement_views(records, level)` — Public UI projection: locked secrets never include condition/evidence.

### `mediadl/core/conversion.py`

Модель состояния локальной конвертации медиафайла.

- **class `ConversionStatus`**
- **class `ConversionTask`** — Одна локальная задача без привязки к очереди сетевых загрузок.

### `mediadl/core/coverage.py`

Pure union of observed media intervals, shared by observer and archive.

- `merge_intervals(intervals, start, end)` — Never bridge a seek gap; only overlapping observed intervals join.
- `union_intervals(first, second)` — One bounded sort for two observed sets, without mutating either.

### `mediadl/core/models.py`

Модели данных приложения (раздел 36 ТЗ).

- **class `Orientation`**
- **class `DownloadMode`** — Режим скачивания (раздел 9 ТЗ).
  - `label()`
- **class `TaskStatus`**
  - `label()`
  - `is_final()`
- **class `TaskStage`** — Этапы обработки задачи (раздел 17 ТЗ).
  - `label()`
- **class `MediaFormat`** — Один доступный вариант скачивания, полученный от yt-dlp.
  - `orientation()`
  - `size_bytes()`
  - `size_text()`
  - `resolution_text()`
  - `bitrate_text()`
  - `is_video_only()`
  - `is_audio_only()`
  - `is_combined()`
  - `pixels()`
- **class `SubtitleTrack`**
  - `display_name()`
- **class `PlaylistEntry`** — Элемент плейлиста в диалоге выбора (раздел 16 ТЗ).
  - `duration_text()`
- `video_rank(fmt)` — Порядок «лучше» для видео — один на сортировку, «лучший формат» и подбор источника.
- `audio_rank(fmt)` — Порядок «лучше» для звука.
- **class `MediaInfo`** — Метаданные найденного медиа (раздел 8 ТЗ).
  - `orientation()`
  - `orientation_text()`
  - `duration_text()`
  - `resolution_text()`
  - `source_resolution()` — Реальное исходное разрешение — из метаданных или лучшего формата.
  - `video_formats()`
  - `best_video_format()`
  - `best_audio_format()`
  - `has_audio_stream()`
  - `short_description()`
- **class `DownloadOptions`** — Пользовательский выбор для конкретной задачи.
- **class `DownloadTask`** — Задача очереди (раздел 36 ТЗ).
  - `title()`
  - `thumbnail()`
  - `duration()`
  - `to_history_row()` — Представление задачи для таблицы истории.

### `mediadl/core/owner_statistics.py`

Bounded owner evidence shared by SSH presentation and archive admission.

- `clean_owner_history(value)` — Copy known aggregate fields; reject malformed rows and expose every gap.
- `clean_owner_snapshot(value)` — Freeze a local SSH owner's result, never a public client/admin response.

### `mediadl/core/room_statistics.py`

Validated optional room evidence, independent of Qt and storage.

- `clean_room_summary(value)` — Copy known bounded aggregate fields; never admit names or source URLs.
- `valid_room_summary(value)`

### `mediadl/core/statistics_periods.py`

Calendar selection from compact daily totals; no I/O or GUI dependencies.

- `daily_history(rows, today)` — Keep all saved days, padding only the recent year.
- `period_rows(rows, period, today)`

### `mediadl/core/viewing_history.py`

Small source-bound contexts and compressed, observed playback intervals.

- `hexadecimal(value, length)`
- `language(value, *, subtitles)`
- `history_title(value)`
- **class `ViewingContext`**
  - `__post_init__()`
  - `payload()`
- `append_motion(history, start, end, start_position, end_position)`
- `append_segment(history, *, end, elapsed, start_position, end_position, previous_wall, room, audio, subtitle, explicit_audio, explicit_subtitle)` — Only called for an already validated pair of moving player reports.
- `validate_history(value)`

## database

*SQLite: схема, история загрузок, состояние очереди*

### `mediadl/database/achievements.py`

Achievement ledger shared by the two existing SQLite owners.

- `create_schema(conn)`
- `download_totals(conn)`
- `sync_achievements(conn, scope, counters, *, event_id, inferred)`
- `pending_notifications(conn, limit)` — Only newly earned, unacknowledged rows. Reading never creates awards.
- `acknowledge_notification(conn, identity)`
- `read_achievements(conn, scope)`
- `install_download_triggers(conn)` — Count history-trigger and raw SQL updates in their original transaction.

### `mediadl/database/connection.py`

Подключение к SQLite с потокобезопасным доступом.

- **class `Database`** — Обёртка над sqlite3 с сериализацией доступа.
  - `__init__(path)`
  - `path()`
  - `open()`
  - `close()`
  - `execute(sql, params)`
  - `executemany(sql, seq)`
  - `query(sql, params)`
  - `query_one(sql, params)`
  - `transaction()`
- `get_database()` — Единственный экземпляр базы на процесс.
- `set_database(db)` — Подменить экземпляр (используется в тестах).

### `mediadl/database/history_repository.py`

История загрузок: запись, поиск, фильтрация, удаление (раздел 19 ТЗ).

- **class `HistoryRecord`**
  - `file_exists()`
  - `from_row(row)`
- **class `HistoryFilter`**
  - `safe_order()`
- **class `HistoryRepository`** — Доступ к таблице ``history``.
  - `__init__(db)`
  - `add(data, conn)`
  - `update_status(record_id, status, *, file_path, file_size, error)`
  - `get(record_id)`
  - `find_all(filters)`
  - `snapshot(criteria)` — Read one consistent page and totals; filesystem work is outside SQL.
  - `platforms()`
  - `count()`
  - `total_size()`
  - `find_by_normalized(normalized_url)`
  - `delete(record_id)` — Удалить запись. Файл на диске остаётся нетронутым.
  - `delete_many(record_ids)`
  - `delete_with_file(record_id)` — Удалить запись **и** файл. Вызывается только после подтверждения.
  - `clear()`

### `mediadl/database/local_progress.py`

Functional local bookmarks, independent of logs and analytics retention.

- **class `ProgressIdentity`**
- **class `ProgressEntry`**
  - `payload()`
- **class `ProgressPlan`**
  - `payload()`
- **class `ProgressCancelledError`** — No result or database mutation belongs to an obsolete lookup.
- **class `ProgressStaleError`** — The selected path no longer identifies the file that was opened.
- `create_progress_schema(conn)` — Migration body; never commits its caller's transaction.
- **class `LocalProgressRepository`**
  - `__init__(db)`
  - `last_folder()`
  - `remember_folder(folder)`
  - `resolve(folder, files, stopped)`
  - `save(entry, position, duration, completed)`

### `mediadl/database/migrations.py`

Миграции схемы SQLite.

- `apply_migrations(conn)` — Применить недостающие миграции. Возвращает итоговую версию схемы.
- `has_fts(conn)`

### `mediadl/database/owner_statistics.py`

Own-server evidence in the archive writer's existing transaction.

- `create_owner_schema(conn)`
- `apply_owner_snapshot(conn, snapshot)` — A validated, locally SSH-authenticated snapshot; caller owns COMMIT.
- `owner_achievement_counters(conn)`
- `owner_statistics_snapshot(conn)` — Bounded gauge details and cached aggregates, only in dashboard workers.

### `mediadl/database/room_statistics.py`

Idempotent own-room aggregates in the existing archive transaction.

- `create_room_schema(conn)`
- `apply_room_summary(conn, summary)` — A cumulative scope is never added again after retry, reorder or epoch change.
- `room_achievement_counters(conn)`
- `room_statistics_snapshot(conn)` — Small aggregates only; history stays on disk and reads stay in its owner.

### `mediadl/database/settings_repository.py`

Key-value состояние приложения и сохранение очереди между запусками.

- **class `StateRepository`** — Простое key-value хранилище поверх таблицы ``app_state``.
  - `__init__(db)`
  - `get(key, default)`
  - `set(key, value)`
  - `delete(key)`
- **class `QueueStateRepository`** — Сохранение очереди, чтобы восстановить её после перезапуска.
  - `__init__(db)`
  - `save_task(task_id, url, normalized_url, platform, title, options, media, status, position)`
  - `remove_task(task_id)`
  - `finish_task(task_id, history)` — Publish the outcome and retire its resumable row atomically.
  - `pending_ids()`
  - `load_pending(*, limit, offset)` — Задачи, не доведённые до конца в прошлой сессии.
  - `clear()`

### `mediadl/database/statistics_repository.py`

Compact lifetime totals, owned by the history transaction, never by QML.

- **class `StatisticsRepository`**
  - `__init__(db)`
  - `snapshot()`
  - `pending_notifications(acknowledge)`

### `mediadl/database/viewing.py`

Content-level evidence in the archive writer's existing transaction.

- `create_viewing_schema(conn)` — Caller owns migration/rollback; no historical identity is guessed.
- `viewing_snapshot(conn)`
- `viewing_achievement_counters(conn)` — Read the compact totals, never scan every content row on a batch.
- `apply_viewing(conn, item, previous)` — Called only after the archive validates the immutable opening receipt.

### `mediadl/database/viewing_history.py`

Logical visits, calendar and explicit collections in the archive transaction.

- `create_history_schema(conn)`
- `history_compatible(conn, item, previous)` — Reject conflicting receipts before changing any related aggregates.
- `apply_history(conn, item, previous)`
- `history_counters(conn)`
- `history_snapshot(conn)`
- `validate_action(item)`
- `apply_action(conn, item)`

## downloader

*yt-dlp: метаданные, выбор форматов, исполнение задачи*

### `mediadl/downloader/download_worker.py`

Исполнитель одной задачи загрузки.

- **class `WorkerSignals`** — Сигналы воркера (``QRunnable`` сам сигналы иметь не может).
- **class `DownloadWorker`** — Выполнение одной задачи от начала до конца.
  - `__init__(task, settings, cookies, ffmpeg_path, ffprobe_path)`
  - `cancel()` — Прервать задачу: останавливаются и yt-dlp, и FFmpeg.
  - `suspend()` — Остановить задачу до следующего запуска: скачанное остаётся на докачку.
  - `answer_conflict(policy)` — Принять ответ пользователя о совпавшем имени файла.
  - `cancelled()`
  - `run()`

### `mediadl/downloader/exceptions.py`

Классификация ошибок и понятные сообщения для пользователя (раздел 29 ТЗ).

- **class `ErrorCode`**
- **class `ErrorInfo`**
- **class `DownloadError`** — Ошибка приложения с классификацией и безопасными техническими сведениями.
  - `__init__(code, details, *, message, url)`
  - `title()`
  - `user_message()`
  - `hint()`
  - `retryable()`
  - `needs_cookies()` — Поможет ли раздел «Cookies»: окно ошибки показывает кнопку по этому признаку.
  - `to_dict()`
- **class `CancelledError`** — Задача отменена пользователем — не является ошибкой.
  - `__init__()`
- `refine_with_cookies(error, has_cookies)` — Уточнить отказ, зная, подключены ли cookies.
- `output_error(exc, url, *, when_unknown)` — Отказ при записи в папку человека: перенос, копия, проверка папки.
- `classify(exc, url)` — Превратить произвольное исключение в понятную пользователю ошибку.
- `error_info(code)`
- `transcode_error(details)` — Отказ FFmpeg с названной причиной, если её видно по тексту.

### `mediadl/downloader/format_selector.py`

Построение списка вариантов скачивания и выбор дорожек (разделы 9–14 ТЗ).

- **class `QualityOption`** — Вариант качества для выпадающего списка интерфейса.
  - `to_dict()`
- **class `Selection`** — Итог выбора: какие дорожки скачивать и что делать дальше.
  - `format_selector()` — Строка ``-f`` для yt-dlp.
  - `estimated_size()`
- `audio_languages(info)` — Known audible tracks, including sources with only combined files.
- **class `FormatSelector`** — Строит варианты качества и подбирает конкретные дорожки.
  - `__init__(info, *, audio_language)`
  - `video_options(*, allow_transcode)` — Варианты для режимов «Видео со звуком» и «Видео без звука».
  - `audio_options()` — Варианты для режима «Только аудио».
  - `select(mode, *, quality_key, container, allow_transcode, target_height)` — Определить дорожки и необходимые операции FFmpeg.
- `scale_preserving_aspect(source_w, source_h, box_w, box_h)` — Вписать в рамку с сохранением пропорций, размеры кратны двум.
- `quality_key_of(options)` — Ключ качества задачи — тот, что выбрали на «Главной».
- `check_container_compatibility(container, video, audio)` — Проверить, поместятся ли кодеки в контейнер без перекодирования.

### `mediadl/downloader/metadata_service.py`

Сведения о ролике: разбор ответа yt-dlp в модели приложения.

- **class `MetadataService`** — Извлечение сведений о медиа.
  - `__init__(settings, cookies)`
  - `fetch(url, *, task_id, flat_playlist, ffmpeg_path, cancelled)` — Получить сведения о ссылке. Бросает ``DownloadError`` при неудаче.
- `build_media_info_from_raw(raw, source_url, settings)` — Собрать ``MediaInfo`` из готового словаря.

### `mediadl/downloader/ytdlp_cli.py`

Единственное место, знающее, как разговаривать с yt-dlp.

- **class `Progress`** — Ход загрузки так, как о нём доложил yt-dlp.
  - `share()` — Доля от нуля до единицы. Размер неизвестен — ноль.
- `stage_template()` — Чем yt-dlp занята после загрузки: склейкой, звуком, субтитрами.
- `parse_stage(line)` — Имя начавшейся постобработки. Не про неё строка — `None`.
- `progress_template()` — Строка, которой yt-dlp опишет ход работы. Разбирает её `parse_progress`.
- `parse_progress(line)` — Разобрать строку хода работы. Чужая строка — не ошибка, а `None`.
- `binary()` — Каким yt-dlp работать. Нет ни одного — это отказ, а не пустой путь.
- `version_of(binary, *, cancelled)` — Спросить у файла, кто он. Пустая строка — не ответил, значит негоден.
- `version(*, cancelled)` — Версия работающего yt-dlp. Пусто — программы нет или она не отвечает.
- `base_arguments(settings, cookies, *, ffmpeg_path)` — Общие ключи: их получают и разбор ссылки, и скачивание.
- `extra_arguments(raw)` — Своё из настроек — только по списку известных ключей.
- `describe_link(url, settings, cookies, *, extra, task_id, ffmpeg_path, cancelled)` — Сведения о ссылке одним JSON. Ответ — то же, что отдавал extract_info.
- `fresh_report(folder)` — Сбросить прошлый доклад и вернуть ключи, которыми yt-dlp просят доложить.
- `reported_file(folder)` — Что yt-dlp доложила: путь к готовому файлу и название. Не доложила — None.
- **class `Finished`** — Чем кончился запуск yt-dlp.
- `private_cookies(arguments)` — Отдать запуску свою копию файла cookies и убрать её после.
- `sweep_cookie_copies()` — Убрать копии cookies, оставшиеся от упавшего запуска: это чужие секреты на диске.
- `run(arguments, *, task_id, timeout, cancelled)` — Запустить yt-dlp и дождаться ответа. Без хода работы — он не нужен.
- `run_download(arguments, *, on_progress, on_stage, cancelled, task_id, first_progress_timeout, env)` — Скачать, докладывая о ходе работы построчно.
- **class `_Tail`** — Ограниченный хвост stderr и последняя строка отказа.
  - `__init__()`
  - `add(line)`
  - `text()`
- `answer_or_explain(options, call, *, cookies, url)` — Спросить yt-dlp и вернуть ответ — либо ``DownloadError`` с понятной причиной.
- `explain(done)` — Из чего делать понятную ошибку: yt-dlp объясняет себя в stderr.
- `retry_without_cookies(arguments, work)` — Выполнить работу. Нечитаемые cookies браузера ей не мешают.
- `arguments_without_cookies(arguments)` — Те же аргументы, но без cookies браузера.

## media

*FFmpeg и FFprobe: объединение, преобразование, ускорение*

### `mediadl/media/conversion_recovery.py`

Ownership records for conversion parts outside the application directory.

- `records_root()`
- `register_partial(partial)` — Reserve the inode and persist ownership before FFmpeg may write bytes.
- `retire_partial(record, partial)` — A failed unlink keeps its record so a later startup can finish it.
- `sweep_conversion_parts()` — Called after the profile's single-instance lease, before starting work.

### `mediadl/media/conversion_worker.py`

Фоновые исполнители анализа и локальной конвертации.

- **class `ConversionSignals`**
- **class `ProbeWorker`** — Анализ локального файла вне GUI-потока.
  - `__init__(task_id, source, ffprobe_path)`
  - `cancel()`
  - `run()`
  - `run_cancelled(stop)`
- `sweep_abandoned_parts(folder, *, keep)` — Убрать части от конвертаций, снятых вместе с приложением.
- **class `ConversionWorker`** — Извлечение аудио с безопасной записью через временный файл.
  - `__init__(task, ffmpeg_path, ffprobe_path)`
  - `cancel()`
  - `run()`

### `mediadl/media/converter.py`

Преобразования FFmpeg: масштабирование, извлечение аудио, метаданные,

- `requested_bitrate(bitrate)` — Битрейт из настройки; непонятное — DEFAULT_AUDIO_KBPS.
- `pointless_upscale(source_kbps, bitrate, audio_format)` — Предупреждение о битрейте выше исходного — или пустая строка.
- `upscale_warning(source_kbits, target_kbits)` — Повышать битрейт бессмысленно — сказать об этом одними словами.
- **class `ConvertResult`**
  - `of(result, output_path, *, warning)` — Итог FFmpeg — в итог операции. Одно правило на все операции.
- **class `MediaTags`**
  - `as_args()`
- `video_filter(landscape_w, landscape_h, *, hdr)` — Цепочка фильтров: размер кадра и, для HDR, приведение к обычному.
- `room_remux_arguments(source, output, *, audio_map, subtitle_map, copy_audio, audio_kbps)` — Переложить ролик для комнаты: видео байт в байт, лишнее убрать.
- `room_encode_arguments(source, output, *, audio_map, subtitle_map, width, height, video_kbps, audio_kbps, hdr, encoder, copy_audio)` — Пережать ролик под потолок комнаты выбранным кодировщиком.
- **class `Converter`** — Все операции перекодирования и преобразования.
  - `__init__(ffmpeg, ffprobe, detector)`
  - `merge_to_longest_track(video, audio, output_path, *, on_progress)` — Склеить раздельные дорожки, повторяя короткую до длины длинной.
  - `scale_video(source, output_path, target_width, target_height, *, add_padding, allow_upscale, hardware, codec, quality, copy_audio, faststart, on_progress, probe)` — Уменьшить разрешение с сохранением пропорций.
  - `fit_container(source, output_path, *, target_width, target_height, add_padding, allow_upscale, hardware, quality, faststart, on_progress, probe, protected_video)` — Привести кодеки к контейнеру, при необходимости изменив размер.
  - `extract_audio(source, output_path, *, audio_format, bitrate, normalize, tags, cover_path, on_progress, probe, protected_audio)` — Извлечь звук с публикацией в файл задачи или в зарезервированный inode.
  - `embed_metadata(source, output_path, tags, *, cover_path, on_progress)` — Записать теги и обложку копированием потоков (без потери качества).
  - `embed_subtitles(source, subtitle_paths, output_path, *, on_progress)` — Встроить субтитры отдельными дорожками (контейнер MKV/MP4).
  - `burn_subtitles(source, subtitle_path, output_path, *, hardware, quality, on_progress, probe)` — Наложить субтитры на изображение (требует перекодирования).
  - `repack(source, output_path, *, faststart, on_progress)` — Переложить видео и звук в контейнер по расширению, не перекодируя.
  - `remux_plain(source, output_path)` — Файл в файл, формат — по расширению: субтитры VTT ↔ SRT, обложка WebP → JPEG.
  - `strip_audio(source, output_path, *, on_progress)` — Удалить звуковую дорожку без перекодирования видео.

### `mediadl/media/ffmpeg_service.py`

Запуск FFmpeg с чтением прогресса без блокировки интерфейса (раздел 26 ТЗ).

- `supports_isolated_amf(encoder)` — The AMD D3D11 profile is available for Windows H.264 encoding.
- **class `_Heartbeat`** — Момент последнего признака жизни FFmpeg (``time.monotonic``).
- `missing_file(source)` — Что сказать про исходник, которого нет на месте.
- `short_ffmpeg_error(stderr)` — Вернуть одну содержательную строку из диагностического вывода FFmpeg.
- `ffmpeg_no_space(stderr, returncode)` — AVERROR(ENOSPC), включая unsigned код процесса Windows.
- **class `FFmpegResult`**
  - `no_space()`
- **class `FFmpegService`** — Единая точка запуска FFmpeg.
  - `__init__(ffmpeg_path)`
  - `available()`
  - `path()`
  - `require()`
  - `run_task_encode(args, *, source, output, duration, stage, on_progress, audio_only, expected_output_bytes)` — Encode one input and publish from the sandbox staging directory.
  - `run_audio_file(args, *, source, output, duration, on_progress, expected_output_bytes)` — Extract audio in native staging, then fill the caller's reserved output inode.
  - `run(args, *, duration, stage, on_progress, output_path, timeout, low_priority, reset_cancel, expected_output_bytes, remux_source, encode_source, encode_cpu_seconds, encode_audio_format, encode_video_format, maximum_output_bytes)` — Выполнить FFmpeg с указанными аргументами (без имени программы).
  - `cancel()` — Остановить текущий процесс FFmpeg.
  - `request_cancel()` — Попросить FFmpeg остановиться, не блокируя вызывающий поток.
  - `cancelled()`
  - `version(*, cancelled)`

### `mediadl/media/ffprobe_service.py`

Анализ медиафайлов через FFprobe.

- **class `StreamInfo`**
  - `bitrate_kbps()` — Битрейт в кбит/с — единица, в которой его читают и показывают.
- **class `ProbeResult`**
  - `video()`
  - `audio()`
  - `audio_streams()` — Все звуковые дорожки по порядку.
  - `subtitles()`
  - `has_video()`
  - `has_audio()`
  - `orientation()`
- **class `FFprobeService`** — Обёртка над ``ffprobe``.
  - `__init__(ffprobe_path, *, flat_media)`
  - `available()`
  - `path()`
  - `probe(media_path, *, timeout, stop)` — Прочитать сведения о файле. ``None`` — файл не читается.
  - `sample_bitrates(media_path, *, seconds, timeout, stop)` — Оценить битрейт потоков по пакетам начала файла, в бит/с.
- **class `LocalMediaProbe`** — Probe local media through the native regular-file boundary.
  - `__init__(ffprobe_path)`

### `mediadl/media/hardware_encoder.py`

Определение доступного аппаратного кодирования (раздел 27 ТЗ).

- **class `EncoderCapability`**
  - `label()`
- **class `HardwareEncoderDetector`** — Обнаружение и проверка аппаратных энкодеров.
  - `__init__(ffmpeg_path)`
  - `available()`
  - `detect(*, stop)` — Список энкодеров, о которых сообщает FFmpeg (без проверки запуском).
  - `encoders(*, stop)` — Имена кодировщиков этого FFmpeg. Одно место на этот разбор.
  - `filters(*, stop)` — Имена фильтров этого FFmpeg. Тот же разбор таблицы.
  - `verify(encoder, *, timeout, stop)` — Проверить энкодер коротким кодированием тестового сигнала.
  - `resolve(preference, codec, *, stop)` — Выбрать энкодер под настройку пользователя.
  - `is_software(encoder)` — Программный кодировщик: на нём повторяют после отказа аппаратного.
  - `bitrate_args(encoder, video_kbps)` — Параметры под заданный битрейт — для ролика, который должен влезть в комнату.
  - `quality_args(encoder, quality)` — Параметры качества под конкретный энкодер.
- `detector_for(ffmpeg)` — Один детектор на путь к FFmpeg — на всё время работы приложения.

### `mediadl/media/input_policy.py`

Input surface for a downloaded file supplied by another participant.

- `flat_file_input_options(*, descriptor)` — Options for one FFmpeg/FFprobe local input, before its -i/filename.

## queue

*Очередь задач и защита от дубликатов*

### `mediadl/queue/deduplication.py`

Защита от повторных загрузок (раздел 18 ТЗ).

- **class `DuplicateMatch`**
  - `message()`
- **class `Deduplicator`** — Индекс активных задач по нормализованной ссылке.
  - `__init__()`
  - `find_duplicate(url, options)` — Найти активную задачу с той же ссылкой.
  - `note_submit(url)` — Запомнить, что ссылку только что поставили в очередь.
  - `is_rapid_repeat(url)` — Ссылку поставили в очередь за доли секунды до этого: второе срабатывание кнопки.
  - `register(task)`
  - `update_title(task_id, title)`
  - `unregister(task_id)`
  - `clear()`
  - `contains(url)`
  - `active_urls()`
- `build_options_key(options)` — Ключ, различающий загрузки одной ссылки в разных вариантах.

### `mediadl/queue/manager.py`

Менеджер очереди загрузок (разделы 17–18 ТЗ).

- **class `_WorkerEvents`** — Deliver queued events only while this exact execution owns its slot.
  - `__init__(manager, worker)`
  - `started(task_id)`
  - `progress(task_id, payload)`
  - `stage(task_id, stage)`
  - `info(task_id, info)`
  - `finished(task_id, path, extras)`
  - `failed(task_id, error)`
  - `cancelled(task_id)`
  - `suspended(task_id)`
  - `warning(task_id, message)`
  - `conflict(task_id, name)`
  - `conflict_settled(task_id)`
- **class `QueueManager`** — Управление очередью задач.
  - `__init__(settings, cookies, boot, parent)`
  - `tasks()`
  - `task(task_id)`
  - `paused()`
  - `busy_task_ids()` — Задачи, чьи временные файлы сейчас нужны.
  - `active_count()`
  - `running_count()`
  - `check_duplicate(url, overrides)`
  - `add(url, *, media_info, overrides, quality_label, allow_duplicate, _lease)` — Добавить задачу. Возвращает ``(task_id, сообщение_об_ошибке)``.
  - `add_many(urls, *, overrides, quality_label)` — Пакетное добавление. Возвращает ``(добавлено, пропущено)``.
  - `answer_conflict(task_id, policy)` — Передать воркеру решение пользователя о совпавшем имени.
  - `cancel(task_id)`
  - `retry(task_id)`
  - `remove(task_id)`
  - `clear_finished()`
  - `pause_all()` — Остановить выдачу новых задач. Текущие продолжают работу.
  - `system_suspend()` — Остановить сетевые воркеры, сохранив части для докачки.
  - `system_resume()` — Продолжить прежние сетевые задачи после реального пробуждения.
  - `resume_all()`
  - `toggle_pause()`
  - `pause_task(task_id)` — Приостановить ожидающую задачу (запущенную — только отмена).
  - `resume_task(task_id)`
  - `restore_pending()` — Request a bounded restore; restoreFinished reports the actual count.
  - `drained()`
  - `seal_shutdown()`
  - `begin_shutdown()` — Close admission first; physical workers and accepted writes drain asynchronously.
  - `shutdown()`

### `mediadl/queue/persistence.py`

Serial queue I/O with reserved terminal capacity and revision acknowledgements.

- **class `_Write`**
- **class `_Lease`**
- **class `QueuePersistence`** — One bounded, serial I/O owner; never waits for SQL on its caller.
  - `__init__(state, parent)`
  - `drained()`
  - `reserve_many(count)` — Reserve before accepting cards, including their future terminal writes.
  - `bind(lease, task_id)`
  - `release_unused(lease)`
  - `save(lease, payload)`
  - `invalidate(lease)`
  - `finish(lease, history_task, *, cleanup_files, keep_partial)`
  - `restore(token, settings_snapshot)`
  - `sweep(protected)`
  - `begin_shutdown()` — Reject new work and finish every accepted write, without joining.
  - `take_acknowledgements()` — One Qt wakeup carries bounded results, never one event per write.

### `mediadl/queue/task.py`

Фабрика задач очереди и сериализация для восстановления после перезапуска.

- `build_options(settings, overrides)` — Опции по умолчанию из настроек, поверх которых ложится выбор пользователя.
- `apply_overrides(options, overrides)` — Применить словарь из QML к опциям, приводя типы.
- `create_task(url, settings, *, media_info, overrides, quality_label, options)` — Создать задачу очереди из ссылки и выбранных параметров.
- `task_to_state(task, position)` — Представление задачи для сохранения в SQLite.
- `task_from_state(state, settings)` — Восстановить задачу из сохранённого состояния.
- `task_to_view(task)` — Словарь для модели интерфейса.

## services

*Побочные службы: cookies, буфер обмена, обновления, очистка*

### `mediadl/services/app_update.py`

Обновление самого приложения: опись выпуска, её подпись и установщик.

- **class `UpdateRefusedError`** — Опись выпуска негодна: подпись, формат или адрес. Только для журнала.
- **class `AppRelease`** — Файл новой версии из описи: установщик Windows или AppImage Linux.
  - `file_name()` — Имя файла — из адреса: его проверила ``_release_entry``.
- `manifest_bytes(manifest)` — Опись в том виде, в каком её подписывают и публикуют.
- `read_manifest(data, signature, public_key)` — Проверить подпись и разобрать опись. Негодная — `UpdateRefusedError`.
- `windows_release(manifest)` — Установщик Windows из проверенной описи. Негодный — `UpdateRefusedError`.
- `linux_release(manifest)` — AppImage Linux из проверенной описи. Негодный — `UpdateRefusedError`.
- `is_newer(release, version, build)` — Выпуск новее работающей копии: по версии, при равной — по сборке.
- `running_build()` — Номер сборки этой копии. ``None`` — запуск из исходников.
- `running_linux_build()` — Версия и сборка этой Linux-копии. ``None`` — не собранный AppImage.
- `release_label(release)` — Номер выпуска в той же системе, в которой его сравнивает `find_newer_release`.
- `running_label()` — Номер этой копии для сравнения с `release_label`.
- `find_newer_release(*, cancelled)` — Спросить GitHub, нет ли выпуска новее. Долго: только из рабочего потока.
- `update_dir()`
- `sweep()` — Убрать установщик прошлого обновления: он уже отработал или не понадобится.
- `download(release, progress, *, cancelled)` — Скачать установщик и принять его, только если совпали размер и SHA-256.
- `start_installer(setup, *, stop, approve)` — Запустить установщик новой версии. Дальше приложению пора выйти.

### `mediadl/services/background_jobs.py`

Shared bounded background work with one active and one latest request.

- **class `_LatestTask`**
  - `__init__(owner, work)`
  - `run()`
- **class `LatestJob`** — One running cancellable operation and at most one newest request.
  - `__init__(parent)`
  - `submit(work)`
  - `cancel()`
  - `idle()` — No pending work, queued reply or physically running runnable.
  - `shutdown()`

### `mediadl/services/cleanup.py`

Очистка временных файлов и кеша превью (раздел 34 ТЗ).

- `cleanup_task(task_id, *, keep_partial)` — Удалить временный каталог задачи.
- `looks_like_task_dir(name)` — Имя каталога задачи: двенадцать шестнадцатеричных знаков (`uuid4().hex[:12]`).
- `sweep_task_leftovers(keep)` — Убрать каталоги задач, которых в очереди больше нет. Возвращает число убранных.
- `sweep_foreign(root, *, prefix)` — Убрать из каталога остатки прошлых запусков. Возвращает счёт.
- `own_name(prefix)` — Имя временного каталога этого запуска.
- `is_own(entry, prefix)` — Создано этим запуском — по PID и случайной метке запуска.
- `remove_path(path)` — Убрать файл или каталог. ``True`` — его больше нет.
- `prepare_task_dir(task_id)` — Создать чистый временный каталог для задачи.
- `directory_size(path, *, stopped)`
- `cache_report(*, stopped)` — Размеры служебных каталогов — для раздела настроек.
- `clear_all_caches(keep, *, protected, stopped)` — Очистка временных данных. Возвращает освобождённый объём в байтах.

### `mediadl/services/clipboard.py`

Буфер обмена: чтение, запись и необязательный мониторинг (раздел 20 ТЗ).

- `current_text()` — Что сейчас в буфере. Пусто — и когда буфера нет, и когда он пуст.
- `set_text(text)` — Положить в буфер. `False` — не вышло, буфера нет.
- **class `ClipboardMonitor`** — Следит за буфером обмена и сообщает о новых ссылках.
  - `__init__(settings, parent)`
  - `start()`
  - `stop()`
  - `setActive(value)`
  - `remember(url)` — Отметить ссылку как обработанную — подсказка по ней больше не появится.
  - `currentText()` — Текущее содержимое буфера — для кнопки «Вставить».
  - `setText(text)`

### `mediadl/services/component_update.py`

Компоненты обновляются сами: FFmpeg, проигрыватель, Deno и yt-dlp.

- **class `Release`** — Что предлагает выпуск: версия, адрес архива и вид упаковки.
- `blocks_startup(release)` — Нужно ли закончить установку до открытия главного окна.
- `bin_dir()` — Куда кладём обновлённое. Установщик убирает этот каталог целиком.
- `work_root()` — Управляемый каталог загрузок, который чистит следующий запуск.
- `sweep_update_leftovers()` — Убрать рабочие файлы прошлых аварийных запусков.
- `manifest()` — Описание компонентов — то же, по которому собран установщик.
- `installed_versions()` — Что уже обновлено и до какой версии. Пусто — обновлений не было.
- `remember_version(name, version)`
- `forget_version(name)`
- `checked_recently()` — Ходили ли за новостями недавно.
- `remember_check()`
- `fit_for_us(file, called, *, stop)` — Годен ли компонент для этого приложения, а не вообще.
- `works(file, called, *, stop)` — Спросить у файла, кто он. Молчит — значит, негоден.
- `install(release, into, *, stop)` — Скачать, проверить и поставить на место. Сразу, без откладывания.
- `drop_broken()` — Убрать оборванную установку: файлы есть, а записи о версии нет.
- `current_version(item)` — Какая версия компонента работает: обновлённая либо поставочная.
- `look_for_update(item, *, stop)` — Есть ли версия свежее. Нет сети — нет и ответа.
- `fetch_bytes(url, limit, *, cancelled)` — Небольшой ответ по HTTPS — опись выпуска, подпись, список версий.
- `download_verified(url, target, *, sha256, size, limit, minimum_size, progress, cancelled)` — Скачать файл и принять его, только если совпали размер и SHA-256.
- `copy_capped(source, target, *, stop)` — Переписать файл с отменой, не дав ему вырасти сверх предела.
- `what_is_new(*, stop)` — Что вышло свежее того, что стоит. Ходит в сеть, отвечает быстро.

### `mediadl/services/components.py`

Проверка внешних компонентов, входящих в поставку.

- **class `Component`** — Внешний файл, без которого часть возможностей не работает.
  - `present()`
  - `location()`
- `ffmpeg_path()`
- `ffprobe_path()`
- `mpv_library_path()`
- `deno_path()`
- `ytdlp_path()` — Каким yt-dlp работать. Обновлённый сильнее поставочного.
- `inspect()` — Состояние всех внешних компонентов.
- `missing()` — Компоненты, которых не хватает.
- `describe_missing()` — Одна строка для журнала и для сообщения пользователю.

### `mediadl/services/cookies.py`

Cookies для yt-dlp: браузер или файл, и честный ответ о том, что вышло.

- **class `CookieStatus`**
  - `summary()`
- `browser_home(browser)` — Каталог профиля браузера или ``None``, если его тут нет.
- `installed_browsers()` — Браузеры, которые на этой машине действительно есть.
- `browser_source(browser)` — Значение ключа ``--cookies-from-browser`` для браузера.
- `looks_like_cookie_file(text)` — Похоже ли начало файла на выгрузку cookies.
- `copy_cookie_file(source, target, *, cancelled)` — Validate and atomically publish one private copy, without settings access.
- `managed_cookie_file(path, store)` — Only our private copies may be retired, never a user's source file.
- `clean_cookie_files(store, retired, keep, *, sweep)` — Bounded orphan sweep plus non-coalescible explicit retire obligations.
- **class `CookieService`** — Откуда брать cookies: браузер, файл или ниоткуда.
  - `__init__(settings)`
  - `new_file_target()` — No I/O: async attempts never replace another attempt's target.
  - `use_file(path)` — GUI-only adoption after the worker has published a complete copy.
  - `set_browser(browser)` — Использовать cookies установленного браузера.
  - `choose_browser(browser)` — GUI-only source change; the async owner handles private file cleanup.
  - `set_file(path)` — Взять cookies из файла, выгруженного расширением браузера.
  - `forget()` — Перестать пользоваться cookies и убрать копию файла.
  - `check_browser(browser, *, cancelled, settings_payload)` — Прочитать cookies браузера прямо сейчас и сказать, что вышло.
  - `status()`
  - `has_cookies()`
  - `ytdlp_arguments()` — Ключи командной строки yt-dlp для cookies. Значения наружу не уходят.

### `mediadl/services/crash_reports.py`

Падения приложения из журнала Windows — в собственный журнал.

- `is_this_build(version)` — Та ли это сборка, что работает сейчас.
- **class `CrashRecord`** — Одно падение по данным Windows.
  - `blames_foreign_module()` — Виновата чужая библиотека, а не наш код.
  - `as_line()`
- `parse_events(xml_text)` — Разобрать вывод ``wevtutil ... /f:xml``.
- `recent_crashes(application, hours)` — Недавние падения нашего приложения по данным Windows.
- `report_previous_crashes()` — Записать недавние падения в журнал. Возвращает их число.
- `start_fault_log()` — Включить запись падений до того, как поднимется Qt. Вне Windows.
- `keep_fault_log(directory)` — Записывать падения в ``crash.log`` вне Windows. ``False`` — не включено.
- `report_previous_crashes_async()` — То же, но не задерживая запуск.

### `mediadl/services/decky_install.py`

Обнаружение Decky Loader и установка встроенного плагина на SteamOS.

- **class `DeckyInstallError`** — Понятный отказ локального API Decky.
- **class `_DeckyConnectionLostError`** — Decky сменил единственного WebSocket-клиента во время установки.
- **class `DeckyOffer`**
  - `update()`
- `loader_installed(homebrew)` — Decky установлен, даже если его служба сейчас не запущена.
- `managed_plugin(homebrew)` — Есть именно плагин MDA, а не чужой каталог с тем же именем.
- `installed_plugin_version(homebrew)`
- `needs_plugin(installed, desired)` — Предлагать ли встроенный плагин: его нет или он старше встроенного.
- `detect_offer(*, platform, os_release, homebrew, archive, version, include_current)` — Предложение доступно только SteamOS с Decky; текущий — для управления.
- **class `_DeckySocket`** — Минимальный RFC 6455-клиент для единственного локального RPC.
  - `__init__(token, *, stop)`
  - `close()`
  - `send_json(value)`
  - `receive_json(timeout)`
- `uninstall_plugin(homebrew, *, stop)` — Снять плагин MDA руками Decky Loader.
- `install_plugin(offer, *, stop)` — Передать встроенный архив Decky и дождаться проверенной установки.
- `reinstall_plugin(offer, *, stop)` — Сначала снять прежний плагин: та же версия на диске не доказывает переустановку.

### `mediadl/services/diagnostic_export.py`

Читаемый обзор диагностики и полные очищенные данные в соседнем ZIP.

- **class `ExportRecoveryError`** — Прежние данные сохранены для ручного восстановления, а не удалены cleanup.
- **class `Report`**
  - `metadata()`
- `write_export(destination, journal, transport, password, max_bytes)` — Подготовить оба файла до публикации; при отказе вернуть прежнюю пару.

### `mediadl/services/diagnostics.py`

Диагностика с согласием на конкретный сервер и ограниченной очередью.

- `record_action(action)` — Запомнить только безопасный код действия, без пользовательских данных.
- `recent_actions()`
- **class `Destination`**
  - `ready()`
- **class `DiagnosticOutbox`** — Локальная очередь с атомарной записью и ограничением объёма.
  - `__init__(root)`
  - `enqueue(destination, error, traceback, *, report_id, cancelled)`
  - `pending(destination)`
  - `remove(path)`
  - `discard(server_id)`
- **class `DiagnosticSender`** — Отправка одного снимка назначения; новый сервер не наследует очередь.
  - `__init__(outbox, post)`
  - `flush(destination, allowed, on_delivered, *, current)` — Traffic eligibility gates starts; ownership fences late ACKs.
- **class `_ErrorCapture`**
  - `__init__(owner)`
  - `emit(record)`
- **class `_SnapshotRequest`**
- **class `DiagnosticReporter`** — Сохранять и передавать отчёты выбранному серверу без входа в комнату.
  - `__init__(binding, outbox, sender)`
  - `capture(error, traceback)`
  - `snapshot_if_due(now, *, force, manual)` — Заказать DEBUG-снимок и вернуть зарезервированный id, не факт записи.
  - `snapshot_now()` — Заказать ручной снимок; callback подтвердит фактическую запись.
  - `pulse()` — Один ограниченный шаг: новый снимок по сроку и повтор очереди.
  - `update(destination)`
  - `revoke(server_id)`
  - `set_send_allowed(allowed)` — Низкий приоритет: запускать отправку лишь когда приложение свободно.
  - `set_delivery_callback(callback)` — Сообщать об id лишь после ответа сервера и удаления из очереди.
  - `set_save_callback(callback)` — Подтвердить публикацию после fsync, отдельно от сетевой доставки.
  - `flush_soon()`
  - `drained()`
  - `begin_shutdown()`
  - `seal_shutdown()`
  - `close()`

### `mediadl/services/graphics.py`

Выбор способа отрисовки — под чужое железо и чужие драйверы.

- `blames_driver(module)` — Похоже ли имя модуля на драйвер видеокарты.
- `note_driver_crash(module, moment)` — Запомнить падение внутри драйвера. ``True`` — если это новое падение.
- `choose()` — Каким способом рисовать и почему. Возвращает (вариант, причина).
- `remember_attempt(api)` — Отметить попытку до создания окна.
- `confirm_working()` — Приложение работает: показан кадр или дело дошло до чистого выхода.
- `applied()` — Чем Qt рисует в этом процессе — по его же настройке, а не по файлу.
- `apply(api)` — Сказать Qt, чем рисовать. Вызывается до создания приложения.

### `mediadl/services/installer.py`

Договор с установщиками Windows и Linux: ключи и файлы.

- `uninstaller()` — Деинсталлятор рядом с программой. Нет его — значит, не установлено.
- `uninstall_command(program, *, purge, pid)` — Тихое удаление, которое дождётся выхода приложения с номером ``pid``.
- `maintenance_lease()` — Exclude Decky recovery until the detached Linux restart takes over.
- `appimage_restart_command(appimage, *, pid, maintenance_fd)` — Запустить обновлённый AppImage, когда этот процесс закончится.
- `update_command(setup, *, pid)` — Тихая установка новой версии поверх этой — и запуск приложения после неё.

### `mediadl/services/linux_integration.py`

Установка связки AppImage ↔ пользовательская служба ↔ Decky.

- `appimage_path()` — Настоящий файл AppImage, а не временный путь внутри mountpoint.
- `desktop_session_ending()` — Узнать у Plasma, закрывает ли KWin окно ради выхода из Wayland-сеанса.
- `remember_launcher()` — Запомнить исполняемый файл и поставить unit, который зовёт Decky.

### `mediadl/services/local_progress.py`

One lazy disk owner for local playback bookmarks and identity lookups.

- **class `_Lookup`**
- **class `_Write`**
- **class `LocalProgressOwner`** — GUI submits immutable values; one worker owns every stat/hash/SQL call.
  - `__init__(repository, parent)`
  - `finished()`
  - `drained()`
  - `failures()`
  - `resolve(kind, token, folder, files)`
  - `last_folder(token)`
  - `cancel(kind)`
  - `save(entry, position, duration, completed)`
  - `remember_folder(folder)`
  - `seal_shutdown()`
  - `begin_shutdown()`

### `mediadl/services/machine.py`

Что за машина у пользователя — строками в журнал.

- `system_line()` — Система и её сборка.
- `processor_line()` — Название процессора и число потоков.
- `memory_line()` — Сколько памяти всего и сколько свободно.
- `video_lines()` — Видеокарты и версии их драйверов.
- `screen_lines(screens)` — Мониторы: разрешение, масштаб, частота и кто из них главный.
- `describe()` — Справка о машине без Qt: система, процессор, память, видеокарта.

### `mediadl/services/playback_inhibit.py`

One process owner for automatic display/system idle inhibition during playback.

- **class `PlaybackInhibitor`**
  - `__init__(parent)`
  - `drained()`
  - `set_active(active)`
  - `begin_shutdown()`

### `mediadl/services/power.py`

Расход интерфейса по обстоятельствам.

- `release_working_set()` — Вернуть системе оперативную память процесса. ``False`` — не вышло.
- **class `PowerSaver`** — Отдаёт системе то, что не нужно свёрнутому приложению.
  - `__init__(window, parent, trim)`
  - `attach(window)` — Взять окно под наблюдение.
  - `pace()`
  - `visibleNow()` — Видно ли окно прямо сейчас — одно правило на всё приложение.

### `mediadl/services/qt_network.py`

Qt HTTP/1 transport policy shared by QML images and personal uploads.

- **class `Http1NetworkAccessManager`** — Apply before Qt negotiates the connection, including redirected requests.
  - `createRequest(operation, request, outgoing_data)`
- **class `_Http1Factory`**
  - `create(parent)`
- `configure_qml_engine(engine)` — Install before any QML load, so image requests use the same policy.

### `mediadl/services/resource_monitor.py`

Один спящий сборщик ресурсов DEBUG, без Qt и сетевых запросов в worker.

- **class `ResourceMonitor`**
  - `__init__(*, sampler, interval_seconds)`
  - `set_enabled(enabled)`
  - `snapshot()`
  - `drained()`
  - `begin_shutdown()`
  - `close()`
  - `seal_shutdown()`

### `mediadl/services/server_owner.py`

One bounded, read-only owner snapshot through the existing trusted SSH owner.

- `parse_snapshot(raw)` — Accept bounded known fields only, never forward remote text to the UI.
- `snapshot_rows(snapshot)` — Presentation uses the common size/time formatters and explicit unknowns.
- `external_probe(url, fingerprint, cancelled)` — A bounded probe from the owner's computer, separate from service ready.
- **class `VpsOwnerSnapshot`** — Use the same SSH trust, cancellation and password lifetime as VPS actions.
  - `run(password, client)`

### `mediadl/services/settings_persistence.py`

Runtime settings: one atomic write and one latest pending snapshot.

- **class `SettingsPersistence`** — GUI owns revisions; only immutable snapshots reach the disk worker.
  - `__init__(settings, parent)`
  - `revision()`
  - `durable_revision()`
  - `durable_snapshot()` — Actual published bytes, available before the public committed ACK.
  - `drained()`
  - `saved()`
  - `request_save()`
  - `begin_shutdown()` — Reject new requests; finish the latest accepted snapshot for A8.

### `mediadl/services/statistics.py`

Bounded local log archive. One writer; producers never wait for SQLite.

- `feature_event(kind, value, *, event_id)` — One typed milestone owner shared by playback, copies and server tools.
- **class `ArchiveHandler`**
  - `__init__(path, *, max_rows, queue_bytes, interval_seconds, track_activity, rollup_rows)`
  - `emit(record)`
  - `record_playback(payload)` — Nonblocking typed events, sharing the existing bounded writer.
  - `record_feature(kind, value, *, event_id)`
  - `record_history_action(kind, data, *, event_id)` — Admission is separate from the post-commit action acknowledgement.
  - `record_room_summary(payload)` — Persist only consent-confirmed cumulative evidence, through this writer.
  - `record_owner_snapshot(payload)` — Freeze one result of the trusted SSH owner, without disk on the caller.
  - `add_history_listener(callback)`
  - `add_achievement_listener(callback)`
  - `acknowledge_notification(identity)`
  - `pending_notifications()`
  - `flush()`
  - `drain(timeout)`
  - `begin_shutdown()`
  - `drained()`
  - `close()`
  - `snapshot()`
- `get_archive()`
- `close_archive()` — Also used when bootstrap failed before there was a BootstrapResult.

### `mediadl/services/system_sleep.py`

Системные события сна и пробуждения для окна и службы MDA.

- `windows_power_event(message, wparam)` — Какой переход несёт WM_POWERBROADCAST; остальные события не трогать.
- **class `_WindowsPowerFilter`**
  - `__init__(dispatch)`
  - `nativeEventFilter(event_type, message)`
- **class `SystemSleepMonitor`** — logind на Linux, WM_POWERBROADCAST на Windows; сроками сон не угадывать.
  - `__init__(parent)`
  - `start(app)` — Подписаться до работы фоновых процессов; отсутствие шины не рушит GUI.
  - `stop()`

### `mediadl/services/vps_install.py`

Сервер комнат на чужом VPS: поставить и снять одной кнопкой из приложения.

- **class `InstallError`** — Отказ с текстом, готовым к показу человеку.
- **class `UntrustedHostKeyError`** — SSH показал ключ, который человек ещё явно не подтвердил.
  - `__init__(host, fingerprint, previous)`
- **class `Target`** — Куда ставим. Пароля здесь нет намеренно — он не хранится нигде.
- **class `Installed`** — Что получилось: адрес для приложения и отпечаток сертификата.
- `key_fingerprint(key)` — Отпечаток ключа хоста в том же виде, что показывает ssh.
- **class `KnownHosts`** — Ключи серверов, которые мы уже видели.
  - `__init__(path)`
  - `remembered(host)`
  - `remember(host, fingerprint)`
  - `forget(host)` — Забыть ключ — например, машину переустановили начисто.
- `server_files(sources)` — Что залить на сервер: (файл на диске, путь относительно каталога).
- `removal_files(sources)` — Что залить для снятия: один скрипт. Остального на машине не нужно.
- `settings_files(sources)` — Что залить ради настройки: один скрипт.
- `parse_room(output)` — Новый предел на комнату в байтах — из вывода скрипта.
- `parse_result(output)` — Вытащить адрес и отпечаток из вывода установщика.
- `parse_removal(output)` — Убедиться, что снятие дошло до конца.
- `system_name(os_release)` — Название системы из /etc/os-release.
- `busy_ports(listing)` — Порты, которые на машине уже кто-то слушает. Разбор вывода ``ss -ltn``.
- `installed_port(unit)` — Порт уже стоящего сервера — из файла его службы. Ноль — не стоит.
- `pick_port(preferred, busy, mine)` — Порт для сервера: занятый чужим не берём никогда.
- `as_user(user, command)` — Права root: у самого root они уже есть, остальным — через sudo.
- `install_command(user, port, address, room_mb, *, staging)` — Команда установки. Не root — через sudo, пароль придёт в stdin.
- `configure_command(user, room_mb, *, staging)` — Команда настройки: размер комнаты. Ноль — без ограничения.
- `remove_command(user, *, staging)` — Команда снятия. Тот же скрипт, что едет в комплекте приложения.
- **class `_ProgressChannel`** — Observe partial window writes, not just SFTP's completed 32KiB chunks.
  - `__init__(channel, activity, response)`
  - `__getattr__(name)`
  - `send(data)`
  - `recv(count)`
  - `window_progress()`
- **class `Remote`** — Работа на чужой машине по SSH: подключение, файлы, команды.
  - `__init__(target, *, sources, known_hosts, say)`
  - `cancel()` — Only request cancellation on the GUI thread; close runs elsewhere.
  - `connect(password)`
  - `run_command(client, command, *, allow_failure)`
- **class `VpsInstall`** — Одна установка: подключились, залили, запустили, прочли результат.
  - `__init__(target, *, sources, port, room_mb, known_hosts, say)`
  - `run(password, client)` — Поставить сервер. Пароль нигде не сохраняется.
- **class `VpsRemove`** — Снятие сервера: тем же скриптом из комплекта, что и ставили.
  - `run(password, client)` — Снять сервер. Пароль спрашивается заново: мы его не храним.
- **class `VpsConfigure`** — Настройка уже поставленного сервера: размер комнаты.
  - `__init__(target, *, room_mb, sources, known_hosts, say)`
  - `run(password, client)` — Задать размер комнаты. Возвращает новый предел в байтах.
- **class `VpsLogs`** — Скачать журнал службы и отдельные пользовательские отчёты.
  - `run(password, destination, client)`
- **class `_StderrTail`** — Вычитывать stderr удалённой команды параллельно с её stdout.
  - `__init__(stream)`
  - `tail(count)`
- **class `_HostKeyPolicy`** — Пропустить лишь ключ, который человек уже явно подтвердил.
  - `__init__(known, say)`
  - `missing_host_key(_client, hostname, key)`
- **class `VpsInstaller`** — Установка и снятие в фоне: интерфейс не должен ждать чужой apt.
  - `__init__(parent)`
  - `busy()`
  - `defaultUser()`
  - `defaultSshPort()`
  - `install(host, user, password, ssh_port, server_port, room_mb)` — Поставить сервер. Пароль не сохраняется и не уходит в журнал.
  - `configure(host, user, password, ssh_port, room_mb)` — Изменить размер комнаты у уже поставленного сервера.
  - `remove(host, user, password, ssh_port)` — Снять сервер с машины. Пароль спрашивается заново: мы его не храним.
  - `downloadLogs(host, user, password, ssh_port)` — Выгрузить журнал собственного VPS в Downloads после ввода пароля.
  - `inspectServer(host, user, password, ssh_port)` — Read one owner snapshot; reuse SSH trust and the serial operation owner.
  - `seal_shutdown()`
  - `shutdown()`
  - `trustHostKey(host, fingerprint)` — Сохранить только ключ из последнего показанного пользователю вопроса.
- **class `_Task`** — Одна работа на чужой машине. Пароль не переживает задачу.
  - `__init__(owner, target, password)`
  - `cancel()`
  - `run()`
- **class `_InstallTask`**
  - `__init__(owner, target, password, port, room_mb)`
- **class `_ConfigureTask`**
  - `__init__(owner, target, password, room_mb)`
- **class `_RemoveTask`**
- **class `_LogsTask`**
  - `__init__(owner, target, password, destination)`
- **class `_OwnerTask`**

## ui

*Контроллеры и модели для QML*

### `mediadl/ui/bridge.py`

Закрытый локальный API между службой MDA и плагином Decky.

- `socket_name()` — Имя API; на Linux — закрытый каталог текущего пользователя.
- **class `LocalApiBridge`** — Небольшой разрешительный API, без доступа к произвольным слотам Qt.
  - `__init__(controllers, parent)`
  - `name()`
  - `start()`
  - `close()`
  - `reset_clients()` — Убрать старые соединения Decky, сохранив слушающий сокет.
  - `call(method, params)`
  - `snapshot(params)`

### `mediadl/ui/controllers/achievement_controller.py`

Event-driven durable achievement inbox, independent of dashboard reads.

- **class `AchievementController`**
  - `__init__(settings, archive, repository, parent)`
  - `pending()`
  - `canPresent()`
  - `setPresented(presented)`
  - `modalOpened()`
  - `modalClosed()`
  - `check()`
  - `acknowledge(identity)`
  - `drained()`
  - `seal_shutdown()`
  - `shutdown()`

### `mediadl/ui/controllers/app_controller.py`

Контроллер приложения: тема, окно, общие сведения, системные действия.

- **class `AppController`** — Связывает QML с настройками темы, окном и системными операциями.
  - `__init__(boot, parent, *, settings_store)`
  - `sessionEnding()` — Отличить выход из сеанса от нажатия крестика в окне.
  - `cancelSessionHandoff()` — Обычный выход отменяет подготовленную передачу комнаты.
  - `toggleTheme()` — Быстрое переключение светлая ↔ тёмная.
  - `systemThemeChanged()`
  - `currentRoute()`
  - `navigate(index)`
  - `navigateTo(route)` — Открыть именованный раздел, не привязывая QML к его номеру.
  - `appVersion()`
  - `appFullVersion()` — Версия с номером сборки — по ней видно, что именно у пользователя.
  - `buildNumber()`
  - `buildDate()`
  - `releaseNotesAvailable()`
  - `releaseNotesTitle()`
  - `releaseNotesBody()`
  - `releaseNotesStyle()`
  - `releaseNotesDate()`
  - `startupDialogsPending()`
  - `request_release_notes_if_needed()` — Показать заметку один раз после первого кадра новой версии.
  - `openReleaseNotes()` — Открыть текущую заметку вручную по клику на номер версии.
  - `deckyPluginState()`
  - `deckyPluginDetail()`
  - `deckyPluginIsUpdate()`
  - `deckyPluginIsReinstall()`
  - `deckyPluginInstalled()`
  - `deckyPluginBusy()`
  - `requestDeckyPluginIfNeeded()` — Показать предложение только один раз за этот запуск.
  - `laterDeckyPlugin()`
  - `requestDeckyPluginReinstall()` — Повторить установку по явному выбору человека, даже если версии равны.
  - `installDeckyPlugin()`
  - `uninstallDeckyPlugin()` — Удалить только наш плагин через Decky, не блокируя окно приложения.
  - `seal_shutdown()`
  - `shutdown()`
  - `ytdlpVersion()`
  - `ffmpegPath()`
  - `ffmpegAvailable()`
  - `toolsChanged()` — Пути к внешним программам перечитаны — обновить интерфейс.
  - `missingComponents()` — Чего не хватает из поставки. Пустая строка — всё на месте.
  - `legalNotice()`
  - `isPortable()`
  - `removableMediaUrl()` — Первый подключённый накопитель для диалогов выбора папки.
  - `pythonVersion()`
  - `startupWarnings()` — Предупреждения запуска для всплывающих карточек.
  - `openPath(path)` — Открыть файл или папку системным обработчиком.
  - `revealInExplorer(path)` — Открыть папку и выделить файл.
  - `openLogsFolder()`
  - `readLogTail(lines)`
  - `toLocalFile(url)`
  - `toFileUrl(path)`

### `mediadl/ui/controllers/background.py`

Долгая работа контроллеров — в пуле потоков, чтобы окно не замирало.

- **class `Job`** — Долгая работа в пуле: окно остаётся живым.
  - `__init__(work)`
  - `run()`

### `mediadl/ui/controllers/converter_controller.py`

Контроллер страницы локального аудиоконвертера.

- **class `_ConversionEvents`** — A task can be retried; events still belong to one worker instance.
  - `__init__(owner, worker)`
  - `progress(task_id, value, stage)`
  - `finished(task_id, path, warning)`
  - `failed(task_id, error)`
  - `cancelled(task_id)`
- **class `ConverterController`** — Выбор файла, анализ и управление одной локальной конвертацией.
  - `__init__(settings, boot, parent)`
  - `formatOptions()`
  - `bitrateOptions()`
  - `bitrateEnabled()`
  - `outputFormat()`
  - `setOutputFormat(value)`
  - `audioBitrate()`
  - `setAudioBitrate(value)`
  - `outputDirectory()`
  - `setOutputDirectory(value)`
  - `outputStem()`
  - `setOutputStem(value)`
  - `outputPath()`
  - `sourcePath()`
  - `sourceName()`
  - `sourceSummary()`
  - `audioSummary()`
  - `analyzing()`
  - `converting()`
  - `canConvert()`
  - `progress()`
  - `indeterminate()`
  - `stage()`
  - `completed()`
  - `warning()`
  - `selectFile(value)`
  - `start()`
  - `cancel()`
  - `seal_shutdown()` — Close admission without publishing signals or waiting for work.
  - `drained()`
  - `shutdown()`

### `mediadl/ui/controllers/history_controller.py`

Контроллер истории загрузок для QML.

- **class `_Snapshot`**
- **class `HistoryController`** — Список, фильтрация и действия над записями истории.
  - `__init__(settings, parent)`
  - `mediaTypeFilters()` — Виды записей для отбора. Подписи берутся у модели.
  - `statusFilters()` — Состояния для отбора: в истории лежит только законченное.
  - `model()`
  - `follow(queue)` — Читать историю после подтверждения её записи, включая ошибки.
  - `refresh()`
  - `setDateRange(date_from, date_to)`
  - `resetFilters()`
  - `platforms()`
  - `deleteRecord(record_id)` — Request deletion; the success notice follows its database ACK.
  - `deleteRecordWithFile(record_id)` — Удалить запись вместе с файлом — только после подтверждения пользователя.
  - `clearHistory()`
  - `actionBusy()`
  - `sourceUrl(record_id)`
  - `copyUrl(record_id)`
  - `record(record_id)`
  - `seal_shutdown()`
  - `shutdown()`
  - `totalCount()`
  - `totalSizeText()`
  - `visibleCount()`

### `mediadl/ui/controllers/link_controller.py`

Контроллер главного экрана: разбор ссылок, анализ, списки форматов.

- **class `_AnalysisTask`** — Фоновое получение метаданных — интерфейс не блокируется.
  - `__init__(controller, url, token)`
  - `run(stop)`
- **class `LinkController`** — Разбор ссылок и подготовка параметров загрузки.
  - `__init__(metadata, settings, boot, parent)`
  - `formatModel()`
  - `playlistModel()`
  - `subtitleModel()`
  - `foundUrls()`
  - `foundCount()`
  - `foundSummary()`
  - `itemsWord(count)` — «элемент», «элемента», «элементов» — для окна плейлиста.
  - `pasteFromClipboard()`
  - `clearLink()`
  - `setDroppedText(text)` — Перетаскивание текста в окно.
  - `importUrlsFromFile(path)` — Импорт списка ссылок из TXT-файла.
  - `analyze(url)`
  - `analyzeUrl(url)`
  - `seal_shutdown()`
  - `shutdown()`
  - `hasMedia()`
  - `media()`
  - `audioLanguageChoices()`
  - `audioLanguage()`
  - `audioLanguageRow()`
  - `setAudioLanguage(value)`
  - `mode()`
  - `setMode(value)`
  - `qualityKey()`
  - `setQualityKey(value)`
  - `container()`
  - `setContainer(value)`
  - `audioFormat()`
  - `setAudioFormat(value)`
  - `audioBitrate()`
  - `setAudioBitrate(value)`
  - `allowTranscode()`
  - `setAllowTranscode(value)`
  - `warnings()` — Предупреждения о выбранном сочетании параметров.
  - `estimatedSizeText()`
  - `qualityDetail()`
  - `qualityRow()`
  - `qualityLabel()`
  - `buildOverrides()` — Собрать параметры выбранной загрузки для менеджера очереди.
  - `mediaInfoObject()` — Готовые метаданные — очередь не запрашивает их повторно.
  - `take_media_info()`
  - `allUrls()`
  - `selectedPlaylistUrls()` — Ссылки выбранных элементов плейлиста.
  - `defaultDirectory()`
  - `formatSize(value)`

### `mediadl/ui/controllers/playback_controller.py`

Общее для просмотра в одиночку и вместе.

- **class `_PlayerEvents`** — Receive queued signals in Qt, only for the controller's exact player.
  - `__init__(owner, player)`
  - `retire()`
  - `state_changed()`
  - `volume_step(direction)`
  - `crashed(will_restart)`
  - `failed(message)`
  - `finished()`
  - `geometry_changed(x, y, width, height)`
  - `full_screen_requested()`
  - `full_screen_left()`
  - `audio_devices_changed(devices)`
  - `chapters_changed()`
- **class `PlaybackController`** — Плеер, окно и горячие клавиши — без единой строчки про сервер.
  - `__init__(settings, cookies, boot, parent, *, remote_sources)`
  - `sourceTitle()`
  - `downloading()`
  - `downloadProgress()` — Доля от нуля до единицы. Минус один — размер ещё неизвестен.
  - `downloadText()` — Строка под полосой: скорость и сколько ещё ждать.
  - `downloadRanges()` — Скачанные на диск диапазоны в долях файла — второй слой ленты.
  - `bufferTargetRange()` — Окно, без которого просмотр сейчас не продолжится, в долях файла.
  - `playing()`
  - `playbackReady()`
  - `clipOpen()` — Есть ли ролик в проигрывателе — открытый, открывающийся или
  - `position()`
  - `duration()`
  - `timeText(seconds)` — Время под лентой перемотки — теми же словами, что и везде.
  - `chapterMarks()` — Засечки ленты: где начинается каждая глава открытого файла и как зовётся.
  - `timelineText(seconds, marks)` — Подпись точки на ленте: глава под ней, если главы есть, и время.
  - `seekable()`
  - `buffering()`
  - `bufferingText()`
  - `overlayVisible()`
  - `clickThrough()`
  - `volume()`
  - `opacity()`
  - `audioDevices()` — Куда можно вывести звук. Первым — «как в системе».
  - `audioDevice()`
  - `playerAvailable()`
  - `noPlayerText()` — Что показать, когда проигрывателя нет. Одни слова на всё.
  - `fileFilter()` — Один список видеоформатов для обеих страниц просмотра.
  - `clicksHotkey()`
  - `hotkeyHints()` — Что действительно занято, а не что записано в настройках.
  - `setAudioDevice(device)` — Запомнить устройство вывода и увести звук туда же сейчас.
  - `trackLookText()` — Ход разбора словами — для окна, пока выбирать ещё не из чего.
  - `trackLookShare()`
  - `keepTrackClip(row, keep)` — Оставить ролик в деле или убрать его. Файл на диске не трогается.
  - `trackClips()` — Строки окна: ролик, его звуковые дорожки и его субтитры.
  - `chooseTracks(audio, subtitles)` — Выбранное построчно: номер дорожки или ``-1`` — никакой.
  - `refuseSubtitles(audio)` — «Без субтитров»: дело делаем, подписи не берём, звук — выбранный.
  - `cancelTracks()` — «Отмена» — отмена действия, а не отказ от дорожек.
  - `setVolume(volume)`
  - `previewVolume(volume)` — Применить звук во время движения ползунка, пока не записывая JSON.
  - `toggleOverlay()` — Показать или спрятать окно.
  - `toggleClickThrough()` — Пропускать клики сквозь окно или ловить их.
  - `setOpacity(opacity)`
  - `previewOpacity(opacity)` — Показать прозрачность вживую; запись делается один раз при отпускании.
  - `seekStep()` — Шаг перемотки в секундах — один и для клавиш, и для кнопок.
  - `fullScreen()`
  - `leaveFullScreen()` — Вернуть окно из полного экрана. Вне его — ничего не делать.
  - `toggleFullScreen()` — Развернуть окно на весь экран и вернуть обратно.
  - `refreshPauseAutoHide()` — Сразу применить настройку автоскрытия к уже открытому окну.
  - `sync_player_logging()` — Сменить подробность журнала уже работающего libmpv процесса.
  - `reinstallHotkeys()` — Перечитать сочетания из настроек. Зовётся после переназначения.
  - `system_suspend()` — Остановить сеть и снять ложную готовность плеера перед сном.
  - `system_resume()` — Вернуть процесс или страницу проигрывателя после пробуждения.
  - `seal_shutdown()` — Close admission before any externally reentrant Qt shutdown signal.
  - `begin_shutdown()` — Request stop, retaining every owner until its physical drain.
  - `drained()`
  - `shutdown()`
  - `togglePlayback()` — Пауза или продолжение. Вместе — через комнату, одному — напрямую.
  - `seekTo(position)` — Перемотка.
  - `seekBy(seconds)` — Перемотка на столько-то секунд от нынешнего места.

### `mediadl/ui/controllers/player_controller.py`

Просмотр в одиночку: тот же плеер, но без комнаты и без сервера.

- **class `_BookmarkState`** — One opened source epoch; unconfirmed restoration forbids saving zero.
- **class `_CollectionRequest`**
- **class `PlayerController`** — Плейлист из ссылок, файлов и папок — и один зритель.
  - `__init__(settings, cookies, boot, parent)`
  - `playlist()`
  - `playlistCount()`
  - `hasNext()`
  - `hasPrevious()`
  - `orders()`
  - `order()`
  - `lastFolder()`
  - `collectionBusy()`
  - `collectionMessage()`
  - `savePlaylistCollection(name)` — Save only an explicit immutable playlist selection, without GUI disk reads.
  - `loadSavedFolder()`
  - `addLink(url)`
  - `addFile(file_url)`
  - `addFiles(file_urls)`
  - `addFolder(folder_url)`
  - `removeItem(item_id)`
  - `clearPlaylist()`
  - `setOrder(order)` — Сменить порядок и сразу пересортировать список.
  - `seal_shutdown()`
  - `drained()`
  - `begin_shutdown()`
  - `shutdown()`
  - `moveItem(item_id, position)`
  - `playItem(item_id)`
  - `playNext()`
  - `playPrevious()`
  - `togglePlayback()`
  - `seekTo(position)`
  - `stop()`
  - `system_suspend()`

### `mediadl/ui/controllers/queue_controller.py`

Контроллер очереди загрузок для QML.

- **class `QueueController`** — Мост между менеджером очереди и списком задач в интерфейсе.
  - `__init__(manager, settings, parent)`
  - `model()`
  - `setPresented(presented)` — Показываются ли сейчас модели очереди хотя бы на одной странице.
  - `setPace(pace)` — Как часто обновлять список. Режим задаёт ``PowerSaver``.
  - `addUrl(url, overrides)`
  - `addFromAnalysis(overrides, mediaInfo)` — Добавить задачу с уже полученными метаданными — повторный анализ не нужен.
  - `addMany(urls, overrides)`
  - `cancel(task_id)`
  - `resolveConflict(task_id, action)` — Ответ пользователя на вопрос о совпавшем имени файла.
  - `retry(task_id)`
  - `remove(task_id)`
  - `pauseTask(task_id)`
  - `resumeTask(task_id)`
  - `toggleTask(task_id)`
  - `togglePauseAll()`
  - `clearFinished()`
  - `copyUrl(task_id)`
  - `outputPath(task_id)`
  - `taskDetails(task_id)`
  - `activeCount()`
  - `runningCount()`
  - `totalCount()`
  - `previewModel()` — Первые задачи очереди — для сводки на главном экране.
  - `paused()`
  - `totalSpeedText()`
  - `hasFinished()`
  - `restorePending()`

### `mediadl/ui/controllers/settings_controller.py`

Контроллер экрана настроек.

- **class `SettingsController`** — Чтение и запись настроек из QML.
  - `__init__(settings, cookies, boot, parent, *, queue, settings_store)`
  - `get(path)`
  - `set(path, value)`
  - `downloadDirectory()`
  - `showAdvanced()` — Показывать ли расширенные строки настроек.
  - `closeAction()`
  - `showCompletionNotification()`
  - `monitorClipboard()`
  - `values()` — Все настройки одним словарём — QML читает их напрямую.
  - `autoHidePauseMinSeconds()`
  - `autoHidePauseMaxSeconds()`
  - `autostartLabel()`
  - `containerChoices()`
  - `audioFormatChoices()`
  - `audioBitrateChoices()`
  - `hardwareChoices()`
  - `browserChoices()` — Только те браузеры, которые на этой машине есть.
  - `conflictChoices()`
  - `closeChoices()`
  - `themeChoices()`
  - `languageChoices()`
  - `subtitleFormatChoices()`
  - `accentModeChoices()`
  - `logLevels()`
  - `setDownloadDirectory(path)`
  - `hotkeyRows()` — Действия, их сочетания и то, что в итоге получилось занять.
  - `formatHotkey(key, modifiers)` — Нажатие в окне настроек → строка сочетания. Пусто — так нельзя.
  - `setHotkey(action, combination)` — Назначить сочетание действию. Возвращает ответ человеку.
  - `cookieStatus()`
  - `hasCookies()`
  - `cookieAnswer()`
  - `cookieChecking()`
  - `setCookieBrowser(browser)`
  - `setCookieFile(url)` — Accept an import request; success is announced only after its ACK.
  - `forgetCookies()`
  - `checkCookies()` — Проверить выбранный источник cookies прямо сейчас; ответ — в `cookieAnswer`.
  - `seal_shutdown()` — Close admission before signals; final cleanup belongs to shutdown.
  - `shutdown()`
  - `drained()`
  - `cookieCleanupFailed()`
  - `detectedEncoders()`
  - `hardwareChecking()`
  - `cacheCleaning()`
  - `testHardwareEncoder()` — Проверить выбранный энкодер и вернуть сообщение для пользователя.
  - `ffmpegPath()`
  - `ffprobePath()`
  - `ytdlpVersion()`
  - `logPath()`
  - `dataPath()`
  - `cacheSizes()`
  - `clearCaches()`
  - `setFfmpegPath(path)`
  - `resetSettings()`
  - `canUninstall()` — Есть ли что запускать. Из исходников удалять нечего.
  - `uninstall(purge)` — Запустить удаление приложения и уйти с дороги.

### `mediadl/ui/controllers/startup_controller.py`

Окно ожидания: что приложение делает прямо сейчас и сколько осталось.

- `downloading(name, version)`
- `outcome(name, version, installed)` — Чем кончилась установка. «Готово» о невставшем компоненте — неправда.
- **class `StartupController`** — Что показывает окно ожидания и чем оно занято.
  - `__init__(parent)`
  - `what()` — Что происходит прямо сейчас — словами.
  - `share()` — Доля сделанного, от нуля до единицы. Идёт только вперёд.
  - `failed()` — Главное окно не дало первого кадра; человеку нужен явный выход.
  - `phrases()` — Чем занять глаза. Разметка меняет их по кругу, но не сочиняет.
  - `say(what, share, *, stop)` — Показать этап. Зовётся и из главного потока, и из рабочего.
  - `fail(message)` — Показать отказ отрисовки, не закрывая окно ожидания вслепую.
  - `requestExit()` — Закрыть приложение по явному действию в окне отказа.
  - `start(work)` — Сделать долгое дело, не морозя окно: `finished` придёт в конце.
  - `seal_shutdown()`
  - `shutdown()`
  - `install(releases, *, stop)` — Поставить всё, что вышло. Зовётся из рабочего потока.

### `mediadl/ui/controllers/statistics_controller.py`

Dashboard reads run off the GUI thread and only while it is presented.

- **class `StatisticsController`**
  - `__init__(settings, archive, repository, parent)`
  - `snapshot()`
  - `busy()`
  - `error()`
  - `actionBusy()`
  - `actionMessage()`
  - `setHistoryFavorite(content, favorite)`
  - `removeHistoryCollection(collection)`
  - `recordRecapOpened(month)`
  - `setPresented(presented)`
  - `updatePresentation()` — Settings change the cached view, never schedule a dashboard read.
  - `refresh()`
  - `seal_shutdown()`
  - `shutdown()`

### `mediadl/ui/controllers/theme_controller.py`

Мост между наборами оформления и QML.

- **class `ThemeController`** — Токены текущего набора и переключение между наборами.
  - `__init__(settings, parent)`
  - `reload()` — Перечитать наборы с диска.
  - `builtinName()`
  - `seal_shutdown()`
  - `folder()` — Куда класть свой набор.

### `mediadl/ui/controllers/update_controller.py`

Мост к обновлению приложения: найти выпуск, спросить, скачать, поставить.

- **class `UpdateController`**
  - `__init__(parent)`
  - `check_soon()` — Спросить о новой версии через несколько секунд после запуска.
  - `install()`
  - `seal_shutdown()`
  - `shutdown()`
  - `drained()`
  - `later()`

### `mediadl/ui/controllers/watch_controller.py`

Мост между QML и совместным просмотром.

- **class `_ServerSpace`**
- **class `WatchController`** — Совместный просмотр для интерфейса.
  - `__init__(settings, cookies, boot, parent)`
  - `connected()`
  - `status()`
  - `roomCode()`
  - `inRoom()`
  - `roomReserved()`
  - `isHost()`
  - `noServerWords()`
  - `members()` — Участники комнаты с подписью о том, чем каждый занят.
  - `memberCount()`
  - `browserPlayerUrl()` — Защищённая loopback-страница ролика для BrowserView Steam.
  - `fullscreenExitRevision()` — Номер принятого жеста выхода из BrowserView для Decky.
  - `canStartAnyway()` — Право продолжить решает сервер, в том числе при спящем хозяине.
  - `startAnyway()` — Продолжить без ожидания одной серверной операцией, сохранив комнату.
  - `waitingNames()`
  - `everyoneReady()`
  - `roomRunning()` — Комната идёт или запустится сама — кнопка тогда «Пауза».
  - `controlWithoutClip()` — Управлять комнатой можно и без своего плеера — по её часам.
  - `waitText()` — Кого ждём и сколько примерно. Считаем по самому отстающему.
  - `canControl()` — Можно ли нам управлять просмотром комнаты.
  - `grantControl(peer_id, allowed)` — Выдать или отобрать право управлять просмотром. Только хозяин.
  - `maxMembers()`
  - `publishing()`
  - `publishingProgress()`
  - `publishingStage()`
  - `publishingItemId()` — Чью строку очереди рисовать по своим числам, а не по серверным.
  - `queue()` — Очередь комнаты с готовой подписью к каждой строке.
  - `queueCount()`
  - `hasNext()` — Есть ли готовый ролик, который можно включить прямо сейчас.
  - `nowPlaying()` — Выбран ли сейчас ролик комнаты.
  - `driftText()` — Расхождение с комнатой — про ролик, который смотрят.
  - `lastRoomCode()`
  - `servers()` — Список для главного меню: имя, адрес и чем этот сервер особенный.
  - `setAnalyticsConsent(server_id, enabled)`
  - `setAnalyticsPseudonym(server_id, text)`
  - `refreshAnalyticsConsent()`
  - `sync_player_logging()`
  - `diagnostic_destination()` — Снимок адресата и живого токена: вызывать только в потоке Qt.
  - `selectDiagnosticServer(server_id)` — Закрепить согласованный защищённый сервер независимо от комнаты.
  - `diagnosticServerId()`
  - `diagnosticServerName()`
  - `diagnosticSendStatus()`
  - `sendDiagnosticNow()` — Запросить один свежий снимок через общую очередь диагностики.
  - `diagnostic_submission(report_id)`
  - `clearDiagnosticServer()` — Убрать адресат и отозвать его согласие вместе с очередью.
  - `setDiagnosticConsent(server_id, enabled)`
  - `serverCount()` — Количество сохранённых серверов для значка бокового меню.
  - `publicRooms()` — Открытые комнаты всех сохранённых серверов, готовые для QML.
  - `publicRoomCount()`
  - `roomPrivate()`
  - `setRoomPrivate(private)` — Задать режим следующей комнаты или изменить нынешнюю.
  - `joinPublicRoom(server_id, code)` — Одной кнопкой выбрать сервер и войти в открытую комнату.
  - `serverStorage()` — Сегменты квоты текущей комнаты на выбранном сервере.
  - `serverUrl()`
  - `serverName()`
  - `serverLink()` — Ссылка на выбранный сервер — её копируют и отдают друзьям.
  - `serverFingerprint()` — Отпечаток сертификата. Пусто — сертификат обычный, доверенный.
  - `selectServer(server_id)` — Переключиться на другой сервер.
  - `addServer(text)` — Добавить сервер по ссылке-приглашению или по адресу.
  - `removeServer(server_id)`
  - `refreshServerLoad()` — Обновить discovery всех серверов и квоту текущей комнаты.
  - `disconnectFrom(server_id)` — Отойти от сервера перед тем, как его снимать.
  - `forgetInstalled(server_id)` — Сервер снят с машины — значит, и в списке ему делать нечего.
  - `forgetServer(server_id)` — Убрать свой сервер из списка, не трогая машину.
  - `serverConfigured(server_id, room_bytes)` — Сервер принял новый размер комнаты.
  - `rememberInstalled(address, fingerprint, name)` — Сервер, который приложение только что поставило само.
  - `rememberReinstalled(previous_id, address, fingerprint, name)` — Заменить именно обновлённый сервер, даже если сменился его порт.
  - `remember_server(address, fingerprint, name)` — Записать сервер, который приложение только что поставило само.
  - `connectToServer()`
  - `createRoom()`
  - `joinRoom(code)`
  - `resumeLastRoom()` — Вернуться в последнюю комнату только по явному действию пользователя.
  - `leaveRoom()`
  - `setSource(url)`
  - `uploadVideo(file_url)` — Поставить свой файл в очередь комнаты.
  - `clearMyQueue()` — Убрать свои ролики, включая текущий и ещё не предложенные.
  - `hasMyItems()` — Есть ли свои ролики в очереди либо уже на экране.
  - `uploadFolder(folder_url)` — Поставить в очередь всю папку — по ролику на строку.
  - `folderOrders()` — Чем сортировать папку. Тот же список, что у плеера.
  - `folderOrder()`
  - `setFolderOrder(order)` — Запомнить порядок: его выбирают один раз, а папок за вечер много.
  - `queueLink(url)` — Поставить в очередь ссылку — она готова к показу сразу.
  - `removeFromQueue(item_id)`
  - `clearSource()` — Убрать то, что смотрим сейчас. Экран пустеет у всех.
  - `playNext()` — Включить следующий готовый ролик очереди.
  - `togglePlayback()` — Пауза и продолжение. Хозяину всегда, остальным — по праву.
  - `seekTo(position)`
  - `system_suspend()` — Остановить часы комнаты и отложить discovery до пробуждения.
  - `system_resume()` — Ожидать новую комнату и вернуть плеер из проверенного источника.
  - `seal_shutdown()`
  - `drained()`
  - `handoff_flushed()`
  - `preserve_handoff_copy()` — Let Application retain the ready copy through every owner's drain.
  - `shutdown()` — Begin stop under Application's handoff lease; completion is drained.
  - `prepare_handoff()` — Подтвердить переход на сервере и сохранить билет для следующего режима.
  - `cancel_handoff()` — Отозвать билет при обычном выходе или явном действии человека.
  - `restore_handoff()` — Вернуться как тот же участник, не входя по коду заново.
  - `downloadFailed()` — Скачать не вышло, и попытку можно повторить.
  - `downloadErrorText()` — Почему не вышло. Всплывающее сообщение уходит, а кнопка остаётся.
  - `downloadDeclined()` — Участник отказался качать этот ролик и ждёт своего решения.
  - `cancelDownload()` — Отказаться качать ролик, который включила комната.
  - `resumeDownload()` — Вернуться к ролику, от которого отказались.
  - `retryDownload()` — Повторить загрузку ролика, которую отбил источник.

### `mediadl/ui/models/list_models.py`

Модели списков для QML.

- **class `DictListModel`** — Список словарей с именованными ролями для QML.
  - `__init__(roles, parent, *, primary_key)`
  - `rowCount(parent)`
  - `data(index, role)`
  - `roleNames()`
  - `reset(items)`
  - `append(item)`
  - `insert(position, item)`
  - `update_at(row, item)`
  - `remove_at(row)`
  - `clear()`
  - `index_of(key, value)`
  - `get(row)`
  - `indexOf(key, value)`
  - `__len__()` — Для Python. В QML — свойство ``count`` ниже.
  - `count()` — Число элементов для QML.
  - `items()`
- **class `FormatListModel`** — Список доступных форматов.
  - `__init__(parent)`
- **class `QueueListModel`** — Список задач очереди.
  - `__init__(parent)`
- **class `HistoryListModel`** — Записи истории загрузок.
  - `__init__(parent)`
- **class `PlaylistListModel`** — Элементы плейлиста в диалоге выбора.
  - `__init__(parent)`
  - `reset(items)`
  - `setSelected(row, value)`
  - `setAllSelected(value)`
  - `selectedIndices()`
  - `selectedCount()` — Сколько отмечено. Свойством: на нём держится счётчик в диалоге
- **class `SubtitleListModel`** — Доступные субтитры.
  - `__init__(parent)`
  - `setSelected(row, value)`
  - `selectedLanguages()`
  - `selectedManual()`
  - `selectedAutomatic()`
  - `selectedManualLanguages()`
  - `selectedAutomaticLanguages()`

## utils

*Разбор ссылок, имена файлов, пути, форматирование, журнал*

### `mediadl/utils/bitrate.py`

Битрейт ↔ размер файла ↔ длительность.

- `bytes_for(kbps, seconds)` — Сколько байт занимает поток такого битрейта за столько секунд.
- `kbps_for(size_bytes, seconds)` — Какой битрейт даёт файл такого размера на такой длительности.
- `seconds_for(size_bytes, kbps)` — Сколько секунд такого битрейта помещается в столько байт.

### `mediadl/utils/bounded_logging.py`

Конечные UTF-8 журналы для приложения, плеера и отдельного Decky backend.

- `limit_record(text, limit)` — Ограничить именно UTF-8 байты, сохранив начало и конец события.
- **class `BoundedFormatter`**
  - `format(record)`
- **class `BoundedRotatingFileHandler`** — Огромное событие и неверная настройка не отключают предел журнала.
  - `__init__(filename, maxBytes, backupCount, **kwargs)`
  - `format(record)`
  - `shouldRollover(record)`

### `mediadl/utils/coercion.py`

Значение из интерфейса — в тип поля.

- `coerce_value(value, kind)` — Привести ``value`` к ``kind``; негодное — ``ValueError`` или ``TypeError``.
- `kind_of(current)` — Тип поля по его нынешнему значению; ``bool`` раньше ``int`` — он его подкласс.

### `mediadl/utils/desktop_entry.py`

Ярлык freedesktop.org (``.desktop``): строка запуска и текст файла.

- `exec_value(command)` — Значение ключа ``Exec``: аргументы по правилам спецификации.
- `entry_text(*, name, command, comment)` — Текст ярлыка приложения, которое запускается командой ``command``.

### `mediadl/utils/filename.py`

Шаблоны имён файлов и санитизация под Windows (разделы 24–25 ТЗ).

- **class `ConflictPolicy`** — Поведение при совпадении имени файла.
- `sanitize_component(value, *, replacement)` — Очистить строку для использования как часть имени файла.
- `fit_stem(text, max_length, max_units, max_bytes)` — Обрезать основу имени по буквам, единицам UTF-16 и байтам UTF-8.
- `stem_room(directory)` — Сколько единиц UTF-16 остаётся основе имени файла в папке ``directory``.
- `is_reserved(stem)`
- `sanitize_filename(name, *, max_length, max_units, max_bytes, fallback)` — Полная санитизация основы имени файла (без расширения).
- `without_extension(name, known)` — Имя без расширения — только если это расширение из ``known``.
- `sanitize_relative_path(value)` — Очистить относительный путь (для плейлистов: ``Плейлист/Видео``).
- `apply_template(template, values)` — Подставить значения в шаблон имени.
- `build_template_values(*, title, author, platform, media_id, upload_date, width, height, fps, container, playlist, playlist_index, duration, quality)` — Собрать словарь переменных шаблона из метаданных.
- `resolve_output_path(directory, stem, extension, policy, *, taken, prepared_stem)` — Вычислить итоговый путь с учётом политики конфликтов.
- `validate_template(template)` — Проверить шаблон. Возвращает текст ошибки или ``None``.
- `subtitle_tag(path)` — Полная языковая метка из имени: ``media.en-US.srt`` → ``en-US``.
- `subtitle_language(path)` — Базовый язык субтитров по имени файла: ``media.ru.srt`` → ``ru``.
- `three_letter_language(code)` — Код языка для контейнеров семейства MP4: ``ru`` → ``rus``.

### `mediadl/utils/formatting.py`

Человекочитаемое форматирование размеров, скорости, времени (раздел 37 ТЗ).

- `format_size(num_bytes)` — ``1300000`` → ``1,24 МБ``. Для неизвестного значения — прочерк.
- `format_speed(bytes_per_second)` — ``8800000`` → ``8,4 МБ/с``.
- `format_eta(seconds)` — ``134`` → ``2 минуты 14 секунд``.
- `format_seconds(seconds, *, signed)` — Секунды с десятой: ``3.24`` → ``3,2 с``, со знаком — ``+0,4 с``.
- `format_duration(seconds)` — Длительность ролика в виде ``00:47`` или ``1:12:05``.
- `format_bitrate(kbits)` — ``1234.5`` (кбит/с) → ``1,2 Мбит/с``.
- `format_resolution(width, height)` — ``1080 × 1920`` — полное разрешение, а не только высота (раздел 28).
- `format_resolution_labeled(width, height)` — Для горизонтальных видео добавляет привычное ``1080p``.
- `orientation_of(width, height)` — ``vertical`` / ``horizontal`` / ``square`` / ``unknown``.
- `orientation_label(orientation)`
- `format_date(compact)` — ``20260804`` → ``04.08.2026``.
- `plural(number, one, few, many)` — Публичная обёртка над склонением (используется контроллерами интерфейса).

### `mediadl/utils/languages.py`

Canonical language tags shared by download choices and persisted options.

- `language_tag(value)` — Keep the full tag: choosing a regional track must remain explicit.

### `mediadl/utils/linux_media_sandbox.py`

Launch the trusted Linux media guard before decoding any media bytes.

- `popen_factory(trusted_executable, *, output_limit, encode_cpu_seconds)` — Use the exact-file launcher with an encoding-specific memory budget if requested.

### `mediadl/utils/logging.py`

Логирование с ротацией и маскированием секретов.

- `safe_url_for_log(url)` — Оставить от сетевой ссылки только схему и адрес сервера.
- `sanitize(text)` — Убрать из строки секреты. Используется и для логов, и для отчётов об ошибках.
- **class `SecretFilter`** — Маскирует секреты в сообщении и аргументах записи.
  - `filter(record)`
- **class `ContextFilter`** — Гарантирует наличие полей ``task`` и ``stage`` у каждой записи.
  - `filter(record)`
- `setup_logging(level, max_bytes, backup_count, to_console, archive)` — Настроить корневой логгер. Возвращает путь к файлу лога.
- `write_once(logger, level, message, *args)` — Отказ второго запуска — в отдельную конечную цепочку launch.log.
- `install_excepthook(target)` — Необработанные исключения пишутся в журнал, а не теряются.
- `set_level(level)`
- `read_log_tail(lines)` — Последние строки лога — для окна диагностики.

### `mediadl/utils/network.py`

Ограниченный DNS и отменяемое чтение HTTP без блокирования интерфейса.

- **class `ResponseTooLargeError`** — Сервер объявил или прислал больше разрешённого тела ответа.
- `close_socket(transport)` — Прервать также Windows recv у makefile без повторного close старого fd.
- `resolve_tcp(host, port, *, deadline, stopped, family)` — Два системных lookup, без очереди фоновых jobs после отмены.
- **class `HttpTransfer`** — Один HTTP-ответ с общим сроком и закрываемым до headers сокетом.
  - `__init__(cancelled)`
  - `cancel()`
  - `open_response(url, *, timeout, headers, method, data, ssl_context, verify_peer, redirects, use_proxy)` — Один ответ с отменой DNS/TCP/TLS/headers/body и общим сроком.
  - `read_bytes(response, *, maximum)` — Небольшой полный ответ; лимит действует до накопления тела.
  - `read_to(url, target, *, maximum, timeout)` — Сохранить полный ответ, удалив только собственную часть при отказе.
- **class `_HttpConnection`**
  - `__init__(owner, *args, **kwargs)`
  - `connect()`
- **class `_HttpsConnection`**
  - `__init__(owner, *args, verify_peer, **kwargs)`
  - `connect()`
- **class `_HttpHandler`**
  - `__init__(owner)`
  - `http_open(request)`
- **class `_HttpsHandler`**
  - `__init__(owner, context, verify_peer)`
  - `https_open(request)`
- **class `_KeepResponse`** — Pinned API не следует redirect и разбирает статус у своего владельца.
  - `http_response(request, response)`
- **class `_HttpRedirectHandler`**
  - `redirect_request(req, fp, code, msg, headers, newurl)`

### `mediadl/utils/numbers.py`

Число из чужого JSON — или ``None``.

- `as_int(value)`
- `as_float(value)`

### `mediadl/utils/paths.py`

Пути приложения: данные, кеш, логи, временные файлы, поиск бинарников.

- `local_path(value)` — Превратить путь из QML в :class:`Path` без ручной правки ``file:``.
- `is_frozen()` — Приложение запущено из сборки PyInstaller.
- `executable_dir()` — Каталог, в котором лежит исполняемый файл (или корень исходников).
- `project_root()` — Корень репозитория (каталог, содержащий ``src``).
- `server_sources()` — Исходники сервера комнат — их приложение ставит на чужой VPS.
- `components_manifest()` — Описание компонентов — то же, по которому собран установщик.
- `system_root()` — Каталог Windows. Оттуда берут системный tar — он читает 7z.
- `qml_root()` — Каталог с QML.
- `resources_root()` — Каталог ресурсов: значки, наборы оформления, изображения.
- `decky_plugin_archive()` — Встроенный в Linux-сборку архив плагина Decky.
- `is_portable()`
- `app_data_dir()` — Корневой каталог данных приложения.
- `logs_dir()`
- `temp_root()` — Корень временных каталогов: ``%LOCALAPPDATA%\MDA\temp``.
- `cache_dir()`
- `thumbnails_dir()`
- `database_path()`
- `statistics_path()` — Local archive owned by the application's logging worker.
- `settings_path()`
- `themes_dir()` — Наборы оформления пользователя: по подкаталогу на набор.
- `cookies_store_path()` — Локальная копия импортированного cookies.txt.
- `task_temp_dir(task_id)` — Отдельный временный каталог задачи.
- `default_download_dir()` — Папка загрузок по умолчанию: ``<Загрузки>\Video``.
- `removable_media_dirs(*, home, mount_roots)` — Найти подключённые съёмные накопители на Linux.
- `xdg_config_dir()` — Каталог настроек рабочего стола вне Windows: ``$XDG_CONFIG_HOME`` или ``~/.config``.
- `runtime_dir()` — Закрытый каталог сессии пользователя вне Windows.
- `autostart_entry()` — Ярлык автозапуска вне Windows: ``~/.config/autostart/mda.desktop``.
- `system_ca_bundle()` — Системный набор корневых сертификатов для OpenSSL внутри сборки.
- `relaunch_command()` — Чем запустить это же приложение заново — для ярлыков вне Windows.
- `updates_bin_dir()` — Куда приложение кладёт обновлённые компоненты.
- `find_binary(name, override)` — Найти бинарник (``ffmpeg``/``ffprobe``).
- `find_library(filename)` — Найти динамическую библиотеку по полному имени файла.
- `free_space_bytes(path)` — Свободное место на диске, где расположен путь (каталог может не существовать).
- `require_free_space(reservations)` — Проверить одновременные дополнительные файлы на каждом томе.

### `mediadl/utils/processes.py`

Процессы: запуск дочерних и вопросы о своём. Всё платформенное — здесь.

- **class `ProcessLimits`** — Windows Job committed memory and per-process user CPU, not RSS/wall time.
  - `__post_init__()`
- **class `_WindowsJob`** — A kernel-owned tree, assigned before its first instruction executes.
  - `__init__(*, resource_limits)`
  - `assign_and_resume(process, *, atomic_job)`
  - `wait_for_exit(process, timeout)` — Confirm physical exit even if Popen cached an early exit code.
  - `stop()`
  - `retire(process, deadline)` — Freeze births, capture exact live members, terminate and await each.
  - `close()`
- **class `_ProcessOwner`**
  - `__init__(*, job, token, root_fd, resources)`
  - `stop()`
  - `retire(process, deadline)` — Confirm physical tree exit; failure leaves this owner intact.
  - `close()`
- `popen_owned(*args, popen_factory, resource_limits, atomic_job, **kwargs)` — Spawn a tool with ownership of descendants until release_owned().
- **class `MediaFilePolicy`**
- `recover_media_profiles()` — Retire persisted native identities before profile removal/startup work.
- `media_probe_policy(executable)` — One native launch/input policy; failure never authorizes a weaker retry.
- `media_remux_policy(executable, *, output_limit, output_path, second_input)` — Copy video and audio through the native file policy, with optional soft subtitles.
- `media_encoding_cpu_budget(duration)` — Budget total CPU against the probed duration within the launcher range.
- `media_encode_policy(executable, *, output_limit, output_path, cpu_seconds, second_input, amf, muxer)` — Isolate encoding of one source file with an explicit CPU budget.
- `release_owned(process)` — Close the lease, native handles and remaining owned descendants once.
- `retire_owned(process, *, timeout)` — Confirm physical exit of the exact owned tree, then release it.
- `owned_resources_released(process)` — Whether optional native resources retired after the owner's drain.
- `iter_bounded_lines(stream, *, max_chars)` — Yield bounded tails of physical lines, with an explicit truncation flag.
- **class `OutputLimitError`** — A captured tool exceeded its explicit stdout or stderr byte budget.
- **class `PipeReader`** — One owned binary pipe, with a nonblocking bounded read and explicit EOF.
  - `__init__(stream)`
  - `read(limit)`
  - `close()`
- `stderr_pipe_descriptor()` — Duplicate only the inherited stderr pipe, including a windowed frozen app.
- `set_windows_stderr_pipe_nonblocking(descriptor)` — Set byte-pipe mode on captured stderr without querying read attributes.
- `capture_bounded(process, *, stdout_limit, stderr_limit, timeout, cancelled)` — Drain both binary pipes with bounded memory and no reader threads.
- `run_owned(arguments, *, timeout, cancelled, **kwargs)` — Capture one tool, polling cancellation; release only after reap.
- **class `ProcessSampler`** — Дельты только своего дерева; PID без времени рождения не является идентичностью.
  - `__init__(root_pid)`
  - `reset()`
  - `sample(now)`
- `process_alive(pid)` — Сомнение означает «жив»: уборка не должна трогать чужой writer.
- `quiet_kwargs(*, low_priority, utf8)` — Ключи ``subprocess.run`` и ``Popen`` для дочернего процесса без окна.
- `stop_tree(process)` — Снять процесс вместе с детьми.
- `foreign_env()` — Окружение для чужой программы: без того, что приложение ставило себе.
- `launch_detached(args, *, pass_fds)` — Запустить чужую программу и не ждать её.
- `windows_user_cpu_exceeded(process, seconds)` — Check final user CPU on the retained handle between periodic Job checks.
- `age_ms()` — Сколько прошло от запуска процесса до этой секунды, в миллисекундах.
- `io_bytes(pid)` — Сколько байт процесс прочитал и записал за жизнь; ``None`` — не узнать.

### `mediadl/utils/publication.py`

Публикация готового временного файла без гонки имён.

- **class `_Publication`**
- `publish_ready_many(entries, policy)` — Publish one prepared set; rollback all renames on a pre-commit failure.
- `recover_publications()` — Recover only durable intents, after acquiring the profile's startup lease.
- `publish_ready(source, target, policy)` — Потребить свой готовый staged-файл и вернуть фактический путь.

### `mediadl/utils/publication_journal.py`

Durable rename intents for the existing publication transaction owner.

- `journal_root()`
- **class `PublicationJournal`** — Write intent before rename; commit before destructive backup cleanup.
  - `__init__(path)`
  - `before_move(source, target, identity)`
  - `commit(disposable)`
  - `finish()`
  - `read(path)`

### `mediadl/utils/sparse.py`

Разреженный файл: дыра в нём не занимает диска. Всё платформенное — здесь.

- `mark_sparse(output)` — Пометить открытый файл разреженным, пока в нём ничего не записано.

### `mediadl/utils/state_file.py`

Чтение и атомарная замена маленьких файлов состояния без гонки Windows.

- `read_text(path, encoding)`

### `mediadl/utils/threads.py`

Потоки Qt без следов: задачи пула и объекты чужих потоков.

- `take_queued(pool, task)` — Снять с пула ещё не начатую задачу; ``False`` — она идёт или прошла.

### `mediadl/utils/url_parser.py`

Извлечение и нормализация ссылок из произвольного текста (раздел 7 ТЗ).

- **class `ParsedUrl`** — Результат разбора одной ссылки.
  - `is_known_platform()`
- `extract_urls(text, *, include_bare)` — Найти все ссылки в тексте, сохранив порядок и убрав дубликаты.
- `extract_first_url(text)`
- `domain_of(url)`
- `detect_platform(url)` — Человеческое имя платформы по домену. Не ограничивает список источников.
- `normalize_url(url)` — Каноническая форма ссылки для дедупликации задач.
- `parse(url)`
- `parse_many(text)`
- `looks_like_playlist(url)` — Быстрая эвристика до обращения к сети — нужна для подсказок в интерфейсе.
- `is_single_video_url(url)` — Ссылка указывает на один ролик, даже если несёт параметр плейлиста.
- `is_supported_scheme(url)` — Запрет опасных схем (``file:``, ``javascript:``) — требование раздела 32.

### `mediadl/utils/windows_media_sandbox.py`

Windows AppContainer creation for the existing owned-process launcher.

- **class `_UnsafeRegistryError`** — A private registry whose OS deletion could follow a link outside it.
- **class `_Capabilities`**
- **class `_SidAndAttributes`**
- **class `_AttributeTag`**
- **class `_ObjectBasicInformation`**
- **class `_Guid`**
- **class `_FileIdentity`**
- **class `_FileStandard`**
- **class `_FileBasic`**
- **class `_Windows`**
  - `__init__()`
  - `status(code)`
  - `profile()`
  - `executable(path)`
  - `duplicate(original, access, *, inherit)`
  - `require_player_duplex(stdin, stdout)`
  - `require_regular_input(handle)`
  - `require_separate_input_cursor(first, second)` — Require the same regular file and distinct Windows file objects.
  - `file_security(handle)`
  - `protect_new_output(handle)`
  - `sid_text(sid)`
  - `parent_user()`
  - `set_file_dacl(handle, sddl)`
  - `seal_private_registry(child, sid)` — Seal a newly owned profile before its primary thread can execute.
  - `seal_private_storage(sid)` — Seal only a newly registered, unlaunched profile; never shared data.
  - `output_grant(handle, sid, *, grant)`
  - `environment()`
  - `system_directory()`
  - `attributes(sid, handles, job, *, amf)`
- **class `_OutputFile`** — Pin one new file and retire only its unique package grant after drain.
  - `__init__(api, path, *, create)`
  - `grant(sid, *, enable)`
  - `close()`
- `profile_records_root()` — Persistent intents must survive cache cleanup and abnormal shutdown.
- `recover_profiles()` — Recover validated, dead-owner native profiles, never foreign names.
- **class `_ProfileLease`** — A launch resource, retired by the existing Job owner after native exit.
  - `__init__(api)`
  - `__enter__()`
  - `bind_child(handle, pid)`
  - `retain_profile()` — Keep an unverified OS profile; its durable marker is already set.
  - `registry_sealed()` — A verified link-free, sealed registry makes OS deletion safe.
  - `prepare_output(path)`
  - `close()`
  - `__exit__(*_)`
- **class `_NativeResources`** — The existing owner's stack also retains the output retirement outcome.
  - `retired()`
- **class `_SandboxedPopen`**
  - `__init__(*args, trusted_executable, _owned_job, output_path, player_channels, second_input, amf, **kwargs)`
- `popen_factory(trusted_executable, *, output_path, player_channels, second_input, amf)` — Return a suspended Popen factory; caller must authenticate this binary.

### `mediadl/utils/windows_process_creation.py`

Atomic Win32 creation for the existing Job owner, with no reaper of its own.

- **class `StartupInfo`**
- **class `StartupInfoEx`**
- **class `ProcessInfo`**
- **class `WindowsCreation`**
  - `__init__()`
  - `checked(ok)`
  - `attribute_list(values)`
  - `created(executable, command, *, flags, environment, directory, attributes, stdio, inherit_handles)`
  - `transfer(process, target)`
- **class `_AtomicPopen`**
  - `__init__(*args, _owned_job, **kwargs)`
- `popen(*args, **kwargs)` — Creation factory only; the caller supplies and retains its existing Job.

## watch

### `mediadl/watch/analytics.py`

Playback evidence from existing player reports, with no timers or I/O.

- **class `PlaybackSample`**
- `content_identity(kind, value)` — Separate namespaces; preserve arbitrary URL query/auth identity.
- **class `PlaybackObserver`**
  - `__init__(submit, *, level, now, wall)`
  - `boundary(reason)` — Do not extrapolate the last observation to sleep/quit/restart.
  - `resumed()`
  - `flush()`
  - `observe(sample, *, room, shared, drift, uncertainty, content_id, history)`

### `mediadl/watch/browser_player.py`

Проигрыватель комнаты для SteamOS Gaming Mode.

- `loopback_stream(url)` — Адрес на этой машине, который страница может открыть сама, или "".
- **class `BrowserPlayer`** — PlayerPort поверх локальной страницы HTML5 video.
  - `__init__(parent)`
  - `page_url()`
  - `fullscreen_exit_revision()`
  - `position()`
  - `position_age_ms()`
  - `effective_speed()`
  - `play_confirmed_at_mono_ms()`
  - `play_confirmation_pending()`
  - `paused()`
  - `volume()`
  - `ready_to_play()`
  - `has_source()`
  - `analytics_sample()`
  - `duration()`
  - `buffering()`
  - `seeking()`
  - `seekable()`
  - `cache_duration()`
  - `buffer_sample()`
  - `cache_speed()`
  - `subtitle_tracks()`
  - `subtitle_track()`
  - `audio_track()`
  - `chapters()`
  - `defer_start()` — Keep source/control intent without creating another HTTP backend.
  - `resume_start()`
  - `start()`
  - `stop()`
  - `drained()`
  - `seal_shutdown()`
  - `begin_shutdown()`
  - `system_suspend()` — Старый доклад браузера после сна больше не подтверждает готовность.
  - `system_resume()` — Выдать Decky новый адрес страницы для пересоздания BrowserView.
  - `load(url, _audio_url)`
  - `unload()`
  - `set_paused(paused)`
  - `seek(position, *, exact)`
  - `set_speed(speed)`
  - `set_volume(volume)`
  - `set_visible(visible)`
  - `set_geometry(_x, _y, _width, _height, *, auto_size)`
  - `set_click_through(_enabled)`
  - `set_opacity(_opacity)`
  - `set_audio_device(_device)`
  - `request_audio_devices()`
  - `set_subtitle_track(_ordinal)`
  - `set_audio_track(_ordinal)`
  - `web_state()`
  - `media_path()`
  - `accept_report(report)` — Apply a report in the QObject thread, after the HTTP handoff.
  - `exchange_report(report)` — Передать доклад в Qt и вернуть странице актуальную команду.
- **class `_BrowserHandler`**
  - `log_message(_format, *_args)`
  - `do_GET()`
  - `do_POST()`

### `mediadl/watch/chapters.py`

Главы ролика: какие есть в файле, где какая и как называются.

- **class `Chapter`** — Глава: с какой секунды начинается и как названа в файле.
  - `fields()` — Поля для сообщения — тем же именам, что и на входе.
- `clean_chapters(value)` — Главы из чужих рук — по порядку времени и в допустимых пределах.
- `chapter_name(chapters, index)` — Как глава называется на экране.
- `chapter_marks(chapters)` — Засечки ленты: где начинается каждая глава и как она зовётся на экране.
- `name_at(marks, seconds)` — Имя главы, в которой лежит эта секунда, — по засечкам ленты.

### `mediadl/watch/fragmented.py`

Ролик комнаты фрагментами на диск и локальный адрес для проигрывателя.

- `playback_store(source)` — Resolve only a URL registered by our exact live fragment owner.
- **class `DownloadMap`** — Неизменяемый снимок для интерфейса, в байтах.
- `saved_fragments(folder)` — Есть ли в каталоге докачки хоть один законченный фрагмент — по его карте.
- **class `_StoppedError`**
- **class `_ByteSink`**
  - `write(data)`
- **class `ChunkStore`** — Один разреженный файл-подложка и атомарная карта готовых фрагментов.
  - `__init__(folder, url, remote, *, chunk_size)`
  - `start(index)`
  - `end(index)`
  - `size_of(index)`
  - `index_of(offset)`
  - `set_reader_demand(callback)`
  - `completed(index)`
  - `completed_indices()`
  - `completed_bits()` — Неизменяемый снимок карты для пакетных проверок планировщика.
  - `downloaded_bytes()`
  - `write(index, payload)`
  - `fail(error)`
  - `stop()`
  - `wake_readers()`
  - `wait_for(index, stopped)`
  - `read(start, length, output, *, stopped, waiting)`
  - `read_available(offset, count, stopped)` — Wait for one durable chunk; only the fixed file size permits EOF.
  - `ranges()`
  - `completion_snapshot()` — Одним захватом получить маску, байты, интервалы и полноту.
  - `complete()`
  - `publish(target)`
- **class `ChunkScheduler`** — Загрузка фрагментов по приоритетам: то, что ждёт плеер, раньше фона.
  - `__init__(store, fingerprint, stopped, on_map, on_playable, on_stall)`
  - `start()`
  - `schedule(index, priority)`
  - `set_target(position, duration, wanted)`
  - `forget_listeners()` — Больше никому не сообщать о фрагментах.
  - `wait_complete()`
  - `wait_stopped()` — Wait in the owning fetch worker, never in the GUI stop request.
  - `drained()`
  - `playable()`
  - `stop()`
- **class `_ReadLease`**
  - `__init__(connection)`
  - `input_ended()`
- **class `_Gateway`**
  - `__init__(store, token)`
  - `acquire_reader(connection)`
  - `release_reader(lease)`
  - `reader_waiting(lease, waiting)`
  - `handle_error(_request, _client_address)`
- **class `_GatewayHandler`**
  - `gateway()`
  - `log_message(_format, *_args)`
  - `do_HEAD()`
  - `do_GET()`
- **class `FragmentedMedia`** — Загрузчик и loopback-адрес одного ролика комнаты.
  - `__init__(url, folder, fingerprint, *, stopped, on_map, on_playable, on_stall)`
  - `playback_url()`
  - `playable()`
  - `saved_bytes()` — Байты законченных фрагментов на диске — то, что переживёт отказ.
  - `start()`
  - `set_target(position, duration, wanted)`
  - `wait_complete()`
  - `forget_listeners()`
  - `wait_stopped()` — Join download writers from their owning worker after close().
  - `publish(target)`
  - `drained()`
  - `begin_shutdown()`
  - `close()`

### `mediadl/watch/handoff.py`

Одноразовый билет комнаты между процессами SteamOS одного пользователя.

- `server_binding(url, fingerprint)` — Привязать секрет к адресу и сертификату без дублирования настроек.
- `save(ticket)` — Публиковать билет атомарно только в закрытом каталоге пользователя.
- `read()`
- `clear()`
- **class `HandoffFile`** — One serial file owner; only current replies can advance room handoff.
  - `__init__(parent)`
  - `snapshot()`
  - `drained()`
  - `saved()` — Physical drain and successful durable publication are separate facts.
  - `load()`
  - `publish(ticket)`
  - `publish_wait(ticket, *, cancelled, retain)` — Await durable ACK with Qt alive, retaining the copy past any timeout.
  - `begin_shutdown(*, discard_pending)`

### `mediadl/watch/hotkeys.py`

Глобальные горячие клавиши.

- **class `HotkeyError`** — Сочетание не удалось разобрать.
- `parse_hotkey(text)` — ``Ctrl+Alt+Space`` → ``(модификаторы, код клавиши)``.
- `from_qt(key, modifiers)` — Нажатие в интерфейсе → строка сочетания. Пусто — так нельзя.
- `describe_hotkey(text)` — Понятная подпись для интерфейса или объяснение, почему не годится.
- **class `_HotkeyFilter`** — Ловит WM_HOTKEY до того, как Qt его отбросит.
  - `__init__(dispatch)`
  - `nativeEventFilter(event_type, message)`
- **class `HotkeyManager`** — Регистрация сочетаний и раздача нажатий по именам действий.
  - `__init__(parent)`
  - `supported()`
  - `is_portal()`
  - `pending()`
  - `registered()` — Какие действия сейчас заняты — по имени действия.
  - `install()` — Подключить перехват сообщений. Вызывается один раз.
  - `register(action, combination, *, quiet)` — Занять сочетание под действие. Пустая строка отключает его.
  - `register_all(bindings, fallbacks)` — Занять набор сочетаний. Возвращает то, что удалось занять.
  - `unregister_all()`
  - `drained()`
  - `seal_shutdown()`
  - `begin_shutdown()`
  - `shutdown()`

### `mediadl/watch/linux_window.py`

Окно плеера Linux: Qt владеет окном и выводом кадра.

- **class `_RenderParam`**
- **class `_OpenGLInit`**
- **class `_OpenGLFbo`**
- **class `_MpvRenderer`** — Render API mpv; все вызовы кроме уведомления идут с текущим GL-контекстом.
  - `__init__(library, handle, redraw)`
  - `draw(width, height)`
  - `close()`
- **class `_X11VideoInput`** — Убрать область ввода у дочернего окна mpv, сохранив его изображение.
  - `__init__(parent)`
  - `sync()`
  - `close()`
- **class `LinuxOverlayWindow`** — Управляемое окно видео для Wayland render API или X11 wid.
  - `__init__(title, *, render, fit_resize)`
  - `attach_player(library, handle)`
  - `detach_player()`
  - `event(event)`
  - `exposeEvent(event)`
  - `sync_video_input()`
  - `shutdown()`
  - `set_requested_geometry(x, y, width, height)`
  - `set_click_through(enabled)`
  - `set_alpha(opacity)`
  - `mouseReleaseEvent(event)`
  - `moveEvent(event)`
  - `resizeEvent(event)`
  - `mousePressEvent(event)`
  - `mouseMoveEvent(event)`
  - `mouseDoubleClickEvent(event)`
  - `wheelEvent(event)`
  - `keyPressEvent(event)`
  - `closeEvent(event)`

### `mediadl/watch/local_copy.py`

Ролик комнаты скачивается фрагментами, но всегда остаётся на диске целиком.

- **class `_FolderLease`** — Одно идемпотентное владение: UI, worker или передача между режимами.
  - `__init__(folder)`
  - `close()`
  - `acquire(folder)`
- `format_selector(height)` — Строка выбора формата для yt-dlp под потолок высоты.
- `ready_file_selector(height)` — Готовый файл одним куском — без склейки раздельных дорожек.
- `ladder_steps(height)` — Ступени с высотой кадра: (высота, строка выбора формата).
- `format_ladder()` — Чем пробовать скачать: сверху вниз, от заказанного к терпимому.
- `copies_root()`
- `partials_root()`
- `partial_dir(url)` — Каталог недокачанного ролика — один на ссылку и между запусками.
- **class `_PartialUse`** — Serialize physical attempts and defer discard to their last writer.
  - `__init__()`
- `forget_partial(url)` — Недокачанное этого ролика больше не понадобится: комната его убрала.
- `trim_partials(current_url, keep)` — Оставить недокачанное нынешнего ролика и ещё самые свежие. Возвращает счёт.
- `new_copy_dir()` — Каталог под одну копию. В имени — номер нашего процесса.
- `sweep_orphans()` — Убрать копии, оставшиеся от прошлого запуска. Возвращает счёт.
- **class `Copy`** — Готовая копия ролика на диске.
- `copy_key(url, height)` — Ключ копии — сама ссылка.
- `remember_copy(folder, file, url, title, height, *, shown, scope)` — Записать опись рядом со скачанным файлом.
- `read_copy(folder)` — Ключ и копия по каталогу. ``None`` — описи нет или файла нет.
- `keep_as_copy(url, source, title, *, ours, scope)` — Сохранить копию без передачи lease вызывающему.
- `retain_as_copy(url, source, title, *, ours, scope)` — Записать уже готовый файл как копию этого адреса.
- `release_retained_copy(lease, *, discard)` — Отдать точную публикацию уборке, не удаляя её из-под читателя.
- `discard_copy(folder)` — Убрать точный результат публикации с обычной защитой читателей.
- `find_copy(url, height)` — Готовая копия этого ролика, если она ещё на диске.
- `touch_copy(copy)` — Копию снова смотрят: вытеснять надо не её. Показанная — обычная копия.
- `trim_cache(keep, budget)` — Оставить самые свежие копии в пределах бюджета. Возвращает убранное.
- `drop_unshown(*, through_scope)` — Убрать свои непоказанные копии: комнаты, где их ждали, больше нет.
- **class `_CancelledError`** — Загрузку прекратил пользователь. Не ошибка и не повод для сообщения.
- **class `_FetchSignals`**
- **class `_FetchTask`** — Одна загрузка. Живёт в своём пуле, чтобы не занимать общий.
  - `__init__(url, target, settings, cookies, signals, cancelled, pin, height, discard_partial, folder_lease)`
  - `run()` — Скачать копию, повторив попытку при отказе видеохостинга.
  - `release_folder_lease()` — Освободить только папку этой загрузки, в том числе до старта.
- **class `LocalCopy`** — Скачанная копия одного ролика: качает, докладывает, убирает за собой.
  - `__init__(settings, cookies, parent)`
  - `path()` — Готовый файл. Пусто — ещё не скачан.
  - `source_url()` — Original source owned by the current fetch, never its playback gateway.
  - `busy()`
  - `active_workers()` — Число ещё работающих загрузок, включая отменённую перед сном.
  - `download_map()`
  - `playable()`
  - `buffer_policy_ready()` — У нынешнего номера барьера известны и длительность, и скорость комнаты.
  - `fetch(url, pin)` — Начать загрузку. Готовая копия отдаётся сразу, без сети.
  - `set_buffer_policy(slowest_speed, duration, intent)` — Запомнить скорость самого медленного и длительность ролика.
  - `prioritize(position, duration, intent)` — Поднять окно у позиции перемотки комнаты выше фоновых фрагментов.
  - `cancel(*, discard_partial)` — Бросить загрузку; при окончательном отказе убрать и ``.part``.
  - `release()` — Копию больше не смотрим — но с диска не убираем.
  - `discard_unshown(through_scope)` — Retire only copies from rooms up to this process-local generation.
  - `handoff_copy_name()` — Имя только готовой текущей копии для защищённого билета комнаты.
  - `retain_source(source)` — Pin this exact LOAD, even when a later fetch replaces the UI copy.
  - `preserve_for_handoff(copy_dir)` — Удержать готовую копию сквозь все шаги закрытия сеанса.
  - `seal_shutdown()`
  - `begin_shutdown(*, defer_cleanup)` — Cancel accepted work; optionally retain the folder until player reap.
  - `finish_shutdown()` — Allow final folder release after the physical player barrier.
  - `drained()`
  - `shutdown()`

### `mediadl/watch/loopback_http.py`

Общий локальный HTTP-сервер с пределом обработчиков и срока простоя.

- **class `BoundedHTTPServer`** — Отклонять лишнее соединение до создания обслуживающего потока.
  - `__init__(address, handler)`
  - `stopping()`
  - `drained()` — Include the physical return after the request's final socket close.
  - `shutdown()`
  - `begin_shutdown()` — Seal request admission and interrupt sockets without joining serve_forever.
  - `server_close()`
  - `process_request(request, client_address)`
  - `process_request_thread(request, client_address)`
  - `handle_error(request, client_address)`
- **class `IdleLimitedHandler`** — Срок ожидания очередного запроса без срока на запись ответа.
  - `handle_one_request()`
  - `parse_request()`

### `mediadl/watch/overlay.py`

Положение и размер окна проигрывателя.

- **class `MonitorGeometry`**
- `use_win32_monitor_geometry(discover)` — Select the native monitor inventory for the Windows player process.
- `to_native_pixels(rect, ratio)` — Прямоугольник Qt, логические пиксели — в физические пиксели Windows.
- `screen_area()` — Рабочая область основного экрана в единицах окна, без панели задач.
- `screen_areas()` — Рабочие области всех подключённых экранов в единицах окна.
- `fits_on_screens(rect)` — Окно целиком доступно, в том числе на стыке нескольких мониторов.
- `default_geometry(width, height)` — Правый нижний угол — там оверлей мешает меньше всего.
- `fit_to_screen(rect)` — Не дать окну уехать за пределы экрана.
- `full_screen_rect(current)` — Весь экран, на котором сейчас окно, — вместе с панелью задач.
- `is_full_screen(rect)` — Занимает ли окно целиком экран, на котором стоит.
- `saved_geometry(watch)` — Где показать окно: запомненное место или угол по умолчанию.
- `remember_geometry(watch, rect)` — Запомнить положение окна в настройках.

### `mediadl/watch/personal_video.py`

Подготовка и отправка личного видео участника комнаты.

- `sweep_upload_leftovers()` — Убрать заготовки личного видео от прошлого запуска. Возвращает счёт.
- `own_preparations()` — Имена заготовок этого запуска — их уборка трогать не должна.
- `carried_subtitles(probe)` — Дорожки субтитров, которые доедут до комнаты текстом.
- `watch_http_url(websocket_url, endpoint)` — Построить HTTP endpoint рядом с ``.../ws`` сервера комнат.
- `limits_of(payload)` — Ответ сервера о месте: сколько примет сейчас, потолок и причина ожидания.
- `choose_treatment(*, size, ceiling, sensible_bytes, direct_container, direct_dimensions, direct_frame_rate, direct_video, direct_audio)` — «Как есть», «переложить» или «пережать».
- `bitrate_split(total_kbps, *, has_audio, source_audio_kbps)` — Поделить общий битрейт на видео и звук: (видео, звук) в кбит/с.
- `choose_quality(duration, ceiling)` — Оценка без сведений об исходнике: кадр и размер из общего планировщика.
- **class `RoomTooSmallError`** — Ролик не влезет в комнату даже в 480p. Текст — для человека, с числами.
- **class `EncodePlan`** — Что заказать кодировщику: кадр, битрейты и размер, к которому он целится.
- `floor_total_kbps(*, has_audio)` — Наименьший общий битрейт, при котором картинке достаётся её минимум.
- `room_needed(duration, *, has_audio)` — Потолок, начиная с которого ролик такой длины влезает в 480p, байт.
- `fits_within(ceiling, *, has_audio)` — Самый длинный ролик, который ещё влезает в потолок в 480p, секунд.
- `plan_encode(duration, ceiling, *, has_audio, source_video_kbps, source_audio_kbps, source_width, source_height, allow_1440p)` — Ступень лестницы и битрейты под потолок — или отказ ``RoomTooSmallError``.
- **class `_PrepareSignals`**
- **class `_DigestSignals`** — Ответ рабочего подсчёта SHA-256 перед отправкой.
- **class `_DigestWorker`** — Посчитать контрольную сумму без остановки интерфейса.
  - `__init__(source, *, digest, stamp, size)`
  - `cancel()`
  - `run()`
- **class `_PrepareWorker`**
  - `__init__(source, ceiling, ffmpeg_path, ffprobe_path, subtitle_track, audio_track, hardware, allow_1440p)`
  - `cancel()`
  - `run()`
- **class `_StorageSignals`**
- **class `_StorageWorker`** — Файловый шаг того же последовательного владельца, без GUI I/O.
  - `__init__(work)`
  - `run()`
- **class `_PreparationCancelledError`** — Внутренний выход без пользовательской ошибки.
- **class `_ReplyBody`**
- **class `PersonalVideoPublisher`** — Три отдельных действия над одним личным видео.
  - `__init__(ffmpeg_path, ffprobe_path, parent, *, pool)`
  - `prepared_path()`
  - `prepared_is_ours()` — Готовый файл создан нами и его можно забрать.
  - `prepared_size()`
  - `busy()`
  - `drained()`
  - `preserve_as_copy(scope)` — Declare publication during sent; the source still belongs to us.
  - `awaiting_final_reply()` — Последний PATCH передан Qt, но сервер ещё не подтвердил файл.
  - `trust(fingerprint)` — Какому сертификату верить у своего сервера.
  - `ask_limits(server_url, upload_token, item_id)` — Спросить у сервера, сколько он готов принять под этот ролик.
  - `prepare(source, ceiling, subtitle_track, audio_track, hardware, allow_1440p)` — Пережать файл под потолок сервера. Идёт в рабочем потоке.
  - `send(server_url, upload_token, item_id)` — Отправить готовый файл кусками, продолжив прерванное.
  - `pause_network()` — Оборвать только HTTP-шаг, сохранив worker и подготовленный файл.
  - `confirm_room_publication(item_id, url, title)` — Authenticated SOURCE for this exact item is also a server commit ACK.
  - `cancel()` — Revoke admission now; storage waits for physical native exit.
  - `begin_shutdown()`
  - `cleanup()` — Request owned asynchronous cleanup, never remove a worker's input.

### `mediadl/watch/pinned_http.py`

Разговор с сервером комнат по HTTP: TLS доверяет pin или системе.

- **class `DiagnosticHTTPError`** — HTTP refusal of a diagnostic packet, without response or request secrets.
  - `__init__(status)`
- `file_name_from(url)` — Имя файла из адреса. Пусто в адресе — своё имя, лишь бы не пустое.
- `unverified_context()` — TLS без проверки цепочки — её у самоподписанного сертификата нет.
- `peer_certificate(host, port, timeout)` — Сертификат сервера в DER — отпечаток с него считает ``servers``.
- `read_json(url, fingerprint, timeout, *, headers, stopped)` — Прочитать небольшой JSON с сервера комнат.
- `post_diagnostics(server_url, fingerprint, token, payload, stopped, *, timeout)` — Pinned POST с отменой и общим сроком от DNS до полного ACK.
- **class `RemoteFile`** — Что должно совпасть, прежде чем склеивать независимые диапазоны.
- `probe_file(url, fingerprint, *, timeout, stopped)` — Узнать размер и ETag файла одним запросом на один байт.
- **class `RangeSession`** — Один последовательный Range worker и его проверенное соединение.
  - `__init__()`
  - `connection(url, fingerprint, size, etag)`
  - `completed(connection)`
  - `reset()`
  - `close()`
- `read_range(url, fingerprint, start, end, *, expected_size, expected_etag, stopped, on_bytes, session)` — Забрать ровно один диапазон с включённым концом и сверить, тот ли файл.
- **class `_LostError`** — Сокет оборвался посреди ответа — это сеть, а не диск.
- **class `StoppedError`** — Скачивание прекратил человек. Не ошибка и не повод для сообщения.

### `mediadl/watch/player.py`

Проигрыватель поверх libmpv.

- **class `MpvError`** — Ошибка libmpv с понятным текстом.
- **class `_MpvEvent`** — Стабильная ABI-часть ``mpv_event`` из client.h.
- **class `_MpvLogMessage`** — Стабильный префикс mpv_event_log_message до поля log_level.
- **class `MpvHandle`** — Низкоуровневый доступ к одному экземпляру mpv.
  - `__init__(window_id, *, media_client, library_path, **options)`
  - `alive()`
  - `api_version()`
  - `set_text(name, value)`
  - `set_number(name, value)`
  - `set_flag(name, value)`
  - `text(name, default)` — Строковое свойство mpv.
  - `number(name, default)`
  - `flag(name, default)`
  - `integer(name, default)`
  - `command(*arguments)` — Выполнить команду mpv. Аргументы передаются массивом строк.
  - `events()` — Забрать накопленные события, не блокируя поток Qt.
  - `close()`
- **class `MpvPlayer`** — Проигрыватель для совместного просмотра.
  - `__init__(window_id, parent, *, media_client, library_path, **options)`
  - `position()`
  - `sample_mono_ms()` — Когда libmpv действительно сообщил текущую позицию.
  - `effective_speed()`
  - `paused()`
  - `ready()` — Файл открыт и позиция имеет смысл.
  - `loading()` — Источник был запрошен и ещё не дошёл до ``FILE_LOADED``.
  - `finished()` — Ролик доигран до конца.
  - `buffering()`
  - `seeking()` — Идёт ли перемотка прямо сейчас.
  - `seekable()` — Можно ли безопасно отправить перемотку прямо сейчас.
  - `cache_duration()`
  - `buffer_sample()`
  - `cache_speed()`
  - `load(url, audio_url, start, subtitles)` — Открыть источник. Звук отдельной дорожкой — через ``audio-file``.
  - `unload()` — Закрыть текущий файл и сбросить его состояние.
  - `set_paused(paused)`
  - `seek(position, *, exact)` — Перемотать. ``exact`` — попасть ровно, а не на ключевой кадр.
  - `set_speed(speed)`
  - `duration()`
  - `volume()`
  - `set_volume(volume)`
  - `text_subtitles()` — Сколько в файле текстовых дорожек субтитров.
  - `chapters()` — Главы открытого файла по порядку. Пусто — глав нет или файл не открыт.
  - `subtitle_track()` — Какую дорожку показываем. ``None`` — никакую.
  - `set_subtitle_track(ordinal)` — Показать дорожку по счёту. ``None`` — не показывать ничего.
  - `audio_track()` — Какую звуковую дорожку играем. ``None`` — как решит mpv.
  - `set_audio_track(ordinal)` — Играть дорожку по счёту. ``None`` — не вмешиваться.
  - `observed_tracks()` — Cached actual selections; intent alone is never playback evidence.
  - `playing_track(kind)` — Какую дорожку mpv играет прямо сейчас — как он сам её зовёт.
  - `set_audio_device(device)` — Куда выводить звук. Пустая строка — как решит система.
  - `audio_devices()` — Устройства вывода глазами mpv: ``name`` и ``description``.
  - `set_geometry_option(specification)` — Положение и размер собственного окна mpv, вида ``640x360+100+50``.
  - `set_window(window_id)` — Перенести вывод в другое окно.
  - `shutdown()`
- `library_version()` — Версия libmpv или пустая строка, если её нет.
- `library_location()`

### `mediadl/watch/player_channel.py`

Private duplex IPC channel between the GUI and its player host.

- **class `ChannelPair`** — ``parent`` is owned by the caller until a socket adopts it;
- **class `PeerClosedError`** — The peer closed before any bytes of the requested frame arrived.
- `create_pair()`
- `close_parent(descriptor)` — Close a parent end that no socket has adopted.
- `take_child_channel(standard)` — Take the selected stdio channel and point that stream at the null device.
- **class `Duplex`** — A worker-only channel with independently cancellable reads and writes.
  - `__init__(descriptor)`
  - `read_exact(count)`
  - `write_all(data)`
  - `close()`
  - `drained()`

### `mediadl/watch/player_diagnostics.py`

Player stderr records: bounded transport, with persistence owned by the parent.

- **class `PlayerLogHandler`** — No files, DB, Qt callbacks or threads; pressure drops bounded diagnostics.
  - `__init__()`
  - `emit(record)`
  - `flush()`
  - `close()`
- **class `PlayerLogReader`** — Exact child's pipe, drained by its existing GUI owner with fixed budgets.
  - `__init__(stream, pid)`
  - `drain(*, final)`
  - `close()`

### `mediadl/watch/player_host.py`

Дочерний процесс с проигрывателем.

- `state_interval(*, ready, loading, paused)` — Как часто докладывать состояние. Одна таблица на все случаи.
- `fit_video_geometry(old, aspect, base_width, area)` — Подогнать окно к кадру, сохранив выбранный нижний правый угол.
- `wants_full_screen(message, click_through)` — Двойной щелчок по окну — «во весь экран и обратно».
- `wheel_direction(message, wparam, click_through)` — Куда крутят колесо над окном: +1 громче, −1 тише, 0 — не колесо.
- `wants_out_of_full_screen(message, key, click_through)` — Esc в окне плеера — «выйти из полного экрана».
- `window_hit_test(rect, x, y, border)` — Невидимые зоны перемещения/resize у безрамочного окна Windows.
- `user_finished_moving(message)` — Человек отпустил окно: место выбрано им, и его надо запомнить.
- `user_started_moving(message)` — Человек взялся за окно мышью — до тех пор оно его.
- `out_of_place(actual, wanted)` — Окно стоит не там, куда его поставило приложение.
- `should_keep_in_place(actual, wanted, *, user_moving)` — Возвращать ли окно туда, куда его поставило приложение.
- `keep_out_of_sight(flags, x, y, *, wanted, shown, iconic)` — Не дать mpv показать человеку окно, которое приложение спрятало.
- **class `_MinMaxInfo`** — MINMAXINFO: пределы размера окна, которые спрашивает Windows.
- **class `_WindowPos`** — WINDOWPOS: будущие положение, размер и видимость окна.
- **class `_MonitorInfo`**
- `virtual_screen()` — Прямоугольник всех мониторов вместе: (x, y, ширина, высота).
- **class `_WindowPlacement`** — `WINDOWPLACEMENT`: место окна, включая то, куда оно развернётся.
- `window_place(handle)` — Где окно стоит сейчас: (x, y, ширина, высота). Пусто — не спросить.
- `on_screen(window, screen)` — Видно ли окно хоть краем. На входе (x, y, ширина, высота).
- `bring_onto_screen(window, screen)` — Поставить окно посередине экрана, сохранив размер.
- `find_own_window()` — Дескриптор окна mpv среди окон этого процесса.
- `apply_window_style(handle, *, click_through, opacity)` — Сквозные клики и прозрачность — средствами Windows.
- `fit_to_aspect(rect, edge, aspect)` — Подогнать растягиваемый прямоугольник под соотношение сторон кадра.
- `wmsz_for_edges(edges)` — Тянутые края окна Qt в код края ``WM_SIZING`` для ``fit_to_aspect``.
- `apply_borderless_resize_style(handle)` — Оставить системный resize-механизм, не возвращая заголовок.
- **class `PlayerHost`** — Выполняет команды приложения и докладывает состояние.
  - `__init__(channel, token, parent, *, media_client, library_path)`
  - `shutdown()`
- `setup_player_logging()` — Send bounded diagnostics to the parent's pipe, without opening data files.
- `main(argv)` — Точка входа дочернего процесса.

### `mediadl/watch/player_ipc.py`

Разговор приложения с процессом проигрывателя.

- **class `ReadBudget`** — Per-connection work ceiling, independent of the peer's packet sizes.
  - `__init__()`
  - `admit(chunk)`
- **class `IpcError`** — Сообщение не соответствует протоколу.
- `new_token()` — Разовый пропуск для дочернего процесса.
- `encode_line(kind, **fields)` — Собрать строку для отправки. Перевод строки — граница сообщения.
- `decode_line(line)` — Разобрать одну строку. Бросает :class:`IpcError` на всём странном.
- `split_lines(buffer)` — Разделить накопленное на готовые строки и незаконченный остаток.
- `take_lines(buffer, chunk)` — Добавить прочитанное и отделить готовые строки от остатка.
- `is_authorised(message, expected)` — Проверить пропуск в приветствии.
- **class `Geometry`**
  - `fields()` — Поля для сообщения — тем же именам, что и на входе.
- `clean_geometry(message, *, default_width, default_height)` — Положение и размер окна из чужого сообщения — в допустимых пределах.
- `track_to_wire(ordinal)`
- `track_from_wire(value)`
- `clean_audio_devices(value)` — Список устройств вывода — как его показывать: имя и описание.
- `read_messages(buffer, chunk, *, sender)` — Разобрать пришедшие байты в сообщения. Третье — «поток испорчен».

### `mediadl/watch/player_lifetime.py`

Copy ownership shared by the native and browser playback backends.

- **class `SourceLease`**
  - `close()`
- **class `SourceLeases`** — Keep requested media until a replacement opens or the backend drains.
  - `__init__()`
  - `hold(source)`
  - `confirmed(source)`
  - `clear()`

### `mediadl/watch/player_media.py`

Bounded readonly media streams on the player's private byte channel.

- **class `ByteChannel`**
  - `read_exact(length)`
  - `write_all(data)`
  - `close()`
  - `drained()`
- **class `ByteSource`**
  - `read(offset, length, stopped)`
  - `wake()`
  - `close()`
- **class `MediaError`** — The private source contract failed; no URL fallback is permitted.
- `media_identifier(url)`
- **class `_Source`**
- **class `_ServerStream`**
- **class `MediaBroker`** — One receiver and at most eight admitted readonly stream workers.
  - `__init__(channel, on_failure)`
  - `register(label, source, tail)`
  - `failed()`
  - `drained()`
  - `source_drained(label)`
  - `revocations_drained()`
  - `revoke(label)`
  - `confirmed(label)`
  - `close()`
  - `expect_peer_close()` — Accept EOF at the next frame boundary during application-requested shutdown.
- **class `_StreamInfo`**
- **class `_ClientStream`**
- **class `MediaClient`** — The decoder's callbacks and two bounded IO workers, without filesystem IO.
  - `__init__(channel)`
  - `install(library, handle)`
  - `configure(descriptions)`
  - `accepts(url)`
  - `source_failed(url)`
  - `source_reached_eof(url)`
  - `drained()`
  - `close()`

### `mediadl/watch/player_proxy.py`

Проигрыватель, живущий в отдельном процессе.

- **class `_Retirement`** — One strict retirement of an exact player tree; the GUI owns it.
- **class `PlayerProcess`** — Управление процессом-проигрывателем.
  - `__init__(parent)`
  - `position()`
  - `position_age_ms()` — Возраст позиции, измеренной самим mpv, включая задержку IPC.
  - `effective_speed()`
  - `play_confirmed_at_mono_ms()`
  - `play_confirmation_pending()`
  - `paused()`
  - `ready_to_play()`
  - `has_source()` — Держит ли проигрыватель источник, пусть и не открытый сейчас.
  - `analytics_sample()`
  - `duration()`
  - `volume()`
  - `window_handle()` — Окно проигрывателя. Ноль — окна ещё нет.
  - `buffering()`
  - `seeking()`
  - `seekable()`
  - `cache_duration()`
  - `buffer_sample()`
  - `cache_speed()`
  - `chapters()` — Главы открытого файла. Пусто — глав нет или файл ещё не открыт.
  - `load(url, audio_url)`
  - `unload()`
  - `set_paused(paused)`
  - `seek(position, *, exact)` — Перемотать. Место становится нашим сразу, не дожидаясь доклада.
  - `set_speed(speed)` — Скорость — только если она отличается от нынешней, как и пауза.
  - `set_log_level(level)` — Передать DEBUG/INFO работающему плееру и сохранить для перезапуска.
  - `set_volume(volume)`
  - `subtitle_tracks()` — Сколько текстовых дорожек субтитров в открытом файле.
  - `subtitle_track()`
  - `set_subtitle_track(ordinal)` — Какую дорожку показывать. ``None`` — никакую.
  - `audio_track()`
  - `set_audio_track(ordinal)` — Какую звуковую дорожку играть. ``None`` — как решит mpv.
  - `set_audio_device(device)` — Куда выводить звук. Пусто — как решит система.
  - `request_audio_devices()` — Попросить процесс перечислить устройства вывода.
  - `set_geometry(x, y, width, height, *, auto_size)`
  - `set_click_through(enabled)`
  - `set_opacity(opacity)`
  - `set_visible(visible)`
  - `defer_start()` — Cache intent until the previous backend has physically drained.
  - `resume_start()`
  - `start()` — Поднять процесс-проигрыватель.
  - `system_suspend()` — Не считать состояние проигрывателя достоверным после сна.
  - `system_resume()` — Заменить возможный живой PID с мёртвым IPC без блокировки Qt.
  - `stop()` — Завершить процесс и больше не поднимать.
  - `drained()`
  - `seal_shutdown()`
  - `begin_shutdown()` — Seal restart/load first, then reap this PID through the Qt event loop.

### `mediadl/watch/player_sources.py`

Parent-owned readonly bytes for the private native player media broker.

- **class `FileSource`**
  - `__init__(path)`
  - `read(offset, length, stopped)`
  - `wake()`
  - `close()`
- **class `FragmentSource`**
  - `__init__(store)`
  - `read(offset, length, stopped)`
  - `wake()`
  - `close()`
- `open_source(source)`
- `open_sidecars(source, stopped)` — Bounded mpv-exact sibling discovery; never scan from a child's name.

### `mediadl/watch/playlist.py`

Плейлист для просмотра без комнаты.

- `track_label(title, language, ordinal, tail)` — Как дорожка называется на экране — одинаково у звука и субтитров.
- **class `AudioTrack`** — Звуковая дорожка: как её зовут и как её просить.
  - `label()` — Как дорожка называется на экране.
- `audio_tracks(probe)` — Звуковые дорожки файла по порядку.
- **class `SubtitleTrack`** — Текстовая дорожка субтитров: как её зовут и как её просить.
  - `label()` — Как дорожка называется на экране.
- `subtitle_tracks(probe)` — Текстовые дорожки файла по порядку. Картиночные не в счёт.
- `file_dialog_filter()` — Строка фильтра для диалога выбора файла — из того же списка.
- `natural_key(name)` — «Серия 2» идёт перед «Серия 10», а не после.
- **class `PlaylistItem`** — Один ролик: ссылка на страницу или файл на диске.
  - `is_file()`
  - `payload(*, current)`
- `scan_folder(folder, order, *, stopped)` — Видеофайлы папки в нужном порядке. Вложенные папки не трогаем.
- `sort_files(paths, order, *, stopped)` — Упорядочить файлы. По умолчанию — по названию, как в проводнике.
- `sort_items(items, order, *, stopped)`
- **class `Playlist`** — Список к просмотру и место в нём.
  - `__len__()`
  - `current()`
  - `item(item_id)`
  - `index_of(item_id)`
  - `payload()`
  - `add_link(url, title)`
  - `add_file(path)` — Добавить файл. Неподдерживаемый и несуществующий не берём.
  - `add_verified_file(path, size)` — Append metadata already verified by the caller's disk worker.
  - `add_files(paths)` — Добавить уже найденные файлы в этом порядке.
  - `add_folder(folder, order)` — Добавить все видео из папки в выбранном порядке.
  - `remove(item_id)`
  - `move(item_id, position)`
  - `clear()`
  - `reorder(order)` — Пересортировать файлы, оставив ссылки в их порядке.
  - `after(item_id)`
  - `before(item_id)`
  - `start(item_id)` — Сделать текущим указанный элемент или первый в списке.
  - `advance()` — Перейти к следующему. ``None`` — плейлист кончился.
  - `retreat()`

### `mediadl/watch/protocol.py`

Формат сообщений комнаты совместного просмотра.

- `clean_digest(value)` — Хеш ролика из заголовка `sha-256=<hex>`. Пусто — заголовок негодный.
- **class `ProtocolError`** — Сообщение не соответствует протоколу.
- `new_room_code()` — Случайный код вида ``ACD-34F``.
- `format_room_code(raw)` — ``ACD34F`` → ``ACD-34F``. Дефис только для чтения, в сравнении не участвует.
- `normalize_room_code(value)` — Привести введённый пользователем код к каноническому виду.
- `encode(message)` — Собрать кадр WebSocket. Компактно: сообщения о состоянии идут часто.
- `nesting_depth(text)` — Наибольшая вложенность объектов и списков в тексте JSON.
- `parse_object(raw, limit)` — Строка от соседа — в объект JSON с непустым полем `t`.
- `decode(raw)` — Разобрать кадр. Бросает ``ProtocolError`` на всём подозрительном.
- `message(kind, **fields)` — Собрать сообщение заданного типа.
- `error_message(code, details, *, request_id)` — Ошибка с текстом, пригодным для показа пользователю.
- `clean_text(value, limit)` — Обрезать пользовательскую строку и убрать управляющие символы.
- `clean_http_url(value)` — Bounded HTTP URL without credentials; destination policy is separate.
- `clean_url(value)` — HTTP/HTTPS source which cannot directly address a viewer's LAN.
- `clean_number(value, default)` — Число из сообщения: без NaN, бесконечностей и строк-обманок.
- `clean_position(value)` — Позиция воспроизведения в секундах — конечное неотрицательное число.
- `clean_count(value)` — Неотрицательное целое из чужого JSON: размеры, счётчики, пределы.
- `valid_count(value, maximum)` — Проверка сетевого целого до сохранения; bool не является счётчиком.
- `validate_snapshot(data)` — Проверить вложенные ROOM/SOURCE/PLAYBACK до изменения состояния.
- `clean_timestamp(value)` — Метка времени сервера в миллисекундах.
- `clean_id(value)` — Идентификатор, выданный сервером, — вернувшийся обратно от клиента.
- `clean_revision(value)` — Ограниченный номер версии состояния комнаты.
- `clean_share(value)` — Доля выполненного от нуля до единицы. Минус один — размер неизвестен.
- `clean_download_state(value)` — Состояние скачивания у участника. Чужое значение — «ещё не начинал».
- `buffer_target_bytes(total_bytes, duration_seconds, slowest_speed_bps, *, position_seconds, fragment_bytes)` — Сколько непрерывных байт нужно перед стартом или после перемотки.
- `buffer_window(position_seconds, duration_seconds, total_bytes, target_bytes, *, fragment_bytes)` — Выровненный полуинтервал байт, нужный около позиции просмотра.
- `clean_peer_name(value)` — Имя участника: очищенное, обрезанное, а пустое — по умолчанию.

### `mediadl/watch/public_egress.py`

Authenticated SOCKS gateway for untrusted room sources.

- **class `_RefusedError`** — The gateway cannot safely open this connection.
- `public_address(value)` — Only global unicast, excluding mapped and transition address forms.
- **class `PublicEgress`** — One bounded gateway, owned by one download and closed on cancellation.
  - `__init__(cancelled, *, ipv4_only)`
  - `__enter__()`
  - `__exit__(_kind, _value, _traceback)`
  - `proxy_url()`
  - `environment()` — No inherited bypass list or different proxy for a child request.
  - `close()`

### `mediadl/watch/qt_pinning.py`

Сверка сертификата у соединений Qt — по отпечатку из ссылки.

- `peer_trusted(configuration, fingerprint)` — Тот ли сертификат предъявил сосед по TLS.

### `mediadl/watch/room_analytics.py`

Optional analytics/v1 transport with separate consent and bounded retries.

- **class `_Request`**
- **class `RoomAnalytics`**
  - `__init__(parent)`
  - `snapshot()`
  - `available()`
  - `consent_confirmed()`
  - `operations_supported()`
  - `configure(url, token, fingerprint)`
  - `reset(reason)`
  - `set_consent(enabled, pseudonym)`
  - `interval(value)`
  - `operation(command, revision, origin)`

### `mediadl/watch/room_client.py`

Соединение с сервером комнат.

- **class `_MembershipPhase`**
- **class `_RoomRequest`**
  - `payload()`
- **class `_Membership`** — The sole owner of membership intent; transport readiness is separate.
  - `cancel(phase)`
- `monotonic_ms()` — Неперестраиваемая шкала для измерения задержки и времени комнаты.
- **class `RoomClient`** — Клиент комнаты: связь, состояние, команды.
  - `__init__(parent)`
  - `connected()`
  - `transport_connected()`
  - `peer_id()`
  - `server_url()`
  - `upload_token()`
  - `analytics_snapshot()` — Copied cumulative evidence; an old server is explicitly unavailable.
  - `analytics_ready()` — Cheap admission check for the existing physical sample path.
  - `analytics_lease()`
  - `source_revision()`
  - `playback_revision()`
  - `set_analytics_consent(enabled, pseudonym)`
  - `submit_analytics_interval(interval)` — Submit confirmed motion on the server monotonic clock, never REPORT.
  - `room_code()`
  - `server_epoch()`
  - `in_room()`
  - `room_reserved()` — Комната подтверждена или её вход ещё ждёт ответа/восстановления.
  - `room_private()`
  - `is_host()`
  - `members()`
  - `queue()`
  - `source_owner_id()` — Владелец текущего ролика, учитываемого сервером в личном пределе.
  - `source_item_id()`
  - `clock()`
  - `server_now_ms()` — Текущее время по часам сервера.
  - `update_sync_execution(start_at_mono_ms, start_lateness_ms, command_latency_ms)` — Последнее подтверждение старта уйдёт с обычным отчётом раз в 2 с.
  - `fingerprint()` — Отпечаток, которому доверяем у этого сервера.
  - `open(server_url, display_name, fingerprint)` — Подключиться к серверу комнат.
  - `close()` — Отключиться и больше не переподключаться.
  - `prepare_handoff()` — Получить подтверждение сервера до сохранения одноразового билета.
  - `handoff_identity()` — Текущий пропуск для закрытого локального билета комнаты.
  - `cancel_handoff(*, restored)`
  - `complete_handoff()` — Подтвердить ROOM после удаления резервного билета с диска.
  - `close_for_handoff()` — Освободить транспорт без LEAVE_ROOM после подтверждённой передачи.
  - `restore_handoff(server_url, display_name, fingerprint, peer_id, resume_token, room_code)` — Восстановить тот же peer; не выполнять JOIN с новым id при отказе.
  - `system_suspend()` — Сразу признать сокет недействительным перед сном системы.
  - `system_resume()` — Переподключить прежний сервер/комнату после сигнала пробуждения.
  - `create_room(private)` — Создать комнату. Если связи ещё нет, действие выполнится после неё.
  - `join_room(code)` — Войти в комнату по коду.
  - `leave_room()`
  - `set_source(url, title)` — Объявить, что смотрим. Доступно только хозяину комнаты.
  - `clear_source()` — Убрать то, что комната смотрит. Только хозяин.
  - `send_control(action, position, *, origin)` — Отправить команду воспроизведения; вернуть результат отправки.
  - `update_local_state(position, paused)` — Запомнить своё положение — оно уходит серверу по таймеру.
  - `set_loaded_revision(revision)` — Отметить, что мы открыли этот по счёту ролик комнаты.
  - `queue_add_link(url, title)` — Поставить в очередь ссылку — она готова к показу сразу.
  - `queue_add_personal(title, request_id)` — Занять место в очереди под свой файл. Номер придёт в ``itemAdded``.
  - `queue_remove(item_id)`
  - `clear_my_queue()` — Убрать всё своё из очереди и текущий собственный ролик.
  - `queue_move(item_id, position)`
  - `queue_report(item_id, state, progress)` — Доложить комнате, как идёт подготовка нашего ролика.
  - `report_download(state, share, *, downloaded, total, speed, intent)` — Доложить комнате, как идёт скачивание ролика к нам на диск.
  - `request_buffer(intent)` — Событийный запрос ожидания; не даёт права менять позицию комнаты.
  - `buffer_override(intent, *, start)` — Отпустить барьер; ``start`` также запрашивает единый общий запуск.
  - `set_control_right(peer_id, allowed)` — Выдать или отобрать право перематывать. Доступно хозяину комнаты.
  - `set_room_private(private)` — Скрыть или опубликовать комнату. Доступно её хозяину.
  - `play_next(*, origin)` — Включить следующий готовый ролик. Доступно хозяину комнаты.

### `mediadl/watch/room_motion.py`

Bounded room motion evidence from existing physical player samples.

- **class `RoomMotionContext`** — Immutable room/lease and clock evidence for one physical sample.
- **class `RoomMotionInterval`** — One immutable receipt; only whitelisted analytics/v1 fields are emitted.
  - `payload()`
- **class `RoomMotionStats`**
- **class `_Span`**
  - `elapsed()`
  - `uncertainty()`
  - `join(other)`
- **class `RoomMotionProducer`** — Single-owner observer; all methods run on the owner's existing sample path.
  - `__init__(submit, *, gap)`
  - `stats()`
  - `last_report()`
  - `pending_seconds()`
  - `boundary(reason, *, discard)` — End adjacency; scope/consent/sleep boundaries always discard old evidence.
  - `flush()` — Submit actual pending motion once, without extrapolating its endpoint.
  - `observe(sample, context, *, now_ms)` — Consume one existing sample; ``now_ms`` is the owner's monotonic receipt time.

### `mediadl/watch/server_load.py`

Сколько людей и комнат на сервере прямо сейчас.

- `whole_number(health, name)` — Целое из ответа сервера. Чужие значения не должны ломать показ.
- `people_and_rooms(health)` — Сколько людей и комнат на сервере прямо сейчас.
- `our_space(health)` — Наше место на машине — в байтах: свободно, всего, доля, предел.
- `storage_items(health)` — Безопасный список сегментов полосы из ответа чужой машины.
- `room_usage(health)` — Есть ли данные комнаты, сколько занято и реально доступно.
- `public_rooms(health)` — Проверенный список открытых комнат одного сервера.
- **class `ServerLoad`** — Опрос серверов из списка ограниченным пулом, ответы сигналами.
  - `__init__(parent)`
  - `check(server_id, server_url, fingerprint, token, room_code)` — Спросить сервер о нагрузке. Повторный вопрос не задаётся.
  - `cancel(server_id)` — Забыть поколение и прервать только свои вопросы этому серверу.
  - `shutdown()` — Отменить I/O и снять ожидающие задания до разрушения Qt-пула.
- **class `_AskSignals`** — Без родителя: живёт, пока жив вопрос, и не умирает вместе с ServerLoad.
- **class `_Ask`**
  - `__init__(signals, server_id, url, pin, token, room_code, request)`
  - `run()`
  - `discard_signals()`

### `mediadl/watch/servers.py`

Серверы комнат: список своих и чужих, ссылка-приглашение.

- **class `Server`** — Один сервер комнат в списке.
  - `secure()` — Связь шифруется. Без этого всё видно любому по дороге.
  - `self_signed()` — Сертификат свой, и доверять ему можно только по отпечатку.
- `clean_server_url(value)` — Адрес сервера комнат или пустая строка.
- `clean_fingerprint(value)` — Отпечаток сертификата или пустая строка.
- `clean_name(value, fallback)`
- `host_of(url)` — Узел из адреса. Пусто — адрес не разобрался.
- `name_from_url(url)` — Имя по адресу: человеку нужен ориентир, а не «сервер №2».
- `invite(server)` — Ссылка на сервер: куда идти и какому сертификату верить.
- `parse_invite(text)` — Разобрать приглашение. ``None`` — это не приглашение.
- `certificate_fingerprint(der)` — Отпечаток сертификата в том же виде, что печатает установщик.
- `certificate_trusted(der, expected)` — Тот ли это сертификат, о котором сказала ссылка.
- `same_host(first, second)` — Один ли это узел: сравниваются хост и порт, схема не в счёт.
- `same_server(first, second)` — Один и тот же сервер: сравниваем адрес, а не имя и не отпечаток.

### `mediadl/watch/session.py`

Сеанс совместного просмотра: комната плюс плеер.

- **class `PlayerPort`** — Минимум, который сеанс требует от проигрывателя.
  - `position()`
  - `paused()`
  - `ready_to_play()`
  - `buffering()`
  - `seeking()`
  - `seekable()`
  - `unload()`
  - `set_paused(paused)`
  - `seek(position, *, exact)`
  - `set_speed(speed)`
- **class `PlaybackAnchor`** — Последнее, что известно о воспроизведении в комнате.
  - `update(payload)`
- **class `WatchSession`** — Держит локальный плеер в согласии с комнатой.
  - `__init__(room, player, parent)`
  - `source_url()`
  - `source_title()`
  - `drift()` — Насколько мы отстаём от комнаты: плюс — отстаём, минус — спешим.
  - `anchor()`
  - `start_armed()` — Комната ждёт окон и запустится сама, как только они будут готовы.
  - `room_running()` — Комната идёт или запустится сама — по её часам, без своего плеера.
  - `room_position()` — Где комната сейчас — там и окно загрузки нового ролика.
  - `start()`
  - `stop()`
  - `system_suspend()` — Ждать свежего снимка комнаты после пробуждения.
  - `tick()` — Одна сверка: где комната, где мы, что с этим делать.
  - `set_media_complete(complete)` — Готовность полной копии — от её владельца, а не по demux-кэшу.
  - `mark_finished()` — Ролик доигран: перестать подтягивать позицию под часы комнаты.
  - `host_set_source(url, title)`
  - `host_play(*, hold)` — «Играть» всей комнате.
  - `host_pause()`
  - `room_play()` — «Играть» без своего плеера: место — по часам комнаты.
  - `room_pause()` — «Пауза» без своего плеера: место — по часам комнаты.
  - `host_seek(position)`
  - `host_toggle()` — Пробел: играть или пауза — по уже применённому состоянию плеера.

### `mediadl/watch/sync.py`

Удержание нескольких плееров на одной секунде.

- **class `SyncDecision`** — Что сделать с локальным плеером, чтобы догнать комнату.
  - `description()` — Строка для журнала и для отладочной панели.
- **class `BufferSample`** — Непрерывный запас медиа и монотонное время его измерения на устройстве.
- **class `AdaptiveSpeed`** — Локальный регулятор темпа; сеть и Qt ему не требуются.
  - `reset()`
  - `advance(error, uncertainty, now, *, active, emergency, buffer, complete, command_latency)`
- **class `ClockSample`** — Один обмен ``PING``/``PONG``.
- **class `ServerClock`** — Оценка смещения местных часов относительно серверных.
  - `observe(sent_at_ms, server_ms, received_at_ms)` — Старый трёхметочный замер для локальных сценариев и совместимости.
  - `observe_four(t1, t2, t3, t4)` — Учесть четыре монотонные метки, исключив обработку на сервере.
  - `reset()` — После нового соединения прежние серверные часы недействительны.
  - `ready()`
  - `offset_ms()` — Смещение по самому быстрому обмену.
  - `round_trip_ms()`
  - `jitter_ms()` — Робастный разброс последних оценок без выбросов очереди сети.
  - `drift_ppm()` — Осторожная оценка хода часов по длинной серии хороших обменов.
  - `uncertainty_ms(local_ms)` — Консервативная погрешность: асимметрия, джиттер и возраст.
  - `to_server(local_ms)` — Местное время → серверное.
  - `to_local(server_ms)` — Серверное время → местное.
- `expected_position(anchor_position, anchor_server_ms, now_server_ms, *, paused, speed)` — Где должно идти воспроизведение сейчас.
- `decide(local_position, target_position, *, hold_threshold)` — Выбрать действие по расхождению между «где я» и «где надо».
- `catch_up_speed(drift)` — Догоняющая скорость, когда перемотать нельзя: предел по знаку расхождения.
- `lag_summary(positions, target)` — Кто насколько отстал — строка для интерфейса хозяина.

### `mediadl/watch/track_choice.py`

Что играть у каждого ролика: какая звуковая дорожка и какие субтитры.

- **class `Answer`** — Ответ про один ролик. ``None`` — дорожки не будет.
- **class `ClipTracks`** — Ролик и его дорожки — будущая строка списка.
  - `title()` — Как ролик подписан в списке. Имя файла без расширения.
  - `has_choice()` — Есть ли о чём спрашивать именно у этого ролика.
- `look_at(paths, probe, on_each, stop, interruptible_probe)` — Разобрать файлы и собрать их дорожки, сохранив порядок.
- `anything_to_ask(clips)` — Есть ли о чём спрашивать. Ни одной дорожки — окна быть не должно.
- `default_answers(clips, known)` — Что предложить по умолчанию: прежний ответ, а иначе первая дорожка.
- `without_subtitles(clips, audio)` — Кнопка «Без субтитров»: звук остаётся выбранным, подписи убираются.
- **class `Choices`** — Что человек выбрал у какого файла.
  - `__init__()`
  - `remember(answers, *, subtitle_paths)`
  - `audio_of(path)` — Выбранная звуковая дорожка. ``None`` — звука в файле нет.
  - `alias(requested, canonical)` — Associate a worker-resolved spelling without doing filesystem I/O.
  - `subtitles_of(path)` — Выбранная дорожка субтитров. ``None`` — субтитров не будет.
  - `asked(path)` — Спрашивали ли про этот файл.
  - `subtitles_decided(path)` — Нужно ли вмешиваться в выбор mpv для этого файла.
  - `forget()`
- **class `Looker`** — One active probe and one latest immutable selection; GUI owns replies.
  - `__init__(probe, parent, *, interruptible_probe)`
  - `drained()`
  - `look(paths)`
  - `drop()` — Invalidate before cancellation; a queued reply cannot reopen a dialog.
  - `shutdown()`
  - `wait(milliseconds)` — Bounded compatibility wait; application shutdown uses drained instead.

### `mediadl/watch/upload_queue.py`

Планировщик своих роликов в очереди комнаты.

- **class `UploadQueue`** — Готовит свои ролики заранее и отправляет их, когда появится место.
  - `__init__(room, ffmpeg_path, ffprobe_path, subtitle_of, audio_of, parent)`
  - `busy()`
  - `drained()`
  - `seal_shutdown()`
  - `begin_shutdown()`
  - `active_id()` — Номер ролика, над которым идёт работа прямо сейчас.
  - `stage()`
  - `progress()`
  - `add_file(value)` — Поставить свой файл в очередь комнаты.
  - `add_folder(paths)` — Поставить в очередь всю папку — по ролику на строку.
  - `forget_folder()` — Передумали смотреть свою папку: остаток комнате не предлагаем.
  - `cancel_all()` — Забыть всё своё при выходе из комнаты или закрытии.
  - `confirm_source_publication(item_id, url, title)` — Only a source for the exact active upload may delay its local open.
  - `awaiting_source_ack()` — Legacy SOURCE has no item identity; wait for HTTP, never invent its ACK.

### `mediadl/watch/waiting.py`

Кого комната ждёт перед стартом — и кто из ждущих завис.

- **class `WaitList`** — Кого ждёт сервер и кто из них при этом завис.
  - `__init__(limit)`
  - `awaited()` — Участники, которых комната ждёт прямо сейчас — со слов сервера.
  - `stalled()` — Те, у кого доля стоит дольше предела, — ещё до того, как их отпустили.
  - `release_due()` — Ждём одних вставших — пора сказать серверу «не ждать».
  - `release()` — Отпустить вставших. Возвращает имена — кроме своего — для объявления.
  - `update(members, now, *, clip_ready, me, counting, barrier)` — Принять свежий список. Возвращает имена тех, у кого загрузка встала.
  - `restart_clocks(now)` — Связь вернулась: сколько доли стояли без нас, мы не видели.
  - `reset()` — Новый ролик — новый отсчёт для всех.

### `mediadl/watch/wayland_hotkeys.py`

GlobalShortcuts portal for Plasma Wayland.

- `preferred_trigger(combination)` — Convert MDA's validated key notation to the XDG shortcut notation.
- **class `_PortalRun`** — One D-Bus session. Cancelling it closes the session and its bus.
  - `__init__(bindings, publish, activate)`
  - `start()`
  - `cancel()`
  - `drained()`
- **class `WaylandPortalHotkeys`** — Qt-facing owner of the asynchronous Wayland portal session.
  - `__init__(parent)`
  - `register_all(bindings)`
  - `unregister_all()`
  - `drained()`
  - `seal_shutdown()`
  - `begin_shutdown()`
  - `shutdown()`

## корень пакета

### `mediadl/__init__.py`

MDA — настольное приложение для скачивания видео и аудио.

- `full_version()` — Версия с номером сборки: ``1.0.0 (сборка 7)``.

### `mediadl/release_notes.py`

Релизные заметки: факты выпуска и устойчиво выбранная подача.

- **class `NoteStyle`** — Один способ подать неизменные факты выпуска.
- **class `ReleaseSection`** — Группа пользовательских изменений.
- **class `ReleaseNote`** — Факты одной версии без привязки к оформлению.
- **class `RenderedReleaseNote`** — Готовая к показу заметка и имя выпавшего стиля.
- `style_for_version(version)` — Устойчиво выбрать один из жанров для версии.
- `render_release_note(version)` — Собрать заметку версии или вернуть ``None``, если её не написали.

