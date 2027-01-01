@echo off
rem Starts AutoSeller. Windows Terminal shows sharp pictures, so it is used if it is installed.
title AutoSeller
cd /d "%~dp0"

if "%~1"=="here" goto run
if defined WT_SESSION goto run
if defined TERM_PROGRAM goto run
where /q wt.exe || goto run
start "" wt.exe --title AutoSeller --suppressApplicationTitle -d "%~dp0." cmd /c ".\%~nx0" here
exit /b

:run
set "PYTHON="
for %%p in ("python" "py -3") do if not defined PYTHON (
    %%~p -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul && set "PYTHON=%%~p"
)
if not defined PYTHON (
    echo AutoSeller needs Python 3.11 or newer: https://www.python.org/downloads/
    echo Turn on "Add python.exe to PATH" in the installer, then start this file again.
    pause
    exit /b 1
)

%PYTHON% -c "import sys; from importlib.util import find_spec; sys.exit(None in map(find_spec, sys.argv[1:]))" aioconsole aiohttp discord pypresence rgbprint
if errorlevel 1 (
    echo Installing the packages AutoSeller needs. This happens only once.
    %PYTHON% -m pip install -r requirements.txt || (pause & exit /b 1)
)

rem The empty goto ends the batch file, so that Ctrl+C does not ask "Terminate batch job?" after AutoSeller has closed.
(goto) 2>nul & %PYTHON% main.py || pause
