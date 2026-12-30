@echo off
cd /d "%~dp0"
chcp 65001 >nul
node WB700.cjs --check-progress
set "rc=%errorlevel%"
if not "%rc%"=="0" if exist ".wbvenv\Scripts\python.exe" .wbvenv\Scripts\python.exe -B -X utf8 wb_log_status.py
pause
exit /b %rc%
