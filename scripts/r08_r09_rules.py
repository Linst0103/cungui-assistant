#!/usr/bin/env python3
"""R08/R09 asset loader for T14/T15/T16.

The business rules for R08/R09 live in
``workflow_rules/R08_R09_成果生成规则.json`` (ruleVersion 2026-12-23-r9)
plus ``workflow_rules/规划地类代码表.csv`` and the T01 structure snapshot.
Nothing in this module keeps a second copy of any rule: it loads, validates,
and resolves the lookup tables the workers need, so each CLI can embed one
self-contained UTF-8 payload in its job. Any structural or semantic drift fails
closed before a worker starts (exit code 2).
"""
import csv
import hashlib
import json
import re
from pathlib import Path

import t06_rules

ROOT = t06_rules.ROOT
LANDUSE_CSV = ROOT / 'workflow_rules/规划地类代码表.csv'
ASSET = ROOT / 'workflow_rules/R08_R09_成果生成规则.json'
SNAPSHOT = ROOT / 'workflow_rules/标准图层结构快照.json'
OVERLAY_CONTRACT = ROOT / 'workflow_rules/三区三线切分标识契约.json'

LAYER_CODES = ('CJDCQ', 'CJDCQJX', 'JQDLTB', 'GHDLTB', 'GKBJ', 'GGJCSSD',
               'GHGGJCSSD')
SOURCE_TYPES = ('PASSTHROUGH', 'DERIVED', 'CONSTANT', 'PARAMETER', 'NULL')


class RuleError(Exception):
    """Any asset drift that must stop an R08/R09 tool before its worker."""


def md5_of(path):
    return hashlib.md5(Path(path).read_bytes()).hexdigest()


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def asset_path_label(path, root=None):
    """Repository-relative label of a loaded asset file (the private
    report must bind a run to the exact asset file, version alone cannot).

    Labels use `/` on every platform: the same asset must read the same in the
    report whether the run came from Windows or from the WSL development side.
    """
    path = Path(path)
    root = Path(root) if root else ROOT
    try:
        label = str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        label = str(path)
    return label.replace('\\', '/')


def csv_rows(path):
    with open(path, encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def _fail(msg):
    raise RuleError(msg)


def _numeric_thresholds():
    """Approved T04 thresholds, parsed exactly like the T07 CLI parses them."""
    with open(OVERLAY_CONTRACT, encoding='utf-8') as stream:
        data = json.load(stream)
    raw = (data.get('areaAndTolerancePolicy') or {}).get('numericThreshold') or {}
    parsed = {}
    for key in ('absoluteDifference', 'relativeDifference', 'internalOverlap', 'xyTolerance'):
        match = re.search(r'[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?',
                          str(raw.get(key)), re.I)
        if not match:
            _fail('T04 threshold %s is not parseable' % key)
        parsed[key] = float(match.group(0))
    if parsed['xyTolerance'] != 0.001 or any(
            value <= 0 or value > 1e-6
            for key, value in parsed.items() if key != 'xyTolerance'):
        _fail('T04 thresholds drifted from the approved magnitude')
    return parsed


def _check_basis_ids(asset):
    known = set(entry.get('code') for entry in asset.get('basisCatalog') or [])
    if not known:
        _fail('basisCatalog is missing')
    problems = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'basis':
                    if not isinstance(value, list) or not value:
                        problems.append('%s has an empty basis' % path)
                    elif any(item not in known for item in value):
                        problems.append('%s references unknown basis ids: %s'
                                        % (path, sorted(set(value) - known)))
                else:
                    walk(value, '%s.%s' % (path, key))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, '%s[%d]' % (path, index))

    walk({key: asset[key] for key in asset if key != 'basisCatalog'}, 'asset')
    if problems:
        _fail('basis reference integrity failed: %s' % '; '.join(problems[:5]))


def load_snapshot(snapshot_path=SNAPSHOT):
    """Load and pin the T01 snapshot (schemaVersion 1)."""
    try:
        with open(snapshot_path, encoding='utf-8') as stream:
            data = json.load(stream)
    except (OSError, ValueError) as exc:
        _fail('structure snapshot is not readable JSON: %s' % type(exc).__name__)
    if data.get('schemaVersion') != 1 or not isinstance(data.get('featureClasses'), list):
        _fail('structure snapshot schema mismatch')
    by_name = {}
    for info in data['featureClasses']:
        name = info.get('name')
        if not name or name in by_name:
            _fail('structure snapshot feature classes are missing or duplicated')
        fields = info.get('fields') or []
        names = [field.get('name') for field in fields]
        if any(not name for name in names) or len(set(n.casefold() for n in names)) != len(names):
            _fail('structure snapshot %s field list is malformed' % name)
        automatic = [field['name'] for field in fields
                     if field.get('type') in ('esriFieldTypeOID', 'esriFieldTypeGeometry')
                     or (field.get('required') and not field.get('editable')
                         and field['name'].lower().startswith('shape_'))]
        by_name[name] = {
            'name': name,
            'dataset': info.get('dataset'),
            'geometryType': info.get('geometryType'),
            'alias': info.get('alias'),
            'fields': [dict(field) for field in fields],
            'automaticFields': automatic,
            'businessFields': [field['name'] for field in fields
                               if field['name'] not in automatic],
        }
    expected_names = ('CJDCQ', 'CJDCQJX', 'GGJCSSD', 'GHDLTB', 'GHGGJCSSD',
                      'GKBJ', 'JQDLTB')
    if sorted(by_name) != list(expected_names):
        _fail('structure snapshot does not hold exactly the seven feature classes')
    return {'schemaVersion': data['schemaVersion'], 'md5': md5_of(snapshot_path),
            'featureClasses': by_name,
            'datasets': data.get('topLevelDatasets') or []}


