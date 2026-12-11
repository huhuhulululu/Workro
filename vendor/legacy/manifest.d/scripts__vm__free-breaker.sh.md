# `vendor/legacy/scripts/vm/free-breaker.sh`
- 来源路径：`scripts/vm/free-breaker.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：免费档 VM 连续环境快败熔断公共库（复用同仓 `lease.sh` 的 `_lease_lock` / `_lease_unlock`，提供 `free_breaker_classify_create` / `free_breaker_check` / `free_breaker_record_env_fail` / `free_breaker_reset`）
- 脱敏改动（共 0 处）：无（原本即无私有主机名、邮箱、账户名或硬编码路径）
