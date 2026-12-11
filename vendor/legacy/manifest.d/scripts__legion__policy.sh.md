# `vendor/legacy/scripts/legion/policy.sh`
- 来源路径：`scripts/legion/policy.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `egress-gate.sh` 与 `instabox-api.sh` 共同 source 的仓库策略与上云清单判定库
- 脱敏改动（共 3 处）：
  - `function`: `_policy_file` 移除默认指向旧私有策略文件的相对路径，改为按 `LEGION_REPO_POLICY` -> `CONSOLE_REPO_POLICY` -> `WORKRO_REPO_POLICY` 读取（均未设时由调用方按 `local_only=true` 失败关闭）
  - `comment`: 上云清单位置注释由旧宿主目录默认路径改为说明 `LEGION_CLOUD_LANE_FILE` 与 `WORKRO_CLOUD_LANE_FILE`
  - `function`: `repo_slug_listed` 缺省上云清单路径由宿主目录默认路径改为 `WORKRO_CLOUD_LANE_FILE`（未设时按 `not_listed` 失败关闭）
