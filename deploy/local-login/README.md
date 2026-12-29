# Kurisu 本机登录助手

用于管理员自己的 Windows 与 WSL 电脑。网页端在「账号连接」发起请求，浏览器唤起用户级程序，程序再经指定的 WSL 发行版和 SSH 登录服务器。只有授权期间需要本机在线。

## 安装

服务器应按本仓库的部署方式运行用户服务 `kurisu-qq-admin.service`，应用位于 `~/myllm`，管理端的工作目录包含本版 `scripts/account_link.py`。ChatGPT 使用机器人容器内原有的授权与网络路径。服务器需有可用的 Gmail Desktop OAuth 客户端配置，安装项目依赖，并允许当前运维账号通过 SSH 转发本机回环端口。

先在 WSL 中验证你的 SSH 身份和服务器主机密钥，然后在项目根目录执行一次（替换示例目的地）。

```bash
python3 deploy/local-login/install.py user@server.example
```

安装程序使用系统 .NET Framework 编译器，只在当前 Windows 用户下注册 `kurisu-auth` 协议。程序安装在 `%LOCALAPPDATA%\KurisuLogin`，客户端脚本和目的地保存在 WSL 的 `~/.local/share/kurisu-auth`。助手使用现有 SSH 配置和身份，要求免交互登录，禁止未知主机密钥、代理转发和网页自选服务器。安装时无需输入网站密码。

## 日常使用

1. 管理网页打开「账号连接」，点击对应服务的「在本机登录」。核对应用弹窗中的服务和目的地后继续。未弹窗时允许浏览器唤起本机应用，或点击「再次唤起助手」。
2. Gmail 用浏览器完成 Google 只读授权，端口为 18080。ChatGPT 用浏览器完成 OpenAI 授权，端口为 16456。端口只监听回环地址，成功或超时后释放。避免与手动授权隧道同时运行。
3. Pixiv 使用单独的 Edge 用户目录。请在该窗口自行登录，使用你信任的导出工具生成**只包含 Pixiv** 的 Netscape 文件，手动选择文件并确认。程序只接收这个用户选择的文件，并只将指定站点有效的会话字段传给服务器。不要选择跨站文件。验证成功后请自行清理导出文件。
4. 完成后回到网页核对。检查连接会执行对应的只读验证。断开会移除机器人使用的本地授权，服务商仍有授权时请在其官方账号页面一并撤销。重新登录不会自动修改 Gmail 或 Gemini 推送规则。
5. HUB 直接在「网站与账号」使用企业微信扫码，无需助手。QQ 在「状态与扫码」中操作。

一次请求最长十分钟。关闭本地窗口后可在原管理页取消。若 SSH 中断，请先刷新状态再决定是否重新授权。不要分享唤起地址，也不要向聊天发送授权码或会话文件。

## 诊断与卸载

在 Windows 的「运行」中打开 `"%LOCALAPPDATA%\KurisuLogin\KurisuLogin.exe" --doctor` 检查 SSH 和服务器入口。若连接失败，请检查登录身份、目标服务器、端口和 WSL 的回环转发。原有[手动授权流程](../../docs/notifications.md)仍可使用。

在 WSL 项目根目录运行 `python3 deploy/local-login/install.py remove` 可移除助手和协议注册。专用 Edge 配置会保留，确认无需使用后可在 Windows 中手动删除。
