@echo off
REM Start GC Follow-up app (double-click this file)
cd /d "%~dp0"
set PYTHONUTF8=1
python -m uvicorn main:app --host 0.0.0.0 --port 8000
pause
