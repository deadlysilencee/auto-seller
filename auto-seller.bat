@echo off
rem Starts AutoSeller. Windows Terminal shows sharp pictures, so it is used if it is installed.
title AutoSeller
cd /d "%~dp0"

rem Windows gives batch files no icon of their own, so make a shortcut that has one.
set "LAUNCHER=%~f0"
if exist assets\autoseller.ico if not exist AutoSeller.lnk powershell -NoProfile -Command "$q = [char]34; $link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $PWD 'AutoSeller.lnk')); $link.TargetPath = $env:ComSpec; $link.Arguments = '/c ' + $q + $q + $env:LAUNCHER + $q + $q; $link.WorkingDirectory = $PWD.Path; $link.IconLocation = Join-Path $PWD 'assets\autoseller.ico'; $link.Description = 'Start AutoSeller'; $link.Save()" >nul 2>nul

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
