@echo off
rem Wrapper: keeps another Python from leaking in and avoids execution-policy prompts.
set "PYTHONPATH="
set "PYTHONHOME="
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0health_check.ps1" %*
exit /b %ERRORLEVEL%
