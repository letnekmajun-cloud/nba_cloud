# Proposal

## Why

报告在早晨逐场生成，原面板刷新依赖采集或分析结束，不能保证从七点二十分及时展示新增内容。

## What Changes

- 添加独立的早晨面板刷新计划，读取已有报告。
- 保持原分析与发送任务、渠道和运行时间不变。

## Capabilities

### New Capabilities

### Modified Capabilities
- `dashboard-team-predictions`: 添加早晨报告刷新要求。

## Impact

仅增加面板刷新计划及说明，既有服务器需单独安装新条目。
