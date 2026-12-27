@echo off
setlocal
cd /d "%~dp0" || exit /b 1
title Books - disposable walkthrough
echo Books   /   Practice book only
echo This sample disappears when you stop the demo. Use invented details.
echo.
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import pathlib, django, xhtml2pdf, pypdf, importlib.metadata as m; exit(any(m.version(n)!=v for n,v in (s.split('==') for s in pathlib.Path('requirements.txt').read_text(encoding='utf8').splitlines() if '==' in s and not s.startswith('#'))))" >nul 2>&1
    if not errorlevel 1 goto installed
)
if exist ".demo-venv\Scripts\python.exe" goto prepare
echo First run needs Python 3.12 or 3.13 and internet for the packages.
py -3.12 -V >nul 2>&1
if not errorlevel 1 (
    py -3.12 -m venv .demo-venv
    if errorlevel 1 goto failed
    goto prepare
)
py -3.13 -V >nul 2>&1
if not errorlevel 1 (
    py -3.13 -m venv .demo-venv
    if errorlevel 1 goto failed
    goto prepare
)
python -c "import sys; sys.exit(sys.version_info[:2] not in [(3,12),(3,13)])" >nul 2>&1
if errorlevel 1 (
    echo Install Python 3.12 or 3.13 with the Python launcher, then try again.
    goto failed
)
python -m venv .demo-venv
if errorlevel 1 goto failed
:prepare
set "BOOKS_PY=.demo-venv\Scripts\python.exe"
"%BOOKS_PY%" -c "import pathlib, django, xhtml2pdf, pypdf; p=pathlib.Path('.demo-venv/installed.txt'); exit(not p.exists() or p.read_bytes()!=pathlib.Path('requirements.txt').read_bytes())" >nul 2>&1
if not errorlevel 1 goto launch
echo Installing the Books requirements in .demo-venv ...
"%BOOKS_PY%" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto failed
copy /y requirements.txt .demo-venv\installed.txt >nul
goto launch
:installed
set "BOOKS_PY=.venv\Scripts\python.exe"
:launch
echo Preparing sample records. Keep this window open for your login.
if /i "%~1"=="--check" (
    "%BOOKS_PY%" scripts\demo_books.py --check
) else (
    "%BOOKS_PY%" scripts\demo_books.py --open
)
if errorlevel 1 goto failed
exit /b 0
:failed
echo Books could not start. Check the error above and the administrator manual.
if /i not "%~1"=="--check" pause
exit /b 1
