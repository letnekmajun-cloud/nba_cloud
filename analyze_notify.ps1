# Analyze-then-notify (called by nba_analyze task at 06:32).
# This file MUST be saved as UTF-8 with BOM (PowerShell 5.1 requirement).

$ErrorActionPreference = "Continue"
Set-Location C:\nba_forecast
if (-not (Test-Path logs)) { New-Item -ItemType Directory -Path logs | Out-Null }
Add-Type -AssemblyName PresentationFramework

# ---- 1. 跑分析：开一个带标题的实时控制台窗口滚动显示明细（process visible）----
$startA = Get-Date
$py = "C:\Users\cn1st\AppData\Local\Programs\Python\Python314\python.exe"
$inner = "/c chcp 65001 >nul && title NBA 自动分析 && `"$py`" run_live.py"
$proc = Start-Process -FilePath "cmd.exe" -ArgumentList $inner `
    -WorkingDirectory "C:\nba_forecast" -WindowStyle Normal -Wait -PassThru
$codeA = $proc.ExitCode

# ---- 2b. 自动对账此前批次（比分已在库的完结比赛）----
$recordLine = & cmd /c 'python -m nba_data.grading --summary-ascii' | Out-String
if ($recordLine) { $recordLine = ($recordLine -split "`r?`n" | Select-String 'RECORD').Line }

# ---- 3. 汇总今日报告 ----
# 报告按【美东日期】命名（run_live 用 in_et(now)）：07:02 北京 = 前一天 18:02 美东，
# 用北京日期去找会差一天、永远找不到（2026-12-01 起弹窗一直误报"未生成"）。
$today = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId(
             (Get-Date), 'Eastern Standard Time').ToString("yyyy-MM-dd")
$reportPath = "reports\analysis_$today.md"
$nGames = 0
$nBets = 0
$reportLine = "报告未找到：$reportPath（当日窗口内可能确实没有比赛）"
if (Test-Path $reportPath) {
    $text = (Get-Content $reportPath -Encoding UTF8 -Raw)
    $nGames = ([regex]::Matches($text, "^## ", [System.Text.RegularExpressions.RegexOptions]::Multiline)).Count
    $nBets  = ([regex]::Matches($text, "Kelly 仓位 +\d")).Count
    $reportLine = "本次分析覆盖 $nGames 场，下注建议 $nBets 条"
    # run_live 在 LLM 配置不全时写"# 分析为空"报告（不产生预测、不用假数据），把原因带进弹窗
    if ($text -match '(?m)^# 分析为空') {
        $why = [regex]::Match($text, '(?m)^- 原因：(.+)$').Groups[1].Value.Trim()
        $reportLine = "$reportLine`n分析为空（未生成预测，未使用假数据）：$why"
    }
}

$msg = "NBA 自动分析完成（$(Get-Date -Format 'HH:mm'))`n`n$reportLine`n" +
       "此前战绩：$recordLine`n" +
       "报告文件：$reportPath`n`n要现在打开完整报告吗？"
Write-Output $msg | Out-File -FilePath "logs\notify.log" -Append -Encoding utf8

# ---- 4. 记录本次运行状态（数据面板「分析任务状态」据此显示）----
$endA = Get-Date
$durA = $endA - $startA
$verdictA = if ($null -eq $codeA) { "未启动" }
            elseif ($codeA -eq 0) { "完成" }
            else { "异常(退出码 $codeA)" }
$flatA = $reportLine -replace "\r?\n", "；"
$tsA = $endA.ToString("yyyy-MM-dd HH:mm:ss")
$minsA = [int]$durA.TotalMinutes
$secsA = $durA.Seconds
$statusA = "$tsA | $verdictA | 用时 $minsA 分 $secsA 秒 | $flatA | $reportPath"
Set-Content -Path "logs\analyze_a_status.txt" -Value $statusA -Encoding UTF8

$ans = [System.Windows.MessageBox]::Show($msg, "NBA 预测系统 · 06:32 报告", 'YesNo', 'Information')
if ($ans -eq 'Yes' -and (Test-Path $reportPath)) {
    Start-Process notepad.exe $reportPath
}
