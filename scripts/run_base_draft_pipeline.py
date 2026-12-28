#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Batch entry point: copy the third-survey draft, name the current classes,
split it along the three boundaries, and initialize the planning fields in one
ArcGIS start-up.

The four steps are the ordinary T05-T08 actions a manual run performs back to
back, up to the human review after the fourth one. Each step is the
unmodified stage worker, driven by the job the single-step CLI would have
written, and each finished step is published in-process with the same
no-replace move, so a chain that stops leaves exactly the products the
step-by-step run would have left. Every per-step private report is written in
the same format as the single-step reports - the review habit is unchanged -
plus one chain summary that names the failed step, its own report, the products
kept for tracing, and the steps that never ran.

Preflight is the union of the four single-step preflights and runs before
anything is created: any conflict stops the whole chain.
"""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

import convert_third_survey_names as t06
import initialize_planning_fields as t08
import host_env
import initialize_third_survey_draft as t05
import overlay_boundary_flags as t07
import t06_rules

ROOT = t05.ROOT
WORKER = Path(__file__).with_name('arcpy_t05_t08_pipeline.py')
STAGE_WORKERS = (t05.WORKER, t06.WORKER, t07.WORKER, t08.WORKER)
# The T06-T08 py2 stage workers import this shared module; it must sit next
# to their copies in the worker run directory.
SHARED_MODULES = (Path(__file__).with_name('draft_field_rules.py'),)

STEP_IDS = ('t05', 't06', 't07', 't08')
# Intermediate products are named by the chain; only T08's product is the
# deliverable the caller names.
STEP_LAYERS = {'t05': 't05_draft', 't06': 't06_draft', 't07': 't07_draft'}
EXIT_BLOCKED = 3


def plan_paths(args):
    """Normalize every argument and refuse the whole chain on any conflict."""
    source = host_env.as_host_path(args.source_fc)
    boundaries = dict((role, host_env.as_host_path(getattr(args, attr)))
                      for attr, role in t07.BOUNDARY_ARGS)
    work_dir = host_env.as_host_path(args.work_dir)
    output = host_env.as_host_path(args.output_gdb)
    report_dir = host_env.as_host_path(args.report_dir)
    containers = dict((role, t05.source_container(path)) for role, path in
                      [('source', source)] + sorted(boundaries.items()))
    for role, container in containers.items():
        path = source if role == 'source' else boundaries[role]
        # GDB/MDB feature classes are logical datasets; ArcPy checks them in
        # the stage workers.
        if not container.exists() or (path.suffix.lower() == '.shp' and not path.is_file()):
            raise host_env.Blocked('Input container does not exist')
    if t07.output_gdb_shape(args.output_gdb, args.output_feature_class) is None:
        raise host_env.Blocked('Output must be a new .gdb and a simple feature class name')
    for step_id in STEP_IDS[:3]:
        if not re.match(r'^[^\\/.:]+$', STEP_LAYERS[step_id]):
            raise host_env.Blocked('Derived feature class name is not simple')
    if not work_dir.parent.is_dir():
        raise host_env.Blocked('Work directory parent must exist')
    if work_dir.exists() or work_dir.is_symlink():
        raise host_env.Blocked('Work directory already exists; never overwrite')
    if output.exists() or output.is_symlink():
        raise host_env.Blocked('Output already exists; never overwrite')
    if not output.parent.is_dir() or not report_dir.parent.is_dir():
        raise host_env.Blocked('Output and report parent directories must exist')
    for target in (output, output.parent, report_dir, report_dir.parent,
                   work_dir, work_dir.parent):
        if any(host_env.inside(target, container) for container in containers.values()) \
                or host_env.inside(target, ROOT):
            raise host_env.Blocked('Write path within a source container or the repository')
    for first, second in ((output, report_dir), (output, work_dir),
                          (work_dir, report_dir)):
        if host_env.inside(first, second) or host_env.inside(second, first):
            raise host_env.Blocked('Output, work directory and reports must be independent')
    scratch = host_env.ascii_scratch()
    for target in (output, work_dir):
        if any(host_env.inside(scratch, container) for container in containers.values()) \
                or host_env.inside(scratch, ROOT) or host_env.inside(scratch, target):
            raise host_env.Blocked('Windows TEMP overlaps protected locations')
    python = host_env.as_host_path(
        host_env.resolve_arcgis_python(getattr(args, 'arcgis_python', None)))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    steps = []
    for index, step_id in enumerate(STEP_IDS):
        if step_id == 't08':
            step_output, feature_class = output, args.output_feature_class
        else:
            step_output = work_dir / ('%s.gdb' % step_id)
            feature_class = STEP_LAYERS[step_id]
        steps.append({'id': step_id, 'output': step_output,
                      'featureClass': feature_class,
                      'staging': step_output.parent / ('.%s-%s.gdb'
                                                       % (step_id, uuid.uuid4().hex)),
                      # Every step reads the feature class the previous step
                      # published, exactly as the step-by-step run does.
                      'source': (steps[-1]['output'] / steps[-1]['featureClass'])
                      if index else source})
    distinct = set(str(step['output']) for step in steps)
    if len(distinct) != len(steps):
        raise host_env.Blocked('Chain product paths must be distinct')
    return {'source': source, 'boundaries': boundaries, 'workDir': work_dir,
            'output': output, 'featureClass': args.output_feature_class,
            'reportDir': report_dir, 'steps': steps, 'python': python,
            'scratch': scratch}


def build_chain_job(paths, run_dir, manifest, specs, contract, allowed_names,
                    mapping, allowed, candidates, declaration, placeholders,
                    fallback_sources):
    """Four stage jobs plus the gate id lists, exactly as single-step runs."""
    step_jobs = []
    for step in paths['steps']:
        step_id = step['id']
        result = run_dir / ('result-%s.json' % step_id)
        source, staging = step['source'], step['staging']
        if step_id == 't05':
            payload = t05.build_payload(source, staging, step['featureClass'],
                                        specs, result)
        elif step_id == 't06':
            payload = t06.build_payload(source, result, specs, mapping, allowed,
                                        candidates, 'convert', staging=staging,
                                        feature_class=step['featureClass'],
                                        placeholders=placeholders,
                                        fallback_sources=fallback_sources)
        elif step_id == 't07':
            payload = t07.build_payload({'source': source,
                                         'boundaries': paths['boundaries']},
                                        step['output'], staging,
                                        step['featureClass'], manifest, specs,
                                        contract, allowed_names)
            payload['result'] = host_env.host_path(result)
        else:
            # No historical T07 report exists yet: the source is the GDB this
            # same chain published one step earlier, which is true by
            # construction and recorded as such rather than verified after the
            # fact.
            payload = t08.build_payload(source, staging, step['featureClass'],
                                        specs, contract, allowed_names, declaration,
                                        {'provided': True, 'inChain': True,
                                         'matchesCurrentInput': True,
                                         'note': '本链 T07 步骤的产物；输入同一性由构造保证'})
            payload['result'] = host_env.host_path(result)
        step['result'] = str(result)
        step_jobs.append({'id': step_id, 'output': host_env.host_path(step['output']),
                          'staging': host_env.host_path(step['staging']),
                          'result': host_env.host_path(result), 'payload': payload})
    return {'steps': step_jobs,
            'gateIds': {'t07': sorted(t08.T07_GATE_IDS), 't08': sorted(t08.T08_GATE_IDS)},
            'result': None}


def input_records(paths, manifest):
    """Private traceability: dataset path plus the user-confirmed version."""
    manifest_by_role = dict((role, manifest[key]) for key, role in t07.MANIFEST_ROLES)
    records = {}
    for role, path in [('source', paths['source'])] + sorted(paths['boundaries'].items()):
        record = manifest_by_role.get(role)
        if record is None:
            raise host_env.Blocked('Manifest lacks the version record for %s' % role)
        records[role] = {'path': str(path), 'version': record['version'],
                         'confirmedAt': record['confirmedAt']}
    return records


def step_status(step_id, chain_step, paths, step, context):
    """Rebuild one step's private report from the chain result."""
    data = chain_step.get('data') or {}
    if step_id == 't05':
        status = t05.build_status(step['output'], step['staging'])
    elif step_id == 't06':
        status = t06.build_status(step['source'], step['output'], step['staging'])
    elif step_id == 't07':
        status = t07.build_status(context['run_id'], step['output'], step['staging'],
                                  context['contract'], context['manifest'],
                                  context['inputs'])
    else:
        status = t08.build_status(context['run_id'], step['output'], step['staging'],
                                  context['contract'], context['declaration'],
                                  step['source'], context['t07_report'])
    status['chain'] = {'entry': 'run_base_draft_pipeline.py', 'run': context['run_id'],
                       'workerLog': context['worker_log']}
    if chain_step.get('published'):
        if step_id == 't06':
            t06.record_result(status, data)
        else:
            {'t05': t05.record_success, 't07': t07.record_success,
             't08': t08.record_success}[step_id](status)
    else:
        status['error'] = chain_step.get('error') or 'step did not complete'
    if data:
        status['worker'] = data
        if chain_step.get('result'):
            status['workerResult'] = chain_step['result']
    return status


