# `vendor/legacy/scripts/vm/providers/instabox.sh`
- 来源路径：`scripts/vm/providers/instabox.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：Instabox 服务商实现（复用同仓 `lease.sh` 与 `instabox-api.sh`，提供 `accounts` / `caps` / `create` / `exec` / `exec-stdin` / `exec-json` / `job-*` / `push` / `pull` / `delete` / `list` / `slots` / `cost` 与零 Secrets/Vault 建后核对）
- 本地改动：`job-wait` 调用 `jobs wait` 时加 `--json`，供引擎核对作业 ID、状态和退出码
- 本地改动：`caps` 把共享账户表中 `instabox.quota_route` 显式为 `null` 视同缺键（`route_rank` 为 `null`、`route_order_ok` 为 `true`）；非数组、含非法条目、`instabox` 非对象等其余畸形形状仍报 `route_order_ok=false`
- 脱敏改动（共 3 处）：
  - `env-name`: CLI 路径覆盖变量改名为 `WORKRO_INSTABOX_BIN`（缺省 `instabox`）
  - `state-check`: `ib_wl_dir` / `ib_account_of` / `caps` / `delete` / `cost` 均先校验 `vm_state_dir` / `vm_shared_path` 返回码与非空再拼路径
  - `comments`: 清理私有网关与宿主专有名称，不引入私有主机名、邮箱、账户名或家目录路径
