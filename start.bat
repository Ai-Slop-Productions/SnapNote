@echo off
rem For troubleshooting: runs SnapNote with a console window that shows its messages.
rem Normal use: the SnapNote shortcut (Start menu / taskbar), which runs without this window.
title SnapNote (troubleshooting window)
cd /d "%~dp0"
python snapnote.py
echo.
echo SnapNote stopped. Any error is shown above.
pause
