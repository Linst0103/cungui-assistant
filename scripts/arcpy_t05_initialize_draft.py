# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 single-process T05 copy worker."""
import codecs
import json
import os
import sys

import arcpy

import draft_field_rules


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as f:
        return json.load(f)


def write_json(path, data):
    with codecs.open(path, 'w', 'utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def business(fields):
    result = {}
    for f in fields:
        # GlobalID is system-managed: CopyFeatures (default environments)
        # drops the whole column, exactly as a manual copy does, so it is
        # not business data for the copy comparisons.
        # Shape maintenance fields are system-generated:
        # any case-insensitive shape_* name is excluded, whether required or
        # not -- a plain shape_len/shape_length/shape_area column is treated
        # the same way, not as business data.
        if f.type in ('OID', 'Geometry', 'GlobalID') \
                or draft_field_rules.is_shape_maintenance_field(f.name):
            continue
        result[f.name.lower()] = f
    return result


def signature(field):
    return (field.type.lower(), field.length if field.type.lower() in ('string', 'text') else None)


def check_polygon(fc):
    if not arcpy.Exists(fc):
        raise ValueError('Feature class does not exist')
    d = arcpy.Describe(fc)
    if d.datasetType != 'FeatureClass' or d.shapeType.lower() != 'polygon':
        raise ValueError('Expected a Polygon feature class')
    # The spatial reference is recorded and compared between input and output;
    # an unknown or exotic one is a fact, not a defect (no input-quality gate).
    sr = d.spatialReference
    return sr.exportToString() if sr else None


def execute(job):
    source = job['source']
    staging = job['staging']
    name = job['featureClass']
    fields = job['fields']
    if arcpy.Exists(staging) or os.path.exists(staging):
        raise ValueError('Staging already exists')
    source_sr = check_polygon(source)
    count = int(arcpy.GetCount_management(source).getOutput(0))
    if count <= 0:
        raise ValueError('Source feature class empty')
    source_business = business(arcpy.ListFields(source))
    wanted = [f['name'].lower() for f in fields]
    if len(set(wanted)) != 8 or any(n in source_business for n in wanted):
        raise ValueError('Source field collides with T02 fields')
    arcpy.CreateFileGDB_management(os.path.dirname(staging), os.path.basename(staging))
    target = os.path.join(staging, name)
    arcpy.CopyFeatures_management(source, target)
    copied = business(arcpy.ListFields(target))
    if set(copied) != set(source_business):
        raise ValueError('CopyFeatures field mismatch: lost %s; added %s' %
                         (sorted(set(source_business) - set(copied)),
                          sorted(set(copied) - set(source_business))))
    for key, original in source_business.items():
        if signature(original) != signature(copied[key]):
            raise ValueError('CopyFeatures changed a business field definition')
    for f in fields:
        arcpy.AddField_management(target, f['name'], 'TEXT', field_length=f['length'],
                                  field_alias=f['alias'], field_is_nullable='NULLABLE')
    output_business = business(arcpy.ListFields(target))
    if set(output_business) != set(source_business) | set(wanted):
        raise ValueError('Unexpected output business fields')
    for f in fields:
        actual = output_business[f['name'].lower()]
        if (signature(actual) != ('string', f['length']) or
                not actual.isNullable or actual.aliasName != f['alias']):
            raise ValueError('New field definition differs from contract')
    if int(arcpy.GetCount_management(target).getOutput(0)) != count \
            or not draft_field_rules.same_spatial_reference(check_polygon(target), source_sr):
        raise ValueError('Output count or spatial reference differs')
    cursor = arcpy.da.SearchCursor(target, [f['name'] for f in fields])
    try:
        for row in cursor:
            if any(value is not None for value in row):
                raise ValueError('New field is not database NULL')
    finally:
        del cursor
    return count


def main(path):
    job = read_json(path)
    try:
        count = execute(job)
        write_json(job['result'], {'status': 'PASS', 'count': count,
                                   'scope': 'schema/count/SR/new-field-NULL only'})
        return 0
    except Exception as e:
        try:
            msg = type(u'')(e)
        except UnicodeDecodeError:
            msg = str(e).decode('mbcs', 'replace')
        write_json(job['result'], {'status': 'FAIL', 'error': msg})
        return 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
