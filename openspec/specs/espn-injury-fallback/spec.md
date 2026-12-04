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
