@echo off
title GC Follow-up - Outside Access Link
echo Starting secure link... keep this window open. The https://....trycloudflare.com link appears below.
"%~dp0tools\cloudflared.exe" tunnel --url http://localhost:8000
pause
