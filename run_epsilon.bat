@echo off
title Epsilon - Local AI Assistant
cd /d "%~dp0"

echo ========================================================
echo   Launching Epsilon (Local Voice AI Assistant)
echo ========================================================

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Virtual environment not found. Please setup .venv first.
    pause
    exit /b 1
)

.venv\Scripts\python.exe main.py
if %ERRORLEVEL% neq 0 (
    echo.
    echo [Notice] Epsilon exited with code %ERRORLEVEL%.
    pause
)

