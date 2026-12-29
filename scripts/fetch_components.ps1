<#
.SYNOPSIS
    Складывает FFmpeg, libmpv и Deno в vendor/ для сборки установщика.

.DESCRIPTION
    Компоненты нужны на машине сборки, а не у пользователя: готовое
    приложение ничего из интернета не тянет — всё приходит установщиком.

    В git они не хранятся: вместе около 383 МБ. Свежий клон получает их
    этой командой; сборка вызывает её сама, если чего-то не хватает.

    Версии и контрольные суммы закреплены в packaging/components.json.
    После загрузки сумма проверяется: это и защита от подмены файла, и
    гарантия, что двое разработчиков соберут одно и то же.

.EXAMPLE
    .\scripts\fetch_components.ps1
    .\scripts\fetch_components.ps1 -Force
    .\scripts\fetch_components.ps1 -Update
#>
[CmdletBinding()]
param(
    # Перекачать, даже если файлы уже на месте.
    [switch]$Force,
    # Принять новую контрольную сумму и вписать её в манифест.
    # Нужно только при обновлении версии компонента.
    [switch]$Update,
    # Спросить у источников, нет ли версии свежее, и взять её.
    # Берётся только выпуск, для которого издатель отдал SHA-256.
    # Так работает сборка: установщик несёт проверенные компоненты,
    # а человеку не нужно ничего доскачивать — он может ставить офлайн.
    [switch]$Fresh
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$root = Split-Path -Parent $PSScriptRoot
$vendor = Join-Path $root 'vendor'
$cache = Join-Path $vendor '.cache'
$manifestPath = Join-Path $root 'packaging\components.json'

function Write-Step($text) { Write-Host "`n== $text ==" -ForegroundColor Cyan }
function Write-Ok($text)   { Write-Host "   $text" -ForegroundColor Green }
function Write-Info($text) { Write-Host "   $text" -ForegroundColor DarkGray }
function Write-Warn($text) { Write-Host "   $text" -ForegroundColor Yellow }

function Format-JsonText([string]$text) {
    <# Одинаковые два пробела и в Windows PowerShell 5.1, и в PowerShell 7.
       Встроенный ConvertTo-Json 5.1 выравнивает свойства десятками пробелов,
       превращая смену одной версии в diff всего манифеста. #>
    $result = New-Object System.Text.StringBuilder
    $indent = 0
    $insideString = $false
    $escaped = $false
    foreach ($character in $text.ToCharArray()) {
        if ($insideString) {
            [void]$result.Append($character)
            if ($escaped) { $escaped = $false; continue }
            if ($character -eq '\') { $escaped = $true; continue }
            if ($character -eq '"') { $insideString = $false }
            continue
        }
        if ($character -eq '"') {
            $insideString = $true
            [void]$result.Append($character)
        } elseif ($character -eq '{' -or $character -eq '[') {
            [void]$result.Append($character).Append("`n")
            $indent++
            [void]$result.Append('  ' * $indent)
        } elseif ($character -eq '}' -or $character -eq ']') {
            [void]$result.Append("`n")
            $indent--
            [void]$result.Append('  ' * $indent).Append($character)
        } elseif ($character -eq ',') {
            [void]$result.Append($character).Append("`n").Append('  ' * $indent)
        } elseif ($character -eq ':') {
            [void]$result.Append(': ')
        } elseif (-not [char]::IsWhiteSpace($character)) {
            [void]$result.Append($character)
        }
    }
    return $result.ToString()
}

if (-not (Test-Path $manifestPath)) { throw "Не найден манифест: $manifestPath" }
$manifest = Get-Content $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json

New-Item -ItemType Directory -Force $vendor, $cache | Out-Null

$integrityPython = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $integrityPython)) {
    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCommand) {
        $integrityPython = $pythonCommand.Source
    } else {
        $pythonLauncher = Get-Command py -ErrorAction SilentlyContinue
        if (-not $pythonLauncher) { throw 'Нужен Python 3.12+: запустите scripts\setup.ps1.' }
        $integrityPython = & $pythonLauncher.Source -3 -c 'import sys; print(sys.executable)'
        if ($LASTEXITCODE -ne 0) { throw 'Не найден Python для проверки компонентов.' }
        $integrityPython = $integrityPython.Trim()
    }
}

