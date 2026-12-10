@echo off
chcp 65001 >nul
setlocal
fltmc >nul 2>&1
if errorlevel 1 (
    set "OK_AP_SELF=%~f0"
    set "OK_AP_ARGS=%*"
    powershell -NoProfile -Command "$a=$env:OK_AP_ARGS; if ($a) { Start-Process -FilePath $env:OK_AP_SELF -Verb RunAs -ArgumentList $a } else { Start-Process -FilePath $env:OK_AP_SELF -Verb RunAs }"
    exit /b
)
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONSTARTUP="
set "PYTHONUSERBASE="
set "PYTHONEXECUTABLE="
set "VIRTUAL_ENV="
set "CONDA_PREFIX="
set "CONDA_DEFAULT_ENV="
set "OK_DISABLE_PYAPPIFY=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
set "PYTHONNOUSERSITE=1"
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo [ok-ap-plus] Virtual environment not found: "%~dp0.venv\Scripts\python.exe"
    echo [ok-ap-plus] Please run "uv sync" in this directory first.
    pause
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" "%~dp0main_debug.py" %*
if errorlevel 1 (
    echo.
    echo [ok-ap-plus] Process exited with errorlevel %errorlevel%.
    pause
    exit /b %errorlevel%
)
exit /b 0
