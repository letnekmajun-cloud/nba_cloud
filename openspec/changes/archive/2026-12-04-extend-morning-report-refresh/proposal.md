# Proposal

## Why

用户希望早晨报告检查持续到九点，以覆盖更晚生成的预测。

## What Changes

- 将面板刷新结束时间延长到北京时间 09:00，保持五分钟间隔。

## Capabilities

### New Capabilities

### Modified Capabilities
- `dashboard-team-predictions`: 延长早晨刷新时间。

## Impact

调整 cron 模板和说明，不改变分析及发送任务。
