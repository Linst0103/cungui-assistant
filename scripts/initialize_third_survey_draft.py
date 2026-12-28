#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T05: copy a Polygon feature class and add the eight T02 nullable fields.

Only a checked staging GDB is published. No source edits or real-data logging to
stdout; the private report and job live outside the repository. The shared
contract, container, publish and report helpers live in `fs_publish`; this module
keeps the old names as a thin forward and retains its own `run()`.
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

import host_env
from fs_publish import (CONTRACT, ROOT, fields_from_contract,
                        publish_no_replace,
                        source_container, write_status_report)

WORKER = Path(__file__).with_name('arcpy_t05_initialize_draft.py')
WORKER_EXTRA = (Path(__file__).with_name('draft_field_rules.py'),)


def build_payload(source, staging, feature_class, specs, result):
    """Assemble the UTF-8 job; Chinese values only travel inside this JSON."""
    return {'source': host_env.host_path(source), 'staging': host_env.host_path(staging),
            'featureClass': feature_class, 'fields': specs,
            'result': host_env.host_path(result)}


def build_status(output, staging):
    return {'status': 'NOT_USABLE', 'stage': 'prepare', 'output': str(output),
            'staging': str(staging)}


def record_success(status):
    """T05's only success transition, shared with the batch entry point."""
    status['status'] = 'READY_FOR_T06'
    status['stage'] = 'complete'
    return 0


def run(args, *, report_id=None):
    source, output, report_dir = map(host_env.as_host_path,
                                     (args.source_fc, args.output_gdb, args.report_dir))
    if output.suffix.lower() != '.gdb' or not output.name.lower().endswith('.gdb') or not args.output_feature_class or not re.match(r'^[^\\/.:]+$', args.output_feature_class):
        raise host_env.Blocked('Output must be a new .gdb and a simple feature class name')
    container = source_container(source)
    # GDB/MDB feature classes are logical datasets, not named files on disk.
    # ArcPy checks the dataset itself in the worker.
    if not container.exists() or (source.suffix.lower() == '.shp' and not source.is_file()):
        raise host_env.Blocked('Source container does not exist')
    if output.exists() or output.is_symlink():
        raise host_env.Blocked('Output already exists; never overwrite')
    if not output.parent.is_dir() or not report_dir.parent.is_dir():
        raise host_env.Blocked('Output and report parent directories must exist')
    for target in (output, report_dir, output.parent, report_dir.parent):
        if host_env.inside(target, container) or host_env.inside(target, ROOT):
            raise host_env.Blocked('Write path within source container or repository')
    if host_env.inside(output, report_dir) or host_env.inside(report_dir, output):
        raise host_env.Blocked('Report and output must be independent')
    scratch = host_env.ascii_scratch()
    if host_env.inside(scratch, container) or host_env.inside(scratch, ROOT) or host_env.inside(scratch, output):
        raise host_env.Blocked('Windows TEMP overlaps protected locations')
    python = host_env.as_host_path(
        host_env.resolve_arcgis_python(getattr(args, 'arcgis_python', None)))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    specs = fields_from_contract()
    # Establish the private status before preparing worker files, so a failed
    # copy or job write can still leave a NOT_USABLE report.
    run_id = report_id or uuid.uuid4().hex
    report = report_dir / ('t05-%s.json' % run_id)
    staging = output.parent / ('.t05-%s.gdb' % uuid.uuid4().hex)
    status = build_status(output, staging)
    exit_code = 3
    try:
        # Windows-side ASCII scratch for Python 2; neither the report nor any
        # user-owned directory is removed by this tool.
        report_dir.mkdir(exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix='t05-', dir=str(scratch)))
        job = run_dir / 'job.json'
        result = run_dir / 'result.json'
        status['result'] = str(result)
        copied_worker = run_dir / 'worker.py'
        shutil.copyfile(WORKER, copied_worker)
        # The T05 worker imports the shared draft-field rules module.
        for extra in WORKER_EXTRA:
            shutil.copyfile(extra, run_dir / extra.name)
        payload = build_payload(source, staging, args.output_feature_class, specs, result)
        job.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        status['stage'] = 'worker'
        proc = launch([str(python), host_env.host_path(copied_worker), host_env.host_path(job)],
                      str(run_dir), args.timeout)
        (run_dir / 'worker.log').write_bytes(proc.stdout)
        # 先读结果, 再判退码: T05 worker 用历史键 `status`, 这里归一到跨层唯一
        # 键 `workerStatus`, 编排层才判得出"该改数据"还是"该查环境"。
        worker_data = None
        if result.is_file():
            try:
                worker_data = json.loads(result.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                worker_data = None
        if isinstance(worker_data, dict):
            if 'workerStatus' not in worker_data \
                    and worker_data.get('status') in ('PASS', 'FAIL'):
                worker_data['workerStatus'] = worker_data['status']
            status['worker'] = worker_data
        if proc.returncode != 0:
            status['error'] = 'ArcPy worker failed (exit %d); see private result/log' % proc.returncode
        elif not isinstance(worker_data, dict) or worker_data.get('workerStatus') != 'PASS':
            status['error'] = 'Worker did not return PASS'
        else:
            status['stage'] = 'publish'
            publish_no_replace(staging, output, run_dir)
            exit_code = record_success(status)
    except (OSError, ValueError, subprocess.TimeoutExpired, host_env.Blocked) as e:
        status['error'] = str(e)
    # Report is private, contains paths, and is never placed inside the repo.
    # Failure to write must not undo a finished output or announce success.
    if write_status_report(report, status, 'T05'):
        return 3
    return exit_code


def launch(cmd, cwd, timeout):
    """Single seam for tests; every attempt gets its own job/result/staging."""
    proc, _ = host_env.run_arcpy_job(cmd, cwd, timeout)
    return proc


def main(argv=None, *, report_id=None):
    host_env.use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-fc', required=True)
    parser.add_argument('--output-gdb', required=True)
    parser.add_argument('--output-feature-class', required=True)
    parser.add_argument('--report-dir', required=True)
    parser.add_argument('--arcgis-python', default=None,
                        help='ArcGIS Desktop py2.7 interpreter; resolved from '
                             'CUNGUI_ARCGIS_PYTHON or the registry when omitted')
    parser.add_argument('--timeout', type=int, default=3600)
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error('timeout must be positive')
    try:
        return run(args, report_id=report_id)
    except host_env.Blocked as e:
        print('T05 BLOCKED: %s' % e, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as e:
        # Operating-system exceptions may embed private source/output paths.
        print('T05 BLOCKED (%s); inspect the private report when available' %
              type(e).__name__, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
