@echo off
rem Removes Sonar from this PC: the program and the Python inside its folder, its Start
rem menu entry and Ctrl+Alt+F, the right-click entry, its scheduled task, and its file
rem index, snapshots and Clean room recordings. Nothing outside Sonar is touched.
rem Double-click it, or use Settings, Apps, Installed apps, Sonar, Uninstall.
setlocal EnableExtensions DisableDelayedExpansion
title Remove Sonar

rem Runs from a copy in TEMP, so Sonar's folder, and this file with it, can be deleted.
if /i "%~1"=="--from-temp" goto :main
copy /y "%~f0" "%TEMP%\sonar-uninstall.cmd" >nul
"%TEMP%\sonar-uninstall.cmd" --from-temp %1

:main
cd /d "%TEMP%"
set "SONAR=%LOCALAPPDATA%\Programs\Sonar"
echo.
echo   Remove Sonar
echo.
if not exist "%SONAR%\src\sonar_setup.py" goto :not_installed
if not exist "%SONAR%\python\python.exe" goto :no_python
echo   This removes Sonar and the Python inside its folder, its shortcuts, its file
echo   index, snapshots and Clean room recordings.
if /i "%~2"=="/yes" goto :remove
echo.
echo   Press any key to remove Sonar, or close this window to stop.
pause >nul

:remove
echo.
"%SONAR%\python\python.exe" "%SONAR%\src\sonar_setup.py" uninstall
if errorlevel 1 goto :failed
rem Sonar's Python has exited now, so its folder can go too.
rd /s /q "%SONAR%" >nul 2>nul
if exist "%SONAR%" goto :folder_left
echo   Deleted %SONAR%
echo.
echo   Sonar is removed.
goto :end

:not_installed
echo   Sonar is not installed for this account, so there is nothing to remove.
goto :end

:no_python
echo   Sonar's own Python is missing from %SONAR%
echo   Run Setup.cmd once to repair Sonar, then run Uninstall again.
goto :end

:folder_left
echo   Part of %SONAR% could not be deleted.
echo   Restart the PC, then delete that folder.
goto :end

:failed
echo.
echo   Sonar was not removed completely. The lines above say what went wrong.

:end
echo.
pause
(goto) 2>nul & del "%~f0"
