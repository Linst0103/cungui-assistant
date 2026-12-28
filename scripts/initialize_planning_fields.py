#!/usr/bin/env python3
"""T08: initialize GHDLMC = JQDLMC on a fresh copy of the current T07 draft.

Reuses the verified T05-T07 CLI pattern: strict preflight, an ASCII-path
ArcGIS 10.8 Python 2.7 worker fed by a UTF-8 JSON job, and no-replace
publication of a checked staging GDB. The only business write is GHDLMC on
the new copy; blanks, SSBJLX=Z and GKBJLXMC belong to later approved stages.
An optional historical T07 report is cross-checked but never trusted as
evidence about the current input. All business rules (field names, legal
values, thresholds) come from the workflow_rules/ contracts and CSVs, never
from a second copy in this file. Inputs, report, and output stay outside the
repository; terminal output never carries paths, values, or statistics.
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
import overlay_boundary_flags as t07
import t06_rules

ROOT = fs_publish.ROOT
WORKER = Path(__file__).with_name('arcpy_t08_initialize_planning_fields.py')
# The py2 worker imports this shared module; it must sit next to the copy.
WORKER_EXTRA = (Path(__file__).with_name('draft_field_rules.py'),)

# The optional T07 report must record these seven passing gates. A report
# from before the manual-equivalence revision may additionally carry the
# retired G02/G03; the seven required ones must all pass.
T07_GATE_IDS = frozenset((
    'G01-input-completeness',
    'G04-overlay-completion', 'G05-flags', 'G06-fields',
    'G07-planning-separation', 'G08-area-and-coverage',
    'G09-provenance-and-report'))
# The worker result must record exactly these seven passing gates.
T08_GATE_IDS = ('H01-input-and-rules', 'H02-fields-and-basis', 'H03-markers',
                'H04-stage-duties', 'H05-initialization',
                'H06-geometry-and-coverage', 'H07-private-traceability')
ISO_8601 = re.compile(r'^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?'
                      r'(Z|[+-]\d{2}:?\d{2})?)?$')


def source_declaration(version, confirmed_at):
    """The input version statement is an optional user declaration.

    Absent: say so honestly and let the gates pass. Present: it must be a
    complete, non-empty statement with an ISO-8601 confirmation time, exactly
    as before - a half-filled declaration is a mistake, not an omission.
    """
    if version is None and confirmed_at is None:
        return {'provided': False, 'note': '未提供版本声明'}
    if version is None or confirmed_at is None:
        raise host_env.Blocked('Provide both --source-version and --source-confirmed-at, '
                          'or neither')
    if not version.strip():
        raise host_env.Blocked('The source version statement must be a non-empty user '
                          'declaration')
    if not ISO_8601.match(confirmed_at.strip()):
        raise host_env.Blocked('The source confirmation time must be an ISO-8601 timestamp')
    return {'provided': True, 'version': version.strip(),
            'confirmedAt': confirmed_at.strip()}


def load_t07_report(path, source):
    """Cross-check the optional historical T07 report against the current input.

    The report is historical traceability only: it never proves that the
    same-path data stayed unchanged afterwards. A damaged or contradictory
    report stops the run instead of quietly trusting stale gates.
    """
    report = Path(path)
    if not report.is_file():
        raise host_env.Blocked('T07 report is not a readable file')
    if host_env.inside(report.resolve(), ROOT):
        raise host_env.Blocked('T07 report must stay outside the repository')
    try:
        data = json.loads(report.read_text(encoding='utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise host_env.Blocked('T07 report is not valid UTF-8 JSON; verify it manually '
                          'before trusting the historical evidence')
    if not isinstance(data, dict) or data.get('status') != 'READY_FOR_T08':
        raise host_env.Blocked('T07 report does not record READY_FOR_T08; verify the '
                          'historical evidence manually')
    worker = data.get('worker') or {}
    if worker.get('workerStatus') != 'PASS':
        raise host_env.Blocked('T07 report worker result is not PASS; verify the '
                          'historical evidence manually')
    gates = worker.get('gates') or {}
    if not T07_GATE_IDS <= set(gates) or not all(
            isinstance(gates[gate], dict) and gates[gate].get('pass') is True
            for gate in T07_GATE_IDS):
        raise host_env.Blocked('T07 report does not record all seven required gates '
                           'passing; verify the historical evidence manually')
    output = data.get('output')
    final = worker.get('finalFeatureClass')
    if not isinstance(output, str) or not isinstance(final, str) or not final:
        raise host_env.Blocked('T07 report lacks the published output location')
    gdb = host_env.as_host_path(output)
    fc_name = Path(final.replace('\\', '/')).name
    if source.parent != gdb or source.name != fc_name:
        raise host_env.Blocked('T07 report output does not match the current input GDB '
                          'and feature class; verify the input identity manually')
    return {'provided': True, 'status': data['status'], 'workerStatus': 'PASS',
            'gatesAllPass': True, 'outputGdb': output, 'finalFeatureClass': fc_name,
            'matchesCurrentInput': True, 'path': str(report)}


def build_payload(source, staging, feature_class, specs, contract, allowed_names,
                  declaration, trace):
    """Assemble the UTF-8 job; Chinese values only travel inside this JSON."""
    marker_names = {role['field'] for role in contract['roles']}
    separation = [spec['name'] for spec in specs
                  if spec['name'] not in marker_names and spec['name'] != 'JQDLMC']
    if len(separation) != 4 or separation[0] != 'GHDLMC':
        raise host_env.Blocked('T02 contract does not yield GHDLMC plus three keep-NULL '
                          'planning fields')
    markers = []
    for role in contract['roles']:
        spec = next((s for s in specs if s['name'] == role['field']), None)
        if spec is None:
            raise host_env.Blocked('T02 contract lacks the marker field %s' % role['field'])
        markers.append({'role': role['role'], 'field': spec['name'],
                        'length': spec['length'], 'alias': spec['alias'],
                        'sequence': role['sequence']})
    return {
        'source': host_env.host_path(source),
        'staging': host_env.host_path(staging),
        'featureClass': feature_class,
        'result': None,  # filled by the caller once the run directory exists
        'fields': specs,
        'markers': markers,
        'legalValues': contract['legalValues'],
        'targetField': separation[0],
        'keepNullFields': separation[1:],
        'jqdlmc': {'field': 'JQDLMC', 'placeholder': '待定',
                   'firstLevelPlaceholders': sorted(
                       t06_rules.load_placeholders()['warn']),
                   'allowed': sorted(allowed_names)},
        'thresholds': contract['thresholds'],
        'thresholdsRaw': contract['raw'],
        'sourceDeclaration': declaration,
        't07ReportTrace': trace if trace is not None else
        {'provided': False, 'note': '未提供历史报告'},
        'contracts': {'overlay': contract['contractId'],
                      'fields': 'T02-working-draft-fields'},
    }


def result_gates_pass(worker_result):
    gates = worker_result.get('gates') or {}
    if sorted(gates) != sorted(T08_GATE_IDS):
        return False
    return all(isinstance(gates[gate], dict) and gates[gate].get('pass') is True
               for gate in T08_GATE_IDS)


def staging_artifact_exists(worker_result, staging, feature_class):
    final = worker_result.get('finalFeatureClass') or ''
    try:
        final_count = int(worker_result.get('finalCount'))
    except (TypeError, ValueError):
        return False
    if final_count <= 0 or not staging.is_dir():
        return False
    parts = final.replace('\\', '/').rsplit('/', 1)
    expected = host_env.host_path(staging).replace('\\', '/').rstrip('/')
    return (len(parts) == 2 and parts[0].rstrip('/') == expected
            and parts[1] == feature_class)


def build_status(run_id, output, staging, contract, declaration, source, t07_report):
    """The private T08 report skeleton; shared with the batch entry point."""
    return {'status': 'NOT_USABLE', 'stage': 'prepare', 'run': run_id,
            'output': str(output), 'staging': str(staging),
            'contracts': {'overlay': contract['contractId'],
                          'fields': 'T02-working-draft-fields'},
            'sourceDeclaration': declaration,
            'inputs': {'source': {'path': str(source)}},
            # Private traceability: the optional T07 report is located and its
            # role is recorded honestly either way.
            't07Report': ({'provided': True, 'path': str(Path(t07_report).resolve())}
                          if t07_report else {'provided': False, 'note': '未提供历史报告'})}


def record_success(status):
    # M2 remains a human gate; nothing here approves the draft.
    status['status'] = 'READY_FOR_M2_REVIEW'
    status['stage'] = 'complete'
    return 0


def run(args, *, report_id=None):
    declaration = source_declaration(args.source_version, args.source_confirmed_at)
    source = host_env.as_host_path(args.source_fc)
    # Optional historical traceability is checked before anything is created;
    # a contradiction stops the run with exit 2 and no output.
    trace = load_t07_report(args.t07_report, source) if args.t07_report else None
    container = fs_publish.source_container(source)
    # GDB/MDB feature classes are logical datasets, not named files on disk.
    # ArcPy checks the dataset itself in the worker.
    if not container.exists() or (source.suffix.lower() == '.shp' and not source.is_file()):
        raise host_env.Blocked('Source container does not exist')
    if t07.output_gdb_shape(args.output_gdb, args.output_feature_class) is None:
        raise host_env.Blocked('Output must be a new .gdb and a simple feature class name')
    output = host_env.as_host_path(args.output_gdb)
    report_dir = host_env.as_host_path(args.report_dir)
    if output.exists() or output.is_symlink():
        raise host_env.Blocked('Output already exists; never overwrite')
    if not output.parent.is_dir() or not report_dir.parent.is_dir():
        raise host_env.Blocked('Output and report parent directories must exist')
    for target in (output, report_dir, output.parent, report_dir.parent):
        if host_env.inside(target, container) or host_env.inside(target, ROOT):
            raise host_env.Blocked('Write path within the source container or the repository')
    if host_env.inside(output, report_dir) or host_env.inside(report_dir, output):
        raise host_env.Blocked('Report and output must be independent')
    scratch = host_env.ascii_scratch()
    if host_env.inside(scratch, container) or host_env.inside(scratch, ROOT) \
            or host_env.inside(scratch, output):
        raise host_env.Blocked('Windows TEMP overlaps protected locations')
    python = host_env.as_host_path(
        host_env.resolve_arcgis_python(getattr(args, 'arcgis_python', None)))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    specs = fs_publish.fields_from_contract()
    contract = t07.load_overlay_contract()
    _, allowed_names, _ = t06_rules.load()  # T08 only needs the legal current-name set.
    run_id = report_id or uuid.uuid4().hex
    report = report_dir / ('t08-%s.json' % run_id)
    staging = output.parent / ('.t08-%s.gdb' % uuid.uuid4().hex)
    status = build_status(run_id, output, staging, contract, declaration, source,
                          args.t07_report if trace else None)
    run_dir = None
    result = None
    exit_code = 3
    try:
        report_dir.mkdir(exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix='t08-', dir=str(scratch)))
        job, result = run_dir / 'job.json', run_dir / 'result.json'
        payload = build_payload(source, staging, args.output_feature_class, specs,
                                contract, allowed_names, declaration, trace)
        payload['result'] = host_env.host_path(result)
        job.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding='utf-8')
        status['stage'] = 'worker'
        copied_worker = run_dir / 'worker.py'
        shutil.copyfile(WORKER, copied_worker)
        for extra in WORKER_EXTRA:
            shutil.copyfile(extra, run_dir / extra.name)
        proc = launch([str(python), host_env.host_path(copied_worker), host_env.host_path(job)],
                      str(run_dir), args.timeout)
        (run_dir / 'worker.log').write_bytes(proc.stdout)
        if proc.returncode != 0:
            status['error'] = 'ArcPy worker failed (exit %d); see private result/log' \
                              % proc.returncode
        else:
            try:
                worker_result = json.loads(result.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                worker_result = None
            # The cross-layer key is workerStatus; a result using any other key
            # must never slip through as a pass.
            if not isinstance(worker_result, dict) \
                    or worker_result.get('workerStatus') != 'PASS':
                status['error'] = 'Worker did not return PASS on workerStatus'
            elif not result_gates_pass(worker_result):
                status['error'] = 'Worker result lacks passing H01-H07 gates'
            elif not staging_artifact_exists(worker_result, staging,
                                             args.output_feature_class):
                status['error'] = 'Staging does not hold the expected final feature class'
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
            # H07: the private report carries the full worker result (gate
            # facts, environment) whenever the worker produced one.
            status['worker'] = json.loads(result.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
    if fs_publish.write_status_report(report, status, 'T08'):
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
    parser.add_argument('--source-version', default=None,
                        help='Optional non-empty user declaration of the current T07 draft version')
    parser.add_argument('--source-confirmed-at', default=None,
                        help='Optional ISO-8601 time at which the user confirmed the draft version')
    parser.add_argument('--output-gdb', required=True)
    parser.add_argument('--output-feature-class', required=True)
    parser.add_argument('--report-dir', required=True)
    parser.add_argument('--t07-report', default=None,
                        help='Optional historical T07 private JSON for traceability')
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
        print('T08 BLOCKED: %s' % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # OS exceptions may embed private input or output paths.
        print('T08 BLOCKED (%s); inspect the private report when available'
              % type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
