@echo off
rem ============================================================
rem  LOCAL copy of the hosted test environment (MySQL, no Oracle)
rem  http://127.0.0.1:8001/collections  - runs passenger_wsgi.py like the server.
rem  Runs next to the Oracle server (start.bat, port 8000) without touching it.
rem  Stop: stop-local-test.bat (or close its window).
rem ============================================================
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
set "PORT=8001"
set "URL=http://127.0.0.1:%PORT%/collections"

if not exist "local-test\.env" (
    echo Not set up yet: run setup-local-test.bat first.
    pause
    exit /b 1
)

powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
    echo Something is already listening on port %PORT% - the local test server is probably running.
    exit /b 0
)

echo Starting the local test server...
start "Payment Clearing LOCAL TEST (MySQL)" cmd /k ""%PY%" "%~dp0local-test\serve.py""

powershell -NoProfile -Command "for ($i=0; $i -lt 30; $i++) { try { if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '%URL%/health').StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep 1 }; exit 1"
if errorlevel 1 (
    echo The server did not answer ok. Look at the "Payment Clearing LOCAL TEST" window,
    echo or run: local-test\run.bat log
    pause
    exit /b 1
)
echo Running: %URL%/health  -  webhooks at %URL%/webhooks/BANK
echo Postman: environment "Payment Clearing - LOCAL TEST (MySQL)"; secrets: local-test\run.bat secrets
exit /b 0
