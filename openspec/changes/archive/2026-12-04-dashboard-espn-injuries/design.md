# Design

## Context

页面使用官方表，ESPN 存储于比赛快照。

## Goals / Non-Goals

展示可核实来源，不影响分析。

## Decisions

按最近赛前比赛读取最新摘要，并区分空列表、缺失与非法数据；缺失时显示旧官方版本和时间。

## Risks / Trade-offs

ESPN 仅覆盖已采集比赛，其他球队可能只有旧官方数据，页面须显示时间。
