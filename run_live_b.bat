@echo off
cd /d C:\nba_forecast
if not exist logs mkdir logs
chcp 65001 >nul
set NBA_ANALYSIS_DB=analysis_b.sqlite
python run_live.py --arm b >> logs\analyze_b.log 2>&1
