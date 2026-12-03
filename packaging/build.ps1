# Build the Windows package:  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
# Produces dist\JARVIS\ (one-folder app) and dist\JARVIS-1.0.0-win64.zip.
# Run the tests first; the build stops if they fail.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"

Write-Host "[1/4] Tests"
& $py -m pytest tests -q --no-header -p no:cacheprovider
if ($LASTEXITCODE -ne 0) { throw "Tests failed; not building." }

Write-Host "[2/4] Icon"
& $py packaging\make_icon.py

Write-Host "[3/4] PyInstaller"
& $py -m PyInstaller packaging\jarvis.spec --noconfirm --clean --distpath dist --workpath build
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }
Copy-Item packaging\install.ps1, packaging\uninstall.ps1 dist\JARVIS\ -Force
Copy-Item README.md, SECURITY.md dist\JARVIS\ -Force -ErrorAction SilentlyContinue

Write-Host "[4/4] Zip"
$zip = "dist\JARVIS-1.0.0-win64.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path dist\JARVIS -DestinationPath $zip -CompressionLevel Optimal
Write-Host "Done: dist\JARVIS\JARVIS.exe and $zip"
