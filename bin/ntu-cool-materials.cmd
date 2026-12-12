@echo off
rem Replaces pip's generated exe, which Windows Application Control blocks as unsigned.
setlocal
set "PY=%~dp0python.exe"
if not exist "%PY%" set "PY=%~dp0..\python.exe"
rem User installs have no python.exe nearby: use the one pip wrote in the script's #! line.
if not exist "%PY%" set /p PY=<"%~dpn0"
if "%PY:~0,2%"=="#!" set "PY=%PY:~2%"
if not exist "%PY%" set "PY=python"
"%PY%" -P "%~dpn0" %*
