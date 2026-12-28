#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T07: split the T06 draft along three boundaries and flag inside/outside pieces.

Reuses the T05/T06 verified CLI pattern: strict preflight, an ASCII-path
ArcGIS 10.8 Python 2.7 worker fed by a UTF-8 JSON job, and no-replace
publication of a checked staging GDB. All business rules (roles, order, field
names, thresholds) come from the T02/T04 machine contracts, never from a
second copy in this file. Inputs, report, and output stay outside the
repository; the terminal output never carries paths, values, or statistics
(one sanctioned exception: the one-line count of NULL/empty pieces the
overlay does not carry into the product).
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

ROOT = fs_publish.ROOT
WORKER = Path(__file__).with_name('arcpy_t07_overlay_boundaries.py')
# The py2 worker imports this shared module; it must sit next to the copy.
WORKER_EXTRA = (Path(__file__).with_name('draft_field_rules.py'),)
OVERLAY_CONTRACT = ROOT / 'workflow_rules/三区三线切分标识契约.json'

# CLI argument names are fixed by the T07 plan; the contract supplies the
# authoritative role list, order, and marker field names.
BOUNDARY_ARGS = (
    ('permanent_basic_farmland', 'permanent_basic_farmland'),
    ('ecological_redline', 'ecological_conservation_redline'),
    ('urban_development_boundary', 'urban_development_boundary'),
)
MANIFEST_ROLES = (
    ('t06Draft', 'source'),
    ('permanentBasicFarmland', 'permanent_basic_farmland'),
    ('ecologicalRedline', 'ecological_conservation_redline'),
    ('urbanDevelopmentBoundary', 'urban_development_boundary'),
)


def load_overlay_contract(path=OVERLAY_CONTRACT):
    """Validate the T04 contract and return the roles, markers, thresholds."""
    with open(path, encoding='utf-8') as stream:
        data = json.load(stream)
    if data.get('contractId') != 'T04-boundary-overlay-marking' or data.get('schemaVersion') != 1:
        raise host_env.Blocked('T04 overlay contract mismatch')
    semantics = data.get('overlaySemantics') or {}
    order = semantics.get('fixedOrder')
    entries = {role.get('role'): role for role in data.get('boundaryRoles') or []}
    if not isinstance(order, list) or len(order) != 3 or sorted(entries) != sorted(order):
        raise host_env.Blocked('T04 boundary roles do not match the fixed order')
    if order != sorted(order, key=lambda role: entries[role].get('sequence')):
        raise host_env.Blocked('T04 boundary role sequences contradict the fixed order')
    marker = data.get('markerFieldContract') or {}
    fields = marker.get('fields') or []
    legal = marker.get('legalValues')
    if (marker.get('nullAllowedAtT07Gate') is not False
            or not isinstance(legal, list) or len(legal) != 2
            or len(set(legal)) != 2 or not all(isinstance(v, str) and v for v in legal)):
        raise host_env.Blocked('T04 marker value contract is not fail-closed')
    names = [f.get('physicalName') for f in fields]
    if sorted(names) != sorted(entries[role].get('userFieldName') for role in order):
        raise host_env.Blocked('T04 marker fields do not match the boundary roles')
    thresholds = data.get('areaAndTolerancePolicy', {}).get('numericThreshold') or {}
    parsed = {}
    for key in ('absoluteDifference', 'relativeDifference', 'internalOverlap', 'xyTolerance'):
        match = re.search(r'[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?', str(thresholds.get(key)), re.I)
        if not match:
            raise host_env.Blocked('T04 area threshold %s is not machine-readable' % key)
        parsed[key] = float(match.group(0))
    parsed['gapAndExcess'] = thresholds.get('gapAndExcess')
    if not parsed['gapAndExcess']:
        raise host_env.Blocked('T04 gap and excess policy is missing')
    roles = [{'role': role, 'field': entries[role]['userFieldName'], 'sequence': entries[role]['sequence']}
             for role in order]
    return {'contractId': data['contractId'], 'roles': roles, 'legalValues': legal,
            'thresholds': parsed, 'raw': {'absoluteDifference': thresholds.get('absoluteDifference'),
                                          'relativeDifference': thresholds.get('relativeDifference'),
                                          'internalOverlap': thresholds.get('internalOverlap'),
                                          'gapAndExcess': parsed['gapAndExcess']}}


