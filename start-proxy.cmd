@echo off
setlocal
python "%~dp0proxy.py" %*
set "PROXY_LAUNCH_STATUS=%ERRORLEVEL%"
if not "%PROXY_LAUNCH_STATUS%"=="0" pause
exit /b %PROXY_LAUNCH_STATUS%
