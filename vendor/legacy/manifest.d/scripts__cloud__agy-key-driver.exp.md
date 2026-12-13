# `vendor/legacy/scripts/cloud/agy-key-driver.exp`
- 来源路径：`scripts/cloud/agy-key-driver.exp`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `agy-dispatch.sh`（`C_KEY_DRIVER`）拉起的 expect 终端驱动
- 脱敏改动（共 4 处）：
  - `state-base`: 非测试模式运行态根目录移除默认宿主布局路径，改为必填 `WORKRO_VM_STATE_BASE`（绝对路径且不含 `..`，未设失败关闭）
  - `key-dir`: `vm_key_path` 移除默认密钥目录路径，非测试模式改为读取 `WORKRO_INSTABOX_KEY_DIR`（未设失败关闭）；测试模式若同时设置了 `WORKRO_INSTABOX_KEY_DIR` 则禁止 `VM_TEST_KEY_DIR` 落于其下
  - `keychain-prefix`: `_vm_key_read_impl` 的 Keychain 服务名前缀改为读取 `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX`（未设或含非法字符时失败关闭，不内置服务名）
  - `max-wall-s`: 移除无限超时 `set timeout -1`，改为有限正整数 `max_wall_s`（第 7 参数或 `WORKRO_AGY_MAX_WALL_S`，默认 `5400`，非法值以 64 拒绝）；超墙钟预算或收到终止信号时先向子进程组发 `SIGTERM` 并在宽限后 `SIGKILL`，超预算以 124 退出
