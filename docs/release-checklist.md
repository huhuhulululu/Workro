# 发布前检查清单

发布或打标签（例如 `v1.0.0`）前须逐项确认以下门禁全部通过，缺一不可。

## 1. 版本号与变更日志一致性

1. **包版本对齐**  
   确认 `pyproject.toml` 中的 `project.version` 与 `src/workro/__init__.py` 中的 `__version__` 完全一致，且 `workro --version` 与 `aro --version` 均输出 `workro <version>`。
2. **变更日志完备**  
   确认 `CHANGELOG.md` 已按 Keep a Changelog 格式记录本次发布版本条目，内容仅基于真实合入行为，不含私有主机名、网关名、账户标识、邮箱或个人路径。
3. **变更日志与 CLI 诚实性**  
   对 `CHANGELOG.md` 当前发布条目中以 `` `workro <subcommand>` `` 形式列出的每个子命令，确认其实装而非占位：顶层 `workro --help` 中该子命令一行不得含 `(reserved; not yet implemented)` 标记；且须用**最小真实调用**（不限于 `--help`）验证能进入命令处理逻辑而非以 `not implemented` 或参数解析失败（`invalid_arguments`）退出。保留占位（如 `(reserved; not yet implemented)`）的子命令不得写入变更日志的已发布能力列表。

## 2. Wheel 构建与隔离安装冒烟

1. **离线非可编辑 wheel 构建**  
   在隔离临时目录执行非可编辑 wheel 安装，确认不依赖网络与第三方运行时包：
   ```sh
   python3 -m pip install --no-index --no-build-isolation --no-deps . --target /tmp/workro-wheel-smoke
   ```
   注：`--no-build-isolation` 安装命令要求目标环境已安装 `setuptools>=61`（在具备网络访问时也可省略 `--no-build-isolation`）。
2. **脱离源码树的三大入口冒烟**  
   切换工作目录到仓库检出之外，设置 `PYTHONPATH=/tmp/workro-wheel-smoke`（不指向源码 `src/`），依次核验：
   - **配置初始化（`init`）**：运行 `python3 -m workro init --config-dir /tmp/workro-smoke-cfg`，确认退出码 `0` 且完整写入打包的 `config/*.json` 模板；
   - **目录加载（`route` 前置）**：调用 `workro.policy.default_catalog_path()` 与 `workro.policy.load_catalog_models()`，确认读取打包的 `model-info.json` 且与仓内文件字节一致、不报 `rated_model_not_in_catalog: catalog unavailable`；
   - **拆分技能加载（`split` / `go` 前置）**：调用 `workro.intake_split.default_skill_path()` 与 `workro.intake_split.load_skill_text()`，确认读取打包的 `SKILL.md` 且与仓内文件字节一致、不报 `skill_unreadable`。

## 3. 合并门禁、测试与泄露扫描

1. **Merge Gate 全绿**  
   确认 CI `merge-gate` 与双 Python 版本测试矩阵（Python 3.9 / 3.12）全部通过，零失败且零跳过（`fail-on-skip`）。
2. **全仓泄露扫描与边界测试清零**  
   在待发布或待合并的目标树上运行 `python3 scripts/leak_scan.py`（需要自定义禁词表时配合仓外只读文件 `WORKRO_LEAK_WORDS_FILE`）与完整边界及文档测试套件（含 `tests/test_boundary.py`、`tests/test_config_boundary.py`、`tests/test_docs_cli.py`、`tests/test_readme_paths.py`、`tests/test_i593_w4_release_wheel.py`），须全部零命中并通过后方可合并或公开发布。

## 4. 公开前安全与历史边界要求

1. **完整 git 历史敏感信息审计**  
   公开前须审计全部拟发布的 git 提交历史，确认不包含真实凭据、账户邮箱、私有主机名、内网地址或个人绝对路径；如发现历史提交含敏感内容，须在公开前改写历史清除相关内容或以干净基线重建公开历史。
2. **运行时路径与凭据配置隔离**  
   确认仓库中不包含真实密钥文件路径、钥匙串服务名、运行态状态目录或宿主目录硬编码默认值；外部凭据与私有路径均须通过运维环境变量在运行时提供，并在未设置时失败关闭。
3. **测试中类敏感合成样本的唯一构造入口**  
   测试代码如需构造尾网形态主机名或类地址样本（点分私有 IPv4 地址、家目录路径、邮箱地址等），**只允许通过共享测试辅助模块 `tests/synthetic_shapes.py` 拼装**；`scripts/leak_scan.py` 仅按精确路径豁免该辅助文件的对应形态检测，其他任何跟踪文件均不得自行硬编码或拼写此类样本。仅需普通占位主机名的测试一律使用保留示例域（`example.invalid` / `example.test` / `example.com`）。

## 5. 打标签与双主机部署核验

1. **版本标签**  
   在已通过审阅验签并合入 `main` 的目标提交上创建发布标签（如 `git tag -a v1.0.0 -m "Workro v1.0.0"`），核对标签提交与 `origin/main` 一致。
2. **双主机部署与漂移核验**  
   在主主机与次级主机分别拉取干净 `origin/main`，执行 `scripts/deploy-main.sh` 完成部署，再执行 `scripts/drift-check.sh` 核验输出 `drift=0` 且 `state/deploy-main/last-deployed` 指向目标提交（完整步骤见 [主干部署](deploy.md)）。
3. **部署后健康自检**  
   主主机运行 `workro doctor`，次级主机运行 `workro doctor --role secondary --no-gateway-exec`，确认退出码 `0` 且无阻断发现后再恢复常规派单。
