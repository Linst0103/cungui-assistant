# -*- coding: utf-8 -*-
"""R07 管控分类求值：唯一实现（py2.7 / py3 双兼容，纯函数，不 import arcpy）。

规则只从 ``workflow_rules/R07_管控分类规则.csv`` 读取，代码里不硬编码任何条件、
目标或优先级。漂移校验仍在 ``scripts/r07_rules.py``（py3，T11 的加载器）；本模块
只做求值，不重复校验。

接口::

    classify(ghdlmc, marker_yongnong, marker_hongxian, ssbjlx)
        -> (GKBJLXDM, GKBJLXMC, ssbjlx_out)

入参 ``marker_*`` 是工作底稿里的两个"是/否"标识字段值，**不是几何**：
``生态红线`` / ``永久基本农田`` 两个标识反推两条线；``城镇开发边界`` 反推不出来
（``0400`` 有两个来源），由 ``SSBJLX='Z'`` 直接表达（R05 与 R07-1040 写入），
所以不需要第三个标记。调用方必须把这两个标记和几何并集的名字分开，不得混用。

``ssbjlx_out`` 反映带写入动作的规则（R07-1040 城镇住宅 → 补写 ``Z``），其它规则
原样回传入参（``u''`` 与 ``None`` 都不改写）。

``classify`` 每次调用都重读 CSV，适合少量调用；循环里请先 ``load_rules()``，
再把规则表交给 ``classify_detailed(..., rules=rules)``。
"""
import codecs
import csv
import os
import sys

try:
    text_type = unicode  # noqa: F821  (py2)
except NameError:
    text_type = str

PY2 = sys.version_info[0] < 3

# 规则文件是唯一来源；模块旁边找不到就按仓库布局回退一级。
RULES_CSV_NAME = u'R07_管控分类规则.csv'
_HERE = os.path.dirname(os.path.abspath(__file__))
if PY2 and isinstance(_HERE, str):
    _HERE = _HERE.decode(sys.getfilesystemencoding() or 'utf-8')
DEFAULT_RULES_CSV = os.path.join(os.path.dirname(_HERE), u'workflow_rules',
                                 RULES_CSV_NAME)

# CSV 的 condition_field 只有四类：两个标识、GHDLMC、SSBJLX。
MARKER_YONGNONG = u'永久基本农田'
MARKER_HONGXIAN = u'生态红线'
GHDLMC_FIELD = 'GHDLMC'
SSBJLX_FIELD = 'SSBJLX'

# R05 的补写值（代码固定，与 job['r05']['zValue'] 同源）。
Z_VALUE = 'Z'
WRITE_Z_ACTION = 'WRITE_SSBJLX_Z_AND_CLASSIFY'

NO_MATCH = 'No R07 rule matched; the ELSE fallback is missing'
UNEVALUABLE = 'R07 %s conditions on an unevaluable field'


def _text(value):
    """py2 下 csv 只能吃字节行，取回后统一转 unicode；py3 原样返回。"""
    if value is None:
        return u''
    if isinstance(value, text_type):
        return value
    return value.decode('utf-8')


def _csv_lines(path):
    """utf-8-sig 解码后再交给 csv：py2 的 csv 模块只接受字节行。"""
    with codecs.open(path, 'r', encoding='utf-8-sig') as stream:
        for line in stream:
            if PY2:
                yield line.encode('utf-8')
            else:
                yield line


def load_rules(path=None):
    """读 CSV，返回按 priority 升序的机器形规则表（不校验，只解析）。

    机器形的键与 ``r07_rules.load()['rules']`` 完全一致，因此两份实现可以互喂：
    ``classify_detailed(..., rules=r07_rules.load()['rules'])`` 等价于本模块
    自己读出来的那份。
    """
    if path is None:
        path = DEFAULT_RULES_CSV
    if not os.path.isfile(path):
        raise ValueError('R07 rules file is missing: %s' % path)
    rules = []
    for row in csv.DictReader(_csv_lines(path)):
        op = _text(row.get('condition_op')).strip()
        values = None
        if op == 'EQ':
            values = [_text(row.get('condition_value'))]
        elif op == 'IN':
            values = [name.strip() for name in
                      _text(row.get('condition_value')).split(u'、')]
        elif op != 'ELSE':
            raise ValueError('R07 %s uses an unknown condition operator: %r'
                             % (_text(row.get('rule_id')), op))
        rules.append({'ruleId': _text(row.get('rule_id')),
                      'priority': int(_text(row.get('priority'))),
                      'conditionField': _text(row.get('condition_field')),
                      'conditionOp': op, 'conditionValues': values,
                      'writeAction': _text(row.get('write_action')),
                      'targetCode': _text(row.get('target_code')),
                      'targetName': _text(row.get('target_name'))})
    if not rules:
        raise ValueError('R07 rules file is empty: %s' % path)
    rules.sort(key=lambda rule: rule['priority'])
    return rules


def rule_matches(rule, ghdlmc, marker_yongnong, marker_hongxian, ssbjlx):
    """单条规则是否命中；无法求值的条件字段一律抛错（fail-closed）。"""
    op = rule['conditionOp']
    if op == 'ELSE':
        return True
    field = rule['conditionField']
    if field == MARKER_YONGNONG:
        value = marker_yongnong
    elif field == MARKER_HONGXIAN:
        value = marker_hongxian
    elif field == GHDLMC_FIELD:
        value = ghdlmc
    elif field == SSBJLX_FIELD:
        value = ssbjlx
    else:
        raise ValueError(UNEVALUABLE % rule['ruleId'])
    if op == 'EQ':
        return value == rule['conditionValues'][0]
    return value in rule['conditionValues']


def classify_detailed(ghdlmc, marker_yongnong, marker_hongxian, ssbjlx,
                      rules=None):
    """按 priority 首命中求值，返回 (GKBJLXDM, GKBJLXMC, ssbjlx_out, 命中规则)。

    主链需要 ruleId 做报告统计，所以额外回传命中的规则；判定本身与 ``classify``
    是同一份代码（``classify`` 只是丢掉第四个返回值）。
    """
    if rules is None:
        rules = load_rules()
    for rule in rules:
        if rule_matches(rule, ghdlmc, marker_yongnong, marker_hongxian, ssbjlx):
            ssbjlx_out = ssbjlx
            if rule['writeAction'] == WRITE_Z_ACTION:
                ssbjlx_out = Z_VALUE
            return rule['targetCode'], rule['targetName'], ssbjlx_out, rule
    raise ValueError(NO_MATCH)


def classify(ghdlmc, marker_yongnong, marker_hongxian, ssbjlx):
    """R07 求值唯一入口：返回 (GKBJLXDM, GKBJLXMC, ssbjlx_out)。"""
    code, name, ssbjlx_out, _rule = classify_detailed(
        ghdlmc, marker_yongnong, marker_hongxian, ssbjlx)
    return code, name, ssbjlx_out
