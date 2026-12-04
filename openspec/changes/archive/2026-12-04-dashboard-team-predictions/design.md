# Design

## Context

A、B 轮已将每场中文 Markdown 追加到各自日期文件，比赛行有场次 ID。

## Goals / Non-Goals

只展示已有报告；不修改预测或发送任务。

## Decisions

依据场次 ID 与数据库赛程关联双方，每轮选最近报告日期的最近比赛；正文转义后折叠展示。文件缺失或格式异常时忽略。

## Risks / Trade-offs

报告文件可能历史残留，明确标注日期；面板按现有采集刷新节奏更新。
