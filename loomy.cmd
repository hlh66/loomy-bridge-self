@echo off
rem Cross-shell launcher for loomy-quota-bridge (PowerShell / cmd / bash).
rem Args pass through to scripts\loomy.py; stdin and pipes work unchanged.
rem
rem Python discovery order, stops at the first working 3.9+ interpreter:
rem   1. %LOOMY_PY%             explicit override
rem   2. %USERPROFILE%         WorkBuddy's own bundled interpreter
rem   3. python.exe on PATH
rem   4. python3.exe on PATH
rem   5. py.exe (Windows launcher)
rem
rem Every candidate is version-checked. Windows ships a "python.exe" App Execution
rem Alias that opens the Microsoft Store instead of running anything — without the
rem check, that stub would be picked and fail silently.

set "SKILL_DIR=%~dp0"

rem Force UTF-8 on stdout. Python defaults to GBK on Chinese Windows, and printing
rem model names or JSON with ensure_ascii=False would then crash with UnicodeEncodeError.
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="

call :probe "%LOOMY_PY%"
if defined PY goto run
call :probe "%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if defined PY goto run
call :probe_path python.exe
if defined PY goto run
call :probe_path python3.exe
if defined PY goto run
call :probe_path py.exe
if defined PY goto run

echo [loomy-quota-bridge] No Python 3.9+ found. 1>&2
echo [loomy-quota-bridge] Install Python 3.9 or newer from https://www.python.org/downloads/ 1>&2
echo [loomy-quota-bridge] or set LOOMY_PY to the full path of python.exe. 1>&2
exit /b 2

:run
"%PY%" "%SKILL_DIR%scripts\loomy.py" %*
exit /b %ERRORLEVEL%

:probe
rem Args: candidate path. Sets PY only if it exists and reports Python >= 3.9.
rem Only real executables are accepted. Passing a .bat/.cmd here would hand the
rem -c argument to the batch parser and silently derail the whole script.
if "%~1"=="" goto :eof
if not exist "%~1" goto :eof
if /i not "%~x1"==".exe" goto :eof
"%~1" -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if errorlevel 1 goto :eof
set "PY=%~1"
goto :eof

:probe_path
rem Args: bare executable name. Resolves through PATH, then reuses :probe.
for %%I in (%~1) do if not "%%~$PATH:I"=="" call :probe "%%~$PATH:I"
goto :eof
