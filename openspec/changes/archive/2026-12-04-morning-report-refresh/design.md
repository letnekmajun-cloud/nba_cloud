# Design

## Context

现有采集和分析完成时刷新面板，报告逐场追加。

## Goals / Non-Goals

增设早晨刷新；不更改原调度和发送。

## Decisions

UTC cron 分钟 20 至 55 和下一小时 00 对应北京时间 07:20 至 08:00，每五分钟独立调用现有静态生成器。

## Risks / Trade-offs

静态面板直到生成结束并刷新浏览器才可见；既有 crontab 不自动更新。
