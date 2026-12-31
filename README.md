# Workro

**aro** 是本产品的对外品牌名；仓库根目录下的 `bin/aro` 是与 `bin/workro` 等价的 CLI 别名（转发到同目录的 `bin/workro`）。Python 包名、`import workro`、既有 `workro` 子命令与参数保持 **100% 向后兼容**，无需为品牌更名而改脚本或配置。

> 公开版：内部主机、PHI 仓名与本机路径已替换为占位符；实际配置在本机 WORKRO_CONFIG_DIR，不入库。

## English Quickstart (3-minute local smoke)

**aro** is the public brand and CLI name; **Workro** is the pure Python 3.9+ standard-library deterministic multi-agent orchestration engine (routing, dispatch, review, acceptance, PR). The Python package is `workro`; `aro` and `workro` are equivalent entrypoints and `workro` subcommands stay backward compatible.

```sh
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/aro --version    # prints: workro 1.0.0 (intentional for script/CLI compatibility)
.venv/bin/workro --version # same output as aro --version
.venv/bin/aro init --config-dir "$HOME/.config/aro-smoke"
.venv/bin/aro doctor --config-dir "$HOME/.config/aro-smoke"
```

On macOS, `--config-dir` rejects path components that are symlinks (for example `/tmp`, which resolves under `/private/tmp`); use a real directory such as `$HOME/.config/aro-smoke` instead.

Offline wheel smoke installs need a build backend already on the path: `setuptools>=61` (see [release checklist](docs/release-checklist.md)). After `init`, create the operator-supplied files **`local-exec.json`** (repo paths, Orca selectors, push URLs, dispatch hooks) and **`accept-policy.json`** (`verify_commands` / `verify_groups`) before live dispatch; `init` only copies generic JSON templates from the package (details in [quickstart](docs/quickstart.md)), including **`local-exec.example.json`** and **`accept-policy.example.json`** you can copy to `local-exec.json` / `accept-policy.json` before real dispatch—until then `aro doctor` surfaces **`setup_local_exec_missing`** / **`setup_accept_policy_missing`** warnings. Then run `aro doctor --config-dir "$HOME/.config/aro-smoke"` until it reports no blocking findings.

任务路由、与 bot 的结合、凝练的原则经验总册。

- 任务路由：读任务描述、策略与当下读数，给出执行者、运行位置（本机、自有云端、VM）、回退链与审查者；派单只有一个入口。
- 与 bot 的结合：各 bot 的派单都走同一入口；交接契约见 `docs/product-bot-contract.md`，合成样例见 `examples/product-bot-handover.example.json`。

新读者入口与文档索引：
- [用 workro go 发起并跟进一次运行](docs/go.md)：可复制的订单格式、查看进度的命令、多块拆分与按停止原因续跑。
- [快速上手](docs/quickstart.md)：环境与目录边界、`WORKRO_CONFIG_DIR` 必填配置示例（含 `verify_groups` 与在途上限）、`bin/workro-run` 参数、端到端阶段与常用命令。
- [运维排障指南](docs/operator-guide.md)：原因码与退出码排障、出机自检、`agy_cloud`/`agy_native_cloud`/`codex_cloud`（含中性提交身份核验）/`cursor_cloud`/`remote-a` Codex OAuth 配置、次级主机 `workro doctor` 与自动合并边界。
- [示例通道](docs/lanes.md)：当前通道配置样例、纯云端/远端 OAuth 启用条件与 [免密钥 VM 入口说明](docs/specs/keyless-vm-entry.md)、[grok-vm 操作者接入](docs/grok-vm.md)。
- [批量任务](docs/run-batches.md)与[极端模式](docs/extreme-mode.md)：单进程 `--task-spec` 并行与依赖推进、跨平面铺开与共享账本。
- [产品 bot 交接契约](docs/product-bot-contract.md)（合成样例见 `examples/product-bot-handover.example.json`）、[配额接力](docs/quota-relay.md)与[跨家族审查中途失效](docs/review-failover-faq.md)。
- [模型能力公开目录](docs/model-info.md)、[主干部署](docs/deploy.md)（含次级主机 `workro doctor` 核验）、[安全说明](docs/SECURITY.md)、[发布前检查清单](docs/release-checklist.md)、[变更日志](CHANGELOG.md)与[实时看板](scripts/live-board/README.md)。

边界：仓内不放真实数据、账户邮箱、密钥；PHI 与产品仓 bot 的线上人设不进本仓。

## 这是什么 / 跑通一条任务

