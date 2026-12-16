@echo off
rem ============================================================
rem  Payment Clearing matcher (Oracle EBS TEST) - start the server
rem  Double-click this file. It opens the server in its own window.
rem  The server refuses to start unless ORA_DSN reaches the TEST database.
rem  To stop the server: double-click stop.bat (or close that window).
rem ============================================================
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
set "URL=http://127.0.0.1:8000"
set "PORT=8000"

if not exist "%PY%" (
    echo The Python environment .venv was not found.
    echo Set it up once, as described in README.md:
    echo     py -3.12 -m venv .venv
    echo     .venv\Scripts\python -m pip install -r matcher\requirements-dev.txt
    pause
    exit /b 1
)

cd matcher

rem --- Already running?
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
    echo Something is already listening on port %PORT% - the server is probably running.
    exit /b 0
)

rem --- First run: bank secrets (then fill in the Oracle settings in .env)
if not exist "..\.env" (
    echo Creating .env with new bank secrets...
    "%PY%" -m app.manage make-env || goto :failed
    echo Now fill in the ORA_ settings in .env and run start.bat again.
    pause
    exit /b 1
)

rem --- Start the server in its own window (only reachable from this computer)
echo Starting the server...
rem     cmd /k keeps the window open, so a refusal to start can be read there
start "Payment Clearing server" cmd /k ""%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port %PORT%"

rem --- Wait up to 30 seconds until it answers
powershell -NoProfile -Command "for ($i=0; $i -lt 30; $i++) { try { if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '%URL%/health').StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep 1 }; exit 1"
if errorlevel 1 (
    echo The server did not start. Look at the "Payment Clearing server" window for the error
    echo (for example: REFUSING TO START, ORA_DSN is not the TEST database^).
    pause
    exit /b 1
)

echo Server is running: webhooks at %URL%/webhooks/BANK, status at %URL%/health
echo Every request and decision is logged in the "Payment Clearing server" window.
echo To stop it: double-click stop.bat
exit /b 0

:failed
echo Setup failed - see the message above.
pause
exit /b 1
