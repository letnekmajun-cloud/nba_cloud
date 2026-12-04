# Design

## Context

服务器响应使用 injuries 和嵌套 athlete。

## Goals / Non-Goals

修复解析和报告链路；不修改官方源优先策略或量化模型。

## Decisions

解析实际结构并兼容原有 athletes 结构，继续使用现有快照存储。

## Risks / Trade-offs

接口字段可能变化，通过代表性测试覆盖。旧空快照由后续采集更新。
