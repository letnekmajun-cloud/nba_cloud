# B 轮（06:32 球员模型实验，与 A 轮同时点）运行器：静默执行 + 状态记录 + 完成气泡提醒。
# 本文件必须存为 UTF-8 with BOM（PowerShell 5.1 要求）。

$ErrorActionPreference = "Continue"
Set-Location C:\nba_forecast
if (-not (Test-Path logs)) { New-Item -ItemType Directory -Path logs | Out-Null }

$statusPath = "logs\analyze_b_status.txt"
$logPath    = "logs\analyze_b.log"
$start      = Get-Date

# B 轮专用模型（留空 = 沿用 .env 里的 MODEL_A / MODEL_B，与 A 轮一致）
# 注意：改这里会让 A/B 同时差两个变量（参数 + 模型），解读结果时要知道。
# 选型记录（2026-11-30 实测，真实 build_user_b prompt）：
#   zai-org/glm-5.3       每次 >90s 超时，重试 5 次全失败 —— 不可用
#   z-ai/glm-5.3-flashx   41~54s，合规但偶发 450s 卡顿，单场约 13 分钟
#   gpt-6.1-terra         约 9s，5/5 一次通过 schema，推理遵守"不重复计价" —— 采用
$ModelA = ""
$ModelB = "gpt-6.1-terra"
$modelArgs = @()
if ($ModelA) { $modelArgs += @("--model-a", $ModelA) }
if ($ModelB) { $modelArgs += @("--model-b", $ModelB) }

$env:NBA_ANALYSIS_DB = "analysis_b.sqlite"
# 实测 GLM 采样偶发 >90s（默认超时），会触发内部 6 次重试，一次采样能烧到 7 分钟。
# 给 B 轮放宽到 150s，让它一次跑完而不是反复重试。
$env:LLM_TIMEOUT = "150"
& python run_live.py --arm b @modelArgs *>> $logPath
$code = $LASTEXITCODE
$end  = Get-Date
$mins = [int]($end - $start).TotalMinutes
$secs = [int]($end - $start).TotalSeconds % 60

$today  = Get-Date -Format "yyyy-MM-dd"
$report = "reports_b\analysis_$today.md"
$note   = "今日无窗口内比赛或报告未生成"
if (Test-Path $report) {
    $text = Get-Content $report -Encoding UTF8 -Raw
    $nGames = ([regex]::Matches($text, "^## ", [System.Text.RegularExpressions.RegexOptions]::Multiline)).Count
    $nBets  = ([regex]::Matches($text, "Kelly 仓位 +\d")).Count
    $note   = "覆盖 $nGames 场，下注建议 $nBets 条"
    if ($text -match '(?m)^# 分析为空') { $note = "分析为空（未生成预测）" }
}

$verdict = if ($code -eq 0) { "完成" } else { "异常(退出码 $code)" }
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
