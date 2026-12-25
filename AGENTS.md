# Workro repository instructions

- Follow the task scope and repository instructions. Preserve other contributors' changes and surface conflicts that block the task.
- Review affected entry points and reuse existing interfaces. Keep changes focused and handle failures that could leave state inconsistent.
- Validate untrusted inputs and keep access within the task's authorization. Keep credentials and private environment details out of code, fixtures, and reports.
- Exercise affected behavior through its normal entry points. Use deterministic fixtures and report what changed, which checks ran, and any verification gaps.
- Read `docs/SECURITY.md` for what the engine protects against, the guards no change may loosen, and the rules for every change.

## Entry point (`workro go`)

- `workro go` carries one requirement sentence through to an open PR for a product repository; for the workflow repository itself it goes on to wait for the signature, merge, and deploy to the configured hosts. Run `workro go "<requirement>" --repo owner/name`, with optional `--risk` (`small`, `normal` by default, or `high`). Resume the same run with `workro go --resume <run-id>`; `--resume` cannot be combined with a requirement or `--repo`. `bin/workro-run` remains the entry for an already-split task.
- A caller outside an Orca session is handed off to one and the run continues there; a caller already inside an Orca session stays in that session.
- The product bot still does two things itself: it supplies the requirement sentence and performs real-machine acceptance (neither duty moves onto Workro). Its existing duties remain in place, including running its own checks and merging the product-repo PR.
