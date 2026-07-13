[CmdletBinding()]
param(
    [string]$Python = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

if (-not (Test-Path -LiteralPath $Python)) {
    $Python = "python"
}

if (-not (Test-Path -LiteralPath ".venv\Scripts\python.exe")) {
    & $Python -m venv .venv
}

& ".venv\Scripts\python.exe" -m pip install --upgrade pip
& ".venv\Scripts\python.exe" -m pip install -e ".[dev]"

if (-not $SkipTests) {
    & ".venv\Scripts\python.exe" -m pytest
}

& ".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean SpotifyPlaylistExporter.spec
Write-Host "Built: $ProjectRoot\dist\SpotifyPlaylistExporter.exe"
