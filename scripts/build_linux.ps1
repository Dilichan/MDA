<#
.SYNOPSIS
    Собрать Linux-версию MDA: .run-установщик и AppImage обновления.

.DESCRIPTION
    Сборка идёт в контейнере Docker на Ubuntu 22.04 (linux/build/Dockerfile):
    собранное там запускается на всех системах новее, включая SteamOS.
    Рабочая копия подключается только для чтения.

    Имя файла содержит две версии:
        MDA-Windows-<версия>.<сборка>-Linux-<версия>.<сборка>-x86_64.run
    Основа Windows берётся из packaging/release.json и build_number.txt,
    своя версия Linux — из linux/version.properties; номер Linux-сборки
    растёт при каждом запуске. В linux/builds остаются актуальный установщик
    для человека и AppImage, который нужен только автообновлению.

    Нужен работающий Docker Desktop.

.EXAMPLE
    .\scripts\build_linux.ps1
    .\scripts\build_linux.ps1 -SkipTests
    .\scripts\build_linux.ps1 -Rebuild
#>
[CmdletBinding()]
param(
    # Не прогонять проверки под Linux перед сборкой.
    [switch]$SkipTests,
    # Полностью пересобрать образ без Docker-кэша.
    [switch]$Rebuild
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$image = "mda-linux-build"
$versionFile = Join-Path $root "linux\version.properties"
$artifactRoot = Join-Path $root "linux\builds"
$releaseFile = Join-Path $root "packaging\release.json"
$windowsBuildFile = Join-Path $root "packaging\build_number.txt"
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker не найден. Установите и запустите Docker Desktop."
}

function Read-Properties([string]$Path) {
    $result = [ordered]@{}
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (!$trimmed -or $trimmed.StartsWith("#")) { continue }
        $parts = $trimmed.Split("=", 2)
        if ($parts.Count -eq 2) { $result[$parts[0].Trim()] = $parts[1].Trim() }
    }
    return $result
}

# ------------------------------------------------------------ компоненты

Write-Host "== Компоненты Linux ==" -ForegroundColor Cyan
& $python (Join-Path $root "linux\fetch_components.py")
if ($LASTEXITCODE -ne 0) { throw "Компоненты Linux не собраны" }

# ------------------------------------------------------------ проверки

if (-not $SkipTests) {
    Write-Host "== Проверки под Linux ==" -ForegroundColor Cyan
    & (Join-Path $PSScriptRoot "test_linux.ps1")
    if ($LASTEXITCODE -ne 0) { throw "Проверки под Linux не прошли — сборка остановлена" }
}

# ------------------------------------------------------------ версия

$properties = Read-Properties $versionFile
$release = Get-Content -LiteralPath $releaseFile -Raw | ConvertFrom-Json
$windowsBuild = (Get-Content -LiteralPath $windowsBuildFile -Raw).Trim()
$linuxBuild = [int]$properties.linuxBuild + 1

$content = @(
    "# Базовая Windows-сборка, чью логику переносит эта Linux-сборка. Код общий"
    "# (src/mediadl), поэтому здесь — какая именно сборка взята за основу."
    "windowsVersion=$($release.version)"
    "windowsBuild=$windowsBuild"
    ""
    "# Собственная версия Linux: semver меняется по тем же правилам, что Windows,"
    "# linuxBuild растёт при каждой сборке Linux-установщика."
    "linuxVersion=$($properties.linuxVersion)"
    "linuxBuild=$linuxBuild"
) -join "`n"
[System.IO.File]::WriteAllText($versionFile, $content + "`n", [System.Text.UTF8Encoding]::new($false))

$baseName = "MDA-Windows-$($release.version).$windowsBuild-Linux-$($properties.linuxVersion).$linuxBuild-x86_64"
$appImageName = "$baseName.AppImage"
$installerName = "$baseName.run"
Write-Host "== Сборка $installerName ==" -ForegroundColor Cyan

