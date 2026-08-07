@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动视频号工作台...
start "" http://127.0.0.1:8731
python server.py
pause
