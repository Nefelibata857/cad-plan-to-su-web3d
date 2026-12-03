@echo off
setlocal
set "PYTHONDONTWRITEBYTECODE=1"
set "WB_PACKAGE_DIR=%LOCALAPPDATA%\WorkBuddyCadRuntime\packages"
set "WB_PY=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
set "WB_FLAGS="
if exist "%WB_PY%" goto ready
where py.exe >nul 2>&1
if errorlevel 1 goto fallback
set "WB_PY=py.exe"
set "WB_FLAGS=-3"
goto ready
:fallback
set "WB_PY=python.exe"
:ready
if /i "%~1"=="install" goto install
if exist "%WB_PACKAGE_DIR%" set "PYTHONPATH=%WB_PACKAGE_DIR%;%PYTHONPATH%"
"%WB_PY%" %WB_FLAGS% "%~dp0build.py" %*
exit /b %ERRORLEVEL%
:install
"%WB_PY%" %WB_FLAGS% -m pip install --target "%WB_PACKAGE_DIR%" "shapely>=2.1,<3" "ezdxf>=1.3,<2"
exit /b %ERRORLEVEL%
