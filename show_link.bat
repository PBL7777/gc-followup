@echo off
powershell -NoProfile -Command "Select-String -Path '%~dp0tunnel.log' -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com' | Select-Object -Last 1 | ForEach-Object { $_.Matches[0].Value }"
pause