def load(asset_path=ASSET, root=None):
    """Validate the R08/R09 asset against the self-contained workflow_rules
    assets and return (meta, resolved). Any failure raises RuleError (exit 2)."""
    base_root = Path(root) if root is not None else ROOT
    landuse_csv = (base_root / 'workflow_rules/规划地类代码表.csv') if root is not None else LANDUSE_CSV
    try:
        with open(asset_path, encoding='utf-8') as stream:
            asset = json.load(stream)
    except (OSError, ValueError) as exc:
        _fail('R08/R09 asset is not readable JSON: %s' % type(exc).__name__)

    # ---- identity ----
    if asset.get('schemaVersion') != 1:
        _fail('asset schemaVersion is not supported')
    if not asset.get('assetId') or not asset.get('ruleVersion'):
        _fail('asset identity missing (assetId/ruleVersion)')
    asset_md5 = md5_of(asset_path)
    asset_sha256 = sha256_of(asset_path)

    facts = asset.get('factSources') or {}
    snapshot = load_snapshot(base_root / 'workflow_rules/标准图层结构快照.json')
    recorded = (facts.get('structureSnapshot') or {}).get('md5')
    if recorded and recorded != snapshot['md5']:
        _fail('structure snapshot drifted from the asset fingerprint')
    try:
        landuse_rows = csv_rows(landuse_csv)
        landuse_md5 = md5_of(landuse_csv)
    except (OSError, UnicodeDecodeError) as exc:
        _fail('land-use code table is unreadable: %s' % type(exc).__name__)
    if not landuse_rows or any(k not in landuse_rows[0] for k in ('code', 'name', 'level')):
        _fail('land-use code table is empty or malformed')

    layers = asset.get('layers') or {}
    candidate = asset.get('candidateDatabase') or {}
    code_tables = asset.get('codeTables') or {}
    enums = code_tables.get('enums') or {}

    # ---- completeness ----
    missing_top = {'layers', 'candidateDatabase', 'codeTables', 'identifierRules',
                   'vocabularies', 'basisCatalog', 'globalPolicies'} - set(asset)
    if missing_top:
        _fail('asset misses top-level keys: %s' % sorted(missing_top))
    dataset_classes = []
    for dataset in candidate.get('topLevelDatasets') or []:
        dataset_classes.extend(dataset.get('featureClasses') or [])
    if sorted(dataset_classes) != sorted(LAYER_CODES):
        _fail('candidateDatabase must declare exactly the seven feature classes')
    for layer in LAYER_CODES:
        if layer not in layers:
            _fail('layers entry missing for %s' % layer)
        snapshot_names = [name.casefold() for name
                          in snapshot['featureClasses'][layer]['businessFields']]
        declared = [field['name'].casefold() for field in layers[layer].get('fields') or []]
        if sorted(declared) != sorted(snapshot_names):
            _fail('layer %s field rules do not exactly cover the snapshot fields' % layer)

    # ---- duplicates within one feature class ----
    for layer, info in layers.items():
        names = [field['name'].casefold() for field in info.get('fields') or []]
        if len(set(names)) != len(names):
            _fail('layer %s declares a field twice' % layer)

    # ---- referenced constants exist in declared enums ----
    constants = {entry['id']: entry for entry in code_tables.get('constants') or []}
    for const_id, enum_key in (('CN-JXLX', 'JXLX'), ('CN-JXXZ', 'JXXZ')):
        entry = constants.get(const_id)
        if entry is None:
            _fail('%s constant missing' % const_id)
        matches = [(item['code'], item['name']) for item in enums.get(enum_key) or []
                   if item.get('code') == entry['value']]
        if not matches or matches[0][1] != entry['valueName']:
            _fail('%s value %s is not in enum %s with that name'
                  % (const_id, entry['value'], enum_key))

    # ---- name->code lookup declarations ----
    lookups = code_tables.get('nameToCodeLookups') or []
    for lookup in lookups:
        if lookup.get('table') not in ('codes03', 'gkbjlx'):
            _fail('lookup %s references unsupported table %r'
                  % (lookup.get('id'), lookup.get('table')))
        if lookup.get('matchMode') not in ('EXACT', 'EXACT_PAIR'):
            _fail('lookup %s matchMode is unknown' % lookup.get('id'))

    # ---- references and enums ----
    _check_basis_ids(asset)
    for layer, info in layers.items():
        field_tools = {}
        for field in info.get('fields') or []:
            if field['sourceType'] not in SOURCE_TYPES:
                _fail('layer %s.%s sourceType is unknown' % (layer, field['name']))
            if field.get('tool') not in ('T14', 'T15', 'T16'):
                _fail('layer %s.%s tool is unknown' % (layer, field['name']))
            field_tools[field['name']] = field.get('tool')
        fusion = info.get('fusion') or {}
        for key in (fusion.get('keys') or []):
            if key not in field_tools:
                _fail('layer %s fusion key %s has no field rule' % (layer, key))
        for key in info.get('requiredInputFields') or []:
            if key not in field_tools:
                _fail('layer %s required input field %s has no field rule' % (layer, key))
        if field_tools:
            geometry_tool = (info.get('geometrySource') or {}).get('tool')
            if geometry_tool is not None and geometry_tool not in ('T14', 'T15', 'T16'):
                _fail('layer %s geometrySource.tool is unknown' % layer)
            if geometry_tool is None and 'T16' not in (info.get('producedBy') or []):
                _fail('layer %s has neither a geometry tool nor T16 production' % layer)

    # ---- identifier geometry of the formats ----
    bsm = asset.get('identifierRules', {}).get('BSM') or {}
    segments = bsm.get('segments') or []
    if [segment.get('width') for segment in segments] != [12, 2, 6] \
            or bsm.get('totalLength') != 20:
        _fail('BSM segments must be 12+2+6')
    tbbh = asset.get('identifierRules', {}).get('TBBH') or {}
    if tbbh.get('totalLength') != 8:
        _fail('TBBH total length must be 8')
    for entry in constants.values():
        if entry.get('id') == 'CN-ZLDWDM-SUFFIX' \
                and (entry.get('value') != '0' * 7 or entry.get('totalLength') != 19):
            _fail('ZLDWDM suffix constants drifted')

    meta = {'assetId': asset['assetId'], 'ruleVersion': asset['ruleVersion'],
            'schemaVersion': asset['schemaVersion'], 'md5': asset_md5,
            'sha256': asset_sha256, 'assetPath': asset_path_label(asset_path, base_root),
            'confirmedDate': asset.get('confirmedDate')}
    resolved = _resolve(asset, snapshot, landuse_rows, landuse_md5, enums)
    return meta, resolved


