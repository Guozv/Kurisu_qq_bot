[← 返回项目首页](../README.md)

# 管理网页与运维

## NeroNet 连接与排错

1. 确认 `.env` 的 `BOT_QQ` 与 QQ 客户端的实际登录账号相同。`QQ_PROTOCOL_BACKEND=neronet` 选择协议适配器，`NAPCAT_HTTP_URL` 只指定 API 地址。示例中的 `5700` 需要与实际 HTTP 监听端口核对。
2. 若使用独立的 NeroNet 容器，可用 `docker network inspect myllm-qqbot_default` 检查网络成员。仅在项目名和网络未覆盖时使用此默认网络名。两个容器需能通过服务名或内网地址互访。容器内的 `127.0.0.1` 只指向该容器自身。
3. 开启 NeroNet 的 OneBot v11 HTTP 和反向 WebSocket，消息格式选数组。两端使用同一个 `ONEBOT_ACCESS_TOKEN`。不要将 OneBot 管理接口直接暴露到公网。
4. 修改 `.env` 后使用 `docker compose up -d --force-recreate qqbot` 重新载入配置。`.venv/bin/python -m scripts.manage qq-status` 通过容器探测连接，`docker compose ps` 只能确认进程健康。

网页取码适配器默认对 `kurisu-neronet` 容器执行本地显示检查。只有布局与[取码适配器](../services/admin_web/neronet_qr.py)匹配、且确认客户端正在等待扫码时，网页才会显示二维码。其他部署请直接使用 QQ 客户端登录。

## 网页管理与扫码恢复

管理页固定使用暗色主题，入口分为「群管理」「全局管理」「运行状态」。先从真实群目录选择一个群，再管理本群聊天、接话、配图、成员画像、订阅和下载任务。已有成员、模型、赛事、任务和提醒直接列出，使用旁边的按钮操作，无需填写命令或对象编号。群目录由机器人每五分钟读取，成员目录按需读取；离线时保留上次目录并标明状态。Tibo 的“今天补发”只作用于当前群。

全局页管理功能总开关、默认模型与主人私聊、私人提醒、日报、表情库、黑名单和校园跑授权。查询先显示网页预览；实际发送 QQ 消息要另选接收目标并确认。下载完成后的接收会话在创建前明确显示，私人提醒使用北京时间日期选择器。群内图片与共享图片分范围查看，详细备注保留版本冲突保护。校园跑个人设置继续使用独立个人管理页。

网页操作通过持久任务交给机器人运行时执行，调用结构化业务操作并返回状态；保留旧 QQ 命令及旧管理接口兼容。同一操作编号去重，执行时重新核对群授权，结果不明时不自动重试。目录和预览接口需管理员登录，写入继续校验 Origin 与 CSRF。查询图片预览一小时后过期。

「群友画像」支持按群和成员搜索、编辑人工底稿、管理动态信息、查看依据和恢复历史版本。网页与 QQ 管理命令共用画像服务；保存采用版本校验，冲突时保留网页草稿。人工资料不会被后台学习直接覆盖。

已获准且开启画像的群默认学习上线后的文字消息，包括没有 @ 机器人的发言。现有 DeepSeek 每群五分钟最多处理五十条；没有新消息不调用，不自动使用 GPT 套餐。待处理原文保留最多一天，学习条目保留简短证据。本人明确自述可作为事实，互动观察和群梗至少需两条独立消息；近期状态三十天、互动观察和群梗九十天未更新后停止注入，固定条目不自动过期。群友可以明确要求纠正、忘记或暂停自己的画像，主人可管理指定成员。个人或整群记忆清理同时清理对应动态画像和待处理材料，人工底稿仍保留。

画像学习可在管理页全局开关、按群或按成员暂停。实现使用附加 SQLite 表，保留原有 `group_profiles` 人工底稿；聊天、网页、学习任务通过版本和清理代次避免相互覆盖。管理接口受管理员登录保护，写入校验 Origin 与 CSRF，页面不显示模型、QQ 或邮箱密钥。图形化操作记录保存三十天。

