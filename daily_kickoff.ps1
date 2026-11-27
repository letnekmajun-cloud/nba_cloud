# Daily kickoff (at logon): merge cloud data, self-check, popup results.
# This file MUST be saved as UTF-8 with BOM (PowerShell 5.1 requirement).

$ErrorActionPreference = "Continue"
Set-Location C:\nba_forecast
if (-not (Test-Path logs)) { New-Item -ItemType Directory -Path logs | Out-Null }
Add-Type -AssemblyName PresentationFramework

function Show-Popup($msg, $title) {
    [System.Windows.MessageBox]::Show($msg, $title, 'OK', 'Information') | Out-Null
}

# ---- 1. 合并云端数据（代理若未就绪，45 秒后重试一次）----
$syncOut = ""
$syncOk = $false
for ($i = 1; $i -le 2; $i++) {
    $syncOut = cmd /c "sync_cloud.bat 2>&1" | Out-String
    if ($LASTEXITCODE -eq 0) { $syncOk = $true; break }
    Start-Sleep -Seconds 45
}
$mergeLine = ($syncOut | Select-String '\+\d+').Line | Select-Object -First 1
if (-not $mergeLine) { $mergeLine = ($syncOut.Trim() -split "`r?`n")[-1] }

# ---- 1b. 刷新本地数据面板（失败不阻塞例行）----
& cmd /c "python -m nba_data.dashboard 2>&1" | Out-Null

# ---- 2. 数据自检 ----
$statusOut = & cmd /c "python collector.py status 2>&1" | Out-String
$lastLine = ($statusOut | Select-String 'last_collect').Line

# ---- 2b. 今晚之前的战绩自动对账（比分已在库的游戏）----
$recordLine = & cmd /c 'python -m nba_data.grading --summary-ascii' | Out-String
if ($recordLine) { $recordLine = (($recordLine -split "`r?`n" | Select-String 'RECORD').Line) -join "`n" }

# ---- 3. 组装消息并弹窗 ----
$syncNote = if ($syncOk) { "OK  云端数据已合入：$mergeLine" }
            else { "FAIL  云端同步失败（检查你的代理是否已运行；稍后手动跑一次 sync_cloud.bat 即可）" }
$heartNote = if ($lastLine) { "OK  $lastLine" }
             else { "unknown  没有读到心跳（首次开机属正常，30 分钟后自动出现）" }

$now = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
$msg = "开机例行完成（$now）`n`n① 云端同步：$syncNote`n`n② 采集自检：$heartNote`n`n③ 近期预测战绩：$recordLine`n`n④ 每天凌晨 06:30 自动分析，报告届时会再次弹窗提醒。`n`n⑤ 数据面板已刷新：dashboard\index.html（或双击 run_dashboard.bat 查看）"
# 消息由包装脚本的 stdout 重定向进 logs\kickoff.log，这里不再重复写文件
Write-Output $msg
Show-Popup $msg "NBA 预测系统 · 开机例行"
