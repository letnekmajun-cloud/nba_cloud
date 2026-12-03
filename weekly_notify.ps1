# 周度复盘弹窗（每周一 17:00 触发，daily_kickoff 之后）。
# 本文件必须存为 UTF-8 with BOM（PowerShell 5.1 要求）。

$ErrorActionPreference = "Continue"
Set-Location C:\nba_forecast
Add-Type -AssemblyName PresentationFramework

# 生成深度切片周报（--weekly 内部先自动对账一次）
# 先把 B 轮账本也结算干净——周报开头的 A/B 判定段落要读它的累计 ROI
& cmd /c 'set NBA_ANALYSIS_DB=analysis_b.sqlite&& python -m nba_data.grading --summary-ascii' | Out-Null
& cmd /c 'python -m nba_data.grading --weekly' | Out-String

# 附录：回合效率模型每周复检（记录 t 值趋势，判据 t < -1.96 才接入）
# 走文件而不是管道：cmd 管道的编码取决于控制台代码页，中文字符串会乱码或抛
# UnicodeEncodeError。这里 python 直接写 UTF-8 文件，PowerShell 显式按 UTF-8 读。
$paceFile = "logs\pace_check_section.md"
if (Test-Path $paceFile) { Remove-Item $paceFile -Force }
& cmd /c 'python scripts\pace_check.py --record --md-out logs\pace_check_section.md 2>&1' | Out-Null
$pace = ""
if (Test-Path $paceFile) { $pace = Get-Content $paceFile -Encoding UTF8 -Raw }

$today = Get-Date -Format "yyyy-MM-dd"
$reportPath = "reports\weekly_$today.md"

if ((Test-Path $reportPath) -and $pace) {
    # 追加到周报末尾（UTF8 无 BOM，与 grading 写出的文件保持一致）
    [System.IO.File]::AppendAllText((Resolve-Path $reportPath),
        $pace.Replace("`r`n", "`n"), (New-Object System.Text.UTF8Encoding($false)))
}

$paceLine = ""
$pm = [regex]::Match($pace, "让分 t=([+-][\d.]+)")
if ($pm.Success) { $paceLine = "`n效率模型复检：让分 t=$($pm.Groups[1].Value)（需 < -1.96 才接入）" }

if (Test-Path $reportPath) {
    $text = Get-Content $reportPath -Encoding UTF8 -Raw
    $m = [regex]::Match($text, "总量：[^\r\n]+")
    $totalLine = if ($m.Success) { $m.Value } else { "周报已生成" }
    $warn = if ($text -like "*校准流水线，不作*") { "`n注意：样本仍 <30 注，本统计仅供流水线校准参考。" } else { "" }
    $msg = "NBA 周度复盘已生成`n`n$totalLine$warn$paceLine`n`n打开完整周报？"
    $ans = [System.Windows.MessageBox]::Show($msg, "NBA 预测系统 · 周报", 'YesNo', 'Information')
    if ($ans -eq 'Yes') { Start-Process notepad.exe $reportPath }
} else {
    [System.Windows.MessageBox]::Show("周报生成失败，请查看 logs\weekly.log",
                                     "NBA 预测系统", 'OK', 'Warning') | Out-Null
}
