#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cungui draft —— 工作底稿流水线 (T05 → T06 → T07 → T08) 与五个单步动作。

无人值守时跑默认串联; 设计人员需要在中间插入人工判断时, 跑单步动作并在
ArcMap 里改完再继续。两种用法驱动的是同一批底层脚本, 本文件只做参数归集、
退出码映射与一个 <= 20 行的结果块, 不复制任何业务规则:

  cungui draft chain            T05 → T06 → T07 → T08 四步顺跑 (省略 chain 仍兼容)
  cungui draft t05-init         只跑 T05 (复制三调底稿并加字段)
  cungui draft names-convert    只跑 T06 转换 (可加 --placeholder-fallback)
  cungui draft names-check      只跑 T06 只读复检（只报事实，不拦后续步骤）
  cungui draft split            只跑 T07 (沿三区三线切分并打标)
  cungui draft plan-init        只跑 T08 (初始化规划字段)

每个子命令有自己的 --help 与示例；不写子命令而直接给选项时, 由前置兼容路由
自动导向 chain。

退出码严格五码 (0 成功 / 2 阻断 / 3 执行失败且确认未写 / 4 待人工裁决 /
5 写入未认证), 绝不出现 1。
串联与 names-convert 遇到 T06 检出 `JQDLMC='待定'` 或一级类占位时退 4, 结果块只给
**条数类计数**（待定图斑数、源地类类别数、占位图斑数）, 源地类原值一律不进终端、
结果块与 `_agent/`, 只落 `<report_dir>/_private/` 下的私有清单并经
`human_open_paths` 转交设计人员自查。`names-check` 是只读复检, 检出待定同样照实
报计数, 但退 0、只给 `advisory: pending_remaining`: 复检不该新增一道硬门把本来能
做完的事拦在脚本这里。**退 0 不等于可以直接继续**, 两种停点的下一步不同, 结果块按
实际残留给不同的 `next_action`:

  * 还有真 `JQDLMC='待定'`(`pending_count > 0`): 必须先补。真待定会被 `split` /
    `plan-init` 的硬门拦下, 助手要暂停默认推进, 让人在 ArcMap 把 `JQDLMC` 补成合法
    现状地类并跑 `names-check`, 待定和占位均清零再继续。
  * 只剩一级类占位(`placeholder_pending_count > 0`): 默认暂停推进, 在 ArcMap 按
    实际用途手工细化现状地类后复检; 仅在整批适用、无需保留手改且用户确认时, 才从
    原 T05 整批重转已批来源 (`--placeholder-fallback`), 其他一级占位仍须手改。

坐标、面积、BSM、OBJECTID 一律不出现在终端。

--input-manifest 四个固定角色键名 (每项只含非空字符串 version 与 confirmedAt):
  t06Draft, permanentBasicFarmland, ecologicalRedline, urbanDevelopmentBoundary
