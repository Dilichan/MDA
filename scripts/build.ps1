<#
.SYNOPSIS
    Сборка установщика MDA для Windows 10 и 11.

.DESCRIPTION
    Результат — один файл MDA-Setup-<версия>.exe в Windows/builds.
    Это всё, что нужно передать пользователю: установщик кладёт приложение,
    FFmpeg, проигрыватель и Deno, создаёт значки и умеет обновляться поверх
    предыдущей версии, снимая её перед установкой.

    Компоненты приходят установщиком целиком: человек ничего не
    доскачивает и может ставить приложение офлайн. На каждой сборке они
    обновляются до свежих только при наличии опубликованной издателем
    SHA-256 — версия и сумма вписываются в packaging/components.json,
    поэтому собранное закреплено и видно в истории. На машине сборки они
    лежат в vendor/ — туда их кладёт scripts\fetch_components.ps1.

    Номер сборки увеличивается автоматически при каждом запуске и попадает
    в свойства файлов, в имя установщика и в окно «Настройки».

    Порядок работы:
      1. проверка окружения (при необходимости создаётся автоматически);
      2. компоненты в vendor/ (берутся свежие с проверенной SHA-256);
      3. проверки качества (ruff, mypy, соглашения, карта кода, pytest);
      4. увеличение номера сборки и запись версии;
      5. сборка каталога приложения PyInstaller;
      6. проверка запуска собранного приложения;
      7. упаковка установщика Inno Setup.

.EXAMPLE
    .\scripts\build.ps1
    .\scripts\build.ps1 -Full        # плюс чужое железо и утечки: перед раздачей
    .\scripts\build.ps1 -SkipTests
    .\scripts\build.ps1 -Clean
    .\scripts\build.ps1 -Publish     # собрать Windows и Linux и выложить выпуск людям
#>
[CmdletBinding()]
param(
    [switch]$SkipTests,
    [switch]$Clean,
    # Добавить к сборке долгие живые проверки: чужое железо и утечки.
    # Стоит минут десять — для сборки, которую раздают людям, оправдано.
    [switch]$Full,
    # Не спрашивать про свежие версии компонентов, взять то, что лежит.
    # Нужен, когда собирают без сети или намеренно на прежних версиях.
    [switch]$KeepComponents,
    # Собрать ещё и Linux и выложить настольные файлы выпуском в открытый репозиторий
    # Dilichan/MDA: приложения найдут его при следующем запуске. Без ключа
    # сборка остаётся на этой машине — пробная не уедет людям сама.
    [switch]$Publish
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $root ".venv\Scripts\python.exe"
$build = Join-Path $root "Windows\work"
$distRoot = Join-Path $build "dist"
$appName = "MDA"
$appDir = Join-Path $distRoot $appName
$appExe = Join-Path $appDir "$appName.exe"
$windowsBuilds = Join-Path $root "Windows\builds"
$linuxBuilds = Join-Path $root "linux\builds"

function Write-Step($text) { Write-Host "`n== $text ==" -ForegroundColor Cyan }
function Write-Ok($text)   { Write-Host "   $text" -ForegroundColor Green }
function Write-Warn($text) { Write-Host "   $text" -ForegroundColor Yellow }
function Write-Utf8NoBom($path, $content) {
    [System.IO.File]::WriteAllText($path, [string]$content, [System.Text.UTF8Encoding]::new($false))
}

function Find-InnoSetup {
    # winget ставит Inno Setup в профиль пользователя, установщик с сайта —
    # в Program Files. Проверяем оба варианта, потом PATH.
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path $candidate)) { return $candidate }
    }
    $onPath = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    return $null
}

$started = Get-Date

# ---------------------------------------------------------------- 1. окружение

Write-Step "Проверка окружения"

# Из свежего клона репозитория окружения ещё нет — поднимаем его сами,
# чтобы сборка запускалась одной командой.
if (-not (Test-Path $venvPython)) {
    Write-Warn "Виртуальное окружение не найдено, создаю (нужен Python 3.12+)"
    & (Join-Path $PSScriptRoot "setup.ps1")
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPython)) {
        throw "Не удалось подготовить окружение. Проверьте, что установлен Python 3.12 или новее."
    }
}

