# grok-vm 操作者接入

Instabox 的 grok-vm 沿用现有租约与 provider，不改派发代码。操作者只补下面四项。仓库不收录密钥、账号、主机名或真实仓名。下文路径与名字都是占位符。实机冒烟不在本文范围。

## PROVIDER_CMD

在 `WORKRO_CONFIG_DIR/config.json` 写入 `vm_provider_cmd`，指向本检出的 `vendor/legacy/scripts/vm/provider.sh`：

```json
{"vm_provider_cmd": "/path/to/checkout/vendor/legacy/scripts/vm/provider.sh"}
```

`src/workro/vm_adapter.py` 的 `load_lease_config` 只承认这个键，并复用 `_validate_entry`：绝对路径、常规文件、可执行、不是符号链接。适配器把它放进子进程的 `PROVIDER_CMD`。只设环境变量 `PROVIDER_CMD` 不会被适配器采用。若环境里也设了 `PROVIDER_CMD`，它必须与 `vm_provider_cmd` 指向同一路径。

## 允许上云清单

`vendor/legacy/scripts/vm/provider.sh` 在 `create`、`exec`、`exec-json`、`exec-stdin`、`job-start`、`job-wait`、`job-kill`、`push`、`pull` 之前加载 `vendor/legacy/scripts/legion/policy.sh`，用 `repo_cloud_listed` 复判 `PROVIDER_REPO`。路径先取 `LEGION_CLOUD_LANE_FILE`，未设或为空再用 `WORKRO_CLOUD_LANE_FILE`。doctor 要求该路径是绝对路径、非空常规文件、不是符号链接，且不含 `..`。读不到则按不在清单内失败关闭。

表以 `|` 分列，第二列是 `owner/name`：

```text
| owner/name | placeholder |
```

## 账户密钥文件

`vendor/legacy/scripts/vm/providers/instabox.sh` 经 `vendor/legacy/scripts/vm/instabox-api.sh` 的 `vm_key_read` 取密钥。`key_source=file` 时路径是 `$WORKRO_INSTABOX_KEY_DIR/<account-id>`。目录须为绝对路径、不含 `..`、不是符号链接、属主为当前用户、模式 `0700`。`<account-id>` 只含字母、数字、`-`、`_`，长度 1 到 32。密钥文件须为常规文件、不是符号链接、属主为当前用户、模式 `0600`。不要把密钥内容写入仓库、配置、日志或 doctor 输出。

```text
WORKRO_INSTABOX_KEY_DIR=/path/to/instabox-keys
```

文件占位：`/path/to/instabox-keys/<account-id>`。

## lanes.json

`config/lanes.json` 已有 `id` 为 `grok-vm` 的条目，`placement` 为 `vm_pro`，`status` 为 `entry_present_unprobed`，不是 `live`。`config/` 没有 `local-exec.json` 模板，因此不加。复制到 `WORKRO_CONFIG_DIR` 后，探针通过前不要改成 `live`。

## doctor

`lanes.json` 存在 `grok-vm` 时，`workro doctor` 复用 `_finding`，检查名为 `grok_vm_prerequisites`。缺项顺序固定为 `PROVIDER_CMD`、`cloud_lane_list`、`instabox_key`。通道不是 `live` 时为 `warn`，不因此失败；已经是 `live` 仍缺项时为 `error`。密钥只看是否存在和模式，不读取内容。输出不含路径、账号或密钥。