function Confirm-Component($component, [string]$archive = '') {
    # A private manifest copy carries in-memory -Fresh/-Update changes;
    # native argument quoting never has to encode embedded JSON quotes.
    $identityFile = Join-Path $cache ('.identity-' + [guid]::NewGuid().ToString('N') + '.json')
    try {
        $identityJson = @{ components = @($component) } | ConvertTo-Json -Depth 10 -Compress
        [System.IO.File]::WriteAllText($identityFile, $identityJson, (New-Object System.Text.UTF8Encoding $false))
        $arguments = @('--manifest', $identityFile, '--vendor', $vendor, '--component', $component.name)
        if ($archive) { $arguments += @('--archive', $archive) }
        & $integrityPython (Join-Path $PSScriptRoot 'vendor_integrity.py') @arguments
        if ($archive -and $LASTEXITCODE -ne 0) { throw 'Не удалось подтвердить файлы проверенного компонента.' }
        return $LASTEXITCODE -eq 0
    } finally {
        Remove-Item -LiteralPath $identityFile -Force -ErrorAction SilentlyContinue
    }
}

function Find-Fresh($component) {
    <#
        Спросить у источника, какая версия сейчас свежая.
        Возвращает @{ version; url; sha256 } либо $null, если издатель
        не отдал контрольную сумму или спросить не вышло.

        Не вышло — не беда: собираем на закреплённой версии. Обрыв связи
        не должен останавливать сборку.
    #>
    $where = $component.'свежее'
    if (-not $where) { return $null }

    try {
        if ($where.'вид' -eq 'github') {
            $api = "https://api.github.com/repos/$($where.'хранилище')/releases/latest"
            $release = Invoke-RestMethod $api -TimeoutSec 30
            $asset = $release.assets | Where-Object { $_.name -like $where.'файл' } | Select-Object -First 1
            if (-not $asset) { return $null }
            $digest = "$($asset.digest)"
            if ($digest -notmatch '^sha256:[0-9a-fA-F]{64}$') {
                Write-Warn 'издатель не отдал SHA-256 для нового файла — оставляю закреплённую версию'
                return $null
            }
            return @{
                version = "$($release.tag_name)"
                url = $asset.browser_download_url
                sha256 = $digest.Substring(7).ToLower()
            }
        }
        if ($where.'вид' -eq 'gyan') {
            # Этот endpoint сообщает только номер версии, но не подписанную
            # сумму конкретного архива. Новую версию можно закрепить вручную
            # через -Update после проверки, автоматически доверять ей нельзя.
            Write-Warn 'источник FFmpeg не публикует SHA-256 через API — оставляю закреплённую версию'
            return $null
        }
    } catch {
        Write-Warn "не удалось спросить о свежей версии: $($_.Exception.Message)"
        return $null
    }
    return $null
}

function Get-Archive($component) {
    <#
        Скачать архив в кэш и убедиться, что это именно он.
        Возвращает путь к проверенному файлу.
    #>
    $fileName = Split-Path $component.url -Leaf
    $archive = Join-Path $cache $fileName

    # Имя архива Deno не содержит версии. При смене release прежняя сумма
    # подтверждает только старый архив, поэтому такую запись кеша не берём.
    if ((Test-Path $archive) -and -not $Force) {
        $actual = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLower()
        if ($actual -eq $component.sha256.ToLower()) {
            Write-Info 'архив взят из кэша'
            return $archive
        }
        Write-Warn 'кэш не совпал с контрольной суммой, качаю заново'
    }

    Write-Info "загрузка $fileName..."
    Invoke-WebRequest $component.url -OutFile $archive -TimeoutSec 1800

    $actual = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLower()
    $expected = $component.sha256.ToLower()

    if ($actual -ne $expected) {
        if ($Update) {
            Write-Warn "новая сумма: $actual"
            $component.sha256 = $actual
            $script:manifestChanged = $true
        } else {
            Remove-Item $archive -Force -ErrorAction SilentlyContinue
            throw @"
Контрольная сумма не совпала для $fileName.
   ожидалась: $expected
   получена : $actual

Либо на стороне выложили другой файл под той же ссылкой, либо загрузка
повреждена. Если версия менялась намеренно, запустите с ключом -Update.
"@
        }
    }

    Write-Ok 'контрольная сумма совпала'
    return $archive
}