# Windows не открывает файлы с путём длиннее 260 символов, а внутри сборки
# есть вложенность до 130 символов (модули QML внутри PySide6). Из глубокого
# каталога приложение собирается, но при запуске не находит часть Qt и падает
# с невнятной ошибкой QML. Лучше сказать об этом сразу.
$deepest = $appDir.Length + 140
if ($deepest -gt 260) {
    throw @"
Слишком длинный путь к проекту ($($root.Length) символов).

    $root

Внутри сборки есть файлы с вложенностью около 140 символов, а Windows не
открывает пути длиннее 260. Приложение соберётся, но не запустится.

Перенесите проект ближе к корню диска, например в C:\Projects\MDA.
"@
}

$version = & $venvPython -c "import sys; sys.path.insert(0, r'$root\src'); import mediadl; print(mediadl.__version__)"
if ($LASTEXITCODE -ne 0) { throw "Не удалось прочитать версию приложения" }
$version = $version.Trim()
Write-Ok "Версия приложения: $version"

& $venvPython -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Warn "PyInstaller не установлен, устанавливаю..."
    & $venvPython -m pip install -c (Join-Path $root 'packaging\security-constraints.txt') pyinstaller --quiet
}

$iscc = Find-InnoSetup
if (-not $iscc) {
    throw @"
Не найден компилятор Inno Setup (ISCC.exe).
Установите его одной командой:

    winget install --id JRSoftware.InnoSetup

и запустите сборку снова.
"@
}
Write-Ok "Inno Setup: $iscc"

# ---------------------------------------------------------------- 2. компоненты

Write-Step "Компоненты"

