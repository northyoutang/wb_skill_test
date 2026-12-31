@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONUTF8=1"
if not exist ".wbvenv\Scripts\python.exe" (
  echo Run install.bat first.
  pause
  exit /b 1
)
.wbvenv\Scripts\python.exe -B -u board.py submit-completed
set "rc=%errorlevel%"
pause
exit /b %rc%
