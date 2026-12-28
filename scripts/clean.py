#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立 `clean` 的 py3 编排所有者。

说明: 独立碎面处理与管控终态复核入口，遵循两段审批与零盲改边界。

一个库进、一个库出。这里固定**哪份字节被读、哪份字节被发布、这一次留下什么记录**,
判据本身仍只有 `sliver_rules`／`arcpy_clean_worker`／`arcpy_spatial_ops` 那一份:

  1. `prepare`  ── 路径归一与冲突前置核对（输出不得等于输入／包含输入、目录已存在
                 不覆盖、目标名不存在）。**不建目录、不拷文件**;
  2. `scratch_dir` ＋ `working_copy` ── 输入按字节复制成本次唯一的 **ASCII 运算
                 副本**, 副本哈希必须与输入一致（自检）;
  3. plan 模式 ── 结构上禁写: 不落库; 结果不可信就**不落计划**。S1 的 plan 由 worker
                 的只读分支算（地类判定 → 重建 `GKBJ`／R07 补写 → 地类重新融合 →
                 **终值残留**）, 这里只负责参数、绑定、规范 JSON 与证据。计划里不含
                 输出目录／scratch 一类执行事实; 文件名＝内容哈希, 同输入同逻辑号可
                 复现同字节;
  4. apply 模式 ── 决定文件在开头复制进本次运行目录、**只解析冻结副本**; 候选在 scratch
                 里生成, 通过后按字节复制到运行目录的**临时名**, 再在**同一目录**改名为
                 固定名 `村庄规划数据库.mdb`（不假定跨卷原子改名, 复用
                 `fs_publish.publish_mdb_no_replace`）;
  5. 记录 ── 每次运行在运行目录留下**一份** `来源.json` 与该次可交 agent 的
                 `result.json`, 私有 `执行核对.json` 记本次绑定与取用; 三者从同一份
                 事实生成, 不另造批准状态机;
  6. `release_scratch` ── 退 0 与确定写前失败只清本次 scratch; 退 5／写状态未知／证据
                 没收尾保留现场。

**为什么不假装能写**: 判据（R1–R6／K1–K3）、台账与已核实保留事实都已接入;
`apply` 只按 `--stage` 分发给真实业务入口: S1 → `run_landuse_apply`,
S2 → `run_boundary_apply`（判据、写库与写后核验在对应 worker 里, 这里只做参数、
绑定、对账、发布与证据）。写状态三态只按 worker 返回的事实判定, 不凭候选文件存在
推断已写; 把输入复制一份当候选会造出「改了 0 处也算成功」的假成果, 所以没有默认
生成者, 也没有文件契约替身或故障开关。

plan 侧的接线也只到**只读**: 真正的判定与模拟在 worker 的 S1 分支, 这里不复制一套
R／K 算法; 计划里的块、候选与残留全部来自那一次判定。

**退出 0 不等于本段完成**: 退出 0 只说「本次处理成功」。plan 一律 `stageComplete=null`
（本段未写库、未完成）; apply 在待审非空时 `stageComplete=false`／`needsReview=true`,
红项与待答照实列出并附「同一段再出新 plan、看过并确认后才 apply」, 不能读成「全部通过」
或「可以交付」。

退出码: `0` 本次处理成功 ／`2` 写前技术失败（零业务写、无正式
库、无可信 plan）／`3` 零写执行故障（`written: no`）／`4` 业务前提不成立（零业务写）
或受控中间库未完结续审（`written: yes`, `stageComplete=false`）／`5` 已写或可能已写
之后失败（`written: yes|unknown`, 写后断言、发布、证据收尾失败, 保留现场）。
`cungui clean` 是本模块唯一的公开入口（分发器只交 argv、
退码原样透出）; `python scripts/clean.py plan|apply|verify ...` 是同一实现的直接调用,
不是第二个公开命令。

数据边界: 记录里只有状态、路径、整文件哈希、字节数与条数; **不嵌真实几何、属性值或由
数据聚合出的派生面积**。plan 是仓库外的私有证据, 含块几何 payload 与主键, 不进仓库、
不进会话。
"""
import argparse
import contextlib
import csv
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# 直接 `python scripts/clean.py` 时也能导入共享的路径归一边界 (cli/path_options.py);
# 与 workspace.py 同类做法, 不从 cli/cungui.py 反向导入。
_SCRIPT_DIR = Path(__file__).resolve().parent
_CLI_DIR = _SCRIPT_DIR.parent / 'cli'
for _module_dir in (str(_SCRIPT_DIR), str(_CLI_DIR)):
    if _module_dir not in sys.path:
        sys.path.insert(0, _module_dir)

import clean_shared
import fs_publish
import host_env
import path_options
import privacy
import clean_exception_form
import result_block
import sliver_plan
import sliver_rules

# 共享闭包在 `clean_shared`; 这里显式重导出, 原有同名入口与测试用法不变。
from clean_shared import (  # noqa: E402
    CleanFailure, DERIVATION_FIELD, DERIVATION_MODES, DERIVATION_PARAMETER,
    EXIT_TECHNICAL, PLAN_CONTRACT, STAGE_BOUNDARY, STAGE_LANDUSE, WRITE_FALSE,
    WRITE_TRUE, WRITE_UNKNOWN, _load_boundary_plan, _load_s1_plan,
    _plan_binding_failure,
)

# 正式库名固定: 调用方给的是一个**新目录**, 库名不再由人起。
DB_NAME = '村庄规划数据库.mdb'
# 发布用临时名: 同目录改名前的落地名。成功后被改走, 失败就留在现场说明「未发布」。
PUBLISH_TEMP_NAME = '未发布_候选.mdb'

# 本次运行的三种记录（全部落在运行目录, 都不是项目级索引或「当前轮次」状态）。
RUN_RECORD_NAME = '来源.json'
# 结果视图与它的协议名只有一份真值, 定义在 `clean_shared`（本模块 import 它）:
# 链尾消费也要核同一份结果, 两处不能各写一个字面量。
RESULT_NAME = clean_shared.CLEAN_RUN_RESULT_NAME
DOSSIER_NAME = '执行核对.json'
DECISION_FROZEN_NAME = '决定_冻结.csv'
RUN_RECORD_CONTRACT = 'clean-run-record'
RESULT_CONTRACT = clean_shared.CLEAN_RUN_RESULT_CONTRACT
DOSSIER_CONTRACT = 'fjrp.sliver.clean-execution/1'
RECORD_SCHEMA_VERSION = 1

MODE_PLAN = 'plan'
MODE_APPLY = 'apply'
# 独立终态复核（C3）: 只读本次两端, **永不写库**。它不是 plan 的变体（不产方案）、
# 也不是 apply 的变体（没有写目标、没有候选）: 输入是两份库与一份已冻结的答复集合。
MODE_VERIFY = 'verify'
MODES = (MODE_PLAN, MODE_APPLY, MODE_VERIFY)

STAGES = (STAGE_LANDUSE, STAGE_BOUNDARY)

# 管控边界的派生模式（增量派生口径）。**没有默认值**:
# 每次 S1 都由 agent 带影响事实与用户确认后显式给; 缺了退 4, 不预选。
DERIVATION_INCREMENTAL = sliver_rules.DERIVATION_INCREMENTAL
DERIVATION_LABELS = sliver_rules.DERIVATION_LABELS
# 缺参数时 worker 交回的问题码（与 py2 worker 同一串, 定义在共享模块里）
DERIVATION_MODE_REQUIRED = 'DERIVATION_MODE_REQUIRED'
DERIVATION_REMEDY = (
    u'两种模式: incremental（增量派生）只重算地类改动区（Δ）内的管控类别, 区外'
    u'连类别带几何原样保留; full（整体重算）按 R07 全层重派, 与现行实现一致。'
    u'动态维护通常选增量: 已备案成果里与 R07 不一致的归属可能是有意为之, 整体重算'
    u'会把它洗成 R07 的结果, 提交时平白多出要写说明的调整。请与用户确认后加 '
    u'--gkbj-derivation incremental|full 重出 plan（新的 --out-dir, 旧的不能续用）')

EXIT_OK = 0
# 只读／零写执行故障（`written: no`）与写后未认证（`written: yes|unknown`）分开:
# 混成一个 3 会让人分不清「换目录重跑」还是「停现场交人核实」。
EXIT_EXEC = 3
EXIT_BUSINESS = 4
EXIT_POST_WRITE = 5

# 写状态三态沿用 clean_shared 的措辞与语义: 一个可靠写标记都没有时是 unknown,
# 不能压成「没写」。
WRITE_FALSE = clean_shared.WRITE_FALSE
WRITE_TRUE = clean_shared.WRITE_TRUE
WRITE_UNKNOWN = clean_shared.WRITE_UNKNOWN

sha256_file = clean_shared.sha256_file


def _private_dir(run_dir):
    """本次运行目录的私有证据落点 `<run_dir>/_private`（写者唯一写入目标）。"""
    path = clean_shared.clean_private_dir(run_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _resolve_private_dir(directory, default_code='AMBIGUOUS_RUN_LAYOUT'):
    """三读取者统一私有定址: 双记录混放即停（退 2, 零写）。"""
    try:
        return clean_shared.resolve_run_private_dir(directory)
    except clean_shared.Blocked as exc:
        raise CleanFailure('%s' % exc, EXIT_TECHNICAL, WRITE_FALSE,
                           code=exc.code or default_code)

# ---- 来源登记（按**输出哈希**认库, 不按目录）------------------------------
REGISTRATION_MATCHED = 'matched'
REGISTRATION_MISMATCH = 'mismatch'
REGISTRATION_UNREGISTERED = 'unregistered'
REGISTRATION_NOT_A_DATABASE = 'not_a_database'

# ---- 本段用途 --------------------------------------------------------------
PURPOSE_NEEDS_REVIEW = 'STAGE_NEEDS_REVIEW'   # 本段待审、不可交付
PURPOSE_S1_COMPLETE = 'S1_COMPLETE'           # S1 完成、不可交付（管控未处置）
PURPOSE_S2_COMPLETE = 'S2_COMPLETE'           # S2 完成、待独立复核
PURPOSE_UNUSABLE = 'UNUSABLE'                 # 不可用（没有完成证据／正式名未认证）
PURPOSE_UNDECLARED = 'UNDECLARED'             # 本批: 判据未接入, 完成与待审未声明
PURPOSE_INCOMPLETE = 'STAGE_INCOMPLETE'       # 本批: 没完成也没有待审, 不得转段
PURPOSE_PLAN_ONLY = 'PLAN_ONLY'               # 本批: plan 模式只出方案, 不写库
# 独立 verify（C3）: **只称「本段通过」**。这个用途故意不是 `S2_COMPLETE`——verify
# 不产出库, 也不认证整链; 谁拿它当「可以转段／可以交付」都是读错了。
PURPOSE_S2_VERIFIED = 'S2_VERIFIED'           # 本段通过（只核本次两端, 未复核并入等）

PURPOSE_TEXT = {
    PURPOSE_NEEDS_REVIEW: u'本段待审、不可交付、请再次审批',
    PURPOSE_S1_COMPLETE: u'S1 完成、不可交付（管控未处置）',
    PURPOSE_S2_COMPLETE: u'S2 完成、待独立复核',
    PURPOSE_UNUSABLE: u'不可用（本次没有完成证据, 或正式名未认证）',
    PURPOSE_UNDECLARED: u'本次未声明本段完成／待审（判据未接入, 不得据此转段或交付）',
    PURPOSE_INCOMPLETE: u'本段未完成、无遗留待审（不得转段）',
    PURPOSE_PLAN_ONLY: u'只出方案、未写库（本段未完成）',
    PURPOSE_S2_VERIFIED: u'本段通过（只核本次 S2 两端; 不是整链通过, 不可交付）',
}

NEXT_STEP = {
    PURPOSE_NEEDS_REVIEW: u'把完整待审清单交人再次审批: 以本次输出库在**同一段**出新 '
                          u'plan, 审批台看过并明确确认后才 apply; 本次结果不可交付',
    PURPOSE_S1_COMPLETE: u'以本次输出库进入 S2 管控段; S1 产物本身仍不可交付',
    PURPOSE_S2_COMPLETE: u'另进程跑独立 clean verify（只读本次 S2 输入／输出）; 通过也'
                         u'只称「本段通过」',
    PURPOSE_UNUSABLE: u'不要把本次结果交给下游: 处理实际原因后, 从原输入在新目录重试',
    PURPOSE_UNDECLARED: u'本次只证明文件与记录契约: 不得据此转段、交付或宣称业务通过',
    PURPOSE_INCOMPLETE: u'本次没有可交付结果、也没有待审清单: 先确认本次声明与调用方式',
    PURPOSE_PLAN_ONLY: u'把本轮方案交审批台看过并明确确认后, 才调用 apply',
    PURPOSE_S2_VERIFIED: u'把「本段通过」与逐项未执行（母版／问题库参照、未复核并入、'
                         u'长宽比未实现）一并交人; 交付与官方质检不在本命令范围',
}

DELIVERABLE_WHY = u'交付不由本批认证: 即使 S2 完成, 也要另进程独立 verify 后才谈交付'

# 本批**没有**执行的业务检查。判据未接入就记「未执行」, 不记通过。
NOT_RUN_BUSINESS_CHECKS = (
    u'K1–K3 管控层判据（属 S2 管控段, 地类段不跑）',
    u'SC-09 残留清单（S1 不跑 SC-09）',
    u'SC-14／SC-17 管控层项（属 S2）',
    u'SC-19 写后原位置保护（只在 apply 写后重读时判; plan 与写前失败没有这一项）',
    u'母版参照 SC-16／SC-19 母版那一份（属修正链, 本命令没有母版）',
    u'问题库参照 SC-09 分组／SC-10 改动范围（属修正链, 本命令没有问题库）',
)


# ---------------------------------------------------------------------------
# 1. 路径归一与冲突前置核对
# ---------------------------------------------------------------------------

def prepare(mode, stage, input_db, out_dir, verify_db=None):
    """核对并归一本次路径, 返回文件契约（**不建目录、不拷文件、不写库**）。

    路径比较一律走 `host_env.same_path`／`inside`: Windows 下大小写与分隔符都不是
    身份, 原样字符串比较会把同一个位置看成两个。核对的都是**操作前提**:
    输入是存在的库、输出位置不是输入、目标目录还不存在（已存在就换新目录, 不覆盖）。

    `verify_db` 只有独立 verify 给: 它是**本次输出库**（被复核的那一份）。verify 没有
    写目标（`target` 恒 `None`）, 因此这里核的是「第二份库存在、并且确实是另一份库」
    ——输入与输出是同一份路径时, 「进与出」的对照全成了自证。
    """
    if mode not in MODES:
        raise CleanFailure('模式只接受 %s（读到 %r）: clean 的 plan／apply／verify 是'
                           '三件事, 不合并' % ('／'.join(MODES), mode),
                           EXIT_TECHNICAL, code='MODE_UNSUPPORTED')
    if mode == MODE_VERIFY and stage != STAGE_BOUNDARY:
        raise CleanFailure('verify 只接 --stage %s（读到 %r）: 地类段没有独立复核, '
                           'S1 的结论由它自己的写后断言负责'
                           % (STAGE_BOUNDARY, stage), EXIT_TECHNICAL,
                           code='STAGE_UNSUPPORTED')
    if stage not in STAGES:
        raise CleanFailure('段只接受 %s（读到 %r）: 段由 plan 决定, 不许猜'
                           % ('／'.join(STAGES), stage), EXIT_TECHNICAL,
                           code='STAGE_UNSUPPORTED')
    try:
        source = host_env.as_host_path(input_db)
        out = host_env.as_host_path(out_dir)
    except host_env.Blocked as exc:
        raise CleanFailure('路径不合法（%s）: 用 Windows 绝对路径给 --input-db 与 '
                           '--out-dir' % exc, EXIT_TECHNICAL, code='PATH_UNSUPPORTED')
    if source.suffix.lower() != '.mdb':
        raise CleanFailure('输入不是 Personal GDB（%s）: clean 只认一份 .mdb'
                           % source.suffix, EXIT_TECHNICAL, code='INPUT_NOT_MDB')
    if not source.is_file():
        raise CleanFailure('输入库不存在（%s）: 先确认这一份就是本次要处理的库'
                           % source, EXIT_TECHNICAL, code='INPUT_NOT_A_FILE')
    if host_env.same_path(out, source) or host_env.inside(source, out):
        raise CleanFailure('输出位置就是输入库（或包含它）: 输入只读, 输出必须是另一处'
                           ' 新目录', EXIT_TECHNICAL, code='OUTPUT_OVERLAPS_INPUT')
    try:
        real_overlaps_input = path_options.inside_real(source, out, strict=True)
    except path_options.PathResolutionError:
        # 严格解析不能确认真实身份: 零写入、不给可供写盘明细的路径, 交人改普通绝对路径。
        raise CleanFailure('无法安全判定输入与输出目录的真实身份: 请改用普通 Windows '
                           '绝对路径，不要经联接/符号链接/8.3 短名或扩展路径',
                           EXIT_TECHNICAL, WRITE_FALSE, code='PATH_UNSUPPORTED')
    if real_overlaps_input:
        raise CleanFailure('输出位置就是输入库（或包含它）: 输入只读, 输出必须是另一处'
                           ' 新目录', EXIT_TECHNICAL, code='OUTPUT_OVERLAPS_INPUT')
    if out.exists():
        raise CleanFailure('输出目录已存在（%s）: 不覆盖已有成果, 请换一个新目录'
                           % out, EXIT_TECHNICAL, code='OUTPUT_DIR_EXISTS')
    target = (out / DB_NAME) if mode == MODE_APPLY else None
    if target is not None and (host_env.same_path(target, source)
                               or target.exists()):
        raise CleanFailure('正式名已经存在（%s）: 不覆盖、不替换, 请换一个新目录'
                           % target, EXIT_TECHNICAL, code='TARGET_OCCUPIED')
    contract = {'mode': mode, 'stage': stage, 'input': source,
                'inputSha256': sha256_file(source),
                'inputBytes': source.stat().st_size,
                'outDir': out, 'target': target}
    if mode == MODE_VERIFY:
        if verify_db is None:
            raise CleanFailure('verify 需要 --output-db（本次要复核的那份输出库）: '
                               '只核「本次两端」, 缺一端就没有可核的对照',
                               EXIT_TECHNICAL, WRITE_FALSE,
                               code='VERIFY_OUTPUT_MISSING')
        try:
            reviewed = host_env.as_host_path(verify_db)
        except host_env.Blocked as exc:
            raise CleanFailure('--output-db 路径不合法（%s）' % exc,
                               EXIT_TECHNICAL, WRITE_FALSE,
                               code='PATH_UNSUPPORTED')
        if reviewed.suffix.lower() != '.mdb':
            raise CleanFailure('--output-db 不是 Personal GDB（%s）: verify 只认 .mdb'
                               % reviewed.suffix, EXIT_TECHNICAL, WRITE_FALSE,
                               code='VERIFY_OUTPUT_NOT_MDB')
        if not reviewed.is_file():
            raise CleanFailure('--output-db 不存在（%s）: 复核对象不在, 没有可核的'
                               '终态' % reviewed, EXIT_TECHNICAL, WRITE_FALSE,
                               code='VERIFY_OUTPUT_NOT_A_FILE')
        if host_env.same_path(reviewed, source):
            raise CleanFailure('--output-db 就是 --input-db（同一份库）: 本段要核的是'
                               '两份不同的库（进与出）, 同一份等于自证',
                               EXIT_TECHNICAL, WRITE_FALSE,
                               code='VERIFY_OUTPUT_SAME_AS_INPUT')
        if host_env.inside(reviewed, out) or host_env.same_path(
                reviewed.parent, out):
            raise CleanFailure('复核对象在本次运行目录里（%s）: 证据目录必须另起, '
                               '不与被复核的库混在一处' % reviewed,
                               EXIT_TECHNICAL, WRITE_FALSE,
                               code='VERIFY_OUTPUT_INSIDE_OUT')
        contract.update({'verify': reviewed,
                         'verifySha256': sha256_file(reviewed),
                         'verifyBytes': reviewed.stat().st_size})
    elif verify_db is not None:
        raise CleanFailure('--output-db 只属于 verify: plan／apply 不接受第二份库',
                           EXIT_TECHNICAL, code='VERIFY_OUTPUT_UNEXPECTED')
    return contract


# ---------------------------------------------------------------------------
# 2. ASCII 运算副本（输入只经这里被读）
# ---------------------------------------------------------------------------

def scratch_dir(mode, stamp=None):
    """本次唯一的 scratch: **ASCII**、新建、只属于这一次运行。

    用 `mkdtemp` 而不是自己拼名字: 同一秒内两次调用（补答重跑、测试里的连续两次）
    拼出的名字会一样, 第二次就撞上「已存在」而误报暂存不可用。
    """
    try:
        root = host_env.ascii_scratch()
    except host_env.Blocked as exc:
        raise CleanFailure('拿不到 ASCII 暂存目录（%s）: ArcGIS 10.8 的 py2 进程读不了'
                           ' 非 ASCII 路径, 停下报告' % exc, EXIT_TECHNICAL,
                           code='SCRATCH_UNUSABLE')
    prefix = 'clean_%s_%s_' % (mode, stamp or time.strftime('%Y%m%d-%H%M%S'))
    try:
        path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(root)))
    except OSError as exc:
        raise CleanFailure('本次 scratch 建不出来（%s）: %s'
                           % (type(exc).__name__, root), EXIT_TECHNICAL,
                           code='SCRATCH_UNUSABLE')
    if not str(path).isascii():
        raise CleanFailure('本次 scratch 不是 ASCII 路径（%s）' % path,
                           EXIT_TECHNICAL, code='SCRATCH_NOT_ASCII')
    return path


def working_copy(contract, scratch):
    """把输入按字节复制成 ASCII 运算副本; 副本哈希必须与输入一致。

    此后一切 ArcPy 读写都只认这份副本: 直接以中文路径开 Personal GDB 会读出与字节
    不符的结果, 而「只读打开」真实库也不成立。
    """
    target = host_env.as_host_path(scratch / 'working.mdb')
    if not str(target).isascii():
        raise CleanFailure('运算副本不是 ASCII 路径（%s）' % target,
                           EXIT_TECHNICAL, code='SCRATCH_NOT_ASCII')
    try:
        shutil.copyfile(str(contract['input']), str(target))
    except OSError as exc:
        raise CleanFailure('输入库复制到运算副本失败（%s）'
                           % type(exc).__name__, EXIT_TECHNICAL,
                           code='COPY_FAILED',
                           paths={'input': host_env.host_path(contract['input']),
                                  'working': str(target)})
    digest = sha256_file(target)
    if digest != contract['inputSha256']:
        raise CleanFailure('运算副本与输入不是同一份字节（副本 %s / 输入 %s）: 复制'
                           ' 途中被改动, 停下报告'
                           % (digest[:12], contract['inputSha256'][:12]),
                           EXIT_TECHNICAL, code='COPY_MISMATCH',
                           paths={'working': str(target)})
    return {'path': target, 'sha256': digest,
            'bytes': target.stat().st_size}


def assert_input_unchanged(contract, write_state):
    """运行后再核输入字节（自检）: 变了就是脚本碰到了只读来源。"""
    changed = (not contract['input'].is_file()
               or sha256_file(contract['input']) != contract['inputSha256'])
    if not changed:
        return
    raise CleanFailure('输入库字节在运行前后不一致（%s）: 脚本碰到了只读来源, 立即停下'
                       ' 报告（脚本缺陷）' % contract['input'],
                       EXIT_POST_WRITE if write_state != WRITE_FALSE
                       else EXIT_TECHNICAL,
                       write_state, code='INPUT_CHANGED',
                       paths={'input': host_env.host_path(contract['input'])})


# ---------------------------------------------------------------------------
# 3. plan 模式: 结构上没有输出库
# ---------------------------------------------------------------------------

def plan_problems(worker):
    """plan 模式的**结果协议**: 不可信的结果不许落成计划。

    三种都不可信: 没有 worker 结果（无结果／超时／坏 JSON 的容错出口）、worker 自己
    报的阻断, 以及**协议矛盾**——plan 结构上不写库, 结果却声称 `written`／
    `writeStarted`, 说明跑的不是 plan 该跑的东西。
    """
    problems = [dict(item) for item in ((worker or {}).get('problems') or [])
                if isinstance(item, dict)]
    if not isinstance(worker, dict) or not worker or worker.get('resultMissing'):
        if not any(item.get('code') for item in problems):
            problems.append({'code': 'WORKER_RESULT_MISSING',
                             'detail': 'worker 没有可信结果'})
        return problems
    if worker.get('written') or worker.get('writeStarted'):
        problems.append({'code': 'WRITE_CLAIMED_IN_PLAN',
                         'detail': 'plan 结构上不写库, 结果却声称已进入写入: 协议矛盾,'
                                   ' 不出计划'})
    if not worker.get('judged') or 'planBlocks' not in worker:
        # 没有判定事实就不能出一份「0 块」的计划: 那会把「没判」说成「没有碎面」。
        problems.append({'code': 'PLAN_NO_JUDGEMENT',
                         'detail': 'worker 没有交回本段的判定事实（judged／planBlocks）:'
                                   ' 不能把「没判」当成「没有碎面」'})
    if worker.get('workerStatus') != 'PASS':
        problems.append({'code': 'WORKER_STATUS',
                         'detail': 'worker 状态不是 PASS（%r）'
                                   % worker.get('workerStatus')})
    return problems


def plan_write_state(worker):
    """plan 模式的写事实: 本命令结构上不写库, 但 worker **声称**写过时不许记 false。

    两种情形必须分开: 正常的 plan（本命令没有写库接口）是确定的 `false`; 结果自称已
    进入写入则是**协议矛盾**, 那时连「没写」都不能断言, 记 `unknown` 并把现场留住。
    """
    if isinstance(worker, dict) and (worker.get('written')
                                    or worker.get('writeStarted')):
        return WRITE_UNKNOWN
    return WRITE_FALSE


# ---------------------------------------------------------------------------
# 3b. 两段的只读计划: 参数绑定、承接事实、规范 plan
#
# 判据与模拟在 worker 的 `run_clean_landuse_plan`／
# `run_clean_boundary_plan`; 这里只做**编排层**该做的事: 把参数与来源事实交下去、
# 把结果组装成规范 plan、把不可信的结果挡住。
# ---------------------------------------------------------------------------

# 本段的层范围（P1 只含地类块, P2 只含管控块）: 段 → 允许出现在 `blocks` 里的层。
PLAN_STAGE_LAYERS = {
    STAGE_LANDUSE: (sliver_plan.LAYER_LANDUSE,),
    STAGE_BOUNDARY: (sliver_plan.LAYER_BOUNDARY,),
}
# 本段判定／延后／未执行的检查（事实表述, 不把未执行说成通过）。
PLAN_CHECK_SCOPE = {
    STAGE_LANDUSE: {
        'judged': [u'SC-13', u'SC-13b'],
        'deferred': [u'SC-14（管控层处置项, 属 S2）',
                     u'SC-17（管控层账目项, 属 S2）'],
        'notRun': [u'SC-09（S1 不跑）',
                   u'SC-19 写后原位置保护（属 B3 的写后断言, plan 没有输出库）'],
    },
    STAGE_BOUNDARY: {
        # 管控段 plan 只判 K1–K3 并出方案; 其余检查都要拿写后的库判。`judged` 留给
        # SC 项（本段 plan 一项都不判）; K 是模拟判定, 单独记, 不冒充检查通过。
        'judged': [],
        'simulatedK': [u'K1', u'K2', u'K3'],
        'deferred': [u'SC-09 残留清单（写后重判, 属 S2 apply／verify）',
                     u'SC-14／SC-17 管控层账目项（属 S2 apply）',
                     u'SC-11b／SC-16／SC-19 跨层硬检（属 S2 apply）'],
        'notRun': [u'SC-13／SC-13b（地类段项, 属 S1; S2 不重跑地类）',
                   u'母版参照 SC-16／SC-19 母版那一份（属修正链, 本命令没有母版）',
                   u'问题库参照 SC-09 分组／SC-10 改动范围（属修正链, 本命令没有问题库）'],
    },
}
VILLAGE_CODE_PATTERN = re.compile(r'^[0-9]{12}$')
STAGE_NOT_WIRED = u'apply 只接 --stage landuse（S1）／boundary（S2）; 其它段未接线'
PLAN_REVIEW_HINT = (u'本轮方案须交审批台看过并明确确认后才 apply; 全部自动可处理也不'
                    u'免这一步')
S2_PLAN_DELIVERABLE_WHY = (u'本轮方案尚未经人确认, 且本批只出 P2: 没有写库, 也没有'
                           u'可交付的库（S2 apply 属 C2、终态 verify 属 C3）')
PLAN_DOSSIER_NOTE = {
    STAGE_LANDUSE: (u'S1 只读计划: 判据、重建与终值残留来自 worker 这一次判定; '
                    u'未写库'),
    STAGE_BOUNDARY: (u'S2 只读计划: K1–K3 与承接来自 worker 这一次判定; '
                     u'地类层不重跑、未写库'),
}
# 失败记录里的「未执行」基线按段给: 把 S2 没跑的地类项与 S2 自己的写后项混成一份,
# 人读时会以为这一段漏了本该它做的事。
NOT_RUN_BY_STAGE = {
    STAGE_LANDUSE: NOT_RUN_BUSINESS_CHECKS,
    STAGE_BOUNDARY: (
        u'SC-13／SC-13b（地类段项, 属 S1; S2 不重跑地类）',
        u'SC-09 残留清单／SC-14／SC-17／SC-11b／SC-16／SC-19（都要写后的库, '
        u'属 S2 apply; 本批不写库）',
        u'母版参照 SC-16／SC-19 母版那一份（属修正链, 本命令没有母版）',
        u'问题库参照 SC-09 分组／SC-10 改动范围（属修正链, 本命令没有问题库）',
    ),
}
def _plan_document_for(stage, contract, worker, *, stamp, carried, source=None,
                       derivation=None):
    """按段选组装器（组装器在本节之后定义）: 段只改随段变化的元数据。"""
    if stage == STAGE_BOUNDARY:
        return boundary_plan_document(contract, worker, stamp=stamp,
                                      carried=carried, source=source,
                                      derivation=derivation)
    return landuse_plan_document(contract, worker, stamp=stamp, carried=carried,
                                 derivation=derivation)


class _WorkerArgs(object):
    """`clean_shared.run_worker` 只读这两个参数: 解释器与超时。"""

    def __init__(self, arcgis_python=None, timeout=None):
        self.arcgis_python = arcgis_python or host_env.DEFAULT_ARCGIS_PYTHON
        self.timeout = int(timeout or 3600)
        # verify 专用的随行事实: 例外填报单的取用行（已按绑定台账核过）。挂在这里而
        # 不是扩 `_boundary_verify_launch` 的签名——那条签名是既有单测的桩契约。
        self.selected_keep_rows = []


def _require_stage(stage):
    """plan 只接本文件登记的段（`--stage` 由调用方给, 不许猜）。"""
    if stage not in PLAN_STAGE_LAYERS:
        raise CleanFailure('plan 只接 --stage %s（读到 %r）'
                           % ('／'.join(PLAN_STAGE_LAYERS), stage),
                           EXIT_TECHNICAL, code='STAGE_NOT_WIRED')


def _require_apply_stage(stage):
    """apply 只接登记的段: 未登记的取值明确停下（零写, 退 2）。"""
    if stage not in (STAGE_LANDUSE, STAGE_BOUNDARY):
        raise CleanFailure('%s（读到 %r）: 库未写, 也没有候选'
                           % (STAGE_NOT_WIRED, stage),
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='STAGE_NOT_WIRED')


def _normalized_village_code(value):
    """显式村码只接受 12 位数字; 不合法就说**形态**, 不回显参数值。"""
    if value is None or value == '':
        return None
    text = str(value).strip()
    if not VILLAGE_CODE_PATTERN.match(text):
        raise CleanFailure('--village-code 不是 12 位数字（沿用 T16 的村码参数）: '
                           '请给出正确的 12 位值后重跑; 计划未生成、库未写',
                           EXIT_TECHNICAL, code='VILLAGE_CODE_INVALID')
    return text


def _resolve_plan_derivation(stage, given, origin=None):
    """plan 阶段对派生模式的**入口校验**（**不预选、不按场景预设**）。

    S1 只认命令行给的: 缺了返回 `(None, None)`, 由 `run_plan` 照常起 worker 算两种
    模式的影响事实, 但不落 plan、退 4。S2 **不接受**命令行给值——它的
    模式由那次 S1 决定, 现在改等于换一条链; 给了就退 2。
    """
    if stage == STAGE_BOUNDARY:
        if given is not None:
            raise CleanFailure(
                u'--stage boundary 不接受 %s: 管控段的派生模式由那次 S1 决定, 沿'
                u'来源链读; 库未写、计划未生成' % DERIVATION_PARAMETER,
                EXIT_TECHNICAL, WRITE_FALSE,
                code='DERIVATION_MODE_NOT_ACCEPTED')
        return origin, None
    if given is None:
        return None, None
    text = str(given).strip()
    if text not in DERIVATION_MODES:
        raise CleanFailure(
            u'%s 只认 %s（读到 %r）: 库未写、计划未生成'
            % (DERIVATION_PARAMETER, u'／'.join(DERIVATION_MODES), text),
            EXIT_TECHNICAL, WRITE_FALSE, code='DERIVATION_MODE_UNKNOWN')
    return text, 'agent-parameter'


def _derivation_facts(worker):
    facts = (worker or {}).get('gkbjDerivationFacts')
    return dict(facts) if isinstance(facts, dict) else {}


def _derivation_missing(worker):
    """worker 只算完事实、等着人选模式（`PASS` 且自报缺模式）。"""
    return bool(isinstance(worker, dict) and worker.get('workerStatus') == 'PASS'
                and worker.get('derivationModeMissing'))


def _derivation_required(worker, origin=None):
    """缺派生模式 → 退 4 的失败对象: 问题里带**两种模式的影响事实**。

    人要先看到"增量会动几片、整体会动几片"才谈得上选; 只回一句"缺参数"等于把选择
    变成猜。零业务写、没有 plan 文件——重出 plan 必须换新 `--out-dir`。
    """
    facts = _derivation_facts(worker)
    problem = {'code': DERIVATION_MODE_REQUIRED,
               'detail': u'本轮 S1 没有选定管控边界派生模式: 脚本没有默认值, 也不按'
                         u'「首次编制／动态维护」预设',
               'remedy': DERIVATION_REMEDY,
               'facts': facts}
    return CleanFailure(
        u'缺 %s: 两种模式的影响事实已算出, 请与用户确认后重出 '
        u'plan（本次零业务写、没有 plan 文件）' % DERIVATION_PARAMETER,
        EXIT_BUSINESS, WRITE_FALSE, code=DERIVATION_MODE_REQUIRED,
        problems=[problem])


def _read_run_record(directory):
    """读某一轮运行目录的 `来源.json`（权威记录）; 读不出来即退 2。

    定址只认 `clean_shared.resolve_run_private_dir`: 新布局的私有件严格只在
    `_private/` 里找, 绝不回退根目录。
    """
    evidence_dir, _layout = _resolve_private_dir(
        directory, 'DERIVATION_MODE_UNKNOWN')
    path = evidence_dir / RUN_RECORD_NAME
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise CleanFailure(
            '%s 读不出来（%s）: 资料不可信, 不能据它定派生模式; 停下报告'
            % (RUN_RECORD_NAME, path.name),
            EXIT_TECHNICAL, WRITE_FALSE, code='DERIVATION_MODE_UNKNOWN')
    if not isinstance(document, dict):
        raise CleanFailure('%s 不是记录对象: 资料不可信, 停下报告' % RUN_RECORD_NAME,
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='DERIVATION_MODE_UNKNOWN')
    return document


def _record_derivation(record):
    """记录里的派生模式; 没有或不认识返回 `None`（不猜）。读法只有一份, 在
    `clean_shared.record_derivation`——两处各写一遍就会有一边先漂。"""
    return clean_shared.record_derivation(record)


def source_derivation(registration):
    """沿来源链透传已有模式; 缺历史模式仅记未知, 不阻断 S2。

    链 verify 独立读取各次 S1 记录计算 SC-10, 不依赖此处补默认值。
    记录损坏或成环仍如实失败, 不冒充可用来源。
    """
    if registration.get('status') != REGISTRATION_MATCHED or \
            not registration.get('recordPath'):
        return None, 'unavailable'
    seen = set()
    directory = clean_shared.run_root_of_record(registration['recordPath'])
    while True:
        key = str(directory).lower()
        if key in seen:
            raise CleanFailure(
                '来源引用成环（回到 %s）: 资料被改过, 不能据它定派生模式; 停下报告'
                % directory.name, EXIT_TECHNICAL, WRITE_FALSE,
                code='DERIVATION_MODE_UNKNOWN')
        seen.add(key)
        record = _read_run_record(directory)
        mode = _record_derivation(record)
        # 仅透传明确写出的值, 缺失时不替 S1 选择模式。
        if mode is not None:
            return mode, 'source-chain'
        entry = ((record.get('inputs') or [{}])[0] or {})
        previous = entry.get('registration') or {}
        if previous.get('status') != REGISTRATION_MATCHED or \
                not previous.get('recordPath'):
            return None, 'unavailable'
        directory = clean_shared.run_root_of_record(previous['recordPath'])


def _keep_layer(item):
    """承接事实记的层; 没写层的按地类段算（旧资料只有地类那一种）。"""
    return (item.get(u'层') or '').strip() or sliver_plan.LAYER_LANDUSE


def _with_layer(item, layer):
    """把承接事实**显式**标成本段那一层, 免得下游再猜一次（已按层筛过）。"""
    copy = dict(item)
    copy[u'层'] = layer
    return copy


def carried_keep_facts(input_db, registration, source_run=None,
                       layer=sliver_plan.LAYER_LANDUSE):
    """从**上一次运行目录**读已核人工保留事实。

    只读: 读 `执行核对.json` 里的 `manualKeeps.items`, 只取**本段那一层**（地类段的
    保留属 S1, 管控段的属 S2; 另一段的资料不参与本段）。四条诚实约束:

    * 来源**未登记**（普通 S1 人工输入）时没有承接事实是**允许的空集合**, 不报错;
    * 已登记来源**引用了** dossier 时, 它必须还在、字节还必须等于来源记录登记的
      `evidence.executionDossier.sha256`; 缺了或被换过都是**资料失配**, 不是空事实;
    * 有文件但读不了／不是本工具写的 → 资料不可信, 退 2;
    * 文件里的输出哈希必须与本次输入一致 → 否则「这份事实不是对这份库做的」, 退 2。
      这一步与 `registry_match` 同口径, 但保留事实还要求**显式绑定**, 不能只看目录
      相邻。**校验与 items 是否为空无关**: 空保留集合同样是这份资料的结论。
    """
    base = None
    if source_run is not None:
        try:
            base = host_env.as_host_path(source_run)
        except host_env.Blocked as exc:
            raise CleanFailure('--source-run 路径不合法（%s）: 计划未生成、库未写'
                               % exc, EXIT_TECHNICAL, code='SOURCE_RUN_UNUSABLE')
    else:
        base = host_env.as_host_path(input_db).parent
    matched = registration.get('status') == REGISTRATION_MATCHED
    registered_dossier = registration.get('dossierSha256')
    evidence_dir, layout = _resolve_private_dir(base)
    dossier_path = evidence_dir / DOSSIER_NAME
    if not dossier_path.is_file():
        if layout == 'private':
            # 私有布局下缺失即资料失配: 绝不回退根目录找同名文件。
            raise CleanFailure(
                '该次运行目录的 %s 不在私有证据目录里（%s）: 资料与来源记录对不上, '
                '计划未生成、库未写（零写）' % (DOSSIER_NAME, dossier_path),
                EXIT_TECHNICAL, code='KEEPS_DOSSIER_MISMATCH',
                paths={'dossier': str(dossier_path)})
        if matched and registered_dossier:
            raise CleanFailure(
                '已登记来源引用的 %s 不见了（来源记录登记 %s）: 资料与来源记录对不上,'
                ' 计划未生成、库未写（零写）。回上一轮运行目录确认它还在, 不要在缺资料'
                '的情况下续跑' % (DOSSIER_NAME, registered_dossier[:12]),
                EXIT_TECHNICAL, code='KEEPS_DOSSIER_MISMATCH',
                paths={'dossier': str(dossier_path)})
        return {'items': [], 'sourceRun': host_env.host_path(base),
                'dossierPath': None, 'dossierSha256': None,
                'ledger': None,
                'note': u'本次没有可承接的已核保留事实（空集合合法）'}
    digest = sha256_file(dossier_path)
    try:
        document = json.loads(dossier_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise CleanFailure('%s 读不出来（%s）: 承接资料不可信, 计划未生成、库未写'
                           % (DOSSIER_NAME, type(exc).__name__),
                           EXIT_TECHNICAL, code='KEEPS_UNREADABLE',
                           paths={'dossier': str(dossier_path)})
    if not isinstance(document, dict) or \
            document.get('schema') != DOSSIER_CONTRACT:
        raise CleanFailure('%s 不是独立 clean 的执行核对资料: 不拿别的记录当承接依据'
                           % DOSSIER_NAME, EXIT_TECHNICAL,
                           code='KEEPS_NOT_A_DOSSIER',
                           paths={'dossier': str(dossier_path)})
    if matched and registered_dossier and digest != registered_dossier:
        raise CleanFailure(
            '承接的 %s 与来源记录登记的那一份不是同一份（登记 %s／现场 %s）: '
            '资料与来源记录对不上, 计划未生成、库未写（零写）。它被删改或换成了别次'
            '运行的资料, 承接的保留事实不能据它成立'
            % (DOSSIER_NAME, registered_dossier[:12], digest[:12]),
            EXIT_TECHNICAL, code='KEEPS_DOSSIER_MISMATCH',
            paths={'dossier': str(dossier_path)})
    keeps = document.get('manualKeeps') or {}
    items = [_with_layer(item, layer)
             for item in (keeps.get('items') or [])
             if isinstance(item, dict) and _keep_layer(item) == layer]
    bound = (document.get('output') or {}).get('sha256')
    if matched:
        # 绑定核对**不看 items 是否为空**: 「这份资料说得清输出是哪一份库」与「这一层
        # 恰好没有保留」是两件事, 后者不能替前者免检。
        if bound and bound != registration.get('outputSha256'):
            raise CleanFailure(
                '承接资料记的输出哈希与来源记录不一致（资料 %s／来源 %s）: '
                '这份事实不是对这份库做的, 资料被改过, 计划未生成、库未写'
                % ((bound or '')[:12], (registration.get('outputSha256') or '')[:12]),
                EXIT_TECHNICAL, code='KEEPS_SOURCE_MISMATCH',
                paths={'dossier': str(dossier_path)})
    elif items:
        raise CleanFailure(
            '承接的已核保留事实与本次输入对不上（来源登记 %s／%s）: 这份事实不是'
            '对这份库做的, 计划未生成、库未写'
            % (registration.get('status'), registration.get('reason')),
            EXIT_TECHNICAL, code='KEEPS_SOURCE_MISMATCH',
            paths={'dossier': str(dossier_path)})
    return {'items': items, 'sourceRun': host_env.host_path(base),
            'dossierPath': host_env.host_path(dossier_path),
            'dossierSha256': digest,
            # 同一份资料里的台账取用事实（哈希 + 文件内行号）: 台账承接要拿它核
            # 「读到的就是这一份」并据此承接**当前仍有效**的例外行。
            'ledger': (dict(document.get('ledger'))
                       if isinstance(document.get('ledger'), dict) else None),
            'note': (u'承接 %d 条已核保留事实' % len(items)) if items
                    else u'本次没有可承接的已核保留事实（空集合合法）'}


def _plan_job(contract, working, village_code, carried_keeps, stage,
              gkbj_derivation=None):
    """本段 plan 的 job JSON: **只带运算副本**与已核实事实, 不带任何真实目标。

    两段的 job 只差「判哪一层」: S2 不需要村码（plan 不写库）、不需要 R07（地类效果
    已经在输入库里）, 也不带 P1／F1——它不是地类段的续跑, 而是独立的一次判定。

    `gkbj_derivation` 是**人选定的**派生模式（S1 由命令行给, S2 沿来源链读）; 值为
    `None` 时照实交下去, 由 worker 只算事实、不出片格——worker 不替人预选。
    """
    work_dir = Path(working['path']).parent
    job = {
        'mode': 'clean',
        'cleanStage': stage,
        'villageDb': host_env.host_path(working['path']),
        'writeDb': None,
        'scratch': host_env.host_path(
            work_dir / ('%s_scratch.gdb' % stage)),
        'absoluteTolerance': 1e-6,
        'planOnly': True,
        'carriedKeeps': [dict(item) for item in carried_keeps or []],
        'result': host_env.host_path(work_dir / 'worker_result.json'),
    }
    if stage == STAGE_LANDUSE:
        job['r07Rules'] = host_env.host_path(clean_shared.R07_RULES)
        job['villageCode'] = village_code
        job['gkbjDerivation'] = gkbj_derivation
    return job


def _plan_launch(stage, village_code, carried_keeps, args, gkbj_derivation=None):
    """默认的 `launch`: 起 py2 worker 的**本段只读分支**, 结果原样交回。

    复用 `clean_shared.run_worker`: 它已经把「拷进暂存目录的那份实现与仓库那份同字节」
    核过一遍, 这份核验也是 plan 实现绑定的一部分。
    """
    def launch(contract, working):
        work_dir = Path(working['path']).parent
        job = _plan_job(contract, working, village_code, carried_keeps, stage,
                        gkbj_derivation)
        return clean_shared.run_worker(args, job, work_dir, tolerate=True)
    return launch


def plan_implementation_bindings():
    """本次实际消费的实现与规则资产（相对仓库根 + 全哈希）。

    复用 `clean_shared.IMPLEMENTATION_BINDINGS`（worker／判据／宿主／R07／R08_R09）,
    再加上独立 clean 自己的编排文件: 它决定 plan 的组装与绑定, 换了同样使旧 plan
    不适用。**不绑整仓 HEAD、不看工作树是否干净**: 人工库可以在任何机器、任何改动
    状态下被处理, 把这两件事当门槛只会让工具在手工能完成的地方卡住。
    这次补的仅是两段共用的最终 MDB 发布实现（不是把传递导入全量纳入绑定）。
    """
    items = [dict(item) for item in clean_shared.implementation_bindings()]
    here = Path(__file__).resolve()
    try:
        relative = here.relative_to(clean_shared.ROOT).as_posix()
    except ValueError:
        relative = 'scripts/clean.py'
    items.append({'kind': u'编排（独立 clean）', 'path': relative,
                  'sha256': sha256_file(here)})
    published = Path(fs_publish.__file__).resolve()
    try:
        relative = published.relative_to(clean_shared.ROOT).as_posix()
    except ValueError:
        relative = 'scripts/fs_publish.py'
    items.append({'kind': u'发布（两段共用）', 'path': relative,
                  'sha256': sha256_file(published)})
    items.sort(key=lambda item: item['path'])
    return items


def _plan_inputs(contract, carried):
    """`inputs`／`references`: 本段只有一份输入, 它同时也是 SC-19 的单参照。"""
    entry = {'path': host_env.host_path(contract['input']),
             'sha256': contract['inputSha256']}
    inputs = [dict(entry, kind=u'本段输入', bytes=contract['inputBytes'])]
    references = [dict(entry, kind=u'本段输入（SC-19 单参照）')]
    return inputs, references


def _keep_facts(matched, carried, layer=sliver_plan.LAYER_LANDUSE):
    """把已核保留的承接事实整理成 plan／结果里的可读条目（不含几何）。"""
    items = []
    for item in matched or []:
        items.append({u'旧块号': item.get(u'旧块号') or '',
                      u'当前块号': item.get(u'当前块号') or '',
                      u'层': item.get(u'层') or layer,
                      u'说明': item.get(u'说明') or
                              u'已核保留, 本轮不再 required、模拟不再并出'})
    return {'count': len(items),
            'items': items,
            'sourceRun': carried.get('sourceRun') if carried else None,
            'dossierPath': carried.get('dossierPath') if carried else None,
            'dossierSha256': carried.get('dossierSha256') if carried else None,
            'note': (carried or {}).get('note') or u''}


def _result_residuals(review, layer=sliver_plan.LAYER_LANDUSE):
    """结果新对象／残留的全部条目（plan 与 result 共用的**事实**面）。"""
    items = []
    for item in review or []:
        if not isinstance(item, dict):
            continue
        items.append({
            u'块号': item.get(u'块号') or '',
            u'结果定位号': item.get(u'结果定位号') or '',
            u'主键': item.get(u'主键') or '',
            u'层': item.get(u'层') or layer,
            u'面积': item.get(u'面积'),
            u'规则码': item.get(u'规则码') or '',
            u'处置': item.get(u'处置') or '',
            u'说明': item.get(u'说明') or '',
        })
    return items


def _stage_block_facts(worker, stage, carried):
    """本段 plan 的块表事实（两层共用）: 层范围、候选全局号、已核保留、计数。

    `required` 只从 worker 交回的待答清单派生, 不由「自动建议没有目标」推——那会把
    「这一块没有可并对象」说成「必须表态」, 也会反过来漏掉真待答。
    """
    layers = PLAN_STAGE_LAYERS[stage]
    layer_name = layers[0]
    raw_blocks = list(worker.get('planBlocks') or [])
    for block in raw_blocks:
        if (block.get('layer') or '') not in layers:
            raise CleanFailure(
                'plan 的块 %s 属于层 %r, 不在本段范围 %s 里: 协议矛盾, 不出计划'
                % (block.get('id'), block.get('layer'), '／'.join(layers)),
                EXIT_TECHNICAL, code='PLAN_STAGE_LAYER',
                problems=[{'code': 'PLAN_STAGE_LAYER',
                           'detail': 'block %s layer %r'
                                     % (block.get('id'), block.get('layer'))}])
    blocks, neighbors = sliver_plan.attach_neighbors(raw_blocks)
    keep_facts = _keep_facts(worker.get('carriedKeeps'), carried, layer_name)
    verified = dict((item[u'当前块号'], item) for item in keep_facts['items']
                    if item.get(u'当前块号'))
    for block in blocks:
        fact = verified.get(block['id'])
        if fact is None:
            continue
        # 已核保留: 本轮**不再 required**, 但仍随方案展示（人可在当前 plan 明确改判）。
        block['required'] = False
        block['requiredWhy'] = u''
        block['verifiedKeep'] = {u'旧块号': fact[u'旧块号'], u'已核保留': True,
                                 u'说明': fact[u'说明']}
        if (block.get('auto') or {}).get('action') != sliver_plan.DECISION_KEEP:
            raise CleanFailure(
                '已核保留的块 %s 在本次判定里没有被按保留处理（auto=%r）: 承接没有'
                '兑现, 不出计划' % (block['id'],
                                    (block.get('auto') or {}).get('action')),
                EXIT_TECHNICAL, code='KEEP_NOT_HONORED')
    required = [block['id'] for block in blocks if block.get('required')]
    residuals = _result_residuals(worker.get('review'), layer_name)
    counts = {
        'blocks': len(blocks),
        'required': len(required),
        'requiredBlocks': sorted(required,
                                 key=lambda item: sliver_plan.label_index(
                                     item, sliver_plan.BLOCK_PREFIX)),
        'resultResiduals': len(residuals),
        'verifiedKeeps': len(verified),
        'decisions': 0,
    }
    return {'blocks': blocks, 'neighbors': neighbors, 'keepFacts': keep_facts,
            'verified': verified, 'residuals': residuals, 'counts': counts}


def _check_scope(stage, derivation_mode=None):
    """本段判定范围; S1 增量口径多判 SC-20。"""
    scope = PLAN_CHECK_SCOPE[stage]
    copy = dict((key, list(value)) for key, value in scope.items())
    if stage == STAGE_LANDUSE and derivation_mode == DERIVATION_INCREMENTAL:
        copy['judged'] = list(copy.get('judged') or []) + [
            u'SC-20（增量派生: 类别差异区减掉 Δ 之后必须为 0）']
    return copy


def _plan_document(contract, worker, *, stamp, carried, stage, derivation=None):
    """按本段事实拼规范 plan: `based_on=null`、三源数组为空、`batch` 未实现项 `null`。

    两层走**同一条**组装: 段只改层范围与随段变化的元数据, 块表与计数不各写一套。
    `derivation` 记派生模式与影响事实（S1 由人选、S2 沿来源链读）: 计划一旦绑定这个
    模式, apply 就只能照它做——换模式必须重出 plan。
    """
    facts = _stage_block_facts(worker, stage, carried)
    layers = PLAN_STAGE_LAYERS[stage]
    inputs, references = _plan_inputs(contract, carried)
    document = sliver_plan.plan_document(
        stamp=stamp,
        counts=facts['counts'],
        inputs=inputs,
        references=references,
        based_on=None,
        blocks=facts['blocks'],
        neighbors=facts['neighbors'],
        frozen_landuse_decisions=[],
        carried_boundary_decisions=[],
        invalidated_decisions=[],
        # `canBatchAdopt`／`minChangesRequired` 本批没有消费者: 如实置 null, 不拿
        # SC-17 之类的**事实**反算一个「最少改判数」冒充计算结果。
        batch={'sc17': None, 'canBatchAdopt': None, 'minChangesRequired': None},
        selfcheck=dict(worker.get('selfcheck') or {}),
        implementation=plan_implementation_bindings(),
    )
    document.update({
        'contractId': PLAN_CONTRACT,
        'stage': stage,
        'layers': list(layers),
        'gkbjDerivation': dict(derivation or {'mode': None, 'source': None,
                                              'facts': {}}),
        'deliverable': False,
        'review': PLAN_REVIEW_HINT,
        'resultResiduals': facts['residuals'],
        'verifiedKeeps': facts['keepFacts'],
        'checkScope': _check_scope(stage, (derivation or {}).get('mode')),
        'multipart': dict(worker.get('multipart') or {}),
    })
    return document


def landuse_plan_document(contract, worker, *, stamp, carried,
                          derivation=None):
    """把 worker 的 S1 结果组装成规范 plan（P1）。

    只装**已经判出来的事实**: 块、候选、自动建议、required、残留与自检结果。三源数组
    为空、`based_on` 为 `null`（本段没有父 plan）; `batch` 的两个未实现字段为 `null`,
    不填一个算出来的假值。
    """
    document = _plan_document(contract, worker, stamp=stamp, carried=carried,
                              stage=STAGE_LANDUSE, derivation=derivation)
    code_value = worker.get('villageCodeValue')
    if code_value is not None and not VILLAGE_CODE_PATTERN.match(str(code_value)):
        # 形态不对就是协议矛盾: 不把一个可疑的村码写进计划, 也不回显它。
        raise CleanFailure('worker 交回的村码不是 12 位数字: 协议矛盾, 不出计划'
                           '（取值不回显）', EXIT_TECHNICAL,
                           code='PLAN_VILLAGE_CODE')
    # 编排层补的元数据（不改 `sliver_plan` 的结构）: 村码绑定、结果定位号清单、
    # W3 签名事实、派生量。
    signature = dict(worker.get('ghdltbW3Signature') or {})
    signature['note'] = u'仅记录事实: 不用于判定人工是否改过, 也不作本段准入'
    document.update({
        'deliverableWhy': u'地类段只做写前计划: 管控未处置, 且本轮方案尚未经人确认',
        'villageCode': {'value': code_value,
                        'source': worker.get('villageCodeSource'),
                        'role': u'写库必要标识（B3 用）, 由本段绑定'},
        'signatureFacts': signature,
        'derived': dict(worker.get('derived') or {}),
        'derivedGross': worker.get('derivedGross'),
        'ssbjlxRewritten': worker.get('ssbjlxRewritten') or 0,
        'earlyLandReview': worker.get('earlyLandReview'),
        'landParts': {'beforeRewrite': worker.get('landPartsBeforeRewrite'),
                      'final': worker.get('landPartsFinal')},
        'selfcheckDeferred': list(worker.get('selfcheckDeferred') or []),
        'selfcheckNotRun': list(worker.get('selfcheckNotRun') or []),
    })
    return document


def boundary_plan_document(contract, worker, *, stamp, carried, source=None,
                          derivation=None):
    """把 worker 的 S2 结果组装成规范 plan（P2）。

    P2 **只含管控块**: 没有父 plan、不搬 S1 的三源／派生量／村码绑定, 也不把地类块塞
    进来。`required` 与已核保留照实标出; 未实现的计算字段一律 `null`。
    """
    document = _plan_document(contract, worker, stamp=stamp, carried=carried,
                              stage=STAGE_BOUNDARY, derivation=derivation)
    facts = dict(source or {})
    document.update({
        'deliverableWhy': S2_PLAN_DELIVERABLE_WHY,
        # 事实: 这一段只判 K1–K3, **没有**执行任何处置（apply 属 C2）。写清楚, 免得
        # 把计划里的自动建议读成「已经做完了」。
        'plannedOnly': True,
        'executed': False,
        # 继承的是**地类效果**（已在输入库里）, 不是 P1／F1 文件。写明这一点, 下一个人
        # 才不会为了「重放地类」去找那两个文件。
        'inheritedFrom': {
            'qualification': facts.get('kind'),
            'sourceStage': (facts.get('facts') or {}).get('recordedStage'),
            'sourceStageComplete':
                (facts.get('facts') or {}).get('recordedStageComplete'),
            'needsP1OrF1': False,
            'note': (u'地类效果已在输入库里, 本段不重跑 R07／不重建地类, 也不要 P1／F1'
                     u'文件; 继承的是已落盘的地类结果'),
        },
        'boundaryParts': worker.get('boundaryParts'),
        'selfcheckDeferred': list(PLAN_CHECK_SCOPE[STAGE_BOUNDARY]['deferred']),
        'selfcheckNotRun': list(PLAN_CHECK_SCOPE[STAGE_BOUNDARY]['notRun']),
    })
    # SC-17 模拟态（归并后 `< 1 m²` 块数与面积和）: 原样挂顶层供审批台与结果块读。
    # 缺这项的旧 worker 结果不带这个键——不补 `None` 冒充「已判为未超标」。
    simulated = worker.get('sc17Simulated')
    if isinstance(simulated, dict):
        document['sc17Simulated'] = dict(simulated)
    return document


def _block_candidates_map(document):
    """只抽 `{块号: [候选号, ...]}`（纯标签, 不含任何几何／面积／属性）。"""
    if not isinstance(document, dict):
        return {}
    mapping = {}
    for block in document.get('blocks') or []:
        if not isinstance(block, dict):
            continue
        block_id = block.get('id')
        if not block_id:
            continue
        candidates = []
        for candidate in block.get('candidates') or []:
            if not isinstance(candidate, dict):
                continue
            cand_id = candidate.get('id')
            if cand_id:
                candidates.append(str(cand_id))
        mapping[str(block_id)] = candidates
    return mapping


def plan_summary(document, path, sha):
    """给 `result.json`／stdout 的 plan 事实（不含几何与属性值）。"""
    blocks = document.get('blocks') or []
    required = sliver_plan.required_blocks(document)
    layers = [str(item) for item in (document.get('layers') or []) if item]
    if not layers:
        layers = sorted(set(
            str(block.get('layer')) for block in blocks
            if isinstance(block, dict) and block.get('layer')))
    return {
        'planPath': str(path),
        'sha256': sha,
        'stamp': document.get('stamp'),
        'planFilename': sliver_plan.plan_file_name(sha) if sha else None,
        'planFingerprint': sliver_plan.fingerprint(sha) if sha else None,
        'blocks': len(blocks),
        'layers': layers,
        'required': required,
        'blockCandidates': _block_candidates_map(document),
        'resultResiduals': [item.get(u'结果定位号')
                            for item in document.get('resultResiduals') or []
                            if item.get(u'结果定位号')],
        'verifiedKeeps': (document.get('verifiedKeeps') or {}).get('count') or 0,
        'villageCodeSource': (document.get('villageCode') or {}).get('source'),
        'ssbjlxRewritten': document.get('ssbjlxRewritten') or 0,
        'gkbjDerivation': (document.get('gkbjDerivation') or {}).get('mode'),
        'gkbjDerivationFacts': (document.get('gkbjDerivation') or {}).get('facts'),
        'stage': document.get('stage'),
        'review': document.get('review'),
    }


def write_plan(contract, document):
    """把规范 plan 落到运行目录的私有区: 文件名＝**内容哈希**, 不覆盖旧计划。"""
    data = sliver_plan.canonical_json(document)
    sha = sliver_plan.sha256_bytes(data)
    path = _private_dir(contract['outDir']) / sliver_plan.plan_file_name(sha)
    staging = path.with_name(path.name + '.part')
    try:
        staging.write_bytes(data)
        staging.replace(path)
    except OSError as exc:
        raise CleanFailure('plan 落盘失败（%s）: 没有计划就不能进入审批, 库未写'
                           % type(exc).__name__, EXIT_EXEC, WRITE_FALSE,
                           code='PLAN_WRITE_FAILED',
                           paths={'outDir': str(contract['outDir'])})
    return path, sha


# ---------------------------------------------------------------------------
# 4. 最小安全记录: 来源／结果／执行核对
# ---------------------------------------------------------------------------

def _timestamp():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def repository_facts(root=None):
    """HEAD 与工作树是否有改动。**只记事实, 不作准入。**

    一个干净的仓库不是 clean 的运行前提（人工库可以在任何机器上跑）, 所以读不到就
    记 `None` 与原因, 绝不因 git 缺失或工作树脏而阻断。
    """
    base = str(root or clean_shared.ROOT)
    facts = {'head': None, 'worktreeDirty': None, 'error': None}

    def _git(arguments):
        try:
            return host_env.git_rev_info(base, *arguments)
        except (OSError, subprocess.SubprocessError):
            return None

    try:
        head = _git(['rev-parse', 'HEAD'])
        if head is not None and head[0] == 0:
            facts['head'] = head[1] or None
        else:
            facts['error'] = 'HEAD_UNAVAILABLE'
    except (OSError, subprocess.SubprocessError):
        facts['error'] = 'GIT_UNAVAILABLE'
    try:
        status = _git(['status', '--porcelain=v1'])
        if status is not None and status[0] == 0:
            facts['worktreeDirty'] = bool(status[1].strip())
        elif facts['error'] is None:
            facts['error'] = 'WORKTREE_UNAVAILABLE'
    except (OSError, subprocess.SubprocessError):
        if facts['error'] is None:
            facts['error'] = 'GIT_UNAVAILABLE'
    return facts


def _published_result_problem(result_path, record):
    """成功记录旁边的 `result.json` 是不是同一次运行的（`None` 表示没问题）。

    与链尾 `clean_shared.load_clean_run` 共用同一份判据: 生产端与消费者不能各判一套。
    """
    return clean_shared.published_result_problem(result_path, record)


def _is_certified_pending_apply(record):
    """认证待审的 apply 运行记录（受控中间库已发布、本段未完结）。

    待审 apply 退 `4/yes`。判据在此唯一: 同批发布核验不因改退 `4` 而被跳过, S2 同段
    续审受理, S1→S2 转段、`clean verify` 与下游接链一律拒止。零写退 `4` 或
    `certified` 非真一律返回 `False`。
    """
    if not isinstance(record, dict):
        return False
    if record.get('mode') != MODE_APPLY or \
            record.get('exitCode') != EXIT_BUSINESS:
        return False
    output = record.get('output')
    if not isinstance(output, dict) or output.get('certified') is not True:
        return False
    return record.get('stageComplete') is False


def registry_match(input_db, input_sha, input_bytes, source_run=None):
    """按**输出哈希**认来源: 显式旧运行目录优先, 否则看输入旁本来存在的记录。

    只读、只记事实: 返回的 status **不决定能不能跑**——S1 收未登记／被改过的库（它
    不因此被拒收, 也不能套用无法核实的旧资格）; S2 的资格判定见 `stage_source_verdict`。

    匹配只比哈希与字节数, **不比路径**: 库被搬走后原位置不再提供, 只要字节相同仍算
    同一份; 改一个字节或拿别次运行的记录来, 就不匹配。
    """
    facts = {'status': REGISTRATION_UNREGISTERED, 'reason': 'NO_RECORD',
             'recordPath': None, 'recordSha256': None,
             'explicitRunDir': None, 'outputPath': None,
             'outputSha256': None, 'outputBytes': None,
             # 该来源记录登记的执行核对资料身份（`evidence.executionDossier`）:
             # 消费端拿它与现场字节比, 不把现场新算的哈希当成历史上冻结的那一份。
             'dossierSha256': None,
             'recordedStage': None, 'recordedStageComplete': None,
             'recordedNeedsReview': None}
    base = None
    if source_run is not None:
        try:
            base = host_env.as_host_path(source_run)
        except host_env.Blocked as exc:
            facts['reason'] = 'EXPLICIT_RUN_UNUSABLE: %s' % exc
            return facts
        facts['explicitRunDir'] = host_env.host_path(base)
    else:
        base = host_env.as_host_path(input_db).parent
    try:
        evidence_dir, _layout = clean_shared.resolve_run_private_dir(base)
    except clean_shared.Blocked as exc:
        facts['status'] = REGISTRATION_MISMATCH
        facts['reason'] = exc.code or 'AMBIGUOUS_RUN_LAYOUT'
        return facts
    record_path = evidence_dir / RUN_RECORD_NAME
    if not record_path.is_file():
        facts['reason'] = 'NO_RECORD'
        return facts
    facts['recordPath'] = host_env.host_path(record_path)
    try:
        record = json.loads(record_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        facts['status'] = REGISTRATION_MISMATCH
        facts['reason'] = 'RECORD_UNREADABLE'
        return facts
    if not isinstance(record, dict) or \
            record.get('contractId') != RUN_RECORD_CONTRACT:
        facts['status'] = REGISTRATION_MISMATCH
        facts['reason'] = 'NOT_A_CLEAN_RECORD'
        return facts
    facts['recordSha256'] = sha256_file(record_path)
    facts['recordedStage'] = record.get('stage')
    facts['recordedStageComplete'] = record.get('stageComplete')
    facts['recordedNeedsReview'] = record.get('needsReview')
    facts['recordedExitCode'] = record.get('exitCode')
    facts['recordedPurpose'] = record.get('purpose')
    facts['certifiedPending'] = _is_certified_pending_apply(record)
    output = record.get('output') or {}
    facts['outputPath'] = output.get('path')
    facts['outputSha256'] = output.get('sha256')
    facts['outputBytes'] = output.get('bytes')
    facts['recordedCertified'] = output.get('certified')
    evidence = record.get('evidence') or {}
    dossier_ref = (evidence.get('executionDossier')
                   if isinstance(evidence, dict) else None) or {}
    if isinstance(dossier_ref, dict):
        facts['dossierSha256'] = dossier_ref.get('sha256')
    if not output.get('sha256'):
        facts['status'] = REGISTRATION_MISMATCH
        facts['reason'] = 'RECORD_HAS_NO_OUTPUT'
        return facts
    if record.get('exitCode') == EXIT_OK or _is_certified_pending_apply(record):
        # 「说自己成功」还不够: 一次完整的发布里 `来源.json` 与 `result.json` 是一起
        # 落成的（发布顺序见 `emit_run`）。只有记录、没有结果（或两者说法不一）说明
        # 那次运行没走完最后一步——不得当成功来源受理。认证待审的中间库
        # 同样要过这道同批核验, 不能因为改退 `4` 就跳过。
        problem = _published_result_problem(evidence_dir / RESULT_NAME, record)
        if problem:
            facts['status'] = REGISTRATION_MISMATCH
            facts['reason'] = problem
            return facts
    if output.get('sha256') == input_sha and output.get('bytes') == input_bytes:
        facts['status'] = REGISTRATION_MATCHED
        facts['reason'] = None
        return facts
    facts['status'] = REGISTRATION_MISMATCH
    facts['reason'] = 'OUTPUT_HASH_DIFFERS'
    return facts


# ---------------------------------------------------------------------------
# 3a. 段的来源资格: 这份库能不能继续本段（技术 2, 零写）
#
# 两条规则:
#   * S2 首次必须认**本段已完成**的 S1 输出（`stage=landuse` 且 `stageComplete=true`）,
#     不是「退出 0」就算完成——待审的 S1 库只能续 S1;
#   * 同段再一次调用认**匹配的成功 S2 输出**（含待审库）: 那是「同段续审」的入口。
# 判据是**哈希**, 不是目录与文件名: 库可以搬走, 只要显式给出那次成功的运行目录。
# 失败的库（任何段、退出非 0 或未认证）一律不受理; 缺记录／别次记录／库被改分别
# 报告, 并且都给出「回 S1 的实际做法」, 不让人去修目录结构。
# ---------------------------------------------------------------------------

SOURCE_KIND_S1 = 'S1_COMPLETE'
SOURCE_KIND_S2 = 'S2_SUCCESS'
S2_PREVIOUS_STAGE = {STAGE_BOUNDARY: STAGE_LANDUSE}

SOURCE_REMEDY_S1 = (u'回 S1 的实际做法: 以这份库为输入跑 '
                    u'`clean plan --stage landuse --input-db <这份库> --out-dir '
                    u'<新目录>`, 看过并确认方案后 apply; 接着上一次运行就把那次 apply '
                    u'目录给 --source-run。不要靠改目录结构或搬一份记录让它看起来成功')
SOURCE_REMEDY_PENDING = (u'先续 S1: 以这次 S1 输出在 --stage landuse 出新 plan, 审批台'
                         u'看过并确认后 apply; 待审清零后再进 S2')
SOURCE_REMEDY_FAILED = (u'失败库不能当本段输入: 从上一份未改的认可输入在新目录重跑那'
                        u'一段, 不要接着改失败库')


def remedy_redo_stage(recorded_stage):
    """失败库的做法: 点名**那一段**的实际命令, 不只说「重跑」。

    「不行」必须配做法, 而且要是能照抄的那一句: 记录说失败的是 S2 就重跑 S2, 是 S1
    就重跑 S1。说不出段时不猜, 退回不点名的通用做法。
    """
    stage = STAGE_BOUNDARY if recorded_stage == STAGE_BOUNDARY else (
        STAGE_LANDUSE if recorded_stage == STAGE_LANDUSE else None)
    if stage is None:
        return SOURCE_REMEDY_FAILED
    return (u'失败库不能当本段输入: 从上一份未改的认可输入在新目录重跑那一段 —— '
            u'`clean plan --stage %s --input-db <认可输入> --out-dir <新目录>`, '
            u'看过并确认方案后 apply; 不要接着改失败库' % stage)


def _record_same_path(recorded_path, input_db):
    if not recorded_path:
        return False
    try:
        return host_env.same_path(host_env.as_host_path(recorded_path),
                                  host_env.as_host_path(input_db))
    except host_env.Blocked:
        return False


def stage_source_verdict(registration, stage, input_db):
    """本段的来源资格 → `{ok, kind, code, detail, remedy, facts}`（不改任何状态）。"""
    facts = {'stage': stage,
             'registration': registration.get('status'),
             'reason': registration.get('reason'),
             'recordedStage': registration.get('recordedStage'),
             'recordedStageComplete': registration.get('recordedStageComplete'),
             'recordedNeedsReview': registration.get('recordedNeedsReview'),
             'recordedExitCode': registration.get('recordedExitCode'),
             'recordedCertified': registration.get('recordedCertified'),
             'certifiedPending': bool(registration.get('certifiedPending')),
             'outputSha256': registration.get('outputSha256')}
    if stage not in S2_PREVIOUS_STAGE:
        # S1 收未登记／被改过的库: 它不因此被拒收, 也不能套用无法核实
        # 的旧资格。这里不设门。
        return {'ok': True, 'kind': None, 'code': None, 'detail': None,
                'remedy': None, 'facts': facts}

    def reject(code, detail, remedy):
        return {'ok': False, 'kind': None, 'code': code, 'detail': detail,
                'remedy': remedy, 'facts': facts}

    status = registration.get('status')
    reason = registration.get('reason')
    if status == REGISTRATION_UNREGISTERED or reason == 'NO_RECORD':
        return reject(
            'SOURCE_RECORD_MISSING',
            u'这份库旁边没有可核的来源记录, 也没有给 --source-run: 不能证明它是本段'
            u'已完成的输出', SOURCE_REMEDY_S1)
    if reason in ('RECORD_UNREADABLE', 'NOT_A_CLEAN_RECORD'):
        return reject(
            'SOURCE_RECORD_UNUSABLE',
            u'来源记录读不出来或不是独立 clean 写的: 不拿它当本段准入的依据',
            SOURCE_REMEDY_S1)
    if reason in ('RESULT_MISSING', 'RESULT_UNREADABLE', 'RESULT_MISMATCH'):
        return reject(
            'SOURCE_RUN_INCOMPLETE',
            u'来源记录说那一次成功, 但旁边的 result.json 缺失／读不出／与记录不一致'
            u'（%s）: 这份目录没有走完发布, 不能当本段准入依据' % reason,
            SOURCE_REMEDY_S1)
    exit_code = registration.get('recordedExitCode')
    certified_pending = bool(registration.get('certifiedPending'))
    if (exit_code not in (None, EXIT_OK) and not certified_pending) or \
            registration.get('recordedCertified') is False:
        return reject(
            'SOURCE_RUN_FAILED',
            u'来源记录说那一次运行失败了（退出码 %r, 认证 %r）: 失败库不受理'
            % (exit_code, registration.get('recordedCertified')),
            remedy_redo_stage(registration.get('recordedStage')))
    if status != REGISTRATION_MATCHED:
        if _record_same_path(registration.get('outputPath'), input_db):
            return reject(
                'SOURCE_LIBRARY_CHANGED',
                u'这份库在来源记录写下之后被改过（输出哈希与记录不一致）: 变化过的库'
                u'不能套用旧结论', SOURCE_REMEDY_S1)
        return reject(
            'SOURCE_RECORD_MISMATCH',
            u'这条来源记录记的不是这份库（输出哈希不同, 记录指向别处）: 别次运行的'
            u'记录不能当本段准入依据', SOURCE_REMEDY_S1)
    recorded_stage = registration.get('recordedStage')
    complete = registration.get('recordedStageComplete')
    if recorded_stage == STAGE_LANDUSE:
        # S1→S2 转段只认「本段已完成」: 认证待审的 S1 中间库（退 4/yes）严禁转段。
        if complete is True and exit_code == EXIT_OK:
            return {'ok': True, 'kind': SOURCE_KIND_S1, 'code': None,
                    'detail': None, 'remedy': None, 'facts': facts}
        return reject(
            'SOURCE_S1_PENDING',
            u'S1 只做到待审（stageComplete=%r, 退出码 %r）, 不是已完成的 S1 输出'
            % (complete, exit_code), SOURCE_REMEDY_PENDING)
    if recorded_stage == STAGE_BOUNDARY:
        if complete is True or registration.get('recordedNeedsReview') is True:
            # 待审的成功 S2 输出可以同段再判: 地类效果已在库里, 不回 S1 重跑 R07。
            return {'ok': True, 'kind': SOURCE_KIND_S2, 'code': None,
                    'detail': None, 'remedy': None, 'facts': facts}
        return reject(
            'SOURCE_STAGE_INCOMPLETE',
            u'来源记录里的 S2 既没完成也没有待审（stageComplete=%r, needsReview=%r）:'
            u' 这一份不能当续审输入' % (complete,
                                      registration.get('recordedNeedsReview')),
            remedy_redo_stage(recorded_stage))
    return reject(
        'SOURCE_STAGE_UNKNOWN',
        u'来源记录里的段是 %r, 不能判断它是不是本段的前一步'
        % (recorded_stage,), SOURCE_REMEDY_S1)


def _require_decisions(decisions_path):
    """决定文件必须存在才能进入 apply; 只核存在, 不在这里读内容。"""
    if decisions_path is None:
        return None
    try:
        path = host_env.as_host_path(decisions_path)
    except host_env.Blocked as exc:
        raise CleanFailure('决定文件路径不合法（%s）: 库未写' % exc,
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='DECISIONS_MISSING')
    if not path.is_file():
        raise CleanFailure('决定文件不存在（%s）: 没有决定就没有可执行的答复, 库未写'
                           % path, EXIT_TECHNICAL, WRITE_FALSE,
                           code='DECISIONS_MISSING')
    return path


def freeze_decisions(decisions_path, run_dir):
    """把决定文件复制进本次运行目录,**只解析这一份副本**, 哈希在解析时固定。

    为什么不直接解析原件: 原件属人, 运行中随时可能被改（ArcMap 里还在编辑、Excel
    还开着）。收尾再去哈希原件, 记下的是「事后那一份」, 执行核对与来源会指向一个本轮
    从没解析过的对象。所以复制→核副本与原件当时同字节→对副本解析→把副本哈希写进
    执行核对与来源; 之后原件怎么变都不影响本次记录, 工具也从不写原件。
    """
    src = host_env.as_host_path(decisions_path)
    dest = _private_dir(run_dir) / DECISION_FROZEN_NAME
    try:
        shutil.copyfile(str(src), str(dest))
    except OSError as exc:
        raise CleanFailure('决定文件复制进本次运行目录失败（%s）: 库未写'
                           % type(exc).__name__, EXIT_TECHNICAL, WRITE_FALSE,
                           code='DECISION_FREEZE_FAILED',
                           paths={'decisions': host_env.host_path(src)})
    digest = sha256_file(dest)
    source_digest = sha256_file(src)
    if source_digest != digest:
        raise CleanFailure('决定文件在冻结过程中被改动（副本 %s / 原件 %s）: 停下报告,'
                           ' 不按哪一份执行'
                           % (digest[:12], source_digest[:12]),
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='DECISION_COPY_MISMATCH',
                           paths={'decisions': host_env.host_path(src),
                                  'frozen': str(dest)})
    header, rows = sliver_plan.read_decision_rows(dest)
    return {'path': host_env.host_path(dest), 'frozenPath': str(dest),
            'sha256': digest, 'bytes': dest.stat().st_size,
            'originalPath': host_env.host_path(src),
            'originalSha256AtFreeze': source_digest,
            'parsedFrom': str(dest),
            'header': (list(header) if header else None),
            'rowCount': len(rows)}


def purpose_of(mode, stage, exit_code, stage_complete, needs_review):
    """本段用途（决定「不可交付／可转段／待复核」怎么表述）。"""
    if exit_code == EXIT_BUSINESS and mode == MODE_APPLY and stage_complete is False:
        # 认证发布但本段未完结的受控中间库: 不是「不可用」, 是同段续审。
        return PURPOSE_NEEDS_REVIEW
    if exit_code != EXIT_OK:
        return PURPOSE_UNUSABLE
    if mode == MODE_PLAN:
        return PURPOSE_PLAN_ONLY
    if mode == MODE_VERIFY:
        # 只称「本段通过」: verify 不产库、也不认证整链, 因此不给 S2_COMPLETE。
        return PURPOSE_S2_VERIFIED
    if stage_complete is None:
        return PURPOSE_UNDECLARED
    if needs_review:
        return PURPOSE_NEEDS_REVIEW
    if stage_complete:
        return (PURPOSE_S1_COMPLETE if stage == STAGE_LANDUSE
                else PURPOSE_S2_COMPLETE)
    return PURPOSE_INCOMPLETE


def _unique_lines(items):
    """去重但保序（只用于「未执行」清单: 同一条检查可能被两处各声明一次）。"""
    seen = set()
    kept = []
    for item in items or ():
        key = repr(item)
        if key in seen:
            continue
        seen.add(key)
        kept.append(item)
    return kept


def check_groups(declared=None, passed=(), failed=(), pending=(), not_run=(),
                 facts_found=None, base_not_run=None):
    """检查分组: 通过／失败／未完成待审／未执行／事实。

    五组**不能互相顶替**: 判据没跑就进 `notRun`（不记通过）, 只记录事实的项进
    `facts`（不记通过）, 待审项进 `pendingReview`（不是失败, 也不是完成）。

    `base_not_run` 给**本入口实际没做**的那些检查; 缺省是「本批一次也没接线」的清单。
    S1 apply 已经跑了 SC-19, 就不能再把 SC-19 列成「未执行」。
    """
    declared = declared if isinstance(declared, dict) else {}
    merged = dict(declared.get('facts') or {})
    merged.update(facts_found or {})
    return {
        'passed': list(passed) + list(declared.get('passed') or []),
        'failed': list(failed) + list(declared.get('failed') or []),
        'pendingReview': list(pending) + list(declared.get('pendingReview') or []),
        # 去重: worker 与本入口会各声明一次同一条未执行项（SC-09／K1–K3）。重复行
        # 让「未执行」看起来像两条不同的检查, 人读时数不清到底漏了什么。
        'notRun': _unique_lines(
            list(base_not_run if base_not_run is not None
                 else NOT_RUN_BUSINESS_CHECKS)
            + list(not_run) + list(declared.get('notRun') or [])),
        'facts': merged,
    }


def _input_entry(path, role, digest, size, registration=None):
    return {'role': role, 'path': host_env.host_path(path),
            'sha256': digest, 'bytes': size,
            'registration': dict(registration or {
                'status': REGISTRATION_NOT_A_DATABASE, 'reason': None})}


def _registration_facts(registration):
    """来源登记事实（写进 inputs 的 `registration`）。"""
    return {'status': registration.get('status'),
            'reason': registration.get('reason'),
            'recordPath': registration.get('recordPath'),
            'recordSha256': registration.get('recordSha256'),
            'explicitRunDir': registration.get('explicitRunDir'),
            'outputPath': registration.get('outputPath'),
            'outputSha256': registration.get('outputSha256'),
            'outputBytes': registration.get('outputBytes'),
            'dossierSha256': registration.get('dossierSha256'),
            'recordedStage': registration.get('recordedStage'),
            'recordedStageComplete': registration.get('recordedStageComplete'),
            'recordedNeedsReview': registration.get('recordedNeedsReview')}


def _evidence_file(path):
    """证据引用: 只留路径、整文件哈希与字节数——不复制内容。"""
    if path is None:
        return None
    try:
        target = host_env.as_host_path(path)
    except host_env.Blocked:
        return None
    if not target.is_file():
        return None
    return {'path': host_env.host_path(target), 'sha256': sha256_file(target),
            'bytes': target.stat().st_size}


def worker_result_evidence(declared):
    """worker 结果 JSON 的引用；**没有就是没有**, 不编造路径。"""
    if not isinstance(declared, dict):
        return None
    for key in ('resultPath', 'workerResult'):
        if declared.get(key):
            found = _evidence_file(declared.get(key))
            if found is not None:
                return found
    return None


def inherited_evidence(registration):
    """承接的旧运行目录与资料哈希（未匹配时为空, 不冒充承接）。"""
    if registration.get('status') != REGISTRATION_MATCHED:
        return None
    record_path = registration.get('recordPath')
    run_dir = registration.get('explicitRunDir')
    if run_dir is None and record_path:
        run_dir = str(Path(record_path).parent)
    return {'runDir': run_dir, 'recordPath': record_path,
            'recordSha256': registration.get('recordSha256'),
            'outputSha256': registration.get('outputSha256')}


def _review_facts(review):
    """待审／待答清单的事实面: 块号优先, 结果新对象用**结果定位号**。"""
    items = []
    for item in review or []:
        if isinstance(item, dict):
            items.append(dict(item))
        else:
            items.append({'块号': str(item)})
    locators = []
    for item in items:
        label = (item.get('块号') or item.get('locator')
                 or item.get('结果定位号'))
        if label:
            locators.append(str(label))
    return {'count': len(items), 'locators': locators, 'listPath': None}


def _residual_facts(residuals, evidence):
    """SC-09 残留的事实面: 全量条目（只含定位与建议动作）+ 私有清单引用。

    条目里**没有**主键、几何、坐标与属性值: 残留清单是要交人再判的, 它只需说清「哪一
    层、哪一块／哪个结果定位号、建议什么动作、按哪条规则」。`None` 表示本段不产生
    残留（S1）或本次尚未判到, 与「0 条」不是同一件事。
    """
    if residuals is None:
        return None
    items = []
    for item in residuals:
        if not isinstance(item, dict):
            continue
        items.append({u'层': text_of(item.get(u'层')),
                      u'块号': text_of(item.get(u'块号')),
                      u'结果定位号': text_of(item.get(u'结果定位号')),
                      u'建议动作': text_of(item.get(u'建议动作')),
                      u'规则码': text_of(item.get(u'规则码'))})
    listed = dict(((evidence or {}).get('residualList') or {}))
    return {
        'count': len(items),
        'items': items,
        'locators': [item[u'块号'] or item[u'结果定位号'] for item in items],
        'listPath': listed.get('path'),
        'note': (u'SC-09 残留: 还能处置却没处置的对象（不含规则保留与已核人工保留）; '
                 u'阻止本段完成与终态 verify, 不是「写坏了」, 也不降级写入或已执行'
                 u'的决定'),
    }


def run_facts(*, mode, stage, stamp, started_at, finished_at, exit_code,
              write_state, inputs, output, evidence, scratch, checks,
              stage_complete=None, needs_review=None, problems=(),
              review=(), repository=None, purpose=None, evidence_root=None,
              plan_facts=None, deliverable_why=None, residuals=None,
              derivation=None):
    """本次运行的**唯一事实集**: `来源.json` 与 `result.json` 都从它生成。"""
    resolved = purpose or purpose_of(mode, stage, exit_code, stage_complete,
                                    needs_review)
    facts = {
        'contractId': RUN_RECORD_CONTRACT,
        'schemaVersion': RECORD_SCHEMA_VERSION,
        'tool': 'clean',
        'mode': mode,
        'stage': stage,
        'stamp': stamp,
        'startedAt': started_at,
        'finishedAt': finished_at,
        'repository': dict(repository or {}),
        'exitCode': exit_code,
        'writeStarted': ('true' if write_state in (WRITE_TRUE, WRITE_UNKNOWN)
                         else 'false'),
        'written': write_state,
        'writeState': write_state,
        'stageComplete': stage_complete,
        'needsReview': needs_review,
        'purpose': resolved,
        'purposeText': PURPOSE_TEXT[resolved],
        'deliverable': False,
        'deliverableWhy': deliverable_why or DELIVERABLE_WHY,
        'review': _review_facts(review),
        'planFacts': dict(plan_facts) if plan_facts else None,
        'inputs': [dict(item) for item in inputs],
        'output': dict(output) if output else None,
        'evidence': dict(evidence or {}),
        'evidenceRoot': evidence_root,
        'scratch': dict(scratch or {'path': None, 'retained': False,
                                    'reason': 'NO_SCRATCH'}),
        'problems': [dict(item) for item in problems],
        'checks': dict(checks or {}),
    }
    if derivation is not None:
        # 派生模式进 `来源.json`／`result.json`: 下游（S2、链 verify）沿来源链读它,
        # 不靠"再问一遍人"; 缺这个字段的旧记录按整体重算认。
        facts['gkbjDerivation'] = dict(derivation)
    if residuals is not None:
        # S2 独有: SC-09 残留（全量条目 + 私有清单路径）。S1 不给这一项, 记录形状
        # 保持原样——不分段地加一个恒为 null 的键, 会让「S1 不跑 SC-09」变成
        # 「S1 跑了但没残留」。
        facts['residuals'] = _residual_facts(residuals, evidence)
    return facts


def human_lines(result):
    """人读的一行行——**从同一份结果事实生成**, 不另说一套。"""
    lines = [u'clean %s 段（%s）: 退出码 %d, %s'
             % (result['stage'], result['mode'], result['exitCode'],
                result['purposeText'])]
    lines.append(u'写库: written=%s／writeStarted=%s（没认证的写不当作成功）'
                 % (result['write']['written'], result['write']['started']))
    if result['stage'] == STAGE_BOUNDARY and result['mode'] == MODE_APPLY:
        judged = (result['checks'].get('facts') or {})
        lines.append(u'写入范围: 只写 GKBJ; GHDLTB 稳定摘要（OID＋属性＋几何）前后'
                     u'一致: %s'
                     % (u'是' if judged.get('landDigestStable') else u'否'))
        lines.append(u'复核: %s' % (judged.get('verifyMerge') or
                                    u'未复核并入（并入几何复核未实现）'))
    if result['mode'] == MODE_VERIFY:
        judged = (result['checks'].get('facts') or {})
        lines.append(u'复核范围: %s' % (judged.get('verifyScope') or u'本次 S2 两端'))
        lines.append(u'本段结论: %s' % (judged.get('verifyVerdict') or u'—'))
        lines.append(u'两端字节: 输入 %s／输出 %s（verify 不写任何库、不写台账）'
                     % (u'前后一致' if judged.get('inputUnchanged') else u'变了',
                        u'前后一致' if judged.get('outputUnchanged') else u'变了'))
        lines.append(u'GHDLTB 稳定摘要（OID＋属性＋几何）两端一致: %s'
                     % (u'是' if judged.get('landDigestStable') else u'否'))
        lines.append(u'复核: %s' % (judged.get('verifyMerge') or
                                    u'未复核并入（并入几何复核未实现）'))
        if judged.get('judgedChecks'):
            lines.append(u'判过: %s' % u'、'.join(judged['judgedChecks']))
        if judged.get('factsOnly'):
            lines.append(u'只记事实（不算通过）: %s'
                         % u'、'.join(judged['factsOnly']))
    derivation = result.get('gkbjDerivation') or {}
    if derivation:
        mode = derivation.get('mode')
        facts = derivation.get('facts') or {}
        lines.append(
            u'管控边界派生: %s（来源 %s）'
            % (DERIVATION_LABELS.get(mode) or u'未选定',
               derivation.get('source') or u'—'))
        if facts:
            lines.append(
                u'影响事实（估算, 不是落库后的事实）: 输入里与 R07 不一致 %s 处; '
                u'整体重算会改 %s 片, 增量派生会改 %s 片'
                % (facts.get('inheritedDeviations', u'—'),
                   facts.get('fullRewrites', u'—'),
                   facts.get('incrementalRewrites', u'—')))
    plan = result.get('planFacts') or {}
    if plan:
        lines.append(u'plan: %s' % plan.get('planPath'))
        lines.append(u'plan SHA256: %s' % plan.get('sha256'))
        lines.append(u'plan 块数: %d（层范围 %s）'
                     % (plan.get('blocks') or 0,
                        u'、'.join(plan.get('layers') or []) or u'—'))
        lines.append(u'required 块号: %s'
                     % (u','.join(plan.get('required') or []) or
                        u'无（仍须整体审阅本轮方案）'))
        lines.append(u'已核保留: %d 块已承接（不再 required, 仍需随方案展示）'
                     % (plan.get('verifiedKeeps') or 0))
        if plan.get('resultResiduals'):
            lines.append(u'结果定位号: %s（融合／R07 后的新对象, 等落库后的新 plan 作答）'
                         % u','.join(plan['resultResiduals']))
        if plan.get('ssbjlxRewritten'):
            lines.append(u'R07 补写 SSBJLX: %d 处（终端残留按补写后的地类收）'
                         % plan['ssbjlxRewritten'])
        if plan.get('stage') == STAGE_BOUNDARY:
            # P2 没有村码绑定（不写库）, 也没有派生量; 说清「继承什么、不要什么」,
            # 免得人照着 S1 的习惯去找 P1／F1。
            lines.append(u'地类来源: 输入库里已落盘的地类结果（本段不重跑 R07, '
                         u'不要求 P1／F1）')
        else:
            lines.append(u'村码来源: %s（值只进 plan, 不打印）'
                         % (plan.get('villageCodeSource') or u'—'))
        if plan.get('review'):
            lines.append(u'审阅提示: %s' % plan['review'])
    if result['review']['count']:
        lines.append(u'待审 %d 条: %s（待审项不是人工批准保留, 也不授予例外资格）'
                     % (result['review']['count'],
                        u'、'.join(result['review']['locators']) or u'见清单'))
    residuals = result.get('residuals')
    if isinstance(residuals, dict):
        lines.append(u'SC-09 残留: %d 条（还能处置却没处置; 阻止本段完成与终态 verify; '
                     u'全量, 不截断）' % (residuals.get('count') or 0))
        if residuals.get('locators'):
            lines.append(u'SC-09 残留定位: %s'
                         % u'、'.join(residuals['locators']))
        if residuals.get('listPath'):
            lines.append(u'SC-09 残留清单: %s' % residuals['listPath'])
    evidence = result.get('evidence') or {}
    for label, key in ((u'台账', 'ledger'), (u'待审清单', 'reviewList'),
                       (u'摘要', 'summary')):
        item = evidence.get(key)
        if isinstance(item, dict) and item.get('path'):
            lines.append(u'%s: %s' % (label, item['path']))
    if result['mode'] == MODE_VERIFY:
        # verify 不声明「本段完成」: 它没有产物库, 也不认证整链。写「未声明」会让人以为
        # 它跑了个 apply; 写「是」又会被读成可转段／可交付。
        lines.append(u'本段完成声明: 不适用（verify 只读, 只称「本段通过」）')
    elif result['stageComplete'] is None:
        lines.append(u'本段完成: 未声明（本次不写库, 不得据此转段或交付）')
    else:
        lines.append(u'本段完成: %s；仍有待审: %s'
                     % (u'是' if result['stageComplete'] else u'否',
                        u'是' if result['needsReview'] else u'否'))
    if not result['deliverable']:
        lines.append(u'可交付: 否（%s）' % result['deliverableWhy'])
    red = (result['checks'].get('facts') or {}).get('simulatedHardcheckRed')
    if red:
        lines.append(u'模拟硬检红（照列, 不是通过）: %s' % u'、'.join(red))
    lines.append(u'未执行: %s' % u'；'.join(result['checks'].get('notRun') or []))
    if result['checks'].get('failed'):
        lines.append(u'失败: %s' % u'；'.join(
            str(item) for item in result['checks']['failed']))
    if result['problems']:
        lines.append(u'问题码: %s' % u','.join(
            sorted(set(str(item.get('code')) for item in result['problems']
                       if item.get('code'))) or [u'（无）']))
    lines.append(u'下一步: %s' % result['nextStep'])
    if result['evidenceRoot']:
        lines.append(u'本次证据: %s' % result['evidenceRoot'])
    return lines


def result_document(facts):
    """该次可安全交 agent 的结果（与 `来源.json` 同源）。"""
    document = {
        'contractId': RESULT_CONTRACT,
        'schemaVersion': RECORD_SCHEMA_VERSION,
        'mode': facts['mode'],
        'stage': facts['stage'],
        'stamp': facts['stamp'],
        'exitCode': facts['exitCode'],
        'write': {'state': facts['writeState'],
                  'started': facts['writeStarted'],
                  'written': facts['written']},
        'stageComplete': facts['stageComplete'],
        'needsReview': facts['needsReview'],
        'deliverable': facts['deliverable'],
        'deliverableWhy': facts['deliverableWhy'],
        'purpose': facts['purpose'],
        'purposeText': facts['purposeText'],
        'review': dict(facts['review']),
        'planFacts': (dict(facts['planFacts']) if facts.get('planFacts')
                      else None),
        'identity': {'input': (facts['inputs'][0] if facts['inputs'] else None),
                     'output': facts['output']},
        'evidence': dict(facts['evidence']),
        'evidenceRoot': facts['evidenceRoot'],
        'checks': dict(facts['checks']),
        'problems': list(facts['problems']),
        'nextStep': NEXT_STEP[facts['purpose']],
    }
    if facts.get('residuals') is not None:
        document['residuals'] = dict(facts['residuals'])
    if facts.get('gkbjDerivation') is not None:
        document['gkbjDerivation'] = dict(facts['gkbjDerivation'])
    document['human'] = human_lines(document)
    return document


def _write_json_file(path, document):
    """写 JSON 记录的**唯一入口**（测试据此注入「证据收尾失败」）。"""
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2,
                               sort_keys=True), encoding='utf-8')


def emit_run(run_dir, facts):
    """落 `result.json` 与 `来源.json`; 返回**两份材料的路径**。

    发布顺序: 先写 `result.json`（本次的可交视图）, 再把权威记录写到同目录
    的临时文件、**原子改名**成 `来源.json`。理由:

    * `来源.json` 是唯一权威, 它必须**最后**出现。先写它再写结果, 一旦结果因证据盘写不
      进去而失败, 目录里会留下一份写着「退出 0」的记录而没有结果——下一次调用就把它
      当成功来源, 失败靠「再写一次覆盖」来撤销, 而那次覆盖自己也可能是坏的;
    * 临时文件名不以 `来源.json` 结尾, 进程在中途死掉也不会被消费者认成记录; 残留文件
      本身不授予任何资格（消费者只认最终名, 且要核结果一致）。

    改名失败时把临时文件清掉再抛: 不留一个「半个权威记录」。

    返回路径而**不算摘要**: 两份材料都已经落定, 发布之后再去读它们（算哈希）只会给
    一次**已经成功**的发布增加失败面——读不出来就把成功报成退 3, 目录里却是完整可受理
    的记录。调用方只用这两个路径; 需要摘要的场合（来源登记回溯）各自按需计算。
    """
    result = result_document(facts)
    priv = _private_dir(run_dir)
    result_path = priv / RESULT_NAME
    _write_json_file(result_path, result)
    record_path = priv / RUN_RECORD_NAME
    staging = priv / (RUN_RECORD_NAME + '.tmp')
    try:
        _write_json_file(staging, facts)
        staging.replace(record_path)
    except (OSError, ValueError):
        try:
            staging.unlink()
        except OSError:
            pass
        raise
    return {'recordPath': str(record_path), 'resultPath': str(result_path)}


def write_dossier(run_dir, *, mode, stage, stamp, plan, freeze, worker_result,
                  reference_input, checks, output, note, manual_keeps=None,
                  ledger=None, extra=None):
    """私有 `执行核对.json`: 本次绑定与取用的事实, 不是 journal、不是批准源。

    `manual_keeps` 是**写后已核实**的地类人工保留事实（原区域／类别／身份 + 绑定
    输出哈希）, 只在 S1 apply 由 worker 的批准入口事实组装; 别处留空集并注明「未产生」,
    不凭空认证。`ledger` 记本次台账的哈希与**文件内行号**取用（检查／例外分别记）,
    不新建索引文件。未执行的业务检查逐项列在 `notRun`, 不填成通过。
    """
    document = {
        'schema': DOSSIER_CONTRACT,
        'stamp': stamp,
        'mode': mode,
        'stage': stage,
        'plan': plan,
        'frozenDecisions': freeze,
        'manualKeeps': (manual_keeps if manual_keeps is not None else
                        {'items': [],
                         'note': u'本次未产生已核实保留（plan 不写库, 保留事实在 '
                                 u'apply 落成）'}),
        'ledger': ledger,
        'workerResult': worker_result,
        'inputs': [dict(item) for item in reference_input],
        'output': output,
        'notRun': list(checks.get('notRun') or []),
        'note': note,
    }
    if extra:
        document.update(dict(extra))
    path = _private_dir(run_dir) / DOSSIER_NAME
    _write_json_file(path, document)
    return {'path': str(path), 'sha256': sha256_file(path),
            'bytes': path.stat().st_size}


def _join_evidence(plan=None, freeze=None, dossier=None, worker_result=None,
                   registration=None, ledger=None, review_list=None,
                   summary=None, residual_list=None):
    evidence = {'plan': plan,
                'frozenDecisions': freeze,
                'ledger': ledger,
                'reviewList': review_list,
                'summary': summary,
                'executionDossier': dossier,
                'workerResult': worker_result,
                'inheritedRun': inherited_evidence(registration or {})}
    if residual_list is not None:
        # S2 独有: SC-09 残留清单（全量）。S1 不给这一项, 证据形状保持原样。
        evidence['residualList'] = residual_list
    return evidence


# ---------------------------------------------------------------------------
# 5. scratch 与证据分寿命
# ---------------------------------------------------------------------------

def scratch_lifetime(scratch, exit_code, write_state, force_keep=False,
                     certified_pending=False):
    """本次 scratch 该留还是该清（**先定寿命, 再落证据, 最后才真清**）。

    退 0 与确定写前失败（2／4 且写状态 false）才清; 退 5、写状态不是 false、证据没收尾
    一律保留——那时现场就是证据, 自动删掉等于抹掉「谁也没批准过的那一半」。
    认证发布但本段未完结的待审中间库（受控中间库与全部私有证据已认证落盘）同样清理。
    不按年龄清历史 TEMP, 不删证据根。
    """
    if scratch is None:
        return {'path': None, 'remove': False, 'retained': False,
                'reason': 'NO_SCRATCH'}
    path = host_env.as_host_path(scratch)
    if force_keep:
        return {'path': str(path), 'remove': False, 'retained': True,
                'reason': 'EVIDENCE_UNSETTLED'}
    if exit_code == EXIT_BUSINESS and certified_pending:
        return {'path': str(path), 'remove': True, 'retained': False,
                'reason': 'CLEANED_AFTER_PENDING_APPLY'}
    if exit_code == EXIT_OK:
        return {'path': str(path), 'remove': True, 'retained': False,
                'reason': 'CLEANED_AFTER_OK'}
    if exit_code not in (EXIT_TECHNICAL, EXIT_BUSINESS):
        return {'path': str(path), 'remove': False, 'retained': True,
                'reason': 'POST_WRITE_KEPT'}
    if write_state != WRITE_FALSE:
        return {'path': str(path), 'remove': False, 'retained': True,
                'reason': 'WRITE_STATE_KEPT'}
    return {'path': str(path), 'remove': True, 'retained': False,
            'reason': 'CLEANED_AFTER_PREWRITE_FAILURE'}


def release_scratch(scratch, exit_code, write_state, certified_pending=False):
    """只清**本次自建** scratch（寿命判定见 `scratch_lifetime`）。"""
    lifetime = scratch_lifetime(scratch, exit_code, write_state,
                                certified_pending=certified_pending)
    if lifetime['remove'] and lifetime['path']:
        shutil.rmtree(lifetime['path'], ignore_errors=True)
    return {'released': lifetime['remove'], 'reason': lifetime['reason'],
            'retained': lifetime['retained'], 'path': lifetime['path']}


# ---------------------------------------------------------------------------
# 6. plan 模式: S1 只出方案, 本函数保证永不产生库
# ---------------------------------------------------------------------------

def _resolve_plan_source(input_db, source_run, continue_from):
    """只读推导 `clean plan --continue-from` 的 (input_db, source_run); 严格 fail-closed。"""
    if continue_from is None or not str(continue_from).strip():
        if input_db is None or not str(input_db).strip():
            raise CleanFailure(
                u'缺少 --input-db（或用 --continue-from 指定上一轮 apply 目录）',
                EXIT_TECHNICAL, WRITE_FALSE, code='ARGS_MISSING')
        return input_db, source_run
    if (input_db is not None and str(input_db).strip()) or \
            (source_run is not None and str(source_run).strip()):
        raise CleanFailure(
            u'--continue-from 不能与 --input-db 或 --source-run 同时传入',
            EXIT_TECHNICAL, WRITE_FALSE, code='SHORTCUT_CONFLICT')
    try:
        apply_dir = host_env.as_host_path(str(continue_from).strip())
    except host_env.Blocked:
        raise CleanFailure(
            u'--continue-from 路径不合法: 计划未生成、库未写（零写）',
            EXIT_TECHNICAL, WRITE_FALSE, code='CONTINUE_FROM_UNUSABLE')
    if not apply_dir.is_dir():
        raise CleanFailure(
            u'--continue-from 目录不存在: 计划未生成、库未写（零写）',
            EXIT_TECHNICAL, WRITE_FALSE, code='CONTINUE_FROM_UNUSABLE')
    evidence_dir, _layout = _resolve_private_dir(
        apply_dir, 'CONTINUE_FROM_UNUSABLE')
    record = _read_json_dict(evidence_dir / RUN_RECORD_NAME)
    if (record is None
            or record.get('contractId') != RUN_RECORD_CONTRACT
            or record.get('tool') != 'clean'
            or record.get('mode') != MODE_APPLY
            or record.get('exitCode') not in (EXIT_OK, EXIT_BUSINESS)
            or not isinstance(record.get('output'), dict)
            or record['output'].get('certified') is not True
            or _published_result_problem(evidence_dir / RESULT_NAME, record) is not None):
        raise CleanFailure(
            u'--continue-from 目录不是有效的已认证 apply 运行目录: 计划未生成、库未写（零写）',
            EXIT_TECHNICAL, WRITE_FALSE, code='CONTINUE_FROM_UNUSABLE')
    db_path = apply_dir / DB_NAME
    if not db_path.is_file():
        raise CleanFailure(
            u'--continue-from 目录缺少正式输出库: 计划未生成、库未写（零写）',
            EXIT_TECHNICAL, WRITE_FALSE, code='CONTINUE_FROM_UNUSABLE')
    return str(db_path), str(apply_dir)


def _resolve_verify_source(input_db, output_db, plan_file, decisions,
                           source_run, from_apply):
    """只读推导 `clean verify --from-apply` 的五项路径参数; 严格 fail-closed。"""
    if from_apply is None or not str(from_apply).strip():
        if any(val is None or not str(val).strip()
               for val in (input_db, output_db, plan_file)):
            raise CleanFailure(
                u'缺少必填参数: 须提供 --from-apply 或同时提供 --input-db、--output-db、--plan-file',
                EXIT_TECHNICAL, WRITE_FALSE, code='ARGS_MISSING')
        return input_db, output_db, plan_file, decisions, source_run
    if any(val is not None and str(val).strip()
           for val in (input_db, output_db, plan_file, decisions, source_run)):
        raise CleanFailure(
            u'--from-apply 不能与显式路径参数同时传入',
            EXIT_TECHNICAL, WRITE_FALSE, code='SHORTCUT_CONFLICT')
    try:
        apply_dir = host_env.as_host_path(str(from_apply).strip())
    except host_env.Blocked:
        raise CleanFailure(
            u'--from-apply 路径不合法: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    if not apply_dir.is_dir():
        raise CleanFailure(
            u'--from-apply 目录不存在: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    evidence_dir, _layout = _resolve_private_dir(
        apply_dir, 'FROM_APPLY_UNUSABLE')
    record = _read_json_dict(evidence_dir / RUN_RECORD_NAME)
    if (record is None
            or record.get('contractId') != RUN_RECORD_CONTRACT
            or record.get('tool') != 'clean'
            or record.get('mode') != MODE_APPLY
            or record.get('stage') != STAGE_BOUNDARY
            or record.get('exitCode') not in (EXIT_OK, EXIT_BUSINESS)
            or not isinstance(record.get('output'), dict)
            or record['output'].get('certified') is not True
            or _published_result_problem(evidence_dir / RESULT_NAME, record) is not None):
        raise CleanFailure(
            u'--from-apply 目录不是有效的已认证 S2 apply 运行目录: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    derived_output = apply_dir / DB_NAME
    if not derived_output.is_file():
        raise CleanFailure(
            u'--from-apply 目录缺少正式输出库: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    inputs = record.get('inputs') or []
    entry = inputs[0] if inputs and isinstance(inputs[0], dict) else {}
    raw_input = entry.get('path')
    if not isinstance(raw_input, str) or not raw_input.strip():
        raise CleanFailure(
            u'--from-apply 来源记录缺少输入库路径: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    try:
        derived_input = host_env.as_host_path(raw_input.strip())
    except host_env.Blocked:
        raise CleanFailure(
            u'--from-apply 来源记录中的输入库路径不合法: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    if not derived_input.is_file():
        raise CleanFailure(
            u'--from-apply 来源记录指向的输入库不存在: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    evidence = record.get('evidence') if isinstance(record.get('evidence'), dict) else {}
    plan_ref = evidence.get('plan') if isinstance(evidence.get('plan'), dict) else {}
    raw_plan = plan_ref.get('path')
    if not isinstance(raw_plan, str) or not raw_plan.strip():
        raise CleanFailure(
            u'--from-apply 来源记录缺少 plan 路径: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    try:
        derived_plan = host_env.as_host_path(raw_plan.strip())
    except host_env.Blocked:
        raise CleanFailure(
            u'--from-apply 来源记录中的 plan 路径不合法: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    if not derived_plan.is_file():
        raise CleanFailure(
            u'--from-apply 来源记录指向的 plan 文件不存在: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    frozen_ref = evidence.get('frozenDecisions')
    derived_decisions = None
    if isinstance(frozen_ref, dict) and frozen_ref:
        derived_decisions = evidence_dir / DECISION_FROZEN_NAME
        if not derived_decisions.is_file():
            raise CleanFailure(
                u'--from-apply 来源记录声明了冻结决定但文件缺失: 零业务写',
                EXIT_TECHNICAL, WRITE_FALSE, code='FROM_APPLY_UNUSABLE')
    reg = entry.get('registration') if isinstance(entry.get('registration'), dict) else {}
    derived_source_run = None
    raw_explicit = reg.get('explicitRunDir')
    if isinstance(raw_explicit, str) and raw_explicit.strip():
        try:
            cand = host_env.as_host_path(raw_explicit.strip())
            if cand.is_dir():
                derived_source_run = cand
        except host_env.Blocked:
            pass
    if derived_source_run is None:
        raw_rec = reg.get('recordPath')
        if isinstance(raw_rec, str) and raw_rec.strip():
            try:
                rec_path = host_env.as_host_path(raw_rec.strip())
                cand = clean_shared.run_root_of_record(rec_path)
                if cand is not None and cand.is_dir():
                    derived_source_run = cand
            except host_env.Blocked:
                pass
    return (
        str(derived_input),
        str(derived_output),
        str(derived_plan),
        (str(derived_decisions) if derived_decisions is not None else None),
        (str(derived_source_run) if derived_source_run is not None else None),
    )


def run_plan(input_db, out_dir, stage=STAGE_LANDUSE, launch=None, stamp=None,
             source_run=None, repository=None, village_code=None,
             arcgis_python=None, timeout=None, gkbj_derivation=None,
             derivation_origin=None, continue_from=None):
    """本段 plan: 只出方案, **结构上不产生库**。

    `launch(contract, working)` 回 worker 结果（就是 `clean_shared.run_worker(
    tolerate=True)` 的那个 dict）; 缺省实现起 py2 worker 的本段只读分支。

    四条硬边界: 来源不够格（S2 只认本段已完成的 S1／匹配的成功 S2）就**不进 worker**
    （退 2）、结果不可信就**不落计划**（退 2）、计划落盘后若本次证据没落成则把计划删掉
    并退 3（不交半可信 plan）、任何路径都不产出库。
    """
    _require_stage(stage)
    layer = PLAN_STAGE_LAYERS[stage][0]
    code_value = _normalized_village_code(village_code)
    mode, mode_origin = _resolve_plan_derivation(
        stage, gkbj_derivation, derivation_origin)
    started_at = _timestamp()
    stamp = (str(stamp).strip() if stamp else '') or \
        time.strftime('%Y%m%d-%H%M%S')
    input_db, source_run = _resolve_plan_source(
        input_db, source_run, continue_from)
    contract = prepare(MODE_PLAN, stage, input_db, out_dir)
    registration = registry_match(contract['input'], contract['inputSha256'],
                                  contract['inputBytes'], source_run)
    if continue_from is not None and str(continue_from).strip() and \
            stage == STAGE_LANDUSE and \
            registration.get('status') != REGISTRATION_MATCHED:
        raise CleanFailure(
            u'--continue-from 目录内的输出库与来源记录哈希不符: 计划未生成、库未写（零写）',
            EXIT_TECHNICAL, WRITE_FALSE, code='CONTINUE_FROM_UNUSABLE')
    carried = carried_keep_facts(contract['input'], registration, source_run,
                                 layer=layer)
    repo = dict(repository) if repository is not None else repository_facts()
    launcher = launch
    scratch = None
    plan_path = None
    plan_sha = None
    worker = None
    write_state = WRITE_FALSE
    run_dir_owned = False
    try:
        try:
            contract['outDir'].mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise CleanFailure('输出目录建不出来（%s）: %s'
                               % (type(exc).__name__, contract['outDir']),
                               EXIT_TECHNICAL, code='OUTPUT_DIR_EXISTS')
        run_dir_owned = True
        # 来源资格在**动 worker 之前**核: 拿不到信任就不花几分钟算一份不能用的方案。
        verdict = stage_source_verdict(registration, stage, contract['input'])
        if not verdict['ok']:
            raise CleanFailure(
                u'%s: 本段输入不受理, 计划未生成、库未写（零写）。%s'
                % (verdict['detail'], verdict['remedy']),
                EXIT_TECHNICAL, WRITE_FALSE, code=verdict['code'],
                problems=[{'code': verdict['code'],
                           'detail': verdict['detail'],
                           'remedy': verdict['remedy']}],
                paths={'input': host_env.host_path(contract['input']),
                       'record': registration.get('recordPath')})
        # S2 仅透传来源链里已有的模式, 缺失不影响本段检查。
        if stage == STAGE_BOUNDARY and mode is None:
            mode, mode_origin = source_derivation(registration)
        if launcher is None:
            launcher = _plan_launch(stage, code_value, carried['items'],
                                    _WorkerArgs(arcgis_python, timeout), mode)
        scratch = scratch_dir(MODE_PLAN, stamp)
        working = working_copy(contract, scratch)
        worker = launcher(dict(contract), dict(working))
        write_state = plan_write_state(worker)
        assert_input_unchanged(contract, write_state)
        if mode is None and _derivation_missing(worker):
            # 只在**本次确实没给模式**时按「等人选」处理: 给了模式却仍被 worker 报缺,
            # 那是协议矛盾, 走下面的 `plan_problems` 按技术失败停下。
            raise _derivation_required(worker, mode_origin)
        problems = plan_problems(worker)
        if problems:
            codes = sorted(set(item.get('code') for item in problems
                               if item.get('code')))
            remedy = ''
            if 'VILLAGE_CODE' in codes:
                # 「不行」必须配做法: 12 位村码推不出来时, 唯一的做法就是显式给。
                remedy = ('；12 位村码推不出来: 需要时显式给 --village-code '
                          '（12 位数字）, 或先补齐地类层的 BSM')
            # 只读 worker 无结果／状态不可信是**执行故障**（零写, 退 3）; 数据与前提码
            # 才是写前拒止（退 2）; 协议矛盾声称已写则连「没写」都不能断言（退 5）。
            if write_state == WRITE_UNKNOWN:
                exit_code = EXIT_POST_WRITE
            elif write_state == WRITE_FALSE and codes and set(codes).issubset(
                    ('WORKER_RESULT_MISSING', 'WORKER_NO_RESULT',
                     'WORKER_BAD_JSON', 'WORKER_TIMEOUT', 'WORKER_STATUS')):
                exit_code = EXIT_EXEC
            else:
                exit_code = EXIT_TECHNICAL
            raise CleanFailure(
                'plan 没有可信结果（%s）: 库未写, 不出计划; 先解决这条路再重跑%s'
                % (','.join(codes), remedy), exit_code, write_state,
                code=(codes[0] if len(codes) == 1 else 'WORKER_PROBLEMS'),
                problems=problems,
                paths={'input': host_env.host_path(contract['input'])})
        document = _plan_document_for(
            stage, contract, worker, stamp=stamp, carried=carried,
            source=verdict,
            derivation={'mode': mode, 'source': mode_origin,
                        'facts': _derivation_facts(worker)})
        try:
            sliver_plan.validate_plan(document)
        except sliver_plan.PlanError as exc:
            # 组装出来的计划自己不自洽: 那是输出自洽性缺陷, 退 2、不落盘。
            raise CleanFailure('plan 自检未过（%s）: 库未写, 不出计划' % exc,
                               EXIT_TECHNICAL, write_state,
                               code='PLAN_INVALID')
        plan_path, plan_sha = write_plan(contract, document)
        summary = plan_summary(document, plan_path, plan_sha)
        # 与 plan 里写的同一份范围（增量口径多 SC-20）: 记录与计划不许各说一套。
        scope = _check_scope(stage, mode)
        red = [name for name, item in (document.get('selfcheck') or {}).items()
               if not item.get('ok') and not item.get('fact')]
        checks = check_groups(
            (worker or {}).get('checks'),
            passed=[u'输入字节在运行前后一致（自检）',
                    u'plan 模式没有产出库（自检）',
                    u'plan 结构自检（validate_plan）'],
            pending=list(worker.get('review') or []),
            not_run=list(scope['deferred']) + list(scope['notRun']),
            facts_found={
                'checksDeclared': (worker or {}).get('checks') is not None,
                'registration': registration.get('status'),
                'sourceQualified': verdict.get('kind'),
                'checksJudged': list(scope['judged']),
                'factsOnly': list(scope.get('factsOnly') or []),
                # 模拟硬检红**照列**: 计划能生成不等于可以写, 更不等于可以交付。
                'simulatedHardcheckRed': red,
                'requiredUnanswered': summary['required'],
                'verifiedKeeps': summary['verifiedKeeps'],
                'villageCodeSource': summary['villageCodeSource'],
                'signatureFacts': '仅记录事实, 不作准入',
            })
        inputs = [_input_entry(contract['input'], 'input',
                               contract['inputSha256'], contract['inputBytes'],
                               _registration_facts(registration))]
        evidence = _join_evidence(
            plan=_evidence_file(plan_path),
            worker_result=worker_result_evidence(worker),
            registration=registration)
        lifetime = scratch_lifetime(scratch, EXIT_OK, write_state)
        scratch_facts = {'path': lifetime['path'],
                         'retained': lifetime['retained'],
                         'reason': lifetime['reason']}
        dossier = write_dossier(
            contract['outDir'], mode=MODE_PLAN, stage=stage,
            stamp=stamp, plan=evidence['plan'], freeze=None,
            worker_result=evidence['workerResult'],
            reference_input=inputs, checks=checks, output=None,
            note=PLAN_DOSSIER_NOTE[stage],
            extra={'gkbjDerivation': document.get('gkbjDerivation')})
        evidence['executionDossier'] = dossier
        facts = run_facts(
            mode=MODE_PLAN, stage=stage, stamp=stamp, started_at=started_at,
            finished_at=_timestamp(), exit_code=EXIT_OK,
            write_state=write_state, inputs=inputs, output=None,
            evidence=evidence, scratch=scratch_facts, checks=checks,
            review=list(worker.get('review') or []),
            repository=repo, evidence_root=str(contract['outDir']),
            plan_facts=summary, derivation=document.get('gkbjDerivation'))
        try:
            saved = emit_run(contract['outDir'], facts)
        except (OSError, ValueError) as exc:
            # 计划已经落盘但本次记录没落成: 那份计划不得作为审批依据——删掉它再退 2,
            # 不留一份没人能追到来源的可批方案。
            try:
                Path(plan_path).unlink()
            except OSError:
                pass
            raise CleanFailure(
                '本次运行记录没落成（%s）: 方案文件已删除, 不作为审批依据'
                % type(exc).__name__, EXIT_EXEC, write_state,
                code='EVIDENCE_WRITE_FAILED', keep_scratch=True,
                paths={'outDir': str(contract['outDir'])})
        if lifetime['remove']:
            shutil.rmtree(lifetime['path'], ignore_errors=True)
        result = result_document(facts)
        outcome = {'exitCode': EXIT_OK, 'mode': MODE_PLAN, 'stage': stage,
                   'written': False, 'writeState': write_state,
                   'stageComplete': None, 'needsReview': None,
                   'purpose': facts['purpose'],
                   'planPath': str(plan_path),
                   'planSha256': plan_sha,
                   'plan': summary,
                   'blocks': summary['blocks'],
                   'required': summary['required'],
                   'sc17': dict(document.get('sc17Simulated') or {}),
                   'inputSha256': contract['inputSha256'],
                   'registration': _registration_facts(registration),
                   'carriedKeeps': summary['verifiedKeeps'],
                   'recordPath': saved['recordPath'],
                   'resultPath': saved['resultPath'],
                   'result': result,
                   'human': result['human'],
                   'scratch': str(scratch)}
    except CleanFailure as failure:
        failure.paths.setdefault(
            'scratch', str(scratch) if scratch is not None else None)
        if run_dir_owned:
            _record_failure(
                contract, failure, mode=MODE_PLAN, stage=stage, stamp=stamp,
                started_at=started_at, registration=registration,
                repository=repo, plan=plan_path, freeze=None,
                declared=worker, scratch=scratch,
                checks_declared=(worker.get('checks')
                                 if isinstance(worker, dict) else None),
                derivation=(None if mode is None and not _derivation_facts(worker)
                            else {'mode': mode, 'source': mode_origin,
                                  'facts': _derivation_facts(worker)}))
        else:
            release_scratch(scratch, failure.exit_code, failure.write_state)
        raise
    return outcome


# ---------------------------------------------------------------------------
# 6b. S1 apply: 本次有效决定落成两层, 待审可落库
#
# 顺序是硬要求: 本次有效决定的业务前提 → 内存执行断言 → SC-13／13b（增量口径另有 SC-20）与派生
# 一致性 → 写两层 → 写后重读＋**只对 S1 输入**的 SC-19。S1 不跑 SC-09、不跑 K、
# 不设独立 verify。
#
# 三处**不**由本段做, 写在代码里免得下一个人顺手补上:
#   * 不新建批号／父 plan／执行范围提案／跨轮状态机: 循环在业务 agent;
#   * 不把待审项当人工保留: 它只进清单, 不授权、不派生例外登记表;
#   * 不把「退出 0」写成「本段完成」: 待审非空时 `stageComplete=false`。
# ---------------------------------------------------------------------------

LEDGER_NAME = clean_shared.LEDGER_NAME
REVIEW_LIST_NAME = '待裁决_碎面.csv'
SUMMARY_NAME = '碎面处理摘要.md'
WORKER_RESULT_NAME = 'worker_result.json'

# 待审输出与「本库不可交付」的固定措辞（摘要、结果、人读行共用一套）。
S1_UNAVAILABLE = u'管控未处置、本库不可交付'
S1_PENDING_HINT = (u'本段待审、不可交付: 请以本次输出库在**同一段**出新 plan, 审批台'
                   u'看过并明确确认后才 apply')
S2_DELIVERABLE_WHY = (u'待独立复核: 另进程 clean verify 未跑; 并入几何复核'
                      u'未实现（未复核并入）')
S2_PENDING_HINT = (u'本段待审、不可交付（退出 4, written: yes、stage_complete: no）: '
                   u'请以本次输出库在'
                   u'**同一段**出新 plan, 审批台看过并明确确认后才 apply; 首次运行'
                   u'不强制融合、不加拓扑兜底, 也不因此获得人工保留资格')
RESIDUAL_LIST_NAME = '残留清单_SC09.csv'

# 本段判定／延后／未执行的检查（事实表述, 不把未执行说成通过）。
# 这里只列**本段真的判过**的项; 「未执行」只有 `APPLY_NOT_RUN_BASE` 一处来源——
# 两边各写一份会让同一条检查在清单里出现两次, 人读时数不清到底漏了什么。
APPLY_CHECK_SCOPE = {
    STAGE_LANDUSE: {
        'judged': [u'SC-13／SC-13b（写前内存 + 写后重读）',
                   u'SC-19（写后, 只对 S1 输入）'],
    },
    STAGE_BOUNDARY: {
        'judged': [u'SC-13／SC-13b／SC-14（写前内存 + 写后重读, 最终两层）',
                   u'SC-11b／SC-16／SC-19（只相对 S2 输入: 新增管控区／原位保护）',
                   u'SC-09 残留清单（写前 + 写后各重判一次, 全量）'],
    },
}
APPLY_NOT_RUN_BASE = (
    u'K1–K3 管控层判据（属 S2 管控段, 地类段不跑）',
    u'SC-09 残留清单（S1 不跑 SC-09）',
    u'SC-14／SC-17 管控层项（属 S2）',
    u'母版参照 SC-16／SC-19 母版那一份（属修正链, 本命令没有母版）',
    u'问题库参照 SC-09 分组／SC-10 改动范围（属修正链, 本命令没有问题库）',
)
# S2 apply 的「未执行」: 地类那一侧整体不做（不重跑地类、不修地类几何、不重编）,
# 但也不能把 S2 真判过的项列进来——未执行清单只放**真的没做**的事。
S2_APPLY_NOT_RUN = (
    u'地类判据与地类写库（属 S1: 本段只写 GKBJ, 不重跑地类、不修地类几何、不重编）',
    u'R07 补写与地类派生量（属 S1）',
    u'独立 verify 的并入几何复核（未实现: 未复核并入）',
    u'母版参照 SC-16／SC-19 母版那一份（属修正链, 本命令没有母版）',
    u'问题库参照 SC-09 分组／SC-10 改动范围（属修正链, 本命令没有问题库）',
)
# apply 失败记录的「未执行」按段给: S2 apply 已经判过 SC-13／13b／14／18／11b／16／
# 19／09, 不能沿用 plan 那份「都要写后的库、本批不写库」的话。S1 apply 的失败记录保持
# 原样（`NOT_RUN_BY_STAGE`）, 免得同一份证据的措辞被顺手改掉。
NOT_RUN_BY_STAGE_APPLY = {
    STAGE_BOUNDARY: S2_APPLY_NOT_RUN,
}

# ---- 独立终态复核（C3）: 只读本次 S2 两端 ---------------------------------
VERIFY_SUMMARY_NAME = u'终态复核摘要.md'
# verify 不该写的两样东西: 任何库、台账。台账只**读**输出目录里的那一份（行号取用
# 绑定它的 sha256）, 不新建、不追加——复核对历史没有新事实。
VERIFY_DELIVERABLE_WHY = (
    u'「本段通过」不等于可交付: 只核本次 S2 输入／输出, 不是整链通过、不是官方质检'
    u'通过; 母版／问题库参照、并入几何复核、长宽比未做（逐项见未执行清单）')
# 与 worker 侧 `arcpy_clean_shared.S2_VERIFY_NOT_RUN` **逐字一致**: 两处都会往
# `checks.notRun` 里写一遍, 措辞不同就会在「未执行」里出现两条同义项, 让漏项看起来比
# 实际多（`check_groups` 只按整行去重）。改一处必须同时改另一处。
S2_VERIFY_NOT_RUN = (
    u'地类判据与地类写库（属 S1: verify 只读, 不重跑地类、不修几何、不重编）',
    u'R07 补写与地类派生量（属 S1）',
    u'独立 verify 的并入几何复核（未实现: 未复核并入）',
    u'形状判定的长宽比那一半（未实现: 只实现等效宽度 < 0.2 m）',
    u'母版参照 SC-16／SC-19 母版那一份（属修正链, 本命令没有母版）',
    u'问题库参照 SC-09 分组／SC-10 改动范围（属修正链, 本命令没有问题库）',
)

# 这些码说明「人的答复兑现不了」, 不是实现缺陷（业务前提 → 退 4）。
PREMISE_PROBLEM_CODES = tuple(clean_shared.REASK_CODES) + (
    'HUMAN_DECISION_MISS', 'DECISION_UNMATCHED', 'TARGET_GONE', 'TARGET_STALE')


def _plan_error_exit(exc):
    """`PlanError.kind` → 退出码: 绑定类退 4（业务前提）, 形态类退 2。"""
    return (EXIT_BUSINESS if getattr(exc, 'kind', 'format') == 'binding'
            else EXIT_TECHNICAL)


def _actual_input(contract):
    """本次**实际输入**的内容身份: plan 的输入项据此核, 不要求旧路径还在。"""
    return {'path': host_env.host_path(contract['input']),
            'sha256': contract['inputSha256']}


def _worker_write_state(worker):
    """worker 自报的写事实 → 三态（不拿「候选文件在不在」推, 候选是 py3 建的副本）。"""
    if not isinstance(worker, dict) or not worker or worker.get('resultMissing'):
        return WRITE_UNKNOWN
    if worker.get('written'):
        return WRITE_TRUE
    if worker.get('writeStarted'):
        return WRITE_UNKNOWN
    return WRITE_FALSE


def _worker_failure(worker, write_state, problems, exec_on_missing=False):
    """把 worker 的阻断翻译成**退出码与理由**（分类优先级, 不降级为待审）。

    顺序: 已写／无法排除写入 → 5; 业务前提（答复兑现不了）→ 4; 其余技术阻断 → 2,
    只读出口拿不到 worker 结果（`exec_on_missing`）是零写执行故障 → 3。
    `EXEC_*` 属于实现／证据错误, 不在业务前提白名单里, 因此永远不会被当成待审。
    """
    codes = sorted(set(item.get('code') for item in problems
                       if isinstance(item, dict) and item.get('code')))
    premise = [code for code in codes if code in PREMISE_PROBLEM_CODES]
    if write_state in (WRITE_TRUE, WRITE_UNKNOWN):
        exit_code = EXIT_POST_WRITE
        code = 'POST_WRITE_FAILURE'
        verdict = u'已写／可能已写之后失败: 停在现场, 不自动重试, 不把现场当成果'
    elif premise:
        exit_code = EXIT_BUSINESS
        code = premise[0]
        verdict = (u'本次有效决定的业务前提不成立（%s）: 零业务写、无输出库; 核对或'
                   u'重答后从原输入在新目录重试' % u','.join(premise))
    else:
        exit_code = (EXIT_EXEC if exec_on_missing and worker.get('resultMissing')
                     else EXIT_TECHNICAL)
        if len(codes) == 1:
            code = codes[0]
        elif worker.get('verifyOnly'):
            code = 'VERIFY_BLOCKED'
        elif text_of(worker.get('stage')) == STAGE_BOUNDARY:
            code = 'S2_APPLY_BLOCKED'
        else:
            # 多个问题码时留一个兜底名: 名字按**哪一段**取, 不沿用 S1 的名字冒充
            # （S2／verify 也会走到这里）。
            code = 'S1_APPLY_BLOCKED'
        verdict = u'写前技术阻断: 零业务写、无输出库'
    detail = u'%s（%s）' % (verdict, u','.join(codes) or u'（无问题码）')
    hint = u''
    for item in problems:
        if not isinstance(item, dict):
            continue
        text = text_of(item.get('detail')).strip()
        if text:
            hint = text.splitlines()[0][:160]
            break
    if hint:
        # 人读的那一行要指向真实证据: 只给问题码, 人还得翻 result.json 才知道是哪一项
        # 红了（例如「写后硬检未通过: SC-19」）。只取**第一条**理由——键名说「首个」,
        # 拼一长串会让人以为那就是全部原因。
        detail = u'%s；首个理由: %s' % (detail, hint)
    return CleanFailure(detail, exit_code, write_state, code=code,
                        problems=problems)


def _candidate_copy(working, scratch):
    """本次写目标: 输入副本的**字节副本**（candidate 在 scratch, 从不直接写输入）。"""
    source = host_env.as_host_path(working['path'])
    candidate = source.with_name('candidate.mdb')
    if not str(candidate).isascii():
        raise CleanFailure('候选库不是 ASCII 路径（%s）' % candidate,
                           EXIT_TECHNICAL, code='SCRATCH_NOT_ASCII')
    try:
        shutil.copyfile(str(source), str(candidate))
    except OSError as exc:
        raise CleanFailure('候选库复制失败（%s）: 库未写'
                           % type(exc).__name__, EXIT_TECHNICAL,
                           code='COPY_FAILED',
                           paths={'working': str(source)})
    if sha256_file(candidate) != working['sha256']:
        raise CleanFailure('候选库与输入副本不是同一份字节: 复制途中被改动, 停下报告',
                           EXIT_TECHNICAL, code='COPY_MISMATCH',
                           paths={'candidate': str(candidate)})
    return candidate


def _apply_job(contract, working, candidate, document, effective, carried,
               village_code):
    """S1 apply 的 job JSON: 只带运算副本、候选、本次有效决定与承接事实。"""
    codes = clean_shared.load_layer_codes()
    work_dir = Path(working['path']).parent
    overrides = []
    for label in sorted(effective, key=lambda item: sliver_plan.label_index(
            item, sliver_plan.BLOCK_PREFIX)):
        item = effective[label]
        overrides.append({u'层': item.get(u'层'), u'块号': item.get(u'块号'),
                          u'决定': item.get(u'决定'),
                          u'并入对象': item.get(u'并入对象'),
                          u'目标身份': item.get(u'目标身份') or u'',
                          u'理由': item.get(u'理由') or u''})
    return {
        'mode': 'clean',
        'cleanStage': STAGE_LANDUSE,
        'villageDb': host_env.host_path(working['path']),
        'writeDb': host_env.host_path(candidate),
        'scratch': host_env.host_path(work_dir / 's1_apply_scratch.gdb'),
        'absoluteTolerance': 1e-6,
        'gkbjLayerCode': codes['layerCodes']['GKBJ'],
        'ysdmByLayer': {'GKBJ': codes['ysdm']['GKBJ'],
                        'GHDLTB': codes['ysdm']['GHDLTB']},
        'r07Rules': host_env.host_path(clean_shared.R07_RULES),
        'overrides': overrides,
        'planOnly': False,
        'carriedKeeps': [dict(item) for item in carried or []],
        'villageCode': village_code,
        # apply 照着 **plan 绑定的那个模式** 做: 命令行不再给一次, 免得"计划里写的"
        # 与"执行时选的"不是同一件事。
        'gkbjDerivation': (document.get(DERIVATION_FIELD) or {}).get('mode'),
        'result': host_env.host_path(work_dir / 'worker_result.json'),
    }


def _landuse_apply_launch(args, document, effective, carried):
    """默认的 `launch`: 起 py2 worker 的 S1 **apply** 分支, 结果原样交回。"""
    code_value = (document.get('villageCode') or {}).get('value')

    def launch(contract, working, candidate, work_dir):
        job = _apply_job(contract, working, candidate, document, effective,
                         carried, code_value)
        return clean_shared.run_worker(args, job, work_dir, tolerate=True)
    return launch


def _read_ledger_at(directory):
    """读某个运行目录里的台账; 没有就是空集合, 读不出来就退 2（资料不可信）。"""
    if directory is None:
        return []
    evidence_dir, _layout = _resolve_private_dir(directory)
    source = evidence_dir / LEDGER_NAME
    if not source.is_file():
        return []
    try:
        return [dict(row) for row in clean_shared.read_ledger(source)]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise CleanFailure('承接的台账读不出来（%s）: 资料不可信, 不拿它当历史'
                           % type(exc).__name__, EXIT_TECHNICAL, WRITE_FALSE,
                           code='LEDGER_UNREADABLE',
                           paths={'ledger': str(source)})


def _boundary_apply_job(contract, working, candidate, document, effective,
                        carried, carried_land, village_code,
                        previous_ledger=None, derivation=None):
    """S2 apply 的 job JSON: 运算副本、候选、本次有效决定与**两段**承接事实。

    与 S1 的差异都是「本段真的不做地类」带来的: 不带 `previousBlocks`（S2 不增量判
    块）, 不带地类派生量; 但**要带** S1 已核的地类保留事实与 S1 的地类台账行——
    SC-13／13b 拿最终两层核台账, 少了地类那半本账就会把继承的保留行判成漏行。
    """
    codes = clean_shared.load_layer_codes()
    work_dir = Path(working['path']).parent
    overrides = []
    for label in sorted(effective, key=lambda item: sliver_plan.label_index(
            item, sliver_plan.BLOCK_PREFIX)):
        item = effective[label]
        overrides.append({u'层': item.get(u'层'), u'块号': item.get(u'块号'),
                          u'决定': item.get(u'决定'),
                          u'并入对象': item.get(u'并入对象'),
                          u'目标身份': item.get(u'目标身份') or u'',
                          u'理由': item.get(u'理由') or u''})
    return {
        'mode': 'clean',
        'cleanStage': STAGE_BOUNDARY,
        'villageDb': host_env.host_path(working['path']),
        'writeDb': host_env.host_path(candidate),
        'scratch': host_env.host_path(work_dir / 's2_apply_scratch.gdb'),
        'absoluteTolerance': 1e-6,
        'gkbjLayerCode': codes['layerCodes']['GKBJ'],
        'ysdmByLayer': {'GKBJ': codes['ysdm']['GKBJ'],
                        'GHDLTB': codes['ysdm']['GHDLTB']},
        'overrides': overrides,
        'planOnly': False,
        'carriedKeeps': [dict(item) for item in carried or []],
        'carriedLandKeeps': [dict(item) for item in carried_land or []],
        # 承接的完整台账行（S1 的地类行 + 更早的管控行）: 账目检查要它, 但不重写台账
        # ——台账由 py3 侧按字节承接前次文件再加本轮行。
        'previousLedger': [dict(row) for row in (previous_ledger or [])],
        # 本段不重跑地类; 只透传已有模式作为来源事实。
        'gkbjDerivation': derivation,
        'villageCode': village_code,
        'result': host_env.host_path(work_dir / 'worker_result.json'),
    }


def _boundary_apply_launch(args, document, effective, carried, carried_land,
                           previous_ledger=None, derivation=None):
    """默认的 `launch`: 起 py2 worker 的 S2 **apply** 分支, 结果原样交回。"""
    code_value = (document.get('villageCode') or {}).get('value')

    def launch(contract, working, candidate, work_dir):
        job = _boundary_apply_job(contract, working, candidate, document,
                                  effective, carried, carried_land, code_value,
                                  previous_ledger, derivation)
        return clean_shared.run_worker(args, job, work_dir, tolerate=True)
    return launch


def _ledger_signature(row):
    """历史行去重用的业务签名: **不含**主键与块号（重编编号会变, 业务事实不变）。"""
    values = []
    for name in ledger_key_columns():
        values.append(u'' if row.get(name) is None else text_of(row.get(name)))
    return tuple(values)


def ledger_key_columns():
    """台账列里除去「主键／块号」的那些（历史去重与行号取用都按它）。"""
    drop = (u'主键', u'块号')
    return tuple(name for name in clean_shared.LEDGER_COLUMNS if name not in drop)


def text_of(value):
    if value is None:
        return u''
    return value if isinstance(value, str) else str(value)


def _ledger_rows(previous_rows, current_rows):
    """承接前次完整台账 + 本次真实动作 → 本次应保存的**全量**行。

    返回 `(rows, origins)`: `origins[i]` 是这一行在前次台账里的下标（历史行）, 本轮
    追加的行是 `None`——行号取用的换算靠它, 不靠按内容再猜一次。

    规则:

    * 前次行是**历史**, 一律保留（被并掉的块在本次台账里不再出现, 不能因此丢掉）;
    * 本次重算出来的同一业务事实不再重复追加（重跑同一段不产生重复行）;
    * 只保留地类层的行: 管控行属 S2, 本段不写也不删它们之外的东西——但 S1 的台账
      文件里不放管控行（S2 首次复制 S1 台账再追加管控行）。
    """
    current = [dict(row) for row in current_rows or []]
    seen = set(_ledger_signature(row) for row in current)
    rows = []
    origins = []
    for index, row in enumerate(previous_rows or []):
        row = dict(row)
        if (row.get(u'层') or '') != sliver_plan.LAYER_LANDUSE:
            continue
        if _ledger_signature(row) in seen:
            continue
        rows.append(row)
        origins.append(index)
    rows.extend(current)
    origins.extend([None] * len(current))
    return rows, origins


def _read_previous_ledger(previous_dir, expected=()):
    """读承接目录里的台账; **没有可核的登记时**才是合法空集合。

    `expected` 是来源材料登记过的台账哈希（前一份执行核对的 `ledger.sha256`; 那份
    资料本身的身份在 `carried_keep_facts` 里已按来源记录核过）。登记过就说明那次运行
    确实写过台账:

    * 文件不在 → 资料失配, 退 2（不能把「读不到」降级成「本轮没有历史」）;
    * 字节对不上 → 资料失配, 退 2（行号与内容都不再是那份资料说的那一份）;
    * 一个都没登记（未登记来源、更早的运行没有这项证据）→ 没有可核对象, 按无历史
      处理。这是合法的空集合, 不是失配。
    """
    if previous_dir is None:
        return []
    evidence_dir, _layout = _resolve_private_dir(previous_dir)
    path = evidence_dir / LEDGER_NAME
    recorded = [value for value in expected if value]
    if not path.is_file():
        if recorded:
            raise CleanFailure(
                u'承接目录里的 %s 不见了（资料登记 %s）: 资料与来源对不上, 计划未生成、'
                u'库未写（零写）。曾被并入的历史行只在这份台账里, 不能把它当成'
                u'「本轮没有历史」' % (LEDGER_NAME, recorded[0][:12]),
                EXIT_TECHNICAL, WRITE_FALSE, code='LEDGER_MISSING',
                paths={'ledger': str(path)})
        return []
    try:
        rows = [dict(row) for row in clean_shared.read_ledger(path)]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise CleanFailure('承接的台账读不出来（%s）: 资料不可信, 不拿它当历史'
                           % type(exc).__name__, EXIT_TECHNICAL, WRITE_FALSE,
                           code='LEDGER_UNREADABLE',
                           paths={'ledger': str(path)})
    if recorded:
        actual = sha256_file(path)
        for value in recorded:
            if value != actual:
                raise CleanFailure(
                    u'承接的台账与资料登记的不是同一份（登记 %s／现场 %s）: 台账被'
                    u'删改或换成了别次运行的, 行号取用不能据它成立, 计划未生成、'
                    u'库未写（零写）' % (value[:12], actual[:12]),
                    EXIT_TECHNICAL, WRITE_FALSE, code='LEDGER_SOURCE_MISMATCH',
                    paths={'ledger': str(path)})
    return rows


def _previous_ledger_selection(prior_facts, previous_rows):
    """前一份**已绑定**的例外行 → 前次台账里的下标。

    * 前一份资料里没有 `usedForExceptions`（plan、更早的运行、其它工具写的）时返回
      `None`: 没有可承接的取用关系, 由调用方按历史口径处理前缀行;
    * 有就逐条核行号在本文件内还指向**同一块**（块号／层一致）且那行确实是保留／
      人工偏离, 对不上即资料失配退 2——行引用被换过就不猜, 也不凭空补资格。
    """
    if not isinstance(prior_facts, dict) or \
            'usedForExceptions' not in prior_facts:
        return None
    selected = prior_facts.get('usedForExceptions') or []
    indexes = []
    for item in selected:
        if not isinstance(item, dict):
            raise CleanFailure(u'前一份执行核对里的例外行不是对象: 资料不可信, '
                               u'计划未生成、库未写', EXIT_TECHNICAL,
                               WRITE_FALSE, code='LEDGER_SELECTION_MISMATCH')
        try:
            line = int(item.get('line'))
        except (TypeError, ValueError):
            raise CleanFailure(u'前一份执行核对里的例外行没有合法行号: 资料不可'
                               u'信, 计划未生成、库未写', EXIT_TECHNICAL,
                               WRITE_FALSE, code='LEDGER_SELECTION_MISMATCH')
        index = line - 2
        if index < 0 or index >= len(previous_rows):
            raise CleanFailure(
                u'前一份执行核对取用的第 %d 行不在台账里（台账 %d 行数据行）: 行引用'
                u'与文件对不上, 计划未生成、库未写（零写）'
                % (line, len(previous_rows)), EXIT_TECHNICAL, WRITE_FALSE,
                code='LEDGER_SELECTION_MISMATCH')
        row = previous_rows[index]
        if text_of(row.get(u'块号')) != text_of(item.get(u'块号')) or \
                text_of(row.get(u'层')) != text_of(item.get(u'层')):
            raise CleanFailure(
                u'台账第 %d 行已经不是执行核对取用的那一块（记录 %r／%r）: 行引用被'
                u'换过, 计划未生成、库未写（零写）'
                % (line, item.get(u'块号'), item.get(u'层')),
                EXIT_TECHNICAL, WRITE_FALSE,
                code='LEDGER_SELECTION_MISMATCH')
        if index not in indexes:
            indexes.append(index)
    return indexes


def _ledger_region_key(row):
    """同一**原区域**的粗身份: 层 + 台账面积 + 质心（判据侧也是这么认块的）。

    不拿块号／主键当跨轮键: 重编编号会变, 不同轮的同号块又是两块。台账只记两位小数
    的质心与四位小数的面积, 所以这里也按台账自己的写法归一。
    """
    area = row.get(u'面积_m2')
    try:
        area_text = u'%.4f' % float(area)
    except (TypeError, ValueError):
        area_text = text_of(area)
    return (text_of(row.get(u'层')).upper(), area_text,
            text_of(row.get(u'质心')).replace(u' ', u''))


def _ledger_row_selected(row):
    return ledger_row_selected(text_of(row.get(u'标记')), row)


def _current_exception_indexes(rows, current_count, prior_indexes):
    """当前**还有效**的例外行（本文件内下标）→ `(下标: 来源, 歧义行号)`。

    「当前有效」只看三件事, 不看旧行的 `处置` 文字本身:

    * **本轮实际结果**: 追加在末尾的本次行里处置=保留／标记含人工偏离的进取用;
    * **承接的仍有效保留**: 前一份执行核对绑定过的取用行继续有效（取消的行不在那份
      取用里, 所以此处不会被重新激活）;
    * **本轮明确改判**: 同一原区域在本轮的结论以本轮为准——旧保留被并走就由此退出
      当前取用（它仍留在完整台账里）; 本轮同区域又记了一条保留时, 取用由本轮那行
      承担, 旧行不再重复进例外。本轮同区域出现**互相矛盾**的多条结论（有的保留、
      有的并入）时无法唯一确定, 记进歧义清单交给调用方停下报告——不猜, 也不把可能
      已取消的保留继续当当前事实。处置为空／待审的行**不是结论**, 不动取用关系。
    """
    offset = max(0, len(rows) - current_count)
    regions = {}
    for index in range(offset, len(rows)):
        regions.setdefault(_ledger_region_key(rows[index]), []).append(index)
    active = {}
    ambiguous = []
    for index in prior_indexes or []:
        row = rows[index]
        if not _ledger_row_selected(row):
            continue
        matches = [item for item in regions.get(_ledger_region_key(row), [])
                   if item != index]
        if matches:
            verdicts = set(text_of(rows[item].get(u'处置')) for item in matches)
            if len(verdicts) > 1:
                # 互相矛盾: 旧保留是否已被并走无法唯一确定 -> 停下报告（下面 active
                # 仍然记承接, 但调用方见 ambiguous 即退 3, 不会真用它）。
                ambiguous.append(index + 2)
            elif verdicts == set([u'保留']):
                # 本轮同区域又记了一条保留: 取用由**本轮那行**承担, 旧行不再重复
                # 进例外（否则同一区域会在例外登记里出现两条）。
                continue
            elif verdicts & set([u'合并', u'并入']):
                # 本轮明确并走: 旧保留只留历史, 不参与当前兑现与例外。
                continue
            # 其余（处置为空／待审／其它非结论）: 本轮还没给结论, 旧保留继续有效。
        active[index] = u'承接'
    for index in range(offset, len(rows)):
        if _ledger_row_selected(rows[index]):
            active[index] = u'本轮'
    return active, ambiguous


def _ledger_entry_facts(path, rows, current_rows, carried_from,
                        inherited=None, prior_lines=None):
    """台账事实: 哈希 + **本文件内**行号取用（检查／例外分别记）, 单表头。

    完整历史行一行不删（`usedForChecks` 是全量, 转移／净额／范围变化要按各自契约取
    完整已发生历史）; `usedForExceptions` 只放**当前还有效**的那几行, 每条注明它是
    本轮结果还是承接来的。`prior_lines` 是前一份已绑定取用行换算到本文件的行号;
    给 `None` 表示没有可承接的取用证据, 前缀行按历史口径参与判定。
    """
    rows = list(rows or [])
    path = Path(path)
    digest = sha256_file(path)
    current_count = len(current_rows or [])
    offset = max(0, len(rows) - current_count)
    if prior_lines is None:
        prior_indexes = [index for index in range(offset)
                         if _ledger_row_selected(rows[index])]
        bound = False
    else:
        prior_indexes = [line - 2 for line in prior_lines]
        bound = True
    active, ambiguous = _current_exception_indexes(rows, current_count,
                                                   prior_indexes)
    if ambiguous:
        # 这一轮已经写过库了（本函数只在发布之后组装台账事实）。承接行是否已被取消
        # 无法唯一确定, 就不能据此产出例外: 宁可退 5 停在现场, 也不把可能已取消的
        # 保留写成当前例外（防止重新激活历史资格）。
        raise CleanFailure(
            u'台账里 %s 行的当前取用无法唯一确定: 它们记的原区域在本轮台账里对应'
            u'多条互相矛盾的结论（有的保留、有的并入）, 分不清旧保留是否已被并走。'
            u'该库已写、未认证: 先在审批台把这几块答成同一个结论, 再从原输入重跑'
            % u','.join(str(line) for line in ambiguous),
            EXIT_POST_WRITE, WRITE_TRUE, code='LEDGER_SELECTION_AMBIGUOUS',
            paths={'ledger': host_env.host_path(path)})
    checks_rows = []
    exception_rows = []
    for index, row in enumerate(rows):
        line = index + 2                     # 第 1 行是表头
        entry = {'line': line, u'块号': text_of(row.get(u'块号')),
                 u'层': text_of(row.get(u'层')),
                 u'处置': text_of(row.get(u'处置')),
                 # 这行是不是**现在**还有效的那一条事实（本轮结果或仍有效的承接）
                 'current': index >= offset or index in active}
        checks_rows.append(entry)
        if index in active:
            exception_rows.append({
                'line': line, u'块号': entry[u'块号'], u'层': entry[u'层'],
                u'类别': (u'偏离' if has_deviation_marker(
                    text_of(row.get(u'标记'))) else u'保留'),
                u'取用': active[index]})
    facts = {
        'path': host_env.host_path(path),
        'sha256': digest,
        'bytes': path.stat().st_size,
        'rows': len(rows),
        'currentRows': current_count,
        'historyRows': len(rows) - current_count,
        'carriedFrom': carried_from,
        'usedForChecks': checks_rows,
        'usedForExceptions': exception_rows,
        # 取用关系的来历: 承接有没有绑定证据、哪些行因原区域无法唯一对上而保持原样
        'exceptionSource': {
            'bound': bound,
            'carried': len([item for item in exception_rows
                            if item[u'取用'] == u'承接']),
            'current': len([item for item in exception_rows
                            if item[u'取用'] == u'本轮']),
            'ambiguousLines': list(ambiguous)},
        'note': (u'行号是本台账文件内的引用（表头为第 1 行）, 绑定上方 sha256; '
                 u'完整历史一行不删, 例外只记**当前还有效**的行（本轮结果或仍有效的'
                 u'承接）, 已取消的保留只留历史; 待审行不伪装保留, 不参加例外派生'),
    }
    if inherited is not None:
        facts['inherited'] = dict(inherited)
        facts['note'] = (
            u'行号是本台账文件内的引用（表头为第 1 行）, 绑定上方 sha256; 前次完整'
            u'台账按**字节**承接在前（前缀不变, 单表头）, 本轮行追加在后——不是从头'
            u'重来, 已并入的历史行不丢; 例外只记**当前还有效**的行（本轮结果或仍有效'
            u'的承接）, 已取消的保留只留历史; 待审行不伪装保留, 不参加例外派生')
    return facts


def _ledger_prior_lines(origins, prior_indexes):
    """把前次台账的下标换算成本文件的行号（表头第 1 行）; 没承接证据时给 None。"""
    if prior_indexes is None:
        return None
    position_of = {}
    for position, origin in enumerate(origins):
        if origin is None or origin in position_of:
            continue
        position_of[origin] = position
    return sorted(set(position_of[index] + 2 for index in prior_indexes
                      if index in position_of))


def _write_ledger_bundle(run_dir, current_rows, previous_rows=None,
                         prior_indexes=None, carried_from=None):
    """全量重写台账（`write_ledger` 覆盖写）, 并给出**文件内行号**取用事实。

    `write_ledger` 一次写整份: 只传本次行会把历史行冲掉, 所以先承接前次的完整台账
    再记本次动作。行号是**本文件内**的引用（表头是第 1 行）, 绑定本次台账哈希, 不新建
    索引文件。承接哪一份台账由调用方按来源解析好再传进来（显式 `--source-run`、库旁
    来源匹配、库移动后的显式来源走同一条解析）。
    """
    previous_rows = [dict(row) for row in previous_rows or []]
    rows, origins = _ledger_rows(previous_rows, current_rows)
    path = _private_dir(run_dir) / LEDGER_NAME
    clean_shared.write_ledger(path, rows)
    return rows, _ledger_entry_facts(
        path, rows, current_rows, carried_from,
        prior_lines=_ledger_prior_lines(origins, prior_indexes))


def _boundary_ledger_rows(previous_rows, current_rows):
    """`(历史行, 本轮新增行)`: 历史**全量**保留, 本轮只追加历史里没有的行。

    与 `_ledger_rows` 的差别有两处, 都是「S2 的台账是承接来的」造成的:

    * 历史**两层都留**（S1 的地类行是本段不重跑地类的证据, 更早的管控行是同段再跑
      时要保留的记录）;
    * 去重方向反过来: 前次文件按字节承接在前, 所以能省的只有**本轮行**——历史行被
      从文件里删掉就不再是「前缀完整」了。
    """
    history = [dict(row) for row in previous_rows or []]
    seen = set(_ledger_signature(row) for row in history)
    current = []
    for row in current_rows or []:
        row = dict(row)
        if _ledger_signature(row) in seen:
            continue
        current.append(row)
    return history, current


def _ledger_previous_dir(source_run, registration, input_db):
    """承接哪一份台账: 显式旧运行目录优先, 否则**已匹配来源**所在的运行目录。

    两条入口对应两件事, 解析语义两段共用（S1 也走这里, 不另造一套自动发现）:

    * 显式 `--source-run`: 调用者点名的旧运行目录（库搬走、原位置不再提供时也照做）;
      但那份来源记录若**明确说它不是这份库的**（`mismatch`: 输出哈希／字节不同、记录
      读不出来、不是本工具写的）, 目录里的台账说的也是别的库的账——在返回之前就停下:
      零写、退 2, 不能静默丢掉历史, 也不能借失配来源把旧资格导进本轮。
      这一条**不看**保留集合是否为空、也**不看**执行核对资料在不在: 台账承接只认来源
      记录与本次输入是否同一份; 显式来源为 `unregistered`（目录只有台账、没有记录）
      仍是合法用法, 照常承接; matched 的同字节移动也照常承接。
    * 库旁隐式匹配: 输入库旁边那份**已经按输出哈希认过**的来源记录所在目录——认的是
      记录与哈希, 不是「目录里碰巧有 CSV」。所以这里要求该次登记就是 `matched`:
      记录在、哈希不符（`mismatch`）或读不出来时, 那份台账说的不是眼前这份库, 不能
      拿它当承接来源; 库旁还有同名文件也一样（没有登记值可核）。
    * 两个都没有（未登记的普通 S1 人工输入）: 没有已绑定的旧运行, 返回 `None`。库旁
      就算有同名文件也不当来源——没有登记哈希, 认不出它是谁的台账。

    `input_db` 只保留调用形状（两段同一入口）, 不再用它从库旁猜目录: 那会绕过「按
    输出哈希认来源」这一步。
    """
    if source_run is not None:
        try:
            previous = host_env.as_host_path(source_run)
        except host_env.Blocked as exc:
            raise CleanFailure('--source-run 路径不合法（%s）: 本次不写库' % exc,
                               EXIT_TECHNICAL, WRITE_FALSE,
                               code='SOURCE_RUN_UNUSABLE')
        if (registration or {}).get('status') == REGISTRATION_MISMATCH:
            # 真正的原因是**旧来源记录与本次输入不符**, 不是台账字节坏了: 复用同一个
            # 错误码, 但提示必须指出是哪一件事。
            raise CleanFailure(
                u'显式指定的旧运行目录里那份来源记录与本次输入不符（%s）: 那份台账记的'
                u'不是眼前这份库, 不能拿它当历史, 库未写（零写）。'
                u'要么给对的那一次运行目录, 要么去掉 --source-run 从本段重新建立台账'
                % ((registration or {}).get('reason') or u'未给原因'),
                EXIT_TECHNICAL, WRITE_FALSE, code='LEDGER_SOURCE_MISMATCH',
                paths={'sourceRun': host_env.host_path(previous)})
        return previous
    record = (registration or {}).get('recordPath')
    if record and (registration or {}).get('status') == REGISTRATION_MATCHED:
        return clean_shared.run_root_of_record(record)
    return None


def _inherit_ledger_bundle(previous_dir, run_dir, current_rows,
                           previous_rows=None, prior_indexes=None):
    """S2 台账: 前次完整台账**按字节**承接 + 本轮管控行追加（单表头）。

    三条口径:

    * 首次 S2 承接的是 **S1 apply 的地类台账**: 地类效果已经在库里, 台账必须跟着库
      一起继承, 否则 SC-13 会以为地类行「漏了」;
    * **同段再跑**承接上一轮的**完整**台账（含更早的管控行）, 不是每轮回到 S1 重来
      ——那会丢掉已经并入的管控记录;
    * 追加用与 `write_ledger` 同一套列序与 CSV 方言, 追加后只有**一个表头**; 前次
      文件的字节前缀保持不动（验收要能证明「前缀完整」）。

    `previous_rows`／`prior_indexes` 由调用方按来源解析并核过身份后传进来（承接的
    例外行）, 这里只负责「前缀不变 + 追加 + 行号换算」。
    """
    current = [dict(row) for row in current_rows or []]
    target = _private_dir(run_dir) / LEDGER_NAME
    if previous_dir is None:
        source = None
    else:
        prev_evidence, _layout = _resolve_private_dir(previous_dir)
        source = prev_evidence / LEDGER_NAME
    inherited_from = (source if source is not None and source.is_file()
                      else None)
    if previous_rows is None:
        previous_rows = []
        if inherited_from is not None:
            try:
                previous_rows = [dict(row) for row in
                                 clean_shared.read_ledger(inherited_from)]
            except (OSError, UnicodeDecodeError, csv.Error) as exc:
                raise CleanFailure('承接的台账读不出来（%s）: 资料不可信, 不拿它当历史'
                                   % type(exc).__name__, EXIT_TECHNICAL,
                                   WRITE_FALSE, code='LEDGER_UNREADABLE',
                                   paths={'ledger': str(inherited_from)})
    previous_rows = [dict(row) for row in previous_rows or []]
    history, current = _boundary_ledger_rows(previous_rows, current)
    rows = list(history) + list(current)
    origins = list(range(len(history))) + [None] * len(current)
    inherited = {'from': (host_env.host_path(inherited_from)
                          if inherited_from is not None else None),
                 'rows': len(previous_rows),
                 'keptRows': len(history),
                 'mode': ('byte-prefix' if inherited_from is not None
                          else None)}
    if inherited_from is not None:
        try:
            shutil.copyfile(str(inherited_from), str(target))
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            for row in current:
                writer.writerow([row.get(name) if row.get(name) is not None
                                 else '' for name in
                                 clean_shared.LEDGER_COLUMNS])
            with open(str(target), 'a', encoding='utf-8', newline='') as stream:
                stream.write(buffer.getvalue())
        except OSError as exc:
            raise CleanFailure('台账承接失败（%s）: 本轮证据没落成'
                               % type(exc).__name__, EXIT_POST_WRITE,
                               WRITE_TRUE, code='EVIDENCE_WRITE_FAILED',
                               paths={'ledger': str(target)})
        previous_sha = sha256_file(inherited_from)
        inherited['sha256'] = previous_sha
        inherited['bytes'] = inherited_from.stat().st_size
        try:
            reread = clean_shared.read_ledger(target)
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            raise CleanFailure('承接后台账读不回来（%s）: 本轮证据不可信'
                               % type(exc).__name__, EXIT_POST_WRITE,
                               WRITE_TRUE, code='EVIDENCE_WRITE_FAILED',
                               paths={'ledger': str(target)})
        if len(reread) != len(rows) or len(current) != len(reread) - len(history):
            # 表头重复/漏行都会让行数对不上: 不把「多表头」当格式小事, 它会让下游
            # 的**文件内行号引用**整体错位。
            raise CleanFailure(
                '承接后台账行数对不上（读回 %d 行, 应为 %d: 历史 %d + 本轮 %d）: '
                '单表头／追加有误, 本轮证据不可信'
                % (len(reread), len(rows), len(history), len(current)),
                EXIT_POST_WRITE, WRITE_TRUE, code='LEDGER_HEADER_FAULT',
                paths={'ledger': str(target)})
    else:
        clean_shared.write_ledger(target, rows)
    facts = _ledger_entry_facts(target, rows, current,
                                host_env.host_path(inherited_from)
                                if inherited_from is not None else None,
                                inherited=inherited,
                                prior_lines=_ledger_prior_lines(origins,
                                                                prior_indexes))
    return rows, facts


def ledger_row_selected(marker, row):
    """例外登记取用的行: `处置=保留` 或 `标记` 含 `人工偏离`。"""
    if has_deviation_marker(marker):
        return True
    return (text_of(row.get(u'处置')) == u'保留')


def has_deviation_marker(marker):
    return u'人工偏离' in text_of(marker)


def _write_review_list(run_dir, review):
    """待审清单 CSV: **全量**（超过 20 项也不截断）, 只给私有证据用, 不嵌会话。"""
    path = _private_dir(run_dir) / REVIEW_LIST_NAME
    columns = (u'层', u'块号', u'结果定位号', u'主键', u'面积_m2', u'质心',
               u'等效宽度_m', u'规则码', u'处置', u'依据', u'说明', u'候选')
    with open(str(path), 'w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(list(columns))
        for item in review or []:
            if not isinstance(item, dict):
                continue
            candidates = u'、'.join(
                text_of(candidate.get(u'块号')) or
                text_of(candidate.get(u'主键'))
                for candidate in (item.get(u'候选') or [])
                if isinstance(candidate, dict))
            writer.writerow([
                text_of(item.get(u'层')),
                text_of(item.get(u'块号')),
                text_of(item.get(u'结果定位号')),
                text_of(item.get(u'主键')),
                item.get(u'面积'),
                text_of(item.get(u'质心')),
                item.get(u'等效宽度'),
                text_of(item.get(u'规则码')),
                text_of(item.get(u'处置')),
                text_of(item.get(u'依据')),
                text_of(item.get(u'说明')),
                candidates,
            ])
    return {'path': host_env.host_path(path), 'sha256': sha256_file(path),
            'bytes': path.stat().st_size, 'rows': len(review or [])}


def _manual_keep_facts(items, output):
    """写后已核实的地类人工保留事实（原区域／类别／身份 + 绑定输出哈希）。"""
    facts = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        facts.append({
            u'块号': text_of(item.get(u'块号')),
            u'旧块号': text_of(item.get(u'旧块号')),
            u'层': text_of(item.get(u'层')) or sliver_plan.LAYER_LANDUSE,
            u'类别': text_of(item.get(u'类别')),
            u'身份': text_of(item.get(u'身份')),
            u'来源': text_of(item.get(u'来源')) or u'本次决定',
            'geometry': item.get('geometry'),
            u'核实': {u'写后已核': True,
                     u'判据': u'manual_keep_parts（原区域完整落在同类别唯一部件里）',
                     u'输出哈希': (output or {}).get('sha256'),
                     u'绑定': u'本文件 output.sha256'},
        })
    return {'count': len(facts), 'items': facts,
            'outputSha256': (output or {}).get('sha256'),
            'note': (u'写后已核实的地类人工保留事实: 原区域／类别／身份取**批准入口**'
                     u'（阶段入口原始块）, 不从最终部件反推; 待审项不在此列, '
                     u'台账文字不授权')}


def _write_residual_list(run_dir, residuals):
    """SC-09 残留清单 CSV: **全量**（不截断到 20 项）, 只给私有证据用。

    列里**没有**主键、几何、坐标与属性值: 残留清单是要交人再判的, 它只需要知道「哪一
    层、哪一块（或哪个结果定位号）、建议动作、规则码」以及私有证据路径。融合后的新
    对象用**结果定位号**, 不是可直接提交的旧决定号。
    """
    path = _private_dir(run_dir) / RESIDUAL_LIST_NAME
    columns = (u'层', u'块号', u'结果定位号', u'建议动作', u'规则码', u'说明')
    with open(str(path), 'w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(list(columns))
        for item in residuals or []:
            if not isinstance(item, dict):
                continue
            writer.writerow([
                text_of(item.get(u'层')),
                text_of(item.get(u'块号')),
                text_of(item.get(u'结果定位号')),
                text_of(item.get(u'建议动作')),
                text_of(item.get(u'规则码')),
                text_of(item.get(u'说明')),
            ])
    return {'path': host_env.host_path(path), 'sha256': sha256_file(path),
            'bytes': path.stat().st_size, 'rows': len(residuals or []),
            'note': (u'SC-09 残留: 还能处置却没处置的对象（不含规则保留与已核人工'
                     u'保留）; 它阻止本段完成与终态 verify, 不是「写坏了」')}


def _boundary_keep_facts(items, carried_land, output):
    """写后可交下一轮的保留事实: 本轮核过的管控保留 + 继承的地类保留。

    地类保留在 S2 里**不重新执行**（本段不碰地类）, 但它是下一轮 SC-13／SC-09 的
    资格来源, 所以也进本文件的 `manualKeeps`——`carried_keep_facts` 按 `层` 分派,
    两份事实不会互相冒充。地类那一份的「写后已核」仍是 S1 的事实, 这里只把它绑定到
    本次输出的哈希（地类层摘要未变, 绑定成立）, 并注明来源, 不假装是本轮核的。
    """
    facts = []
    for item in carried_land or []:
        if not isinstance(item, dict):
            continue
        facts.append({
            u'块号': text_of(item.get(u'块号')),
            u'旧块号': text_of(item.get(u'旧块号')),
            u'层': sliver_plan.LAYER_LANDUSE,
            u'类别': text_of(item.get(u'类别')),
            u'身份': text_of(item.get(u'身份')),
            u'来源': u'S1 写后已核（本段承接）',
            'geometry': item.get('geometry'),
            u'核实': {u'写后已核': True,
                     u'判据': u'manual_keep_parts（原区域完整落在同类别唯一部件里）',
                     u'输出哈希': (output or {}).get('sha256'),
                     u'绑定': u'本文件 output.sha256（本段未动地类层, 摘要前后一致）',
                     u'核实于': item.get(u'来源') or u'S1 apply'},
        })
    for item in items or []:
        if not isinstance(item, dict):
            continue
        facts.append({
            u'块号': text_of(item.get(u'块号')),
            u'旧块号': text_of(item.get(u'旧块号')),
            u'层': text_of(item.get(u'层')) or sliver_plan.LAYER_BOUNDARY,
            u'类别': text_of(item.get(u'类别')),
            u'身份': text_of(item.get(u'身份')),
            u'来源': text_of(item.get(u'来源')) or u'本次决定',
            'geometry': item.get('geometry'),
            u'核实': {u'写后已核': True,
                     u'判据': u'manual_keep_parts（原区域完整落在同类别唯一部件里）',
                     u'输出哈希': (output or {}).get('sha256'),
                     u'绑定': u'本文件 output.sha256'},
        })
    return {'count': len(facts), 'items': facts,
            'outputSha256': (output or {}).get('sha256'),
            'note': (u'写后已核实的保留事实: 原区域／类别／身份取**批准入口**（阶段'
                     u'入口原始块）, 不从最终部件反推; 待审项与残留不在此列, '
                     u'台账文字不授权')}


def _boundary_apply_checks(worker, *, review, residuals, pending_checks,
                           error_names):
    """S2 的检查分组: 判过的、只记事实的、待审的、未执行的分开列。

    「通过」只写**这一次真的做了且为真**的自检: 地类摘要一致要靠 worker 交回的
    `landStable`（没交回就是没核, 记未执行）, 台账承接要看这次是不是真的承接了前次
    文件（首次建立台账时不能写「承接前次完整台账」）。宁可写少一条, 不把没做的事
    说成通过。
    """
    selfcheck = worker.get('selfcheck') or {}
    land_stable = worker.get('landStable') or {}
    inherited = worker.get('_ledgerInherited') or {}
    passed = [u'输入字节在运行前后一致（自检）',
              u'正式库只发布一份（自检）',
              u'正式库字节与候选一致（自检）']
    not_run = []
    if land_stable.get('ok') is True:
        passed.append(u'GHDLTB 稳定摘要前后一致（OID＋属性＋几何, 自检）')
    elif land_stable:
        # 摘要在, 但不一致: 那是**失败**（已写库、退 5）, 不在这里记通过或未执行。
        pass
    else:
        not_run.append(u'GHDLTB 稳定摘要（worker 没有交回 landStable: 本次没核）')
    if inherited.get('mode') == 'byte-prefix':
        passed.append(u'台账承接前次完整台账且单表头（自检）')
    else:
        not_run.append(u'台账承接（本次没有可承接的前次台账, 台账为新建）')
    failed = []
    pending = []
    facts_only = []
    for name in ('SC-13', 'SC-13b', 'SC-14', 'SC-11b',
                 'SC-16', 'SC-19', 'SC-15', 'SC-17'):
        item = selfcheck.get(name)
        if not isinstance(item, dict):
            continue
        if item.get('blocking') is False:
            # 只记事实的项不许进「通过」: 那会让人以为它做了判定。
            facts_only.append(u'%s: 只记事实（不作判定）' % name)
            continue
        if item.get('ok'):
            passed.append(u'%s 通过（写后重读）' % name)
        elif name in (pending_checks or {}):
            pending.append(u'%s: %d 条仅因未处置对象尚未完成（待审）'
                           % (name, len(pending_checks[name] or [])))
        elif name in error_names:
            failed.append(u'%s 未通过（写后重读）' % name)
    for label in (review or []):
        if isinstance(label, dict):
            locator = (label.get(u'块号') or label.get(u'结果定位号') or u'')
            pending.append(u'待审 %s: %s' % (locator or u'（无块号）',
                                             label.get(u'说明') or u''))
    if residuals:
        labels = u'、'.join(
            u'%s:%s' % (text_of(item.get(u'层')),
                        text_of(item.get(u'块号')) or
                        text_of(item.get(u'结果定位号')))
            for item in residuals if isinstance(item, dict))
        pending.append(u'SC-09 残留 %d 条（全量见清单, 不截断）: %s'
                       % (len(residuals), labels))
    facts_found = {
        'checksJudged': list(APPLY_CHECK_SCOPE[STAGE_BOUNDARY]['judged']),
        'requiredUnanswered': list(worker.get('_requiredUnanswered') or []),
        'decided': worker.get('_decided'),
        'applied': worker.get('_applied'),
        'verifiedKeeps': (worker.get('_verifiedKeeps') or 0),
        'pendingChecks': dict((name, len(items or []))
                              for name, items in (pending_checks or {}).items()),
        'stageCompleteDeclared': worker.get('stageComplete') is not None,
        'factsOnly': facts_only,
        'landDigestStable': (worker.get('landStable') or {}).get('ok'),
        'landDigestBefore': (worker.get('landStable') or {}).get(
            'before', {}).get('sha256'),
        'landDigestAfter': (worker.get('landStable') or {}).get(
            'after', {}).get('sha256'),
        'residualCount': len(residuals or []),
        'verifyMerge': u'未复核并入（并入几何复核未实现）',
        'ledgerInherited': (worker.get('_ledgerInherited')),
    }
    return check_groups(
        worker.get('checks'), passed=passed, failed=failed, pending=pending,
        not_run=not_run,
        base_not_run=list(S2_APPLY_NOT_RUN),
        facts_found=facts_found)


def _write_boundary_summary(run_dir, *, stamp, plan_path, plan_sha, contract,
                            output, ledger_facts, review, residuals,
                            stage_complete, needs_review, checks,
                            matched_keeps, verified_keeps, decided, applied,
                            pending_checks, land_stable):
    """S2 摘要（人读）: 只写 GKBJ、台账继承、残留与待审分别记, 未执行项不写成通过。"""
    path = _private_dir(run_dir) / SUMMARY_NAME
    inherited = (ledger_facts or {}).get('inherited') or {}
    lines = [u'# 碎面处理摘要（S2 管控段 apply）', '',
             u'- 运行戳: %s' % stamp,
             u'- 本次输入: %s' % host_env.host_path(contract['input']),
             u'- 输出库: %s' % ((output or {}).get('path') or u'（未写）'),
             u'- plan: %s' % plan_path,
             u'- plan SHA256: %s' % plan_sha,
             u'- 写入范围: 只写 GKBJ 管控层（地类层不修几何、不重编、不更新字段）',
             u'- GHDLTB 稳定摘要（OID＋属性＋几何）前后一致: %s'
             % (u'是' if (land_stable or {}).get('ok') is True else
                (u'否（已写库, 该库未认证）' if land_stable else
                 u'未核（worker 没有交回 landStable）')),
             u'- 台账: %s（%d 行; 承接 %d 行 + 本轮 %d 行）'
             % ((ledger_facts or {}).get('path'),
                (ledger_facts or {}).get('rows') or 0,
                len((ledger_facts or {}).get('usedForChecks') or []) -
                ((ledger_facts or {}).get('currentRows') or 0),
                (ledger_facts or {}).get('currentRows') or 0),
             u'- 台账承接来源: %s（%s）'
             % (inherited.get('from') or u'（无, 本轮新建）',
                u'按字节承接' if inherited.get('mode') == 'byte-prefix'
                else u'新建'),
             u'- 已核保留承接: %d 条（上一轮已核实, 判定前接入, 不计本轮消费）'
             % (matched_keeps or 0),
             u'- 本次写后已核实保留: %d 条（含承接的地类保留）' % (verified_keeps or 0),
             u'- 本次有效决定: decided %d / applied %d' % (decided, applied),
             u'- 待审: %d 条' % len(review or []),
             u'- SC-09 残留: %d 条（全量）' % len(residuals or []),
             u'- 本段完成: %s；仍有待审: %s'
             % (u'是' if stage_complete else u'否',
                u'是' if needs_review else u'否'),
             u'- 复核: %s' % u'未复核并入（并入几何复核未实现）',
             u'- 交付: %s' % S2_DELIVERABLE_WHY,
             '']
    if needs_review:
        lines += [u'> %s' % S2_PENDING_HINT, '']
    if residuals:
        lines += [u'## SC-09 残留清单（全量, 不截断）', '']
        for item in residuals:
            if not isinstance(item, dict):
                continue
            lines.append(u'- %s %s %s %s'
                         % (text_of(item.get(u'层')),
                            text_of(item.get(u'块号')) or
                            text_of(item.get(u'结果定位号')) or u'—',
                            text_of(item.get(u'建议动作')) or u'—',
                            text_of(item.get(u'规则码')) or u''))
        lines += ['', u'残留清单文件: %s'
                  % (host_env.host_path(_private_dir(run_dir) /
                                        RESIDUAL_LIST_NAME)), '']
    if pending_checks:
        lines.append(u'## 待审取用明细（按检查）')
        lines.append('')
        for name in sorted(pending_checks):
            lines.append(u'- %s: %d 条仅因未处置对象尚未完成（不改判据、不算通过）'
                         % (name, len(pending_checks[name] or [])))
        lines.append('')
    lines += [u'## 检查', '']
    for name in sorted(checks.get('passed') or []):
        lines.append(u'- 通过: %s' % name)
    for name in sorted(checks.get('failed') or []):
        lines.append(u'- 失败: %s' % name)
    for name in sorted(checks.get('pendingReview') or []):
        lines.append(u'- 待审: %s' % name)
    for name in (checks.get('facts') or {}).get('factsOnly') or []:
        lines.append(u'- 事实: %s' % name)
    for name in checks.get('notRun') or []:
        lines.append(u'- 未执行: %s' % name)
    lines.append('')
    path.write_text(u'\n'.join(lines) + u'\n', encoding='utf-8')
    return {'path': host_env.host_path(path), 'sha256': sha256_file(path),
            'bytes': path.stat().st_size}


def _write_summary(run_dir, *, stamp, plan_path, plan_sha, contract, output,
                   ledger_facts, review, stage_complete, needs_review,
                   checks, matched_keeps, decided, applied, pending_checks,
                   verified_keeps=0):
    """本段摘要（人读）: 台账／待审／检查分别记, 未执行项不写成通过。

    「承接」与「本次写后核实」分两行: 前者是上一轮已经核实过、写前就接进执行的事
    实, 后者是这一轮决定兑现后核实的保留。合成一行会让人分不清这些保留是谁批的。
    """
    path = _private_dir(run_dir) / SUMMARY_NAME
    lines = [u'# 碎面处理摘要（S1 地类段）', '',
             u'- 运行戳: %s' % stamp,
             u'- 本次输入: %s' % host_env.host_path(contract['input']),
             u'- 输出库: %s' % ((output or {}).get('path') or u'（未写）'),
             u'- plan: %s' % plan_path,
             u'- plan SHA256: %s' % plan_sha,
             u'- 台账: %s（%d 行; 承接历史 %d 行）'
             % ((ledger_facts or {}).get('path'),
                (ledger_facts or {}).get('rows') or 0,
                (ledger_facts or {}).get('historyRows') or 0),
             u'- 已核保留承接: %d 条（上一轮已核实, 判定前接入, 不计本轮消费）'
             % (matched_keeps or 0),
             u'- 本次写后已核实保留: %d 条' % (verified_keeps or 0),
             u'- 本次有效决定: decided %d / applied %d' % (decided, applied),
             u'- 待审: %d 条' % len(review or []),
             u'- 本段完成: %s；仍有待审: %s'
             % (u'是' if stage_complete else u'否',
                u'是' if needs_review else u'否'),
             u'- 交付: %s' % S1_UNAVAILABLE,
             '']
    if needs_review:
        lines += [u'> %s' % S1_PENDING_HINT, '']
    if pending_checks:
        lines.append(u'## 待审取用明细（按检查）')
        lines.append('')
        for name in sorted(pending_checks):
            lines.append(u'- %s: %d 条仅因未处置对象尚未完成（不改判据、不算通过）'
                         % (name, len(pending_checks[name] or [])))
        lines.append('')
    lines += [u'## 检查', '']
    for name in sorted(checks.get('passed') or []):
        lines.append(u'- 通过: %s' % name)
    for name in sorted(checks.get('failed') or []):
        lines.append(u'- 失败: %s' % name)
    for name in sorted(checks.get('pendingReview') or []):
        lines.append(u'- 待审: %s' % name)
    for name in (checks.get('facts') or {}).get('factsOnly') or []:
        lines.append(u'- 事实: %s' % name)
    for name in checks.get('notRun') or []:
        lines.append(u'- 未执行: %s' % name)
    lines.append('')
    path.write_text(u'\n'.join(lines) + u'\n', encoding='utf-8')
    return {'path': host_env.host_path(path), 'sha256': sha256_file(path),
            'bytes': path.stat().st_size}


def _apply_checks(worker, *, review, pending_checks, error_names, passed_extra=()):
    """本段的检查分组: 通过／失败／待审／未执行／事实五组不互相顶替。"""
    selfcheck = worker.get('selfcheck') or {}
    passed = list(passed_extra)
    failed = []
    pending = []
    for name in ('SC-13', 'SC-13b', 'SC-19', 'SC-20'):
        item = selfcheck.get(name)
        if not isinstance(item, dict) or item.get('fact'):
            continue
        if item.get('ok'):
            passed.append(u'%s 通过（写后重读）' % name)
        elif name in (pending_checks or {}):
            pending.append(u'%s: %d 条仅因未处置对象尚未完成（待审）'
                           % (name, len(pending_checks[name] or [])))
        elif name in error_names:
            failed.append(u'%s 未通过（写后重读）' % name)
    for label in (review or []):
        if isinstance(label, dict):
            locator = (label.get(u'块号') or label.get(u'结果定位号') or u'')
            pending.append(u'待审 %s: %s' % (locator or u'（无块号）',
                                             label.get(u'说明') or u''))
    return check_groups(
        worker.get('checks'), passed=passed, failed=failed, pending=pending,
        base_not_run=list(APPLY_NOT_RUN_BASE),
        facts_found={
            'checksJudged': (list(APPLY_CHECK_SCOPE[STAGE_LANDUSE]['judged'])
                             + ([u'SC-20（增量派生: 写前内存 + 写后重读）']
                                if 'SC-20' in selfcheck else [])),
            'requiredUnanswered': list(worker.get('_requiredUnanswered') or []),
            'decided': worker.get('_decided'),
            'applied': worker.get('_applied'),
            'verifiedKeeps': (worker.get('_verifiedKeeps') or 0),
            'pendingChecks': dict((name, len(items or []))
                                  for name, items in (pending_checks
                                                      or {}).items()),
            'stageCompleteDeclared': worker.get('stageComplete') is not None,
            'factsOnly': [],
        })


DEFAULT_ACK_CODES = frozenset((
    'DEFAULT_ACK_REQUIRED',
    'DEFAULT_ACK_MISMATCH',
    'WORKBENCH_EVIDENCE_INVALID',
))


def _read_json_dict(path):
    """读一个 JSON 对象; 读不出／不是对象返回 `None`（不抛, 由调用方判欠证）。"""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _enforce_default_ack(document, plan_sha, rows, workbench_dir, ack_defaults):
    """默认确认门: 有块、无必答且本轮有效逐块决定为 0 时强制核验先审证据。

    三条原义直接放行:
    1. 真零块（blocks == 0）直接推进;
    2. 存在必答块（required > 0）绝不走默认确认门, 交原 worker 按必答缺行处理;
    3. 存在有效逐块决定（len(rows) > 0）按原七列决定契约推进。
    命中该门时同时支持两条合法通道:
    - 通道 A（正常审批台）: `_private/review-workbench.html` 非空 +
      `_agent/workbench_agent_detail.json` 匹配本轮 stage 与 plan_fingerprint
      （若 `_private/display/evidence.json` 存在则交叉核 plan.sha256）;
    - 通道 B（曲边核图降级）: 无 HTML 时, 仅受理真实
      `DISPLAY_GEOMETRY_UNSUPPORTED` 退 2 失败记录（`_agent/workbench_agent_detail.json`
      + `_private/display/evidence.json` 双重绑定本轮 plan_sha 与 stage）。
    任一欠证或不符均零业务写退 2（preflight）。
    """
    blocks = document.get('blocks') or []
    if not blocks:
        return
    if sliver_plan.required_blocks(document):
        return
    if rows:
        return

    expected_fp = sliver_plan.fingerprint(plan_sha)
    wb_raw = (str(workbench_dir).strip() if workbench_dir is not None else '')
    ack_raw = (str(ack_defaults).strip() if ack_defaults is not None else '')
    if not wb_raw or not ack_raw:
        raise CleanFailure(
            u'本轮有待审块且无必答、无有效逐块决定: 必须先审阅并同时提供审批台目录与计划指纹',
            EXIT_TECHNICAL, WRITE_FALSE, code='DEFAULT_ACK_REQUIRED',
            problems=[{'code': 'DEFAULT_ACK_REQUIRED',
                       'expectedFingerprint': expected_fp}])
    if ack_raw != expected_fp:
        raise CleanFailure(
            u'默认采纳确认指纹与当前方案不符: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='DEFAULT_ACK_MISMATCH',
            problems=[{'code': 'DEFAULT_ACK_MISMATCH',
                       'expectedFingerprint': expected_fp}])
    try:
        wb_path = host_env.as_host_path(wb_raw)
    except host_env.Blocked:
        raise CleanFailure(
            u'审批台目录路径不合法: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='WORKBENCH_EVIDENCE_INVALID',
            problems=[{'code': 'WORKBENCH_EVIDENCE_INVALID',
                       'expectedFingerprint': expected_fp}])
    if not wb_path.is_dir():
        raise CleanFailure(
            u'审批台目录不存在: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='WORKBENCH_EVIDENCE_INVALID',
            problems=[{'code': 'WORKBENCH_EVIDENCE_INVALID',
                       'expectedFingerprint': expected_fp}])

    stage = document.get('stage')
    detail_path = wb_path / clean_shared.AGENT_DIR_NAME / 'workbench_agent_detail.json'
    html_path = wb_path / clean_shared.PRIVATE_DIR_NAME / 'review-workbench.html'
    display_ev_path = (wb_path / clean_shared.PRIVATE_DIR_NAME
                       / 'display' / 'evidence.json')
    detail = _read_json_dict(detail_path)
    if detail is None or detail.get('subcommand') != 'workbench':
        raise CleanFailure(
            u'审批台目录缺少有效的脱敏详情记录: 零业务写',
            EXIT_TECHNICAL, WRITE_FALSE, code='WORKBENCH_EVIDENCE_INVALID',
            problems=[{'code': 'WORKBENCH_EVIDENCE_INVALID',
                       'expectedFingerprint': expected_fp}])

    # 通道 A: 正常审批台页面存在且匹配本轮方案
    if html_path.is_file() and html_path.stat().st_size > 0:
        if (detail.get('exit_code') != 0
                or detail.get('plan_fingerprint') != expected_fp
                or detail.get('stage') != stage):
            raise CleanFailure(
                u'审批台记录与当前方案的段或指纹不一致: 零业务写',
                EXIT_TECHNICAL, WRITE_FALSE, code='WORKBENCH_EVIDENCE_INVALID',
                problems=[{'code': 'WORKBENCH_EVIDENCE_INVALID',
                           'expectedFingerprint': expected_fp}])
        if display_ev_path.is_file():
            ev = _read_json_dict(display_ev_path)
            if (ev is None or ev.get('ok') is not True
                    or (ev.get('plan') or {}).get('sha256') != plan_sha
                    or ev.get('stage') != stage):
                raise CleanFailure(
                    u'审批台展示快照与当前方案不匹配: 零业务写',
                    EXIT_TECHNICAL, WRITE_FALSE, code='WORKBENCH_EVIDENCE_INVALID',
                    problems=[{'code': 'WORKBENCH_EVIDENCE_INVALID',
                               'expectedFingerprint': expected_fp}])
        return

    # 通道 B: 原生曲边不可呈现（DISPLAY_GEOMETRY_UNSUPPORTED）真实失败目录降级
    failure_info = detail.get('failure') if isinstance(detail.get('failure'), dict) else {}
    ev = _read_json_dict(display_ev_path)
    if (detail.get('exit_code') == EXIT_TECHNICAL
            and failure_info.get('code') == 'DISPLAY_GEOMETRY_UNSUPPORTED'
            and ev is not None
            and ev.get('ok') is False
            and (ev.get('error') or {}).get('code') == 'DISPLAY_GEOMETRY_UNSUPPORTED'
            and (ev.get('plan') or {}).get('sha256') == plan_sha
            and ev.get('stage') == stage):
        return

    raise CleanFailure(
        u'审批台目录既无本轮有效审批页面, 也非本轮曲边不可呈现失败记录: 零业务写',
        EXIT_TECHNICAL, WRITE_FALSE, code='WORKBENCH_EVIDENCE_INVALID',
        problems=[{'code': 'WORKBENCH_EVIDENCE_INVALID',
                   'expectedFingerprint': expected_fp}])


def _enforce_required_answered(document, effective, partial=False):
    """写前必答完整性硬门: 有必答块未作答时默认写前拒收退 4/no, 仅 --partial 放行写中间库。"""
    if partial:
        return
    required = sliver_plan.required_blocks(document)
    missing = [label for label in required if label not in effective]
    if not missing:
        return
    remedy = (
        u'请设计人员在审批台补齐剩余 %d 块必答块后重新落七列 decisions.csv，'
        u'换全新 --out-dir 重跑 cungui clean apply；若设计人员已明确授权先落已答部分、'
        u'其余留待同段续审，可加 --partial 并换全新 --out-dir 重跑'
        % len(missing))
    raise CleanFailure(
        u'本轮尚有 %d 块必答块未作答（%s）: 默认写前拒收, 零业务写'
        % (len(missing), u','.join(missing[:6])),
        EXIT_BUSINESS, WRITE_FALSE, code='REQUIRED_DECISIONS_INCOMPLETE',
        problems=[{'code': 'REQUIRED_DECISIONS_INCOMPLETE',
                   'detail': u'必答块未全部作答',
                   'remedy': remedy,
                   'missingCount': len(missing)}])


def _check_apply_worker(contract, worker):
    """核实 worker 写态、发布前来源与结果阻断; 正常返回 `write_state`。"""
    write_state = _worker_write_state(worker)
    assert_input_unchanged(contract, write_state)
    problems = [dict(item) for item in (worker.get('problems') or [])
                if isinstance(item, dict)]
    if worker.get('resultMissing') and not any(
            item.get('code') for item in problems):
        problems.append({'code': 'WORKER_RESULT_MISSING',
                         'detail': u'worker 没有可信结果'})
    if worker.get('workerStatus') != 'PASS' or problems:
        raise _worker_failure(worker, write_state, problems)
    return write_state


def _publish_reconciled(contract, candidate, worker, effective, write_state):
    """对本轮有效决定对账后不覆盖发布, 立即二次核源与唯一正式库。"""
    consumption = [dict(item)
                   for item in (worker.get('consumption') or [])
                   if isinstance(item, dict)
                   and item.get(u'块号') in effective]
    report = sliver_plan.reconcile(effective, consumption) if effective else None
    if report is not None and not report['ok']:
        exit_code = (EXIT_BUSINESS if write_state == WRITE_FALSE
                     else EXIT_POST_WRITE)
        raise CleanFailure(
            u'本次有效决定没有全部兑现（decided %d / applied %d）: %s'
            % (report['decided'], report['applied'],
               u'; '.join(problem['detail']
                          for problem in report['problems'][:3])),
            exit_code, write_state, code='DECISION_NOT_APPLIED',
            problems=report['problems'])
    published = publish_candidate(contract, candidate)
    assert_input_unchanged(contract, WRITE_TRUE)
    strays = [item.name for item in contract['outDir'].glob('*.mdb')
              if not host_env.same_path(item, contract['target'])]
    if strays:
        raise CleanFailure('运行目录里出现不止一份库（%s）: 只许一份正式库, 停下报告'
                           % ','.join(strays), EXIT_POST_WRITE, WRITE_TRUE,
                           code='EXTRA_DATABASE',
                           paths={'outDir': str(contract['outDir'])})
    return report, published


def run_landuse_apply(input_db, out_dir, plan_file=None, decisions=None,
                      stamp=None, source_run=None, repository=None,
                      launch=None, arcgis_python=None, timeout=None,
                      workbench_dir=None, ack_defaults=None, partial=False):
    """S1 apply: 决定兑现、写两层、待审可落库、写后只对 S1 输入判 SC-19。"""
    started_at = _timestamp()
    stamp = (str(stamp).strip() if stamp else '') or \
        time.strftime('%Y%m%d-%H%M%S')
    contract = prepare(MODE_APPLY, STAGE_LANDUSE, input_db, out_dir)
    plan_path = None
    document = None
    plan_sha = None
    registration = {}
    carried = {'items': []}
    repo = dict(repository) if repository is not None else repository_facts()
    required = []
    scratch = None
    run_dir_owned = False
    freeze = None
    worker = {}
    write_state = WRITE_FALSE
    review = ()
    derivation_mode = None
    try:
        # 缺 plan／缺决定文件是**调用**问题: 不建运行目录, 也不留半份证据。
        plan_path = _require_plan(plan_file)
        decisions_path = _require_decisions(decisions)
        try:
            contract['outDir'].mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise CleanFailure('输出目录建不出来（%s）: %s'
                               % (type(exc).__name__, contract['outDir']),
                               EXIT_TECHNICAL, code='OUTPUT_DIR_EXISTS')
        run_dir_owned = True
        # plan 存在但不可用／绑定已变仍是**本次运行**的失败: 运行目录已在, 证据照落。
        document, plan_sha = _load_s1_plan(plan_path,
                                           _actual_input(contract))
        # 派生模式只在 plan 里: 执行时不再问一次, 也不许临时改。
        derivation_mode = (document.get(DERIVATION_FIELD) or {}).get('mode')
        registration = registry_match(contract['input'],
                                      contract['inputSha256'],
                                      contract['inputBytes'], source_run)
        carried = carried_keep_facts(contract['input'], registration,
                                     source_run)
        # 承接哪一份台账: 与 S2 同一条来源解析（显式 --source-run → 库旁已匹配来源
        # → 未登记则没有已绑定的旧运行）。读不到／哈希不符在**写库之前**就退 2:
        # 已被并走的历史行只在那份台账里, 不能把它降成「本轮没有历史」。
        previous_dir = _ledger_previous_dir(source_run, registration,
                                            contract['input'])
        prior_facts = carried.get('ledger') or None
        previous_rows = _read_previous_ledger(
            previous_dir,
            expected=((prior_facts or {}).get('sha256'),))
        prior_indexes = _previous_ledger_selection(prior_facts, previous_rows)
        required = sliver_plan.required_blocks(document)
        if decisions_path is not None:
            freeze = freeze_decisions(decisions_path, contract['outDir'])
        parsed_path = Path(freeze['frozenPath']) if freeze else None
        try:
            rows = sliver_plan.parse_decisions(parsed_path, document, plan_sha)
            effective, _sources = sliver_plan.effective_decisions(rows)
        except sliver_plan.PlanError as exc:
            raise CleanFailure(u'决定文件不可受理: %s' % exc,
                               _plan_error_exit(exc), WRITE_FALSE,
                               code=('DECISION_BINDING'
                                     if getattr(exc, 'kind', 'format') ==
                                     'binding' else 'DECISION_FORMAT'))
        _enforce_default_ack(document, plan_sha, rows, workbench_dir,
                             ack_defaults)
        _enforce_required_answered(document, effective, partial=partial)
        scratch = scratch_dir(MODE_APPLY, stamp)
        working = working_copy(contract, scratch)
        candidate = _candidate_copy(working, scratch)
        args = _WorkerArgs(arcgis_python, timeout)
        launcher = launch or _landuse_apply_launch(args, document, effective,
                                                   carried['items'])
        worker = launcher(dict(contract), dict(working), candidate,
                          Path(working['path']).parent)
        if not isinstance(worker, dict):
            worker = {'resultMissing': True, 'problems': [
                {'code': 'WORKER_RESULT_MISSING',
                 'detail': u'worker 没有交回可信结果'}]}
        write_state = _check_apply_worker(contract, worker)
        # ---- 对账: 本次 CSV 的答复到底兑现了没有（承接事实不计本次消费）----
        report, published = _publish_reconciled(
            contract, candidate, worker, effective, write_state)
        write_state = WRITE_TRUE
        review = list(worker.get('review') or [])
        needs_review = bool(review)
        stage_complete = bool(worker.get('stageComplete')) and not needs_review
        # 认证完结退 0; 认证发布但本段未完结（待审或残留未清零）退 4/yes: 库可续审,
        # 但不是可交付成果, 也不许转段。
        apply_exit = EXIT_BUSINESS if stage_complete is False else EXIT_OK
        pending_checks = dict(worker.get('pending') or {})
        error_names = list(worker.get('checkErrors') or [])
        output = {'role': 'output',
                  'path': host_env.host_path(published['published']),
                  'sha256': published['sha256'],
                  'bytes': Path(published['published']).stat().st_size,
                  'certified': True,
                  'registration': {'status': 'written_by_this_run',
                                   'reason': None}}
        required_missing = [label for label in required
                            if label not in effective]
        worker['_requiredUnanswered'] = required_missing
        worker['_decided'] = (report['decided'] if report else 0)
        worker['_applied'] = (report['applied'] if report else 0)
        keep_facts = _manual_keep_facts(worker.get('keeps'), output)
        worker['_verifiedKeeps'] = keep_facts['count']
        try:
            ledger_rows, ledger_facts = _write_ledger_bundle(
                contract['outDir'], worker.get('ledger'), previous_rows,
                prior_indexes,
                carried_from=(host_env.host_path(previous_dir)
                              if previous_dir is not None else None))
            review_list = _write_review_list(contract['outDir'], review)
            worker_result_path = _copy_worker_result(contract['outDir'],
                                                     worker, scratch)
        except (OSError, csv.Error) as exc:
            raise CleanFailure(
                '成功目录的证据没落成（%s）: 正式库未认证、不可用; 现场保留'
                % type(exc).__name__, EXIT_POST_WRITE, write_state,
                code='EVIDENCE_WRITE_FAILED', keep_scratch=True,
                paths={'outDir': str(contract['outDir'])})
        checks = _apply_checks(
            worker, review=review, pending_checks=pending_checks,
            error_names=error_names,
            passed_extra=[u'输入字节在运行前后一致（自检）',
                          u'正式库只发布一份（自检）',
                          u'正式库字节与候选一致（自检）',
                          u'地类台账全量重写且单表头（自检）'])
        evidence = _join_evidence(
            plan=_evidence_file(plan_path),
            freeze=freeze,
            worker_result=worker_result_evidence(
                {'resultPath': host_env.host_path(worker_result_path)}),
            registration=registration,
            ledger={'path': ledger_facts['path'],
                    'sha256': ledger_facts['sha256'],
                    'bytes': ledger_facts['bytes']},
            review_list=review_list)
        summary = _write_summary(
            contract['outDir'], stamp=stamp, plan_path=host_env.host_path(
                plan_path), plan_sha=plan_sha, contract=contract,
            output=output, ledger_facts=ledger_facts, review=review,
            stage_complete=stage_complete, needs_review=needs_review,
            checks=checks, matched_keeps=len(carried['items']),
            verified_keeps=keep_facts['count'],
            decided=(report['decided'] if report else 0),
            applied=(report['applied'] if report else 0),
            pending_checks=pending_checks)
        evidence['summary'] = summary
        lifetime = scratch_lifetime(scratch, apply_exit, write_state,
                                    certified_pending=True)
        scratch_facts = {'path': lifetime['path'],
                         'retained': lifetime['retained'],
                         'reason': lifetime['reason']}
        derivation_record = {'mode': derivation_mode, 'source': 'plan',
                             'facts': _derivation_facts(worker)}
        dossier = write_dossier(
            contract['outDir'], mode=MODE_APPLY, stage=STAGE_LANDUSE,
            stamp=stamp, plan=evidence['plan'], freeze=freeze,
            worker_result=evidence['workerResult'],
            reference_input=[_input_entry(contract['input'], 'input',
                                          contract['inputSha256'],
                                          contract['inputBytes'],
                                          _registration_facts(registration)),
                             _input_entry(plan_path, 'plan',
                                          sha256_file(plan_path),
                                          plan_path.stat().st_size)],
            checks=checks, output=output,
            manual_keeps=keep_facts, ledger=ledger_facts,
            extra={'gkbjDerivation': derivation_record},
            note=(u'S1 apply: 写两层（GHDLTB 终值 + 按 plan 绑定的派生模式重算 GKBJ, '
                  u'GKBJ 未跑 K）, 写后重读核 SC-13／13b 与只对 S1 输入的 '
                  u'SC-19; 待审项不授保留资格, 不派生例外登记表'))
        evidence['executionDossier'] = dossier
        deliverable_why = S1_UNAVAILABLE
        if needs_review:
            deliverable_why = u'%s；%s' % (S1_UNAVAILABLE, S1_PENDING_HINT)
        facts = run_facts(
            mode=MODE_APPLY, stage=STAGE_LANDUSE, stamp=stamp,
            started_at=started_at, finished_at=_timestamp(),
            exit_code=apply_exit,
            write_state=write_state, inputs=[_input_entry(
                contract['input'], 'input', contract['inputSha256'],
                contract['inputBytes'], _registration_facts(registration))],
            output=output, evidence=evidence, scratch=scratch_facts,
            checks=checks, stage_complete=stage_complete,
            needs_review=needs_review, review=review, repository=repo,
            evidence_root=str(contract['outDir']),
            derivation=derivation_record,
            deliverable_why=deliverable_why)
        try:
            written = emit_run(contract['outDir'], facts)
        except (OSError, ValueError) as exc:
            raise CleanFailure(
                '正式名已发布, 但本次记录没落成（%s）: 该库未认证、不可用; 现场保留'
                % type(exc).__name__, EXIT_POST_WRITE, write_state,
                code='EVIDENCE_WRITE_FAILED', keep_scratch=True,
                paths={'outDir': str(contract['outDir']),
                       'target': host_env.host_path(contract['target'])})
        if lifetime['remove']:
            shutil.rmtree(lifetime['path'], ignore_errors=True)
        result = result_document(facts)
        outcome = {'exitCode': apply_exit, 'mode': MODE_APPLY,
                   'stage': STAGE_LANDUSE, 'written': True,
                   'writeState': write_state,
                   'stageComplete': stage_complete,
                   'needsReview': needs_review,
                   'purpose': facts['purpose'],
                   'published': str(published['published']),
                   'sha256': published['sha256'],
                   'candidate': str(candidate),
                   'planFile': host_env.host_path(plan_path),
                   'planSha256': plan_sha,
                   'inputSha256': contract['inputSha256'],
                   'outDir': str(contract['outDir']),
                   'registration': _registration_facts(registration),
                   'decisionFreeze': freeze,
                   'ledger': ledger_facts,
                   'reviewList': review_list,
                   'summary': summary,
                   'review': review,
                   'pendingChecks': pending_checks,
                   'checkErrors': error_names,
                   'requiredUnanswered': required_missing,
                   'decided': (report['decided'] if report else 0),
                   'applied': (report['applied'] if report else 0),
                   'verifiedKeeps': keep_facts['count'],
                   'sc17': dict((worker.get('selfcheck') or {}).get('SC-17') or {}),
                   'checks': checks,
                   'dossierPath': dossier['path'],
                   'recordPath': written['recordPath'],
                   'resultPath': written['resultPath'],
                   'result': result,
                   'human': result['human'],
                   'scratch': str(scratch)}
    except CleanFailure as failure:
        failure.paths.setdefault(
            'scratch', str(scratch) if scratch is not None else None)
        if run_dir_owned:
            _record_failure(
                contract, failure, mode=MODE_APPLY, stage=STAGE_LANDUSE,
                stamp=stamp, started_at=started_at,
                registration=registration, repository=repo, plan=plan_path,
                freeze=freeze, declared=worker, scratch=scratch,
                checks_declared=(worker.get('checks')
                                 if isinstance(worker, dict) else None),
                review=review,
                derivation=({'mode': derivation_mode, 'source': 'plan',
                             'facts': _derivation_facts(worker)}
                            if derivation_mode else None))
        else:
            release_scratch(scratch, failure.exit_code, failure.write_state)
        raise
    return outcome


def run_boundary_apply(input_db, out_dir, plan_file=None, decisions=None,
                       stamp=None, source_run=None, repository=None,
                       launch=None, arcgis_python=None, timeout=None,
                       workbench_dir=None, ack_defaults=None, partial=False):
    """S2 apply: 决定兑现、**只写 GKBJ**、台账承接、待审／残留可落库再同段再审。

    与 `run_landuse_apply` 是**两条编排**（不是一条带开关）: 写哪一层、承接哪份台账、
    判哪些检查、交付说明都不一样。相同之处只复用真正相同的件——plan 读取、决定冻结
    与解析、候选字节副本、发布、对账、证据收尾。

    退出码口径: 0 成功且本段完结（`stage_complete: yes`）, 4 认证发布但本段未完结
    （待审／残留未清零, `written: yes`、`stage_complete: no`）,
    2 写前技术阻断（零业务写、无正式库）, 5 已写／可能已写之后失败（现场保留、不认证）。
    """
    started_at = _timestamp()
    stamp = (str(stamp).strip() if stamp else '') or \
        time.strftime('%Y%m%d-%H%M%S')
    contract = prepare(MODE_APPLY, STAGE_BOUNDARY, input_db, out_dir)
    plan_path = None
    document = None
    plan_sha = None
    registration = {}
    carried = {'items': []}
    carried_land = {'items': []}
    repo = dict(repository) if repository is not None else repository_facts()
    required = []
    scratch = None
    run_dir_owned = False
    freeze = None
    worker = {}
    write_state = WRITE_FALSE
    review = ()
    residuals = ()
    derivation_mode = None
    derivation_record = None
    try:
        plan_path = _require_plan(plan_file)
        decisions_path = _require_decisions(decisions)
        try:
            contract['outDir'].mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise CleanFailure('输出目录建不出来（%s）: %s'
                               % (type(exc).__name__, contract['outDir']),
                               EXIT_TECHNICAL, code='OUTPUT_DIR_EXISTS')
        run_dir_owned = True
        document, plan_sha = _load_boundary_plan(
            plan_path, _actual_input(contract))
        registration = registry_match(contract['input'],
                                      contract['inputSha256'],
                                      contract['inputBytes'], source_run)
        # 来源资格: 首次 S2 的输入必须是「本段完成的 S1 输出」, 同段再跑认匹配的
        # 成功 S2。对不上就退 2——不拿一份来历不明的库去写管控层。
        verdict = stage_source_verdict(registration, STAGE_BOUNDARY,
                                       contract['input'])
        if not verdict['ok']:
            raise CleanFailure(
                u'%s: 本段输入不受理, 库未写（零写）。%s'
                % (verdict['detail'], verdict['remedy']),
                EXIT_TECHNICAL, WRITE_FALSE, code=verdict['code'],
                problems=[{'code': verdict['code'],
                           'detail': verdict['detail'],
                           'remedy': verdict['remedy']}],
                paths={'input': host_env.host_path(contract['input']),
                       'record': registration.get('recordPath')})
        # 仅透传来源链已有模式; 缺失不影响 S2 执行。
        derivation_mode, derivation_origin = source_derivation(registration)
        derivation_record = {'mode': derivation_mode,
                             'source': derivation_origin, 'facts': {}}
        # 两段各自那层的事实分开承接: 地类那份是 S1 的, 管控那份可能是上一轮 S2 的。
        carried = carried_keep_facts(contract['input'], registration,
                                     source_run,
                                     layer=sliver_plan.LAYER_BOUNDARY)
        carried_land = carried_keep_facts(contract['input'], registration,
                                          source_run,
                                          layer=sliver_plan.LAYER_LANDUSE)
        required = sliver_plan.required_blocks(document)
        if decisions_path is not None:
            freeze = freeze_decisions(decisions_path, contract['outDir'])
        parsed_path = Path(freeze['frozenPath']) if freeze else None
        try:
            rows = sliver_plan.parse_decisions(parsed_path, document, plan_sha)
            effective, _sources = sliver_plan.effective_decisions(rows)
        except sliver_plan.PlanError as exc:
            raise CleanFailure(u'决定文件不可受理: %s' % exc,
                               _plan_error_exit(exc), WRITE_FALSE,
                               code=('DECISION_BINDING'
                                     if getattr(exc, 'kind', 'format') ==
                                     'binding' else 'DECISION_FORMAT'))
        _enforce_default_ack(document, plan_sha, rows, workbench_dir,
                             ack_defaults)
        _enforce_required_answered(document, effective, partial=partial)
        scratch = scratch_dir(MODE_APPLY, stamp)
        working = working_copy(contract, scratch)
        candidate = _candidate_copy(working, scratch)
        args = _WorkerArgs(arcgis_python, timeout)
        previous_dir = _ledger_previous_dir(source_run, registration,
                                            contract['input'])
        prior_facts = carried.get('ledger') or None
        previous_rows = _read_previous_ledger(
            previous_dir,
            expected=((prior_facts or {}).get('sha256'),))
        prior_indexes = _previous_ledger_selection(prior_facts, previous_rows)
        launcher = launch or _boundary_apply_launch(
            args, document, effective, carried['items'], carried_land['items'],
            previous_rows, derivation_mode)
        worker = launcher(dict(contract), dict(working), candidate,
                          Path(working['path']).parent)
        if not isinstance(worker, dict):
            worker = {'resultMissing': True, 'problems': [
                {'code': 'WORKER_RESULT_MISSING',
                 'detail': u'worker 没有交回可信结果'}]}
        write_state = _check_apply_worker(contract, worker)
        land_stable = dict(worker.get('landStable') or {})
        if land_stable and not land_stable.get('ok'):
            # 只写 GKBJ 的硬约束被破坏: 库已经写了, 不认证、退 5。
            raise CleanFailure(
                u'本次只该写 GKBJ, 但地类层的稳定摘要变了（OID／属性／几何任何'
                u'一项）: 已写库, 该库未认证、不可用',
                EXIT_POST_WRITE, write_state, code='GHDLTB_CHANGED',
                problems=[{'code': 'GHDLTB_CHANGED',
                           'detail': u'GHDLTB 稳定摘要前后不一致'}])
        report, published = _publish_reconciled(
            contract, candidate, worker, effective, write_state)
        write_state = WRITE_TRUE
        review = list(worker.get('review') or [])
        residuals = list(worker.get('residuals') or [])
        needs_review = bool(review) or bool(residuals)
        stage_complete = bool(worker.get('stageComplete')) and not needs_review
        # 认证完结退 0; 认证发布但本段未完结（待审或 SC-09 残留未清零）退 4/yes。
        apply_exit = EXIT_BUSINESS if stage_complete is False else EXIT_OK
        pending_checks = dict(worker.get('pending') or {})
        error_names = list(worker.get('checkErrors') or [])
        output = {'role': 'output',
                  'path': host_env.host_path(published['published']),
                  'sha256': published['sha256'],
                  'bytes': Path(published['published']).stat().st_size,
                  'certified': True,
                  'registration': {'status': 'written_by_this_run',
                                   'reason': None}}
        required_missing = [label for label in required
                            if label not in effective]
        worker['_requiredUnanswered'] = required_missing
        worker['_decided'] = (report['decided'] if report else 0)
        worker['_applied'] = (report['applied'] if report else 0)
        keep_facts = _boundary_keep_facts(worker.get('keeps'),
                                          worker.get('carriedLandKeeps'),
                                          output)
        worker['_verifiedKeeps'] = keep_facts['count']
        try:
            ledger_rows, ledger_facts = _inherit_ledger_bundle(
                previous_dir, contract['outDir'], worker.get('ledger'),
                previous_rows, prior_indexes)
            review_list = _write_review_list(contract['outDir'], review)
            # 空集不建清单: 一份只有表头的「残留清单」看起来像「查过、确实有清单」,
            # 而实际是零残留。证据只在真有条目时产生。
            residual_list = (_write_residual_list(contract['outDir'], residuals)
                             if residuals else None)
            worker_result_path = _copy_worker_result(contract['outDir'],
                                                     worker, scratch)
        except (OSError, csv.Error) as exc:
            raise CleanFailure(
                '成功目录的证据没落成（%s）: 正式库未认证、不可用; 现场保留'
                % type(exc).__name__, EXIT_POST_WRITE, write_state,
                code='EVIDENCE_WRITE_FAILED', keep_scratch=True,
                paths={'outDir': str(contract['outDir'])})
        worker['_ledgerInherited'] = ledger_facts.get('inherited')
        checks = _boundary_apply_checks(
            worker, review=review, residuals=residuals,
            pending_checks=pending_checks, error_names=error_names)
        evidence = _join_evidence(
            plan=_evidence_file(plan_path),
            freeze=freeze,
            worker_result=worker_result_evidence(
                {'resultPath': host_env.host_path(worker_result_path)}),
            registration=registration,
            ledger={'path': ledger_facts['path'],
                    'sha256': ledger_facts['sha256'],
                    'bytes': ledger_facts['bytes']},
            review_list=review_list,
            residual_list=residual_list)
        summary = _write_boundary_summary(
            contract['outDir'], stamp=stamp,
            plan_path=host_env.host_path(plan_path), plan_sha=plan_sha,
            contract=contract, output=output, ledger_facts=ledger_facts,
            review=review, residuals=residuals, stage_complete=stage_complete,
            needs_review=needs_review, checks=checks,
            matched_keeps=len(carried['items']) + len(carried_land['items']),
            verified_keeps=keep_facts['count'],
            decided=(report['decided'] if report else 0),
            applied=(report['applied'] if report else 0),
            pending_checks=pending_checks, land_stable=land_stable)
        evidence['summary'] = summary
        lifetime = scratch_lifetime(scratch, apply_exit, write_state,
                                    certified_pending=True)
        scratch_facts = {'path': lifetime['path'],
                         'retained': lifetime['retained'],
                         'reason': lifetime['reason']}
        dossier = write_dossier(
            contract['outDir'], mode=MODE_APPLY, stage=STAGE_BOUNDARY,
            stamp=stamp, plan=evidence['plan'], freeze=freeze,
            worker_result=evidence['workerResult'],
            reference_input=[_input_entry(contract['input'], 'input',
                                          contract['inputSha256'],
                                          contract['inputBytes'],
                                          _registration_facts(registration)),
                             _input_entry(plan_path, 'plan',
                                          sha256_file(plan_path),
                                          plan_path.stat().st_size)],
            checks=checks, output=output,
            manual_keeps=keep_facts, ledger=ledger_facts,
            extra={'residuals': {'count': len(residuals),
                                 'list': residual_list,
                                 'note': u'SC-09 残留: 阻止本段完成与终态 verify, '
                                         u'不降级写入或已执行决定'},
                   'landStable': land_stable,
                   'gkbjDerivation': derivation_record},
            note=(u'S2 apply: 只写 GKBJ（GHDLTB 稳定摘要前后一致）; 台账按字节承接'
                  u'前次完整台账再追加本轮管控行; SC-11b／16／19 只相对 S2 输入; '
                  u'SC-09 写前写后各重判一次且全量; 独立 verify 的并入复核未实现'
                  u'（未复核并入）'))
        evidence['executionDossier'] = dossier
        deliverable_why = S2_DELIVERABLE_WHY
        if needs_review:
            deliverable_why = u'%s；%s' % (S2_DELIVERABLE_WHY, S2_PENDING_HINT)
        facts = run_facts(
            mode=MODE_APPLY, stage=STAGE_BOUNDARY, stamp=stamp,
            started_at=started_at, finished_at=_timestamp(),
            exit_code=apply_exit,
            write_state=write_state, inputs=[_input_entry(
                contract['input'], 'input', contract['inputSha256'],
                contract['inputBytes'], _registration_facts(registration))],
            output=output, evidence=evidence, scratch=scratch_facts,
            checks=checks, stage_complete=stage_complete,
            needs_review=needs_review, review=review, repository=repo,
            evidence_root=str(contract['outDir']),
            deliverable_why=deliverable_why, residuals=residuals,
            derivation=derivation_record)
        try:
            written = emit_run(contract['outDir'], facts)
        except (OSError, ValueError) as exc:
            raise CleanFailure(
                '正式名已发布, 但本次记录没落成（%s）: 该库未认证、不可用; 现场保留'
                % type(exc).__name__, EXIT_POST_WRITE, write_state,
                code='EVIDENCE_WRITE_FAILED', keep_scratch=True,
                paths={'outDir': str(contract['outDir']),
                       'target': host_env.host_path(contract['target'])})
        if lifetime['remove']:
            shutil.rmtree(lifetime['path'], ignore_errors=True)
        result = result_document(facts)
        outcome = {'exitCode': apply_exit, 'mode': MODE_APPLY,
                   'stage': STAGE_BOUNDARY, 'written': True,
                   'writeState': write_state,
                   'stageComplete': stage_complete,
                   'needsReview': needs_review,
                   'purpose': facts['purpose'],
                   'published': str(published['published']),
                   'sha256': published['sha256'],
                   'candidate': str(candidate),
                   'planFile': host_env.host_path(plan_path),
                   'planSha256': plan_sha,
                   'inputSha256': contract['inputSha256'],
                   'outDir': str(contract['outDir']),
                   'registration': _registration_facts(registration),
                   'decisionFreeze': freeze,
                   'ledger': ledger_facts,
                   'reviewList': review_list,
                   'residualList': residual_list,
                   'sc17': dict((worker.get('selfcheck') or {}).get('SC-17')
                                or {}),
                   'summary': summary,
                   'review': review,
                   'residuals': residuals,
                   'landStable': land_stable,
                   'pendingChecks': pending_checks,
                   'checkErrors': error_names,
                   'requiredUnanswered': required_missing,
                   'decided': (report['decided'] if report else 0),
                   'applied': (report['applied'] if report else 0),
                   'verifiedKeeps': keep_facts['count'],
                   'checks': checks,
                   'dossierPath': dossier['path'],
                   'recordPath': written['recordPath'],
                   'resultPath': written['resultPath'],
                   'result': result,
                   'human': result['human'],
                   'scratch': str(scratch)}
    except CleanFailure as failure:
        failure.paths.setdefault(
            'scratch', str(scratch) if scratch is not None else None)
        if run_dir_owned:
            _record_failure(
                contract, failure, mode=MODE_APPLY, stage=STAGE_BOUNDARY,
                stamp=stamp, started_at=started_at,
                registration=registration, repository=repo, plan=plan_path,
                freeze=freeze, declared=worker, scratch=scratch,
                checks_declared=(worker.get('checks')
                                 if isinstance(worker, dict) else None),
                review=review, derivation=derivation_record)
        else:
            release_scratch(scratch, failure.exit_code, failure.write_state)
        raise
    return outcome


# ---------------------------------------------------------------------------
# 8b. verify 模式: 另进程独立复核本段终态（只读, **永不写库**）
#
# 它和 plan／apply 是**三条编排**, 不是一条带开关:
#
#   * 输入是**两份**库（本段输入 + 本次输出）, 没有写目标、没有候选、不发布;
#   * 单参照一律是 S2 输入（不回溯父 plan、不要求 P1／F1、不引入三源并集）;
#   * 台账只**读**输出目录里的那一份, 不新建、不追加;
#   * 结论只称「本段通过」, 且必须逐项列出**没做**的检查（母版／问题库参照、
#     并入几何复核、长宽比）。
# ---------------------------------------------------------------------------

VERIFY_SCOPE_TEXT = (
    u'只核本次 S2 输入／输出与承接的已核事实（单参照＝S2 输入）: 不回溯父 plan、'
    u'不要求 P1／F1、不引入三源并集; 判据复用 sliver_selfcheck／sc11b_detail／'
    u'sc16_detail／sc19_detail／sc09_residuals, 不复制第二套')
VERIFY_VERDICT_PASS = (
    u'本段通过（只核本次两端; 母版／问题库参照未执行、未复核并入、长宽比未实现）')
VERIFY_PENDING_REMEDY = (
    u'以该输出库在**同一段**出新 plan（clean plan --stage boundary）, 审批台看过并'
    u'确认后 apply, 待审清零后再复核新的输出; **不回 S1 重跑**（那会覆盖管控结果, '
    u'且地类不需要重判）')
# verify **必须**由 worker 逐个交回的检查。少交一项时不能当作「没问题」——那会把
# 「没做」读成「通过」, 是这一类命令最容易犯也最难发现的错（C2 犯过一次）。
VERIFY_JUDGED_CHECKS = ('SC-13', 'SC-13b', 'SC-14', 'SC-11b', 'SC-16',
                        'SC-19', u'保留兑现', 'GHDLTB')


def _read_json_document(path, label, code):
    """读一份 JSON 事实文件: 不存在／读不了／不是对象 → 停下报告（不猜内容）。"""
    target = Path(path)
    if not target.is_file():
        raise CleanFailure('%s 不存在（%s）: 复核靠它证明「这份输出是对这份输入／'
                           u'这份计划做的」, 缺了就不受理' % (label, target),
                           EXIT_TECHNICAL, WRITE_FALSE, code=code,
                           paths={'document': str(target)})
    digest = sha256_file(target)
    try:
        document = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise CleanFailure('%s 读不出来（%s）: 复核资料不可信, 停下报告'
                           % (label, type(exc).__name__), EXIT_TECHNICAL,
                           WRITE_FALSE, code=code + '_UNREADABLE',
                           paths={'document': str(target)})
    if not isinstance(document, dict):
        raise CleanFailure('%s 不是一份记录对象: 复核资料不可信, 停下报告'
                           % label, EXIT_TECHNICAL, WRITE_FALSE,
                           code=code + '_UNUSABLE',
                           paths={'document': str(target)})
    return document, digest


def _verify_dossier(binding):
    """读本次输出旁边的 `执行核对.json`（已在绑定层核过哈希）, 供取用行筛选。"""
    path = (binding or {}).get('dossierPath')
    if not path:
        return None
    target = Path(path)
    if not target.is_file():
        raise CleanFailure(
            u'%s 不见了: 取用行没有绑定对象, 不出具填报单' % DOSSIER_NAME,
            EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_DOSSIER_MISMATCH',
            paths={'dossier': str(target)})
    digest = sha256_file(target)
    if digest != (binding or {}).get('dossierSha256'):
        raise CleanFailure(
            u'%s 在读它的这一瞬间被改过（绑定 %s／现场 %s）: 停下报告'
            % (DOSSIER_NAME, ((binding or {}).get('dossierSha256') or u'—')[:12],
               digest[:12]),
            EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_DOSSIER_MISMATCH',
            paths={'dossier': str(target)})
    try:
        document = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise CleanFailure(
            u'%s 读不出来（%s）: 资料不可信, 不出具填报单'
            % (DOSSIER_NAME, type(exc).__name__),
            EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_DOSSIER_MISMATCH',
            paths={'dossier': str(target)})
    if not isinstance(document, dict) or \
            document.get('schema') != DOSSIER_CONTRACT:
        raise CleanFailure(
            u'%s 不是独立 clean 的执行核对资料: 不拿别的记录当填报单依据'
            % DOSSIER_NAME, EXIT_TECHNICAL, WRITE_FALSE,
            code='VERIFY_DOSSIER_MISMATCH', paths={'dossier': str(target)})
    return document


def _verify_output_binding(contract, plan_sha, freeze):
    """材料绑定: 「这份输出」是不是「这次输入 + 这份 P2 + 这份 F2」跑出来的。

    读输出库旁边的 `来源.json`（那次运行的唯一权威记录）与 `执行核对.json`（绑定
    细节）, 逐项对齐四份哈希（输出／本段输入／P2／冻结决定）与段、退出码、
    `stageComplete`。对不上就停: 那说明拿来的是**不同次运行**的东西, 后面的几何
    检查会变成「拿 A 的计划核 B 的库」, 而且看不出错。

    这一层只判**绑定与资格**, 不判内容——内容由 worker 在运算副本上核。
    """
    out_dir = contract['verify'].parent
    evidence_dir, _layout = _resolve_private_dir(out_dir)
    record_path = evidence_dir / RUN_RECORD_NAME
    record, record_sha = _read_json_document(
        record_path, u'本次输出库旁边的 %s' % RUN_RECORD_NAME,
        'VERIFY_RECORD')
    if record.get('contractId') != RUN_RECORD_CONTRACT or \
            record.get('tool') != 'clean':
        raise CleanFailure(
            '本次输出旁边的记录不是独立 clean 写的（contractId=%r）: 不拿它当复核'
            '依据' % (record.get('contractId'),), EXIT_TECHNICAL, WRITE_FALSE,
            code='VERIFY_RECORD_UNUSABLE',
            paths={'record': str(record_path)})
    if record.get('mode') != MODE_APPLY or \
            record.get('stage') != STAGE_BOUNDARY:
        raise CleanFailure(
            '本次输出旁边的记录是 %r 段（mode=%r）, 不是 S2 apply: 复核对象不对'
            % (record.get('stage'), record.get('mode')), EXIT_TECHNICAL,
            WRITE_FALSE, code='VERIFY_RECORD_UNUSABLE',
            paths={'record': str(record_path)})
    output = dict(record.get('output') or {})
    recorded_sha = output.get('sha256')
    # 同批发布核验: 记录与同批私有结果视图必须一起落成, 缺一份就不认这次运行。
    problem = _published_result_problem(evidence_dir / RESULT_NAME, record)
    if problem:
        raise CleanFailure(
            u'本次输出旁边的同批结果视图缺失或与记录不一致（%s）: 那次运行没走完'
            u'发布, 不能当本次复核依据' % problem,
            EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_RECORD_INCONSISTENT',
            paths={'record': str(record_path)})
    if not recorded_sha:
        raise CleanFailure('本次输出的记录里没有输出哈希: 证明不了复核的是那次运行的'
                           '产物', EXIT_TECHNICAL, WRITE_FALSE,
                           code='VERIFY_RECORD_UNUSABLE',
                           paths={'record': str(record_path)})
    if recorded_sha != contract['verifySha256']:
        same_path = False
        try:
            same_path = host_env.same_path(
                host_env.as_host_path(output.get('path')),
                contract['verify'])
        except host_env.Blocked:
            same_path = False
        if same_path:
            raise CleanFailure(
                u'本次输出库在记录写下之后被改过（记录 %s / 现在 %s）: 变化过的库不能'
                u'套用那次运行的结论'
                % (recorded_sha[:12], contract['verifySha256'][:12]),
                EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_OUTPUT_CHANGED',
                paths={'output': host_env.host_path(contract['verify'])})
        raise CleanFailure(
            u'这条记录记的不是这份输出库（输出哈希不同, 记录指向别处）: 别次运行的'
            u'记录不能当本次复核依据', EXIT_TECHNICAL, WRITE_FALSE,
            code='VERIFY_OUTPUT_MISMATCH',
            paths={'output': host_env.host_path(contract['verify']),
                   'record': str(record_path)})
    exit_code = record.get('exitCode')
    stage_complete = record.get('stageComplete')
    # 待审产物**显式拒绝**: 终态复核只受理本段完成的输出, 并给同段再审的补救。
    # 认证待审的中间库（退 4/yes）同样在这里被拒, 不因改退 `4` 而被当成失败库。
    if stage_complete is not True and (
            exit_code == EXIT_BUSINESS
            or (exit_code == EXIT_OK and output.get('certified') is not False)):
        raise CleanFailure(
            u'这份输出声明「本段没完成」或「仍有待审」（stageComplete=%r, '
            u'needsReview=%r）: 终态复核只受理本段完成的输出。%s'
            % (record.get('stageComplete'), record.get('needsReview'),
               VERIFY_PENDING_REMEDY),
            EXIT_BUSINESS, WRITE_FALSE,
            code=('VERIFY_OUTPUT_PENDING'
                  if record.get('needsReview') else 'VERIFY_OUTPUT_INCOMPLETE'),
            problems=[{'code': ('VERIFY_OUTPUT_PENDING'
                                if record.get('needsReview')
                                else 'VERIFY_OUTPUT_INCOMPLETE'),
                       'detail': u'输出未声明本段完成: 不做终态复核',
                       'remedy': VERIFY_PENDING_REMEDY}],
            paths={'record': str(record_path)})
    if exit_code != EXIT_OK or output.get('certified') is False:
        raise CleanFailure(
            u'那次 S2 apply 本身没成功（退出码 %r, 认证 %r）: 失败库不做终态复核'
            % (exit_code, output.get('certified')), EXIT_TECHNICAL, WRITE_FALSE,
            code='VERIFY_OUTPUT_FAILED',
            paths={'record': str(record_path)})
    inputs = list(record.get('inputs') or [])
    recorded_input = (inputs[0] or {}).get('sha256') if inputs else None
    if recorded_input != contract['inputSha256']:
        raise CleanFailure(
            u'这份输出不是对本次输入做的（记录里的输入 %s / 本次 %s）: 拿两次不同的'
            u'输入做进／出对照, 结论没有意义'
            % ((recorded_input or u'—')[:12], contract['inputSha256'][:12]),
            EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_INPUT_MISMATCH',
            paths={'input': host_env.host_path(contract['input']),
                   'record': str(record_path)})
    evidence = dict(record.get('evidence') or {})
    recorded_plan = ((evidence.get('plan') or {}).get('sha256'))
    recorded_freeze = ((evidence.get('frozenDecisions') or {}).get('sha256'))
    dossier_path = evidence_dir / DOSSIER_NAME
    dossier = None
    dossier_sha = None
    if dossier_path.is_file():
        dossier, dossier_sha = _read_json_document(
            dossier_path, u'本次输出旁边的 %s' % DOSSIER_NAME,
            'VERIFY_DOSSIER')
        if not recorded_plan:
            recorded_plan = ((dossier.get('plan') or {}).get('sha256'))
        if not recorded_freeze:
            recorded_freeze = ((dossier.get('frozenDecisions') or {}).get('sha256'))
        dossier_plan = ((dossier.get('plan') or {}).get('sha256'))
        if recorded_plan and dossier_plan and dossier_plan != recorded_plan:
            raise CleanFailure(
                u'本次输出的两份记录对「用的是哪份 P2」说法不一: 复核资料自相矛盾, '
                u'停下报告', EXIT_TECHNICAL, WRITE_FALSE,
                code='VERIFY_RECORD_INCONSISTENT',
                paths={'record': str(record_path),
                       'dossier': str(dossier_path)})
    if recorded_plan != plan_sha:
        raise CleanFailure(
            u'这份 P2 与产出该输出时用的不是同一份计划（记录 %s / 本次 %s）: 按 A 的'
            u'计划核 B 的库等于没核'
            % ((recorded_plan or u'—')[:12], plan_sha[:12]),
            EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_PLAN_MISMATCH',
            paths={'planSha256': plan_sha, 'record': str(record_path)})
    frozen_sha = (freeze or {}).get('sha256')
    if frozen_sha != recorded_freeze:
        raise CleanFailure(
            u'这份决定文件与产出该输出时冻结的不是同一份（记录 %s / 本次 %s）: 不静默'
            u'退回 CSV 文字, 也不拿新答复套旧输出'
            % ((recorded_freeze or u'（无）')[:12],
               (frozen_sha or u'（无）')[:12]),
            EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_DECISIONS_MISMATCH',
            paths={'decisions': (freeze or {}).get('path'),
                   'record': str(record_path)})
    # 例外填报单的取用源要**绑定完整**: 来源记录登记了执行核对／台账的哈希, 对应的
    # 两份材料就必须在、且字节仍是那一份。缺了或被改过, 取用行号就失去参照, 不能
    # 凭「目录里有个同名文件」授保留资格。
    evidence_ledger = (evidence.get('ledger')
                       if isinstance(evidence.get('ledger'), dict) else None)
    evidence_dossier = (evidence.get('executionDossier')
                        if isinstance(evidence.get('executionDossier'), dict) else None)
    ledger_path = evidence_dir / LEDGER_NAME
    if evidence_ledger and evidence_ledger.get('sha256'):
        if not ledger_path.is_file():
            raise CleanFailure(
                u'来源记录登记了台账（%s）但它不在输出旁边: 取用行没有参照, '
                u'不出具填报单' % LEDGER_NAME, EXIT_TECHNICAL, WRITE_FALSE,
                code='VERIFY_LEDGER_MISMATCH', paths={'ledger': str(ledger_path)})
        actual_ledger = sha256_file(ledger_path)
        if actual_ledger != evidence_ledger['sha256']:
            raise CleanFailure(
                u'台账的字节与来源记录登记的不一致（记录 %s／现场 %s）: 取用行号是相对'
                u'那一份台账的, 台账被改过就不能再据它出填报单'
                % (evidence_ledger['sha256'][:12], actual_ledger[:12]),
                EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_LEDGER_MISMATCH',
                paths={'ledger': str(ledger_path)})
    if evidence_dossier and evidence_dossier.get('sha256'):
        if dossier is None or dossier_sha != evidence_dossier['sha256']:
            raise CleanFailure(
                u'执行核对.json 与来源记录登记的不是同一份（记录 %s／现场 %s）: '
                u'这份资料的取用事实不能作为填报单依据'
                % ((evidence_dossier.get('sha256') or u'—')[:12],
                   (dossier_sha or u'（缺）')[:12]),
                EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_DOSSIER_MISMATCH',
                paths={'dossier': str(dossier_path)})
    return {
        'recordPath': host_env.host_path(record_path),
        'recordSha256': record_sha,
        'dossierPath': (host_env.host_path(dossier_path)
                        if dossier is not None else None),
        'dossierSha256': dossier_sha,
        # 只回传**绑定事实**（路径与哈希）, 不回传执行核对正文: 正文里有几何 payload
        # 与原区域事实, 不该跟着结果记录四处扩散。
        'recordEvidence': {
            'ledger': ({'sha256': evidence_ledger.get('sha256'),
                        'path': evidence_ledger.get('path'),
                        'rows': evidence_ledger.get('rows')}
                       if evidence_ledger else None),
            'executionDossier': ({'sha256': evidence_dossier.get('sha256'),
                                  'path': evidence_dossier.get('path')}
                                 if evidence_dossier else None),
        },
        'outputSha256': recorded_sha,
        'inputSha256': recorded_input,
        'planSha256': recorded_plan,
        'frozenDecisionsSha256': recorded_freeze,
        'recordedStage': record.get('stage'),
        'recordedStageComplete': record.get('stageComplete'),
        'recordedNeedsReview': record.get('needsReview'),
        'recordedExitCode': exit_code,
        'note': (u'材料绑定: 输出／本段输入／P2／冻结决定四份哈希与段、退出码、'
                 u'stageComplete 逐项对齐; 只判绑定与资格, 不判内容'),
    }


def _payload_key(payload):
    """几何 payload 的粗身份（同一份原区域序列化后逐字节相同）。

    verify 在 py3 里拿不到空间引擎, 不能算质心; 但它手里的三份几何都是**同一份
    payload** 的 JSON 往返（plan 块／承接资料／本轮改判块）, 所以用序列化文本当键,
    只做「是不是同一块原区域」的判定, 不替代任何判据。
    """
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(payload)


def _verify_keeps(document, effective, carried_land, carried_boundary=None):
    """本次复核的保留全集: 本轮 P2 的「保留」＋ 承接的前轮有效保留（两层都要）。

    几何一律取 **plan 的 `blocks[].geometry`**（本轮）或**承接资料里那一份**（S1／
    前轮 S2）, **不从最终库反推**——最终部件已经吸收过邻居, 拿它当原始块会自证正确。

    **当前明确改判优先**: 本轮把某块改成非保留（并入／其它）时, 承接资料里同一原区域
    的旧保留必须让位——否则 `manual_keep_parts` 会拿一个已经并走的区域去核兑现,
    SC-09 也会因为它跳过本该报的残留。判定按**原区域**（几何 payload), 不按跨轮块号:
    `B##` 会随重编与融合变化, 同一号在不同轮可能是两块。

    三处集合的键都是 `(层, 原区域)`: 改判只影响**本层**事实, 两层同形时各自的保留资格
    独立成立。两个消费者（`verify_manual_keeps`／`sc09_residuals`）本来就是按层取子集
    的, 只按几何去重会让其中一层既不核兑现、也不因它跳过残留。
    """
    keeps = []
    try:
        keeps.extend(clean_shared.build_manual_keeps(document, effective))
    except clean_shared.Blocked as exc:
        raise CleanFailure(u'本轮人工保留拿不到几何依据: %s' % exc,
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='MANUAL_KEEP_NO_GEOMETRY')
    resolved = set()
    still_kept = set()
    blocks = sliver_plan.plan_blocks_by_id(document)
    for label in (effective or {}):
        item = effective[label]
        block = blocks.get(label) or {}
        payload = block.get('geometry')
        if not payload:
            continue
        key = (block.get(u'layer'), _payload_key(payload))
        if (item.get(u'决定') or u'') == sliver_plan.DECISION_KEEP:
            still_kept.add(key)
        else:
            resolved.add(key)
    # 同一份原区域上既有「保留」又有「并入」时保留优先: 不能因为另有一条并入决定,
    # 就把本轮这块保留踢出兑现核（那会让该区域静默过关）。作用域仍限定在同层。
    resolved -= still_kept
    for layer, facts, note in (
            (sliver_plan.LAYER_BOUNDARY, carried_boundary,
             u'S2 写后已核（承接）'),
            (sliver_plan.LAYER_LANDUSE, carried_land,
             u'S1 写后已核（承接）')):
        for item in (facts or {}).get('items') or []:
            if not isinstance(item, dict):
                continue
            keeps.append({u'块号': text_of(item.get(u'块号')),
                          u'层': layer,
                          u'类别': text_of(item.get(u'类别')),
                          'geometry': item.get('geometry'),
                          u'来源': note})
    seen = set()
    unique = []
    for item in keeps:
        if not item.get('geometry'):
            raise CleanFailure(
                u'保留块 %s（%s）没有几何 payload: 保留兑现核不了, 也不拿台账文字'
                u'顶替' % (item.get(u'块号'), item.get(u'层')),
                EXIT_TECHNICAL, WRITE_FALSE, code='MANUAL_KEEP_NO_GEOMETRY')
        payload_key = (item.get(u'层'), _payload_key(item['geometry']))
        if item.get(u'来源') != u'本次决定' and payload_key in resolved:
            # 本轮明确改判过这块原区域: 旧保留只留历史, 不参与本轮兑现与豁免。
            continue
        if payload_key in seen:
            # 同层同一原区域只核一次。键用**几何＋层**, 不用 `(层, 块号)`: 块号会随重编
            # 与融合变化, 不同区域的两块可能同号, 按块号去重会漏核其中一块; 而丢掉层
            # 又会让另一层的保留被这条去重吃掉。
            continue
        seen.add(payload_key)
        unique.append(item)
    return unique


def _reviewed_copy(contract, scratch):
    """本次输出库的 ASCII 运算副本（只读; 哈希必须与传进来的一致）。"""
    target = host_env.as_host_path(scratch / 'reviewed.mdb')
    if not str(target).isascii():
        raise CleanFailure('复核副本不是 ASCII 路径（%s）' % target,
                           EXIT_TECHNICAL, WRITE_FALSE, code='SCRATCH_NOT_ASCII')
    try:
        shutil.copyfile(str(contract['verify']), str(target))
    except OSError as exc:
        raise CleanFailure('输出库复制到复核副本失败（%s）'
                           % type(exc).__name__, EXIT_TECHNICAL, WRITE_FALSE,
                           code='COPY_FAILED',
                           paths={'output': host_env.host_path(contract['verify']),
                                  'working': str(target)})
    digest = sha256_file(target)
    if digest != contract['verifySha256']:
        raise CleanFailure('复核副本与输出不是同一份字节（副本 %s / 输出 %s）: 复制'
                           '途中被改动或库正被占用, 停下报告'
                           % (digest[:12], contract['verifySha256'][:12]),
                           EXIT_TECHNICAL, WRITE_FALSE, code='COPY_MISMATCH',
                           paths={'working': str(target)})
    return {'path': target, 'sha256': digest,
            'bytes': target.stat().st_size}


def _verify_two_ends(contract):
    """两端字节自检: verify **从不写库**, 前后不一致就是脚本碰到了别人手里的库。"""
    def _same(path, digest):
        try:
            return path.is_file() and sha256_file(path) == digest
        except OSError:
            return False
    return {'input': _same(contract['input'], contract['inputSha256']),
            'output': _same(contract['verify'], contract['verifySha256'])}


def _boundary_verify_job(contract, working, reviewed, document, effective,
                         keeps, previous_ledger, derivation=None,
                         selected_keep_rows=None):
    """verify 的 job JSON: 两份运算副本 + 本次有效决定重建的保留全集 + 只读台账行。

    `writeDb` 是 `None`: worker 在这一支里结构上不写库（`run_clean_boundary_verify`
    只读）。`planBlocks` 只带块号与身份（SC-09 把残块对回本段原块号用）, 不带几何。
    """
    work_dir = Path(working['path']).parent
    blocks = [{'id': block.get('id'), 'identity': block.get('identity')}
              for block in (document.get('blocks') or [])
              if block.get('id') and block.get('identity')]
    return {
        'mode': 'clean',
        'cleanStage': STAGE_BOUNDARY,
        'verifyOnly': True,
        'planOnly': False,
        'villageDb': host_env.host_path(working['path']),
        'verifyDb': host_env.host_path(reviewed['path']),
        'writeDb': None,
        'scratch': host_env.host_path(
            work_dir / 's2_verify_scratch.gdb'),
        'absoluteTolerance': 1e-6,
        'manualKeeps': [dict(item) for item in keeps or []],
        'planBlocks': blocks,
        'decided': sorted(effective.keys(),
                          key=lambda item: sliver_plan.label_index(
                              item, sliver_plan.BLOCK_PREFIX)),
        'previousLedger': [dict(row) for row in (previous_ledger or [])],
        # 例外填报单的取用行（已由 py3 按绑定台账核过）: worker 只做终态几何对齐,
        # 不重新判断「哪一行算保留」。
        'selectedKeepRows': [dict(row) for row in (selected_keep_rows or [])],
        # 仅透传已有派生模式作为来源事实。
        'gkbjDerivation': derivation,
        'result': host_env.host_path(work_dir / 'worker_result.json'),
    }


def _boundary_verify_launch(args, document, effective, keeps, previous_ledger,
                            derivation=None):
    """默认的 `launch`: 起 py2 worker 的 S2 **verify** 分支, 结果原样交回。

    与 apply 的 launch 同形（`(contract, working, third, work_dir)`）, 但第三个参数是
    **被复核的输出副本**, 不是候选: 本段没有候选, 也不发布任何东西。
    """
    def launch(contract, working, reviewed, work_dir):
        job = _boundary_verify_job(contract, working, reviewed, document,
                                   effective, keeps, previous_ledger,
                                   derivation,
                                   getattr(args, 'selected_keep_rows', None))
        return clean_shared.run_worker(args, job, work_dir, tolerate=True)
    return launch


def _verify_keep_facts(keeps, confirmed, output_sha):
    """复核的保留事实（进 `执行核对.json`）: 每条都带原区域与它被核到的那份输出哈希。"""
    done = set()
    for item in confirmed or ():
        done.add((text_of(item.get(u'层')), text_of(item.get(u'块号'))))
    facts = []
    for item in keeps or ():
        key = (text_of(item.get(u'层')), text_of(item.get(u'块号')))
        facts.append({
            u'块号': key[1],
            u'层': key[0],
            u'类别': text_of(item.get(u'类别')),
            u'来源': text_of(item.get(u'来源')) or u'本轮 P2 有效决定',
            'geometry': item.get('geometry'),
            u'核实': {u'本段通过核到': key in done,
                     u'判据': u'manual_keep_parts（原区域完整落在同类别唯一部件里）',
                     u'输出哈希': output_sha,
                     u'绑定': u'本文件 output.sha256',
                     u'说明': (u'独立 verify 在另一个进程里核过, 不改任何库; '
                               u'未通过见检查项「保留兑现」'),
            },
        })
    return {'count': len(facts), 'items': facts, 'outputSha256': output_sha,
            'note': (u'本次复核核到的保留事实: 几何取计划／承接资料里的原区域, '
                     u'不从最终部件反推; 待审项与残留不在此列, 台账文字不授权')}


def _verify_checks(worker, *, residuals, binding, two_ends, ledger_facts):
    """verify 的检查分组: 判过的、只记事实的、未执行的**分开列**。

    「通过」只写这一次真的做了且为真的事; 母版／问题库参照、并入几何复核与长宽比
    本命令没做, 一律进 `notRun`, 结论也只称「本段通过」。
    """
    selfcheck = worker.get('selfcheck') or {}
    land_stable = worker.get('landStable') or {}
    passed = [u'两端字节在复核前后一致（自检: 输入与输出都未改）',
              u'材料绑定: 「本次输入＋P2＋冻结 F2 → 本次输出」四份哈希对齐（自检）',
              u'复核期间没有写任何库、没有写台账（自检: 两端哈希不变）']
    if land_stable.get('ok') is True:
        passed.append(u'GHDLTB 稳定摘要两端一致（OID＋属性＋几何, 自检）')
    facts_only = []
    failed = []
    for name in ('SC-13', 'SC-13b', 'SC-14', 'SC-11b',
                 'SC-16', 'SC-19', u'保留兑现', 'SC-15', 'SC-17'):
        item = selfcheck.get(name)
        if not isinstance(item, dict):
            continue
        if item.get('blocking') is False:
            facts_only.append(u'%s: 只记事实（不作判定）' % name)
            continue
        if item.get('ok'):
            passed.append(u'%s 通过（单参照＝S2 输入; 只读重判）' % name)
        else:
            failed.append(u'%s 未通过（只读重判）' % name)
    if isinstance(selfcheck.get('GHDLTB'), dict) and \
            not selfcheck['GHDLTB'].get('ok'):
        failed.append(u'GHDLTB 稳定摘要两端不一致（OID＋属性＋几何）')
    # 少交一项 = 那一项没做: 既不能进「通过」, 也不能悄悄消失。这里是第二道——
    # 第一道在 `run_boundary_verify`（自称 PASS 却少交 → `VERIFY_CHECK_MISSING`），
    # 走到这里时该已经拦下; 留着是为了将来改了顺序也不会静默放行。
    for name in VERIFY_JUDGED_CHECKS:
        if not isinstance(selfcheck.get(name), dict):
            failed.append(u'%s 未交回（没做的检查不算通过）' % name)
    facts_found = {
        'verifyScope': VERIFY_SCOPE_TEXT,
        'verifyVerdict': (VERIFY_VERDICT_PASS if not failed and not residuals
                          else u'本段不可判通过（只读复核, 两端未改）'),
        'inputUnchanged': two_ends.get('input'),
        'outputUnchanged': two_ends.get('output'),
        'landDigestStable': land_stable.get('ok'),
        'judgedChecks': list(selfcheck.keys()),
        'factsOnly': facts_only,
        'residualCount': len(residuals or []),
        'skippedManualKeep': (worker.get('sc09') or {}).get('skippedManualKeep'),
        'verifiedKeeps': (worker.get('manualKeepsConsulted') or 0),
        'verifyMerge': u'未复核并入（并入几何复核未实现）',
        'aspectRatio': u'未实现（只实现等效宽度 < 0.2 m）',
        'ledgerReadOnly': dict(ledger_facts or {}),
        'binding': {key: binding.get(key) for key in
                    ('recordPath', 'recordSha256', 'dossierPath',
                     'outputSha256', 'inputSha256', 'planSha256',
                     'frozenDecisionsSha256', 'recordedStageComplete')},
        'notRunDetail': list(worker.get('verifyNotRun') or []),
    }
    return check_groups(
        worker.get('checks'), passed=passed, failed=failed, pending=(),
        not_run=list(worker.get('verifyNotRun') or []),
        base_not_run=list(S2_VERIFY_NOT_RUN), facts_found=facts_found)


def _write_verify_summary(run_dir, *, stamp, plan_path, plan_sha, contract,
                          binding, checks, residuals, two_ends, ledger_facts,
                          keeps, verified_keeps, land_stable, worker,
                          exception_form=None):
    """verify 摘要（人读）: 结论只称「本段通过」, 未执行项逐条列出。"""
    path = _private_dir(run_dir) / VERIFY_SUMMARY_NAME
    lines = [u'# 碎面处理摘要（S2 管控段 独立终态复核）', '',
             u'- 运行戳: %s' % stamp,
             u'- 本次输入（S2 输入, 只读）: %s'
             % host_env.host_path(contract['input']),
             u'- 本次输出（被复核, 只读）: %s'
             % host_env.host_path(contract['verify']),
             u'- plan（P2）: %s' % plan_path,
             u'- plan SHA256: %s' % plan_sha,
             u'- 写库: 没有（verify 只读; 两端字节在复核前后一致: 输入 %s／输出 %s）'
             % (u'是' if two_ends.get('input') else u'否',
                u'是' if two_ends.get('output') else u'否'),
             u'- 材料绑定: 输出 %s／输入 %s／P2 %s／冻结决定 %s'
             % ((binding.get('outputSha256') or u'—')[:12],
                (binding.get('inputSha256') or u'—')[:12],
                (binding.get('planSha256') or u'—')[:12],
                (binding.get('frozenDecisionsSha256') or u'—')[:12]),
             u'- 复核范围: %s' % VERIFY_SCOPE_TEXT,
             u'- 保留兑现: %d 条已核（几何取计划／承接资料, 不从最终库反推）'
             % (verified_keeps or 0),
             u'- GHDLTB 稳定摘要（OID＋属性＋几何）两端一致: %s'
             % (u'是' if (land_stable or {}).get('ok') is True else u'否'),
             u'- 台账（只读引用）: %s（%d 行; 本命令不写台账）'
             % ((ledger_facts or {}).get('path') or u'（无）',
                (ledger_facts or {}).get('rows') or 0),
             u'- SC-09 残留: %d 条（全量）' % len(residuals or []),
             u'- 质检保留例外填报单: %s'
             % ((u'%d 条 · %s' % ((exception_form or {}).get('count', 0),
                                  (exception_form or {}).get('html') or u'—'))
                if exception_form else u'（本次未生成）'),
             u'- 结论: %s' % VERIFY_VERDICT_PASS,
             u'- 交付: %s' % VERIFY_DELIVERABLE_WHY,
             '']
    if residuals:
        lines += [u'## SC-09 残留清单（全量, 不截断）', '']
        for item in residuals:
            if not isinstance(item, dict):
                continue
            lines.append(u'- %s %s %s %s'
                         % (text_of(item.get(u'层')),
                            text_of(item.get(u'块号')) or
                            text_of(item.get(u'结果定位号')) or u'—',
                            text_of(item.get(u'建议动作')) or u'—',
                            text_of(item.get(u'规则码')) or u''))
        lines += ['', u'残留清单文件: %s'
                  % (host_env.host_path(_private_dir(run_dir) /
                                        RESIDUAL_LIST_NAME)), '']
    lines += [u'## 检查', '']
    for name in checks.get('passed') or []:
        lines.append(u'- 通过: %s' % name)
    for name in checks.get('failed') or []:
        lines.append(u'- 失败: %s' % name)
    for name in (checks.get('facts') or {}).get('factsOnly') or []:
        lines.append(u'- 事实: %s' % name)
    lines += [u'- 未执行: %s' % item for item in checks.get('notRun') or []]
    lines.append('')
    path.write_text(u'\n'.join(lines) + u'\n', encoding='utf-8')
    return {'path': host_env.host_path(path), 'sha256': sha256_file(path),
            'bytes': path.stat().st_size}


def run_boundary_verify(input_db, out_dir, *, output_db=None, plan_file=None,
                        decisions=None, stamp=None, source_run=None,
                        from_apply=None, repository=None, launch=None,
                        arcgis_python=None, timeout=None,
                        stage=STAGE_BOUNDARY):
    """S2 独立终态复核: 另进程、只读本次两端、**不写任何库**。

    与 `run_boundary_apply` 同构（scratch／ASCII 副本／py2 worker／证据四件套）, 但
    差别决定了它必须是**另一条编排**: 输入是两份库、没有候选、没有发布、没有台账
    写入, 结论只称「本段通过」。

    退出码: `0` 本段通过 ／`2` 复核不通过或复核本身失败（零写, 两端不变）／`3` 两端
    字节在复核期间变了（脚本缺陷: 碰到别人手里的库, 现场保留）／`4` 这份输出不是
    「本段完成」的产物, 或答复集合与输出对不上（按同段再审补答后再复核）。
    """
    started_at = _timestamp()
    stamp = (str(stamp).strip() if stamp else '') or \
        time.strftime('%Y%m%d-%H%M%S')
    input_db, output_db, plan_file, decisions, source_run = \
        _resolve_verify_source(
            input_db, output_db, plan_file, decisions, source_run, from_apply)
    contract = prepare(MODE_VERIFY, stage, input_db, out_dir,
                       verify_db=output_db)
    plan_path = None
    document = None
    plan_sha = None
    registration = {}
    carried = {'items': []}
    carried_land = {'items': []}
    repo = dict(repository) if repository is not None else repository_facts()
    scratch = None
    run_dir_owned = False
    freeze = None
    worker = {}
    binding = {}
    ledger_facts = {}
    two_ends = {'input': True, 'output': True}
    residuals = ()
    keeps = []
    derivation_record = None
    try:
        plan_path = _require_plan(plan_file)
        decisions_path = _require_decisions(decisions)
        try:
            contract['outDir'].mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise CleanFailure('输出目录建不出来（%s）: %s'
                               % (type(exc).__name__, contract['outDir']),
                               EXIT_TECHNICAL, code='OUTPUT_DIR_EXISTS')
        run_dir_owned = True
        document, plan_sha = _load_boundary_plan(
            plan_path, _actual_input(contract))
        registration = registry_match(contract['input'],
                                      contract['inputSha256'],
                                      contract['inputBytes'], source_run)
        verdict = stage_source_verdict(registration, STAGE_BOUNDARY,
                                       contract['input'])
        if not verdict['ok']:
            raise CleanFailure(
                u'%s: 本段输入不受理, 库未写（零写）。%s'
                % (verdict['detail'], verdict['remedy']),
                EXIT_TECHNICAL, WRITE_FALSE, code=verdict['code'],
                problems=[{'code': verdict['code'],
                           'detail': verdict['detail'],
                           'remedy': verdict['remedy']}],
                paths={'input': host_env.host_path(contract['input']),
                       'record': registration.get('recordPath')})
        carried = carried_keep_facts(contract['input'], registration,
                                     source_run,
                                     layer=sliver_plan.LAYER_BOUNDARY)
        carried_land = carried_keep_facts(contract['input'], registration,
                                          source_run,
                                          layer=sliver_plan.LAYER_LANDUSE)
        required = sliver_plan.required_blocks(document)
        if decisions_path is not None:
            freeze = freeze_decisions(decisions_path, contract['outDir'])
        parsed_path = Path(freeze['frozenPath']) if freeze else None
        try:
            rows = sliver_plan.parse_decisions(parsed_path, document, plan_sha)
            effective, _sources = sliver_plan.effective_decisions(rows)
        except sliver_plan.PlanError as exc:
            raise CleanFailure(u'决定文件不可受理: %s' % exc,
                               _plan_error_exit(exc), WRITE_FALSE,
                               code=('DECISION_BINDING'
                                     if getattr(exc, 'kind', 'format') ==
                                     'binding' else 'DECISION_FORMAT'))
        # 仅透传来源链已有模式; 缺失不影响 S2 复核。
        derivation_mode, derivation_origin = source_derivation(registration)
        derivation_record = {'mode': derivation_mode,
                             'source': derivation_origin, 'facts': {}}
        # 材料绑定: 输出必须是「这份输入 + 这份 P2 + 这份 F2」的产物; 待审产物在这里
        # 就被显式拒绝（退 4, 同段再审）。
        binding = _verify_output_binding(contract, plan_sha, freeze)
        required_missing = [label for label in required
                            if label not in effective]
        if required_missing:
            raise CleanFailure(
                u'P2 里有 %d 块 required 没有对应的有效决定（%s）: 这份 F2 不是产出'
                u'该输出的那一份答复集合, 复核结论会替人猜; %s'
                % (len(required_missing), u','.join(required_missing[:6]),
                   VERIFY_PENDING_REMEDY),
                EXIT_BUSINESS, WRITE_FALSE,
                code='VERIFY_DECISIONS_INCOMPLETE',
                problems=[{'code': 'VERIFY_DECISIONS_INCOMPLETE',
                           'detail': u'required 块没有有效决定',
                           'remedy': VERIFY_PENDING_REMEDY}])
        keeps = _verify_keeps(document, effective, carried_land,
                              carried)
        ledger_dir = contract['verify'].parent
        ledger_evidence, _layout = _resolve_private_dir(ledger_dir)
        ledger_path = ledger_evidence / LEDGER_NAME
        ledger_before = (sha256_file(ledger_path)
                         if ledger_path.is_file() else None)
        previous_rows = _read_ledger_at(ledger_dir)
        # 保留例外填报单的取用行: 只认执行核对里绑定台账哈希的那几行; 未绑定时
        # `bound=False`（0 条不冒充「本村没有保留例外」）。
        dossier_document = _verify_dossier(binding)
        selection = clean_exception_form.select_bound_keep_rows(
            previous_rows, dossier_document, ledger_path,
            (binding or {}).get('recordEvidence'))
        scratch = scratch_dir(MODE_VERIFY, stamp)
        working = working_copy(contract, scratch)
        reviewed = _reviewed_copy(contract, scratch)
        args = _WorkerArgs(arcgis_python, timeout)
        args.selected_keep_rows = list(selection['rows'])
        launcher = launch or _boundary_verify_launch(
            args, document, effective, keeps, previous_rows, derivation_mode)
        worker = launcher(dict(contract), dict(working), reviewed,
                          Path(working['path']).parent)
        if not isinstance(worker, dict):
            worker = {'resultMissing': True, 'problems': [
                {'code': 'WORKER_RESULT_MISSING',
                 'detail': u'worker 没有交回可信结果（超时／坏 JSON／无结果）'}]}
        # 两端字节自检: verify 从不写库。变了就是脚本缺陷, 当场停在现场。
        two_ends = _verify_two_ends(contract)
        if not (two_ends['input'] and two_ends['output']):
            raise CleanFailure(
                u'两端字节在复核期间变了（输入 %s／输出 %s）: verify 结构上不写库, '
                u'这说明脚本碰到了别人手里的库, 立即停下报告（脚本缺陷）'
                % (u'变了' if not two_ends['input'] else u'没变',
                   u'变了' if not two_ends['output'] else u'没变'),
                EXIT_POST_WRITE, WRITE_UNKNOWN, code='VERIFY_TOUCHED_DB',
                paths={'input': host_env.host_path(contract['input']),
                       'output': host_env.host_path(contract['verify'])})
        if worker.get('written') or worker.get('writeStarted'):
            raise CleanFailure(
                u'worker 声明自己写过库（written=%r／writeStarted=%r）: verify 这一支'
                u'结构上不写库, 协议矛盾, 停下报告'
                % (worker.get('written'), worker.get('writeStarted')),
                EXIT_TECHNICAL, WRITE_FALSE, code='VERIFY_DECLARED_WRITE')
        problems = [dict(item) for item in (worker.get('problems') or [])
                    if isinstance(item, dict)]
        if worker.get('resultMissing') and not any(
                item.get('code') for item in problems):
            problems.append({'code': 'WORKER_RESULT_MISSING',
                             'detail': u'worker 没有可信结果'})
        residuals = list(worker.get('residuals') or [])
        if residuals and not any(item.get('code') == 'SC09_RESIDUAL'
                                 for item in problems):
            # 残留与「PASS」互斥: 只靠 worker 自报状态会把「还能处置的对象」读成
            # 通过。这里补一条同码问题, 让退出码与记录都不说谎。
            problems.append({
                'code': 'SC09_RESIDUAL',
                'detail': u'SC-09 残留 %d 条: 本段不可判通过（全量明细见本次残留'
                          u'清单）' % len(residuals)})
        error_names = list(worker.get('checkErrors') or [])
        selfcheck = worker.get('selfcheck') or {}
        for name in sorted(selfcheck):
            item = selfcheck.get(name)
            if not isinstance(item, dict) or item.get('blocking') is False:
                continue
            if item.get('ok') is False and name not in error_names:
                # worker 的 `checkErrors` 是权威; 但这儿不许出现「自检项红了、状态
                # 却仍是 PASS」的自相矛盾——那正是「没写库所以算过」的入口。
                error_names.append(name)
        # 少交一项 = 那一项没做: 单独给码, 不让它混进「某项红了」的措辞里。只在
        # worker **自称 PASS** 时判——它压根没交回结果时, 缺的是整份结果, 那是另一
        # 条（`WORKER_RESULT_MISSING`）, 不能拿六条「没交回」把真原因淹掉。
        missing_checks = ([name for name in VERIFY_JUDGED_CHECKS
                           if not isinstance(selfcheck.get(name), dict)]
                          if worker.get('workerStatus') == 'PASS' else [])
        if missing_checks:
            problems.append({
                'code': 'VERIFY_CHECK_MISSING',
                'detail': (u'worker 没有交回 %s 的结果: 没做的检查不能算通过, '
                           u'本段不可判通过（只读复核, 两端未改）'
                           % u','.join(missing_checks))})
        if error_names and not any(item.get('code') == 'VERIFY_CHECK_FAILED'
                                   for item in problems):
            # 同理: 检查项红了就不是通过。**不能**因为「verify 没有业务写」就把它
            # 读成「没写坏, 所以算过」。
            problems.append({
                'code': 'VERIFY_CHECK_FAILED',
                'detail': u'本段不可判通过（只读复核, 两端未改）: %s'
                          % u','.join(error_names)})
        if worker.get('workerStatus') != 'PASS' or problems:
            # 只读复核拿不到 worker 结果 = 零写执行故障（退 3）, 不是数据拒止。
            raise _worker_failure(worker, WRITE_FALSE, problems,
                                  exec_on_missing=True)
        # 《质检保留例外填报单》: 复核通过即写（0 条也写凭证）, 0 条与「未绑定」在页面上
        # 是两种不同结论, 不混成一句「本村没有保留例外」。
        keeps_report = dict(worker.get('exceptionKeeps') or {})
        try:
            exception_form = clean_exception_form.write_form(
                _private_dir(contract['outDir']),
                items=keeps_report.get('items') or [],
                bound=bool(selection.get('bound')),
                grown_non_sliver=int(
                    keeps_report.get('grownNonSliverCount') or 0),
                unmatched=keeps_report.get('unresolved') or [],
                sc17_exceeded=bool(
                    ((worker.get('selfcheck') or {}).get('SC-17') or {}
                     ).get('ok') is False))
        except OSError as exc:
            raise CleanFailure(
                u'填报单没写出来（%s）: 复核结论未出具; 现场保留'
                % type(exc).__name__, EXIT_EXEC, WRITE_FALSE,
                code='FORM_WRITE_FAILED', keep_scratch=True,
                paths={'outDir': str(contract['outDir'])})
        land_stable = dict(worker.get('landStable') or {})
        ledger_after = (sha256_file(ledger_path)
                        if ledger_path.is_file() else None)
        if ledger_after != ledger_before:
            raise CleanFailure(
                u'台账在复核期间被改动（%s）: verify 只读引用台账, 不新建、不追加'
                % host_env.host_path(ledger_path),
                EXIT_POST_WRITE, WRITE_UNKNOWN, code='VERIFY_TOUCHED_LEDGER',
                paths={'ledger': host_env.host_path(ledger_path)})
        ledger_facts = {
            'path': (host_env.host_path(ledger_path)
                     if ledger_path.is_file() else None),
            'sha256': ledger_after,
            'bytes': (ledger_path.stat().st_size
                      if ledger_path.is_file() else None),
            'rows': len(previous_rows),
            'readOnly': True,
            'source': host_env.host_path(ledger_dir),
            'note': (u'台账只读引用: 本命令不写台账、不新建、不追加; 行号取用绑定'
                     u'上面这一份哈希'),
        }
        output = {'role': 'reviewed_output',
                  'path': host_env.host_path(contract['verify']),
                  'sha256': contract['verifySha256'],
                  'bytes': contract['verifyBytes'],
                  'certified': True,
                  'registration': {'status': 'reviewed_by_this_run',
                                   'reason': None},
                  'note': (u'本次只读复核它, 没有写它; 认证来自产出它的那次 S2 '
                           u'apply 记录, 本次只称「本段通过」')}
        checks = _verify_checks(worker, residuals=residuals, binding=binding,
                                two_ends=two_ends, ledger_facts=ledger_facts)
        keep_facts = _verify_keep_facts(keeps, worker.get('keeps'),
                                        contract['verifySha256'])
        try:
            residual_list = (_write_residual_list(contract['outDir'], residuals)
                             if residuals else None)
            worker_result_path = _copy_worker_result(contract['outDir'],
                                                     worker, scratch)
        except (OSError, csv.Error) as exc:
            raise CleanFailure(
                '本次证据没落成（%s）: 没有出具任何结论; 现场保留'
                % type(exc).__name__, EXIT_EXEC, WRITE_FALSE,
                code='EVIDENCE_WRITE_FAILED', keep_scratch=True,
                paths={'outDir': str(contract['outDir'])})
        evidence = _join_evidence(
            plan=_evidence_file(plan_path),
            freeze=freeze,
            worker_result=worker_result_evidence(
                {'resultPath': host_env.host_path(worker_result_path)
                 if worker_result_path else None}),
            registration=registration,
            ledger={'path': ledger_facts['path'],
                    'sha256': ledger_facts['sha256'],
                    'bytes': ledger_facts['bytes'],
                    'readOnly': True},
            residual_list=residual_list)
        evidence['outputBinding'] = binding
        evidence['twoEnds'] = two_ends
        evidence['exceptionForm'] = exception_form
        summary = _write_verify_summary(
            contract['outDir'], stamp=stamp,
            plan_path=host_env.host_path(plan_path), plan_sha=plan_sha,
            contract=contract, binding=binding, checks=checks,
            residuals=residuals, two_ends=two_ends,
            ledger_facts=ledger_facts, keeps=keeps,
            verified_keeps=keep_facts['count'], land_stable=land_stable,
            worker=worker, exception_form=exception_form)
        evidence['summary'] = summary
        lifetime = scratch_lifetime(scratch, EXIT_OK, WRITE_FALSE)
        scratch_facts = {'path': lifetime['path'],
                         'retained': lifetime['retained'],
                         'reason': lifetime['reason']}
        dossier = write_dossier(
            contract['outDir'], mode=MODE_VERIFY, stage=STAGE_BOUNDARY,
            stamp=stamp, plan=evidence['plan'], freeze=freeze,
            worker_result=evidence['workerResult'],
            reference_input=[
                _input_entry(contract['input'], 'input',
                             contract['inputSha256'], contract['inputBytes'],
                             _registration_facts(registration)),
                _input_entry(contract['verify'], 'reviewed_output',
                             contract['verifySha256'], contract['verifyBytes'])],
            checks=checks, output=output, manual_keeps=keep_facts,
            ledger=ledger_facts,
            extra={'binding': binding,
                   'twoEnds': two_ends,
                   'gkbjDerivation': derivation_record,
                   'verifyNotRun': list(S2_VERIFY_NOT_RUN),
                   'residuals': {'count': len(residuals),
                                 'list': residual_list,
                                 'note': u'SC-09 残留: 阻止本段通过; 本命令只读, '
                                         u'两端未改'},
                   'exceptionForm': dict(exception_form,
                                         bound=bool(selection.get('bound')),
                                         selectedLines=list(
                                             selection.get('usedLines') or []),
                                         grownNonSliverCount=int(
                                             keeps_report.get(
                                                 'grownNonSliverCount') or 0))},
            note=(u'S2 独立终态复核: 只读本次两端（单参照＝S2 输入）, 没有写任何库; '
                  u'SC-11b／16／19 与 SC-13／13b／14／18 复用既有判据, SC-15／17 '
                  u'只记事实; 母版／问题库参照、并入几何复核、长宽比未执行'
                  u'（逐项见 notRun）'))
        evidence['executionDossier'] = dossier
        facts = run_facts(
            mode=MODE_VERIFY, stage=STAGE_BOUNDARY, stamp=stamp,
            started_at=started_at, finished_at=_timestamp(), exit_code=EXIT_OK,
            write_state=WRITE_FALSE,
            inputs=[_input_entry(contract['input'], 'input',
                                 contract['inputSha256'],
                                 contract['inputBytes'],
                                 _registration_facts(registration))],
            output=output, evidence=evidence, scratch=scratch_facts,
            checks=checks, stage_complete=None, needs_review=None,
            review=(), repository=repo, evidence_root=str(contract['outDir']),
            plan_facts=plan_summary(document, plan_path, plan_sha),
            deliverable_why=VERIFY_DELIVERABLE_WHY, residuals=residuals,
            derivation=derivation_record)
        try:
            written = emit_run(contract['outDir'], facts)
        except (OSError, ValueError) as exc:
            raise CleanFailure(
                '复核结论没落成（%s）: 没有出具任何结论; 现场保留'
                % type(exc).__name__, EXIT_EXEC, WRITE_FALSE,
                code='EVIDENCE_WRITE_FAILED', keep_scratch=True,
                paths={'outDir': str(contract['outDir'])})
        if lifetime['remove']:
            shutil.rmtree(lifetime['path'], ignore_errors=True)
        result = result_document(facts)
        outcome = {'exitCode': EXIT_OK, 'mode': MODE_VERIFY,
                   'stage': STAGE_BOUNDARY, 'written': False,
                   'writeState': WRITE_FALSE, 'stageComplete': None,
                   'needsReview': None, 'purpose': facts['purpose'],
                   'verified': True,
                   'inputSha256': contract['inputSha256'],
                   'outputSha256': contract['verifySha256'],
                   'outputPath': host_env.host_path(contract['verify']),
                   'outDir': str(contract['outDir']),
                   'binding': binding,
                   'twoEnds': two_ends,
                   'planFile': host_env.host_path(plan_path),
                   'planSha256': plan_sha,
                   'decisionFreeze': freeze,
                   'ledger': ledger_facts,
                   'residualList': residual_list,
                   'summary': summary,
                   'review': (),
                   'residuals': residuals,
                   'landStable': land_stable,
                   'checkErrors': error_names,
                   'verifiedKeeps': keep_facts['count'],
                   'sc17': dict((worker.get('selfcheck') or {}).get('SC-17') or {}),
                   'exceptionKeepCount': exception_form['count'],
                   'unmatchedKeeps': exception_form['unmatchedKeeps'],
                   'exceptionFormHtml': exception_form['html'],
                   'exceptionFormCsv': exception_form['csv'],
                   'exceptionFormBound': exception_form['bound'],
                   'grownNonSliverCount': exception_form['grownNonSliver'],
                   'requiredUnanswered': [],
                   'checks': checks,
                   'dossierPath': dossier['path'],
                   'recordPath': written['recordPath'],
                   'resultPath': written['resultPath'],
                   'result': result,
                   'human': result['human'],
                   'scratch': str(scratch)}
    except CleanFailure as failure:
        failure.paths.setdefault(
            'scratch', str(scratch) if scratch is not None else None)
        if run_dir_owned:
            _record_failure(
                contract, failure, mode=MODE_VERIFY, stage=STAGE_BOUNDARY,
                stamp=stamp, started_at=started_at,
                registration=registration, repository=repo, plan=plan_path,
                freeze=freeze, declared=worker, scratch=scratch,
                checks_declared=(worker.get('checks')
                                 if isinstance(worker, dict) else None),
                residuals=(residuals or None),
                derivation=derivation_record,
                reviewed_output=(
                    {'role': 'reviewed_output',
                     'path': host_env.host_path(contract['verify']),
                     'sha256': contract['verifySha256'],
                     'bytes': contract['verifyBytes']}
                    if contract.get('verify') else None))
        else:
            release_scratch(scratch, failure.exit_code, failure.write_state)
        raise
    return outcome


# ---------------------------------------------------------------------------
# 9. workbench 模式: 一次只读展示导出 + 离线审批台页面
#
# 这一步**不判业务、不写库**: 展示快照由 `workbench_display` 对同一份本段输入做只读
# 原生导出, 页面由 `review_workbench` 装配。两个子产物分目录（`<out>/display` 与
# `<out>/page`）, 因为它们各自在目录根写一份 `evidence.json`, 同名不同 schema, 混在
# 一起会互相覆盖。
#
# 样式取自**随包预置**的两份脱敏静态簿（`templates/workbench/style*.json`）, 运行期
# 不启动 32 位 PowerShell 探针: 审批台要的是颜色与线宽, 不是再读一次 MXD。
# ---------------------------------------------------------------------------

WORKBENCH_STYLE_PLAN = 'templates/workbench/style_from_mxd.json'
WORKBENCH_STYLE_CONTROL = 'templates/workbench/style_control.json'

# 属「开工前提不满足」的码: 路径、目录占用、随包资产缺失、段不受理。其余一律按
# 「数据/绑定/自检不通过」（gate）或「执行未完成」（exec）收, 不混成同一个数字。
_WORKBENCH_PREFLIGHT = frozenset((
    'DISPLAY_INPUT_MISSING', 'DISPLAY_OUT_EXISTS', 'DISPLAY_OUT_IN_REPO',
    'DISPLAY_PLAN_INPUT', 'DISPLAY_STAGE', 'DISPLAY_STAGE_LAYER',
    'DISPLAY_STAGING_NOT_ASCII', 'DISPLAY_MISSING', 'OUT_EXISTS', 'OUT_IN_REPO',
    'STYLE_PLAN_LAYER', 'STYLE_CONTROL_LAYER', 'WORKBENCH_PLAN_MISSING',
    'WORKBENCH_STYLE_MISSING', 'PATH_UNSUPPORTED', 'INPUT_NOT_A_FILE',
    'OUTPUT_DIR_EXISTS',
))
_WORKBENCH_EXEC = frozenset((
    'DISPLAY_WORKER_NO_RESULT', 'DISPLAY_WORKER_FAILED', 'DISPLAY_WORKER_SCHEMA',
    'DISPLAY_WORKER_TIMEOUT', 'DISPLAY_STAGING_MISMATCH', 'PAGE_SUBPROCESS_FAILED',
))


def _workbench_failure(code, message, paths=None):
    """导出／装配的预期拒绝 → `CleanFailure`（退 2 或 3, 全部 `written=no`）。"""
    exit_code = EXIT_EXEC if code in _WORKBENCH_EXEC else EXIT_TECHNICAL
    return CleanFailure(message, exit_code, WRITE_FALSE, code=code, paths=paths)


def _report_code(message):
    """`review_workbench.Report` 的 `CODE: detail` 前缀; 没有前缀即 `PAGE_FAILED`。"""
    match = re.match(r'([A-Z][A-Z0-9_]{2,}):', str(message) or '')
    return match.group(1) if match else 'PAGE_FAILED'


def run_workbench(input_db, out_dir, *, plan_file, arcgis_python=None,
                  timeout=None, export=None, generate=None):
    """一次 `clean workbench`: 展示快照 + 离线审批台页面（**只读、不写库**）。

    `export`／`generate` 只给测试替换（生产分别指向 `workbench_display.run_export`
    与 `review_workbench.generate`）, 与 `run_plan(launch=...)` 同一种注入方式。
    """
    plan_path = None
    if plan_file is None:
        raise CleanFailure('workbench 需要一份 plan: 页面上的块与候选只认本段方案',
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='WORKBENCH_PLAN_MISSING')
    try:
        plan_path = host_env.as_host_path(plan_file)
        source = host_env.as_host_path(input_db)
        out = host_env.as_host_path(out_dir)
    except host_env.Blocked as exc:
        raise _workbench_failure('PATH_UNSUPPORTED',
                                 '路径不合法（%s）: 用 Windows 绝对路径给 '
                                 '--plan-file／--input-db／--out-dir' % exc)
    if not plan_path.is_file():
        raise _workbench_failure('WORKBENCH_PLAN_MISSING',
                                 'plan 文件不存在（%s）: 页面上的块与候选只认本段方案'
                                 % plan_path)
    if not source.is_file():
        raise _workbench_failure('INPUT_NOT_A_FILE',
                                 '本次输入库不存在（%s）: 展示导出要读它' % source)
    if out.exists():
        raise _workbench_failure('OUTPUT_DIR_EXISTS',
                                 '输出目录已存在（%s）: 不覆盖已有页面, 请换新目录'
                                 % out)
    repo_root = Path(clean_shared.ROOT)
    if host_env.same_path(out, repo_root) or host_env.inside(out, repo_root):
        raise _workbench_failure('OUT_IN_REPO',
                                 '输出目录在仓库内（%s）: 页面与快照属证据, 必须放仓库外'
                                 % out)
    styles = {}
    for role, relative in (('plan', WORKBENCH_STYLE_PLAN),
                           ('control', WORKBENCH_STYLE_CONTROL)):
        path = repo_root / relative
        if not path.is_file():
            raise _workbench_failure(
                'WORKBENCH_STYLE_MISSING',
                '随包静态样式簿缺失（%s）: 重新从仓库取得, 不要在运行期临时探针'
                % relative, paths={'style': str(path)})
        styles[role] = path

    try:
        plan_bytes = plan_path.read_bytes()
        plan_sha = sliver_plan.sha256_bytes(plan_bytes)
        plan_doc = json.loads(plan_bytes.decode('utf-8'))
    except (ValueError, UnicodeDecodeError, OSError) as exc:
        raise _workbench_failure(
            'PLAN_UNUSABLE',
            'plan 文件不可读或不是合法 JSON（%s）: 页面上的块与候选只认本段方案'
            % type(exc).__name__)
    if not isinstance(plan_doc, dict):
        raise _workbench_failure(
            'PLAN_UNUSABLE',
            'plan 顶层不是 JSON 对象: 页面上的块与候选只认本段方案')
    plan_layers = [str(item) for item in (plan_doc.get('layers') or [])
                   if item]
    if not plan_layers:
        plan_layers = sorted(set(
            str(block.get('layer'))
            for block in (plan_doc.get('blocks') or [])
            if isinstance(block, dict) and block.get('layer')))

    if export is None:
        import workbench_display  # 延迟导入: 它与本模块互相引用（只在运行时用）
        export = workbench_display.run_export
    if generate is None:
        import review_workbench
        generate = review_workbench.generate

    priv = _private_dir(out)
    display_dir = priv / 'display'
    page_dir = priv / 'page'
    page_path = priv / 'review-workbench.html'
    try:
        if timeout:
            display_summary = export(str(plan_path), str(source), str(display_dir),
                                     arcgis_python=arcgis_python, timeout=timeout)
        else:
            display_summary = export(str(plan_path), str(source), str(display_dir),
                                     arcgis_python=arcgis_python)
    except Exception as exc:                                    # noqa: BLE001
        code = getattr(exc, 'code', None)
        if code:
            raise _workbench_failure(code, '展示快照导出未完成',
                                     paths={'outDir': str(out)})
        raise
    display_path = Path(display_summary['display'])

    # 页面生成器自己打印一份 JSON 摘要; 这里捕获它, 只取落盘事实, 不把摘要原样上屏。
    buffer = io.StringIO()
    namespace = argparse.Namespace(plan=str(plan_path), display=str(display_path),
                                   style=str(styles['plan']),
                                   style_control=str(styles['control']),
                                   out=str(page_dir), html_out=str(page_path))
    try:
        with contextlib.redirect_stdout(buffer):
            generate(namespace, time.time())
    except Exception as exc:                                    # noqa: BLE001
        code = getattr(exc, 'code', None) or _report_code(exc)
        hint = ('页面自检未通过' if code == 'PAGE_SELF_CHECK_FAILED'
                else '审批台页面未生成')
        raise _workbench_failure(code, '%s（快照留在 %s）'
                                 % (hint, display_dir),
                                 paths={'outDir': str(out),
                                        'display': str(display_dir)})
    if not page_path.is_file():
        raise _workbench_failure('PAGE_SUBPROCESS_FAILED',
                                 '页面生成器没有写出审批台页面: 未产出页面'
                                 '（快照留在 %s）' % display_dir,
                                 paths={'outDir': str(out)})
    try:
        page_summary = json.loads(buffer.getvalue())
        data_check = json.loads((page_dir / 'data-check.json').read_text(
            encoding='utf-8'))
    except (ValueError, OSError) as exc:
        raise _workbench_failure('PAGE_SUBPROCESS_FAILED',
                                 '页面摘要或 data-check.json 读不出来（%s）: 页面已写出, '
                                 '但结果块无法据它给出块数与 SC-17 事实' % type(exc).__name__,
                                 paths={'outDir': str(out), 'page': str(page_dir)})
    stats = dict(data_check.get('problems') or {})
    sc17 = stats.get('sc17_exceeded')
    return {
        'exitCode': EXIT_OK, 'mode': 'workbench', 'written': False,
        'writeState': WRITE_FALSE, 'stage': display_summary.get('stage'),
        'outDir': str(out),
        'displayDir': str(display_dir),
        'display': dict(display_summary),
        'pageDir': str(page_dir),
        'htmlPath': str(page_path),
        'pageSha256': (page_summary.get('sha256')
                       if isinstance(page_summary, dict) else None),
        'blocks': int(stats.get('rows') or 0),
        'required': int(stats.get('required') or 0),
        'sanxianHints': int(stats.get('sanxian_hints') or 0),
        'sc17Exceeded': sc17,
        'sc17TinyKept': stats.get('sc17_tiny_kept_count'),
        'planFile': host_env.host_path(plan_path),
        'stamp': plan_doc.get('stamp'),
        'planSha256': plan_sha,
        'planFilename': sliver_plan.plan_file_name(plan_sha),
        'planFingerprint': sliver_plan.fingerprint(plan_sha),
        'layers': plan_layers,
        'blockCandidates': _block_candidates_map(plan_doc),
        'styleFiles': {'plan': host_env.host_path(styles['plan']),
                       'control': host_env.host_path(styles['control'])},
    }


def _copy_worker_result(run_dir, worker, scratch):
    """把 worker 的私有结果放进成功目录（路径引用, 不把它当批准源）。"""
    result_dir = Path(scratch) if scratch is not None else None
    if result_dir is None:
        return None
    source = result_dir / 'worker_result.json'
    if not source.is_file():
        return None
    target = _private_dir(run_dir) / WORKER_RESULT_NAME
    shutil.copyfile(str(source), str(target))
    return target


# ---------------------------------------------------------------------------
# 7. 失败收尾: 本次的失败只指本次证据
# ---------------------------------------------------------------------------

def _record_failure(contract, failure, *, mode, stage, stamp, started_at,
                    registration, repository, plan, freeze, declared, scratch,
                    checks_declared=None, review=(), reviewed_output=None,
                    residuals=None, derivation=None):
    """把**本次**失败写成本次的证据。

    要点: 没有 worker 结果就不编 worker 路径; 正式名即使已经出现也不认证为成功
    （`certified: false`）; 记录写不成就保留 scratch 并让退出码留在非 0。
    `reviewed_output` 只有 verify 给: 那是**别人的**产物（本次只读它）, 失败记录里
    照样把它的路径与哈希写清, 但 `certified: false`——本次没有为它出具通过结论。
    """
    run_dir = contract.get('outDir')
    if run_dir is None or not Path(run_dir).is_dir():
        release_scratch(scratch, failure.exit_code, failure.write_state)
        return None
    target = contract.get('target')
    output = None
    if target is not None and Path(target).is_file():
        output = {'role': 'output', 'path': host_env.host_path(target),
                  'sha256': sha256_file(target),
                  'bytes': Path(target).stat().st_size,
                  'certified': False,
                  'registration': {'status': 'unverified_this_run',
                                   'reason': 'EVIDENCE_UNSETTLED'}}
    if reviewed_output is not None:
        output = dict(reviewed_output)
        output['certified'] = False
        output['registration'] = {'status': 'unverified_this_run',
                                  'reason': 'EVIDENCE_UNSETTLED'}
        output['note'] = u'本次只读复核它, 没有为它出具通过结论'
    inputs = [_input_entry(contract['input'], 'input', contract['inputSha256'],
                           contract['inputBytes'],
                           _registration_facts(registration))]
    checks = check_groups(
        checks_declared,
        failed=[{'code': code} for code in failure.codes],
        base_not_run=(S2_VERIFY_NOT_RUN if mode == MODE_VERIFY else
                      (NOT_RUN_BY_STAGE_APPLY.get(stage)
                       if mode == MODE_APPLY else None))
        or NOT_RUN_BY_STAGE.get(stage))
    evidence = _join_evidence(
        plan=_evidence_file(plan) if plan else None,
        freeze=dict(freeze) if freeze else None,
        worker_result=worker_result_evidence(declared),
        registration=registration)
    residual_list = None
    if residuals:
        # 残留清单是「不可判通过」的主要证据: 失败记录里也要全量落盘, 否则人只能读到
        # 一句「有残留」而看不到是哪几块。
        try:
            residual_list = _write_residual_list(Path(run_dir), residuals)
        except (OSError, csv.Error) as exc:
            failure.keep_scratch = True
            failure.paths['residualListError'] = type(exc).__name__
            residual_list = None
        evidence['residualList'] = residual_list
    lifetime = scratch_lifetime(scratch, failure.exit_code,
                                failure.write_state,
                                force_keep=failure.keep_scratch)
    scratch_facts = {'path': lifetime['path'], 'retained': lifetime['retained'],
                     'reason': lifetime['reason']}
    failure.paths.setdefault('scratch', lifetime['path'])
    residual_facts = {} if residuals is None else {'residuals': residuals}
    try:
        evidence['executionDossier'] = write_dossier(
            Path(run_dir), mode=mode, stage=stage, stamp=stamp or '',
            plan=evidence['plan'], freeze=freeze,
            worker_result=evidence['workerResult'],
            reference_input=inputs, checks=checks, output=output,
            extra=({'residuals': {'count': len(residuals),
                                  'list': residual_list,
                                  'note': u'SC-09 残留: 阻止本段通过; 本次只读, '
                                          u'两端未改'}}
                   if residuals else None),
            note=u'本次失败: 只记事实与证据路径, 不认证任何成果')
        facts = run_facts(
            mode=mode, stage=stage, stamp=stamp or '', started_at=started_at,
            finished_at=_timestamp(), exit_code=failure.exit_code,
            write_state=failure.write_state, inputs=inputs, output=output,
            evidence=evidence, scratch=scratch_facts, checks=checks,
            problems=failure.problems,
            stage_complete=None, needs_review=None, review=review,
            repository=repository, purpose=PURPOSE_UNUSABLE,
            evidence_root=str(run_dir), derivation=derivation, **residual_facts)
        written = emit_run(Path(run_dir), facts)
        failure.paths.setdefault('recordPath', written['recordPath'])
        failure.paths.setdefault('resultPath', written['resultPath'])
        error = None
    except (OSError, ValueError) as exc:
        # 证据都没落成: 现场必须留住, 退出码不许变 0。
        failure.keep_scratch = True
        lifetime = scratch_lifetime(scratch, failure.exit_code,
                                    failure.write_state, force_keep=True)
        failure.paths['evidenceError'] = type(exc).__name__
        failure.paths['scratch'] = lifetime['path']
        error = exc
    if lifetime['remove'] and lifetime['path']:
        shutil.rmtree(lifetime['path'], ignore_errors=True)
    return error


# ---------------------------------------------------------------------------
# 8. apply 模式: 候选在 scratch, 正式库只出现一次
# ---------------------------------------------------------------------------

def _require_plan(plan_file):
    if plan_file is None:
        raise CleanFailure('apply 需要一份可执行的 plan: 没有方案就不写库, 也不猜',
                           EXIT_TECHNICAL, WRITE_FALSE, code='PLAN_MISSING')
    try:
        path = host_env.as_host_path(plan_file)
    except host_env.Blocked as exc:
        raise CleanFailure('plan 路径不合法（%s）' % exc, EXIT_TECHNICAL,
                           WRITE_FALSE, code='PLAN_MISSING')
    if not path.is_file():
        raise CleanFailure('plan 文件不存在（%s）: 没有可执行的方案, 不产生正式库'
                           % path, EXIT_TECHNICAL, WRITE_FALSE, code='PLAN_MISSING')
    return path


def publish_candidate(contract, candidate):
    """候选 → 运行目录临时名 → **同目录**改名为正式名; 不覆盖、不替换。

    不跨卷原子改名: scratch 在 C 盘的 TEMP、运行目录可能在 D 盘, 直接 `File.Move`
    跨卷不是原子动作。所以先在**同一目录**落地一份字节副本, 再改名。
    """
    if contract.get('mode') != MODE_APPLY or not contract.get('target'):
        raise CleanFailure('只有 apply 段会发布正式库（mode=%r）'
                           % contract.get('mode'), EXIT_TECHNICAL,
                           code='PUBLISH_NOT_APPLICABLE')
    try:
        candidate = host_env.as_host_path(candidate)
    except host_env.Blocked as exc:
        raise CleanFailure('候选路径不合法（%s）' % exc, EXIT_TECHNICAL,
                           code='CANDIDATE_MISSING')
    if not candidate.is_file():
        raise CleanFailure('候选库不存在（%s）: 没有候选就没有可发布的正式库'
                           % candidate, EXIT_TECHNICAL, WRITE_FALSE,
                           code='CANDIDATE_MISSING')
    out_dir = contract['outDir']
    target = contract['target']
    if host_env.inside(candidate, out_dir):
        raise CleanFailure('候选落在本次运行目录里（%s）: 相当于提前发布, 正式名尚未'
                           ' 发布, 停下报告' % candidate, EXIT_POST_WRITE,
                           WRITE_TRUE, code='CANDIDATE_INSIDE_OUT',
                           paths={'candidate': str(candidate)})
    if target.exists():
        raise CleanFailure('正式名已被占用（%s）: 不覆盖、不替换, 现场保留' % target,
                           EXIT_POST_WRITE, WRITE_TRUE,
                           code='TARGET_OCCUPIED',
                           paths={'candidate': str(candidate),
                                  'target': str(target)})
    staging = out_dir / PUBLISH_TEMP_NAME
    candidate_sha = sha256_file(candidate)
    try:
        # 运行目录由本次运行拥有: 直接调用发布原语时也兜底建一次（`run_apply` 早已
        # 建过, 那是同一条前提的早一步）。
        out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(candidate), str(staging))
    except OSError as exc:
        raise CleanFailure('候选复制到运行目录失败（%s）: 正式名未出现, 现场保留'
                           % type(exc).__name__, EXIT_POST_WRITE, WRITE_TRUE,
                           code='PUBLISH_FAILED',
                           paths={'candidate': str(candidate)})
    if sha256_file(staging) != candidate_sha:
        raise CleanFailure('落地副本与候选不是同一份字节: 停下报告, 不发布',
                           EXIT_POST_WRITE, WRITE_TRUE, code='PUBLISH_COPY_MISMATCH',
                           paths={'candidate': str(candidate),
                                  'staging': str(staging)})
    try:
        fs_publish.publish_mdb_no_replace(staging, target, out_dir)
    except host_env.Blocked as exc:
        raise CleanFailure(
            '发布失败（%s）: 正式名未出现, 该库未认证、不可用; 现场保留在 %s'
            % (exc, staging), EXIT_POST_WRITE, WRITE_TRUE,
            code='PUBLISH_FAILED',
            paths={'candidate': str(candidate), 'staging': str(staging),
                   'target': str(target)})
    return {'published': target, 'sha256': candidate_sha,
            'staging': str(staging)}


def run_apply(input_db, out_dir, stage=STAGE_LANDUSE, plan_file=None,
              *, stamp=None, decisions=None, source_run=None,
              repository=None, launch=None, arcgis_python=None, timeout=None,
              workbench_dir=None, ack_defaults=None, partial=False):
    """apply 唯一阶段分发入口: 按 `stage` 转交真实业务实现。

    `decisions` 给了就先冻结副本、**只解析副本**; `source_run` 是显式旧运行目录
    （库被搬走后仍可核对来源; 无登记不等于确认不匹配, 显式错来源拒绝承接并零写）。
    S1 → `run_landuse_apply`（判据、写两层、写后核验）,
    S2 → `run_boundary_apply`（判据、**只写 GKBJ**、台账承接、写后重读）;
    两段各有自己的编排函数, 写态只按 worker 事实判定, 不凭候选文件存在推断。
    """
    _require_apply_stage(stage)
    if stage == STAGE_LANDUSE:
        return run_landuse_apply(
            input_db, out_dir, plan_file=plan_file, decisions=decisions,
            stamp=stamp, source_run=source_run, repository=repository,
            launch=launch, arcgis_python=arcgis_python, timeout=timeout,
            workbench_dir=workbench_dir, ack_defaults=ack_defaults,
            partial=partial)
    return run_boundary_apply(
        input_db, out_dir, plan_file=plan_file, decisions=decisions,
        stamp=stamp, source_run=source_run, repository=repository,
        launch=launch, arcgis_python=arcgis_python, timeout=timeout,
        workbench_dir=workbench_dir, ack_defaults=ack_defaults,
        partial=partial)


def _json(document):
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)


# ---------------------------------------------------------------------------
# 9. 公开入口: `cungui clean plan|apply|verify ...`
#
# 注册进 `cli/cungui.py` 的 `COMMANDS`, 这里是同一个 argparse 与 `main()`:
# 分发器只交 argv、退码原样透出, 不复制业务参数。直接跑 `python scripts/clean.py`
# 等价（同一实现, 不是第二个入口）, 开发与原生验证都用它。
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog='cungui clean',
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description='碎面处理: 一份库进、一份库出。plan 只出方案（地类段／管控段）, '
                    'apply 按 plan 与七列答复写本段新库（S1 写两层、S2 只写 GKBJ）, '
                    'verify 只读复核管控段终态（另进程, 只称「本段通过」）, '
                    'workbench 出审批台（人看块与候选）',
        epilog='示例:\n'
               '  cungui clean plan --stage landuse --input-db "<输入库.mdb>" '
               '--out-dir "<本次新计划目录>" --gkbj-derivation full\n'
               '（示例模式须由用户当次确认）')
    commands = parser.add_subparsers(dest='command')
    plan = commands.add_parser('plan', help='只出方案, 不写库',
                               allow_abbrev=False,
                               formatter_class=argparse.RawDescriptionHelpFormatter,
                               epilog='示例:\n'
                                      '  cungui clean plan --stage landuse '
                                      '--input-db "<输入库.mdb>" --out-dir '
                                      '"<本次新计划目录>" --gkbj-derivation full\n'
                                      '  cungui clean plan --stage boundary '
                                      '--continue-from "<上一轮apply目录>" '
                                      '--out-dir "<本次新计划目录>"\n'
                                      '（示例模式须由用户当次确认）')
    plan.add_argument('--stage', default=STAGE_LANDUSE,
                      choices=tuple(sorted(PLAN_STAGE_LAYERS.keys())),
                      help='段: landuse（S1 地类段）／boundary（S2 管控段, '
                           '只出 P2）')
    plan.add_argument('--input-db', default=None, help='本次唯一输入库 mdb（只读）')
    plan.add_argument('--continue-from', default=None,
                      help='上一轮 apply 运行目录（从来源记录推导 --input-db 与 --source-run; 与 --input-db／--source-run 互斥）')
    plan.add_argument('--out-dir', required=True,
                      help='本次运行目录（必须是不存在的新目录）')
    plan.add_argument('--stamp', default=None,
                      help='逻辑运行号（默认按当前时间生成; 同输入同号可复现同字节 plan）')
    plan.add_argument('--village-code', default=None,
                      help='12 位村码（沿用 T16 参数）: 仅在 BSM 推不出时显式给')
    plan.add_argument('--source-run', default=None,
                      help='上一次成功运行的目录（来源记录／承接的已核保留事实; '
                           '库可移动, 按哈希认）')
    plan.add_argument(DERIVATION_PARAMETER,
                      choices=DERIVATION_MODES, default=None,
                      help='管控边界的派生模式（**没有默认值**, 每次由人与 agent 确认: '
                           'incremental=增量派生, 只重算地类改动区内的管控类别, 区外'
                           '连类别带几何原样保留, 动态维护通常选它——已备案成果里与 '
                           'R07 不一致的归属可能是有意为之, 整体重算会洗掉它们、'
                           '提交时多出要写说明的调整; full=整体重算, 按 R07 全层重派, '
                           '与改前实现一致。缺这个参数时脚本仍会算出两种模式各会改'
                           '多少片的事实, 但不写 plan、退 4, 请确认后加参数重出 plan）, '
                           '只 --stage landuse 接受')
    plan.add_argument('--arcgis-python', default=host_env.DEFAULT_ARCGIS_PYTHON,
                      help='ArcGIS 10.8 的 py2 解释器')
    plan.add_argument('--timeout', type=int, default=3600,
                      help='worker 超时秒数')
    apply_cmd = commands.add_parser(
        'apply', help='按 plan 写本段新库（S1: 写两层; S2: 只写 GKBJ）',
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n  cungui clean apply --stage landuse --input-db "<输入库.mdb>" '
               '--out-dir "<新运行目录>" --plan-file "<plan.json>" '
               '--decisions "<人已确认的七列答复.csv>"')
    apply_cmd.add_argument('--stage', default=STAGE_LANDUSE,
                           choices=(STAGE_LANDUSE, STAGE_BOUNDARY),
                           help='段: landuse（S1, 写两层）／boundary（S2, 只写 GKBJ, '
                                '台账承接、SC-09 残留清单只在此段判）')
    apply_cmd.add_argument('--input-db', required=True)
    apply_cmd.add_argument('--out-dir', required=True)
    apply_cmd.add_argument('--plan-file', required=True)
    apply_cmd.add_argument('--decisions', default=None,
                           help='F1 七列 CSV（缺省＝本次零人工决定行）')
    apply_cmd.add_argument('--stamp', default=None)
    apply_cmd.add_argument('--source-run', default=None)
    apply_cmd.add_argument(
        '--workbench-dir', default=None,
        help='本轮审批台运行目录（有块、无必答且本轮零有效逐块决定时必传, '
             '用于核验本轮先审证据或真实曲边失败记录; 只读路径）')
    apply_cmd.add_argument(
        '--ack-defaults', default=None,
        help='本轮 plan 的 16 位计划指纹（有块、无必答且本轮零有效逐块决定时'
             '必传, 与 --workbench-dir 配对确认已看图采纳默认）')
    apply_cmd.add_argument(
        '--partial', action='store_true', default=False,
        help='仅在设计人员明确授权分轮部分落库时传入: 允许存在未答必答块时仍写出可续审中间库（退 4、written: yes）')
    apply_cmd.add_argument('--arcgis-python', default=host_env.DEFAULT_ARCGIS_PYTHON)
    apply_cmd.add_argument('--timeout', type=int, default=3600)
    verify_cmd = commands.add_parser(
        'verify', help='独立终态复核 S2（只读本次两端, 绝不写任何库）',
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n  cungui clean verify --stage boundary --input-db "<输入库.mdb>" '
               '--output-db "<输出库.mdb>" --out-dir "<新复核目录>" '
               '--plan-file "<plan.json>"\n'
               '  cungui clean verify --stage boundary '
               '--from-apply "<最后一次S2_apply目录>" --out-dir "<新复核目录>"')
    verify_cmd.add_argument('--stage', default=STAGE_BOUNDARY,
                            choices=(STAGE_BOUNDARY,),
                            help='verify 只接 boundary（S2 管控段）: 地类段没有独立'
                                 '复核, 它的结论由自己的写后断言负责')
    verify_cmd.add_argument('--input-db', default=None,
                            help='本次 S2 的输入库 mdb（只读, 单参照）')
    verify_cmd.add_argument('--output-db', default=None,
                            help='本次 S2 的输出库 mdb（只读, 被复核的那一端）')
    verify_cmd.add_argument('--out-dir', required=True,
                            help='本次复核证据目录（必须是不存在的新目录）')
    verify_cmd.add_argument('--plan-file', default=None,
                            help='P2（产出该输出时用的那份计划）')
    verify_cmd.add_argument('--decisions', default=None,
                            help='F2 七列 CSV（产出该输出时冻结的那份; 缺省＝该轮'
                                 '零人工决定）')
    verify_cmd.add_argument('--stamp', default=None)
    verify_cmd.add_argument('--source-run', default=None,
                            help='上一次运行目录（来源记录／承接的已核保留事实）')
    verify_cmd.add_argument(
        '--from-apply', default=None,
        help='最后一次 S2 管控段 apply 运行目录（自动推导两端库、P2、冻结决定与前序来源; 与显式路径参数互斥）')
    verify_cmd.add_argument('--arcgis-python',
                            default=host_env.DEFAULT_ARCGIS_PYTHON)
    verify_cmd.add_argument('--timeout', type=int, default=3600)
    workbench_cmd = commands.add_parser(
        'workbench', help='出离线审批台页面（只读展示导出 + 页面装配, 不写库）',
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n  cungui clean workbench --plan-file "<plan.json>" '
               '--input-db "<输入库.mdb>" --out-dir "<新页面目录>"')
    workbench_cmd.add_argument('--plan-file', required=True,
                               help='本段 plan（审批事实只认它）')
    workbench_cmd.add_argument('--input-db', required=True,
                               help='本段输入库 mdb（只读, 展示快照读它）')
    workbench_cmd.add_argument('--out-dir', required=True,
                               help='本次页面目录（必须是不存在的新目录, 仓库外）')
    workbench_cmd.add_argument('--arcgis-python', default=None,
                               help='ArcGIS 10.8 的 py2 解释器（缺省按宿主解析）')
    workbench_cmd.add_argument('--timeout', type=int, default=3600,
                               help='展示导出 worker 的超时秒数（到点终止, 退 3）')
    return parser


# ---------------------------------------------------------------------------
# 10. 终端结果块与脱敏详情
#
# 屏幕只给 **<= 20 行**的确定导航（五码退出码 0/2/3/4/5 一一对应 status）; 分项明细写
# `<out_dir>/<subcommand>_agent_detail.json`。两处都**只放路径、SHA-256、退出码、
# 规则码、块号/候选号、检查项名称与整数条数**: 几何、坐标、属性值、BSM/OBJECTID、
# 面积（含合计浮点）一概不进。
# ---------------------------------------------------------------------------

AGENT_DETAIL_SCHEMA = 'fjrp.clean.agent-detail/1'

# 管控段的 3503 风险提示: 只要 `sc17_exceeded: yes` 就必须转达, 不能因为「本段没新增
# 碎面」或「本段尚未完成」就省掉——送检的是终态库, 风险不随出口变化。
SC17_NOTE = (u'。注意: 管控段留存 < 1 m² 碎面合计 > 1.0 m², 送检会报 3503 一级硬错'
             u'且不可填例外')

# 属「开工前提不满足」（preflight）的码; 其余退 2 的失败按「数据/绑定/自检不通过」
# （gate）收——两者对人的下一步不同: 改路径重试 vs 回上游工作库。
PREFLIGHT_CODES = frozenset((
    'PATH_UNSUPPORTED', 'INPUT_NOT_MDB', 'INPUT_NOT_A_FILE', 'OUTPUT_DIR_EXISTS',
    'OUTPUT_OVERLAPS_INPUT', 'TARGET_OCCUPIED', 'OUT_IN_REPO', 'PLAN_MISSING',
    'PLAN_UNUSABLE', 'PLAN_CONTRACT', 'PLAN_STAGE', 'PLAN_STAGE_LAYER',
    'MODE_UNSUPPORTED', 'STAGE_UNSUPPORTED', 'SOURCE_RUN_UNUSABLE',
    'WORKBENCH_PLAN_MISSING', 'WORKBENCH_STYLE_MISSING',
    # verify 的路径类拒绝也是「开工前提不满足」: 改 --output-db／--out-dir 就能重试,
    # 让人「回上游工作库」是错的指引（数据本身没被质疑）。
    'VERIFY_OUTPUT_MISSING', 'VERIFY_OUTPUT_NOT_MDB', 'VERIFY_OUTPUT_NOT_A_FILE',
    'VERIFY_OUTPUT_SAME_AS_INPUT', 'VERIFY_OUTPUT_INSIDE_OUT',
    'DECISION_FORMAT',
    'ARGS_MISSING', 'SHORTCUT_CONFLICT',
    'CONTINUE_FROM_UNUSABLE', 'FROM_APPLY_UNUSABLE',
)) | DEFAULT_ACK_CODES


def _written_text(state):
    return {WRITE_FALSE: 'no', WRITE_TRUE: 'yes'}.get(state, 'unknown')


def _detail_path(out_dir, subcommand):
    if not out_dir:
        return None
    return (Path(out_dir) / clean_shared.AGENT_DIR_NAME /
            ('%s_agent_detail.json' % subcommand))


def _write_agent_detail(out_dir, subcommand, exit_code, code, document):
    """落脱敏详情; 写不出来只少一条路径, 不把已完成的业务动作报成失败。"""
    path = _detail_path(out_dir, subcommand)
    if path is None:
        return None
    payload = {'schema': AGENT_DETAIL_SCHEMA, 'subcommand': subcommand,
               'exit_code': exit_code, 'code': code}
    payload.update(privacy.project_clean_detail(subcommand, document))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_json(payload), encoding='utf-8', newline='\n')
    except (OSError, ValueError):
        return None
    return host_env.host_path(path)


def _check_names(checks):
    """检查项名称（`SC-13` 一类规则码, 不含任何数据值）。"""
    groups = dict(checks or {})
    names = {'passed': list(groups.get('passed') or []),
             'failed': [str(item) for item in (groups.get('failed') or [])],
             'not_run': list(groups.get('notRun') or [])}
    return names


def _sc17_text(facts):
    """SC-17 事实 → `yes|no` 或 `None`（没有这项事实时不写这个键）。"""
    if not isinstance(facts, dict) or 'ok' not in facts:
        return None
    return 'no' if facts.get('ok') else 'yes'


def _plan_detail(outcome):
    plan = dict(outcome.get('plan') or {})
    plan_sha = outcome.get('planSha256') or plan.get('sha256')
    plan_filename = plan.get('planFilename')
    if not plan_filename and plan_sha:
        plan_filename = sliver_plan.plan_file_name(plan_sha)
    plan_fingerprint = plan.get('planFingerprint')
    if not plan_fingerprint and plan_sha:
        plan_fingerprint = sliver_plan.fingerprint(plan_sha)
    block_candidates = plan.get('blockCandidates')
    return {
        'stage': outcome.get('stage'),
        'stamp': (plan.get('stamp') if 'stamp' in plan
                  else outcome.get('stamp')),
        'plan_file': outcome.get('planPath'),
        'plan_filename': plan_filename,
        'plan_sha256': outcome.get('planSha256'),
        'plan_fingerprint': plan_fingerprint,
        'blocks': outcome.get('blocks'),
        'required': list(plan.get('required') or []),
        'layers': list(plan.get('layers') or []),
        'block_candidates': (dict(block_candidates)
                             if isinstance(block_candidates, dict)
                             else {}),
        'carried_keeps': outcome.get('carriedKeeps'),
        'input_sha256': outcome.get('inputSha256'),
        'sc17_exceeded': _sc17_text(outcome.get('sc17')),
    }


def _apply_detail(outcome):
    return {
        'stage': outcome.get('stage'),
        'stage_complete': bool(outcome.get('stageComplete')),
        'needs_review': bool(outcome.get('needsReview')),
        'remaining_required': len(outcome.get('requiredUnanswered') or []),
        'residual_count': (len(outcome.get('residuals') or [])
                           if isinstance(outcome.get('residuals'), (list, tuple))
                           else None),
        'decided': outcome.get('decided'),
        'applied': outcome.get('applied'),
        'verified_keeps': outcome.get('verifiedKeeps'),
        'output_path': outcome.get('published'),
        'output_sha256': outcome.get('sha256'),
        'input_sha256': outcome.get('inputSha256'),
        'plan_sha256': outcome.get('planSha256'),
        'sc17_exceeded': _sc17_text(outcome.get('sc17')),
        'checks': _check_names(outcome.get('checks')),
        'check_errors': [str(item) for item in (outcome.get('checkErrors') or [])],
    }


def _verify_detail(outcome):
    return {
        'stage': STAGE_BOUNDARY,
        'verified_keeps': outcome.get('verifiedKeeps'),
        'exception_keep_count': outcome.get('exceptionKeepCount'),
        'unmatched_keeps': outcome.get('unmatchedKeeps'),
        'exception_form_bound': outcome.get('exceptionFormBound'),
        'grown_non_sliver_count': outcome.get('grownNonSliverCount'),
        'exception_form_html': outcome.get('exceptionFormHtml'),
        'exception_form_csv': outcome.get('exceptionFormCsv'),
        'input_sha256': outcome.get('inputSha256'),
        'output_sha256': outcome.get('outputSha256'),
        'plan_sha256': outcome.get('planSha256'),
        'sc17_exceeded': _sc17_text(outcome.get('sc17')),
        'checks': _check_names(outcome.get('checks')),
        'check_errors': [str(item) for item in (outcome.get('checkErrors') or [])],
    }


def _workbench_detail(outcome):
    return {
        'stage': outcome.get('stage'),
        'stamp': outcome.get('stamp'),
        'plan_filename': outcome.get('planFilename'),
        'plan_fingerprint': outcome.get('planFingerprint'),
        'layers': list(outcome.get('layers') or []),
        'block_candidates': dict(outcome.get('blockCandidates') or {}),
        'html_path': outcome.get('htmlPath'),
        'page_sha256': outcome.get('pageSha256'),
        'blocks': outcome.get('blocks'),
        'required': outcome.get('required'),
        'sanxian_hints': outcome.get('sanxianHints'),
        'sc17_exceeded': ('yes' if outcome.get('sc17Exceeded') is True
                          else 'no' if outcome.get('sc17Exceeded') is False
                          else None),
        'sc17_tiny_kept_count': outcome.get('sc17TinyKept'),
        'plan_file': outcome.get('planFile'),
    }


def _plan_parent(outcome):
    """plan 出口没带 `--out-dir` 时把明细写回 plan 文件旁边。

    plan 现在落在 `<run_dir>/_private/` 下: 明细必须写回 `<run_dir>/_agent/`, 不能
    在 `_private/` 里再套一层 `_agent/`。两者都没有（只出现在最小桩里）时返回 `None`:
    少写一条可选路径, 不把已经完成的业务动作报成失败。
    """
    plan_path = outcome.get('planPath')
    if not plan_path:
        return None
    parent = Path(plan_path).parent
    if parent.name == clean_shared.PRIVATE_DIR_NAME:
        return parent.parent
    return parent


def _emit_success_block(run_dir, keys, exit_code=EXIT_OK,
                        code=result_block.CODE_NONE):
    """成功出口: 公开信封先落盘再打结果块; 信封写不成就按 `written` 改走失败出口。"""
    return result_block.emit_with_fallback('clean', exit_code, code,
                                           run_dir=run_dir, **keys)


def _emit_success(subcommand, outcome):
    """成功出口: 结果块 + 脱敏详情（退 0, `code: none`; 待审 apply 退 4）。"""
    stage = outcome.get('stage')
    emit_exit = EXIT_OK
    emit_code = result_block.CODE_NONE
    if subcommand == 'plan':
        plan = dict(outcome.get('plan') or {})
        blocks = int(outcome.get('blocks') or 0)
        keys = {'subcommand': 'plan', 'written': 'no',
                'stage': stage or '—',
                'plan_file': outcome.get('planPath'),
                'blocks': blocks,
                'required': len(plan.get('required') or []),
                'carried_keeps': int(outcome.get('carriedKeeps') or 0)}
        sc17 = _sc17_text(outcome.get('sc17'))
        if sc17 and stage == STAGE_BOUNDARY:
            keys['sc17_exceeded'] = sc17
        if blocks == 0:
            summary = u'本段新增待处置碎面为 0: 计划已出, 无需打开审批台'
            next_action = (u'直接省略 --decisions 调 cungui clean apply --stage %s '
                           u'--plan-file <plan_file> 过段（如本段曾有待审, 仍按同段续审'
                           u'流程）' % (stage or STAGE_LANDUSE))
        else:
            summary = (u'本段计划已出: %d 块待审阅（必答 %d）'
                       % (blocks, keys['required']))
            next_action = (u'调 cungui clean workbench --plan-file <plan_file> '
                           u'--input-db <本段输入> --out-dir <新目录> 生成离线审批台, '
                           u'交设计人员确认后按七列 decisions.csv 调 cungui clean '
                           u'apply --stage %s' % (stage or STAGE_LANDUSE))
        if sc17 == 'yes':
            next_action += SC17_NOTE
        run_dir_for_emit = outcome.get('outDir') or _plan_parent(outcome)
        detail = _write_agent_detail(run_dir_for_emit,
                                     'plan', 0, result_block.CODE_NONE,
                                     _plan_detail(outcome))
    elif subcommand == 'apply':
        remaining = len(outcome.get('requiredUnanswered') or [])
        complete = bool(outcome.get('stageComplete'))
        decided = int(outcome.get('decided') or 0)
        applied = int(outcome.get('applied') or 0)
        if not complete and outcome.get('exitCode') == EXIT_BUSINESS:
            # 认证发布但仍待审／有残留: 受控中间库可续审, 必须退 4 让人停机续审。
            emit_exit = EXIT_BUSINESS
            emit_code = result_block.CODE_DECISION
        keys = {'subcommand': 'apply', 'written': 'yes',
                'stage': stage or '—',
                'stage_complete': 'yes' if complete else 'no',
                'remaining_required': remaining,
                'decided': decided,
                'applied': applied}
        if stage == STAGE_BOUNDARY:
            keys['residual_count'] = len(outcome.get('residuals') or [])
        sc17 = _sc17_text(outcome.get('sc17'))
        if sc17 and stage == STAGE_BOUNDARY:
            keys['sc17_exceeded'] = sc17
        keys['output_path'] = outcome.get('published')
        if not complete:
            summary = (u'本段尚未完成: %d 块仍待答; 写出的是可续审的新库'
                       % remaining)
            next_action = (u'严禁转段或进入制表: 以 output_path 与 --source-run '
                           u'<本轮目录> 同段重跑 cungui clean plan --stage %s + '
                           u'cungui clean workbench 续审'
                           % (stage or STAGE_LANDUSE))
            if sc17 == 'yes':
                next_action += SC17_NOTE
        elif stage == STAGE_LANDUSE:
            summary = u'地类段完成（本段未声明交付）: 新库已发布'
            next_action = (u'以 output_path 为 --input-db 跑 cungui clean plan '
                           u'--stage boundary 开始管控段')
        else:
            summary = u'管控段完成（本段未声明交付）: 新库已发布'
            next_action = (u'运行 cungui clean verify 独立复核并导出质检保留例外填报单')
            if sc17 == 'yes':
                next_action += SC17_NOTE
        detail = _write_agent_detail(outcome.get('outDir'), 'apply', emit_exit,
                                     emit_code, _apply_detail(outcome))
        run_dir_for_emit = outcome.get('outDir')
    elif subcommand == 'verify':
        keys = {'subcommand': 'verify', 'written': 'no',
                'stage': STAGE_BOUNDARY}
        sc17 = _sc17_text(outcome.get('sc17'))
        keys['sc17_exceeded'] = sc17 or 'no'
        keys['exception_keep_count'] = int(
            outcome.get('exceptionKeepCount') or 0)
        unmatched = int(outcome.get('unmatchedKeeps') or 0)
        keys['unmatched_keeps'] = unmatched
        keys['exception_form_html'] = outcome.get('exceptionFormHtml')
        keys['exception_form_csv'] = outcome.get('exceptionFormCsv')
        human_paths = result_block.format_human_open_paths(
            [outcome.get('exceptionFormHtml'), outcome.get('exceptionFormCsv')])
        if human_paths:
            keys['human_open_paths'] = human_paths
        bound = outcome.get('exceptionFormBound') is not False
        if not bound:
            keys['exception_form_bound'] = 'no'
        if bound:
            summary = (u'碎面阶段闭环（只代表本段通过, 不是官方质检通过）: 保留例外 %d 条'
                       % keys['exception_keep_count'])
        else:
            # 未绑定台账时行数恒为 0, 那不是「本村没有保留例外」, 是「没读到」。
            summary = (u'碎面阶段闭环（只代表本段通过, 不是官方质检通过）: '
                       u'台账未绑定, 保留例外条数不证明为 0')
        if unmatched:
            summary += (u'；另有 %d 条台账保留行在终态库定位不到唯一要素, '
                        u'已在单子上点名, 需人工核对' % unmatched)
        next_action = (u'更新《项目状态.md》的定版空间库路由; 送检时参考 '
                       u'exception_form_html 按终态 BSM 对号手工填报, 严禁把该单'
                       u'放入送检目录; 下一步可进入 cungui tables; 未执行项见 detail_json')
        if sc17 == 'yes':
            next_action += (u'。注意: 本段留存 < 1 m² 碎面合计 > 1.0 m², 送检必报 3503 '
                            u'一级硬错且不可填例外——本段通过不等于可送检')
        detail = _write_agent_detail(outcome.get('outDir'), 'verify', 0,
                                     result_block.CODE_NONE, _verify_detail(outcome))
        run_dir_for_emit = outcome.get('outDir')
    else:
        raise ValueError('未知子命令: %r' % (subcommand,))
    if detail:
        keys['detail_json'] = detail
    keys['summary'] = summary
    keys['next_action'] = next_action
    return _emit_success_block(run_dir_for_emit, keys, emit_exit, emit_code)


def _emit_workbench(outcome):
    keys = {'subcommand': 'workbench', 'written': 'no',
            'stage': outcome.get('stage') or '—',
            'html_path': outcome['htmlPath'],
            'human_open_paths': result_block.format_human_open_paths(
                [outcome['htmlPath']]),
            'blocks': outcome['blocks'],
            'required': outcome['required'],
            'sanxian_hints': outcome['sanxianHints']}
    # SC-17 是管控段专属: 地类段不写这个键, 不拿一个恒为「no」的值冒充「本段判过」。
    if outcome.get('stage') == STAGE_BOUNDARY and \
            isinstance(outcome.get('sc17Exceeded'), bool):
        keys['sc17_exceeded'] = ('yes' if outcome['sc17Exceeded'] else 'no')
    detail = _write_agent_detail(outcome.get('outDir'), 'workbench', 0,
                                 result_block.CODE_NONE,
                                 _workbench_detail(outcome))
    if detail:
        keys['detail_json'] = detail
    keys['summary'] = (u'审批台页面已生成（%d 块, 必答 %d; 只读快照, 未写任何库）'
                       % (outcome['blocks'], outcome['required']))
    keys['next_action'] = (
        u'把 human_open_paths 指向的离线审批台交给设计人员在浏览器打开审阅; '
        u'收回复制文本后核对七项指纹落成七列 decisions.csv, 再调 cungui clean apply '
        u'--stage %s --plan-file <plan_file>'
        % (outcome.get('stage') or STAGE_LANDUSE)
        + (SC17_NOTE if outcome.get('sc17Exceeded') else ''))
    return _emit_success_block(outcome.get('outDir'), keys)


def _failure_code(exit_code, specific):
    """`CleanFailure` → 结果块的 `code`（具体码另放 `problem_code`）。"""
    if exit_code == EXIT_BUSINESS:
        return result_block.CODE_DECISION
    if exit_code in (EXIT_EXEC, EXIT_POST_WRITE):
        # 顶层兜底的未预期异常用 `unknown`; 明确的执行／写后故障用 `exec`。
        return (result_block.CODE_UNKNOWN if specific == 'UNEXPECTED'
                else result_block.CODE_EXEC)
    # workbench 的 `DISPLAY_*`／`STYLE_*`／`PAGE_*` 与 clean 的码分表维护, 这里并起来判,
    # 否则「段不受理」「样式簿缺失」会被报成 gate, 让人去查数据。
    preflight = PREFLIGHT_CODES | _WORKBENCH_PREFLIGHT
    return (result_block.CODE_PREFLIGHT if specific in preflight
            else result_block.CODE_GATE)


def _emit_failure(args, failure):
    subcommand = getattr(args, 'command', 'plan')
    code = _failure_code(failure.exit_code, failure.code)
    keys = {'subcommand': subcommand,
            'written': _written_text(failure.write_state)}
    stage = getattr(args, 'stage', None)
    if stage:
        keys['stage'] = stage
    if failure.code:
        keys['problem_code'] = failure.code
    problems = [item for item in (failure.problems or []) if isinstance(item, dict)]
    problem_codes = sorted({str(item.get('code')) for item in problems
                            if item.get('code')})
    if problem_codes:
        keys['failed_checks'] = ','.join(problem_codes)
    if code == result_block.CODE_DECISION:
        if failure.code == 'DERIVATION_MODE_REQUIRED':
            # S1 缺派生模式: 三个计数是让人拍板的最小事实（不是面积, 是条数）。
            facts = {}
            for item in problems:
                if isinstance(item.get('facts'), dict):
                    facts = item['facts']
                    break
            counts = {'inheritedDeviations': 'inherited_deviations',
                      'fullRewrites': 'full_rewrites',
                      'incrementalRewrites': 'incremental_rewrites'}
            for source, key in counts.items():
                if facts.get(source) is not None:
                    keys[key] = facts[source]
            keys['summary'] = (u'本段需要人工裁决后才能继续: 零业务写, 未生成计划')
            keys['next_action'] = (u'把 inherited_deviations／full_rewrites／'
                                   u'incremental_rewrites 报给设计人员, 在 incremental 与 '
                                   u'full 间拍板; 确认后换新 --out-dir 带 '
                                   u'--gkbj-derivation 重跑 clean plan')
        elif failure.code == 'REQUIRED_DECISIONS_INCOMPLETE':
            missing_count = 0
            remedy = u''
            for item in problems:
                if item.get('missingCount') is not None:
                    missing_count = int(item['missingCount'])
                if item.get('remedy') and not remedy:
                    remedy = u'%s' % item['remedy']
            keys['stage_complete'] = 'no'
            keys['remaining_required'] = missing_count
            keys['summary'] = (u'本轮尚有 %d 块必答块未作答，默认写前拒收，未写任何库'
                               % missing_count)
            keys['next_action'] = remedy or (
                u'补齐全部必答块后换全新 --out-dir 重跑 cungui clean apply；'
                u'若用户明确授权部分落库，加 --partial 换全新 --out-dir 重跑')
        else:
            # 退 4 还有别的来源: apply／verify 的决定绑定与兑现前提不成立、verify 遇到
            # 未完结输出。那些请求的人不带 --gkbj-derivation（只有 plan 收这个参数）,
            # 统一按缺派生模式指引会直接参数报错。各 raise 点已写好针对性 remedy。
            remedy = u''
            for item in problems:
                if item.get('remedy'):
                    remedy = u'%s' % item['remedy']
                    break
            if not remedy:
                remedy = {
                    'apply': (u'回审批台重新核对并重新导出七列 decisions.csv, 换新 '
                              u'--out-dir 重跑 clean apply'),
                    'verify': (u'按 detail_json 中的 failed_checks/problem_code '
                               u'补齐决定或回同段续审完结后重跑 clean verify'),
                    'plan': (u'按 detail_json 中的 failed_checks/problem_code '
                             u'修正材料后换新 --out-dir 重出本段 plan'),
                }.get(subcommand,
                      u'按 detail_json 中的 failed_checks/problem_code '
                      u'补齐材料后重跑本命令')
            keys['summary'] = u'本段需要人工裁决或修正材料后才能继续: 零业务写'
            keys['next_action'] = remedy
    elif code == result_block.CODE_PREFLIGHT:
        if failure.code in DEFAULT_ACK_CODES:
            expected_fp = u''
            for item in problems:
                fp_val = item.get('expectedFingerprint')
                if isinstance(fp_val, str) and fp_val.strip():
                    expected_fp = fp_val.strip()
                    break
            fp_hint = expected_fp or u'<16位plan_fingerprint>'
            if failure.code == 'DEFAULT_ACK_REQUIRED':
                keys['summary'] = u'本轮有待审块且无有效逐块决定，未提供审批台目录与计划指纹，未写任何库'
                keys['next_action'] = (
                    u'先运行 cungui clean workbench 生成审批台交设计人员看图确认'
                    u'（若遇曲边不可呈现 DISPLAY_GEOMETRY_UNSUPPORTED 则交人工核图确认），'
                    u'再换全新 --out-dir 并带 --workbench-dir <审批台目录> '
                    u'--ack-defaults %s 重跑 cungui clean apply' % fp_hint)
            elif failure.code == 'DEFAULT_ACK_MISMATCH':
                keys['summary'] = u'默认采纳确认指纹与当前方案不符，未写任何库'
                keys['next_action'] = (
                    u'核对本轮计划指纹后换全新 --out-dir，带 --workbench-dir <审批台目录> '
                    u'--ack-defaults %s 重跑 cungui clean apply' % fp_hint)
            else:
                keys['summary'] = u'审批台目录不存在或与当前方案不匹配，未写任何库'
                keys['next_action'] = (
                    u'对本轮方案在新目录重跑 cungui clean workbench 生成审批台'
                    u'（本轮计划指纹 %s），再换全新 --out-dir 带 --workbench-dir <新审批台目录> '
                    u'--ack-defaults %s 重跑 cungui clean apply' % (fp_hint, fp_hint))
        else:
            keys['summary'] = u'开工前提不满足: 未启动 worker、未写任何库'
            keys['next_action'] = (u'修正路径／新建空目录／核对承接来源后重试; 库未写, '
                                   u'输入未动')
    elif code in (result_block.CODE_EXEC, result_block.CODE_UNKNOWN):
        # `UNEXPECTED` 的 code 是 unknown, 但它同样是执行期故障: 退 3 走「报告并停下、
        # 排查且经确认后再重跑」, 退 5 走「停止原写入调用并严禁重试、保留现场交人核实」。
        # 放进本分支, 免得它掉进下面给数据／自检不通过准备的通用文案。
        if failure.exit_code == EXIT_EXEC:
            keys['summary'] = u'执行未完成（只读或零写故障），原库未改动'
            keys['next_action'] = (u'报告故障并停下，排查环境问题且经确认后再重跑; '
                                   u'库未写, 输入未动')
        else:
            if subcommand == 'apply' and 'stage_complete' not in keys:
                # 已写／可能已写: 本段一定没完结, 不能让人误以为只差收尾。
                keys['stage_complete'] = 'no'
            keys['summary'] = u'写入过程或写后核验未认证，现场已保留'
            keys['next_action'] = (u'停止原写入调用并严禁重试，保留现场路径交人工核实，'
                                   u'须从上一份未改动认可输入重新开始')
    else:
        keys['summary'] = u'数据／绑定／自检不通过: 零写或本次写入未认证'
        keys['next_action'] = (u'不改规则凑绿: 查看 failed_checks 与 detail_json 指向的'
                               u'脱敏诊断, 回上游工作库或重出方案后重试')
    paths = dict(failure.paths or {})
    out_dir = paths.get('outDir')
    if paths.get('scratch') and 'retained_dir' not in keys:
        keys['retained_dir'] = paths['scratch']
    detail_doc = {
        'failure': {'exit_code': failure.exit_code, 'code': failure.code,
                    'write_state': failure.write_state,
                    'problem_codes': problem_codes},
        'paths': {key: value for key, value in (failure.paths or {}).items()
                  if isinstance(value, str)},
        'problems': [{'code': item.get('code')} for item in problems
                     if item.get('code')],
    }
    detail = _write_agent_detail(out_dir, subcommand, failure.exit_code,
                                 failure.code, detail_doc)
    if detail:
        keys['detail_json'] = detail
    result_block.emit('clean', failure.exit_code, code,
                      run_dir=(out_dir if out_dir and Path(out_dir).is_dir()
                               else None),
                      **keys)
    return failure.exit_code


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, 'command', None):
        parser.error('缺少子命令: plan|workbench|apply|verify')
    try:
        if args.command == 'workbench':
            return _emit_workbench(run_workbench(
                args.input_db, args.out_dir, plan_file=args.plan_file,
                arcgis_python=args.arcgis_python, timeout=args.timeout))
        if args.command == 'plan':
            outcome = run_plan(args.input_db, args.out_dir, stage=args.stage,
                               stamp=args.stamp, source_run=args.source_run,
                               village_code=args.village_code,
                               arcgis_python=args.arcgis_python,
                               timeout=args.timeout,
                               gkbj_derivation=getattr(
                                   args, 'gkbj_derivation', None),
                               continue_from=getattr(
                                   args, 'continue_from', None))
            return _emit_success('plan', outcome)
        if args.command == 'verify':
            outcome = run_boundary_verify(
                args.input_db, args.out_dir, output_db=args.output_db,
                plan_file=args.plan_file, decisions=args.decisions,
                stamp=args.stamp, source_run=args.source_run,
                from_apply=getattr(args, 'from_apply', None),
                arcgis_python=args.arcgis_python, timeout=args.timeout)
            return _emit_success('verify', outcome)
        outcome = run_apply(args.input_db, args.out_dir, stage=args.stage,
                            plan_file=args.plan_file, decisions=args.decisions,
                            stamp=args.stamp, source_run=args.source_run,
                            arcgis_python=args.arcgis_python,
                            timeout=args.timeout,
                            workbench_dir=args.workbench_dir,
                            ack_defaults=args.ack_defaults,
                            partial=getattr(args, 'partial', False))
        return _emit_success('apply', outcome)
    except CleanFailure as exc:
        print('clean %s BLOCKED [退出码 %d, 写库 %s, code %s]'
              % (args.command, exc.exit_code, exc.write_state,
                 exc.code or 'UNKNOWN'), file=sys.stderr)
        # 现场路径已经进了结果块（retained_dir）; 这里不再重复打一遍, 否则失败出口的
        # 总行数会越过 20 行上限。
        return _emit_failure(args, exc)
    except host_env.Blocked:
        print('clean %s BLOCKED: 路径不合法 [PATH_UNSUPPORTED]' % args.command,
              file=sys.stderr)
        failure = CleanFailure('路径不合法', EXIT_TECHNICAL,
                               WRITE_FALSE, code='PATH_UNSUPPORTED')
        return _emit_failure(args, failure)
    except sliver_plan.PlanError as exc:
        print('clean %s BLOCKED: plan 不可用 [PLAN_UNUSABLE]' % args.command,
              file=sys.stderr)
        failure = CleanFailure('plan 不可用', _plan_error_exit(exc),
                               WRITE_FALSE, code='PLAN_UNUSABLE')
        return _emit_failure(args, failure)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print('clean %s BLOCKED (%s): 私有目录可能有明细'
              % (args.command, type(exc).__name__), file=sys.stderr)
        # verify／workbench／plan 都没有写库阶段: 内部崩了也只可能是零写的实现缺陷,
        # 记 `written: unknown` 会误导成「可能已经写进库」。apply 有写阶段, 崩了就是
        # 写状态未认证。两者退出码不同: 零写退 3, 写后未认证退 5。
        no_write_phase = args.command in ('verify', 'workbench', 'plan')
        exit_code = EXIT_EXEC if no_write_phase else EXIT_POST_WRITE
        failure = CleanFailure('未预期异常（%s）' % type(exc).__name__, exit_code,
                               (WRITE_FALSE if no_write_phase
                                else WRITE_UNKNOWN), code='UNEXPECTED')
        return _emit_failure(args, failure)


if __name__ == '__main__':
    sys.exit(main())
