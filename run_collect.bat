@echo off
cd /d C:\nba_forecast
if not exist logs mkdir logs
"C:\Users\cn1st\AppData\Local\Programs\Python\Python314\python.exe" collector.py all >> logs\collect.log 2>&1
