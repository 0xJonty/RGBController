@echo off
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0Install RGBController.ps1"
if errorlevel 1 (
    echo RGBController setup did not finish.
    pause
    exit /b 1
)
echo RGBController is installed and will start at Windows sign-in.
pause
