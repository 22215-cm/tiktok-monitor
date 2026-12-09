@echo off
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | Where-Object { $_.CommandLine -like '*monitor.pyw*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
echo Monitor stopped (if it was running).
pause
