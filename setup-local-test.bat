@echo off
rem One-time setup of the LOCAL copy of the hosted test environment (MySQL on this PC, no Oracle).
rem See local-test\setup.ps1. Safe to run again.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0local-test\setup.ps1"
pause
