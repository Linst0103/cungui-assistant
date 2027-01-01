# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 T06 worker; all paths and rules arrive via UTF-8 JSON."""
import codecs
import json
import os
import sys

import arcpy

import draft_field_rules


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as stream:
        return json.load(stream)


def write_json(path, value):
    with codecs.open(path, 'w', 'utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def check_no_subtype_defaults_or_domains(fc, field_names):
    """Fail closed when any T02 field carries a subtype-level default or domain."""
    try:
        subtypes = arcpy.da.ListSubtypes(fc)
        for code in subtypes:
            values = subtypes[code].get('FieldValues')
            if values is None:
                raise ValueError('Subtype field information unavailable')
            lowered = dict((key.lower(), value) for key, value in values.items())
            for name in field_names:
                if name.lower() not in lowered:
                    raise ValueError('Subtype field information unavailable')
                pair = lowered[name.lower()]
                if pair[0] is not None or pair[1]:
                    raise ValueError('Subtype default or domain bound to T02 field')
    except ValueError:
        raise
    except Exception:
        raise ValueError('Subtype inspection failed')


def fields_and_count(fc, specs):
    if not arcpy.Exists(fc):
        raise ValueError('Feature class does not exist')
    desc = arcpy.Describe(fc)
    if desc.datasetType != 'FeatureClass' or desc.shapeType.lower() != 'polygon':
        raise ValueError('Expected a Polygon feature class')
    # Spatial reference is recorded and compared after the copy; an unknown
    # or exotic one is a fact, not a defect (no input-quality gate).
    actual = {f.name.lower(): f for f in arcpy.ListFields(fc)}
    if 'dlmc' not in actual or actual['dlmc'].type.lower() != 'string':
        raise ValueError('DLMC text field missing')
    for spec in specs:
        f = actual.get(spec['name'].lower())
        if f is None or f.type.lower() != 'string' or f.length != spec['length'] or not f.isNullable or f.aliasName != spec['alias']:
            raise ValueError('T02 field definition missing or changed')
        if not f.editable or f.required or f.defaultValue is not None or f.domain:
            raise ValueError('T02 field editable/required/default/domain mismatch')
    check_no_subtype_defaults_or_domains(fc, [spec['name'] for spec in specs])
    count = int(arcpy.GetCount_management(fc).getOutput(0))
    if count <= 0:
        raise ValueError('Empty draft')
    return count


def business_fields(fc):
    result = {}
    for field in arcpy.ListFields(fc):
        # GlobalID is system-managed: CopyFeatures (default environments)
        # drops the whole column, exactly as a manual copy does, so it is
        # not business data for the copy comparisons.
        # Shape maintenance fields are system-generated, excluded the same
        # way, required or not.
        if field.type in ('OID', 'Geometry', 'GlobalID') \
                or draft_field_rules.is_shape_maintenance_field(field.name):
            continue
        result[field.name.lower()] = (field.type.lower(), field.length if field.type.lower() == 'string' else None)
    return result


def inspect(fc, job):
    count = fields_and_count(fc, job['fields'])
    allowed = set(job['allowed'])
    candidates = job['candidates']
    warn = set(job['placeholders']['warn'])
    bad = 0
    review = 0
    placeholder_pending = 0
    pending = {}
    flags = [f['name'] for f in job['fields'] if f['name'] != 'JQDLMC']
    cursor = arcpy.da.SearchCursor(fc, ['DLMC', 'JQDLMC'] + flags)
    try:
        for row in cursor:
            source, value = row[:2]
            if any(v is not None for v in row[2:]):
                raise ValueError('Other T02 process fields already filled')
            if not draft_field_rules.is_legal_jqdlmc(value, allowed):
                bad += 1
                key = source.strip() if isinstance(source, basestring) else u''
                pending[key] = pending.get(key, 0) + 1
            else:
                key = source.strip() if isinstance(source, basestring) else u''
                if value not in candidates.get(key, []):
                    review += 1
                if value in warn:
                    placeholder_pending += 1
    finally:
        del cursor
    return {'count': count, 'pendingCount': bad, 'pendingSources': pending,
            'businessReviewCount': review,
            'firstLevelPlaceholderCount': placeholder_pending,
            'placeholderPendingCount': placeholder_pending,
            'status': 'PENDING_MANUAL' if (bad or placeholder_pending) else 'READY_FOR_T07'}


def execute(job):
    source = job['source']
    if job['mode'] == 'check':
        return inspect(source, job)
    staging = job['staging']
    if arcpy.Exists(staging) or os.path.exists(staging):
        raise ValueError('Staging already exists')
    count = fields_and_count(source, job['fields'])
    source_fields = business_fields(source)
    source_sr = arcpy.Describe(source).spatialReference.exportToString()
    # T05 leaves all eight process fields NULL. Never silently replace an edited draft.
    cursor = arcpy.da.SearchCursor(source, [f['name'] for f in job['fields']])
    try:
        for row in cursor:
            if any(v is not None for v in row):
                raise ValueError('Source draft already edited')
    finally:
        del cursor
    arcpy.CreateFileGDB_management(os.path.dirname(staging), os.path.basename(staging))
    target = os.path.join(staging, job['featureClass'])
    arcpy.CopyFeatures_management(source, target)
    if fields_and_count(target, job['fields']) != count:
        raise ValueError('CopyFeatures count differs')
    if business_fields(target) != source_fields \
            or not draft_field_rules.same_spatial_reference(
                arcpy.Describe(target).spatialReference.exportToString(), source_sr):
        raise ValueError('CopyFeatures field definitions or spatial reference differ')
    mapping = job['mapping']
    fallback_sources = set(job.get('fallbackSources') or [])
    fallback_hits = 0
    cursor = arcpy.da.UpdateCursor(target, ['DLMC', 'JQDLMC'])
    try:
        for row in cursor:
            key = row[0].strip() if isinstance(row[0], basestring) else u''
            row[1] = mapping.get(key, u'待定')
            if key in fallback_sources:
                fallback_hits += 1
            cursor.updateRow(row)
    finally:
        del cursor
    result = inspect(target, job)
    # The fallback report is only meaningful when the fallback was requested;
    # the count says how many pieces its mapping actually rewrote.
    result['placeholderFallbackApplied'] = bool(fallback_sources)
    result['placeholderFallbackCount'] = fallback_hits
    arcpy.ClearWorkspaceCache_management()
    return result


def main(path):
    job = read_json(path)
    try:
        result = execute(job)
        result['workerStatus'] = 'PASS'
        write_json(job['result'], result)
        return 0
    except Exception as exc:
        try:
            msg = type(u'')(exc)
        except UnicodeDecodeError:
            msg = str(exc).decode('mbcs', 'replace')
        write_json(job['result'], {'workerStatus': 'FAIL', 'error': msg})
        return 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
