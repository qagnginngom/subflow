@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

title SubFlow Installer

call :FIND_PYTHON
if defined PYW goto :LAUNCH

echo.
echo ====================================================================
echo   [SubFlow] May nay chua cai Python 3.
echo   Dang tu dong tai va cai dat Python 3.12 chinh chu (mat ~30-60 giay)...
echo   Vui long khong tat cua so nay!
echo ====================================================================
echo.

where winget.exe >nul 2>&1
if %errorlevel%==0 (
    echo [1/2] Dang cai Python 3.12 qua Windows Package Manager ^(winget^)...
    winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
    call :FIND_PYTHON
    if defined PYW goto :LAUNCH
)

echo [2/2] Dang tai bo cai Python 3.12 chinh chu tu python.org...
set "PY_SETUP=%TEMP%\subflow_python_312_setup.exe"
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe' -OutFile '%PY_SETUP%'"

if exist "%PY_SETUP%" (
    echo Dang cai dat Python 3.12 ^(bao gom pip va giao dien Tkinter^)...
    "%PY_SETUP%" /quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_tcltk=1 Include_test=0
    del /q "%PY_SETUP%" >nul 2>&1
    call :FIND_PYTHON
    if defined PYW goto :LAUNCH
)

echo.
echo [LOI] Khong the tu dong cai Python 3 ^(co the do mat mang hoac tuong lua^).
echo Vui long tai thu cong tai: https://www.python.org/downloads/
echo ^(Nho tick "Add python.exe to PATH" khi cai^), sau do chay lai file nay.
pause
exit /b 1

:LAUNCH
echo [SubFlow] Da tim thay Python: "%PYW%"
echo Dang mo trinh cai dat SubFlow Setup...
start "" "%PYW%" "%~dp0core\installer.py"
exit /b 0

:FIND_PYTHON
set "PYW="
if exist "%LOCALAPPDATA%\Python\bin\pythonw.exe" (
    set "PYW=%LOCALAPPDATA%\Python\bin\pythonw.exe"
    exit /b 0
)
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%~fD\pythonw.exe" (
        set "PYW=%%~fD\pythonw.exe"
        exit /b 0
    )
)
for /d %%D in ("C:\Program Files\Python3*") do (
    if exist "%%~fD\pythonw.exe" (
        set "PYW=%%~fD\pythonw.exe"
        exit /b 0
    )
)
for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do (
    echo %%I | findstr /i "WindowsApps" >nul
    if errorlevel 1 if not defined PYW set "PYW=%%I"
)
if defined PYW exit /b 0
for /f "delims=" %%I in ('py -3 -c "import sys, os; p=os.path.join(os.path.dirname(sys.executable),'pythonw.exe'); print(p if os.path.exists(p) else sys.executable)" 2^>nul') do (
    if exist "%%I" set "PYW=%%I"
)
exit /b 0
