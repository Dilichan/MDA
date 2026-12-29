{ Ожидание, пока приложение отпустит свои файлы.

  Отдельным файлом, потому что этот кусок проверяется живьём: собрать
  настоящий установщик ради него нельзя — он тянет за собой 400 МБ
  компонентов, — а переписать код в проверку значило бы завести вторую
  копию. Пробный установщик из checks/uninstall.py включает этот же файл.

  Подключается из installer.iss внутри раздела [Code]. }

{ ------------------------------------------------------------------
  Дождаться, пока приложение отпустит свои файлы.

  Кнопка «Удалить приложение» в настройках запускает деинсталлятор и
  закрывает приложение — в таком порядке: закрывшись первым, оно не
  успело бы ничего запустить. Значит, несколько мгновений программа ещё
  жива и держит свой exe и десятки DLL.

  Начав в этот момент, деинсталлятор убирал что мог и заканчивал словами
  «часть элементов не удалось удалить». Человек читал их как поломку, а в
  каталоге оставалась половина программы — и следующая установка
  спрашивала, ставить ли в уже существующую папку.

  Ждём по факту, а не по часам: приложение передаёт свой номер процесса,
  а Windows сама сообщает, что тот кончился. Предел в полминуты нужен
  только на случай, если процесс завис насмерть.
  ------------------------------------------------------------------ }

const
  SYNCHRONIZE = $00100000;
  WAIT_LIMIT_MS = 30000;
  WAIT_OBJECT_0 = 0;
  ERROR_INVALID_PARAMETER = 87;
  AFTER_PID = '/AFTERPID=';

function OpenProcess(DesiredAccess: LongWord; InheritHandle: BOOL;
                     ProcessId: LongWord): LongWord;
  external 'OpenProcess@kernel32.dll stdcall';

function WaitForSingleObject(Handle: LongWord; Milliseconds: LongWord): LongWord;
  external 'WaitForSingleObject@kernel32.dll stdcall';

function CloseHandle(Handle: LongWord): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';

function ApplicationProcessId(): LongWord;
var
  Index: Integer;
  Value: String;
begin
  Result := 0;
  for Index := 1 to ParamCount do
  begin
    Value := ParamStr(Index);
    if CompareText(Copy(Value, 1, Length(AFTER_PID)), AFTER_PID) = 0 then
    begin
      Result := StrToIntDef(Copy(Value, Length(AFTER_PID) + 1, 16), 0);
      Exit;
    end;
  end;
end;

{ Одно ожидание на удаление и на обновление: приложение само запускает и
  деинсталлятор, и установщик новой версии, и в обоих случаях ещё держит
  свои файлы несколько мгновений после запуска. }
function WaitForApplication(): Boolean;
var
  Id, Handle, WaitResult: LongWord;
begin
  Result := True;
  Id := ApplicationProcessId();
  if Id = 0 then
    Exit;

  { Приложение могло закрыться быстрее, чем мы дошли досюда: тогда номера
    уже нет, и ждать нечего. }
  Handle := OpenProcess(SYNCHRONIZE, False, Id);
  if Handle = 0 then
  begin
    { Only an absent process is success. Access denied or another OS
      failure does not prove that the application's files are released. }
    Result := DLLGetLastError() = ERROR_INVALID_PARAMETER;
    if not Result then
      Log('MDA: cannot verify application process exit');
    Exit;
  end;

  try
    WaitResult := WaitForSingleObject(Handle, WAIT_LIMIT_MS);
    Result := WaitResult = WAIT_OBJECT_0;
    if not Result then
      Log('MDA: application did not confirm exit, wait result=' + IntToStr(WaitResult));
  finally
    CloseHandle(Handle);
  end;
end;

function InitializeUninstall(): Boolean;
var
  ProgramPath: String;
  ExitCode: Integer;
begin
  Result := WaitForApplication();
  if not Result then
    Exit;
  { Before removing the program/profile, restore external files whose
    durable mapping lives in that profile. The probe installer has no
    MDA.exe; its existing process-wait contract is unchanged. }
  ProgramPath := ExpandConstant('{app}\MDA.exe');
  if FileExists(ProgramPath) then
  begin
    Result := Exec(ProgramPath, '--recover-files', '', SW_HIDE,
                   ewWaitUntilTerminated, ExitCode);
    if Result then
      Result := ExitCode = 0;
    if not Result then
      Log('MDA: file recovery refused; program and profile kept');
  end;
end;
