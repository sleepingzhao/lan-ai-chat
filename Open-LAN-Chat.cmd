@echo off
python -B "%~dp0scripts\chat.py" web --open
if errorlevel 1 pause
