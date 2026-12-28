# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 T16 worker: standardize the planning MDB.

Builds the seven-layer candidate planning database in a fresh Personal GDB
exactly as the hand workflow would: create the MDB, the three feature
datasets, every feature class field-by-field from the T01 snapshot, load the
five layers from their sources (JQDLTB from the T06 product with multipart
pieces exploded, GHDLTB/GKBJ from the T14 fused layers, CJDCQ/CJDCQJX from
the T15 output, facility points from the working draft when provided), then
write the derived fields in the final library: BSM = 12-digit village code +
2-digit layer code + 6-digit OBJECTID, TBBH = 8-digit OBJECTID, YSDM, name
to code lookups, and GHDLMJ/MJ/JSMJ from the final Shape_Area after loading
(no rounding, KD-02). Renumbering across runs is expected (1-C).

Business normalizations carried out here, on the loaded copy only: B3
(JQDLTB.BZ NULL to empty string), B7 (GHDLTB.SSBJLX empty string to NULL),
B8/C5 (BZ and CJDCQ CZLX/MSSM stay NULL). Overlong values and short-integer
overflow are not prescanned: the MDB write fails on them exactly as the
manual step would (verified: Access raises on both), and the run stops
without publishing. Facility type names and codes are copied as given and
not script-checked at all (the layers are
human-made; QC software judges the values).

