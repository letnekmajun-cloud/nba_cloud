# point-in-time Specification

## Purpose
确保历史时点查询仅使用当时已采集的数据，并使新闻可以关联多个球队，以提高分析与回测结果的可信度。

## Requirements

### Requirement: 历史可见性
系统 SHALL 仅使用截至查询时点已采集的伤病与比分，且不得复用未来时点的评级。

#### Scenario: 延迟采集
- **WHEN** 数据在查询时点之后采集
- **THEN** 历史查询不返回该数据

### Requirement: 新闻球队关联
系统 SHALL 保留同一篇新闻与多个球队的关联。

#### Scenario: 重复新闻
- **WHEN** 多个球队采集到同一篇新闻
- **THEN** 每支球队的查询均可找到该新闻
