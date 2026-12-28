#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""clean_shared: 碎面处理两段共用的薄编排原语。

为什么单独成模块: 独立 clean（`clean`）、填报单（`clean_exception_form`）、
审批台导出（`workbench_display` / `review_workbench`）及其他上层调用方
都要读同一份 plan、同一套绑定、同一份台账。将其下沉到无环公共层，避免上层模块
循环导入。这里只放**薄编排原语**:

* 计划自证与输入／实现／批准来源绑定；
* 公开 clean worker（`arcpy_clean_worker.py` / `CLEAN_RUNTIME_SCRIPTS`）与可注入 worker 启动（含「拷进暂存目录的那份与仓库那份同字节」核验）；
* 台账读写与例外取用行派生；
* 写状态三态、稳定阻断码、实现绑定清单。

它**不导入上层**（`clean` 及各审批台/填报单调用方），不在 import 时读库、
读规则或启动子进程；依赖只有标准库 `csv`／`hashlib`／`json`／`shutil`／
`subprocess`／`pathlib.Path` 与同层的 `host_env`／`sliver_plan`／`sliver_rules`。
可变运行时全局（`ROOT`、`CLEAN_RUNTIME_SCRIPTS`、`IMPLEMENTATION_BINDINGS` 等）
归本模块；外部扩展调用方如使用自定义 worker，须自行维护独立运行清单。
"""

import csv
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import host_env
import sliver_plan
import sliver_rules

ROOT = Path(__file__).resolve().parent.parent
WORKER = Path(__file__).with_name('arcpy_clean_worker.py')
# 公开 clean 执行目标与运行依赖的唯一真值: 计划实现绑定与实际暂存共用此元组,
# 覆盖延迟导入（r07_classify）与共享空间操作（arcpy_spatial_ops）。
CLEAN_RUNTIME_SCRIPTS = (
    WORKER.name,
    'arcpy_spatial_ops.py',
    'sliver_rules.py',
    'sliver_plan.py',
    'r07_classify.py',
    'review_geometry.py',
    'review_decisions.py',
)
# R07 是 `r07_classify` 唯一读的规则表（重建 GKBJ 时求类别）。worker 在暂存目录里
# 跑, 所以要传绝对路径, 不依赖"模块旁边就是规则"的默认位置。
R07_RULES = ROOT / 'workflow_rules' / 'R07_管控分类规则.csv'
# R08_R09 权威资产（`scripts/r08_r09_rules.py` 加载的同一份 JSON）: W4 的 BSM 图层码
# 与 YSDM 常量取自这里, 不在代码里另存一份规则。
R08_R09_ASSET = ROOT / 'workflow_rules' / 'R08_R09_成果生成规则.json'

# plan 要绑定的**实际实现**（相对仓库根）。清单按 clean 路径的真实消费复核,
# 不遍历全仓: 未在 clean 路径读取的 R12 CSV、文档、测试、整个 Git 提交、外部
# ArcGIS 二进制都不进这份清单——把它们算进来, 改一份无关文档就会让所有旧 plan
# 失效, 那种「绑定」只会被人绕过。新增被 clean 路径消费的实现时同步加进来。
IMPLEMENTATION_BINDINGS = (
    ('编排／宿主', 'scripts/clean_shared.py'),
    ('编排／宿主', 'scripts/host_env.py'),
) + tuple(
    ('worker／判据／依赖', 'scripts/' + name)
    for name in CLEAN_RUNTIME_SCRIPTS
) + (
    ('规则资产', 'workflow_rules/R07_管控分类规则.csv'),
    ('规则资产', 'workflow_rules/R08_R09_成果生成规则.json'),
)

# 碎面留痕: 台账与例外登记表落在 `修正_<stamp>\`（修正链在 S2 完成后派生例外表）,
# 摘要与决定文件的**写者**是 `cungui clean`（`clean.py` 自己持有同名常量）。
LEDGER_NAME = '碎面处理台账.csv'
# 成功发布的另一半: 结果视图。与 `clean.RESULT_NAME`／`clean.RESULT_CONTRACT` 同一份
# 协议; `clean` 直接引用这两个常量, 只有一份真值。
CLEAN_RUN_RESULT_NAME = 'result.json'
CLEAN_RUN_RESULT_CONTRACT = 'clean-result'
# 台账列**只此一份**: 定义在 `sliver_rules`（判据与台账行一起演进, py2 worker 与
# py3 驱动共用同一份）。这里不再抄第二份——抄一份就迟早会漏改一处, 而 verify 是
# 按列名对账的。只保留同名引用, 调用方与测试的用法不变。
LEDGER_COLUMNS = sliver_rules.LEDGER_COLUMNS

# 双区协议: 写者与三读取者共用同一套私有定址原语, 禁止各自拼
# `_private` 造成漂移。
PRIVATE_DIR_NAME = '_private'
AGENT_DIR_NAME = '_agent'
RUN_RECORD_NAME = '来源.json'


class Blocked(Exception):
    """前提不满足或规则资产与输入对不上: 停下报告, 不猜。

    `code` 只给**需要分类**的调用方用（例如 clean 要把「plan 的输入与本次实际输入
    不是同一份」单独报成 `PLAN_INPUT_MISMATCH`, 而不是笼统的「绑定已变」）; 缺省
    `None` 时行为与以前完全相同——一句话 + 退 2。
    """

    def __init__(self, message, code=None):
        Exception.__init__(self, message)
        self.code = code


# ---- 双区私有定址（写者与三读取者唯一入口）-------------------------------

def clean_private_dir(run_dir):
    """独立 clean 运行目录的唯一私有证据落点 `<run_dir>/_private`。"""
    return Path(run_dir) / PRIVATE_DIR_NAME


def run_root_of_record(record_path):
    """由 `来源.json` 路径反推运行根目录: 兼容 `<run_dir>/_private/来源.json` 与旧
    `<run_dir>/来源.json`。"""
    parent = Path(record_path).parent
    return parent.parent if parent.name == PRIVATE_DIR_NAME else parent


def resolve_run_private_dir(run_dir):
    """解析一份 clean 运行目录的私有证据目录, 返回 `(evidence_dir, layout)`。

    规则:
    1. `_private/来源.json` 与 `<run_dir>/来源.json` 同时存在 → 抛
       `Blocked(code='AMBIGUOUS_RUN_LAYOUT')`;
    2. 存在 `_private/来源.json` → 仅认 `(<run_dir>/_private, 'private')`, 绝不回退根;
    3. 仅存在 `<run_dir>/来源.json` → 认旧布局 `(<run_dir>, 'legacy')`;
    4. 两处均无 `来源.json` → `(<run_dir>, 'none')`; `_private/` 不参与（显式
       `--source-run` 指向只有台账的旧目录时继续读根目录台账）。
    """
    base = Path(run_dir)
    priv = base / PRIVATE_DIR_NAME
    has_priv = (priv / RUN_RECORD_NAME).is_file()
    has_root = (base / RUN_RECORD_NAME).is_file()
    if has_priv and has_root:
        raise Blocked(
            '运行目录 %s 同时存在 _private/%s 与根目录 %s（双记录冲突）: '
            '资料可能被混放或篡改, 停下报告' % (base.name, RUN_RECORD_NAME,
                                            RUN_RECORD_NAME),
            code='AMBIGUOUS_RUN_LAYOUT')
    if has_priv:
        return priv, 'private'
    if has_root:
        return base, 'legacy'
    return base, 'none'


# ---- 写阶段三态 ------------------------------------------------------------
# 「业务写库」与「文件字节变了」是两件事: 前者是脚本调了写库接口, 后者是磁盘事实。
# 三态里 unknown 是**必须存在的**——没有可靠写标记时, 字节变化／不变都不能反推。
# 措辞归 `clean.py`（唯一写库者）; 这里只留三个值, 供 `clean.py` 与修正链共用一套词。
WRITE_FALSE = 'false'
WRITE_TRUE = 'true'
WRITE_UNKNOWN = 'unknown'

# worker 交回的**业务重问**码: 这些要人重答（退 4）, 不是实现缺陷。
# 白名单而不是黑名单: 新出现的未知码按技术阻断处理, 宁可停下也不说「补答即可」。
REASK_CODES = ('REQUIRED_DECISION_MISSING', 'HUMAN_DECISION_MISS',
               'DECISION_UNMATCHED', 'TARGET_GONE', 'TARGET_STALE')

WORKER_FAILED = 'FAILED'

STAGE_LANDUSE = 'landuse'
STAGE_BOUNDARY = 'boundary'

EXIT_TECHNICAL = 2
PLAN_CONTRACT = 'clean-plan/1'
DERIVATION_FIELD = 'gkbjDerivation'
DERIVATION_MODES = sliver_rules.DERIVATION_MODES
DERIVATION_PARAMETER = '--gkbj-derivation'


class CleanFailure(Exception):
    """本段的一次失败: 自带退出码、**写状态**与可交人的证据路径。

    为什么带写状态: 「写前技术失败」与「已经写进去才发现不对」对人的下一步完全相反
    ——前者换新目录重跑, 后者必须停在现场、不许提示补答。压成一个数字就分不出来。

    `paths` 只放**路径**（仓库外运行目录、scratch、候选）; 几何与属性值不进这里。
    `keep_scratch`: 证据收尾本身失败时置真——那现场还没被记录过, 不许自动清。
    """

    def __init__(self, message, exit_code, write_state=WRITE_FALSE, code=None,
                 problems=None, paths=None, keep_scratch=False):
        Exception.__init__(self, message)
        self.exit_code = exit_code
        self.write_state = write_state
        self.code = code
        self.problems = [dict(item) for item in (problems or [])
                         if isinstance(item, dict)]
        self.paths = dict(paths or {})
        self.keep_scratch = bool(keep_scratch)

    @property
    def codes(self):
        """本次失败的全部稳定码（`code` ＋ worker 交回的问题码）。"""
        found = set(item.get('code') for item in self.problems if item.get('code'))
        if self.code:
            found.add(self.code)
        return sorted(found)


# ---------------------------------------------------------------------------
# 只读加固: 文件哈希
# ---------------------------------------------------------------------------

def sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# worker 调用
# ---------------------------------------------------------------------------

def load_layer_codes(path=None):
    """从 R08_R09 权威资产读出 BSM 图层码与 YSDM 常量（按层）。

    规则只从 `workflow_rules/R08_R09_成果生成规则.json`（`scripts/r08_r09_rules.py`
    加载的同一份资产）取, 不在代码里另存一份; 缺 GKBJ/GHDLTB 条目即停下报告。
    """
    asset = json.loads(Path(path or R08_R09_ASSET).read_text(encoding='utf-8'))
    layer_codes = {entry['layer']: entry['code']
                   for entry in asset['codeTables']['layerCodes']['entries']}
    ysdm = {entry['layer']: entry['value']
            for entry in asset['identifierRules']['YSDM']['values']}
    for layer in ('GHDLTB', 'GKBJ'):
        if layer not in layer_codes or layer not in ysdm:
            raise Blocked('R08_R09 资产缺 %s 的图层码或 YSDM' % layer)
    return {'layerCodes': layer_codes, 'ysdm': ysdm}


def _failed_worker(code, detail):
    """worker 层面技术失败时的**替代结果**: 带齐调用方要读的键。

    它不是「worker 说没写过」——那是 `written`／`writeStarted` 的语义。这里一个可靠
    的写标记都没有, 所以 `resultMissing` 置真, 由 `write_state_of` 判成 unknown
    （没有写标记时, 目标字节变与不变都不能单独证明业务写入阶段）。
    """
    return {
        'workerStatus': WORKER_FAILED, 'problems': [{'code': code,
                                                     'detail': detail}],
        'mode': 'clean', 'resultMissing': True,
        'written': False, 'writeStarted': False,
        'ledger': [], 'stats': {}, 'selfcheck': {}, 'review': [],
        'consumption': [], 'reask': [], 'deferredWrite': False,
        'beforeAreas': {}, 'afterAreas': {}, 'beforeLandAreas': {},
        'afterLandAreas': {}, 'derived': {}, 'derivedGross': None,
        'ghdltb': {}, 'gkbj': {},
    }


def run_worker(args, job, work_dir, tolerate=False, phase=None,
               worker=None, deps=None):
    """起 py2 worker。

    `tolerate=False`（其它阶段）: 技术失败照旧抛 `Blocked`（退 2）。
    `tolerate=True`（clean 段）: 无结果／超时／坏 JSON 不在这里抛——clean 要按模式与
    写阶段分类退码, 还要把本轮的摘要换掉。抛在这里就只剩一句
    「没有结果」, 分不出「写前崩」与「写后崩」。

    每次尝试独占一个 `attempt-*` 目录: worker/依赖拷贝、job、结果与 scratch 都在
    里面; apply 的候选也从已绑定 working 重新拷一份。重试不共享任何可变结果, 成功
    的候选在返回前接回调用方的原候选位置。只有 `read_or_staging` 阶段的
    `0xC0000409` 会重跑一次。
    """
    work_dir = Path(work_dir)
    worker_path = Path(worker) if worker is not None else WORKER
    styles = tuple(deps) if deps is not None else CLEAN_RUNTIME_SCRIPTS
    original_write_db = job.get('writeDb')
    original_result_path = Path(job['result']) if job.get('result') else None
    if original_result_path is not None and original_result_path.is_file():
        original_result_path.unlink()
    effective_phase = phase if phase is not None else 'read_or_staging'
    attempts = []

    def make_argv(attempt):
        for name in styles:
            shutil.copyfile(str(worker_path.with_name(name)), str(attempt / name))
        # plan 绑定的是**仓库里**的实现哈希, 而 worker 实际跑的是拷贝。这里逐份核
        # 「拷进去的那份」与仓库那份同字节——只存一列哈希、运行时悄悄用另一份实现,
        # 正是绑定要防的事。
        for relative in styles:
            if sha256_file(attempt / relative) != sha256_file(worker_path.with_name(relative)):
                label = 'worker' if relative == worker_path.name else relative
                raise Blocked('拷给 %s 的 %s 与仓库里的不是同一份字节: 运行的不是被绑定'
                              '的那份实现, 停下报告' % (label, relative))
        payload = dict(job)
        payload['result'] = host_env.host_path(attempt / 'worker_result.json')
        if payload.get('scratch'):
            payload['scratch'] = host_env.host_path(attempt / 'scratch.gdb')
        if original_write_db:
            candidate = attempt / 'candidate.mdb'
            shutil.copyfile(str(original_write_db), str(candidate))
            payload['writeDb'] = host_env.host_path(candidate)
        job_path = attempt / 'job.json'
        job_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                            encoding='utf-8')
        attempts.append((Path(payload['result']), payload.get('writeDb')))
        return [host_env.host_path(args.arcgis_python),
                host_env.host_path(attempt / worker_path.name),
                host_env.host_path(job_path)]

    # 受限宿主会把 PATH 塌缩掉 ArcGIS 的 `bin`, 个人 GDB 工作空间工厂随之找不到
    # 自己的 DLL（建库 999999、`--stage clean` 报「找不到 GHDLTB」）。补缺项是
    # 宿主通路的事, 由 `host_env.arcpy_env` 唯一持有; 正常桌面上补的是空集。
    try:
        proc, env_facts = host_env.run_arcpy(
            make_argv, phase=effective_phase, timeout=args.timeout,
            ascii_temp=True, attempt_parent=work_dir,
            retry=(effective_phase == 'read_or_staging'))
    except subprocess.TimeoutExpired as exc:
        if not tolerate:
            raise
        log = getattr(exc, 'output', None) or b''
        (work_dir / 'worker.log').write_bytes(log)
        return _failed_worker('WORKER_TIMEOUT',
                              'arcpy worker 超时（>%d s）, 没有结果 JSON: 无法判断是否'
                              '已进入业务写库' % args.timeout)
    (work_dir / 'worker.log').write_bytes(proc.stdout or b'')
    result_path = attempts[-1][0]
    if not result_path.is_file():
        if not tolerate:
            raise Blocked('arcpy worker 没有产出结果 JSON（退出码 %d）'
                          % proc.returncode)
        return _failed_worker(
            'WORKER_NO_RESULT',
            'arcpy worker 没有产出结果 JSON（退出码 %d）: 无法判断是否已进入业务写库'
            % proc.returncode)
    try:
        worker = json.loads(result_path.read_text(encoding='utf-8'))
    except (ValueError, OSError) as exc:
        if not tolerate:
            raise
        return _failed_worker('WORKER_BAD_JSON',
                              'worker 结果 JSON 不可解析（%s）: 无法判断是否已进入'
                              '业务写库' % type(exc).__name__)
    if original_result_path is not None and result_path != original_result_path:
        shutil.copyfile(str(result_path), str(original_result_path))
    candidate = attempts[-1][1]
    if original_write_db and candidate and Path(candidate) != Path(original_write_db):
        shutil.copyfile(str(candidate), str(original_write_db))
    # 事实, 不进判定: 这次到底补了哪些目录、COMMONPROGRAMFILES 是补的还是宿主给的。
    worker['arcpyEnv'] = env_facts
    return worker


# ---------------------------------------------------------------------------
# 台账
# ---------------------------------------------------------------------------

def write_ledger(path, rows):
    """`碎面处理台账.csv`: 全量, 一块一行（被并掉的也在内）, 覆盖重写。"""
    with open(path, 'w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(LEDGER_COLUMNS)
        for row in rows:
            writer.writerow([row.get(name) if row.get(name) is not None else ''
                             for name in LEDGER_COLUMNS])


def read_ledger(path):
    with open(str(path), encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def exception_rows_from_ledger(ledger):
    """台账 → 例外登记表行。

    判据与列布局在 `sliver_rules.exception_registry`: py2 的 verify 内联派生
    与这里共用同一份, 别处不再写第二遍。这里只负责「py3 的 dict 怎么取单元格」。
    """
    def text_of(row, name):
        value = row.get(name)
        if value is None:
            return ''
        return value if isinstance(value, str) else str(value)

    def area_of(row):
        try:
            return float(row.get('面积_m2'))
        except (TypeError, ValueError):
            return 0.0

    return sliver_rules.exception_registry(ledger, text_of, area_of)


def exception_rows_from_selection(ledger_rows, dossier, ledger_path):
    """例外登记表: 只按执行核对里**绑定完整台账哈希**的例外取用行派生。

    例外不是「台账里看起来像保留的行」, 而是
    「S2 那次运行明确取用过的那几行」——取用行号绑定了当时的完整台账哈希。所以:

    * 台账字节必须还是记录里那一份, 否则退 2（改台账不能凭空授资格）;
    * 每条取用行的行号在本文件内必须还指向**同一块**（块号／层一致）, 否则退 2
      （行引用被换过）;
    * 派生本身仍调 `sliver_rules.exception_registry`（判据只有一份）, 不在这里
      另写一套「哪些行算保留／偏离」。

    已取消的保留与待审行不进取用行清单, 历史行仍留在台账里（`rows` 是全量）。
    这个选择函数供链 verify 与填报单两处消费; 只有链侧写登记表（`write_exception_registry`）。
    """
    facts = dossier.get('ledger') or {}
    recorded_sha = facts.get('sha256')
    if not recorded_sha:
        raise Blocked('执行核对里没有台账哈希: 例外取用行没有绑定对象, 不能派生登记表;'
                      ' 停下报告')
    actual = sha256_file(ledger_path)
    if actual != recorded_sha:
        raise Blocked('台账的字节与执行核对记的不一致: 例外取用行是相对那一份台账的'
                      '行号, 台账被改过就不能再据它派生登记表; 停下报告')
    selected = [item for item in (facts.get('usedForExceptions') or [])
                if isinstance(item, dict)]
    rows = list(ledger_rows)
    picked = []
    used_lines = set()
    for item in selected:
        try:
            line = int(item.get('line'))
        except (TypeError, ValueError):
            raise Blocked('执行核对里的例外取用行没有合法行号: 资料不可信, 停下报告')
        index = line - 2                      # 第 1 行是表头
        if index < 0 or index >= len(rows):
            raise Blocked('执行核对取用的第 %d 行不在台账里（台账 %d 行数据行）: 行引用'
                          '与文件对不上, 停下报告' % (line, len(rows)))
        row = rows[index]
        if (sliver_plan.to_text(row.get('块号')) or '') != \
                (sliver_plan.to_text(item.get('块号')) or '') or \
                (sliver_plan.to_text(row.get('层')) or '') != \
                (sliver_plan.to_text(item.get('层')) or ''):
            raise Blocked('台账第 %d 行已经不是执行核对取用的那一块（记录 %r／%r）: '
                          '行引用被换过, 停下报告'
                          % (line, item.get('块号'), item.get('层')))
        derived = exception_rows_from_ledger([row])
        if not derived:
            raise Blocked('执行核对把台账第 %d 行当作例外取用行, 但它不是保留也'
                          '不含人工偏离: 两处事实矛盾, 停下报告' % line)
        if (derived[0].get('kind') or '') != (item.get('类别') or ''):
            raise Blocked('台账第 %d 行的例外类别与执行核对记的不一致（行 %r／记录 %r）:'
                          ' 停下报告' % (line, derived[0].get('kind'),
                                        item.get('类别')))
        if line not in used_lines:
            used_lines.add(line)
            # 行号必须跟着行一起交出去: 同一 `(层, 主键)` 在台账里有多行是常态
            # （S2 同源面切出的多片沿用源面 BSM、同段续审的历史行排在前面），下游
            # 按 `(层, 主键)` 反查首行会取到错行, 把 块号／自身类别／取用 全标错。
            item_row = dict(derived[0])
            item_row['line'] = line
            picked.append(item_row)
    # 保留台账顺序（按行号升序）: 结果与「逐行派生」一致且可复现。
    picked.sort(key=lambda entry: entry['line'])
    return {'rows': picked,
            'usedLines': sorted(used_lines), 'ledgerRows': len(rows),
            'ledgerSha256': actual}


# ---------------------------------------------------------------------------
# plan 装载与绑定
# ---------------------------------------------------------------------------

def load_plan_document(path):
    """读 plan 并**自证**: 文件名必须等于内容哈希, schema 必须对得上。

    文件名里带的是文件自身的完整 SHA256, 所以「内容被改过」会立刻表现为文件名与哈希
    不符——这是最便宜也最难绕过的一道绑定。之后才看 schema 与内部引用。
    """
    try:
        target = host_env.as_host_path(path)
    except host_env.Blocked as exc:
        # 路径形态不合法同样是「这份 plan 读不了」: 归一到本模块的 `Blocked`（一句话
        # + 退 2），不让它从装配器穿出去变成退 1 + traceback。
        raise Blocked('--plan-file 路径不合法: %s' % exc)
    if not target.is_file():
        raise Blocked('--plan-file 不存在: %s' % target.name)
    data = target.read_bytes()
    sha = sliver_plan.sha256_bytes(data)
    if target.name != sliver_plan.plan_file_name(sha):
        raise Blocked(
            'plan 文件名与内容哈希不符（文件名 %s, 实际 %s）: 内容被改过或不是本工具'
            '写的计划, 停下报告' % (target.name, sliver_plan.plan_file_name(sha)))
    try:
        document = json.loads(data.decode('utf-8'))
    except ValueError as exc:
        raise Blocked('plan 不是合法 JSON: %s' % exc)
    try:
        sliver_plan.validate_plan(document)
    except sliver_plan.PlanError as exc:
        raise Blocked('plan 不可用: %s' % exc)
    return document, sha, target


def implementation_bindings():
    """本次实际在用的实现 → `{kind, path, sha256}`。

    `path` 记**相对仓库根**的稳定路径, 不记绝对路径: 换机器／换目录后同一份实现
    还能对上。绝对路径留给 `inputs`／`references`——那是这次运行的数据。
    """
    items = []
    for role, relative in IMPLEMENTATION_BINDINGS:
        path = ROOT / relative
        if not path.is_file():
            raise Blocked('实现绑定清单里的文件不存在: %s（%s）: 仓库不完整, 停下报告'
                          % (relative, role))
        items.append({'kind': role, 'path': relative,
                      'sha256': sha256_file(path)})
    return items


def bind_implementation(document):
    """核 plan 绑定的实现就是**当前在跑的这份**。

    只确认「plan 里那一列哈希还在」不够: plan 可能指向旧副本, 而实际跑的是新代码。
    这里按仓库根逐份重算字节, 与 plan 记的对不上就退 2——注释变化也算, 因为它同样
    改变「这一版判据是什么」。

    缺 `implementation` 段由 `sliver_plan.validate_plan` 先拒: 本函数的两个生产调用点
    都在 `load_plan_document` 之后, 不重复这一关。
    """
    items = document.get('implementation') or []
    for item in items:
        relative = item.get('path') or ''
        target = ROOT / relative
        kind = item.get('kind') or relative
        if not target.is_file():
            raise Blocked('plan 绑定的实现文件不存在: %s（%s）'
                          % (relative, kind))
        actual = sha256_file(target)
        if actual != item.get('sha256'):
            raise Blocked('plan 绑定的「%s」实现已变（%s）: 判据或编排在计划生成'
                          '之后被改过, 请重新 --plan 出计划, 不拿旧答复套新实现'
                          % (kind, relative))
    return items


def _recorded_input_paths(document):
    """plan 记的**输入项**路径（`inputs` 那一段, 不是 references／母版）。"""
    paths = []
    for item in document.get('inputs') or []:
        try:
            paths.append(host_env.as_host_path(item.get('path')))
        except host_env.Blocked:
            continue
    return paths


def _is_recorded_input(target, paths):
    for path in paths:
        try:
            if host_env.same_path(target, path):
                return True
        except host_env.Blocked:
            continue
    return False


def bind_plan_files(document, actual_input=None):
    """逐条核 plan 绑定的文件哈希: 变了就退 2, 请重新 plan。

    不把旧答复静默套到新输入: 母版／问题库／clean 前候选或两份固定参照任何一个变
    了, 这份 plan 说的就不再是眼前这堆文件。实现绑定也走这里: apply 与
    第二段都要同时核「输入没变」和「判据没变」。批准来源（父 plan／父决定文件）
    同样在这里核——那是「沿用下来的答复」的出处。

    `actual_input` 是**本次实际输入**的内容身份（`{'path', 'sha256'}`）。给了它,
    plan 的输入项就按「记录里的哈希 == 本次实际输入的哈希」核, **不要求旧路径还在**
    ——库搬走后字节没变仍是同一份; 反过来, 路径不变而字节变了也
    一样被拒。不要求路径相等, 是因为路径不是身份: 只比路径会漏掉「审 A、给 B」。
    不给就退回按记录路径逐份核（旧调用与 verify 保持原样）。

    **修正链 verify 不走这里**: 那时 clean 前候选已经被 apply 正常改写了, 再按输入
    哈希核一次必然红。verify 只调 `bind_implementation` 与 `bind_approval_sources`,
    目标／参照的核对由执行核对资料按写后事实做。
    """
    checked = []
    actual_sha = (actual_input or {}).get('sha256')
    input_paths = _recorded_input_paths(document) if actual_sha else []
    for section in ('inputs', 'references'):
        for item in document.get(section) or []:
            target = host_env.as_host_path(item.get('path'))
            if actual_sha and _is_recorded_input(target, input_paths):
                if item.get('sha256') != actual_sha:
                    raise Blocked(
                        u'plan 记的输入与本次实际输入不是同一份（plan %s／本次 %s）'
                        u': 这份 plan 不是对眼前这份库做的, 请重新 --plan'
                        % ((item.get('sha256') or u'—')[:12], actual_sha[:12]),
                        code='PLAN_INPUT_MISMATCH')
                checked.append({'kind': item.get('kind') or section,
                                'path': str(target), 'sha256': actual_sha,
                                'checkedAgainst': 'actualInput'})
                continue
            if not target.is_file():
                raise Blocked('plan 引用的文件不存在: %s（%s）'
                              % (target.name, item.get('kind') or section))
            actual = sha256_file(target)
            if actual != item.get('sha256'):
                raise Blocked(
                    'plan 绑定的「%s」内容已变（%s）: 请重新 --plan 生成计划, '
                    '不把旧答复套到新输入'
                    % (item.get('kind') or section, target.name))
            checked.append({'kind': item.get('kind') or section,
                            'path': str(target), 'sha256': actual})
    checked.extend(bind_implementation(document))
    return checked


def build_manual_keeps(plan_document, decisions):
    """有效集合里的「保留」→ worker 判资格要的形状。

    几何取 plan 的 `blocks[].geometry` payload: 它是**阶段入口**的原始块区域, 独立
    verify 在另一个进程里靠它核「原区域完整落在同类别唯一部件里」。没有 payload 的
    旧 plan 不能靠台账文字顶替——退 2 并请重出 plan。
    """
    blocks = sliver_plan.plan_blocks_by_id(plan_document)
    keeps = []
    for label in sorted(decisions,
                        key=lambda item: (sliver_plan.label_index(
                            item, sliver_plan.BLOCK_PREFIX), item)):
        item = decisions[label]
        if (item.get('决定') or u'') != sliver_plan.DECISION_KEEP:
            continue
        block = blocks.get(label)
        if block is None:
            raise Blocked('有效集合里的块 %s 不在所绑 plan 里: 绑定不符, 停下报告'
                          % label)
        if not block.get('geometry'):
            raise Blocked(
                'plan 块 %s 没有几何 payload: 人工保留要靠「原区域完整落在同类别唯一'
                '部件里」核对, 不能用台账文字代替; 这份 plan 是旧版写的, 请重出 plan'
                '后再 verify' % label)
        keeps.append({'块号': label, '层': block.get('layer'),
                      '类别': ((block.get('coarse') or {}).get('own')
                               or block.get('own') or u''),
                      'geometry': block.get('geometry')})
    return keeps


def published_result_problem(result_path, record):
    """成功记录旁边的 `result.json` 是不是同一次运行的（`None` 表示没问题）。

    成功发布是**两件材料一起落成**（先结果、最后原子改名发布权威记录）; 只有记录、
    没有结果（或结果属别次运行）的目录不是完成态, 也不能被再次消费。只核能一眼看出
    不同次运行的三项: 合同、模式／段／退出码（记录给了 stamp 时也核）。
    """
    result_path = Path(result_path)
    if not result_path.is_file():
        return 'RESULT_MISSING'
    try:
        document = json.loads(result_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 'RESULT_UNREADABLE'
    if not isinstance(document, dict) or \
            document.get('contractId') != CLEAN_RUN_RESULT_CONTRACT:
        return 'RESULT_UNREADABLE'
    for key in ('mode', 'stage', 'exitCode', 'stamp'):
        if key in record and document.get(key) != record.get(key):
            return 'RESULT_MISMATCH'
    return None


def record_derivation(record):
    """运行记录里的派生模式（`来源.json` 的 `gkbjDerivation.mode`）; 认不出返回 None。

    容忍两种写出形态: 本计划之后写的是 `{'mode','source','facts'}`, 更早或别处可能
    只写一个字符串。认不出**不猜**: 调用方按"整体重算"或"退 2"各自处置。
    """
    value = record.get('gkbjDerivation')
    if isinstance(value, dict):
        value = value.get('mode')
    text = (u'%s' % value).strip() if value is not None else u''
    return text if text in sliver_rules.DERIVATION_MODES else None


# ---------------------------------------------------------------------------
# 两段 plan 装载（S1／S2 各一份, 不合成带开关的版本）
# ---------------------------------------------------------------------------

def _plan_binding_failure(exc):
    """绑定类阻断 → `CleanFailure`（输入身份那一项单独给码, 免得混进「绑定已变」）。"""
    code = getattr(exc, 'code', None) or 'PLAN_BINDING_CHANGED'
    detail = (u'plan 的输入与本次实际输入不是同一份: %s' % exc
              if code == 'PLAN_INPUT_MISMATCH' else u'plan 绑定已变: %s' % exc)
    return CleanFailure(detail, EXIT_TECHNICAL, WRITE_FALSE, code=code)


def _load_s1_plan(plan_path, actual_input=None):
    """读并自证 S1 plan（文件名＝内容哈希、合同、段、绑定都要对上）。

    `actual_input` 交给 `bind_plan_files`: 输入项按**内容身份**核本次实际输入,
    其它材料与实现文件仍按冻结路径核。
    """
    try:
        document, plan_sha, _target = load_plan_document(plan_path)
    except Blocked as exc:
        raise CleanFailure(u'plan 不可用: %s' % exc, EXIT_TECHNICAL,
                           WRITE_FALSE, code='PLAN_UNUSABLE')
    if document.get('contractId') != PLAN_CONTRACT:
        raise CleanFailure('plan 合同不是 %s（读到 %r）: 不是本命令写的计划'
                           % (PLAN_CONTRACT, document.get('contractId')),
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='PLAN_CONTRACT')
    if document.get('stage') != STAGE_LANDUSE:
        raise CleanFailure('plan 的段是 %r, 本入口只执行 %s'
                           % (document.get('stage'), STAGE_LANDUSE),
                           EXIT_TECHNICAL, WRITE_FALSE, code='PLAN_STAGE')
    layers = [sliver_plan.LAYER_LANDUSE]
    if list(document.get('layers') or []) != layers:
        raise CleanFailure('plan 的层范围是 %r, 地类段只能是 %s'
                           % (document.get('layers'), layers),
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='PLAN_STAGE_LAYER')
    if (document.get(DERIVATION_FIELD) or {}).get('mode') not in DERIVATION_MODES:
        # 旧 plan（本计划之前生成的）没有这个字段: 不静默按整体重算兼容——那份 plan
        # 的块与自检是按"没问过模式"算出来的, 执行时的口径与它说的不是一回事。
        raise CleanFailure(
            u'plan 没有绑定管控边界派生模式（旧 plan）: 请用 %s 重出 plan; '
            u'库未写, 不做静默兼容' % DERIVATION_PARAMETER,
            EXIT_TECHNICAL, WRITE_FALSE, code='PLAN_DERIVATION_MISSING')
    try:
        # 输入（对**本次实际输入**核内容身份）与实现两个绑定都在这里核: 任何一份
        # 变了, 这份 plan 说的就不是眼前这堆文件, 请重新 plan（不拿旧答复套新输入／
        # 新判据）。路径不参与判定——库搬走后字节没变仍是同一份。
        bind_plan_files(document, actual_input=actual_input)
    except Blocked as exc:
        raise _plan_binding_failure(exc)
    return document, plan_sha


def _load_boundary_plan(plan_path, actual_input=None):
    """读并自证 S2 plan: 合同／段／层范围／输入与实现绑定都要对上。

    与 `_load_s1_plan` 是**两份**、不是一份带开关: 两段的层范围本来就不同（S1 判地类
    并派生 GKBJ; S2 只判 GKBJ）, 合成一个函数会让人以为「换段=换个参数」。
    """
    try:
        document, plan_sha, _target = load_plan_document(plan_path)
    except Blocked as exc:
        raise CleanFailure(u'plan 不可用: %s' % exc, EXIT_TECHNICAL,
                           WRITE_FALSE, code='PLAN_UNUSABLE')
    if document.get('contractId') != PLAN_CONTRACT:
        raise CleanFailure('plan 合同不是 %s（读到 %r）: 不是本命令写的计划'
                           % (PLAN_CONTRACT, document.get('contractId')),
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='PLAN_CONTRACT')
    if document.get('stage') != STAGE_BOUNDARY:
        raise CleanFailure('plan 的段是 %r, 本入口只执行 %s（拿 S1 的 P1 来写管控段'
                           ' 会重跑地类, 停下报告）'
                           % (document.get('stage'), STAGE_BOUNDARY),
                           EXIT_TECHNICAL, WRITE_FALSE, code='PLAN_STAGE')
    layers = [sliver_plan.LAYER_BOUNDARY]
    if list(document.get('layers') or []) != layers:
        raise CleanFailure('plan 的层范围是 %r, 管控段只能是 %s'
                           % (document.get('layers'), layers),
                           EXIT_TECHNICAL, WRITE_FALSE,
                           code='PLAN_STAGE_LAYER')
    try:
        bind_plan_files(document, actual_input=actual_input)
    except Blocked as exc:
        raise _plan_binding_failure(exc)
    return document, plan_sha


# GKBJ 管控类型码 → 中文名（与官方管控边界类型标准代码一致；
# 只用于展示兜底与合成 GDB 的属性值，不参与任何业务判断）。
GK_NAMES = {
    '0202': u'永久基本农田',
    '0102': u'生态保护红线',
    '0301': u'城镇开发边界',
}