管理服务支持通过 `KURISU_ADMIN_ROOT` 指向原部署目录，同时从独立版本目录启动代码，便于与机器人镜像保持同版并回滚；凭据和数据库仍读取原部署目录。

管理页提供独立密码登录、真实在线状态、最近掉线记录与二维码刷新，支持手机访问。网页服务以用户服务运行，监听 `127.0.0.1:16100`，QQ 离线期间仍可访问。二维码需要手动刷新，扫码后在手机确认；状态每 15 秒更新。

域名由部署者自行配置。更新网页后重启 `kurisu-qq-admin.service`。两个用户服务模板默认使用 `%h/myllm`。若项目位于其他目录，安装前请调整 `WorkingDirectory` 和 `ExecStart`。

先为管理页准备可用的 HTTPS 内网穿透地址，再安装网页服务：

```bash
bash deploy/install-admin.sh https://your-admin-domain
```

管理地址及随机密码保存在 `secrets/qq-admin-access.json`，密码摘要保存在 `secrets/qq-admin.env`，权限均为 `600`。配置独立于模型、SMTP 和 OneBot 凭据。需要更换密码时运行以下命令，重启网页服务后生效：

```bash
.venv/bin/python -m scripts.admin_web --public-url https://your-admin-domain --reset-password
systemctl --user restart kurisu-qq-admin.service
```

内网穿透的上游指向 `127.0.0.1:16100`。公网使用 HTTPS，管理会话使用 Secure、HttpOnly 和 SameSite Cookie，修改请求校验 Origin 与 CSRF。页面展示连接诊断及功能状态，二维码在服务内存中短时保留。

## 维护、备份与回滚

### QQ 在线监管与邮件告警

QQ 监管独立运行在宿主机部署账号的用户服务中，每 15 秒核对 QQ 账号、真实在线状态、OneBot 连接及容器状态。`/healthz` 表示进程存活，`/readyz` 仅在 QQ 账号正确且消息连接正常时返回 200；QQ 掉线时返回 503。主人私聊 `#status` 或在服务器执行 `.venv/bin/python -m scripts.manage qq-status` 可查看真实状态、最近恢复记录与邮件配置情况。

```bash
bash deploy/install-supervisor.sh
systemctl --user status kurisu-qq-supervisor.service
.venv/bin/python -m services.qq_supervisor --report
```

NeroNet 模式只通过 OneBot 检查连接。客户端掉线时请检查 QQ 登录、NeroNet 进程以及双向网络。监管服务不调用旧网关的原生恢复操作，也不通过邮件发送登录二维码。

