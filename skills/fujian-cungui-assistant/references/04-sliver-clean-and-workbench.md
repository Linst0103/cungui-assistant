# 两段碎面清理、离线审批台与保留例外单

> 覆盖场景：**S5（地类段与管控段碎面处理、离线审批台审阅、同段续审与独立终态复核）**。
> 运行具体命令前，按需先查 `cungui.cmd clean --help`、`cungui.cmd clean plan --help`、`cungui.cmd clean workbench --help`、`cungui.cmd clean apply --help` 与 `cungui.cmd clean verify --help` 核对参数。

## 一、业务背景（Why）

福建省村庄规划入库对空间碎片化设定了硬性业务门槛，碎面清理是进入制表与送检前不可绕过的关卡：
1. **官方质检对 `< 16 平方米` 碎面的双层门槛（`3501` 与 `3503`）**：官方质检 `3501` 要求低于 16 平方米的规划碎面原则上应合并消除，确因现状权属、独立设施或三线边界等原因需保留的，必须由设计人员在质检软件中逐条填报保留例外理由；而 `3503` 更是一级硬错——一旦保留的极小碎面累计超限（`> 1.0 平方米`），官方质检直接硬阻断且**不允许填报保留例外**。
2. **为什么必须严格按照「地类段（`landuse`）→ 管控段（`boundary`）→ 独立复核（`clean verify`）」顺序推进**：管控边界（`GKBJ`）的派生分类与合并归属高度依赖规划地类图斑（`GHDLTB`）与现状地类图斑（`JQDLTB`）的边界落定。只有先将地类段处理至终态完结，再把地类段输出库送入管控段，才能避免地类与管控边界撕裂、并完成台账承接与 `SC-09` 残留核对；最后通过独立只读进程 `clean verify` 对管控段终态做双向验证并生成《质检保留例外填报单》。

---

## 二、两段主序与管控边界派生模式确认（H-06）

### 1. 标准运行入口与目录规则

