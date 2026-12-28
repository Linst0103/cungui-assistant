#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 py2.7 / Python 3 双兼容共享空间操作与村规核验原语。

由公开 clean worker（`arcpy_clean_worker`）、维护探测（`arcpy_maint_probe`）
与审批台展示（`workbench_display_worker`）共同复用：
  1. ArcPy 要素类读写、空间参考/字段探针、`ArcpyW3Engine`、`PairEngine`、
     落库写层、几何修复、重编编号与稳定摘要；
  2. 共享村规操作与核验（`sc19_detail`、保护区并集、R07 全量片格重建、
     `sc11b_detail`、`sc16_detail`、`sliver_selfcheck`、`verify_manual_keeps`）；
  3. 轻量结果写出（`json_safe`、`write_result`、`WorkerError`）。

严禁在本模块放入私有问题图斑修正逻辑、clean 专属流程或全局可变写入状态。
"""
import codecs
import hashlib
import json
import os
import re

import arcpy

import sliver_rules
import review_geometry


FIELD_BSM = 'BSM'


# W3 修正 GHDLTB 的常量（口径全部沿用 R08_R09，R12 不重新定义）。
GHDLTB_LAYER = 'GHDLTB'
GHDLTB_LAYER_CODE = '31'          # codeTables.layerCodes: GHDLTB -> 31
VILLAGE_CODE_12 = re.compile(u'^[0-9]{12}$')


# W4 修正 GKBJ 的常量（口径全部沿用 R08_R09, R12 不重新定义）:
#   * 融合键仅 `GKBJLXMC`（R08_R09: 「GKBJ 融合键仅 GKBJLXMC（a）」）;
#   * BSM 图层码 32、面积字段 `MJ`、YSDM 常量 2003020710（由 job 传入, 见
#     identifierRules.YSDM 与 codeTables.layerCodes）。
GKBJ_LAYER = 'GKBJ'
GKBJ_LAYER_CODE = '32'
GHDLTB_BSM_PATTERN = re.compile(u'^[0-9]{12}31[0-9]{6}$')


# 碎面阈值统一定义在 `sliver_rules`: 这里保留 `SLIVER_MAX_AREA` 与
# `TINY_AREA`（对应 `sliver_rules.TINY`）两个模块级别名，供调用方直接引用。
SLIVER_MAX_AREA = sliver_rules.SLIVER_MAX_AREA
TINY_AREA = sliver_rules.TINY
REPAIR_MAX_DELTA = 1.0         # m²，单条修复前后面积变化上限


# 耕地一级类码前缀（官方三调与规划地类口径）。**只给 SC-11/SC-11b 用**——判「新增
# 永农内是否残留非耕地」。基期回填（D-24）不看这个常量: 基期是什么就写什么。
CROPLAND_PREFIX = '01'
YONGNONG_CODE = '0202'
YONGNONG_NAME = u'永久基本农田'
HONGXIAN_CODE = '0102'
HONGXIAN_NAME = u'生态保护红线'
BLANK_NAME = u'留白用地'
SSBJLX_Z = u'Z'
SC19_AREA_TOLERANCE = 1e-6


class WorkerError(Exception):
    """可直接转成调用方可见的失败; 明细留在私有结果 JSON 里。"""


# 实现随碎面搬运进 `sliver_rules`（`_class_name`／`_class_code` 依赖它, 依赖一并
# 搬走、不复制第二份）; 这里保留同名引用, 现有调用点与测试不用改。
to_unicode = sliver_rules.to_unicode


def feature_class_path(mdb, name):
    """在个人 GDB 里定位要素类: 顶层或任一要素数据集内（只读, 不改 workspace 语义）。"""
    arcpy.env.workspace = mdb
    if name in (arcpy.ListFeatureClasses() or []):
        return os.path.join(mdb, name)
    for dataset in (arcpy.ListDatasets('', 'Feature') or []):
        if name in (arcpy.ListFeatureClasses('', '', dataset) or []):
            return os.path.join(mdb, dataset, name)
    return None


def find_field(path, name):
    """按大小写不敏感找字段名, 返回其真实名; 找不到返回 None。"""
    for field in arcpy.ListFields(path):
        if field.name.lower() == name.lower():
            return field.name
    return None


# W3 前提不满足或数据无法唯一确定: 停下报告, 不猜、不硬编码。
# 碎面非收敛也抛这一个类型（`sliver_rules` 自备的 `SliverError`, §3.1）。这里保留
# `W3Error` 这个名字, 现有 `raise W3Error`／`except W3Error` 与测试的
# `worker.W3Error` 全部照旧——否则碎面非收敛会漏出 `except` 变成 worker 崩溃,
# 那是行为变化。
W3Error = sliver_rules.SliverError


def derive_village_code(bsms):
    """12 位村码从库内既有 BSM 的前 12 位推导; 不唯一或推不出即报错停下。

    12 位村码**从库内既有 BSM 推导**（取既有 BSM 的前 12 位）并
    校验唯一性; 不唯一或推不出来即停下报告, 不猜、不硬编码。
    """
    prefixes = set()
    for bsm in bsms:
        if bsm:
            prefixes.add(bsm[:12])
    if len(prefixes) != 1:
        raise W3Error(u'12 位村码不能唯一推出（%d 种前缀）, 停下报告' % len(prefixes))
    code = prefixes.pop()
    if not VILLAGE_CODE_12.match(code):
        raise W3Error(u'推不出 12 位村码（前 12 位不是 12 位数字）')
    return code


def make_bsm(village_code, layer_code, objectid):
    """BSM = 12 位村码 + 2 位图层码 + str(OBJECTID).zfill(6)（R08_R09）。"""
    return u'%s%s%s' % (village_code, layer_code, str(int(objectid)).zfill(6))


def make_tbbh(objectid):
    """TBBH = str(OBJECTID).zfill(8)（R08_R09: totalLength 8）。"""
    return str(int(objectid)).zfill(8)


# `_extent_touch` 用在 `resolve_baseline_classes` 的外接矩形预筛; 实现只有一份
# （在 `sliver_rules`）, 这里保留同名引用。
_extent_touch = sliver_rules._extent_touch


class ArcpyW3Engine(object):
    """W3 几何原语（arcpy 实现）: 内存判交/求差 + gp Dissolve 融合。

    实测: Personal GDB 上 Dissolve 的点接触不合并（符合
    `SHARED_EDGE_POSITIVE_LENGTH`）、`''` 与 NULL 会分成两个键（故融合前必须
    归一）。`Dissolve(..., 'SINGLE_PART')` 直接给出单部件输出。
    """

    def __init__(self, scratch_workspace, spatial_reference, tolerance=1e-6):
        self.scratch = scratch_workspace
        self.sr = spatial_reference
        self.tolerance = tolerance
        self._counter = 0

    def intersects(self, first, second):
        if first is None or second is None:
            return False
        return not first.disjoint(second)

    def intersect(self, first, second):
        # 实测（ArcGIS 10.8 py2, %TEMP% 合成数据）: `Geometry.intersect(other,
        # dimension)` 的 dimension=2 是**线**交（面积恒为 0）, 4 才是**面**交
        # （esriGeometry2Dimension）; 只有 4 得到正确的相交面积。
        if first is None or second is None:
            return None
        return first.intersect(second, 4)

    def difference(self, first, second):
        if first is None:
            return None
        if second is None:
            return first
        return first.difference(second)

    def shared_length(self, first, second):
        """两几何的共边长度（**线交** dimension=2 后的 length）; 不相交返回 0。

        dimension 参数是维度不是容差（实测）: 2 得到线, 4 才是面; 用 4 求共边会得到
        面积, 恒为 0。碎面的情形判定全靠这个长度, 用错维度会让所有碎面都判成「不贴
        边界」。
        """
        if first is None or second is None:
            return 0.0
        if first.disjoint(second):
            return 0.0
        line = first.intersect(second, 2)
        if line is None:
            return 0.0
        return float(line.length)

    def perimeter(self, geometry):
        """面几何的周长（`Geometry.length`）。"""
        if geometry is None:
            return 0.0
        return float(geometry.length)

    def payload(self, geometry):
        """ArcPy 几何 → `review_geometry` 认可的 payload（§4.1）。

        构造**只在 `review_geometry.arcpy_payload` 一处**（A12）: 与审阅内核同一份,
        schema 与空间参考字段不会两边各改一半。
        """
        return review_geometry.arcpy_payload(geometry)

    def identity(self, geometry):
        """实质身份的几何部分: 复用 `review_geometry.geometry_digest`（§4.1）。

        边序／环起点／方向会规范化, 环与洞的嵌套、空间参考、原生曲线表示都保留;
        不同摘要但拓扑等价的情形由 `ArcPyEngine.equals` 另行判断, 这里**不降精度**。
        """
        return review_geometry.geometry_digest(self.payload(geometry))

    def extent(self, geometry):
        """外接矩形 `(xmin, ymin, xmax, ymax)`; 用于共边判定的廉价前置筛选。"""
        if geometry is None:
            return None
        extent = geometry.extent
        return (float(extent.XMin), float(extent.YMin),
                float(extent.XMax), float(extent.YMax))

    def union(self, first, second):
        """几何并集（W4 用: 图斑按目标类别并集去重、类别并集判定）。None 容忍。"""
        if first is None:
            return second
        if second is None:
            return first
        return first.union(second)

    def area(self, geometry):
        if geometry is None:
            return 0.0
        try:
            return float(geometry.area)
        except Exception:
            return 0.0

    def is_empty(self, geometry):
        return geometry is None or self.area(geometry) <= self.tolerance

    def dissolve(self, records, key_fields):
        self._counter += 1
        base = 'w3_dissolve_%d' % self._counter
        source = os.path.join(self.scratch, base)
        output = source + '_out'
        arcpy.CreateFeatureclass_management(self.scratch, base, 'POLYGON',
                                            spatial_reference=self.sr)
        for field in key_fields:
            arcpy.AddField_management(source, field, 'TEXT', field_length=255)
        with arcpy.da.InsertCursor(source, list(key_fields) + ['SHAPE@']) as cursor:
            for record in records:
                cursor.insertRow([record.get(field) for field in key_fields]
                                 + [record['geometry']])
        arcpy.Dissolve_management(source, output, key_fields, '', 'SINGLE_PART')
        result = []
        with arcpy.da.SearchCursor(output, list(key_fields) + ['SHAPE@']) as cursor:
            for row in cursor:
                record = {'geometry': row[-1]}
                for index, field in enumerate(key_fields):
                    record[field] = row[index]
                result.append(record)
        arcpy.Delete_management(source)
        arcpy.Delete_management(output)
        return result


class PairEngine(object):
    """`sliver_rules`（v6）的引擎适配器: 把 `ArcpyW3Engine` 收成六个具名原语。

    三处适配（都只是形状换算, 不改判据）:

    1. `intersect_area(a, b)` —— v6 只要面交**面积**, 而 `ArcpyW3Engine.intersect`
       固定返回面交几何;
    2. `shared_length(g, g)` —— 必须返回周长（等效宽度判定）。`Geometry.intersect`
       对同一几何不保证给出整圈边界, 故同一对象直接走 `perimeter`;
    3. `dissolve(records, keys)` —— 入参/出参都是 `{'key','geometry','fields'}`;
       gp 的 Dissolve 只保留融合键, 其余属性按「同键组首条」回填（与
       `dissolve_records` 同一口径）, 否则写回库时会丢掉 `YSDM`／`BZ` 等未授权字段。
    """

    def __init__(self, engine):
        self.engine = engine

    def area(self, geometry):
        return self.engine.area(geometry)

    def perimeter(self, geometry):
        """面几何周长: 「完整覆盖」的坐标精度项按周长折算（`sliver_rules.coverage_limit`）。

        下层没有该原语时退回「同一几何的共享边」——`ArcpyW3Engine.shared_length(g, g)`
        对同一对象会绕道 `perimeter`, 这里只用退路保证不抛异常; 引擎缺原语时判据会
        退回绝对容差, 不拿猜的周长放宽。
        """
        if geometry is None:
            return 0.0
        method = getattr(self.engine, 'perimeter', None)
        if method is not None:
            return float(method(geometry))
        return float(self.engine.shared_length(geometry, geometry))

    def intersect_area(self, first, second):
        if first is None or second is None:
            return 0.0
        return self.engine.area(self.engine.intersect(first, second))

    def shared_length(self, first, second):
        if first is not None and first is second:
            return self.engine.perimeter(first)
        return self.engine.shared_length(first, second)

    def is_empty(self, geometry):
        return self.engine.is_empty(geometry)

    def identity(self, geometry):
        """委托下层的几何身份原语（§4.1）: 判据层只要「同一个东西」的摘要。

        下层没有该原语时（合成测试的单元格引擎）交给 `sliver_rules` 的退路——那里
        只接受可稳定序列化的几何, ArcPy 几何会在那里直接抛错, 不会悄悄降精度。
        """
        resolver = getattr(self.engine, 'identity', None)
        if resolver is None:
            return sliver_rules._geometry_material(self.engine, geometry)
        return resolver(geometry)

    def payload(self, geometry):
        """委托下层的几何 payload 原语（§4.10 `blocks[].geometry`）; 没有就返回 None。"""
        return sliver_rules.geometry_payload(self.engine, geometry)

    def dissolve(self, records, key_fields):
        groups = {}
        first_key = {}
        flat = []
        for record in records:
            fields = record.get('fields') or {}
            key = tuple(fields.get(name) for name in key_fields)
            if key not in groups:
                groups[key] = dict(fields)
                # `key` 是主键（BSM）; 融合后沿用同键组首条的主键, 不拿融合键拼字符串
                # （台账「主键」列要是主键, 不是 `0102|生态保护红线`）。
                first_key[key] = record.get('key')
            item = dict(fields)
            item['geometry'] = record.get('geometry')
            flat.append(item)
        out = []
        for record in self.engine.dissolve(flat, list(key_fields)):
            key = tuple(record.get(name) for name in key_fields)
            fields = dict(groups.get(key) or {})
            for name in key_fields:
                fields[name] = record.get(name)
            out.append({'key': first_key.get(key) or
                        u'|'.join([u'' if value is None else to_unicode(value)
                                   for value in key]),
                        'geometry': record.get('geometry'),
                        'fields': fields})
        return out


def read_pair_layer(layer_path, field_names, key_field=None):
    """读一层为 v6 记录形状: `{'key','geometry','fields'}`（只读）。

    `key` 取 `key_field`（默认 `BSM`）; 该字段没有就退回 `OBJECTID`。台账与
    `SC-13b` 一律按「面积 + 质心」比对, 故 `key` 只用于人工决定对号。
    """
    records = []
    with arcpy.da.SearchCursor(layer_path,
                               ['OID@', 'SHAPE@'] + list(field_names)) as cursor:
        for row in cursor:
            fields = {}
            for index, name in enumerate(field_names, start=2):
                fields[name] = row[index]
            key = to_unicode(fields.get(key_field or 'BSM'))
            if not key:
                key = to_unicode(row[0])
            # `oid` 单独留一份: 终态保留例外单要按**终态库重排后的真实 OBJECTID／BSM**
            # 对号, 而 `pair_records_to_flat` 的扁平字段结构不变（不多一格 `oid`）。
            records.append({'key': key, 'geometry': row[1], 'fields': fields,
                            'oid': (int(row[0]) if row[0] is not None else None)})
    return records


def sanxian_polygons(records):
    """`GKBJ` 记录里属于三线的几何: `[{'geometry': ...}]`（`sliver_rules` 的 ctx 用）。

    取 `GKBJLXDM ∈ {0202, 0102}`（永农／红线）的**内存几何**, 供「碎面自身即三线」
    （`R6`）判定。兼容 v6 记录（字段在 `fields` 里）与扁平记录。
    """
    out = []
    for record in records or []:
        code = to_unicode(record.get('GKBJLXDM'))
        if code is None and isinstance(record.get('fields'), dict):
            code = to_unicode(record['fields'].get('GKBJLXDM'))
        if code and code in sliver_rules.SANXIAN_CODES:
            out.append({'geometry': record.get('geometry')})
    return out


def ghdltb_field_names(layer_path):
    return [field.name for field in arcpy.ListFields(layer_path)
            if field.type not in ('OID', 'Geometry')]


def read_layer_records(layer_path, field_names):
    """通用: 读一层要素的 OID / 几何 / 全部业务字段（只读）。"""
    records = []
    with arcpy.da.SearchCursor(layer_path, ['OID@', 'SHAPE@'] + list(field_names)) as cursor:
        for row in cursor:
            record = {'oid': row[0], 'geometry': row[1]}
            for index, name in enumerate(field_names, start=2):
                record[name] = row[index]
            records.append(record)
    return records


def write_ghdltb_records(layer_path, records, field_names):
    """清空后按 run_w3 结果重写; OBJECTID 由库重排, BSM/TBBH/GHDLMJ 随后重编。"""
    arcpy.DeleteRows_management(layer_path)
    with arcpy.da.InsertCursor(layer_path, list(field_names) + ['SHAPE@']) as cursor:
        for record in records:
            cursor.insertRow([record.get(name) for name in field_names]
                             + [record['geometry']])


def renumber_by_objectid(layer_path, village_code, layer_code):
    """按装载后 OBJECTID 重编 BSM/TBBH, 并写 GHDLMJ = Shape_Area（平方米, 不取整）。"""
    with arcpy.da.UpdateCursor(
            layer_path, ['OID@', 'BSM', 'TBBH', 'GHDLMJ', 'SHAPE@AREA']) as cursor:
        for row in cursor:
            objectid = row[0]
            row[1] = make_bsm(village_code, layer_code, objectid)
            row[2] = make_tbbh(objectid)
            row[3] = row[4]
            cursor.updateRow(row)


def summarize_layer(layer_path):
    count = 0
    total = 0.0
    with arcpy.da.SearchCursor(layer_path, ['SHAPE@AREA']) as cursor:
        for row in cursor:
            count += 1
            total += float(row[0] or 0.0)
    return {'count': count, 'totalArea': total}


def layer_union(engine, layer_path):
    """一层的几何并集（只读）; 层不存在时返回 None。"""
    if layer_path is None:
        return None
    combined = None
    with arcpy.da.SearchCursor(layer_path, ['SHAPE@']) as cursor:
        for row in cursor:
            if row[0] is not None:
                combined = engine.union(combined, row[0])
    return combined


def village_boundary(engine, cjdcq_path):
    """村界**界线**（`CJDCQ` 并集的 boundary）: 口径 §3 的 on_cun 是长度判定。

    给面会让所有贴村界的块都被判成「贴村界」, 必须给线。
    """
    combined = layer_union(engine, cjdcq_path)
    if combined is None:
        return None
    return combined.boundary()


def boundary_union(engine, records, code_field, code_value, name_field, name_value):
    """按（码或名称）取一类要素的并集; 用于永农 `0202` / 生态红线 `0102`。

    码与名称任一命中即算: 成品库里两列必须一致, 但历史成果出现过只对上一列的情形,
    按「或」取不会把该类的边界漏掉。
    """
    combined = None
    for record in records or []:
        code = to_unicode(record.get(code_field)) or u''
        name = to_unicode(record.get(name_field)) or u''
        if code == code_value or name == name_value:
            if record.get('geometry') is not None:
                combined = engine.union(combined, record['geometry'])
    return combined


def clip_mask_union(engine, boundary_records):
    """掩膜 M = 永农 `0202` ∪ 生态红线 `0102`（§9.3）。

    **只有一个来源: 当前副本的 `GKBJ`**（`boundary_records` 必须是**当前**那一份,
    不是源库、也不是运行前的快照）——`040`／`050` 刚补进管控边界的那片永农／红线
    只有算进来, `030` 才扣得到。
    """
    return engine.union(
        boundary_union(engine, boundary_records, 'GKBJLXDM', YONGNONG_CODE,
                       'GKBJLXMC', YONGNONG_NAME),
        boundary_union(engine, boundary_records, 'GKBJLXDM', HONGXIAN_CODE,
                       'GKBJLXMC', HONGXIAN_NAME))


def repair_layer(layer_path, label):
    """D-14: 写库后修几何并记账; 任一越界即 `W3Error`（停下报告, 不静默）。

    顺序不能反: 修复会改面积（实测 +0.0101 m²/处）, 面积字段必须在修复之后重算。
    三条判据（全部满足才继续）:
      1. 要素数不变;
      2. 单条面积变化 <= `REPAIR_MAX_DELTA`;
      3. 全层面积相对变化 <= 1e-8。
    """
    before = {}
    with arcpy.da.SearchCursor(layer_path, ['OID@', 'SHAPE@AREA']) as cursor:
        for oid, area in cursor:
            before[oid] = float(area or 0.0)
    total_before = sum(before.values())
    arcpy.RepairGeometry_management(layer_path, 'DELETE_NULL')
    after = {}
    with arcpy.da.SearchCursor(layer_path, ['OID@', 'SHAPE@AREA']) as cursor:
        for oid, area in cursor:
            after[oid] = float(area or 0.0)
    if len(after) != len(before):
        raise W3Error(u'%s: 几何修复改变了要素数（%d → %d）, 停下报告'
                      % (label, len(before), len(after)))
    changed = 0
    max_delta = 0.0
    for oid, area in before.items():
        delta = abs(after.get(oid, 0.0) - area)
        if delta > 1e-9:
            changed += 1
        if delta > max_delta:
            max_delta = delta
    total_after = sum(after.values())
    if max_delta > REPAIR_MAX_DELTA:
        raise W3Error(u'%s: 单条几何修复改变面积 %.4f m²（上限 %.1f）, 停下报告'
                      % (label, max_delta, REPAIR_MAX_DELTA))
    if total_before > 0:
        relative = abs(total_after - total_before) / total_before
        if relative > 1e-8:
            raise W3Error(u'%s: 几何修复改变全层面积（相对 %.2e）, 停下报告'
                          % (label, relative))
    return {'changed': changed, 'maxDelta': max_delta,
            'totalDelta': total_after - total_before}


def renumber_gkbj_by_objectid(layer_path, village_code, layer_code, ysdm):
    """按装载后 OBJECTID 重编 BSM, 写 YSDM 常量, 并写 MJ = Shape_Area（平方米）。"""
    with arcpy.da.UpdateCursor(
            layer_path, ['OID@', 'BSM', 'YSDM', 'MJ', 'SHAPE@AREA']) as cursor:
        for row in cursor:
            objectid = row[0]
            row[1] = make_bsm(village_code, layer_code, objectid)
            row[2] = ysdm
            row[3] = row[4]
            cursor.updateRow(row)


def ghdltb_w3_signature(layer_path):
    """只读探针: 副本 GHDLTB 是否已按 W3 重编。

    W3 的收尾是「按装载后 OBJECTID 重编 BSM/TBBH」, 其可机检的签名是: 每条 BSM
    都等于 `make_bsm(村码, '31', OBJECTID)`、层内唯一、12 位村码唯一、格式合规、
    全部单部件。未跑过 W3 的源库 GHDLTB 不满足该签名（实测: 源库
    `BSM == make_bsm(oid)` 为假、副本为真）。本探针只读, 不改任何数据。
    """
    probe = {'ok': False, 'count': 0, 'bsmMissing': 0, 'badPattern': 0,
             'notDerived': 0, 'duplicate': 0, 'villagePrefixCount': 0,
             'multipart': 0}
    bsm_field = find_field(layer_path, FIELD_BSM)
    if not bsm_field:
        probe['reason'] = 'NO_BSM_FIELD'
        return probe
    seen = set()
    prefixes = set()
    with arcpy.da.SearchCursor(layer_path, ['OID@', bsm_field, 'SHAPE@']) as cursor:
        for oid, bsm, geom in cursor:
            probe['count'] += 1
            value = to_unicode(bsm)
            if not value:
                probe['bsmMissing'] += 1
                continue
            if not GHDLTB_BSM_PATTERN.match(value):
                probe['badPattern'] += 1
                continue
            prefixes.add(value[:12])
            if value in seen:
                probe['duplicate'] += 1
            seen.add(value)
            if value != make_bsm(value[:12], GHDLTB_LAYER_CODE, oid):
                probe['notDerived'] += 1
            if geom is not None and geom.partCount > 1:
                probe['multipart'] += 1
    probe['villagePrefixCount'] = len(prefixes)
    probe['ok'] = bool(
        probe['count'] and probe['bsmMissing'] == 0 and probe['badPattern'] == 0
        and probe['notDerived'] == 0 and probe['duplicate'] == 0
        and probe['villagePrefixCount'] == 1 and probe['multipart'] == 0)
    return probe


def table_digest(layer_path, include_geometry):
    """一层的全表摘要（字段值 + 可选几何 WKT, 行序无关）。只读。"""
    fields = ghdltb_field_names(layer_path)
    tokens = ['OID@'] + (['SHAPE@'] if include_geometry else []) + list(fields)
    rows = []
    with arcpy.da.SearchCursor(layer_path, tokens) as cursor:
        for row in cursor:
            parts = []
            for value in row:
                if value is not None and hasattr(value, 'WKT'):
                    parts.append(value.WKT)
                else:
                    parts.append(to_unicode(value) or u'')
            rows.append(u'|'.join(parts))
    rows.sort()
    digest = hashlib.sha256()
    digest.update(u'\n'.join(rows).encode('utf-8'))
    return {'count': len(rows), 'sha256': digest.hexdigest()}


def _multipart_count(layer_path):
    count = 0
    with arcpy.da.SearchCursor(layer_path, ['SHAPE@']) as cursor:
        for row in cursor:
            geometry = row[0]
            if geometry is not None and geometry.partCount > 1:
                count += 1
    return count


def class_area_table(before_records, after_records, code_field, name_field,
                     engine):
    """逐类面积增减表（修正前 ↔ 修正后）; 给人看, 也是 SC-15 的对账依据。"""
    groups = {}
    order = []
    for side, records in (('before', before_records), ('after', after_records)):
        for record in records:
            code = to_unicode(record.get(code_field)) or u''
            name = to_unicode(record.get(name_field)) or u''
            key = (code, name)
            if key not in groups:
                groups[key] = {'code': code, 'name': name, 'before': 0.0,
                               'after': 0.0, 'beforeCount': 0, 'afterCount': 0}
                order.append(key)
            groups[key][side] += engine.area(record['geometry'])
            groups[key][side + 'Count'] += 1
    rows = []
    for key in order:
        item = groups[key]
        item['delta'] = item['after'] - item['before']
        rows.append(item)
    return {'groups': rows,
            'totalBefore': sum(item['before'] for item in rows),
            'totalAfter': sum(item['after'] for item in rows)}


# --------------------------------------------------------------------------
# 碎面台账（`碎面处理台账.csv`）的机器读法
#
# 台账是留痕的四件之一，也是 verify 的对账依据（不再重跑 W4 取期望）。
# 列名由 `sliver_rules.LEDGER_COLUMNS` 定义; 台账只记最终态一块一行。
# --------------------------------------------------------------------------
LEDGER_DASH = u'\u2014'
LEDGER_MERGED = u'\u5408\u5e76'      # 合并
LEDGER_KEPT = u'\u4fdd\u7559'        # 保留


# 台账 `面积_m2` 只写 4 位小数（`sliver_rules._new_row` 的 `round(area, 4)`）,
# 量化步长 1e-4、最大舍入误差 5e-5。「面积 + 质心」比对必须把这个半格算进容差,
# 否则几何没变、只是小数位被截断的块也会被判成「台账里没有」。
LEDGER_AREA_DECIMALS = 4
LEDGER_AREA_HALF_UNIT = 0.5 * 10 ** -LEDGER_AREA_DECIMALS


def ledger_value(row, name, aliases=()):
    for candidate in (name,) + tuple(aliases):
        if candidate in row:
            return row.get(candidate)
    return None


def ledger_layer(row):
    return to_unicode(ledger_value(row, u'层')) or u''


def ledger_action(row):
    return to_unicode(ledger_value(row, u'处置')) or u''


def ledger_area(row):
    value = ledger_value(row, u'面积_m2')
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def ledger_centroid(row):
    return to_unicode(ledger_value(row, u'质心')) or LEDGER_DASH


def sc19_detail(engine, source_records, fixed_records, land_records):
    """SC-19（阻断）: 刚性管控区不得被覆盖、不得缩小、不得丢原位置（§4.6）。

    三条判据:

    1. `GKBJ` 里 `0202`／`0102` 的面积**不小于源库**（容差 `1e-6` m² 绝对）——
       整块写留白时 `FIX_BOTH` 的第二步会把图斑范围内的 `0202` 一起挖走并进
       `0400`, 永农面积净减, 这一条抓的就是它;
    2. 逐类别的**原位置**不得丢: `lost = area(源_该类 − 最终_该类)`（同样 1e-6 m²
       绝对容差）。只有第 1 条时, 「把原区挖走、在别处等量补回来」和「0202 与
       0102 原地互换」都能平账过关——面积对得上, 保护区已经挪了地方。这两类都
       按「原位置丢了」红;
    3. 「`GHDLMC=留白用地` 且 `SSBJLX='Z'`」∩ M = 0——留白压到永农／红线上就是
       5101 的形状。M 取**源库与副本两边的并**（任一方的 `0202`／`0102` 都算数）:
       只取副本一侧的话, 「把永农挖掉再写留白」这种改法会让掩膜自己消失, 判据空转。

    第 2 条比的是逐类别几何差, 不是两类的合并掩膜: 互换时合并掩膜一模一样。
    原位置未丢的同类拆合／扩大不因此阻断（拆开的块仍落在源几何内）。

    **阻断只认 ArcGIS 容差精度下的实质几何丢失**（决策 3）: 多边形融合重算会在十几
    公里边界上留下微米级浮点舍入, 账面总面积随之抖动几平方厘米, 而原位置的几何差
    （`difference`）为空。拿账面面积差 `shortfall` 单独判红, 就会把手工同样做得出
    的「结果正确」拦下。故:

    * `moved`（几何原位置丢失）→ `red`, 阻断;
    * `shrunk`（只有账面面积差）→ `unrepresentable`, **只记事实**不判红;
    * 留白压占照旧阻断;
    * 全层面积守恒与逐类对账由按规模缩放的 `SC-05`／`SC-06` 负责, 不在这里重复。

    查的是「有没有覆盖 / 有没有缩小 / 有没有换地方」, 查不出成因, 所以红了就停下
    报告, 不按例外放行。
    """
    detail = {'protected': {}, 'blankOverlap': {}}
    ok = True
    for code, name in ((YONGNONG_CODE, YONGNONG_NAME),
                       (HONGXIAN_CODE, HONGXIAN_NAME)):
        source_geom = boundary_union(engine, source_records, 'GKBJLXDM', code,
                                     'GKBJLXMC', name)
        fixed_geom = boundary_union(engine, fixed_records, 'GKBJLXDM', code,
                                    'GKBJLXMC', name)
        source_area = engine.area(source_geom)
        fixed_area = engine.area(fixed_geom)
        shortfall = source_area - fixed_area
        lost = 0.0
        if source_geom is not None:
            lost = engine.area(engine.difference(source_geom, fixed_geom))
        moved = lost > SC19_AREA_TOLERANCE
        shrunk = shortfall > SC19_AREA_TOLERANCE
        if moved:
            verdict = 'red'
        elif shrunk:
            verdict = 'unrepresentable'
        else:
            verdict = 'ok'
        detail['protected'][code] = {
            'source': source_area, 'fixed': fixed_area,
            'shortfall': shortfall, 'lost': lost,
            'shrunk': shrunk,
            'moved': moved,
            'verdict': verdict,
        }
        ok = ok and not moved
    blank = None
    for record in land_records or []:
        if (to_unicode(record.get('GHDLMC')) != BLANK_NAME
                or to_unicode(record.get('SSBJLX')) != SSBJLX_Z):
            continue
        blank = engine.union(blank, record['geometry'])
    masks = {
        'source': clip_mask_union(engine, source_records),
        'fixed': clip_mask_union(engine, fixed_records),
    }
    overlap = {'source': 0.0, 'fixed': 0.0, 'union': 0.0}
    if blank is not None:
        combined = None
        for side in ('source', 'fixed'):
            if masks[side] is None:
                continue
            overlap[side] = engine.area(engine.intersect(blank, masks[side]))
            combined = engine.union(combined, masks[side])
        overlap['union'] = engine.area(engine.intersect(blank, combined))
    detail['blankOverlap'] = overlap
    ok = ok and overlap['union'] <= SC19_AREA_TOLERANCE
    detail['ok'] = ok
    return detail


def _is_cropland(record):
    """耕地一级类判定（官方三调与规划地类口径）: **只给 SC-11／SC-11b 用**。

    基期回填（D-24）不看这个: 基期是什么就写什么, 不限耕地。故这里用
    `CROPLAND_PREFIX`, 与已作废的 `BASELINE_CROP_PREFIX` 无关。
    """
    code = to_unicode(record.get('GHDLBM')) or u''
    return code.startswith(CROPLAND_PREFIX)


def managed_union(engine, gkbj_records):
    """管控区并集 = 永久基本农田 ∪ 生态保护红线（D-24 第 1 条）。

    与 D-26 的掩膜是**同一个集合**（`clip_mask_union`, 算式只此一份）, 只是用途
    不同: D-24 拿它算「本轮新画上的管控区」, D-26 拿它当写入范围的掩膜。
    """
    return clip_mask_union(engine, gkbj_records)


def r07_classifier(path=None):
    """R07 求值唯一实现（`scripts/r07_classify.py`）, 读不到规则即停下报告。

    `path` 是仓库里的规则 CSV（调用方从 `workflow_rules/` 传绝对路径）——worker 在
    暂存目录里跑, 不能靠"模块旁边就是规则"的默认相对位置。
    """
    module = __import__('r07_classify')
    rules = module.load_rules(path)

    def classify(ghdlmc, yongnong, hongxian, ssbjlx):
        code, name, ssbjlx_out, _rule = module.classify_detailed(
            to_unicode(ghdlmc) or u'', yongnong, hongxian,
            to_unicode(ssbjlx) or u'', rules)
        return code, name, ssbjlx_out
    return classify


def rebuild_boundary_pieces(engine, land_records, old_boundary, classify,
                            tolerance=1e-6):
    """§3.4: `GHDLTB ∩ 旧 GKBJ` 的片格, 逐片用 R07 求类别。

    返回 `(pieces, ssbjlx_writes, derived, derived_gross)`; `ssbjlx_writes` 是 R07 要
    补写 `Z` 的地类记录（`R07-1040` 城镇住宅 → 0400）。

    两个派生面积口径, 条件相同（该片格的 `old_name != name`）但用途不同:
      * `derived` 是**净额** `{类别: ±面积}`: 同类别反向转移会相消。SC-06 的等式
        （修正前 − 修正后 = 台账 + 派生）要的是净额——它是逐类面积的代数变化;
      * `derived_gross` 是**毛额**（一个 float）: 所有「类别变了」的片格面积之和,
        不做任何相消。SC-10 的 `outside` 是「变过区域」的**并集**（毛额口径）,
        拿净额当允许量会被反向转移压小, 结构上必然超标; 片格互不重叠, 故毛额与
        并集同口径。
    三线标识**从旧 `GKBJ` 反推**: 片落在 `0202` 里就是永农、落在 `0102` 里就是红线,
    其余一律「否」; 城镇开发边界由该片的 `SSBJLX='Z'` 直接表达。片的外接矩形先做
    预筛, 再求面交。
    """
    pieces = []
    ssbjlx_writes = []
    seen_land = set()
    derived = {}
    derived_gross = 0.0
    for old in old_boundary:
        old_geometry = old.get('geometry')
        old_fields = old.get('fields') or {}
        old_code = to_unicode(old_fields.get('GKBJLXDM')) or u''
        old_name = to_unicode(old_fields.get('GKBJLXMC')) or u''
        yongnong = u'是' if old_code == YONGNONG_CODE else u'否'
        hongxian = u'是' if old_code == HONGXIAN_CODE else u'否'
        old_extent = engine.extent(old_geometry)
        for land in land_records:
            if not _extent_touch(old_extent, engine.extent(land.get('geometry'))):
                continue
            overlap = engine.intersect(old_geometry, land.get('geometry'))
            if overlap is None or engine.is_empty(overlap):
                continue
            area = engine.area(overlap)
            if area <= tolerance:
                continue
            land_fields = land.get('fields') or {}
            ghdlmc = to_unicode(land_fields.get('GHDLMC')) or u''
            ssbjlx = to_unicode(land_fields.get('SSBJLX')) or u''
            code, name, ssbjlx_out = classify(ghdlmc, yongnong, hongxian, ssbjlx)
            fields = dict(old_fields)
            fields['GKBJLXDM'] = code
            fields['GKBJLXMC'] = name
            pieces.append({'key': to_unicode(old.get('key')) or u'',
                           'geometry': overlap, 'fields': fields})
            if old_name != name:
                derived[old_name] = derived.get(old_name, 0.0) - area
                derived[name] = derived.get(name, 0.0) + area
                derived_gross += area
            if ssbjlx_out and ssbjlx_out != ssbjlx:
                land_fields['SSBJLX'] = ssbjlx_out
                if id(land) not in seen_land:
                    seen_land.add(id(land))
                    ssbjlx_writes.append(land)
    return pieces, ssbjlx_writes, derived, derived_gross


DERIVATION_INCREMENTAL = sliver_rules.DERIVATION_INCREMENTAL
DERIVATION_FULL = sliver_rules.DERIVATION_FULL


def record_field(record, name):
    """同一取法读 v6 记录（字段嵌在 `fields`）与扁平记录（字段在顶层）。

    两处形状都在用: 重建 `GKBJ` 读的是 v6, 自检读的是扁平。取字段的地方统一走这里,
    免得某处按 v6 写、某处按扁平写, 读出一串空值还当成"没有偏差"。
    """
    fields = record.get('fields')
    if isinstance(fields, dict) and name in fields:
        return fields.get(name)
    return record.get(name)


def boundary_category_region(engine, before_records, after_records):
    """两份 `GKBJ` 的**类别差异区**: 逐类别对称差（该类旧几何 vs 新几何）的并集。

    这是"这一段到底改过哪些地方的类别"的几何表达, 与 Δ 分工不同: Δ 按**地类**
    （`GHDLMC`／`SSBJLX`）算, 这里按**管控类别**算。SC-20 要前者比后者, 独立 verify
    的改动区要后者。
    """
    before_by_cat = {}
    after_by_cat = {}
    for record in before_records or []:
        cat = to_unicode(record_field(record, 'GKBJLXMC')) or u''
        before_by_cat[cat] = engine.union(before_by_cat.get(cat),
                                          record.get('geometry'))
    for record in after_records or []:
        cat = to_unicode(record_field(record, 'GKBJLXMC')) or u''
        after_by_cat[cat] = engine.union(after_by_cat.get(cat),
                                         record.get('geometry'))
    region = None
    for cat in set(list(before_by_cat) + list(after_by_cat)):
        before_geometry = before_by_cat.get(cat)
        after_geometry = after_by_cat.get(cat)
        xor = engine.union(engine.difference(before_geometry, after_geometry),
                           engine.difference(after_geometry, before_geometry))
        if xor is None or engine.is_empty(xor):
            continue
        region = engine.union(region, xor)
    return region


def boundary_category_outside(engine, before_records, after_records,
                              change_region, tolerance=1e-6):
    """类别差异区**减掉** `change_region` 之后的面积（SC-20 的判据）。

    剩下的就是"增量派生不该碰却碰了"的面积。容差由调用方按
    `max(absoluteTolerance, 总面积 × 1e-9)` 给。
    """
    region = boundary_category_region(engine, before_records, after_records)
    if change_region is not None and region is not None:
        region = engine.difference(region, change_region)
    return engine.area(region)


# --------------------------------------------------------------------------
# 碎面自检（SC-13／13b／14／17）—— clean 内与 verify 共用同一份
# --------------------------------------------------------------------------
def _centroid_key(engine, geometry):
    try:
        point = geometry.trueCentroid
        return u'%.2f / %.2f' % (float(point.X), float(point.Y))
    except Exception:
        return LEDGER_DASH


def _centroid_xy(text):
    parts = [item.strip() for item in (to_unicode(text) or u'').split(u'/')]
    if len(parts) != 2:
        return None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None


def _find_ledger_row(engine, ledger, layer, geometry, tolerance=1e-3,
                     centroid_tolerance=0.02):
    """按「面积 + 质心」在台账里找对应行（不能用 BSM: dissolve 会重排 OBJECTID）。

    面积容差 = `max(调用方容差, area×1e-6, 台账 4 位小数的半格 5e-5)`。最后一项是
    **口径对齐**而不是放宽判据: 台账写的是 `round(面积, 4)`, 自检拿的是未截断的几何
    面积, 两者最多差 5e-5; 容差小于它时「几何没变」的块也会被判成不在台账里
    （真实库曾因此导致 SC-14 全红）。超出半格的差异仍然判红。
    """
    area = engine.area(geometry)
    text = _centroid_key(engine, geometry)
    point = _centroid_xy(text)
    limit = max(tolerance, area * 1e-6, LEDGER_AREA_HALF_UNIT + 1e-9)
    best = None
    best_delta = None
    for row in ledger or []:
        if ledger_layer(row) != layer:
            continue
        row_area = ledger_area(row)
        if row_area is None:
            continue
        if abs(row_area - area) > limit:
            continue
        row_point = _centroid_xy(ledger_centroid(row))
        if point is not None and row_point is not None:
            if abs(row_point[0] - point[0]) > centroid_tolerance or \
                    abs(row_point[1] - point[1]) > centroid_tolerance:
                continue
        delta = abs(row_area - area)
        if best_delta is None or delta < best_delta:
            best, best_delta = row, delta
    return best


def _ledger_row_matches_geometry(engine, row, geometry):
    """「面积 + 质心」严格匹配之外的**退一步**口径（SC-13b 两个方向共用）。

    保留块吸收邻居后面积会变大, 而台账记的是**吸收前**的面积——面积比对必然对不上,
    但它的质心仍落在最终块内。故不要求面积相等: 只要台账行的质心落在该要素里, 且
    要素面积不小于台账面积（只作下限护栏, 防小要素认领大块）, 就算同一块。
    """
    area = ledger_area(row) or 0.0
    if engine.area(geometry) + 1e-6 < area:
        return False
    point = _centroid_xy(ledger_centroid(row))
    return point is not None and _contains_xy(engine, geometry, point)


def added_managed_union(engine, before_records, after_records):
    """本轮新画上的管控区 = (永农 ∪ 红线)_after − 同_before（D-24 第 1 条）。

    before 取源库（母版）、after 取最终副本; 母版既有的永农／红线不参与。
    """
    managed_before = managed_union(engine, before_records)
    managed_after = managed_union(engine, after_records)
    if managed_after is None:
        return None
    if managed_before is None:
        return managed_after
    return engine.difference(managed_after, managed_before)


def sc16_detail(engine, land_records, added_managed, jqdlttb, tolerance=1e-6):
    """SC-16: 本轮新增管控区内, 规划地类与基期不一致的要素数 = 0。

    `land_records`: 最终层记录; `added_managed`: `added_managed_union` 的结果;
    `jqdlttb`: 基期地类层（`JQDLTB`）路径, 字段缺失时按现有口径取不到基期即不计
    命中。参照固定为母版／基期, **不因人工批准动作改基期**。
    """
    bad = []
    if added_managed is not None and not engine.is_empty(added_managed):
        jq_fields = [name for name in ('JQDLBM', 'JQDLMC')
                     if find_field(jqdlttb, name)]
        jq_pair = read_pair_layer(jqdlttb, jq_fields)
        pair = PairEngine(engine)
        for record in land_records:
            cover = engine.area(engine.intersect(record['geometry'],
                                                 added_managed))
            if cover <= tolerance:
                continue
            base_name, _split = sliver_rules.base(pair, record['geometry'],
                                                  jq_pair)
            current = to_unicode(record.get('GHDLMC')) or u''
            if base_name and base_name != current:
                bad.append({'bsm': to_unicode(record.get('BSM')),
                            'area': round(cover, 4),
                            'base': base_name, 'current': current})
    return {'ok': not bad,
            'addedArea': 0.0 if added_managed is None
            else round(engine.area(added_managed), 4),
            'mismatch': len(bad), 'detail': bad[:20]}


def sc11b_detail(engine, land_records, yongnong_after, tolerance=1e-6):
    """SC-11b: 全层非耕地 ∩ 永农 = 0（阻断）。

    `yongnong_after`: 最终层永农并集（`boundary_union` 取 `0202`）; 非耕地按
    `_is_cropland` 的耕地一级类口径判。与 SC-11 是两件事: SC-11 只看**新增**永农
    内的残留, 本项看整层; 不能互相替代。
    """
    hits = []
    if yongnong_after is not None:
        for record in land_records:
            if _is_cropland(record):
                continue
            overlap = engine.area(engine.intersect(record['geometry'],
                                                   yongnong_after))
            if overlap > tolerance:
                hits.append({'bsm': to_unicode(record.get('BSM')),
                             'area': overlap})
    return {'ok': not hits, 'blocking': True, 'count': len(hits),
            'totalArea': sum(item['area'] for item in hits)}


def _public_item(item):
    """红项的对外形态: 去掉只在进程内有意义的 `recordId`（`id()`）。"""
    if not isinstance(item, dict):
        return item
    return dict((key, value) for key, value in item.items()
                if key != 'recordId')


def _public_items(items):
    return [_public_item(item) for item in items or []]


def sliver_selfcheck(engine, land_records, boundary_records, ledger,
                     tolerance=1e-6, manual_keeps=None, pending_keys=None,
                     derivation=None):
    """SC-13／13b／14／17; S1 增量口径下另出 SC-20。

    `land_records` / `boundary_records` 是**最终层**（已写库、修几何、重编编号后
    重读）的扁平记录; `ledger` 是 `碎面处理台账` 的行。

    `manual_keeps` 是**有效决定集合里**的人工保留（每项 `{'块号','层','geometry',
    'class'}`, 几何是阶段入口的原始块区域）。只有它的兑现部件能让 `SC-13` 的
    `< 1 m²` 块过关——台账 `标记` 里的「人工决定」文字**不再提供资格**（§4.4）。
    clean 与独立 verify 各自按同一份有效集合填这个参数; 没有有效决定时留空,
    `SC-13` 就只认 `R6`。

    `pending_keys` 是**本段待审对象**的集合（`_s1_pending_bsms`: 当前记录的 `id()`
    与唯一的 BSM 串）。给了它只**多记两项分类**
    （`detail['pendingRows']`／`detail['errorRows']`）, 判据与 `ok` 一个字没改: 红还是
    红, 编排侧据此区分「只因为没被处置所以还没满足」与「已执行项漏行／保留失配」
    ——后者照旧失败。不给就与以前完全相同。

    `derivation` 仅供 S1 增量 SC-20: mode、changeRegion、inputBoundary、runSc20。
    """
    pending = set(pending_keys or ())

    def _split(items):
        """按**当前对象**（`recordId`）分待审／真错误（不改判据）。

        只认对象 id: 编号字符串（BSM／`主键`／`块号`）随重编变化, 不拿它当身份
        （见 `_s1_pending_bsms`）。台账行派生的红项（`missing_final`）在构造时已按
        「质心落在哪个待审对象的当前区域」补 `recordId`; 补不上的按**真错误**报出来
        并阻断——不猜归属。返回给外部的明细不带 `recordId`（`id()` 只在本次进程内
        有效）。
        """
        pending_rows = []
        error_rows = []
        for item in items or []:
            item = item or {}
            record_id = item.get('recordId')
            if record_id is not None and record_id in pending:
                pending_rows.append(_public_item(item))
            else:
                error_rows.append(_public_item(item))
        return pending_rows, error_rows

    land_ledger = [row for row in ledger or []
                   if ledger_layer(row) == GHDLTB_LAYER]
    boundary_ledger = [row for row in ledger or []
                       if ledger_layer(row) == GKBJ_LAYER]
    kept_rows = [row for row in land_ledger
                 if ledger_action(row) == LEDGER_KEPT]

    # 人工保留的兑现部件（§4.4 资格）: 按层各判一次, `id(record)` → 块号。
    # 判据在 `sliver_rules.manual_keep_parts`, 与 `assert_execution`／独立 verify 共用。
    keep_parts = {}
    keeps = list(manual_keeps or [])
    for layer_label, records, class_field in (
            (GHDLTB_LAYER, land_records, 'GHDLMC'),
            (GKBJ_LAYER, boundary_records, 'GKBJLXMC')):
        layer_keeps = [item for item in keeps if item.get(u'层') == layer_label]
        if not layer_keeps:
            continue
        covered, _problems = sliver_rules.manual_keep_parts(
            engine, records, layer_keeps, class_field)
        keep_parts.update(covered)

    # ---- SC-13: GHDLTB 层所有 < 1 m² 都必须是「保留」, 且规则=R6 或它的兑现部件
    #      来自**有效决定集合**里的人工保留。< 1 m² 是无条件合并义务（业务规则）,
    #      唯一例外是碎面自身即三线（R6）与人工保留。
    #      台账 `标记` 里的「人工决定」是留痕, 不是授权: 改台账文字不能让人工保留
    #      过关, 只有 plan／决定文件绑定出的有效集合 + 几何兑现能。
    small_land = []
    sc13_bad = []
    for record in land_records:
        area = engine.area(record['geometry'])
        if area >= TINY_AREA:
            continue
        row = _find_ledger_row(engine, land_ledger, GHDLTB_LAYER,
                              record['geometry'], tolerance)
        rule = to_unicode(ledger_value(row, u'规则')) if row else u''
        if row is None or ledger_action(row) != LEDGER_KEPT or \
                (rule != u'R6' and id(record) not in keep_parts):
            sc13_bad.append({'bsm': to_unicode(record.get('BSM')),
                             'area': round(area, 4),
                             'rule': rule or LEDGER_DASH,
                             'recordId': id(record)})
        small_land.append(area)
    detail13 = {'count': len(small_land), 'bad': _public_items(sc13_bad),
                'manualKeepParts': len(keep_parts)}
    if pending:
        pending13, errors13 = _split(sc13_bad)
        detail13['pendingRows'] = pending13
        detail13['errorRows'] = errors13

    # ---- SC-13b: 最终层 < 16 ↔ 台账「处置=保留」双向一一对应 ----
    # 正向: 最终层每一块 < 16 都要在「保留」行里有对应。**先按「面积 + 质心」严格
    # 匹配, 匹配不到再退到与反向分支同一口径**（`_ledger_row_matches_geometry`）
    # ——保留块吸收了邻居、仍 < 16 m² 时台账记的是吸收前的面积, 只按面积严格匹配会
    # 把它误判成「台账里没有」而误红。
    # 一一对应: 一条台账行只能认领一个要素（`used` 两个方向共用）。
    final_small = [record for record in land_records
                   if engine.area(record['geometry']) < SLIVER_MAX_AREA]
    unmatched_final = []
    used = set()
    for record in final_small:
        candidates = [row for row in kept_rows if id(row) not in used]
        row = _find_ledger_row(engine, candidates, GHDLTB_LAYER,
                              record['geometry'], tolerance)
        if row is None:
            for candidate in candidates:
                if _ledger_row_matches_geometry(engine, candidate,
                                                record['geometry']):
                    row = candidate
                    break
        if row is None:
            unmatched_final.append({'bsm': to_unicode(record.get('BSM')),
                                    'area': round(engine.area(record['geometry']), 4),
                                    'recordId': id(record)})
        else:
            used.add(id(row))
    missing_final = []
    for row in kept_rows:
        if id(row) in used:
            continue
        # 反向: 台账判保留的块可能因吸收邻居而长大, 面积比对不能要求相等——
        # 只要它的质心还落在最终层的某个要素里, 就算「还在层里」（同一口径）。
        found = False
        for record in land_records:
            if _ledger_row_matches_geometry(engine, row, record['geometry']):
                found = True
                break
        if not found:
            # 来自台账而非记录, 没有对象 id, 也不会是待审: 上面这一圈用的就是
            # 「质心落在某个最终记录里」这一判据, 它对**待审对象**同样成立——质心连
            # 待审块都落不进去, 说明这块已经不在层里（被并走／被改）, 不是「还没轮到」。
            # 所以这里不补 `recordId`, 由 `_split` 按真错误报出来并阻断。
            # 曾经按 `主键` 字符串判待审: 写库重编后旧主键可能正是另一块的当前 BSM,
            # 那会把那块的漏行降级成待审。
            missing_final.append({'bsm': to_unicode(ledger_value(row, u'主键')),
                                  'area': ledger_area(row) or 0.0})
    detail13b = {'layerSmall': len(final_small), 'keptRows': len(kept_rows),
                 'unmatchedInLayer': len(unmatched_final),
                 'unmatchedInLedger': len(missing_final),
                 'unmatchedInLayerDetail': _public_items(unmatched_final[:20]),
                 'unmatchedInLedgerDetail': _public_items(missing_final[:20])}
    if pending:
        pending_final, errors_final = _split(unmatched_final)
        pending_missing, errors_missing = _split(missing_final)
        detail13b['pendingRows'] = pending_final + pending_missing
        detail13b['errorRows'] = errors_final + errors_missing

    # ---- SC-14: GKBJ 层 < 16 每块都在台账, 且有依据与处置 ----
    listing = []
    sc14_bad = []
    for record in boundary_records:
        area = engine.area(record['geometry'])
        if area >= SLIVER_MAX_AREA:
            continue
        row = _find_ledger_row(engine, boundary_ledger, GKBJ_LAYER,
                              record['geometry'], tolerance)
        basis = to_unicode(ledger_value(row, u'依据')) if row else u''
        action = ledger_action(row) if row else u''
        rule = to_unicode(ledger_value(row, u'规则')) if row else u''
        if row is None or not basis or not action or basis == LEDGER_DASH:
            sc14_bad.append({'bsm': to_unicode(record.get('BSM')),
                             'area': round(area, 4), 'rule': rule or LEDGER_DASH,
                             'basis': basis or u'', 'action': action,
                             'recordId': id(record)})
        listing.append({'layer': GKBJ_LAYER,
                        'bsm': to_unicode(record.get('BSM')),
                        'area': round(area, 4), 'rule': rule or LEDGER_DASH,
                        'basis': basis or LEDGER_DASH,
                        'action': action or LEDGER_DASH})
    for record in land_records:
        area = engine.area(record['geometry'])
        if area >= SLIVER_MAX_AREA:
            continue
        row = _find_ledger_row(engine, land_ledger, GHDLTB_LAYER,
                              record['geometry'], tolerance)
        listing.append({'layer': GHDLTB_LAYER,
                        'bsm': to_unicode(record.get('BSM')),
                        'area': round(area, 4),
                        'rule': to_unicode(ledger_value(row, u'规则')) if row else LEDGER_DASH,
                        'basis': to_unicode(ledger_value(row, u'依据')) if row else LEDGER_DASH,
                        'action': ledger_action(row) if row else LEDGER_DASH})
    detail14 = {'count': len(listing), 'bad': _public_items(sc14_bad),
                'items': listing}
    if pending:
        # 与 SC-13／13b 同一份分类: 只看「这块在本段待审清单里吗」, 不改 `ok`。
        # S2 的待审（顺延块／本轮无整块邻居）在台账里必然没有依据与处置, 拿不出这个
        # 分类就只能把「还没轮到」说成「台账漏行」——那会把正常待审逼成假失败。
        pending14, errors14 = _split(sc14_bad)
        detail14['pendingRows'] = pending14
        detail14['errorRows'] = errors14

    # ---- SC-17: GKBJ 层 < 1 m² 合计面积 ≤ 1 m²（只作账, 不阻断） ----
    tiny_sum = 0.0
    tiny_count = 0
    for record in boundary_records:
        area = engine.area(record['geometry'])
        if area < TINY_AREA:
            tiny_sum += area
            tiny_count += 1

    checks = {
        'SC-13': {'ok': not sc13_bad, 'blocking': True, 'detail': detail13},
        'SC-13b': {'ok': not unmatched_final and not missing_final,
                   'blocking': True, 'detail': detail13b},
        'SC-14': {'ok': not sc14_bad, 'blocking': True, 'detail': detail14},
        'SC-17': {'ok': tiny_sum <= 1.0, 'blocking': False,
                  'tiny': tiny_count, 'totalArea': round(tiny_sum, 4)},
    }
    derivation = derivation or {}
    derivation_mode = derivation.get('mode') or DERIVATION_FULL
    change_region = derivation.get('changeRegion')
    if derivation_mode == DERIVATION_INCREMENTAL:
        # SC-20: 增量派生**不许**改 Δ 以外的类别（写前闸门, 只 S1 跑）。
        if derivation.get('runSc20') and derivation.get('inputBoundary'):
            outside = boundary_category_outside(
                engine, derivation['inputBoundary'], boundary_records,
                change_region, tolerance)
            total = 0.0
            for record in boundary_records:
                total += engine.area(record.get('geometry'))
            allowed = max(tolerance, total * 1e-9)
            checks['SC-20'] = {
                'ok': outside <= allowed, 'blocking': True,
                'detail': {'outsideChangedArea': round(outside, 4),
                           'allowance': round(allowed, 6),
                           'derivationMode': derivation_mode,
                           'note': u'增量派生: GKBJ 的类别差异区减掉 Δ 之后必须为 0'}}
    return checks


def _contains_xy(engine, geometry, point):
    try:
        probe = arcpy.Point(point[0], point[1])
        return bool(geometry.contains(probe))
    except Exception:
        return False


def verify_manual_keeps(engine, entries, land_records, boundary_records):
    """verify 侧的人工保留资格（§4.4）: 只从**有效决定集合**来, 不看台账文字。

    `entries` 是 py3 侧按 plan + 决定文件重建的有效集合里的「保留」, 每项带
    `{'块号','层','类别','geometry'}`; geometry 是 plan `blocks[].geometry` 的
    payload（plan 全哈希已在 py3 核过）。几何**不从最终库反推**: 最终部件已经吸收过
    邻居, 拿它当原始块会自证正确。

    返回 `(keeps, check)`: `keeps` 喂给 `sliver_selfcheck`（SC-13 资格）与 SC-09 的
    跨轮跳过; `check` 是自检项 `保留兑现`——用**同一份** `manual_keep_parts` 判
    「原始区域完整落在同类别唯一部件里」, 与 clean 的写后断言同源。
    """
    keeps = []
    problems = []
    decoder = None
    for item in entries or []:
        label = to_unicode(item.get(u'块号')) or u''
        layer = to_unicode(item.get(u'层')) or u''
        payload = item.get('geometry')
        if not payload:
            problems.append({'code': 'MANUAL_KEEP_NO_GEOMETRY', u'块号': label,
                             'detail': u'块 %s 的 plan 没有几何 payload, 无法核这一条'
                                       u'人工保留（重出 plan）' % label})
            continue
        try:
            if decoder is None:
                decoder = review_geometry.ArcPyEngine()
            geometry = decoder.decode(payload)
        except Exception as exc:
            problems.append({'code': 'MANUAL_KEEP_NO_GEOMETRY', u'块号': label,
                             'detail': u'块 %s 的几何 payload 还原失败（%s）: 这份 plan '
                                       u'支撑不了保留兑现核对'
                                       % (label, to_unicode(exc))})
            continue
        keeps.append({u'块号': label, u'层': layer, 'geometry': geometry,
                      'class': to_unicode(item.get(u'类别')) or u''})

    for layer_label, records, class_field in (
            (GHDLTB_LAYER, land_records, 'GHDLMC'),
            (GKBJ_LAYER, boundary_records, 'GKBJLXMC')):
        layer_keeps = [item for item in keeps if item.get(u'层') == layer_label]
        if not layer_keeps:
            continue
        _covered, layer_problems = sliver_rules.manual_keep_parts(
            engine, records, layer_keeps, class_field)
        problems.extend(layer_problems)

    return keeps, {'ok': not problems, 'blocking': True,
                   'detail': {'checked': len(keeps), 'problems': problems[:20],
                              'count': len(problems)}}


def json_safe(value):
    """把结果载荷规整成「能安全写进 UTF-8 JSON」的形态。

    为什么需要: 载荷里混进 py2 的**字节串**（`str`）时, `codecs` 的 UTF-8 流写
    会先按 ASCII 解码那个 chunk, 撞上 0xE5 一类字节就抛 `UnicodeDecodeError`。
    原生两段式实测曾撞在这上面: `reask` 里一条重问明细是字节串,
    `json.dump` 写到一半抛错, 结果文件只剩半截 JSON; py3 读不了, 只能判
    `WORKER_BAD_JSON`, 把「业务重问该退 4」盖成「不知道写没写, 退 3」。

    字节串按 UTF-8 解码（失败则替换）, 这是本仓库所有跨进程文本的约定编码。
    """
    if isinstance(value, dict):
        return dict((json_safe(key), json_safe(item))
                    for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, bytes):
        try:
            return value.decode('utf-8')
        except Exception:
            return value.decode('utf-8', 'replace')
    return value


def write_result(path, payload):
    """原子写结果 JSON: 先写同目录临时文件, 再 `os.replace` 顶替。

    非原子写会把「序列化到一半失败」留成半截 JSON, 上层就只能看到「坏 JSON」——
    那一步丢掉的恰恰是「这一轮到底做了什么」。所以: 序列化在内存里完成, 落盘要么
    整份出现, 要么完全不动。
    """
    text = json.dumps(json_safe(payload), ensure_ascii=False, indent=1,
                      default=str)
    temp = path + '.tmp'
    with codecs.open(temp, 'w', 'utf-8') as stream:
        stream.write(text)
    # py2.7（ArcGIS 10.8）没有 `os.replace`, 它在 3.3 才进标准库; Windows 的
    # `os.rename` 又不覆盖已存在的目标。两段都只碰这一轮的暂存结果文件。
    if hasattr(os, 'replace'):
        os.replace(temp, path)
    else:
        if os.path.exists(path):
            os.remove(path)
        os.rename(temp, path)
