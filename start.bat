@echo off
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
if not exist ".wbvenv\Scripts\python.exe" (
  echo Please run install.bat first.
  pause
  exit /b 1
)
node WB700.cjs --check-skills || (
  pause
  exit /b 1
)
if exist WB.stop del WB.stop
type "startup.txt"
.wbvenv\Scripts\python.exe -u wb.py >> run.log 2>&1
set "runner_rc=%errorlevel%"
if not "%runner_rc%"=="0" powershell.exe -NoProfile -Command "Get-Content -LiteralPath 'run.log' -Encoding UTF8 -Tail 4"
node WB700.cjs >> run.log 2>&1
echo Runner stopped. See run.log and WB700-live.csv.
pause
exit /b %runner_rc%
