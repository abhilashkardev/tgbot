@echo off
setlocal

set "PROJECT_DIR=%~dp0"
cd /d "%PROJECT_DIR%"

set "VENV_PY=%PROJECT_DIR%venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [tbot] Setup incomplete. Running setup.bat first...
    call "%PROJECT_DIR%setup.bat"
    if errorlevel 1 exit /b %errorlevel%
)

if not exist "%PROJECT_DIR%config.json" (
    echo [tbot] config.json missing. Running setup.bat first...
    call "%PROJECT_DIR%setup.bat"
    if errorlevel 1 exit /b %errorlevel%
)

"%VENV_PY%" "%PROJECT_DIR%archiver.py" %*
exit /b %errorlevel%
