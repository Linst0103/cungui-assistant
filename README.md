<div align="center">

# 福建村规入库助手 (cungui)

**把村规入库的机械重复活交给 AI，你只负责规划设计与关键决策。**

简体中文 | [English](README.en.md)

[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square)](https://github.com/Linst0103/cungui-assistant)
[![ArcGIS](https://img.shields.io/badge/ArcGIS%20Desktop-10.1%E2%80%9310.8-2C7BE5?style=flat-square)](#运行环境)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square)](#运行环境)
[![License](https://img.shields.io/badge/License-MIT-2EA44F?style=flat-square)](LICENSE)

由 [Linst0103](https://github.com/Linst0103) 开发与维护 · Windows 原生运行 · 兼容主流 AI Agent

[解决什么痛点](#它能帮你省掉哪些烦人活) · [全流程](#全流程怎么配合) · [交给 AI 安装](#快速开始) · [效果展示](#效果展示) · [运行环境](#运行环境)

</div>

> [!TIP]
> **给 AI Agent**：安装与自检请按 [AI 快速部署](#ai-快速部署)；查看全仓目录与维护契约见 [AGENTS.md](AGENTS.md)。

覆盖福建村庄规划**新编**与**动态维护**全链路——从三调底稿、标准建库、碎面审批到制表、出图与送检组装。**直接告诉 AI 你要做啥，你只需要做关键决策。**

## 它能帮你省掉哪些烦人活

做村规最消耗精力的往往不是画方案，而是方案一调就得重来一遍的入库返工。本工具把这些机械环节全部自动化，严格对齐福建村庄规划入库标准：

| 平时最烦的环节 | 以前怎么折腾 | 交给 AI 之后 |
|---|---|---|
| **准备规划工作底稿** | 手动对照地类表把三调逐项转成国空地类，再叠三区三线、补字段 | **自动完成三调转基期国空地类并叠加三区三线**，只把必须人工判断的一对多地类留给你 |
| **方案画完后建空间库** | 改一次方案就要重新融合、补村级调查区、逐个核对字段名和编码，稍不留神就过不了质检 | **一键自动建库**，字段结构、图层规范与编码取值严格对齐质检口径，省去繁琐的机械操作 |
| **处理小于 16 ㎡ 碎面** | 守在 ArcMap 前一个一个定位碎面、分析相邻地类、手动融合，耗时又枯燥 | **无需打开 ArcMap 逐块核对**，默认按规则给出处理方案，你只需在直观的离线工作台上逐块审批——**甚至不用坐在装有 ArcMap 的电脑前** |
| **根据空间库做规划表格** | 反复导出面积统计、手工算表、往模板里填数，一改图就得重算一遍，极易出错 | **根据空间库一键生成/更新规划表格**，顺手做空间库与表格库一致性预检，提前暴露问题 |
| **动态维护与批量出图** | 改线后要核查永农/红线有没有动、重出标准三图，还要手动拼前后对比图 | **自动核查管控边界原位变化**，按模板批量直出综合规划图、管控边界图、现状图与维护前后对比图 |
| **临近送检整理成果包** | 对着目录规范手动建文件夹、拷库、核对缺件，生怕漏文件或多塞了临时文件 | **自动组装标准送检目录并做结构终检**，直接交付干净成果包供官方质检 |

项目做到一半也能直接接入——只需把数据位置、当前做到哪一步、想处理哪一环直接告诉 AI 就行。

## 全流程怎么配合

无论**新编**还是**动态维护**，都遵循同一条分工原则：把重复计算、建库、制表、出图与组装交给 AI，规划师只负责方案设计、关键拍板与最终官方质检。

![福建村庄规划入库全流程与人机分工](assets/workflow-zh.svg)

- 任一环节后如需局部调整方案、补设施点或改人口，直接告诉 AI，只重跑受影响的最小下游步骤，无需从头返工。

## 快速开始

**请选择支持本机文件访问和命令执行的 AI Agent**。使用随包助手还需支持加载 Skill。
可选用 **WorkBuddy**、**豆包工作**、**千问办公**、**Cursor**、**Claude Code**、**Codex** 等，具体启用方式以客户端为准。

**只需要把下面这段话直接发给AI：**

```text
请阅读 https://github.com/Linst0103/cungui-assistant 的 README，按「AI 快速部署」帮我安装福建村规入库助手（先和我确认安装位置）。装好后检查本机环境，告诉我能做什么、还缺什么。
```

若客户端提示重新激活 Skill，在同一专用工作区新开对话，发送：

```text
请用福建村规入库助手核对版本并检查本机环境，告诉我能做什么、还缺什么。
```

环境自检完成后，就可以直接开始干活，例如告诉 AI：
> 「帮我生成规划表格。」

## 效果展示

以下演示基于合成示例村「桃花源」。

### 一句话，让 AI 接手建库与预检

在 ArcMap 里画完方案后，直接告诉 AI「开始建库」。它会自动核对前提、生成标准空间库，并把需要你裁决的碎面整理好交给你。

![AI 一句话建库与审批台交办](assets/showcase-verify.svg)

### 告别 ArcMap 逐块定位：在可视化工作台轻松审碎面

打开离线审批台，逐块查看位置和推荐归属，确认或调整后把决定交给 AI 批量落库。无需打开 ArcMap，也能在平板或另一台电脑上审阅。**页面包含项目图面，请仅通过单位允许的方式传至获授权的设备。**

![碎面可视化审批台双端演示](assets/showcase-workbench.webp)

### 标准三图与动态维护对比图，按模板批量直出

自动套用模板导出综合规划图、管控边界图和现状图，动态维护场景同步生成前后对比图，出图后只需你目视复核即可。

![自动出图演示](assets/showcase-maps.webp)

## 运行环境

- **为什么需要 ArcGIS Desktop 10.x？** 当前福建村规送检要求以个人地理数据库（`.mdb`）提交，因此空间处理依赖 ArcGIS Desktop 10.x（仅安装 ArcGIS Pro 无法运行空间流程）。
- **仅支持 Windows 原生环境**（不支持 macOS、Linux 或 WSL）：

| 组件 | 要求 | 说明 |
|---|---|---|
| 操作系统 | Windows 10 / 11 | 原生 PowerShell 环境 |
| ArcGIS Desktop | `10.1`～`10.8`（32 位 Python 2.7 `arcpy`） | 出图功能需安装 `.NET Support`（ArcObjects） |
| ACE OLEDB 驱动 | Microsoft Access Database Engine | 供制表与核查读写 `.mdb` 表格库 |
| Windows Python 3 | `3.10+` | 出图与对比图功能需安装 `Pillow` |

运行 `.\cli\cungui.cmd doctor` 可一键检查本机环境。

## 数据安全与双区隔离

GIS 计算在本机完成，**无需把原始空间库或表格库上传给 AI 模型**。工具分区存放脱敏摘要与业务明细，随包 Skill 要求 AI 只读取允许的信息。原始收资与已备案成果只读，过程库放在 `_cungui_work` 隔离副本区。写入正式送检目录须由你当次明确授权。

<details>
<summary>查看专用工作区与村项目目录的隔离结构</summary>

```mermaid
flowchart LR
    subgraph WS["专用工作区（跨村复用）"]
        TK["cungui-toolkit/<br/>cli + scripts + workflow_rules<br/>templates + skills"]
        VL["villages/&lt;12位XZQDM&gt;_&lt;村名&gt;/<br/>项目状态.md"]
    end

    subgraph PRJ["外部村项目根（本机数据区）"]
        RAW["原始收资与已备案成果<br/>（原位只读，绝不覆盖）"]
        WORK["_cungui_work/<br/>_inputs + 过程库 + 中间件<br/>（隔离副本，不进送检包）"]
        DELIV["送检目录成果包<br/>（零多余文件，供官方质检）"]
    end

    TK -- "只读引用 / 结构探查" --> RAW
    TK -- "受控写入隔离副本" --> WORK
    WORK -- "assemble 组装终检" --> DELIV
    TK -. "记录参数与阶段状态" .-> VL
```

</details>

## AI 快速部署

AI Agent 按以下两步完成安装与自检（写入本地配置前先向用户确认）：

### 步骤 1：获取、解压与放置 Skill

- **定位已有安装**：优先检查 `<专用工作区根>\cungui-toolkit\cli\cungui.cmd`；未命中时在 `<专用工作区根>` 一级子目录浅查 `*\cli\cungui.cmd`（不扫描全盘，不依赖系统 `PATH`）。
- **优先复用**：找到多份时请用户选定。已有工具包和已激活的 Skill 时直接进入步骤 2；只缺 Skill 时从现有工具包启用。不要自动重装或升级，替换已有工具包前须征得同意。
- **下载发行包**：仅在未安装或用户确认更换版本时，从 [Releases](https://github.com/Linst0103/cungui-assistant/releases) 下载对应版本的正式附件 `cungui-assistant-vX.Y.Z.zip` 与 `SHA256SUMS.txt`，不要改下 GitHub 自动生成的源码包。核对正式 ZIP 的 SHA-256，一致后再解压；若缺少正式附件、下载失败或哈希不匹配，立即停止并向用户说明，不要尝试其他安装包。Windows PowerShell 中请使用 `Invoke-WebRequest -Uri <URL> -OutFile <本地临时zip>` 或 `curl.exe -L -o <本地临时zip> <URL>`。
- **防嵌套解压**：解压到工作区外临时目录，去掉外层壳目录后落位于 `<专用工作区根>\cungui-toolkit\`（确保 `cungui-toolkit\cli\cungui.cmd` 直接存在）。核对 `cli/version.py` 的 `TOOLKIT_VERSION` 与包内 `skills/fujian-cungui-assistant/SKILL.md` 的 `metadata.version` 一致。
- **启用同版 Skill**：按当前客户端的项目级 Skill 目录约定（见下方手动安装表），将 `cungui-toolkit\skills\fujian-cungui-assistant` 整目录复制到工作区对应位置（已有旧副本先确认再覆盖）。复制完成后提示用户在同一个专用工作区新开对话并发送第二段口令。

### 步骤 2：核对版本与本机环境

1. 读取当前**已激活** Skill 的 `metadata.version`（若尚未激活，请用户确认已打开正确工作区并新开对话）。
2. 在 PowerShell 中逐条执行只读核对（将路径和版本号替换为实际值）：
   ```powershell
   $ws = 'D:\CunguiWorkspace'
   $cli = 'D:\CunguiWorkspace\cungui-toolkit\cli\cungui.cmd'
   $active = '0.1.0'
   & $cli workspace status --workspace $ws --expect-version $active
   & $cli doctor
   ```
   - `workspace status` 返回 `patch_diff` 时提示补丁版本差异，可继续；返回 `incompatible` 或 `toolkit_missing`（退出码 `2`）时停下，请用户对齐版本或确认安装位置。
   - `doctor` 报 `rules_modified: yes` 时提示用户核实 `workflow_rules/` 是否被改动；缺 Pillow 等依赖需先征得同意再安装。
3. 汇报已核对版本、可用环节与缺失依赖；需要为具体村庄建档时再按序调用：
   - `& $cli workspace init --workspace $ws`（缺 `villages` 目录时）
   - `& $cli workspace state-init --workspace $ws --village-code <12位码> --village-name <村名> --project-type <NORMAL|UPDATE>`
   - `& $cli workspace inspect-schema --path "<库绝对路径>"`（只读查看外部库图层与字段名）

业务执行期按已激活的 `fujian-cungui-assistant` `SKILL.md` 路由 `references/`；命令行能力与参数随时可查 `& $cli capabilities --json` 与 `& $cli <命令> --help`。

## 手动安装与进阶参考

<details>
<summary>离线解压与主流 AI Agent Skill 目录一览</summary>

1. 从 [Releases](https://github.com/Linst0103/cungui-assistant/releases) 下载正式附件 `cungui-assistant-v0.1.0.zip` 和 `SHA256SUMS.txt`，不要选 GitHub 自动生成的源码包。核对 SHA-256 一致后，在 ZIP 属性中勾选「解除锁定」（或运行 `Unblock-File .\cungui-assistant-v0.1.0.zip`）。
2. 解压至专用工作区（如 `D:\CunguiWorkspace\`），去掉外层版本目录，使入口位于 `D:\CunguiWorkspace\cungui-toolkit\cli\cungui.cmd`。升级新版时只替换 `cungui-toolkit\`，勿覆盖 `villages\`。
3. 将 `cungui-toolkit\skills\fujian-cungui-assistant\` 整目录复制到所用客户端对应的项目级 Skill 目录（或在客户端设置中导入该 Skill 文件夹），重启对话即可：

| 是否兼容 | 落位示例 |
|---|---|
| 兼容 `.agents` 通用标准 | `<工作区>\.agents\skills\fujian-cungui-assistant\` |
| 不兼容（以 WorkBuddy 为例，具体落位以所用 Agent 产品为准） | `<工作区>\.workbuddy\skills\fujian-cungui-assistant\` |

</details>

<details>
<summary>展开查看 11 个主命令一览表</summary>

在工具包根目录通过 `.\cli\cungui.cmd <命令> [参数]` 调用（另有只读自省入口 `.\cli\cungui.cmd capabilities --json`）：

| 命令 | 用途 |
|---|---|
| `workspace` | 工作区版本核对、初始化建档与只读探查外部库结构名 |
| `doctor` | 本机环境前提只读自检 |
| `draft` | 工作底稿流水线（三调转地类、三区三线叠加、规划字段初始化） |
| `build` | 标准空间建库（管控分类、融合、村级调查区、标准化入库与补设施点） |
| `maint-probe` | 动态维护管控边界原位守恒与留白压占探测 |
| `clean` | 碎面处理（方案生成 `plan`、离线审批台 `workbench`、落库 `apply` 与管控复核 `verify`） |
| `tables` | 根据空间库一键生成/更新规划表格 |
| `verify` | 空间库与表格库机器一致性预检 |
| `map-export` | 综合规划图、管控边界图、现状图模板出图（支持自备底图与维护年月） |
| `map-compare` | 动态维护前后对比图拼版 |
| `assemble` | 送检成果目录组装与结构终检 |

</details>

<details>
<summary>常见问题排查（Troubleshooting）</summary>

1. **未探测到 ArcGIS Python 2.7 或 Python 3**：分别设置环境变量 `CUNGUI_ARCGIS_PYTHON`（指向 `ArcGIS10.x\python.exe`）或 `CUNGUI_PYTHON`（Windows 命令行调用 `python` 而非 `python3`）后重跑 `.\cli\cungui.cmd doctor`。
2. **临时目录含中文路径导致 ArcGIS 报错**：设置 `CUNGUI_ASCII_TEMP=D:\Temp\cungui_scratch`（确保目录存在且可写）；命令行路径参数须使用完整 Windows 盘符或 UNC 绝对路径。
3. **ACE OLEDB 读写 `.mdb` 失败**：安装与 PowerShell 位数一致的 Microsoft Access Database Engine 驱动。
4. **ArcMap 占用文件锁导致建库或出图失败**：保存并关闭 ArcMap 释放 `.gdb`/`.mdb` 锁文件后再重试。

</details>

## 安全使用与防泄密须知

1. **防泄密与 AI 数据边界**：目录分区不能代替系统权限控制。按默认流程，AI 仅需接触文件路径、名称、图层/字段名及脱敏摘要，不读取空间库与表格库内部的具体数据。使用云端模型时，进入对话上下文的信息可能传至外部服务器，请按单位保密要求使用，切勿在对话中直接拖入、粘贴涉密文件，也不要让 AI 读取库内矢量几何坐标、涉密空间数据、三调或三区三线要素明细、真实项目属性表及私有明细。若因用户自行让 AI 读取涉密或敏感数据导致外泄，后果由用户自行承担。
2. **AI 行为概率性与原稿备份**：AI Agent 的判断与执行具有概率性，存在误解指令、误改或误删本地文件的风险。虽然本工具已通过只读引用、`_cungui_work` 副本隔离与关键节点人工确认机制提供保护，但仍无法替代人工备份。使用前请务必对原始收资、已备案成果及重要阶段稿做好独立备份，切勿让 AI 直接对重要数据原稿执行不可逆修改或删除；因未备份或直接操作原稿导致的数据损失，由用户自行承担。
3. **GitHub Issues 严禁上传真实业务数据**：欢迎通过 GitHub Issues 反馈环境兼容、脚本缺陷或规则建议，但**严禁上传**真实村庄的 `.gdb`、`.mdb`、`.mxd`、`.shp`、CAD 图纸或成果包，也不要粘贴真实村名、12 位行政区代码、坐标与内部路径；仅附 `.\cli\cungui.cmd doctor` 与报错命令的脱敏摘要、工具版本及 ArcGIS 版本。如遇安全隐患或误传敏感信息，请勿在公开 Issue 讨论，按 [SECURITY.md](SECURITY.md) 通过私密通道联系维护者。

## 许可与免责声明

- **开源许可**：本仓原创代码、文档、模板、Skill 及依据公开标准自建的 `workflow_rules/` 均按 **MIT License** 开源，详见 [LICENSE](LICENSE)。
- **第三方组件与商标**：离线审批台内嵌 Leaflet 1.9.4（BSD 2-Clause），详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。ArcGIS Desktop、ACE OLEDB 与 Pillow 为本机运行依赖，不随包分发。文中提及的第三方产品名称与商标归各自权利人所有，与本项目无隶属或背书关系。
- **非官方声明**：本项目为个人开源辅助工具，与主管部门及任何官方质检软件开发方无隶属、授权或背书关系；涉及的规范口径与最终质检结论，请以官方现行质检标准为准。
- **变更记录**：详见 [CHANGELOG.md](CHANGELOG.md)。