def chain_summary(chain, paths, context, exit_code):
    steps = []
    for chain_step in chain.get('steps') or []:
        steps.append(dict((key, chain_step.get(key)) for key in
                          ('id', 'status', 'exitCode', 'output', 'published',
                           'report', 'result', 'elapsedSeconds')))
    for step_id in chain.get('notExecuted') or []:
        steps.append({'id': step_id, 'status': 'NOT_EXECUTED'})
    failed = chain.get('failedStep')
    complete = not failed and chain.get('workerStatus') == 'PASS'
    # A pending T06 is a human stop, not a failure: the summary says so
    # explicitly instead of letting failedStep read as a defect.
    pending_manual = (failed == 't06' and exit_code == 4
                      and any(step.get('id') == 't06'
                              and step.get('status') == 'PENDING_MANUAL'
                              for step in steps))
    return {'status': 'READY_FOR_M2_REVIEW' if complete else 'NOT_USABLE',
            'stage': 'complete' if complete else 'blocked',
            'run': context['run_id'], 'failedStep': failed,
            'pendingManualStop': pending_manual,
            'pendingNote': ('T06 待人工处理，T07/T08 未执行' if pending_manual
                            else None),
            'exitCode': exit_code,
            'steps': steps,
            'notExecuted': list(chain.get('notExecuted') or []),
            'workDir': str(paths['workDir']), 'output': str(paths['output']),
            'outputFeatureClass': paths['featureClass'],
            'sourceDeclaration': context['declaration'],
            'manifest': context['manifest'],
            'contracts': context['contracts'],
            'inputs': context['inputs'],
            'elapsedSeconds': chain.get('elapsedSeconds'),
            'workerLog': context['worker_log'],
            'worker': chain,
            'note': 'A chain that reaches T08 only produced a draft for human '
                    'review; human review remains unconfirmed and no approval is implied'}


