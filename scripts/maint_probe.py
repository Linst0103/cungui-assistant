#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cungui maint-probe —— 动态维护的原位置守恒探测 (SC-19, 双库只读)。

设计人员改完工作副本、或在 S5 后对 `.mdb` 做微调回退之后, 需要对照某个指定参照
回答一个只读问题: 永久基本农田 (0202)、生态保护红线 (0102) 有没有被覆盖、缩小或
挪位置, 「留白用地 + SSBJLX=Z」有没有压到三线上。结论只在「这两个库、这三条」的
比较范围内成立: 它**不是** `clean` 的前置, 也不放行下游任何一步。

    cungui maint-probe --baseline-db <已备案原库.mdb> --village-db <改后副本.mdb>
                       [--report-dir <私有目录>] [--arcgis-python ...] [--timeout 600]

两个库都只读: 先把它们复制进纯 ASCII 暂存目录再交给 32 位 ArcPy, 运行后复核
原文件 SHA-256 未变。判据直接复用 `arcpy_spatial_ops.sc19_detail` (同一份实现, 不重造几何
轮子)。面积数值只写私有报告, 终端只出布尔事实与结论——账面面积差 `shortfall`
只记事实、不阻断, 结果块会明确写出来, 免得读成「毫无差异」。

退出码四态: 0 通过 / 2 阻断 (前提不满足, 或候选库里检出三处差异之一) / 3 执行失败
/ 4 不产生 (本命令没有人工裁决停点)。退 2 只说明「这两个库在这三条上有差异」,
不判定差异是否合法——那要人拿定位条件去核。
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import host_env
import result_block

#: 差异键 → 一句只讲事实的话（不下「违规」定性, 也不替人判该改回哪一版）。
DIFF_LABEL = {
    'lost_0202': u'永久基本农田（0202）原位置几何有变化',
    'lost_0102': u'生态保护红线（0102）原位置几何有变化',
    'blank_z_overlap': u'标 Z 的留白用地压占三线',
}

#: 私有报告唯一落点 `<report_dir>/_private/`（面积等数值只写这里）。
PRIVATE_DIR_NAME = '_private'


def _field_sql(field, location):
    quoted, dialect = host_env.sql_ident(field, location)
    return quoted, dialect


def violation_hints(violated, baseline, village):
    """按**实际库**各自的方言给 ArcMap 定位式; 同时说明这只是对比候选定位。"""
    hints, unknown = [], False
    for key in violated:
        if key in ('lost_0202', 'lost_0102'):
            code = '0202' if key == 'lost_0202' else '0102'
            base_ident, base_dialect = _field_sql('GKBJLXDM', baseline)
            vill_ident, vill_dialect = _field_sql('GKBJLXDM', village)
            unknown = unknown or 'unknown' in (base_dialect, vill_dialect)
            expression = "%s = '%s'" % (base_ident, code)
            if base_ident == vill_ident:
                hints.append('--baseline-db 与 --village-db 的 GKBJ 同方言，均按 %s 定位'
                             % expression)
            else:
                hints.append('--baseline-db 的 GKBJ 按 %s 定位；--village-db 的 GKBJ 按 %s 定位'
                             % (expression, "%s = '%s'" % (vill_ident, code)))
        elif key == 'blank_z_overlap':
            ghdlmc, d1 = _field_sql('GHDLMC', village)
            ssbjlx, d2 = _field_sql('SSBJLX', village)
            unknown = unknown or 'unknown' in (d1, d2)
            hints.append('--village-db 的 GHDLTB 按 %s = \'留白用地\' AND %s = \'Z\' 定位'
                         % (ghdlmc, ssbjlx))
    text = u'；'.join(hints) + u'。这些只是对比候选的定位条件，SQL 本身不足以判几何变化或压占。'
    if unknown:
        text += u'（%s）' % host_env.UNKNOWN_DIALECT_NOTE
    return text
WORKER = Path(__file__).with_name('arcpy_maint_probe.py')
WORKER_EXTRA = tuple(Path(__file__).with_name(name) for name in (
    'arcpy_spatial_ops.py', 'sliver_rules.py', 'sliver_plan.py',
    'review_geometry.py', 'review_decisions.py'))
