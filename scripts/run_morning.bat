@echo off
rem Run the morning job and append its output to data\logs\morning.log
rem Keep this file ASCII only (cmd.exe reads it with the system code page).
setlocal
cd /d "%~dp0.."
if not exist "data\logs" mkdir "data\logs"
set "PYTHONUTF8=1"

if not exist ".venv\Scripts\activate.bat" (
    echo ERROR: .venv not found. See README. >> "data\logs\morning.log"
    exit /b 1
)
call ".venv\Scripts\activate.bat"

rem PowerShell is used so that .env.ps1 can set environment variables for python.
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false } catch {}; Write-Output ('===== ' + (Get-Date -Format s) + ' ====='); if (Test-Path -LiteralPath '.\.env.ps1') { try { . '.\.env.ps1' } catch { Write-Output 'ERROR: failed to load .env.ps1' } }; python -m gyakusan.morning; exit $LASTEXITCODE" >> "data\logs\morning.log" 2>&1
exit /b %ERRORLEVEL%
