@echo off
rem ===================================================================
rem  afc - run this project's CLI from ANY directory.
rem
rem  Why this wrapper exists:
rem    1) `python -m app.cli web` needs the `app` package on the import path.
rem       Running it from web\ (the React project) fails with:
rem           ModuleNotFoundError: No module named 'app'
rem       This script cd's back to the repo root first.
rem    2) "python" on PATH is NOT necessarily the interpreter holding this
rem       project's dependencies (this machine resolves it to a plain 3.13
rem       without typer/fastapi). So we probe candidates and pick the first
rem       one that can actually import what the project needs.
rem
rem  Usage:
rem        D:\code\investment\afc.cmd web
rem        D:\code\investment\afc.cmd stop     (stop the shortcut-launched service)
rem        D:\code\investment\afc.cmd quality
rem
rem  Override the interpreter:
rem        set AFC_PYTHON=C:\path\to\python.exe
rem
rem  NOTE: keep this file ASCII-only. cmd.exe reads .bat/.cmd in the OEM
rem  code page (936 on zh-CN), so UTF-8 Chinese text here gets mangled and
rem  can even be parsed as commands.
rem ===================================================================
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "PY="

rem --- 0) virtualenv in the repo, if any
if exist ".venv\Scripts\python.exe" call :probe "%~dp0.venv\Scripts\python.exe"
if defined PY goto :run

rem --- 1) explicit override
if defined AFC_PYTHON call :probe "%AFC_PYTHON%"
if defined PY goto :run

rem --- 2) py launcher: pin a version instead of taking "whatever is first"
for %%V in (3.13 3.12 3.11) do (
  if not defined PY (
    for /f "delims=" %%P in ('py -%%V -c "import sys;print(sys.executable)" 2^>nul') do (
      if not defined PY call :probe "%%P"
    )
  )
)
if defined PY goto :run

rem --- 3) python.org per-user installs (newest folder name first)
for /f "delims=" %%D in ('dir /b /o-n "%LOCALAPPDATA%\Programs\Python\Python3*" 2^>nul') do (
  if not defined PY call :probe "%LOCALAPPDATA%\Programs\Python\%%D\python.exe"
)
if defined PY goto :run

rem --- 4) last resort: PATH
call :probe "python"
if defined PY goto :run

echo [afc] No Python environment with this project's dependencies was found.
echo.
echo       Tried : AFC_PYTHON, .venv, py -3.13/3.12/3.11,
echo               %LOCALAPPDATA%\Programs\Python\Python3*, python
echo       Root  : %~dp0
echo.
echo       Fix   : pip install -r "%~dp0requirements.txt"
echo       Or set: set AFC_PYTHON=C:\path\to\python.exe
exit /b 9009

:probe
rem %1 = interpreter path; keep it only if every required import works
"%~1" -c "import typer, fastapi, uvicorn, app" >nul 2>nul
if not errorlevel 1 set "PY=%~1"
exit /b 0

:run
rem  "stop" / "exit" is a launcher-level action, not an app.cli subcommand.
if /i "%~1"=="stop" goto :stopservice
if /i "%~1"=="exit" goto :stopservice
"%PY%" -m app.cli %*
exit /b %ERRORLEVEL%

:stopservice
"%PY%" "%~dp0scripts\launch.py" --stop
exit /b %ERRORLEVEL%
