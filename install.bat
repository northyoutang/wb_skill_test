@echo off
cd /d "%~dp0"
node --version || goto fail
py -3.13 -m venv .wbvenv || python -m venv .wbvenv || goto fail
.wbvenv\Scripts\python.exe -m pip install -r requirements.txt || goto fail
.wbvenv\Scripts\python.exe -c "import uiautomation,win32gui" || goto fail
node WB700.cjs --test || goto fail
echo Ready. Check identity with check-skillboard.bat. start.bat resets the batch.
pause
exit /b
:fail
echo Setup failed. Check Python, Node.js and network.
pause
