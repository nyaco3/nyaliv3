@echo off
:a
python -m server --port 5001 %*
if errorlevel 1 exit /b %errorlevel%
goto a