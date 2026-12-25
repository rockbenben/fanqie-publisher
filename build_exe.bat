@echo off
setlocal
cd /d "%~dp0"

REM 打包便携 exe：产物在 dist\fanqie\ ，可整夹拷到没装 Python 的电脑。
where py >nul 2>nul && set "PYEXE=py"
if not defined PYEXE where python >nul 2>nul && set "PYEXE=python"
if not defined PYEXE (
    echo [ERROR] Python not found. Install Python 3.10+ to BUILD the exe.
    echo         The finished portable folder itself does not need Python.
    pause
    exit /b 1
)

%PYEXE% build_exe.py
set "EXITCODE=%errorlevel%"
if %EXITCODE% neq 0 (
    echo.
    echo [ERROR] Build failed, code %EXITCODE%.
    pause
    exit /b %EXITCODE%
)
echo.
echo Build OK. Copy dist\fanqie\ to another PC, or send dist\fanqie-portable.zip
pause
exit /b 0
