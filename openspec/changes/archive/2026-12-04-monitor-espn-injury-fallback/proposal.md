# Proposal

## Why

ESPN 兜底曾静默返回空列表，状态却错误地声称兜底可用，需要持续检查真实数据和解析结果。

## What Changes

- 记录每轮伤停原始数与有效数并在状态中展示。
- 连续解析异常时告警，提供独立 ESPN 检查命令。

## Capabilities

### New Capabilities

### Modified Capabilities
- `espn-injury-fallback`: 增加健康监测及独立检查。

## Impact

影响采集器、告警和测试，不请求 NBA 官方源。
