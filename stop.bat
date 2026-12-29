@echo off
REM Stops the server, also when it runs without a window
set "START_BAT=%~dp0start.bat"
powershell -NoProfile -Command "$p = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'cmd.exe' -and $_.CommandLine -and $_.CommandLine.IndexOf($env:START_BAT, [StringComparison]::OrdinalIgnoreCase) -ge 0 }); if ($p) { $p | ForEach-Object { taskkill /PID $_.ProcessId /T /F | Out-Null }; 'Server stopped.' } else { 'The server is not running.' }"
timeout /t 3 >nul
