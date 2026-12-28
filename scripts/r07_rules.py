#!/usr/bin/env python3
"""R07 control-classification rule loader (T10 asset, runtime consumed by T11).

The approved classification conditions live only in
``workflow_rules/R07_管控分类规则.csv``; nothing here hardcodes them. Loading
fails closed on drift: duplicate rule IDs, priority conflicts, a GHDLMC name
appearing in more than one list rule, marker-field condition values outside
the T04 contract legalValues, an SSBJLX condition value that is not the R05 Z
value, unknown actions, or target names outside the GKBJLXMC enum domain
loaded from ``workflow_rules/R08_R09_成果生成规则.json``.
"""
import csv
import hashlib
import json
import re
from pathlib import Path

import t06_rules

ROOT = t06_rules.ROOT
RULES_CSV = ROOT / 'workflow_rules/R07_管控分类规则.csv'
LANDUSE_CSV = ROOT / 'workflow_rules/规划地类代码表.csv'
R08_R09_ASSET = ROOT / 'workflow_rules/R08_R09_成果生成规则.json'

COLUMNS = ['schema_version', 'rule_version', 'rule_id', 'priority',
           'condition_field', 'condition_op', 'condition_value', 'write_action',
           'target_code', 'target_name', 'status', 'confirmed_date', 'basis',
           'notes']
OPS = ('EQ', 'IN', 'ELSE')
ACTIONS = ('CLASSIFY_GKBJLXMC', 'WRITE_SSBJLX_Z_AND_CLASSIFY',
           'CLASSIFY_GKBJLXMC_FALLBACK')
CONFIRMED_STATUS = '已确认'
BLANK_NAME = '留白用地'
BLANK_CODE = '16'


class RuleError(Exception):
    """Any rule-asset drift that must stop T11 before a worker starts."""


