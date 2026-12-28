@echo off
title SerpentID Edge Model Training and Export
cd /d "%~dp0"
if not exist .venv (
  py -m venv .venv
)
call .venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements.txt
if errorlevel 1 exit /b 1
pip install -r requirements-edge.txt
if errorlevel 1 exit /b 1
python train_mobilenetv4.py --epochs 30 --batch-size 16
if errorlevel 1 exit /b 1
python export_edge_model.py
if errorlevel 1 exit /b 1
pause
