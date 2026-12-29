"""Пользовательские гарантии установщика и обновления."""

from __future__ import annotations

from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[2] / "packaging" / "installer.iss"


def source() -> str:
    return INSTALLER.read_text(encoding="utf-8")


def test_shortcut_is_opt_in_task_for_start_menu_not_desktop():
    text = source()

    assert 'Name: "startmenuicon"; Description: "Создать ярлык в меню «Пуск»"' in text
    assert 'Name: "{autoprograms}\\{#AppName}"' in text
    start_menu_entries = [
        line for line in text.splitlines() if line.startswith('Name: "{autoprograms}')
    ]
    assert start_menu_entries
    assert all("Tasks: startmenuicon" in line for line in start_menu_entries)
    assert "{autodesktop}" not in text
    assert "desktopicon" not in text.lower()


def test_uninstall_removes_autostart_entry():
    """Ключевое требование: после удаления Windows не пытается нас запускать.

    Запись автозапуска создаёт само приложение, и она указывает на файл,
    который деинсталлятор удалил. Оставленная, она даёт ошибку запуска при
    каждом входе в систему и висит в «Автозагрузке» до ручной чистки.
    """
    text = source()
    uninstall = text[text.index("procedure CurUninstallStepChanged") :]

    assert "RegDeleteValue(HKCU, 'Software\\Microsoft\\Windows\\CurrentVersion\\Run'" in uninstall
    # Снимается до проверки каталогов с данными: у пользователя, который
    # решил данные оставить, автозапуск всё равно обязан уйти.
    assert uninstall.index("RegDeleteValue") < uninstall.index("AnyDataDirExists()")


def test_uninstall_also_removes_the_interrupted_update_backup():
    """Копия данных от прерванного обновления не должна пережить удаление."""
    text = source()
    uninstall = text[text.index("procedure CurUninstallStepChanged") :]

    assert "'.update-backup'" in uninstall
    assert "DelTree(DataDirPath(Index) + '.update-backup'" in uninstall


def test_uninstall_always_removes_downloaded_components():
    """Ключевое требование: скачанные компоненты не переживают удаление.

    yt-dlp приложение обновляет себе само и кладёт в каталог данных — но
    это программный код, а не история с настройками. Останься он там,
    человек после удаления программы имел бы в профиле семнадцать
    мегабайт .exe, о которых не знает и которые ничем не запускаются.

    Удаляется всегда, а не по кнопке «удалить всё»: данные пользователя
    мы намеренно оставляем, и чужой .exe их видом не является.
    """
    text = source()
    uninstall = text[text.index("procedure CurUninstallStepChanged") :]
    # Строка сырая: иначе Python превращает \b в символ забоя,
    # и проверка ищет то, чего в файле нет. Найдя же — подтверждает порчу:
    # ровно так испорченная уборка и прошла проверку в первый раз.
    removal = uninstall.index(r"DelTree(DataDirPath(Index) + '\bin'")
    question = uninstall.index("KeepDataRequested()")

    assert removal < question, "компоненты убираются только вместе с данными"


def test_shipped_components_are_removed_with_the_application():
    """Ключевое требование: FFmpeg, Deno и yt-dlp уходят вместе с программой.

    Они лежат в ``{app}/_internal`` и ставятся как обычные файлы — Inno
    удаляет установленное сам. Флаг `uninsneveruninstall` это отменяет, и
    поставь его кто-нибудь ради «не трогать компоненты», в профиле
    осталось бы четыреста мегабайт после удаления.

    Каталог `_internal` вдобавок сносится целиком: в нём появляются файлы,
    которых установщик не клал, — кэш и распакованное на ходу.
    """
    text = source()

    assert "uninsneveruninstall" not in text, "компонент объявлен неудаляемым"
    assert r'Type: filesandordirs; Name: "{app}\_internal"' in text


def test_the_uninstaller_does_not_paint_a_window_it_does_not_own():
    """Ключевое требование: чужое окно не красим наполовину.

    Полосу хода, кнопки и заголовок в окне деинсталлятора рисует Windows:
    полоса зелёная, кнопки светлые, шапка в цвете системы. Нашей тёмной
    шапки поверх этого хватало ровно на то, чтобы окно перестало быть
    похожим и на приложение, и на систему.

    Поэтому разговор об удалении идёт в приложении — своим окном и в своём
    оформлении, — а деинсталлятор работает молча.
    """
    text = source()

    assert "InitializeUninstallProgressForm" not in text, "чужое окно опять красим"
    assert "#define Theme" not in text, "цвета набора остались второй копией"


def test_the_uninstaller_waits_for_the_application_to_let_go():
    """Ключевое требование: удаление начинается после выхода приложения.

    Кнопка в настройках запускает деинсталлятор и только потом закрывает
    приложение. Начав сразу, тот не смог бы убрать exe и десятки DLL,
    которые программа ещё держит, и заканчивал бы словами «часть элементов
    не удалось удалить» — а в каталоге оставалась бы половина программы.

    Ждём по факту: приложение передаёт номер процесса, Windows сообщает,
    что тот кончился. Срок в ожидании — только предел на зависший процесс.
    """
    text = source()
    waiting = (Path(__file__).resolve().parents[2] / "packaging"
               / "uninstall_wait.iss").read_text(encoding="utf-8")

    assert '#include "uninstall_wait.iss"' in text
    assert "function InitializeUninstall(): Boolean" in waiting
    assert "'/AFTERPID='" in waiting
    assert "WaitForSingleObject@kernel32.dll" in waiting
    assert "OpenProcess@kernel32.dll" in waiting


