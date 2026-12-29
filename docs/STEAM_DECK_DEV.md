# Разработка MDA для Steam Deck из Windows

Это техническая памятка по фактам, проверенным на Steam Deck, и текущему
договору исходников. Она не подтверждает работу новой установленной сборки.
Текущие задачи и шаги — в
[TASKS_OPEN.md](TASKS_OPEN.md), результаты автоматических проверок и
закрытые задачи — в [TASKS_DONE.md](TASKS_DONE.md). Отдельной очереди
ручной приёмки нет. Не переносите статусы задач сюда.

## Локальные проверки без Steam Deck

С Windows запускайте тесты через Docker Desktop из корня проекта.

```powershell
.\scripts\test_linux.ps1 -Wayland tests/unit/test_xwayland_player_host.py tests/unit/test_wayland_hotkeys.py tests/unit/test_wayland_shortcuts_marshalling.py tests/integration/test_player_media_channel.py
```

`-Wayland` поднимает Weston, XWayland и виртуальный выход PulseAudio в
контейнере. Qt-клиент использует Wayland, нативный плеер может открыть
окно через XWayland. Рендер работает программно, звук направляется в
виртуальный выход. Сокеты и временные профили принадлежат контейнеру.
Для обычных Linux-проверок по-прежнему доступен запуск `scripts/test_linux.ps1`
с Xvfb. Приёмка Steam BrowserView, QAM, gamescope, аппаратного GPU и
делегирования cgroup в конкретном сеансе выполняется на Steam Deck.

Для проверки интерфейса Decky нужен установленный TypeScript из
`linux/decky/node_modules`. React для тестов устанавливается во временный
каталог контейнера. Тесты запускают код плагина с подменой интерфейсов Steam.

```powershell
$env:MDA_REACT_TEST_INSTALL = '1'
.\scripts\test_linux.ps1 -Wayland tests/unit/test_decky_browser_view_host.py tests/unit/test_decky_browser_view_lifecycle.py tests/unit/test_decky_native_controls.py tests/unit/test_decky_resilience.py
```

## Сеансы и процессы

- Desktop Mode на проверенном Steam Deck — Plasma Wayland (`kwin_wayland`),
  рядом работает XWayland. `DISPLAY=:0` означает доступность XWayland, а не
  X11-сеанс; проверяйте `XDG_SESSION_TYPE`, `WAYLAND_DISPLAY`, `DISPLAY` и
  процесс композитора вместе. Gaming Mode — отдельное окружение gamescope;
  на проверенном устройстве 12.10.2026 процесс назывался `gamescope-wl`,
  поэтому поиск только по точному имени `gamescope` пропускал его.
- Терминал агента может работать внутри Flatpak VS Code и видеть другое
  окружение, чем приложение на хосте: на проверке в контейнере `DISPLAY`
  был пуст, а на хосте XWayland был доступен. Для **чтения** состояния хоста
  можно использовать `flatpak-spawn --host`; не делайте вывод о KWin по
  переменным только из контейнера.

  ```sh
  printf 'session=%s wayland=%s display=%s\n' "$XDG_SESSION_TYPE" "$WAYLAND_DISPLAY" "$DISPLAY"
  flatpak-spawn --host sh -c 'printf "session=%s wayland=%s display=%s\n" "$XDG_SESSION_TYPE" "$WAYLAND_DISPLAY" "$DISPLAY"; pgrep -x kwin_wayland'
  ```

  Вторую команду выполняйте только из Flatpak; в обычном терминале достаточно
  первой и `pgrep -x kwin_wayland`. Число в конце — PID композитора.
- Desktop-приложение, пользовательская служба MDA, плеер и Decky — разные
  процессы. Смотрите фактическую командную строку и окружение запущенного
  процесса: наличие `mda.service` не доказывает, что именно этот unit
  запустил службу. При живом переходе 12.10 локальный API отвечал, хотя
  `mda.service` был `inactive`: Decky запустил резервный процесс. `Status`
  показывает состояние unit и сокета отдельно. AppImage монтируется по
  временному пути, который меняется между запусками.
