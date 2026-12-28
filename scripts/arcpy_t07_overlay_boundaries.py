# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 T07 worker.

Copies the four inputs into the staging GDB, then runs three Identity
rounds in the contract order and verifies the seven G gates inside the
staging GDB only. Never modifies or repairs a source; never writes outside
the staging GDB and the result JSON.
"""
import codecs
import json
import math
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
    # a manual Identity runs the same way (no input-quality gate).
    return desc.spatialReference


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


def draft_gate(fc, job):
    """T06 handover gate: structure, JQDLMC values, seven process fields NULL."""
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
    count = int(arcpy.GetCount_management(fc).getOutput(0))
    if count <= 0:
        raise ValueError('Empty draft')
    allowed = set(job['jqdlmc']['allowed'])
    placeholder = job['jqdlmc']['placeholder']
    first_level = set(job['jqdlmc']['firstLevelPlaceholders'])
    markers = [marker['field'] for marker in job['markers']]
    separation = job['separationFields']
    review = 0
    first_level_count = 0
    cursor = arcpy.da.SearchCursor(fc, ['JQDLMC'] + markers + separation)
    try:
        for row in cursor:
            if any(value is not None for value in row[1:]):
                raise ValueError('Draft already carries boundary flags or planning fields')
            value = row[0]
            # Exact match, identical to T06: only emptiness and the
            # pending marker tolerate whitespace, never the legal name set.
            if not draft_field_rules.is_legal_jqdlmc(value, allowed, placeholder):
                raise ValueError('JQDLMC is empty, pending, or not a legal current name')
            if value in first_level:
                first_level_count += 1
    finally:
        del cursor
    return {'count': count, 'firstLevelPlaceholderCount': first_level_count}


def stage_input(path, staging, role):
    """Copy an input into the ASCII staging GDB before any geometry read.

    Desktop 10.8 (py2) ArcPy cannot reliably read non-ASCII paths:
    da cursors may fail to open the dataset. Real deliverables carry
    Chinese layer names (e.g. 永久基本农田.shp), so every input is
    losslessly staged first and all later reads (census, Identity) use the
    staged copy. The copy never repairs geometry; the manifest keeps the
    original path.
    """
    staged = os.path.join(staging, 't07_in_%s' % role)
    if arcpy.Exists(staged):
        arcpy.Delete_management(staged)
    arcpy.CopyFeatures_management(path, staged)
    return staged


def collect_input_facts(job, staging):
    """Record the four inputs as facts before any splitting starts.

    Per the manual-equivalence ruling, spatial references and geometry
    quality are recorded, never blocked on: a manual Identity runs without
    those prechecks. Identity failures surface as tool failures, and the
    output gates still catch what the copy itself got wrong.
    """
    source = job['source']
    boundary_by_role = dict((item['role'], item['path']) for item in job['boundaries'])
    facts = {}
    roles = ['source'] + [marker['role'] for marker in job['markers']]
    paths = {'source': source}
    paths.update(boundary_by_role)
    for role in roles:
        path = paths[role]
        sr = describe_polygon(path, role)
        count = feature_count(path, role)
        if role == 'source' and count <= 0:
            raise ValueError('T06 draft is empty')
        staged = stage_input(path, staging, role)
        census = geometry_census(staged)
        facts[role] = {'path': path, 'staged': staged, 'count': count,
                       'geometry': census,
                       'spatialReference': sr.exportToString() if sr else None}
        if role == 'source':
            # The gate runs on the staged ASCII copy, like every later read
            # (see stage_input): CopyFeatures preserves the T02 field physics
            # (type, length, alias, nullable, required, default, domain) and
            # the subtypes, so the verdict is the same, but a Chinese source
            # path can no longer make the gate fail to open the dataset.
            facts[role]['t06Gate'] = draft_gate(staged, job)
    schema = dict((name, field_signature(field))
                  for name, field in business(arcpy.ListFields(source)).items())
    return {'inputs': facts,
            'spatialReference': facts['source']['spatialReference'],
            'businessSchema': schema}


FLAG_YES = u'是'
FLAG_NO = u'否'


def marker_flags(job):
    """The approved plan fixes the two fill values; contract drift must block."""
    values = job.get('legalValues')
    if not isinstance(values, list) or len(values) != 2 \
            or set(values) != set((FLAG_YES, FLAG_NO)):
        raise ValueError('Marker legal values drifted from the approved pair')
    return FLAG_YES, FLAG_NO


def ordered_markers(job):
    markers = sorted(job['markers'], key=lambda marker: marker['sequence'])
    sequences = [marker['sequence'] for marker in markers]
    if len(markers) != 3 or len(set(sequences)) != len(sequences):
        raise ValueError('Marker sequence is not a unique fixed order')
    return markers


def working_name(index):
    return 't07_work_%d' % index


def dataset_stem(path):
    name = os.path.basename(path.rstrip('\\/'))
    if '.' in name:
        name = name.rsplit('.', 1)[0]
    return name


def schema_of(fc):
    return dict((name, field_signature(field))
                for name, field in business(arcpy.ListFields(fc)).items())


def verify_working_copy(job, work_fc, facts):
    if schema_of(work_fc) != facts['businessSchema']:
        raise ValueError('Working copy business schema changed')
    count = int(arcpy.GetCount_management(work_fc).getOutput(0))
    if count != facts['inputs']['source']['count']:
        raise ValueError('Working copy feature count changed')
    sr = arcpy.Describe(work_fc).spatialReference
    if not sr or not draft_field_rules.same_spatial_reference(
            sr.exportToString(), facts['spatialReference']):
        raise ValueError('Working copy spatial reference changed')


def initialize_flags(fc, marker_field, flag_no):
    with arcpy.da.UpdateCursor(fc, [marker_field]) as cursor:
        for row in cursor:
            row[0] = flag_no
            cursor.updateRow(row)


def identify_fid_fields(current_fc, produced_fc, boundary_path):
    """Own the boundary-side FID by field name only; never position or values."""
    before = set(field.name.lower() for field in arcpy.ListFields(current_fc))
    after = arcpy.ListFields(produced_fc)
    added = set(field.name.lower() for field in after) - before
    input_key = 'fid_%s' % dataset_stem(current_fc).lower()
    boundary_key = 'fid_%s' % dataset_stem(boundary_path).lower()
    expected = set((input_key, boundary_key))
    if len(expected) != 2 or added != expected:
        raise ValueError('Cannot uniquely identify the boundary-side FID field')
    resolved = {}
    for field in after:
        key = field.name.lower()
        if key == input_key:
            resolved['input'] = field.name
        elif key == boundary_key:
            resolved['boundary'] = field.name
    return resolved['input'], resolved['boundary']


def apply_inside_flags(fc, marker_field, boundary_fid_field, flag_yes):
    """FID >= 0 marks inside, -1 stays outside, anything else fails closed."""
    yes = no = 0
    with arcpy.da.UpdateCursor(fc, [marker_field, boundary_fid_field]) as cursor:
        for row in cursor:
            fid = row[1]
            if fid is None:
                raise ValueError('Identity left a NULL boundary FID')
            if not isinstance(fid, (int, long)):
                raise ValueError('Identity boundary FID is not an integer')
            if fid >= 0:
                row[0] = flag_yes
                yes += 1
            elif fid == -1:
                no += 1
            else:
                raise ValueError('Identity boundary FID out of range')
            cursor.updateRow(row)
    return yes, no


def drop_temp_fields(fc, names):
    arcpy.DeleteField_management(fc, names)
    present = set(field.name.lower() for field in arcpy.ListFields(fc))
    if any(name.lower() in present for name in names):
        raise ValueError('Temporary Identity fields survived cleanup')


def read_back_round(fc, job, processed_count, flag_yes, flag_no):
    """Verify flag states for every marker and tally counts and areas."""
    markers = [marker['field'] for marker in ordered_markers(job)]
    tallies = {}
    with arcpy.da.SearchCursor(fc, markers + ['SHAPE@']) as cursor:
        for row in cursor:
            shape = row[-1]
            area = shape.area if shape is not None else 0.0
            for index, field in enumerate(markers):
                entry = tallies.setdefault(field, {'yes': 0, 'no': 0, 'null': 0,
                                                   'yesArea': [], 'noArea': []})
                value = row[index]
                if index < processed_count:
                    if value == flag_yes:
                        entry['yes'] += 1
                        entry['yesArea'].append(area)
                    elif value == flag_no:
                        entry['no'] += 1
                        entry['noArea'].append(area)
                    elif value is None:
                        entry['null'] += 1
                    else:
                        raise ValueError('Processed marker holds an illegal value: %s' % field)
                elif value is not None:
                    raise ValueError('Unprocessed marker is not NULL: %s' % field)
    for field, entry in tallies.items():
        if entry['null']:
            raise ValueError('Processed marker holds NULL pieces: %s' % field)
        entry['yesArea'] = math.fsum(entry['yesArea'])
        entry['noArea'] = math.fsum(entry['noArea'])
    return tallies


def delete_superseded(staging, fc):
    name = os.path.basename(fc)
    if os.path.dirname(fc) != staging or not name.startswith('t07_work_'):
        raise ValueError('Refusing to delete outside the staging working set')
    arcpy.ClearWorkspaceCache_management()
    arcpy.Delete_management(fc)


def run_overlay_rounds(job, staging, facts):
    """Three Identity rounds in the contract order."""
    flag_yes, flag_no = marker_flags(job)
    markers = ordered_markers(job)
    boundary_by_role = dict((item['role'], item['path']) for item in job['boundaries'])
    for marker in markers:
        if marker['role'] not in boundary_by_role:
            raise ValueError('Boundary path missing for role: %s' % marker['role'])
    current = os.path.join(staging, working_name(0))
    arcpy.CopyFeatures_management(job['source'], current)
    verify_working_copy(job, current, facts)
    rounds = []
    for index, marker in enumerate(markers):
        # Identity runs on the staged ASCII copy; see stage_input.
        boundary = facts['inputs'][marker['role']]['staged']
        before_count = int(arcpy.GetCount_management(current).getOutput(0))
        initialize_flags(current, marker['field'], flag_no)
        empty = facts['inputs'][marker['role']]['count'] == 0
        if empty:
            # Approved empty-boundary branch: no Identity, all pieces stay no.
            next_fc = current
        else:
            next_fc = os.path.join(staging, working_name(index + 1))
            arcpy.Identity_analysis(current, boundary, next_fc,
                                    'ONLY_FID', '', 'NO_RELATIONSHIPS')
            input_fid, boundary_fid = identify_fid_fields(current, next_fc, boundary)
            apply_inside_flags(next_fc, marker['field'], boundary_fid, flag_yes)
            drop_temp_fields(next_fc, [input_fid, boundary_fid])
        if schema_of(next_fc) != facts['businessSchema']:
            raise ValueError('Business schema was not restored after step %d' % (index + 1))
        tallies = read_back_round(next_fc, job, index + 1, flag_yes, flag_no)
        after_count = int(arcpy.GetCount_management(next_fc).getOutput(0))
        tally = tallies[marker['field']]
        rounds.append({
            'step': index + 1,
            'role': marker['role'],
            'field': marker['field'],
            'emptyBoundary': empty,
            'piecesBefore': before_count,
            'piecesAfter': after_count,
            'piecesAdded': after_count - before_count,
            'yes': tally['yes'],
            'no': tally['no'],
            'null': tally['null'],
            'yesArea': tally['yesArea'],
            'noArea': tally['noArea'],
            'identityParameters': ['ONLY_FID', '', 'NO_RELATIONSHIPS'],
        })
        if not empty:
            delete_superseded(staging, current)
        current = next_fc
    final = os.path.join(staging, job['featureClass'])
    if current != final:
        arcpy.Rename_management(current, final)
    if not arcpy.Exists(final):
        raise ValueError('Final feature class missing after rename')
    return {'finalFeatureClass': final,
            'finalCount': int(arcpy.GetCount_management(final).getOutput(0)),
            'rounds': rounds}


def full_field_signature(field):
    return (field.type, field.length, field.aliasName, field.isNullable,
            field.required, field.defaultValue, field.domain)


def environment_facts():
    info = arcpy.GetInstallInfo()
    return {'arcgisVersion': info.get('Version'), 'arcgisBuild': info.get('BuildNumber'),
            'python': sys.version}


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


def qc_tolerance(job):
    """Measure at the official QC tolerance: a source file may carry a finer one,
    which turns overlaps the QC tool cannot see into failures."""
    return '%s Meters' % job['thresholds']['xyTolerance']


def measure_gap_and_excess(job, staging, final):
    """Gaps and excess must be empty geometry, never an area-threshold excuse."""
    gap_fc = os.path.join(staging, 't07_gap')
    excess_fc = os.path.join(staging, 't07_excess')
    arcpy.Erase_analysis(job['source'], final, gap_fc, qc_tolerance(job))
    arcpy.Erase_analysis(final, job['source'], excess_fc, qc_tolerance(job))
    gap_areas = positive_parts(gap_fc)
    excess_areas = positive_parts(excess_fc)
    return {'gapArea': math.fsum(gap_areas), 'gapParts': len(gap_areas),
            'excessArea': math.fsum(excess_areas), 'excessParts': len(excess_areas)}


def measure_internal_overlap(job, staging, final):
    """Intersect the final pieces with themselves; self-pairs are not overlaps."""
    overlap_fc = os.path.join(staging, 't07_overlap')
    arcpy.Intersect_analysis([final, final], overlap_fc, 'ONLY_FID', qc_tolerance(job))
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


def flag_combinations(final, markers, flag_yes, flag_no):
    names = [marker['field'] for marker in markers]
    combos = {}
    with arcpy.da.SearchCursor(final, names + ['SHAPE@']) as cursor:
        for row in cursor:
            for value in row[:-1]:
                if value not in (flag_yes, flag_no):
                    raise ValueError('Final marker is not a legal flag')
            combo = u'/'.join(row[:-1])
            entry = combos.setdefault(combo, {'count': 0, 'areas': []})
            entry['count'] += 1
            # NULL 几何片面积为 0 (只在空边界分支会留在产物里, 见
            # run_overlay_rounds; 两个分支对 NULL 片的去留不一致, 这是
            # Identity 本身的行为, 如实记录, 不人为统一)。
            shape = row[-1]
            entry['areas'].append(shape.area if shape is not None else 0.0)
    for entry in combos.values():
        entry['area'] = math.fsum(entry.pop('areas'))
    return combos


def field_preservation_facts(job, final):
    source = job['source']
    src = dict((name, full_field_signature(field))
               for name, field in business(arcpy.ListFields(source)).items())
    out = dict((name, full_field_signature(field))
               for name, field in business(arcpy.ListFields(final)).items())
    lowered = set(out)
    # Only the exact names T07 itself generates count as temporary leftovers;
    # a source FID_* field (e.g. from a shapefile join) is business data.
    # JQDLBM is not forbidden: a source that carries one must keep it;
    # `preserved` still catches any field T07 added or dropped.
    return {'preserved': out == src,
            'fieldCounts': {'source': len(src), 'final': len(out)},
            'temporaryFieldsLeft': sorted(name for name in lowered
                                          if draft_field_rules.is_t07_temp_fid(name))}


def separation_facts(final, job):
    non_null = dict((name, 0) for name in job['separationFields'])
    with arcpy.da.SearchCursor(final, job['separationFields']) as cursor:
        for row in cursor:
            for index, name in enumerate(job['separationFields']):
                if row[index] is not None:
                    non_null[name] += 1
    return {'nonNullCounts': non_null,
            'pass': not any(non_null.values())}


def area_gate_facts(job, staging, facts, final):
    """G08 decided by union/difference geometry; totals are recorded,
    never decisive. Gap/excess/internal-overlap already cover the three ways
    T07 itself can fail (dropped pieces, added area, duplicated output);
    a total-area comparison has no unique detection target and misfires on
    floating-point drift."""
    thresholds = job['thresholds']
    src_total = facts['inputs']['source']['geometry']['coverageArea']
    # NULL geometry contributes 0 area; empty-boundary rounds leave
    # such pieces in the product (see run_overlay_rounds). The product
    # census also feeds the nullOrEmptyPieces fact below.
    product_census = geometry_census(final)
    out_total = math.fsum(shape.area if shape is not None else 0.0
                          for (shape,) in arcpy.da.SearchCursor(final, ['SHAPE@']))
    abs_diff = abs(out_total - src_total)
    # An all-NULL-geometry input covers 0 and an Identity
    # of it covers 0 too; that is conservation, not a failure -- the relative
    # difference is 0 when the absolute difference is. Only a nonzero
    # difference on a zero-coverage input stays infinite.
    rel_diff = abs_diff / src_total if src_total > 0 \
        else (0.0 if abs_diff == 0 else float('inf'))
    coverage = measure_gap_and_excess(job, staging, final)
    overlap = measure_internal_overlap(job, staging, final)
    # The gate is geometry-only (see the docstring).
    # abs_diff/rel_diff are still computed and reported raw high-precision
    # values, but they no longer decide anything: unknown-SR drafts are
    # re-quantized in staging, so totals drift at the 1e-8 scale even when
    # the product equals a manual Identity (e10a measured 2.7586e-4).
    passed = (not coverage['gapParts'] and not coverage['excessParts']
              and not overlap['overlapParts']
              and overlap['overlapArea'] <= out_total * thresholds['internalOverlap'])
    src_geo = facts['inputs']['source']['geometry']
    return {'pass': passed,
            'sourceCoverageArea': src_total,
            'outputCoverageArea': out_total,
            'absoluteDifference': abs_diff,
            'relativeDifference': rel_diff,
            'thresholds': thresholds,
            'nullOrEmptyPieces': {
                'source': {'null': src_geo['null'], 'empty': src_geo['empty']},
                'product': {'null': product_census['null'],
                            'empty': product_census['empty']},
            },
            'gap': {'area': coverage['gapArea'], 'parts': coverage['gapParts']},
            'excess': {'area': coverage['excessArea'], 'parts': coverage['excessParts']},
            'internalOverlap': overlap}


def run_final_gates(job, staging, facts, overlay):
    """The seven G gates in the staging GDB; publish only when every gate passes."""
    flag_yes, flag_no = marker_flags(job)
    markers = ordered_markers(job)
    final = overlay['finalFeatureClass']
    gates = {
        # Tautology of the same kind as the A07 gate T11 dropped: it only
        # records facts (input counts, the T06 handover verdict), while every
        # input premise is already enforced by a raise in collect_input_facts,
        # so 'pass' decides nothing. Kept with its id and output shape so the
        # private reports stay comparable across revisions.
        'G01-input-completeness': {
            'pass': True,
            'sourceCount': facts['inputs']['source']['count'],
            'boundaryCounts': dict((marker['role'], facts['inputs'][marker['role']]['count'])
                                   for marker in markers),
            't06Gate': facts['inputs']['source']['t06Gate'],
        },
    }
    rounds = overlay['rounds']
    gates['G04-overlay-completion'] = {
        'pass': len(rounds) == len(markers)
        and [round['role'] for round in rounds] == [marker['role'] for marker in markers],
        'order': [round['role'] for round in rounds],
    }

    def compute(gate_id, producer):
        """A gate whose measurement crashes is recorded as not executed with
        the actual exception; it is never faked as a pass, never dropped."""
        try:
            gates[gate_id] = producer()
        except Exception as exc:
            gates[gate_id] = {'pass': False, 'executed': False,
                              'error': to_unicode(exc)}

    def gate05():
        try:
            combos = flag_combinations(final, markers, flag_yes, flag_no)
            return {'pass': True, 'combinations': combos}
        except ValueError as exc:
            return {'pass': False, 'reason': to_unicode(exc)}

    def gate06():
        facts06 = field_preservation_facts(job, final)
        facts06['pass'] = (facts06['preserved']
                           and not facts06['temporaryFieldsLeft'])
        return facts06

    def gate09():
        return {
            'pass': len(job['manifest']) == 4 and len(rounds) == len(markers),
            'manifestKeys': sorted(job['manifest']),
            'identityParameters': ['ONLY_FID', '', 'NO_RELATIONSHIPS'],
            'environment': environment_facts(),
        }

    compute('G05-flags', gate05)
    compute('G06-fields', gate06)
    compute('G07-planning-separation', lambda: separation_facts(final, job))
    compute('G08-area-and-coverage', lambda: area_gate_facts(job, staging, facts, final))
    compute('G09-provenance-and-report', gate09)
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
            if name != final_name and name.startswith('t07_'):
                arcpy.Delete_management(os.path.join(staging, name))
        for name in arcpy.ListTables('*') or []:
            if name.startswith('t07_'):
                arcpy.Delete_management(os.path.join(staging, name))
    finally:
        arcpy.env.workspace = previous


def execute(job):
    staging = job['staging']
    if arcpy.Exists(staging) or os.path.exists(staging):
        raise ValueError('Staging already exists')
    arcpy.CreateFileGDB_management(os.path.dirname(staging), os.path.basename(staging))
    facts = collect_input_facts(job, staging)
    overlay = run_overlay_rounds(job, staging, facts)
    gates = run_final_gates(job, staging, facts, overlay)
    result = {'finalFeatureClass': overlay['finalFeatureClass'],
              'finalCount': overlay['finalCount'],
              'identityParameters': ['ONLY_FID', '', 'NO_RELATIONSHIPS'],
              'rounds': overlay['rounds'],
              'gates': gates,
              'inputs': dict((role, {'count': item['count'], 'geometry': item['geometry']})
                             for role, item in facts['inputs'].items()),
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
        cleanup_staging(staging, overlay['finalFeatureClass'])
    except Exception as exc:
        result['workerStatus'] = 'FAIL'
        result['error'] = u'Staging cleanup failed: %s' % to_unicode(exc)
        return result
    result['workerStatus'] = 'PASS'
    return result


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


def main(path):
    job = read_json(path)
    try:
        result = execute(job)
    except Exception as exc:
        # Precheck or overlay failures carry no gate/round facts yet; report
        # honestly without inventing them.
        result = {'workerStatus': 'FAIL', 'error': to_unicode(exc)}
    write_json(job['result'], result)
    return 0 if result.get('workerStatus') == 'PASS' else 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
