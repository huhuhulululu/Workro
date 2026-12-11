# `vendor/legacy/scripts/ci/decide-scope.sh`
- 来源路径：`scripts/ci/decide-scope.sh`
- 来源提交：`f43a61689b1514258d11fdfb6203785d94d3b343`
- Added `--docs-only`, which reuses the upstream merge-parent comparison and requires a nonempty documentation-only PR diff. Git pathspecs avoid logging or parsing path names.
- The original group mode delegates to helpers under `WF_CI_SCRIPTS_DIR`. GitHub CI uses the standalone documentation mode.
