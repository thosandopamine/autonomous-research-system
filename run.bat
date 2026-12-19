@echo off
rem Autonomous Research System - portable runner (share = take the app).
cd /d %~dp0
if not exist .venv (
  py -m venv .venv
  .venv\Scripts\pip install -r requirements.lock
)
if "%ARS_DATA_DIR%"=="" set ARS_DATA_DIR=%CD%\runtime
if not exist "%ARS_DATA_DIR%" mkdir "%ARS_DATA_DIR%"
if exist data\app.sqlite3 if not exist "%ARS_DATA_DIR%\app.sqlite3" (
  copy data\app.sqlite3 "%ARS_DATA_DIR%\app.sqlite3"
  echo Installed bundled database. Open /login to set up a NEW owner.
)
.venv\Scripts\uvicorn app.main:app --host 127.0.0.1 --port 8000
