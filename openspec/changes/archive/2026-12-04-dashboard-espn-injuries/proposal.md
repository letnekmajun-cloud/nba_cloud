# Proposal

## Why

后台只读取旧官方报告，无法展示已采集的 ESPN 兜底伤停，造成信息过时和误解。

## What Changes

- 每队展示新近比赛 ESPN 快照，标注来源和采集时间。
- 无 ESPN 快照时保留官方数据并明确其时间；无数据时明确说明。

## Capabilities

### New Capabilities
- `dashboard-injury-sources`: 后台伤停来源展示。

### Modified Capabilities

## Impact

影响静态面板渲染及测试，不改变分析与数据库采集。
