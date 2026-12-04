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

### Requirement: 早晨预测刷新
系统 SHALL 从北京时间 07:20 至 09:00 每五分钟独立刷新面板，读取当时已生成的报告，且不改变分析或发送任务。

#### Scenario: 生成中的报告
- **WHEN** 早晨刷新时有新增报告内容
- **THEN** 面板下次刷新展示可关联的报告

#### Scenario: 报告未生成
- **WHEN** 刷新时没有新报告
- **THEN** 系统不运行预测或发送任务，继续展示已有内容及其日期
