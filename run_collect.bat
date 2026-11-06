@echo off
cd /d C:\nba_forecast
if not exist logs mkdir logs
"C:\Users\cn1st\AppData\Local\Programs\Python\Python314\python.exe" collector.py all >> logs\collect.log 2>&1
set rc=%errorlevel%
rem refresh the data dashboard after each collect (failure does not block; exit code follows collect)
"C:\Users\cn1st\AppData\Local\Programs\Python\Python314\python.exe" -m nba_data.dashboard >> logs\collect.log 2>&1
exit /b %rc%
