# B 轮（06:32 球员模型实验，与 A 轮同时点）运行器：静默执行 + 状态记录 + 完成气泡提醒。
# 本文件必须存为 UTF-8 with BOM（PowerShell 5.1 要求）。

$ErrorActionPreference = "Continue"
Set-Location C:\nba_forecast
if (-not (Test-Path logs)) { New-Item -ItemType Directory -Path logs | Out-Null }

$statusPath = "logs\analyze_b_status.txt"
$logPath    = "logs\analyze_b.log"
$start      = Get-Date

# B 轮模型：留空 = 沿用 .env（现在 .env 里 MODEL_B 已是 gpt-6.1-terra，两轮一致）。
# 限速兜底由 nba_llm_pipeline 的 FALLBACK_MODEL 处理（.env: OPENCODE_FALLBACK_MODEL）。
$ModelA = ""
$ModelB = ""
$modelArgs = @()
if ($ModelA) { $modelArgs += @("--model-a", $ModelA) }
if ($ModelB) { $modelArgs += @("--model-b", $ModelB) }

$env:NBA_ANALYSIS_DB = "analysis_b.sqlite"
# 实测 GLM 采样偶发 >90s（默认超时），会触发内部 6 次重试，一次采样能烧到 7 分钟。
# 给 B 轮放宽到 150s，让它一次跑完而不是反复重试。
$env:LLM_TIMEOUT = "150"
# 注意：这里不要再用 *>> 重定向到 $logPath —— run_live_b.bat 已经把本脚本的输出
# 重定向进 logs\analyze_b.log，父进程占着句柄，子进程再写同一文件会 IOException
# 导致 python 根本起不来（2026-12-01/02 两天就是这么静默失败的）。
& python run_live.py --arm b @modelArgs
$code = $LASTEXITCODE

# 结算 B 轮自己的账本（本脚本里 $env:NBA_ANALYSIS_DB 已指向 analysis_b.sqlite）。
# 不做的话 B 的 ROI 永远是 0，周报的 A/B 判定段落就没数据。
& python -m nba_data.grading --summary-ascii | Out-Null

$end  = Get-Date
$mins = [int]($end - $start).TotalMinutes
$secs = [int]($end - $start).TotalSeconds % 60

# 报告按【美东日期】命名（run_live 用 in_et(now)），这里必须跟着换算，
# 否则 07:02 北京 = 前一天 18:02 美东，文件名差一天，永远找不到。
$today  = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId(
              (Get-Date), 'Eastern Standard Time').ToString("yyyy-MM-dd")
$report = "reports_b\analysis_$today.md"
$note   = "报告未生成：$report"
if (Test-Path $report) {
    $text = Get-Content $report -Encoding UTF8 -Raw
    $nGames = ([regex]::Matches($text, "^## ", [System.Text.RegularExpressions.RegexOptions]::Multiline)).Count
    $nBets  = ([regex]::Matches($text, "Kelly 仓位 +\d")).Count
    $note   = "覆盖 $nGames 场，下注建议 $nBets 条"
    if ($text -match '(?m)^# 分析为空') { $note = "分析为空（未生成预测）" }
}

$verdict = if ($null -eq $code) { "未启动(python 未执行)" }
           elseif ($code -eq 0) { "完成" }
           else { "异常(退出码 $code)" }
$ts   = $end.ToString("yyyy-MM-dd HH:mm:ss")
$line = "$ts | $verdict | 用时 $mins 分 $secs 秒 | $note | $report"
Set-Content -Path $statusPath -Value $line -Encoding UTF8
Write-Output $line

# 非阻塞气泡提醒：A 轮才是主报告，这里只留一条会自己消失的通知
try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $ni = New-Object System.Windows.Forms.NotifyIcon
    $ni.Icon = [System.Drawing.SystemIcons]::Information
    $ni.Text = "NBA B 轮实验"
    $ni.Visible = $true
    $ni.ShowBalloonTip(12000, "NBA B 轮实验 $verdict",
        "$note`n用时 $mins 分 $secs 秒`n报告：$report",
        [System.Windows.Forms.ToolTipIcon]::Info)
    Start-Sleep -Seconds 13
    $ni.Dispose()
} catch {
    Write-Output "balloon skipped: $($_.Exception.Message)"
}
