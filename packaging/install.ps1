# Per-user install (no administrator rights needed):
#   powershell -ExecutionPolicy Bypass -File install.ps1
# Copies this folder to %LOCALAPPDATA%\Programs\JARVIS and adds Start Menu (and optional desktop) shortcuts.
# Your data (settings, .env, memory database, logs, models) lives in %LOCALAPPDATA%\JARVIS and is kept
# across reinstalls and upgrades.
param([switch]$Desktop)
$ErrorActionPreference = "Stop"
$src = $PSScriptRoot
$dest = Join-Path $env:LOCALAPPDATA "Programs\JARVIS"
if (-not (Test-Path (Join-Path $src "JARVIS.exe"))) { throw "Run this script from the unzipped JARVIS folder." }

Get-Process JARVIS -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$dest*" } | ForEach-Object {
    throw "JARVIS is running. Quit it (tray icon > Quit) and run the installer again."
}
if ((Resolve-Path $src).Path -ne $dest) {
    if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
    New-Item -ItemType Directory -Force $dest | Out-Null
    Copy-Item (Join-Path $src "*") $dest -Recurse -Force
}

$shell = New-Object -ComObject WScript.Shell
$targets = @([Environment]::GetFolderPath("Programs"))
if ($Desktop) { $targets += [Environment]::GetFolderPath("Desktop") }
foreach ($folder in $targets) {
    $lnk = $shell.CreateShortcut((Join-Path $folder "JARVIS.lnk"))
    $lnk.TargetPath = Join-Path $dest "JARVIS.exe"
    $lnk.WorkingDirectory = $dest
    $lnk.IconLocation = (Join-Path $dest "JARVIS.exe") + ",0"
    $lnk.Description = "JARVIS personal AI assistant"
    $lnk.Save()
}
Write-Host "Installed to $dest"
Write-Host "Start JARVIS from the Start Menu. Your data folder: $(Join-Path $env:LOCALAPPDATA 'JARVIS')"
