# dashboard-injury-sources Specification

## Purpose
TBD - created by archiving change dashboard-espn-injuries. Update Purpose after archive.

## Requirements

### Requirement: 后台伤停来源
后台 SHALL 按球队展示可用的最新赛前 ESPN 伤停快照及采集时间，无快照时展示官方报告及其时间，不能将缺失数据表述为无伤停。

#### Scenario: 赛前 ESPN 快照
- **WHEN** 球队有赛前比赛且存在 ESPN 伤停快照
- **THEN** 页面展示该球队的记录并标注 ESPN 和采集时间

#### Scenario: 无 ESPN 快照
- **WHEN** 球队没有 ESPN 快照
- **THEN** 页面标注官方报告时间或说明暂无数据
