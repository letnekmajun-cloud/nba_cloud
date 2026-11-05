@echo off
rem Register the NBA data collector scheduled task (current user, no admin needed).
rem Usage: install_tasks.bat
rem Remove later with:  schtasks /delete /tn nba_collect /f

powershell -ExecutionPolicy Bypass -File "C:\nba_forecast\tasks\register.ps1"
