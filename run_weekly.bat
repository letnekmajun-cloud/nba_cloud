@echo off
cd /d C:\nba_forecast
if not exist logs mkdir logs
powershell -ExecutionPolicy Bypass -File "C:\nba_forecast\weekly_notify.ps1" >> logs\weekly.log 2>&1
