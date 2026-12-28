# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 T15 worker: village survey area.

Dissolves the read-only third-survey extraction layer into CJDCQ (one record
per land part, C2-a) and CJDCQJX (one boundary line per part, C6), carrying
exactly the fields assigned to T15: ZLDWDM (12-digit village code
derived from the third-survey ZLDWDM prefix plus 0000000), ZLDWMC (run
parameter) and the JSMJ reference value. BSM/YSDM and the final JSMJ belong
to T16 and are not written here.

The precheck is operational-premise class only: input exists, is a non-empty
polygon layer, carries ZLDWDM, sits in the fixed CGCS2000 zone-40 frame (a
renamed frame whose projection parameters equal the fixed one passes with a
private-report note), and
the 12-digit village code prefix is unique. Uniqueness failure is a business
decision point (blocked, reported to the human), not a data repair. All
gates V01-V06 run inside the scratch workspace; the worker returns PASS only
when every gate passed, and the staging GDB then holds CJDCQ and CJDCQJX.
"""
import codecs
import json
import math
import os
import sys

import arcpy

import sr_frame

GATE_IDS = ('V01-input-and-version', 'V02-area-coverage', 'V03-part-shape',
            'V04-boundary-lines', 'V05-attributes', 'V06-private-traceability')
JXLX = 'JXLX'
JXXZ = 'JXXZ'


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as stream:
        return json.load(stream)


def write_json(path, value):
    with codecs.open(path, 'w', 'utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def to_unicode(value):
    if isinstance(value, unicode):
        return value
    if isinstance(value, Exception):
        raw = value.args[0] if value.args and isinstance(value.args[0], basestring) else None
        return to_unicode(raw if raw is not None else value.__class__.__name__)
    if isinstance(value, basestring):
        for codec in ('utf-8', 'mbcs'):
            try:
                return unicode(value, codec)
            except (UnicodeDecodeError, LookupError):
                pass
        return unicode(value, 'utf-8', 'replace')
    return unicode(value)


def environment_facts():
    info = arcpy.GetInstallInfo()
    return {'arcgisVersion': info.get('Version'), 'arcgisBuild': info.get('BuildNumber'),
            'python': sys.version}


def validate_payload(job):
    """Fail closed on a malformed job: the worker never trusts the CLI."""
    rules = job.get('rules') or {}
    needed = ('asset', 'fingerprints', 'srFactoryCode', 'constants', 'thresholds',
              'sourceFields', 'outputs')
    if any(not rules.get(key) for key in needed):
        raise ValueError('T15 job is missing rule sections: %s'
                         % u', '.join(key for key in needed if not rules.get(key)))
    if not isinstance(job.get('villageName'), unicode) or not job['villageName']:
        raise ValueError('Village survey area name parameter is missing')
    constants = rules['constants']
    for name in ('JXLX', 'JXXZ', 'ZLDWDM'):
        if not constants.get(name) or constants[name].get('value') is None:
            raise ValueError('T15 job lacks the %s constant' % name)
    if not rules['sourceFields'].get('villageCodeField'):
        raise ValueError('T15 job lacks the village code source field')
    if not rules['outputs'].get('polygon') or not rules['outputs'].get('lines'):
        raise ValueError('T15 job lacks output feature class names')


def create_gdb(path):
    if arcpy.Exists(path) or os.path.exists(path):
        raise ValueError('Workspace already exists: %s' % os.path.basename(path))
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    arcpy.CreateFileGDB_management(parent, os.path.basename(path))


def stage_source(job, scratch):
    """Copy the (possibly Chinese-path) source into the ASCII scratch GDB."""
    staged = os.path.join(scratch, 't15_source')
    arcpy.CopyFeatures_management(job['source'], staged)
    return staged


def precheck(job, staged, facts):
    rules = job['rules']
    desc = arcpy.Describe(staged)
    if desc.datasetType != 'FeatureClass' or desc.shapeType.lower() != 'polygon':
        raise ValueError('T15 source must be a polygon feature class')
    count = int(arcpy.GetCount_management(staged).getOutput(0))
    if count <= 0:
        raise ValueError('T15 source is empty')
    sr_code = desc.spatialReference.factoryCode
    if sr_code != rules['srFactoryCode']:
        # A renamed but parameter-equal frame (factoryCode 0) passes
        # with a private-report note; anything else blocks (exit 3).
        sr_frame.check_sr(staged, rules['srFactoryCode'], 'T15 source', facts)
    code_field = rules['sourceFields']['villageCodeField']
    fields = dict((field.name.upper(), field) for field in arcpy.ListFields(staged))
    if code_field.upper() not in fields:
        raise ValueError('Village code source field is missing: %s' % code_field)
    codes = {}
    with arcpy.da.SearchCursor(staged, [code_field]) as cursor:
        for (value,) in cursor:
            if not isinstance(value, basestring) or len(value) < 12 \
                    or not value[:12].isdigit():
                raise ValueError('A ZLDWDM value does not carry a 12-digit prefix')
            codes.setdefault(value[:12], 0)
            codes[value[:12]] += 1
    if len(codes) != 1:
        # Business decision point: which code is right cannot be derived here.
        raise ValueError('The 12-digit village code prefix is not unique across '
                         'the source layer; blocking for human decision')
    facts['count'] = count
    facts['villageCode'] = codes.keys()[0]
    facts['sourceSrName'] = desc.spatialReference.name
    return facts


def union_geometry(fc):
    union = None
    for (shape,) in arcpy.da.SearchCursor(fc, ['SHAPE@']):
        if shape is None:
            continue
        union = shape if union is None else union.union(shape)
    return union


def area_sum(fc):
    return math.fsum(shape.area for (shape,) in arcpy.da.SearchCursor(fc, ['SHAPE@'])
                     if shape is not None)


def measure_gap_excess(scratch, left, right):
    """Both-direction empty-difference measurement (T07 tool pattern)."""
    result = {}
    for tag, a, b in (('gap', left, right), ('excess', right, left)):
        out = os.path.join(scratch, 't15_%s' % tag)
        arcpy.Erase_analysis(a, b, out)
        areas = [shape.area for (shape,) in arcpy.da.SearchCursor(out, ['SHAPE@'])
                 if shape is not None and not getattr(shape, 'isNullOrEmpty', False)
                 and shape.area > 0]
        result[tag] = {'area': math.fsum(areas), 'parts': len(areas)}
    return result


def measure_internal_overlap(scratch, polygon_fc):
    """Self-intersect outputs to catch positive-area internal overlaps."""
    overlap_fc = os.path.join(scratch, 't15_overlap')
    arcpy.Intersect_analysis([polygon_fc, polygon_fc], overlap_fc, 'ONLY_FID')
    fid_fields = [field.name for field in arcpy.ListFields(overlap_fc)
                  if field.name.upper().startswith('FID_')]
    if len(fid_fields) != 2:
        raise ValueError('Overlap measurement could not pair the two FID fields')
    areas = []
    with arcpy.da.SearchCursor(overlap_fc, fid_fields + ['SHAPE@']) as cursor:
        for row in cursor:
            # 仅计左 FID < 右 FID，排除自身及对称方向；同一对可能有多片，不按 FID 对去重。
            if row[0] < row[1]:
                shape = row[2]
                if shape is not None and not getattr(shape, 'isNullOrEmpty', False) \
                        and shape.area > 0:
                    areas.append(shape.area)
    return {'overlapArea': math.fsum(areas), 'overlapParts': len(areas)}


def build_outputs(job, scratch, staging, facts):
    rules = job['rules']
    dissolved = os.path.join(scratch, 't15_dissolved')
    # Tool semantics verified on 10.8 host: SINGLE_PART + DISSOLVE_LINES on
    # polygons keeps edge-adjacent areas merged and splits point-touching or
    # disjoint same-key areas into separate single-part features.
    arcpy.Dissolve_management(job['staged'], dissolved, '', None,
                              'SINGLE_PART', 'DISSOLVE_LINES')
    sr = arcpy.Describe(job['staged']).spatialReference
    polygon_fc = os.path.join(staging, rules['outputs']['polygon'])
    arcpy.CreateFeatureclass_management(staging, rules['outputs']['polygon'],
                                        'POLYGON', spatial_reference=sr)
    arcpy.AddField_management(polygon_fc, 'ZLDWDM', 'TEXT', field_length=19)
    arcpy.AddField_management(polygon_fc, 'ZLDWMC', 'TEXT', field_length=60)
    arcpy.AddField_management(polygon_fc, 'JSMJ', 'DOUBLE')
    village_code = facts['villageCode']
    zldwdm = village_code + rules['constants']['ZLDWDM']['value']
    if len(zldwdm) != rules['constants']['ZLDWDM']['totalLength']:
        raise ValueError('ZLDWDM length does not match the approved constant')
    lines_fc = os.path.join(staging, rules['outputs']['lines'])
    arcpy.CreateFeatureclass_management(staging, rules['outputs']['lines'],
                                        'POLYLINE', spatial_reference=sr)
    arcpy.AddField_management(lines_fc, JXLX, 'TEXT', field_length=6)
    arcpy.AddField_management(lines_fc, JXXZ, 'TEXT', field_length=6)
    polygons = []
    with arcpy.da.SearchCursor(dissolved, ['SHAPE@']) as reader, \
            arcpy.da.InsertCursor(polygon_fc, ['SHAPE@', 'ZLDWDM', 'ZLDWMC', 'JSMJ']) \
            as writer:
        for (shape,) in reader:
            if shape is None or shape.area <= 0:
                raise ValueError('A dissolved part carries no positive area')
            writer.insertRow((shape, zldwdm, job['villageName'], shape.area))
            polygons.append(shape)
    jxlx = rules['constants']['JXLX']['value']
    jxxz = rules['constants']['JXXZ']['value']
    with arcpy.da.InsertCursor(lines_fc, ['SHAPE@', JXLX, JXXZ]) as writer:
        for shape in polygons:
            boundary = shape.boundary()
            if boundary is None or boundary.length <= 0:
                raise ValueError('A CJDCQ part produced no boundary line')
            writer.insertRow((boundary, jxlx, jxxz))
    return polygon_fc, lines_fc


def run_gates(job, scratch, staging, facts, polygon_fc, lines_fc):
    rules = job['rules']
    thresholds = rules['thresholds']
    staged = job['staged']
    gates = {}

    def compute(gate_id, producer):
        try:
            gates[gate_id] = producer()
        except Exception as exc:
            gates[gate_id] = {'pass': False, 'executed': False, 'error': to_unicode(exc)}

    def gate01():
        return {'pass': facts['count'] > 0 and bool(facts['villageCode']),
                'sourceCount': facts['count'],
                'sourceSpatialReference': facts['sourceSrName'],
                'srEquivalenceNotes': facts.get('srEquivalenceNotes', []),
                'villageCodeMasked': facts['villageCode'][:6] + u'******',
                'ruleBinding': {'ruleVersion': rules['asset']['ruleVersion'],
                                'schemaVersion': rules['asset']['schemaVersion'],
                                'fingerprints': rules['fingerprints']},
                'villageName': job['villageName']}

    def gate02():
        src_total = facts['sourceArea']
        out_total = area_sum(polygon_fc)
        coverage = measure_gap_excess(scratch, staged, polygon_fc)
        overlap = measure_internal_overlap(scratch, polygon_fc)
        abs_diff = abs(out_total - src_total)
        rel_diff = abs_diff / src_total if src_total > 0 else float('inf')
        passed = (src_total > 0 and out_total > 0
                  and not coverage['gap']['parts'] and not coverage['excess']['parts']
                  and not overlap['overlapParts'])
        return {'pass': passed, 'sourceCoverageArea': src_total,
                'outputCoverageArea': out_total, 'absoluteDifference': abs_diff,
                'relativeDifference': rel_diff, 'coverage': coverage,
                'internalOverlap': overlap}

    def gate03():
        part_counts, bad = [], 0
        for (shape,) in arcpy.da.SearchCursor(polygon_fc, ['SHAPE@']):
            parts = len(shape) if shape is not None else 0
            part_counts.append(parts)
            if parts != 1:
                bad += 1
        line_count = int(arcpy.GetCount_management(lines_fc).getOutput(0))
        polygon_count = int(arcpy.GetCount_management(polygon_fc).getOutput(0))
        return {'pass': bad == 0 and line_count == polygon_count == len(part_counts),
                'polygonCount': polygon_count, 'lineCount': line_count,
                'multipartFeatures': bad,
                'note': u'C2-a: one single-part CJDCQ record per land part; '
                        u'one CJDCQJX line per part (C6)'}

    def gate04():
        boundary_total = math.fsum(shape.length for (shape,) in
                                   arcpy.da.SearchCursor(polygon_fc, ['SHAPE@']))
        line_total = math.fsum(shape.length for (shape,) in
                               arcpy.da.SearchCursor(lines_fc, ['SHAPE@']))
        rel = abs(line_total - boundary_total) / boundary_total if boundary_total > 0 \
            else float('inf')
        boundary_union = union_geometry(polygon_fc).boundary()
        line_union = union_geometry(lines_fc)
        first = boundary_union.difference(line_union)
        second = line_union.difference(boundary_union)
        leftover = (first.length if first is not None else 0.0) + \
                   (second.length if second is not None else 0.0)
        return {'pass': rel <= thresholds['relativeDifference'] and leftover <= 0.0,
                'boundaryLength': boundary_total, 'lineLength': line_total,
                'relativeDifference': rel,
                'uncoveredBoundaryLength': leftover,
                'note': u'each part boundary and its line cover each other in '
                        u'both directions'}

    def gate05():
        constants = rules['constants']
        zldwdm_expect = facts['villageCode'] + constants['ZLDWDM']['value']
        jxlx_expect = constants['JXLX']['value']
        jxxz_expect = constants['JXXZ']['value']
        jxlx_domain = rules.get('domains', {}).get('JXLX') or []
        jxxz_domain = rules.get('domains', {}).get('JXXZ') or []
        bad_zldwdm = bad_zldwmc = bad_jsmj = 0
        areas = []
        with arcpy.da.SearchCursor(polygon_fc, ['ZLDWDM', 'ZLDWMC', 'JSMJ',
                                                'SHAPE@']) as cursor:
            for zldwdm, zldwmc, jsmj, shape in cursor:
                if zldwdm != zldwdm_expect or len(zldwdm) != 19:
                    bad_zldwdm += 1
                if zldwmc != job['villageName']:
                    bad_zldwmc += 1
                if jsmj is None or shape is None or shape.area <= 0:
                    bad_jsmj += 1
                else:
                    areas.append(jsmj)
                    if abs(jsmj - shape.area) > shape.area * thresholds['relativeDifference']:
                        bad_jsmj += 1
        line_bad = 0
        with arcpy.da.SearchCursor(lines_fc, [JXLX, JXXZ]) as cursor:
            for jxlx, jxxz in cursor:
                if jxlx != jxlx_expect or jxxz != jxxz_expect:
                    line_bad += 1
                if jxlx_domain and jxlx not in jxlx_domain:
                    line_bad += 1
                if jxxz_domain and jxxz not in jxxz_domain:
                    line_bad += 1
        return {'pass': bad_zldwdm == 0 and bad_zldwmc == 0 and bad_jsmj == 0
                and line_bad == 0,
                'zldwdmMismatches': bad_zldwdm, 'zldwmcMismatches': bad_zldwmc,
                'jsmjMismatches': bad_jsmj, 'lineConstantMismatches': line_bad,
                'note': u'JSMJ carries the staging Shape_Area as a reference; '
                        u'the final value is recomputed by T16 after loading. '
                        u'CZLX/MSSM/BZ are T16 NULL fields and are not created '
                        u'here'}

    def gate06():
        # General-review item 32: record the real output count, not the
        # source count (kept as 'source').
        # Tautology of the same kind as the A07 gate T11 dropped: it only
        # records facts (outputs, counts, environment), and 'pass' is
        # hard-coded True -- the input premises are enforced by earlier
        # raises, so nothing is decided here. Kept with its id and output
        # shape so the private reports stay comparable.
        output_count = int(arcpy.GetCount_management(polygon_fc).getOutput(0))
        return {'pass': True,
                'outputs': {'polygon': rules['outputs']['polygon'],
                            'lines': rules['outputs']['lines']},
                'counts': {'CJDCQ': output_count, 'source': facts['count']},
                'environment': environment_facts(),
                'note': u'final counts are recorded in the result block'}

    compute('V01-input-and-version', gate01)
    compute('V02-area-coverage', gate02)
    compute('V03-part-shape', gate03)
    compute('V04-boundary-lines', gate04)
    compute('V05-attributes', gate05)
    compute('V06-private-traceability', gate06)
    return gates


def execute(job):
    validate_payload(job)
    # Result layers live at the official QC tolerance; the source file may carry
    # a finer one, which would flag overlaps the QC tool cannot see.
    arcpy.env.XYTolerance = '%s Meters' % job['rules']['thresholds']['xyTolerance']
    scratch = job['scratch']
    staging = job['staging']
    create_gdb(scratch)
    create_gdb(staging)
    staged = stage_source(job, scratch)
    job['staged'] = staged
    facts = {}
    precheck(job, staged, facts)
    facts['sourceArea'] = area_sum(staged)
    polygon_fc, lines_fc = build_outputs(job, scratch, staging, facts)
    gates = run_gates(job, scratch, staging, facts, polygon_fc, lines_fc)
    failed = sorted(gate_id for gate_id, gate in gates.items() if not gate.get('pass'))
    polygon_count = int(arcpy.GetCount_management(polygon_fc).getOutput(0))
    line_count = int(arcpy.GetCount_management(lines_fc).getOutput(0))
    result = {'gates': gates,
              'outputs': {'CJDCQ': polygon_fc, 'CJDCQJX': lines_fc},
              'counts': {'CJDCQ': polygon_count, 'CJDCQJX': line_count},
              'villageCodeMasked': facts['villageCode'][:6] + u'******',
              'sourceCount': facts['count'],
              'environment': environment_facts()}
    if failed:
        result['workerStatus'] = 'FAIL'
        result['failedGates'] = failed
        result['error'] = u'Final gates failed: %s' % u', '.join(failed)
        return result
    result['workerStatus'] = 'PASS'
    return result


def main(path):
    job = read_json(path)
    try:
        result = execute(job)
    except Exception as exc:
        result = {'workerStatus': 'FAIL', 'error': to_unicode(exc)}
    write_json(job['result'], result)
    return 0 if result.get('workerStatus') == 'PASS' else 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
