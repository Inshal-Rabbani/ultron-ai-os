# Remove the JARVIS program and shortcuts:  powershell -ExecutionPolicy Bypass -File uninstall.ps1
# Your data in %LOCALAPPDATA%\JARVIS is kept unless you pass -RemoveData
# (it holds your settings, API key, memories and audit log).
param([switch]$RemoveData)
$ErrorActionPreference = "Stop"
$dest = Join-Path $env:LOCALAPPDATA "Programs\JARVIS"
Get-Process JARVIS -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$dest*" } | ForEach-Object {
    throw "JARVIS is running. Quit it first."
}
foreach ($folder in @([Environment]::GetFolderPath("Programs"), [Environment]::GetFolderPath("Desktop"),
                     [Environment]::GetFolderPath("Startup"))) {
    $lnk = Join-Path $folder "JARVIS.lnk"
    if (Test-Path $lnk) { Remove-Item $lnk -Force }
}
# The script may be running from inside $dest; remove it after this process exits.
Start-Process powershell -WindowStyle Hidden -ArgumentList "-NoProfile", "-Command",
    "Start-Sleep 2; Remove-Item -LiteralPath '$dest' -Recurse -Force -ErrorAction SilentlyContinue"
if ($RemoveData) {
    Remove-Item (Join-Path $env:LOCALAPPDATA "JARVIS") -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "Removed JARVIS and its data."
} else {
    Write-Host "Removed JARVIS. Your data was kept in $(Join-Path $env:LOCALAPPDATA 'JARVIS')."
}