--work-dir / --output-gdb / --report-dir 必须是互不嵌套的同级独立路径;
底层步报告与私有清单落在 `<report_dir>/_private/`, 公开结果信封落
`<report_dir>/_agent/result.json`。
"""
import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import build_io
import convert_third_survey_names as t06
import fs_publish
import host_env
import initialize_planning_fields as t08
import initialize_third_survey_draft as t05
import overlay_boundary_flags as t07
import result_block
import run_base_draft_pipeline as chain
import t06_rules

SUBCOMMANDS = ('chain', 't05-init', 'names-convert', 'names-check', 'split',
               'plan-init')
PRIVATE_DIR_NAME = '_private'
PENDING_PRIVATE_NAME = 'draft_t06_pending.json'
# 本次命令的最终发布目标 (`--output-gdb` / `--output-mdb`), 由 `dispatch` 置位。
# 失败出口据此把「目标已出现在磁盘上」判成写入未认证（5/unknown）, 而不是零写（3/no）。
TARGET = {'path': None}


def _target_exists():
    """发布目标现在是否在磁盘上; 核不了按「已出现」处理（不假设没写）。"""
    path = TARGET['path']
    if not path:
        return False
    try:
        return Path(path).exists()
    except OSError:
        return True


def _normalize_argv(argv):
    """省略子命令的旧写法前置补 chain; 其余原样交给解析器。"""
    tokens = list(sys.argv[1:] if argv is None else argv)
    if (tokens and tokens[0].startswith('-')
            and tokens[0] not in ('-h', '--help', '--')):
        return ['chain'] + tokens
    return tokens



def format_pending_sources(pending_sources):
    """{源DLMC: 条数} → 完整明细列表（条数降序、同条数按名称）; 只写私有文件。

    明细原值只落 `<report_dir>/_private/draft_t06_pending.json`, 绝不上屏、绝不进
    结果块与 `_agent/`。这里不截断名称: 私有文件要准确记录源地类名与
    条数, 供设计人员自查。
    """
    items = []
    for raw_name, count in (pending_sources or {}).items():
        clean = re.sub(r'[\r\n\t]+', ' ', str(raw_name)).strip() or '<空值>'
        try:
            value = int(count)
        except (TypeError, ValueError):
            value = 0
        items.append((clean, value))
    items.sort(key=lambda kv: (-kv[1], kv[0]))
    return [{'source_dlmc': name, 'count': count} for name, count in items]


def _guard_write_locations(action, report_dir, sources, write_paths=()):
    """必须在 `_underlying_report_arg()` 创建 `<report_dir>/_private` 之前调用。

    写目标位于来源容器或仓库内（含目录联接/符号链接解析后的真实路径），或来源
    容器无法识别时，直接以 `run_dir=None` 阻断，确保零建目录、零写 `result.json`。
    """
    try:
        containers = [fs_publish.source_container(host_env.as_host_path(src))
                      for src in sources]
        targets = []
        for path in (report_dir, *write_paths):
            host_path = host_env.as_host_path(path)
            targets.extend((host_path, host_path.parent))
        build_io.guard_writes(targets, containers)
    except host_env.Blocked as exc:
        return emit(
            2, result_block.CODE_PREFLIGHT, run_dir=None,
            subcommand=action, written='no', failed_step=action,
            summary='%s 开工前提不满足，未启动 worker、未写任何文件' % action,
            next_action='前提未通过（%s）；请将报告与输出改到仓库与来源数据之外的'
                        '独立盘符绝对路径（来源须为 .gdb/.mdb/.shp）后重跑' % exc)
    return None


def _private_report_dir(report_dir):
    """底层脚本 `--report-dir` 的取值: 父目录存在时建 `<report_dir>/_private` 并返回它。

    父目录不存在时返回 `None`: 调用方原样下传 `args.report_dir`, 不提前建目录, 让
    底层按前置退 `2`。
    """
    path = Path(report_dir)
    if not path.parent.is_dir():
        return None
    path.mkdir(parents=True, exist_ok=True)
    private = path / PRIVATE_DIR_NAME
    private.mkdir(parents=True, exist_ok=True)
    return private


def _underlying_report_arg(args, report_dir):
    """底层脚本实际收到的 `--report-dir` 取值。"""
    private = _private_report_dir(report_dir)
    return str(private) if private is not None else args.report_dir


def _emit_run_dir(report_dir):
    """公开信封落点: 运行目录已存在/已建时才传, 否则零新增写。"""
    return report_dir if report_dir.is_dir() else None


def bound_report(report_dir, prefix, report_id):
    """本次运行自己的私有报告: 按本次 UUID 精确读, 不按 mtime 或文件名猜。"""
    path = Path(report_dir) / PRIVATE_DIR_NAME / ('%s-%s.json' % (prefix, report_id))
    return path if path.is_file() else None


def load_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, AttributeError):
        return None


def run_underlying(func, argv, report_id=None):
    """调用底层 main(), 收走它的终端输出; 返回 (退出码, 它的文本)。

    底层脚本独立被调用时行为完全不变——这里只是把它当成库调用, 由结果块
    统一对外。`SystemExit` 也收成退出码, 不让 argparse 的用法错误绕过结果块。
    本次 UUID 只作为内部参数下传, 不加公开 flag。
    """
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            if report_id is None:
                code = func(argv)
            else:
                code = func(argv, report_id=report_id)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
    except Exception as exc:  # noqa: BLE001 - 五码契约不允许 traceback 带出退出码 1
        code = 3
        buffer.write('%s: %s' % (type(exc).__name__, exc))
    if code is None:
        code = 0
    return code, buffer.getvalue()


def emit(exit_code, code, run_dir=None, **keys):
    """出结果块并返回退出码 (result_block.emit 只返回块内各行)。

    传了 `run_dir` 时公开信封先原子落盘 `<run_dir>/_agent/result.json` 再打结果块;
    成功出口的信封写不成时按 `written` 分流改走执行失败出口
    (result_block.emit_with_fallback)。
    """
    return result_block.emit_with_fallback('draft', exit_code, code, run_dir=run_dir, **keys)


def failure_keys(report, subcommand, completed=(), failed_step=None):
    """阻断/异常出口共用的步骤和门禁信息，不带数据值。"""
    worker = (report or {}).get('worker') or {}
    failed_gates = worker.get('failedGates') or []
    keys = {'written': 'no'}
    keys['failed_step'] = failed_step or (report or {}).get('failedStep') or subcommand
    if failed_gates:
        keys['failed_gates'] = ','.join(str(gate) for gate in failed_gates)
    if completed:
        keys['completed_steps'] = ','.join(completed)
    return keys


def blocked_or_exec(action, code, report, report_path=None, completed=(),
                    failed_step=None, run_dir=None):
    """2 与 3 的统一出口: worker 报 FAIL 是数据/规则硬门 (gate), 其余是前提。

    `workerStatus == 'FAIL'` 排在 `code == 3` 之前判定: 底层脚本沿用历史惯例把
    门禁失败也记成 3, 只看数字会把"该改数据"说成"该查解释器"。发布失败与
    worker 崩溃的步报告里没有 `worker` 键或仍是 PASS, 因此仍落 3。

    `report_path` 是历史位置参数（外部调用方按位置传它）, 结果块早已不再带这条私有
    路径; 保留形参只为不打断既有位置调用, 不参与任何判定。
    """
    worker = (report or {}).get('worker') or {}
    is_gate = worker.get('workerStatus') == 'FAIL'
    keys = failure_keys(report, action, completed, failed_step)
    step = keys['failed_step']
    if is_gate:
        reason = host_env.safe_gate_reason(worker.get('error') or (report or {}).get('error'))
        keys['gate_reason'] = reason or host_env.UNKNOWN_GATE_REASON
        hint = ('按 gate_reason 核对并修正 %s 的输入后从该步骤重跑' % step if reason
                else '%s：%s' % (step, host_env.GATE_REVIEW_ACTION))
        if completed:
            hint += '；%s 已完成，不必重跑' % ','.join(completed)
        return emit(
            2, result_block.CODE_GATE, run_dir=run_dir,
            **dict(keys,
                   summary='%s 被数据/规则硬门阻断，最终产物未发布' % action,
                   next_action=hint))
    if code == 3:
        if _target_exists():
            # 底层崩在发布阶段且目标位置已经有东西: 写入状态无法确认。
            return emit(
                5, result_block.CODE_EXEC, run_dir=run_dir, **dict(
                    keys, written='unknown',
                    summary='%s 执行未完成，但发布目标位置已有产物，写入状态不明'
                            % action,
                    next_action='停止原调用并严禁重试；先按目标位置与过程目录核清现场，'
                                '人工确认后再决定'))
        return emit(
            3, result_block.CODE_EXEC, run_dir=run_dir, **dict(
                keys,
                summary='%s 执行未完成（子进程崩溃、超时或未产出结果），最终产物未发布'
                        % action,
                next_action='排查 ArcGIS 宿主环境或查看本地诊断后重跑同一命令'))
    return emit(
        2, result_block.CODE_PREFLIGHT, run_dir=run_dir, **dict(
            keys,
            summary='%s 开工前提不满足，未启动 worker、未写任何文件' % action,
            next_action='核对 --help 里的路径与参数前提（目录须已存在、产物不得已存在）后重跑'))


def pending_payload(report):
    """T06 私有报告里的脱敏停点信息; 报告缺失时给零值而不是猜。"""
    report = report or {}
    return {'pending_count': int(report.get('pendingCount') or 0),
            'placeholder_pending_count': int(report.get('placeholderPendingCount') or 0),
            'pending_sources': report.get('pendingSources') or {}}


def write_pending_private(report_dir, info):
    """未识别源地类原值清单原子写入 `<report_dir>/_private/draft_t06_pending.json`。"""
    payload = {'pending': format_pending_sources(info['pending_sources']),
               'pending_count': info['pending_count'],
               'placeholder_pending_count': info['placeholder_pending_count']}
    private = Path(report_dir) / PRIVATE_DIR_NAME
    path = private / PENDING_PRIVATE_NAME
    tmp = private / ('.%s.%d.tmp' % (PENDING_PRIVATE_NAME, os.getpid()))
    try:
        private.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n',
                       encoding='utf-8', newline='\n')
        os.replace(str(tmp), str(path))
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return None
    return path


def pending_facts(report, report_dir):
    """T06 的待定事实与计数; 人工停点与只读复检共用。源地类原值只进私有清单。"""
    info = pending_payload(report)
    class_count = len(info['pending_sources'])
    extra = {'pending_count': info['pending_count'],
             'pending_source_class_count': class_count,
             'placeholder_pending_count': info['placeholder_pending_count']}
    if info['pending_sources']:
        private_path = write_pending_private(report_dir, info)
        if private_path is not None:
            human = result_block.format_human_open_paths([private_path])
            if human:
                extra['human_open_paths'] = human
    return info, extra


def t06_pending_sql(t06_fc):
    """T06 `JQDLMC = '待定'` 定位式: 按 t06_fc 所在库选双方言, 附一次兜底说明。"""
    ident, dialect = host_env.sql_ident('JQDLMC', t06_fc)
    note = ('（%s）' % host_env.UNKNOWN_DIALECT_NOTE) if dialect == 'unknown' else ''
    return "%s = '待定'" % ident, note


T06_EVIDENCE_MISSING_SUMMARY = '本次私有报告未产出或待决明细不可用，待定和占位条数未知'
T06_EVIDENCE_MISSING_ACTION = '暂停默认推进，先核实本次结果，勿依据旧报告继续。'


def placeholder_choices():
    """一级类占位的统一处置说明；来源名单直取 T06 规则真源，避免文案与规则漂移。"""
    sources = '、'.join(sorted(t06_rules.load_placeholders()['fallbackSources']))
    return (
        '暂停默认推进。① 在 ArcMap 按实际用途手工细化当前底稿的现状地类，保存关闭后运行 '
        'cungui draft names-check。② 仅在整批适用、无需保留手改且用户确认时，用 '
        'cungui draft names-convert 的 --source-fc 指向原 T05，加 --placeholder-fallback，'
        '另指定新库和新报告目录。仅覆盖%s等已批来源，其他一级占位须按①处理。'
        '原 T06 人工编辑不会自动继承。' % sources)


def _t06_pending_action(t06_fc):
    """真待定的必改动作；独立于占位处置，不把兜底说成能解决真待定。"""
    expression, note = t06_pending_sql(t06_fc)
    return ('暂停默认推进：真待定会被下游硬门拦下。按属性选择 %s，在 ArcMap '
            '补填合法现状地类，保存关闭后运行 cungui draft names-check，'
            '待定和占位均清零再继续%s' % (expression, note))


def _t06_mixed_placeholder_note(count):
    return ('另有 %d 个图斑带一级类占位，本轮按①一并手改，②不能解决真待定。'
            % count)


def _pending_class_text(class_count):
    """计数类表述: 类别数未知（报告未产出）时只说待人工核对, 不编数。"""
    return '共 %d 类' % class_count if class_count else '明细待人工核对'


def t06_advisory_keys(report, report_dir, t06_fc):
    """names-check 的复检结论: 有待定就照实报, 但不退 4 把人挡在流程外。

    手工流程里设计人员补完就能往下走, 复检只替代"看一眼补全了没有";
    加一道硬门会让本来能手工做完的事在脚本这里失败, 那是脚本越界。

    `next_action` 按实际残留分:

    * 有真 `JQDLMC='待定'`(`pending_count > 0`): 只能先补。`split` / `plan-init`
      的硬门会拦住真待定, 所以这里绝不承诺"可直接继续"; 占位并存时只并列提醒
      本轮按①一并手改、②不能解决真待定。
    * 只剩一级类占位: 默认暂停推进, 按实际用途手工细化后复检; 只有整批适用且用户
      确认时才整批重转已批来源。
    * 底层退 4 但私有报告缺失或计数全空: 残留未知, 要求先核实本次结果。

    摘要只给条数类计数: 源地类原值在私有清单里, 经 `human_open_paths` 交人自查。
    """
    info, extra = pending_facts(report, report_dir)
    pending = info['pending_count']
    placeholder = info['placeholder_pending_count']
    class_count = len(info['pending_sources'])
    parts = []
    if pending > 0:
        parts.append('%d 个图斑的源地类未识别（%s）'
                     % (pending, _pending_class_text(class_count)))
    if placeholder > 0:
        parts.append('%d 个图斑带一级类占位' % placeholder)
    keys = {'subcommand': 'names-check', 'stage_complete': 'no', 'written': 'no',
            'advisory': 'pending_remaining'}
    if t06_fc:
        keys['t06_fc'] = str(t06_fc)
    keys.update(extra)
    if not parts:
        keys['summary'] = T06_EVIDENCE_MISSING_SUMMARY
        keys['next_action'] = T06_EVIDENCE_MISSING_ACTION
        return keys
    keys['summary'] = 'T06 复检：仍有 ' + '；'.join(parts)
    if pending > 0:
        action = _t06_pending_action(t06_fc)
        if placeholder > 0:
            action += (' ' + _t06_mixed_placeholder_note(placeholder) + ' '
                       + placeholder_choices())
        keys['next_action'] = action
    else:
        keys['next_action'] = placeholder_choices()
    return keys


def t06_stop_keys(subcommand, report, report_dir, written, t05_fc, t06_fc):
    """T06 人工停点的结果块键; 摘要只给条数类计数, 源地类原值在私有清单里。"""
    info, extra = pending_facts(report, report_dir)
    class_count = len(info['pending_sources'])
    keys = {'subcommand': subcommand, 'stage_complete': 'no', 'written': written}
    if t05_fc:
        keys['t05_fc'] = str(t05_fc)
    if t06_fc:
        keys['t06_fc'] = str(t06_fc)
    keys.update(extra)
    parts, actions = [], []
    if info['pending_count'] > 0:
        parts.append('T06 检出 %d 个图斑的源地类未识别（%s）'
                     % (info['pending_count'], _pending_class_text(class_count)))
        actions.append(_t06_pending_action(t06_fc))
    if info['placeholder_pending_count'] > 0:
        parts.append('%d 个图斑带一级类占位' % info['placeholder_pending_count'])
        action = placeholder_choices()
        if info['pending_count'] > 0:
            action = (_t06_mixed_placeholder_note(info['placeholder_pending_count'])
                      + ' ' + action)
        actions.append(action)
    if not parts:
        keys['summary'] = T06_EVIDENCE_MISSING_SUMMARY
        keys['next_action'] = T06_EVIDENCE_MISSING_ACTION
        return keys
    keys['summary'] = 'T06 停点：' + '；'.join(parts) + '，需人工处理'
    keys['next_action'] = ' '.join(actions)
    return keys


# ---------------------------------------------------------------------------
# 串联
# ---------------------------------------------------------------------------

def run_chain(args):
    report_dir = host_env.as_host_path(args.report_dir)
    blocked = _guard_write_locations(
        'chain', report_dir,
        (args.source_fc, args.permanent_basic_farmland,
         args.ecological_redline, args.urban_development_boundary),
        (args.output_gdb, args.work_dir))
    if blocked is not None:
        return blocked
    report_id = uuid.uuid4().hex
    argv = ['--source-fc', args.source_fc,
            '--permanent-basic-farmland', args.permanent_basic_farmland,
            '--ecological-redline', args.ecological_redline,
            '--urban-development-boundary', args.urban_development_boundary,
            '--input-manifest', args.input_manifest,
            '--work-dir', args.work_dir,
            '--output-gdb', args.output_gdb,
            '--output-feature-class', args.output_feature_class,
            '--report-dir', _underlying_report_arg(args, report_dir),
            '--timeout', str(args.timeout)]
    for flag, value in (('--source-version', args.source_version),
                        ('--source-confirmed-at', args.source_confirmed_at),
                        ('--arcgis-python', args.arcgis_python)):
        if value:
            argv.extend([flag, value])
    if args.placeholder_fallback:
        argv.append('--placeholder-fallback')
    code, _text = run_underlying(chain.main, argv, report_id)
    report_path = bound_report(report_dir, 'pipeline', report_id)
    report = load_json(report_path) if report_path else None
    run_dir = _emit_run_dir(report_dir)
    if code == 4:
        t06_fc = t05_fc = None
        t06_report = None
        for step in (report or {}).get('steps') or []:
            if step.get('id') == 't06':
                t06_fc = str(Path(step['output']) / 't06_draft') if step.get('output') else None
                t06_report = load_json(Path(step['report'])) if step.get('report') else None
            if step.get('id') == 't05' and step.get('output'):
                t05_fc = str(Path(step['output']) / 't05_draft')
        keys = t06_stop_keys('chain', t06_report, report_dir, 'yes', t05_fc, t06_fc)
        # The chain stops before T07/T08; say so instead of letting the draft
        # read as a finished pipeline.
        return emit(4, result_block.CODE_DECISION, run_dir=run_dir, **keys)
    if code != 0:
        step_id, step_report = blocked_step_report(report)
        return blocked_or_exec('chain', code, step_report,
                               completed=completed_steps_of(report),
                               failed_step=step_id, run_dir=run_dir)
    work_dir = host_env.as_host_path(args.work_dir)
    output = Path(args.output_gdb) / args.output_feature_class
    return emit(
        0, result_block.CODE_NONE, run_dir=run_dir,
        subcommand='chain', stage_complete='yes', written='yes',
        t06_fc=str(work_dir / 't06.gdb' / 't06_draft'),
        output_path=str(output),
        summary='T05→T08 四步全部通过，底稿已发布（T08 产物仅供设计人员继续编辑）',
        next_action='把 output_path 复制出设计工作稿，交设计人员在 ArcMap 编辑 GHDLMC、规划调整、SSBJLX；'
                    '不要改 JQDLMC 和三线的「是/否」标记；'
                    't06_fc 是只读基期母本（后续 cungui build --baseline 的唯一来源），不要就地修改')


def blocked_step_report(report):
    """串联里失败那一步自己的私有报告; 门禁代号只在它里面, 不在串联摘要里。"""
    for step in (report or {}).get('steps') or []:
        if step.get('status') == 'BLOCKED':
            return str(step.get('id')), (load_json(Path(step['report']))
                                         if step.get('report') else None)
    return None, None


def completed_steps_of(report):
    done = []
    for step in (report or {}).get('steps') or []:
        if step.get('status') and step.get('status') not in ('NOT_EXECUTED', 'BLOCKED'):
            done.append(str(step.get('id')))
    return done


# ---------------------------------------------------------------------------
# 单步
# ---------------------------------------------------------------------------

def run_t05_init(args):
    report_dir = host_env.as_host_path(args.report_dir)
    blocked = _guard_write_locations(
        't05-init', report_dir, (args.source_fc,), (args.output_gdb,))
    if blocked is not None:
        return blocked
    report_id = uuid.uuid4().hex
    argv = ['--source-fc', args.source_fc, '--output-gdb', args.output_gdb,
            '--output-feature-class', args.output_feature_class,
            '--report-dir', _underlying_report_arg(args, report_dir),
            '--timeout', str(args.timeout)]
    if args.arcgis_python:
        argv.extend(['--arcgis-python', args.arcgis_python])
    code, _text = run_underlying(t05.main, argv, report_id)
    report_path = bound_report(report_dir, 't05', report_id)
    report = load_json(report_path) if report_path else None
    run_dir = _emit_run_dir(report_dir)
    if code != 0:
        return blocked_or_exec('t05-init', code, report, run_dir=run_dir)
    return emit(
        0, result_block.CODE_NONE, run_dir=run_dir,
        subcommand='t05-init', stage_complete='yes', written='yes',
        output_path=str(Path(args.output_gdb) / args.output_feature_class),
        summary='T05 已复制三调底稿并补齐八个 T02 字段',
        next_action='以该产物作为 cungui draft names-convert 的 --source-fc')


def run_names(args, mode):
    action = 'names-convert' if mode == 'convert' else 'names-check'
    report_dir = host_env.as_host_path(args.report_dir)
    write_paths = (args.output_gdb,) if mode == 'convert' else ()
    blocked = _guard_write_locations(
        action, report_dir, (args.source_fc,), write_paths)
    if blocked is not None:
        return blocked
    report_id = uuid.uuid4().hex
    argv = [mode, '--source-fc', args.source_fc,
            '--report-dir', _underlying_report_arg(args, report_dir),
            '--timeout', str(args.timeout)]
    if mode == 'convert':
        argv.extend(['--output-gdb', args.output_gdb,
                     '--output-feature-class', args.output_feature_class])
        if args.placeholder_fallback:
            argv.append('--placeholder-fallback')
    if args.arcgis_python:
        argv.extend(['--arcgis-python', args.arcgis_python])
    code, _text = run_underlying(t06.main, argv, report_id)
    report_path = bound_report(report_dir, 't06', report_id)
    report = load_json(report_path) if report_path else None
    run_dir = _emit_run_dir(report_dir)
    written = 'yes' if mode == 'convert' else 'no'
    t06_fc = (str(Path(args.output_gdb) / args.output_feature_class)
              if mode == 'convert' else str(host_env.as_host_path(args.source_fc)))
    if code == 4 and mode == 'check':
        # 只读复检不是门禁: 有待定就报事实, 不把"手工能接着干"的流程拦下。
        keys = t06_advisory_keys(report, report_dir, t06_fc)
        return emit(0, result_block.CODE_NONE, run_dir=run_dir, **keys)
    if code == 4:
        t05_fc = str(host_env.as_host_path(args.source_fc)) if mode == 'convert' else None
        keys = t06_stop_keys(action, report, report_dir, written, t05_fc, t06_fc)
        return emit(4, result_block.CODE_DECISION, run_dir=run_dir, **keys)
    if code != 0:
        return blocked_or_exec(action, code, report, run_dir=run_dir)
    keys = {'subcommand': action, 'stage_complete': 'yes', 'written': written}
    if mode == 'convert':
        keys['output_path'] = str(Path(args.output_gdb) / args.output_feature_class)
        keys['summary'] = 'T06 名词转换通过（无待定地类），新底稿已发布'
        keys['next_action'] = '以新底稿作为 cungui draft split 的 --source-fc'
    else:
        keys['advisory'] = 'none'
        keys['summary'] = 'T06 复检通过：当前底稿没有待定地类或一级类占位'
        keys['next_action'] = '继续运行 cungui draft split，再运行 cungui draft plan-init'
    return emit(0, result_block.CODE_NONE, run_dir=run_dir, **keys)


def run_split(args):
    report_dir = host_env.as_host_path(args.report_dir)
    blocked = _guard_write_locations(
        'split', report_dir,
        (args.source_fc, args.permanent_basic_farmland,
         args.ecological_redline, args.urban_development_boundary),
        (args.output_gdb,))
    if blocked is not None:
        return blocked
    report_id = uuid.uuid4().hex
    argv = ['--source-fc', args.source_fc,
            '--permanent-basic-farmland', args.permanent_basic_farmland,
            '--ecological-redline', args.ecological_redline,
            '--urban-development-boundary', args.urban_development_boundary,
            '--input-manifest', args.input_manifest,
            '--output-gdb', args.output_gdb,
            '--output-feature-class', args.output_feature_class,
            '--report-dir', _underlying_report_arg(args, report_dir),
            '--timeout', str(args.timeout)]
    if args.arcgis_python:
        argv.extend(['--arcgis-python', args.arcgis_python])
    code, _text = run_underlying(t07.main, argv, report_id)
    report_path = bound_report(report_dir, 't07', report_id)
    report = load_json(report_path) if report_path else None
    run_dir = _emit_run_dir(report_dir)
    if code != 0:
        return blocked_or_exec('split', code, report, run_dir=run_dir)
    return emit(
        0, result_block.CODE_NONE, run_dir=run_dir,
        subcommand='split', stage_complete='yes', written='yes',
        output_path=str(Path(args.output_gdb) / args.output_feature_class),
        summary='T07 已沿三区三线切分并写入切分标识',
        next_action='以该产物作为 cungui draft plan-init 的 --source-fc')


def run_plan_init(args):
    report_dir = host_env.as_host_path(args.report_dir)
    blocked = _guard_write_locations(
        'plan-init', report_dir, (args.source_fc,), (args.output_gdb,))
    if blocked is not None:
        return blocked
    report_id = uuid.uuid4().hex
    argv = ['--source-fc', args.source_fc, '--output-gdb', args.output_gdb,
            '--output-feature-class', args.output_feature_class,
            '--report-dir', _underlying_report_arg(args, report_dir),
            '--timeout', str(args.timeout)]
    for flag, value in (('--t07-report', args.t07_report),
                        ('--source-version', args.source_version),
                        ('--source-confirmed-at', args.source_confirmed_at),
                        ('--arcgis-python', args.arcgis_python)):
        if value:
            argv.extend([flag, value])
    code, _text = run_underlying(t08.main, argv, report_id)
    report_path = bound_report(report_dir, 't08', report_id)
    report = load_json(report_path) if report_path else None
    run_dir = _emit_run_dir(report_dir)
    if code != 0:
        return blocked_or_exec('plan-init', code, report, run_dir=run_dir)
    return emit(
        0, result_block.CODE_NONE, run_dir=run_dir,
        subcommand='plan-init', stage_complete='yes', written='yes',
        output_path=str(Path(args.output_gdb) / args.output_feature_class),
        summary='T08 已初始化规划字段；产物是供设计人员编辑的底稿，不含任何审批',
        next_action='把 output_path 复制出设计工作稿交设计人员在 ArcMap 编辑')


def dispatch(args, parser):
    """按子命令分派; 必填项与默认值已由各子解析器保证。"""
    TARGET['path'] = (getattr(args, 'output_gdb', None)
                      or getattr(args, 'output_mdb', None))
    if args.action == 'chain':
        return run_chain(args)
    if args.action == 't05-init':
        return run_t05_init(args)
    if args.action == 'names-convert':
        return run_names(args, 'convert')
    if args.action == 'names-check':
        return run_names(args, 'check')
    if args.action == 'split':
        return run_split(args)
    return run_plan_init(args)


def build_parser():
    parser = argparse.ArgumentParser(
        prog='cungui draft', description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        epilog='不写子命令时兼容路由至 chain（T05→T06→T07→T08 四步串联）；'
               '子命令：%s。\n'
               '查看单步选项：cungui draft <子命令> --help。\n'
               '示例:\n'
               '  cungui draft chain --source-fc "<三调源要素类>" '
               '--permanent-basic-farmland "<永久基本农田>" '
               '--ecological-redline "<生态保护红线>" '
               '--urban-development-boundary "<城镇开发边界>" '
               '--input-manifest "<版本清单.json>" --work-dir "<新建过程目录>" '
               '--output-gdb "<新T08.gdb>" --report-dir "<本次运行目录>"'
               % ' / '.join(SUBCOMMANDS))
    sub = parser.add_subparsers(
        dest='action', metavar='{%s}' % ','.join(SUBCOMMANDS))
    sub.required = True

    chain = sub.add_parser(
        'chain', prog='cungui draft chain', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='T05→T06→T07→T08 四步串联生成工作底稿（兼容省略子命令写法）',
        epilog='示例:\n'
               '  cungui draft chain --source-fc "<三调源要素类>" '
               '--permanent-basic-farmland "<永久基本农田>" '
               '--ecological-redline "<生态保护红线>" '
               '--urban-development-boundary "<城镇开发边界>" '
               '--input-manifest "<版本清单.json>" --work-dir "<新建过程目录>" '
               '--output-gdb "<新T08.gdb>" --report-dir "<本次运行目录>"')
    chain.add_argument('--source-fc', required=True,
                       help='三调源要素类路径（T05 输入，只读来源；'
                            '区别于设计稿 --design-fc 与母本 --baseline）')
    chain.add_argument('--permanent-basic-farmland', required=True)
    chain.add_argument('--ecological-redline', required=True)
    chain.add_argument('--urban-development-boundary', required=True)
    chain.add_argument('--input-manifest', required=True)
    chain.add_argument('--work-dir', required=True,
                       help='串联过程目录（须尚不存在，存放 T05-T07 中间产物）')
    chain.add_argument('--output-gdb', required=True,
                       help='最终 T08 底稿输出 .gdb 路径（须尚不存在）')
    chain.add_argument('--report-dir', required=True,
                       help='本次运行报告目录（父目录须已存在）')
    chain.add_argument('--output-feature-class', default='t08_draft')
    chain.add_argument('--source-version', default=None)
    chain.add_argument('--source-confirmed-at', default=None)
    chain.add_argument('--placeholder-fallback', action='store_true',
                       help='经用户确认后从 T05 整批重转已批来源，不继承旧 T06 手工编辑')
    chain.add_argument('--arcgis-python', default=None)
    chain.add_argument('--timeout', type=int, default=3600)

    t05_init = sub.add_parser(
        't05-init', prog='cungui draft t05-init', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T05：复制三调底稿并补齐八个 T02 字段',
        epilog='示例:\n'
               '  cungui draft t05-init --source-fc "<三调源要素类>" '
               '--output-gdb "<新T05.gdb>" --report-dir "<本次运行目录>"')
    t05_init.add_argument('--source-fc', required=True,
                          help='三调源要素类路径（T05 输入，只读来源）')
    t05_init.add_argument('--output-gdb', required=True)
    t05_init.add_argument('--report-dir', required=True)
    t05_init.add_argument('--output-feature-class', default='t05_draft')
    t05_init.add_argument('--arcgis-python', default=None)
    t05_init.add_argument('--timeout', type=int, default=3600)

    names_convert = sub.add_parser(
        'names-convert', prog='cungui draft names-convert', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T06 转换：三调地类转村规现状地类（可选 --placeholder-fallback）',
        epilog='示例:\n'
               '  cungui draft names-convert --source-fc "<T05.gdb内的t05_draft>" '
               '--output-gdb "<新T06.gdb>" --report-dir "<本次运行目录>"')
    names_convert.add_argument('--source-fc', required=True,
                               help='T05 底稿要素类路径（如 <work_dir>\\t05.gdb\\t05_draft）')
    names_convert.add_argument('--output-gdb', required=True)
    names_convert.add_argument('--report-dir', required=True)
    names_convert.add_argument('--output-feature-class', default='t06_draft')
    names_convert.add_argument('--placeholder-fallback', action='store_true',
                               help='经用户确认后从 T05 整批重转已批来源，不继承旧 T06 '
                                    '手工编辑')
    names_convert.add_argument('--arcgis-python', default=None)
    names_convert.add_argument('--timeout', type=int, default=3600)

    names_check = sub.add_parser(
        'names-check', prog='cungui draft names-check', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T06 只读复检：核对 JQDLMC 待定与一级类占位条数（不写库）',
        epilog='示例:\n'
               '  cungui draft names-check --source-fc "<T06.gdb内的t06_draft>" '
               '--report-dir "<本次运行目录>"')
    names_check.add_argument('--source-fc', required=True,
                             help='待只读复检的 T06 底稿要素类路径'
                                  '（如 ...\\t06.gdb\\t06_draft）')
    names_check.add_argument('--report-dir', required=True)
    names_check.add_argument('--arcgis-python', default=None)
    names_check.add_argument('--timeout', type=int, default=3600)

    split = sub.add_parser(
        'split', prog='cungui draft split', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T07：沿三区三线切分已清零真待定的 T06 底稿并打标',
        epilog='示例:\n'
               '  cungui draft split --source-fc "<T06.gdb内的t06_draft>" '
               '--permanent-basic-farmland "<永久基本农田>" '
               '--ecological-redline "<生态保护红线>" '
               '--urban-development-boundary "<城镇开发边界>" '
               '--input-manifest "<版本清单.json>" --output-gdb "<新T07.gdb>" '
               '--report-dir "<本次运行目录>"')
    split.add_argument('--source-fc', required=True,
                       help='已清零真待定的 T06 底稿要素类路径（如 ...\\t06.gdb\\t06_draft）')
    split.add_argument('--permanent-basic-farmland', required=True)
    split.add_argument('--ecological-redline', required=True)
    split.add_argument('--urban-development-boundary', required=True)
    split.add_argument('--input-manifest', required=True)
    split.add_argument('--output-gdb', required=True)
    split.add_argument('--report-dir', required=True)
    split.add_argument('--output-feature-class', default='t07_draft')
    split.add_argument('--arcgis-python', default=None)
    split.add_argument('--timeout', type=int, default=3600)

    plan_init = sub.add_parser(
        'plan-init', prog='cungui draft plan-init', allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help='单步 T08：从 T07 切分产物初始化规划编辑字段',
        epilog='示例:\n'
               '  cungui draft plan-init --source-fc "<T07.gdb内的t07_draft>" '
               '--output-gdb "<新T08.gdb>" --report-dir "<本次运行目录>"')
    plan_init.add_argument('--source-fc', required=True,
                           help='T07 切分产物要素类路径（如 ...\\t07.gdb\\t07_draft）')
    plan_init.add_argument('--output-gdb', required=True)
    plan_init.add_argument('--report-dir', required=True)
    plan_init.add_argument('--output-feature-class', default='t08_draft')
    plan_init.add_argument('--t07-report', default=None,
                           help='选填：前序 T07 运行报告路径')
    plan_init.add_argument('--source-version', default=None)
    plan_init.add_argument('--source-confirmed-at', default=None)
    plan_init.add_argument('--arcgis-python', default=None)
    plan_init.add_argument('--timeout', type=int, default=3600)
    return parser


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(_normalize_argv(argv))
    if args.timeout < 1:
        parser.error('timeout must be positive')
    # 相对路径在业务层的 as_host_path 上撞墙: 收到这里退 2 并说清怎么改,
    # 不让 traceback 带出五码之外的退码 1。入口不做路径归一化。
    try:
        return dispatch(args, parser)
    except host_env.Blocked as exc:
        return emit(2, result_block.CODE_PREFLIGHT,
                    subcommand=args.action, written='no',
                    summary='开工前提不满足，未启动 worker、未写任何文件',
                    next_action='前提未通过（%s）；路径一律写盘符绝对路径（如 D:\\项目\\...）或 UNC，'
                                '改好后重跑' % exc)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        if _target_exists():
            return emit(5, result_block.CODE_EXEC,
                        subcommand=args.action, written='unknown',
                        summary='执行未完成（%s），但发布目标位置已有产物，写入状态不明'
                                % type(exc).__name__,
                        next_action='停止原调用并严禁重试；先按目标位置核清现场，人工确认后再决定')
        return emit(3, result_block.CODE_EXEC,
                    subcommand=args.action, written='no',
                    summary='执行未完成（%s）' % type(exc).__name__,
                    next_action='排查 ArcGIS 宿主环境或查看本地诊断后重跑同一命令')



if __name__ == '__main__':
    sys.exit(main())