# Какие файлы нужны — из манифеста компонентов, своего списка у сборки нет.
$manifest = Get-Content (Join-Path $root "packaging\components.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$required = @(
    $manifest.components | ForEach-Object {
        $_.files | ForEach-Object { Join-Path $root ("vendor\" + ($_.target -replace "/", "\")) }
    }
)

# Компоненты берутся свежими, если издатель отдал SHA-256. Установщик несёт их
# целиком, и человек ничего не доскачивает — он может ставить приложение
# офлайн. Версия при этом остаётся закреплённой: скрипт вписывает её в
# packaging/components.json, и собранное видно в истории. Выпуск без суммы
# остаётся на закреплённой версии: исполнять непроверенный EXE нельзя.
#
# Ключ -KeepComponents оставляет то, что уже лежит: нужен, когда сборку
# делают без сети или намеренно на прежних версиях.
if (-not $KeepComponents) {
    Write-Ok "Спрашиваю про свежие версии компонентов"
    & (Join-Path $PSScriptRoot "fetch_components.ps1") -Fresh
    if ($LASTEXITCODE -ne 0) { throw "Не удалось подготовить компоненты" }
} else {
    Write-Ok "Проверяю закреплённые компоненты"
    & (Join-Path $PSScriptRoot "fetch_components.ps1")
    if ($LASTEXITCODE -ne 0) { throw "Не удалось подготовить компоненты" }
}

$componentsMb = [math]::Round((($required | ForEach-Object { (Get-Item $_).Length }) | Measure-Object -Sum).Sum / 1MB)
Write-Ok "Компоненты на месте ($componentsMb МБ)"

# ---------------------------------------------------------------- 3. тесты

if (-not $SkipTests) {
    Write-Step "Тесты и статические проверки"
    & (Join-Path $PSScriptRoot "test.ps1")
    if ($LASTEXITCODE -ne 0) { throw "Проверки не пройдены. Сборка остановлена." }

    # Живые проверки: настоящее приложение со своими контроллерами вместо
    # заглушек. Ловят то, чего заглушкой не поймать — жалобы QML, карточку
    # схлопнувшуюся в ноль, содержимое, уехавшее за правый край. Ровно эти
    # поломки доезжали до пользователя, пока проверки запускались руками.
    #
    # Сюда попадают только те, что работают без сети и без живого сервера и
    # укладываются в пару минут. Намеренно НЕ входят:
    #   checks.idle      — меряет доли процента ядра; на занятой сборкой
    #                      машине даёт ложные отказы (проверено: падала
    #                      разная проверка от прогона к прогону);
    #   checks.room,
    #   checks.media     — нужен боевой сервер, сборка от сети зависеть
    #                      не должна;
    #   checks.hardware,
    #   checks.leaks     — минуты работы, включаются ключом -Full.
    Write-Step "Живые проверки интерфейса"

    # Список не пишется здесь: его собирает checks/registry.py, обходя
    # каталог. Новая проверка объявляет свой уровень двумя строками у себя
    # наверху и попадает в сборку сама — вписывать её сюда не нужно и
    # некуда. Забытая проверка иначе не гонялась бы годами, и узнать об
    # этом можно было бы только от пользователя.
    $env:PYTHONIOENCODING = "utf-8"
    $level = if ($Full) { "full" } else { "fast" }
    $planned = & $venvPython -m checks.registry --level $level
    if ($LASTEXITCODE -ne 0) { throw "Не удалось собрать список живых проверок." }

    foreach ($line in $planned) {
        $command = $line.Trim()
        if (-not $command) { continue }
        Write-Host "   $command" -ForegroundColor DarkGray
        & $venvPython ($command -split ' ')
        if ($LASTEXITCODE -ne 0) {
            throw "Живая проверка «$command» не пройдена. Сборка остановлена."
        }
    }
    Write-Ok "Живые проверки пройдены ($($planned.Count))"
}

# ---------------------------------------------------------------- 4. номер сборки

Write-Step "Номер сборки"

$buildNumberFile = Join-Path $root "packaging\build_number.txt"

$previous = 0
if (Test-Path $buildNumberFile) {
    $raw = (Get-Content $buildNumberFile -Raw).Trim()
    if ($raw -match '^\d+$') { $previous = [int]$raw }
}
$buildNumber = $previous + 1

Write-Utf8NoBom $buildNumberFile "$buildNumber`n"
Write-Ok "Сборка №$buildNumber (предыдущая: $previous)"

# Номер попадает в приложение отдельным модулем: __init__.py импортирует его
# с запасным вариантом, поэтому запуск из исходников не ломается.
$buildDate = Get-Date -Format "dd.MM.yyyy HH:mm"
$buildModule = Join-Path $root "src\mediadl\_build.py"
Write-Utf8NoBom $buildModule @"
"""Сведения о сборке. Файл создаётся скриптом build.ps1 — не редактируйте."""

BUILD_NUMBER = "$buildNumber"
BUILD_DATE = "$buildDate"
"@

# Свойства файлов: четвёртая цифра версии — номер сборки.
$parts = $version.Split('.')
while ($parts.Count -lt 3) { $parts += "0" }
$tuple = "$($parts[0]), $($parts[1]), $($parts[2]), $buildNumber"
$dotted = "$($parts[0]).$($parts[1]).$($parts[2]).$buildNumber"

$versionFile = Join-Path $root "packaging\version_info.txt"
$content = Get-Content $versionFile -Raw -Encoding UTF8
$content = $content -replace 'filevers=\(\d+, \d+, \d+, \d+\)', "filevers=($tuple)"
$content = $content -replace 'prodvers=\(\d+, \d+, \d+, \d+\)', "prodvers=($tuple)"
$content = $content -replace "StringStruct\('FileVersion', '[^']*'\)", "StringStruct('FileVersion', '$dotted')"
$content = $content -replace "StringStruct\('ProductVersion', '[^']*'\)", "StringStruct('ProductVersion', '$dotted')"
Write-Utf8NoBom $versionFile $content
Write-Ok "Версия файла: $dotted"

# ---------------------------------------------------------------- 5. сборка

Write-Step "Сборка приложения"

# Останавливаем только экземпляры из каталога текущей сборки. Раньше поиск
# лишь по имени завершал также установленное приложение пользователя — во
# время ручной проверки это выглядело как случайный вылет.
$distExe = [System.IO.Path]::GetFullPath($appExe)
$running = @(Get-Process -Name $appName -ErrorAction SilentlyContinue | Where-Object {
    try {
        $_.Path -and ([System.IO.Path]::GetFullPath($_.Path) -eq $distExe)
    } catch {
        $false
    }
})
if ($running) {
    Write-Warn "Найдено экземпляров прошлой сборки: $($running.Count). Останавливаю."
    $running | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
}

if ($Clean -and (Test-Path $build)) {
    try {
        Remove-Item -Recurse -Force $build -ErrorAction Stop
        Write-Ok "Предыдущая сборка удалена"
    } catch {
        throw "Не удалось очистить «$build»: $_`nЗакройте проводник в этом каталоге."
    }
}

Push-Location $root
try {
    & $venvPython -m PyInstaller "packaging\mda.spec" --noconfirm `
        --distpath $distRoot --workpath (Join-Path $build "work")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller завершился с ошибкой" }
} finally {
    Pop-Location
}

if (-not (Test-Path $appExe)) { throw "Собранное приложение не найдено: $appExe" }

$appSizeMb = [math]::Round(((Get-ChildItem $appDir -Recurse -File | Measure-Object -Property Length -Sum).Sum) / 1MB)
Write-Ok "Каталог приложения готов ($appSizeMb МБ)"

# ---------------------------------------------------------------- 6. проверка запуска

Write-Step "Проверка запуска собранного приложения"

# Проверка идёт в своём каталоге данных, а не в пользовательском.
#
# Замок одиночного запуска считается от каталога данных: запущенное у
# разработчика приложение перехватывало пробный запуск, тот честно
# передавал ему окно и выходил с нулём — а сборка объявляла, что
# приложение не стартует, и показывала чужие строки журнала. Заодно свой
# каталог означает первый запуск начисто: ровно то, что получит человек,
# поставивший установщик.
$realLocalAppData = $env:LOCALAPPDATA
$probeData = Join-Path $env:TEMP "MDA-проверка-запуска-$PID"
New-Item -ItemType Directory -Force -Path $probeData | Out-Null
$env:LOCALAPPDATA = $probeData

$logPath = Join-Path $probeData "MDA\logs\mda.log"
$readyMarker = "Главное окно создано"
$activationMarker = "Второй запуск: получена просьба владельцу"
$probe = $null
$second = $null

try {
    $launchStarted = Get-Date
    $probe = Start-Process -FilePath $appExe -PassThru
    # Описатель берётся сразу: у объекта Start-Process без него код
    # возврата уже завершившегося процесса недоступен.
    $null = $probe.Handle

    $ready = $false
    $deadline = $launchStarted.AddSeconds(90)

    # -Encoding UTF8 обязателен: Windows PowerShell 5.1 иначе читает журнал
    # как Windows-1251, отметка о готовом окне превращается в мусор и не
    # совпадает — сборка сообщает о поломке там, где всё в порядке.
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 400

        if ($probe.HasExited) { break }

        if (Test-Path $logPath) {
            $written = (Get-Content $logPath -Encoding UTF8 -ErrorAction SilentlyContinue) -join "`n"
            if ($written -match [regex]::Escape($readyMarker)) { $ready = $true; break }
        }
    }

    $startupSeconds = [math]::Round(((Get-Date) - $launchStarted).TotalSeconds, 1)

    if ($probe.HasExited) {
        Write-Host "   Приложение завершилось с кодом $($probe.ExitCode)" -ForegroundColor Red
        if (Test-Path $logPath) {
            Write-Host "   Последние строки журнала:" -ForegroundColor Red
            Get-Content $logPath -Encoding UTF8 -Tail 15 | ForEach-Object { Write-Host "     $_" -ForegroundColor DarkGray }
        }
        throw "Собранное приложение не запускается"
    }

    if (-not $ready) {
        throw "Процесс жив, но окно не подтвердило готовность за $startupSeconds с"
    }
    Write-Ok "Окно открылось за $startupSeconds с"

    # Второй запуск с ярлыка обязан вернуть окно первого и уйти. Путь
    # ломался целиком и молча: пользователь щёлкал ярлык, не видел ничего,
    # а в журнале оставался CRITICAL. Проверить это можно только двумя
    # настоящими процессами — заглушкой такое не ловится.
    $activationBefore = @(Select-String -LiteralPath $logPath -Pattern $activationMarker -SimpleMatch -Encoding UTF8).Count
    $second = Start-Process -FilePath $appExe -PassThru
    $null = $second.Handle
    $handedOver = $second.WaitForExit(30000)

    if (-not $handedOver) {
        Stop-Process -Id $second.Id -Force -ErrorAction SilentlyContinue
        throw "Второй запуск не завершился: одиночный запуск не сработал"
    }
    if ($second.ExitCode -ne 0) {
        throw "Второй запуск завершился с отказом: код $($second.ExitCode)"
    }
    if ($probe.HasExited) {
        throw "Второй запуск уронил первый экземпляр"
    }

    Start-Sleep -Milliseconds 800
    $written = (Get-Content $logPath -Encoding UTF8 -ErrorAction SilentlyContinue) -join "`n"
    $activationAfter = @(Select-String -LiteralPath $logPath -Pattern $activationMarker -SimpleMatch -Encoding UTF8).Count
    if ($activationAfter -le $activationBefore) {
        throw "Первый экземпляр не подтвердил новую просьбу показа окна"
    }
    if ($written -match "\| CRITICAL \|") {
        Write-Host "   Последние строки журнала:" -ForegroundColor Red
        Get-Content $logPath -Encoding UTF8 -Tail 15 | ForEach-Object { Write-Host "     $_" -ForegroundColor DarkGray }
        throw "Второй запуск оставил в журнале CRITICAL"
    }

    Write-Ok "Второй запуск вернул окно первому и вышел"
}
finally {
    if ($second -and -not $second.HasExited) {
        Stop-Process -Id $second.Id -Force -ErrorAction SilentlyContinue
    }
    if ($probe -and -not $probe.HasExited) {
        Stop-Process -Id $probe.Id -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 500
    if ($second) { $second.Dispose() }
    if ($probe) { $probe.Dispose() }
    $env:LOCALAPPDATA = $realLocalAppData
    Remove-Item $probeData -Recurse -Force -ErrorAction SilentlyContinue
}

# ---------------------------------------------------------------- 7. установщик

Write-Step "Упаковка установщика"

$setupName = "$appName-Setup-$dotted.exe"
$setupPath = Join-Path $windowsBuilds $setupName
New-Item -ItemType Directory -Force $windowsBuilds | Out-Null

# Старые установщики прошлых сборок только мешают искать нужный.
Get-ChildItem $windowsBuilds -Filter "$appName-Setup-*.exe" -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -ne $setupName } |
    ForEach-Object {
        Remove-Item $_.FullName -Force -ErrorAction SilentlyContinue
        Write-Warn "Удалён прошлый установщик: $($_.Name)"
    }