- Запущенная AppImage — это два процесса: MDA (`/tmp/.mount_MDA.*/usr/lib/mda/MDA`)
  и FUSE-демон образа (`MDA.AppImage --service`, свой сеанс, PPID 1).
  Демон отмонтирует образ по SIGTERM или после выхода MDA. Если он уходит
  раньше, MDA падает с SIGBUS на первой неподгруженной странице кода:
  `systemctl --user stop` с `KillMode=control-group` давал
  `Result=core-dump`, `status=7/BUS`. Поэтому юнит из
  [linux_integration.py](../src/mediadl/services/linux_integration.py)
  через `ExecStop` сначала останавливает только `$MAINPID` и ждёт его выхода.
  `KillMode=mixed` оставлял мёртвые монтирования «Transport endpoint is not
  connected», `KillMode=process` — процессы после остановки юнита. Не шлите
  SIGTERM всем процессам AppImage разом; для ручной пробы останавливайте
  главный процесс. Запасная служба, запущенная Decky, живёт в cgroup
  `plugin_loader.service` с `KillMode=process`, и рестарт Decky её не трогает.

## Владение обслуживанием Linux

Install/uninstall/raw AppImage update используют exclusive flock профиля
`.mda-maintenance.lock`, Decky recovery — shared lease до подтверждения API.
Это kernel-владение, не сохраняемый busy-флаг; не удаляйте inode при purge.
Ручной `systemctl stop` вне этого владельца не запрещает Decky восстановить
службу. Для fd>=10 detached restart использует `/bin/bash`, закрывая lease
после выхода прежнего PID и до exec новой AppImage.

