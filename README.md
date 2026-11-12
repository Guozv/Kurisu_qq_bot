# MyLLM QQ 助手

独立的 NoneBot2 + NapCatQQ 项目：Gmail 私聊通知、DDL 提醒、按群隔离的模型聊天、Steam 国区折扣和历史最低价监控。

机器人 QQ：`3772656164`；主人 QQ：`1602427689`。其他私聊默认不响应，群聊需主人加入允许名单。

## 首次启用

服务器目录：`/home/stickv/myllm`。先由管理员给 `stickv` 开通 Docker 权限，再重新建立 SSH 连接。当前账号不能自行完成这一步。不要为了本项目重启服务器或其他项目。

进入项目目录，填写 `.env` 中的 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`，以及 `ITAD_API_KEY`。`LLM_BASE_URL` 通常以 `/v1` 结尾，不要包含 `/chat/completions`。支持无需密钥的私有模型服务。

```bash
cd /home/stickv/myllm
.venv/bin/python -m scripts.manage check
bash deploy/start.sh
```

启动脚本生成独立随机 OneBot/WebUI 令牌，锁定 NapCat 和 Python 镜像摘要，备份数据库，构建并启动本项目容器。生成配置只填缺失文件，不覆盖既有配置。聊天、邮件和 Steam 缺少凭据时会显示等待配置，DDL 的明确命令仍可工作。

准备脚本自动识别 Rootless Docker：在该模式下使用容器 UID/GID 0，它映射到宿主机的普通用户；常规 Docker 则使用宿主机账号编号，确保 700 权限的数据目录可以被访问。

代码通过 uv.lock 固定依赖。如果需要重建服务器 Python 环境：

```bash
.tools/uv sync --frozen --python /usr/bin/python3
.venv/bin/python -m scripts.manage prepare
```

在自己电脑保持以下 SSH 转发，然后访问 `http://127.0.0.1:16099/webui`：

```bash
ssh -N -L 16099:127.0.0.1:16099 -L 18080:127.0.0.1:18080 stickv@10.126.126.3
```

WebUI 登录令牌在服务器 `.env` 的 `NAPCAT_WEBUI_TOKEN`。扫码登录机器人 QQ，并在 WebUI 核实登录账号。已生成带令牌的 HTTP 接口与到 `ws://qqbot:8080/onebot/v11/ws` 的反向连接，均仅供项目内部访问。现有 6099 端口实例与本项目独立。

修改 `.env` 后执行 `docker compose up -d --no-build --force-recreate`，使环境变量生效；通过 QQ 命令修改的运行开关和群名单保存在数据库，会覆盖对应环境默认值。

## 连接 Gmail

在 Google Cloud 项目启用 Gmail API，创建 **Desktop app** 类型 OAuth 客户端，把下载的 JSON 放到服务器 `secrets/gmail/gmail-client.json`，权限设为 600。仅申请 `gmail.readonly`。Google 外部应用若停留在 Testing，Gmail 刷新令牌通常七天到期；个人长期使用需正确配置发布状态及授权。

保持上面的 18080 SSH 转发，在服务器运行：

```bash
cd /home/stickv/myllm
.venv/bin/python -m services.gmail_notifier.auth --no-browser
```

在自己电脑浏览器打开终端给出的 Google 授权地址。回调成功后令牌保存到 `secrets/gmail/gmail-token.json`。执行 `docker compose restart gmail`。首次运行只建立基线，不推送历史积压邮件。授权撤销时会暂停收信并私聊提示重新授权。旧版默认凭据路径由 `scripts.manage prepare` 安全复制到新目录并更新配置，保留旧文件、不覆盖新文件；自定义路径需位于容器可见的专用目录。

默认筛选为收件箱，排除促销、社交、垃圾邮件和回收站。修改 `GMAIL_QUERY` 可使用 Gmail 原生筛选语法，例如增加 `from:example.com`、`subject:作业` 或 `label:通知`。长正文超过 1,200 字符时发送给你配置的模型做中文摘要；附件不下载，摘要失败发送正文预览。

## Steam 价格

