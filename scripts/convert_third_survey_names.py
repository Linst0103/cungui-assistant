#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T06: convert T05 DLMC names in a new GDB, or recheck the current draft read-only.

Usage: convert --source-fc ... --output-gdb ... --output-feature-class ... --report-dir ...
       check --source-fc ... --report-dir ...
Private reports may contain source categories; never store them in the repository.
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

import fs_publish
import host_env
import t06_rules

ROOT = Path(__file__).resolve().parent.parent
WORKER = Path(__file__).with_name('arcpy_t06_convert_draft.py')
# The py2 worker imports this shared module; it must sit next to the copy.
WORKER_EXTRA = (Path(__file__).with_name('draft_field_rules.py'),)


def build_payload(source, result, specs, mapping, allowed, candidates, mode,
                  staging=None, feature_class=None, placeholders=None,
                  fallback_sources=None):
    """Assemble the UTF-8 job; Chinese values only travel inside this JSON.

    `placeholders` is the t06_rules.load_placeholders() dict and is required
    for both modes: the worker fails closed without it rather than silently
    letting a warn-level placeholder through.
    """
    if placeholders is None:
        raise ValueError('T06 job requires the placeholder policy')
    payload = {'mode': mode, 'source': host_env.host_path(source),
               'result': host_env.host_path(result), 'fields': specs,
               'mapping': mapping, 'allowed': sorted(allowed),
               'candidates': dict((key, sorted(value))
                                  for key, value in candidates.items()),
               'placeholders': {'warn': sorted(placeholders['warn'])},
               'fallbackSources': sorted(fallback_sources or [])}
    if staging is not None:
        payload.update(staging=host_env.host_path(staging), featureClass=feature_class)
    return payload


def build_status(source, output, staging):
    return {'status': 'NOT_USABLE', 'stage': 'prepare', 'source': str(source),
            'output': str(output) if output else None,
            'staging': str(staging) if staging else None}


def record_result(status, data):
    """Merge the worker facts and derive T06's exit code; shared with batch."""
    status.update(dict((key, data[key]) for key in (
        'status', 'count', 'pendingCount', 'pendingSources',
        'businessReviewCount', 'firstLevelPlaceholderCount',
        'placeholderPendingCount')))
    for key in ('placeholderFallbackApplied', 'placeholderFallbackCount'):
        if key in data:
            status[key] = data[key]
    status['stage'] = 'complete'
    # Only current value/structure checks gate T07. Business-review counts are
    # advisory and never claim the user's reasoning was verified.
    # A pending current name is the approved human stop: decision code 4,
    # never the historical 1 (which the four-state contract does not allow).
    return 0 if status['status'] == 'READY_FOR_T07' else 4


