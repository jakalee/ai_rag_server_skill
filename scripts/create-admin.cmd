@echo off
setlocal
cd /d "%~dp0.."
title Local RAG Hub - Create Administrator

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Python virtual environment was not found.
  echo Run scripts\install.cmd first.
  echo.
  pause
  exit /b 1
)

echo Local RAG Hub administrator setup
echo Username: admin
echo Enter a new password of at least 12 characters twice.
echo Password characters will not be displayed while typing.
echo.

".venv\Scripts\python.exe" -I -m local_rag_hub admin create --username admin
set "rc=%errorlevel%"
echo.
if not "%rc%"=="0" (
  echo [ERROR] Administrator creation failed with exit code %rc%.
) else (
  echo [OK] Administrator created.
  echo Login URL: http://127.0.0.1:8792/admin
)
echo.
pause
exit /b %rc%