function Expand-Component($component, $archive) {
    <#
        Достать из архива только нужные файлы.
        Имена берутся из манифеста, а не из архива, поэтому запись за
        пределы vendor/ невозможна.
    #>
    $unpacked = Join-Path $cache "unpacked-$($component.name)"
    Remove-Item $unpacked -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force $unpacked | Out-Null

    try {
        if ($component.archive -eq 'file') {
            # Не архив, а готовый файл: у yt-dlp релиз — сам .exe.
            # Раскладывать нечего, кладём его под нужным именем.
            $target = Join-Path $vendor $component.files[0].target
            New-Item -ItemType Directory -Force (Split-Path $target -Parent) | Out-Null
            Copy-Item $archive $target -Force
            return
        }
        if ($component.archive -eq 'zip') {
            Expand-Archive $archive -DestinationPath $unpacked -Force
        } else {
            # Формат 7z Python и PowerShell не открывают, а py7zr тянет
            # десяток пакетов. Системный tar на libarchive читает его сам —
            # он входит в Windows начиная с версии 1803.
            # Именно системный tar, а не первый попавшийся в PATH: у
            # разработчика с Git в PATH первым оказывается tar из MSYS —
            # он не понимает путей вида C:\... и падает «resolve failed».
            $tar = Join-Path $env:SystemRoot ('System32' + [char]92 + 'tar.exe')
            if (-not (Test-Path $tar)) {
                # Без `?.`: его нет в Windows PowerShell 5.1, а скрипт
                # обязан работать и там — правило проекта.
                $found = Get-Command tar -ErrorAction SilentlyContinue
                $tar = if ($found) { $found.Source } else { $null }
            }
            if (-not $tar) {
                throw 'В системе нет tar. Он входит в Windows 10 версии 1803 и новее.'
            }
            $names = @($component.files | ForEach-Object { $_.name })
            & $tar -xf $archive -C $unpacked @names
            if ($LASTEXITCODE -ne 0) { throw "tar не смог распаковать $(Split-Path $archive -Leaf)" }
        }

        foreach ($file in $component.files) {
            $found = Get-ChildItem $unpacked -Recurse -Filter $file.name -File | Select-Object -First 1
            if (-not $found) { throw "В архиве $($component.title) не найден $($file.name)" }

            $target = Join-Path $vendor $file.target
            New-Item -ItemType Directory -Force (Split-Path $target -Parent) | Out-Null
            Copy-Item $found.FullName $target -Force
        }
    } finally {
        Remove-Item $unpacked -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# ------------------------------------------------------------------ работа

$script:manifestChanged = $false
$total = 0

foreach ($component in $manifest.components) {
    Write-Step "$($component.title) $($component.version)"

    $renewed = $false
    if ($Fresh) {
        # Имя не $fresh: у PowerShell переменные без учёта регистра, и
        # присваивание затирало бы сам ключ -Fresh.
        $found = Find-Fresh $component
        if ($found -and $found.version -ne $component.version) {
            Write-Warn "вышла версия $($found.version) — берём её"
            $component.version = $found.version
            $component.url = $found.url
            $component.sha256 = $found.sha256
            $script:manifestChanged = $true
            $renewed = $true
        } elseif ($found) {
            Write-Info 'свежее не выходило'
        }
    }

    $targets = @($component.files | ForEach-Object { Join-Path $vendor $_.target })
    $ready = -not $Force -and -not $Update -and -not $renewed -and (Confirm-Component $component)

    if ($ready) {
        Write-Info 'уже на месте'
    } else {
        $archive = Get-Archive $component
        Expand-Component $component $archive
        [void](Confirm-Component $component $archive)
        Write-Ok 'готово'
    }

    foreach ($target in $targets) {
        if (-not (Test-Path $target)) { throw "Компонент не собрался: $target" }
        $total += (Get-Item $target).Length
    }
}

if ($script:manifestChanged) {
    # Без BOM: с ним JSON перестают читать все, кто открывает файл как
    # обычный utf-8, — а `Set-Content -Encoding UTF8` в Windows PowerShell
    # 5.1 ставит BOM всегда.
    $json = Format-JsonText ($manifest | ConvertTo-Json -Depth 10 -Compress)
    [System.IO.File]::WriteAllText(
        $manifestPath, $json, (New-Object System.Text.UTF8Encoding $false)
    )
    Write-Warn 'Манифест обновлён — проверьте изменения и закоммитьте их.'
}

# ------------------------------------------------------------------ итог

Write-Step 'Итог'

foreach ($component in $manifest.components) {
    foreach ($file in $component.files) {
        $target = Join-Path $vendor $file.target
        Write-Host ('   {0,-18} {1,8:N1} МБ' -f (Split-Path $target -Leaf), ((Get-Item $target).Length / 1MB))
    }
}

Write-Ok ('всего {0:N0} МБ — всё это войдёт в установщик' -f ($total / 1MB))
