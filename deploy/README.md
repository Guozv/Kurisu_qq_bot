# 生产发布清单与按需服务

已有生产清单时，`deploy/start.sh` 只启动常驻服务。B 站常驻。网页桥与语音分别用 `bash deploy/release.sh chatgpt-web` 和 `bash deploy/release.sh speech` 显式启动；停止只需针对相应容器。保留浏览器资料、模型和配置。退役的 NapCat 不在生产入口允许的启动目标内。Compose 的两个可选 profile 名分别为 webchat 和 speech。

先构建新镜像并保留原版本，再用 `bash deploy/release.sh --stage <新版本> --image qqbot=<本地镜像>` 生成候选。发布清单为 `deploy/production/<版本>/images.yaml`，与同目录的基础 compose.yaml 成对使用，生产入口自动设置项目根路径。更新凭据时，提供权限受限的服务级 env 文件并追加 `--env 服务=secrets/文件`。每份清单引用固定镜像及独立保存的环境文件，后续修改根 .env 不会替换已捕获的服务环境。私有 env 和 deploy/production/pointers.json 只保存在部署主机。

用 `bash deploy/release.sh --check <新版本>` 核对全部角色及本地镜像，用 `bash deploy/release.sh --activate <新版本>` 切换变更角色。当前和前一版写在原子替换的 pointers.json 内。`bash deploy/rollback.sh --check` 验证上一版并列出受影响角色，`bash deploy/rollback.sh` 才切回，也可指定已保存的清单名。回滚保留 SQLite 业务进度。仅在首次迁移时用 --stage 捕获现役角色，再用 --adopt 登记经过运行态对照的当前和前一版。保留清单、健康探针文件、本地镜像及私有环境备份。

FlareSolverr 默认使用一次性浏览器，qqbot 与 MCP 通过共享文件锁限制并发，相同进程的相同请求共享结果。需要短期复用时，在两个角色的环境中将 FLARESOLVERR_IDLE_SECONDS 设置为 1–600 的秒数并发布。健康检查在空闲期结束后回收托管会话，检查周期 15 秒。
