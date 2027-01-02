@echo off
setlocal enabledelayedexpansion
title Telegram Stremio Server
cd /d "%~dp0"
set PYTHONUNBUFFERED=1

echo === Telegram Stremio Server ===
echo.

REM The first start: installs what is missing and asks for the settings
if not exist "%~dp0config.env" (
    if "%~1"=="hidden" exit /b 1
    call :Setup
    if not exist "%~dp0config.env" (
        echo.
        pause
        exit /b 1
    )
    echo The server starts. Open http://127.0.0.1:8000 in your browser and log in as admin.
    echo.
)

REM After an update the new version may need other packages. Without internet the old ones are tried.
if exist "%~dp0.venv\Scripts\python.exe" (
    set "old="
    for %%f in (requirements.txt constraints.txt) do fc /b "%%f" ".venv\%%f" >nul 2>nul || set "old=1"
    if defined old call :Install
)

:StartServer
REM 1. Check if virtual environment python exists
if exist "%~dp0.venv\Scripts\python.exe" (
    echo [INFO] Using virtual environment Python...
    "%~dp0.venv\Scripts\python.exe" -m Backend
    goto :ServerEnd
)

REM 2. Check standard python command
python --version >nul 2>nul
if !errorlevel! equ 0 (
    echo [INFO] Running server with system Python...
    python -m Backend
    goto :ServerEnd
)

REM 3. Check py launcher
py -3 --version >nul 2>nul
if !errorlevel! equ 0 (
    echo [INFO] Running server with py -3...
    py -3 -m Backend
    goto :ServerEnd
)

REM 4. Check explicit Windows Python installation paths
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
    echo [INFO] Found Python 3.13 in AppData...
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" -m Backend
    goto :ServerEnd
)
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    echo [INFO] Found Python 3.12 in AppData...
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" -m Backend
    goto :ServerEnd
)
if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" (
    echo [INFO] Found Python 3.11 in AppData...
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" -m Backend
    goto :ServerEnd
)
if exist "C:\Python313\python.exe" (
    echo [INFO] Found Python 3.13 in C:\Python313...
    "C:\Python313\python.exe" -m Backend
    goto :ServerEnd
)
if exist "C:\Python312\python.exe" (
    echo [INFO] Found Python 3.12 in C:\Python312...
    "C:\Python312\python.exe" -m Backend
    goto :ServerEnd
)
if exist "C:\Program Files\Python313\python.exe" (
    echo [INFO] Found Python 3.13 in Program Files...
    "C:\Program Files\Python313\python.exe" -m Backend
    goto :ServerEnd
)
if exist "C:\Program Files\Python312\python.exe" (
    echo [INFO] Found Python 3.12 in Program Files...
    "C:\Program Files\Python312\python.exe" -m Backend
    goto :ServerEnd
)

echo [ERROR] Python was not found on your system!
echo Please install Python 3.11, 3.12 or 3.13 from https://www.python.org/downloads/
echo Make sure to check "Add Python to PATH" during installation.
echo.

:ServerEnd
set "code=!errorlevel!"
REM 42 = Restart was pressed in the web page (see Backend\__main__.py)
if !code! equ 42 (
    echo.
    echo === Restarting ===
    echo.
    goto :StartServer
)
REM "start.bat hidden" runs at Windows sign-in, without a window: the internet or
REM MongoDB may not be ready yet, so a failed start is tried again for a while
if "%~1"=="hidden" (
    set /a tries+=1
    if !code! neq 0 if !tries! lss 20 (
        ping -n 16 127.0.0.1 >nul
        goto :StartServer
    )
    exit /b !code!
)
echo.
echo === Server stopped ===
echo.
pause
exit /b 0


:Setup
call :FindPython
if not defined py (
    echo Python is missing. Installing it...
    winget install -e --id Python.Python.3.13 --accept-package-agreements --accept-source-agreements
    call :FindPython
)
if not defined py (
    echo [ERROR] Python could not be installed. Get Python 3.13 from https://www.python.org/downloads/ and start this again.
    exit /b 1
)
if not exist "%~dp0.venv\Scripts\python.exe" %py% -m venv "%~dp0.venv"
call :Install
if errorlevel 1 exit /b 1
"%~dp0.venv\Scripts\python.exe" configure.py
exit /b


:Install
echo Installing the parts of the server. This takes a minute or two...
REM One package does not install on Windows without this
set PYTHONUTF8=1
"%~dp0.venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt -c constraints.txt
if errorlevel 1 (
    echo [ERROR] The parts could not be installed. Check the internet connection and start this again.
    exit /b 1
)
set "PYTHONUTF8="
copy /y requirements.txt .venv >nul
copy /y constraints.txt .venv >nul
exit /b 0


REM Sets py to a Python that the packages are made for. A Python installed just now is not in PATH yet.
:FindPython
set "py="
set "PATH=%LOCALAPPDATA%\Programs\Python\Python313;%LOCALAPPDATA%\Programs\Python\Launcher;%PATH%"
for %%p in ("py -3.13" "py -3.12" "py -3.11" "python") do if not defined py (
    %%~p -c "import sys; sys.exit(not (3, 11) <= sys.version_info < (3, 14))" >nul 2>nul
    if !errorlevel! equ 0 set "py=%%~p"
)
exit /b
