<#
.SYNOPSIS
    Проверки качества: ruff, mypy, pytest.

.EXAMPLE
    .\scripts\test.ps1
    .\scripts\test.ps1 -Fix
    .\scripts\test.ps1 -Fast
    .\scripts\test.ps1 -SkipServer
    .\scripts\test.ps1 -OnlyPytest tests/unit/test_client_diagnostics.py -q
#>
# Без позиционных параметров: иначе первый файл теста занимал позицию
# -PythonExecutable и запускался через ассоциацию Windows (открылся VS Code).
# Свободные аргументы уходят только pytest.
[CmdletBinding(PositionalBinding = $false)]
param(
    [switch]$Fix,
    [switch]$Fast,
    [switch]$Coverage,
    [switch]$OnlyPytest,
    [switch]$SkipServer,
    [string]$PythonExecutable = '',
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PytestArgs
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$venvPython = if ([string]::IsNullOrWhiteSpace($PythonExecutable)) {
    Join-Path $root ".venv\Scripts\python.exe"
} else {
    [IO.Path]::GetFullPath($PythonExecutable)
}

if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
    if ([string]::IsNullOrWhiteSpace($PythonExecutable)) {
        Write-Host "Виртуальное окружение не найдено. Выполните .\scripts\setup.ps1" -ForegroundColor Red
    } else {
        Write-Host "Интерпретатор не найден: $venvPython" -ForegroundColor Red
    }
    exit 1
}
# Запускается только исполняемый файл: путь к .py или документу ушёл бы в
# ассоциацию Windows и открыл чужое окно вместо проверки.
if ([IO.Path]::GetExtension($venvPython) -ine '.exe') {
    Write-Host "-PythonExecutable должен указывать на python.exe: $venvPython" -ForegroundColor Red
    exit 1
}

# A run has a direct child of this parent, an exact marker, and a lease.
# Unknown directories and running owners are always left alone.
$runParent = [IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) 'mda-t'))
$ownerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value

