# Proposal

## Why

每日预测已经生成并发送，但球队页面无法查看本队相关内容，需要在面板中关联已有报告。

## What Changes

- 在球队页面展示最近一次相关比赛的 A、B 轮报告。
- 标识报告日期、比赛和来源，缺失时显示暂无。

## Capabilities

### New Capabilities
- `dashboard-team-predictions`: 球队页面展示已有预测报告。

### Modified Capabilities

## Impact

只读取已生成的报告和赛程；不修改任何定时任务、发送渠道或发送逻辑。
