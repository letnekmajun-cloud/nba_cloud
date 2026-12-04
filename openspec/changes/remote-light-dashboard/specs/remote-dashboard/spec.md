# Spec Delta

## Purpose

让用户在远程服务器上查看自动更新的篮球数据面板，同时提供清晰可读的浅色界面与受限访问方式。

## ADDED Requirements

### Requirement: 浅色面板
面板 SHALL 使用浅色背景和深色文字展示现有数据。

#### Scenario: 打开面板
- **WHEN** 用户查看生成的面板
- **THEN** 页面以浅色风格显示。

### Requirement: 服务器访问和更新
服务器 SHALL 在采集后生成面板，并通过 HTTPS 及账号密码验证公开访问本机监听的页面。

#### Scenario: 采集完成
- **WHEN** 服务器完成一轮采集
- **THEN** 面板重新生成，访问者可看到新的页面。

#### Scenario: 未登录访问
- **WHEN** 未提供有效凭据的用户访问公网面板
- **THEN** 代理拒绝访问面板并要求认证。

#### Scenario: 已登录访问
- **WHEN** 用户通过 HTTPS 提供有效凭据
- **THEN** 代理返回面板页面。
