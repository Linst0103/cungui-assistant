#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cungui build —— 规划成果生成与空间建库 (T11 → T14 → [T15 或复用] → T16)。

默认串联把手工的四步连成一趟; 需要分步检查或只补设施点时跑子命令。本文件只做
参数归集、串联顺序、退出码映射与一个 <= 20 行的结果块, 业务规则全部留在底层
脚本与规则资产里。整链与单步都直接调用同一组 Python 操作函数, 只经一处出口
把步骤结果翻译为公开失败:

  cungui build chain          T11 → T14 → [T15 或复用 --survey-gdb] → T16
  cungui build classify       只跑 T11 (规划地类分类)
  cungui build dissolve       只跑 T14 (融合出 GHDLTB / GKBJ)
  cungui build survey-area    只跑 T15 (调查区 CJDCQ / CJDCQJX)
  cungui build db             只跑 T16 (建标准空间库)
  cungui build facilities     定版库新副本: 只重装本次传入的设施点层并补 BSM/YSDM

每个子命令有自己的 --help 与示例；不写子命令而直接给选项时, 由前置兼容路由
自动导向 chain。

--baseline 只作只读母本: 支持要素类路径 (...\\t06.gdb\\t06_draft)、...\\t06.gdb
或 draft 的过程目录 (自动定位 <目录>\\t06.gdb\\t06_draft)。它只供给 T16 生成基期层
JQDLTB, **不做跨库比对**——三线面积缩减由官方质检软件 6201/6202 把关。

调查区二选一: 传 --survey-gdb 复用已有 T15 产物 (跳过重算), 或传
--third-survey-fc + --village-name 现场生成。两者同传或都缺都退 2。

