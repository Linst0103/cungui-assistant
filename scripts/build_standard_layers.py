#!/usr/bin/env python3
"""T14: dissolve the confirmed design draft into the GHDLTB and GKBJ layers.

The hand operation being fixed is one Dissolve run per layer (GHDLTB on
GHDLMC+SSBJLX, GKBJ on GKBJLXMC, DISSOLVE_LINES + SINGLE_PART), with empty
SSBJLX strings normalized to NULL first (B7) and no sliver elimination (A7).
The frozen R08/R09 rule asset supplies the keys, markers, thresholds and
fingerprints; structural or semantic drift in it stops before the worker
starts (a CSV byte-only edit is recorded and reported, not rejected). Reuses the
verified pipeline pattern: strict preflight, an ASCII-path ArcGIS 10.8
Python 2.7 worker fed by a UTF-8 JSON job, and no-replace publication of the
checked staging GDB. A passing run yields READY_FOR_T16, not an approval.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

import build_io
import fs_publish
import host_env
import overlay_boundary_flags as t07
import r08_r09_rules

ROOT = fs_publish.ROOT
WORKER = Path(__file__).with_name('arcpy_t14_dissolve_layers.py')
WORKER_EXTRA = (Path(__file__).with_name('sr_frame.py'),)

T14_GATE_IDS = ('F01-input-and-version', 'F02-key-area-conservation',
                'F03-key-purity', 'F04-merge-sufficiency',
                'F05-area-coverage', 'F06-no-overlap', 'F07-single-part',
                'F08-private-traceability')
LAYERS = ('GHDLTB', 'GKBJ')
MARKER_YES = '是'
ISO_8601 = re.compile(r'^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?'
                      r'(Z|[+-]\d{2}:?\d{2})?)?$')


def source_declaration(version, confirmed_at):
    """Same optional statement T11 accepts; a half-filled one is a mistake."""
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


def build_payload(source, staging, contract, meta, resolved, declaration):
    """UTF-8 job; the rules section is a verbatim view of the frozen asset."""
    markers = [{'role': role['role'], 'field': role['field']}
               for role in contract['roles']]
    legal = list(contract['legalValues'])
    if MARKER_YES not in legal:
        raise host_env.Blocked('T04 contract legalValues lacks the affirmative '
                               'marker value %r' % MARKER_YES)
    return {
        'source': host_env.host_path(source),
        'staging': host_env.host_path(staging),
        'result': None,  # filled by the caller once the run directory exists
        'rules': {
            'asset': {'ruleVersion': meta['ruleVersion'],
                      'schemaVersion': meta['schemaVersion'],
                      'assetId': meta.get('assetId'),
                      'sha256': meta['sha256']},
            'fingerprints': resolved['fingerprints'],
            'srFactoryCode': resolved['sr']['matchesSnapshotFactoryCode'],
            'fusion': resolved['fusion'],
            'thresholds': resolved['thresholds'],
            'markers': markers,
            'markerLegal': legal,
            'markerYes': MARKER_YES,
            # 'Z' is the approved code-fixed R05 supplementary-flip value,
            # the same literal the T11 payload carries.
            'ssbjlxDomain': {'zValue': 'Z'},
        },
        'sourceDeclaration': declaration,
    }


def result_gates_pass(worker_result):
    gates = worker_result.get('gates') or {}
    if sorted(gates) != sorted(T14_GATE_IDS):
        return False
    return all(isinstance(gates[gate], dict) and gates[gate].get('pass') is True
               for gate in T14_GATE_IDS)


def staging_layers_exist(worker_result, staging):
    """Both layer FCs must be reported inside the staging GDB with features."""
    outputs = worker_result.get('outputs') or {}
    counts = worker_result.get('counts') or {}
    if not staging.is_dir():
        return False
    for layer in LAYERS:
        try:
            if int(counts.get(layer)) <= 0:
                return False
        except (TypeError, ValueError):
            return False
        if not build_io.reported_path_matches(outputs.get(layer) or '',
                                              staging, layer):
            return False
    return True



def load_rules(path):
    """Load the frozen R08/R09 asset; every drift stops before the worker starts."""
    try:
        return r08_r09_rules.load(path)
    except r08_r09_rules.RuleError as exc:
        raise host_env.Blocked('R08/R09 rule asset rejected: %s' % exc)


def run(*, source_fc, output_gdb, report_dir, rules=None, source_version=None,
        source_confirmed_at=None, arcgis_python=None, timeout=3600):
    declaration = source_declaration(source_version, source_confirmed_at)
    source = host_env.as_host_path(source_fc)
    container = fs_publish.source_container(source)
    if not container.exists() or (source.suffix.lower() == '.shp' and not source.is_file()):
        raise host_env.Blocked('Source container does not exist')
    if t07.output_gdb_shape(output_gdb, 'GHDLTB') is None:
        raise host_env.Blocked('Output must be a new .gdb path')
    output = host_env.as_host_path(output_gdb)
    report_dir = host_env.as_host_path(report_dir)
    scratch = build_io.preflight_write(output, report_dir, [container])
    python = host_env.as_host_path(host_env.resolve_arcgis_python(arcgis_python))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    rules_path = Path(r08_r09_rules.ASSET if rules is None else rules)
    meta, resolved = load_rules(rules_path)
    contract = t07.load_overlay_contract()
    run_id = uuid.uuid4().hex
    report = report_dir / ('t14-%s.json' % run_id)
    staging = output.parent / ('.t14-%s.gdb' % uuid.uuid4().hex)
    status = {'status': 'NOT_USABLE', 'stage': 'prepare', 'run': run_id,
              'output': str(output), 'staging': str(staging),
              'sourceDeclaration': declaration,
              'rules': {'file': rules_path.name,
                        'path': meta['assetPath'],
                        'ruleVersion': meta['ruleVersion'],
                        'schemaVersion': meta['schemaVersion'],
                        'sha256': meta['sha256']},
              'inputs': {'source': {'path': str(source)}}}
    run_dir = None
    result = None
    worker_result = None
    exit_code = 3
    written = 'no'
    try:
        report_dir.mkdir(exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix='t14-', dir=str(scratch)))
        result = run_dir / 'result.json'
        payload = build_payload(source, staging, contract, meta, resolved, declaration)
        payload['result'] = host_env.host_path(result)
        payload['scratch'] = host_env.host_path(run_dir / 'scratch')
        status['stage'] = 'worker'
        returncode, worker_result = build_io.run_worker(
            python, WORKER, WORKER_EXTRA, payload, run_dir, timeout)
        if returncode != 0:
            status['error'] = 'ArcPy worker failed (exit %d); see private result/log' \
                              % returncode
        elif not isinstance(worker_result, dict) \
                or worker_result.get('workerStatus') != 'PASS':
            status['error'] = 'Worker did not return PASS on workerStatus'
        elif not result_gates_pass(worker_result):
            status['error'] = 'Worker result lacks passing F01-F08 gates'
        elif not staging_layers_exist(worker_result, staging):
            status['error'] = 'Staging does not hold both fused layers with features'
        else:
            written = build_io.publish_staging(
                fs_publish.publish_no_replace, staging, output, run_dir, status)
            if written == 'yes':
                status['status'] = 'READY_FOR_T16'
                exit_code = 0
            else:
                exit_code = 3
    except (OSError, ValueError, subprocess.TimeoutExpired, host_env.Blocked) as exc:
        status['error'] = str(exc) or type(exc).__name__
        exit_code = 3
    return build_io.finish(report, status, exit_code, written, run_dir,
                           worker_result)


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-fc', required=True,
                        help='Confirmed human-design draft from T11 (polygon FC)')
    parser.add_argument('--source-version', default=None,
                        help='Optional non-empty user declaration of the confirmed '
                             'draft version')
    parser.add_argument('--source-confirmed-at', default=None,
                        help='Optional ISO-8601 confirmation time matching the version')
    parser.add_argument('--rules', default=None,
                        help='Frozen R08/R09 rule asset JSON')
    parser.add_argument('--output-gdb', required=True,
                        help='New file GDB to receive the GHDLTB and GKBJ layers')
    parser.add_argument('--report-dir', required=True)
    parser.add_argument('--arcgis-python', default=None,
                        help='ArcGIS Desktop py2.7 interpreter; resolved from '
                             'CUNGUI_ARCGIS_PYTHON or the registry when omitted')
    parser.add_argument('--timeout', type=int, default=3600)
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error('timeout must be positive')
    try:
        outcome = run(**vars(args))
    except host_env.Blocked as exc:
        print('T14 BLOCKED: %s' % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print('T14 BLOCKED (%s); inspect the private report when available'
              % type(exc).__name__, file=sys.stderr)
        return 2
    if outcome['report_error'] is not None:
        print('T14 report write failed (%s); no report on disk; output, if '
              'published, is NOT certified' % outcome['report_error'], file=sys.stderr)
        return 3
    print('T14 %s; private report in requested report directory'
          % outcome['detail']['status'])
    return outcome['rc']


if __name__ == '__main__':
    sys.exit(main())
