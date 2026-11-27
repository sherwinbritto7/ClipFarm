@echo off
title ClipFarm Creator Studio
cd /d "%~dp0"
echo ========================================================
echo [*] Starting Autonomous Clip Farm Creator Studio...
echo [*] URL: http://127.0.0.1:8000
echo [*] GPU: NVIDIA GTX 1650 (NVENC Accelerated)
echo ========================================================

if not exist ".venv\Scripts\python.exe" (
    echo [!] Virtual environment .venv not found in %~dp0
    pause
    exit /b 1
)

call .venv\Scripts\activate.bat
.\.venv\Scripts\python.exe dashboard.py
if %ERRORLEVEL% NEQ 0 (
    echo [!] Server terminated with exit code %ERRORLEVEL%
    pause
)
