@echo off
rem Builds release\payment-clearing-test for the hosted MySQL test environment (see hosting\DEPLOY_HOSTED_TEST.md).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0make-hosted-release.ps1"
pause
