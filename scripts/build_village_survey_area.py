#!/usr/bin/env python3
"""T15: build the village survey area (CJDCQ + CJDCQJX) from the third survey.

Family pattern (T05/T07/T11): strict preflight in Windows py3, one UTF-8 JSON job
through the verified PowerShell/ArcPy channel, an isolated ASCII-path staging
GDB checked by gates V01-V06 inside the worker, no-replace publication, and a
private report outside the repository. Exit codes: 0 published candidate,
2 preflight block (no worker, no output), 3 worker/gate/publish failure or
private report write failure (the output may already be published when only
reporting fails). The R08/R09 rule asset (frozen at Gate B2) supplies every
business constant; no rule value is kept in this file.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

import build_io
import fs_publish
import host_env
import r08_r09_rules

ROOT = fs_publish.ROOT
WORKER = Path(__file__).with_name('arcpy_t15_village_survey_area.py')
WORKER_EXTRA = (Path(__file__).with_name('sr_frame.py'),)
T15_GATE_IDS = ('V01-input-and-version', 'V02-area-coverage', 'V03-part-shape',
                'V04-boundary-lines', 'V05-attributes', 'V06-private-traceability')


def build_payload(source, scratch, staging, village_name, resolved, result):
    """Assemble the UTF-8 job; Chinese values only travel inside this JSON."""
    meta, rules = resolved
    constants = rules['constants']
    return {
        'source': host_env.host_path(source),
        'scratch': host_env.host_path(scratch),
        'staging': host_env.host_path(staging),
        'result': host_env.host_path(result),
        'villageName': village_name,
        'rules': {
            'asset': {'assetId': meta['assetId'], 'ruleVersion': meta['ruleVersion'],
                      'schemaVersion': meta['schemaVersion'],
                      'confirmedDate': meta['confirmedDate']},
            'fingerprints': rules['fingerprints'],
            'srFactoryCode': rules['sr']['matchesSnapshotFactoryCode'],
            'constants': {'JXLX': {'value': constants['CN-JXLX']['value']},
                          'JXXZ': {'value': constants['CN-JXXZ']['value']},
                          'ZLDWDM': {'value': constants['CN-ZLDWDM-SUFFIX']['value'],
                                     'totalLength': constants['CN-ZLDWDM-SUFFIX']['totalLength']}},
            'domains': rules['domains'],
            'sourceFields': {'villageCodeField': 'ZLDWDM'},
            'outputs': {'polygon': 'CJDCQ', 'lines': 'CJDCQJX'},
            'thresholds': rules['thresholds'],
        },
    }


def result_gates_pass(worker_result):
    gates = worker_result.get('gates') or {}
    if sorted(gates) != sorted(T15_GATE_IDS):
        return False
    return all(isinstance(gates[gate], dict) and gates[gate].get('pass') is True
               for gate in T15_GATE_IDS)


def staging_artifacts_exist(worker_result, staging):
    outputs = worker_result.get('outputs') or {}
    # The worker reports Windows paths; staging is a host path here.
    expected = {name: host_env.host_path(staging / name) for name in ('CJDCQ', 'CJDCQJX')}
    if sorted(outputs) != sorted(expected):
        return False
    # Compare each layer against its own expected path. Comparing two sorted
    # value lists instead would accept a swapped CJDCQ/CJDCQJX pair, because
    # both paths stay inside the staging GDB and the set of values is equal.
    return all(build_io.reported_path_matches(outputs[name], staging, name)
               for name in expected)


def run(*, source_fc, village_name, output_gdb, report_dir, rules=None,
        arcgis_python=None, timeout=3600):
    source = host_env.as_host_path(source_fc)
    container = fs_publish.source_container(source)
    if not container.exists() or (source.suffix.lower() == '.shp' and not source.is_file()):
        raise host_env.Blocked('Source container does not exist')
    if not str(output_gdb).lower().endswith('.gdb'):
        raise host_env.Blocked('Output must be a new .gdb')
    output = host_env.as_host_path(output_gdb)
    report_dir = host_env.as_host_path(report_dir)
    if not village_name or not village_name.strip():
        raise host_env.Blocked('The village survey area name parameter is required (C3)')
    scratch = build_io.preflight_write(output, report_dir, [container])
    rules_path = Path(r08_r09_rules.ASSET if rules is None else rules)
    resolved = load_rules(rules_path)
    python = host_env.as_host_path(host_env.resolve_arcgis_python(arcgis_python))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    run_id = uuid.uuid4().hex
    report = report_dir / ('t15-%s.json' % run_id)
    staging = output.parent / ('.t15-%s.gdb' % uuid.uuid4().hex)
    status = {'status': 'NOT_USABLE', 'stage': 'prepare', 'run': run_id,
              'output': str(output), 'staging': str(staging),
              'rules': {'file': rules_path.name,
                        'path': resolved[0]['assetPath'],
                        'ruleVersion': resolved[0]['ruleVersion'],
                        'schemaVersion': resolved[0]['schemaVersion'],
                        'sha256': resolved[0]['sha256']},
              'inputs': {'source': {'path': str(source)}}}
    run_dir = None
    result = None
    worker_result = None
    exit_code = 3
    written = 'no'
    try:
        report_dir.mkdir(exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix='t15-', dir=str(scratch)))
        result = run_dir / 'result.json'
        payload = build_payload(source, run_dir / 'scratch.gdb', staging,
                                village_name, resolved, result)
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
            status['error'] = 'Worker result lacks passing V01-V06 gates'
        elif not staging_artifacts_exist(worker_result, staging):
            status['error'] = 'Staging does not hold CJDCQ and CJDCQJX'
        else:
            written = build_io.publish_staging(
                fs_publish.publish_no_replace, staging, output, run_dir, status)
            if written == 'yes':
                status['status'] = 'READY_FOR_T16'
                status['counts'] = worker_result.get('counts')
                status['villageCodeMasked'] = worker_result.get('villageCodeMasked')
                exit_code = 0
            else:
                exit_code = 3
    except (OSError, ValueError, subprocess.TimeoutExpired, host_env.Blocked) as exc:
        status['error'] = str(exc) or type(exc).__name__
        exit_code = 3
    return build_io.finish(report, status, exit_code, written, run_dir,
                           worker_result)


def load_rules(path):
    try:
        return r08_r09_rules.load(path)
    except r08_r09_rules.RuleError as exc:
        raise host_env.Blocked('R08/R09 rule asset rejected: %s' % exc)


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-fc', required=True,
                        help='Third-survey extraction layer used by T05 (read-only)')
    parser.add_argument('--village-name', required=True,
                        help='CJDCQ.ZLDWMC value for this run (C3 parameter)')
    parser.add_argument('--rules', default=None,
                        help='R08/R09 rule asset JSON (frozen at Gate B2)')
    parser.add_argument('--output-gdb', required=True)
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
        print('T15 BLOCKED: %s' % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # OS exceptions may embed private input or output paths.
        print('T15 BLOCKED (%s); inspect the private report when available'
              % type(exc).__name__, file=sys.stderr)
        return 2
    if outcome['report_error'] is not None:
        print('T15 report write failed (%s); no report on disk; output, if '
              'published, is NOT certified' % outcome['report_error'], file=sys.stderr)
        return 3
    print('T15 %s; private report in requested report directory'
          % outcome['detail']['status'])
    return outcome['rc']


if __name__ == '__main__':
    sys.exit(main())
