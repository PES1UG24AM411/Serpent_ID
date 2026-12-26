@echo off
title SerpentID Setup
cd /d "%~dp0"
echo ==========================================
echo       SERPENTID - SETUP AND IMAGE FETCH
echo ==========================================
if not exist .venv (
  py -m venv .venv
)
call .venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 exit /b 1
echo.
echo Downloading licensed snake photos...
python download_species_images.py --target-per-species 5
if errorlevel 1 exit /b 1
echo.
echo Starting SerpentID dashboard...
python -m streamlit run app.py
pause