def run(args, *, report_id=None):
    source = host_env.as_host_path(args.source_fc)
    report_dir = host_env.as_host_path(args.report_dir)
    container = fs_publish.source_container(source)
    if not container.exists() or (source.suffix.lower() == '.shp' and not source.is_file()):
        raise host_env.Blocked('Source container does not exist')
    output = None
    if args.mode == 'convert':
        output = host_env.as_host_path(args.output_gdb)
        if output.suffix.lower() != '.gdb' or not args.output_feature_class or not re.match(r'^[^\\/.:]+$', args.output_feature_class):
            raise host_env.Blocked('Output must be a new .gdb and a simple feature class name')
        if output.exists() or output.is_symlink():
            raise host_env.Blocked('Output already exists; never overwrite')
        if not output.parent.is_dir():
            raise host_env.Blocked('Output parent directory must exist')
    if not report_dir.parent.is_dir():
        raise host_env.Blocked('Report parent directory must exist')
    for target in (report_dir, report_dir.parent) + ((output, output.parent) if output else ()):
        if host_env.inside(target, container) or host_env.inside(target, ROOT):
            raise host_env.Blocked('Write path within source container or repository')
    if output and (host_env.inside(report_dir, output) or host_env.inside(output, report_dir)):
        raise host_env.Blocked('Report and output must be independent')
    scratch = host_env.ascii_scratch()
    if host_env.inside(scratch, container) or host_env.inside(scratch, ROOT) or (output and host_env.inside(scratch, output)):
        raise host_env.Blocked('Windows TEMP overlaps protected locations')
    python = host_env.as_host_path(
        host_env.resolve_arcgis_python(getattr(args, 'arcgis_python', None)))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    # The fallback mapping exists only for convert; check is read-only.
    fallback = args.mode == 'convert' and getattr(args, 'placeholder_fallback', False)
    if fallback:
        mapping, allowed, candidates = t06_rules.load_with_fallback()
    else:
        mapping, allowed, candidates = t06_rules.load()
    placeholders = t06_rules.load_placeholders()
    fallback_sources = placeholders['fallbackSources'] if fallback else None
    specs = fs_publish.fields_from_contract()
    report_dir.mkdir(exist_ok=True)
    report = report_dir / ('t06-%s.json' % (report_id or uuid.uuid4().hex))
    staging = output.parent / ('.t06-%s.gdb' % uuid.uuid4().hex) if output else None
    status = build_status(source, output, staging)
    exit_code = 3
    try:
        run_dir = Path(tempfile.mkdtemp(prefix='t06-', dir=str(scratch)))
        job, result = run_dir / 'job.json', run_dir / 'result.json'
        copied_worker = run_dir / 'worker.py'
        shutil.copyfile(WORKER, copied_worker)
        for extra in WORKER_EXTRA:
            shutil.copyfile(extra, run_dir / extra.name)
        payload = build_payload(source, result, specs, mapping, allowed, candidates,
                                args.mode,
                                staging=staging if output else None,
                                # check 子命令没有 --output-feature-class:
                                # 直接取属性会把只读复检打成 AttributeError。
                                feature_class=getattr(args, 'output_feature_class', None),
                                placeholders=placeholders,
                                fallback_sources=fallback_sources)
        job.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        status['stage'] = 'worker'
        proc = launch([str(python), host_env.host_path(copied_worker), host_env.host_path(job)],
                      str(run_dir), args.timeout)
        (run_dir / 'worker.log').write_bytes(proc.stdout)
        data = None
        if result.is_file():
            try:
                data = json.loads(result.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                data = None
        if not isinstance(data, dict):
            status['error'] = 'ArcPy worker failed (exit %d); inspect private log' \
                              % proc.returncode
        elif proc.returncode or data.get('workerStatus') != 'PASS':
            status['error'] = 'ArcPy worker did not PASS; inspect private result'
            # 调用方靠 worker.workerStatus 区分"该改数据"与"该查环境";
            # 不论退码与否都先读结果, 不然结构化失败永远落不到报告上。
            status['worker'] = data
        else:
            if output:
                status['stage'] = 'publish'
                fs_publish.publish_no_replace(staging, output, run_dir)
            exit_code = record_result(status, data)
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired, host_env.Blocked) as exc:
        status['error'] = type(exc).__name__  # private diagnostic stays in scratch
    if fs_publish.write_status_report(report, status, 'T06'):
        return 3
    if exit_code == 4 and status.get('status') == 'PENDING_MANUAL' \
            and status.get('placeholderPendingCount', 0) > 0:
        # Name the two approved ways out. The terminal only shows the
        # count; category details stay in the private report.
        print('T06 pending manual review: %d piece(s) still carry a first-level '
              'placeholder. Edit remaining first-level classes manually and '
              'recheck. Only approved sources can use --placeholder-fallback in '
              'a new conversion from T05 with explicit consent; this does not '
              'preserve manual edits.'
              % status['placeholderPendingCount'])
    return exit_code


def launch(cmd, cwd, timeout):
    """Single seam for tests; every attempt gets its own job/result/staging."""
    proc, _ = host_env.run_arcpy_job(cmd, cwd, timeout)
    return proc


def main(argv=None, *, report_id=None):
    host_env.use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    for mode in ('convert', 'check'):
        sub = modes.add_parser(mode)
        sub.add_argument('--source-fc', required=True)
        sub.add_argument('--report-dir', required=True)
        sub.add_argument('--arcgis-python', default=None,
                         help='ArcGIS Desktop py2.7 interpreter; resolved from '
                              'CUNGUI_ARCGIS_PYTHON or the registry when omitted')
        sub.add_argument('--timeout', type=int, default=3600)
        if mode == 'convert':
            sub.add_argument('--output-gdb', required=True)
            sub.add_argument('--output-feature-class', required=True)
            # Fallback exists for convert only; check stays read-only.
            sub.add_argument('--placeholder-fallback', action='store_true',
                             help='经用户确认后从 T05 整批重转已批来源，不继承旧 T06 '
                                  '手工编辑')
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error('timeout must be positive')
    try:
        return run(args, report_id=report_id)
    except (host_env.Blocked, OSError, ValueError, KeyError, TypeError) as exc:
        print('T06 BLOCKED (%s); no verified output' % type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
