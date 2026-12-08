@echo off
rem Sonar setup. Double-click to install Sonar for your account, or to update it.
rem Uninstall.cmd removes it again.
rem Sonar brings its own Python: setup downloads Python's official ZIP from python.org,
rem checks it against python.org's checksum below, and unpacks it inside Sonar's folder.
rem Nothing else on the PC changes, and no administrator rights are needed.
setlocal EnableExtensions DisableDelayedExpansion
title Sonar setup
set "HERE=%~dp0"
set "SONAR=%LOCALAPPDATA%\Programs\Sonar"
set "PYDIR=%SONAR%\python"
set "PY=%PYDIR%\python.exe"

rem The Python every copy of Sonar runs on, and python.org's SHA-256 for each build of it
rem (from https://www.python.org/ftp/python/index-windows.json).
set "PYVER=3.15.2"
set "PYZIP=python-%PYVER%-amd64.zip"
set "PYSHA=d6da9c33a32cf111e1d52b91392c83ea6a808545b646e0557f66cb6d9ee76785"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" (
  set "PYZIP=python-%PYVER%-arm64.zip"
  set "PYSHA=0dcecbb1ae24ff604cb89c761ff881e87575771525135e12eef6982f5dac054b"
)
if /i "%PROCESSOR_ARCHITECTURE%"=="x86" if not defined PROCESSOR_ARCHITEW6432 (
  set "PYZIP=python-%PYVER%-win32.zip"
  set "PYSHA=09427ba3398e3f318f4f3d865da897d0930ed55df4733973cb89a697742ca335"
)

echo.
echo   Sonar setup
echo.
call :check_python
if not defined PYOK call :get_python
if not defined PYOK goto :failed
"%PY%" "%HERE%src\sonar_setup.py" install
if errorlevel 1 goto :failed
echo.
echo   This window closes by itself in a few seconds.
timeout /t 15 >nul 2>nul
exit /b 0

:check_python
rem PYOK when Sonar's own Python is there, is the right version, and has tkinter.
set "PYOK="
if exist "%PY%" "%PY%" -c "import sys, tkinter; sys.exit(sys.version.split()[0] != '%PYVER%')" >nul 2>nul && set "PYOK=1"
exit /b 0

:get_python
set "ZIP=%TEMP%\%PYZIP%"
echo   Downloading Python %PYVER% for Sonar from python.org, about 37 MB...
"%SystemRoot%\System32\curl.exe" -fL --retry 2 --progress-bar -o "%ZIP%" "https://www.python.org/ftp/python/%PYVER%/%PYZIP%"
if errorlevel 1 (
  echo   The download failed. Check the internet connection and run Setup again.
  exit /b 0
)
rem Used only if it is exactly the file python.org published.
powershell.exe -NoProfile -NonInteractive -Command "if ((Get-FileHash -LiteralPath $env:ZIP -Algorithm SHA256).Hash -eq $env:PYSHA) { exit 0 } else { exit 1 }"
if errorlevel 1 (
  echo   The download does not match python.org's checksum, so setup did not use it.
  del "%ZIP%" >nul 2>nul
  exit /b 0
)
echo   Unpacking Python...
rd /s /q "%PYDIR%.new" >nul 2>nul
mkdir "%PYDIR%.new"
"%SystemRoot%\System32\tar.exe" -xf "%ZIP%" -C "%PYDIR%.new"
set "RC=%ERRORLEVEL%"
del "%ZIP%" >nul 2>nul
if not "%RC%"=="0" (
  echo   Python could not be unpacked.
  rd /s /q "%PYDIR%.new" >nul 2>nul
  exit /b 0
)
rem An older Python of Sonar's is renamed first: that fails, and changes nothing,
rem while a Sonar window still runs from it.
rd /s /q "%PYDIR%.old" >nul 2>nul
if exist "%PYDIR%" ren "%PYDIR%" python.old >nul 2>nul
if exist "%PYDIR%" goto :python_in_use
move "%PYDIR%.new" "%PYDIR%" >nul
rd /s /q "%PYDIR%.old" >nul 2>nul
call :check_python
if not defined PYOK echo   The unpacked Python does not start.
exit /b 0

:python_in_use
echo   A Sonar window is open, so its Python cannot be replaced. Close Sonar and run
echo   Setup again.
rd /s /q "%PYDIR%.new" >nul 2>nul
exit /b 0

:failed
echo.
echo   Setup did not finish. The lines above say what went wrong.
echo.
pause
exit /b 1
