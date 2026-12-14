@echo off
rem ============================================================
rem  Payment Clearing prototype - stop the server
rem  Stops only the Payment Clearing server listening on port 8000
rem  (a python process running app.main:app). Nothing else is touched.
rem ============================================================
setlocal
set "PORT=8000"

powershell -NoProfile -Command ^
  "$pids = Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique;" ^
  "if (-not $pids) { Write-Host 'The server is not running.'; exit 0 };" ^
  "$stopped = 0;" ^
  "foreach ($p in $pids) {" ^
  "  $proc = Get-CimInstance Win32_Process -Filter \"ProcessId=$p\";" ^
  "  if ($proc -and $proc.CommandLine -like '*app.main:app*') { Stop-Process -Id $p -Force; $stopped++ }" ^
  "  else { Write-Host \"Port %PORT% is used by another program (PID $p); not stopping it.\" }" ^
  "};" ^
  "if ($stopped) { Write-Host 'Payment Clearing server stopped.' }"

if not defined APC_NO_PAUSE timeout /t 3 >nul
exit /b 0
