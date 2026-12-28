@echo off
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
if not exist ".wbvenv\Scripts\python.exe" (
  echo Please run install.bat first.
  pause
  exit /b 1
)
echo Checking WorkBuddy. No tasks will be sent.
.wbvenv\Scripts\python.exe -B wb_window.py
set "check_rc=%errorlevel%"
pause
exit /b %check_rc%
