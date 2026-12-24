@echo off
rem Parlens service: the live viewer and the shared rooms, independent of Claude Desktop.
rem Double-click: starts the service in the background and opens the viewer; if it is
rem already running, offers to open, restart or stop it.
rem From a console: Parlens-Service.bat start ^| stop ^| restart ^| status
rem To start it at every login: Parlens-Service.bat autostart (and autostart --remove)
setlocal
set "DIR=%~dp0"
set "PY=%DIR%.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo Python was not found at:
    echo   %PY%
    echo.
    echo Keep this file in the Parlens install folder, next to its .venv folder.
    echo.
    pause
    exit /b 1
)
if not defined PARLENS_CONFIG if exist "%DIR%config.json" set "PARLENS_CONFIG=%DIR%config.json"

if "%~1"=="" goto menu
set "SUB=service"
if /i "%~1"=="autostart" set "SUB="
"%PY%" -m parlens %SUB% %*
exit /b %errorlevel%

:menu
"%PY%" -m parlens service status >nul 2>&1
if errorlevel 1 (
    echo Starting the Parlens service...
    "%PY%" -m parlens service start --open
    if errorlevel 1 goto failed
    exit /b
)

"%PY%" -m parlens service status
echo.
echo   1  Open the viewer
echo   2  Restart the service
echo   3  Stop the service
echo   4  Close this window
echo.
choice /c 1234 /n /m "Choose 1-4: "
if errorlevel 4 exit /b 0
if errorlevel 3 (
    "%PY%" -m parlens service stop
    timeout /t 3 >nul
    exit /b
)
if errorlevel 2 (
    "%PY%" -m parlens service restart --open
    if errorlevel 1 goto failed
    exit /b
)
"%PY%" -m parlens service start --open
exit /b

:failed
echo.
pause
exit /b 1
