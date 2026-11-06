@echo off
rem Refresh the local data dashboard and open it in the default browser.
cd /d C:\nba_forecast
python -m nba_data.dashboard --open
