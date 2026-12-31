[← 返回项目首页](../README.md)

# 管理网页与运维

## NeroNet 连接与排错

1. 确认 `.env` 的 `BOT_QQ` 与 QQ 客户端的实际登录账号相同。`QQ_PROTOCOL_BACKEND=neronet` 选择协议适配器，`NAPCAT_HTTP_URL` 只指定 API 地址。示例中的 `5700` 需要与实际 HTTP 监听端口核对。
2. 若使用独立的 NeroNet 容器，可用 `docker network inspect myllm-qqbot_default` 检查网络成员。仅在项目名和网络未覆盖时使用此默认网络名。两个容器需能通过服务名或内网地址互访。容器内的 `127.0.0.1` 只指向该容器自身。
3. 开启 NeroNet 的 OneBot v11 HTTP 和反向 WebSocket，消息格式选数组。两端使用同一个 `ONEBOT_ACCESS_TOKEN`。不要将 OneBot 管理接口直接暴露到公网。
4. 修改 `.env` 后使用 `docker compose up -d --force-recreate qqbot` 重新载入配置。`.venv/bin/python -m scripts.manage qq-status` 通过容器探测连接，`docker compose ps` 只能确认进程健康。

网页取码适配器默认对 `kurisu-neronet` 容器执行本地显示检查。只有布局与[取码适配器](../services/admin_web/neronet_qr.py)匹配、且确认客户端正在等待扫码时，网页才会显示二维码。其他部署请直接使用 QQ 客户端登录。

## 网页管理与扫码恢复

