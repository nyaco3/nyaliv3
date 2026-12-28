@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
py -3.12 -V >nul 2>&1 && goto py312
python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && goto python
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && goto py3
where uv >nul 2>&1 || goto missing
choice /m "Use uv to get Python 3.12 (may download it)"
if not errorlevel 1 goto missing
if errorlevel 2 goto missing
uv python install 3.12 || goto missing
set "uvpy="
for /f "delims=" %%P in ('uv python find 3.12') do set "uvpy=%%P"
if not defined uvpy goto missing
"%uvpy%" install.py
goto done
:py312
py -3.12 install.py
goto done
:python
python install.py
goto done
:py3
py -3 install.py
goto done
:missing
echo Please install Python 3.12 and run install.bat again.
pause
exit /b 1
:done
set "rc=%errorlevel%"
pause
exit /b %rc%
