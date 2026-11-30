@echo off
cd /d C:\nba_forecast
if not exist logs mkdir logs
chcp 65001 >nul
powershell -ExecutionPolicy Bypass -File "C:\nba_forecast\analyze_b_notify.ps1" >> logs\analyze_b.log 2>&1
