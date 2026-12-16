@echo off
setlocal
set "PORT=8765"
set "URL=http://127.0.0.1:%PORT%"
set "DIR=%~dp0"

powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing '%URL%/api/health' -TimeoutSec 1; exit 0 } catch { exit 1 }"
if %errorlevel%==0 (
    echo Canli izleyici zaten calisiyor: %URL%
    start "" "%URL%"
    exit /b 0
)

echo agy-lens canli izleyici baslatiliyor: %URL%
"%DIR%.venv\Scripts\python.exe" "%DIR%viewer.py" --open
