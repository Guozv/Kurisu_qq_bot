# 安全问题报告

请用 [GitHub 私密漏洞报告](https://github.com/Guozv/Kurisu_qq_bot/security/advisories/new) 联系维护者。请勿在公开 Issue、讨论区或 PR 中披露可利用的细节。

## 报告中可以包含什么

- 受影响的提交或版本、组件、运行环境及预期行为。
- 用测试账号和虚构数据复现问题的最少步骤，以及实际影响。
- 已脱敏的日志片段。请去掉账号、群号、邮箱、聊天内容、内网地址、二维码、Cookie、令牌和授权链接。

请仅在自己有权测试的环境中验证。不要发送原始数据库、`.env`、`data/`、`secrets/` 或会话备份。维护者以默认分支上的最新代码为修复基线。

## 部署者发现凭据外泄时

1. 在相应服务商处撤销或轮换泄露的凭据，必要时结束旧会话。
2. 更新受影响服务的本地配置并重新加载，检查登录记录、异常调用和消息投递记录。
3. 检查 Git 历史、构建产物、日志和备份。删除当前版本中的值无法撤回已有副本。参见 [GitHub 敏感数据清理指南](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository)。

管理页与 QQ 登录界面请限制访问。将模型、邮件和下载凭据分别交给需要它们的服务，避免把运行目录打包到镜像或公开附件中。