def run(args, *, report_id=None):
    if args.timeout < 1:
        raise host_env.Blocked('Timeout must be positive')
    manifest = t07.load_manifest(args.input_manifest)
    declaration = t08.source_declaration(args.source_version, args.source_confirmed_at)
    paths = plan_paths(args)
    specs = t05.fields_from_contract()
    contract = t07.load_overlay_contract()
    _, allowed_names, _ = t06_rules.load()
    placeholders = t06_rules.load_placeholders()
    # The fallback mapping exists only when explicitly requested; it
    # produces a new draft version in convert, never an in-place edit.
    if args.placeholder_fallback:
        mapping, allowed, candidates = t06_rules.load_with_fallback()
        fallback_sources = placeholders['fallbackSources']
    else:
        mapping, allowed, candidates = t06_rules.load()
        fallback_sources = None
    records = input_records(paths, manifest)
    run_id = report_id or uuid.uuid4().hex
    reports = paths['reportDir']
    summary_path = reports / ('pipeline-%s.json' % run_id)
    context = {'run_id': run_id, 'contract': contract, 'manifest': manifest,
               'inputs': records, 'declaration': declaration, 't07_report': None,
               'contracts': {'overlay': contract['contractId'],
                             'fields': 'T02-working-draft-fields'},
               'worker_log': None}
    exit_code = EXIT_BLOCKED
    run_dir = None
    try:
        reports.mkdir(exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix='chain-', dir=str(paths['scratch'])))
        context['worker_log'] = str(run_dir / 'worker.log')
        paths['workDir'].mkdir()
        job = build_chain_job(paths, run_dir, manifest, specs, contract,
                              allowed_names, mapping, allowed, candidates,
                              declaration, placeholders, fallback_sources)
        job_path, chain_result_path = run_dir / 'job.json', run_dir / 'chain.json'
        job['result'] = host_env.host_path(chain_result_path)
        job_path.write_text(json.dumps(job, ensure_ascii=False, indent=2),
                            encoding='utf-8')
        shutil.copyfile(WORKER, run_dir / 'pipeline_worker.py')
        for worker in STAGE_WORKERS:
            shutil.copyfile(worker, run_dir / worker.name)
        for extra in SHARED_MODULES:
            shutil.copyfile(extra, run_dir / extra.name)
        proc = launch([str(paths['python']), host_env.host_path(run_dir / 'pipeline_worker.py'),
                       host_env.host_path(job_path)], str(run_dir), args.timeout * len(STEP_IDS))
        (run_dir / 'worker.log').write_bytes(proc.stdout)
        if not chain_result_path.is_file():
            raise host_env.Blocked('ArcPy batch worker produced no chain result')
        chain = json.loads(chain_result_path.read_text(encoding='utf-8'))
        by_id = dict((item['id'], item) for item in chain.get('steps') or [])
        # Private reports are written in step order, each in the single-step
        # format, so a stopped chain is as readable as a stopped run.
        for step in paths['steps']:
            chain_step = by_id.get(step['id'])
            if chain_step is None:
                continue
            data = {}
            result_path = step.get('result')
            if result_path:
                try:
                    data = json.loads(Path(result_path).read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    data = {}
            # 原地改: 副本会让下面写的 report 落不到 chain['steps'], 摘要里恒为 null,
            # draft 退 4 取不到 T06 报告、T05-T08 的门禁也全被报成 exec。
            chain_step.update(data=data, result=result_path)
            status = step_status(step['id'], chain_step, paths, step, context)
            report = reports / ('%s-%s.json' % (step['id'], uuid.uuid4().hex))
            t05.write_status_report(report, status, step['id'].upper())
            chain_step['report'] = str(report)
            if step['id'] == 't07':
                # T08's traceability points at this chain's own T07 report.
                context['t07_report'] = str(report)
                # 连跑经过 T07 时同样给一行无几何片条数提示; 只在
                # T07 步骤成功时, 条数由 G08 普查计算, 普查数只在
                # T07 私有报告。
                if isinstance(data, dict) and data.get('workerStatus') == 'PASS':
                    count = t07.not_carried_count(data)
                    if count > 0:
                        print(t07.not_carried_hint(count))
            if step['id'] == 't06':
                # 提示口径: 记住 T06 的占位计数, 连跑提示
                # 只在确实有占位时才提 --placeholder-fallback。
                context['t06_placeholder_pending'] = data.get(
                    'placeholderPendingCount') or 0
        exit_code = chain.get('exitCode')
        exit_code = EXIT_BLOCKED if exit_code is None else int(exit_code)
        summary = chain_summary(chain, paths, context, exit_code)
        if t05.write_status_report(summary_path, summary, 'PIPELINE'):
            exit_code = EXIT_BLOCKED
        if summary.get('pendingManualStop'):
            # Say the human stop plainly and how to resume; never call
            # it an execution failure. Reporting note: the
            # --placeholder-fallback hint only makes sense when the stop is
            # a first-level placeholder count; a plain 待定 stop can only be
            # resolved by manual edits plus a check re-run.
            if context.get('t06_placeholder_pending'):
                print('T06 pending manual review; T07/T08 not executed. Recheck '
                      'the published draft with: convert_third_survey_names.py '
                      'check --source-fc <T06 feature class> --report-dir '
                      '<private dir>. Only with explicit consent for the entire '
                      'batch, rerun the chain with --placeholder-fallback in new '
                      'locations. Only approved sources are covered; manual edits '
                      'are not carried over.')
            else:
                print('T06 pending manual review; T07/T08 not executed. Fix the '
                      'pending names in the draft manually, then recheck the '
                      'published draft with: convert_third_survey_names.py '
                      'check --source-fc <T06 feature class> --report-dir '
                      '<private dir>.')
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired,
            host_env.Blocked) as exc:
        summary = chain_summary({'steps': [], 'notExecuted': list(STEP_IDS),
                                 'failedStep': None}, paths, context, EXIT_BLOCKED)
        summary['error'] = type(exc).__name__
        if not t05.write_status_report(summary_path, summary, 'PIPELINE'):
            return EXIT_BLOCKED
        return EXIT_BLOCKED
    return exit_code


