# AGENTS.md —— 公开工具包维护者指南

帮助设计师安装或自检时，先读 [README 的 AI 快速部署](README.md#ai-快速部署)。已启用助手并开始村庄业务时，使用当前实际激活的 `fujian-cungui-assistant`，按 `SKILL.md` 路由查阅业务参考。

以下内容面向代码和规则维护者，规定仓库结构、命令行接口、Windows 原生执行、冻结资产和数据安全边界。规划设计人员通过自然语言指挥助手，无需直接操作 CLI。

## 仓库目录总览

公开工具包根目录采用扁平结构，各目录职责与修改边界如下：

```text
cungui-toolkit/
├── cli/                                 # 统一命令入口与路径/写保护护栏（cungui.cmd 字节冻结）
│   ├── cungui.cmd                       # Windows 入口批处理（-text 冻结，严禁改行尾）
│   ├── cungui.py                        # 11 个公开命令与 capabilities --json 路由分发
│   ├── path_options.py                  # PATH_OPTIONS / WRITE_PATH_OPTIONS 唯一元数据来源
│   └── version.py                       # TOOLKIT_VERSION（须与 SKILL.md 版本严格一致）
├── scripts/                             # Python 3 编排脚本、ArcGIS Py2.7 worker 与纯 ASCII .ps1
│   └── AGENTS.md                        # 三运行时调用链、Py2.7 兼容名单与改动验收判据
├── workflow_rules/                      # 12 份官方标准图层快照、地类映射与接口契约（MD5 锁定，禁擅改）
├── templates/                           # 随包静态模板资产（运行时只读）
│   ├── map/                             # 标准三图 10.x 兼容 .mxd、demo.mdb 图例载体与 contract.json
│   ├── workbench/                       # 离线碎面审批台静态页与内嵌 Leaflet 1.9.4
│   ├── frame/                           # 审批台外框静态资产
│   ├── schema_xml/                      # 标准空间库/表格库结构模板（schema_templates.canonical.json）
│   └── state/                           # 村庄进度档模板（项目状态模板.md）
├── skills/fujian-cungui-assistant/      # 随包交付的纯文本 Skill 源（SKILL.md + references/*.md）
├── assets/                              # README 展示图（不纳入 manifest.json 校验）
├── .github/                             # GitHub Issue 表单模板（不纳入 manifest.json 校验）
├── manifest.json                        # 包内受管文件 SHA-256 清单（供 doctor 三态完整性校验）
└── README.md / README.en.md / AGENTS.md / CHANGELOG.md / SECURITY.md / LICENSE / THIRD_PARTY_NOTICES.md
```

## 1. 公开命令面（11 个原子命令）与路径护栏

所有能力经 `cli/cungui.cmd` -> `cli/cungui.py` 统一分发，命令集合精确为以下 11 个：

- `workspace`（`scripts/workspace.py`）：`status` / `init` / `state-init` / `inspect-schema`
- `doctor`（`scripts/check_environment.py`）：本机环境前提只读自检
- `draft`（`scripts/draft.py`）：工作底稿流水线与单步动作
- `build`（`scripts/build.py`）：规划成果生成与空间建库
- `maint-probe`（`scripts/maint_probe.py`）：动态维护原位置守恒只读核查
- `clean`（`scripts/clean.py`）：碎面处理与管控终态独立复核
- `tables`（`scripts/generate_planning_tables.py`）：规划表格试算、新建、备份更新与近期项目代填
- `verify`（`scripts/verify_database_pair.py`）：整库只读机器检查
- `map-export`（`scripts/export_maps.py`）：标准三图出图
- `map-compare`（`scripts/compose_compare_figure.py`）：动态维护前后对比图拼版
- `assemble`（`scripts/assemble_delivery.py`）：送检目录组装与目录规范终检

另有顶层只读自省入口 `cli/cungui.cmd capabilities --json`：只做反射，不调用任何业务 `main()`、不探测宿主，输出 `version`、`exit_codes` 与各公开命令的动作、选项名与写属性。它不计入 11 个业务主命令，也不是每次必跑。

**路径选项与写目标护栏**（唯一元数据来源 `cli/path_options.py`）：

- `PATH_OPTIONS` 是路径选项白名单：入口只认完整选项名，**拒绝缩写**（任何会被业务解析器当作完整路径选项前缀的名字一律退 `2`，说明只写 stderr、不出结果块）。
- 路径值须是完整 Windows 盘符或 UNC 绝对路径；相对路径、盘符相对路径、8.3 短名与无法确认真实身份的联接/符号链接都按无法安全判定处理；扩展路径只认 \\?\ 盘符与 \\?\UNC 两种合法写法。
- `WRITE_PATH_OPTIONS` 只登记**实际写目标**，读取路径不进这张表：例如 `tables --input-json`、`clean --workbench-dir`、`assemble --from-template/--table-mdb/--database-mdb`、`workspace --path`、`doctor --template-dir`、`build --input-db` 都只是被读取的输入，照样受缩写拒绝与路径语法约束，但不做写保护判定。
- 写保护拒绝三类目标：工具包自身目录、已知送检成果包目录、绕过 `assemble` 直写的 `1.`～`6.` 标准送检子目录。命中或无法确认时退 `2`、`code: preflight`、`written: no`，不写任何文件。
- 写目标按实际动作收窄：`workspace` 只有 `init` / `state-init` 会写 `<workspace>\villages`，`status` 与 `inspect-schema` 零写目标；`assemble --check-only` 时 `--target` 只是被扫描的既有目录；`tables --no-write` 时 `--table-db` 不算写目标（试算仍要写 `--report-dir`）。

新增或修改命令参数时，必须同步保持 `cli/cungui.py` 与 `cli/path_options.py` 对齐。

**三层分工（CLI／Skill／references）**：CLI 负责能做什么、何时能做、参数、退出码与可跑示例，以 `cungui.cmd <命令> --help` 与 `cungui.cmd capabilities --json` 为准；Skill 负责业务路由、安全边界与人判停点；references 负责详细或条件性做法，按事件按需拉取。三层互不抄写：Skill 与 references 不另抄参数表，CLI 也不承担业务话术。

## 2. 五态结果块、退出码契约与退码处置

工具向终端输出的机器可解析结论统一经 `scripts/result_block.py` 生成，遵循以下封闭契约：

- 定界行：首行 `----- cungui result -----`，末行 `----- end -----`；终端输出不超过 30 行。
- 键值对格式：每行 `key: value`，键名仅允许小写 ASCII 字母、数字与下划线（`[a-z0-9_]+`）；值单行原样输出（UTF-8，禁止换行符、不做引号转义）；同一块内键名不重复，与固定键重名的自定义键一律拒绝。
- 公开命令的完整结果块必须带齐七键：`command`、`status`、`exit_code`、`code`、`written`、`summary`、`next_action`；`written` 取值闭集为 `yes` / `no` / `unknown`。
- 五态退出码与 `status` 一一对应：
  - `0` -> `ok`（正常完成）
  - `2` -> `blocked`（前置条件、参数校验、写保护或机器 gate 不通过）
  - `3` -> `error`（执行异常且确认未写）
  - `4` -> `decision_required`（需人工业务裁决或审批续审）
  - `5` -> `write_unverified`（已写或写入状态未认证）
- `code` 闭集：`none`、`preflight`、`blocked`、`selfcheck`、`gate`、`exec`、`decision_required`、`unknown`。
- 双视图同义：公开命令可加 `--json`，此时 stdout 只输出**一个** JSON 对象，键与文本块完全相同；`--json` 只认 `--` 之前的纯布尔开关，出现两次或带显式值时退 `2` 且只写 stderr。
- 命令行用法错误（未知命令、选项写错、缺必填参数）退 `2`，说明只写 stderr，**没有结果块**；`capabilities --json` 的能力清单是独立 JSON，不与业务结果块混用。

改动任何命令的输出或异常分支时，不得破坏退出码语义、吞掉非零退出码或输出不完整结果块。

**按退码处置**（不凭 `summary` 猜码）：

- `0 ok`：看本步的完成标志（如 `stage_complete`、`delivery_complete`、`advisory`），退 `0` 不等于官方质检通过或交付完结。
- `2 blocked`：修前提后重跑；`code: preflight` 是开工前提不满足，`code: gate` 是数据或规则硬门未过。
- `3 error`：只在**确认未写或已干净恢复**（`written: no`）时，排障并获明确确认后再跑；没有自动重放。
- `4 decision_required`：`written: no` 是零写停点，等人工裁决；`written: yes` 只出现在受控中间稿且未完结（`stage_complete: no`），留在同段续审，不转段、不进下游。
- `5 write_unverified`：`written: unknown` 或 `yes` 都保留现场，报出目标与实际备份，**严禁重放原写入**、不换目录绕开、不自动用备份覆盖恢复。

## 3. Windows 原生执行准则

- **Windows-only 运行基线**：入口为 `cli\cungui.cmd`，不维护跨平台旁路实现；所有接收文件路径的 CLI 选项须接受完整 Windows 盘符或 UNC 绝对路径。
- **解释器约定**：Windows Python 3 一律调用 `python`（禁止在脚本或文档中写成 `python3`，以免命中系统占位程序）；ArcGIS Desktop `10.1`～`10.8` 附带的 Python 2.7 经 `--arcgis-python` 或环境变量 `CUNGUI_ARCGIS_PYTHON` 指定。
- **跨进程传参**：向 `.ps1` 或 Python 2.7 worker 传递含中文路径或中文参数时，一律通过 UTF-8 JSON 作业文件传递，不依赖命令行代码页或环境变量强转。
- **编码与行尾**：`.py`、`.md`、`.json` 文件统一使用 UTF-8 无 BOM 与纯 LF（`\n`）；`.md` 文件禁止使用 Unicode 智能引号。
- **本文件大小**：部分客户端对项目级指令文件按 32 KiB 截断超限内容，本文件按磁盘字节计须 ≤ 32768；增补内容时优先改写既有条目。

**改动 `scripts/` 内部实现或新增 worker 前，先读 [`scripts/AGENTS.md`](scripts/AGENTS.md)**（三运行时跨进程调用链、Python 2.7 兼容边界、功能域与 `templates/` 耦合点、改动验收判据）。

**白盒维护顺序**（公开包不随附自动化 `tests/` 套件，改动后以环境自检与仓外合成夹具验证）：

1. 维护者在**隔离副本**里改普通源码，不动 `workflow_rules/` 与本文件 §4 的冻结资产；
2. 先查帮助与能力：`cli\cungui.cmd <命令> --help` 与 `cli\cungui.cmd capabilities --json`；
3. 用受控合成数据验证，合成件与临时输出都落在包外的临时目录；
4. 复查 `cli\cungui.cmd doctor`，确认改动没有连带破坏环境前提与模板资产。
5. 本村出图模板定制用**外置副本**：`cli\cungui.cmd doctor --template-dir <目录>` 只核指定那一套，`cli\cungui.cmd map-export --template-dir <同一目录>` 指向同一套。

**清单三态告警与结构硬拒要分开看**：包内 `manifest.json` 的 `official` / `local_modified` / `rules_modified` 三态只告警、不改退出码、不阻断；`rules_modified: yes` 会在 `modified_rules` 列出文件名，属强红灯，须人工确认规则是否被改松或来源不明。结构硬拒是另一回事：模板缺三图、契约漏声明、规则加载失败（如结构失配时抛 `RuleError`）都退非零。**禁止为了让检查变绿而改官方标准或重算清单洗白。**

## 4. 严禁修改的字节冻结与官方标准契约

以下资产属于权威标准或跨进程硬约束，未经对应规则/版本升级流程严禁擅自改写：

1. **`cli/cungui.cmd`**：在 `.gitattributes` 中按 `-text` 字节冻结，不得改变字节或行尾。
2. **`workflow_rules/`（12 份标准、代码与接口契约，含 `.json`/`.csv`）**：尤其是 `workflow_rules/标准图层结构快照.json` 与 `workflow_rules/R08_R09_成果生成规则.json` 中的 `factSources.structureSnapshot.md5` 共同锁定当前快照 MD5 指纹；`R08/R09` 规则加载与快照构建等环节强校验二者一致，任何非授权改动都会阻断入库验收。
3. **`scripts/*.ps1`**：所有 PowerShell 脚本（如 `scripts/adodb_mdb.ps1`、`scripts/arcmap_layout_p3.ps1`、`scripts/arcmap_template_edit.ps1`）必须保持 **100% 纯 ASCII**（全部字节 `< 128`），避免 Windows PowerShell 按本地代码页误解析。
4. **`templates/map/*.mxd`**：默认模板 `plan.mxd`、`control.mxd`、`current.mxd` 必须保持 ArcGIS `10.1`～`10.3` 兼容单流格式（可通过 `check_environment.is_mxd_10x_compatible` 核验），禁止用高版本 ArcMap 直接覆盖另存成多流格式。
5. **版本同步**：`cli/version.py` 的 `TOOLKIT_VERSION` 与 `skills/fujian-cungui-assistant/SKILL.md` 的 `metadata.version` 必须严格一致。

## 5. 真实村庄数据零入库底线与读面分区

- 严禁将任何真实村庄的几何、坐标、属性值、表格记录、项目 `.mdb`/`.gdb`/`.mxd`/`.xls` 文件、质检报告或按地类汇总的可反推数据写入或提交到本仓库任何目录。
- 自动化测试与环境自检（`doctor`）只允许使用受控合成夹具，且所有临时输出必须落在本仓库之外的临时目录中。

**读面分区**（`scripts/privacy.py` 与随包 Skill 的 01、04、07 同一口径）：

- 运行目录物理双分区：`<run_dir>/_agent/` 是公开只读脱敏视图（`result.json` 与 `<subcommand>_agent_detail.json`），`<run_dir>/_private/` 的全部正文严禁读取。
- `scripts/privacy.py` 按显式白名单硬投影，不做自由文本识别：只认 null、非布尔整数、布尔、字符串及字符串／整数序列，外加 `checks` 与 `block_candidates` 两个已知容器；异常只取类型名。
- 人用路径只转交：结果块的 `human_open_paths` 原样交给设计人员打开，助手与维护者都不读其正文，也不替人裁剪路径。
- 只有传了受控运行目录的公开出口才会先原子落盘 `<run_dir>/_agent/result.json` 再打 stdout；不传运行目录的只读出口零新增写。**不要承诺每条命令都会落文件。**
