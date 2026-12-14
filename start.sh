#!/bin/bash
# Local development: create .venv, install dependencies and run the backend on port 50505
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
./.venv/bin/python -m pip install -q -r requirements-dev.txt
./.venv/bin/python -m quart --app "app:create_app()" run --port=50505 --host=127.0.0.1 --reload
