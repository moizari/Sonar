@echo off
rem Runs src\filesearch.py. Uses the py launcher when it is installed, else python on PATH.
setlocal
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% "%~dp0src\filesearch.py" %*
