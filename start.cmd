@echo off
rem Local development: create .venv, install dependencies and run the backend on port 50505
cd /d "%~dp0"
if not exist .venv py -m venv .venv
.venv\Scripts\python -m pip install -q -r requirements-dev.txt || exit /b 1
.venv\Scripts\python -m quart --app "app:create_app()" run --port=50505 --host=127.0.0.1 --reload
