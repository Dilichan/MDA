<#
.SYNOPSIS
    Подготовка окружения разработки: виртуальное окружение и зависимости.

.EXAMPLE
    .\scripts\setup.ps1
    .\scripts\setup.ps1 -Python "C:\Python312\python.exe"
#>
[CmdletBinding()]
param(
    [string]$Python = "",
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $root ".venv"

Write-Host "== Подготовка окружения MDA ==" -ForegroundColor Cyan

# ---------------------------------------------------------------- поиск Python 3.12+

function Find-Python {
    param([string]$Explicit)

    if ($Explicit) {
        if (-not (Test-Path $Explicit)) { throw "Python не найден по пути: $Explicit" }
        return $Explicit
    }

    $launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($launcher) {
        foreach ($candidate in @("3.12", "3.13")) {
            $found = & $launcher.Source "-$candidate" -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $found) { return $found.Trim() }
        }
    }

    $fallback = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $fallback) { throw "Python 3.12 или новее не найден. Установите его с python.org." }

    $version = & $fallback -c "import sys; print('%d.%d' % sys.version_info[:2])"
    if ([version]$version -lt [version]"3.12") {
        throw "Требуется Python 3.12 или новее, найден $version"
    }
    return $fallback
}

$pythonExe = Find-Python -Explicit $Python
Write-Host "Python: $pythonExe" -ForegroundColor Green

# ---------------------------------------------------------------- виртуальное окружение

if ($Force -and (Test-Path $venv)) {
    Write-Host "Удаление существующего окружения..." -ForegroundColor Yellow
    Remove-Item -Recurse -Force $venv
}

if (-not (Test-Path $venv)) {
    Write-Host "Создание виртуального окружения..." -ForegroundColor Cyan
    & $pythonExe -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw "Не удалось создать виртуальное окружение" }
}

$venvPython = Join-Path $venv "Scripts\python.exe"

# ---------------------------------------------------------------- зависимости

Write-Host "Обновление pip..." -ForegroundColor Cyan
& $venvPython -m pip install --upgrade pip --quiet

Write-Host "Установка зависимостей проекта..." -ForegroundColor Cyan
& $venvPython -m pip install -c (Join-Path $root 'packaging\security-constraints.txt') -e "$root[dev]"
if ($LASTEXITCODE -ne 0) { throw "Не удалось установить зависимости" }

# ---------------------------------------------------------------- проверка

Write-Host ""
Write-Host "== Проверка ==" -ForegroundColor Cyan
& $venvPython -c @"
import PySide6, pydantic
from mediadl.downloader import ytdlp_cli
from mediadl.services import components
print('PySide6 :', PySide6.__version__)
print('pydantic:', pydantic.VERSION)
found = components.ytdlp_path()
print('yt-dlp  :', ytdlp_cli.version_of(found) if found else 'нет в vendor/ — .\scripts\fetch_components.ps1')
"@
if ($LASTEXITCODE -ne 0) { throw "Проверка окружения не прошла" }

if (Test-Path (Join-Path $root "vendor\ffmpeg\ffmpeg.exe")) {
    Write-Host "FFmpeg  : vendor\ffmpeg" -ForegroundColor Green
} else {
    Write-Host "FFmpeg  : нет в vendor/ — положите компоненты: .\scripts\fetch_components.ps1" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "Готово. Запуск приложения:" -ForegroundColor Green
Write-Host "  .\.venv\Scripts\python.exe -m mediadl.app.main" -ForegroundColor White
