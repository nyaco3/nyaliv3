@echo off
:a
python -m server %*
if errorlevel 1 exit /b %errorlevel%
goto a