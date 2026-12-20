@echo off
setlocal

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_windows.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [RedNote2TG_MCP] Process exited with code %EXIT_CODE%.
    pause
)

exit /b %EXIT_CODE%
