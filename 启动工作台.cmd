@echo off
setlocal
chcp 65001 > nul
"%~dp0.venv\Scripts\python.exe" -I -B -X utf8 "%~dp0.deployment\start-local-viewer.py"
if errorlevel 1 pause