SMTP 配置仅在宿主机 `secrets/qq-alert-mail.env` 中，权限须为 600，发件人为 `<机器人QQ>@qq.com`，收件人为 `<主人QQ>@qq.com`。`SMTP_USER`、`MAIL_FROM` 和 `MAIL_TO` 留空时，服务根据 `BOT_QQ` 和 `OWNER_QQ` 推导邮箱。显式配置必须与这两个账号一致，迁移部署后请核对旧文件。安装脚本只生成空授权码模板，不覆盖已有配置。在机器人 QQ 邮箱开启 SMTP 后填写 `SMTP_AUTH_CODE`（邮箱授权码），监管会自动重载，无需重启 QQ。普通应用容器只挂载 Gmail 专用凭据目录，不挂载该 SMTP 文件。[QQ 邮箱授权说明](https://help.mail.qq.com/detail/106/985)

```bash
# 填好授权码后，显式排队一封测试邮件；实际发送结果通过 qq-status 查看。
.venv/bin/python -m services.qq_supervisor --mail-test
```

离线告警通过独立 SMTP 队列发送。同一故障会去重，恢复时按投递状态决定是否另发通知。

缺授权码明确显示 `unconfigured`，不消耗发送次数；已确认未提交的失败最多尝试三次，提交后确认丢失标记 `uncertain`，避免盲目重发。恢复时取消过时的待发告警。邮件不包含聊天、密码或管理令牌，仅发送到已配置的主人邮箱。

观测记录保留七天，报告中的无探测时间段计为未知，不计作在线。部署后先持续观察 48 小时，邮件送达及真实 QQ 收发需分别验收。服务端撤销登录授权时仍可能需要手机扫码；记录失效证据，不承诺永久免扫码。停止监管可执行 `systemctl --user stop kurisu-qq-supervisor.service`，QQ 和后台任务继续独立运行。

QQ 心跳只能确认本地消息连接。业务探测还检查登录账号、在线状态，以及最近的真实消息或网络查询结果。

```bash
docker compose ps
docker compose exec qqbot python -m scripts.manage check
docker compose exec qqbot python -m scripts.manage doctor
docker compose logs --tail 100 qqbot worker gmail
.venv/bin/python -m scripts.manage backup
bash deploy/release.sh
bash deploy/rollback.sh 版本号
```

`check` 输出 QQ 号、群号及凭据是否已配置，分享结果前请脱敏。`doctor` 检查真实 QQ 登录、模型接口、Gmail 同步及 Steam 价格；会产生正常的同步/通知队列写入，但不会主动发测试邮件。健康检查表示进程及时完成调度，等待授权不等于真实业务已验收。

每日首次维护调度通过 SQLite 在线备份保存一致数据库快照，保留最近七份，位于 `data/backups`。备份包含私人会话和邮件通知预览，目录权限为 700；需要异机备份时自行选择受控存储。

发布脚本保存无凭据的代码归档及独立应用镜像标签。回滚脚本选择已保留的应用镜像，保留当前数据与 QQ 会话。跨数据库结构版本回滚前必须评估迁移兼容性；必要时在停止本项目后用发布前快照恢复。恢复时同时移走旧数据库的 `-wal`、`-shm`，避免混用日志。

通知提交成功后标记 sent；OneBot 明确拒绝会有限重试，网络超时或发送中断标记 uncertain，避免盲目重复。`#status` 可查看 uncertain/failed 数量，需人工核实后再处理。容器日志每份最多 10 MB、保留三份。维护脚本不运行全局 Docker 清理。

WSL、Docker Desktop 和 Windows 宿主机必须保持运行。`restart: unless-stopped` 负责 Docker 恢复后的容器重启；Windows 开机启动和休眠策略仍需宿主机管理员配置并在维护窗口验证。

## 验证

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
uv lock --check
docker compose config --quiet
```

测试覆盖邮件基线/筛选/历史游标恢复/去重/摘要降级，DDL 确认/取消/重启/补发，私聊与两群隔离和权限，史低与新史低边界，通知取消/过期/不确定发送，SQLite 并发与备份，以及实际 NoneBot 反向 WebSocket 的鉴权、命令和群触发流程。外部服务使用模拟响应，真实 QQ、OAuth、模型和带密钥价格请求需在配置后另行验收。

参考：[Gmail 同步](https://developers.google.com/workspace/gmail/api/guides/sync)、[Google OAuth](https://developers.google.com/identity/protocols/oauth2)、[ITAD API](https://docs.isthereanydeal.com/)、[OpenAI 兼容 Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)。

## 旧版 NapCat 兼容

仅供仍使用旧网关的独立部署。不要让两个网关同时登录同一账号。新部署请按本页开头的 NeroNet 说明操作。

旧版使用 `QQ_PROTOCOL_BACKEND=napcat`、`NAPCAT_HTTP_URL=http://napcat:5700` 和 `legacy-napcat` Compose 配置。运行 `prepare` 后可用 `docker compose --profile legacy-napcat up -d napcat` 启动。通过 SSH 转发 `16099` 到服务器回环地址，使用 `NAPCAT_WEBUI_TOKEN` 登录 WebUI。首次生成的配置不会自动覆盖已有文件。

旧版原生恢复和 `.venv/bin/python -m services.qq_supervisor --login-qr-mail` 仅适用于这一模式。参见[历史兼容说明](../deploy/napcat_patches/README.md)。
