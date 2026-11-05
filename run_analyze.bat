@echo off
cd /d C:\nba_forecast
if not exist logs mkdir logs
"C:\Users\cn1st\AppData\Local\Programs\Python\Python314\python.exe" run_live.py --hours 36 >> logs\analyze.log 2>&1