[新版控制台](console.md)提供工作台、群管理、个人助手、搬屎、表情库、账号和系统七个入口。按 `Ctrl+K` 或点搜索，查找功能、群和任务。首次使用时先完成本节的管理服务配置，再按[构建和发布](console.md#构建和发布)安装前端。未构建时继续使用旧版，已有管理员可通过 `/classic/` 进入旧版。管理账号可以查看私人文件、邮件和记忆，请勿与群管理员共用。

在「群管理」勾选多个群或全选已授权群，点「批量设置」即可[一次管理多个群](console.md#一次管理多个群)。只需填写想修改的项目，确认前可以逐群核对变化。点击群名可以继续管理单个群的聊天、成员画像、订阅和下载任务。Tibo 的「今天补发」和 Qwen 分流授权仍按单群操作。

机器人每五分钟读取一次群目录，成员目录按需读取。离线时保留上次目录并标明状态。

「系统」管理功能开关、模型、推理、日报、黑名单和运行状态。「表情库」集中管理共享和各群的图片与备注。「个人助手」管理日程与任务。「账号连接」提供 QQ 和 HUB 扫码、校园跑账号管理及[本机登录助手](../deploy/local-login/README.md)。查询先显示网页预览；实际发送 QQ 消息要另选接收目标并确认。下载完成后的接收会话在创建前明确显示，私人提醒使用北京时间日期选择器。群内图片与共享图片分范围查看，详细备注保留版本冲突保护。校园跑个人设置继续使用独立个人管理页。

管理员登录默认维持 12 小时。仅在自己的设备上选择「记住登录 30 天」，可在重启或会话过期后恢复，恢复时更换凭证且保留原到期时间。敏感写操作不会自动重发。在「账号 → 登录设备」可以查看最近使用时间，撤销单台设备或退出全部设备。更换管理密码并重启服务后，旧设备失效。凭证摘要位于服务器私有目录，不进入机器人业务数据库或日常备份。

主人可在私聊直接管理机器人，或在明确 @ 机器人后管理当前群。参见[自然语言管理示例](bot-management.md)。在「系统 → 全局开关」单独关闭自然语言管理后，原有命令仍然可用。

群设置等操作通过持久任务交给机器人执行，保留原有 QQ 命令和管理接口。个人助手的任务审批、推理策略、分类评测和纠错记录通过管理接口写入共享数据库。同一操作编号去重，执行时重新核对群授权，结果不明时不自动重试。目录和预览接口需管理员登录，写入继续校验 Origin 与 CSRF。查询图片预览一小时后过期。

在「群管理」选中已授权群，打开「三层记忆」查看成员画像、短期摘要和长期记忆。点击成员卡片，或在「成员与画像」点击「查看三层记忆」，即可查看该成员在本群的人工底稿、当前动态、历史画像和关联记录。成员目录不全时，可在「成员与画像」刷新目录。

短期摘要与长期记忆属于全群。成员页按来源分段中的成员编号筛选，长期记忆还可能引用更早的群聊分段。出现在某人的页面仅说明来源涉及该成员，不能据此判断每句话是谁说的。页面不展示近期消息原文、画像证据或私聊记录。查看和搜索只读取已有数据，不调用模型。

「群友画像」支持按群和成员搜索、编辑人工底稿、管理动态信息、查看依据和恢复历史版本。网页与 QQ 管理命令共用画像服务；保存采用版本校验，冲突时保留网页草稿。人工资料不会被后台学习直接覆盖。

已获准且开启画像的群默认学习上线后的文字消息，包括没有 @ 机器人的发言。现有 DeepSeek 每群五分钟最多处理五十条；没有新消息不调用，不自动使用 GPT 套餐。待处理原文保留最多一天，学习条目保留简短证据。本人明确自述可作为事实，互动观察和群梗至少需两条独立消息；近期状态三十天、互动观察和群梗九十天未更新后停止注入，固定条目不自动过期。群友可以明确要求纠正、忘记或暂停自己的画像，主人可管理指定成员。个人或整群记忆清理同时清理对应动态画像和待处理材料，人工底稿仍保留。

画像学习可在管理页全局开关、按群或按成员暂停。实现使用附加 SQLite 表，保留原有 `group_profiles` 人工底稿；聊天、网页、学习任务通过版本和清理代次避免相互覆盖。管理接口受管理员登录保护，写入校验 Origin 与 CSRF，页面不显示模型、QQ 或邮箱密钥。图形化操作记录保存三十天。

管理服务支持通过 `KURISU_ADMIN_ROOT` 指向原部署目录，同时从独立版本目录启动代码，便于与机器人镜像保持同版并回滚；凭据和数据库仍读取原部署目录。

管理页提供独立密码登录、真实在线状态、最近掉线记录与二维码刷新，支持手机访问。网页服务以用户服务运行，监听 `127.0.0.1:16100`，QQ 离线期间仍可访问。二维码需要手动刷新，扫码后在手机确认；状态每 15 秒更新。

域名由部署者自行配置。更新网页后重启 `kurisu-qq-admin.service`。管理网页和 QQ 监管的 systemd 用户服务模板默认使用 `%h/myllm`，其中 `%h` 是运行该服务的用户主目录。若项目位于其他目录，安装前请调整 `WorkingDirectory` 和 `ExecStart`。

先准备一个自己控制的 HTTPS 域名，通过反向代理或内网穿透把请求转发到服务器的 `127.0.0.1:16100`。以下两处命令都要把 `https://admin.example.org` 替换为实际访问地址。使用部署账号在服务器项目目录运行安装脚本。

```bash
bash deploy/install-admin.sh https://admin.example.org
```

管理地址及随机密码保存在 `secrets/qq-admin-access.json`，密码摘要保存在 `secrets/qq-admin.env`，权限均为 `600`。配置独立于模型、SMTP 和 OneBot 凭据。需要更换密码时运行以下命令，重启网页服务后生效：

```bash
.venv/bin/python -m scripts.admin_web --public-url https://admin.example.org --reset-password
systemctl --user restart kurisu-qq-admin.service
```

使用 HTTPS 打开管理页面。管理会话使用 Secure、HttpOnly 和 SameSite Cookie，修改请求校验 Origin 与 CSRF。页面展示连接诊断及功能状态，二维码在服务内存中短时保留。

## 维护、备份与回滚

已有部署要更新版本时，请直接看[升级与回滚](#升级与回滚)。下面的监管和告警服务按需安装。

### QQ 在线监管与邮件告警

QQ 监管独立运行在宿主机部署账号的用户服务中，每 15 秒核对 QQ 账号、真实在线状态、OneBot 连接及容器状态。`/healthz` 表示进程存活，`/readyz` 仅在 QQ 账号正确且消息连接正常时返回 200；QQ 掉线时返回 503。主人私聊 `#status` 或在服务器执行 `.venv/bin/python -m scripts.manage qq-status` 可查看真实状态、最近恢复记录与邮件配置情况。

```bash
bash deploy/install-supervisor.sh
systemctl --user status kurisu-qq-supervisor.service
.venv/bin/python -m services.qq_supervisor --report
```

NeroNet 模式下，QQ 监管服务通过 OneBot 检查连接。客户端掉线时请检查 QQ 登录、NeroNet 进程以及双向网络。监管服务不调用旧网关的原生恢复操作，也不通过邮件发送登录二维码。需要按资源用量做预防性维护时，可单独启用下方的资源监控。

SMTP 配置仅在宿主机 `secrets/qq-alert-mail.env` 中，权限须为 600，发件人为 `<机器人QQ>@qq.com`，收件人为 `<主人QQ>@qq.com`。`SMTP_USER`、`MAIL_FROM` 和 `MAIL_TO` 留空时，服务根据 `BOT_QQ` 和 `OWNER_QQ` 推导邮箱。显式配置必须与这两个账号一致，迁移部署后请核对旧文件。安装脚本只生成空授权码模板，不覆盖已有配置。在机器人 QQ 邮箱开启 SMTP 后填写 `SMTP_AUTH_CODE`（邮箱授权码），监管会自动重载，无需重启 QQ。普通应用容器只挂载 Gmail 专用凭据目录，不挂载该 SMTP 文件。[QQ 邮箱授权说明](https://help.mail.qq.com/detail/106/985)

```bash
# 填好授权码后，显式排队一封测试邮件；实际发送结果通过 qq-status 查看。
.venv/bin/python -m services.qq_supervisor --mail-test
```

离线告警通过独立 SMTP 队列发送。同一故障会去重，恢复时按投递状态决定是否另发通知。

缺授权码明确显示 `unconfigured`，不消耗发送次数；已确认未提交的失败最多尝试三次，提交后确认丢失标记 `uncertain`，避免盲目重发。恢复时取消过时的待发告警。邮件不包含聊天、密码或管理令牌，仅发送到已配置的主人邮箱。

观测记录保留七天，报告中的无探测时间段计为未知，不计作在线。部署后先持续观察 48 小时，邮件送达及真实 QQ 收发需分别验收。服务端撤销登录授权时仍可能需要手机扫码；记录失效证据，不承诺永久免扫码。停止监管可执行 `systemctl --user stop kurisu-qq-supervisor.service`，QQ 和后台任务继续独立运行。

QQ 心跳只能确认本地消息连接。业务探测还检查登录账号、在线状态，以及最近的真实消息或网络查询结果。

### NeroNet 资源监控与空闲恢复

适用于运行在 `~/myllm` 的 Linux 用户级 Docker 部署，需要 cgroup v2、Python 3.12、用户级 systemd、`kurisu-neronet`、`myllm-qqbot-qqbot-1` 和已启用的 QQ 在线监管。安装脚本先做只读预检。单独安装时默认仅采集，启用重启保护需显式选择。

```bash
bash deploy/install-neronet-guard.sh --observe-only
# 如需自动恢复，用下面这条替代上一条
bash deploy/install-neronet-guard.sh --auto-recover
systemctl --user list-timers kurisu-neronet-guard.timer
python3 -IB ~/.local/share/kurisu-neronet-guard/neronet_guard.py --report
```

每分钟采集一次，在 `~/.local/state/kurisu-neronet-guard/guard.sqlite3` 保留 30 天。报告按同一次 QQ 进程启动计算 1 小时、24 小时和 7 天的变化，包含实际采样跨度和样本数。采样只保存进程、容器标识和资源计数，不记录消息或文件路径。8 MiB 可写匿名区与相邻的 4 KiB 保护页配对，只用于估算疑似线程栈的数量。

- 当前容器运行满 24 小时，同一 QQ 进程持续至少 15 分钟达到任一门槛才考虑重启。门槛为指向自身 maps 的描述符 16,000 个、疑似线程栈 32,000 对或 QQ 主进程匿名常驻内存 1,280 MiB。采样间隔超过 90 秒会重新计时。
- 如果固定门槛尚未触发，还会在同一进程过去 24 小时内对比两个分开的采样窗口。取至少 30 分钟前的 16 个连续样本作为基准，对比最近 15 分钟的最低值。指向自身 maps 的描述符至少 4,096 个且比基准最高值多 64 个以上，同时映射对数及扣除活跃线程后的对数均增加至少 96，扣除后仍有至少 8,192 对时，再核对这些映射的实际内存用量。只有合计 RSS 和交换空间占用达到 256 MiB 才尝试恢复。这些值是预防性维护门槛，无法据此确定泄漏根因。
- 仅在北京时间 03:00 至 06:00 前执行。检查部署锁、QQ 探活、最近 3 分钟的收发和近期任务，等待 10 秒后再次检查。有竞争或指标不可用时跳过。期间有极短的消息到达竞态，重启可能导致短暂离线，必要时要人工扫码。
- 只对启用时绑定的容器 ID 执行一次重启。容器重建后要重新预检并启用。尝试先落盘，7 天内不再执行。恢复后检查容器和 QQ 的新启动时间、在线状态和资源用量。所有固定指标都要低于门槛，触发指标至少下降一半。增长触发时还要核对 maps 描述符、映射对数、相关内存占用三项是否均至少下降一半。报告中的 `last_check` 记录回收前后的读数，`stack_kib` 为上述映射的 RSS 加交换空间。失败或中断后暂停自动恢复，保留原有掉线告警。
- `last_restart` 中的 `still_high` 表示 QQ 已上线但资源没有充分回落。遇到该状态、`manual_check` 或 `unconfirmed` 时，先核对 QQ 登录和资源占用，避免连续重启。确认后执行 `python3 -IB ~/.local/share/kurisu-neronet-guard/neronet_guard.py --confirm-restored 时间戳`，时间戳取报告中 `last_restart` 的首项。程序会再次核对在线状态并保留冷却期。
- 切回仅监控时重新执行 `--observe-only` 安装命令，关闭后续采样可用 `systemctl --user disable --now kurisu-neronet-guard.timer`。查看最近运行结果可用 `journalctl --user -u kurisu-neronet-guard.service -n 20`。

### 日常检查

| 想确认什么 | 在服务器项目目录运行 | 如何判断 |
| --- | --- | --- |
| 容器是否启动 | `docker compose ps` | 查看各服务的运行状态和健康检查结果 |
| QQ 能否收发消息 | `.venv/bin/python -m scripts.manage qq-status` | 查看 `probe.ready`。若为 `false`，同时检查 `probe.status` 和 `probe.reason` |
| 配置是否载入 | `docker compose exec qqbot python -m scripts.manage check` | 检查账号、群号和凭据配置状态。分享结果前请脱敏 |
| 最近有什么错误 | `docker compose logs --tail=100 qqbot worker` | 查看两个基础服务的日志。若已启用 Gmail，可在命令末尾加 `gmail` |

需要验证模型接口时，运行 `docker compose exec qqbot python -m scripts.manage doctor`。它会检查 QQ 登录状态，在已配置模型时发送一次真实测试请求，可能消耗额度。Gmail 和 Steam 显示的是后台任务心跳，不能据此确认已成功收信或查价。

### 升级与回滚

**先备份，再根据原来的部署方式选择升级步骤。** 不要用 `.env.example` 覆盖已有 `.env`。同时记录当前的 Git 提交号或部署版本号，保留配置和凭据的受控副本。

```bash
git rev-parse HEAD
.venv/bin/python -m scripts.manage backup
```

备份命令输出 SQLite 快照路径。快照按日期命名，同一天再次执行会覆盖当天的文件，系统只保留最近七份。若要长期保留升级前的快照，请把它另存到受保护的位置。数据库包含个人会话和邮件预览，不要放进 Git。

| 原来的部署方式 | 如何升级 | 需要撤回时 |
| --- | --- | --- |
| 按首页使用 Docker Compose | 在工作区干净且已确认目标分支时，用 `git pull --ff-only` 更新源码，再运行 `uv sync --frozen --python 3.12` 和 `docker compose up -d --build qqbot worker` | 恢复升级前记录的代码版本，按该版本的依赖重新构建原有服务 |
| 使用发布脚本，且没有 `deploy/production/pointers.json` | 更新源码后，按需运行 `bash deploy/release.sh qqbot worker` | 旧版回滚脚本没有 `worker` 选项。要同时回退两个基础服务，请恢复升级前的代码版本和依赖，重新构建这两个服务 |
| 已有 `deploy/production/pointers.json` | 按[生产发布说明](../deploy/README.md)依次生成、检查和激活候选版本 | 先用 `bash deploy/rollback.sh --check` 检查上一版本。确认要切回时再运行 `bash deploy/rollback.sh` |

表中的 `qqbot worker` 仅覆盖基础服务。其他已启用服务也有代码变更时，请按相应指南一起更新。升级后先检查容器和 QQ 连接，再用主人账号私聊发送 `#help`。验证通过就结束，无需执行回滚。

**回滚应用不会自动恢复数据库。** 如果新旧版本的数据结构不兼容，先停止所有会写入该数据库的进程，保留当前数据库及其 `-wal`、`-shm` 文件，再恢复兼容快照。不要让旧快照与其他版本的日志文件混用。

### 消息投递与日志

通知提交成功后标记 sent；OneBot 明确拒绝会有限重试，网络超时或发送中断标记 uncertain，避免盲目重复。`#status` 可查看 uncertain/failed 数量，需人工核实后再处理。容器日志每份最多 10 MB、保留三份。维护脚本不运行全局 Docker 清理。

仅当你通过 Windows 上的 WSL 和 Docker Desktop 部署时，才需要保持这三者运行。`restart: unless-stopped` 负责 Docker 恢复后的容器重启；Windows 开机启动和休眠策略仍需宿主机管理员配置并在维护窗口验证。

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
