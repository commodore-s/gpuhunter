# Builds dist\GPUHunter.exe - a single file, no install needed.
# Usage (from this folder):   powershell -ExecutionPolicy Bypass -File build.ps1
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

if (-not (Test-Path .venv)) { python -m venv .venv }
.\.venv\Scripts\python.exe -m pip install --quiet -r requirements.txt

# Never ship a build that fails the offline tests.
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .
if ($LASTEXITCODE -ne 0) { throw 'Tests failed - not building.' }

if (Get-Process GPUHunter -ErrorAction SilentlyContinue) {
    throw 'GPU Hunter is running - close it first (the old exe is locked while it runs).'
}
$started = Get-Date

# --collect-data customtkinter : its theme/asset files must ship inside the exe
# --add-data config.json       : default stores + watchlist, copied to %APPDATA%\GPUHunter on first run
# Playwright's driver (Node) ships inside the exe via Playwright's own PyInstaller hook;
# the Chromium browser itself is NOT bundled - the app downloads it on first check.
.\.venv\Scripts\pyinstaller.exe --noconfirm --clean --onefile --windowed `
    --name GPUHunter `
    --collect-data customtkinter `
    --add-data "config.json;." `
    --icon assets\icon.ico `
    --add-data "assets\icon.ico;assets" `
    --exclude-module numpy --exclude-module PIL `
    app.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed (exit code $LASTEXITCODE)." }

$exe = Get-Item dist\GPUHunter.exe
if ($exe.LastWriteTime -lt $started) { throw 'dist\GPUHunter.exe was not replaced - build failed.' }
"Built $($exe.FullName)  ($([math]::Round($exe.Length / 1MB, 1)) MB)"
