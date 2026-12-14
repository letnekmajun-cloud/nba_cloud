# 周度复盘弹窗（每周一 17:00 触发，daily_kickoff 之后）。
# 本文件必须存为 UTF-8 with BOM（PowerShell 5.1 要求）。

$ErrorActionPreference = "Continue"
Set-Location C:\nba_forecast
Add-Type -AssemblyName PresentationFramework

# 生成深度切片周报（--weekly 内部先自动对账一次）
# 先把 B 轮账本也结算干净——周报开头的 A/B 判定段落要读它的累计 ROI
& cmd /c 'set NBA_ANALYSIS_DB=analysis_b.sqlite&& python -m nba_data.grading --summary-ascii' | Out-Null
& cmd /c 'python -m nba_data.grading --weekly' | Out-String

$today = Get-Date -Format "yyyy-MM-dd"
$reportPath = "reports\weekly_$today.md"

if (Test-Path $reportPath) {
    $text = Get-Content $reportPath -Encoding UTF8 -Raw
    $m = [regex]::Match($text, "总量：[^\r\n]+")
    $totalLine = if ($m.Success) { $m.Value } else { "周报已生成" }
    $warn = if ($text -like "*校准流水线，不作*") { "`n注意：样本仍 <30 注，本统计仅供流水线校准参考。" } else { "" }
    $msg = "NBA 周度复盘已生成`n`n$totalLine$warn`n`n打开完整周报？"
    $ans = [System.Windows.MessageBox]::Show($msg, "NBA 预测系统 · 周报", 'YesNo', 'Information')
    if ($ans -eq 'Yes') { Start-Process notepad.exe $reportPath }
} else {
    [System.Windows.MessageBox]::Show("周报生成失败，请查看 logs\weekly.log",
                                     "NBA 预测系统", 'OK', 'Warning') | Out-Null
}