def _rows(path):
    path = Path(path)
    if not path.is_file():
        raise RuleError('R07 rules file is missing')
    with open(path, encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != COLUMNS:
            raise RuleError('R07 rule columns drifted from the approved schema')
        result = list(reader)
    if not result:
        raise RuleError('R07 rules file is empty')
    if any(None in row or any(value is None for value in row.values())
           for row in result):
        raise RuleError('R07 rule row has missing cells')
    return result


def load_ghdlmc_domain(path=LANDUSE_CSV):
    path = Path(path)
    if not path.is_file():
        raise RuleError('land-use code table is missing')
    rows = t06_rules.rows(path)
    codes = {r['code']: r['name'] for r in rows}
    if codes.get(BLANK_CODE) != BLANK_NAME:
        raise RuleError('land-use code 16 is no longer %s' % BLANK_NAME)
    names = [r['name'] for r in rows]
    if not names or len(names) != len(set(names)):
        raise RuleError('land-use code table names are empty or duplicated')
    return names


def load_gkbjlxmc_domain(path=R08_R09_ASSET):
    path = Path(path)
    if not path.is_file():
        raise RuleError('R08_R09 asset is missing')
    try:
        asset = json.loads(path.read_text(encoding='utf-8'))
        items = asset['codeTables']['enums']['GKBJLX']
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuleError('GKBJLX enum unavailable: %s' % type(exc).__name__)
    names = [item['name'] for item in items if isinstance(item, dict) and item.get('name')]
    if not names or len(names) != len(set(names)):
        raise RuleError('GKBJLX enum is empty or duplicated')
    return names


def _split_names(rule):
    if rule['condition_op'] == 'EQ':
        return [rule['condition_value']]
    if rule['condition_op'] == 'IN':
        names = rule['condition_value'].split('、')
        if any(not name.strip() for name in names):
            raise RuleError('R07 %s has an empty entry in its GHDLMC list'
                            % rule['rule_id'])
        return [name.strip() for name in names]
    return []


def load(path=RULES_CSV, ghdllmc_domain=None, gkbjlxmc_domain=None,
         marker_legal=None, marker_fields=None, z_value=None):
    """Validate the rule asset and return its machine form, ordered by priority.

    ``marker_legal``/``marker_fields``/``z_value`` come from the caller's T04
    contract and R05 constant; the two approved condition-value checks
    (a marker-field EQ value must be a legal marker value, and an SSBJLX EQ
    value must be exactly the R05 Z value) run when all three are given.
    The three are all-or-nothing: passing only some of them is a caller
    error and raises RuleError.
    """
    given = [name for name, value in (('marker_legal', marker_legal),
                                      ('marker_fields', marker_fields),
                                      ('z_value', z_value))
             if value is not None]
    if given and len(given) != 3:
        raise RuleError('r07_rules.load marker check parameters are '
                        'all-or-nothing; only %s given' % ', '.join(given))
    marker_legal = frozenset(marker_legal) if marker_legal is not None else None
    marker_fields = frozenset(marker_fields) if marker_fields is not None else None
    ghdllmc_domain = frozenset(ghdllmc_domain if ghdllmc_domain is not None
                               else load_ghdlmc_domain())
    gkbjlxmc_domain = frozenset(gkbjlxmc_domain if gkbjlxmc_domain is not None
                                else load_gkbjlxmc_domain())
    raw_rows = _rows(path)
    for key in ('schema_version', 'rule_version', 'confirmed_date'):
        versions = {row[key] for row in raw_rows}
        if len(versions) != 1:
            raise RuleError('R07 rule %s is not uniform across rows; re-confirm '
                            'the asset' % key)
    if raw_rows[0]['schema_version'] != '1':
        raise RuleError('R07 rule schema_version %r is not supported'
                        % raw_rows[0]['schema_version'])
    seen_ids, seen_priorities, name_owners = set(), set(), {}
    rules = []
    for row in raw_rows:
        rule_id = row['rule_id']
        if not re.match(r'^R07-\d{4}$', rule_id) or rule_id in seen_ids:
            raise RuleError('R07 rule id is malformed or duplicated: %r' % rule_id)
        seen_ids.add(rule_id)
        if row['status'] != CONFIRMED_STATUS:
            raise RuleError('R07 %s is not user-confirmed' % rule_id)
        try:
            priority = int(row['priority'])
        except ValueError:
            raise RuleError('R07 %s priority is not an integer' % rule_id)
        if priority <= 0 or priority in seen_priorities:
            raise RuleError('R07 %s priority conflicts with another rule' % rule_id)
        seen_priorities.add(priority)
        op = row['condition_op']
        if op not in OPS:
            raise RuleError('R07 %s uses an unknown condition operator' % rule_id)
        action = row['write_action']
        if action not in ACTIONS:
            raise RuleError('R07 %s uses an unknown write action' % rule_id)
        if (op == 'ELSE') != (action == 'CLASSIFY_GKBJLXMC_FALLBACK'):
            raise RuleError('R07 %s mixes ELSE with a non-fallback action' % rule_id)
        if not row['condition_field'] and op != 'ELSE':
            raise RuleError('R07 %s lacks a condition field' % rule_id)
        if op == 'EQ' and marker_fields is not None \
                and row['condition_field'] in marker_fields \
                and row['condition_value'] not in marker_legal:
            raise RuleError('R07 %s marker condition value %r is not a legal '
                            'T04 marker value' % (rule_id, row['condition_value']))
        if row['condition_field'] == 'SSBJLX' and z_value is not None \
                and row['condition_value'] != z_value:
            raise RuleError('R07 %s SSBJLX condition value %r is not the R05 Z '
                            'value' % (rule_id, row['condition_value']))
        if op == 'ELSE' and row['condition_value']:
            raise RuleError('R07 %s ELSE must not carry a condition value' % rule_id)
        target = row['target_name']
        if target not in gkbjlxmc_domain:
            raise RuleError('R07 %s target %r is outside the GKBJLXMC value domain'
                            % (rule_id, target))
        if row['target_code'] != BLANK_CODE and not re.match(r'^\d{4}$', row['target_code']):
            raise RuleError('R07 %s target code is malformed' % rule_id)
        for other in rules:
            if other['targetName'] == target and other['targetCode'] != row['target_code']:
                raise RuleError('R07 target %r maps to two codes' % target)
            if other['targetCode'] == row['target_code'] and other['targetName'] != target:
                raise RuleError('R07 target code %r maps to two names' % row['target_code'])
        names = []
        if op in ('EQ', 'IN'):
            names = _split_names(row)
            if not names:
                raise RuleError('R07 %s has an empty condition' % rule_id)
            if row['condition_field'] == 'GHDLMC':
                for name in names:
                    if name not in ghdllmc_domain:
                        raise RuleError('R07 %s lists %r which is not a legal '
                                        'GHDLMC name' % (rule_id, name))
                    if name in name_owners and name_owners[name] != rule_id:
                        raise RuleError('GHDLMC name %r appears in both %s and %s; '
                                        'the lower-priority rule would silently die'
                                        % (name, name_owners[name], rule_id))
                    name_owners[name] = rule_id
        rules.append({'ruleId': rule_id, 'priority': priority,
                      'conditionField': row['condition_field'], 'conditionOp': op,
                      'conditionValues': names if op in ('EQ', 'IN') else None,
                      'writeAction': action, 'targetCode': row['target_code'],
                      'targetName': target})
    else_rules = [rule for rule in rules if rule['conditionOp'] == 'ELSE']
    if len(else_rules) != 1:
        raise RuleError('R07 must have exactly one ELSE fallback rule')
    if else_rules[0]['priority'] != max(rule['priority'] for rule in rules):
        raise RuleError('R07 ELSE fallback must have the lowest priority')
    rules.sort(key=lambda rule: rule['priority'])
    data = Path(path).read_bytes()
    return {'schemaVersion': int(raw_rows[0]['schema_version']),
            'ruleVersion': raw_rows[0]['rule_version'],
            'confirmedDate': raw_rows[0]['confirmed_date'],
            'sourceFile': Path(path).name,
            'sha256': hashlib.sha256(data).hexdigest(),
            'rules': rules}
