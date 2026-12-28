#!/usr/bin/env python3
"""T16: standardize the seven-layer planning database into a fresh MDB.

The hand operation being fixed: create the empty planning database (MDB,
three feature datasets, all fields from the T01 snapshot), load the five
generated layers from their sources, standardize the facility layers, write
the derived fields in the final library, then check everything before the
database is handed over. Family pattern (T05/T07/T11/T14/T15): strict
preflight, an ASCII-path ArcGIS 10.8 Python 2.7 worker fed by a UTF-8 JSON
job, gates S01-S05 inside the worker, and no-replace publication of the
checked staging MDB (File.Move, with the access-lock check first). A passing
run yields READY_FOR_M4_REVIEW - a candidate for human review, never an
approval. Every business constant comes from the frozen R08/R09 asset.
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
import r08_r09_rules

ROOT = fs_publish.ROOT
WORKER = Path(__file__).with_name('arcpy_t16_standardize_database.py')
# The T16 worker imports the shared fixed-frame equivalence module.
WORKER_EXTRA = (Path(__file__).with_name('sr_frame.py'),)
T16_GATE_IDS = ('S01-input-and-version', 'S02-structure', 'S03-geometry-keeping',
                'S04-derived-fields', 'S05-cross-layer-coverage')
MAIN_LAYERS = ('JQDLTB', 'GHDLTB', 'GKBJ', 'CJDCQ', 'CJDCQJX')
VILLAGE_CODE = re.compile(r'^[0-9]{12}$')


def build_rules_view(asset, meta, resolved):
    """The rule sections the T16 worker needs, all traceable to the asset."""
    lookups = {}
    for entry in asset['codeTables']['nameToCodeLookups']:
        if entry.get('tool') != 'T16':
            continue
        target_parts, input_parts = entry['target'].split('.'), entry['input'].split('.')
        # The facility pair entries (not script-checked anymore) have
        # prose targets and are skipped here like any non-lookup entry.
        if len(target_parts) != 2 or len(input_parts) != 2:
            continue
        target_layer, target_field = target_parts
        input_layer, input_field = input_parts
        table = entry.get('table')
        if table not in ('codes03', 'gkbjlx'):
            raise ValueError('R08_R09 lookup %s has unsupported table: %r'
                             % (entry.get('id'), table))
        lookups[target_layer] = {'id': entry['id'], 'target': target_field,
                                 'input': input_field, 'table': table,
                                 'onNotFound': entry['onNotFound']}
    area_fields = {}
    for entry in asset['areaRules']:
        if entry.get('tool') != 'T16':
            continue
        layer, field = entry['target'].split('.')
        area_fields[layer] = field
    schema = resolved['schema']
    # The snapshot records the geometry type on the SHAPE field; lift it to
    # the layer level so the worker can build the feature classes.
    for layer, spec in schema.items():
        if not spec.get('geometryType'):
            for field in spec['fields']:
                if field['name'].upper() == 'SHAPE' and field.get('geometryDef'):
                    spec['geometryType'] = field['geometryDef']['geometryType']
            if not spec.get('geometryType'):
                raise ValueError('Snapshot schema for %s lacks a geometry type'
                                 % layer)
    return {
        'asset': {'assetId': meta['assetId'], 'ruleVersion': meta['ruleVersion'],
                  'schemaVersion': meta['schemaVersion'],
                  'confirmedDate': meta['confirmedDate'],
                  'sha256': meta['sha256']},
        'fingerprints': resolved['fingerprints'],
        'srFactoryCode': resolved['sr']['matchesSnapshotFactoryCode'],
        'schema': resolved['schema'],
        'layerCodes': dict((layer, resolved['layerCodes'][layer])
                           for layer in resolved['schema']),
        'ysdm': resolved['ysdm'],
        'codes03': resolved['codes03'],
        'gkbjlx': resolved['gkbjlx'],
        'thresholds': resolved['thresholds'],
        'layerFields': dict((layer, [{'name': field['name'],
                                      'sourceType': field['sourceType'],
                                      'tool': field.get('tool')}
                                     for field in asset['layers'][layer]['fields']])
                            for layer in resolved['schema']),
        'lookups': lookups,
        'areaFields': area_fields,
    }


def build_payload(sources, scratch, staging, village_code, rules_view, result,
                  explicit_facility_layers=()):
    return {
        # Explicit per-layer facility sources must fail closed when the named
        # feature class is missing, unlike the workspace mode.
        'explicitFacilityLayers': sorted(explicit_facility_layers),
        'sources': dict((layer, host_env.host_path(src) if src else None)
                        for layer, src in sources.items()),
        'scratch': host_env.host_path(scratch),
        'staging': host_env.host_path(staging),
        'villageCode': village_code,
        'rules': rules_view,
        'result': host_env.host_path(result),
    }


def result_gates_pass(worker_result):
    gates = worker_result.get('gates') or {}
    if sorted(gates) != sorted(T16_GATE_IDS):
        return False
    return all(isinstance(gates[gate], dict) and gates[gate].get('pass') is True
               for gate in T16_GATE_IDS)


def staging_mdb_exists(worker_result, staging):
    """The staging MDB file must exist after a passing worker run."""
    return staging.is_file()


def run(*, jqdltb_fc=None, ghdltb_fc=None, gkbj_fc=None, cjdcq_fc=None,
        cjdcqjx_fc=None, facility_source=None, ggjcssd_source=None,
        ghggjcssd_source=None, village_code, output_mdb, report_dir, rules=None,
        arcgis_python=None, timeout=3600):
    village = village_code.strip()
    if not VILLAGE_CODE.match(village):
        raise host_env.Blocked('The village code must be exactly 12 digits')
    layer_args = {'JQDLTB': jqdltb_fc, 'GHDLTB': ghdltb_fc, 'GKBJ': gkbj_fc,
                  'CJDCQ': cjdcq_fc, 'CJDCQJX': cjdcqjx_fc}
    provided = [layer for layer in MAIN_LAYERS if layer_args[layer]]
    if not provided:
        raise host_env.Blocked('T16 needs at least one source layer')
    if not str(output_mdb).lower().endswith('.mdb'):
        raise host_env.Blocked('Output must be a new .mdb file')
    output = host_env.as_host_path(output_mdb)
    report_dir = host_env.as_host_path(report_dir)
    sources = {}
    containers = []
    for layer in MAIN_LAYERS:
        raw = layer_args[layer]
        if not raw:
            sources[layer] = None
            continue
        source = host_env.as_host_path(raw)
        container = fs_publish.source_container(source)
        containers.append(container)
        if not container.exists() or (source.suffix.lower() == '.shp'
                                      and not source.is_file()):
            raise host_env.Blocked('Source container does not exist: %s' % layer)
        sources[layer] = str(source)
    explicit = [layer for layer, raw in
                (('GGJCSSD', ggjcssd_source),
                 ('GHGGJCSSD', ghggjcssd_source)) if raw]
    if facility_source and explicit:
        raise host_env.Blocked('--facility-source cannot be combined with '
                               '--ggjcssd-source / --ghggjcssd-source')
    if explicit:
        # One named feature class per layer: the container is protected but the
        # layer itself is checked by the worker, which must block (not fall
        # back to an empty layer) when the explicit source is missing.
        for layer, raw in (('GGJCSSD', ggjcssd_source),
                           ('GHGGJCSSD', ghggjcssd_source)):
            if not raw:
                sources[layer] = None
                continue
            source = host_env.as_host_path(raw)
            container = fs_publish.source_container(source)
            containers.append(container)
            if not container.exists() or (source.suffix.lower() == '.shp'
                                          and not source.is_file()):
                raise host_env.Blocked('Explicit facility source container does '
                                       'not exist: %s' % layer)
            sources[layer] = str(source)
    elif facility_source:
        facility = host_env.as_host_path(facility_source)
        if facility.suffix.lower() not in ('.gdb', '.mdb'):
            raise host_env.Blocked('The facility working draft must be a GDB or MDB workspace')
        # 工作空间必须真实存在 (.gdb 是目录, .mdb 是文件),
        # 否则 worker 会把两层都当"未提供"建成空层照常发布。只缺某一层
        # 时仍按空层处理, worker 侧逻辑不变。
        if facility.suffix.lower() == '.gdb' and not facility.is_dir():
            raise host_env.Blocked('Facility workspace does not exist: %s' % facility_source)
        if facility.suffix.lower() == '.mdb' and not facility.is_file():
            raise host_env.Blocked('Facility workspace does not exist: %s' % facility_source)
        containers.append(facility)
        sources['GGJCSSD'] = str(facility / 'GGJCSSD')
        sources['GHGGJCSSD'] = str(facility / 'GHGGJCSSD')
    else:
        sources['GGJCSSD'] = None
        sources['GHGGJCSSD'] = None
    scratch = build_io.preflight_write(output, report_dir, containers)
    rules_path = Path(r08_r09_rules.ASSET if rules is None else rules)
    meta, resolved = load_rules(rules_path)
    rules_view = build_rules_view(read_asset(rules_path), meta, resolved)
    python = host_env.as_host_path(host_env.resolve_arcgis_python(arcgis_python))
    if not python.is_file():
        raise host_env.Blocked('ArcGIS Desktop Python executable not found')
    run_id = uuid.uuid4().hex
    report = report_dir / ('t16-%s.json' % run_id)
    # No leading dot: Access/ODBC refuses to create a dot-named database and
    # instead pops a modal "create Access database" dialog that hangs the
    # worker (seen live). A visible leftover file is acceptable; a hidden
    # hang is not.
    staging = output.parent / ('t16-staging-%s.mdb' % uuid.uuid4().hex)
    status = {'status': 'NOT_USABLE', 'stage': 'prepare', 'run': run_id,
              'output': str(output), 'staging': str(staging),
              'villageCode': village,
              'rules': {'file': rules_path.name,
                        'ruleVersion': meta['ruleVersion'],
                        'schemaVersion': meta['schemaVersion'],
                        'sha256': meta['sha256'],
                        'path': meta['assetPath']},
              'inputs': {'sources': dict((layer, sources[layer])
                                   for layer in sources if sources[layer])},
              'explicitFacilityLayers': sorted(explicit)}
    run_dir = None
    result = None
    worker_result = None
    exit_code = 3
    written = 'no'
    try:
        report_dir.mkdir(exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix='t16-', dir=str(scratch)))
        result = run_dir / 'result.json'
        payload = build_payload(sources, run_dir / 'scratch', staging, village,
                                rules_view, result, explicit)
        status['stage'] = 'worker'
        returncode, worker_result = build_io.run_worker(
            python, WORKER, WORKER_EXTRA, payload, run_dir, timeout)
        # 单步脚本沿用历史 3: gate = 2 只在 cungui draft / cungui build 编排层
        # 按 workerStatus 映射, 本脚本不对外改单步契约。
        if not isinstance(worker_result, dict):
            status['error'] = 'ArcPy worker failed (exit %d) without a usable result' \
                              % returncode
        elif worker_result.get('workerStatus') != 'PASS':
            # 本 worker 自报 FAIL 时也退 3, 所以先按 workerStatus 判; 否则数据硬门会
            # 被写成"报了 PASS 却退非零", 指向错误证据。退码本身仍沿用历史 3。
            status['error'] = 'Worker did not return PASS on workerStatus'
        elif returncode:
            # PASS + 非零退码是自相矛盾的结果, 以"执行未完成"处理, 不发布 staging。
            status['error'] = 'ArcPy worker exited %d but reported PASS; refusing to publish' \
                              % returncode
        elif not result_gates_pass(worker_result):
            status['error'] = 'Worker result lacks passing S01-S05 gates'
        elif not staging_mdb_exists(worker_result, staging):
            status['error'] = 'Staging MDB does not exist'
        else:
            # No leading-dot staging name (see above) and a no-replace
            # move: an MDB actually held open by Access would fail the
            # move on its own, so there is no lock-file guard here.
            written = build_io.publish_staging(
                fs_publish.publish_mdb_no_replace, staging, output, run_dir, status)
            if written == 'yes':
                # Human review remains mandatory; the candidate is never self-approved.
                status['status'] = 'READY_FOR_M4_REVIEW'
                exit_code = 0
            else:
                exit_code = 3
    except (OSError, ValueError, subprocess.TimeoutExpired, host_env.Blocked) as exc:
        status['error'] = str(exc) or type(exc).__name__
        exit_code = 3
    return build_io.finish(report, status, exit_code, written, run_dir,
                           worker_result)


def read_asset(path):
    with open(path, encoding='utf-8') as stream:
        return json.load(stream)


def load_rules(path):
    """Load the frozen R08/R09 asset; every drift stops before the worker starts."""
    try:
        return r08_r09_rules.load(path)
    except r08_r09_rules.RuleError as exc:
        raise host_env.Blocked('R08/R09 rule asset rejected: %s' % exc)


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--jqdltb-fc', default=None,
                        help='T06 product: the third-survey parcel layer')
    parser.add_argument('--ghdltb-fc', default=None,
                        help='T14 output: fused planning land parcels')
    parser.add_argument('--gkbj-fc', default=None,
                        help='T14 output: fused control boundaries')
    parser.add_argument('--cjdcq-fc', default=None, help='T15 output: survey area')
    parser.add_argument('--cjdcqjx-fc', default=None,
                        help='T15 output: survey area boundary lines')
    parser.add_argument('--facility-source', default=None,
                        help='Working-draft workspace (GDB or MDB) holding '
                             'one or both of GGJCSSD and GHGGJCSSD; the '
                             'workspace itself must exist')
    parser.add_argument('--ggjcssd-source', default=None,
                        help='Explicit current-facility point feature class '
                             '(GDB/MDB workspace + feature class, or .shp); '
                             'mutually exclusive with --facility-source')
    parser.add_argument('--ghggjcssd-source', default=None,
                        help='Explicit planned-facility point feature class '
                             '(GDB/MDB workspace + feature class, or .shp); '
                             'mutually exclusive with --facility-source')
    parser.add_argument('--village-code', required=True,
                        help='12-digit village administrative code used in BSM')
    parser.add_argument('--rules', default=None,
                        help='Frozen R08/R09 rule asset JSON')
    parser.add_argument('--output-mdb', required=True)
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
        print('T16 BLOCKED: %s' % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print('T16 BLOCKED (%s); inspect the private report when available'
              % type(exc).__name__, file=sys.stderr)
        return 2
    if outcome['report_error'] is not None:
        print('T16 report write failed (%s); no report on disk; output, if '
              'published, is NOT certified' % outcome['report_error'], file=sys.stderr)
        return 3
    print('T16 %s; private report in requested report directory'
          % outcome['detail']['status'])
    return outcome['rc']


if __name__ == '__main__':
    sys.exit(main())