MDA plugin.json содержит `flags: []`. Decky
[запускает такой provider от пользователя сеанса](https://github.com/SteamDeckHomebrew/decky-loader/blob/main/backend/decky_loader/plugin/sandboxed_plugin.py),
а не root. Живое чтение24.10 подтвердило пользователя deck у MDA provider
и core. Поэтому lock0600 общий для них и пользовательского установщика.
Изменение root-флага потребует пересмотра UID/HOME/прав всех этих владельцев.

## Элементы управления QAM

Плагин использует родные элементы Steam из @decky/ui: SliderField для
числовых регулировок, ToggleField для переключателей, TextField для ввода.
Обычные HTML range/checkbox/input не участвуют в штатной gamepad-навигации
так же, как эти компоненты; не заменяйте ими интерактивные поля QAM.
Громкость0–100% и размер30–60% имеют подпись, значение с `%`, шаг1 и
minimumDpadGranularity5. Размер хранится прежней долей экрана, меняется
только представление в процентах. Fullscreen блокирует изменение размера.

Примеры первичных реализаций:
[SteamDeck VolumeMixer](https://github.com/jacklu97/SteamDeck-VolumeMixer/blob/main/src/components/UI/VolumeControl.tsx),
[Decky Volume Mixer](https://github.com/allmazz/decky-volume-mixer/blob/main/src/index.tsx),
[контракт SliderField](https://github.com/SteamDeckHomebrew/decky-frontend-lib/blob/main/src/components/SliderField.ts).
Переиспользуются API/принцип native controls; чужие polling и delay не копируются.

Status store — единственный владелец временного volume intent для всех QAM
mounts. Он показывает новое значение сразу и держит максимум один invoke
и один latest pending, до завершения старого вызова не пускает новый даже
после unmount/remount. Старый poll не сбрасывает preview: после ACK нужен
новый status read. Смена комнаты/server action/stopStatus инвалидируют
pending и поздний результат; transport flight остаётся занят до фактического
ACK. Ошибка не запускает автоматический retry; человек может повторить ввод.
Протокол/API DTO службы и настройки core этим UI-договором не расширяются.
React harness автоматически проверяет wiring и async-владение.
Физическая навигация/экранная клавиатура вне такого стенда — граница
покрытия отчёта, не обязательная ручная приёмка выпуска.

## Файловое владение передачей комнаты

HandoffFile сериализует protected ticket read/save/clear вне Qt. Prepare
сохраняет bool-контракт через nested Qt loop и durable ACK; готовая копия
удерживается отдельным lease до physical exit даже после deadline/отмены.
Отмена публикует latest clear после начатого fsync, чтение не вытесняет
запись. Room/identity generation отсеивает старый результат; HANDOFF_COMPLETE
следует только подтверждённой публикации актуального rotated ticket.
Application ждёт этого владельца перед final cache cleanup и отличает
успешную запись от одного физического завершения потока.

## Разработка из Windows без потери IDE

- Рабочая копия Deck на проверенном устройстве лежит в
  `/home/deck/Downloads/MDA`. С Windows доступен SSH через VPN; локальная
  сеть при проверке не пропускала подключение. Адрес не фиксируйте в Git:
  на проверенном ПК он хранится в пользовательской переменной
  `MDA_DECK_HOST`; на другом ПК задайте её в терминале или передайте
  `-DeckHost`. Ключ для MDA
  хранится в `%USERPROFILE%\.ssh\mda_deck_ed25519`; его публичная часть
  добавлена в `~/.ssh/authorized_keys` на Deck. Перед первым подключением
  сверяйте отпечаток хост-ключа с экраном Deck и только затем добавляйте
  ключ в `known_hosts`. Не используйте пароль в командах или скриптах.
- В пользовательском `%USERPROFILE%\.ssh\config` проверенного ПК есть
  псевдоним `mda-steamdeck` с этим ключом и обязательной проверкой
  хост-ключа; `ssh mda-steamdeck` успешно подключается. В Windows VS Code
  установлено расширение [Remote SSH](https://code.visualstudio.com/docs/remote/ssh).
  Для работы из IDE выберите `Remote-SSH: Connect to Host...`, затем
  `mda-steamdeck` и папку `/home/deck/Downloads/MDA`. Расширение установит
  VS Code Server на Deck при первом открытии; сам вход через VS Code ещё не
  проверен. При переходе в Gaming Mode сессия SSH может прерваться, но IDE
  на Windows продолжит работать.
- Из Windows используйте `scripts/deck_remote.ps1`: `-Action Probe`
  проверяет порт, `-Action Status` читает состояние сеанса и службы MDA,
  `-Action Room` читает локальный API без запуска службы и выводит только
  состояние комнаты, число участников и версию. Код комнаты, имена,
  адреса и ссылки остаются скрытыми. При работе Desktop GUI сокет службы
  отсутствует: `api=unavailable` тогда не означает пустую комнату.
  `-Action Check` запускает
  `scripts/deck_check.sh` в копии Deck; ему нужен `-RepoPath`. Например:

  ```powershell
  $env:MDA_DECK_HOST = '<адрес Deck в VPN>'
  .\scripts\deck_remote.ps1 -Action Probe
  .\scripts\deck_remote.ps1 -Action Status
  .\scripts\deck_remote.ps1 -Action Room
  .\scripts\deck_remote.ps1 -Action Check -RepoPath /home/deck/Downloads/MDA
  ```

  На проверенном Deck logind работает с `KillUserProcesses=True`: при
  выходе из SSH завершаются все процессы сеанса, в том числе запущенные
  через `setsid nohup … &`. Долгий прогон, который должен пережить SSH,
  запускайте отдельным transient-юнитом `systemd-run --user --unit=<имя> --collect`
  со своим изолированным окружением внутри сценария; не используйте имя
  `mda.service`.
  `Check` передаёт локальный сценарий через stdin SSH, не оставляя новых
  файлов в копии Deck. Он запускает существующие адресные тесты из
  `tests/unit`, `integration`, `manual` или `regression` в отдельных
  процессах с временными `HOME`, `XDG_*` и `MDA_INSTALL_ROOT`, затем
  удаляет временные каталоги. Это защищает установленную MDA и сокет Decky.
  Каждый файл идёт под supervisor `scripts/deck_check_session.py`, который
  передаётся вместе со сценарием. Supervisor после pytest завершает всех
  оставшихся потомков, в том числе отсоединённых через `setsid`, и только
  потом каталог прогона удаляется. Если supervisor убит `SIGKILL`, гарантии
  нет: каталог с живым потомком остаётся, а не удаляется из-под него.
  Для другого файла передайте `-TestFiles tests/unit/test_chapters.py`;
  каждый указанный файл также запускается в отдельном процессе. С ключом
  `-Gui` команда `Check` в настоящем Desktop Mode берёт только X11-cookie
  живого Plasma Wayland/XWayland и запускает адресный GUI-тест через
  `QT_QPA_PLATFORM=xcb`; профиль MDA и runtime-сокеты всё равно изолированы.
  Для настоящей libmpv тест может читать библиотеку из проверенного
  смонтированного AppImage. Без `-Gui` используется `offscreen`.
  Для локального прогона Linux-путей из Windows используйте
  `scripts/test_linux.ps1` с именами тестов, по необходимости с `-Wayland`.
  Оба прогона проверяют исходники. Отчёт автоматического platform smoke
  перечисляет фактически проверенные узлы установленного окна и QAM;
  без такого стенда они остаются границей покрытия, без ручной очереди.
  На проверенном Windows системный `ssh-keyscan` не согласовал алгоритм
  обмена ключами с OpenSSH Deck; версия из Git for Windows смогла прочитать
  ED25519-ключ. Его отпечаток всё равно сверяйте на экране самого Deck.
  `ssh_session=tty` в выводе `Status` относится к SSH, а не к графическому
  сеансу; наличие KWin/gamescope выводится отдельно.
- [Valve предлагает SteamOS Devkit Client](https://partner.steamgames.com/doc/steamhardware/loadgames?language=english)
  на компьютере разработчика: на обычном Steam Deck включают Developer Mode,
  выбирают Pair new host, а на ПК регистрируют устройство. Сопряжение
  настраивает SSH-ключ. По [FAQ Valve](https://partner.steamgames.com/doc/steamhardware/steamdeck/faq?language=english)
  пользовательский Deck подходит как devkit без специального оборудования.
- Практический цикл MDA: IDE, Git и агент остаются на Windows-ПК; Deck
  переключают в Gaming Mode как тестовое устройство. Тогда смена сеанса Deck
  не завершает рабочую сессию агента на ПК. Для проверки перехода между
  режимами Deck всё равно должен пройти настоящий Desktop → Gaming → Desktop;
  работа с ПК устраняет потерю IDE, а не необходимость этого перехода.
- Devkit Client передаёт игровые сборки через rsync/SSH и открывает
  [CEF Console](https://partner.steamgames.com/doc/steamhardware/loadgames?language=english#client_console)
  с вкладкой `SP` для клиента Steam. Это полезно при анализе BrowserView,
  но Valve описывает здесь **игровые сборки**, не установку Decky-плагина
  или управление службой MDA. Их проверяйте отдельно через собственный
  локальный API, журналы и SSH, не принимая успешную загрузку игры за
  доказательство работы QAM или окна поверх игры.
- Desktop Mode остаётся нужен для KWin Wayland/XWayland-оверлея. Для MDA
  виртуальная машина, Xvfb или вложенный gamescope не доказывают поведение
  Gaming Mode: Valve [не рекомендует VM для проверки производительности GPU](https://partner.steamgames.com/doc/steamhardware/steamdeck/faq?language=english),
  такая среда не считается доказательством поведения QAM/перехода сеансов.

## Окно с видео в Desktop Mode

- Linux-плеер использует закреплённую libmpv из AppImage. На устройстве её
  настоящая версия 0.35.1 отклонила `gpu-context=x11egl` и `x11` с кодом
  -7; X11 backend у неё не было. Старый путь с X11 `wid` оставлял пустое
  окно Qt и создавал отдельное окно видео. Не возвращайте его по результату
  моков или системной libmpv.
- Теперь одним окном владеет Qt: [linux_window.py](../src/mediadl/watch/linux_window.py)
  создаёт `xcb` `QWindow` под XWayland и рисует кадры через libmpv render API.
  [player_host.py](../src/mediadl/watch/player_host.py) подключает render context **до** загрузки файла,
  использует `vo=libmpv`, на Linux убирает `force-window=yes` и отключает
  context **до** уничтожения mpv. Иначе libmpv может сообщить
  `No render context set` или открыть неуправляемое окно. Windows-путь
  плеера сохраняется отдельно. В `LinuxOverlayWindow` ещё есть ветка
  `render=False` для старого `wid`, но активный Linux-плеер создаёт окно
  с `render=True`; не считайте ту ветку рабочим путём по одному её наличию.
- Дочерний процесс при наличии `DISPLAY` выбирает Qt `xcb`, даже если
  основной сеанс Wayland. Без XWayland этот вариант не считается рабочим
  оверлеем: нужен явный отказ, а не новое окно mpv. Native Qt Wayland на
  устройстве рисовал кадр, но не поддержал нужную прозрачность окна.
  Проверка на реальном KWin также показала: native Wayland принимает
  полноэкранный режим и пустую область ввода, но обычному `xdg_toplevel`
  не даёт задать глобальные координаты окна. Поэтому XWayland здесь нужен
  для сохраняемого положения и прозрачности в основном Wayland-сеансе.
  На KWin полноэкранность работает при временной смене `Qt.Tool` на
  `Qt.Window`; после фактического resize область X11-ввода необходимо
  пересчитать, иначе клики вне прежнего размера проходят сквозь видео.
- Show/hide, геометрия, прозрачность и сквозные клики должны применяться к
  **этому же** окну с кадром. В KWin проверялись стабильный id окна,
  `_NET_WM_WINDOW_OPACITY` и X11 Input Shape. Авторазмер использует
  `dwidth/dheight` лишь при исходном положении оверлея; ручное перемещение
  или resize сохраняют выбор человека. Подробные измерения и границы
  проверки — в архиве истории и [отчётах](TASKS_DONE.md).

## Alpha отдельного Steam BrowserView

Gaming-видео не предоставляет регулировку прозрачности; это решение
владельца25.10.2026. Ниже сохранены технические ограничения механизма,
а не план добавления функции. Настольный Qt-оверлей имеет отдельный договор.

Прозрачный background, alpha HTML/WebGL canvas и opacity native слоя —
разные договоры. Результат страницы/alpha0 не доказывает правильное
полупрозрачное смешивание gamescope; нужны собственные multi-color patterns
и непрозрачные references в том же настоящем compositor frame.

WebGL premultipliedAlpha:true предполагаетRGB<=alpha. StraightRGB1/A.5
нарушает этот договор: смешивание undefined, даже если один драйвер выдаёт
ожидаемый снимок. Это запрещает считать такой canvas переносимым исправлением.
См. [WebGLContextAttributes](https://registry.khronos.org/webgl/specs/latest/1.0/).
Глобальный overlay_unmultiplied_alpha не является настройкой отдельного
BrowserView; native XID Steam-parent тоже не принадлежит окну MDA. Наличие
alpha modes в upstream shaders/control-протокола не доказывает их доступность
для view в установленном Steam. Нужен конкретный per-view контракт и проверка
допустимых входов, без изменения чужого оверлея или родительского окна Steam.

В upstream gamescope3.16.23 layer-shell получает isExternalOverlay и
не создаёт независимый дополнительный слой рядом с MangoHud: root external
overlay имеет приоритет перед XDG. См. [классификацию поверхности](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/wlserver.cpp#L1920-L1930)
и [выбор слоя](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/steamcompmgr.cpp#L4095-L4107).
Установленный SteamOS package может содержать patches; тег не доказывает
точное соответствие бинарному файлу на устройстве.

Override/transient поддерживает premultiplied alpha: собственный GPU
framebuffer может задавать opacity без `_NET_WM_WINDOW_OPACITY`. Однако
этот путь хранит один override, использует геометрию игры и назначает ему
keyboard focus. Пустой Input Shape и WM_HINTS.input=false не отменяют
[выбор](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/steamcompmgr.cpp#L4124-L4127)
и [применение keyboard focus](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/steamcompmgr.cpp#L4203-L4207).
Поэтому правильный shader сам по себе не обеспечивает ввод в игру,
независимую геометрию и сосуществование с dropdown. Для отдельного backend
нужен конкретный compositor contract независимых overlay surfaces с этими
свойствами и обработкой лимита k_nMaxLayers=6; наличие приватного swapchain
alpha feedback этого договора не создаёт.

### Обычный DOM и тестовый underlay

`RoomWindowHost` уже живёт как persistent global component Decky. React
portal может использовать `GamepadUIMainWindowInstance.BrowserWindow.document`;
ordinary iframe сохраняет same-origin report/media внутри страницы
BrowserPlayer без второго владельца её сетевого протокола. Это договор
доступа к DOM, а не доказательство прозрачности или разрешения autoplay/CSP.

Установленный Steam sp.js сSHA69208349… показывает native TOP=1 и UNDERLAY=2:
`BrowserContainer` выбирает2 для underlay перед SetVisible. Typed enum
`Bottom=0` в установленном @decky/ui устарел. Такой native underlay допустим
как собственная тестовая подложка; он не является новым production backend.
Контроль TOP A/B должен сначала доказать соответствие CDP/native context
и compositor capture. Затем DOM alpha0 обязана открывать эту отдельную
подложку. Steam Home может закрывать её собственным непрозрачным содержимым;
смешивание над картинкой того же DOM не заменяет проверку над отдельным слоем.
Выходной color management не гарантирует RGBwhite255: используйте обратимые
A/B палитры и references в том же кадре, а не абсолютную исходную яркость.
После изменения native stacking кадр может ещё содержать прежний слой:
готовность подтверждается ограниченным ожиданием положительного pixel-state,
а не одним снимком сразу после ACK. Проверка25.10 над игрой подтвердила
повторное умножение alpha и в обычном main DOM; доступ к portal/iframe
не означает правильное смешивание. Версии, замеры и пределы сохранены в
архиве истории; ссылки на evidence — в TASKS_DONE.

Native uniform opacity отличается от CSS alpha: если source pixels
непрозрачны, compositor scalar не умножает source alpha повторно. Применять
его можно только к доказанно собственному compositor window, никогда к
родительскому окну Steam. Сопоставление XID требует нового относительно
baseline окна, связи с nonce страницы, повторяемой геометрии и исчезновения
при Destroy; child-only или hidden-not-realized не доказывает наличие
отдельного compositor layer. Инвентаризация читает только существующие
атомы; обнаружение XID само по себе не разрешает запись свойств.
В pinned gamescope tracked windows создаются только для непосредственных
детей root: [Create/Map/Reparent](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/steamcompmgr.cpp#L7343-L7426).
`find_win` разрешает descendant в tracked ancestor, и обработчик opacity
читает свойство именно ancestor, а не XID события. Поэтому child XID
BrowserView не даёт отдельную layer opacity, даже если повторяет его
геометрию: [разрешение окна](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/steamcompmgr.cpp#L1317-L1352),
[чтение свойства](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/steamcompmgr.cpp#L5710-L5720).

Простая маркировка отдельного Qt окна `STEAM_OVERLAY=1` не создаёт ещё один
независимый слот. В pinned gamescope3.16.23/f8b33d38… main overlay выбирается
по width>1200 и максимальной opacity, а проигравшее широкое окно тоже может
попасть в единственный notification pointer. Оба overlay paint масштабируют
buffer к output, а не используют native x/y. При одинаковой opacity1
выбор зависит от порядка окон; input routing учитывает выбранный main
overlay. Поэтому этот маршрут не гарантирует совместимость с QAM и Steam
notifications. См. [выбор слоёв](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/steamcompmgr.cpp#L3713-L3758),
[input](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/steamcompmgr.cpp#L4095-L4127)
и [native blend](https://github.com/ValveSoftware/gamescope/blob/f8b33d38c5acc35825c7966b208222770c4a623e/src/shaders/alphamode.h#L14-L35).
Это договор upstream; соответствие установленным SteamOS patches проверяют
отдельно, а не предполагают по номеру пакета.

Scoped запрос существующего плеера:
`root.CompositionStateStore.AddMinimumCompositionStateRequest(1, ownKey)`;
его пара — `RemoveMinimumCompositionStateRequest(1, ownKey)`. Это счётчик,
ключ только диагностический: повтор Add/Remove не idempotent. Cleanup
регистрируется до Add, проверяет только свою уникальную запись и снимает
её ровно один раз. Оба метода могут изменить maps до исключения; после
исключения смотрите фактическое владение, не повторяйте Remove вслепую.
Не присваивайте сохранённые maps или глобальный режим. Наблюдайте
`GetCompositionState()` и реальный ввод: минимум1 не гарантирует видимость
при более сильном запросе или системном override. Exact installed guards,
offsets и pinned primary Decky/portal источники сохранены в
Windows/work/gaming-alpha-evidence/dom-portal-contracts-20261025.json.

## Комната и Gaming Mode

- Decky загружает `main.py` через `exec_module`, не добавляя каталог плагина
  в `sys.path`. Поставочный `bounded_logging.py` загружайте по абсолютному
  пути рядом с `__file__`; импорт из checkout MDA возможен только при
  отсутствии этого файла в исходной рабочей копии. Наличие helper в ZIP
  не доказывает загрузку backend. Проверка готового плагина должна
  импортировать настоящий архив в Python `-I -S` без `mediadl`, без
  добавления каталога плагина в путь и с чужим одноимённым модулем, затем
  пройти `_main`, `status`, `_unload`. Загрузка настоящим Decky и ответ через
  его frontend API считаются проверенными только по результату доступного
  автоматического platform smoke; без стенда это граница покрытия.
- Bridge, backend, frontend и `deck_state.py` используют локальный API4.
  Core и плагин обновляются вместе. `hello` больше не содержит состояние;
  `state` отдаёт ограниченные страницы, общий store обслуживает QAM и окно.
  Временная ошибка API сохраняет последний рабочий снимок; валидный выход
  из комнаты очищает окно. Результаты автопроверки версии ведите в TASKS_DONE/evidence.
  `room.canStartAnyway` приходит из серверного разрешения участника;
  `room.start_anyway` вызывает общий путь WatchController/RoomClient.
  При отказе действия API возвращает ошибку, QAM предлагает повторить;
  отдельного списка готовности или передачи роли хозяина в плагине нет.
- При выходе Plasma к Gaming Mode и при уступке службы окну источник
  посылает `handoff_prepare` и ждёт `handoff_ready`. Затем билет с
  одноразовым `resume_token` хранится в пользовательском
  `$XDG_RUNTIME_DIR/mda/room-handoff.json` (каталог 0700, файл 0600).
  Необязательное `copy_dir` содержит только безопасное имя каталога готовой
  текущей копии ролика. Источник защищает её от очистки при закрытии,
  получатель до уборки осиротевших каталогов переименовывает её под свою
  метку запуска. Неполные загрузки передаются прежним механизмом фрагментов;
  обычный выход не оставляет готовую копию через этот договор.
  Получатель предъявляет билет в `HELLO`; сервер возвращает того же
  участника и снимок комнаты. Старый билет остаётся резервным на случай
  падения нового процесса между `WELCOME` и `ROOM`: после `ROOM` клиент
  атомарно записывает новый пропуск в тот же файл и посылает
  `handoff_complete`, который отзывает старый пропуск. Обновлённый билет
  позволяет вернуться после сбоя нового процесса до предельного срока.
  Билет также привязан к адресу и отпечатку сертификата сохранённого сервера.
  Обычный выход удаляет билет, отменяет подготовленную передачу и шлёт `LEAVE_ROOM`;
  просроченный/неверный билет не вызывает
  автоматический `JOIN_ROOM`. Сервер держит явно передаваемого участника
  максимум 15 минут, чтобы покинутая сессия не занимала комнату навсегда.
  При просьбе открыть Desktop GUI служба с неподтверждённой комнатой
  сохраняет владельца и сразу сообщает о невозможности передачи; повторный
  запуск после восстановления не должен занимать два места.
  Передача участника появилась в протоколе 20; текущую версию задаёт
  `watch/protocol.py`, и номер сервера должен совпадать с номером клиента.
  Установленная на 12.10 версия 19 передачу ещё не содержала.
- `RoomClient.in_room` означает подтверждённый вход и при обрыве может стать
  `false`. Код комнаты и отложенный `CREATE`/`JOIN` могут при этом остаться
  для восстановления. Поэтому запрет нового создания/входа опирается на
  `room_reserved`, а не только на `in_room`: см.
  [room_client.py](../src/mediadl/watch/room_client.py),
  [bridge.py](../src/mediadl/ui/bridge.py) и
  [index.tsx](../linux/decky/src/index.tsx). Локальный API отдаёт
  `room.reserved`; QAM учитывает и `room.code` для старой службы. Отмена
  ожидания и явный отказ сервера снимают резерв по своему сценарию.
- Видео Gaming Mode выводит Steam BrowserView через
  `CreateBrowserView` в [roomWindow.tsx](../linux/decky/src/roomWindow.tsx);
  служба не рисует libmpv-оверлей. Этот механизм похож на пример
  `decky-pip`, но совпадение
  API не доказывает работу окна поверх игры: нужны проверки настоящего
  Gaming Mode, QAM, локального API, звука, паузы и возврата в Desktop.
  Каждый BrowserSession владеет своим URL: при его смене старое окно
  уничтожается, и эффекты прежнего render не загружают/показывают новый
  документ через него. Порядок effects проверяет настоящий React renderer,
  а не mock, исполняющий callback сразу при вызове useEffect.
  Для адресного запуска `test_decky_browser_view_lifecycle.py` через
  `scripts/test.ps1` задайте `MDA_REACT_TEST_INSTALL=1`: закреплённые
  React/react-test-renderer19.1.1 устанавливаются без install scripts
  только в TEMP runner и удаляются вместе с npm cache. Альтернатива —
  `MDA_REACT_TEST_ROOT` на подготовленный node_modules. Пропуск при
  отсутствии Node/TypeScript/renderer не доказывает корректность lifecycle.
- При проблеме перехода режимов сопоставляйте **один и тот же переход по
  времени** в журналах приложения, плеера, службы и Decky, затем снимайте
  QAM/API до и после шага. Несинхронные журналы не устанавливают причину
  потери комнаты, звука или самозапуска. Обезличивайте материалы: там могут
  быть адреса сервера, коды комнаты и другие личные данные. Путь к журналам
  приложения задаёт [paths.logs_dir()](../src/mediadl/utils/paths.py)
  (`$XDG_DATA_HOME/MDA/logs` либо `~/.local/share/MDA/logs`); журнал Decky
  находится отдельно от него.

## Версии и обновления

- Инструмент чтения локального API должен совпадать с **установленным**
  core/plugin. Main использует API4, maintenance1.31.1 — API3; для её
  диагностики берите `scripts/deck_state.py` из `release/1.31.1`, а не
  запускайте API4 helper поверх старой службы. Не меняйте номер в запросе
  наугад и не запускайте вторую службу ради диагностики.
- Не смешивайте три номера: версию/сборку ядра MDA, Linux-версию/сборку
  AppImage (`linux/version.properties`) и версию установленного плагина
  Decky. Проверяйте **запущенный** AppImage, его встроенную версию,
  установленный плагин и подписанную опись выпуска. Предложение может
  показывать MDA для AppImage, MDA для плагина, Decky Loader или заметка
  выпуска; сначала установите источник по тексту экрана и времени.
- На проверке 11.10.2026 запущенный AppImage имел MDA 1.26.0 (сборка 119),
  Linux 0.4.0.7; установленный плагин и опись выпуска также были 0.4.0.7.
  Это историческая точка, не обещание о текущей установке. Сравнение Linux
  выпуска находится в [app_update.py](../src/mediadl/services/app_update.py),
  плагина — в [decky_install.py](../src/mediadl/services/decky_install.py).

Установка плагина через внешний Decky WebSocket подтверждает файлы/backend,
но не замену уже загруженного frontend: Decky3.3.0 имеет один WS-клиент,
и событие import_plugin может не дойти до прежнего Steam UI. После обновления
плагина перезапустите Steam и проверьте фактически загруженный bundle.
MDA сохраняет это напоминание в диалоге результата до «Понятно» и в
настройках. Автоматический перезапуск Steam не выполняется.
На проверке23.10 штатный `utilities/restart_webhelper` применил новый JS;
MDA core и комната сохранились. Номер package.json сам по себе не доказывает
активацию frontend. Исторический результат устройства сохранён в TASKS_DONE/evidence.

## Границы проверок с Windows

- Windows-прогон и `scripts/test_linux.ps1` в Docker проверяют код и
  контейнерную совместимость, но не KWin, XWayland, gamescope, Steam API,
  PipeWire или жесты Deck. Xvfb подтверждает только X11-механику. На
  проверенном Deck PowerShell не был установлен, поэтому `scripts/test.ps1`
  с его Windows `.venv` там не запускался: отдельные Ruff, mypy,
  `scripts/check_conventions.py`, `scripts/index_code.py --check` и pytest
  полезны, но не заменяют полный Windows-прогон. На проверке 11.10 исходная
  `.venv` с PySide6 6.9.3 и установленный AppImage были разными окружениями;
  тест исходников не подтверждает поведение уже установленного файла.
- Для графической проверки на Deck используйте настоящую комплектную
  libmpv, сеанс KWin Wayland с Qt `xcb` и наблюдайте окно **с кадром**.
  Синтетический `QT_QPA_PLATFORM=offscreen` полезен для контракта, но не
  заменяет этот прогон. Qt-тесты с разными типами приложения (`QCore` и
  `QGui`) запускайте в отдельных процессах, если общий pytest падает
  из-за несовместимого Qt application instance.
- Основной тестовый ролик плеера и комнаты —
  [`tests/media/mda_room_sample.mp4`](../tests/media/mda_room_sample.mp4):
  480×360, 30 кадров/с, H.264/AAC, 219,15 с, 4,17 МБ. Он отслеживается
  Git и доступен в чистом клоне Windows и Deck; используйте его для ручных
  проверок загрузки, комнаты, паузы, геометрии окна и перехода режимов.
  Исходный ролик в `Vidio test/` остаётся локальным и исключён из Git.
  Автоматические проверки могут использовать сжатый файл, если им не
  требуется специальный формат или управляемое содержимое кадров.
- Перед любыми host pytest на Deck задавайте отдельные временные
  `XDG_RUNTIME_DIR` и `XDG_DATA_HOME`, а также изолируйте `HOME`, если
  сценарий читает установленные браузеры или пользовательские настройки.
  Фикстура локального API может создавать и закрывать Unix-сокет; без
  изоляции она способна разорвать связь Decky с работающей службой. Не
  запускайте полный набор проверок поверх реального пользовательского
  профиля MDA.
- Для тестов Linux-установщика задавайте временный `MDA_INSTALL_ROOT` и
  `HOME`; проверяйте также, что подменены `kdialog` и `systemctl`, если
  сценарий утверждает их вызовы. `--yes` означает неинтерактивную установку:
  результат печатается в терминал, графический диалог не открывается.
  Деинсталлятор в изолированном корне не владеет пользовательской
  `mda.service` и не должен вызывать для неё `stop`, `disable` или
  `daemon-reload`. Это особенно важно при host pytest на настоящем Deck.
- При проверке с Windows сохраняйте результаты в соответствующих реестрах.
  Новые дефекты и автоматизацию сразу пишите в `TASKS_OPEN.md`; результаты
  автопроверки — в `TASKS_DONE.md` и evidence с датой, версией и окружением.
  Не добавляйте ручные gates. Разрешения на сборку, публикацию, обновление VPS и отправку
  исходников в remote определяются только разделом «Границы действий»
  в `CLAUDE.md`.