- **新编（`NORMAL`）**：以「七层标准候选空间库」（`S3_CANDIDATE_DB`）进入地类段，且**固定采用整体重算**（传 `--gkbj-derivation full`）；
- **动态维护（`UPDATE`）**：以确认交回的「维护工作副本」（`WORK_EDIT_DB`）进入地类段，**首次试跑 `cungui.cmd clean plan --stage landuse` 时不传派生模式参数**，由工具先探测事实并交设计人员拍板。
- 每一次调用 `clean plan`、`clean workbench`、`clean apply` 或 `clean verify`，都必须为 `--out-dir` 在 `<外部项目根目录>\_cungui_work\` 下指定**尚未存在的新目录**。

### 2. 动态维护派生模式二选一（H-06）

动态维护首次不带 `--gkbj-derivation` 试跑地类段 `clean plan` 时，命令会停在 **退出码 `4`（`DERIVATION_MODE_REQUIRED`）**，不写入 `plan` 文件，并在结果块给出三项影响**片数**（仅计数，不含具体要素内容）：
- `inherited_deviations`：**本轮输入库（即「维护工作副本」）**中原本就与现行管控派生规则不一致的 `GKBJ` 要素片数（注意：它是维护工作副本的现状统计，切勿误称为原备案库）；
- `full_rewrites`：若选「整体重算」，全村将改写的 `GKBJ` 要素片数；
- `incremental_rewrites`：若选「增量派生」，仅在地类改动区内重算时会改写的 `GKBJ` 要素片数。

向设计人员用规划语言解释两种选择的业务含义（`增量派生` 保留未改动区域原有的管控归属与边界，避免把历史已认可的归属洗掉而多写调整说明；`整体重算` 则全村统一按现行标准规则重新划分管控边界）。

触发 `H-06` 时，向设计人员清晰提出问题/选项并立即结束本回合等待回复，严禁在同一回合代人预选、默认放行或继续调用后续命令。

> 对设计人员说：
> 我刚对您交回的维护工作副本做了碎面处理前的预检查，系统统计出了两项方案各自会影响的管控边界图斑数量：
> - 当前维护工作副本中，原本就与标准派生规则不完全一致的管控图斑共有若干片（已列在上方统计中）；
> - 如果选择「增量派生」，只对本轮地类发生调整的区域重新计算管控边界，未改动区沿用原来的管控归属与几何形状，这样可以少改动未调整地块、减少报审时额外补充调整说明的工作量；
> - 如果选择「整体重算」，则会把全村的管控边界全部按现行规则重新划分一遍，原本保留的特殊归属也会被一并重刷。
> 请您选择本次采用哪种方式：1. 增量派生；2. 整体重算。收到您的确认后，我将按您选定的模式继续完成本段碎面处理。

**退 `4` 目录不可续用**：本次退 `4` 的输出目录里没有生成 `plan` 文件且目录已被创建；收到设计人员选定答复后，必须**另换一个全新的 `--out-dir`**，显式传入选定的 `--gkbj-derivation` 参数重新运行 `clean plan`。

---

## 三、离线审批台交办、回传七项核验与落七列 CSV（H-07）

### 1. 真零块免审 vs 凡有块必开审批台（R-01）

查看 `clean plan` 结果块的 `blocks` 与 `required` 计数，按「本轮实际有没有生效的逐块决定」分三种出口：
- **`blocks == 0`（真零块）**：本段没有可审阅的碎面块，可免开审批台（`R-01`），直接省略 `--decisions` 调用 `cungui.cmd clean apply`；
- **`blocks > 0` 且 `required > 0`（有必答块）**：必答块必须由设计人员逐块答复，缺行即 `stage_complete: no`，工具不会因为传了默认采纳参数就放行；
- **`blocks > 0` 且 `required == 0`（有块无必答）**：**必须先 `clean workbench` 交设计人员看图确认**，并在 `clean apply` 时同时带上 `--workbench-dir`（本轮审批台输出目录）与 `--ack-defaults`（本轮 `plan_fingerprint`，16 位）。原因是 `clean apply` 省略 `--decisions` 仅代表「设计人员看过图面后同意一键采纳默认方案」，绝不代表「跳过审图直接写库」；**严禁在 `blocks > 0` 时绕过 `clean workbench`**。

**判据只看本轮实际生效的逐块决定，不看参数传没传**：省略 `--decisions`、只给表头（或表头加空行）的 CSV、以及逐块行都在但「决定」列留空的 CSV，三者在工具眼里同样是「零有效逐块决定」，全部落进「有块无必答」这一条。只要有一行通过七项核验的有效决定，即落七列 CSV 传 `--decisions`（全部必答已答齐或无必答时不传 `--partial`），此时不需要 `--workbench-dir`/`--ack-defaults`。

**曲边不可呈现的降级（`DISPLAY_GEOMETRY_UNSUPPORTED`）**：`clean workbench` 在原生曲边几何无法在页面呈现时会退 `2`（写前技术阻断，`written: no`），此时**不得**声称「已看过审批台」。真实现场的做法是把该轮 `workbench` 输出目录与 `plan_fingerprint` 交人工核图确认后，仍作 `--workbench-dir`/`--ack-defaults` 使用；工具只认这一种真实失败记录，其它失败一律不受理。

若因未先看图确认触发写前确认门（退 `2`、`code: preflight`、`written: no`），按 CLI 结果块 `next_action` 给出的本轮 16 位指纹与步骤补全后换全新 `--out-dir` 重跑；向设计人员如实说明尚未写任何库，不要把它说成数据错误。

### 2. 交办审批台固定三件套话术（H-07）

调用 `clean workbench` 成功后，向设计人员发出明确的三件套交办信息：
1. **页面绝对路径**：给出结果块 `human_open_paths`（及 `html_path`）指向的本地离线审批台完整路径（位于本轮输出目录 `_private/` 下，压扁直达），请设计人员在本地浏览器打开；
2. **计数摘要与超标预警**：报出本段待审碎面块数（`blocks`）、必答块数（`required`）与跨三线提示数（`sanxian_hints`）；只要结果块（含之前 `plan` 或本次 `workbench`）给出 `sc17_exceeded: yes`，必须在摘要最前醒目警告：`3503` 一级硬错风险——保留的极小碎面累计超过 1.0 平方米且不可填例外，建议在审批台中尽量改判并入；
3. **固定操作指引**：请设计人员逐块核对图面与推荐方案、填写/调整决定后，点击页面左下角「复制结果」按钮，并将完整文本原样粘贴回本对话。

命中 `H-07` 时，向设计人员清晰提出问题/选项并立即结束本回合等待回复，严禁在同一回合代人预选、默认放行或继续调用后续命令。

> 对设计人员说：
> 本段的碎面离线审批台已经为您生成好了，请按下面三步核对并回传结果：
> 1. 请用浏览器打开我发给您的离线审批页面文件（上方已列出完整路径）；
> 2. 本段共有上方摘要中列出的待审碎面块数、必答块数及涉及三线的提示块数（若上方已提示累计保留面积超过 1.0 平方米的极小碎面预警，送检官方质检会直接报错且不能填例外，强烈建议您把相关极小碎面改判为并入）；
> 3. 请在网页里逐块核对后，点击页面上的「复制结果」按钮，把复制到的完整文本直接粘贴发给我即可。

### 3. 回传七项核验（唯一基准源 `workbench_agent_detail.json`）

收到设计人员贴回的「复制结果」全文后，**严禁读取 `碎面处理_plan_*.json`、`display.json`、`review-workbench.html`、`执行核对.json` 或 `碎面处理台账.csv`**；**应仅读取 `clean workbench` 结果块 `detail_json` 指向的、位于本轮输出目录 `_agent/` 下的 `workbench_agent_detail.json`**（取出 `stamp`、`plan_filename`、`plan_fingerprint`、`layers`、`block_candidates`）执行七项硬核验，并同源核对 `required` 与 `sc17_exceeded`：

回传文本结构约定：第 1 行为请求提示句，第 2 行为 `方案：<plan_filename>`，第 3 行为固定表头 `运行戳,层,块号,决定,并入对象,理由,计划指纹`，第 4 行起为数据行。逐项核验如下：
1. **方案文件名与指纹一致**：第 2 行的方案文件名必须与 `plan_filename` 一致，且所有数据行第 7 列 `计划指纹` 必须等于 `plan_fingerprint`（16 位）；
2. **运行戳一致**：所有数据行第 1 列 `运行戳` 必须等于 `stamp`；
3. **层与块号合法**：所有数据行第 2 列 `层` 必须在 `layers` 列表内，第 3 列 `块号`（`B##`）必须在 `block_candidates` 键集合内；
4. **决定值域合法**：第 4 列 `决定` 只能取 `保留` 或 `并入`；
5. **目标与决定自洽**：`决定` 为 `保留` 时，第 5 列 `并入对象` 必须为空；`决定` 为 `并入` 时，`并入对象` 必须非空且严格属于 `block_candidates[块号]` 内的合法候选编号（`N##`）；
6. **块号零重复**：同一个 `块号` 在整份回传中至多出现一行；
7. **理由原样保真**：第 6 列 `理由` 为选填，必须原样保留设计人员填写内容，严禁擅自增删或改写。