AREA_TOLERANCE = 1e-6
ROOT = Path(__file__).resolve().parent.parent


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def emit(exit_code, code, run_dir=None, **keys):
    """出结果块并返回退出码; 传了 `run_dir` 时公开信封先原子落盘再打结果块。

    成功出口的信封写不成时按 `written` 分流改走执行失败出口
    (result_block.emit_with_fallback)。
    """
    return result_block.emit_with_fallback('maint-probe', exit_code, code, run_dir=run_dir, **keys)


def preflight(args):
    baseline = host_env.as_host_path(args.baseline_db)
    village = host_env.as_host_path(args.village_db)
    for label, path in (('--baseline-db', baseline), ('--village-db', village)):
        if path.suffix.lower() != '.mdb' or not path.is_file():
            raise host_env.Blocked('%s must be an existing .mdb file' % label)
    same = False
    try:
        same = os.path.samefile(str(baseline), str(village))
    except OSError:
        same = host_env.same_path(baseline, village)
    if same or host_env.same_path(baseline, village):
        raise host_env.Blocked('--baseline-db and --village-db are the same file; '
                               'copy an independent working copy before editing')
    for path in (baseline, village):
        lock = path.with_suffix('.ldb')
        if lock.exists():
            raise host_env.Blocked('The database is locked (%s exists); save and '
                                   'close ArcMap/Access first' % lock.name)
    report_dir = host_env.as_host_path(args.report_dir) if args.report_dir else None
    if report_dir is not None and host_env.inside(report_dir, ROOT):
        raise host_env.Blocked('--report-dir 必须在仓库外（报告含面积数值）')
    if report_dir is not None and not report_dir.parent.is_dir():
        raise host_env.Blocked('Report parent directory must exist')
    python = host_env.as_host_path(
        host_env.resolve_arcgis_python(getattr(args, 'arcgis_python', None)))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    scratch = host_env.ascii_scratch()
    return {'baseline': baseline, 'village': village, 'reportDir': report_dir,
            'python': python, 'scratch': scratch}


def launch(cmd, cwd, timeout):
    # 每尝试的两份输入副本与 scratch 由 run() 准备; 这里只跑一次, 崩溃重试
    # 由 run() 用全新尝试目录做, 不在第一轮未认证的 scratch 上继续加工。
    proc, _ = host_env.run_arcpy(
        lambda _attempt: cmd, phase='commit_publish', timeout=timeout,
        ascii_temp=True, attempt_parent=Path(cwd), merge_stderr=True)
    return proc


def judge(sc19):
    """把 sc19_detail 的事实压成四个布尔结论; 面积一个都不外传。"""
    protected = (sc19 or {}).get('protected') or {}
    lost_yongnong = bool((protected.get('0202') or {}).get('moved'))
    lost_redline = bool((protected.get('0102') or {}).get('moved'))
    blank = ((sc19 or {}).get('blankOverlap') or {}).get('union') or 0.0
    blank_overlap = float(blank) > AREA_TOLERANCE
    shortfall = bool((protected.get('0202') or {}).get('shrunk')
                     or (protected.get('0102') or {}).get('shrunk'))
    return {'lost_0202': lost_yongnong, 'lost_0102': lost_redline,
            'blank_z_overlap': blank_overlap, 'shortfall_noted': shortfall,
            'pass': not (lost_yongnong or lost_redline or blank_overlap)}


def yes_no(value):
    return 'yes' if value else 'no'


