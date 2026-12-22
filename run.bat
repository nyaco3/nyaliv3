@echo off
:a
python -m server --port 5002 %*
if errorlevel 1 exit /b %errorlevel%
goto a