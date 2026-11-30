@echo off
cd /d "%~dp0"
set PORT=5050
.venv\Scripts\python -c "from app import app; app.run(port=5050, debug=False)"
