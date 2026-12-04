@echo off
setlocal enabledelayedexpansion

set "PROJECT_DIR=%~dp0"
cd /d "%PROJECT_DIR%"

set "NON_INTERACTIVE=0"
set "ACCEPT_TERMS=0"
for %%A in (%*) do (
    if /i "%%~A"=="-y" set "NON_INTERACTIVE=1"
    if /i "%%~A"=="--non-interactive" set "NON_INTERACTIVE=1"
    if /i "%%~A"=="--accept-terms" set "ACCEPT_TERMS=1"
)

if exist "%PROJECT_DIR%config.json" (
    findstr /r /c:"\"terms_accepted\"[ ]*:[ ]*true" "%PROJECT_DIR%config.json" >nul 2>&1
    if !errorlevel! equ 0 (
        echo [setup] Terms and Conditions already accepted.
        set "ACCEPT_TERMS=1"
    )
)

if "!ACCEPT_TERMS!"=="0" (
    if "!NON_INTERACTIVE!"=="1" (
        echo Terms ^& Conditions not accepted. Run setup interactively to accept.
        exit /b 1
    )
    echo ==================== TERMS ^& CONDITIONS ====================
    echo 1. No Telegram Affiliation:
    echo    This bot is an independent tool and is NOT affiliated with,
    echo    endorsed by, sponsored by, or connected to Telegram LLC /
    echo    Telegram FZ-LLC in any way.
    echo 2. User Responsibility:
    echo    Use this software only on your own account and ensure you
    echo    comply with Telegram's Terms of Service and applicable laws.
    echo 3. Local Data ^& Privacy:
    echo    Archived data, media, and credentials are stored locally on
    echo    your device. You are responsible for keeping them secure.
    echo 4. No Warranty:
    echo    Provided "as is" without warranty of any kind. The author
    echo    is not liable for account limits, bans, or data loss.
    echo ============================================================
    set "TERMS_ANS="
    set /p "TERMS_ANS=Do you accept these Terms & Conditions? (yes/no): "
    if /i "!TERMS_ANS!"=="y" (
        set "ACCEPT_TERMS=1"
    ) else if /i "!TERMS_ANS!"=="yes" (
        set "ACCEPT_TERMS=1"
    ) else (
        echo Terms ^& Conditions declined. Exiting.
        exit /b 1
    )
)

set "VENV_PY=%PROJECT_DIR%venv\Scripts\python.exe"
set "SYS_PY="
set "SYS_PY_ARG="

