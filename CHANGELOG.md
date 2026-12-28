# Changelog

## v0.1.0

- 首次发布福建村规入库助手（Windows 原生入口 `cli\cungui.cmd`）。
- 提供 11 个确定性原子命令：`workspace`、`doctor`、`draft`、`build`、`maint-probe`、`clean`、`tables`、`verify`、`map-export`、`map-compare`、`assemble`；另有顶层只读自省入口 `capabilities --json`，不计入 11 个业务主命令。
- 内置 12 份自建流程、地类代码、质检检查项、目录结构与接口契约（`workflow_rules/`）、ArcGIS `10.1`～`10.3` 兼容三图模板、碎面审批控制台模板、`项目状态模板.md` 及同版 AI Agent Skill（`skills/fujian-cungui-assistant/`）。
- Skill 交付方式：随包交付，由用户在当前 AI Agent 按 `README.md` 的落位示例自行放置后重开对话启用；命令行不探测任何宿主目录，也不提供安装或覆盖命令。
- 结果契约采用五态退出码（`0` / `2` / `3` / `4` / `5`）与七键结果块；运行目录按公开只读脱敏区与私有正文区物理双分区，人用可打开路径只转交不读正文。
- 路径选项白名单与写保护边界：路径选项拒绝缩写，写目标不得指向工具包自身目录、已知送检成果包或标准送检子目录。
- 随包 `manifest.json` 自证交付包成员与哈希，`doctor` 按 `official` / `local_modified` / `rules_modified` 三态如实告警；`workflow_rules/` 规则资产变动属强红灯，只告警不阻断，须人工确认。
- 机器自检与官方质检分界：本包负责固化空间处理、表格生成、出图与机器自检；正式送检仍以官方质检标准为准，保留例外说明由设计人员据实填报。