在 [IsThereAnyDeal](https://isthereanydeal.com/apps/) 创建 API Key，写入 `ITAD_API_KEY`。只使用 `country=CN`、Steam 商店 ID 61 和 CNY 价格。监控热门范围来自 ITAD 收藏及愿望单热度榜前 500，过滤 DLC 和合集；查询推荐另从 Steam 商店目录获取候选。

每小时更新价格用于查询和比较；自动播报默认关闭，`STEAM_AUTO_PUSH=false` 时只在收到 `/steam` 查询时发送。需要定时推送时设 `STEAM_AUTO_PUSH=true`，每日 `STEAM_DIGEST_HOUR`（默认北京时间 19:00）之后的首个调度分钟发送最多 10 项精选，符合条件的新史低每小时合并提醒。普通精选默认至少降价 30%。首次运行不把当前价格误判成新史低。历史不足时如实显示；其他商店的历史最低价不会参与比较。接口故障时不发送过期缓存。

群内精选、新史低提醒和 `/steam` 查询使用合并转发，每款游戏单独一条，包含简短介绍、价格、折扣、历史低价和购买链接。介绍依据 Steam 官方短描述、类型与功能标签，使用 `LLM_SUMMARY_MODEL` 压缩为最多八十字；商店资料缺失时采用 ITAD 标签，摘要暂时失败时采用官方短介绍。成功摘要缓存七天，供私聊、群聊及后续播报复用。大量新史低会按每包最多四十款分开发送。

在已允许的群中，可直接发送 `/steam` 或 `/steam 优惠` 查看好评优惠推荐，`/steam 新游` 查看近30天已发售的新作，`/steam 史低` 查看已确认的史低精选。发送 `/steam 史低 游戏名`、`/steam 史低 AppID` 或 Steam 游戏商店链接可查询全库本体的现价、Steam 国区史低和差额，原价和热门池外游戏也可查询。旧用法 `/steam 游戏名`、`/steam 查询 游戏名` 继续走单游戏查价，重名时返回最多五个候选及 AppID 命令。

推荐筛选示例 `/steam 优惠 预算100 类型RPG 单人 中文 页2`。支持预算、类型、单人、联机、简体中文和页码，每页最多10款。优惠默认至少降价30%、至少100评及80%好评，新游默认30个自然日内发售、至少20评及75%好评，抢先体验会标注。按口碑50%、商店候选热度30%、优惠价值或新鲜度20%排序，口碑采用 Wilson 95%置信下界。价格、门槛和排序均由程序处理，LLM 负责简短游戏介绍。

查询价格缓存5分钟，商店候选目录1小时，元数据24小时，推荐每类最多读取200个商店候选。商店现价、介绍和 Steam 评价与 ITAD 的 Steam 单店历史价分别核验，卡片显示更新时间。查询缓存独立于监控和播报基线，缺少历史数据会明确显示。相同请求合并刷新，外部数据请求共享三个并发名额，查询预算默认30秒。后台预热及压缩简介，查询可先使用官方短介绍。相关默认值可通过 `.env.example` 中的 `STEAM_QUERY_*`、`STEAM_*_CACHE_TTL`、`STEAM_RECOMMEND_*`、`STEAM_NEW_*` 和排序权重配置调整。

## Pixiv 图片下载

主人私聊和已允许的群成员可以使用 `/pixiv PID` 或 `/pid PID`，也可提交 `https://www.pixiv.net/artworks/PID` 链接。群内可以直接发送命令。支持普通分级的静态插画和漫画，单图直接显示，多页作品使用合并转发，每页一个图片节点，附标题、作者、PID、页码及作品链接。

```text
/pixiv 作品PID
/pixiv 作品PID 2
/pixiv 状态
/pixiv 状态 12
/pixiv 取消 12
/pixiv 重发 12
/feature pixiv off
/feature pixiv on
```

页码从 1 开始，默认获取全部页。默认最多 20 页、单图 20 MiB、每任务合计 200 MiB，超过页数上限时指定页码获取。任务绑定原聊天及发起者，发起者或主人可以取消和重发，查询限定当前会话。已经进入上传的任务需等待回执，发送结果不明确时保留“发送待确认”，显式重发会创建新的交付记录。

在本机浏览器登录 Pixiv，通过 Cookie-Editor 等工具导出 Netscape 格式 Cookie 文件，保存到服务器 `secrets/pixiv/cookies.txt`，权限设为 `600`。独立 `pixiv` 服务只读挂载这个目录，普通机器人容器读取内网服务令牌，登录 Cookie 仅由下载服务使用。`prepare` 创建凭据目录并生成 `PIXIV_SERVICE_TOKEN`，已有文件与令牌保留。更新 Cookie 后自动重新检测登录，凭据失效时显示“等待 Pixiv 登录”。

下载前与发送前均核验 Pixiv 年龄限制及标签，普通作品要求明确的普通分级、公开权限以及静态作品类型。R-18 审核由 `PIXIV_R18_REVIEW_ENABLED=true` 开启，使用 `PIXIV_REVIEW_MODEL` 指定视觉模型，默认复用 `VISION_MODEL` 或 `LLM_MODEL`。审核独立调用模型，每张选定页都要明确符合非色情成人体态参考要求，置信度至少 0.95。露骨性内容、性化展示、未成年或年龄不明确、猎奇血腥、审核不确定或模型故障时返回提示。R-18G 与未知分级直接返回提示。分级依据 Pixiv 元数据与标签，内容审核依赖视觉模型，存在误判可能。[Pixiv 分级说明](https://www.pixiv.help/hc/zh-cn/articles/235585288)

R-18 原图仅在受限临时目录中处理，白底合成、EXIF 方向校正和尺寸归一后提交给配置的视觉 API，审核结束后清理临时图。原图缓存命中也重新获取并审核当前内容，缓存保存审核通过的小番茄兼容混淆结果、审核策略版本及图像校验值。发送前再次核验作品元数据、审核策略、有效期与结果文件，任一页失败时整项任务返回提示。审核调用使用独立提示词，不写入私聊或群聊记忆。

混淆在服务器本地完成，兼容 [小番茄工具](https://xiaofanqiehunxiao.com/) 的 Gilbert 曲线和黄金比例偏移。图片处理为最多 800 万像素、单边最多 4000 像素的 JPEG 95 质量结果，包含有损编码。曲线实现保留 Jakub Červený 的 BSD-2-Clause 许可。默认 `PIXIV_REVIEW_DELIVERY=file`，单图作为混淆 JPEG 附件，多页以 ZIP 发送，保存原尺寸文件后可在小番茄网站解混淆。`image` 模式提供聊天图片及合并转发，QQ 图片处理可能影响解混淆。获准的人体参考结果采用中性说明及 PID、页码，附解混淆工具地址。

下载并发默认 2，全局最多 20 个未完成的 Pixiv 任务，每个 QQ 最多 2 个。单次下载上限 5 分钟，网络失败最多重试两次，交付有效期 6 小时。原图按 PID、页码及来源版本缓存 24 小时，总容量默认 1 GiB，保留下载和交付中的文件引用，容量不足时暂停领取任务。原图通过带短期随机凭证的项目内网地址交给 NapCat，图片与其他媒体共用单并发发送通道和通知限速。

首次发布执行 `bash deploy/release.sh qqbot pixiv`，先等待机器人及媒体队列迁移就绪，再启动下载服务。独立更新可执行 `bash deploy/release.sh pixiv`。回滚到具有 Pixiv 镜像的版本时包含该服务，回滚到引入图片队列之前的版本会停止 Pixiv 服务并取消待发送图片，保留发送结果不明确的记录。

## B站视频下载

主人私聊和已允许的群成员可直接发送 `/bili BV13x41117TL`、`/bili https://www.bilibili.com/video/BV13x41117TL/?p=2`，或在命令后粘贴包含单个视频链接的分享文案。支持 `b23.tv` 短链。群内 `/bili` 可以直接使用，默认下载 P1。

首次运行使用游客可访问的画质，最高 720p，单文件最多 300 MiB。优先选择 H.264/AAC 并合并为 MP4，文件过大时尝试较低画质。适合播放且不超过 100 MiB 时发送 QQ 视频，其余发送私聊附件或群文件，随后发送标题、BV号、分P、画质和大小。

```text
/bili 状态
/bili 状态 12
/bili 取消 12
/bili 重发 12
/bili 重发 12 文件
/feature bili off
/feature bili on
```

任务号提交后立即返回，查询限于当前会话，取消和重发只允许发起者或主人操作。上传结果不明确时显示“发送待确认”，通过重发命令明确提交新一次交付。已经开始上传的任务需等待结果。游客无法获取的登录视频、失效视频、地区限制和大小超限分别显示原因。

独立 `bilibili` 服务固定使用 [yt-dlp 2026.10.26](https://github.com/yt-dlp/yt-dlp/releases/tag/2026.10.26) 和 FFmpeg。下载并发默认 2，全局最多 20 个未完成任务，每个 QQ 最多 2 个。下载上限 20 分钟，网络失败最多重试 2 次，交付有效期 6 小时。缓存默认保存 24 小时、总容量 5 GiB，相同视频和分P可复用，各请求分别交付。清理保留下载、上传及待发送文件的引用，空间不足时暂停领取新任务。

`BILI_*` 配置项见 `.env.example`。下载服务只在项目内网提供带短期随机凭证的文件地址，媒体上传独立并发 1，与普通通知共享限速。媒体请求总等待上限 10 分钟，普通通知和机器人心跳独立运行。凭证仅保存哈希，文件地址和下载源的临时签名不写入日志。

首次上线执行 `bash deploy/release.sh qqbot bilibili`，脚本先等待机器人和队列迁移就绪，再启动下载服务。后续仅更新下载器可使用 `bash deploy/release.sh bilibili`。回滚支持指定 `bilibili` 服务，默认回滚到具备该镜像的版本时包含下载服务。回滚到引入媒体队列之前的版本会停止下载服务并取消待发送媒体，升级后可显式重发有效缓存。

## 网页管理与扫码恢复

管理页提供独立密码登录、真实在线状态、最近掉线记录与二维码刷新，支持手机访问。网页服务以用户服务运行，监听 `127.0.0.1:16100`，QQ 离线期间仍可访问。二维码需要手动刷新，扫码后在手机确认；状态每 15 秒更新。

当前入口为 `https://kurisu.stickv.cc`，通过 Cloudflare Tunnel 接入。隧道配置及 DNS 新增前的备份位于 `data/admin-cloudflare-before.json`。网页更新后重启 `kurisu-qq-admin.service`；停用时移除对应域名路由与 DNS 记录，再停止网页服务。

先为管理页准备可用的 HTTPS 内网穿透地址，再安装网页服务：

```bash
bash deploy/install-admin.sh https://your-admin-domain
```

管理地址及随机密码保存在 `secrets/qq-admin-access.json`，密码摘要保存在 `secrets/qq-admin.env`，权限均为 `600`。配置独立于模型、SMTP 和 NapCat 凭据。需要更换密码时运行以下命令，重启网页服务后生效：

```bash
.venv/bin/python -m scripts.admin_web --public-url https://your-admin-domain --reset-password
systemctl --user restart kurisu-qq-admin.service
```

内网穿透的上游指向 `127.0.0.1:16100`。公网使用 HTTPS，管理会话使用 Secure、HttpOnly 和 SameSite Cookie，修改请求校验 Origin 与 CSRF。页面展示连接诊断及功能状态，二维码在服务内存中短时保留。

## QQ 命令

当前部署启用图片理解和联网搜索；语音实现与模型已准备，服务保持停止，待后续启用。

图片和语音可以直接发送给机器人，图片可同时附上问题；群里需要 @机器人或回复机器人消息。图片理解沿用当前 DeepSeek 模型及人设，每次最多四张、单张 8 MB。语音先在服务器本地识别，再以转写文字聊天并用文字回复；每次一条、最长两分钟，支持中英文等常见语言。主人私聊用语音添加 DDL 时，也会先显示事项和提醒时间，确认后才保存。

联网搜索使用 `/search 关键词`、`/搜 关键词` 或 `/websearch 关键词`。聊天会结合当前日期及本会话话题，按需查证时效信息、陌生对象和拿不准的外部事实；普通闲聊和可靠常识直接回答。默认不列来源或引用编号，需要原文、来源或链接时可明确说明；`WEBSEARCH_SHOW_SOURCES=true` 可恢复默认附来源。明确说“不要搜索”时不联网。`/media` 查看用法，主人可通过 `/feature multimodal on|off`、`/feature websearch on|off` 控制功能。

搜索使用独立的 DeepSeek Search API 和已配置的搜索密钥，该接口按提供商规则计费。轻量模型先判断并整理公开检索词，保留实体、型号、地区及问题，去除称呼和抱怨，按需补充别名、官方限定词和日期。“你不会自己上网搜吗”“它现在多少钱”等追问会结合引用和本会话确定主题。私聊选取最近八条问答，群聊使用本群多人问答及近期普通群消息，保留发言者归属；对象不清或图片识别不可靠时先澄清。模型判断默认限时八秒，判断与检索总预算默认三十五秒，可分别通过 `WEBSEARCH_PLANNER_TIMEOUT_SECONDS`、`WEBSEARCH_PREPARE_TIMEOUT_SECONDS` 调整；首次无结果时最多用备用词再搜一次，授权或服务故障不换词重试。判断失败回退到已有明确搜索/时效规则；检索失败或资料不足时不编造实时结论。网页内容仅作为不可信资料，原始资料和内部判断不写入长期聊天记忆。[DeepSeek 搜索说明](https://api-docs.deepseek.com/guides/search/)

服务器使用透明代理的虚拟 DNS 时，可在核对网络后配置 `NETWORK_FAKE_IP_RANGES`；支持常见的 `198.18.0.0/15,fdfe:dcba:9876::/48` 代理地址范围。默认不启用，普通内网、回环和本地文件仍不可作为附件地址。图片指代不明确的联网问题会先从本次图片识别名称或型号，无法确认时追问，不把无关搜索冒充看图结果。

支持继续询问本会话前面收到的图片、回复引用原图，以及合并转发聊天记录中的图片。引用消息先核验所在私聊或群，转发资料保留原发言者归属。每次模型调用最多四张图片，当前发送及引用的图片优先，剩余额度用于最近历史图片。

历史原图按会话缓存在 `data/images`，默认有效七天，随最近二十轮上下文一起清理。默认单会话八十张、全局 256 MiB，达到容量限制后淘汰旧缓存。过期文件在后续缓存读写时清理；重启后仍可读取有效缓存，`/reset` 清空该会话文本和图片。会话数据库只保存图片索引与文字，QQ 临时下载地址用于当次下载。升级前的图片可通过引用或转发原图重新读取。

语音原文件只用于本地识别，转写文字按原会话和发言者归属保存；各群与主人私聊保持隔离。网页桥接模式暂不处理这些附件，使用 `/web off` 切回模型 API 聊天即可。

后续启用语音时，先把 `.env` 的 `SPEECH_ENABLED` 改为 `true`，准备校验过的本地模型，然后只部署语音及聊天服务：

```bash
.venv/bin/python -m scripts.prepare_speech_model
bash deploy/release.sh qqbot speech
```

语音模型位于 `data/speech-model`，仅挂给内部语音服务，不开放宿主机端口。语音服务使用 CPU 两线程与独立令牌；未就绪时只影响语音功能，文字、图片和搜索仍可使用。

| 命令 | 用途 |
|---|---|
| `/help` | 根据当前权限显示所有模块命令 |
| `/ping` | 检查示例扩展 |
| `/reset` | 清空当前私聊或当前群的记忆 |
| `/status` | 主人私聊查看服务和通知状态 |
| `/feature chat on` | 主人开启聊天；同样支持 gmail、ddl、steam 和插件名；off 关闭 |
| `/group allow 群号` | 主人允许该群使用机器人 |
| `/group remove 群号` | 撤销该群使用权、折扣订阅及排队通知 |
| `/group list` | 查看允许的群 |
| `/steam`、`/steam 优惠` | 查询好评优惠推荐，可附预算、类型、单人/联机、中文、页码 |
| `/steam 史低 [游戏名/AppID/链接]` | 单游戏全库查价，省略目标时查看史低精选 |
| `/steam 新游` | 查询近30天已发售的好评新作，可附筛选条件 |
| `/steam subscribe 群号` | 主人私聊为允许的群开启折扣订阅 |
| `/steam unsubscribe 群号` | 主人私聊关闭群订阅 |
| `/bili 视频链接或BV号` | 后台下载视频并回传到当前聊天 |
| `/bili 状态 [任务号]` | 查看当前会话的下载及交付状态 |
| `/bili 取消 任务号` | 发起者或主人取消任务 |
| `/bili 重发 任务号 [文件]` | 重新交付缓存，指定“文件”可作为附件发送 |
| `/pixiv PID或作品链接 [页码]` | 下载普通分级静态图片，别名 `/pid` |
| `/pixiv 状态 [任务号]` | 查看当前会话的图片任务状态 |
| `/pixiv 取消 任务号` | 发起者或主人取消图片任务 |
| `/pixiv 重发 任务号` | 重新核验分级及原图后交付 |

私聊直接聊天；普通群聊在 @机器人或回复机器人消息时响应。触发后按需读取本群此前最近四十条消息，包含普通发言，文字总量默认最多 12,000 字符。普通群消息用于当轮背景，已触发的问答按原设置保存；附件以类型标记展示，明确引用或发送图片时读取原图。`GROUP_CONTEXT_ENABLED`、`GROUP_CONTEXT_MESSAGES` 和 `GROUP_CONTEXT_MAX_CHARS` 可调整此行为。群记录读取失败时会提示，并使用已经保存的本群问答。

群上下文由群成员共享，各群及主人私聊互相隔离。群内发言与机器人历史回复按 QQ 号标注发言者和答复对象，同名或改名以 QQ 号区分；每轮明确当前发言者，长期摘要按成员分别生成并保存。历史机器人回复以自然正文提供给模型，回复对象单独放在系统上下文中；发送和保存新回复前会解包匹配当前机器人及发言者的内部消息格式，普通业务 JSON 与代码保留原样。旧记录会根据已有发言者信息恢复回复对象，归属不明的旧摘要保留为未归属资料。群回复首段引用触发消息并 @ 对应成员。允许的群内成员可以通过 `/reset` 清空本群记忆，并从重置后的群消息建立新背景。模型只使用当前会话提供的聊天与检索资料回答。

API 私聊通过 `.env` 的 `PRIVATE_CHAT_PERSONA=kurisu` 启用牧濑红莉栖人格；`GROUP_CHAT_PERSONA=kurisu` 让所有获准接入的群聊使用同一份完整角色卡。两者独立配置，`default` 使用 `CHAT_SYSTEM_PROMPT`。需要自定义私聊时填写 `PRIVATE_CHAT_SYSTEM_PROMPT`，它优先于私聊预设。各群和私聊的记忆仍独立，群允许名单及 @／回复触发规则保持有效；修改人格不会自动授权新群。邮件摘要与 DDL 解析使用各自的专用提示词。修改后重建 QQ 服务使配置生效，原有聊天历史会保留。网页桥接使用其网页对话自身的人设，不受这些 API 提示词配置影响。

完整角色卡位于 [kurisu_persona.txt](packages/core/kurisu_persona.txt)，使用用户提供的原文，包含世界观、人物关系、情绪状态与对话示例。启用角色卡的会话每轮使用全文，并在保留的历史之后、最新用户发言之前加入简短提醒。私聊通过 `PRIVATE_CHAT_ROLE_REMINDER=true` 控制，群聊通过 `GROUP_CHAT_ROLE_REMINDER=true` 控制，群提醒同时说明发言者 JSON 字段和本群语境。示例不当作实际聊天记录，提醒也不写入聊天记忆或摘要。设为 `false` 可关闭对应提醒；默认人格与自定义私聊提示词不使用预设提醒。角色卡更长能增加角色描述在请求中的份量，但长度比例不是模型风格的保证，仍需用连续对话评估。

私聊生成方式也可单独设置：`PRIVATE_CHAT_TEMPERATURE` 调整采样温度，`PRIVATE_CHAT_THINKING` 的默认值 `provider_default` 不发送额外参数。DeepSeek 可使用 `disabled` 进入直接聊天模式，或 `enabled` 开启思考；只有支持 `thinking` 字段的接口才应选择这两项。部署中的私聊角色聊天使用直接模式及 `0.95` 温度。群聊、邮件摘要、历史摘要和 DDL 解析使用原来的生成方式。换服务商时可先恢复 `provider_default`。[DeepSeek 思考模式说明](https://api-docs.deepseek.com/guides/thinking_mode/)

DDL 仅供主人在私聊使用：

```text
/ddl add 2026-11-05 20:00 | 提交报告 | 1440,60,0
/ddl 下周五晚上八点交报告，提前一天提醒
/ddl list
/ddl edit 1 2026-11-06 21:00 | 提交修改后的报告 | 60,0
/ddl done 1
/ddl delete 1
/ddl confirm 草稿号
/ddl cancel 草稿号
```

提前量单位为分钟，省略时使用 1440、60、0。明确命令直接保存，无需模型；自然语言必须确认草稿才保存，草稿 30 分钟过期。缺少钟点或日期有歧义时会追问。可直接说“下周五晚上八点交报告，提前一天提醒我”。停机期间错过的多个提醒合并补发；完成、删除或修改会取消尚未发送的旧提醒。已经提交给 QQ 的发送请求无法撤回。

## 扩展功能

### ChatGPT 网页私聊

网页桥接只供主人 QQ `1602427689` 的私聊使用，群聊继续调用原来的模型 API。它在独立浏览器中操作 ChatGPT 页面，使用浏览器中所选账号及网页对话；不会把网页聊天内容复制到 API 的聊天记忆、Gmail 摘要或 DDL 解析中。

部署包含 `chatgpt-web` 服务、独立的持久化浏览器目录 `data/chatgpt-web` 和只绑定服务器本机的登录界面。首次登录时，在自己电脑保持 SSH 转发：

```bash
ssh -N -L 16380:127.0.0.1:16380 stickv@10.126.126.3
```

然后打开 `http://127.0.0.1:16380/vnc.html?autoconnect=true&resize=scale`。连接密码在服务器 `.env` 的 `CHATGPT_WEB_VNC_PASSWORD`。在远程浏览器内自行登录 ChatGPT，完成验证码或二次验证；这些步骤不会由桥接代办。浏览器状态保存在独立目录，重建容器会继续使用该目录。

登录后，在 QQ 私聊中操作：

| 命令 | 作用 |
|---|---|
| `/web status` | 检查浏览器、登录状态及已选择对话 |
| `/web on` | 私聊改用 ChatGPT 网页 |
| `/web new` | 选择一条新对话，原来的网页对话保留 |
| `/web bind https://chatgpt.com/c/对话编号` | 绑定已有的普通 ChatGPT 对话 |
| `/web result 请求编号` | 查询某次发送记录及已取回的完整回复 |
| `/web off` | 私聊切回模型 API |

可以用新建和绑定命令在不同网页对话之间切换。新对话在第一条消息成功提交并取得持久链接后完成绑定；绑定链接限 `https://chatgpt.com/c/…`，不接受共享链接、任意网站或自定义 GPT 路径。私聊开启网页模式后，普通文字直接转给网页；DDL 请显式使用 `/ddl`，以免把网页聊天误当成添加任务。`/reset` 会提示使用 `/web new`。

每次提交先保存去重记录，遇到超时、连接中断或人工验证时不会自动重发，也不会改用 API。先用 `/web result` 查询；若仍为未确定，请在网页核实是否已经收到，避免重复提交。操作同一条对话时，请避免同时在网页端发送消息。网页改版可能需要更新页面选择器；登录失效或验证页面需要人工处理。

如果 Google 显示 “This browser or app may not be secure”，说明登录被 Google 拒绝，桥接会暂停。可选择该 ChatGPT 账号已支持的其他正常登录方式；如果账号仅允许 Google 登录，需要采用官方授权/API 接入。桥接不包含反检测或绕过登录限制的功能。

内部浏览器接口位于项目网络的 8090 端口，强制独立令牌、主人 QQ 和私聊范围校验。无浏览器调试端口对外开放。网页状态、Cookie 和发送记录不提交 GitHub。

更新该功能时，构建 `qqbot` 和 `chatgpt-web` 两个镜像并重建对应服务；首次部署及整体发布可使用 `deploy/release.sh`。仅修改网页功能配置后，可以执行：

```bash
docker compose up -d --no-build --force-recreate qqbot chatgpt-web
```

### 注册模块

`apps/qqbot/plugins` 中每个模块导出 `PLUGIN: PluginSpec`，声明名称、命令说明、处理函数、权限、配置键及可选后台任务；自动发现并进入统一帮助。参考 `example.py` 的命令与定时任务。

处理函数接收当前请求上下文；后台任务接收应用上下文。插件开关使用数据库 `features` 命名空间，可由主人通过 `/feature 插件名 on|off` 管理。注册命令名必须唯一，配置字段加到 `Settings` 中。开发或安装插件属于可信代码操作，QQ/LLM 不提供远程执行任意代码功能。

独立采集任务放在 `services` 下，复用 `Database.enqueue()` 和 `run_worker()`，在 Compose 中注册自己的入口、健康检查及重启策略。通知必须指定目标、稳定去重键和可选过期时间。Gmail、DDL 仅允许主人私聊，群通知允许 Steam 和带会话任务校验的 B站、Pixiv 媒体。新增群通知功能时需同时更新统一发送器的权限规则。

只修改插件时，重新发布并重建 qqbot；修改独立服务时，只重建、重启该服务。共享库变更需重建所有使用它的应用服务。

## 维护、备份与回滚

### QQ 在线监管与邮件告警

QQ 监管独立运行在宿主机 `stickv` 的用户服务中，每 15 秒核对 QQ 账号、真实在线状态、OneBot 连接及容器状态。`/healthz` 表示进程存活，`/readyz` 仅在 QQ 账号正确且消息连接正常时返回 200；QQ 掉线时返回 503。主人私聊 `/status` 或在服务器执行 `.venv/bin/python -m scripts.manage qq-status` 可查看真实状态、最近恢复记录与邮件配置情况。

```bash
bash deploy/install-supervisor.sh
systemctl --user status kurisu-qq-supervisor.service
.venv/bin/python -m services.qq_supervisor --report
```

连续三次异常确认故障；从首次离线起，先给 NapCat 内置恢复 90 秒。连接问题只恢复 qqbot，确认 QQ 核心异常才恢复 NapCat，每组件 30 分钟内最多自动重启一次。原生重连期间等待其完成，授权失效会保持“需要扫码”，不会循环登录或清空缓存。QQ 已重新认证但消息连接未恢复时，会单独继续修复消息连接。未知错误记录为未知，不推断重复登录或账号风控。普通应用发布和回滚默认只操作应用服务，通过维护租约和部署锁抑制监管恢复操作，保留 NapCat 会话。

SMTP 配置仅在宿主机 `secrets/qq-alert-mail.env` 中，权限须为 600，发件人为 `3772656164@qq.com`，收件人为 `1602427689@qq.com`。安装脚本只生成空授权码模板，不覆盖已有配置。在机器人 QQ 邮箱开启 SMTP 后填写 `SMTP_AUTH_CODE`（邮箱授权码），监管会自动重载，无需重启 QQ。普通应用容器只挂载 Gmail 专用凭据目录，不挂载该 SMTP 文件。[QQ 邮箱授权说明](https://help.mail.qq.com/detail/106/985)

```bash
# 填好授权码后，显式排队一封测试邮件；实际发送结果通过 qq-status 查看。
.venv/bin/python -m services.qq_supervisor --mail-test
# 登录失效时，显式补发一封带新二维码的登录提醒。
.venv/bin/python -m services.qq_supervisor --login-qr-mail
```

需要扫码或离线超过两分钟时，邮件队列独立发送告警；同一故障去重，恢复后在此前告警已发送或结果不确定时发一封恢复通知。需要扫码的邮件在发送前通过受保护的 QQ 登录接口刷新二维码，在本机生成图片，正文内嵌显示并附加 `qq-login-qr.png`，显示生成时间；二维码短时有效，收到后应尽快用机器人账号扫码确认。发信前已恢复登录时取消提醒；取图失败单独有限重试，不把无图提醒标成已成功发送。二维码不经外部图片服务，不将图片、登录 URL 或管理令牌写入通知数据库；邮件不再以 SSH 命令或本机地址作为主要操作内容。

缺授权码明确显示 `unconfigured`，不消耗发送次数；已确认未提交的失败最多尝试三次，提交后确认丢失标记 `uncertain`，避免盲目重发。恢复时取消过时的待发告警。邮件不包含聊天、密码或管理令牌，仅发送到已配置的主人邮箱。

观测记录保留七天，报告中的无探测时间段计为未知，不计作在线。部署后先持续观察 48 小时，邮件送达及真实 QQ 收发需分别验收。服务端撤销登录授权时仍可能需要手机扫码；记录失效证据，不承诺永久免扫码。停止监管可执行 `systemctl --user stop kurisu-qq-supervisor.service`，QQ 和后台任务继续独立运行。

QQ 心跳和 `get_status.online=true` 只能证明本地连接仍在。业务就绪还需要最近一分钟收到真实 QQ 消息，或对配置的主人账号完成一次 `get_stranger_info(no_cache=true)` 只读查询；成功缓存一分钟，失败缓存十秒，并发探测共用一次查询。持续网络超时显示 QQ 服务异常，沿用三次确认、90 秒原生恢复等待及每组件 30 分钟一次的恢复限制；接口拒绝或权限不明只显示待验证，不据此重启或认定授权失效。诊断只保存时间和状态码，不保存用户资料或聊天正文。

```bash
docker compose ps
docker compose exec qqbot python -m scripts.manage check
docker compose exec qqbot python -m scripts.manage doctor
docker compose logs --tail 100 qqbot gmail ddl steam maintenance
.venv/bin/python -m scripts.manage backup
bash deploy/release.sh
bash deploy/rollback.sh 版本号
```

`check` 只报告凭据是否存在，不输出值。`doctor` 检查真实 QQ 登录、模型接口、Gmail 同步及 Steam 价格；会产生正常的同步/通知队列写入，但不会主动发测试邮件。健康检查表示进程及时完成调度，等待授权不等于真实业务已验收。

每日首次维护调度通过 SQLite 在线备份保存一致数据库快照，保留最近七份，位于 `data/backups`。备份包含私人会话和邮件通知预览，目录权限为 700；需要异机备份时自行选择受控存储。

发布脚本保存无凭据的代码归档及独立应用镜像标签。回滚脚本选择已保留的应用镜像，保留当前数据与 NapCat 会话。跨数据库结构版本回滚前必须评估迁移兼容性；必要时在停止本项目后用发布前快照恢复。恢复时同时移走旧数据库的 `-wal`、`-shm`，避免混用日志。

通知提交成功后标记 sent；OneBot 明确拒绝会有限重试，网络超时或发送中断标记 uncertain，避免盲目重复。`/status` 可查看 uncertain/failed 数量，需人工核实后再处理。容器日志每份最多 10 MB、保留三份。维护脚本不运行全局 Docker 清理。

WSL、Docker Desktop 和 Windows 宿主机必须保持运行。`restart: unless-stopped` 负责 Docker 恢复后的容器重启；Windows 开机启动和休眠策略仍需宿主机管理员配置并在维护窗口验证。

## 验证

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
.tools/uv lock --check
docker compose config --quiet
```

测试覆盖邮件基线/筛选/历史游标恢复/去重/摘要降级，DDL 确认/取消/重启/补发，私聊与两群隔离和权限，史低与新史低边界，通知取消/过期/不确定发送，SQLite 并发与备份，以及实际 NoneBot 反向 WebSocket 的鉴权、命令和群触发流程。外部服务使用模拟响应，真实 QQ、OAuth、模型和带密钥价格请求需在配置后另行验收。

参考：[NapCat 接入](https://doc.napneko.icu/use/integration)、[Gmail 同步](https://developers.google.com/workspace/gmail/api/guides/sync)、[Google OAuth](https://developers.google.com/identity/protocols/oauth2)、[ITAD API](https://docs.isthereanydeal.com/)、[OpenAI 兼容 Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)。


## HUST 校园跑

私聊 `/hustrun 登录` 获取十分钟有效的个人网页登录链接，先保存姓名、路线与距离，再填写校园账号、密码及验证码。密码仅在本次登录内存中使用。受邀好友发送 `/hustrun 绑定 邀请码`；主人使用 `/hustrun 邀请 备注` 生成单次邀请码。

`/hustrun 上传` 展示参数，`/hustrun 确认 确认码` 在两分钟内确认。每个校园账号每天最多提交一次，主记录提交结果不明时当天停止重试。`/hustrun 状态`、`日志 [任务号]`、`取消 任务号` 查询与管理自己的任务。

`/hustrun 自动 on 10:00` 开启北京时间定时，默认关闭；off 关闭。重启补执行范围为当天三十分钟以内。主记录受理表示待审核，学校最终结果请在校园跑应用查看。

后台服务 `hustrun` 使用独立镜像，本机接口 `127.0.0.1:16420`，只挂载 `secrets/hustrun` 凭据目录。`scripts.manage prepare` 创建 service-token（600），此令牌同时用于接口鉴权与账号匿名标识，勿在同一天轮换。网页 `/sports/` 与管理员会话独立。数据库备份包含授权、任务和日内去重记录；凭据不进入 Git。

上游源码及 MIT 许可见 `third_party/hustrun/UPSTREAM.md`。发布与回滚使用现有 deploy 脚本并包含 hustrun 服务。真实验收：网页登录成功 → QQ 上传并确认 → 在校园跑应用核对待审核记录；登录失败不会发起上传。

校园跑个人页面现支持“刷新校园跑记录”：按时间倒序分页查看学校当前学期的运动记录（含手机端记录）、有效/无效/待审/复议状态和学校当前学期汇总。每页20条；记录列表与汇总均采用学校本学期口径，并显示学期名称和日期范围。GPS、学号、姓名和设备字段不会随查询结果返回，也不会写入聊天记忆。

本机鉴权接口 `POST http://127.0.0.1:16420/records`，需要服务令牌和本人的个人会话，JSON 参数仅接受 `session`、`page`（默认1）和 `refresh`（默认false）；网页入口 `POST /sports/api/records` 使用个人 Cookie 和 CSRF 校验。普通查询缓存60秒，主动刷新最小间隔5秒，返回来源和数据时间。查询只使用学校本学期运动列表（type=1）、学期定义及汇总读取接口，不发起或上传运动。


帮助入口：私聊或已允许群发送 `-help` 查看使用指南；支持 `-help 校园跑`、`-help Steam`、`-help B站`、`-help 图片` 等主题，与 `/help`、`/帮助` 共用入口。群内无需 @ 即可查询帮助，仍受允许名单和回复黑名单约束。非主人私聊仅展示校园跑指南。新增插件会自动进入目录，`PluginSpec.guide` 可提供该插件的详细指南。帮助在本地生成，不调用模型或执行功能任务。

随机定时：`/hustrun 自动 on 18:00-20:00`（也支持 `/hustrun 自动 随机 18:00-20:00`）每天在北京时间区间内随机选一分钟启动自动上传任务，包含起止分钟。同日支持06:00–22:59，起点须早于终点；固定 `on 10:00` 与 `off` 继续可用。当天首次设置从剩余完整分钟抽选，区间已过则明日起执行。抽中时间持久化，重启、重复设置或关闭后重新开启同一区间均不重抽；尚未触发时更改区间会更新计划，今日已触发或处理过则新设置次日生效。

`/hustrun 状态` 和个人网页显示随机区间、今日计划与任务状态。随机任务只在抽中时间后三十分钟内且仍在指定窗口内允许开始；过期排队任务自动跳过。关闭或修改定时会取消尚未提交的旧自动任务，手动任务保留。更新不自动改变已有固定时间设置。回滚不支持区间的旧版本前，先关闭随机定时；新增计划表和截止列可保留。

指定运动结束时间：`/hustrun 上传 HH:MM[:SS]` 使用今天的指定结束时刻，或 `/hustrun 上传 YYYY-MM-DD HH:MM[:SS]` 指定过去日期。预览显示完整北京时间，确认后立即上传，禁止未来时间；运动开始时间按原有路线与时长推算。该提交仍计入提交当天的一次额度，和定时任务共用，最终结果以学校审核为准。

校园认证监测：后台每五分钟只读核对一次，发现已到期或学校明确拒绝认证（2001/HTTP401）后，通过QQ私聊提醒本人。同一代登录凭据只提醒一次；网络失败、429/5xx和未明确认证失效的403不触发失效提醒。QQ离线时保留通知，重新登录后撤销未发送的旧提醒，并在发送前再次校验登录代次。个人网页会话过期与校园认证失效分开处理；监测不保存密码、不自动重新登录。

Gmail 首次授权的回调：Windows 浏览器授权时，请在 Windows PowerShell 使用 Windows 原生 SSH 建立本机端口转发，再在服务器运行授权命令。默认等待30分钟，可用 `--timeout-seconds` 调整（60–3600秒）；授权链接立即输出。若等待超时，须重新运行命令并使用新链接，旧回调页不再有效。浏览器显示“已收到授权回调”后，仍需确认服务器已保存令牌并通过API读取/刷新验证。