call :find_python
if not defined SYS_PY (
    where winget >nul 2>&1
    if !errorlevel! equ 0 (
        powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=Start-Process winget -ArgumentList 'install -e --id Python.Python.3.12 --scope machine --accept-package-agreements --accept-source-agreements' -PassThru -NoNewWindow -RedirectStandardOutput NUL -RedirectStandardError NUL; $i=0; while(-not $p.HasExited){ $pos=$i%%17; $bar=('-'*$pos)+'####'+('-'*(16-$pos)); Write-Host -NoNewline (\"`rInstalling [$bar]\"); Start-Sleep -Milliseconds 150; $i++ }; Write-Host \"`rInstalling [####################] done\""
        if errorlevel 1 (
            powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=Start-Process winget -ArgumentList 'install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements' -PassThru -NoNewWindow -RedirectStandardOutput NUL -RedirectStandardError NUL; $i=0; while(-not $p.HasExited){ $pos=$i%%17; $bar=('-'*$pos)+'####'+('-'*(16-$pos)); Write-Host -NoNewline (\"`rInstalling [$bar]\"); Start-Sleep -Milliseconds 150; $i++ }; Write-Host \"`rInstalling [####################] done\""
        )
    ) else (
        set "PY_INST=%TEMP%\python-3.12-installer.exe"
        powershell -NoProfile -ExecutionPolicy Bypass -Command "$u='https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe'; $o='%PY_INST%'; $req=[System.Net.HttpWebRequest]::Create($u); $resp=$req.GetResponse(); $tot=$resp.ContentLength; $in=$resp.GetResponseStream(); $out=[System.IO.File]::Create($o); $buf=New-Object byte[] 65536; $dl=0; while(($n=$in.Read($buf,0,$buf.Length)) -gt 0){ $out.Write($buf,0,$n); $dl+=$n; if($tot -gt 0){ $pct=[int](($dl*100)/$tot); $f=[int](($pct*20)/100); $bar=('#'*$f)+('-'*(20-$f)); Write-Host -NoNewline (\"`rInstalling [$bar] $pct%%\") } }; $out.Close(); $in.Close(); $resp.Close(); Write-Host ''"
        if errorlevel 1 (
            echo [setup] Error: Could not download installer. Install Python 3.10+ from python.org and re-run setup.bat.
            exit /b 1
        )
        powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=Start-Process '%PY_INST%' -ArgumentList '/quiet InstallAllUsers=0 PrependPath=1 Include_test=0' -PassThru -NoNewWindow; $i=0; while(-not $p.HasExited){ $pos=$i%%17; $bar=('-'*$pos)+'####'+('-'*(16-$pos)); Write-Host -NoNewline (\"`rInstalling [$bar]\"); Start-Sleep -Milliseconds 150; $i++ }; Write-Host \"`rInstalling [####################] done\""
        del /f /q "%PY_INST%" >nul 2>&1
    )
    call :find_python
)

if not defined SYS_PY (
    echo [setup] Error: Python 3.10+ not found. Please install Python 3.10+ from python.org ^(check "Add Python to PATH"^) and re-run setup.bat.
    exit /b 1
)

if not exist "%VENV_PY%" (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$exe='%SYS_PY%'; $a='%SYS_PY_ARG%'; $v='\"%PROJECT_DIR%venv\"'; $argList=if($a){ \"$a -m venv $v\" }else{ \"-m venv $v\" }; $p=Start-Process $exe -ArgumentList $argList -PassThru -NoNewWindow; $i=0; while(-not $p.HasExited){ $pos=$i%%17; $bar=('-'*$pos)+'####'+('-'*(16-$pos)); Write-Host -NoNewline (\"`rInstalling [$bar]\"); Start-Sleep -Milliseconds 150; $i++ }; if($p.ExitCode -ne 0){ exit $p.ExitCode }; Write-Host \"`rInstalling [####################] done\""
    if errorlevel 1 exit /b 1
)

if not exist "%VENV_PY%" (
    echo [setup] Error: Virtual environment python not found at "%VENV_PY%".
    exit /b 1
)

"%VENV_PY%" -m pip --version >nul 2>&1
if errorlevel 1 (
    "%VENV_PY%" -m ensurepip --upgrade >nul 2>&1
)

"%VENV_PY%" -c "import telethon" >nul 2>&1
if errorlevel 1 (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$py='%VENV_PY%'; $p=Start-Process $py -ArgumentList '-m pip install -q --upgrade pip' -PassThru -NoNewWindow; $i=0; while(-not $p.HasExited){ $pos=$i%%17; $bar=('-'*$pos)+'####'+('-'*(16-$pos)); Write-Host -NoNewline (\"`rInstalling [$bar]\"); Start-Sleep -Milliseconds 120; $i++ }; if($p.ExitCode -ne 0){ exit $p.ExitCode }; $p=Start-Process $py -ArgumentList '-m pip install -q \"telethon>=1.34.0\"' -PassThru -NoNewWindow; while(-not $p.HasExited){ $pos=$i%%17; $bar=('-'*$pos)+'####'+('-'*(16-$pos)); Write-Host -NoNewline (\"`rInstalling [$bar]\"); Start-Sleep -Milliseconds 120; $i++ }; if($p.ExitCode -ne 0){ exit $p.ExitCode }; $p=Start-Process $py -ArgumentList '-m pip install -q cryptg' -PassThru -NoNewWindow -RedirectStandardOutput NUL -RedirectStandardError NUL; while(-not $p.HasExited){ $pos=$i%%17; $bar=('-'*$pos)+'####'+('-'*(16-$pos)); Write-Host -NoNewline (\"`rInstalling [$bar]\"); Start-Sleep -Milliseconds 120; $i++ }; Write-Host \"`rInstalling [####################] done\""
    if errorlevel 1 exit /b 1
)

if not exist "%PROJECT_DIR%media" mkdir "%PROJECT_DIR%media"

if "!ACCEPT_TERMS!"=="1" (
    "%VENV_PY%" "%PROJECT_DIR%setup.py" --accept-terms %*
) else (
    "%VENV_PY%" "%PROJECT_DIR%setup.py" %*
)
exit /b %errorlevel%

:find_python
where py >nul 2>&1
if !errorlevel! equ 0 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if !errorlevel! equ 0 (
        set "SYS_PY=py"
        set "SYS_PY_ARG=-3"
        exit /b 0
    )
)
where python >nul 2>&1
if !errorlevel! equ 0 (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if !errorlevel! equ 0 (
        set "SYS_PY=python"
        set "SYS_PY_ARG="
        exit /b 0
    )
)
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
    if exist "%%~fD\python.exe" (
        "%%~fD\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
        if !errorlevel! equ 0 (
            set "SYS_PY=%%~fD\python.exe"
            set "SYS_PY_ARG="
            exit /b 0
        )
    )
)
exit /b 1