# Плагин собирается первым: AppImage несёт совместимую копию внутри и сам
# предлагает установить её через локальный API Decky. Отдельно искать zip
# пользователю больше не нужно.
& (Join-Path $PSScriptRoot "build_decky.ps1") -Version "$($properties.linuxVersion).$linuxBuild"
if ($LASTEXITCODE -ne 0) { throw "Плагин Decky не собрался" }

# ------------------------------------------------------------ образ и сборка

# `docker build` всегда сверяет Dockerfile и контекст с кэшем. Пропуск этой
# команды раньше позволял выпустить приложение из устаревшего образа после
# изменения libmpv или зависимостей. Обычная проверка быстрая; `-Rebuild`
# дополнительно запрещает использовать кэш.
$dockerBuildArgs = @(
    "build", "-t", $image,
    "-f", (Join-Path $root "linux\build\Dockerfile")
)
if ($Rebuild) { $dockerBuildArgs += "--no-cache" }
$dockerBuildArgs += $root
& docker @dockerBuildArgs
if ($LASTEXITCODE -ne 0) { throw "Образ сборки не собрался" }

$out = Join-Path $root "linux\work"
New-Item -ItemType Directory -Force $out | Out-Null
Remove-Item (Join-Path $out "*.AppImage") -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $out "*.run") -Force -ErrorAction SilentlyContinue

# `--init`: без него процесс номер 1 в контейнере не получает сигналов, и
# прерванная сборка не остановилась бы.
docker run --rm --init `
    -v "${root}:/mda:ro" `
    -v "${out}:/out" `
    -e "MDA_APPIMAGE_NAME=$appImageName" `
    -e "MDA_RUN_NAME=$installerName" `
    -e "MDA_BUILD=$windowsBuild" `
    -e "MDA_LINUX_VERSION=$($properties.linuxVersion)" `
    -e "MDA_LINUX_BUILD=$linuxBuild" `
    $image sh /mda/linux/build/build.sh
if ($LASTEXITCODE -ne 0) { throw "Сборка Linux не удалась" }

$builtAppImage = Join-Path $out $appImageName
$builtInstaller = Join-Path $out $installerName
foreach ($built in ($builtAppImage, $builtInstaller)) {
    if (-not (Test-Path -LiteralPath $built -PathType Leaf)) {
        throw "Сборка закончилась, а файла $([IO.Path]::GetFileName($built)) нет"
    }
}
New-Item -ItemType Directory -Force $artifactRoot | Out-Null
$appImageTarget = Join-Path $artifactRoot $appImageName
$installerTarget = Join-Path $artifactRoot $installerName
Move-Item -LiteralPath $builtAppImage -Destination $appImageTarget -Force
Move-Item -LiteralPath $builtInstaller -Destination $installerTarget -Force
$size = [math]::Round((Get-Item -LiteralPath $installerTarget).Length / 1MB, 1)
Write-Host "Linux-установщик: $installerName ($size МБ)" -ForegroundColor Green
Write-Host "AppImage для автообновления: $appImageName" -ForegroundColor DarkGray

# Прежние AppImage только мешают найти нужный. Оставляем ровно то, что собрали сейчас.
Get-ChildItem $artifactRoot -File -Filter "*.AppImage" -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "MDA-Windows-*-Linux-*.AppImage" -and $_.Name -ne $appImageName } |
    ForEach-Object {
        Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
        Write-Host "Удалён прошлый AppImage: $($_.Name)"
    }
Get-ChildItem $artifactRoot -File -Filter "*.run" -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "MDA-Windows-*-Linux-*.run" -and $_.Name -ne $installerName } |
    ForEach-Object {
        Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
        Write-Host "Удалён прошлый Linux-установщик: $($_.Name)"
    }
# Миграция прежней раскладки: до 1.22.1.116 AppImage лежал в корне.
Get-ChildItem $root -File -Filter "*.AppImage" -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "MDA-Windows-*-Linux-*.AppImage" } |
    ForEach-Object {
        Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
        Write-Host "Удалён AppImage из прежнего места: $($_.Name)"
    }
Get-ChildItem $root -File -Filter "*.run" -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "MDA-Windows-*-Linux-*.run" } |
    ForEach-Object {
        Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
        Write-Host "Удалён Linux-установщик из прежнего места: $($_.Name)"
    }
