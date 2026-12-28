#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T06 name-only rules. The approved overrides do not alter the historical table F."""
import csv
import json
from collections import Counter
from pathlib import Path

import draft_field_rules

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / 'workflow_rules/三调名称转换规则.csv'
APPROVED = ROOT / 'workflow_rules/T06_批准默认与补充映射.csv'
RULE03 = ROOT / 'workflow_rules/规划地类代码表.csv'


def rows(path):
    with open(path, encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError('Invalid rule columns')
        result = list(reader)
    if any(None in row or any(value is None for value in row.values()) for row in result):
        raise ValueError('Invalid rule row')
    return result


def _prepare(base=BASE, approved=APPROVED, rule03=RULE03):
    """Load and validate every rule source once; fail closed on drift."""
    base_rows, overrides = rows(base), rows(approved)
    rule03_rows = rows(rule03)
    codes = {r['code']: r['name'] for r in rule03_rows}
    if len(codes) != len(rule03_rows):
        raise ValueError('Duplicate land-use code')
    levels = {r['code']: r['level'] for r in rule03_rows}
    allowed = set(codes.values())
    if not allowed:
        raise ValueError('Land-use code list is empty')
    if len(base_rows) != 56 or Counter(r['rule_type'] for r in base_rows) != Counter(D=40, L=5, P=11):
        raise ValueError('Table F count or type drift')
    if any(r['kind'] not in ('P_DEFAULT', 'SUPPLEMENT', 'PLACEHOLDER_FALLBACK')
           for r in overrides):
        raise ValueError('Invalid approved decision kind')
    names = [r['source_name'] for r in base_rows]
    decided = [r for r in overrides if r['kind'] in ('P_DEFAULT', 'SUPPLEMENT')]
    fallbacks = [r for r in overrides if r['kind'] == 'PLACEHOLDER_FALLBACK']
    fallback_sources = {r['source_name'] for r in fallbacks}
    if len(set(names)) != 56 or len(set(r['source_name'] for r in decided)) != len(decided):
        raise ValueError('Duplicate source name')
    source = {r['source_name']: r for r in base_rows}
    mapping, candidates = {}, {}
    for r in base_rows:
        if r['match_key'] != 'source_name' or r['match_mode'] != 'exact' or r['match_uses_source_code'] != 'false':
            raise ValueError('Table F must match source name exactly')
        pairs = json.loads(r['candidates_json'])
        if not isinstance(pairs, list) or not pairs or any(
                codes.get(pair['code']) != pair['name'] for pair in pairs):
            raise ValueError('Table F candidate differs from official codes')
        candidates[r['source_name']] = {pair['name'] for pair in pairs}
        if r['rule_type'] in ('D', 'L'):
            if codes.get(r['confirmed_target_code']) != r['confirmed_target_name'] or not r['confirmed_target_name']:
                raise ValueError('Table F confirmed target differs from official codes')
            mapping[r['source_name']] = r['confirmed_target_name']
        elif r['confirmed_target_code'] or r['confirmed_target_name']:
            raise ValueError('Historical P candidate must remain pending')
    for r in decided:
        name, code, target = r['source_name'], r['target_code'], r['target_name']
        if codes.get(code) != target or target not in allowed:
            raise ValueError('Approved target differs from official values')
        if r['kind'] == 'P_DEFAULT':
            if name not in source or source[name]['rule_type'] != 'P':
                raise ValueError('Default must refer to historical P')
            if target not in candidates[name] and not (
                    levels.get(code) == '一级' and name in fallback_sources):
                raise ValueError('Default not in historical candidates')
        elif name in source:
            raise ValueError('Supplement already present in table F')
        mapping[name] = target
        candidates[name] = candidates.get(name, set()) | {target}
    if {r['source_name'] for r in decided if r['kind'] == 'P_DEFAULT'} != {
            r['source_name'] for r in base_rows if r['rule_type'] == 'P'}:
        raise ValueError('Incomplete P defaults')
    expected_total = len(base_rows) + sum(r['kind'] == 'SUPPLEMENT' for r in decided)
    if len(mapping) != expected_total or any(value not in allowed for value in mapping.values()):
        raise ValueError('Incomplete or invalid mapping')
    p_defaults = {r['source_name']: r for r in decided if r['kind'] == 'P_DEFAULT'}
    first_sources = {name for name, row in p_defaults.items()
                     if levels.get(row['target_code']) == '一级'}
    if len(fallback_sources) != len(fallbacks) or fallback_sources != first_sources:
        raise ValueError('First-level P defaults require one fallback each')
    for r in fallbacks:
        name, code, target = r['source_name'], r['target_code'], r['target_name']
        if codes.get(code) != target or target not in allowed:
            raise ValueError('Fallback target differs from official values')
        if levels.get(code) != '二级' or target not in candidates[name]:
            raise ValueError('Fallback target is not a second-level candidate of its source')
    required_codes = ('07', '08', '09', '10', '11', '12', '13', '14', '15')
    if any(not codes.get(code) or levels.get(code) != '一级' for code in required_codes):
        raise ValueError('Required first-level construction class missing or invalid')
    warn = {codes[code] for code in required_codes}
    return {
        'mapping': mapping, 'allowed': allowed, 'candidates': candidates,
        'fallbacks': [(r['source_name'], r['target_name']) for r in fallbacks],
        'fallbackSources': fallback_sources, 'warn': warn,
    }


def load(base=BASE, approved=APPROVED, rule03=RULE03):
    """Return mapping, legal names and known candidate names; fail on rule drift.

    The mapping never includes the placeholder fallback rows: without
    an explicit fallback request, a first-level placeholder name stays in the
    draft and stops the pipeline for human treatment.
    """
    data = _prepare(base, approved, rule03)
    return data['mapping'], data['allowed'], data['candidates']


def load_with_fallback(base=BASE, approved=APPROVED, rule03=RULE03):
    """load() plus the PLACEHOLDER_FALLBACK rows applied; for convert only."""
    data = _prepare(base, approved, rule03)
    mapping = dict(data['mapping'])
    for name, target in data['fallbacks']:
        mapping[name] = target
    return mapping, data['allowed'], data['candidates']


def load_placeholders(base=BASE, approved=APPROVED, rule03=RULE03):
    """First-level placeholder policy, derived from the rule data.

    Returns a dict of frozensets: `warn` (first-level construction names that
    stop T06 until a person resolves them) and `fallbackSources` (source names
    a fallback row covers).
    """
    data = _prepare(base, approved, rule03)
    return {'warn': frozenset(data['warn']),
            'fallbackSources': frozenset(data['fallbackSources'])}


def convert(value, mapping):
    return mapping.get(value.strip(), '待定') if isinstance(value, str) else '待定'


def check_value(value, source, allowed, candidates):
    """Return (legal, needs business review); never infer from DLBM."""
    if not draft_field_rules.is_legal_jqdlmc(value, allowed):
        return False, False
    key = source.strip() if isinstance(source, str) else ''
    return True, value not in candidates.get(key, set())
