# Design

## Context

原面板刷新窗口结束于北京时间 08:00。

## Goals / Non-Goals

延长到 09:00，不改动分析和发送。

## Decisions

在 UTC 00 点每五分钟及 01:00 刷新，保留前一日 23:20 起的任务。

## Risks / Trade-offs

已部署的 crontab 需手动合并，不自动生效。