def _resolve(asset, snapshot, landuse_rows, landuse_md5, enums):
    """Build the transport payload sections each CLI embeds in its job."""
    layers = asset['layers']
    code_by_layer = {entry['layer']: entry['code']
                     for entry in asset['codeTables']['layerCodes']['entries']}
    ysdm_by_layer = {entry['layer']: entry['value']
                     for entry in asset['identifierRules']['YSDM']['values']}
    codes03 = {}
    for row in landuse_rows:
        if row['name'] in codes03:
            _fail('land-use code table has a duplicate land-class name')
        codes03[row['name']] = row['code']
    gkbjlx = {}
    for item in enums.get('GKBJLX') or []:
        if item['name'] in gkbjlx and gkbjlx[item['name']] != item['code']:
            _fail('GKBJLX enum maps one name to two codes')
        gkbjlx[item['name']] = item['code']

    schema = {}
    dataset_by_layer = {}
    for dataset in asset['candidateDatabase']['topLevelDatasets']:
        for layer in dataset['featureClasses']:
            dataset_by_layer[layer] = dataset['name']
    for layer in LAYER_CODES:
        info = snapshot['featureClasses'][layer]
        schema[layer] = {
            'dataset': dataset_by_layer.get(layer),
            'geometryType': info['geometryType'],
            'alias': info['alias'],
            'fields': list(info['fields']),
            'businessFields': list(info['businessFields']),
            'automaticFields': list(info['automaticFields'])}
        if not schema[layer]['dataset']:
            _fail('layer %s has no feature-dataset assignment' % layer)

    fusion = {}
    for layer in LAYER_CODES:
        info = layers[layer].get('fusion') or {}
        if info.get('applicable'):
            normalizations = [(item['field'], 'EMPTY_TO_NULL')
                              for item in info.get('keyNormalizationBeforeDissolve') or []
                              if item.get('rule', '').startswith("'' 与 NULL")]
            fusion[layer] = {'keys': list(info.get('keys') or []),
                             'normalizations': normalizations,
                             'keyNonNull': list(info.get('keyNonNullRequired') or [])}

    return {
        'sr': dict(asset['candidateDatabase']['spatialReference']),
        'thresholds': _numeric_thresholds(),
        'layerCodes': code_by_layer,
        'ysdm': ysdm_by_layer,
        'codes03': codes03,
        'gkbjlx': gkbjlx,
        'constants': dict((entry['id'], {'value': entry['value'],
                                         'valueName': entry.get('valueName'),
                                         'totalLength': entry.get('totalLength')})
                          for entry in asset['codeTables']['constants']),
        'domains': {'JXLX': [item['code'] for item in enums.get('JXLX') or []],
                    'JXXZ': [item['code'] for item in enums.get('JXXZ') or []]},
        'schema': schema,
        'fusion': fusion,
        'fingerprints': {'landuseCodes': landuse_md5, 'snapshot': snapshot['md5']},
    }
