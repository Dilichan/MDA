<#
.SYNOPSIS
    Проверить доступ к Steam Deck и запустить изолированные проверки исходников.

.EXAMPLE
    $env:MDA_DECK_HOST = '<адрес Deck в VPN>'
    .\scripts\deck_remote.ps1 -Action Probe
    .\scripts\deck_remote.ps1 -Action Status
    .\scripts\deck_remote.ps1 -Action Check -RepoPath /home/deck/Downloads/MDA
    .\scripts\deck_remote.ps1 -Action Check -RepoPath /home/deck/Downloads/MDA -Gui `
        -AppImagePath /tmp/MDA.AppImage -TestFiles tests/manual/deck_player_quit.py
#>
[CmdletBinding()]
param(
    [ValidateSet('Probe', 'Status', 'Room', 'Check')]
    [string]$Action = 'Probe',
    [string]$DeckHost = $env:MDA_DECK_HOST,
    [string]$DeckUser = 'deck',
    [string]$IdentityFile = (Join-Path $env:USERPROFILE '.ssh\mda_deck_ed25519'),
    [string]$RepoPath = '',
    [string[]]$TestFiles = @(),
    [string]$AppImagePath = '',
    [switch]$Gui
)

$ErrorActionPreference = 'Stop'
if (-not $DeckHost) {
    $DeckHost = [Environment]::GetEnvironmentVariable('MDA_DECK_HOST', 'User')
}
if (-not $DeckHost -or $DeckHost -notmatch '^[a-zA-Z0-9.:_-]+$') {
    throw 'Укажите адрес Deck через -DeckHost или MDA_DECK_HOST.'
}
if ($AppImagePath -and ($Action -ne 'Check' -or -not $Gui -or
    $AppImagePath -notmatch '^/[a-zA-Z0-9_./-]+\.AppImage$' -or
    $AppImagePath -match '(^|/)\.\.(/|$)')) {
    throw '-AppImagePath требует Check -Gui и абсолютного пути AppImage на Deck.'
}
if ($DeckUser -notmatch '^[a-zA-Z_][a-zA-Z0-9_-]*$') {
    throw 'Некорректное имя пользователя SSH.'
}

if ($Action -eq 'Probe') {
    if ($Gui) { throw '-Gui допускается только с -Action Check.' }
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $pending = $client.ConnectAsync($DeckHost, 22)
        if (-not $pending.Wait(5000) -or -not $client.Connected) {
            throw 'SSH-порт Deck недоступен.'
        }
        Write-Host 'SSH-порт Deck доступен.'
    } finally {
        $client.Dispose()
    }
    return
}

if (-not (Test-Path -LiteralPath $IdentityFile -PathType Leaf)) {
    throw 'SSH-ключ не найден. Настройте ключ и повторите команду.'
}

$target = "${DeckUser}@${DeckHost}"
$sshArgs = @(
    '-o', 'BatchMode=yes',
    '-o', 'StrictHostKeyChecking=yes',
    '-o', 'ConnectTimeout=5',
    '-i', $IdentityFile
)

if ($Action -eq 'Status') {
    if ($Gui) { throw '-Gui допускается только с -Action Check.' }
    # Только чтение: никаких перезапусков службы или изменений сеанса.
    $remoteCommand = 'date -Iseconds; printf "ssh_session=%s\n" "$XDG_SESSION_TYPE"; printf "kwin_wayland=%s gamescope=%s gamescope_wl=%s\n" "$(pgrep -xc kwin_wayland || true)" "$(pgrep -xc gamescope || true)" "$(pgrep -xc gamescope-wl || true)"; printf "api_socket=%s\n" "$(test -S /run/user/$(id -u)/mda/control.sock && echo yes || echo no)"; XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user show mda.service -p ActiveState -p SubState -p Result --no-pager'
} elseif ($Action -eq 'Room') {
    if ($Gui) { throw '-Gui допускается только с -Action Check.' }
    # Чтение локального API без запуска службы и без показа адресов/кода комнаты.
    $remoteCommand = "tr -d '\r' | python3 -"
} else {
    if ($RepoPath -notmatch '^/[a-zA-Z0-9_./-]+$') {
        throw 'Для Check укажите абсолютный путь к репозиторию Deck через -RepoPath.'
    }
    foreach ($testFile in $TestFiles) {
        if ($testFile -notmatch '^tests/(unit|integration|manual|regression)/[a-zA-Z0-9_./-]+\.py$' -or
            $testFile -match '(^|/)\.\.(/|$)') {
            throw 'Для Check допускаются только файлы tests/unit, integration, manual или regression.'
        }
    }
    # Ограниченный алфавит RepoPath исключает подстановки удалённой оболочки.
    # PowerShell на Windows может добавить CR при записи строки в stdin.
    $selectedTests = $TestFiles -join ' '
    $guiOption = if ($Gui) { '--gui ' } else { '' }
    $imageOption = if ($AppImagePath) { "MDA_TEST_APPIMAGE='$AppImagePath' " } else { '' }
    # Deliver the matching supervisor with this runner, even when the Deck
    # checkout predates it. Base64 contains no shell syntax; bash writes it
    # only into its own marked temporary root and removes it with that run.
    $sessionScript = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'deck_check_session.py') -Raw -Encoding utf8
    $sessionEncoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($sessionScript.Replace("`r`n", "`n")))
    $sessionOption = "MDA_TEST_SESSION_HELPER_B64='$sessionEncoded' "
    $remoteCommand = "cd '$RepoPath' && tr -d '\r' | ${imageOption}${sessionOption}bash -s -- $guiOption$selectedTests"
}

if ($Action -in @('Check', 'Room')) {
    # Передаём сценарий через stdin: удалённая копия Git остаётся чистой.
    $scriptName = if ($Action -eq 'Check') { 'deck_check.sh' } else { 'deck_state.py' }
    $scriptPath = Join-Path $PSScriptRoot $scriptName
    $contents = (Get-Content -LiteralPath $scriptPath -Raw -Encoding utf8).Replace("`r`n", "`n")
    $contents | & ssh @sshArgs $target $remoteCommand
} else {
    & ssh @sshArgs $target $remoteCommand
}
exit $LASTEXITCODE
