# `vendor/legacy/scripts/cloud/cloud_return.py`
- 来源路径：`scripts/cloud/cloud_return.py`
- 来源路径：本仓新增（PR #24）
- 角色：Cursor 云端回收中继（回收云端任务分支或补丁、去署名、运行常规与干净环境对照冒烟，并在非 `--dry-run` 时推送与开 PR）
- 脱敏改动（共 2 处）：
  - `key-file`: 移除硬编码家目录 Cursor 密钥路径，改为读取 `WORKRO_CURSOR_API_KEY_FILE`（调用鉴权 API 时未设即以退出码 `21` 失败关闭）
  - `state-dir`: 移除 `STATE_DIR` 回落到家目录旧默认状态目录的行为，改为必填环境变量 `STATE_DIR`（未设即以退出码 `64` 失败关闭）
