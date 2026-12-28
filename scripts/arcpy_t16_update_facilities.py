# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.x / Python 2.7 worker: 定版空间库的设施点局部重装。

手工对应动作: 空间库定版后, 设计人员补画了现状／规划公共基础设施点, 需要把
这两层重新装进库并补算 20 位 BSM 与 YSDM——但**不能**重跑整库建库, 否则
clean 合并后的碎面与例外说明绑定的 BSM 会全部换号。

做法与手工一致: 复制一份新副本, 只对本次显式传入的设施层在所属要素数据集内
重建该单层 (OBJECTID 由容器从 1 连续重排, 不沿用历史自增余量), 装入点位并派生
BSM/YSDM; 其余五层与未传入的设施层一个字节不动。发布前的自检就是手工的
「看一眼结果」:

  * F01-untouched-layers: 未改动的层, 条数与按 OID 排序的 BSM 序列摘要必须与
    运行前一致——证明已合并碎面的编号零漂移;
  * S02-structure / S03-geometry-keeping / S04-derived-fields: 只在本次更新的
    设施层上判, 口径与 T16 建库同一套 schema 与派生公式。

设施类型名称与代码照原样复制、不在这里校验 (图层由人绘制, 值由质检软件判)。
所有字符串走 UTF-8 JSON; 终端只由 py3 侧出结果块。
"""
import codecs
import hashlib
import json
import os
import shutil
import sys

import arcpy

import sr_frame
import arcpy_t16_standardize_database as t16

FACILITY_LAYERS = ('GGJCSSD', 'GHGGJCSSD')
UNTOUCHED_LAYERS = ('JQDLTB', 'GHDLTB', 'GKBJ', 'CJDCQ', 'CJDCQJX')
DIGITS = '0123456789'


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as stream:
        return json.load(stream)


def write_json(path, value):
    with codecs.open(path, 'w', 'utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def layer_path(mdb, rules, layer):
    spec = rules['schema'][layer]
    return os.path.join(mdb, spec['dataset'], layer)


def bsm_digest(fc):
    """按 OID 排序的 BSM 序列摘要; 只记摘要与条数, 编号本身不进报告。"""
    rows = []
    with arcpy.da.SearchCursor(fc, ['OID@', 'BSM']) as cursor:
        for oid, bsm in cursor:
            text = t16.to_unicode(bsm) or u''
            rows.append((oid, text))
    rows.sort()
    digest = hashlib.sha256()
    for oid, text in rows:
        digest.update((u'%d:%s\n' % (oid, text)).encode('utf-8'))
    return digest.hexdigest()


def fingerprint(fc):
    return {'count': int(arcpy.GetCount_management(fc).getOutput(0)),
            'bsmSha256': bsm_digest(fc)}


def read_village_code(cjdcq):
    """从 CJDCQ.ZLDWDM 读出唯一 12 位村代码; 出错信息只给计数, 不给值。"""
    prefixes = set()
    rows = 0
    with arcpy.da.SearchCursor(cjdcq, ['ZLDWDM']) as cursor:
        for (value,) in cursor:
            rows += 1
            text = (t16.to_unicode(value) or u'').strip()
            if len(text) < 12 or any(char not in DIGITS for char in text[:12]):
                raise ValueError('CJDCQ.ZLDWDM row %d does not start with a '
                                 '12-digit code; blocking' % rows)
            prefixes.add(text[:12])
    if rows == 0:
        raise ValueError('CJDCQ has no rows; the village code cannot be derived')
    if len(prefixes) != 1:
        raise ValueError('CJDCQ.ZLDWDM carries %d different 12-digit prefixes; '
                         'blocking' % len(prefixes))
    return prefixes.pop()


def create_layer(rules, mdb, layer):
    """在既有要素数据集内重建单个标准层 (字段逐条取自 T01 快照)。"""
    spec = rules['schema'][layer]
    dataset_path = os.path.join(mdb, spec['dataset'])
    if not arcpy.Exists(dataset_path):
        raise ValueError('feature dataset missing for %s' % layer)
    arcpy.CreateFeatureclass_management(
        dataset_path, layer, t16.GEOM_MAP[spec['geometryType']],
        spatial_reference=arcpy.SpatialReference(rules['srFactoryCode']))
    fc = os.path.join(dataset_path, layer)
    for field in spec['fields']:
        if field['name'].upper() in t16.AUTO_FIELDS:
            continue
        ftype = t16.TYPE_MAP.get(field['type'])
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
    return fc


def populate(rules, source, target, layer, village_code, facts):
    """透传字段 + 几何直接装载, 再按最终 OID 回填 BSM 与 YSDM (BZ 保持 NULL)。"""
    roles = t16.field_roles(rules, layer)
    specs = t16.business_fields(rules['schema'][layer])
    passthrough = [field['name'] for field in specs
                   if roles.get(field['name']) == 'PASSTHROUGH']
    available = set(name.upper() for name in
                    (field.name for field in arcpy.ListFields(source)))
    for name in passthrough:
        if name.upper() not in available:
            raise ValueError('Source layer %s lacks a passthrough field: %s'
                             % (layer, name))
    count = 0
    with arcpy.da.SearchCursor(source, passthrough + ['SHAPE@']) as read, \
            arcpy.da.InsertCursor(target, passthrough + ['SHAPE@']) as write:
        for row in read:
            write.insertRow(row)
            count += 1
    layer_code = rules['layerCodes'][layer]
    ysdm = rules['ysdm'][layer]
    with arcpy.da.UpdateCursor(target, ['OID@', 'BSM', 'YSDM']) as cursor:
        for oid, _bsm, _ysdm in cursor:
            cursor.updateRow((oid,
                              t16.to_unicode(village_code) + layer_code
                              + t16.to_unicode(oid).zfill(6), ysdm))
    facts.setdefault('counts', {})[layer] = count


def structure_problems(rules, fc, layer):
    """S02: 字段名/类型/文本长度按 schema 逐位比较 (与 T16 同一口径)。"""
    spec = rules['schema'][layer]
    actual_fields = arcpy.ListFields(fc)
    managed = ('SHAPE_LENGTH', 'SHAPE_AREA', 'SHAPE')
    actual_user = [field for field in actual_fields
                   if field.name.upper() not in managed]
    expected_user = [field for field in spec['fields']
                     if field['name'].upper() not in managed]
    problems = []
    if len(actual_user) != len(expected_user):
        problems.append({'field': '<count>', 'expected': len(expected_user),
                         'actual': len(actual_user)})
    for expected, actual in zip(expected_user, actual_user):
        name_ok = actual.name.upper() == expected['name'].upper()
        type_ok = actual.type.lower() == t16.DESC_TYPES[expected['type']].lower()
        length_ok = (actual.length == expected['length']
                     if expected['type'] == 'esriFieldTypeString' else True)
        if not (name_ok and type_ok and length_ok):
            problems.append({'field': expected['name'], 'nameOk': name_ok,
                             'typeOk': type_ok, 'lengthOk': length_ok})
    desc = arcpy.Describe(fc)
    if desc.spatialReference.factoryCode != rules['srFactoryCode']:
        problems.append({'field': '<spatialReference>'})
    expected_geom = spec['geometryType'].split('esriGeometry')[1].lower()
    if desc.shapeType.lower() != expected_geom:
        problems.append({'field': '<geometryType>'})
    return problems


def derived_problems(rules, fc, layer, village_code):
    """S04: 20 位唯一 BSM 精确公式、YSDM 精确匹配、BZ 全空。"""
    problems = []
    layer_code = rules['layerCodes'][layer]
    ysdm = rules['ysdm'][layer]
    seen = set()
    with arcpy.da.SearchCursor(fc, ['OID@', 'BSM', 'YSDM', 'BZ']) as cursor:
        for oid, bsm, written_ysdm, bz in cursor:
            expected = t16.to_unicode(village_code) + layer_code \
                + t16.to_unicode(oid).zfill(6)
            if bsm != expected:
                problems.append({'oid': oid, 'field': 'BSM'})
            if len(bsm or '') != 20:
                problems.append({'oid': oid, 'field': 'BSM-length'})
            if bsm in seen:
                problems.append({'oid': oid, 'field': 'BSM-duplicate'})
            seen.add(bsm)
            if written_ysdm != ysdm:
                problems.append({'oid': oid, 'field': 'YSDM'})
            if bz is not None:
                problems.append({'oid': oid, 'field': 'BZ'})
    return problems


def execute(job):
    rules = job['rules']
    mdb = job['inputDb']
    staging = job['staging']
    targets = list(job.get('targetLayers') or [])
    if not targets:
        raise ValueError('No facility layer was requested')
    if any(layer not in FACILITY_LAYERS for layer in targets):
        raise ValueError('Only the two facility layers can be updated')
    if not os.path.isfile(mdb):
        raise ValueError('Input planning database is not a file')
    if arcpy.Exists(staging) or os.path.exists(staging):
        raise ValueError('Staging database already exists')
    facts = {'counts': {}, 'srEquivalenceNotes': []}
    for layer in list(UNTOUCHED_LAYERS) + [item for item in FACILITY_LAYERS
                                           if item not in targets]:
        path = layer_path(mdb, rules, layer)
        if not arcpy.Exists(path):
            raise ValueError('standard layer missing in the input database: %s' % layer)
    cjdcq = layer_path(mdb, rules, 'CJDCQ')
    db_village_code = read_village_code(cjdcq)
    declared = (job.get('villageCode') or '').strip()
    if declared and declared != db_village_code:
        raise ValueError('--village-code does not match CJDCQ.ZLDWDM; blocking')
    village_code = declared or db_village_code
    # Snapshot the layers this run must not touch, before any copy or write.
    before = {}
    for layer in list(UNTOUCHED_LAYERS) + [item for item in FACILITY_LAYERS
                                           if item not in targets]:
        before[layer] = fingerprint(layer_path(mdb, rules, layer))
    sources = {}
    scratch = job['scratch']
    if not os.path.isdir(scratch):
        os.makedirs(scratch)
    # 与 arcpy_t16_standardize_database.py 同法: 暂存用文件地理数据库, 保留原始
    # 字段类型与空值语义（落成 .shp 会按 shapefile 规则改写类型）。
    scratch_gdb = os.path.join(scratch, 'fac_scratch.gdb')
    if not arcpy.Exists(scratch_gdb):
        arcpy.CreateFileGDB_management(scratch, 'fac_scratch.gdb')
    for layer in targets:
        src = job['sources'].get(layer)
        if not src:
            raise ValueError('Missing source for %s' % layer)
        if not arcpy.Exists(src):
            raise ValueError('explicit facility source not found: %s' % layer)
        desc = sr_frame.check_sr(src, rules['srFactoryCode'], layer, facts)
        if desc.shapeType.lower() != 'point':
            raise ValueError('%s is not a point source' % layer)
        # 源先进纯 ASCII 暂存: 中文路径下的 .shp 在本 worker 里 Describe/CopyFeatures
        # 可用、da.SearchCursor 不可用, 计数与 populate 都读这份副本。
        copy = os.path.join(scratch_gdb, 'src_' + layer)
        arcpy.CopyFeatures_management(src, copy)
        sources[layer] = copy
    shutil.copyfile(mdb, staging)
    for layer in targets:
        target = layer_path(staging, rules, layer)
        arcpy.Delete_management(target)
        create_layer(rules, staging, layer)
        populate(rules, sources[layer], target, layer, village_code, facts)
    arcpy.ClearWorkspaceCache_management()
    gates = {}
    # F01: 未改动层条数与 BSM 序列摘要必须与运行前完全一致。
    after = {}
    problems = []
    for layer, snapshot in before.items():
        current = fingerprint(layer_path(staging, rules, layer))
        after[layer] = current
        if current != snapshot:
            problems.append({'layer': layer, 'countChanged':
                             current['count'] != snapshot['count'],
                             'bsmChanged': current['bsmSha256'] != snapshot['bsmSha256']})
    gates['F01-untouched-layers'] = {'pass': not problems,
                                     'problems': problems,
                                     'layers': sorted(before)}
    detail = {}
    structure_ok = True
    geometry_ok = True
    derived_ok = True
    for layer in targets:
        target = layer_path(staging, rules, layer)
        structure = structure_problems(rules, target, layer)
        detail[layer] = {'structureProblems': structure,
                         'sourceCount': int(arcpy.GetCount_management(sources[layer]).getOutput(0)),
                         'finalCount': int(arcpy.GetCount_management(target).getOutput(0))}
        detail[layer]['countMatch'] = (detail[layer]['sourceCount']
                                       == detail[layer]['finalCount'])
        derived = derived_problems(rules, target, layer, village_code)
        detail[layer]['derivedProblems'] = derived[:100]
        detail[layer]['derivedProblemCount'] = len(derived)
        structure_ok = structure_ok and not structure
        geometry_ok = geometry_ok and detail[layer]['countMatch']
        derived_ok = derived_ok and not derived
    gates['S02-structure'] = {'pass': structure_ok, 'layers': detail}
    gates['S03-geometry-keeping'] = {
        'pass': geometry_ok,
        'layers': dict((layer, {'countMatch': detail[layer]['countMatch'],
                                'sourceCount': detail[layer]['sourceCount'],
                                'finalCount': detail[layer]['finalCount']})
                       for layer in targets)}
    gates['S04-derived-fields'] = {
        'pass': derived_ok,
        'layers': dict((layer, {'problems': detail[layer]['derivedProblems'],
                                'problemCount': detail[layer]['derivedProblemCount']})
                       for layer in targets)}
    result = {'gates': gates, 'counts': facts['counts'],
              'villageCode': village_code,
              'updatedLayers': sorted(targets),
              'preservedLayers': sorted(before),
              'preservedFingerprints': after,
              'environment': t16.environment_facts(),
              'notes': {'srEquivalenceNotes': facts['srEquivalenceNotes']}}
    failed = sorted(gate_id for gate_id, gate in gates.items()
                    if not gate.get('pass'))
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
        result = {'workerStatus': 'FAIL', 'error': t16.to_unicode(exc)}
    write_json(job['result'], result)
    return 0 if result.get('workerStatus') == 'PASS' else 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
