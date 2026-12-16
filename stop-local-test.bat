@echo off
rem Stops only the LOCAL test server on port 8001 (python running local-test\serve.py). Nothing else is touched.
setlocal
set "PORT=8001"
powershell -NoProfile -Command ^
  "$pids = Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique;" ^
  "if (-not $pids) { Write-Host 'The local test server is not running.'; exit 0 };" ^
  "foreach ($p in $pids) {" ^
  "  $proc = Get-CimInstance Win32_Process -Filter \"ProcessId=$p\";" ^
  "  if ($proc -and $proc.CommandLine -like '*serve.py*') { Stop-Process -Id $p -Force; Write-Host 'Local test server stopped.' }" ^
  "  else { Write-Host \"Port %PORT% is used by another program (PID $p); not stopping it.\" }" ^
  "}"
timeout /t 3 >nul
exit /b 0
