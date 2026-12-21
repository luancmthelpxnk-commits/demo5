@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe python -m venv .venv
if errorlevel 1 goto fail
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
if errorlevel 1 goto fail
echo VG7 - http://127.0.0.1:8080
start "" /b powershell.exe -NoProfile -Command "for ($i=0; $i -lt 45; $i++) {try {if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 http://127.0.0.1:8080/api/health).StatusCode -eq 200) {Start-Process http://127.0.0.1:8080; break}} catch {}; Start-Sleep -Seconds 1}"
.venv\Scripts\python.exe -m uvicorn server:app --host 127.0.0.1 --port 8080
if not errorlevel 1 exit /b 0
:fail
echo Khong khoi dong duoc. Kiem tra Python 3.12, ket noi Internet va cong 8080.
pause
exit /b 1