def load_manifest(path):
    """The manifest records user-confirmed versions; it never carries paths."""
    manifest = Path(path)
    if not manifest.is_file():
        raise host_env.Blocked('Input manifest is not a readable file')
    if host_env.inside(manifest.resolve(), ROOT):
        raise host_env.Blocked('Input manifest must stay outside the repository')
    try:
        data = json.loads(manifest.read_text(encoding='utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise host_env.Blocked('Input manifest is not valid UTF-8 JSON')
    if not isinstance(data, dict) or sorted(data) != sorted(key for key, _ in MANIFEST_ROLES):
        raise host_env.Blocked('Input manifest must contain exactly the four version keys')
    for key, value in data.items():
        if not isinstance(value, dict) or sorted(value) != ['confirmedAt', 'version']:
            raise host_env.Blocked('Input manifest entry must have version and confirmedAt only')
        if any(not isinstance(value[item], str) or not value[item].strip()
               for item in ('version', 'confirmedAt')):
            raise host_env.Blocked('Input manifest version and confirmedAt must be non-empty strings')
    return data


def build_payload(args_paths, output, staging, feature_class, manifest, specs, contract, allowed_names):
    """Assemble the UTF-8 job; Chinese values only travel inside this JSON."""
    source, boundaries = args_paths['source'], args_paths['boundaries']
    marker_names = {role['field'] for role in contract['roles']}
    separation = [spec['name'] for spec in specs
                  if spec['name'] not in marker_names and spec['name'] != 'JQDLMC']
    if len(separation) != 4:
        raise host_env.Blocked('T02 contract does not yield exactly four separation fields')
    markers = []
    for role in contract['roles']:
        spec = next((s for s in specs if s['name'] == role['field']), None)
        if spec is None:
            raise host_env.Blocked('T02 contract lacks the marker field %s' % role['field'])
        markers.append({'role': role['role'], 'field': spec['name'],
                        'length': spec['length'], 'alias': spec['alias'],
                        'sequence': role['sequence']})
    manifest_by_role = dict((role, manifest[key]) for key, role in MANIFEST_ROLES)
    return {
        'source': host_env.host_path(source),
        'boundaries': [{'role': role, 'path': host_env.host_path(path)}
                       for role, path in sorted(boundaries.items())],
        'staging': host_env.host_path(staging),
        'featureClass': feature_class,
        'result': None,  # filled by the caller once the run directory exists
        'fields': specs,
        'markers': markers,
        'legalValues': contract['legalValues'],
        'separationFields': separation,
        'jqdlmc': {'field': 'JQDLMC', 'placeholder': '待定',
                   'firstLevelPlaceholders': sorted(
                       t06_rules.load_placeholders()['warn']),
                   'allowed': sorted(allowed_names)},
        'thresholds': contract['thresholds'],
        'thresholdsRaw': contract['raw'],
        'manifest': manifest_by_role,
        'contracts': {'overlay': contract['contractId'], 'fields': 'T02-working-draft-fields'},
    }


def build_status(run_id, output, staging, contract, manifest, input_records):
    """The private T07 report skeleton; shared with the batch entry point."""
    return {'status': 'NOT_USABLE', 'stage': 'prepare', 'run': run_id,
            'output': str(output), 'staging': str(staging),
            'contracts': {'overlay': contract['contractId'],
                          'fields': 'T02-working-draft-fields'},
            'manifest': manifest, 'inputs': input_records}


def record_success(status):
    status['status'] = 'READY_FOR_T08'
    status['stage'] = 'complete'
    return 0


def not_carried_count(worker_result):
    """The one-line terminal hint counts pieces Identity
    does not carry into the product, derived from the G08 census
    (max(0, source NULL+empty - product NULL+empty)). Any missing level or
    non-numeric value counts as 0; the hint is informational only."""
    try:
        pieces = worker_result['gates']['G08-area-and-coverage']['nullOrEmptyPieces']
        total = lambda side: int(pieces[side]['null']) + int(pieces[side]['empty'])
        return max(0, total('source') - total('product'))
    except (KeyError, TypeError, ValueError):
        return 0


def not_carried_hint(count):
    """The one-line terminal hint for pieces Identity does
    not carry into the product; the census counts stay in the private
    report. Shared with the chained pipeline entry point."""
    return ('T07 提示: %d 个无几何/空几何片未进入产物（叠加工具不输出'
            '无几何要素），明细见私有报告' % count)


def run(args, *, report_id=None):
    manifest = load_manifest(args.input_manifest)
    source = host_env.as_host_path(args.source_fc)
    boundaries = {}
    for attr, role in BOUNDARY_ARGS:
        boundaries[role] = host_env.as_host_path(getattr(args, attr))
    containers = {role: fs_publish.source_container(path) for role, path in
                  [('source', source)] + sorted(boundaries.items())}
    # GDB/MDB feature classes are logical datasets; ArcPy checks them in the worker.
    for role, container in containers.items():
        path = source if role == 'source' else boundaries[role]
        if not container.exists() or (path.suffix.lower() == '.shp' and not path.is_file()):
            raise host_env.Blocked('Input container does not exist')
    if output_gdb_shape(args.output_gdb, args.output_feature_class) is None:
        raise host_env.Blocked('Output must be a new .gdb and a simple feature class name')
    output = host_env.as_host_path(args.output_gdb)
    report_dir = host_env.as_host_path(args.report_dir)
    if output.exists() or output.is_symlink():
        raise host_env.Blocked('Output already exists; never overwrite')
    if not output.parent.is_dir() or not report_dir.parent.is_dir():
        raise host_env.Blocked('Output and report parent directories must exist')
    for target in (output, report_dir, output.parent, report_dir.parent):
        if any(host_env.inside(target, container) for container in containers.values()) or host_env.inside(target, ROOT):
            raise host_env.Blocked('Write path within a source container or the repository')
    if host_env.inside(output, report_dir) or host_env.inside(report_dir, output):
        raise host_env.Blocked('Report and output must be independent')
    scratch = host_env.ascii_scratch()
    if any(host_env.inside(scratch, container) for container in containers.values()) or \
            host_env.inside(scratch, ROOT) or host_env.inside(scratch, output):
        raise host_env.Blocked('Windows TEMP overlaps protected locations')
    python = host_env.as_host_path(
        host_env.resolve_arcgis_python(getattr(args, 'arcgis_python', None)))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    specs = fs_publish.fields_from_contract()
    contract = load_overlay_contract()
    _, allowed_names, _ = t06_rules.load()  # T07 only needs the legal current-name set.
    run_id = report_id or uuid.uuid4().hex
    report = report_dir / ('t07-%s.json' % run_id)
    staging = output.parent / ('.t07-%s.gdb' % uuid.uuid4().hex)
    # Private traceability: each input's dataset path plus the user-confirmed
    # version record. Stays inside the private report only.
    manifest_by_role = dict((role, manifest[key]) for key, role in MANIFEST_ROLES)
    input_records = {}
    for role, path in [('source', source)] + sorted(boundaries.items()):
        record = manifest_by_role.get(role)
        if record is None:
            raise host_env.Blocked('Manifest lacks the version record for %s' % role)
        input_records[role] = {'path': str(path), 'version': record['version'],
                               'confirmedAt': record['confirmedAt']}
    status = build_status(run_id, output, staging, contract, manifest, input_records)
    run_dir = None
    result = None
    exit_code = 3
    try:
        report_dir.mkdir(exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix='t07-', dir=str(scratch)))
        job, result = run_dir / 'job.json', run_dir / 'result.json'
        payload = build_payload({'source': source, 'boundaries': boundaries}, output, staging,
                                args.output_feature_class, manifest, specs, contract, allowed_names)
        payload['result'] = host_env.host_path(result)
        job.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        status['stage'] = 'worker'
        copied_worker = run_dir / 'worker.py'
        shutil.copyfile(WORKER, copied_worker)
        for extra in WORKER_EXTRA:
            shutil.copyfile(extra, run_dir / extra.name)
        proc = launch([str(python), host_env.host_path(copied_worker), host_env.host_path(job)],
                      str(run_dir), args.timeout)
        (run_dir / 'worker.log').write_bytes(proc.stdout)
        if proc.returncode != 0:
            status['error'] = 'ArcPy worker failed (exit %d); see private result/log' % proc.returncode
        elif not result.is_file() or json.loads(result.read_text(encoding='utf-8')).get('workerStatus') != 'PASS':
            status['error'] = 'Worker did not return PASS'
        else:
            status['stage'] = 'publish'
            fs_publish.publish_no_replace(staging, output, run_dir)
            exit_code = record_success(status)
    except (OSError, ValueError, subprocess.TimeoutExpired, host_env.Blocked) as exc:
        status['error'] = str(exc) or type(exc).__name__
    # Private traceability: only files that actually exist get located here;
    # a run that never created them must not claim them.
    if run_dir is not None:
        worker_log = run_dir / 'worker.log'
        if worker_log.is_file():
            status['workerLog'] = str(worker_log)
    if result is not None and result.is_file():
        status['workerResult'] = str(result)
        try:
            # G09: the private report carries the full worker result (rounds,
            # combos, gate facts) whenever the worker produced one.
            status['worker'] = json.loads(result.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
    if fs_publish.write_status_report(report, status, 'T07'):
        return 3
    if exit_code == 0:
        # Identity 不输出无几何/空几何要素; 成功时给一行
        # 条数提示, 条数由 G08 普查计算, 普查数只在私有报告。
        # 不列 BSM, 退出码不变。
        count = not_carried_count(status.get('worker') or {})
        if count > 0:
            print(not_carried_hint(count))
    return exit_code


def output_gdb_shape(output_gdb, feature_class):
    if not output_gdb or not feature_class or not re.match(r'^[^\\/.:]+$', feature_class):
        return None
    if not output_gdb.lower().endswith('.gdb'):
        return None
    return True


def launch(cmd, cwd, timeout):
    """Single seam for tests; every attempt gets its own job/result/staging."""
    proc, _ = host_env.run_arcpy_job(cmd, cwd, timeout)
    return proc


def main(argv=None, *, report_id=None):
    host_env.use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-fc', required=True)
    parser.add_argument('--permanent-basic-farmland', required=True)
    parser.add_argument('--ecological-redline', required=True)
    parser.add_argument('--urban-development-boundary', required=True)
    parser.add_argument('--input-manifest', required=True)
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
    except host_env.Blocked as exc:
        print('T07 BLOCKED: %s' % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # OS exceptions may embed private input or output paths.
        print('T07 BLOCKED (%s); inspect the private report when available' % type(exc).__name__,
              file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
