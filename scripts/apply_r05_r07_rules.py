#!/usr/bin/env python3
"""T11: apply the approved R05 blank+Z write and R07 control classification.

Reuses the verified T08 pattern: strict preflight, an ASCII-path ArcGIS 10.8
Python 2.7 worker fed by a UTF-8 JSON job, and no-replace publication of a
checked staging GDB. The business writes are exactly the three approved ones:
GHDLMC='留白用地'+SSBJLX='Z' on development-
boundary pieces (code-fixed R05), SSBJLX='Z' on R07-1040 hits (from the CSV),
and GKBJLXMC by first-hit R07 priority. Everything R07 classifies comes from
``workflow_rules/R07_管控分类规则.csv`` at run time. All inputs, reports and
output stay outside the repository; terminal output never carries paths,
values, or statistics. A passing run yields a candidate for M3 human review,
never an approval.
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
import r07_rules
import t06_rules

ROOT = fs_publish.ROOT
WORKER = Path(__file__).with_name('arcpy_t11_apply_r05_r07_rules.py')
# The T11 worker imports the shared draft-field rules module and the
# single R07 evaluation module; both are staged next to worker.py.
WORKER_EXTRA = (Path(__file__).with_name('draft_field_rules.py'),
                Path(__file__).with_name('r07_classify.py'))
DEFAULT_RULES = r07_rules.RULES_CSV

# The worker result must record exactly these seven passing gates (A07 was a
# tautology and is gone; the remaining gate numbers keep their names).
T11_GATE_IDS = ('A01-input-and-version', 'A02-rule-binding',
                'A03-r05-blank-and-z', 'A04-three-line-mutex',
                'A05-r07-classification', 'A06-no-unauthorized-change',
                'A08-private-traceability')
# R05's supplement value; R07-1030 reads the same
# value, which the rule loader re-checks against this constant.
Z_VALUE = 'Z'
# The affirmative marker value from the T04 contract legalValues. The contract
# has no separate field naming it, so it is defined here once and
# validated against the contract's legalValues before the worker starts.
MARKER_YES = '是'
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


def build_payload(source, staging, feature_class, specs, contract, jqdl_allowed,
                  ghdl_allowed, gkbj_domain, rules, declaration):
    """Assemble the UTF-8 job; Chinese values only travel inside this JSON."""
    marker_fields = [role['field'] for role in contract['roles']]
    if MARKER_YES not in contract['legalValues']:
        # The affirmative value must still be a legal marker value; a
        # contract that lost it is a premise failure, not a silent rewrite.
        raise host_env.Blocked('T04 contract legalValues lacks the affirmative '
                          'marker value %r' % MARKER_YES)
    evaluable = set(marker_fields) | {'GHDLMC', 'SSBJLX'}
    for rule in rules['rules']:
        if rule['conditionOp'] != 'ELSE' and rule['conditionField'] not in evaluable:
            raise host_env.Blocked('R07 rule %s conditions on %s which T11 cannot '
                              'evaluate' % (rule['ruleId'], rule['conditionField']))
    r05_marker = next((role['field'] for role in contract['roles']
                       if role['role'] == 'urban_development_boundary'), None)
    if r05_marker is None:
        raise host_env.Blocked('T04 contract lacks the urban development boundary role')
    return {
        'source': host_env.host_path(source),
        'staging': host_env.host_path(staging),
        'featureClass': feature_class,
        'result': None,  # filled by the caller once the run directory exists
        'fields': specs,
        'markers': [{'role': role['role'], 'field': role['field'],
                     'length': 50, 'alias': role['field'],
                     'sequence': role['sequence']}
                    for role in contract['roles']],
        'markerLegal': list(contract['legalValues']),
        'markerYes': MARKER_YES,
        'jqdlmc': {'field': 'JQDLMC', 'allowed': sorted(jqdl_allowed)},
        'ghdlmc': {'field': 'GHDLMC', 'allowed': sorted(ghdl_allowed)},
        'gkbjlxmc': {'field': 'GKBJLXMC', 'domain': sorted(gkbj_domain)},
        'r05': {'markerField': r05_marker,
                'blankName': r07_rules.BLANK_NAME,
                'blankCode': r07_rules.BLANK_CODE, 'zValue': Z_VALUE},
        'r07': {'schemaVersion': rules['schemaVersion'],
                'ruleVersion': rules['ruleVersion'],
                'confirmedDate': rules['confirmedDate'],
                'sourceFile': rules['sourceFile'], 'sha256': rules['sha256'],
                'rules': rules['rules']},
        'sourceDeclaration': declaration,
        'contracts': {'overlay': contract['contractId'],
                      'fields': 'T02-working-draft-fields'},
    }


def result_gates_pass(worker_result):
    gates = worker_result.get('gates') or {}
    if sorted(gates) != sorted(T11_GATE_IDS):
        return False
    return all(isinstance(gates[gate], dict) and gates[gate].get('pass') is True
               for gate in T11_GATE_IDS)


def staging_artifact_exists(worker_result, staging, feature_class):
    """The staging GDB must exist and hold the expected final feature class."""
    final = worker_result.get('finalFeatureClass') or ''
    try:
        final_count = int(worker_result.get('finalCount'))
    except (TypeError, ValueError):
        return False
    if final_count <= 0 or not staging.is_dir():
        return False
    return build_io.reported_path_matches(final, staging, feature_class)



def load_rules(path, contract):
    """Load the R07 asset; every drift stops the run before any worker starts.

    The T04 contract and the R05 Z constant are passed through so the loader
    can run the two approved condition-value checks. RuleError
    propagates: the run's own report is written with
    reason='rule_asset_rejected' (exit 2) instead of a bare BLOCKED line
    without a report.
    """
    return r07_rules.load(
        path, marker_legal=list(contract['legalValues']),
        marker_fields=[role['field'] for role in contract['roles']],
        z_value=Z_VALUE)


def run(*, source_fc, output_gdb, output_feature_class, report_dir,
        source_version=None, source_confirmed_at=None, rules_path=None,
        arcgis_python=None, timeout=3600):
    declaration = source_declaration(source_version, source_confirmed_at)
    source = host_env.as_host_path(source_fc)
    container = fs_publish.source_container(source)
    # GDB/MDB feature classes are logical datasets, not named files on disk.
    # ArcPy checks the dataset itself in the worker.
    if not container.exists() or (source.suffix.lower() == '.shp' and not source.is_file()):
        raise host_env.Blocked('Source container does not exist')
    if t07.output_gdb_shape(output_gdb, output_feature_class) is None:
        raise host_env.Blocked('Output must be a new .gdb and a simple feature class name')
    output = host_env.as_host_path(output_gdb)
    report_dir = host_env.as_host_path(report_dir)
    scratch = build_io.preflight_write(output, report_dir, [container])
    contract = t07.load_overlay_contract()
    run_id = uuid.uuid4().hex
    report = report_dir / ('t11-%s.json' % run_id)
    staging = output.parent / ('.t11-%s.gdb' % uuid.uuid4().hex)
    status = {'status': 'NOT_USABLE', 'stage': 'prepare', 'run': run_id,
              'output': str(output), 'staging': str(staging),
              'contracts': {'overlay': contract['contractId'],
                            'fields': 'T02-working-draft-fields'},
              'sourceDeclaration': declaration,
              'inputs': {'source': {'path': str(source)}}}
    run_dir = None
    result = None
    worker_result = None
    exit_code = 3
    written = 'no'
    try:
        # 报告目录先行创建: 资产被拒时报告也必须能落盘。目录建不
        # 出来 (被文件占位等) 仍是执行失败, 退出 3。
        report_dir.mkdir(exist_ok=True)
        # 生产路径: 用户提供的 R07 资产被拒时也写报告
        # (reason='rule_asset_rejected', 退出 2), 不再只给一行 BLOCKED。
        # 资产加载在 ArcPy setup 之前: 漂移在 worker 尚未启动时就拦下。
        rules = load_rules(Path(DEFAULT_RULES if rules_path is None else rules_path),
                           contract)
        status['rules'] = {'file': rules['sourceFile'], 'ruleVersion': rules['ruleVersion'],
                           'schemaVersion': rules['schemaVersion'],
                           'confirmedDate': rules['confirmedDate'],
                           'sha256': rules['sha256']}
        python = host_env.as_host_path(
            host_env.resolve_arcgis_python(arcgis_python))
        if not python.is_file():
            raise host_env.Blocked('ArcGIS Desktop Python executable not found')
        specs = fs_publish.fields_from_contract()
        _, jqdl_allowed, _ = t06_rules.load()  # legal JQDLMC names only
        ghdl_allowed = frozenset(r07_rules.load_ghdlmc_domain())
        gkbj_domain = r07_rules.load_gkbjlxmc_domain()
        run_dir = Path(tempfile.mkdtemp(prefix='t11-', dir=str(scratch)))
        result = run_dir / 'result.json'
        payload = build_payload(source, staging, output_feature_class, specs,
                                contract, jqdl_allowed, ghdl_allowed, gkbj_domain,
                                rules, declaration)
        payload['result'] = host_env.host_path(result)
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
            status['error'] = 'Worker result lacks every passing A-gate'
        elif not staging_artifact_exists(worker_result, staging,
                                         output_feature_class):
            status['error'] = 'Staging does not hold the expected final feature class'
        else:
            written = build_io.publish_staging(
                fs_publish.publish_no_replace, staging, output, run_dir, status)
            if written == 'yes':
                # M3 remains a human gate; a candidate is never self-approved.
                status['status'] = 'READY_FOR_M3_REVIEW'
                exit_code = 0
            else:
                status['reason'] = 'publish'
                exit_code = 3
    except host_env.Blocked as exc:
        status['error'] = str(exc) or type(exc).__name__
        # Premise failure inside the prepared run: the report records
        # the reason category and the run stops with exit code 2.
        status['reason'] = 'precondition'
        exit_code = 2
    except r07_rules.RuleError as exc:
        status['error'] = str(exc) or type(exc).__name__
        status['reason'] = 'rule_asset_rejected'
        exit_code = 2
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        status['error'] = str(exc) or type(exc).__name__
        status['reason'] = 'execution'
        exit_code = 3
    return build_io.finish(report, status, exit_code, written, run_dir,
                           worker_result)


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-fc', required=True)
    parser.add_argument('--source-version', default=None,
                        help='Optional non-empty user declaration of the confirmed '
                             'human-design draft version')
    parser.add_argument('--source-confirmed-at', default=None,
                        help='Optional ISO-8601 time at which the user confirmed '
                             'the version')
    parser.add_argument('--r07-rules', dest='rules_path', default=None,
                        help='Approved R07 classification rule CSV (user-confirmed version)')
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
        outcome = run(**vars(args))
    except host_env.Blocked as exc:
        print('T11 BLOCKED: %s' % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # OS exceptions may embed private input or output paths.
        print('T11 BLOCKED (%s); inspect the private report when available'
              % type(exc).__name__, file=sys.stderr)
        return 2
    if outcome['report_error'] is not None:
        print('T11 report write failed (%s); no report on disk; output, if '
              'published, is NOT certified' % outcome['report_error'], file=sys.stderr)
        return 3
    print('T11 %s; private report in requested report directory'
          % outcome['detail']['status'])
    return outcome['rc']


if __name__ == '__main__':
    sys.exit(main())
