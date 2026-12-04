@echo off
rem Double click to open the MilliCap window.
rem Uses the project's .venv (or venv) if there is one, otherwise the Python on PATH.
rem If the app cannot start, the error stays on screen instead of flashing away.
setlocal
cd /d "%~dp0"

set "PY="
set "PYW="
for %%D in (.venv venv) do (
    if not defined PY if exist "%%D\Scripts\python.exe" (
        set "PY=%%D\Scripts\python.exe"
        set "PYW=%%D\Scripts\pythonw.exe"
    )
)
if not defined PY (
    where python >nul 2>nul || goto :nopython
    set "PY=python"
    set "PYW=pythonw"
)

rem Import the app first with a console Python, so a missing package or a
rem broken install shows its traceback here.
"%PY%" -c "import ui.app" || goto :failed

start "" "%PYW%" -m ui.app || goto :failed
exit /b 0

:nopython
echo Python was not found: no .venv\Scripts\python.exe here and no python on PATH.
echo Install Python 3.10+ or create the venv first (see docs\USAGE.md).
goto :hold

:failed
echo.
echo MilliCap could not start with: %PY%
echo See the error above. Missing packages: "%PY%" -m pip install -r requirements.txt

:hold
echo.
pause
exit /b 1