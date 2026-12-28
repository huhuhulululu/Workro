# 验收命令缺少 PYTHONPATH=src，无法在允许写入清单内通过验收

## 事实与阻断原因

本任务的 9 条验收命令中，仅第 1 条带有 `PYTHONPATH=src`：

1. `PYTHONPATH=src python3 -B -m unittest tests.test_boundary`（通过）
2. `python3 scripts/leak_scan.py`（通过）
3. `python3 -B -m unittest tests.test_s9_rework_writer_fallback`（失败：`ModuleNotFoundError: No module named 'workro'`）
4. `python3 -B -m unittest tests.test_s9_rework_family`（失败：`ModuleNotFoundError: No module named 'workro'`）
5. `python3 -B -m unittest tests.test_rework_seat_wait`（失败：`ModuleNotFoundError: No module named 'workro'`）
6. `python3 -B -m unittest tests.test_rework_claude_first`（失败：`ModuleNotFoundError: No module named 'workro'`）
7. `python3 -B -m unittest tests.test_s9_host_occupancy`（失败：`ModuleNotFoundError: No module named 'workro'`）
8. `python3 -B -m unittest tests.test_entry_sweep_outage`（失败：`ModuleNotFoundError: No module named 'workro'`）
9. `python3 -B -m unittest tests.test_boundary`（失败：`ModuleNotFoundError: No module named 'workro'`）

原因如下：

- 本仓库采用 `src/` 布局（包路径在 `src/workro`，`pyproject.toml` 仅含元数据且验收隔离检出中未安装该包），本地复验执行环境（`accept_remote.py` / `accept_core.py`）会剥离继承的 `PYTHONPATH`，仅应用单条命令自身的前缀环境变量。
- 第 3–9 条命令在主干基线 `05a19d6b` 与本任务第一轮提交 `5b68e6ae` 上均在导入阶段即报 `ModuleNotFoundError: No module named 'workro'`，与本任务代码改动无关。
- 该问题**无法**在当前「允许写入的文件」清单内解决：即使在清单内的 5 个测试文件中修改 `sys.path`，第 6 条（`tests.test_rework_claude_first`）与第 9 条（`tests.test_boundary`）在触发 `ModuleNotFoundError` 前仅导入 `tests/__init__.py`、`tests/test_rework_claude_first.py`、`tests/test_s9_peer_writer.py`、`tests/_helpers_cli_run.py`、`tests/test_boundary.py`、`tests/_helpers_readings_boundary.py`，均不在允许写入的文件清单中；修改清单外文件会违反改动范围约束。

## 已完成的核查

基线提交 `5b68e6ae90969103e4d1b7089c4bc735d1c65d7e` 已包含本任务的全部源码与测试改动（仅改动允许清单内 6 个文件，`bin/workro-run` 为 379 行）。补上 `PYTHONPATH=src` 逐条复跑后，全部测试均通过：

- `PYTHONPATH=src python3 -B -m unittest tests.test_boundary`：21 tests OK
- `python3 scripts/leak_scan.py`：exit 0
- `PYTHONPATH=src python3 -B -m unittest tests.test_rework_seat_wait`：8 tests OK
- `PYTHONPATH=src python3 -B -m unittest tests.test_s9_host_occupancy`：62 tests OK
- `PYTHONPATH=src python3 -B -m unittest tests.test_entry_sweep_outage`：66 tests OK
- `PYTHONPATH=src python3 -B -m unittest tests.test_rework_claude_first`：10 tests OK
- `PYTHONPATH=src python3 -B -m unittest tests.test_s9_rework_writer_fallback`：10 tests OK
- `PYTHONPATH=src python3 -B -m unittest tests.test_s9_rework_family`：13 tests OK

## 需要确认的处理方式

请选择以下之一后继续：

1. **方案 A（建议）**：在任务书 / 验收策略中为第 3–9 条 unittest 验收命令补上 `PYTHONPATH=src` 前缀（与第 1 条及 CI 配置一致），然后基于现有改动（`5b68e6ae`）重新验收。
2. **方案 B**：若要求上述 unittest 命令在不带 `PYTHONPATH=src` 时也能直接运行，请将 `tests/__init__.py`（或所需入口文件）加入允许写入的文件清单并说明预期改动。
