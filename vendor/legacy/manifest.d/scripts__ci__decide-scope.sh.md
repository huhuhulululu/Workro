# `vendor/legacy/scripts/ci/decide-scope.sh`
- 来源路径：`scripts/ci/decide-scope.sh`
- 来源提交：`f43a61689b1514258d11fdfb6203785d94d3b343`
- This port adds `--docs-only` and reuses the upstream merge-parent comparison. A nonempty PR diff qualifies only when every changed path is under `docs/`, is a top-level `*.md`, or matches `skills/**/*.md`. Both sides of renames count. Git pathspecs keep path names out of the logs.
- The original group mode delegates to helpers under `WF_CI_SCRIPTS_DIR`. GitHub CI uses the standalone documentation mode.