**核验不通过的处理（`H-07`）**：以上 ①～⑦ 只要有任意一条不满足（或疑似漏行、粘贴截断、张冠李戴旧页面），**严禁自行修补、猜填或改写**；应立即告知设计人员哪一项核对不符，向设计人员清晰提出问题/选项并立即结束本回合等待回复，严禁在同一回合代人预选、默认放行或继续调用后续命令。

> 对设计人员说：
> 您刚才发回来的审批结果和我手里这轮的方案核对不上（具体是哪一行或哪一项不符已写在上面），为了防止错改库我不能替您猜填。
> 请您回到刚才打开的那张离线审批网页，再次点击「复制结果」按钮，把完整文本重新发给我一次（请确认没有漏掉前面的表头或最后几行）。

**核验全通过的落盘动作与互斥三态（对照 `workbench_agent_detail.json` 中的 `required` 块号列表判定是否缺必答行）**：
- **态 A（未授权缺必答行）**：回传缺少 `required` 列表中的任一必答块且设计人员未明确授权分轮部分落库 → 按 `H-07` 停机拒收、不调 `clean apply`（CLI 亦已加装默认写前拒收硬门，未传 `--partial` 调 `apply` 会写前退 `4`、`written: no`），向设计人员清晰提出问题/选项并立即结束本回合等待回复（询问是补齐全部必答块，还是显式授权分轮部分落库），严禁在同一回合代人预选、默认放行或继续调用后续命令；
- **态 B（设计人员明确授权分轮部分落库）**：设计人员明确授权先落已答块、其余下轮续审，且回传包含至少 1 条通过 ①～⑦ 核验的数据行 → 剥离前两行，从第 3 行表头 `运行戳,层,块号,决定,并入对象,理由,计划指纹` 起，以 UTF-8 无 BOM 编码**将所有已答行逐条落盘**为七列决定文件（`<外部项目根目录>\_cungui_work\_inputs\decisions_<stage>_<stamp>.csv`），传 `--decisions` **并显式加 `--partial`** 调用 `cungui.cmd clean apply`（未获当轮明确授权严禁擅自传 `--partial`），未答块留空交由 CLI 返回 `stage_complete: no` 进入同段续审；**只要存在有效数据行，严禁省略 `--decisions`**；
- **态 C（全采默认无数据行）**：第 3 行表头下方确无任何数据行（设计人员审图后明确确认全部按规则默认采纳）→ 省略 `--decisions`，但**必须**同时传入 `--workbench-dir <本轮 workbench 输出目录>` 与 `--ack-defaults <本轮 workbench_agent_detail.json 里的 plan_fingerprint>` 再调用 `cungui.cmd clean apply`；缺任一项工具会在写之前退 `2`（`DEFAULT_ACK_REQUIRED`），属预期内的确认门，不是数据问题。