Workro 是仅用 Python 3.9+ 标准库实现的确定性任务路由、派单、验收与开 PR 引擎。它根据本机运维配置目录（`WORKRO_CONFIG_DIR`，不入库）中的策略与实时读数，为任务选择本机或非本机执行通道，按账本顺序完成派工、异家族审查与机器复跑验收，最后推送分支并创建 PR。

快速安装与初始化配置模板（详见[快速上手](docs/quickstart.md)）：

```sh
python3 -m pip install --no-deps .
workro --version
workro init --config-dir /path/to/workro-config
workro doctor --config-dir /path/to/workro-config
```

从一句话需求开始的入口为 `workro go`。产品仓的运行止于已开出的 PR；工作流仓库的运行还会等待签名、合并并部署到已配置的主机：

```sh
workro go "<requirement>" --repo owner/name
```

- 参数与续跑：可选 `--risk`，取值为 `small`、`normal`（默认）或 `high`。同一轮运行用 `workro go --resume <run-id>` 续跑，`--resume` 不能与需求文本或 `--repo` 同时使用。
- 会话交接：在 Orca 会话外调用时，会交接到一个 Orca 会话并在其中继续执行；已在 Orca 会话内调用时，留在当前会话继续执行。
- 产品 bot 职责：产品 bot 仍自行负责两件事——提供需求句与执行真机验收（不移交给 Workro），同时保留既有职责，包括跑自己的验收检查和合并产品仓 PR。

已拆分单条任务的端到端入口仍为 `bin/workro-run`（自动串联 `intake-handover -> plan -> next -> route -> dispatch -> collect/report -> review -> accept -> open-pr`）：
1. 准备 `WORKRO_CONFIG_DIR` 下的配置（可用 `workro init` 生成模板后再填入 `local-exec.json`、`lanes.json`、`routing.json`、`repo-policy.json`、`accept-policy.json`、`limits.json` 等）。
2. 执行 `bin/workro-run --task-file /path/to/task.md --repo owner/name --allowed-file README.md --data-level normal --title "任务标题"`。

## 泄露扫描

运行 `python3 scripts/leak_scan.py` 扫描 `git ls-files` 跟踪文件中的邮箱、私网域名、绝对 home 路径和至少 32 字符、包含大小写字母及数字且 Shannon 熵至少 4.0 bits/字符的 token，输出文件位置、类型与中间脱敏片段，退出码 0 表示干净、1 表示发现、2 表示配置或使用错误。裸 home 路径也可能命中同名网页路径。熵检测会略过纯 CamelCase 单词加数字的标识符，以及仅含两类字符的 token。纯十六进制字符串不由熵检测器识别，真实值可由本机禁词表覆盖。需要本机禁词时，将 `WORKRO_LEAK_WORDS_FILE` 指向仓外可读文件，每个非空行按大小写不敏感的字面量匹配，禁词表留在本机。必要例外放在 `.leakscan-allow`，以注释说明理由并使用 `path:regex` 精确限定文件路径与完整匹配片段，CI 在测试后执行扫描。

## 从交接到 PR

从交接单到开 PR 的标准 CLI 顺序（每一步都校验前序账本事件，前置缺失或状态不符时非零退出且不写账本）：

```sh
workro intake-handover <handover.json>
workro plan <handover_id>
workro next
workro route <node>
workro dispatch <node> --spec-file <spec.txt>
workro report <node> --file <worker_report.json>   # 非本机节点改用 workro collect <node>
workro accept <node> --review-node <review_node>
workro open-pr <node> --branch <branch> --title "<title>" --body "<body>"
```

查看当前节点与账本状态可用 `workro status`。`dispatch` 不自动重试；失败或超时按 `exec_local` 规则记账且不会记为完成。非本机 `workro collect <node>` 遇 `wait` 退出码 `20`/`24` 时记可重收状态，处理后可在同一终端再次运行 `workro collect <node>`。

## 本机 Orca 契约探针

本机派单前 `exec_local` 会通过 `workro.orca_probe.probe_orca_contract` 校验本机 Orca CLI 契约（参数、`--agent` 与 `id:<project_id>` 项目注册）。如需在真实本机 Orca 环境下独立手动运行实时探针（不纳入 CI 单元测试），执行：

```sh
python3 scripts/probe_orca.py
```

可附加 `--agent <name>` 或 `--repo id:<project_id>` 指定校验项，退出码 0 表示契约匹配、1 表示缺失项（JSON 输出中的 `missing_item`）。

## License

This project is licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for the full text.
