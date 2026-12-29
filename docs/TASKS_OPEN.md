# Открытые задачи MDA

Единственная очередь незавершённой работы. Группировка обновлена
**17.11.2026**; причины, сценарии и достоверность находок сохранены.
Проверенные закрытые задачи и отчёты автоматических проверок — в
[TASKS_DONE.md](TASKS_DONE.md). Отдельной очереди ручной приёмки нет.

Задача хранится в модуле владельца один раз; затронутые соседние модули
указываются в её описании. Внутри модуля порядок P0 → P1 → P2 → P3.
Несколько связанных задач исправляются и проверяются общим пакетом по
[PROJECT_RULES.md](../PROJECT_RULES.md#проверки-и-скорость). Перед работой
зафиксируйте в разделе модуля состав пакета, исходную ревизию и соответствие
задач проверочным сценариям. После проверки перенесите закрытые пункты в
DONE с общим результатом пакета; непроверенный остаток оставьте здесь.

Находки аудита от 16.10.2026 основаны на срезах `af34662` и `32580c1`;
срез отмечен у каждого пункта. Если в разделе нет более свежей стадии,
стадия — **не исправлено**. Закрытые находки перенесены в DONE.
Аудит выполнялся чтением исходников, конфигураций и существующих проверок,
без запуска приложения, тестов, сборок и профайлеров. Статический дефект
отличается от риска, которому ещё нужно воспроизведение; указанные размеры
и сроки — свойства кода, не замеры расхода ресурсов.
Клиентские пути в описаниях относительны `src/mediadl/`, остальные — корню.

## Навигация по модулям

| Модуль | Основные владельцы |
|---|---|
| [Защита от взломанного сервера](#p0-защита-клиента-при-взломе-сервера--02112026) | Недоверенные медиа, полномочия процессов и Docker |
| [Обратная связь 30–31 октября](#обратная-связь-3031-октября--02112026) | Upload/FFmpeg/плеер, Docker deployment и зависимости |
| [Аналитика и достижения](#аналитика-и-достижения) | Плеер, комнаты, локальные агрегаты, owner-панель |
| [Среда разработки](#среда-разработки) | Собственные временные остатки |
| [Остаток статического аудита](#остаток-статического-аудита) | Передача следующему аудитору |

## P0. Защита клиента при взломе сервера — 02.11.2026

**Приоритет владельца: выше остальных задач, выполнять вместе с Docker.**
Команда05.11: после проверенного закрытия всего P0 собрать и опубликовать
новую версию Windows/Linux. Промежуточные этапы сохраняются отдельными
локальными коммитами по общему порядку проверки.
Источник — обратная связь 02.11.2026. Модель угроз: атакующий полностью
управляет сервером и его контейнером, ответами API, состоянием комнаты,
ссылками и передаваемыми медиа. TLS pinning не защищает от своего
скомпрометированного сервера.

Пределы модели: прямой IP виден принимающему серверу; честность
авторитетного состояния комнаты и происхождение контента не доказываются
серверным checksum. Не обещать защиту от произвольной RCE без реальной
OS-изоляции, в том числе во всех оставшихся native-ветках ниже.

Закрытые этапы источников/cookies/протокола, Docker, FFprobe обеих ОС,
bounded readers/JSON и copy-remux обеих ОС перенесены в DONE02–04.11.
Их не переделывать; сохранять доказанные границы и владельцев процессов.

Atomic JOB_LIST для native probe и обычных owned Windows tools проверен и
перенесён в DONE04–05.11. Там же закрыты exact native wait при отказе setup,
Linux partial-setup descendants и совместимость Windows env. Не повторять
эти этапы; raw player и intentionally detached launches в них не входят.

**Остаётся P0 — изоляция native decoder RCE средствами ОС.** Job/pidfd,
argv и TLS не запрещают уже взломанному native-процессу читать home.
Остались encoding/subtitles/GPU и плеер; copy-only remux без субтитров
обеих ОС уже независимо проверен (DONE04.11). Для оставшихся веток нужны
точные RO input/runtime, exact output и реальные OS-пробы с настоящим codec.
С 28.12 штатные `conversion_worker`, `download_worker`, default
`Converter` и личный track probe тоже получают FFprobe с политикой
точного readonly файла. Результат в
[DONE](TASKS_DONE.md#ffprobe-изоляция-локальных-входов-приложения--28122026).
У FFmpeg собственные оставшиеся converter/native ветки. Закрытый room
probe не переделывать.
Не расширять probe policy до всего home ради шрифтов/GPU/вывода. Low integrity token
не считать read sandbox; недоступность изоляции не скрывать insecure fallback.

Диагностика плеера и bounded IPC проверены и перенесены в DONE05.11:
child logging больше не открывает журнал/ArchiveHandler/SQLite writer.
Транспорт IPC плеера без TCP (частный канал на stdin, `player_channel`)
независимо проверен и перенесён в DONE07.11; не переделывать.

**Следующий этап плеера — источник без URL/loopback.** Ребёнок регистрирует
`mpv_stream_cb_add_ro`, LOAD несёт непрозрачный идентификатор аренды,
байты приходят от родителя через readonly handle или ограниченный range
broker; экспорт есть в поставляемой Windows libmpv, версию Linux libmpv
проверить. Риски: нестабильный upstream API, callbacks на потоках mpv (GIL),
никаких вызовов libmpv внутри callback, отменяемое блокирующее чтение.
Затем пробный запуск всего host плеера в Windows AppContainer/LPAC
(readonly onedir, D3D11/DXGI, WASAPI, шрифты, Qt plugins, UIPI) с
измерением CPU/RSS/пропусков кадров. План этапов:
`Windows/work/player-isolation-20261107/PLAN.md`; проект этапа 2 после
read-only разведки 07.11 — `STAGE2-DESIGN.md` там же (источники LOAD,
второй частный канал на stdout ребёнка, broker в родителе, `mda://` id,
субтитры-соседи из родителя, матрица M1–M15). Windows libmpv экспортирует
`mpv_stream_cb_add_ro`, API 2.5; Linux — mpv 0.35.1. Порядок 07.11:
этап 2 окупается только при выполнимом этапе 3, поэтому сначала проба
Windows LPAC для host плеера (окно, D3D11, WASAPI, шрифты, Qt plugins,
права чтения runtime), медиа пока читает mpv из разрешённого места.
Проба этапа3 завершилась07.11, отчёт сохранён в
`Windows/work/player-isolation-20261107/stage3-probe/FINAL.md`: настоящий
Qt/mpv/D3D11/WASAPI работает в LPAC с registryRead+lpacCom+lpacMedia,
без no-child-process policy. Capability-free запуск Python не работает;
проба использовала scratch runtime, не готовый PyInstaller installer.
Это feasibility, не внедрённая OS-изоляция плеера.
Узкая независимая проба16.11 отделила console confound: обе старые
программы использовали `CREATE_NO_WINDOW`, а production factory использует
`DETACHED_PROCESS`. Bare CPython с DETACHED, LPAC и прежними тремя
capabilities работает **с no-child=1**; попытка subprocess получила
WinError367. Следующий production этап обязан сохранять этот запрет;
старый вывод B2 о его неизбежном отключении опровергнут. Полный Qt/mpv-host
с no-child ещё не проверен. Один DETACHED cap0 запуск отказал до Python
(0xC0000022); необходимость каждой из трёх capabilities отдельно не доказана.
Отчёт: `Windows/work/player-isolation-20261107/stage3-probe/NEXT-DETACHED.md`.
Runtime RX grant отдельно требует actual write/DAC/owner negative controls:
один `icacls RX` не доказывает подавление implicit owner WRITE_DAC. Сохранить
parent administration, OWNER RIGHTS RC и защиту от изменения runtime для
последующего запуска вне sandbox; не расширять grant на home/AppData.
Read-only разбор17.11 уточнил следующий production пакет: actual self-exec
должен выбрать host до импортов Application/bootstrap/installer и до
пишущего FPSMonitor hardening; общий helper раннего dispatch сохраняет
обычные module exports. Затем существующей Windows policy нужен явный
player-контракт: stdin/stdout — оба duplex pipes с READ|WRITE, stderr —
captured WRITE; текущий probe factory требует regular stdin и сюда не
подходит без изменения контракта. Родитель выбирает exact libmpv/runtime,
ребёнок не повторяет поиск в AppData/PATH. Exact readonly runtime manifest
и безопасное sealing installed tree/cache пока не реализованы; не выдавать
RX всему install root и не копировать все FFmpeg/Deno на каждый запуск.
Прежний WASAPI render не доказывает отказ capture/microphone: эта
отрицательная проба входит в будущий native пакет вместе с home/network/
subprocess/runtime WRITE/DAC/owner. Три capabilities — рабочий контроль,
а не доказательство минимальности или запрета микрофона.
Ранний вход и выбор абсолютного пути libmpv на Windows проверены 23.12.
Результат, baseline и пределы проверки записаны в
[TASKS_DONE.md](TASKS_DONE.md#плеер-ранний-вход-и-выбор-библиотеки-на-windows--23122026).

Stdio-контракт Windows LPAC проверен на нативном акторе и перенесён в
[DONE](TASKS_DONE.md#плеер-два-двусторонних-канала-в-windows-lpac--27122026).
27.12 собранный MDA.exe с собственным Atomic Job дошёл до READY, через
медиаканал воспроизвёл синтетический ролик с выбором аудио и субтитров,
затем завершился с кодом 0. Проба использовала отдельную копию из 35
файлов onedir и registryRead+lpacCom+lpacMedia. Grant RX выдан только
одноразовому LPAC-профилю. Проверка фактическим токеном подтвердила RX и
отказы записи, добавления, удаления, WRITE_DAC и WRITE_OWNER для каталога
и выбранных DLL/EXE. Без capabilities PyInstaller остановился на загрузке
python312.dll с WinError 5. Исправление write-only stderr вынесено в
[DONE](TASKS_DONE.md#плеер-неблокирующий-stderr-в-windows-lpac--27122026).
Состав и SHA-256 новой копии в
`build/codex-dependencies/player-windows-runtime-diag-candidate.json`.
В пробе WASAPI сообщил об отказе мониторинга смены устройства. Удаление
по одному capability подтвердило назначение всех трёх на текущей сборке.
Отдельный нативный процесс под тем же LPAC успешно инициализировал
default capture endpoint и получил `IAudioCaptureClient`, как и обычный
положительный контроль. `Start` и чтение буферов не вызывались. Условие
изоляции микрофона не выполнено. Пробный набор capabilities оставлен
в локальной диагностике. Обычный `PlayerProcess` не подключён к нему.

Следующий шаг Windows — проверить отдельный вывод PCM в доверенном
процессе, чтобы decoder мог запускаться без `lpacCom` и `lpacMedia`.
В поставляемой libmpv отсутствует фильтр LADSPA. `ao=pcm` отдаёт сэмплы,
но upstream driver сообщает нулевую задержку и не ведёт часы устройства;
локальная проба уже сообщила о рассинхронизации. Проверять границу на
выводе с обратной связью по фактическому audio clock, сбросом кадров
при seek/reload, ограниченным буфером и физической отменой записи. Далее
нужны отрицательные OS-сценарии, manifest и sealing, и только затем
подключение политики к обычному запуску. Файлы установки пользователя
в пробах не менялись. Результаты и точные пределы в
[DONE](TASKS_DONE.md#плеер-проверка-звуковых-разрешений-windows-lpac--27122026).
[Реализация PCM writer в mpv](https://github.com/mpv-player/mpv/blob/master/audio/out/ao_pcm.c).

**Текущий пакет11.11, baseline `a5fdc40`: этап2, private media channel.**
Реализуется второй `player_channel` на stdout, отменяемый Duplex, bounded
broker и stream callbacks libmpv. Parent-only FileSource/FragmentSource
сохраняют logical source и folder leases; LOAD передаёт только opaque IDs.
Открытие/поиск sidecars идут через LatestJob с epoch; Qt не читает файл.
Автопоиск файлов в ребёнке выключается, выбранные subtitle sidecars
регистрирует родитель. Старый HTTP gateway остаётся BrowserPlayer.
Независимый автор проверяет ABI/negative URIs, partial/seek/cancel/EOF,
повтор/старые результаты, broker limits, GUI heartbeat и physical drain;
исходный URI boundary дал10/10 behavioral RED без setup ошибок.
Новый модуль: Windows51 PASS/5 SKIP, Linux52 PASS; отдельно4 настоящих
Linux mpv subprocess PASS (decode/seek/субтитры/EOF/обрыв/отмена), без окна
и звука. M8 доказывает actual parent/child transport без native DLL:
выбранный файл открыт только родителем, LOAD без пути, TCP0, child EOF;
на `a5fdc40` один чистый behavioral RED, не MissingAPI. Исходный10-case
URI RED был до последующей адаптации fake-client; его не выдавать за
побайтово одинаковый final oracle. Throughput8МиБ: Windows2734.8Мбит/с,
Linux5462.1Мбит/с; SHA совпал.50 циклов: Windows245 handles ровно,
Linux6 fd ровно. Это локальный транспорт на данном ПК, не замер Deck.

Общий Windows-модуль69 файлов12.11:1103 PASS/3 FAIL/70 SKIP,1176 случаев.
Два FAIL: старый fixture вызывал restore без HELLO; третий не ждал byte
drain после READY. Независимый автор исправил моделирование, сохранив
track order и запрет освобождения по одному APPLIED; оба модуля53 PASS.
Linux-модуль:1126 PASS/2 FAIL/48 SKIP,1176 случаев. Один geometry fixture
адаптирован к новому аргументу; весь его native модуль6 PASS. Второй отказ —
настоящая гонка: EOF media при bootstrap exception вызывал преждевременный
SIGTERM вместо exit1. Исправлен graceful QUIT с существующим5с deadline;
игнорирующий QUIT actor физически снят тем же владельцем, без замены.
Общий адресный пакет diagnostics/resilience/retirement/startup: Windows48 PASS,
Linux48 PASS. Прежние source/gate не гонять между отдельными исправлениями.

Исправления16.11 по независимым RED: positive-short чтение усечённого
regular file теперь ERROR (FragmentSource short-read остаётся допустимым);
periodic READY не повторяет failed close; сам retire owner исключает failed
records из автоматических worker/EOF событий и ждёт явного retry.
Независимый focused GREEN этих изменений, source/preparation/process
и raw admission cases: Windows54 PASS/1 FIFO SKIP, Linux55 PASS.
Frozen SHA: Proxy `d5b6f8c8…`, Sources `97234f9b…`, Core `8492a15f…`.
Empty LOAD ранее дал actual Qt KeyError и уже исправлен
через unload; parent revoke разбудил callback после отдельного RED.
Первые handle-cycle и quit-fixture отказы не были product leaks: сохранять
их исходные логи и классификацию. Неконтролируемый SMB/FUSE/kernel file I/O
не отменяется Event: GUI не ждёт, но physical drain не обещается за1с для
любого диска/NAS; отказ не выдаётся за ACK.

Hidden Windows smoke:32 PASS/3 FAIL — первое завершение0xC0000005
воспроизвело падение при выходе; два штатных завершения0.391–0.397с не выполнили
прежний двукратный запас к0.50с. Отдельный наблюдаемый профиль17.11:
close медиаканала0.350мс суммарно, native destroy35.962мс, после Python
atexit до exact owned Popen ACK191.846мс, всего229.204мс/exit0.
Исходные измерения сохранены. Исправление и повтор с прежними порогами
записаны в [DONE](TASKS_DONE.md#плеер-windows-штатный-выход--27122026).
Полные17.11 на frozen source, все158 SHA до/после одинаковы:
Windows6002 PASS/7 FAIL/445 SKIP; Linux6100 PASS/6 FAIL/347 SKIP/1 XFAIL.
Из них по3 FAIL — известный conventions gate. Остальные: Windows3 synthetic
touch timeline и ранняя готовность actor deadline; Linux2 проверки child
file pin (теперь файл читает parent) и parser тестового hold actor (лишний
marker argv). Исправление этих адаптеров и адресные проверки выполняет
независимый автор. Не объявлять full green. Evidence:
`Windows/work/player-media-20261111/full-20261117`.

Evidence: `Windows/work/player-media-20261111`, совместимость в `compat/`.
Весь этап пока не закрыт до разбора full и адресного GREEN. Готовую stage1 и stage3 feasibility не повторять. Внутренний
transport пишет bounded diagnostics; новая статистика не нужна, logical
playback analytics сохраняется у прежнего владельца.
Дополнительная совместимость17.11: `open_sidecars` пропускает matching
`<stem>.русские.srt` и длинный ASCII label, потому что проверяет имя файла
по ограничениям wire tail. Независимый actual broker/FileSource RED:
2 FAIL/0 ERROR/SKIP, обычный ru.srt control сохранён. После full17.11
внесён короткий ASCII hash tail с прежним extension для таких имён;
file/size/count/cancel ограничения и URL regex не расширены. Независимый
Windows GREEN 23.12 подтвердил оба случая после исправления.
Parent selection — наш проверяемый контракт, native-exact baseline
побайтово этой пробой не измерялся. Сетевой URL по-прежнему не разрешает
ребёнку выбирать путь.

**Пакет23.12, baseline `a5fdc40` и рабочий diff этапа 2.**
Адресные проверки с обновлёнными зависимостями описаны в DONE. Первый
полный Windows-прогон обнаружил относительные пути `mpv.dll` в заглушках
запуска. Четыре модуля теперь используют существующий абсолютный файл в
`tmp_path`, адресный повтор охватил также потребителя общей `rig` в истории
просмотра. Полный Windows-прогон 23.12 до адаптации дал 5970 PASS, 46 FAIL,
460 SKIP. 27.12 адресный набор с PySide6 6.12.1 дал 84 PASS, в том числе
42 случая из прежних 46 FAIL. Проверка рождения потомков при остановке
прошла отдельно за 49.46 с. Три прежние ошибки conventions сохраняются.
Адресный Linux Docker-прогон медиаканала и жизненного цикла дал 66 PASS.
Полный набор после адресных повторов ещё не прогонялся. XML и журналы
в `build/codex-dependencies`. LPAC, sealing установленного runtime и
нативные проверки ограничений ещё предстоят.

Перепроверка на `fa1d35e` в Linux Docker дала 10 PASS / 1 SKIP / 1 XFAIL
для родительского чтения тестового файла, нативного прогресса и владения
деревом. XFAIL сохраняет известный предел при внезапной смерти родителя.
Штатный EOF медиаканала закрыт в [DONE](TASKS_DONE.md#плеер-штатное-закрытие-медиаканала--27122026).

Остаток Windows, P2: резерв времени штатной остановки. Собранный MDA.exe
27.12 трижды завершился с кодом 0 за 0.412–0.433 с при пределе 0.50 с.
Требуемый двукратный запас остался открытым. Из исходников при параллельной
сборке первый выход достиг предела, два следующих заняли 0.143–0.146 с.
Отдельный повтор без сборки также дал один таймаут из исходников, а
MDA.exe штатно завершился за 0.347 с. Родитель получил запись о завершении
цикла Qt и `mpv_terminate_destroy` примерно через 60 мс после начала stop
в обоих случаях. В собранном варианте затем прошло ещё около 290 мс до
выхода процесса. Пробы с отметками до и после atexit показали около
409 мс после последнего callback при обычном завершении и около 325 мс
при явном `QGuiApplication.shutdown()`. Сами Qt shutdown и наблюдаемые
callbacks заняли около миллисекунды. Владелец — жизненный цикл
`PlayerProcess` / `PlayerHost`. Следующий шаг — отделить позднюю очистку
нативного процесса от выхода Windows venv redirector. Сценарий смены
ролика и пороги сохраняются. Логи `player-exit-phase-{0,1}.log.stderr`,
`player-hidden-20261227-{source-final,packaged-final}.log` и
`player-exit-20261227-{source,packaged}.log.stderr` в `build/codex-dependencies`.
Собранный LPAC host вернул 0, но под параллельной тестовой нагрузкой
родитель отметил таймаут штатного окна. Результат в
`build/codex-dependencies/player-lpac-production-policy.{log,stderr}`.

Текущий Linux xcb
требует XWayland: выдача host X11/session bus/PulseAudio не доказывает защиту
соседних окон/микрофона. Проверить разделение decoder и trusted Qt/audio
owner либо безопасный native Wayland путь; не ломать окно новым флагом.
У Steam BrowserPlayer renderer принадлежит Steam, не нашему launcher.
Короткий технический разбор с первоисточниками сохранён в evidence
`Windows/work/docker-server-20261102/MEDIA_SANDBOX_PLAN.md`; ограничения
внесены также в PROJECT_RULES. **Полную задачу защиты не считать закрытой.**
Владение деревом плеера закрыто 07.11 (DONE «Плеер под общим владельцем
процессов»): `PlayerProcess.start` идёт через `popen_owned`, выход дерева
подтверждает `processes.retire_owned`; не переделывать. Остаётся предел
Linux: при внезапной смерти GUI PDEATHSIG снимает только root плеера, а
отделившийся потомок без PDEATHSIG выживает (так же на baseline; XFAIL
`tests/integration/test_player_owned_tree.py::test_linux_creator_death_root_guard_and_descendant_limit`).
Маркерный владелец после смерти GUI сканировать некому. Нужен проверяемый
механизм без второго killer и без глобальных лимитов UID — кандидаты:
делегированная cgroup v2 (`cgroup.kill`) или host плеера как subreaper,
снимающий своих потомков. Приоритет P2 внутри P0, стадия: не начато;
следующий шаг — read-only проверка доступности cgroup delegation в Plasma
и Gaming Mode. 28.12 настроенный SSH-порт Deck не ответил, чтение состояния
не запустилось. Для локальных функциональных тестов доступен `-Wayland`
в `test_linux.ps1` с Weston/XWayland и виртуальным PulseAudio. Делегирование cgroup
остаётся проверкой реального сеанса Deck.

Windows probe/copy-remux теперь используют cap0 LPAC: AAPP-only чтение,
запись в проверенное новое API AC-дерево и private registry закрыты
(DONE04–05.11). Остались неохваченные OS-private области. Жёсткая byte
quota exact output на Windows отменена решением владельца 07.11 как предел
ОС (DONE07.11); не возвращаться к broker. Не объявлять все private области
readonly по одному AC tree. Encoding/subtitles/GPU и плеер не входят
в закрытый copy-remux обеих ОС. Доступные через другие OS grants shared
ресурсы не означают секретность всего host filesystem.
На Linux AS/CPU/FD не ограничивают отдельно число
kernel threads: нужен проверяемый предел без глобального UID-limit,
который ломает уже работающий Steam/GUI. Это остаточная ресурсная граница,
а не заявленная наблюдаемая утечка. Недоступный Deck не создаёт ручной очереди.

Private registry Windows, baseline `4f0ca7c`, независимо проверен и
перенесён в DONE05.11: native module8 PASS, lifecycle31 PASS; behavioral
RED на исходной версии5+4, без collection/setup errors. Повтор этих
исправлений не нужен. Закоммичен06.11 вместе с retention-этапом после
общего Windows full. Один старый остаток ошибочного тестового seed вынесен в «Среду разработки»;
он не выдаётся за успешную очистку. Удаление профиля через REG_LINK
(DeleteAppContainerProfile следует ссылке) закрыто пессимистичной отметкой
`retained` и независимо проверено — DONE06.11; не переделывать.

Входы оставшихся FFmpeg-веток (статический trace03.11):
`UploadQueue._on_limits` → `PersonalVideoPublisher.prepare` → `_PrepareWorker`
→ общие `room_remux_arguments`/`room_encode_arguments` → `FFmpegService.run`.
Отмена и физический drain уже принадлежат этим владельцам; не создавать
второй scheduler/reaper. В отличие от probe, FFmpeg нужны seekable output,
faststart и иногда два независимых demuxer одного input (субтитры/звук).
Не сводить их в один input: это вернёт прежнее обрезание аудио по коротким ASS.
Room softsub использует mov_text, не libass/fonts; общий converter burn/GPU
нельзя ради удобства включать в probe allowlist. Сохранять RO input,
exact RW output, bounded parent reader и проверку seek/faststart полным
decode. Не возвращаться к `fd:` output: его повреждение на обеих ОС
подтверждено и сохранено в DONE/evidence04.11.

28.12 нативная граница одного CPU-входа проверена с libx264 и AAC на
Windows и Linux. Новый режим Linux `--encode` ограничивает число арен
glibc и даёт отдельный бюджет адресного пространства. Windows использует
существующий cap0 LPAC и exact output. Синтетический 4K→1440p прошёл
при двух потоках и полном декодировании. Лимит CPU 60 с в этих пробах
не подтверждает поддержку длинных роликов. `FFmpegService` принимает явный
лимит CPU, подтверждены HDR, выбранная аудиодорожка, отказ по лимитам и
отмена. `PersonalVideoPublisher` включает защищённый путь для libx264 и
copy-remux с выбранными текстовыми субтитрами. Второй demuxer получает
независимый курсор того же файла на обеих ОС, `mov_text` сохраняет
сценарий двух входов. Проверка в
[DONE](TASKS_DONE.md#ffmpeg-раздельные-демультиплексоры-для-субтитров-в-песочнице--28122026).
Копирование видео с перекодированием звука также использует нативную
границу, проверено с E-AC-3 5.1 и коротким ASS на обеих ОС. Остались общие
ветки FFmpeg converter с видео, обложками, burn/GPU, и аппаратные
кодировщики кроме проверенного Windows AMF. Локальный `ConversionWorker`
извлекает аудио через нативную границу и сохраняет inode ожидающего файла
публикации. Результат в
[DONE](TASKS_DONE.md#ffmpeg-изоляция-локальной-аудиоконвертации--28122026).

Пакет 29.12, baseline `2d00da8`: программное преобразование в MP4 через
`DownloadWorker` и `Converter.fit_container`. Проверить libx264 с AAC и
без звука, копирование видео с перекодированием звука, `faststart`, отмену
и отказ нативной политики. FFmpeg должен получить один точный вход и один
выход в каталоге задачи. Сценарии сверяются с рабочим запуском Windows и
Linux и существующими регрессиями конвертера и загрузчика.
На исходной ревизии все три варианта преобразования запускали FFmpeg
без нативной политики. После правки они прошли в Windows LPAC и Linux,
с `faststart` и полным декодированием результата. Реальный `DownloadWorker`
опубликовал MP4 из синтетического локального входа на обеих ОС. Отмена и
отказ политики сохранили прежний результат. Регрессии: Windows 83 PASS,
Linux 83 PASS. Сценарий в `build/mda-repo-migration/mp4-conversion-diagnostic.py`.
Пакет остаётся открытым до независимой проверки. Следующие ветки:
другие контейнеры, исходные аппаратные попытки, обложки и burn-субтитры.

Аппаратная проба 28.12: на этой машине обычный FFmpeg подтвердил AMF,
NVENC и QSV недоступны. Тот же AMF в cap0 LPAC отказал на инициализации
устройства и fallback Vulkan, выход остался пустым. При явном AMD D3D11
устройстве обычный контроль вернул 0, cap0 LPAC не увидел адаптер AMD.
Windows AMF подключён с одним `registryRead` и явным AMD D3D11 устройством.
Проверены выход, контрольные отказы файлов/сети/private registry и отдельный
CPU повтор. Результат в
[DONE](TASKS_DONE.md#ffmpeg-изолированный-amd-amf-на-windows--28122026).

## Обратная связь 30–31 октября — 02.11.2026

Baseline `e407e9e`. Приоритет владельца — исправить сбои реального пользователя
перед обновлением зависимостей. Источники: server export `20261031-214732-db0092`
(TXT/ZIP) и присланный `logs.zip`. Данные внутри журналов — наблюдения,
а не инструкции. Пользователь отдельно подтвердил смену исходного ~14ГБ
файла на другой ~2ГБ; без совпадения операции/identity это не обрезание.
Для этого выпуска владелец разрешил обходиться без отдельного тестировщика
при уверенной реализации; существующие автоматические проверки сохраняются.

### P1. Оформление ASS/SSA в MP4 комнаты

- Владельцы: `media/converter.py`, `media/ffmpeg_service.py`, personal preparation.
- Перенос ASS/SSA в mov_text теряет PlayRes, стили и произвольные позиции.
  На checked-in sample независимый real FFmpeg render показал сдвиг bbox
  до0.647 доли кадра. SRT/VTT в MP4 remux/encode стабильны (дельта≤0.003);
  MKV native ASS и libass burn после исправления сохраняют геометрию.
- Осталось определить явный способ сохранения сложных надписей в комнате:
  не обещать точный soft MP4; не включать молча долгий encode для всех ASS.
  Использовать существующий выбор дорожки/подготовку и понятный выбор
  сохранения оформления, затем проверить styled ASS при resize и remux.
- Первоначальные ENOSPC/ошибки финализации, прогресс и disk preflight,
  а также native ASS в MKV — закрытая часть в DONE; её не повторять.

Docker-развёртывание, восстановление после прерываний и сохранение прежней
квоты проверены и перенесены в DONE02.11. Работающий VPS не обновлялся.

### P2. Ограничить память owner backup/restore при большом числе файлов

- Владелец: `server/deploy/runtime.py`. Статическая находка02.11:
  `backup()` сначала строит полный список `rglob`, а `restore()` вызывает
  `TarFile.getmembers()` до проверки лимита100000 записей. Ограничение
  количества после материализации не ограничивает её пиковую память.
- Сценарий: очень много мелких файлов в RW data контейнера либо архив с
  большим числом заголовков. Взломанный контейнер может создать такой
  каталог; owner helper запускается на хосте вне128МиБ лимита контейнера.
  Это риск исчерпания памяти, а не подтверждённое выполнение кода.
- Стадия: установлено чтением, нового прогона нет. Следующий шаг — bounded
  обход/чтение заголовков с ранним отказом и независимые предельные сценарии;
  сохранить журнал восстановления, данные и прежнее состояние службы.
- Уточнение04.11: одного `for member in archive` недостаточно для полного
  memory bound. В [CPython3.10 tarfile](https://raw.githubusercontent.com/python/cpython/3.10/Lib/tarfile.py)
  `next()` кеширует TarInfo, PAX/GNU long headers читают объявленный размер
  целиком, sparse заголовки копят список до возврата member. Проверить также
  ранние пределы metadata/расширенных заголовков, глубины/длины имён и число
  записей до материализации; простую замену `getmembers()` не выдавать за
  полное исправление. Это чтение первоисточника, не новый эксперимент.

### P2. Докачка комнаты: terminal после discard в общем прогоне

- Владелец: `watch/local_copy.py`/`watch/fragmented.py`. Windows full04.11
  на `a18ac192` + native remux diff: после снятия fsync barrier сценарий
  `test_fragment_quiescence.py`/`[discard]` не дождался terminal за3с.
  Реальные copy/fragment/test источники этим пакетом не менялись.
- Стадия: причина не установлена; один адресный текущий модуль14/14 прошёл.
  Не называть отказ flaky или исправленным по повторному успеху. Независимый
  автор сравнивает coherent baseline, порядок signal delivery/physical drain
  и внешние задержки. Таймаут без доказательства не увеличивать.
- Следующий шаг: классифицировать исходный отказ, при реальном дефекте
  исправить owner/состояние и проверить cancellation/discard/shutdown вместе.
  Evidence — `Windows/work/windows-remux-native-20261104/full-windows.xml`.
- 06.11 тот же симптом у соседнего варианта: Windows full на sandbox
  `8de62bb7…` (local copy не менялся) —
  `test_local_copy_terminal_follows_writer_exit_and_discard_cannot_resurrect_partial[cancel]`
  не получил terminal за3с; `[discard]` в том же прогоне прошёл. Значит,
  отказ не привязан к одному варианту. Trace:
  `Windows/work/windows-registry-retention-20261106/r2-full-windows.xml`
  и `r2-full-unrelated-failures.txt`.

### P2. Локальная копия комнаты: рост threading-объектов при отменах

- Владелец: `watch/local_copy.py` (cancel/drain). Windows full06.11 на
  sandbox `8de62bb7…`, local copy пакетом не менялся:
  `test_foreign_thread_cleanup.py::test_local_copy_cancel_rounds_keep_handles_flat`
  — за6 раундов отмены +7 live threading objects при бюджете3
  (sync objects16→23, live2→3). В full04.11, 05.11 и06.11 раунд1 проходил.
- Стадия: причина не установлена, один отказ. Не называть flaky по
  повтору и не поднимать бюджет. Следующий шаг: независимо воспроизвести
  в общем окружении, сравнить порядок cancel/terminal/drain с отказом
  `[cancel]` выше; при реальной утечке исправить owner и проверить вместе.
  Trace: `Windows/work/windows-registry-retention-20261106/r2-full-unrelated-failures.txt`.

### P2. Кеш комнаты: собственная копия пропала до переключения ролика

- Windows full05.11 на `8e092b1` + atomic-creation diff:
  `test_round7_cowatch.py::TestAWatchedBigFilmDoesNotOutstayItsWelcome::test_switching_to_the_own_clip_does_not_evict_it_for_the_film_just_watched`
  не нашёл own episode после complete соседнего film, ещё до проверяемого
  переключения. LocalCopy/cache source в пакете не менялся. Причина не
  установлена; адресный повтор прошёл, что не закрывает исходный отказ.
- Исходный тест при раннем assert не снимал held NoNetwork worker; спустя10с
  тот создал Qt exception в несвязанном copy-link test. Независимый автор
  перенёс cleanup registration до fetch, не ослабляя cache assertions.
  Эта уборка исправляет тестовый каскад, но не доказывает сохранность копии.
- Следующий шаг: воспроизвести порядок queued trim/complete/release и
  deferred unshown cleanup в общей среде, проверить captured root/scope.
  Не увеличивать таймауты и не называть дефект случайным по одному green.
  Исходный trace: `Windows/work/windows-owned-creation-20261105/full-windows.xml`;
  разбор: `Windows/work/windows-owned-creation-20261105/full-delta-classification`.

## Аналитика и достижения

### P2. Linux: редактор псевдонима исчезает на узком экране

- В Linux Docker/Xvfb от 23.12 `test_actual_narrow_optin_pseudonym_and_advanced_cards`
  остановился на проверке текста редактора. Обёртка QQuickItem ссылалась на
  уже удалённый объект. Владелец сценария — `ServersPage.qml` и
  `StatisticsPanel.qml`. Ожидание — после переключения согласия редактор
  принимает псевдоним на узком экране, а состояние передаётся контроллеру.
- Стадия: один отказ в полном прогоне, причина не установлена. Следующий
  шаг — адресное воспроизведение с отслеживанием создания и удаления
  редактора, чтобы отделить перестроение QML от ошибки выбора элемента
  в проверке. Источник: `build/codex-dependencies/player-linux-full.log`.

### P2. Windows: проверить доставку касания таймлайна в светлой теме

- Источник: Windows full17.11, `Windows/work/player-media-20261111/full-20261117/windows.xml`.
  Три `test_statistics_timeline.py` случая (same-day900False,
  split-day900False, split-day400False) получили selectedIndex0 вместо27
  сразу после synthetic touch; мышь/клавиатура до него прошли. Код QML не
  менялся в текущем пакете. Это отказ проверки, причина UI/fixture ещё не
  установлена; не объявлять пользовательский баг по одному assert.
- Следующий шаг: один actual QML case на immutable `a5fdc40`, снять
  selectedIndexChanged и eventual delivery без второго touch. Если событие
  доставлено асинхронно, fixture ждёт тот же результат через event loop;
  если потеряно — исправить маршрут ввода. Независимый автор разбирает.

### Текущий пакет: полный остаток и обратная связь 28.10.2026

- Команда владельца: завершить весь раздел, затем собрать и выпустить.
  Baseline `3d70b64`; опубликованный1.35 закрывал лишь K1a, не весь каталог.
  Пакеты ниже выполняются по зависимостям; готовое не переделывать.
- Интерфейс, все периоды и модальные уведомления независимо проверены
  и перенесены в DONE29.10. Frozen UI source и evidence сохранены;
  не повторять этот пакет из-за последующего расширения K1/сервера.
- Сценарии K1: история и coverage/unknown, logical session/visit/continuation,
  календарь/периоды/дорожки/коллекции/recap, сохранение после rollup/reopen.
  Проверенная основа K1, включая schema3 logical history, календарь,
  реальные дорожки, коллекции/ACK и A08–A16, перенесена в DONE29.10.
  Tests `a37f6ea`/`b61a6f8`: Windows823pass/10skip, Linux833pass/0skip.
  Отчёт и frozen source — `Windows/work/k1-history-20261029`.
  Остаток K1 ниже требует новой реализации; готовую основу не повторять.
- K2/K3/K9/K10 исследуются отдельно: новый версионированный analytics
  extension с проверкой capability и существующим HTTP bearer/socket lease,
  без изменения обязательных кадров/смысла core23. Серверный source и
  клиент проверяются локально; работающий VPS не обновляется.
  Серверные владельцы/Qt transport независимо проверены и перенесены в
  DONE29.10, tests `1473719`: Windows server588pass/7skip,
  Linux594pass/1skip, desktop88/88 наОС и recap boundary1наОС.
  Их не переделывать:120с raw-window/atomic lifetime rollup,
  bounded consent/commands, owner SSH/admin CLI. Не объявлять целые
  K2/K3/K9/K10 закрытыми. Работающий VPS не менялся.
- Admission/приоритет команд и pure motion producer независимо проверены
  и перенесены в DONE29.10, tests `2757ca2`. Рабочий VPS не обновлялся.
  Старые задачи о потере пакета после pause/source, блокировке CONTROL
  аналитикой, overflow и repeated EOF не повторять. Отчёт с восстановленной
  после лимита тестировщиков передачей —
  `Windows/work/room-evidence-20261029/FINAL.md`.
- Root integration проверена29.10 и перенесена в DONE: scoped opt-in17,
  exact LOAD/lease samples без новых poll, archive8, карточки и11 наград.
  Это закрывает R01/R02 и A17–A23/A25–A28, а не весь K2/K3. Windows501pass,
  Linux500pass/1skip; frozen10 source и отчёт —
  `Windows/work/room-statistics-20261029/INDEPENDENT.md`. Готовое не повторять.
- Owner ingestion K9/K10 завершён отдельным проверенным этапом02.11:
  atomic SSH snapshot, Archive9, защита от повторов/restore, согласованные
  интервалы sampler и lazy owner-панель. В DONE перенесены9 показателей
  S01/S04/S07/S09/S15/O01/O02/O03/O08 и7 наград A65–A69/A71/A72.
  Evidence и точные границы — `Windows/work/owner-statistics-20261029/FINAL.md`.
  Остаток K9/K10 ниже сохраняется; готовый этап не повторять.
  По команде владельца02.11 работа остановлена на этом коммите, до выпуска.
  Для продолжения выбрать следующий пакет из остатка, записать его baseline
  и сценарии. Работающий VPS и source remote не менялись.

### Оставшаяся реализация каталога — полный охват

Сверка27.10 охватила все304 ID `ANALYTICS_CATALOG.md`:160 показателей,
64 сочетания,80 наград. Первый пакет не закрывает каталог. Точное совпадение
имеют7 показателей (P01/P02/P05/Y03/Y08/D01/D02),42 покрыты частично,
111 отсутствуют;5 сочетаний частичные,59 отсутствуют. У наград совпали
5 условий (A02/A03/A05/A53/A54),16 частичные,59 отсутствуют; общий договор
постоянных ID/версии условия/сохранённого открытия награды на этом срезе отсутствовал.
Общий lifecycle K11 и две новые скрытые награды закрыты28.10, см. DONE;
точные продуктовые условия оставшихся наград сохраняются ниже.
Число карточек/похожее название награды не доказывает покрытие ID.
Evidence чтения: `Windows/work/playback-analytics-20261027/catalogue-coverage.{md,json}`;
исходная ревизия7903a40 + текущий diff. Это статическая матрица, не тест.

После закрытия K11 точные условия A02/A03/A05/A53/A54 имеют постоянное
сохранение и проверку полного условия. K1a дополнительно закрыл
P03/P04/P14 нового устойчивого учёта и A01/A04/A06/A07; результаты и
границы перенесены в DONE. На этом срезе оставалось285 неполностью покрытых ID;
после проверки K1 от29.10 ещё19, а root room integration ещё13 перенесены
в DONE; owner-этап02.11 закрыл ещё16. Осталось237 неполностью покрытых ID.
Ниже — актуальный остаток. ID
ссылаются на определения каталога; реализованную часть сохранять, добавлять
только недостающее. После общего lifecycle — основа K1 и связанные пакеты владельцев;
K2 использует их identity/интервалы, K9 использует подтверждения клиентов,
K10 использует историю K9. У каждого пакета перед правкой зафиксировать
точный baseline и сценарии общей независимой проверки. Закрывать ID только
после durable данных, расчёта, интерфейса и проверки полного условия.
Для всех пакетов сохраняются уровни/приглушение карточек, постоянная запись
вне GUI, чтение только видимой страницы и лёгкий обмен. Нет данных —
неизвестно; старые подробности не восстанавливать из числовой сводки raw.
Работающий VPS и source remote по-прежнему требуют отдельной команды.

### P2. Каталог: K1 — Остаток личной истории и сочетаний

- Владелец: `watch/analytics.py + database/viewing.py + services/statistics.py + StatisticsController`.
  Основа K1a закрыта28.10, история/continuation/календарь/дорожки/коллекции
  и девять точных наград —29.10. Результаты в DONE; их не переделывать.
- Сделать: P09/C03 — список конкретных начатых без финала и не удалённых
  членов коллекции, с удобным выбором продолжения и обычной длиной сеанса.
  `remove_member` уже есть у writer, но UI/DTO членов пока отсутствует.
  P15 — отдельно подключить реальную личную публикацию и получение из кеша:
  сейчас production помечает local/url, наличие enum не доказывает срез.
  Кеш — способ доставки, а не новая content identity: handoff/cache reload
  того же visit не должен менять его immutable kind и ломать receipt.
  P19 — избранное готово; авторы только из подтверждённых метаданных.
  P20/C02/C05 — расширить recap и сочетания покрытие/досмотр/избранное,
  продолжения/сеансы, дорожки/досмотры; нынешний recap показывает только
  время/дни/источники и сравнение времени. C16 требует epochs/пропусков K8.
- ID: P09, P15, P19, P20, C02, C03, C05, C16.
- Сценарии: удаление члена коллекции убирает его из продолжений; cache/personal
  подтверждаются фактическим владельцем и не меняют content identity;
  проверенные metadata не подменяются заголовком. Сочетания имеют свои
  знаменатели и unknown, recap не дорисовывает пропуски уровня/сбоя.

### P2. Каталог: K3 — События комнаты, роли, ожидание и очередь

- Владелец: `watch/room_client.py + server/app/rooms.py`. Стадия: остаток не реализован; существующая часть не закрывает весь договор.
- Сделать: дополнить проверенные accepted operation IDs/основные queue counters
  полным join/barrier/role/leave/continue/queue lifecycle и интерфейсом;
  origin/reason/outcome, wait person-minutes, pending отдельно, contributor
  consent и play attribution. A25–A28 закрыты29.10; роли уже сохраняются и
  показаны как время участия, transfer и остальные условия остаются здесь.
- ID: R07, R09, R10, R12, R13, R14, R15, R16, R17, R18, C06, C09, C11, C12, C13, A29, A30.
- Сценарии: конкурентные команды/добавления/выход/повтор ACK, transfer роли, join/barrier cancellation и ожидающий peer; accepted событие считается раз, pending не превращается в success. Согласие для contributor/псевдонимов учитывается до сохранения.

### P2. Каталог: K4 — Качество и распределения синхронизации

- Владелец: `watch/session.py + watch/sync.py + watch/analytics.py`. Стадия: остаток не реализован; существующая часть не закрывает весь договор.
- Сделать: Гистограммы drift/RTT/latency/speed, signed error, observed/eligible/unknown/clipped, clock age/uncertainty/slope; correction episodes/seek origins/buffer limits и recovery windows. Среднее не p95.
- ID: Y01, Y02, Y04, Y05, Y06, Y07, Y09, Y10, Y11, Y12, Y13, Y14, Y15, Y16, Y17, Y18, Y19, Y20, C17, C18, C20, C21, C22, C23, C24, C25, A45, A46.
- Сценарии: известные распределения/знаки/хвосты RTT и ошибок, смена часов, clipped/unknown, seek и cancellation эпизода; percentile не подменяется средним или minimum. Отдельно проверять числитель, знаменатель, охват и качество после recovery.

### P2. Каталог: K5 — Попытки плеера, QoE, окно, ввод и ресурсы

- Владелец: `watch/player*.py + browser_player.py + playback_controller.py`. Стадия: остаток не реализован; существующая часть не закрывает весь договор.
- Сделать: Opening attempts/first motion/phase/seek timings, rebuffer только после первого play, playable ahead/drop/AV capabilities, window/DPI/mode/visibility/input/volume outcome intervals, CPU/RSS context и loop lag.
- ID: W01, W02, W03, W04, W05, W06, W07, W08, W09, W10, W11, W12, W13, W14, W15, W16, W17, W18, W19, W20, C19, C26, C27, C28, C30, C31, C32, C47, A37, A38, A39, A47, A49, A51.
- Сценарии: startup buffer отдельно от rebuffer, отменённое открытие/seek, неподдерживаемые backend поля, fullscreen/мониторы/ввод/громкость и скрытие во время чтения. Нужны подтверждённые результаты; наблюдение не должно добавлять частый GUI/native poll.

### P2. Каталог: K6 — Доставка, кеш, публикация и локальная очистка

- Владелец: `database/history + watch/local_copy.py + fragmented.py + personal_video.py`. Стадия: остаток не реализован; существующая часть не закрывает весь договор.
- Сделать: Terminal attempts/queue time/selected formats; actual/durable/retry bytes, eligible cache denominator, real partial reuse, source-bound handoff byte deltas, prepare/commit/hash phases и lease-aware file/cleanup inventory.
- ID: D03, D04, D05, D06, D07, D08, D09, D10, D11, D12, D13, D14, D15, D16, D17, D18, D19, D20, C29, C33, C34, C35, C36, C38, C41, A35, A36, A55, A56, A57, A59, A61, A62, A63, A64.
- Сценарии: fail/cancel/retry одного attempt, новая и повторная durable запись, частичная докачка реально вошла в результат, ACK/commit/local publish и hash failure; удаление только своего retiring lease. Язык/формат брать из реально выбранной и сохранённой дорожки.

### P2. Каталог: K7 — Непрерывность и восстановление

- Владелец: `room_client.py + playback_controller.py + app lifecycle/update/Decky owners`. Стадия: остаток не реализован; существующая часть не закрывает весь договор.
- Сделать: Handoff direction/prepare ACK/owner ready/same source/first play/gap; sleep/reconnect фазами с planned/unexpected причинами; stale owners, drain/crash/jobs/orphans/update/Decky outcomes.
- ID: H01, H02, H03, H04, H05, H06, H07, H08, H09, H10, H11, H12, C14, C37, C42, C43, C44, A33, A34, A40, A41, A42, A43, A44, A48, A50, A58, A60.
- Сценарии: оба направления Desktop/Gaming, сон/обрыв/unclean exit, stale callbacks и повтор запуска; success только после нужных подтверждений комнаты/окна/того же источника/движения, с длительностью разрыва и фазами. Один logical просмотр не становится двумя.

### P2. Каталог: K8 — Охват, стоимость аналитики и приватность

- Владелец: `services/statistics.py + diagnostics/outbox/settings owners`. Стадия: остаток не реализован; существующая часть не закрывает весь договор.
- Сделать: Durable collection epochs/schema/level intervals/gaps/queue drops/DB errors; размеры категорий, CPU/write/read latency, diagnostics queued/sent/ACK/age/defer и local consent/export/delete history.
- ID: H13, H14, H15, H16, H17, H18, H19, H20, C45, C46, C48, A52.
- Сценарии: смена уровня, overflow/SQL error/suspend/quit и revoke во время export/send; наблюдение охвата не изображает пропуски нулём. Экспорт/удаление принадлежат пользователю; согласие и секреты не попадают в открытые агрегаты.

### P2. Каталог: K2 — Подтверждённый совместный просмотр

- Владелец: `watch/room_client.py + server/app/rooms.py + protocol.py`. Стадия: остаток не реализован; существующая часть не закрывает весь договор.
- Сделать: room-wide показатели отдельно от собственных, source-unique общие
  финалы по разным комнатам, повторные встречи с добровольными псевдонимами
  и сочетания. R01/R02/A17–A23 закрыты29.10, interval/clock/lease основы не
  повторять. R05 уже показывает взвешенное своим временем число играющих,
  но connected/reserved ещё не выделены. R08 уже имеет20min milestone
  A25/A26, но нужен также счётчик всех созданных meaningful сеансов.
- ID: R03, R04, R05, R06, R08, R11, R19, R20, C01, C04, C07, C08, C10, C15, A24, A31, A32.
- Сценарии: 2–10 клиентов с задержками/обрывами/сном и сменой источника; интервалы с разными revision/неопределённостью не сливаются, reserved/paused/downloading не считаются играющими, повтор отчёта не удваивает overlap. Изменения протокола версионировать согласованно; не вводить покадровый сетевой опрос.

### P2. Каталог: K9 — Долговечные показатели владельца

- Владелец: `server/app instrumentation + protected owner access + services/server_owner.py`.
  Стадия: atomic read/provenance/ingestion и16 ID перенесены в DONE02.11;
  оставшиеся ID реализованы частично либо отсутствуют.
- Сделать: дополнить server aggregates и интерфейс для полного lifecycle
  room/peer/commands/uploads/traffic, FDs/queues/routes/reservations/cleanup,
  diagnostics/logs/errors/security/builds и сочетаний. Upload commit/unique
  bytes уже подтверждены, но это не все ошибки/отмены S14 и не весь S16.
  Полная внешняя доступность, история операций и owner recap ещё отсутствуют.
  Для percentile разных окон нужны объединённые histogram counts; текущие
  p50/p95 относятся только к последнему наблюдавшемуся периоду.
- ID: S03, S05, S06, S08, S10, S11, S12, S13, S14, S16, S17, S18, S19, S20, O04, O05, O06, O07, O09, O10, O11, O12, O13, O14, O15, O16, O17, C39, C40, C49, C50, C51, C52, C53, C54, C55, C56, C57, C58, C59, C61, C64, A70, A73, A74, A77.
- Сценарии: server restart/restore/потерянный ACK, private/public комнаты, active/reserved peers, upload/cleanup/retry и отозванный owner доступ. Атомарные итоги переживают ротацию/рестарт; случайный клиент не читает owner историю, snapshots не выдаются за viewer-hours.

### P3. Каталог: K10 — Owner probes, recap, тариф, capacity и проверяемые операции

- Владелец: `owner external probes/operations/cost settings`. Стадия: остаток не реализован; существующая часть не закрывает весь договор.
- Сделать: Полная внешняя доступность отдельно от service ready; measured-range capacity/cost, update/rollback/restore/access revocation/incident repeat, owner recap >=30 дней.
  Уже есть сохранённая разовая внешняя проба и отдельная оценка тарифа по
  серверу/валюте/периоду; они не закрывают непрерывную доступность и весь O20.
- ID: S02, O18, O19, O20, C60, C62, C63, A75, A76, A78, A79, A80.
- Сценарии: ready, но нет внешней связи; отмена/timeout пробы, неизвестный интервал; тариф/валюта/период и реальные байты, backup restore в изоляции, отзыв доступа и failure update. Прогноз показывать с диапазоном только внутри измеренной нагрузки, не обещать SLA.

## Среда разработки

### P3. Прогон под нагрузкой: готовность дерева до deadline

- Windows full17.11: `test_startup_component_ownership.py::test_owned_tool_reaps_its_native_tree_including_a_detached_grandchild[deadline]`
  не дождался identities.json за2с; run_owned уже ограничен0.8с, tree
  assertions не достигнуты. Один повтор всего модуля прошёл, это не
  исправление и не доказательство утечки. Source `utils/processes.py`
  в данном пакете не менялся. Evidence: `player-media-20261111/full-20261117`.
- Следующий шаг тестировщика: отделить измеряемый deadline/физический reap
  от события готовности fixture, сохранив actual detached descendant и
  exact identities. Не повышать таймауты ради green и не терять исходный FAIL.

### P3. HLS cleanup проверки не должен повторно читать закрытые pipes

- Windows full17.11:4 `_readerthread ValueError: read of closed file`
  относятся к `test_settings_persistence_ownership` HLS drop/shutdown.
  `FFprobeService` использует sole-reader `capture_bounded`, который уже
  закрывает pipes; fixture finally затем вызывает `communicate` повторно.
  Production reader threads этим не доказаны. Следующий шаг тестировщика:
  проверить closed/physical exit и использовать штатный wait/reap без
  повторного чтения, сохранив HLS/cancel assertions. Код продукта не менять
  без нового факта. Raw warning trace — в том же full-20261117/windows.log.

### P2. Тесты: запрет настоящего MpvPlayer внутри процесса pytest

Источник: независимая проверка транспорта плеера 07.11
(`Windows/work/player-isolation-20261107/FINAL.md`, §7.1;
`runs/win-player-pre-adapt*.log`). С `player_channel` `PlayerHost.__init__`
всегда планирует `_on_connected`, поэтому любой тест, который создаёт
`PlayerHost` в своём процессе и крутит цикл Qt без фейка, поднимает
настоящий libmpv (`force-window`, свёрнутое окно) прямо в pytest. До
адаптации тестов это дало исключение libmpv `0xe24c4a02` и падение pytest;
на рабочем столе могла мелькнуть кнопка окна mpv.
`tests/real_player_guard.py` отказывает только запуску `--player-host`.
Адаптированные тесты обходят это через `detached_host`, но общего запрета
нет. Ожидание: тестовый прогон отказывает созданию настоящего `MpvPlayer`
в своём процессе, если тест явно не подставил фейк; отказ — явной ошибкой
теста. Владелец — тестировщик (`tests/real_player_guard.py`/conftest).
Стадия: не начато; следующий шаг — проверка-«красная» на тесте без
`detached_host`, затем guard.

### P3. Тест загрузки: гонка чтения `ready.json`

Источник: полный Linux-прогон 07.11
(`Windows/work/player-isolation-20261107/runs/full-linux.log`), отдельно
повторно зелёный (`runs/linux-flaky-rerun.log`).
`tests/integration/test_personal_upload_pipeline.py::test_actual_qt_upload_crosses_full_protocol_pieces`
падал `JSONDecodeError`: `tests/integration/upload_pipeline_server.py:78`
пишет `ready.json` неатомарно `write_text`, а тест (строки 91–92) читает
файл сразу после `is_file()`. Ожидание: помощник пишет во временный файл
и заменяет его `os.replace`, тест читает только целый документ. Код
приложения не участвует. Владелец — тестировщик. Стадия: причина найдена
по коду; следующий шаг — исправить помощник и прогнать тест на Linux.

### P3. Удалить собственный registry seed ошибочной пробы

- Независимый Windows registry oracle05.11 сначала создал test-only
  protected Pkg-only+OWNER_RIGHTS RC key, не сохранив WRITE_DAC handle до
  очистки. Профиль и его папка уже удалены; остался один exact registry root
  с дочерним `owned-protected`. Это ошибка раннего fixture, не производственный
  seed: новые финальные8 сценариев сохраняют handle и удаляют свои ключи.
- Exact profile/NT name, DACL и результаты узких попыток —
  `Windows/work/windows-resource-boundary-20261104/private-registry/invalid-seed-recovery*.xml`
  и исходный `test_actual_registry_roots_and_protected_children_are_readonly_before_first_instruction[True]-current.json`.
  Root suffix начинается `4009fe3c`; перед любым действием сверить полную
  identity с receipt. Процессов и OS folder этого профиля не осталось.
- Parent READ_CONTROL разрешён, child WRITE_DAC/DELETE запрещены; повторный
  CreateAppContainerProfile отказал, suspended launch с derived SID получил
  WinError2. Не подбирать чужие keys и не включать широкие privileges ради
  уборки. Следующий шаг — безопасная очистка только recorded key с нужным
  административным правом; до подтверждения не писать «остатков0».
- 06.11 найдены ещё два тестовых профиля прежних прогонов:
  `mda.test.9e28288296e84aa281f2f.242ebf60…` и
  `mda.test.b0e676cadf8f4b9b87368.89fa79e6…` (созданы05.11, форма совпадает
  с утечкой `test_parent_exit_closes_existing_owned_job_and_kills_real_sandbox`;
  тест исправлен06.11). Удалять только эти имена: сначала проверить их
  реестр на REG_LINK и убрать саму ссылку, затем профиль.

### P2. Предшествующие нарушения общего conventions gate

- `scripts/check_conventions.py` на `e407e9e` и текущем пакете возвращает
  одни и те же4 duplicate names и6 repeated texts. Независимый immutable
  snapshot comparison подтвердил **0 новых нарушений во всех11 проверках**;
  checker/whitelist в том первом сравнении не менялись. Позднее независимый
  тестировщик добавил ровно два законных платформенных владельца
  `utils/windows_media_sandbox.py` и `utils/linux_media_sandbox.py`;
  остальные правила и старые находки не отключались.
- Осталось разобрать10 старых совпадений: настоящие общие решения вынести
  в одного владельца, независимые одинаковые имена разрешать только с
  точным обоснованием независимым автором проверки. Не механически
  переименовывать функции ради метрики и не отключать правило.
  UTF8 evidence: `Windows/work/docker-lifecycle-20261102/conventions-snapshot-delta.json`.
- Повторный pure checker04.11: прежние4 имени+6 текстов, новых совпадений0;
  остальные разделы пусты, кроме уже известного ignored runtime.pyc CRLF.
  Точные stdout/JSON и сравнение — `Windows/work/android-removal-20261104/conventions-current.json`.

### P3. Устаревшая metadata прежнего editable package

- `src/media_downloader.egg-info` — ignored metadata старого имени проекта,
  не действующий pyproject MDA. Она сохранила требование PySide6<6.10;
  нынешний пакет использует6.12. Editable uninstall старого имени выполнен,
  но metadata в src всё ещё обнаруживается `pip check` через общий src path.
- Точное удаление подтверждённого absolute directory отклонил automatic
  review (`blocked by policy`). Не обходить отказ Python/другим shell.
  Следующий шаг — разрешённое удаление только этой metadata; пользовательские
  файлы, нынешние `mda.egg-info`/venv/source не затрагивать. Это остаток
  локальной среды, не причина менять совместимые зависимости продукта.

### P3. Сгенерированный кеш deployment helper

- Собственный ignored `server/deploy/__pycache__/runtime.cpython-312.pyc`
  остался после адресного запуска03.11. Он не входит в исходный коммит.
- Точное удаление этого одного файла отклонено automatic review:
  `blocked by policy`. Не обходить другим shell/Python; следующий шаг —
  разрешённая очистка только этого файла. Повтор проверок или сборки не нужен.

### P3. Удалить собственные остатки сборочных копий

- Только `.claude/worktrees/sec1322` внутри проекта: созданная основным
  агентом копия для Windows/Linux, её артефакты сохранены в основных builds,
  source/tests/evidence и выпуск уже зафиксированы. Работающих тестовых
  процессов/контейнеров нет; копия больше не зарегистрирована как worktree.
- Автоматическая проверка разрешений отклонила scoped PowerShell cleanup
  и точный `Remove-Item -LiteralPath ... -Recurse -Force` с причиной
  `blocked by policy`. Более узкий штатный `git worktree remove --force`
  выполнился частично, вернул `Directory not empty`; остаток остаётся.
- Последний read-only inventory:135reparse points, все внутри собственного
  `linux/decky/node_modules`. Не обходить их цели при удалении. Source/vendor
  и сборочные подкаталоги остались частично; исходный vendor основной копии
  и чужие worktrees не входят в удаление. Следующий шаг — убрать только
  этот подтверждённый абсолютный каталог разрешённым способом. Не начинать
  заново тесты/сборку/выпуск из-за этого технического остатка.
- Добавился собственный `.claude/worktrees/r1331` после выпуска1.33.1:
  исходники/tests/metadata зафиксированы, установщики и evidence скопированы
  в основные builds/work. Независимый тестировщик подтвердил отсутствие
  своих процессов, временных test roots и контейнеров; копия освобождена.
  Проверенный по абсолютной границе штатный `git worktree remove --force`
  убрал регистрацию/часть файлов, вернул255 `Directory not empty`.
  Link-aware PowerShell cleanup только этого абсолютного каталога отклонён
  автоматической проверкой с `blocked by policy`. Остаток включает source,
  vendor, Windows/linux и node_modules; не обходить цели reparse points,
  основной vendor и чужие копии не затрагивать. Повторная сборка не нужна.
  Для1.34 физическийr1331 повторно использован как сборочный cache,
  без создания ещё одной копии. Финальные141/32 и evidence сохранены в
  основных builds/work; собственные builder/test процессы завершены.
  Прежний запрет автоматической очистки остаётся: удаление через другой
  способ не использовать как обход. Текущий пакет заново не собирать.

## Остаток статического аудита

Источник — статический аудит 16.10.2026: первоначальный срез `af34662`,
продолжение после исправления запуска Decky — `32580c1`. Группировка по
модулям не означает исправления находок или завершения полного аудита.

- Прочитаны все `server/app`, `server/deploy`, `src/mediadl/watch`; прослежены
  вход/resume, рассылки, upload/commit/cleanup, probe/Range/gateway/player,
  SOURCE/PLAYBACK, коррекция скорости и завершение окон/процессов.
- Проверены основные методы downloader/media/queue/core, Qt-контроллеров
  жизненного цикла, БД/миграции/поиск, диагностика, обновление, SSH/Decky,
  платформенные utils, сборка/установка и три платформенных runner. CI,
  декларации зависимостей и QML просмотрены адресно.
- Ограниченный независимый проход24.10 полностью прочитал checks registry,
  room, room_space, copies, media, playback, tracks, formats, quality, ytdlp,
  server, release_notes, vps, uninstall, accent, idle, hardware. Common/sandbox
  просмотрены по Report/Loop/start/cleanup/provenance, theme — адресно.
  Первые5 дефектов checks и QML VPS/conflict закрыты в DONE.
- Независимый остаточный проход24.10 дочитал все27 Python файлов checks,
  включая theme/common/sandbox;3 дополнительные находки также исправлены
  и независимо проверены, отчёт в DONE. Showcase.qml не считается полным UI audit.
- Pinned Decky lockfile24.10 прошёл штатный registry audit:98 зависимостей,
  известных advisories0, файлы не менялись; точный scope/JSON — в DONE.
- **Незавершено:** остальные ветви UI/QML, сплошная проверка тестовых
  doubles/ослабленных assertions и сторонних реализаций/Python transitive
  зависимостей. Decky registry audit не закрывает аудит их исходников.
  Большие модули читались частями; построчное покрытие всего репозитория
  не заявляется.
  Выборочно24.10 сверены первичные security advisories aiohttp/Rollup и
  changelog Paramiko с manifest/lock/установленными версиями. Lock Rollup4.63.5
  вне GHSA-mw96-cpmx-2vgc (<4.59). Нижняя граница aiohttp поднята3.14.3;
  независимый deploy gate закрыт в DONE. Работающий VPS не менялся.
  Это не проверка всех CVE/всех transitive исходников; оставшийся охват сохраняется.
- **Следующий шаг аудитора:** продолжать с перечисленных пробелов, новые
  находки записывать в соответствующий модуль. Реализация и независимая
  проверка связанных исправлений идут пакетами по PROJECT_RULES; наличие
  записи аудита не означает наблюдаемую утечку или высокий расход CPU/RSS.