# До 1.22.1.116 готовые файлы лежали прямо в корне. Убираем только
# установщики MDA, чтобы старый путь не начал снова захламляться.
Get-ChildItem $root -Filter "$appName-Setup-*.exe" -File -ErrorAction SilentlyContinue |
    ForEach-Object {
        Remove-Item $_.FullName -Force -ErrorAction SilentlyContinue
        Write-Warn "Удалён установщик из прежнего места: $($_.Name)"
    }

& $iscc `
    "/DAppVersion=$dotted" `
    "/DSourceDir=$appDir" `
    "/DOutputDir=$windowsBuilds" `
    (Join-Path $root "packaging\installer.iss") | Out-Null

if ($LASTEXITCODE -ne 0) { throw "Inno Setup завершился с ошибкой" }
if (-not (Test-Path $setupPath)) { throw "Установщик не найден: $setupPath" }

$setupSizeMb = [math]::Round((Get-Item $setupPath).Length / 1MB, 1)
Write-Ok "Установщик готов ($setupSizeMb МБ)"

# ---------------------------------------------------------------- итог

$elapsed = [math]::Round(((Get-Date) - $started).TotalSeconds)
Write-Step "Готово за $elapsed с"

Write-Host ("   {0,-44} {1,7} МБ   сборка №{2}" -f $setupName, $setupSizeMb, $buildNumber) -ForegroundColor White
Write-Host ""
Write-Host "   Установщик лежит в Windows\builds — это всё, что нужно передать пользователю." -ForegroundColor Gray
Write-Host "   Внутри уже есть FFmpeg, проигрыватель и Deno: компоненты при запуске не скачиваются." -ForegroundColor Gray
Write-Host "   При установке поверх предыдущая версия снимается автоматически." -ForegroundColor Gray

