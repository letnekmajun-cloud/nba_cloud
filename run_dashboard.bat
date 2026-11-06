@echo off
rem Refresh the local data dashboard and open it in the default browser.
cd /d C:\nba_forecast
"C:\Users\cn1st\AppData\Local\Programs\Python\Python314\python.exe" -m nba_data.dashboard --open
