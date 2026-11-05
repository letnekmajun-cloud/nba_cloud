@echo off
cd /d C:\nba_forecast
if not exist logs mkdir logs
powershell -ExecutionPolicy Bypass -File "C:\nba_forecast\daily_kickoff.ps1" >> logs\kickoff.log 2>&1
