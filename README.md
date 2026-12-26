# Kurisu QQ Bot

[![MIT License](https://img.shields.io/badge/license-MIT-16765c)](LICENSE)
[![Python 3.12–3.14](https://img.shields.io/badge/Python-3.12–3.14-3776ab)](pyproject.toml)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2463eb)](compose.yaml)

基于 NoneBot2 和 NeroNet 的自托管 QQ 助手。用它在群里读链接、聊比赛、订阅资讯，在私聊里收邮件和截止日期提醒。网页管理台按群展示开关、成员画像和订阅，日常管理可以直接点按钮。

[快速开始](#快速开始) · [命令速查](docs/commands.md) · [网页管理](docs/operations.md) · [安全反馈](SECURITY.md)

## 能做什么

| 想做的事 | 从这里开始 |
| --- | --- |
| 让机器人接上群里的话题 | [群聊与检索](docs/chat.md) · 按群选择模型，管理上下文、主动接话和表情 |
| 快速读完一篇文章 | [网页阅读](docs/chat.md#网页阅读) · 主动提问，或按群开启链接和 QQ 分享卡片自动概括 |
| 跟进 CS2、游戏折扣和 AI 动态 | [订阅与通知](docs/notifications.md) · HLTV 赛果与 Top 20、Steam、AI 日报、Tibo 公告 |
| 把个人提醒送到 QQ | [Gmail 和 Gemini 通知](docs/notifications.md#连接-gmail) · [截止日期提醒](docs/commands.md#私聊提醒) |
| 处理群里分享的媒体 | [媒体下载](docs/media.md) · B 站视频、Pixiv 图片和任务状态 |
| 配置其他模块 | [校园跑](docs/sports.md) · [扩展功能](docs/chat.md#扩展功能) |

## 快速开始

以下步骤适用于**全新 Linux 环境**，使用独立运行的 **NeroNet** 对接 OneBot v11。本仓库提供机器人和后台服务，QQ 客户端与 NeroNet 需要另外准备。已有部署请先看[备份与回滚](docs/operations.md#维护备份与回滚)和[生产发布说明](deploy/README.md)。

### 1. 准备环境

安装 Git、[uv](https://docs.astral.sh/uv/) 和带 Compose v2 的 Docker。部署账号需要能运行 `docker info`。用户服务模板默认使用 `~/myllm`。

```bash
git clone https://github.com/Guozv/Kurisu_qq_bot.git ~/myllm
cd ~/myllm
uv sync --frozen --python 3.12
install -m 600 .env.example .env
```

### 2. 编辑 `.env`

| 配置项 | 填什么 |
| --- | --- |
| `BOT_QQ`、`OWNER_QQ` | 分别填机器人账号和管理者账号，使用不同的 QQ 号 |
| `QQ_PROTOCOL_BACKEND` | 保持 `neronet` |
| `NAPCAT_HTTP_URL` | 填写机器人容器可访问的 NeroNet HTTP 地址。这里沿用旧变量名 |
| `ONEBOT_ACCESS_TOKEN` | 与 NeroNet 的 HTTP 和反向 WebSocket 鉴权令牌一致 |
| `ALLOWED_GROUPS` | 允许接入的群号，用英文逗号分隔。建议先留空，验证私聊后再添加 |
| `LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY` | 启用模型聊天时填写。接口地址通常以 `/v1` 结尾，密钥按服务商要求配置 |
| `LLM_SUMMARY_MODEL` | 可选。留空时摘要沿用主模型 |

其他选项见 [`.env.example`](.env.example)。已有网关请填写它使用的令牌。首次部署也可留空，由 `prepare` 生成后再同步到 NeroNet。先关闭不使用的插件，尤其是需要额外账号、公开域名或付费额度的功能。

### 3. 启动基础服务

```bash
.venv/bin/python -m scripts.manage prepare
docker compose config --quiet
docker compose up -d --build qqbot worker
docker compose ps
```

`qqbot` 负责收发消息，`worker` 调度提醒、折扣与备份。此命令不会安装或重启 NeroNet。

### 4. 连接 NeroNet 并验证

在 QQ 客户端完成登录。NeroNet 与机器人之间需要两条连接。

| 方向 | 配置 |
| --- | --- |
| 机器人 → NeroNet | `NAPCAT_HTTP_URL` 指向 NeroNet 的 OneBot HTTP 服务，请按实际主机和端口修改示例值 |
| NeroNet → 机器人 | 如果两个容器在同一 Compose 网络，反向 WebSocket 地址为 `ws://qqbot:8080/onebot/v11/ws` |

跨网络部署时，请先确保双方在受信任的内网可达。默认配置没有把机器人端口发布到宿主机。详见 [NeroNet 连接与排错](docs/operations.md#neronet-连接与排错)。

```bash
.venv/bin/python -m scripts.manage qq-status
```

确认返回 `ready: true` 后，用主人账号做以下检查。需要按群点选功能时，另行安装 [Kurisu 管理网页](docs/operations.md#网页管理与扫码恢复)。

| 验证步骤 | 预期结果 |
| --- | --- |
| 主人私聊发送 `#help` | 收到可用命令列表 |
| 主人私聊发送 `#status` | 看到服务与通知状态 |
| 主人私聊发送 `#group allow 群号`，再在该群 @机器人 | 配好模型后，机器人在该群回复 |

没有收到回复时，先检查扫码账号、主人账号和群授权，再查看 `docker compose logs --tail=80 qqbot`。分享日志前请去掉令牌、二维码和个人信息。

## 数据与权限

- **授权前先告知群成员。** 群上下文、画像学习和表情收集可能处理没有 @ 机器人的消息。按需关闭相关功能。群成员可用 `#memory reset me` 清理本群中与自己关联的记忆。
- **保护运行数据。** `.env`、`secrets/`、`data/` 包含配置、会话和备份，请勿提交或上传。启用外部模型时，相关文本、图片或邮件内容可能发送给所选服务商。
- **按需启用第三方服务。** 使用者需确认账号和内容授权、平台规则及费用。该项目由社区独立维护，与 QQ 和各内容平台无官方关联。

## 开发与许可

[运行测试](docs/operations.md#验证) · [注册插件](docs/chat.md#注册模块) · [报告安全问题](SECURITY.md)

项目原创代码以 [MIT](LICENSE) 授权。第三方代码、字体、地图数据和其他素材的授权范围见[第三方声明](THIRD_PARTY_NOTICES.md)。