# ---------------------------------------------------------------- 8. публикация

if ($Publish) {
    # Linux едет тем же выпуском: AppImage находит его в той же описи, по
    # разделу linux. Проверки под Linux сборщик гоняет сам, если их не
    # отключили у этой сборки.
    Write-Step "Сборка Linux"
    $linuxArgs = @()
    if ($SkipTests) { $linuxArgs += "-SkipTests" }
    & (Join-Path $PSScriptRoot "build_linux.ps1") @linuxArgs
    if ($LASTEXITCODE -ne 0) { throw "Сборка Linux не удалась" }
    $appimage = Get-ChildItem $linuxBuilds -Filter "MDA-Windows-$dotted-Linux-*.AppImage" -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime | Select-Object -Last 1
    if (-not $appimage) { throw "AppImage для сборки $dotted не найден" }
    $linuxInstaller = Get-ChildItem $linuxBuilds -Filter "MDA-Windows-$dotted-Linux-*.run" -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime | Select-Object -Last 1
    if (-not $linuxInstaller) { throw "Linux-установщик для сборки $dotted не найден" }

    Write-Step "Публикация выпуска"
    & $venvPython (Join-Path $root "scripts\publish_release.py") --setup $setupPath --appimage $appimage.FullName --linux-installer $linuxInstaller.FullName
    if ($LASTEXITCODE -ne 0) { throw "Публикация не удалась: выпуск людям не ушёл" }
    Write-Ok "Выпуск $dotted выложен: приложения найдут его при следующем запуске"
}
