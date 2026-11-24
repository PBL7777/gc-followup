Set-Location 'D:\RP Automations\GC Penidng'
$env:PYTHONUTF8='1'
while ($true) { & 'C:\Python314\python.exe' -m uvicorn main:app --host 0.0.0.0 --port 8000 *>> 'D:\RP Automations\GC Penidng\server.log'; Start-Sleep 5 }
