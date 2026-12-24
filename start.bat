@echo off
setlocal EnableDelayedExpansion

REM VeriDiff Offline Windows Entrypoint (portable bundle or local .venv)
set "SCRIPT_DIR=%~dp0"
if "%SCRIPT_DIR:~-1%"=="\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"
cd /d "%SCRIPT_DIR%"

set "MODE="
set "DEVICE="
set "SMALL_BACKEND="
set "MINERU_MODEL_DIR="
set "CONFIG_PATH="
set "ALLOW_INSECURE_LAN_HTTP=0"

:parse_args
if "%~1"=="" goto after_args
if /I "%~1"=="--local" (
  set "MODE=local"
  shift
  goto parse_args
)
if /I "%~1"=="--lan" (
  set "MODE=lan"
  shift
  goto parse_args
)
if /I "%~1"=="--device" (
  set "DEVICE=%~2"
  shift
  shift
  goto parse_args
)
if /I "%~1"=="--small-backend" (
  set "SMALL_BACKEND=%~2"
  shift
  shift
  goto parse_args
)
if /I "%~1"=="--mineru-model-dir" (
  set "MINERU_MODEL_DIR=%~2"
  shift
  shift
  goto parse_args
)
if /I "%~1"=="--config" (
  set "CONFIG_PATH=%~2"
  shift
  shift
  goto parse_args
)
if /I "%~1"=="--allow-insecure-lan-http" (
  set "ALLOW_INSECURE_LAN_HTTP=1"
  shift
  goto parse_args
)
echo Unknown argument: %~1 1>&2
exit /b 2

:after_args
if "%CONFIG_PATH%"=="" (
  if "%MODE%"=="" (
    set "CONFIG_PATH=.\config\local.yaml"
  ) else (
    set "CONFIG_PATH=.\config\%MODE%.yaml"
  )
)

set "MINERU_TELEMETRY_DISABLED=1"
if not "%MODE%"=="" set "VERIDIFF_MODE=%MODE%"
if not "%DEVICE%"=="" set "VERIDIFF_DEVICE=%DEVICE%"
if not "%SMALL_BACKEND%"=="" set "VERIDIFF_SMALL_BACKEND=%SMALL_BACKEND%"
if not "%MINERU_MODEL_DIR%"=="" set "VERIDIFF_MINERU_MODEL_DIR=%MINERU_MODEL_DIR%"
set "VERIDIFF_CONFIG=%CONFIG_PATH%"
set "VERIDIFF_ALLOW_INSECURE_LAN_HTTP=%ALLOW_INSECURE_LAN_HTTP%"

set "PYTHON_BIN=%VERIDIFF_PYTHON%"
if "%PYTHON_BIN%"=="" (
  if exist "%SCRIPT_DIR%\python\python.exe" (
    set "PYTHON_BIN=%SCRIPT_DIR%\python\python.exe"
  ) else if exist "%SCRIPT_DIR%\.venv\Scripts\python.exe" (
    set "PYTHON_BIN=%SCRIPT_DIR%\.venv\Scripts\python.exe"
  ) else (
    set "PYTHON_BIN=python"
  )
)

echo [VeriDiff] python=%PYTHON_BIN% config=%CONFIG_PATH%
"%PYTHON_BIN%" -m backend.main
exit /b %ERRORLEVEL%
