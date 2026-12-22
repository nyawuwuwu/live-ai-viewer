@echo off
setlocal
chcp 65001 > nul
if exist "%~dp0runtime\python\python.exe" (
    "%~dp0runtime\python\python.exe" -I -B -X utf8 "%~dp0.deployment\start-local-viewer.py"
) else (
    "%~dp0.venv\Scripts\python.exe" -I -B -X utf8 "%~dp0.deployment\start-local-viewer.py"
)
if errorlevel 1 pause
