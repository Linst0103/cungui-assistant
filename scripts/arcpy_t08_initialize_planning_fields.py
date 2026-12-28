# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 T08 worker.

Rechecks the current T07 draft read-only, copies it into an isolated
staging File GDB, initializes GHDLMC = JQDLMC per piece from the same row,
and verifies the H01-H07 gates inside the staging GDB only. Never modifies
or repairs a source; never writes outside the staging GDB and the result
JSON. The only business write is GHDLMC on the new copy.
"""
import codecs
import json
import math
import os
import sys

import arcpy

import draft_field_rules

FLAG_YES = u'\u662f'
FLAG_NO = u'\u5426'


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as stream:
        return json.load(stream)


def write_json(path, value):
    with codecs.open(path, 'w', 'utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def business(fields):
    """System columns are not business data.

    GlobalID is a system column too: CopyFeatures (default environments) drops
    the whole column, exactly as a manual copy does, so a GlobalID source
    field is not lost business data. Shape maintenance
    fields are system-generated, excluded the same way,
    required or not.
    """
    result = {}
    for field in fields:
        if field.type in ('OID', 'Geometry', 'GlobalID') \
                or draft_field_rules.is_shape_maintenance_field(field.name):
            continue
        result[field.name.lower()] = field
    return result


def field_signature(field):
    return (field.type.lower(), field.length if field.type.lower() in ('string', 'text') else None)


def full_field_signature(field):
    return (field.type, field.length, field.aliasName, field.isNullable,
            field.required, field.defaultValue, field.domain)


def check_no_subtype_defaults_or_domains(fc, field_names):
    """Fail closed when any watched field carries a subtype default or domain."""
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
                    raise ValueError('Subtype default or domain bound to a watched field')
    except ValueError:
        raise
    except Exception:
        raise ValueError('Subtype inspection failed')


def describe_polygon(path, role):
    if not arcpy.Exists(path):
        raise ValueError('Input missing or unreadable: %s' % role)
    desc = arcpy.Describe(path)
    if desc.datasetType != 'FeatureClass' or desc.shapeType.lower() != 'polygon':
        raise ValueError('Expected a Polygon feature class: %s' % role)
    # An unknown spatial reference is recorded as a fact, never blocked:
    # a manual copy runs the same way (no input-quality gate).
    sr = desc.spatialReference
    return sr.exportToString() if sr else None


def feature_count(path, role):
    try:
        count = int(arcpy.GetCount_management(path).getOutput(0))
    except Exception:
        raise ValueError('Feature count failed: %s' % role)
    return count


def geometry_census(path):
    """Return NULL/empty/valid counts and the fsum planar coverage area."""
    nulls = empties = valid = 0
    areas = []
    for (shape,) in arcpy.da.SearchCursor(path, ['SHAPE@']):
        if shape is None:
            nulls += 1
        elif shape.pointCount == 0:
            empties += 1
        else:
            valid += 1
            areas.append(shape.area)
    return {'null': nulls, 'empty': empties, 'valid': valid,
            'coverageArea': math.fsum(areas)}


def declaration_state(declaration):
    """The input version statement is an optional user declaration.

    Returns (provided, acceptable). Explicitly not provided is acceptable and
    recorded as such; a statement that is present must be complete, and a
    malformed job payload is never treated as "not provided".
    """
    if isinstance(declaration, dict) and declaration.get('provided') is False:
        return False, True
    if not isinstance(declaration, dict):
        return True, False
    complete = all(isinstance(declaration.get(key), basestring)
                   and declaration.get(key).strip()
                   for key in ('version', 'confirmedAt'))
    return True, complete


def collect_input_facts(job):
    """Read-only facts about the current draft before any copying.

    Per the manual-equivalence ruling, geometry quality is recorded, never
    blocked on: a manual copy runs without those prechecks. `measure_internal_
    overlap` stays available for the H06 output comparison, where it belongs.
    """
    source = job['source']
    sr = describe_polygon(source, 'T07 draft')
    count = feature_count(source, 'T07 draft')
    census = geometry_census(source)
    facts = {'source': {'path': source, 'count': count, 'geometry': census},
             'spatialReference': sr}
    facts['source']['t08Gate'] = draft_gate_t08(source, job)
    facts['businessSchema'] = dict((name, field_signature(field))
                                   for name, field in business(arcpy.ListFields(source)).items())
    return facts


def positive_parts(path):
    """Positive-area geometry left in a difference/overlap scratch output."""
    areas = []
    if not arcpy.Exists(path):
        return areas
    for (shape,) in arcpy.da.SearchCursor(path, ['SHAPE@']):
        if shape is not None and not getattr(shape, 'isNullOrEmpty', False) \
                and shape.area > 0:
            areas.append(shape.area)
    return areas


def fresh_scratch(path):
    """Scratch outputs live in the staging only and are rebuilt on demand."""
    if arcpy.Exists(path):
        arcpy.Delete_management(path)


def qc_tolerance(job):
    """Measure at the official QC tolerance: a source file may carry a finer one,
    which turns overlaps the QC tool cannot see into failures."""
    return '%s Meters' % job['thresholds']['xyTolerance']


def measure_gap_and_excess(job, final, staging):
    """Gaps and excess must be empty geometry, never an area-threshold excuse."""
    source, tolerance = job['source'], qc_tolerance(job)
    gap_fc = os.path.join(staging, 't08_gap')
    excess_fc = os.path.join(staging, 't08_excess')
    fresh_scratch(gap_fc)
    fresh_scratch(excess_fc)
    arcpy.Erase_analysis(source, final, gap_fc, tolerance)
    arcpy.Erase_analysis(final, source, excess_fc, tolerance)
    gap_areas = positive_parts(gap_fc)
    excess_areas = positive_parts(excess_fc)
    return {'gapArea': math.fsum(gap_areas), 'gapParts': len(gap_areas),
            'excessArea': math.fsum(excess_areas), 'excessParts': len(excess_areas)}


def measure_internal_overlap(job, staging, target):
    """Intersect the pieces with themselves; self-pairs are not overlaps."""
    overlap_fc = os.path.join(staging, 't08_overlap')
    fresh_scratch(overlap_fc)
    arcpy.Intersect_analysis([target, target], overlap_fc, 'ONLY_FID', qc_tolerance(job))
    fid_fields = [field.name for field in arcpy.ListFields(overlap_fc)
                  if field.name.upper().startswith('FID_')]
    if len(fid_fields) != 2:
        raise ValueError('Overlap measurement could not pair the two FID fields')
    areas = []
    with arcpy.da.SearchCursor(overlap_fc, fid_fields + ['SHAPE@']) as cursor:
        for row in cursor:
            if row[0] != row[1]:
                shape = row[2]
                if shape is not None and not getattr(shape, 'isNullOrEmpty', False) \
                        and shape.area > 0:
                    areas.append(shape.area)
    return {'overlapArea': math.fsum(areas), 'overlapParts': len(areas)}


def environment_facts():
    info = arcpy.GetInstallInfo()
    return {'arcgisVersion': info.get('Version'), 'arcgisBuild': info.get('BuildNumber'),
            'python': sys.version}


def to_unicode(value):
    """ArcPy messages may arrive as non-ASCII bytes; never crash the handler."""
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


def check_no_temp_or_forbidden_fields(actual):
    # Only the exact names T07 itself generates count as temporary leftovers;
    # a source FID_* field is business data, not a T07 residue.
    leftovers = sorted(name for name in actual
                       if draft_field_rules.is_t07_temp_fid(name))
    if leftovers:
        raise ValueError('T07 temporary fields survived: %s' % u', '.join(leftovers))


def draft_gate_t08(fc, job):
    """Read-only recheck of the current T07 draft before any copy is made.

    Everything T08 relies on is asserted here: T02 field physics, legal
    JQDLMC, legal markers, and database-NULL planning fields.
    """
    actual = dict((f.name.lower(), f) for f in arcpy.ListFields(fc))
    if 'dlmc' not in actual or actual['dlmc'].type.lower() != 'string':
        raise ValueError('DLMC text field missing')
    specs = job['fields']
    names = [spec['name'] for spec in specs]
    for spec in specs:
        field = actual.get(spec['name'].lower())
        if field is None or field.type.lower() != 'string' or field.length != spec['length'] \
                or not field.isNullable or field.aliasName != spec['alias']:
            raise ValueError('T02 field definition missing or changed: %s' % spec['name'])
        if not field.editable or field.required or field.defaultValue is not None or field.domain:
            raise ValueError('T02 field editable/required/default/domain mismatch: %s' % spec['name'])
    check_no_subtype_defaults_or_domains(fc, names)
    check_no_temp_or_forbidden_fields(actual)
    count = int(arcpy.GetCount_management(fc).getOutput(0))
    if count <= 0:
        raise ValueError('Draft is empty')
    allowed = set(job['jqdlmc']['allowed'])
    placeholder = job['jqdlmc']['placeholder']
    first_level = set(job['jqdlmc']['firstLevelPlaceholders'])
    markers = [marker['field'] for marker in job['markers']]
    planning = [job['targetField']] + list(job['keepNullFields'])
    combos = {}
    first_level_count = 0
    cursor = arcpy.da.SearchCursor(fc, ['JQDLMC'] + markers + planning)
    try:
        for row in cursor:
            value = row[0]
            # Exact match, identical to T06: only emptiness and the
            # pending marker tolerate whitespace, never the legal name set.
            if not draft_field_rules.is_legal_jqdlmc(value, allowed, placeholder):
                raise ValueError('JQDLMC is empty, pending, or not a legal current name')
            if value in first_level:
                first_level_count += 1
            for offset, field in enumerate(markers):
                if row[1 + offset] not in (FLAG_YES, FLAG_NO):
                    raise ValueError('Boundary marker is not a legal flag: %s' % field)
            for offset, field in enumerate(planning):
                if row[1 + len(markers) + offset] is not None:
                    raise ValueError('Planning field is already filled; T08 requires a '
                                     'database-NULL input: %s' % field)
            combo = u'/'.join(row[1:1 + len(markers)])
            combos[combo] = combos.get(combo, 0) + 1
    finally:
        del cursor
    return {'count': count, 'markerCombos': combos,
            'firstLevelPlaceholderCount': first_level_count}


def schema_of(fc):
    return dict((name, field_signature(field))
                for name, field in business(arcpy.ListFields(fc)).items())


def verify_working_copy(job, work_fc, facts):
    if schema_of(work_fc) != facts['businessSchema']:
        raise ValueError('Working copy business schema changed')
    count = int(arcpy.GetCount_management(work_fc).getOutput(0))
    if count != facts['source']['count']:
        raise ValueError('Working copy feature count changed')
    sr = arcpy.Describe(work_fc).spatialReference
    if not sr or not draft_field_rules.same_spatial_reference(
            sr.exportToString(), facts['spatialReference']):
        raise ValueError('Working copy spatial reference changed')


def initialize_ghdlmc(fc, target_field, source_field, first_level, allowed):
    """The single business write: same-row GHDLMC = JQDLMC, nothing else."""
    filled = first_level_count = 0
    with arcpy.da.UpdateCursor(fc, [source_field, target_field]) as cursor:
        for row in cursor:
            value = row[0]
            # Exact match; whitespace around a name is illegal here.
            if not draft_field_rules.is_legal_jqdlmc(value, allowed):
                raise ValueError('Source JQDLMC is not a legal current name')
            row[1] = value
            cursor.updateRow(row)
            filled += 1
            if value in first_level:
                first_level_count += 1
    return {'filled': filled, 'firstLevelPlaceholderCount': first_level_count}


def run_final_gates(job, staging, facts, fill):
    """H01-H07 in the staging GDB; publish only when every gate passes."""
    final = os.path.join(staging, job['featureClass'])
    allowed = set(job['jqdlmc']['allowed'])
    placeholder = job['jqdlmc']['placeholder']
    markers = [marker['field'] for marker in
               sorted(job['markers'], key=lambda marker: marker['sequence'])]
    keep_null = list(job['keepNullFields'])
    target = job['targetField']

    def marker_combos(fc):
        combos = {}
        with arcpy.da.SearchCursor(fc, markers) as cursor:
            for row in cursor:
                for value in row:
                    if value not in (FLAG_YES, FLAG_NO):
                        raise ValueError('Marker is not a legal flag')
                combo = u'/'.join(row)
                combos[combo] = combos.get(combo, 0) + 1
        return combos

    def planning_non_null_counts(fc, fields):
        counts = dict((name, 0) for name in fields)
        with arcpy.da.SearchCursor(fc, fields) as cursor:
            for row in cursor:
                for index, name in enumerate(fields):
                    if row[index] is not None:
                        counts[name] += 1
        return counts

    def full_signature_map(fc):
        return dict((name, full_field_signature(field))
                    for name, field in business(arcpy.ListFields(fc)).items())

    def compute(gate_id, producer):
        """A gate whose measurement crashes is recorded as not executed with
        the actual exception; it is never faked as a pass, never dropped."""
        try:
            gates[gate_id] = producer()
        except Exception as exc:
            gates[gate_id] = {'pass': False, 'executed': False,
                              'error': to_unicode(exc)}

    def gate01():
        trace = job.get('t07ReportTrace') or {}
        provided = trace.get('provided') is True
        consistent = (not provided) or trace.get('matchesCurrentInput') is True
        contracts = job.get('contracts') or {}
        contracts_ok = (contracts.get('overlay') == 'T04-boundary-overlay-marking'
                        and contracts.get('fields') == 'T02-working-draft-fields')
        passed = (facts['source']['count'] > 0 and contracts_ok and consistent
                  and bool(allowed))
        return {'pass': passed, 'sourceCount': facts['source']['count'],
                'contracts': contracts, 't07ReportTrace': trace}

    def gate02():
        source = job['source']
        src = full_signature_map(source)
        out = full_signature_map(final)
        lowered = set(out)
        # Only the exact names T07 itself generates count as temporary
        # leftovers; a source FID_* field is business data, not a residue.
        # JQDLBM is not forbidden either: `preserved` covers it.
        leftovers = sorted(name for name in lowered
                           if draft_field_rules.is_t07_temp_fid(name))
        illegal = 0
        with arcpy.da.SearchCursor(final, ['JQDLMC']) as cursor:
            for (value,) in cursor:
                if not draft_field_rules.is_legal_jqdlmc(value, allowed, placeholder):
                    illegal += 1
        return {'pass': src == out and not leftovers
                and illegal == 0 and facts['source']['count'] > 0,
                'preserved': src == out, 'temporaryFieldsLeft': leftovers,
                'illegalJQDLMCPieces': illegal}

    def gate03():
        input_combos = facts['source']['t08Gate']['markerCombos']
        output_combos = marker_combos(final)
        return {'pass': input_combos == output_combos,
                'inputCombinations': input_combos,
                'outputCombinations': output_combos}

    def gate04():
        # Input-side NULL planning fields are already a draft_gate_t08
        # premise; only the output side is checked here (the old
        # inputNonNullCounts could never be filled and was dead reporting).
        output_non_null = planning_non_null_counts(final, keep_null)
        return {'pass': not any(output_non_null.values()),
                'outputNonNullCounts': output_non_null,
                'note': u'keep-NULL fields must stay database NULL; blanks, SSBJLX=Z '
                        u'and GKBJLXMC belong to later approved stages'}

    def gate05():
        input_count = facts['source']['count']
        output_count = int(arcpy.GetCount_management(final).getOutput(0))
        illegal = unequal = 0
        with arcpy.da.SearchCursor(final, ['JQDLMC', target]) as cursor:
            for jq, gh in cursor:
                # Exact match, identical to T06.
                if not draft_field_rules.is_legal_jqdlmc(gh, allowed):
                    illegal += 1
                elif gh != jq:
                    unequal += 1
        return {'pass': output_count == input_count and input_count > 0
                and illegal == 0 and unequal == 0,
                'inputCount': input_count, 'outputCount': output_count,
                'illegalPieces': illegal, 'unequalPieces': unequal,
                'filledPieces': fill['filled'],
                'firstLevelPlaceholderCount': fill['firstLevelPlaceholderCount']}

    def gate06():
        thresholds = job['thresholds']
        desc = arcpy.Describe(final)
        sr = desc.spatialReference
        sr_text = sr.exportToString() if sr else None
        count = int(arcpy.GetCount_management(final).getOutput(0))
        census = geometry_census(final)
        input_census = facts['source']['geometry']
        input_total = input_census['coverageArea']
        output_total = census['coverageArea']
        abs_diff = abs(output_total - input_total)
        # An all-NULL-geometry input covers 0 and a clean
        # copy covers 0 too; that is conservation, not a failure -- the
        # relative difference is 0 when the absolute difference is. Only a
        # nonzero difference on a zero-coverage input stays infinite.
        rel_diff = abs_diff / input_total if input_total > 0 \
            else (0.0 if abs_diff == 0 else float('inf'))
        coverage = measure_gap_and_excess(job, final, staging)
        overlap = measure_internal_overlap(job, staging, final)
        # Compared with the input, not an absolute cleanliness demand: NULL,
        # empty and valid pieces pass through the copy unchanged (A-class
        # self-check, not an input-quality gate).
        clean = (census['null'] == input_census['null']
                 and census['empty'] == input_census['empty']
                 and census['valid'] == input_census['valid']
                 and census['valid'] + census['null'] + census['empty'] == count
                 and count > 0)
        passed = (draft_field_rules.same_spatial_reference(sr_text, facts['spatialReference'])
                  and desc.shapeType.lower() == 'polygon' and clean
                  and abs_diff <= output_total * thresholds['absoluteDifference']
                  and rel_diff <= thresholds['relativeDifference']
                  and not coverage['gapParts'] and not coverage['excessParts']
                  and not overlap['overlapParts']
                  and overlap['overlapArea'] <= output_total * thresholds['internalOverlap'])
        return {'pass': passed, 'spatialReference': sr_text, 'geometry': census,
                'inputCoverageArea': input_total, 'outputCoverageArea': output_total,
                'absoluteDifference': abs_diff, 'relativeDifference': rel_diff,
                'thresholds': thresholds,
                'gap': {'area': coverage['gapArea'], 'parts': coverage['gapParts']},
                'excess': {'area': coverage['excessArea'], 'parts': coverage['excessParts']},
                'internalOverlap': overlap}

    def gate07():
        declaration = job.get('sourceDeclaration') or {}
        provided, declared_ok = declaration_state(declaration)
        trace = job.get('t07ReportTrace') or {}
        return {'pass': declared_ok and bool(job.get('fields')) and bool(allowed),
                'sourceDeclarationProvided': provided,
                'sourceDeclaration': declaration, 't07ReportTrace': trace,
                'environment': environment_facts(),
                'note': u'The version statement is an optional user declaration, '
                        u'not a content fingerprint; when it is absent the report '
                        u'says so, and no claim is made that same-path data stayed '
                        u'unmodified afterwards'}

    gates = {}
    compute('H01-input-and-rules', gate01)
    compute('H02-fields-and-basis', gate02)
    compute('H03-markers', gate03)
    compute('H04-stage-duties', gate04)
    compute('H05-initialization', gate05)
    compute('H06-geometry-and-coverage', gate06)
    compute('H07-private-traceability', gate07)
    return gates


def cleanup_staging(staging, final):
    """A published GDB carries only the final feature class; diagnostics stay
    in staging only when the run fails and the staging is retained."""
    arcpy.ClearWorkspaceCache_management()
    final_name = os.path.basename(final)
    previous = arcpy.env.workspace
    arcpy.env.workspace = staging
    try:
        # The workspace argument of List* silently fails on direct GDB paths;
        # only env.workspace reliably lists this staging.
        for name in arcpy.ListFeatureClasses('*') or []:
            if name != final_name and name.startswith('t08_'):
                arcpy.Delete_management(os.path.join(staging, name))
        for name in arcpy.ListTables('*') or []:
            if name.startswith('t08_'):
                arcpy.Delete_management(os.path.join(staging, name))
    finally:
        arcpy.env.workspace = previous


def execute(job):
    staging = job['staging']
    if arcpy.Exists(staging) or os.path.exists(staging):
        raise ValueError('Staging already exists')
    arcpy.CreateFileGDB_management(os.path.dirname(staging), os.path.basename(staging))
    facts = collect_input_facts(job)
    work = os.path.join(staging, 't08_work')
    arcpy.CopyFeatures_management(job['source'], work)
    verify_working_copy(job, work, facts)
    allowed = set(job['jqdlmc']['allowed'])
    first_level = set(job['jqdlmc']['firstLevelPlaceholders'])
    fill = initialize_ghdlmc(work, job['targetField'], 'JQDLMC', first_level, allowed)
    final = os.path.join(staging, job['featureClass'])
    arcpy.Rename_management(work, final)
    if not arcpy.Exists(final):
        raise ValueError('Final feature class missing after rename')
    gates = run_final_gates(job, staging, facts, fill)
    result = {'finalFeatureClass': final,
              'finalCount': int(arcpy.GetCount_management(final).getOutput(0)),
              'copyTool': 'CopyFeatures_management',
              'gates': gates,
              'inputs': {'source': {'count': facts['source']['count'],
                                    'geometry': facts['source']['geometry'],
                                    't08Gate': facts['source']['t08Gate']}},
              'environment': environment_facts()}
    failed = sorted(gate_id for gate_id, gate in gates.items() if not gate.get('pass'))
    if failed:
        # A gate failure keeps every computed fact for private diagnosis;
        # the staging stays and nothing is published.
        result['workerStatus'] = 'FAIL'
        result['failedGates'] = failed
        result['error'] = u'Final gates failed: %s' % u', '.join(failed)
        return result
    try:
        cleanup_staging(staging, final)
    except Exception as exc:
        result['workerStatus'] = 'FAIL'
        result['error'] = u'Staging cleanup failed: %s' % to_unicode(exc)
        return result
    result['workerStatus'] = 'PASS'
    return result


def main(path):
    job = read_json(path)
    try:
        result = execute(job)
    except Exception as exc:
        # Precheck failures carry no gate facts yet; report honestly without
        # inventing them.
        result = {'workerStatus': 'FAIL', 'error': to_unicode(exc)}
    write_json(job['result'], result)
    return 0 if result.get('workerStatus') == 'PASS' else 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