function Get-OwnRunMarker([string]$candidate) {
    $full = [IO.Path]::GetFullPath($candidate)
    if ([IO.Path]::GetDirectoryName($full) -ine $runParent) { return $null }
    $name = [IO.Path]::GetFileName($full)
    if ($name -notmatch '^r[0-9a-f]{16}$') { return $null }
    $item = Get-Item -LiteralPath $full -Force -ErrorAction SilentlyContinue
    if ($null -eq $item -or -not $item.PSIsContainer -or
        ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $null }
    $markerPath = Join-Path $full '.mda-test-owner.json'
    $markerFile = Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
    if ($null -eq $markerFile -or $markerFile.PSIsContainer -or
        ($markerFile.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $null }
    try { $marker = Get-Content -LiteralPath $markerPath -Raw | ConvertFrom-Json }
    catch { return $null }
    if ($marker.signature -ne 'MDA_TEST_RUN_V1' -or
        $marker.run_id -ne $name.Substring(1) -or
        $marker.owner_sid -ne $ownerSid -or
        $marker.path -ine $full -or
        $marker.pid -le 0 -or $marker.start_utc_ticks -le 0) { return $null }
    return $marker
}

function Test-NoReparsePoints([string]$candidate) {
    $stack = New-Object 'System.Collections.Generic.Stack[string]'
    $stack.Push($candidate)
    while ($stack.Count -gt 0) {
        foreach ($child in (Get-ChildItem -LiteralPath $stack.Pop() -Force)) {
            if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { return $false }
            if ($child.PSIsContainer) { $stack.Push($child.FullName) }
        }
    }
    return $true
}

function Test-NoLiveTestProcess([string]$candidate, $marker) {
    try { $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop) }
    catch { return $false }
    $testNames = @(
        'python.exe', 'pythonw.exe', 'ffmpeg.exe', 'ffprobe.exe',
        'mpv.exe', 'yt-dlp.exe', 'mda.exe', 'mda-player.exe',
        'cmd.exe', 'powershell.exe', 'pwsh.exe', 'bash.exe', 'node.exe'
    )
    foreach ($process in $processes) {
        if ($process.ProcessId -eq $PID) { continue }
        $commandLine = [string]$process.CommandLine
        if ($commandLine.IndexOf($candidate, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
            Write-Verbose "Временный каталог используется процессом $($process.ProcessId)"
            return $false
        }
        if ($process.ParentProcessId -eq [int]$marker.pid -and
            $process.Name.ToLowerInvariant() -in $testNames) {
            Write-Verbose "Живой дочерний процесс $($process.ProcessId)"
            return $false
        }
        # Время запуска само по себе не доказывает принадлежность: при
        # параллельной работе другой агент запускает свой PowerShell/Python,
        # и прежняя проверка оставляла каталог после каждого прогона.
    }
    return $true
}

function Remove-OwnRunRoot([string]$candidate, [bool]$currentRun) {
    $marker = Get-OwnRunMarker $candidate
    if ($null -eq $marker) {
        Write-Warning "Временный каталог оставлен: не подтверждён владелец: $candidate"
        return
    }
    if (-not $currentRun) {
        try {
            $ownerProcess = [Diagnostics.Process]::GetProcessById([int]$marker.pid)
        } catch [ArgumentException] {
            $ownerProcess = $null
        } catch {
            Write-Warning "Временный каталог оставлен: состояние процесса неизвестно: $candidate"
            return
        }
        if ($null -ne $ownerProcess) {
            try { $started = $ownerProcess.StartTime.ToUniversalTime().Ticks }
            catch {
                Write-Warning "Временный каталог оставлен: начало процесса неизвестно: $candidate"
                return
            }
            if ($started -eq [long]$marker.start_utc_ticks) { return }
        }
    }
    if (-not (Test-NoLiveTestProcess $candidate $marker)) {
        Write-Warning "Временный каталог оставлен: возможен живой тестовый процесс: $candidate"
        return
    }
    $leasePath = Join-Path $candidate '.lease'
    $leaseFile = Get-Item -LiteralPath $leasePath -Force -ErrorAction SilentlyContinue
    if ($null -eq $leaseFile -or $leaseFile.PSIsContainer -or
        ($leaseFile.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Write-Warning "Временный каталог оставлен: lease не подтверждён: $candidate"
        return
    }
    try {
        $probe = [IO.File]::Open($leasePath, [IO.FileMode]::Open,
            [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    } catch [IO.IOException] {
        # The lease can still belong to a live runner.
        return
    } catch {
        Write-Warning "Временный каталог оставлен: lease недоступен: $candidate"
        return
    }
    $probe.Dispose()
    try {
        if (-not (Test-NoReparsePoints $candidate)) {
            Write-Warning "Временный каталог оставлен: внутри есть ссылка: $candidate"
            return
        }
        # The absolute path and direct parent were checked before recursion.
        Remove-Item -LiteralPath $candidate -Recurse -Force -ErrorAction Stop
    } catch {
        Write-Warning "Временный каталог не удалось убрать: $candidate"
    }
}

function Remove-EmptyRunParent {
    try {
        if (-not (Get-ChildItem -LiteralPath $runParent -Force | Select-Object -First 1)) {
            Remove-Item -LiteralPath $runParent -Force -ErrorAction Stop
        }
    } catch {
        # Another run may have created a child in the meantime.
    }
}

if (-not (Test-Path -LiteralPath $runParent)) {
    # A second runner can create the parent after our existence check.
    New-Item -ItemType Directory -Path $runParent -Force | Out-Null
}
$parentItem = Get-Item -LiteralPath $runParent -Force
if (-not $parentItem.PSIsContainer -or
    ($parentItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw "Недопустимый каталог временных прогонов: $runParent"
}
foreach ($old in (Get-ChildItem -LiteralPath $runParent -Directory -Force)) {
    if ($old.Name -match '^r[0-9a-f]{16}$') {
        Remove-OwnRunRoot $old.FullName $false
    }
}

$runId = [guid]::NewGuid().ToString('N').Substring(0, 16)
$runRoot = Join-Path $runParent "r$runId"
New-Item -ItemType Directory -Path $runRoot | Out-Null
$lease = $null
$pushed = $false
$failed = @()
$savedEnv = @{}
$environmentNames = @(
    'TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA',
    'LOCALAPPDATA', 'RUFF_CACHE_DIR', 'MYPY_CACHE_DIR'
)
foreach ($name in $environmentNames) {
    $savedEnv[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
$result = 1

try {
    $marker = @{
        signature = 'MDA_TEST_RUN_V1'
        run_id = $runId
        owner_sid = $ownerSid
        path = [IO.Path]::GetFullPath($runRoot)
        pid = $PID
        start_utc_ticks = (Get-Process -Id $PID).StartTime.ToUniversalTime().Ticks
    }
    $marker | ConvertTo-Json -Compress |
        Set-Content -LiteralPath (Join-Path $runRoot '.mda-test-owner.json') -Encoding ASCII
    $lease = [IO.File]::Open((Join-Path $runRoot '.lease'),
        [IO.FileMode]::CreateNew, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    foreach ($folder in @('t', 'h', 'a', 'l', 'r', 'm')) {
        New-Item -ItemType Directory -Path (Join-Path $runRoot $folder) | Out-Null
    }
    foreach ($name in @('TEMP', 'TMP', 'TMPDIR')) {
        [Environment]::SetEnvironmentVariable($name, (Join-Path $runRoot 't'), 'Process')
    }
    foreach ($name in @('HOME', 'USERPROFILE')) {
        [Environment]::SetEnvironmentVariable($name, (Join-Path $runRoot 'h'), 'Process')
    }
    [Environment]::SetEnvironmentVariable('APPDATA', (Join-Path $runRoot 'a'), 'Process')
    [Environment]::SetEnvironmentVariable('LOCALAPPDATA', (Join-Path $runRoot 'l'), 'Process')
    [Environment]::SetEnvironmentVariable('RUFF_CACHE_DIR', (Join-Path $runRoot 'r'), 'Process')
    [Environment]::SetEnvironmentVariable('MYPY_CACHE_DIR', (Join-Path $runRoot 'm'), 'Process')
    Push-Location $root
    $pushed = $true

    if (-not $OnlyPytest) {
    # ------------------------------------------------------------ ruff

    Write-Host "`n== Ruff ==" -ForegroundColor Cyan
    if ($Fix) {
        & $venvPython -m ruff check . --fix
    } else {
        & $venvPython -m ruff check .
    }
    if ($LASTEXITCODE -ne 0) { $failed += "ruff" }

    # ------------------------------------------------------------ mypy

    if (-not $Fast) {
        Write-Host "`n== Mypy ==" -ForegroundColor Cyan
        & $venvPython -m mypy src
        if ($LASTEXITCODE -ne 0) { $failed += "mypy" }
    }

    # ------------------------------------------------------------ соглашения проекта

    Write-Host "`n== Соглашения проекта ==" -ForegroundColor Cyan
    & $venvPython scripts\check_conventions.py
    if ($LASTEXITCODE -ne 0) { $failed += "соглашения" }

    Write-Host "`n== Карта кода ==" -ForegroundColor Cyan
    & $venvPython scripts\index_code.py --check
    if ($LASTEXITCODE -ne 0) { $failed += "карта кода" }
    }

    # ------------------------------------------------------------ pytest

    Write-Host "`n== Pytest ==" -ForegroundColor Cyan
    $pytestCommand = @('-m', 'pytest', '-p', 'no:cacheprovider',
        '--basetemp', (Join-Path $runRoot 'p'))
    if ($Coverage) {
        $pytestCommand += @('--cov=mediadl', '--cov-report=term-missing')
    }
    if ($PytestArgs) { $pytestCommand += $PytestArgs }
    & $venvPython @pytestCommand
    if ($LASTEXITCODE -ne 0) { $failed += "pytest" }

    if (-not $OnlyPytest -and -not $SkipServer) {
    # ------------------------------------------------------------ сервер комнат

    # У сервера своё окружение: aiohttp не должен попадать в зависимости
    # приложения и тем более в .exe. Если окружения нет — шаг пропускается,
    # чтобы сборка приложения не зависела от серверной части.
    $serverPython = Join-Path $root "server\.venv\Scripts\python.exe"
    if (Test-Path $serverPython) {
        Write-Host "`n== Сервер комнат ==" -ForegroundColor Cyan
        Push-Location (Join-Path $root "server")
        try {
            & $serverPython -m pytest -p no:cacheprovider --basetemp (Join-Path $runRoot 's') -q
            if ($LASTEXITCODE -ne 0) { $failed += "сервер комнат" }
        } finally {
            Pop-Location
        }
    } else {
        Write-Host "`n== Сервер комнат ==" -ForegroundColor Cyan
        Write-Host "   пропущено: нет server\.venv (см. server\README.md)" -ForegroundColor DarkGray
    }
    }

    if ($failed.Count -eq 0) { $result = 0 }
} finally {
    if ($pushed) { Pop-Location }
    foreach ($name in $environmentNames) {
        # $null в строковый параметр .NET PowerShell передаёт пустой строкой:
        # прежде отсутствовавший HOME оставался пустым, и git в том же
        # процессе (публикация из build.ps1) искал /.gitconfig без автора.
        if ($null -eq $savedEnv[$name]) {
            Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
        } else {
            [Environment]::SetEnvironmentVariable($name, $savedEnv[$name], 'Process')
        }
    }
    if ($null -ne $lease) { $lease.Dispose() }
    Remove-OwnRunRoot $runRoot $true
    Remove-EmptyRunParent
}

Write-Host ""
if ($failed.Count -gt 0) {
    Write-Host "Проверки не пройдены: $($failed -join ', ')" -ForegroundColor Red
    exit $result
}

Write-Host "Все проверки пройдены" -ForegroundColor Green
exit $result
