; Установщик MDA для Windows 10 и 11.
;
; Собирается скриптом scripts\build.ps1 — вручную запускать не нужно.
; Значения версии и путей приходят из командной строки ISCC.
;
; Установка идёт в профиль пользователя и не требует прав администратора:
; приложение раздаётся одним файлом, и запрос UAC на чужой машине только
; отпугивает. Обновление снимает предыдущую версию перед установкой новой.

#ifndef AppVersion
  #define AppVersion "1.0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\Windows\work\dist\MDA"
#endif
#ifndef OutputDir
  #define OutputDir ".."
#endif

#define AppName "MDA"
#define AppExeName "MDA.exe"
#define AppPublisher "MDA"

; Каталог данных пользователя. Приложение раньше называлось Media Downloader,
; и у обновляющихся история с настройками лежит в каталоге прежнего имени.
#define DataDir "MDA"
#define LegacyDataDir "MediaDownloader"

[Setup]
; Идентификатор менять нельзя: по нему находится ранее установленная версия.
AppId={{8F3C2A16-6B4E-4E5A-9C21-7D0A5E9B4F32}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion={#AppVersion}

DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=no
AllowNoIcons=yes


; Папка установки — наша, и вопрос «она уже существует, всё равно ставить?»
; ничего не решает: человек ставит заново после удаления или поверх
; сломанной установки, и папка там ожидаема. Предыдущая версия снимается
; перед копированием, так что чужого в ней не бывает.
DirExistsWarning=no

; Пока приложение работает, оно держит свой exe и десятки DLL. Установщик
; и деинсталлятор проверяют этот мьютекс и просят закрыть программу — иначе
; удаление кончалось бы словами «часть элементов не удалось удалить», а
; следующая установка спрашивала бы про уже существующую папку.
;
; Имя совпадает с `INSTALLER_MUTEX` в src/mediadl/app/single_instance.py.
; Сам себя деинсталлятор так не остановит: приложение снимает заявление
; перед тем, как его запустить.
AppMutex=MDA-app-is-running

; Права администратора не запрашиваются: установка в профиль пользователя.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog

OutputDir={#OutputDir}
OutputBaseFilename=MDA-Setup-{#AppVersion}
SetupIconFile=..\src\mediadl\resources\icons\app.ico
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}

; Максимальное сжатие: компоненты весят около 383 МБ, и большая их часть
; сжимается хорошо.
Compression=lzma2/max
SolidCompression=yes
LZMANumBlockThreads=4

; Windows 10 версии 1809 и новее — как заявлено в требованиях приложения.
MinVersion=10.0.17763
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

WizardStyle=modern
ShowLanguageDialog=no

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
; Ярлык в меню «Пуск» предлагается явно и включён по умолчанию.
; Рабочий стол установщик не трогает.
Name: "startmenuicon"; Description: "Создать ярлык в меню «Пуск»"; GroupDescription: "Ярлыки:"

[Files]
; Каталог приложения целиком: исполняемый файл, Qt, FFmpeg, проигрыватель и Deno.
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: startmenuicon

; Удаление должно быть на виду. Через «Параметры → Приложения» его найдут
; не все, а сам unins000.exe в папке выглядит как служебный файл.
Name: "{autoprograms}\Удалить {#AppName}"; Filename: "{uninstallexe}"; IconFilename: "{app}\{#AppExeName}"; Tasks: startmenuicon
Name: "{app}\Удалить {#AppName}"; Filename: "{uninstallexe}"; IconFilename: "{app}\{#AppExeName}"

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Запустить {#AppName}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\{#AppExeName}"; Flags: nowait; Check: RestartRequested

[UninstallDelete]
; Каталог `_internal` создаётся установщиком целиком, поэтому удаляется тоже
; целиком. Данные пользователя (история, настройки, скачанные файлы) лежат
; в другом месте и не трогаются.
Type: filesandordirs; Name: "{app}\_internal"

[Code]
{ ------------------------------------------------------------------
  Обновление: снять предыдущую версию перед установкой новой.

  Inno Setup умеет ставить поверх, но тогда файлы, исчезнувшие в новой
  версии, остаются на диске навсегда. Полное снятие гарантирует, что после
  обновления в каталоге лежит ровно то, что входит в новую версию.
  ------------------------------------------------------------------ }

{ Путь к записи об установке.

  GUID записан здесь буквально и обязан совпадать с AppId в разделе [Setup].
  Брать его директивой препроцессора SetupSetting нельзя: значение приходит
  вместе с экранирующей фигурной скобкой, путь получается с удвоенной
  скобкой, запись не находится — и обновление молча ставится поверх,
  оставляя файлы предыдущей версии. }
function UninstallRegistryKey(): String;
begin
  Result := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' +
            '{8F3C2A16-6B4E-4E5A-9C21-7D0A5E9B4F32}_is1';
end;

function GetUninstallCommand(): String;
var
  Command: String;
begin
  Command := '';

  if not RegQueryStringValue(HKCU, UninstallRegistryKey(), 'UninstallString', Command) then
    if not RegQueryStringValue(HKLM, UninstallRegistryKey(), 'UninstallString', Command) then
      RegQueryStringValue(HKLM32, UninstallRegistryKey(), 'UninstallString', Command);

  Result := RemoveQuotes(Command);
end;

function InstalledVersion(): String;
var
  Version: String;
begin
  Version := '';

  if not RegQueryStringValue(HKCU, UninstallRegistryKey(), 'DisplayVersion', Version) then
    if not RegQueryStringValue(HKLM, UninstallRegistryKey(), 'DisplayVersion', Version) then
      RegQueryStringValue(HKLM32, UninstallRegistryKey(), 'DisplayVersion', Version);

  Result := Version;
end;

{ Каталогов данных два: текущего имени и прежнего. Приложение называлось
  Media Downloader, и у обновляющихся история, настройки и cookies лежат
  в каталоге старого имени — приложение заберёт их при первом запуске, но
  до этого момента их нужно уберечь наравне со своим. }
const
  DataDirCount = 2;

var
  PreservedDataDir: array[0..1] of String;
  DataBackupDir: array[0..1] of String;
  DataMoved: array[0..1] of Boolean;

function DataDirPath(Index: Integer): String;
begin
  if Index = 0 then
    Result := ExpandConstant('{localappdata}') + '\{#DataDir}'
  else
    Result := ExpandConstant('{localappdata}') + '\{#LegacyDataDir}';
end;

procedure InitializeDataPaths();
var
  Index: Integer;
begin
  for Index := 0 to DataDirCount - 1 do
  begin
    PreservedDataDir[Index] := DataDirPath(Index);
    DataBackupDir[Index] := PreservedDataDir[Index] + '.update-backup';
    DataMoved[Index] := False;
  end;
end;

{ Первая сборка, чей деинсталлятор понимает /KEEPDATA (1.0.0, сборка 27):
  такой оставляет данные сам, и прятать их на время снятия незачем.

  Прятанье — переименование каталога данных — отказывает, пока внутри открыт
  хоть один файл или стоит чья-то текущая папка: хватало окна Проводника в
  папке журналов. Обновление останавливалось словами «закройте MDA», хотя
  MDA не работал, и человек не мог поставить новую версию вовсе. }
const
  FirstKeepDataBuild = 27;

function InstalledBuild(): Integer;
var
  Version: String;
begin
  { Номер сборки — последнее число версии: 1.21.0.110 → 110. }
  Version := InstalledVersion();
  while Pos('.', Version) > 0 do
    Delete(Version, 1, Pos('.', Version));
  Result := StrToIntDef(Version, 0);
end;

function UninstallerKeepsData(): Boolean;
begin
  Result := InstalledBuild() >= FirstKeepDataBuild;
end;

procedure ShowDataConflict(Index: Integer);
begin
  MsgBox('Обнаружены два каталога с пользовательскими данными:' + #13#10 +
         PreservedDataDir[Index] + #13#10 +
         DataBackupDir[Index] + #13#10 + #13#10 +
         'Установка остановлена, оба каталога оставлены без изменений.' + #13#10 +
         'Закройте приложение и сохраните оба каталога перед ручным объединением данных.',
         mbError, MB_OK);
end;

{ Если предыдущую переустановку прервали после временного переименования,
  каталог .update-backup остаётся единственной копией данных. На следующем
  запуске возвращаем его тем же RenameFile: операция происходит в пределах
  одного тома, ничего не копирует и не перезаписывает. Если приложение успело
  создать новый каталог, не угадываем, какая копия новее: оставляем обе и
  останавливаем установку. }
function RecoverInterruptedUserData(): Boolean;
var
  Index: Integer;
begin
  Result := True;
  InitializeDataPaths();

  for Index := 0 to DataDirCount - 1 do
  begin
    if not DirExists(DataBackupDir[Index]) then
      Continue;

    if DirExists(PreservedDataDir[Index]) then
    begin
      ShowDataConflict(Index);
      Result := False;
      Exit;
    end;

    if not RenameFile(DataBackupDir[Index], PreservedDataDir[Index]) then
    begin
      MsgBox('Не удалось восстановить пользовательские данные после прерванного обновления.' + #13#10 +
             'Данные оставлены без изменений здесь:' + #13#10 +
             DataBackupDir[Index] + #13#10 + #13#10 +
             'Закройте приложение и запустите установку снова.',
             mbError, MB_OK);
      Result := False;
      Exit;
    end;
  end;
end;

function RestoreUserData(): Boolean;
var
  Index: Integer;
begin
  Result := True;

  for Index := 0 to DataDirCount - 1 do
  begin
    if not DataMoved[Index] then
      Continue;

    if DirExists(PreservedDataDir[Index]) then
    begin
      MsgBox('Не удалось вернуть пользовательские данные: целевой каталог уже существует.' + #13#10 +
             'Сохранённые данные находятся здесь:' + #13#10 + DataBackupDir[Index],
             mbError, MB_OK);
      Result := False;
      Continue;
    end;

    if not RenameFile(DataBackupDir[Index], PreservedDataDir[Index]) then
    begin
      MsgBox('Не удалось вернуть настройки и историю автоматически.' + #13#10 +
             'Сохранённые данные находятся здесь:' + #13#10 + DataBackupDir[Index],
             mbError, MB_OK);
      Result := False;
      Continue;
    end;

    DataMoved[Index] := False;
  end;
end;

function PreserveUserData(): Boolean;
var
  Index: Integer;
begin
  Result := True;

  { Защита не только для обычного пути через InitializeSetup, но и от
    повторного входа в подготовку установки. }
  if not RecoverInterruptedUserData() then
  begin
    Result := False;
    Exit;
  end;

  for Index := 0 to DataDirCount - 1 do
    DataMoved[Index] := False;

  for Index := 0 to DataDirCount - 1 do
  begin
    if not DirExists(PreservedDataDir[Index]) then
      Continue;

    { Сборка, установленная у пользователя, может ещё не знать /KEEPDATA.
      На время её запуска убираем данные из ожидаемого места: старый
      деинсталлятор не покажет вопрос и физически не сможет их удалить. }
    if DirExists(DataBackupDir[Index]) then
    begin
      RestoreUserData();
      ShowDataConflict(Index);
      Result := False;
      Exit;
    end;

    if not RenameFile(PreservedDataDir[Index], DataBackupDir[Index]) then
    begin
      RestoreUserData();
      MsgBox('Не удалось временно убрать в сторону настройки и историю:' + #13#10 +
             PreservedDataDir[Index] + #13#10 + #13#10 +
             'Папку держит другая программа — {#AppName}, окно Проводника ' +
             'или редактор с открытым журналом. Закройте их и запустите ' +
             'установку снова.',
             mbError, MB_OK);
      Result := False;
      Exit;
    end;

    DataMoved[Index] := True;
  end;
end;

function RemovePreviousVersion(): Boolean;
var
  Command: String;
  ResultCode: Integer;
  Waited: Integer;
begin
  Result := True;
  Command := GetUninstallCommand();

  if Command = '' then
    Exit;

  { Старый деинсталлятор, не знающий /KEEPDATA, спросил бы про данные или
    удалил их — от него данные прячем. Знающему прятать незачем. }
  if not UninstallerKeepsData() then
    if not PreserveUserData() then
    begin
      Result := False;
      Exit;
    end;

  { /VERYSILENT — без окон, /SUPPRESSMSGBOXES — без системных вопросов,
    /KEEPDATA — нашему деинсталлятору не спрашивать про пользовательские
    данные и обязательно оставить их при обновлении. }
  if not Exec(Command, '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /KEEPDATA',
              '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    RestoreUserData();
    MsgBox('Не удалось снять предыдущую версию.' + #13#10 +
           'Удалите её через «Параметры → Приложения» и запустите установку снова.',
           mbError, MB_OK);
    Result := False;
    Exit;
  end;

  { Ждать завершения запущенного процесса недостаточно: деинсталлятор Inno
    копирует себя во временный каталог, запускает копию и сразу отдаёт
    управление. Признак настоящего завершения — исчезнувшая запись в реестре.
    Без этого ожидания файлы старой версии оставались на диске. }
  Waited := 0;
  while (InstalledVersion() <> '') and (Waited < 120) do
  begin
    Sleep(500);
    Waited := Waited + 1;
  end;

  if InstalledVersion() <> '' then
  begin
    RestoreUserData();
    MsgBox('Предыдущая версия не снялась за отведённое время.' + #13#10 +
           'Удалите её через «Параметры → Приложения» и запустите установку снова.',
           mbError, MB_OK);
    Result := False;
    Exit;
  end;

  { Файлы освобождаются чуть позже записи в реестре. }
  Sleep(1000);
  if not RestoreUserData() then
    Result := False;
end;

#include "uninstall_wait.iss"

{ Обновление из самого приложения: оно ставит новую версию молча и
  закрывается, а запустить его снова больше некому. Обычная тихая
  установка из скрипта приложение не запускает. }
function RestartRequested(): Boolean;
var
  Index: Integer;
begin
  Result := False;
  for Index := 1 to ParamCount do
    if CompareText(ParamStr(Index), '/RESTARTAPP') = 0 then
    begin
      Result := True;
      Exit;
    end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Previous: String;
begin
  Result := '';
  Previous := InstalledVersion();

  if Previous <> '' then
  begin
    WizardForm.PreparingLabel.Caption :=
      'Удаление установленной версии ' + Previous + '...';

    if not RemovePreviousVersion() then
      Result := 'Установка прервана: предыдущая версия осталась на месте.';
  end;
end;

function InitializeSetup(): Boolean;
var
  Previous: String;
begin
  { Приложение, запустившее своё обновление, ещё несколько мгновений
    держит exe и DLL: снимать прежнюю версию до его выхода нельзя. }
  Result := WaitForApplication();
  if not Result then
    Exit;

  Result := RecoverInterruptedUserData();
  if not Result then
    Exit;

  Previous := InstalledVersion();

  if Previous <> '' then
  begin
    if Previous = '{#AppVersion}' then
      Result := MsgBox('Версия {#AppVersion} уже установлена.' + #13#10 +
                       'Установить её заново?', mbConfirmation, MB_YESNO) = IDYES;
  end;
end;


{ ------------------------------------------------------------------
  Удаление: предложить убрать и данные пользователя.

  По умолчанию данные остаются. Это важно не только из вежливости:
  обновление снимает предыдущую версию тихо, и ответ по умолчанию тогда
  «нет» — иначе каждое обновление стирало бы настройки и историю.

  Скачанные файлы не трогаются никогда: они лежат в папке загрузок
  пользователя, а не в данных приложения.
  ------------------------------------------------------------------ }

function PurgeRequested(): Boolean;
var
  Index: Integer;
begin
  { Ключ /PURGEDATA удаляет данные без вопроса. Нужен для тихого
    снятия из скрипта и делает поведение проверяемым. }
  Result := False;
  for Index := 1 to ParamCount do
    if CompareText(ParamStr(Index), '/PURGEDATA') = 0 then
    begin
      Result := True;
      Exit;
    end;
end;

function KeepDataRequested(): Boolean;
var
  Index: Integer;
begin
  { При обновлении этот ключ передаётся старому деинсталлятору. Он важнее
    любых вопросов: настройки, история и журналы должны пережить обновление. }
  Result := False;
  for Index := 1 to ParamCount do
    if CompareText(ParamStr(Index), '/KEEPDATA') = 0 then
    begin
      Result := True;
      Exit;
    end;
end;

function AnyDataDirExists(): Boolean;
var
  Index: Integer;
begin
  Result := False;
  for Index := 0 to DataDirCount - 1 do
    if DirExists(DataDirPath(Index)) then
      Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Index: Integer;
  Purge: Boolean;
begin
  if CurUninstallStep <> usPostUninstall then
    Exit;

  { Автозапуск снимается всегда, даже когда данные пользователь оставляет.
    Запись указывает на удалённый файл, и Windows при каждом входе в
    систему показывала бы ошибку запуска несуществующей программы.
    Заодно убирается запись прежнего имени приложения. }
  RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#AppName}');
  RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'MediaDownloader');

  { Обновлённые компоненты — не данные пользователя, а программный код,
    который приложение скачало себе само. Их убираем всегда, даже когда
    настройки и историю человек оставляет: иначе после удаления программы
    в его профиле остаётся семнадцатимегабайтный yt-dlp.exe, о котором он
    не знает и который ничем больше не запускается. }
  for Index := 0 to DataDirCount - 1 do
  begin
    if DirExists(DataDirPath(Index) + '\bin') then
      DelTree(DataDirPath(Index) + '\bin', True, True, True);

    { Кэш скомпилированной разметки и графики Qt. Тоже не данные человека:
      он собирается сам при первом запуске и без программы бесполезен. }
    if DirExists(DataDirPath(Index) + '\{#DataDir}') then
      DelTree(DataDirPath(Index) + '\{#DataDir}', True, True, True);
  end;

  { Каталог прежнего имени спрашивается наравне с текущим: пользователь мог
    обновиться и ни разу не запустить приложение — тогда перенос данных ещё
    не случился, и они по-прежнему лежат под старым именем. }
  if not AnyDataDirExists() then
    Exit;

  if KeepDataRequested() then
    Purge := False
  else if PurgeRequested() then
    Purge := True
  else
    Purge := MsgBox('Удалить также настройки, историю загрузок и журналы?' + #13#10 + #13#10 +
                    'Скачанные видео и музыка останутся на месте — они лежат' + #13#10 +
                    'в папке загрузок, а не в данных программы.',
                    mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;

  if not Purge then
    Exit;

  for Index := 0 to DataDirCount - 1 do
  begin
    if DirExists(DataDirPath(Index)) then
      DelTree(DataDirPath(Index), True, True, True);

    { Копия данных от прерванного обновления. Её не подбирает никто:
      приложение о ней не знает, а установщик возвращает её только на
      следующей установке, которой может уже не быть. В ней лежат и
      cookies, поэтому оставлять её после «удалить всё» нельзя. }
    if DirExists(DataDirPath(Index) + '.update-backup') then
      DelTree(DataDirPath(Index) + '.update-backup', True, True, True);
  end;
end;
