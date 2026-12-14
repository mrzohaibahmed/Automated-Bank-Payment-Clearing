@echo off
rem ============================================================
rem  Payment Clearing prototype - start the server
rem  Double-click this file. It opens the server in its own window
rem  and then opens http://127.0.0.1:8000 in your browser.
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

rem --- Already running? Then just open the browser.
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
    echo Something is already listening on port %PORT% - the server is probably running.
    if not defined APC_NO_BROWSER start "" "%URL%"
    exit /b 0
)

rem --- First run: bank secrets and database
if not exist "..\.env" (
    echo Creating .env with new bank secrets...
    "%PY%" -m app.manage make-env || goto :failed
)
if not exist "..\db\dev.sqlite" (
    echo Creating the database from the seed data...
    "%PY%" -m app.manage reset-db || goto :failed
)

rem --- Remind about logins if there are none
"%PY%" -c "from app import db; c=db.connect(); n=c.execute('SELECT COUNT(*) FROM users').fetchone()[0]; c.close(); raise SystemExit(0 if n else 3)"
if %errorlevel%==3 (
    echo.
    echo NOTE: there are no logins yet. Create one in another window with:
    echo     cd matcher
    echo     ..\.venv\Scripts\python -m app.manage create-user yourname --role APPROVER --name "Your Name"
    echo.
)

rem --- Start the server in its own window (only reachable from this computer)
echo Starting the server...
start "Payment Clearing server" "%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port %PORT%

rem --- Wait up to 30 seconds until it answers
powershell -NoProfile -Command "for ($i=0; $i -lt 30; $i++) { try { if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '%URL%/health').StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep 1 }; exit 1"
if errorlevel 1 (
    echo The server did not start. Look at the "Payment Clearing server" window for the error.
    pause
    exit /b 1
)

echo Server is running at %URL%
echo To stop it: double-click stop.bat
if not defined APC_NO_BROWSER start "" "%URL%"
exit /b 0

:failed
echo Setup failed - see the message above.
pause
exit /b 1