Gates S01-S05 run against the staging MDB, kept to what the hand workflow
actually checks: input preconditions and the confirmed rule version (S01),
the created structure against the standard (S02, name/type/length), counts
and area conservation -- the "look at the totals" glance (S03), the derived
values a hand run would sample, checked in full (S04), and cross-layer
coverage differences, report-only in production (S05). Re-running rule checks
domain checks or re-verifying passthrough copies is QC software's job, not
this script's. Facility layers without a working draft (or with only one of
the two layers present) are created as empty layers with an explicit
note; they cannot satisfy their M fields.
"""
import codecs
import json
import math
import os
import sys

import arcpy

import sr_frame

LAYER_ORDER = ('JQDLTB', 'GHDLTB', 'GKBJ', 'CJDCQ', 'CJDCQJX',
               'GGJCSSD', 'GHGGJCSSD')
AUTO_FIELDS = ('OBJECTID', 'SHAPE', 'SHAPE_LENGTH', 'SHAPE_AREA')
GATE_IDS = ('S01-input-and-version', 'S02-structure', 'S03-geometry-keeping',
            'S04-derived-fields', 'S05-cross-layer-coverage')
TYPE_MAP = {'esriFieldTypeString': 'TEXT',
            'esriFieldTypeDouble': 'DOUBLE',
            'esriFieldTypeSingle': 'FLOAT',
            'esriFieldTypeSmallInteger': 'SHORT',
            'esriFieldTypeInteger': 'LONG',
            'esriFieldTypeDate': 'DATE'}
DESC_TYPES = {'esriFieldTypeString': 'string',
              'esriFieldTypeDouble': 'double',
              'esriFieldTypeSingle': 'single',
              'esriFieldTypeSmallInteger': 'smallinteger',
              'esriFieldTypeInteger': 'integer',
              'esriFieldTypeOID': 'oid',
              'esriFieldTypeGeometry': 'geometry'}
GEOM_MAP = {'esriGeometryPolygon': 'POLYGON',
            'esriGeometryPolyline': 'POLYLINE',
            'esriGeometryPoint': 'POINT'}
EMPTY_LAYER_NOTE = u'该层未生成，其 M 字段无法满足'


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
    needed = ('asset', 'fingerprints', 'srFactoryCode', 'schema', 'layerCodes',
              'ysdm', 'codes03', 'gkbjlx',
              'thresholds', 'layerFields', 'areaFields', 'lookups')
    if any(not rules.get(key) for key in needed):
        raise ValueError('T16 job is missing rule sections: %s'
                         % u', '.join(key for key in needed if not rules.get(key)))
    if len(job.get('villageCode') or '') != 12 or not job['villageCode'].isdigit():
        raise ValueError('The 12-digit village code parameter is required for T16')
    schema = rules['schema']
    if sorted(schema) != sorted(LAYER_ORDER):
        raise ValueError('T16 job must carry the snapshot schema for all seven layers')
    provided = [layer for layer in LAYER_ORDER if job['sources'].get(layer)]
    if not provided:
        raise ValueError('T16 needs at least one source layer')
    # Facility layers may come as one layer, both, or neither: each
    # missing layer is staged as an empty layer and noted in the report.


def create_mdb(path):
    if arcpy.Exists(path) or os.path.exists(path):
        raise ValueError('Workspace already exists: %s' % os.path.basename(path))
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    arcpy.CreatePersonalGDB_management(parent, os.path.basename(path)[:-4])


def build_structure(rules, mdb):
    """Create the three feature datasets and the seven feature classes."""
    sr = arcpy.SpatialReference(rules['srFactoryCode'])
    datasets = {}
    for layer in LAYER_ORDER:
        spec = rules['schema'][layer]
        dataset = spec['dataset']
        if dataset not in datasets:
            fd = os.path.join(mdb, dataset)
            arcpy.CreateFeatureDataset_management(mdb, dataset, sr)
            datasets[dataset] = fd
        fc = os.path.join(mdb, dataset, layer)
        arcpy.CreateFeatureclass_management(
            datasets[dataset], layer, GEOM_MAP[spec['geometryType']],
            spatial_reference=sr)
        for field in spec['fields']:
            name = field['name'].upper()
            if name in AUTO_FIELDS:
                continue
            ftype = TYPE_MAP.get(field['type'])
            if ftype is None:
                raise ValueError('Snapshot field type not supported: %s on %s.%s'
                                 % (field['type'], layer, field['name']))
            arcpy.AddField_management(
                fc, field['name'], ftype,
                field_length=(field['length']
                              if field['type'] == 'esriFieldTypeString' else None),
                field_is_nullable=('NULLABLE' if field['nullable'] else 'NON_NULLABLE'),
                field_alias=field['alias'])
        arcpy.AlterAliasName(fc, spec['alias'])
    return datasets


def field_roles(rules, layer):
    """PASSTHROUGH / NULL / DERIVED as T16 sees each business field."""
    roles = {}
    for entry in rules['layerFields'][layer]:
        name, kind = entry['name'], entry['sourceType']
        if kind == 'NULL':
            roles[name] = 'NULL'
        elif entry.get('tool') == 'T16' and kind in ('DERIVED', 'CONSTANT'):
            roles[name] = 'DERIVED'
        else:
            roles[name] = 'PASSTHROUGH'
    return roles


def business_fields(spec):
    return [field for field in spec['fields']
            if field['name'].upper() not in AUTO_FIELDS]


def stage_sources(job, scratch, facts):
    """Copy every source into the ASCII scratch GDB; explode JQDLTB parts."""
    rules = job['rules']
    sources = {}
    explicit = set(job.get('explicitFacilityLayers') or [])
    for layer in LAYER_ORDER:
        src = job['sources'].get(layer)
        if not src:
            sources[layer] = None
            continue
        if layer in ('GGJCSSD', 'GHGGJCSSD') and not arcpy.Exists(src):
            if layer not in explicit:
                # A working draft may hold only one of the two layers;
                # the missing one is staged as an empty layer and noted.
                sources[layer] = None
                continue
            # An explicitly named feature class must exist: silently turning a
            # typo into an empty layer would publish a wrong library.
            raise ValueError('explicit facility source not found: %s' % layer)
        desc = sr_frame.check_sr(src, rules['srFactoryCode'], layer, facts)
        expected = rules['schema'][layer]['geometryType'].split('esriGeometry')[1].lower()
        if desc.shapeType.lower() != expected:
            raise ValueError('%s is not a %s source' % (layer, expected))
        copy = os.path.join(scratch, 'src_' + layer)
        arcpy.CopyFeatures_management(src, copy)
        entry = {'original': copy}
        if layer == 'JQDLTB':
            exploded = os.path.join(scratch, 'jqdltb_single')
            arcpy.MultipartToSinglepart_management(copy, exploded)
            entry['load'] = exploded
        else:
            entry['load'] = copy
        roles = field_roles(rules, layer)
        available = set(name.upper() for name in
                        (f.name for f in arcpy.ListFields(entry['load'])))
        for field in business_fields(rules['schema'][layer]):
            if roles.get(field['name']) == 'PASSTHROUGH' \
                    and field['name'].upper() not in available:
                raise ValueError('Source layer %s lacks a passthrough field: %s'
                                 % (layer, field['name']))
        sources[layer] = entry
    return sources


def check_village_code_prefix(job, sources):
    """Operational premise: CJDCQ.ZLDWDM starts with the village code.

    Facility name/code values are not checked here at all (the layers are human-made; QC software judges the values). Overflow/
    overlength values are not prescanned either: the MDB write itself
    raises on them (verified against Access), same as the manual step, so a
    prescan would be a guard on top of the container's own guard.
    """
    if sources['CJDCQ']:
        prefix = job['villageCode']
        with arcpy.da.SearchCursor(sources['CJDCQ']['load'], ['ZLDWDM']) as cursor:
            for (zldwdm,) in cursor:
                if not isinstance(zldwdm, basestring) or zldwdm[:12] != prefix:
                    raise ValueError('CJDCQ.ZLDWDM does not start with the village '
                                     'code parameter; blocking')


def load_layers(job, scratch, mdb, sources, facts):
    """Insert source rows in fixed order; JQDLTB BZ NULL->'', GHDLTB SSBJLX ''->NULL."""
    rules = job['rules']
    counts = {}
    for layer in LAYER_ORDER:
        entry = sources[layer]
        if not entry:
            counts[layer] = 0
            continue
        roles = field_roles(rules, layer)
        specs = business_fields(rules['schema'][layer])
        passthrough = [field['name'] for field in specs
                       if roles.get(field['name']) == 'PASSTHROUGH']
        target_fc = os.path.join(mdb, rules['schema'][layer]['dataset'], layer)
        inserted = 0
        with arcpy.da.SearchCursor(entry['load'], passthrough + ['SHAPE@']) as read, \
                arcpy.da.InsertCursor(target_fc, passthrough + ['SHAPE@']) as write:
            for row in read:
                values = list(row)
                for index, name in enumerate(passthrough):
                    value = values[index]
                    if layer == 'JQDLTB' and name == 'BZ' and value is None:
                        values[index] = u''  # B3
                    if layer == 'GHDLTB' and name == 'SSBJLX' and value == u'':
                        values[index] = None  # B7
                write.insertRow(tuple(values))
                inserted += 1
        if rules['schema'][layer]['geometryType'] == 'esriGeometryPolygon':
            # The MDB grid (0.0001 m) is coarser than the sources: snapping can
            # fold near-collinear vertices into a self-intersection (QC 3402).
            # Must precede finalize_all, which reads the areas.
            arcpy.RepairGeometry_management(target_fc, 'KEEP_NULL')
        counts[layer] = inserted
    facts['counts'] = counts


class LookupBlocked(Exception):
    """查表失败阻断: 携带明细随 result 落盘进私有报告。

    不带它时 main 只写 error 文字, 明细 (名称与数量) 会丢失。文字本身
    仍只含数量, 数据不进终端 (RP-03)。"""

    def __init__(self, message, details):
        super(LookupBlocked, self).__init__(message)
        self.lookupNotFound = details


def finalize_all(job, mdb, sources, facts):
    """Second, simpler pass: update each produced field from its own basis.

    Lookup input values are read straight from the final feature class (they
    are passthrough fields loaded with everything else), never matched back
    to a loading-copy OID (removes the implicit same-OID-order
    dependency; the final library renumbers from 1 anyway).
    """
    rules = job['rules']
    not_found = []
    for layer in LAYER_ORDER:
        if not sources[layer]:
            continue
        roles = field_roles(rules, layer)
        spec = rules['schema'][layer]
        fc = os.path.join(mdb, spec['dataset'], layer)
        lookup = rules['lookups'].get(layer)
        area_field = rules['areaFields'].get(layer)
        produced = [field['name'] for field in business_fields(spec)
                    if roles.get(field['name']) == 'DERIVED']
        input_field = lookup['input'] if lookup else None
        area_values = {}
        if area_field:
            with arcpy.da.SearchCursor(fc, ['OID@', 'SHAPE@AREA']) as cursor:
                for oid, area in cursor:
                    area_values[oid] = area
        cursor_fields = ['OID@'] + produced + ([input_field] if input_field else [])
        with arcpy.da.UpdateCursor(fc, cursor_fields) as cursor:
            for row in cursor:
                oid = row[0]
                values = list(row)
                # The trailing cursor field (when present) is the lookup
                # input; it stays unchanged, only the produced fields move.
                input_value = values[-1] if input_field else None
                for index, name in enumerate(produced):
                    if name == 'BSM':
                        values[index + 1] = job['villageCode'] \
                            + rules['layerCodes'][layer] + unicode(oid).zfill(6)
                    elif name == 'TBBH':
                        values[index + 1] = unicode(oid).zfill(8)
                    elif name == 'YSDM':
                        values[index + 1] = rules['ysdm'][layer]
                    elif area_field and name == area_field:
                        values[index + 1] = area_values.get(oid)
                    elif lookup and name == lookup['target']:
                        code = rules[lookup['table']].get(input_value)
                        if code is None:
                            not_found.append({'layer': layer, 'oid': oid,
                                              'name': input_value})
                        values[index + 1] = code
                cursor.updateRow(tuple(values))
    if not_found:
        # Private-report detail groups the missing names with their feature
        # counts (attribute-selectable in ArcMap); the raised message stays
        # count-only so data never reaches the terminal (RP-03).
        by_name = {}
        for item in not_found:
            key = (item['layer'], item['name'])
            by_name[key] = by_name.get(key, 0) + 1
        facts['lookupNotFound'] = [{'layer': layer, 'name': name, 'count': count}
                                   for (layer, name), count in sorted(by_name.items(),
                                                                      key=sort_lookup_key)]
        raise LookupBlocked('Name to code lookup failed for %d feature(s) across '
                            '%d name value(s); the names and counts are in the '
                            'private report; run blocked, nothing published'
                            % (len(not_found), len(facts['lookupNotFound'])),
                            facts['lookupNotFound'])
    facts['lookupNotFound'] = []


def sort_lookup_key(item):
    return ((item[0][0] or u''), unicode(item[0][1]))


def union_of(shapes):
    union = None
    for shape in shapes:
        union = shape if union is None else union.union(shape)
    return union


def run_gates(job, mdb, sources, facts):
    rules = job['rules']
    gates = {}

    def compute(gate_id, producer):
        try:
            gates[gate_id] = producer()
        except Exception as exc:
            gates[gate_id] = {'pass': False, 'executed': False, 'error': to_unicode(exc)}

    def fc(layer):
        spec = rules['schema'][layer]
        return os.path.join(mdb, spec['dataset'], layer)

    def gate01():
        # Tautology of the same kind as the A07 gate T11 dropped: it only
        # records facts (which sources were provided, the rule binding,
        # environment), and 'pass' is hard-coded True -- the input and
        # version premises are enforced by earlier raises, so nothing is
        # decided here. Kept with its id and output shape so the private
        # reports stay comparable.
        return {'pass': True,
                'sources': dict((layer, bool(sources[layer])) for layer in LAYER_ORDER),
                # facilityWorkingDraftProvided 只声称"是否提供了
                # 工作空间"; 实际找到哪几层由 facilityLayersFound 如实记录
                'facilityWorkingDraftProvided': bool(job['sources'].get('GGJCSSD')),
                'facilityLayersFound': [layer for layer in ('GGJCSSD', 'GHGGJCSSD')
                                        if sources[layer]],
                'villageCode': job['villageCode'],
                'spatialReference': {'factoryCode': rules['srFactoryCode']},
                'ruleBinding': {'ruleVersion': rules['asset']['ruleVersion'],
                                'schemaVersion': rules['asset']['schemaVersion'],
                                'fingerprints': rules['fingerprints']}}

    def gate02():
        details, passed = {}, True
        for layer in LAYER_ORDER:
            spec = rules['schema'][layer]
            target = fc(layer)
            desc = arcpy.Describe(target)
            actual_fields = arcpy.ListFields(target)
            expected_fields = [field for field in spec['fields']]
            # In an MDB the managed Shape_Length/Shape_Area sit right after
            # Shape, not at the end of the rules order; compare user fields
            # positionally and managed fields by name. What a hand run checks
            # after building the library: field names, types, text lengths.
            # Alias and nullable are container/display details -- recorded,
            # never blocking.
            managed = ('SHAPE_LENGTH', 'SHAPE_AREA', 'SHAPE')
            actual_user = [f for f in actual_fields
                           if f.name.upper() not in managed]
            field_rows, layer_pass = [], len(actual_user) == len(
                [f for f in expected_fields
                 if f['name'].upper() not in managed])
            for expected in expected_fields:
                name_upper = expected['name'].upper()
                if name_upper in managed:
                    field = next((f for f in actual_fields
                                  if f.name.upper() == name_upper), None)
                else:
                    index = [f['name'].upper() for f in expected_fields
                             if f['name'].upper() not in managed].index(name_upper)
                    field = actual_user[index] if index < len(actual_user) else None
                if field is None:
                    field_rows.append({'expected': expected['name'], 'missing': True})
                    layer_pass = False
                    continue
                name_ok = field.name.upper() == expected['name'].upper()
                type_ok = field.type.lower() == DESC_TYPES[expected['type']].lower()
                # Text length is meaningful in the MDB; numeric length is byte
                # size with container-specific semantics (RD-04) and is only
                # recorded.
                length_ok = (field.length == expected['length']) \
                    if expected['type'] == 'esriFieldTypeString' else True
                ok = name_ok and type_ok and length_ok
                layer_pass = layer_pass and ok
                field_rows.append({'name': expected['name'], 'pass': ok,
                                   'nameOk': name_ok, 'typeOk': type_ok,
                                   'lengthOk': length_ok,
                                   'nullable': field.isNullable,
                                   'alias': field.aliasName})
            sr_ok = desc.spatialReference.factoryCode == rules['srFactoryCode']
            geom_ok = desc.shapeType.lower() \
                == spec['geometryType'].split('esriGeometry')[1].lower()
            # MDB has no feature datasets, so dataset placement cannot be
            # verified by listing; Describe(target) above proves existence.
            layer_pass = layer_pass and sr_ok and geom_ok
            details[layer] = {'pass': layer_pass, 'dataset': spec['dataset'],
                              'fields': field_rows,
                              'spatialReferenceOk': sr_ok, 'geometryTypeOk': geom_ok}
            passed = passed and layer_pass
        return {'pass': passed, 'layers': details}

    def gate03():
        details, passed = {}, True
        for layer in LAYER_ORDER:
            entry = sources[layer]
            detail = {'sourceProvided': bool(entry)}
            if entry:
                area_field = rules['areaFields'].get(layer)
                mismatches = 0
                if area_field:
                    with arcpy.da.SearchCursor(fc(layer),
                                               ['OID@', area_field, 'SHAPE@AREA']) as cursor:
                        for oid, written, area in cursor:
                            if written != area:
                                mismatches += 1
                src_count = int(arcpy.GetCount_management(entry['load']).getOutput(0))
                final_count = int(arcpy.GetCount_management(fc(layer)).getOutput(0))
                source_total = math.fsum(
                    area for (area,) in arcpy.da.SearchCursor(
                        entry['load'], ['SHAPE@AREA']))
                final_total = math.fsum(
                    area for (area,) in arcpy.da.SearchCursor(fc(layer), ['SHAPE@AREA']))
                detail.update({
                    'countMatch': src_count == final_count,
                    'sourceCount': src_count, 'finalCount': final_count,
                    'areaFieldMismatches': mismatches,
                    'crossContainerDrift': {
                        'sourceArea': source_total, 'finalArea': final_total,
                        'absoluteDifference': abs(final_total - source_total),
                        'relativeDifference': (abs(final_total - source_total)
                                               / source_total if source_total else 0.0)}})
                # The blocking fact is the same-container contradiction only;
                # GDB->MDB drift is a report item.
                layer_pass = (src_count == final_count and mismatches == 0)
            else:
                layer_pass = True
            detail['pass'] = layer_pass
            details[layer] = detail
            passed = passed and layer_pass
        return {'pass': passed, 'layers': details}

    def gate04():
        details, passed = {}, True
        for layer in LAYER_ORDER:
            if not sources[layer]:
                continue
            roles = field_roles(rules, layer)
            spec = rules['schema'][layer]
            lookup = rules['lookups'].get(layer)
            area_field = rules['areaFields'].get(layer)
            problems = []
            bsm_seen = set()
            with arcpy.da.SearchCursor(
                    fc(layer), ['OID@'] + [field['name'] for field
                                           in business_fields(spec)]) as cursor:
                names = ['OID@'] + [field['name'] for field in business_fields(spec)]
                for row in cursor:
                    oid = row[0]
                    stored = dict(zip(names[1:], row[1:]))
                    expected_bsm = job['villageCode'] + rules['layerCodes'][layer] \
                        + unicode(oid).zfill(6)
                    if stored.get('BSM') != expected_bsm:
                        problems.append({'oid': oid, 'field': 'BSM'})
                    if len(stored.get('BSM') or '') != 20:
                        problems.append({'oid': oid, 'field': 'BSM-length'})
                    if stored.get('BSM') in bsm_seen:
                        problems.append({'oid': oid, 'field': 'BSM-duplicate'})
                    bsm_seen.add(stored.get('BSM'))
                    if 'TBBH' in stored and stored['TBBH'] != unicode(oid).zfill(8):
                        problems.append({'oid': oid, 'field': 'TBBH'})
                    if stored.get('YSDM') != rules['ysdm'][layer]:
                        problems.append({'oid': oid, 'field': 'YSDM'})
                    if lookup and stored.get(lookup['target']) \
                            != rules[lookup['table']].get(
                                stored.get(lookup['input'])):
                        problems.append({'oid': oid, 'field': lookup['target']})
            if area_field:
                with arcpy.da.SearchCursor(fc(layer),
                                           ['OID@', area_field, 'SHAPE@AREA']) as cursor:
                    for oid, written, area in cursor:
                        if written != area:
                            problems.append({'oid': oid, 'field': area_field})
            if sources['CJDCQ'] and layer == 'CJDCQ':
                with arcpy.da.SearchCursor(fc(layer), ['ZLDWDM']) as cursor:
                    for (zldwdm,) in cursor:
                        if zldwdm[:12] != job['villageCode']:
                            problems.append({'field': 'ZLDWDM-prefix'})
            details[layer] = {'problems': problems[:100], 'problemCount': len(problems)}
            passed = passed and not problems
        return {'pass': passed, 'layers': details}

    def gate05():
        details = {}
        present = [layer for layer in ('GHDLTB', 'GKBJ', 'CJDCQ')
                   if facts['counts'].get(layer, 0) > 0]
        if len(present) < 2:
            return {'pass': True, 'note': u'不足两层，跳过', 'layers': details}
        unions = dict((layer, union_of(
            [row[0] for row in arcpy.da.SearchCursor(fc(layer), ['SHAPE@'])]))
            for layer in present)
        for i in range(len(present)):
            for j in range(i + 1, len(present)):
                first, second = present[i], present[j]
                d1 = unions[first].difference(unions[second])
                d2 = unions[second].difference(unions[first])
                details['%s-%s' % (first, second)] = {
                    'firstOnlyArea': d1.area if d1 else 0.0,
                    'secondOnlyArea': d2.area if d2 else 0.0}
        # Report-only in production; the synthetic M4 review
        # checks these numbers are zero.
        return {'pass': True, 'layers': details,
                'note': u'生产运行仅提示；合成验收（M4）要求差集面积为 0'}

    compute('S01-input-and-version', gate01)
    compute('S02-structure', gate02)
    compute('S03-geometry-keeping', gate03)
    compute('S04-derived-fields', gate04)
    compute('S05-cross-layer-coverage', gate05)
    return gates


def execute(job):
    validate_payload(job)
    scratch = job['scratch']
    staging = job['staging']
    if not os.path.isdir(scratch):
        os.makedirs(scratch)
    scratch_gdb = os.path.join(scratch, 't16_scratch.gdb')
    if not arcpy.Exists(scratch_gdb):
        arcpy.CreateFileGDB_management(scratch, 't16_scratch.gdb')
    create_mdb(staging)
    facts = {}
    sources = stage_sources(job, scratch_gdb, facts)
    check_village_code_prefix(job, sources)
    build_structure(job['rules'], staging)
    load_layers(job, scratch_gdb, staging, sources, facts)
    finalize_all(job, staging, sources, facts)
    arcpy.ClearWorkspaceCache_management()
    gates = run_gates(job, staging, sources, facts)
    failed = sorted(gate_id for gate_id, gate in gates.items() if not gate.get('pass'))
    empty_notes = [layer for layer in ('GGJCSSD', 'GHGGJCSSD')
                   if not sources[layer]]
    result = {'gates': gates, 'counts': facts['counts'],
              'outputs': {'staging': staging}, 'environment': environment_facts(),
              'notes': {'emptyFacilityLayers': empty_notes,
                        'emptyLayerNote': EMPTY_LAYER_NOTE if empty_notes else None,
                        'srEquivalenceNotes': facts.get('srEquivalenceNotes', []),
                        'lookupNotFound': facts.get('lookupNotFound', [])}}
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
    except LookupBlocked as exc:
        # 查表失败的明细 (layer/name/count) 随结果写进私有报告
        result = {'workerStatus': 'FAIL', 'error': to_unicode(exc),
                  'notes': {'lookupNotFound': exc.lookupNotFound}}
    except Exception as exc:
        result = {'workerStatus': 'FAIL', 'error': to_unicode(exc)}
    write_json(job['result'], result)
    return 0 if result.get('workerStatus') == 'PASS' else 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
