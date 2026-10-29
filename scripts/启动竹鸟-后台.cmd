@echo off
REM One-click start in the background: cmd /c launcher for zhuniao-start.ps1.
REM cmd /c here is a plain CreateProcess chain; output is appended so every run leaves a record.
chcp 65001 >nul
for %%A in (%*) do if /I "%%~A"=="-只看" goto preview
if not exist "%~dp0..\logs" mkdir "%~dp0..\logs"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0zhuniao-start.ps1" %* >> "%~dp0..\logs\start-zbird-console.log" 2>&1
exit /b %errorlevel%
:preview
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0zhuniao-start.ps1" %*
exit /b %errorlevel%
