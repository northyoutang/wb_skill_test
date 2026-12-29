@echo off
cd /d "%~dp0"
chcp 65001 >nul
node WB700.cjs --handoff
set "rc=%errorlevel%"
pause
exit /b %rc%
