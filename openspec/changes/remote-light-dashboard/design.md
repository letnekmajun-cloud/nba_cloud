# Design

## Context

面板是静态 HTML，Linux 通过 cron 采集数据。

## Goals / Non-Goals

**Goals:** 浅色显示、定期刷新和通过 HTTPS 和账号密码安全远程查看。

**Non-Goals:** 修改预测逻辑或建立多用户管理系统。

## Decisions

用 systemd 启动仅监听 127.0.0.1 的静态文件服务，Caddy 使用 HTTPS 和 HTTP Basic 认证对外反向代理；采集完成后生成面板。使用临时文件和原子替换避免读取不完整页面。部署由单独脚本完成，避免修改已有 cron。

## Risks / Trade-offs

需要指向服务器的域名、开放 80/443 端口及 Caddy 自动签发证书。账号密码由服务器管理员配置，密码仅以哈希保存。
