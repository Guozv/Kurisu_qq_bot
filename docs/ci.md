# 持续集成与依赖边界

[CI 工作流](../.github/workflows/ci.yml) 在 push 和 pull request 时运行。任务使用 GitHub 托管的 Ubuntu 24.04 和 Python 3.12，仅申请读取仓库内容的权限。检出代码后不保留 Git 凭据，工作流不引用仓库密钥，也不执行部署。

## 本地复现

请使用干净的工作副本，不要复制生产环境的 `.env`、数据库、模型账号或浏览器资料。准备 Python 3.12、uv 0.13.0 和 Node.js 24。先在项目根目录校验锁文件和依赖边界。

```bash
uv lock --check --offline --python 3.12
python3.12 scripts/check_dependency_boundaries.py
```

在 Ubuntu 24.04 上执行以下命令安装依赖。安装阶段需要访问软件源和 Playwright 下载站。部分用例会检查完整 Chromium 可执行文件，需同时安装浏览器和无头运行组件。

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends \
  iproute2 util-linux libcairo2 poppler-utils tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng
npm ci --prefix frontend --ignore-scripts --no-fund --no-audit
uv sync --frozen --python 3.12 --no-install-project --group dev \
  --extra browser --extra hustrun --extra vector --extra bilibili --extra pixiv
.venv/bin/playwright install --with-deps chromium
.venv/bin/ruff check --select E9,F63,F7,F82 apps packages services scripts deploy tests
```

Ruff 在 CI 中检查语法、未定义名称等关键错误。仓库还存在其他规则的历史告警，可单独运行 `.venv/bin/ruff check .` 查看。

## 离线测试

原样运行工作流最后一步可复现网络隔离。它用 `unshare --net` 创建新网络命名空间，只启用回环接口，以便 NoneBot、WebSocket 和浏览器访问本地测试服务。测试在普通用户身份、清空并重建的环境变量下执行。若已在仅有回环网络的测试环境中，可直接运行以下命令。

```bash
export PATH="$PWD/.venv/bin:$PATH"
export RUN_BROWSER_TESTS=1 OMP_THREAD_LIMIT=1
npm run check --prefix frontend
node --test tests/*.test.cjs
python -m pytest -q -rs --tb=short -p scripts.ci_guard --require-suite=browser
```

[CI 检查插件](../scripts/ci_guard.py) 在收集测试前确认 `RUN_BROWSER_TESTS=1`、完整 Chromium 文件存在、无头浏览器能启动并读取本地 DOM。此任务要求环境中没有 `kurisu_terms`，用于验证实际缺少扩展时的 Python 回退。收集后，旧版 `tests/test_workspace_shell.py::test_operator_shell` 和[新版控制台](console.md)的 `tests/test_console_ui.py::test_console_shell` 必须在 375、390、768、1360 和 1920 像素五个宽度上全部通过。缺少参数、漏收集、跳过、标记预期失败都会阻止通过。调整测试名称或参数时要同步核对检查插件的必跑清单。

pytest 收集全部测试，`-rs` 会列出跳过原因。此任务允许真实 Rust 对照用例和缺少已校验 BGE 权重的用例按自身条件跳过。测试无需登录 QQ、OAuth 或模型服务。真实站点冒烟脚本和付费模型评估不在 CI 范围内。本地运行普通 `python -m pytest` 时不会自动开启 CI 检查插件。

## Rust 独立验证

`native-tests` 检出完整历史。PR 以基分支提交为起点，push 以上一次提交为起点。修改 `native/`、词项引擎、群记忆存储、语义记忆、对应的词项测试、检查插件、CI 配置、Python 依赖或锁文件时会构建扩展。新建分支或无法读取对比提交时也执行构建。其余改动只做路径判断。

在 Ubuntu 24.04 的独立工作副本使用稳定版 Rust 工具链和已安装的 Python 3.12。准备依赖时可以联网。

```bash
uv sync --frozen --python 3.12 --no-install-project --group dev
cargo fetch --locked --manifest-path native/Cargo.toml
```

以下步骤在同一回环隔离环境执行。Cargo 的 `--frozen` 同时禁止联网和更新锁文件。单独的模块目录只在这一条测试命令中可见。

```bash
export PATH="$PWD/.venv/bin:$PATH" PYO3_PYTHON="$PWD/.venv/bin/python"
cargo build --frozen --release --manifest-path native/Cargo.toml
mkdir -p native/target/ci
cp native/target/release/libkurisu_terms.so native/target/ci/kurisu_terms.abi3.so
PYTHONPATH="$PWD/native/target/ci" KURISU_TERMS=rust \
  python -m pytest -q -rs --tb=short -p scripts.ci_guard --require-suite=native tests/test_term_engine.py
```

检查插件确认加载了原生动态库，并通过一次强制 Rust 调用验证真实执行路径。Unicode 和随机词项对照用例必须运行并通过。专用任务不会更改线上自动选择引擎的条件。

## 清理反向依赖

[检查脚本](../scripts/check_dependency_boundaries.py) 使用 Python 标准库解析 `packages/` 中的 `.py`、`.pyi` 文件，禁止新增对 `apps.qqbot`、`services.admin_web` 及其子模块的导入。它检查函数、分支中的局部导入、别名、多名称导入和相对导入。两条路径为保留名称，前导相对点号不提供豁免。脚本也识别直接调用 `__import__`、`import_module`、`importlib.import_module` 时的首个字符串字面量参数。动态拼接的名称和间接调用仍需代码审查。

[基线](../scripts/dependency_baseline.txt) 每行记录一次导入，按源文件和完整目标匹配。移动行号不影响结果，重复引入同一目标会增加计数。重构删除旧依赖后，运行以下命令并将基线变更与重构一起提交。

```bash
python3.12 scripts/check_dependency_boundaries.py --prune
git diff -- scripts/dependency_baseline.txt
python3.12 scripts/check_dependency_boundaries.py
.venv/bin/python -m pytest -q tests/test_dependency_boundaries.py
```

`--prune` 只能删除过期条目。遇到新依赖时它会报告文件、目标与行号，返回非零状态且保留原基线。应先移除新增的反向依赖，或将应用层操作交给调用方。正常检查也要求清理已删除的条目，防止旧豁免日后被重复使用。