退出码严格五码 (0 成功 / 2 阻断 / 3 执行失败且确认未写 / 4 待人工裁决 /
5 写入未认证), 绝不出现 1。
"""
import argparse
import hashlib
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import apply_r05_r07_rules as t11
import build_io
import build_standard_layers as t14
import build_village_survey_area as t15
import fs_publish
import host_env
import result_block
import standardize_planning_database as t16

SUBCOMMANDS = ('chain', 'classify', 'dissolve', 'survey-area', 'db', 'facilities')
VILLAGE_CODE = re.compile(r'^[0-9]{12}$')
FACILITY_WORKER = Path(__file__).with_name('arcpy_t16_update_facilities.py')
FACILITY_WORKER_EXTRA = (Path(__file__).with_name('arcpy_t16_standardize_database.py'),
                         Path(__file__).with_name('sr_frame.py'))
A04_FIELDS = ('永久基本农田', '生态红线', '城镇开发边界')
PRIVATE_DIR_NAME = '_private'


def _normalize_argv(argv):
    """省略子命令的旧写法前置补 chain; 其余原样交给解析器。"""
    tokens = list(sys.argv[1:] if argv is None else argv)
    if (tokens and tokens[0].startswith('-')
            and tokens[0] not in ('-h', '--help', '--')):
        return ['chain'] + tokens
    return tokens


def _ident(name, location):
    return host_env.sql_ident(name, location)


def a04_expression(location):
    """三线两两互斥的定位式; 三个中文字段各自按同一库定界。"""
    quoted = [_ident(name, location)[0] for name in A04_FIELDS]
    dialects = set(_ident(name, location)[1] for name in A04_FIELDS)
    note = ('（%s）' % host_env.UNKNOWN_DIALECT_NOTE
            if 'unknown' in dialects else '')
    return ("(%s = '是' AND %s = '是') OR (%s = '是' AND %s = '是') OR "
            "(%s = '是' AND %s = '是')"
            % (quoted[0], quoted[1], quoted[0], quoted[2],
               quoted[1], quoted[2]), note)


def ghdlmc_empty_expression(location):
    """T11 写前 GHDLMC 空值定位: 只筛 NULL／空／纯普通空格, 不同方言两式。"""
    quoted, dialect = _ident('GHDLMC', location)
    note = ('（%s）' % host_env.UNKNOWN_DIALECT_NOTE) if dialect == 'unknown' else ''
    if dialect == 'mdb':
        return "%s IS NULL OR Trim(%s) = ''" % (quoted, quoted), note
    return "%s IS NULL OR TRIM(BOTH ' ' FROM %s) = ''" % (quoted, quoted), note


# ---------------------------------------------------------------------------
# 共用出口
# ---------------------------------------------------------------------------

def emit(exit_code, code, run_dir=None, **keys):
    """出结果块并返回退出码 (result_block.emit 只返回块内各行)。

    传了 `run_dir` 时公开信封先原子落盘 `<run_dir>/_agent/result.json` 再打结果块;
    成功出口的信封写不成时按 `written` 分流改走执行失败出口
    (result_block.emit_with_fallback)。
    """
    return result_block.emit_with_fallback('build', exit_code, code, run_dir=run_dir, **keys)


def gate_guidance(step, worker, gates, location=None):
    error = worker.get('error')
    reason = host_env.safe_gate_reason(error)
    action = host_env.GATE_REVIEW_ACTION
    if step == 'classify' and 'A05-r07-classification' in gates:
        if worker.get('gates'):
            reason = 'T11 写后分类自检未通过，不等于设计稿的 GHDLMC 有误'
            action = '由人工在本地核对分类结果与规则配置；不要修改 GHDLMC，确认后再续跑'
        elif error == host_env.GHDLMC_PRECHECK_ERROR:
            expression, note = ghdlmc_empty_expression(location)
            action = ('在 ArcMap 用 %s 筛空值并补填；此式只筛空值，'
                      '非空地类按既有允许域核对，修妥后重跑分类%s'
                      % (expression, note))
    elif step == 'classify' and 'A04-three-line-mutex' in gates:
        expression, note = a04_expression(location)
        reason = '三区三线标识互斥，同一图斑有多项为「是」'
        action = '在 ArcMap 对设计稿按属性选择三线互斥图斑并改正后重跑: %s%s' % (
            expression, note)
    elif reason:
        action = '按 gate_reason 核对并修正对应输入后从该步骤重跑（已完成的步骤不必重跑）'
    elif gates:
        action = '将 failed_gates 交人工参考；' + action
    return {'gate_reason': reason or host_env.UNKNOWN_GATE_REASON, 'next_action': action}


def _is_success(outcome):
    return (outcome.get('rc') == 0 and outcome.get('written') == 'yes'
            and not outcome.get('report_error'))


def _failed_gates(detail):
    worker = detail.get('worker') if isinstance(detail.get('worker'), dict) else {}
    gates = detail.get('failedGates') or worker.get('failedGates') or []
    return [str(gate) for gate in gates]


def _worker_failed(detail):
    worker = detail.get('worker')
    return isinstance(worker, dict) and worker.get('workerStatus') == 'FAIL'


def _target_state(target):
    if not target:
        return 'no'
    try:
        Path(target).lstat()
    except FileNotFoundError:
        return 'no'
    except OSError:
        return 'unknown'
    return 'unknown'


def _exception_outcome(target):
    """意外执行异常绕过步骤结果时，只按本次目标补一次保守写入事实。"""
    detail = {'output': str(target)} if target else {}
    return {'rc': 3, 'written': _target_state(target), 'detail': detail,
            'report_error': None}


def _blocked_hint(text):
    lowered = text.lower()
    if 'locked' in lowered:
        return '输入数据库被占用（locked），关闭 ArcMap/Access 后重跑'
    if 'new copy' in lowered:
        return '--output-db 必须另存新副本（new copy），不能与 --input-db 同一路径'
    if '--baseline' in lowered or '--jqdltb-fc' in lowered:
        return '核对 --baseline 与 --jqdltb-fc：只给一个，或让两者指向同一母本'
    if '--survey-gdb' in lowered or '--third-survey-fc' in lowered:
        return '核对调查区来源：--survey-gdb 或 --third-survey-fc 与 --village-name 二选一'
    if 'absolute' in lowered or 'unsupported path' in lowered:
        return '路径一律写盘符绝对路径（如 D:\\项目\\...）或 UNC 后重跑'
    return ('核对 --help 里的路径与参数前提（目录须已存在、产物不得已存在）'
            '后修正参数重跑')


def _blocked_outcome(exc):
    """前提拒绝异常在边界只补齐 rc/written/detail/report_error。"""
    text = str(exc)
    rule = 'r08/r09 rule asset rejected' in text.lower()
    detail = {'reason': 'rule_asset_rejected' if rule else 'precondition'}
    if not rule:
        detail['hint'] = _blocked_hint(text)
    return {'rc': 2, 'written': 'no', 'detail': detail, 'report_error': None}


def fail_outcome(outcome, action, step=None, completed=(), extras=None,
                 location=None, run_dir=None):
    """把步骤结果或边界补齐的事实翻译成公开失败块 (整条 build 唯一出口)。"""
    detail = outcome.get('detail') or {}
    written = outcome.get('written') or 'no'
    rc = outcome.get('rc')
    report_error = outcome.get('report_error')
    gates = _failed_gates(detail)
    keys = {'subcommand': action, 'written': 'no'}
    if step:
        keys['stopped_step'] = step
    if gates:
        keys['failed_gates'] = ','.join(gates)
    if completed:
        keys['completed_steps'] = ','.join(completed)
    for name, value in (extras or {}).items():
        keys[name] = str(value)
    output_path = str(detail['output']) if detail.get('output') else None
    intermediate = action == 'chain' and step in ('classify', 'dissolve',
                                                   'survey-area')
    if action == 'facilities':
        subject = '设施点重装'
    elif action == 'chain' and not step:
        subject = '串联'
    else:
        subject = step or action
    payload = dict(keys)
    exit_code, code = 3, result_block.CODE_EXEC

    if not intermediate and written == 'unknown':
        exit_code = 5
        payload['written'] = 'unknown'
        if output_path:
            payload['output_path'] = output_path
        payload['summary'] = '%s 执行未完成，但发布目标位置已有产物，写入状态不明' % subject
        payload['next_action'] = ('停止原调用并严禁盲重试；先按目标位置与过程目录'
                                  '核清现场，人工确认后再决定')
    elif not intermediate and written == 'yes' and report_error:
        exit_code = 5
        payload['written'] = 'yes'
        if output_path:
            payload['output_path'] = output_path
        payload['summary'] = '%s 已发布，但私有报告写入失败；产物不得视为通过' % subject
        payload['next_action'] = ('停止原调用并严禁盲重试；按输出位置核对已发布产物后'
                                  '人工确认，必要时改可写 --report-dir 仅补留证')
    elif report_error or (intermediate and written in ('yes', 'unknown')):
        if intermediate:
            if written == 'unknown':
                state = '%s 的中间写入状态不明（目标位置可能有产物）；' % step
            elif written == 'yes':
                state = '%s 已发布中间产物但私有报告写入失败；' % step
            else:
                state = '%s 未发布且私有报告写入失败；' % step
            spot = ('按中间目标 %s 与过程目录核实' % output_path if output_path
                    else '按该步骤输出与过程目录核实')
            payload['summary'] = '%s 在最终空间库发布前中断，最终空间库未写' % step
            payload['next_action'] = (
                '%s未调用 db，最终空间库未写。停止原调用；%s并保留现场，'
                '不要盲目重跑该写入，人工确认后再从该步骤接续' % (state, spot))
        else:
            payload['summary'] = ('%s 未发布且私有报告写入失败，不能声称有可读报告'
                                  % subject)
            payload['next_action'] = ('检查 --report-dir 可写性并核对目标位置与过程目录；'
                                      '确认未写后经用户确认再重跑')
    elif _worker_failed(detail):
        exit_code, code = 2, result_block.CODE_GATE
        worker = detail.get('worker') or {}
        payload.update(gate_guidance(step, worker, gates, location))
        if action == 'chain':
            payload['summary'] = '%s 被数据/规则硬门阻断，最终空间库未发布' % step
        elif action == 'facilities':
            payload['summary'] = '设施点重装被数据/规则硬门阻断，新副本未发布'
        else:
            payload['summary'] = ('%s 被数据/规则硬门阻断，最终产物未发布'
                                  % (step or action))
    elif not intermediate and rc == 2 and detail.get('reason') == 'bytes_changed':
        exit_code, code = 2, result_block.CODE_GATE
        payload['summary'] = '原定版库在本次运行期间被改动，已拒绝发布新副本'
        payload['next_action'] = ('关闭占用该库的 ArcMap/Access 后对照备份核实原库完整性，'
                                  '再重跑同一命令')
    elif rc == 2:
        exit_code, code = 2, result_block.CODE_PREFLIGHT
        reason = detail.get('reason')
        reported = report_error is None and 'status' in detail
        if reason == 'rule_asset_rejected':
            flag = ('--r07-rules' if action == 'classify' or step == 'classify'
                    else '--rules')
            payload['summary'] = ('%s 规则资产被拒，未启动 worker、未发布成果%s'
                                  % (subject, '（已留私有拒绝记录）' if reported else ''))
            payload['next_action'] = (
                '未发布成果；核对 %s 指向的规则资产是否存在且与已确认版本一致'
                '（未传时检查默认规则资产），修正后重跑' % flag)
        else:
            hint = detail.get('hint') or (
                '核对 --help 里的路径与参数前提（目录须已存在、产物不得已存在）后修正参数重跑')
            payload['summary'] = ('%s 开工前提不满足，未启动 worker、未发布成果%s'
                                  % (subject, '（已留私有诊断记录）' if reported else ''))
            payload['next_action'] = hint
    elif intermediate:
        next_action = '排查 ArcGIS 宿主环境与占用情况后从该步骤重跑对应步骤'
        if output_path:
            next_action = ('未调用 db，最终空间库未写；%s 的中间目标在 %s（确认未写）。%s'
                           % (step, output_path, next_action))
        payload['summary'] = '%s 执行未完成，最终空间库未发布' % step
        payload['next_action'] = next_action
    else:
        if action == 'chain':
            payload['summary'] = '%s 执行未完成，最终空间库未发布' % subject
        elif action == 'facilities':
            payload['summary'] = '设施点重装执行失败（崩溃、超时或未产出结果），新副本未发布'
        else:
            payload['summary'] = ('%s 执行未完成（子进程崩溃、超时或未产出结果），'
                                  '最终产物未发布' % subject)
        payload['next_action'] = '排查 ArcGIS 宿主环境与占用情况后重跑对应步骤'
    return emit(exit_code, code, run_dir=run_dir, **payload)


# ---------------------------------------------------------------------------
# 开工前提与写位置检查
# ---------------------------------------------------------------------------

def resolve_baseline(raw):
    """--baseline 的等价传法 → 具体要素类路径 (只读母本); 要素类名不限。"""
    path = host_env.as_host_path(raw)
    if path.parent.suffix.lower() in ('.gdb', '.mdb'):
        return path                      # 已是要素类路径
    if path.suffix.lower() in ('.gdb', '.mdb'):
        return path / 't06_draft'
    return path / 't06.gdb' / 't06_draft'


def require_source(path, label):
    """开工前提: 容器在, 且独立 .shp 的文件本身也在 (目录在不算)。"""
    container = fs_publish.source_container(path)
    if path.suffix.lower() == '.shp' and not path.is_file():
        raise host_env.Blocked('%s .shp does not exist' % label)
    if not container.exists():
        raise host_env.Blocked('%s container does not exist' % label)
    return container


def check_baseline(path):
    return require_source(path, 'baseline t06 draft')


def output_value(args):
    """--output-mdb 与 --output-db 同义; 两个都给且不同则拒绝。"""
    first, second = args.output_mdb, args.output_db
    if first and second and not host_env.same_path(first, second):
        raise host_env.Blocked('--output-mdb and --output-db disagree; give one value')
    value = first or second
    if not value:
        raise host_env.Blocked('--output-mdb (or --output-db) is required')
    return value


def _report_paths(args):
    report_root = host_env.as_host_path(args.report_dir)
    return (report_root, report_root / PRIVATE_DIR_NAME,
            report_root / result_block.AGENT_DIR_NAME)


def _target_of(args):
    try:
        if args.action in ('chain', 'db'):
            return host_env.as_host_path(output_value(args))
        raw = getattr(args, 'output_mdb', None) or getattr(args, 'output_db', None)
        if not raw:
            raw = getattr(args, 'output_gdb', None)
        return host_env.as_host_path(raw) if raw else None
    except host_env.Blocked:
        return None


def chain_preflight(args):
    design = host_env.as_host_path(args.design_fc)
    containers = [require_source(design, 'Design draft')]
    baseline = resolve_baseline(args.baseline)
    if args.jqdltb_fc and not host_env.same_path(
            baseline, resolve_baseline(args.jqdltb_fc)):
        # 两个同义参数指向不同位置时静默取其一, 会让 T16 用错母本。
        raise host_env.Blocked('--baseline and --jqdltb-fc point at different places; '
                               'give only one of them')
    containers.append(check_baseline(baseline))
    work_dir = host_env.as_host_path(args.work_dir)
    # 早期失败留下的空目录可以复用; 有内容一律不覆盖。
    if work_dir.is_symlink() or (work_dir.exists()
                                 and (not work_dir.is_dir()
                                      or any(work_dir.iterdir()))):
        raise host_env.Blocked('Work directory already exists; never overwrite')
    if not work_dir.parent.is_dir():
        raise host_env.Blocked('Work directory parent must exist')
    output = host_env.as_host_path(output_value(args))
    report_dir = host_env.as_host_path(args.report_dir)
    if output.suffix.lower() != '.mdb':
        raise host_env.Blocked('Output must be a new .mdb file')
    if args.survey_gdb and args.third_survey_fc:
        raise host_env.Blocked('--survey-gdb reuses an existing T15 output; do not '
                               'combine it with --third-survey-fc')
    if not args.survey_gdb and not (args.third_survey_fc and args.village_name):
        raise host_env.Blocked('Provide either --survey-gdb, or --third-survey-fc '
                               'with --village-name')
    survey = None
    if args.survey_gdb:
        survey = host_env.as_host_path(args.survey_gdb)
        if survey.suffix.lower() != '.gdb' or not survey.is_dir():
            raise host_env.Blocked('--survey-gdb must be an existing .gdb directory')
        containers.append(fs_publish.source_container(survey))
    else:
        survey_source = host_env.as_host_path(args.third_survey_fc)
        containers.append(require_source(survey_source, 'Third-survey'))
    code = (args.village_code or '').strip()
    if not VILLAGE_CODE.match(code):
        raise host_env.Blocked('The village code must be exactly 12 digits')
    for layer, raw in (('GGJCSSD', args.ggjcssd_source),
                       ('GHGGJCSSD', args.ghggjcssd_source)):
        if raw:
            containers.append(require_source(host_env.as_host_path(raw),
                                             'Facility source (%s)' % layer))
    build_io.preflight_write(
        output, report_dir, containers,
        extra_targets=(work_dir, work_dir / 't11.gdb', work_dir / 't14.gdb',
                       work_dir / 't15.gdb', report_dir / PRIVATE_DIR_NAME,
                       report_dir / result_block.AGENT_DIR_NAME))
    return {'design': design, 'baseline': baseline, 'workDir': work_dir,
            'output': output, 'reportDir': report_dir, 'survey': survey,
            'villageCode': code}


def _t16_containers(args):
    containers = []
    for layer, raw in (('JQDLTB', args.jqdltb_fc), ('GHDLTB', args.ghdltb_fc),
                       ('GKBJ', args.gkbj_fc), ('CJDCQ', args.cjdcq_fc),
                       ('CJDCQJX', args.cjdcqjx_fc)):
        if raw:
            containers.append(require_source(host_env.as_host_path(raw), layer))
    explicit = [layer for layer, raw in (('GGJCSSD', args.ggjcssd_source),
                                         ('GHGGJCSSD', args.ghggjcssd_source)) if raw]
    if args.facility_source and explicit:
        raise host_env.Blocked('--facility-source cannot be combined with '
                               '--ggjcssd-source / --ghggjcssd-source')
    if explicit:
        for layer, raw in (('GGJCSSD', args.ggjcssd_source),
                           ('GHGGJCSSD', args.ghggjcssd_source)):
            if raw:
                containers.append(require_source(
                    host_env.as_host_path(raw), 'Facility source (%s)' % layer))
    elif args.facility_source:
        facility = host_env.as_host_path(args.facility_source)
        if facility.suffix.lower() not in ('.gdb', '.mdb'):
            raise host_env.Blocked('The facility working draft must be a GDB or MDB workspace')
        if facility.suffix.lower() == '.gdb' and not facility.is_dir():
            raise host_env.Blocked('Facility workspace does not exist')
        if facility.suffix.lower() == '.mdb' and not facility.is_file():
            raise host_env.Blocked('Facility workspace does not exist')
        containers.append(facility)
    return containers


def _create_report_dirs(report_root, private):
    report_root.mkdir(exist_ok=True)
    private.mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# 整链
# ---------------------------------------------------------------------------

def run_chain(args):
    paths = chain_preflight(args)
    report_root = paths['reportDir']
    private = report_root / PRIVATE_DIR_NAME
    work = paths['workDir']
    common = dict(report_dir=str(private), arcgis_python=args.arcgis_python,
                  timeout=args.timeout)
    decl = dict(source_version=args.source_version,
                source_confirmed_at=args.source_confirmed_at)
    completed, products = [], {}
    t11_gdb, t14_gdb = work / 't11.gdb', work / 't14.gdb'
    step, target = None, paths['output']
    try:
        work.mkdir(exist_ok=True)
        _create_report_dirs(report_root, private)

        step, target = 'classify', t11_gdb
        outcome = t11.run(source_fc=str(paths['design']), output_gdb=str(t11_gdb),
                          output_feature_class='t11_classified',
                          rules_path=args.r07_rules, **decl, **common)
        if not _is_success(outcome):
            return fail_outcome(outcome, 'chain', step, completed, products,
                                location=paths['design'], run_dir=report_root)
        completed.append('classify')
        products['t11_fc'] = str(t11_gdb / 't11_classified')

        step, target = 'dissolve', t14_gdb
        outcome = t14.run(source_fc=products['t11_fc'], output_gdb=str(t14_gdb),
                          rules=args.rules, **decl, **common)
        if not _is_success(outcome):
            return fail_outcome(outcome, 'chain', step, completed, products,
                                run_dir=report_root)
        completed.append('dissolve')
        products['t14_gdb'] = str(t14_gdb)

        survey = paths['survey']
        if survey is None:
            step, target = 'survey-area', work / 't15.gdb'
            outcome = t15.run(source_fc=args.third_survey_fc,
                              village_name=args.village_name,
                              output_gdb=str(target), rules=args.rules, **common)
            if not _is_success(outcome):
                return fail_outcome(outcome, 'chain', step, completed, products,
                                    run_dir=report_root)
            completed.append('survey-area')
            survey = target
        products['survey_gdb'] = str(survey)

        step, target = 'db', paths['output']
        outcome = t16.run(jqdltb_fc=str(paths['baseline']),
                          ghdltb_fc=str(t14_gdb / 'GHDLTB'),
                          gkbj_fc=str(t14_gdb / 'GKBJ'),
                          cjdcq_fc=str(survey / 'CJDCQ'),
                          cjdcqjx_fc=str(survey / 'CJDCQJX'),
                          village_code=paths['villageCode'],
                          output_mdb=str(paths['output']),
                          facility_source=None,
                          ggjcssd_source=args.ggjcssd_source,
                          ghggjcssd_source=args.ghggjcssd_source,
                          rules=args.rules, **common)
        if not _is_success(outcome):
            return fail_outcome(outcome, 'chain', step, completed, products,
                                run_dir=report_root)
    except host_env.Blocked as exc:
        return fail_outcome(_blocked_outcome(exc), 'chain', step, completed,
                            products,
                            run_dir=report_root if report_root.is_dir() else None)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return fail_outcome(_exception_outcome(target), 'chain', step, completed,
                            products,
                            run_dir=report_root if report_root.is_dir() else None)
    reused = 'yes' if paths['survey'] is not None else 'no'
    keys = {'subcommand': 'chain', 'stage_complete': 'yes', 'written': 'yes',
            'baseline_fc': str(paths['baseline']),
            'output_path': str(paths['output']),
            'survey_gdb': str(survey), 'reused_survey_area': reused}
    facility_note = ''
    if not (args.ggjcssd_source or args.ghggjcssd_source):
        facility_note = '；现状/规划设施点未提供，S5 定版后按补点流程补装'
    keys['summary'] = 'T11→T16 全部通过，初版空间库已发布' + facility_note
    keys['next_action'] = ('用 output_path 运行 cungui clean plan --stage landuse --gkbj-derivation full，'
                           '两段碎面处理并复核完成后再制表；后续 R1 重跑可传 --survey-gdb %s 复用调查区'
                           % survey)
    return emit(0, result_block.CODE_NONE, run_dir=report_root, **keys)


# ---------------------------------------------------------------------------
# 单步
# ---------------------------------------------------------------------------

def run_classify(args):
    source = host_env.as_host_path(args.source_fc)
    container = require_source(source, 'Design draft')
    if t11.t07.output_gdb_shape(args.output_gdb, args.output_feature_class) is None:
        raise host_env.Blocked('Output must be a new .gdb and a simple feature class name')
    output = host_env.as_host_path(args.output_gdb)
    report_root, private, agent = _report_paths(args)
    build_io.preflight_write(output, report_root, [container],
                             extra_targets=(private, agent))
    try:
        _create_report_dirs(report_root, private)
        outcome = t11.run(source_fc=str(source), output_gdb=str(output),
                          output_feature_class=args.output_feature_class,
                          report_dir=str(private), source_version=args.source_version,
                          source_confirmed_at=args.source_confirmed_at,
                          rules_path=args.r07_rules,
                          arcgis_python=args.arcgis_python, timeout=args.timeout)
    except host_env.Blocked as exc:
        return fail_outcome(_blocked_outcome(exc), 'classify', 'classify',
                            location=source, run_dir=report_root)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return fail_outcome(_exception_outcome(output), 'classify', 'classify',
                            location=source,
                            run_dir=report_root if report_root.is_dir() else None)
    if _is_success(outcome):
        return emit(0, result_block.CODE_NONE, run_dir=report_root,
                    subcommand='classify', stage_complete='yes', written='yes',
                    output_path=str(output / args.output_feature_class),
                    summary='T11 规划地类分类通过（A01-A08 门禁全绿）',
                    next_action='以该产物作为 cungui build dissolve 的 --source-fc')
    return fail_outcome(outcome, 'classify', 'classify', location=source,
                        run_dir=report_root)


def run_dissolve(args):
    source = host_env.as_host_path(args.source_fc)
    container = require_source(source, 'T11 classified draft')
    if t14.t07.output_gdb_shape(args.output_gdb, 'GHDLTB') is None:
        raise host_env.Blocked('Output must be a new .gdb path')
    output = host_env.as_host_path(args.output_gdb)
    report_root, private, agent = _report_paths(args)
    build_io.preflight_write(output, report_root, [container],
                             extra_targets=(private, agent))
    try:
        _create_report_dirs(report_root, private)
        outcome = t14.run(source_fc=str(source), output_gdb=str(output),
                          report_dir=str(private), rules=args.rules,
                          source_version=args.source_version,
                          source_confirmed_at=args.source_confirmed_at,
                          arcgis_python=args.arcgis_python, timeout=args.timeout)
    except host_env.Blocked as exc:
        return fail_outcome(_blocked_outcome(exc), 'dissolve', 'dissolve',
                            run_dir=report_root)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return fail_outcome(_exception_outcome(output), 'dissolve', 'dissolve',
                            run_dir=report_root if report_root.is_dir() else None)
    if _is_success(outcome):
        return emit(0, result_block.CODE_NONE, run_dir=report_root,
                    subcommand='dissolve', stage_complete='yes', written='yes',
                    ghdltb_fc=str(output / 'GHDLTB'),
                    gkbj_fc=str(output / 'GKBJ'),
                    summary='T14 已融合出 GHDLTB 与 GKBJ',
                    next_action='以该 GDB 的两层作为 cungui build db 的 --ghdltb-fc / --gkbj-fc')
    return fail_outcome(outcome, 'dissolve', 'dissolve', run_dir=report_root)


def run_survey_area(args):
    source = host_env.as_host_path(args.source_fc)
    container = require_source(source, 'Third-survey')
    if not str(args.output_gdb).lower().endswith('.gdb'):
        raise host_env.Blocked('Output must be a new .gdb')
    output = host_env.as_host_path(args.output_gdb)
    if not args.village_name or not args.village_name.strip():
        raise host_env.Blocked('The village survey area name parameter is required (C3)')
    report_root, private, agent = _report_paths(args)
    build_io.preflight_write(output, report_root, [container],
                             extra_targets=(private, agent))
    try:
        _create_report_dirs(report_root, private)
        outcome = t15.run(source_fc=str(source), village_name=args.village_name,
                          output_gdb=str(output), report_dir=str(private),
                          rules=args.rules, arcgis_python=args.arcgis_python,
                          timeout=args.timeout)
    except host_env.Blocked as exc:
        return fail_outcome(_blocked_outcome(exc), 'survey-area', 'survey-area',
                            run_dir=report_root)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return fail_outcome(_exception_outcome(output), 'survey-area', 'survey-area',
                            run_dir=report_root if report_root.is_dir() else None)
    if _is_success(outcome):
        return emit(0, result_block.CODE_NONE, run_dir=report_root,
                    subcommand='survey-area', stage_complete='yes', written='yes',
                    survey_gdb=str(output),
                    summary='T15 已生成调查区 CJDCQ 与 CJDCQJX',
                    next_action='保留该 GDB：后续串联可直接传 --survey-gdb 复用，不必重算')
    return fail_outcome(outcome, 'survey-area', 'survey-area', run_dir=report_root)


def run_db(args):
    village = (args.village_code or '').strip()
    if not VILLAGE_CODE.match(village):
        raise host_env.Blocked('The village code must be exactly 12 digits')
    output = host_env.as_host_path(output_value(args))
    if output.suffix.lower() != '.mdb':
        raise host_env.Blocked('Output must be a new .mdb file')
    report_root, private, agent = _report_paths(args)
    containers = _t16_containers(args)
    build_io.preflight_write(output, report_root, containers,
                             extra_targets=(private, agent))
    try:
        _create_report_dirs(report_root, private)
        outcome = t16.run(
            jqdltb_fc=args.jqdltb_fc, ghdltb_fc=args.ghdltb_fc,
            gkbj_fc=args.gkbj_fc, cjdcq_fc=args.cjdcq_fc,
            cjdcqjx_fc=args.cjdcqjx_fc, facility_source=args.facility_source,
            ggjcssd_source=args.ggjcssd_source,
            ghggjcssd_source=args.ghggjcssd_source,
            village_code=village, output_mdb=str(output),
            report_dir=str(private), rules=args.rules,
            arcgis_python=args.arcgis_python, timeout=args.timeout)
    except host_env.Blocked as exc:
        return fail_outcome(_blocked_outcome(exc), 'db', 'db', run_dir=report_root)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return fail_outcome(_exception_outcome(output), 'db', 'db',
                            run_dir=report_root if report_root.is_dir() else None)
    if _is_success(outcome):
        return emit(0, result_block.CODE_NONE, run_dir=report_root, subcommand='db',
                    stage_complete='yes', written='yes', output_path=str(output),
                    summary='T16 已建标准空间库并通过 S01-S05 自检（候选，不是审批）',
                    next_action='用 output_path 运行 cungui clean plan --stage landuse --gkbj-derivation full，'
                                '两段碎面处理并复核完成后再制表；定版后按补点流程补装')
    return fail_outcome(outcome, 'db', 'db', run_dir=report_root)


# ---------------------------------------------------------------------------
# facilities: 定版库新副本局部重装
# ---------------------------------------------------------------------------

def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def facilities_preflight(args):
    input_db = host_env.as_host_path(args.input_db)
    if input_db.suffix.lower() != '.mdb' or not input_db.is_file():
        raise host_env.Blocked('--input-db must be an existing .mdb file')
    lock = input_db.with_suffix('.ldb')
    if lock.exists():
        raise host_env.Blocked('The input database is locked (%s exists); close '
                               'ArcMap/Access before running' % lock.name)
    output = host_env.as_host_path(output_value(args))
    if output.suffix.lower() != '.mdb':
        raise host_env.Blocked('--output-db must be a new .mdb file')
    if host_env.same_path(input_db, output):
        raise host_env.Blocked('--output-db must be a new copy, not the input database')
    report_dir = host_env.as_host_path(args.report_dir)
    containers = [fs_publish.source_container(input_db)]
    sources = {}
    for layer, raw in (('GGJCSSD', args.ggjcssd_source),
                       ('GHGGJCSSD', args.ghggjcssd_source)):
        if not raw:
            continue
        source = host_env.as_host_path(raw)
        containers.append(require_source(source, 'Facility source (%s)' % layer))
        sources[layer] = source
    if not sources:
        raise host_env.Blocked('Provide at least one of --ggjcssd-source / '
                               '--ghggjcssd-source')
    if args.village_code and not VILLAGE_CODE.match(args.village_code.strip()):
        raise host_env.Blocked('The village code must be exactly 12 digits')
    staging = output.parent / ('t16-fac-staging-%s.mdb' % uuid.uuid4().hex)
    scratch = build_io.preflight_write(
        output, report_dir, containers,
        extra_targets=(report_dir / PRIVATE_DIR_NAME,
                       report_dir / result_block.AGENT_DIR_NAME, staging))
    python = host_env.as_host_path(
        host_env.resolve_arcgis_python(getattr(args, 'arcgis_python', None)))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    return {'inputDb': input_db, 'output': output, 'reportDir': report_dir,
            'sources': sources, 'scratch': scratch, 'python': python,
            'staging': staging}


def _facilities_execute(paths, args, private):
    before = (paths['inputDb'].stat().st_size, sha256_of(paths['inputDb']))
    report = private / ('t16fac-%s.json' % uuid.uuid4().hex)
    status = {'status': 'NOT_USABLE', 'output': str(paths['output']),
              'staging': str(paths['staging']),
              'updatedLayers': sorted(paths['sources']),
              'villageCode': (args.village_code or '').strip() or None}
    exit_code = 3
    written = 'no'
    try:
        rules_path = (host_env.as_host_path(args.rules) if args.rules
                      else t16.r08_r09_rules.ASSET)
        try:
            meta, resolved = t16.load_rules(rules_path)
        except host_env.Blocked:
            status['reason'] = 'rule_asset_rejected'
            raise
        rules_view = t16.build_rules_view(t16.read_asset(rules_path), meta, resolved)
        run_dir = Path(tempfile.mkdtemp(prefix='t16fac-', dir=str(paths['scratch'])))
        result = run_dir / 'result.json'
        payload = {'inputDb': host_env.host_path(paths['inputDb']),
                   'staging': host_env.host_path(paths['staging']),
                   'sources': dict((layer, host_env.host_path(source))
                                   for layer, source in paths['sources'].items()),
                   'targetLayers': sorted(paths['sources']),
                   'villageCode': (args.village_code or '').strip(),
                   'rules': rules_view,
                   'scratch': host_env.host_path(run_dir / 'scratch'),
                   'result': host_env.host_path(result)}
        status['stage'] = 'worker'
        returncode, worker_result = build_io.run_worker(
            paths['python'], FACILITY_WORKER, FACILITY_WORKER_EXTRA, payload,
            run_dir, args.timeout)
        worker_ok = (isinstance(worker_result, dict)
                     and worker_result.get('workerStatus') == 'PASS')
        if not worker_ok:
            # worker 自报失败（本 worker 的历史惯例是 FAIL 配退码 3）: 数据硬门,
            # 落 worker 键交给出口按 workerStatus 判 gate。
            status['error'] = 'ArcPy worker did not PASS; inspect private result'
            status['worker'] = worker_result
            if worker_result and worker_result.get('failedGates'):
                status['failedGates'] = worker_result['failedGates']
        elif returncode:
            # PASS + 非零退码自相矛盾: 按执行故障处理, 且不要把结论交给 gate 分支。
            status['error'] = ('ArcPy worker exited %d but reported PASS; refusing to '
                               'publish' % returncode)
            status['worker'] = None
        else:
            after = (paths['inputDb'].stat().st_size, sha256_of(paths['inputDb']))
            if after != before:
                status['reason'] = 'bytes_changed'
                raise host_env.Blocked('The input database bytes changed; refusing to '
                                       'publish the copy')
            written = build_io.publish_staging(
                fs_publish.publish_mdb_no_replace, paths['staging'],
                paths['output'], run_dir, status)
            if written == 'yes':
                exit_code = 0
                status.update({
                    'status': 'READY_FOR_M4_REVIEW', 'worker': worker_result,
                    'counts': worker_result.get('counts') or {},
                    'villageCode': worker_result.get('villageCode'),
                    'updatedLayers': worker_result.get('updatedLayers'),
                    'preservedLayers': worker_result.get('preservedLayers')})
            else:
                status['reason'] = 'publish'
                exit_code = 3
    except host_env.Blocked as exc:
        status['error'] = str(exc) or type(exc).__name__
        status['reason'] = status.get('reason') or 'precondition'
        exit_code = 2
    except (OSError, ValueError, KeyError, TypeError,
            subprocess.TimeoutExpired) as exc:
        status['error'] = str(exc) or type(exc).__name__
        exit_code = 3
    return build_io.finish(report, status, exit_code, written)


def run_facilities(args):
    paths = facilities_preflight(args)
    report_root = paths['reportDir']
    private = report_root / PRIVATE_DIR_NAME
    try:
        _create_report_dirs(report_root, private)
    except OSError:
        return fail_outcome(_exception_outcome(paths['output']), 'facilities',
                            'facilities',
                            run_dir=report_root if report_root.is_dir() else None)
    outcome = _facilities_execute(paths, args, private)
    if _is_success(outcome):
        detail = outcome['detail']
        worker_result = detail.get('worker') or {}
        counts = worker_result.get('counts') or {}
        keys = {'subcommand': 'facilities', 'stage_complete': 'yes', 'written': 'yes'}
        if detail.get('villageCode'):
            keys['village_code'] = detail['villageCode']
        keys.update({
            'updated_layers': ','.join(worker_result.get('updatedLayers') or []),
            'ggjcssd_count': counts.get('GGJCSSD', 0),
            'ghggjcssd_count': counts.get('GHGGJCSSD', 0),
            'preserved_layers': ','.join(worker_result.get('preservedLayers') or []),
            'output_path': str(paths['output']),
            'summary': '已在新副本中重装本次传入的设施点层并补 20 位 BSM/YSDM，'
                       '其余层与未传层条数及 BSM 序列不变',
            'next_action': '把该副本作为当前有效定版空间库，沿用碎面成果和规划表格库；'
                           '运行 cungui verify，只重出受影响图件，再更新送检包'})
        return emit(0, result_block.CODE_NONE, run_dir=report_root, **keys)
    return fail_outcome(outcome, 'facilities', 'facilities', run_dir=report_root)


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog='cungui build', description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        epilog='不写子命令时兼容路由至 chain（T11→T14→[T15]→T16 四步串联）；'
               '子命令：%s。\n'
               '查看单步选项：cungui build <子命令> --help。\n'
               '示例:\n'
               '  cungui build chain --design-fc "<设计工作稿要素类>" '
               '--baseline "<只读T06母本>" --village-code "<12位行政区划代码>" '
               '--survey-gdb "<已有T15调查区.gdb>" --work-dir "<新建过程目录>" '
               '--output-mdb "<新空间库.mdb>" --report-dir "<本次运行目录>"'
               % ' / '.join(SUBCOMMANDS))
    sub = parser.add_subparsers(
        dest='action', metavar='{%s}' % ','.join(SUBCOMMANDS))
    sub.required = True

    chain = sub.add_parser(
        'chain', prog='cungui build chain', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='T11→T14→[T15 或复用]→T16 四步串联建标准空间库（兼容省略子命令写法）',
        epilog='示例:\n'
               '  cungui build chain --design-fc "<设计工作稿要素类>" '
               '--baseline "<只读T06母本>" --village-code "<12位行政区划代码>" '
               '--survey-gdb "<已有T15调查区.gdb>" --work-dir "<新建过程目录>" '
               '--output-mdb "<新空间库.mdb>" --report-dir "<本次运行目录>"')
    chain.add_argument('--design-fc', required=True,
                       help='设计人员完成编辑的设计工作稿要素类（T11 输入；'
                            '区别于只读基期母本 --baseline）')
    chain.add_argument('--baseline', default=None,
                       help='只读基期母本 t06_draft（可传要素类、t06.gdb 或 draft '
                            '过程目录；仅供 T16 生成 JQDLTB，区别于 --design-fc）')
    chain.add_argument('--jqdltb-fc', default=None,
                       help='--baseline 的同义参数（与 --baseline 二选一，同传须一致）')
    chain.add_argument('--village-code', required=True,
                       help='12 位行政区划代码（保留前导零）')
    chain.add_argument('--work-dir', required=True,
                       help='串联过程目录（须尚不存在或为空，存放 T11/T14/T15 中间产物）')
    chain.add_argument('--output-mdb', default=None,
                       help='输出标准空间库 .mdb 路径（须尚不存在；与 --output-db 同义，'
                            '二者选一）')
    chain.add_argument('--output-db', default=None, help='--output-mdb 的同义参数')
    chain.add_argument('--report-dir', required=True)
    chain.add_argument('--third-survey-fc', default=None,
                       help='T15 调查区输入：本村三调提取层（须与 --village-name 同传，'
                            '与 --survey-gdb 互斥）')
    chain.add_argument('--village-name', default=None,
                       help='T15 调查区村名（CJDCQ.ZLDWMC，与 --third-survey-fc 同传）')
    chain.add_argument('--survey-gdb', default=None,
                       help='复用已有 T15 调查区 .gdb（含 CJDCQ/CJDCQJX，与 '
                            '--third-survey-fc 互斥）')
    chain.add_argument('--ggjcssd-source', default=None)
    chain.add_argument('--ghggjcssd-source', default=None)
    chain.add_argument('--rules', default=None)
    chain.add_argument('--r07-rules', default=None)
    chain.add_argument('--source-version', default=None)
    chain.add_argument('--source-confirmed-at', default=None)
    chain.add_argument('--arcgis-python', default=None)
    chain.add_argument('--timeout', type=int, default=3600)

    classify = sub.add_parser(
        'classify', prog='cungui build classify', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T11：对设计工作稿执行 R05/R07 规划地类与管控分类',
        epilog='示例:\n'
               '  cungui build classify --source-fc "<设计工作稿要素类>" '
               '--output-gdb "<新T11.gdb>" --report-dir "<本次运行目录>"')
    classify.add_argument('--source-fc', required=True,
                          help='设计人员完成编辑的设计工作稿要素类（T11 输入；'
                               '区别于只读基期母本 --baseline）')
    classify.add_argument('--output-gdb', required=True)
    classify.add_argument('--report-dir', required=True)
    classify.add_argument('--output-feature-class', default='t11_classified')
    classify.add_argument('--r07-rules', default=None)
    classify.add_argument('--source-version', default=None)
    classify.add_argument('--source-confirmed-at', default=None)
    classify.add_argument('--arcgis-python', default=None)
    classify.add_argument('--timeout', type=int, default=3600)

    dissolve = sub.add_parser(
        'dissolve', prog='cungui build dissolve', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T14：将 T11 分类产物融合为标准 GHDLTB 与 GKBJ',
        epilog='示例:\n'
               '  cungui build dissolve --source-fc "<T11.gdb内的t11_classified>" '
               '--output-gdb "<新T14.gdb>" --report-dir "<本次运行目录>"')
    dissolve.add_argument('--source-fc', required=True,
                          help='T11 分类产物要素类路径（如 <work_dir>\\t11.gdb\\'
                               't11_classified；区别于设计稿与 --baseline）')
    dissolve.add_argument('--output-gdb', required=True)
    dissolve.add_argument('--report-dir', required=True)
    dissolve.add_argument('--rules', default=None)
    dissolve.add_argument('--source-version', default=None)
    dissolve.add_argument('--source-confirmed-at', default=None)
    dissolve.add_argument('--arcgis-python', default=None)
    dissolve.add_argument('--timeout', type=int, default=3600)

    survey_area = sub.add_parser(
        'survey-area', prog='cungui build survey-area', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T15：从本村三调提取层生成调查区 CJDCQ 与 CJDCQJX',
        epilog='示例:\n'
               '  cungui build survey-area --source-fc "<本村三调提取层>" '
               '--village-name "<村名>" --output-gdb "<新T15调查区.gdb>" '
               '--report-dir "<本次运行目录>"')
    survey_area.add_argument('--source-fc', required=True,
                             help='本村三调提取层要素类路径（T15 输入，只读来源；'
                                  '区别于设计稿与 --baseline）')
    survey_area.add_argument('--village-name', required=True,
                             help='村名（写入 CJDCQ.ZLDWMC）')
    survey_area.add_argument('--output-gdb', required=True)
    survey_area.add_argument('--report-dir', required=True)
    survey_area.add_argument('--rules', default=None)
    survey_area.add_argument('--arcgis-python', default=None)
    survey_area.add_argument('--timeout', type=int, default=3600)

    db = sub.add_parser(
        'db', prog='cungui build db', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T16：由五层显式输入（及可选设施点源）建七层标准空间库',
        epilog='示例:\n'
               '  cungui build db --jqdltb-fc "<只读T06母本>" '
               '--ghdltb-fc "<T14.gdb内的GHDLTB>" --gkbj-fc "<T14.gdb内的GKBJ>" '
               '--cjdcq-fc "<T15.gdb内的CJDCQ>" --cjdcqjx-fc "<T15.gdb内的CJDCQJX>" '
               '--village-code "<12位行政区划代码>" --output-mdb "<新空间库.mdb>" '
               '--report-dir "<本次运行目录>"')
    # 五层缺一不可: T16 在 workspace 模式下会把缺源层建成空层并照常通过。
    db.add_argument('--jqdltb-fc', required=True,
                    help='只读基期现状地类母本要素类（T06 定稿 t06_draft，与链式 '
                         '--baseline 同源）')
    db.add_argument('--ghdltb-fc', required=True)
    db.add_argument('--gkbj-fc', required=True)
    db.add_argument('--cjdcq-fc', required=True)
    db.add_argument('--cjdcqjx-fc', required=True)
    db.add_argument('--village-code', required=True)
    db.add_argument('--report-dir', required=True)
    db.add_argument('--output-mdb', default=None, help='与 --output-db 二选一')
    db.add_argument('--output-db', default=None)
    db.add_argument('--ggjcssd-source', default=None)
    db.add_argument('--ghggjcssd-source', default=None)
    db.add_argument('--facility-source', default=None,
                    help='选填：仅 build db 可用的工作区式设施点源'
                         '（含 GGJCSSD/GHGGJCSSD）')
    db.add_argument('--rules', default=None)
    db.add_argument('--arcgis-python', default=None)
    db.add_argument('--timeout', type=int, default=3600)

    facilities = sub.add_parser(
        'facilities', prog='cungui build facilities', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='定版后补点：仅重装传入设施点层并补 20 位 BSM/YSDM，输出全新副本',
        epilog='示例:\n'
               '  cungui build facilities --input-db "<已定版空间库.mdb>" '
               '--output-mdb "<补点新副本.mdb>" --ghggjcssd-source "<规划设施点图层>" '
               '--report-dir "<本次运行目录>"')
    facilities.add_argument('--input-db', required=True,
                            help='已定版空间库 .mdb 路径（只读输入；严禁与输出同路径）')
    facilities.add_argument('--report-dir', required=True)
    facilities.add_argument('--output-mdb', default=None, help='与 --output-db 二选一')
    facilities.add_argument('--output-db', default=None)
    facilities.add_argument('--ggjcssd-source', default=None,
                            help='与 --ghggjcssd-source 至少传其一')
    facilities.add_argument('--ghggjcssd-source', default=None)
    facilities.add_argument('--village-code', default=None)
    facilities.add_argument('--rules', default=None)
    facilities.add_argument('--arcgis-python', default=None)
    facilities.add_argument('--timeout', type=int, default=3600)
    return parser


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(_normalize_argv(argv))
    if args.timeout < 1:
        parser.error('timeout must be positive')
    if args.action == 'chain':
        if args.jqdltb_fc and not args.baseline:
            args.baseline = args.jqdltb_fc
        missing = [name for name in ('baseline',) if not getattr(args, name)]
        if not (args.output_mdb or args.output_db):
            missing.append('output_mdb')
        if missing:
            parser.error('chain 需要参数: %s' % ', '.join('--' + name.replace('_', '-')
                                                       for name in missing))
    if args.action in ('db', 'facilities') and not (args.output_mdb or args.output_db):
        parser.error('%s 需要参数: --output-mdb / --output-db' % args.action)
    handler = {'classify': run_classify, 'dissolve': run_dissolve,
               'survey-area': run_survey_area, 'db': run_db,
               'facilities': run_facilities, 'chain': run_chain}[args.action]
    try:
        return handler(args)
    except host_env.Blocked as exc:
        return fail_outcome(_blocked_outcome(exc), args.action)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return fail_outcome(_exception_outcome(_target_of(args)), args.action)


if __name__ == '__main__':
    sys.exit(main())
