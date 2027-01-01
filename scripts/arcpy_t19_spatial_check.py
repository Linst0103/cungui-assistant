# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 single-process T19 spatial-check worker.

READ-ONLY: Describe / ListFields / GetCount / SearchCursor only, nothing is
written to the checked database. For each of the seven standard feature
classes it reports field list, geometry type, spatial-reference factory code
and feature count, following the T16 S02 comparison criteria (user fields
positionally by name/type/text length; managed fields by name). It also
computes the GHDLTB/GKBJ/CJDCQ pairwise union difference areas (T16 S05
criteria, union_of). Expected structures come from the standard layer
structure snapshot, parsed by the py3 driver; nothing is hard-coded here.

Input job JSON: {spatialDb, layers: [{name, dataset, geometryType,
                factoryCode, fields: [{name, type, length}]}], outJson}
Output result JSON: {workerStatus, layers, coverage, error}

Exit code: 0 whenever a result JSON was produced, including
workerStatus FAIL (a failed check is a result, not a crashed worker);
non-zero only when workerStatus is ERROR (the worker itself did not run).
The py3 driver treats both a missing/ERROR result and a non-zero exit as
execution failure (exit 3), so this mapping does not change its verdict.
"""
import codecs
import json
import os
import sys
import traceback

import arcpy

MANAGED = ('OBJECTID', 'SHAPE', 'SHAPE_LENGTH', 'SHAPE_AREA')
DESC_TYPES = {'esriFieldTypeString': 'string',
              'esriFieldTypeDouble': 'double',
              'esriFieldTypeSingle': 'single',
              'esriFieldTypeSmallInteger': 'smallinteger',
              'esriFieldTypeInteger': 'integer',
              'esriFieldTypeOID': 'oid',
              'esriFieldTypeGeometry': 'geometry'}
COVERAGE_LAYERS = ('GHDLTB', 'GKBJ', 'CJDCQ')


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as f:
        return json.load(f)


def write_json(path, data):
    with codecs.open(path, 'w', 'utf-8') as f:
        json.dump(data, f, indent=2)  # ensure_ascii default: pure-ASCII output


def union_of(shapes):
    union = None
    for shape in shapes:
        union = shape if union is None else union.union(shape)
    return union


def find_fc(mdb, layer, dataset):
    """MDB has no feature datasets for Describe purposes; try dataset/layer
    first (the documented layout), then bare layer, and report what worked."""
    candidates = [os.path.join(mdb, dataset, layer)] if dataset else []
    candidates.append(os.path.join(mdb, layer))
    for candidate in candidates:
        if arcpy.Exists(candidate):
            return candidate
    return None


def check_layer(expected, mdb):
    """S02-style field comparison for one layer, read-only."""
    name = expected['name']
    fc = find_fc(mdb, name, expected.get('dataset'))
    if fc is None:
        return {'present': False, 'pass': None, 'path': None}
    desc = arcpy.Describe(fc)
    actual_fields = arcpy.ListFields(fc)
    actual_names = [f.name.upper() for f in actual_fields]
    expected_fields = expected['fields']

    # Managed container fields (OBJECTID/SHAPE/...) are checked by name only;
    # user fields are compared positionally after stripping managed entries
    # from both sides (same rule as T16 S02).
    managed_expected = [f for f in expected_fields
                        if f['name'].upper() in MANAGED]
    expected_user = [f for f in expected_fields
                     if f['name'].upper() not in MANAGED]
    actual_user = [f for f in actual_fields
                   if f.name.upper() not in MANAGED]
    field_rows, passed = [], True

    missing_managed = [m for m in managed_expected
                       if m['name'].upper() not in actual_names]
    if missing_managed:
        passed = False

    for index, want in enumerate(expected_user):
        name_upper = want['name'].upper()
        field = actual_user[index] if index < len(actual_user) else None
        if field is None:
            field_rows.append({'expected': want['name'], 'missing': True})
            passed = False
            continue
        name_ok = field.name.upper() == name_upper
        type_ok = field.type.lower() == DESC_TYPES[want['type']].lower()
        length_ok = (field.length == want['length']) \
            if want['type'] == 'esriFieldTypeString' else True
        ok = name_ok and type_ok and length_ok
        passed = passed and ok
        field_rows.append({'name': want['name'], 'pass': ok,
                           'nameOk': name_ok, 'typeOk': type_ok,
                           'lengthOk': length_ok,
                           'actualName': field.name, 'actualType': field.type,
                           'actualLength': field.length,
                           'nullable': field.isNullable, 'alias': field.aliasName})
    extra = [f.name for f in actual_user
             if f.name.upper() not in set(w['name'].upper()
                                          for w in expected_user)]
    if extra:
        passed = False

    sr = desc.spatialReference
    factory_code = sr.factoryCode if sr else None
    sr_ok = factory_code == expected['factoryCode']
    shape_ok = desc.shapeType.lower() \
        == expected['geometryType'].split('esriGeometry')[1].lower()
    passed = passed and sr_ok and shape_ok
    return {'present': True, 'pass': passed, 'path': fc,
            'fields': field_rows, 'missingManaged': missing_managed,
            'extraUserFields': extra,
            'factoryCode': factory_code, 'spatialReferenceOk': sr_ok,
            'shapeType': desc.shapeType, 'geometryTypeOk': shape_ok,
            'featureCount': int(arcpy.GetCount_management(fc).getOutput(0))}


def coverage_gate(mdb, datasets=None):
    """T16 S05 criteria: pairwise union difference areas for the three core
    layers. Blocking decision (difference must be 0) stays with the driver."""
    datasets = datasets or {}
    fcs = {}
    for layer in COVERAGE_LAYERS:
        fc = find_fc(mdb, layer, datasets.get(layer))
        if fc is not None:
            fcs[layer] = fc
    present = [layer for layer in COVERAGE_LAYERS if layer in fcs]
    details, counts = {}, {}
    for layer in present:
        counts[layer] = int(arcpy.GetCount_management(fcs[layer]).getOutput(0))
    usable = [layer for layer in present if counts.get(layer, 0) > 0]
    if len(usable) < 2:
        return {'note': 'fewer than two non-empty layers, skipped',
                'layers': details, 'usable': usable}
    unions = dict((layer, union_of(
        [row[0] for row in arcpy.da.SearchCursor(fcs[layer], ['SHAPE@'])]))
        for layer in usable)
    for i in range(len(usable)):
        for j in range(i + 1, len(usable)):
            first, second = usable[i], usable[j]
            d1 = unions[first].difference(unions[second])
            d2 = unions[second].difference(unions[first])
            details['%s-%s' % (first, second)] = {
                'firstOnlyArea': d1.area if d1 else 0.0,
                'secondOnlyArea': d2.area if d2 else 0.0}
    return {'layers': details, 'usable': usable}


def execute(job):
    mdb = job['spatialDb']
    layers, passed = {}, True
    for expected in job['layers']:
        try:
            detail = check_layer(expected, mdb)
        except Exception as exc:
            try:
                msg = type(u'')(exc)
            except UnicodeDecodeError:
                msg = str(exc).decode('mbcs', 'replace')
            detail = {'present': None, 'pass': False,
                      'error': msg}
        layers[expected['name']] = detail
        if detail['pass'] is not True:
            # Absent facility layers are a manual-confirm item, not a
            # structure failure; the driver re-classifies those.
            if not (detail.get('present') is False
                    and expected['name'] in ('GGJCSSD', 'GHGGJCSSD')):
                passed = False
    datasets = dict((item['name'], item.get('dataset'))
                    for item in job['layers'])
    coverage = coverage_gate(mdb, datasets)
    return {'workerStatus': 'PASS' if passed else 'FAIL',
            'layers': layers, 'coverage': coverage}


def main():
    job_path, result_path = sys.argv[1], sys.argv[2]
    try:
        job = read_json(job_path)
        result = execute(job)
    except Exception:
        tb = traceback.format_exc()
        if isinstance(tb, bytes):
            tb = tb.decode('mbcs', 'replace')
        result = {'workerStatus': 'ERROR',
                  'error': tb[-2000:]}
    write_json(result_path, result)
    # FAIL is a result (the driver reads it and decides); ERROR means the worker
    # itself did not run, so it also signals that through the exit code.
    if result.get('workerStatus') == 'ERROR':
        sys.exit(1)


if __name__ == '__main__':
    main()
