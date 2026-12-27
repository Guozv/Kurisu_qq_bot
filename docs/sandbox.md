# 私人文件计算沙箱

只有主人私聊中明确提出 Python 计算、统计分析、表格生成或绘图要求时才提供该工具。模型可生成程序。文件输入限本轮指定的文件，计算结果请核对后使用。

## 部署

宿主使用同一普通用户运行 rootless Docker 和用户服务，需要 cgroup v2 的 CPU、内存及进程数限制可用。机器人只访问共享数据目录里的 Unix 套接字。不能给机器人容器挂载 Docker 套接字或提供宿主命令执行权限。

在仓库根目录构建专用镜像。镜像只包括 Python、计算依赖、字体和入口程序。部署前建议固定受信任的 Python 基础镜像摘要，可用构建参数 `PYTHON_IMAGE` 指定。

```bash
docker build -f deploy/sandbox/Dockerfile -t kurisu-python:4.2 .
install -Dm 600 scripts/sandbox_host.py "$HOME/.local/share/kurisu/sandbox_host.py"
python3 -IB "$HOME/.local/share/kurisu/sandbox_host.py" --image kurisu-python:4.2 --self-test
install -Dm 600 deploy/sandbox/kurisu-sandbox.service "$HOME/.config/systemd/user/kurisu-sandbox.service"
```

离线构建时把 requirements.txt 对应的 Python 3.12 wheel 及间接依赖放入 `deploy/sandbox/wheels/`，为构建命令添加 `--build-arg OFFLINE=1 --network none`。自检会在受限容器里读一份合成 CSV，验证 cgroup、只读输入和断网设置，并生成 PNG 及 XLSX。

编辑用户服务，将 `--directory` 参数指向主机中映射给机器人数据目录的 `agent-sandbox` 子目录。把服务脚本放在应用挂载目录之外。数据目录必须使用本地文件系统，服务需以同一宿主 UID 连接，目录权限为 0700，套接字为 0600。默认采用 rootless 容器内 UID 0 对应宿主普通用户的映射。若使用其他映射，请保持 UID 一致，不要开放到公网。

```bash
systemctl --user daemon-reload
systemctl --user enable --now kurisu-sandbox.service
systemctl --user status kurisu-sandbox.service
```

每次替换镜像后先自检，再重启用户服务以载入新镜像 ID。回滚可在管理页关闭计算工具并停止此服务。服务不可用时不会在机器人、管理服务或宿主直接执行模型代码。

## 运行边界

每次计算独立创建无特权容器。输入副本在宿主私有临时目录，最多五个文件，共 20 MiB。脚本通过标准输入发送。容器使用 UID 65534、只读根文件系统和输入目录，网络关闭，CPU 上限 2 核、内存 2 GiB、最多 64 个进程，临时目录 128 MiB，计算时限 60 秒。只回传有界文本及最多五个、合计 10 MiB 的 PNG、JPEG、CSV、XLSX、TXT 或 JSON 文件。结果作为附件下载，默认保留 24 小时。断网容器仍共享宿主内核，需及时更新运行环境。
