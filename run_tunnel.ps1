Set-Location 'D:\RP Automations\GC Penidng'
while ($true) { & 'D:\RP Automations\GC Penidng\tools\cloudflared.exe' tunnel --url http://localhost:8000 *>> 'D:\RP Automations\GC Penidng\tunnel.log'; Start-Sleep 10 }
