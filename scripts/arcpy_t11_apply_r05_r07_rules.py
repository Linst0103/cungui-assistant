# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 T11 worker.

Applies exactly the three user-approved business writes
to a working copy inside an isolated staging File GDB:

  1. R05 (code-fixed): pieces with the development-boundary marker = yes get
     GHDLMC='留白用地' and SSBJLX='Z' together;
  2. R07-1040 hits (from the loaded CSV): SSBJLX='Z' supplement;
  3. GKBJLXMC by first-hit R07 priority, evaluated after write 1.

R07 evaluation itself lives in exactly one place, ``scripts/r07_classify.py``;
this worker keeps no evaluation copy, only the rule-set validation
of the job it was handed.

Nothing else is written. The precheck is P-class only (operational premises:
T02 field physics, legal markers, legal names, SSBJLX domain, three-line
mutual exclusion); no geometry-quality or self-overlap input gates. Geometry
and untouched fields reappear only as output-versus-input self-checks
(A03/A06). Every A-gate must pass inside the staging GDB before the
worker returns PASS; the CLI publishes only then.
"""
import codecs
import draft_field_rules
import hashlib
import json
import os
import r07_classify
import sys

import arcpy

ACTIONS = ('CLASSIFY_GKBJLXMC', 'WRITE_SSBJLX_Z_AND_CLASSIFY',
           'CLASSIFY_GKBJLXMC_FALLBACK')
Z_ACTION = 'WRITE_SSBJLX_Z_AND_CLASSIFY'
FALLBACK_ACTION = 'CLASSIFY_GKBJLXMC_FALLBACK'


class PrecheckGateError(ValueError):
    def __init__(self, gate_id, message):
        ValueError.__init__(self, message)
        self.gate_id = gate_id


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


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as stream:
        return json.load(stream)


def write_json(path, value):
    with codecs.open(path, 'w', 'utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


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


def environment_facts():
    info = arcpy.GetInstallInfo()
    return {'arcgisVersion': info.get('Version'), 'arcgisBuild': info.get('BuildNumber'),
            'python': sys.version}


def business(fields):
    """System columns are not business data.

    GlobalID is excluded because CopyFeatures drops the whole column:
    comparing it would report a schema change on every run. Shape
    maintenance fields are system-generated, excluded the same way,
    required or not.
    """
    result = {}
    for field in fields:
        if field.type in ('OID', 'Geometry', 'GlobalID') \
                or draft_field_rules.is_shape_maintenance_field(field.name):
            continue
        result[field.name.lower()] = field
    return result


def full_field_signature(field):
    return (field.type, field.length, field.aliasName, field.isNullable,
            field.required, field.defaultValue, field.domain)


def full_signature_map(fc):
    return dict((name, full_field_signature(field))
                for name, field in business(arcpy.ListFields(fc)).items())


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


def check_no_temp_or_forbidden_fields(actual):
    """A source JQDLBM field is legal and stays untouched; only the
    exact temporary FID names the T07 workers themselves create are leftovers."""
    leftovers = sorted(name for name in actual
                       if draft_field_rules.is_t07_temp_fid(name))
    if leftovers:
        raise ValueError('T07 temporary fields survived: %s' % u', '.join(leftovers))


def validate_rules(job, marker_fields):
    """Re-validate the embedded rule set: the worker must not trust the job."""
    r07 = job.get('r07') or {}
    rules = r07.get('rules')
    if job['r05']['zValue'] != r07_classify.Z_VALUE:
        # R05 writes the job's Z value while R07 writes the classification
        # constant; they are the same literal, so a mismatch is a premise fault.
        raise ValueError('R05 Z value differs from the R07 classification value')
    if not isinstance(rules, list) or not rules:
        raise ValueError('R07 rules missing from the job')
    if not r07.get('ruleVersion') or not r07.get('sha256'):
        raise ValueError('R07 rule version binding missing from the job')
    domain = set(job['gkbjlxmc']['domain'])
    evaluable = set(marker_fields) | set(('GHDLMC', 'SSBJLX'))
    seen_ids, seen_priorities, name_owners = set(), set(), {}
    fallbacks = 0
    for rule in rules:
        rule_id = rule.get('ruleId')
        if not rule_id or rule_id in seen_ids:
            raise ValueError('R07 rule id missing or duplicated: %r' % rule_id)
        seen_ids.add(rule_id)
        priority = rule.get('priority')
        if not isinstance(priority, int) or priority <= 0 \
                or priority in seen_priorities:
            raise ValueError('R07 %s priority missing or conflicting' % rule_id)
        seen_priorities.add(priority)
        op, field = rule.get('conditionOp'), rule.get('conditionField')
        action, target = rule.get('writeAction'), rule.get('targetName')
        if op not in ('EQ', 'IN', 'ELSE') or action not in ACTIONS:
            raise ValueError('R07 %s uses an unknown operator or action' % rule_id)
        if (op == 'ELSE') != (action == FALLBACK_ACTION):
            raise ValueError('R07 %s mixes ELSE with a non-fallback action' % rule_id)
        if op == 'ELSE':
            fallbacks += 1
            continue
        if field not in evaluable:
            raise ValueError('R07 %s conditions on an unevaluable field' % rule_id)
        values = rule.get('conditionValues')
        if op in ('EQ', 'IN'):
            if not isinstance(values, list) or not values:
                raise ValueError('R07 %s has an empty condition' % rule_id)
            if op == 'EQ':
                values = [values[0]]
                rule['conditionValues'] = values
            if field == 'GHDLMC':
                for name in values:
                    if name in name_owners and name_owners[name] != rule_id:
                        raise ValueError('GHDLMC name %r appears in two rules' % name)
                    name_owners[name] = rule_id
        if target not in domain:
            raise ValueError('R07 %s target is outside the GKBJLXMC domain' % rule_id)
    if fallbacks != 1:
        raise ValueError('R07 must carry exactly one ELSE fallback rule')
    fallback = [rule for rule in rules if rule['conditionOp'] == 'ELSE'][0]
    if fallback['priority'] != max(rule['priority'] for rule in rules):
        raise ValueError('R07 ELSE fallback must have the lowest priority')
    return sorted(rules, key=lambda rule: rule['priority'])


def classify_piece(rules, marker_values, ghdl, ssbj):
    """R07 求值只有一个实现：scripts/r07_classify.py。

    The worker keeps no evaluation copy of its own (rule_matches/first_hit were
    removed); it only passes the two 是/否 marker flags, which are distinct from
    the geometry union names. The matched rule comes back for the report stats,
    so the priority chain is never re-walked here.
    """
    return r07_classify.classify_detailed(
        ghdl, marker_values[r07_classify.MARKER_YONGNONG],
        marker_values[r07_classify.MARKER_HONGXIAN], ssbj, rules=rules)


def describe_polygon(path, role):
    if not arcpy.Exists(path):
        raise ValueError('Input missing or unreadable: %s' % role)
    desc = arcpy.Describe(path)
    if desc.datasetType != 'FeatureClass' or desc.shapeType.lower() != 'polygon':
        raise ValueError('Expected a Polygon feature class: %s' % role)
    return desc


def precheck_source(job):
    """P-class premises and per-piece facts, one read-only pass, no writes.

    No geometry-quality, spatial-reference or self-overlap input gates here:
    geometry facts are collected per read position only so A06 can prove the
    output against the input. CopyFeatures renumbers OIDs but keeps row order
    (F-1), so facts and expected outputs are keyed by read sequence and
    the input OID is kept alongside for report locating.
    """
    source = job['source']
    desc = describe_polygon(source, 'designed draft')
    count = int(arcpy.GetCount_management(source).getOutput(0))
    if count <= 0:
        raise ValueError('Draft is empty')
    actual = dict((f.name.lower(), f) for f in arcpy.ListFields(source))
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
    check_no_subtype_defaults_or_domains(source, names)
    check_no_temp_or_forbidden_fields(actual)
    business_fields = business(arcpy.ListFields(source))
    written = set((job['ghdlmc']['field'], job['ssbjlxField'], job['gkbjlxmc']['field']))
    watch = [field.name for name, field in business_fields.items()
             if name not in dict((w.lower(), 1) for w in written)]
    marker_fields = [marker['field'] for marker in
                     sorted(job['markers'], key=lambda marker: marker['sequence'])]
    if job['r05']['markerField'] not in marker_fields:
        raise ValueError('R05 marker field is not one of the T04 boundary markers')
    legal = set(job['markerLegal'])
    marker_yes = job.get('markerYes')
    if not isinstance(marker_yes, basestring) or marker_yes not in legal:
        raise ValueError('markerYes is missing from the job or not a legal '
                         'marker value')
    jq_allowed = set(job['jqdlmc']['allowed'])
    gh_allowed = set(job['ghdlmc']['allowed'])
    ss_field = job['ssbjlxField']
    gk_field = job['gkbjlxmc']['field']
    z_value = job['r05']['zValue']
    facts = {'source': source, 'count': count, 'watchFields': watch,
             'markerFields': marker_fields, 'schema': full_signature_map(source),
             'bySeq': {}, 'oids': [], 'mutexViolations': 0}
    cursor_fields = ['OID@'] + watch + [job['ghdlmc']['field'], ss_field,
                                        gk_field, 'SHAPE@WKB']
    gh_pos, ss_pos, gk_pos = len(watch) + 1, len(watch) + 2, len(watch) + 3
    with arcpy.da.SearchCursor(source, cursor_fields) as cursor:
        for seq, row in enumerate(cursor):
            oid = row[0]
            values = dict((name, row[1 + offset])
                          for offset, name in enumerate(watch))
            for name in marker_fields:
                if values.get(name) not in legal:
                    raise ValueError('Boundary marker is not a legal flag: %s' % name)
            marks = [values[name] for name in marker_fields]
            yes_count = sum(1 for value in marks if value == job['markerYes'])
            if yes_count > 1:
                # Data touched by hand: two boundary markers both yes cannot
                # happen between the three lines; block everything.
                facts['mutexViolations'] += 1
            jq = values.get('JQDLMC')
            if not draft_field_rules.is_legal_jqdlmc(jq, jq_allowed):
                raise ValueError('JQDLMC is empty, pending, or not a legal current name')
            gh = row[gh_pos]
            # Membership is exact, no whitespace tolerance; only a
            # blank-only cell counts as empty.
            if not isinstance(gh, basestring) or not gh.strip() or gh not in gh_allowed:
                raise PrecheckGateError('A05-r07-classification',
                                        'GHDLMC is empty or not a legal current planning name')
            ss = row[ss_pos]
            if ss is not None and (not isinstance(ss, basestring)
                                   or ss not in (u'', z_value)):
                # NULL, '' and 'Z' pass with the original value preserved; the
                # empty string is never rewritten to NULL. Anything else
                # (whitespace, lowercase z, ...) blocks the whole run.
                raise ValueError('SSBJLX input is outside the legal domain '
                                 '(NULL, empty string, Z); blocking whole run')
            gk = row[gk_pos]
            if gk is not None and gk != u'':
                # NULL and '' are both unfilled and get the classified
                # value; any other pre-filled value is never overwritten.
                raise ValueError('GKBJLXMC must be a database-NULL or empty-'
                                 'string input; T11 refuses to overwrite '
                                 'existing values')
            wkb = row[-1]
            facts['oids'].append(oid)
            facts['bySeq'][seq] = {
                'watch': tuple(values.get(name) for name in watch),
                'ghdlmc': gh, 'ssbjlx': ss,
                'wkb': hashlib.md5(wkb).hexdigest() if wkb is not None else None}
    if facts['mutexViolations']:
        raise PrecheckGateError('A04-three-line-mutex',
                                'Three-line mutual exclusion violated: %d piece(s) carry '
                                'two or three yes markers; data appears manually changed'
                                % facts['mutexViolations'])
    return facts


def expected_outputs(facts, job, rules):
    """Recompute every piece's expected post-write state from input facts.

    Independent of the write passes: A03/A05 compare the staging content
    against this recomputation, keyed by read sequence (CopyFeatures
    renumbers OIDs but keeps row order, F-1).
    """
    marker_fields = facts['markerFields']
    blank = job['r05']['blankName']
    z = job['r05']['zValue']
    ss_field = job['ssbjlxField']
    expected = {}
    for seq, fact in facts['bySeq'].items():
        marker_values = dict((name, fact['watch'][facts['watchFields'].index(name)])
                             for name in marker_fields)
        if marker_values[job['r05']['markerField']] == job['markerYes']:
            ghdl, ssbj = blank, z
        else:
            ghdl, ssbj = fact['ghdlmc'], fact['ssbjlx']
        _code, name, ssbjlx_out, rule = classify_piece(rules, marker_values,
                                                       ghdl, ssbj)
        expected[seq] = {'ghdlmc': ghdl, 'ssbjlx': ssbjlx_out,
                         'gkbjlxmc': name, 'ruleId': rule['ruleId']}
    return expected


def apply_r05(work, job):
    """Business write 1 (R05, code-fixed): boundary pieces get blank + Z."""
    r05 = job['r05']
    written = 0
    with arcpy.da.UpdateCursor(work, [r05['markerField'],
                                      job['ghdlmc']['field'],
                                      job['ssbjlxField']]) as cursor:
        for row in cursor:
            if row[0] == job['markerYes']:
                row[1] = r05['blankName']
                row[2] = r05['zValue']
                cursor.updateRow(row)
                written += 1
    return {'r05BlankPieces': written}


def apply_r07(work, job, rules):
    """Business writes 2-3 (R07): GKBJLXMC by priority; 1040 hits add Z."""
    marker_fields = [marker['field'] for marker in
                     sorted(job['markers'], key=lambda marker: marker['sequence'])]
    fields = (['OID@'] + marker_fields + [job['ghdlmc']['field'],
                                          job['ssbjlxField'],
                                          job['gkbjlxmc']['field']])
    gk_index = len(fields) - 1
    ss_index = gk_index - 1
    gh_index = ss_index - 1
    stats = {'classified': 0, 'zSupplementPieces': 0,
             'byRule': {}, 'fallbackByGHDLMC': {}}
    with arcpy.da.UpdateCursor(work, fields) as cursor:
        for row in cursor:
            marker_values = dict((name, row[1 + offset])
                                 for offset, name in enumerate(marker_fields))
            _code, name, ssbjlx_out, rule = classify_piece(
                rules, marker_values, row[gh_index], row[ss_index])
            row[gk_index] = name
            if rule['writeAction'] == Z_ACTION:
                row[ss_index] = ssbjlx_out
                stats['zSupplementPieces'] += 1
            cursor.updateRow(row)
            stats['classified'] += 1
            stats['byRule'][rule['ruleId']] = stats['byRule'].get(rule['ruleId'], 0) + 1
            if rule['writeAction'] == FALLBACK_ACTION:
                stats['fallbackByGHDLMC'][row[gh_index]] = \
                    stats['fallbackByGHDLMC'].get(row[gh_index], 0) + 1
    return stats


def run_final_gates(job, staging, facts, expected, write_stats, rules):
    """A01-A06 plus A08 in the staging GDB; publish only when every gate
    passes. A07 was a tautology and is gone; gate numbers keep their names."""
    final = os.path.join(staging, job['featureClass'])
    domain = set(job['gkbjlxmc']['domain'])
    r07 = job.get('r07') or {}
    declaration = job.get('sourceDeclaration') or {}
    marker_fields = facts['markerFields']
    boundary_field = job['r05']['markerField']
    ss_field = job['ssbjlxField']
    gk_field = job['gkbjlxmc']['field']
    watch = facts['watchFields']

    def compute(gate_id, producer):
        """A gate whose measurement crashes is recorded as not executed with
        the actual exception; it is never faked as a pass, never dropped."""
        try:
            gates[gate_id] = producer()
        except Exception as exc:
            gates[gate_id] = {'pass': False, 'executed': False,
                              'error': to_unicode(exc)}

    def read_final():
        got = {}
        cursor_fields = watch + [job['ghdlmc']['field'], ss_field,
                                 gk_field, 'SHAPE@WKB']
        with arcpy.da.SearchCursor(final, cursor_fields) as cursor:
            for seq, row in enumerate(cursor):
                values = dict((name, row[0 + offset])
                              for offset, name in enumerate(watch))
                wkb = row[-1]
                got[seq] = {'watch': tuple(values.get(name) for name in watch),
                            'ghdlmc': row[len(watch)],
                            'ssbjlx': row[len(watch) + 1],
                            'gkbjlxmc': row[len(watch) + 2],
                            'wkb': hashlib.md5(wkb).hexdigest() if wkb is not None else None}
        return got

    try:
        output_rows = read_final()
        read_error = None
    except Exception as exc:
        output_rows, read_error = None, to_unicode(exc)

    def require_rows():
        if output_rows is None:
            raise ValueError('Output read failed: %s' % read_error)

    def gate01():
        require_rows()
        provided, declared_ok = declaration_state(declaration)
        contracts = job.get('contracts') or {}
        contracts_ok = (contracts.get('overlay') == 'T04-boundary-overlay-marking'
                        and contracts.get('fields') == 'T02-working-draft-fields')
        return {'pass': facts['count'] > 0 and declared_ok and contracts_ok,
                'sourceCount': facts['count'], 'contracts': contracts,
                'sourceDeclarationProvided': provided,
                'sourceDeclaration': declaration}

    def gate02():
        known = set(rule['ruleId'] for rule in rules)
        used = set(entry['ruleId'] for entry in expected.values())
        return {'pass': bool(r07.get('ruleVersion')) and bool(r07.get('sha256'))
                and used <= known and len(expected) == facts['count'],
                'ruleVersion': r07.get('ruleVersion'),
                'ruleFile': r07.get('sourceFile'), 'ruleSha256': r07.get('sha256'),
                'rulesUsed': sorted(used),
                'usageCounts': write_stats['byRule']}

    def gate03():
        require_rows()
        wrong = 0
        wrong_input_oids = []
        for seq, want in expected.items():
            got = output_rows.get(seq)
            if got is None:
                wrong += 1
                wrong_input_oids.append(facts['oids'][seq])
                continue
            if want['ghdlmc'] != got['ghdlmc'] or want['ssbjlx'] != got['ssbjlx']:
                wrong += 1
                wrong_input_oids.append(facts['oids'][seq])
        # R05-written pieces are the boundary pieces from the input facts;
        # pieces that already carried 留白用地 on input are not R05 writes.
        boundary_pieces = 0
        boundary_field = job['r05']['markerField']
        for fact in facts['bySeq'].values():
            values = dict((name, fact['watch'][facts['watchFields'].index(name)])
                          for name in marker_fields)
            if values[boundary_field] == job['markerYes']:
                boundary_pieces += 1
        return {'pass': wrong == 0 and boundary_pieces == write_stats['r05BlankPieces'],
                'r05BlankPieces': write_stats['r05BlankPieces'],
                'boundaryPieces': boundary_pieces,
                'mismatchedPieces': wrong,
                'mismatchedInputOids': wrong_input_oids[:10],
                'note': u'boundary pieces carry blank+Z; R07-1040 hits carry Z; '
                        u'every other piece keeps its input GHDLMC/SSBJLX '
                        u'(empty strings preserved, never rewritten to NULL); '
                        u'pieces are located by input OID'}

    def gate04():
        conflicts = 0
        for fact in facts['bySeq'].values():
            values = dict((name, fact['watch'][facts['watchFields'].index(name)])
                          for name in marker_fields)
            if sum(1 for name in marker_fields if values[name] == job['markerYes']) > 1:
                conflicts += 1
        return {'pass': conflicts == 0 and facts['mutexViolations'] == 0,
                'inputConflicts': facts['mutexViolations'],
                'outputConflicts': conflicts,
                'note': u'any two yes markers mean the data was changed by hand; '
                        u'such input is blocked before any write'}

    def gate05():
        require_rows()
        wrong_class = out_of_domain = not_via_z = 0
        wrong_input_oids = []
        rule_field = dict((rule['ruleId'], rule['conditionField']) for rule in rules)
        for seq, want in expected.items():
            got = output_rows.get(seq)
            if got is None:
                wrong_class += 1
                wrong_input_oids.append(facts['oids'][seq])
                continue
            if got['gkbjlxmc'] != want['gkbjlxmc']:
                wrong_class += 1
                wrong_input_oids.append(facts['oids'][seq])
            if got['gkbjlxmc'] not in domain:
                out_of_domain += 1
            values = dict((name, got['watch'][facts['watchFields'].index(name)])
                          for name in marker_fields)
            if values[boundary_field] == job['markerYes'] \
                    and rule_field.get(want['ruleId']) != 'SSBJLX':
                # A boundary piece must be classified through the SSBJLX=Z rule
                # (the post-R05 read order); a land-class rule winning there
                # means the priority chain is misconfigured.
                not_via_z += 1
        return {'pass': wrong_class == 0 and out_of_domain == 0 and not_via_z == 0,
                'classifiedPieces': write_stats['classified'],
                'wrongClassPieces': wrong_class,
                'wrongClassInputOids': wrong_input_oids[:10],
                'outOfDomainPieces': out_of_domain,
                'boundaryNotViaZPieces': not_via_z,
                'fallbackByGHDLMC': write_stats['fallbackByGHDLMC'],
                'note': u'0900 fallback pieces are grouped by GHDLMC above for '
                        u'the private report; grouping them is informational, '
                        u'not a pass/fail item; pieces are located by input OID'}

    def gate06():
        require_rows()
        schema_out = full_signature_map(final)
        # CopyFeatures renumbers OIDs but keeps row order (F-1), so pieces are
        # paired by read sequence; equal counts are asserted alongside.
        changed_watch = geometry_changed = 0
        for seq, fact in facts['bySeq'].items():
            got = output_rows.get(seq)
            if got is None:
                changed_watch += 1
                geometry_changed += 1
                continue
            if got['watch'] != fact['watch']:
                changed_watch += 1
            if got['wkb'] != fact['wkb']:
                geometry_changed += 1
        return {'pass': schema_out == facts['schema']
                and len(output_rows) == facts['count']
                and len(facts['bySeq']) == facts['count']
                and changed_watch == 0 and geometry_changed == 0,
                'schemaPreserved': schema_out == facts['schema'],
                'inputPieces': len(facts['bySeq']),
                'outputPieces': len(output_rows),
                'changedWatchPieces': changed_watch,
                'geometryChangedPieces': geometry_changed,
                'note': u'JQDLMC, the three markers, third-survey fields, '
                        u'guitiao free text and per-piece geometry are '
                        u'unchanged; only GHDLMC/SSBJLX/GKBJLXMC may move, and '
                        u'only under A03/A05; input OIDs renumber freely'}

    def gate08():
        provided, declared_ok = declaration_state(declaration)
        return {'pass': declared_ok and bool(r07.get('ruleVersion'))
                and bool(r07.get('sha256')) and bool(job.get('fields'))
                and bool(domain),
                'sourceDeclarationProvided': provided,
                'sourceDeclaration': declaration,
                'ruleBinding': {'ruleVersion': r07.get('ruleVersion'),
                                'schemaVersion': r07.get('schemaVersion'),
                                'confirmedDate': r07.get('confirmedDate'),
                                'sha256': r07.get('sha256')},
                'environment': environment_facts()}

    gates = {}
    compute('A01-input-and-version', gate01)
    compute('A02-rule-binding', gate02)
    compute('A03-r05-blank-and-z', gate03)
    compute('A04-three-line-mutex', gate04)
    compute('A05-r07-classification', gate05)
    compute('A06-no-unauthorized-change', gate06)
    compute('A08-private-traceability', gate08)
    return gates


def execute(job):
    staging = job['staging']
    if arcpy.Exists(staging) or os.path.exists(staging):
        raise ValueError('Staging already exists')
    arcpy.CreateFileGDB_management(os.path.dirname(staging), os.path.basename(staging))
    marker_fields = [marker['field'] for marker in
                     sorted(job['markers'], key=lambda marker: marker['sequence'])]
    # The affirmative marker value arrives from the CLI (defined once
    # from the T04 contract legalValues); the worker only asserts it is legal
    # and never derives it from list order.
    legal = job.get('markerLegal') or []
    if not isinstance(job.get('markerYes'), basestring) \
            or job['markerYes'] not in legal:
        raise ValueError('markerYes is missing from the job or not a legal '
                         'marker value')
    job['ssbjlxField'] = 'SSBJLX'
    rules = validate_rules(job, marker_fields)
    facts = precheck_source(job)
    expected = expected_outputs(facts, job, rules)
    work = os.path.join(staging, 't11_work')
    arcpy.CopyFeatures_management(job['source'], work)
    count = int(arcpy.GetCount_management(work).getOutput(0))
    if count != facts['count']:
        raise ValueError('Working copy feature count changed')
    r05_stats = apply_r05(work, job)
    r07_stats = apply_r07(work, job, rules)
    final = os.path.join(staging, job['featureClass'])
    arcpy.Rename_management(work, final)
    if not arcpy.Exists(final):
        raise ValueError('Final feature class missing after rename')
    write_stats = dict(r05_stats)
    write_stats.update(r07_stats)
    gates = run_final_gates(job, staging, facts, expected, write_stats, rules)
    result = {'finalFeatureClass': final,
              'finalCount': int(arcpy.GetCount_management(final).getOutput(0)),
              'copyTool': 'CopyFeatures_management',
              'gates': gates,
              'classification': write_stats,
              'fallbackPieceCount': sum(write_stats['fallbackByGHDLMC'].values()),
              'inputs': {'source': {'count': facts['count'],
                                    'markerFields': marker_fields}},
              'environment': environment_facts()}
    failed = sorted(gate_id for gate_id, gate in gates.items() if not gate.get('pass'))
    if failed:
        # A gate failure keeps every computed fact for private diagnosis;
        # the staging stays and nothing is published.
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
        # An input precheck can identify a gate without computing gate facts.
        result = {'workerStatus': 'FAIL', 'error': to_unicode(exc)}
        if isinstance(exc, PrecheckGateError):
            result['failedGates'] = [exc.gate_id]
    write_json(job['result'], result)
    return 0 if result.get('workerStatus') == 'PASS' else 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
