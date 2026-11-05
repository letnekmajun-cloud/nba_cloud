@echo off
rem Pull latest cloud-collected data (branch `data`) and merge into local nba.sqlite (idempotent).
cd /d C:\nba_forecast
git fetch origin data
git show origin/data:nba.sqlite > nba_cloud.sqlite
python -m nba_data.merge_db --from nba_cloud.sqlite
del nba_cloud.sqlite