**`clean apply` 落库对账硬要求**：`clean apply` 返回退出码 `0`（`stage_complete: yes`，本段完结）或退出码 `4`（`decision_required`，`written: yes`、`stage_complete: no`，受控中间库已认证发布但本段未完结）后，都必须核对结果块中的 `decided` 与 `applied` 计数是否与本次落盘 CSV 的数据行数一致；若传入了改判 CSV 但结果块 `decided == 0` 或计数不符，**严禁声称「已按您的指示落库」**，必须据实报出实际生效条数（`decided`/`applied`）与剩余必答数（`remaining_required`）。

---

## 四、同段续审闭环、`sc17_exceeded` 预警与独立复核（R-01 / R-04）

### 1. 同段续审闭环（`stage_complete: no`）

区分时机：`clean apply` 前回传缺必答行（态 A）在第三节核验阶段即停机拒收、不调 `apply`；态 B 传入 `--decisions` 调用 `clean apply` 返回退出码 `0`（本段完结）或 `4`（`written: yes`、`stage_complete: no`，认证发布但本段未完结）后，都必须先核对结果块中的 `decided`/`applied` 与 `stage_complete`：
- 若 `stage_complete: no`（或 `apply_agent_detail.json` 中 `needs_review` 为 `true`）：说明本段仍有残留碎面或因合并后产生新碎面需要继续人工处理。**此时严禁切换到管控段，也严禁提前进入制表、严禁调用 `clean verify`**，须先向设计人员如实汇报本次实际生效条数（`decided`/`applied`）与剩余必答块数（`remaining_required`）并停机等待下一轮审图回传；
- 待设计人员下一轮确认后，留在当前同一段内走完完整三步续审闭环：**`clean plan`（全新目录）→ `clean workbench`（全新目录）→ `clean apply`（全新目录 + 新版七列决定文件）**；因为 `stage_complete` 仅由 `apply` 出口生成，只重跑 `plan` 或 `workbench` 永远不会自动完结；
- 同段续审推荐直接用 `cungui.cmd clean plan --stage <段> --continue-from <上一轮apply目录> --out-dir <新目录>`（S1 续审仍须显式带本轮确认过的 `--gkbj-derivation`；仅当手工移库导致底账路径失效时改用显式 `--input-db` + `--source-run`），且每步都更换新的 `--out-dir`。

### 2. 地类段转管控段与 `sc17_exceeded: yes` 预警

- 地类段（`landuse`）取得 `stage_complete: yes` 后，将该轮有效 `apply` 目录更新登记至 `S5_S1_RUN`（状态 `[就绪]`），随即以结果块 `output_path` 作 `--input-db`、以该轮 `apply` 目录作 `--source-run` 启动管控段（`--stage boundary`）的 `clean plan` →（审批台／真零块直过）→ `clean apply` 直到 `stage_complete: yes`，将该轮有效 `apply` 目录登记至 `S5_S2_RUN`（`[就绪]`）。管控段同样适用 D3 确认门：只要 `blocks > 0` 且零有效逐块决定，`apply` 就必须带 `--workbench-dir` 与 `--ack-defaults`。
- 在**管控段**各出口（`plan`、`workbench`、`apply`）与 `clean verify` 出口只要见到 `sc17_exceeded: yes`，都必须向设计人员醒目发出 `3503` 一级硬错预警（即使管控段自身未新增碎面、仅是承接了地类段保留的极小碎面，也同样必须报出）。

### 3. `clean verify` 独立只读复核与例外单交接（R-01 / R-04）

