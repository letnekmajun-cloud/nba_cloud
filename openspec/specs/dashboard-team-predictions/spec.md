# dashboard-team-predictions Specification

## Purpose
TBD - created by archiving change dashboard-team-predictions. Update Purpose after archive.

## Requirements

### Requirement: 球队预测展示
面板 SHALL 将已有预测报告按场次关联至比赛双方球队，展示最近相关比赛的 A、B 轮报告及日期，缺失时明确说明。

#### Scenario: 双方查看同一场报告
- **WHEN** 已有报告包含可关联的比赛场次
- **THEN** 两支球队页面均可展开对应报告并看到轮次和日期

#### Scenario: 报告缺失或无法关联
- **WHEN** 球队没有可关联报告
- **THEN** 页面显示暂无预测，不显示其他球队内容

#### Scenario: 定时发送
- **WHEN** 新增面板展示
- **THEN** 原定时发送任务和渠道保持不变
