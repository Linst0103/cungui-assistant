# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 single-process T18 empty-table-library
worker (D1).

Creates a personal geodatabase (same container shape as the retired empty
template) with the three planning tables, each field taken from the
schema-derived payload (the loader resolves the rule contract; no structure copy
lives here). The worker self-checks the created structure field by field and
writes a result JSON. The py3 driver then moves the staging MDB to the
target with no-replace semantics (ArcGIS 10.8 cannot write WSL UNC paths).
"""
import codecs
import json
import os
import sys
import traceback

import arcpy

TYPE_MAP = {
    'TEXT': 'text',
    'DOUBLE': 'double',
    'FLOAT': 'float',
    'LONG': 'long',
    'SHORT': 'short',
}
# arcpy.ListFields reports the esri field type ('String', 'Double', ...),
# not the AddField keyword; the self-check compares against these.
DESC_TYPE_MAP = {
    'TEXT': 'string',
    'DOUBLE': 'double',
    'FLOAT': 'single',
    'LONG': 'integer',
    'SHORT': 'smallinteger',
}


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as f:
        return json.load(f)


def write_json(path, data):
    with codecs.open(path, 'w', 'utf-8') as f:
        json.dump(data, f, indent=2)  # ensure_ascii default: pure-ASCII output


def validate_payload(job):
    tables = job.get('tables') or []
    if sorted(str(t['name']) for t in tables) != ['GHZBB', 'JQJSXMJHB', 'KJGNJGTZB']:
        raise ValueError('T18 job must build exactly GHZBB/JQJSXMJHB/KJGNJGTZB')
    for table in tables:
        if not table.get('fields'):
            raise ValueError('Table %s has no fields' % table['name'])
        for field in table['fields']:
            if field['esriType'] not in TYPE_MAP:
                raise ValueError('Unsupported field type: %s' % field['esriType'])
            if field['esriType'] == 'TEXT' and not field.get('length'):
                raise ValueError('Text field %s lacks a length' % field['name'])


def create_table_library(job):
    """Build the personal GDB in staging and add the three tables."""
    staging = job['staging']
    if arcpy.Exists(staging) or os.path.exists(staging):
        raise ValueError('Staging already exists: %s' % staging)
    parent = os.path.dirname(staging)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    arcpy.CreatePersonalGDB_management(parent, os.path.basename(staging)[:-4])
    created = {}
    for table in job['tables']:
        tpath = os.path.join(staging, table['name'])
        arcpy.CreateTable_management(staging, table['name'])
        for field in table['fields']:
            ftype = TYPE_MAP[field['esriType']]
            kwargs = {'field_is_nullable': 'NULLABLE'}
            if field['esriType'] == 'TEXT':
                kwargs['field_length'] = int(field['length'])
            arcpy.AddField_management(tpath, field['name'], ftype, **kwargs)
        created[table['name']] = tpath
    return created


def structure_of(table_path):
    """Read back the created structure: [(name, type, text_length)]."""
    fields = []
    for f in arcpy.ListFields(table_path):
        fields.append({'name': f.name, 'type': f.type,
                       'length': f.length if f.type.lower() in ('string', 'text') else None})
    return fields


def check_structure(job, created):
    """Self-check: the built library against the payload, field by field."""
    checks = {}
    passed = True
    for table in job['tables']:
        actual = structure_of(created[table['name']])
        actual_user = [f for f in actual
                       if f['name'].upper() not in ('OBJECTID', 'OID', 'OBJECTID_1')]
        expected = table['fields']
        rows, table_pass = [], len(actual_user) == len(expected)
        for index, expected_field in enumerate(expected):
            real = actual_user[index] if index < len(actual_user) else None
            if real is None:
                rows.append({'name': expected_field['name'], 'missing': True})
                table_pass = False
                continue
            name_ok = real['name'].upper() == expected_field['name'].upper()
            type_ok = real['type'].lower() == DESC_TYPE_MAP[expected_field['esriType']]
            length_ok = (real['length'] == expected_field['length']
                         if expected_field['esriType'] == 'TEXT' else True)
            ok = name_ok and type_ok and length_ok
            table_pass = table_pass and ok
            rows.append({'name': expected_field['name'], 'pass': ok,
                         'actualName': real['name'], 'actualType': real['type'],
                         'actualLength': real['length']})
        checks[table['name']] = {'pass': table_pass, 'fields': rows}
        passed = passed and table_pass
    return passed, checks


def main():
    if len(sys.argv) != 3:
        print('usage: arcpy_t18_create_table_gdb.py <job.json> <result.json>')
        return 2
    job_path, result_path = sys.argv[1], sys.argv[2]
    status = {'workerStatus': 'FAIL'}
    try:
        job = read_json(job_path)
        validate_payload(job)
        created = create_table_library(job)
        passed, checks = check_structure(job, created)
        status['structureChecks'] = checks
        if not passed:
            status['error'] = 'Created structure disagrees with schema payload'
            raise ValueError(status['error'])
        status['workerStatus'] = 'PASS'
        status['staging'] = job['staging']
    except Exception:
        tb = traceback.format_exc()
        if isinstance(tb, bytes):
            tb = tb.decode('mbcs', 'replace')
        status['error'] = tb
    write_json(result_path, status)
    return 0 if status['workerStatus'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