管控段取得 `stage_complete: yes` 后，受控区内无缝衔接调用 `cungui.cmd clean verify --stage boundary`（`R-01`），仅对终态做只读验证：
- 优先直接传 `--from-apply <最后一次 S2 apply 运行目录>` 调用 `cungui.cmd clean verify --stage boundary --from-apply <最后一次S2_apply目录> --out-dir <新复核目录>`，由工具从该轮底账自动推导两端库、P2、冻结决定与前序来源并核对哈希；仅当用户手工移动过库文件导致底账路径失效时，改按 `cungui.cmd clean verify --help` 显式传全参（此时 `--source-run` 须指产出 `--input-db` 的前序 `apply` 目录）。
- **三态如实交接与例外单用法（`R-04`）**：
  1. 结果块未出现 `exception_form_bound: no`（即已绑定台账，对应 `verify_agent_detail.json` 中 `exception_form_bound: true`）且 `unmatched_keeps == 0` 且保留条数（`exception_keep_count`）为 `0`：向设计人员如实说明已绑定台账并核实本村无需填报保留例外；
  2. `exception_form_bound: no`（台账未绑定，对应 `verify_agent_detail.json` 中 `exception_form_bound: false`）：**严禁把列表为 0 误报成「没有保留例外」**，必须明确提醒台账未绑定，须回核 S2 有效台账与 `--source-run` 承接链；
  3. 有保留例外记录或 `unmatched_keeps > 0`：如实报出总条数与未匹配需核对数（如有），将《质检保留例外填报单.html》绝对路径登记至 `S5_EXCEPTION_FORM`（`[就绪]`），并附带说明用法：**结果块经 `human_open_paths` 同时提供《质检保留例外填报单》的 HTML 与 UTF-8 BOM CSV 两条人类直达路径（均位于本轮输出目录 `_private/` 下）**；**请设计人员在运行官方质检软件时，按例外单中给出的终态 `BSM` 逐条对号填入保留理由；严禁把《质检保留例外填报单》（及其配套 CSV）放进正式送检成果包**。
- 复核通过后，将最终定版空间库路径更新为《项目状态.md》的 `S5_FINAL_DB`（`[就绪]`），并把下游 `S6_TABLE_DB`、`S6_VERIFY_STATUS`、`S7_MAPS_DIR`、`S7_COMPARE_JPG`、`S7_DELIVERY_ROOT`（若先前已存在）同步标为 `[待重算]`。

---

## 五、常见暗坑（Gotchas）

- **准确转述 `inherited_deviations` 的来源对象**：它统计的是本次 `clean plan` 输入库（维护工作副本）中与 R07 不一致的 `GKBJ` 要素片数，而非外部原已备案库。
- **凡 `blocks > 0` 必走离线审批台**：即使 `required == 0`，也必须生成审批台交设计人员看图确认；零有效逐块决定时还要带 `--workbench-dir` 与 `--ack-defaults`，否则工具在写之前就退 `2`（`DEFAULT_ACK_REQUIRED`）。
- **「零决定」按实际决定语义判**：省略 `--decisions`、仅表头、表头加空行、逐块行但决定列留空，四种写法等价，都算零有效决定。
- **退 `4` 与续审每步必须换用全新 `--out-dir`**：退 `4` 目录已被创建且不含 `plan` 文件；同段续审优先传 `--continue-from <上一轮apply目录>`（仅当手工移库导致底账路径失效时，再改传上一轮 `output_path` 与 `--source-run`）。
- **见 `sc17_exceeded: yes` 立即预警 `3503`，并将例外单留在送检包外**：极小碎面累计超 1.0 平方米属不可填例外的一级硬错；《质检保留例外填报单》只供设计人员包外对照填报。

---

## 完成判据

- [ ] 地类段（`landuse`）与管控段（`boundary`）均已先后取得 `stage_complete: yes`，动态维护已按设计人员确认的管控边界派生模式执行。
- [ ] 凡 `blocks > 0` 均经离线审批台确认、对照 `workbench_agent_detail.json` 通过全部七项核验并安全落盘七列决定文件（无私有明细读取）；零有效逐块决定的轮次已带 `--workbench-dir` 与 `--ack-defaults`。
- [ ] 已对最后一次 S2 `apply` 产物完成 `clean verify` 只读复核（优先 `--from-apply`，手工移库时改用显式全参），且 `sc17_exceeded` 与例外单三态已如实交接。
- [ ] 《项目状态.md》已更新 `S5_S1_RUN`、`S5_S2_RUN`、`S5_FINAL_DB`、`S5_EXCEPTION_FORM` 及受影响下游 `[待重算]` 标记。
