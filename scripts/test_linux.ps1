<#
.SYNOPSIS
    Прогнать проверки MDA под Linux в контейнере Docker.

.DESCRIPTION
    Образ собирается по linux/Dockerfile (Python, Qt, зависимости проекта),
    а код проекта подключается томом только для чтения: контейнер ничего не
    пишет в рабочую копию. Временные файлы проверок живут внутри контейнера
    и пропадают вместе с ним.

    Нужен работающий Docker Desktop.

.EXAMPLE
    .\scripts\test_linux.ps1
    .\scripts\test_linux.ps1 tests/unit/test_paths_migration.py -x
    .\scripts\test_linux.ps1 -Rebuild
    .\scripts\test_linux.ps1 -Wayland tests/unit/test_xwayland_player_host.py
#>
[CmdletBinding()]
param(
    # Пересобрать образ без Docker-кеша. Обычный запуск сам сверяет Dockerfile.
    [switch]$Rebuild,
    # Виртуальный Wayland с настоящим XWayland вместо Xvfb.
    [switch]$Wayland,
    # Что передать pytest. Полный автоматический набор включает интеграции
    # с локальным сервером, FFmpeg и настоящим Linux libmpv.
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PytestArgs
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$image = if ($Wayland) { 'mda-linux-wayland-test' } else { 'mda-linux-test' }
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$runnerLabel = 'mda.test-runner=linux'
$ownerLabel = "mda.test-owner=$owner"
$ownerPid = $PID
$ownerStarted = (Get-Process -Id $PID).StartTime.ToUniversalTime().Ticks

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker не найден. Установите и запустите Docker Desktop."
}

Write-Host "== Образ $image ==" -ForegroundColor Cyan
# Cached build is required even for an existing tag: changed test dependencies
# must take effect without a separate manual preparation step.
$imageArgs = @('build', '-t', $image, '-f', (Join-Path $root 'linux\Dockerfile'))
if ($Wayland) { $imageArgs += @('--target', 'wayland') }
if ($Rebuild) { $imageArgs += '--no-cache' }
$imageArgs += $root
& docker @imageArgs
if ($LASTEXITCODE -ne 0) { throw "Образ не собрался" }

if (-not $PytestArgs -or $PytestArgs.Count -eq 0) {
    $PytestArgs = @("tests/unit", "tests/regression", "tests/integration")
}

# After a client crash, remove only this runner's confirmed orphan containers.
$oldContainers = @(docker ps -aq --filter "label=$runnerLabel" --filter "label=$ownerLabel")
foreach ($containerId in $oldContainers) {
    if ($containerId -notmatch '^[0-9a-f]{12,64}$') { continue }
    try {
        $labelJson = docker inspect --format '{{json .Config.Labels}}' $containerId 2>$null
        $labels = $labelJson | ConvertFrom-Json
        $markedPid = [string]$labels.'mda.test-parent-pid'
        $markedStart = [string]$labels.'mda.test-parent-start'
        if ($markedPid -notmatch '^[0-9]+$' -or $markedStart -notmatch '^[0-9]+$') {
            continue
        }
        try {
            $parent = [Diagnostics.Process]::GetProcessById([int]$markedPid)
        } catch [ArgumentException] {
            $parent = $null
        } catch {
            continue
        }
        if ($null -ne $parent) {
            try { $actualStart = $parent.StartTime.ToUniversalTime().Ticks }
            catch { continue }
            if ($actualStart -eq [long]$markedStart) { continue }
        }
        $state = docker inspect --format '{{.State.Status}}' $containerId 2>$null
        if ($state -eq 'running') {
            docker stop --time 5 $containerId | Out-Null
            $state = docker inspect --format '{{.State.Status}}' $containerId 2>$null
        }
        if ($state -in @('exited', 'dead', 'created')) {
            docker rm $containerId 2>$null | Out-Null
        }
    } catch {
        Write-Warning "Осиротевший контейнер не убран: $containerId"
    }
}

Write-Host "== Проверки под Linux ==" -ForegroundColor Cyan
# Часть проверок рисует настоящим шрифтом в отдельном процессе на платформе
# xcb — ей нужен экран. xvfb-run даёт виртуальный. `--init` обязателен:
# без него xvfb-run становится процессом номер 1, не получает сигнал
# готовности от Xvfb и ждёт вечно, так и не запустив pytest.
$containerName = 'mda-linux-test-' + [guid]::NewGuid().ToString('N')
$displayLauncher = if ($Wayland) { 'bash /mda/linux/with_wayland.sh' } else { 'xvfb-run -a' }
$inside = 'set -e; run=/tmp/mda-test; mkdir -p "$run/home" "$run/runtime" "$run/data" "$run/config" "$run/cache" "$run/temp"; chmod 700 "$run/home" "$run/runtime" "$run/data" "$run/config" "$run/cache" "$run/temp"; export HOME="$run/home" XDG_RUNTIME_DIR="$run/runtime" XDG_DATA_HOME="$run/data" XDG_CONFIG_HOME="$run/config" XDG_CACHE_HOME="$run/cache" TMPDIR="$run/temp" TEMP="$run/temp" TMP="$run/temp"; exec ' + $displayLauncher + ' python -m pytest -p no:cacheprovider --basetemp "$run/pytest" "$@"'
$dockerArgs = @(
    'run', '--rm', '--init', '--name', $containerName,
    '--label', $runnerLabel, '--label', $ownerLabel,
    '--label', "mda.test-parent-pid=$ownerPid",
    '--label', "mda.test-parent-start=$ownerStarted",
    '--tmpfs', '/tmp:rw,exec,nosuid,nodev,mode=1777'
)
# Optional pinned React tooling stays under the runner-owned temporary root.
# Forward only this explicit opt-in; host paths and unrelated env stay outside.
if ($env:MDA_REACT_TEST_INSTALL -eq '1') {
    $dockerArgs += @('--env', 'MDA_REACT_TEST_INSTALL=1')
}
$dockerArgs += @('-v', ($root + ':/mda:ro'), $image, 'bash', '-c', $inside, 'mda-test')
$dockerArgs += $PytestArgs
$result = 1
try {
    & docker @dockerArgs
    $result = $LASTEXITCODE
} finally {
    try {
        # `docker run --rm` normally removed it already. Inspecting a missing
        # container with $ErrorActionPreference=Stop produced a false cleanup
        # warning on every successful run.
        $remaining = @(docker ps -aq --filter "name=^/$containerName$")
        if ($remaining.Count -gt 0) {
            $state = docker inspect --format '{{.State.Status}}' $containerName 2>$null
            if ($state -eq 'running') {
                docker stop --time 5 $containerName | Out-Null
                $state = docker inspect --format '{{.State.Status}}' $containerName 2>$null
            }
            if ($state -in @('exited', 'dead', 'created')) {
                docker rm $containerName 2>$null | Out-Null
            }
        }
    } catch {
        Write-Warning "Не удалось убрать тестовый контейнер: $containerName"
    }
}
exit $result
