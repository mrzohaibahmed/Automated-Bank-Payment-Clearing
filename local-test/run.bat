@echo off
rem Everyday commands for the LOCAL test copy (same as run.sh on the server):
rem     local-test\run.bat status     test receipts and the last webhooks
rem     local-test\run.bat reset      fresh test receipts dated today
rem     local-test\run.bat secrets    the test bank secrets for Postman
rem     local-test\run.bat log        last lines of the app log
setlocal
set "HERE=%~dp0"
set "PY=%HERE%..\.venv\Scripts\python.exe"
set "MATCHER_ENV_FILE=%HERE%.env"
if not exist "%MATCHER_ENV_FILE%" (
    echo local-test\.env is missing: run setup-local-test.bat first.
    exit /b 1
)
cd /d "%HERE%..\matcher"
if /i "%~1"=="status"  ( "%PY%" -m app.manage_mysql status & exit /b )
if /i "%~1"=="reset"   ( "%PY%" -m app.manage_mysql seed --reset & exit /b )
if /i "%~1"=="secrets" ( findstr /b "BANK_SECRET_" "%MATCHER_ENV_FILE%" & exit /b )
if /i "%~1"=="log"     ( powershell -NoProfile -Command "Get-Content '%HERE%logs\matcher.log' -Tail 40" & exit /b )
echo Usage: local-test\run.bat status ^| reset ^| secrets ^| log
exit /b 2
