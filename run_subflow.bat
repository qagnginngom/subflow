@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PYW="
if exist "%LOCALAPPDATA%\Python\bin\pythonw.exe" set "PYW=%LOCALAPPDATA%\Python\bin\pythonw.exe"

if not defined PYW (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
        if exist "%%~fD\pythonw.exe" if not defined PYW set "PYW=%%~fD\pythonw.exe"
    )
)
if not defined PYW (
    for /d %%D in ("C:\Program Files\Python3*") do (
        if exist "%%~fD\pythonw.exe" if not defined PYW set "PYW=%%~fD\pythonw.exe"
    )
)
if not defined PYW (
    for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do (
        echo %%I | findstr /i "WindowsApps" >nul
        if errorlevel 1 if not defined PYW set "PYW=%%I"
    )
)
if not defined PYW (
    for /f "delims=" %%I in ('py -3 -c "import sys, os; p=os.path.join(os.path.dirname(sys.executable),'pythonw.exe'); print(p if os.path.exists(p) else sys.executable)" 2^>nul') do (
        if exist "%%I" set "PYW=%%I"
    )
)

if defined PYW (
    start "" "%PYW%" "%~dp0core\app.py"
    exit /b 0
)

call "%~dp0Install_SubFlow.bat"
exit /b 0
