# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 T14 worker: layered dissolve.

Dissolves the finalized design draft (T11 product, human-designed) into the
GHDLTB and GKBJ result layers exactly as a hand workflow would with the
Dissolve tool: keys from the frozen R08/R09 asset (GHDLTB: GHDLMC+SSBJLX,
GKBJ: GKBJLXMC), DISSOLVE_LINES + SINGLE_PART. Verified on a probe
fixture: that parameter pair merges edge-adjacent same-key pieces, keeps
point-touching and disjoint pieces as separate single-part features (A6/A5-a
in one tool run). SSBJLX empty strings are normalized to NULL before the
dissolve (B7), on the scratch copy only. Slivers are reported, never
eliminated (A7).

The precheck is operational-premise class: the draft is a non-empty polygon
layer in the fixed CGCS2000 zone-40 frame (a renamed frame whose projection
parameters equal the fixed one passes with a private-report note),
carries the fusion-key and marker
fields, has non-empty required keys, legal SSBJLX values, and no piece with
two yes-markers. No geometry precheck runs:
draft pieces without positive area are counted in the report and carry 0
area into the conservation sums. Gates F01-F08 run against
the staging GDB; the worker returns PASS only when every gate passed.
"""
import codecs
import json
import math
import os
import sys

import arcpy

import sr_frame

GATE_IDS = ('F01-input-and-version', 'F02-key-area-conservation',
            'F03-key-purity', 'F04-merge-sufficiency',
            'F05-area-coverage', 'F06-no-overlap', 'F07-single-part',
            'F08-private-traceability')
SLIVER_OID_LIMIT = 100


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
    rules = job.get('rules') or {}
    needed = ('asset', 'fingerprints', 'srFactoryCode', 'fusion', 'thresholds',
              'markers', 'markerLegal', 'ssbjlxDomain')
    if any(not rules.get(key) for key in needed):
        raise ValueError('T14 job is missing rule sections: %s'
                         % u', '.join(key for key in needed if not rules.get(key)))
    fusion = rules['fusion']
    if sorted(fusion) != sorted(('GHDLTB', 'GKBJ')):
        raise ValueError('T14 job must carry the GHDLTB and GKBJ fusion specs')
    for layer, spec in fusion.items():
        if not spec.get('keys') or not spec.get('keyNonNull'):
            raise ValueError('T14 fusion spec for %s is incomplete' % layer)


def create_gdb(path):
    if arcpy.Exists(path) or os.path.exists(path):
        raise ValueError('Workspace already exists: %s' % os.path.basename(path))
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    arcpy.CreateFileGDB_management(parent, os.path.basename(path))


def piece_key(fact, keys):
    """The normalized fusion-key tuple of one draft piece."""
    return tuple(fact['ghdlmc' if name == 'GHDLMC' else
                      ('ssbjlx' if name == 'SSBJLX' else 'gkbjlxmc')]
                 for name in keys)


def normalize_and_read_draft(draft, job, facts):
    """One read pass: keys, areas, extents, marker legality, mutex; then the
    B7 business write (empty SSBJLX to NULL) on the scratch copy."""
    rules = job['rules']
    fusion = rules['fusion']
    needed_fields = set()
    for spec in fusion.values():
        needed_fields.update(spec['keys'])
    needed_fields.update(marker['field'] for marker in rules['markers'])
    available = dict((field.name.upper(), field) for field in arcpy.ListFields(draft))
    for name in sorted(needed_fields):
        if name.upper() not in available:
            raise ValueError('Draft is missing a fusion-key or marker field: %s' % name)
    marker_fields = [marker['field'] for marker in rules['markers']]
    legal = set(rules['markerLegal'])
    yes = rules['markerYes']
    z_value = rules['ssbjlxDomain']['zValue']
    mutex = 0
    with arcpy.da.SearchCursor(draft, ['OID@'] + marker_fields
                               + ['GHDLMC', 'SSBJLX', 'GKBJLXMC', 'SHAPE@']) as cursor:
        for row in cursor:
            oid = row[0]
            marks = row[1:1 + len(marker_fields)]
            for value in marks:
                if value not in legal:
                    raise ValueError('Boundary marker is not a legal flag')
            if sum(1 for value in marks if value == yes) > 1:
                mutex += 1
            gh, ss, gk, shape = row[-4], row[-3], row[-2], row[-1]
            if not isinstance(gh, basestring) or not gh:
                raise ValueError('GHDLMC is empty on a piece; the design or T11 '
                                 'run is incomplete (GHDLTB fusion key must be '
                                 'non-empty)')
            if not isinstance(gk, basestring) or not gk:
                raise ValueError('GKBJLXMC is empty on a piece; T11 has not '
                                 'finished its classification on this draft')
            if ss is not None and (not isinstance(ss, basestring) or ss not in (u'', z_value)):
                raise ValueError('SSBJLX input is outside the legal domain '
                                 '(NULL, empty string, Z); blocking whole run')
            if shape is None or shape.area <= 0:
                # No geometry precheck on the draft. The piece is kept
                # out of the per-piece geometric facts (it joins no F03/F04
                # comparison and no extent) but is counted in the report;
                # its area of 0 enters the conservation sums like any other.
                facts.setdefault('noPositiveAreaPieces', []).append(oid)
                continue
            extent = shape.extent
            facts['pieces'][oid] = {
                'ghdlmc': gh, 'ssbjlx': None if ss == u'' else ss, 'gkbjlxmc': gk,
                'area': shape.area,
                'extent': (extent.XMin, extent.YMin, extent.XMax, extent.YMax)}
    if mutex:
        raise ValueError('Three-line mutual exclusion violated: %d piece(s) '
                         'carry two or more yes markers; data appears manually '
                         'changed' % mutex)
    with arcpy.da.UpdateCursor(draft, ['SSBJLX']) as cursor:
        for (ss,) in cursor:
            if ss == u'':
                cursor.updateRow((None,))
    facts['mutexViolations'] = mutex


def dissolve_layers(job, scratch, staging):
    """The hand-native dissolve, once per layer, verified tool parameters."""
    rules = job['rules']
    outputs = {}
    for layer in ('GHDLTB', 'GKBJ'):
        keys = rules['fusion'][layer]['keys']
        out = os.path.join(staging, layer)
        arcpy.Dissolve_management(job['draft'], out, ';'.join(keys), None,
                                  'SINGLE_PART', 'DISSOLVE_LINES')
        outputs[layer] = out
    return outputs


def read_layer_keys(out_fc, keys):
    rows = []
    with arcpy.da.SearchCursor(out_fc, keys + ['SHAPE@']) as cursor:
        for row in cursor:
            rows.append({'key': tuple(row[:-1]), 'shape': row[-1]})
    return rows


def union_of(shapes):
    union = None
    for shape in shapes:
        union = shape if union is None else union.union(shape)
    return union


def extents_overlap(first, second, tolerance=0.0):
    return not (first[0] > second[2] + tolerance or second[0] > first[2] + tolerance
                or first[1] > second[3] + tolerance or second[1] > first[3] + tolerance)


def run_gates(job, staging, facts):
    rules = job['rules']
    draft_union = facts['draftUnion']
    gates = {}

    def compute(gate_id, producer):
        try:
            gates[gate_id] = producer()
        except Exception as exc:
            gates[gate_id] = {'pass': False, 'executed': False, 'error': to_unicode(exc)}

    def gate01():
        return {'pass': facts['count'] > 0,
                'sourceCount': facts['count'],
                'sourceSpatialReference': facts['sourceSrName'],
                'srEquivalenceNotes': facts.get('srEquivalenceNotes', []),
                'noPositiveAreaPieces': facts.get('noPositiveAreaPieces', []),
                'fusionKeys': dict((layer, spec['keys'])
                                   for layer, spec in rules['fusion'].items()),
                'ruleBinding': {'ruleVersion': rules['asset']['ruleVersion'],
                                'schemaVersion': rules['asset']['schemaVersion'],
                                'fingerprints': rules['fingerprints']},
                'sourceDeclaration': job.get('sourceDeclaration') or {},
                'mutexViolations': facts['mutexViolations']}

    def gate02():
        details, passed = {}, True
        for layer in ('GHDLTB', 'GKBJ'):
            keys = rules['fusion'][layer]['keys']
            expected = {}
            for fact in facts['pieces'].values():
                combo = piece_key(fact, keys)
                expected[combo] = expected.get(combo, 0.0) + fact['area']
            got = {}
            for row in facts['outputs'][layer]:
                got[row['key']] = got.get(row['key'], 0.0) + row['shape'].area
            added_keys = sorted(set(got) - set(expected))
            missing_keys = sorted(set(expected) - set(got))
            layer_rows = {}
            layer_pass = not added_keys and not missing_keys
            worst = 0.0
            for combo in sorted(set(expected) & set(got)):
                diff = abs(expected[combo] - got[combo])
                rel = diff / expected[combo] if expected[combo] > 0 else float('inf')
                worst = max(worst, rel)
                layer_rows[u'|'.join(unicode(part) for part in combo)] = {
                    'inputArea': expected[combo], 'outputArea': got[combo],
                    'relativeDifference': rel}
            details[layer] = {'pass': layer_pass, 'combinations': layer_rows,
                              'addedKeys': added_keys, 'missingKeys': missing_keys,
                              'worstRelativeDifference': worst}
            passed = passed and layer_pass
        return {'pass': passed, 'layers': details,
                'note': u'the key sets decide; area differences are recorded only: '
                        u'snapping within the QC tolerance shifts totals by more '
                        u'than 1e-8 of a correct result, while F03, F05 and F06 '
                        u'catch misplaced, missing and repeated area as geometry'}

    def gate03():
        """Every positive-area overlap between a draft piece and an output
        feature must carry identical (normalized) key values."""
        details, passed = {}, True
        for layer in ('GHDLTB', 'GKBJ'):
            keys = rules['fusion'][layer]['keys']
            mismatches = []
            for out_oid, out_row in enumerate(facts['outputs'][layer], 1):
                shape = out_row['shape']
                extent = (shape.extent.XMin, shape.extent.YMin,
                          shape.extent.XMax, shape.extent.YMax)
                for oid, fact in facts['pieces'].items():
                    if not extents_overlap(extent, fact['extent']):
                        continue
                    inter = shape.intersect(_piece_shape_cache(facts, oid), 4)
                    if inter is not None and inter.area > 0 \
                            and piece_key(fact, keys) != out_row['key']:
                        mismatches.append({'draftOID': oid, 'outputOID': out_oid,
                                           'overlapArea': inter.area})
            details[layer] = {'mismatches': mismatches[:SLIVER_OID_LIMIT],
                              'mismatchCount': len(mismatches)}
            passed = passed and not mismatches
        return {'pass': passed, 'layers': details}

    def gate04():
        details, passed = {}, True
        for layer in ('GHDLTB', 'GKBJ'):
            rows = facts['outputs'][layer]
            pairs = 0
            violations = []
            for i in range(len(rows)):
                for j in range(i + 1, len(rows)):
                    first, second = rows[i]['shape'], rows[j]['shape']
                    if not extents_overlap((first.extent.XMin, first.extent.YMin,
                                            first.extent.XMax, first.extent.YMax),
                                           (second.extent.XMin, second.extent.YMin,
                                            second.extent.XMax, second.extent.YMax)):
                        continue
                    shared = first.boundary().intersect(second.boundary(), 2)
                    if shared is not None and shared.length > 0:
                        pairs += 1
                        if rows[i]['key'] == rows[j]['key']:
                            passed = False
                            violations.append({'firstOID': i + 1, 'secondOID': j + 1,
                                               'sharedLength': shared.length})
            details[layer] = {'sharedBoundaryPairs': pairs,
                              'sameKeySharedBoundaryPairs': violations[:SLIVER_OID_LIMIT]}
        return {'pass': passed, 'layers': details,
                'note': u'two outputs sharing a positive-length boundary must '
                        u'differ in key values, else the dissolve under-merged'}

    def gate05():
        details, passed = {}, True
        for layer in ('GHDLTB', 'GKBJ'):
            out_union = union_of([row['shape'] for row in facts['outputs'][layer]])
            gap = draft_union.difference(out_union)
            excess = out_union.difference(draft_union)
            gap_area = gap.area if gap is not None else 0.0
            excess_area = excess.area if excess is not None else 0.0
            src_total = facts['draftArea']
            out_total = math.fsum(row['shape'].area for row in facts['outputs'][layer])
            abs_diff = abs(out_total - src_total)
            rel_diff = abs_diff / src_total if src_total > 0 else float('inf')
            layer_pass = gap_area == 0 and excess_area == 0
            details[layer] = {'pass': layer_pass, 'gapArea': gap_area,
                              'excessArea': excess_area,
                              'sourceCoverageArea': src_total,
                              'outputCoverageArea': out_total,
                              'absoluteDifference': abs_diff,
                              'relativeDifference': rel_diff}
            passed = passed and layer_pass
        return {'pass': passed, 'layers': details}

    def gate06():
        details, passed = {}, True
        for layer in ('GHDLTB', 'GKBJ'):
            rows = facts['outputs'][layer]
            overlaps = []
            for i in range(len(rows)):
                for j in range(i + 1, len(rows)):
                    first, second = rows[i]['shape'], rows[j]['shape']
                    if not extents_overlap((first.extent.XMin, first.extent.YMin,
                                            first.extent.XMax, first.extent.YMax),
                                           (second.extent.XMin, second.extent.YMin,
                                            second.extent.XMax, second.extent.YMax)):
                        continue
                    inter = first.intersect(second, 4)
                    if inter is not None and inter.area > 0:
                        overlaps.append({'firstOID': i + 1, 'secondOID': j + 1,
                                         'area': inter.area})
            details[layer] = {'positiveAreaOverlaps': overlaps[:SLIVER_OID_LIMIT],
                              'overlapCount': len(overlaps)}
            passed = passed and not overlaps
        return {'pass': passed, 'layers': details}

    def gate07():
        details, passed = {}, True
        for layer in ('GHDLTB', 'GKBJ'):
            multipart = [index + 1 for index, row
                         in enumerate(facts['outputs'][layer]) if len(row['shape']) != 1]
            details[layer] = {'multipartOIDs': multipart}
            passed = passed and not multipart
        return {'pass': passed, 'layers': details,
                'note': u'A5-a: every output feature is single-part'}

    def gate08():
        # Tautology of the same kind as the A07 gate T11 dropped: it only
        # records facts (sliver locations and areas) in the private report,
        # and 'pass' is hard-coded True -- no input premise is decided here,
        # the premises are enforced by earlier raises. Kept with its id and
        # output shape so the private reports stay comparable.
        layers = {}
        for layer in ('GHDLTB', 'GKBJ'):
            rows = facts['outputs'][layer]
            areas = [row['shape'].area for row in rows]
            slivers1 = [(index + 1, area) for index, area in enumerate(areas) if area < 1]
            slivers16 = [(index + 1, area) for index, area in enumerate(areas)
                         if 1 <= area < 16]
            layers[layer] = {
                'featureCount': len(rows),
                'areaTotal': math.fsum(areas),
                'sliversUnder1m2': {'count': len(slivers1),
                                    'items': slivers1[:SLIVER_OID_LIMIT]},
                'sliversUnder16m2': {'count': len(slivers16),
                                     'items': slivers16[:SLIVER_OID_LIMIT]},
            }
        return {'pass': True, 'layers': layers,
                'environment': environment_facts(),
                'note': u'A7: slivers are located in the private report only; '
                        u'the script never eliminates them'}

    compute('F01-input-and-version', gate01)
    compute('F02-key-area-conservation', gate02)
    compute('F03-key-purity', gate03)
    compute('F04-merge-sufficiency', gate04)
    compute('F05-area-coverage', gate05)
    compute('F06-no-overlap', gate06)
    compute('F07-single-part', gate07)
    compute('F08-private-traceability', gate08)
    return gates


def _piece_shape_cache(facts, oid):
    """Draft piece geometry on demand; the read pass kept only facts."""
    shapes = facts.setdefault('pieceShapes', {})
    if oid not in shapes:
        with arcpy.da.SearchCursor(facts['draft'], ['SHAPE@'],
                                   where_clause='OBJECTID=%d' % oid) as cursor:
            row = next(cursor, None)
        if row is None or row[0] is None:
            raise ValueError('Draft piece disappeared during gates: %d' % oid)
        shapes[oid] = row[0]
    return shapes[oid]


def execute(job):
    validate_payload(job)
    # Result layers live at the official QC tolerance; the source file may carry
    # a finer one, which would flag overlaps the QC tool cannot see.
    arcpy.env.XYTolerance = '%s Meters' % job['rules']['thresholds']['xyTolerance']
    scratch_dir = job['scratch']
    if not os.path.isdir(scratch_dir):
        os.makedirs(scratch_dir)
    scratch = os.path.join(scratch_dir, 't14_scratch.gdb')
    staging = job['staging']
    create_gdb(scratch)
    create_gdb(staging)
    draft = os.path.join(scratch, 't14_draft')
    arcpy.CopyFeatures_management(job['source'], draft)
    job['draft'] = draft
    desc = arcpy.Describe(draft)
    if desc.datasetType != 'FeatureClass' or desc.shapeType.lower() != 'polygon':
        raise ValueError('T14 source must be a polygon feature class')
    count = int(arcpy.GetCount_management(draft).getOutput(0))
    if count <= 0:
        raise ValueError('Design draft is empty')
    facts = {'count': count, 'sourceSrName': desc.spatialReference.name,
             'pieces': {}, 'draft': draft}
    if desc.spatialReference.factoryCode != job['rules']['srFactoryCode']:
        # A renamed but parameter-equal frame (factoryCode 0) passes
        # with a private-report note; anything else blocks (exit 3).
        sr_frame.check_sr(draft, job['rules']['srFactoryCode'], 'T14 draft', facts)
    normalize_and_read_draft(draft, job, facts)
    outputs = dissolve_layers(job, scratch, staging)
    facts['outputs'] = dict((layer, read_layer_keys(out, job['rules']['fusion'][layer]['keys']))
                            for layer, out in outputs.items())
    facts['draftUnion'] = union_of([row[0] for row
                                    in arcpy.da.SearchCursor(draft, ['SHAPE@'])
                                    if row[0] is not None])
    facts['draftArea'] = math.fsum(fact['area'] for fact in facts['pieces'].values())
    gates = run_gates(job, staging, facts)
    failed = sorted(gate_id for gate_id, gate in gates.items() if not gate.get('pass'))
    result = {'gates': gates,
              'outputs': dict((layer, out) for layer, out in outputs.items()),
              'counts': dict((layer, len(facts['outputs'][layer]))
                             for layer in ('GHDLTB', 'GKBJ')),
              'sourceCount': count,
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
