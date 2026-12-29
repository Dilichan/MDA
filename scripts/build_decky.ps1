[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$Version
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$plugin = Join-Path $root "linux\decky"
$output = Join-Path $root "linux\builds\MDA.zip"
$python = Join-Path $root ".venv\Scripts\python.exe"

Push-Location $plugin
try {
    corepack pnpm@9.15.9 install --frozen-lockfile
    if ($LASTEXITCODE -ne 0) { throw "Зависимости Decky не установлены" }
    corepack pnpm@9.15.9 run typecheck
    if ($LASTEXITCODE -ne 0) { throw "Типы Decky не прошли" }
    corepack pnpm@9.15.9 run build
    if ($LASTEXITCODE -ne 0) { throw "Frontend Decky не собрался" }
} finally {
    Pop-Location
}

& $python (Join-Path $plugin "build_plugin.py") --output $output --version $Version
if ($LASTEXITCODE -ne 0) { throw "Архив Decky не собрался" }
Write-Host "Decky-сборка: MDA.zip" -ForegroundColor Green
