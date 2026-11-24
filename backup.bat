@echo off
rem Backup of the GC Follow-up app to OneDrive (database + code + config). Also scheduled daily.
cd /d "%~dp0"
C:\Python314\python.exe backup.py
if "%1"=="" pause
