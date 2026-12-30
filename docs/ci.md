# 持续集成与依赖边界

[CI 工作流](../.github/workflows/ci.yml) 在 push 和 pull request 时运行。任务使用 GitHub 托管的 Ubuntu 24.04 和 Python 3.12，仅申请读取仓库内容的权限。检出代码后不保留 Git 凭据，工作流不引用仓库密钥，也不执行部署。

## 本地复现

请使用干净的工作副本，不要复制生产环境的 `.env`、数据库、模型账号或浏览器资料。准备 Python 3.12、uv 0.13.0 和支持 `node --test` 的 Node.js。先在项目根目录校验锁文件和依赖边界。

```bash
uv lock --check --offline --python 3.12
python3.12 scripts/check_dependency_boundaries.py
```

在 Ubuntu 24.04 上执行以下命令安装依赖。安装阶段需要访问软件源和 Playwright 下载站。部分用例会检查完整 Chromium 可执行文件，需同时安装浏览器和无头运行组件。

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends \
  iproute2 util-linux libcairo2 poppler-utils tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng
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
node --test tests/*.test.cjs
python -m pytest -q -rs --tb=short
```

pytest 收集全部测试，`-rs` 会列出跳过原因。未提供已校验的 BGE 权重或未构建可选 Rust 扩展时，相关用例按自身条件跳过。测试无需登录 QQ、OAuth 或模型服务。真实站点冒烟脚本和付费模型评估不在 CI 范围内。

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