def write_report(report_dir, worker_result, verdict):
    """私有报告: 面积等数值只落 `<report_dir>/_private/`, 终端与结果块不出。

    失败时也写, 带 worker 结论。未传 `--report-dir` 时不写任何文件。
    """
    if report_dir is None:
        return None
    worker = worker_result if isinstance(worker_result, dict) else {}
    private_dir = report_dir / PRIVATE_DIR_NAME
    private_dir.mkdir(parents=True, exist_ok=True)
    report = private_dir / ('maint_probe_%s.json' % uuid.uuid4().hex)
    report.write_text(json.dumps({
        'sc19': worker.get('sc19') or {},
        'counts': worker.get('counts') or {},
        'environment': worker.get('environment') or {},
        'verdict': verdict,
        'worker': {'workerStatus': worker.get('workerStatus'),
                   'error': worker.get('error')},
    }, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def run(args):
    paths = preflight(args)
    before = dict((label, (path.stat().st_size, sha256_of(path)))
                  for label, path in (('baseline', paths['baseline']),
                                      ('village', paths['village'])))
    run_dir = Path(tempfile.mkdtemp(prefix='maintprobe-', dir=str(paths['scratch'])))
    worker_result = None
    result_path = run_dir / 'result.json'
    attempt = run_dir
    proc = None
    try:
        for index in range(2):
            attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=str(run_dir)))
            baseline_copy = attempt / 'baseline.mdb'
            village_copy = attempt / 'village.mdb'
            shutil.copyfile(str(paths['baseline']), str(baseline_copy))
            shutil.copyfile(str(paths['village']), str(village_copy))
            result_path = attempt / 'result.json'
            job = {'baselineMdb': str(baseline_copy),
                   'villageMdb': str(village_copy),
                   'scratchGdb': str(attempt / 'probe_scratch.gdb'),
                   'result': host_env.host_path(result_path)}
            job_path = attempt / 'job.json'
            job_path.write_text(json.dumps(job, ensure_ascii=False),
                                encoding='utf-8')
            worker = attempt / 'worker.py'
            shutil.copyfile(str(WORKER), str(worker))
            for extra in WORKER_EXTRA:
                shutil.copyfile(str(extra), str(attempt / extra.name))
            proc = launch([str(paths['python']), host_env.host_path(worker),
                           host_env.host_path(job_path)], str(attempt),
                          args.timeout)
            (attempt / 'worker.log').write_bytes(proc.stdout)
            crashed = ((proc.returncode & 0xFFFFFFFF) == host_env.CRASH_EXIT)
            if not crashed or index == 1:
                break
        # 最后尝试的证据接回历史诊断目录; PASS 时 finally 会整体删掉。
        if result_path.is_file():
            shutil.copyfile(str(result_path), str(run_dir / 'result.json'))
        shutil.copyfile(str(attempt / 'worker.log'), str(run_dir / 'worker.log'))
        if not result_path.is_file():
            rc_u32 = proc.returncode & 0xFFFFFFFF
            (run_dir / 'worker_exit.json').write_text(
                json.dumps({'returncode': proc.returncode,
                            'returncodeHex': '0x%08X' % rc_u32,
                            'stdoutBytes': len(proc.stdout)}, indent=2),
                encoding='utf-8')
            return emit(3, result_block.CODE_EXEC, run_dir=paths['reportDir'],
                        written='no',
                        summary='SC-19 探测未产出结果（子进程崩溃或超时，exit=%d / 0x%08X），未做任何写入'
                                % (proc.returncode, rc_u32),
                        next_action='排查 ArcGIS 宿主环境与图层前提后重跑；两个库均为只读')
        worker_result = json.loads(result_path.read_text(encoding='utf-8'))
        after = dict((label, (path.stat().st_size, sha256_of(path)))
                     for label, path in (('baseline', paths['baseline']),
                                         ('village', paths['village'])))
        if before != after:
            return emit(2, result_block.CODE_GATE, run_dir=paths['reportDir'],
                        written='no',
                        sc19_pass='no',
                        summary='两个输入库的字节发生变化；探测结果不可信，已停止',
                        next_action='关闭 ArcMap/Access 后重新复制副本再跑，原库不应被本命令改动')
        if not isinstance(worker_result, dict) or worker_result.get('workerStatus') != 'PASS':
            # worker 自报失败是前提不满足, 不是执行故障: 退 3 会让调用方去查解释器,
            # 而正确动作是排查宿主与图层前提。
            write_report(paths['reportDir'], worker_result, None)
            return emit(2, result_block.CODE_GATE, run_dir=paths['reportDir'],
                        written='no',
                        summary='SC-19 探测在 worker 内未通过前提检查，两个库均为只读',
                        next_action='按诊断目录里的 worker 日志补齐前提'
                                    '（缺层/坐标系/权限）后重跑；两个库均为只读')
        sc19 = worker_result.get('sc19') or {}
        verdict = judge(sc19)
        write_report(paths['reportDir'], worker_result, verdict)
        keys = {'written': 'no', 'sc19_pass': yes_no(verdict['pass']),
                'lost_0202': yes_no(verdict['lost_0202']),
                'lost_0102': yes_no(verdict['lost_0102']),
                'blank_z_overlap': yes_no(verdict['blank_z_overlap'])}
        if verdict['pass']:
            # 账面面积差只在放行时有意义: 阻断时必须先把违规项说完 (块 <= 15 行)。
            keys['shortfall_noted'] = yes_no(verdict['shortfall_noted'])
        if verdict['pass']:
            keys['summary'] = ('SC-19 通过：永农与生态红线原位置几何未丢失，留白未压占三线'
                               + ('；存在账面面积差，仅记事实、不作阻断判定'
                                  if verdict['shortfall_noted'] else ''))
            keys['next_action'] = (u'本次只读比较未见原位置几何丢失或留白压占三线，'
                                   u'不代表其他检查已过；后续步骤按当前作业流程推进')
            return emit(0, result_block.CODE_NONE, run_dir=paths['reportDir'],
                        **keys)
        violated = [name for name in ('lost_0202', 'lost_0102', 'blank_z_overlap')
                    if verdict[name]]
        keys['violated'] = ','.join(violated)
        keys['summary'] = u'SC-19 检出差异：%s；本次探测只读，未改动任何库' % u'、'.join(
            DIFF_LABEL[name] for name in violated)
        keys['next_action'] = (u'按下方条件在 ArcMap 定位差异，核实属待修正偏差还是'
                               u'已确认的新版调整。'
                               + violation_hints(violated, paths['baseline'],
                                                 paths['village']))
        return emit(2, result_block.CODE_GATE, run_dir=paths['reportDir'], **keys)
    finally:
        # 只要不是 PASS（含无结果、前提失败）就留目录: 失败提示要指向真实证据。
        keep = not (isinstance(worker_result, dict)
                    and worker_result.get('workerStatus') == 'PASS')
        if keep:
            print('maint-probe: 诊断目录保留在 %s' % run_dir, file=sys.stderr)
        else:
            shutil.rmtree(str(run_dir), ignore_errors=True)


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        epilog='示例:\n'
               '  cungui maint-probe --baseline-db "<原备案库.mdb>" '
               '--village-db "<独立工作副本.mdb>"')
    parser.add_argument('--baseline-db', required=True,
                        help='已备案的原始空间库 .mdb（只读）')
    parser.add_argument('--village-db', required=True,
                        help='设计人员修改后的工作副本 .mdb（只读；必须先复制出独立副本）')
    parser.add_argument('--report-dir', default=None,
                        help='私有报告目录（面积等数值只写这里，不进终端）')
    parser.add_argument('--arcgis-python', default=None)
    parser.add_argument('--timeout', type=int, default=600)
    return parser


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error('timeout must be positive')
    try:
        return run(args)
    except host_env.Blocked as exc:
        return emit(2, result_block.CODE_PREFLIGHT, written='no',
                    summary='探测开工前提不满足，两个库均为只读、未做任何写入',
                    next_action='前提未通过（%s）；按提示复制独立工作副本、关闭 ArcMap/Access '
                                '或修正参数后重跑' % exc)
    except (OSError, ValueError, KeyError, TypeError,
            subprocess.TimeoutExpired) as exc:
        return emit(3, result_block.CODE_EXEC, written='no',
                    summary='探测未完成（%s），两个库均为只读、未做任何写入'
                            % type(exc).__name__,
                    next_action='排查 ArcGIS 宿主环境与图层前提后重跑；两个库均为只读')


if __name__ == '__main__':
    sys.exit(main())
