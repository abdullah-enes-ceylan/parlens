@echo off
rem Parlens servisi (canli izleyici + ortak odalar), Claude Desktop'tan bagimsiz.
rem Cift tikla: servis kapaliysa arka planda baslatir ve tarayicida acar;
rem aciksa ne yapmak istedigini sorar. Komut satirindan: start / stop / restart / status.
setlocal
set "DIR=%~dp0"
set "PY=%DIR%.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo Python bulunamadi: %PY%
    echo Bu dosya Parlens'in kurulu oldugu klasorde ^(.venv'in yaninda^) olmali.
    pause
    exit /b 1
)
if not defined PARLENS_CONFIG if exist "%DIR%config.json" set "PARLENS_CONFIG=%DIR%config.json"

if "%~1"=="" goto menu
"%PY%" -m parlens service %*
exit /b %errorlevel%

:menu
"%PY%" -m parlens service status >nul 2>&1
if errorlevel 1 (
    "%PY%" -m parlens service start --open
    if errorlevel 1 pause
    exit /b
)

"%PY%" -m parlens service status
echo.
echo   1  Tarayicida ac
echo   2  Yeniden baslat
echo   3  Durdur
echo   4  Cik
choice /c 1234 /n /m "Secim [1-4]: "
if errorlevel 4 exit /b 0
if errorlevel 3 (
    "%PY%" -m parlens service stop
    timeout /t 3 >nul
    exit /b
)
if errorlevel 2 (
    "%PY%" -m parlens service restart --open
    if errorlevel 1 pause
    exit /b
)
"%PY%" -m parlens service start --open
exit /b
