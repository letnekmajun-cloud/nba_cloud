# Register the NBA data collector scheduled task (current user, no admin needed).
# Strategy: plain `schtasks /create` (native indefinite 30-min repetition, no XML
# encoding traps, no PS5.1 Repetition pitfalls), action points at run_collect.bat.
# Then patch StartWhenAvailable=True via Set-ScheduledTask so missed runs
# (sleep/shutdown) are made up automatically.
#
# Usage:   powershell -ExecutionPolicy Bypass -File C:\nba_forecast\tasks\register.ps1
# Remove:  schtasks /delete /tn nba_collect /f

schtasks /create /tn nba_collect /tr "C:\nba_forecast\run_collect.bat" `
    /sc minute /mo 20 /st 00:00 /f | Out-Null

$task = Get-ScheduledTask -TaskName nba_collect
$settings = $task.Settings
$settings.StartWhenAvailable = $true          # catch up missed runs after sleep/off
$settings.WakeToRun = $true                   # wake the PC from sleep to collect
$settings.DisallowStartIfOnBatteries = $false # run on battery too (laptop)
$settings.StopIfGoingOnBatteries = $false
$settings.ExecutionTimeLimit = 'PT1H'         # hung instance auto-killed after 1h,
                                              # otherwise it blocks all future firings
Set-ScheduledTask -TaskName nba_collect -Settings $settings | Out-Null

# ---- nba_analyze: daily 07:02 local, run run_live.py (window auto-set by Beijing-time rule) ----
# StartWhenAvailable=False: missed runs are skipped for the day (user policy: at most once).
schtasks /create /tn nba_analyze /tr "C:\nba_forecast\run_analyze.bat" `
    /sc daily /st 07:02 /f | Out-Null

$task2 = Get-ScheduledTask -TaskName nba_analyze
$settings2 = $task2.Settings
$settings2.StartWhenAvailable = $false  # 错过 06:32 不补跑（用户政策：每天最多一次）
$settings2.WakeToRun = $false           # 不为分析唤醒硬件（省 LLM 预算）
$settings2.DisallowStartIfOnBatteries = $false
$settings2.StopIfGoingOnBatteries = $false
$settings2.ExecutionTimeLimit = 'PT4H'  # 分析约 1-1.5h，留足余量防误杀
Set-ScheduledTask -TaskName nba_analyze -Settings $settings2 | Out-Null

# ---- nba_analyze_b: daily 07:02 local, B 轮实验（与 A 轮同一时点，数据完全一致）----
# 与 A 轮同时触发：独立锁、独立报告目录 reports_b\、独立预测库 analysis_b.sqlite、
# 独立结果文件 results_b.jsonl，两者互不阻塞。不弹窗（A 仍是主报告）。
# 同一时点是为了 A/B 对照干净——两轮看到的是完全相同的库快照。
schtasks /create /tn nba_analyze_b /tr "C:\nba_forecast\run_live_b.bat" `
    /sc daily /st 07:02 /f | Out-Null

$task2b = Get-ScheduledTask -TaskName nba_analyze_b
$settings2b = $task2b.Settings
$settings2b.StartWhenAvailable = $false  # 与 A 一致：错过不补跑，保持同日可比
$settings2b.WakeToRun = $false
$settings2b.DisallowStartIfOnBatteries = $false
$settings2b.StopIfGoingOnBatteries = $false
$settings2b.ExecutionTimeLimit = 'PT4H'
Set-ScheduledTask -TaskName nba_analyze_b -Settings $settings2b | Out-Null

# ---- daily_kickoff: at log on, merge cloud data + self check + popup ----
# (schtasks /sc onlogon requires elevation; Register-ScheduledTask for the
#  current user does not)
$t3 = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$t3.Delay = "PT3M"   # 登录后延迟 3 分钟再跑：等网络/代理就绪再同步云端
$a3 = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c C:\nba_forecast\run_kickoff.bat" `
    -WorkingDirectory "C:\nba_forecast"
$settings3 = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName daily_kickoff `
    -Action $a3 -Trigger $t3 -Settings $settings3 `
    -Description "boot kickoff: sync cloud + self check + popup" | Out-Null

schtasks /query /tn nba_collect /fo LIST
schtasks /query /tn nba_analyze /fo LIST
schtasks /query /tn nba_analyze_b /fo LIST
schtasks /query /tn daily_kickoff /fo LIST

# ---- weekly_review: every Monday 17:00, slice report + popup ----
schtasks /create /tn weekly_review /tr "C:\nba_forecast\run_weekly.bat" `
    /sc weekly /d MON /st 17:00 /f | Out-Null
$task4 = Get-ScheduledTask -TaskName weekly_review
$settings4 = $task4.Settings
$settings4.StartWhenAvailable = $true
$settings4.DisallowStartIfOnBatteries = $false
$settings4.StopIfGoingOnBatteries = $false
Set-ScheduledTask -TaskName weekly_review -Settings $settings4 | Out-Null

schtasks /query /tn weekly_review /fo LIST
schtasks /run /tn nba_collect
Write-Output "Registered: nba_collect / nba_analyze / nba_analyze_b / daily_kickoff / weekly_review."
