# `vendor/legacy/scripts/cloud/prompt-tail.md`
- 来源路径：`scripts/cloud/prompt-tail.md`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `agy-dispatch.sh` 与 `cursor-dispatch.sh`（`TAIL_FILE`）共同读取并附加到任务书末尾的共用结尾；`agy-dispatch.sh --where local` 时跳过「通用要求：」之前的推送段，只附加其余共用段
- 内容删减：通用要求段删除「命令前台跑完再继续，不要放后台等通知。」与「先交付再打磨：…」两句，末段删除「最终汇报给一张表：…另列被修改的既有断言。」一句；其余各句保持不变
- 脱敏改动（共 3 处）：
  - `state-base`: 非测试模式运行态根目录移除默认宿主布局路径，改为必填 `WORKRO_VM_STATE_BASE`（绝对路径且不含 `..`，未设失败关闭）
  - `key-dir`: `vm_key_path` 移除默认密钥目录路径，非测试模式改为读取 `WORKRO_INSTABOX_KEY_DIR`（未设失败关闭）；测试模式若同时设置了 `WORKRO_INSTABOX_KEY_DIR` 则禁止 `VM_TEST_KEY_DIR` 落于其下
  - `keychain-prefix`: `_vm_key_read_impl` 的 Keychain 服务名前缀改为读取 `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX`（未设或含非法字符时失败关闭，不内置服务名）
