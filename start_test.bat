@echo off
REM TEST COPY - runs only on THIS PC at http://localhost:8001 (not visible on the network).
REM config.py has the TEST COPY block at the end: no mail, no Teams, no Plum writes.
title GC Follow-up TEST (localhost:8001)
cd /d "%~dp0"
set PYTHONUTF8=1
echo TEST COPY: open http://localhost:8001   (Ctrl+C to stop)
python -m uvicorn main:app --host 127.0.0.1 --port 8001
pause
