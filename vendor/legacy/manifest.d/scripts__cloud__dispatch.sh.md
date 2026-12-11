# `vendor/legacy/scripts/cloud/dispatch.sh`
- 来源路径：`scripts/cloud/dispatch.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：统一云端派发器（agy-cloud、cursor-cloud、claude-cloud；`--dry-run` 在写出回执前退出）
- 相对脚本引用按本文件所在的 `scripts/cloud` 解析，不指向旧仓：`../lib/egress-gate.sh` 与同目录 `agy-dispatch.sh`、`cursor-dispatch.sh` 落到已收录文件；`../../bots/profiles/88/skills/88-dispatch-template/check-spec.sh`、`../console/repo-policy.json`、`../fleet/capacity.sh`、`../console/cloud-task-register.sh`、同目录 `dispatch-watch.sh` 仍落在 `vendor/legacy` 内且未收录（缺失时保持原来源的失败或跳过）
- 脱敏改动（共 2 处）：
  - `policy-required`: 移除 `DISPATCH_POLICY_REQUIRED` 写死的私有仓库列表与本机路径默认值，未设时改为空串（不内置账户名或本机路径）
  - `users-prefix`: 相对 workflow 来源，macOS 家目录前缀改为 `"/" + "Users/"` 拼接，运行时仍是同一前缀；源文件不再含该绝对路径字面量
