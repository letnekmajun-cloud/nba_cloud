# espn-injury-fallback Specification

## Purpose
TBD - created by archiving change fix-espn-injury-fallback. Update Purpose after archive.

## Requirements

### Requirement: ESPN 伤停兜底
系统 SHALL 解析 ESPN 比赛摘要的球队伤停列表，在无官方报告时提供球员、状态和原因并标明来源。

#### Scenario: 嵌套伤停记录
- **WHEN** ESPN 返回球队 injuries 列表及嵌套 athlete
- **THEN** 兜底报告展示对应球员、状态、原因和 ESPN 来源

#### Scenario: 无伤停
- **WHEN** ESPN 没有伤停记录
- **THEN** 系统返回空伤停列表且不产生虚假记录

### Requirement: 兜底健康监测
系统 SHALL 在采集 ESPN 摘要时记录原始伤停与可用于报告的记录数，连续发现不匹配时告警，并提供不访问官方伤停源的独立检查。

#### Scenario: 解析缺失
- **WHEN** ESPN 返回伤停记录但解析后可用记录数量不足
- **THEN** 系统记录异常并计入连续失败告警

#### Scenario: 没有比赛或没有伤停
- **WHEN** 没有赛前比赛或原始伤停为空
- **THEN** 系统不将空数据视为解析成功的证据或解析失败

#### Scenario: 独立检查
- **WHEN** 用户执行 ESPN 伤停检查
- **THEN** 系统检查 ESPN 数据并报告原始与有效数量，不请求 NBA 官方伤停源
