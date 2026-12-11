# `vendor/legacy/scripts/vm/lease.sh`
- 来源路径：`scripts/vm/lease.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：入口二（VM 账户槽位租约管理、建机/删机与释放）
- 脱敏改动（共 1 处）：
  - `state-check`: 所有 `vm_state_dir` / `lease_root` / `vm_shared_path` 调用方均先校验返回码与非空再拼路径，入口子命令（`list` / `cap` / `delete`）前置一次性校验并在 `WORKRO_VM_STATE_BASE` 未设/非法时直接非零退出
