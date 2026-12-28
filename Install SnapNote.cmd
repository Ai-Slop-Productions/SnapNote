@echo off
title Install SnapNote on this laptop
cd /d "%~dp0"
echo.
echo  SnapNote needs Python. Checking...
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY ( python -c "import sys" >nul 2>nul && set PY=python )
if not defined PY (
  echo.
  echo  Python is not on this laptop yet. Installing it with Windows' own installer ^(winget^)...
  winget install --id Python.Python.3.13 -e --accept-source-agreements --accept-package-agreements
  echo.
  echo  Python is installed. CLOSE this window and double-click "Install SnapNote" once more.
  pause
  exit /b
)
echo  Python found: %PY%
echo  Getting the picture library SnapNote uses ^(Pillow^)...
%PY% -m pip install --quiet --upgrade pillow
if errorlevel 1 ( echo. & echo  Could not get Pillow. Is there internet? & pause & exit /b 1 )
%PY% -c "import tkinter, PIL; print(' Parts OK')"
if errorlevel 1 ( echo. & echo  A part is missing, see the line above. & pause & exit /b 1 )
%PY% snapnote.py --install
echo.
echo  Done. SnapNote is in the Start menu. Start it there; it then starts with Windows by itself.
echo  Use it: hold Ctrl + Shift and drag over the screen.
pause
