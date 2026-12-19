@echo off
rem Autonomous Research System - portable runner (share = take the app).
cd /d %~dp0
rem Create .venv if needed and (re)install dependencies whenever
rem requirements.lock changed since the last successful install -
rem a stale .venv is updated, never silently reused.
py scripts\sync_deps.py
if errorlevel 1 exit /b %errorlevel%
if "%ARS_DATA_DIR%"=="" set ARS_DATA_DIR=%CD%\runtime
if not exist "%ARS_DATA_DIR%" mkdir "%ARS_DATA_DIR%"
if exist data\app.sqlite3 if not exist "%ARS_DATA_DIR%\app.sqlite3" (
  copy data\app.sqlite3 "%ARS_DATA_DIR%\app.sqlite3"
  echo Installed bundled database. Open /login to set up a NEW owner.
)
rem Local HTTP only: allow non-Secure cookies on 127.0.0.1. Behind HTTPS,
rem unset this (cookies become Secure automatically).
if "%ARS_ALLOW_INSECURE_HTTP_LOCAL%"=="" set ARS_ALLOW_INSECURE_HTTP_LOCAL=1
if "%ARS_PORT%"=="" set ARS_PORT=8000
.venv\Scripts\uvicorn app.main:app --host 127.0.0.1 --port %ARS_PORT%