def launch(cmd, cwd, timeout):
    """Single seam for tests; the whole chain is a publish, never retried."""
    proc, _ = host_env.run_arcpy_job(cmd, cwd, timeout, phase='commit_publish')
    return proc


def main(argv=None, *, report_id=None):
    host_env.use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-fc', required=True)
    parser.add_argument('--permanent-basic-farmland', required=True)
    parser.add_argument('--ecological-redline', required=True)
    parser.add_argument('--urban-development-boundary', required=True)
    parser.add_argument('--input-manifest', required=True)
    parser.add_argument('--work-dir', required=True,
                        help='New directory for the T05-T07 intermediate products')
    parser.add_argument('--output-gdb', required=True)
    parser.add_argument('--output-feature-class', required=True)
    parser.add_argument('--report-dir', required=True)
    parser.add_argument('--source-version', default=None,
                        help='Optional non-empty user declaration of the draft version')
    parser.add_argument('--source-confirmed-at', default=None,
                        help='Optional ISO-8601 time at which the user confirmed it')
    parser.add_argument('--placeholder-fallback', action='store_true',
                        help='With explicit consent, apply approved second-level '
                             'fallbacks to covered sources in a new draft. Manual '
                             'edits are not carried over.')
    parser.add_argument('--arcgis-python', default=None,
                        help='ArcGIS Desktop py2.7 interpreter; resolved from '
                             'CUNGUI_ARCGIS_PYTHON or the registry when omitted')
    parser.add_argument('--timeout', type=int, default=3600,
                        help='Per-step budget; the chain process gets four times this')
    args = parser.parse_args(argv)
    try:
        return run(args, report_id=report_id)
    except host_env.Blocked as exc:
        print('PIPELINE BLOCKED: %s' % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # OS exceptions may embed private input or output paths.
        print('PIPELINE BLOCKED (%s); no verified product' % type(exc).__name__,
              file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())