def test_update_runs_old_uninstaller_inside_setup_without_dialogs():
    text = source()

    assert "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /KEEPDATA" in text
    assert "SW_HIDE, ewWaitUntilTerminated" in text


def test_normal_uninstall_keeps_user_data_by_default():
    text = source()

    # Явное удаление данных остаётся доступным, но опасная кнопка не является
    # выбранной по умолчанию. Обновление дополнительно передаёт /KEEPDATA.
    assert "MB_YESNO or MB_DEFBUTTON2" in text
    assert "if KeepDataRequested() then" in text
    assert "Purge := False" in text


def test_interrupted_update_restores_the_only_user_data_copy_before_install():
    text = source()

    recovery = text.index("function RecoverInterruptedUserData(): Boolean;")
    initializer = text.index("function InitializeSetup(): Boolean;")
    initializer_body = text[initializer:]

    assert "if not DirExists(DataBackupDir[Index]) then" in text[recovery:initializer]
    assert "if DirExists(PreservedDataDir[Index]) then" in text[recovery:initializer]
    assert (
        "if not RenameFile(DataBackupDir[Index], PreservedDataDir[Index]) then"
        in text[recovery:initializer]
    )
    assert "Result := RecoverInterruptedUserData();" in initializer_body
    assert initializer_body.index("Result := RecoverInterruptedUserData();") < (
        initializer_body.index("Previous := InstalledVersion();")
    )


def test_interrupted_update_never_overwrites_or_deletes_conflicting_data():
    text = source()
    recovery = text[
        text.index("function RecoverInterruptedUserData(): Boolean;") : text.index(
            "function RestoreUserData(): Boolean;"
        )
    ]

    assert "ShowDataConflict(Index);" in recovery
    assert "оба каталога оставлены без изменений" in text
    assert "удалите оставшийся каталог" not in text.lower()
    assert "DelTree(DataBackupDir" not in text


def test_reinstalling_into_our_own_folder_asks_nothing():
    """Папка установки наша — вопрос про неё ничего не решает.

    Человек удалил приложение и ставит заново, а установщик спрашивал:
    «папка уже существует, всё равно установить?» Ответить «нет» некуда,
    а сам вопрос читался как признак того, что удаление не удалось.
    """
    text = source()

    assert "DirExistsWarning=no" in text


def test_a_running_application_is_noticed_by_the_installer():
    """Ключевое требование: занятые файлы — понятный отказ, а не половина.

    Пока приложение работает, оно держит exe и десятки DLL. Установщик и
    деинсталлятор обязаны знать об этом до начала работы — по мьютексу с
    тем же именем, которое объявляет приложение.
    """
    from mediadl.app import single_instance

    text = source()

    assert f"AppMutex={single_instance.INSTALLER_MUTEX}" in text


def test_the_switches_are_the_ones_the_application_sends():
    """Ключевое требование: ключи в .iss — те же строки, что шлёт приложение.

    Проверка искала в установщике литералы; переименование на стороне
    Python прошло бы её и сломало удаление.
    """
    from mediadl.services import installer

    text = source()
    waiting = (Path(__file__).resolve().parents[2] / "packaging"
               / "uninstall_wait.iss").read_text(encoding="utf-8")

    assert installer.KEEP_DATA in text
    assert installer.PURGE_DATA in text
    assert installer.SILENTLY in text
    assert f"'{installer.AFTER_PROCESS}'" in waiting


def test_the_update_waits_for_the_application_and_starts_it_again():
    """Ключевое требование: обновление из приложения не спотыкается о свои же файлы.

    Приложение запускает установщик новой версии и закрывается, но
    несколько мгновений ещё держит exe и DLL: снимать прежнюю версию раньше
    нельзя, иначе в каталоге останется половина программы. А после тихой
    установки запустить приложение больше некому: обычная строка
    «Запустить» в тихом режиме пропускается (`skipifsilent`), и человек
    остался бы без программы, нажав «Обновить».
    """
    from mediadl.services import installer

    text = source()
    setup = text[text.index("function InitializeSetup(): Boolean;"):]
    setup = setup[:setup.index("\nend;")]

    assert "WaitForApplication();" in setup, "установщик не ждёт выхода приложения"
    assert f"'{installer.RESTART_AFTER}'" in text
    restart = [line for line in text.splitlines() if "Check: RestartRequested" in line]
    assert restart, "после тихой установки приложение никто не запустит"
    assert "skipifsilent" not in restart[0]
    for switch in (installer.SILENTLY, installer.NO_QUESTIONS, installer.NO_REBOOT):
        assert switch in text


def test_an_update_does_not_hide_data_from_an_uninstaller_that_keeps_it():
    """Ключевое требование: обновление не срывается из-за открытой папки журналов.

    На время снятия прежней версии установщик прятал каталог данных —
    переименовывал его. Переименование отказывает, пока внутри открыт хоть
    один файл или стоит чья-то текущая папка: человек открыл в Проводнике
    папку журналов, чтобы их переслать, — и 1.21.0.111 не ставилась вовсе,
    со словами «закройте MDA», хотя MDA не работал.

    Прятать нужно только от деинсталлятора, не знающего /KEEPDATA, — такие
    были до сборки 27. Знающий оставляет данные сам.
    """
    text = source()
    remove = text[text.index("function RemovePreviousVersion(): Boolean;"):]
    remove = remove[:remove.index("\nend;")]

    assert "FirstKeepDataBuild = 27" in text
    assert "if not UninstallerKeepsData() then" in remove, "данные прячутся и от нового деинсталлятора"
    assert remove.index("UninstallerKeepsData()") < remove.index("PreserveUserData()")
    assert "KEEPDATA" in remove, "новому деинсталлятору не сказано оставить данные"
