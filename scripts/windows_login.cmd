@echo off
setlocal
"%~dp0resources\python.exe" -I -B -X utf8 -m desk.windows_login
exit /b %errorlevel%
