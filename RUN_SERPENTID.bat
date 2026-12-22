@echo off
title SerpentID MobileNetV4
cd /d "%~dp0"
if not exist .venv (
  py -m venv .venv
)
call .venv\Scripts\activate
pip install -r requirements.txt
python -m streamlit run app.py
pause
