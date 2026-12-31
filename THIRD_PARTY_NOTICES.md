# 第三方声明

根目录 [MIT 许可证](LICENSE) 适用于本项目有权许可的原创代码和文档。以下内容保留各自的许可和署名。分发源码、二进制文件或镜像时，请随相应内容保留适用的许可文本和通知。

| 内容 | 来源和适用条款 |
| --- | --- |
| [控制台运行依赖](frontend/package-lock.json) | React、React Router、TanStack Query / Table、Lucide 等组件及依赖的许可与署名由[打包脚本](frontend/notices.mjs)汇总。分发构建产物时保留 `assets/THIRD_PARTY.txt`，部署后可访问 `/console/assets/THIRD_PARTY.txt` |
| [HustRun](third_party/hustrun/) | [Wu-LQUE/hust-nailong-sports](https://github.com/Wu-LQUE/hust-nailong-sports) · [MIT 原文](third_party/hustrun/LICENSE) · [上游提交与本地修改](third_party/hustrun/UPSTREAM.md) |
| [Gilbert 曲线实现](services/pixiv_downloader/tomato.py) | Copyright © 2018 Jakub Červený · [BSD 2-Clause](services/pixiv_downloader/GILBERT_LICENSE.txt) |
| [Open Sans](packages/core/assets/cs/OpenSans.ttf) | The Open Sans Project Authors · [SIL Open Font License 1.1](packages/core/assets/cs/OpenSans-OFL.txt) |
| [Noto Sans CJK SC](services/steam_notifier/assets/NotoSansCJKsc-Regular.otf) | [Noto CJK](https://github.com/notofonts/noto-cjk) · [SIL Open Font License 1.1](services/steam_notifier/assets/OFL.txt) |
| [西操地图及跑道边界](packages/core/assets/hustrun/README.md) | © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)，地图数据库适用 [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/)。[描线路线](third_party/hustrun/config/routes/route_hand.json) 的地图来源见同一说明。 |

[角色卡](packages/core/kurisu_persona.txt) 中的角色设定、作品名称，以及运行时获取的新闻、图片、视频、队标与平台商标的权利归各自权利人所有。本项目不为这些内容额外授予使用权。

安装时解析的 [Python 依赖](uv.lock)、[容器镜像](compose.yaml) 和按需下载的模型分别受其上游条款约束。上表覆盖仓库内随附的已识别素材和代码，不是所有可选部署环境的完整依赖清单。
