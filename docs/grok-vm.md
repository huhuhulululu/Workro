# grok-vm 操作者接入

Instabox 的 grok-vm 沿用现有租约与 provider，免费层以 Mode A 调用 `push` 和 `exec-json`，全程不使用 SSH。下文路径与名字都是占位符。实机冒烟不在本文范围。

## PROVIDER_CMD

在 `WORKRO_CONFIG_DIR/config.json` 写入 `vm_provider_cmd`，指向本检出的 `vendor/legacy/scripts/vm/provider.sh`：

```json
{"vm_lease_entry": "/path/to/checkout/scripts/vm/keyless_entry.py", "vm_provider_cmd": "/path/to/checkout/vendor/legacy/scripts/vm/provider.sh"}
```

`src/workro/vm_adapter.py` 的 `load_lease_config` 只承认这个键，并复用 `_validate_entry`：绝对路径、常规文件、可执行、不是符号链接。适配器把它放进子进程的 `PROVIDER_CMD`。只设环境变量 `PROVIDER_CMD` 不会被适配器采用。若环境里也设了 `PROVIDER_CMD`，它必须与 `vm_provider_cmd` 指向同一路径。

## 允许上云清单

将 `PROVIDER_REPO` 设为本地 Git 仓库的绝对路径，`WORKRO_REPO_POLICY` 指向旧版策略 JSON 对象，`WORKRO_CLOUD_LANE_FILE` 指向上云清单。入口每次调用前都在本地执行 `policy.sh` 的 `repo_egress_verdict`。需要 `git`、`bash` 和 `jq`。只有仓库未被标为 `local_only` 且远端命中清单才继续。入口不会转发 `LEGION_*` 覆盖项。

`vendor/legacy/scripts/vm/provider.sh` 在 `create`、`exec`、`exec-json`、`exec-stdin`、`job-start`、`job-wait`、`job-kill`、`push`、`pull` 之前加载 `vendor/legacy/scripts/legion/policy.sh`，用 `repo_cloud_listed` 复判 `PROVIDER_REPO`。路径先取 `LEGION_CLOUD_LANE_FILE`，未设或为空再用 `WORKRO_CLOUD_LANE_FILE`。doctor 要求该路径是绝对路径、非空常规文件、不是符号链接，且不含 `..`。读不到则按不在清单内失败关闭。

表以 `|` 分列，第二列是 `owner/name`：

```text
| owner/name | placeholder |
```

## 免费账户与钥匙串

`WORKRO_VM_STATE_BASE` 是绝对路径，`VM_STATE` 设为其下的私有目录（通常为 `vm`）。在 `$WORKRO_VM_STATE_BASE/console/shared.json` 的 `instabox.accounts` 数组中配置唯一的 `id`、`tier` 和 `key_source`。入口只选择 `tier` 为 `free` 的账户，跳过 `VM_STATE` 下 `cooldown` 或 `quarantine` 中尚未过期的账户。`WORKRO_INSTABOX_BIN` 可指定客户端路径。

macOS 上使用 `key_source=keychain`，设置 `HOME` 和 `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX`。服务名由前缀、点号和账户标识拼成。doctor 只查询条目是否存在，只有 provider 读取认证值。入口使用 `KEYLESS_ENV_ALLOWLIST`，不转发密钥目录、SSH 代理或凭据。设置 `WORKRO_VM_SSH_KEY` 或 `VM_SSH_KEY` 会直接拒绝执行。

免费层由服务端 `deleteAfterSeconds` 限制寿命，按请求分钟数加 15 分钟计算，最长 7200 秒。创建结果不明时会保留本地预约，必须人工核对。`reconcile --inspect` 仅查询本机安装标记的机器数量，不删除机器或解除预约。

## 旧版文件来源检查

doctor 仍支持检查原有文件来源。该目录变量不在 Mode A 入口的转发清单中。

`vendor/legacy/scripts/vm/providers/instabox.sh` 经 `vendor/legacy/scripts/vm/instabox-api.sh` 的 `vm_key_read` 取密钥。`key_source=file` 时路径是 `$WORKRO_INSTABOX_KEY_DIR/<account-id>`。目录须为绝对路径、不含 `..`、不是符号链接、属主为当前用户、模式 `0700`。`<account-id>` 只含字母、数字、`-`、`_`，长度 1 到 32。密钥文件须为常规文件、不是符号链接、属主为当前用户、模式 `0600`。不要把密钥内容写入仓库、配置、日志或 doctor 输出。

```text
WORKRO_INSTABOX_KEY_DIR=/path/to/instabox-keys
```

文件占位：`/path/to/instabox-keys/<account-id>`。

## lanes.json

`config/lanes.json` 已有 `id` 为 `grok-vm` 的条目，`placement` 为 `vm_pro`，`status` 为 `entry_present_unprobed`，不是 `live`。`config/` 没有 `local-exec.json` 模板，因此不加。复制到 `WORKRO_CONFIG_DIR` 后，探针通过前不要改成 `live`。

## 启用 VM 写入通道

在 `WORKRO_CONFIG_DIR` 配好上面的 `config.json`，并在 `local-exec.json` 的 `repos` 和 `repo_push_urls` 中为同一仓库配置本地检出目录和可信推送地址。探针通过后，在 `lanes.json` 将选用的 `grok-vm`（`agent=grok`）或 `instabox-vm`（`agent=vm`）设为 `placement=vm_pro`、`status=live`，在 `routing.json` 配置匹配的模型评分，在 `limits.json` 设置 `plane_caps.value.vm`。仅接收 `normal` 数据，默认拒绝审查。

通道的 `suite_cmd` 默认为 `workro-vm-writer task.json`，需在 VM 中提供对应命令。入口解包后，`repo/` 是固定提交的快照，`task.json` 包含任务说明和文件范围。写入命令在标准输出返回 `{"patch":"<统一差异>"}`，由本机校验并推送。`allow_review: true` 只为已路由的审查节点放行分发，不改变自动路由；审查命令须返回绑定版本和差异摘要的判决 JSON。

## doctor

`lanes.json` 中 `grok-vm` 的 `status` 为 **`stopped`** 时，`workro doctor` **跳过** `grok_vm_prerequisites`（不产生该项 finding）。其余非 `stopped` 状态且仍登记了 `grok-vm` 时，doctor 复用 `_finding` 检查 `grok_vm_prerequisites`；缺项顺序固定为 `PROVIDER_CMD`、`cloud_lane_list`、`instabox_key`。通道不是 `live` 时为 `warn`，不因此失败；已经是 `live` 仍缺项时为 `error`。密钥只看是否存在和模式，不读取内容。输出不含路径、账号或密钥。
