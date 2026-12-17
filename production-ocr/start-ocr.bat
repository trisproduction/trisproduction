@echo off
cd /d "%~dp0"
echo BGMI Production OCR Worker
echo.
python --version >nul 2>&1
if errorlevel 1 (
  echo ERROR: Python not found. Install Python 3.10+ and add to PATH.
  pause
  exit /b 1
)
pip show opencv-python >nul 2>&1
if errorlevel 1 (
  echo Installing Python dependencies...
  pip install -r requirements.txt
)
echo.
echo Starting OCR worker — keep this window open during production.
echo Press Ctrl+C to stop.
echo.
python ocr_worker.py
pause
