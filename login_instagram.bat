@echo off
title ClipFarm - Instagram Login
cd /d "%~dp0"
echo ========================================================
echo  ClipFarm Instagram Web Sign-In
echo ========================================================
set PROF=%1
if "%PROF%"=="" set PROF=global_general
echo Target Profile: %PROF%
echo.
echo [INSTRUCTIONS]
echo  1. A browser window will open to instagram.com/accounts/login.
echo  2. Enter your username, password, and complete 2FA (if prompted).
echo  3. Wait until your Instagram home feed loads.
echo  4. Once your feed loads, you can close the browser window.
echo ========================================================
echo.
.venv\Scripts\python.exe clipfarm.py ig-login %PROF%
echo.
echo ========================================================
echo Instagram login session finished.
echo You can return to http://127.0.0.1:8000 and schedule your clips.
echo ========================================================
pause
