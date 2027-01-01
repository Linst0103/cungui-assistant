# scripts/AGENTS.md —— 公开脚本内部架构与修改边界

顶层命令面（11 个原子命令）、路径护栏、五态结果块与字节冻结资产见仓库根目录 [`AGENTS.md`](../AGENTS.md)。本文件仅补充目录列表和 `--help` 看不出来的内部跨进程边界、运行时约束与改动验收判据。

## 1. 三运行时跨进程调用链

本目录所有公开命令均经 `cli/cungui.cmd` -> `cli/cungui.py` 进入 Python 3.10+ 入口脚本，再按能力边界把底层操作委派给两类独立子进程：

1. **Python 3.10+ 编排与规则层**：解析 CLI 参数、做路径与写保护前置检查、加载 `workflow_rules/`、生成 UTF-8 JSON 作业文件、消费子进程输出并经 `result_block.py` 写出五态结果块（受控运行目录下原子落盘 `<run_dir>/_agent/result.json`）。
2. **ArcGIS Desktop Python 2.7 worker 层**：经 `host_env.py` 解析 `--arcgis-python` / `CUNGUI_ARCGIS_PYTHON` 启动，执行 `arcpy` 空间操作、建库、碎面处理与出图；所有含中文路径或业务参数的输入一律走 UTF-8 JSON 作业文件，不靠命令行代码页传参。
3. **Windows PowerShell 纯 ASCII 辅助层**：经 `powershell.exe` 调用 ACE OLEDB 读写 `.mdb` 或调 ArcObjects COM 操作 `.mxd` 版面，同样通过 UTF-8 JSON 文件交换数据。

错误归属分层：前置条件/参数/写保护/机器硬门失败退 `2`，子进程或执行异常且确认未写退 `3`，人工裁决停点退 `4`，写入状态未认证退 `5`（详见根 `AGENTS.md` §2）。

## 2. 精确运行时兼容边界

改脚本前先确认目标文件落入哪一类运行时边界；跨边界引入高版本语法或非 ASCII 字节会在真实宿主静默失败或直接崩溃：

- **直接依赖 `arcpy` 的脚本（必须保持 Python 2.7 兼容）**：
  - 全部 `arcpy_*.py` 作业脚本；
  - `arcmap_export_p3.py`、`sr_frame.py`、`workbench_display_worker.py`。
- **被 Python 2.7 worker 传递导入的共享模块（必须保持 Python 2.7 / 3 双兼容）**：
  - `draft_field_rules.py`、`geometry_identity.py`、`r07_classify.py`、`sliver_plan.py`、`sliver_rules.py`。
  - 双兼容模块与 `arcpy` 脚本**严禁使用** f-string、类型注解、`pathlib`、`os.makedirs(..., exist_ok=True)` 等 Python 3 专属语法或 API；若新增被 Py2.7 脚本 `import` 的共享模块，须同步纳入本节。
- **PowerShell 辅助脚本（必须 100% 纯 ASCII，全部字节 `< 128`）**：
  - `adodb_mdb.ps1`、`arcmap_layout_p3.ps1`、`arcmap_template_edit.ps1`。
  - 中文提示、路径与数据一律走 UTF-8 JSON 文件，禁止在 `.ps1` 源码或注释中写入非 ASCII 字符。
- **其余 `.py` 文件**：运行于 Windows 原生 Python 3.10+。

## 3. 功能域与外部资源耦合点

具体脚本清单以目录内容与 `cli/cungui.py` 路由表为准，不在此重复枚举。各功能域的入口前缀与强耦合外部资源如下：

- **工作区与宿主探测**（`doctor` / `workspace`）：`check_environment.py`、`workspace.py`、`host_env.py` -> 耦合 `templates/state/项目状态模板.md` 与 `manifest.json`。
- **空间底稿与标准建库**（`draft` / `build`）：`draft.py`、`build.py` 及 `arcpy_t*` / `initialize_*` -> 耦合 `workflow_rules/`（底稿字段契约、三区三线切分标识契约与 `R08_R09` 规则）。
- **碎面处理与审批工作台**（`clean`）：`clean.py`、`sliver_*`、`geometry_identity.py`、`review_*`、`workbench_*` -> 耦合 `templates/workbench/` 与 `templates/frame/`。
- **规划表格与规则加载**（`tables`）：`generate_planning_tables.py` 与 `*_rules.py` -> 只读 `workflow_rules/`，严禁写改标准规则或绕过 MD5 锁。
- **整库质检与送检组装**（`verify` / `assemble`）：`verify_database_pair.py`、`assemble_*.py`、`adodb_mdb.ps1` -> 依赖 `workflow_rules/`（其中 `assemble --from-template` 读取用户传入的标准结构模板）。
- **自动出图与对比拼版**（`maps`）：`export_maps.py`、`arcmap_*` -> 耦合 `templates/map/`（含 `contract.json` 与三张 ArcGIS 10.1 兼容 `.mxd`）。
- **公共基础设施**：`result_block.py`、`privacy.py`、`fs_publish.py` -> 所有公开命令共用，改动须保证双视图 `--json` 同义与 `_agent/`/`_private/` 物理分区不被破坏。

## 4. 改动脚本后的完成判据

公开包不随附自动化 `tests/` 套件。修改或新增本目录脚本后，须在隔离副本中逐项通过以下核验才算完成：

1. **语法与编码硬核验**：
   - Python 3 文件经 `python -m py_compile <文件>` 通过；
   - 凡触及 §2 的 Python 2.7 / 双兼容脚本，经 ArcGIS Python 2.7（`<arcgis_python> -m py_compile <文件>`）通过；
   - 凡触及 `.ps1` 文件，核验全部字节 `< 128`（纯 ASCII）；
   - 全部 `.py`/`.md`/`.json` 为 UTF-8 无 BOM、纯 LF。
2. **CLI 契约与环境复查**：
   - `cli\cungui.cmd capabilities --json` 退出 `0`，若改动了路径或写目标参数，已同步对齐 `cli/cungui.py` 与 `cli/path_options.py`；
   - `cli\cungui.cmd doctor` 退出 `0`（注意：`manifest.json` 报告 `local_modified` 属预期告警，但不得出现 `rules_modified: yes` 或结构硬拒）。
3. **受控合成实测**：在仓库外临时目录用合成夹具实跑受影响子命令，核验退出码、结果块七键完整、`_private/` 未泄露到 stdout 或 `_agent/`，且零写入仓库内目录。
