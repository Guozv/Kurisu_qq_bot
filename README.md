# Kurisu QQ Bot

[![MIT License](https://img.shields.io/badge/license-MIT-16765c)](LICENSE)
[![Python 3.12–3.14](https://img.shields.io/badge/Python-3.12–3.14-3776ab)](pyproject.toml)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2463eb)](compose.yaml)

基于 NoneBot2 和 NeroNet 的自托管 QQ 助手。用它在群里读链接、聊比赛、订阅资讯，在主人私聊里向个人助手提问、闲聊、发图或委托长期跟进。网页管理台按群展示开关、成员画像和订阅，日常管理可以直接点按钮。

[快速开始](#快速开始) · [个人助手](docs/personal-agent.md) · [命令速查](docs/commands.md) · [网页管理](docs/operations.md#网页管理与扫码恢复) · [升级与回滚](docs/operations.md#升级与回滚) · [安全反馈](SECURITY.md)

## 能做什么

| 想做的事 | 从这里开始 |
| --- | --- |
| 查看异常、审批、管理群聊、素材和表情 | [新版控制台](docs/console.md) · 七个主要入口，支持功能搜索和旧版回退 |
| 持续跟进选课、公开项目与截止时间 | [长期目标](docs/personal-agent.md#长期目标) · 先确认来源和期限，自动调整检查频率，提醒另行确认 |
| 查网页、盯通知、定时汇总邮件与待办 | [巡查中心](docs/personal-agent.md#网页查询和巡查) · 支持自然语言建任务、试运行、按变化提醒和多时刻定时 |
| 让机器人后台调研、读 PDF 或跟踪仓库发布 | [个人助手](docs/personal-agent.md) · 主人私聊委托，管理页确认周期任务、查看报告和控制额度 |
| 读私人文件、分析表格或生成图表 | [私人知识库](docs/private-documents.md) · [私聊工具](docs/owner-tools.md) · [部署断网计算沙箱](docs/sandbox.md) |
| 管理项目、私人记忆和早晚报 | [项目与记忆](docs/personal-agent.md#私人记忆和项目) · [早报和待办](docs/personal-agent.md#早报和邮件投递) · [GPT 私聊推理分级](docs/personal-agent.md#模型和额度) |
| 让机器人接上群里的话题 | [群聊与检索](docs/chat.md) · 按群选择模型，管理上下文、主动接话和表情 |
| 查看各项功能用哪个模型，换型号或调整限额 | [模型中心](docs/model-center.md) · 按任务、群、来源和规则预览修改，查看用量和回退记录 |
| 让独立的 Qwen 分担高频任务 | [按群启用混合模式](docs/chat.md#可选的混合模式) · 聊天正文继续使用 GPT 或 DeepSeek，已授权的接话、配图和链接任务默认传普通原文，可单群切换脱敏 |
| 在群里发起竞猜 | [选择题、猜数字、猜时刻和猜时长](docs/commands.md#群竞猜) · 主人在网页或 QQ 开盘，群友引用公告参与，各群独立记账 |
| 快速读完一篇文章 | [网页阅读](docs/chat.md#网页阅读) · 主动提问，或按群开启链接和 QQ 分享卡片自动概括 |
| 跟进 CS2、游戏折扣和 AI 动态 | [订阅与通知](docs/notifications.md) · HLTV 赛果与 Top 20、Steam、AI 日报、Tibo 公告 |
| 把个人提醒送到 QQ | [Gmail 和 Gemini 通知](docs/notifications.md#连接-gmail) · [截止日期提醒](docs/commands.md#私聊提醒) |
| 挑选跨群分享的内容 | [搬屎中心](docs/relay.md) · 从 QQ 合并转发和图片中挑选内容，「屎」和「涩图」可分别设置目标群，默认关闭 |
| 处理群里分享的媒体 | [媒体下载](docs/media.md) · B 站视频、Pixiv 图片和任务状态 |
| 配置其他模块 | [校园跑](docs/sports.md) · [扩展功能](docs/chat.md#扩展功能) |

## 快速开始

以下步骤适用于**首次在 Linux 服务器上部署 Kurisu QQ Bot**。可以使用已有的服务器，无需重装系统。

> **已经部署过？** 请直接看[升级与回滚](docs/operations.md#升级与回滚)，保留原有的 `.env`、`data/` 和 `secrets/`。

### 1. 准备环境

- **QQ 接入**：自行准备 QQ 客户端和 NeroNet。下面的命令只安装机器人和后台服务。
- **服务器工具**：安装 Git、[uv](https://docs.astral.sh/uv/) 和 Docker。用部署账号运行 `docker info` 和 `docker compose version`，确认都能正常返回。
- **项目目录**：以下示例使用部署账号主目录下的 `~/myllm`。如果该目录已有其他文件，请换一个空目录，并按[管理网页安装说明](docs/operations.md#网页管理与扫码恢复)调整用户服务路径。

在服务器上执行以下命令。如果克隆失败，请先解决错误再继续。后续命令也在项目根目录中运行，除非另有说明。

```bash
git clone https://github.com/Guozv/Kurisu_qq_bot.git ~/myllm
cd ~/myllm
uv sync --frozen --python 3.12
if [ ! -e .env ]; then install -m 600 .env.example .env; fi
```

### 2. 配置 QQ 账号和 NeroNet

用文本编辑器打开项目根目录下的 `.env`。先配置以下几项，即可测试 QQ 收发消息。

| 配置项 | 填写说明 |
| --- | --- |
| `BOT_QQ` | 用于登录 QQ 客户端、收发机器人消息的 QQ 号 |
| `OWNER_QQ` | 用于私聊管理机器人的个人 QQ 号，下文称为“主人账号”。请与 `BOT_QQ` 区分开 |
| `QQ_PROTOCOL_BACKEND` | 使用 NeroNet 时填 `neronet` |
| `NAPCAT_HTTP_URL` | 填 NeroNet 的 OneBot HTTP 地址。变量名沿用旧版，无需安装 NapCat。示例 `http://kurisu-neronet:5700` 中的主机名和端口要与实际部署一致 |
| `ONEBOT_ACCESS_TOKEN` | 已有令牌就填入现有值。如果还没有令牌，先留空，第 3 步会生成 |
| `ALLOWED_GROUPS` | 首次测试建议留空，之后可在私聊中授权。预先配置多个群时，群号用英文逗号分隔 |

**需要 AI 聊天时**，再填写 `LLM_BASE_URL`、`LLM_MODEL` 和服务商要求的 `LLM_API_KEY`。接口地址通常以 `/v1` 结尾，不要追加 `/chat/completions`。`LLM_SUMMARY_MODEL` 留空时，摘要使用主模型。只验证 `#help` 和 `#status` 时可以不配置模型。

### 3. 启动基础服务

```bash
.venv/bin/python -m scripts.manage prepare
docker compose config --quiet
docker compose up -d --build qqbot worker
docker compose ps
```

`prepare` 会补齐缺失的令牌并初始化数据目录。`config --quiet` 成功时通常没有输出。最后检查 `qqbot` 和 `worker` 是否正在运行。

- `qqbot` 负责收发 QQ 消息和运行个人助手，`worker` 负责提醒、早报汇总、折扣监控和备份。
- 这一步只启动这两个服务。[网页管理](docs/operations.md#网页管理与扫码恢复)、[Gmail](docs/notifications.md#连接-gmail) 和[媒体下载](docs/media.md) 需要按各自的指南另行启用。

### 4. 连接 NeroNet 并验证

用 `BOT_QQ` 对应的账号登录 QQ 客户端。如果第 2 步留空了令牌，现在从 `.env` 读取生成的 `ONEBOT_ACCESS_TOKEN`。在 NeroNet 中为下面两条连接配置同一个令牌，消息格式选择数组。

| 方向 | 配置 |
| --- | --- |
| 机器人 → NeroNet | `NAPCAT_HTTP_URL` 指向 NeroNet 的 OneBot HTTP 服务，请按实际主机和端口修改示例值 |
| NeroNet → 机器人 | 如果两个容器在同一 Compose 网络，反向 WebSocket 地址为 `ws://qqbot:8080/onebot/v11/ws` |

如果 NeroNet 没有加入机器人的 Docker 网络，通常无法直接使用 `qqbot` 这个主机名。请先按 [NeroNet 连接与排错](docs/operations.md#neronet-连接与排错) 检查网络。默认配置下，宿主机的 `localhost:8080` 不能直达机器人容器。

在服务器上运行以下命令检查 QQ 连接。

```bash
.venv/bin/python -m scripts.manage qq-status
```

在返回的 JSON 中找到 `probe`。如果其中的 `"ready"` 为 `true`，就可以用主人账号测试消息收发。如果为 `false`，先查看同一段中的 `status` 和 `reason`。

### 5. 测试私聊和群聊

| 验证步骤 | 预期结果 |
| --- | --- |
| 私聊机器人，发送 `#help` | 收到可用命令列表 |
| 私聊机器人，发送 `#status` | 看到服务与通知状态 |
| 用主人账号直接问「你能帮我做什么？」 | 配好模型后，[个人助手](docs/personal-agent.md)直接回答，无需先发命令 |
| 先让机器人加入测试群，再私聊发送 `#group allow 123456`（把 `123456` 换成实际群号），最后在群里 @机器人并提问 | 配好模型后，机器人在该群回复 |

没有收到回复时，先核对登录的 QQ 号与 `BOT_QQ`、`OWNER_QQ` 是否对应。只有群聊没有回复时，再检查群授权和模型配置。需要排查日志时，运行 `docker compose logs --tail=80 qqbot`。分享日志前请去掉令牌、二维码和个人信息。

## 数据与权限

- **授权前先告知群成员。** 群上下文、画像学习和表情收集可能处理没有 @ 机器人的消息。按需关闭相关功能。群成员可用 `#memory reset me` 清理本群中与自己关联的记忆。
- **保护运行数据。** `.env`、`secrets/`、`data/` 包含配置、会话和备份，请勿提交或上传。启用外部模型时，相关文本、图片或邮件内容可能发送给所选服务商。
- **按需启用第三方服务。** 使用者需确认账号和内容授权、平台规则及费用。该项目由社区独立维护，与 QQ 和各内容平台无官方关联。

## 开发与许可

[架构与维护](docs/architecture.md) · [持续集成](docs/ci.md) · [运行测试](docs/operations.md#验证) · [注册插件](docs/chat.md#注册模块) · [报告安全问题](SECURITY.md)

项目原创代码以 [MIT](LICENSE) 授权。第三方代码、字体、地图数据和其他素材的授权范围见[第三方声明](THIRD_PARTY_NOTICES.md)。
