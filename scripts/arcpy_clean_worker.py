#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 py2.7 / Python 3 双兼容公开 clean 空间执行 worker。

仅负责独立碎面处理（`mode == 'clean'`）的五项操作：
  * `landuse-plan` / `landuse-apply`（S1 地类段计划、审批后落库与 GKBJ 派生）；
  * `boundary-plan` / `boundary-apply`（S2 管控段计划、审批后落库与 SC-09/SC-15/SC-17）；
  * `boundary-verify`（独立终态复核与保留例外对齐）。

本模块持有单份写入事实状态 `WRITE_FACTS` / `write_facts()`（正常与异常路径同读一处），
不探测、不导入、不分发任何私有修正脚本或模式；共享空间原语与核验由
`arcpy_spatial_ops` 提供。
"""
import codecs
import json
import os
import shutil
import sys
import tempfile
import traceback

import arcpy

import sliver_rules
import sliver_plan
import geometry_identity
from arcpy_spatial_ops import (  # noqa: E402
    GHDLTB_LAYER, GHDLTB_LAYER_CODE, VILLAGE_CODE_12, GKBJ_LAYER,
    GKBJ_LAYER_CODE, SLIVER_MAX_AREA, TINY_AREA, YONGNONG_CODE,
    YONGNONG_NAME, HONGXIAN_CODE, HONGXIAN_NAME, WorkerError, to_unicode,
    feature_class_path, find_field, W3Error, derive_village_code,
    _extent_touch, ArcpyW3Engine, PairEngine, read_pair_layer,
    sanxian_polygons, ghdltb_field_names, read_layer_records,
    write_ghdltb_records, renumber_by_objectid, summarize_layer,
    village_boundary, boundary_union, repair_layer,
    renumber_gkbj_by_objectid, ghdltb_w3_signature, table_digest,
    _multipart_count, class_area_table, LEDGER_MERGED, LEDGER_AREA_HALF_UNIT,
    ledger_value, ledger_layer, ledger_action, ledger_area, ledger_centroid,
    sc19_detail, r07_classifier, rebuild_boundary_pieces,
    DERIVATION_INCREMENTAL, DERIVATION_FULL, record_field, _centroid_key,
    _centroid_xy, _ledger_row_matches_geometry, added_managed_union,
    sc16_detail, sc11b_detail, sliver_selfcheck, verify_manual_keeps,
    write_result,
)


# 写入事实的**作用域外留痕**（A2）。`run_clean` 的 `result` 是局部变量: 顶层
# `except` 换一个函数也找不回它, 于是「已经动过库」这件事会被丢掉, py3 侧只能报
# 「没写」——人就会以为可以原地补答重跑。这里在**进入第一个业务写调用之前**置位,
# 让 `main` 的兜底也能交出真实写阶段。
WRITE_FACTS = {'started': False, 'completed': False, 'mode': None}


def write_facts():
    """把作用域外留痕摊成结果字段（给顶层兜底与 py3 的三态判定用）。"""
    started = bool(WRITE_FACTS.get('started'))
    completed = bool(WRITE_FACTS.get('completed'))
    return {'mode': WRITE_FACTS.get('mode') or 'clean',
            'written': completed,
            'writeStarted': started,
            'writeInterrupted': bool(started and not completed)}


def copy_write_target(write_db, job):
    """把**实际目标**按字节复制一份, 返回副本的库路径（§2.4 的写后复核）。

    写后不能直接以 ArcPy 打开实际目标: `SelectLayerByAttribute` 一类操作会改它的
    字节, 「只读打开」不成立。所以复制一份到暂存目录, 复核读副本; 副本不参与发布,
    也不替代目标。
    """
    result_dir = os.path.dirname(job.get('result') or '')
    staging = os.path.join(result_dir or tempfile.gettempdir(),
                           'post_write.mdb')
    if os.path.exists(staging):
        try:
            os.remove(staging)
        except OSError:
            pass
    shutil.copyfile(write_db, staging)
    return staging


def pair_records_to_flat(records):
    """v6 记录 → 写库用的扁平记录（字段在顶层, 几何在 `geometry`）。"""
    flat = []
    for record in records:
        item = dict(record.get('fields') or {})
        item['geometry'] = record.get('geometry')
        flat.append(item)
    return flat


DERIVATION_MODES = sliver_rules.DERIVATION_MODES


# 缺参数时**不写 plan、不写库**, 只把两种模式的影响事实交回, 由人选定后重出 plan。
DERIVATION_MODE_REQUIRED = 'DERIVATION_MODE_REQUIRED'


def land_class_key(record):
    """地类口径键 `(GHDLMC, SSBJLX)`: Δ 按这两个值判, 不看台账文字。"""
    return (to_unicode(record_field(record, 'GHDLMC')) or u'',
            to_unicode(record_field(record, 'SSBJLX')) or u'')


def land_change_region(engine, land_before, land_after, tolerance=1e-6):
    """地类改动区 Δ = 同一位置 `(GHDLMC, SSBJLX)` 不同的区域（按几何算）。

    `land_before` 是 S1 输入的地类层, `land_after` 是地类规则跑完（`clean_pair`）之后
    的结果。逐「后—前」重叠求交: 两个键不同才把交集并进 Δ; 键相同的交集不算改动
    （同类别碎面并进邻居也是"没变"）。

    返回值为 `None` 表示 Δ 为空（没有任何位置改了地类）。
    """
    region = None
    before_items = [(record, engine.extent(record.get('geometry')))
                    for record in land_before or []]
    for after in land_after or []:
        after_geometry = after.get('geometry')
        if after_geometry is None:
            continue
        after_key = land_class_key(after)
        after_extent = engine.extent(after_geometry)
        for before, before_extent in before_items:
            if not _extent_touch(after_extent, before_extent):
                continue
            if land_class_key(before) == after_key:
                continue
            overlap = engine.intersect(after_geometry, before.get('geometry'))
            if overlap is None or engine.is_empty(overlap):
                continue
            if engine.area(overlap) <= tolerance:
                continue
            region = engine.union(region, overlap)
    return region


def _r07_piece(engine, geometry, area, land_records, yongnong_union,
               hongxian_union, classify, tolerance=1e-6):
    """片格落在哪块地类上 → `(code, name, ssbjlx_out, land)`; 无地类时返回 None。

    与 `rebuild_boundary_pieces` 同一条求值路径: 三线标识**从旧 GKBJ 反推**（由调用
    方按旧类别给 yongnong／hongxian 与否决, 这里用并集判 50% 覆盖), 城镇开发边界由
    `SSBJLX='Z'` 表达。抽出来的目的只有一个: 自检与重建用同一份"R07 怎么说"。
    """
    land = _dominant_land(engine, geometry, land_records)
    if land is None:
        return None
    yongnong = u'是' if yongnong_union is not None and \
        engine.area(engine.intersect(geometry, yongnong_union)) >= 0.5 * area \
        else u'否'
    hongxian = u'是' if hongxian_union is not None and \
        engine.area(engine.intersect(geometry, hongxian_union)) >= 0.5 * area \
        else u'否'
    code, name, ssbjlx_out = classify(
        to_unicode(record_field(land, 'GHDLMC')) or u'', yongnong, hongxian,
        to_unicode(record_field(land, 'SSBJLX')) or u'')
    return code, name, ssbjlx_out, land


def _incremental_pieces(engine, land_records, old_boundary, classify,
                        change_region, tolerance=1e-6):
    """增量派生的片格: Δ 内按 R07 求值, Δ 外**沿用旧 GKBJ 的类别与几何**。

    返回形状与 `rebuild_boundary_pieces` 相同。两点与整体重算不同:

    * 区外的片只带旧字段、不参与 `derived`／`derived_gross`（类别没被改过）;
    * `R07-1040` 的 `SSBJLX` 补写只来自**区内被求值过**的地类要素（D5: 增量模式下
      不设特例, 区内照 R07 原样求值, 区外不求值也就不补写）。
    """
    pieces = []
    ssbjlx_writes = []
    seen_land = set()
    derived = {}
    derived_gross = 0.0
    for old in old_boundary:
        old_geometry = old.get('geometry')
        if old_geometry is None:
            continue
        old_fields = old.get('fields') or {}
        old_key = to_unicode(old.get('key')) or u''
        old_code = to_unicode(old_fields.get('GKBJLXDM')) or u''
        old_name = to_unicode(old_fields.get('GKBJLXMC')) or u''
        # 三线标识从旧 GKBJ 反推（与整体重算同一条口径）: 该旧要素整块是哪一类。
        yongnong = u'是' if old_code == YONGNONG_CODE else u'否'
        hongxian = u'是' if old_code == HONGXIAN_CODE else u'否'
        inside = None
        if change_region is not None:
            inside = engine.intersect(old_geometry, change_region)
            if inside is not None and engine.is_empty(inside):
                inside = None
        outside = old_geometry
        if inside is not None:
            outside = engine.difference(old_geometry, inside)
        if outside is not None and not engine.is_empty(outside) and \
                engine.area(outside) > tolerance:
            # 区外: 类别与几何都不动。旧字段整份带过去（BSM／YSDM／BZ 等原样）。
            pieces.append({'key': old_key, 'geometry': outside,
                           'fields': dict(old_fields)})
        if inside is None:
            continue
        for land in land_records:
            overlap = engine.intersect(inside, land.get('geometry'))
            if overlap is None or engine.is_empty(overlap):
                continue
            area = engine.area(overlap)
            if area <= tolerance:
                continue
            land_fields = land.get('fields') or {}
            ghdlmc = to_unicode(land_fields.get('GHDLMC')) or u''
            ssbjlx = to_unicode(land_fields.get('SSBJLX')) or u''
            code, name, ssbjlx_out = classify(ghdlmc, yongnong, hongxian,
                                             ssbjlx)
            fields = dict(old_fields)
            fields['GKBJLXDM'] = code
            fields['GKBJLXMC'] = name
            pieces.append({'key': old_key, 'geometry': overlap,
                           'fields': fields})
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


def derive_boundary_pieces(engine, land_records, old_boundary, classify,
                           mode=DERIVATION_FULL, change_region=None,
                           tolerance=1e-6):
    """按派生模式出片格; 返回形状与 `rebuild_boundary_pieces` 相同。

    `full` **原样复用** `rebuild_boundary_pieces`——整体重算的输出是回归底线, 不让它
    经过第二份实现。`incremental` 走 `_incremental_pieces`。
    """
    if mode == DERIVATION_FULL:
        return rebuild_boundary_pieces(engine, land_records, old_boundary,
                                       classify, tolerance)
    if mode != DERIVATION_INCREMENTAL:
        raise ValueError(u'派生模式不可识别: %r（只认 %s）'
                         % (mode, u'／'.join(DERIVATION_MODES)))
    return _incremental_pieces(engine, land_records, old_boundary, classify,
                               change_region, tolerance)


def rewrite_counts(engine, land_records, old_boundary, classify,
                   change_region=None, tolerance=1e-6):
    """两种模式下「类别会变的片数」——**只记条数的事实**, 不写库、不出几何。

    `full` 数每一个 `GKBJ ∩ GHDLTB` 片格里 R07 结果与旧类别不同的; `incremental`
    只数落在 Δ 内的那些（区外不重算, 类别自然不变）。两个数一起给, 人才能比较两种
    模式各自会动多少片——这是 §0.2 D1 要 agent 带去和用户确认的影响事实。
    """
    full_rewrites = 0
    incremental_rewrites = 0
    for old in old_boundary or []:
        old_geometry = old.get('geometry')
        if old_geometry is None:
            continue
        old_fields = old.get('fields') or {}
        old_code = to_unicode(old_fields.get('GKBJLXDM')) or u''
        old_name = to_unicode(old_fields.get('GKBJLXMC')) or u''
        old_extent = engine.extent(old_geometry)
        for land in land_records or []:
            if not _extent_touch(old_extent,
                                 engine.extent(land.get('geometry'))):
                continue
            overlap = engine.intersect(old_geometry, land.get('geometry'))
            if overlap is None or engine.is_empty(overlap):
                continue
            area = engine.area(overlap)
            if area <= tolerance:
                continue
            land_fields = land.get('fields') or {}
            code, name, _ssbjlx_out = classify(
                to_unicode(land_fields.get('GHDLMC')) or u'',
                u'是' if old_code == YONGNONG_CODE else u'否',
                u'是' if old_code == HONGXIAN_CODE else u'否',
                to_unicode(land_fields.get('SSBJLX')) or u'')
            if name == old_name:
                continue
            full_rewrites += 1
            if change_region is None:
                # Δ 为空: 增量模式下没有任何位置需要重算, 一片都不会改。
                continue
            inside = engine.intersect(overlap, change_region)
            if inside is not None and not engine.is_empty(inside) and \
                    engine.area(inside) > tolerance:
                incremental_rewrites += 1
    return {'fullRewrites': full_rewrites,
            'incrementalRewrites': incremental_rewrites}


def inherited_deviations(engine, land_records, boundary_records, classify,
                         tolerance=1e-6):
    """`GKBJ` 中类别与 R07 派生值不一致的要素数（主导地类近似, 仅供选模式参考）。

    `land_records` 与 `boundary_records` 都取 S1 输入态; 本次归并后的地类不参与
    这个基数, 避免把本次新产生的变化说成输入本有的偏离。
    """
    yongnong_union = boundary_union(engine, boundary_records, 'GKBJLXDM',
                                    YONGNONG_CODE, 'GKBJLXMC', YONGNONG_NAME)
    hongxian_union = boundary_union(engine, boundary_records, 'GKBJLXDM',
                                    HONGXIAN_CODE, 'GKBJLXMC', HONGXIAN_NAME)
    count = 0
    for record in boundary_records or []:
        geometry = record.get('geometry')
        if geometry is None:
            continue
        area = engine.area(geometry)
        if area <= 0:
            continue
        judged = _r07_piece(engine, geometry, area, land_records,
                            yongnong_union, hongxian_union, classify, tolerance)
        if judged is None:
            continue
        expected_code = judged[0]
        actual = to_unicode(record_field(record, 'GKBJLXDM')) or u''
        if actual != expected_code:
            count += 1
    return count


# 自检项的**按模式**清单: 增量口径多出 SC-20（S1 写前闸门）。
S1_CHECK_NAMES = ('SC-13', 'SC-13b', 'SC-20')


def derivation_context(mode, change_region=None, input_boundary=None,
                       input_label=None, run_sc20=False):
    """`sliver_selfcheck` 的派生模式口径（一处组装, 免得各调用点各写一套键）。"""
    return {'mode': mode or DERIVATION_FULL,
            'changeRegion': change_region,
            'inputBoundary': input_boundary,
            'inputLabel': input_label or u'本段输入 GKBJ',
            'runSc20': bool(run_sc20)}


def _dominant_land(engine, geometry, land_records):
    """片格落在哪块地类上（面交面积最大者）; 仅用于选模式时的 R07 影响估算。"""
    best = None
    best_area = 0.0
    for record in land_records:
        cover = engine.area(engine.intersect(geometry, record.get('geometry')))
        if cover > best_area:
            best, best_area = record, cover
    if best_area <= 0:
        return None
    return best


def manual_keep_entries(overrides, entry_stats):
    """有效决定集合里的「保留」+ 阶段入口的原始几何／类别（§4.4）。

    `overrides` 是本批**有效决定集合**（三源并集, 已在 py3 侧校验过）, `entry_stats`
    是 `{层: clean_pair 的 stats}`——原始块的几何只有那里有, 融合后长出来的部件不能
    拿来跟自己比。

    取不到入口几何（块号在阶段入口不存在）时不在这里补造, 也不静默跳过: 该块仍留在
    集合里, 由 `assert_execution` 报 `EXEC_BLOCK_MISSING`。判据层只认「集合里有,
    几何也拿得到」的保留。
    """
    keeps = []
    for layer_label, stats in entry_stats:
        geometry = (stats or {}).get('entryGeometry') or {}
        meta = (stats or {}).get('entryMeta') or {}
        identity_of = (stats or {}).get('entryIdentity') or {}
        for row in overrides or []:
            layer = to_unicode(ledger_value(row, u'层')) or u''
            if layer_label not in layer.upper():
                continue
            if (to_unicode(ledger_value(row, u'决定')) or u'') != \
                    sliver_rules.OVERRIDE_KEEP:
                continue
            label = to_unicode(ledger_value(row, u'块号')) or u''
            identity = identity_of.get(label)
            if not label or not identity:
                continue
            keeps.append({u'块号': label, u'层': layer_label,
                          'geometry': geometry.get(identity),
                          'class': (meta.get(identity) or {}).get('class')})
    return keeps


def _plan_blocks(blocks, ledger, review, tolerance=1e-6):
    """把阶段入口块表 + 判定结果拼成 plan 的 `blocks[]`（§4.10）。

    每个块补三样东西:

    * `auto` —— 自动规则／处置／建议目标（目标按候选号给; 台账「并入对象」是人读串,
      取其主键前缀再对候选）。规则码、解释、推荐目标**不进身份**（D7）。
    * `required` —— 归并后仍要人回答的块（待裁决清单里的块号）, 附原因。
    * 候选的 `willBeMergedFirst` —— 该候选本身也是 `< 16 m²` 的块,且在它之前会被处理
      （面积、主键升序）。**只是提示**, 不替代运行时 `TARGET_GONE` 核对。
    """
    rows = {}
    for row in ledger or []:
        label = to_unicode(row.get(u'块号')) or u''
        if label and label not in rows:
            rows[label] = row
    required = {}
    for item in review or []:
        label = to_unicode(item.get(u'块号')) or u''
        if label:
            required[label] = to_unicode(item.get(u'说明')) or u'待人工裁决'
    out = []
    for block in blocks or []:
        label = block.get('id')
        row = rows.get(label) or {}
        target_key = u''
        text = to_unicode(row.get(u'并入对象')) or u''
        if text and text != sliver_rules.DASH:
            target_key = text.split(u' ')[0]
        candidates = []
        for candidate in block.get('candidates') or []:
            item = dict(candidate)
            item['willBeMergedFirst'] = bool(
                (item.get('area') or 0.0) < sliver_rules.SLIVER_MAX and
                ((item.get('area') or 0.0), _text_of(item.get('key'))) <
                ((block.get('area') or 0.0), _text_of(block.get('key'))))
            candidates.append(item)
        target_label = None
        # §3.2: 只有 key **唯一命中**一个候选时才给自动目标。管控层片格会沿用源面
        # BSM, 同一个 BSM 可能对应两个身份——那时「先取第一个」就是给误选结果补一个
        # 说法, 宁可留空让人自己填。
        hit = sliver_plan.unique_candidate_by_key(candidates, target_key)
        target_label = hit.get('id') if hit else None
        out.append({
            'id': label,
            'layer': block.get('layer'),
            'key': block.get('key'),
            'identity': block.get('identity'),
            'stage': u'clean入口',
            'oldId': label if block.get('reused') else None,
            'coarse': {'area': block.get('area'),
                       'centroid': block.get('centroid'),
                       'own': block.get('own')},
            # §4.10 `blocks[].geometry`: 独立 verify 另进程核保留兑现要还原它。
            'geometry': block.get('geometry'),
            'auto': {'rule': to_unicode(row.get(u'规则')) or u'',
                     'action': to_unicode(row.get(u'处置')) or u'',
                     'target': target_label,
                     'targetKey': target_key or None,
                     'reason': to_unicode(row.get(u'理由')) or u''},
            'required': label in required,
            'requiredWhy': required.get(label, u''),
            'candidates': candidates,
            # 跨三线并入提示（现行口径）: 由 `sliver_rules`
            # 在判定时打在地类层块上, 这里原样透出供审批台标红; 没有就是 `None`。
            # 它不是判据: 不进 `auto`、不进 `required`, 也不参与任何自检。
            'sanxianHint': block.get('sanxianHint'),
        })
    return out


def _text_of(value):
    return to_unicode(value) or u''


def assert_execution(engine, final_records, decisions, entry_geometry, entry_meta,
                     entry_identity, class_field, tolerance=1e-6):
    """§4.8 的执行断言: 答复到底兑现了没有——用几何说, 不用台账记号说。

    * **保留**: 原始块的全部区域完整落在**同类别**的唯一最终部件里。允许它吸收邻居
      长大, 不要求最终面积／边界不变; 但原区域一块都不许少、类别不许变。
    * **并入**: 原始源块与**指定目标**的原始贡献完整落在**同一个**唯一最终部件里,
      且该部件的类别等于指定目标的类别（A→B 后 B→C 沿真实链追到 C 也算成功,
      因为 C 的部件同时盖住了 A 的原区域和 B 的原区域）。

    覆盖一律按差集面积判（`sliver_rules._covered_by`）: `area(块) − area(块∩部件)`
    不超过 `sliver_rules.coverage_limit` —— 绝对 `1e-6 m²` 再加按该块周长折算的
    坐标精度项, 不是一刀切的常量。正面积相交、质心落入、最终部件更大都不算。

    这是**结果硬检查**, 不是台账核对: 台账写「保留」而几何已经并走时, 这里必红。
    保留那一支的判据在 `sliver_rules.manual_keep_parts`（独立 verify 调的是同一个
    函数）: 两处各写一遍必然分叉。
    """
    problems = []
    keeps = []
    for item in decisions or []:
        label = to_unicode(item.get(u'块号')) or u''
        if (to_unicode(item.get(u'决定')) or u'') != sliver_rules.OVERRIDE_KEEP:
            continue
        identity = entry_identity.get(label)
        if not identity:
            problems.append({'code': 'EXEC_BLOCK_MISSING', u'块号': label,
                             'detail': u'块 %s 的阶段入口几何没有留存, 无法断言'
                                       % label})
            continue
        keeps.append({u'块号': label,
                      'geometry': entry_geometry.get(identity),
                      'class': (entry_meta.get(identity) or {}).get('class')})
    _covered, keep_problems = sliver_rules.manual_keep_parts(
        engine, final_records, keeps, class_field)
    problems.extend(keep_problems)

    for item in decisions or []:
        label = to_unicode(item.get(u'块号')) or u''
        decision = to_unicode(item.get(u'决定')) or u''
        if decision == sliver_rules.OVERRIDE_KEEP:
            continue
        identity = entry_identity.get(label)
        if not identity:
            problems.append({'code': 'EXEC_BLOCK_MISSING', u'块号': label,
                             'detail': u'块 %s 的阶段入口几何没有留存, 无法断言'
                                       % label})
            continue
        source = entry_geometry.get(identity)
        parts = [record for record in final_records
                 if sliver_rules._covered_by(engine, source,
                                             record.get('geometry'))]
        if len(parts) != 1:
            problems.append({
                'code': 'EXEC_PART_NOT_UNIQUE', u'块号': label,
                'detail': u'块 %s 的原区域被 %d 个最终部件覆盖（应为 1）'
                          % (label, len(parts))})
            continue
        part = parts[0]
        target_identity = to_unicode(item.get(u'目标身份')) or u''
        target = entry_geometry.get(target_identity)
        if target is None:
            problems.append({'code': 'EXEC_TARGET_MISSING', u'块号': label,
                             'detail': u'块 %s 的指定目标没有入口几何, 无法断言'
                                       % label})
            continue
        if not sliver_rules._covered_by(engine, target, part.get('geometry')):
            problems.append({
                'code': 'EXEC_TARGET_NOT_IN_PART', u'块号': label,
                'detail': u'块 %s 与指定目标的原始贡献没有落进同一个最终部件'
                          % label})
            continue
        want = (entry_meta.get(target_identity) or {}).get('class')
        got = to_unicode(part.get(class_field)) or u''
        if want and got != want:
            problems.append({
                'code': 'EXEC_CLASS_MISMATCH', u'块号': label,
                'detail': u'块 %s 并入的部件类别是「%s」, 指定目标是「%s」'
                          % (label, got, want)})
    return problems


def _flat_summary(engine, records):
    """内存记录的计数（不写库时用, 免得把库里 reconcile 后的旧数当成结果报出去）。"""
    total = 0.0
    for record in records:
        total += engine.area(record.get('geometry'))
    return {'count': len(records), 'totalArea': total}


def _clean_stats(layer_stats):
    """从单层 `clean_pair` 的 stats 投影 JSON 安全摘要（中断未产出时回零值）。"""
    layer_stats = layer_stats or {}
    return {
        'ruleVersion': layer_stats.get('ruleVersion') or 'v6',
        'ledgerRows': layer_stats.get('ledgerRows') or 0,
        'rounds': layer_stats.get('rounds') or 0,
        'merged': layer_stats.get('merged') or 0,
        'kept': layer_stats.get('kept') or 0,
        'reclass': layer_stats.get('reclass') or 0,
        'boundaryKept': layer_stats.get('boundaryKept') or 0,
        'deviationFromR07': layer_stats.get('deviationFromR07') or 0,
        'overrideRejected': layer_stats.get('overrideRejected') or 0,
        'overrideMissing': layer_stats.get('overrideMissing') or 0,
        'consumption': list(layer_stats.get('consumption') or []),
        'reask': list(layer_stats.get('reask') or []),
    }


def run_execution_assertions(pair, land_stats, boundary_stats, land_final,
                             boundary_final, overrides, tolerance):
    """§4.8 的执行断言: 逐层把「答复的块」与最终结果对一遍。

    抽成函数是因为它要在**两个位置**跑: 写前（内存结果，写前闸门用）与写后
    （从实际目标复制的副本，复核用）。两处必须是同一份判据——各写一遍必然分叉。
    """
    execution = []
    for layer_label, layer_stats, records, field_name in (
            (u'GHDLTB', land_stats, land_final, 'GHDLMC'),
            (u'GKBJ', boundary_stats, boundary_final, 'GKBJLXMC')):
        rows = [row for row in overrides
                if layer_label in (to_unicode(ledger_value(row, u'层')) or u'').upper()]
        if not rows:
            continue
        execution.extend(assert_execution(
            pair, records, rows, layer_stats.get('entryGeometry') or {},
            layer_stats.get('entryMeta') or {},
            layer_stats.get('entryIdentity') or {}, field_name, tolerance))
    return execution


# 业务前提不成立的码（§2.2 第 2 条）: 这些要在写前就交回 4, 不是实现缺陷。
PREMISE_CODES = ('DECISION_UNMATCHED', 'TARGET_GONE', 'TARGET_STALE')


def human_premise_problems(stats):
    """写前业务前提: 人的答复所指对象已经不成立 → 交回重答（4）。

    `overrideMissing` 是「块号在本轮产物里找不到」; `reask` 里带原始码
    （`DECISION_UNMATCHED`／`TARGET_GONE`／`TARGET_STALE`）。两者都说明这条答复
    兑现不了, 而换个答案可能就能兑现——不是脚本的实现缺陷。**保留原始码与块号**,
    不再压成一句「答复未完全兑现」。
    """
    problems = []
    missing = stats.get('overrideMissing') or 0
    if missing:
        problems.append({
            'code': 'HUMAN_DECISION_MISS',
            'detail': u'人工答复的块号在本轮产物里找不到 %d 条: 补答或改原决定后'
                      u'重跑, 不拿默认处置蒙过去' % missing})
    seen = set()
    for item in stats.get('reask') or []:
        code = to_unicode(item.get('code')) or u''
        if code not in PREMISE_CODES:
            continue
        label = to_unicode(item.get('块号')) or u''
        if (code, label) in seen:
            continue
        seen.add((code, label))
        problems.append({'code': code,
                         'detail': to_unicode(item.get('detail')) or
                                   (u'块 %s 的答复前提已不成立' % label)})
    return problems


def run_clean(job):
    """clean 段的**入口分工**: 两段（地类／管控）× 两种模式（plan／apply）＋独立复核。

    S1 = `CLEAN_STAGE_LANDUSE`（写两层）, S2 = `CLEAN_STAGE_BOUNDARY`（只写 GKBJ）,
    `verifyOnly` 只在 S2 上有意义（只读复核, 永不写库）。

    旧 W4c 的**原地写**路径（在 `修正_<stamp>\村庄规划数据库.mdb` 上就地改、
    三源／父 plan 绑定、clean 前快照、内存重放）随 D2 一次退役: 入口只剩
    `cungui clean`, 一份库进、一份库出。缺段或段名不认识直接报错, 不猜默认段。
    """
    stage = to_unicode(job.get('cleanStage'))
    if job.get('verifyOnly') and stage == CLEAN_STAGE_BOUNDARY:
        return run_clean_boundary_verify(job)
    if stage == CLEAN_STAGE_LANDUSE:
        if job.get('planOnly'):
            return run_clean_landuse_plan(job)
        return run_clean_landuse_apply(job)
    if stage == CLEAN_STAGE_BOUNDARY:
        if job.get('planOnly'):
            return run_clean_boundary_plan(job)
        return run_clean_boundary_apply(job)
    raise WorkerError(u'unregistered cleanStage: %r' % (stage,))


CLEAN_STAGE_LANDUSE = 'landuse'
CLEAN_STAGE_BOUNDARY = 'boundary'
CARRIED_KEEP_REASON = u'已核保留（承接上次运行写后核实的事实, 本轮不再逐块重批）'
RESIDUAL_PREFIX = 'W'


def _s1_village_code(job, land_path):
    """`(村码, 来源)`; 推不出来抛 `W3Error`（消息里不带任何属性值）。"""
    explicit = to_unicode(job.get('villageCode')) or u''
    if explicit:
        if not VILLAGE_CODE_12.match(explicit):
            raise W3Error(u'调用方给的村码不是 12 位数字: 停下报告（参数值不回显）')
        return explicit, 'explicit'
    bsms = []
    with arcpy.da.SearchCursor(land_path, ['BSM']) as cursor:
        for row in cursor:
            bsms.append(to_unicode(row[0]))
    return derive_village_code(bsms), 'derived'


def _decode_keeps(items, layer=GHDLTB_LAYER):
    """承接的已核保留事实 → 内存几何。还原不了就是资料不可信（技术失败）。

    只取**本段**那一层的事实: 地类段的保留属 S1, 管控段的属 S2, 另一段的资料不参与
    本段判定（`layer` 由调用方按段给）。
    """
    keeps = []
    problems = []
    for item in items or []:
        if not isinstance(item, dict):
            problems.append({'code': 'KEEP_FACT_MALFORMED',
                             'detail': u'承接的已核保留事实不是对象: 资料不可信, '
                                       u'停下报告'})
            continue
        label = to_unicode(item.get(u'块号')) or u''
        item_layer = to_unicode(item.get(u'层')) or GHDLTB_LAYER
        if item_layer != layer:
            continue                        # 另一段的保留事实, 本段不用
        payload = item.get('geometry')
        if not payload:
            problems.append({'code': 'KEEP_NO_GEOMETRY',
                             'detail': u'已核保留 %s 没有几何 payload: 资料不完整, '
                                       u'停下报告' % (label or u'(无块号)')})
            continue
        try:
            geometry = geometry_identity.decode_geometry(payload, arcpy_mod=arcpy)
        except Exception as exc:                       # noqa: BLE001 - 交调用方判
            problems.append({'code': 'KEEP_NO_GEOMETRY',
                             'detail': u'已核保留 %s 的几何 payload 还原失败（%s）: '
                                       u'资料不可信, 停下报告'
                                       % (label or u'(无块号)',
                                          to_unicode(exc))})
            continue
        keeps.append({u'块号': label, u'层': item_layer, 'geometry': geometry,
                      'class': to_unicode(item.get(u'类别')) or u''})
    return keeps, problems


def _match_keeps(engine, records, keeps, blocks,
                 role=sliver_rules.ROLE_LANDUSE):
    """已核保留 → **当前输入**记录 → 当前块号（`overrides` 的保留行）。

    判据复用 `sliver_rules.manual_keep_parts`（完整覆盖 + 同类别）: 不看旧块号,
    只按原区域与类别找当前记录, 所以「同号异对象」不会把资格串到别人身上。
    区域／类别失配、命中多个部件都是**技术失败**（资料与当前输入对不上）: 返回
    problems, 由调用方退 2、不落计划。

    地类段与管控段共用这一份: 换的只是 `role`（决定用哪个融合键／层名）与类别字段,
    「原区域 + 同类别」这条判据一个字不改。
    """
    overrides = []
    matched = []
    problems = []
    if not keeps:
        return overrides, matched, problems
    layer = sliver_rules.LAYER_OF_ROLE[role]
    class_field = ('GHDLMC' if role == sliver_rules.ROLE_LANDUSE
                   else 'GKBJLXMC')
    covered, layer_problems = sliver_rules.manual_keep_parts(
        engine, records, keeps, class_field)
    for problem in layer_problems:
        code = to_unicode(problem.get('code')) or u''
        problems.append({
            'code': ('KEEP_CLASS_MISMATCH' if code == 'EXEC_CLASS_MISMATCH'
                     else 'KEEP_REGION_MISMATCH'),
            'detail': u'已核保留 %s 与当前输入对不上: %s'
                      % (to_unicode(problem.get(u'块号')) or u'(无块号)',
                         to_unicode(problem.get('detail')) or u'')})
    labels_by_identity = {}
    for block in blocks or []:
        identity = to_unicode(block.get('identity')) or u''
        labels_by_identity.setdefault(identity, []).append(
            to_unicode(block.get('id')))
    by_id = dict((id(record), record) for record in records)
    by_label = {}
    for record_id, old_label in sorted(covered.items(),
                                       key=lambda item: (item[1], item[0])):
        record = by_id.get(record_id)
        if record is None:
            continue
        identity = sliver_rules.identity_of(engine, record, role)
        labels = labels_by_identity.get(identity) or []
        if not labels:
            # 当前记录不是待判块（≥ 16 m²）: 自动判定不会动它, 保留自然成立,
            # 只是这一轮没有可应答的块号。记事实, 不伪造一条答复。
            matched.append({u'旧块号': old_label, u'当前块号': u'',
                            u'层': layer,
                            u'说明': u'本轮不是待判块（≥ 16 m²）, 无需作答'})
            continue
        if len(labels) > 1:
            problems.append({
                'code': 'KEEP_MATCH_AMBIGUOUS',
                'detail': u'已核保留 %s 在这一次的块表里命中 %d 个块号: 无法唯一'
                          u'认定, 停下报告' % (old_label, len(labels))})
            continue
        label = labels[0]
        if label in by_label:
            problems.append({
                'code': 'KEEP_MATCH_AMBIGUOUS',
                'detail': u'已核保留 %s 与 %s 指向同一个块 %s: 无法唯一认定'
                          % (old_label, by_label[label], label)})
            continue
        by_label[label] = old_label
        overrides.append({u'层': layer, u'块号': label,
                          u'决定': sliver_rules.OVERRIDE_KEEP,
                          u'目标身份': u'', u'理由': CARRIED_KEEP_REASON})
        matched.append({u'旧块号': old_label, u'当前块号': label,
                        u'层': layer,
                        u'类别': (record.get('fields') or {}).get(class_field)})
    return overrides, matched, problems


def _label_results(engine, records, review, blocks):
    """给**结果新对象**一个结果定位号, 不许它们冒充旧 CSV 块号。

    与入口块实质身份一致的对象仍有块号（人可以对它作答）; 融合／R07 补写后新生的
    对象在旧 plan 里根本没有号, 只给 `结果定位号`, 等人对着**新库的新 plan** 作答。
    """
    entry = set(to_unicode(block.get('identity')) or u'' for block in blocks or [])
    by_centroid = {}
    for record in records or []:
        by_centroid.setdefault(sliver_rules._centroid_text(record.get('geometry')),
                               sliver_rules._record_identity(record))
    out = []
    for index, item in enumerate(review or [], start=1):
        item = dict(item)
        identity = by_centroid.get(to_unicode(item.get(u'质心')) or u'')
        if identity and identity in entry:
            item[u'结果定位号'] = u''
        else:
            item[u'块号'] = u''
            item[u'结果定位号'] = '%s%02d' % (RESIDUAL_PREFIX, index)
        out.append(item)
    return out


def run_clean_landuse_plan(job):
    """S1 只读计划: 判地类 → 按派生模式重建 `GKBJ` → 终值残留, **永不写库**。

    `job['gkbjDerivation']` 是人选定的派生模式（`incremental`／`full`）。缺它时本
    worker **不出片格、不判块**, 只算两种模式的影响事实（`gkbjDerivationFacts`）并
    返回 `derivationModeMissing`, 由 py3 侧退 4 请人先选定——脚本没有默认值, 也不
    替人预选。
    """
    problems = []
    WRITE_FACTS.update({'started': False, 'completed': False, 'mode': 'clean'})
    result = {'workerStatus': 'PASS', 'problems': problems, 'mode': 'clean',
              'stage': CLEAN_STAGE_LANDUSE, 'planOnly': True,
              'written': False, 'writeStarted': False,
              'ledger': [], 'stats': {}, 'selfcheck': {}, 'review': [],
              'consumption': [], 'reask': [], 'deferredWrite': False,
              'derived': {}, 'derivedGross': None, 'ssbjlxRewritten': 0,
              'villageCodeSource': None, 'carriedKeeps': [],
              'ghdltb': {}, 'gkbj': {}}
    village_db = job['villageDb']
    scratch = job['scratch']
    tolerance = float(job.get('absoluteTolerance', 1e-6))
    derivation_mode = to_unicode(job.get('gkbjDerivation')) or None
    if derivation_mode is not None and derivation_mode not in DERIVATION_MODES:
        problems.append({'code': 'DERIVATION_MODE_UNKNOWN',
                         'detail': u'派生模式不可识别: %r（只认 %s）'
                                   % (derivation_mode,
                                      u'／'.join(DERIVATION_MODES))})
        result['workerStatus'] = 'BLOCKED'
        return result

    land_path = feature_class_path(village_db, GHDLTB_LAYER)
    boundary_path = feature_class_path(village_db, GKBJ_LAYER)
    cjdcq = feature_class_path(village_db, 'CJDCQ')
    jqdlttb = feature_class_path(village_db, 'JQDLTB')
    for name, path in (('GHDLTB', land_path), ('GKBJ', boundary_path),
                       ('CJDCQ', cjdcq)):
        if path is None:
            problems.append({'code': 'MISSING_TARGET_LAYER',
                             'detail': u'输入库中找不到 %s' % name})
    if jqdlttb is None:
        problems.append({'code': 'MISSING_BASELINE_LAYER',
                         'detail': u'输入库中找不到 JQDLTB（基期取不到, 停下报告）'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    land_fields = ghdltb_field_names(land_path)
    missing = [name for name in ('BSM', 'GHDLBM', 'GHDLMC', 'SSBJLX')
               if name not in land_fields]
    jq_fields = [name for name in ('JQDLBM', 'JQDLMC')
                 if find_field(jqdlttb, name)]
    if missing:
        problems.append({'code': 'MISSING_FIELD',
                         'detail': u'GHDLTB 缺必要字段 %s: 停下报告, 不猜、不补'
                                   % u'、'.join(missing)})
    if len(jq_fields) != 2:
        problems.append({'code': 'MISSING_BASELINE_FIELD',
                         'detail': u'JQDLTB 缺 JQDLBM/JQDLMC, 基期地类取不到, '
                                   u'停下报告'})
    if not find_field(boundary_path, 'GKBJLXDM') or \
            not find_field(boundary_path, 'GKBJLXMC'):
        problems.append({'code': 'MISSING_CONTEXT_FIELD',
                         'detail': u'GKBJ 缺 GKBJLXDM/GKBJLXMC, 重建分类取不到'
                                   u'旧类别'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # 单部件前提（既有操作前提, D5 没有取消它）: 只判输入层; 融合后的中间态本来就
    # 是 SINGLE_PART 的结果, 不在这里被误报。**不自动炸开输入**。
    multipart = {'GHDLTB': _multipart_count(land_path),
                 'GKBJ': _multipart_count(boundary_path)}
    result['multipart'] = multipart
    for name, count in sorted(multipart.items()):
        if count:
            problems.append({'code': 'INPUT_MULTIPART',
                             'detail': u'输入 %s 有 %d 个多部件要素: 脚本不自动炸开'
                                       u'输入, 停下报告' % (name, count)})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # D5: 签名只是**事实**, 不作准入, 也不用来判定「人是否改过」。
    signature = ghdltb_w3_signature(land_path)
    result['ghdltbW3Signature'] = signature

    try:
        village_code, code_source = _s1_village_code(job, land_path)
    except W3Error as exc:
        problems.append({'code': 'VILLAGE_CODE',
                         'detail': u'%s（写库必要标识缺, 零写; 需要时显式给 '
                                   u'--village-code）'
                                   % (exc.args[0] if exc.args else
                                      u'拿不到 12 位村码')})
        result['workerStatus'] = 'BLOCKED'
        return result
    result['villageCodeSource'] = code_source
    result['villageCodeValue'] = village_code

    try:
        classify = r07_classifier(job.get('r07Rules'))
    except Exception as exc:                                   # noqa: BLE001
        problems.append({'code': 'R07_RULES_UNAVAILABLE',
                         'detail': u'R07 规则读不到: %s' % to_unicode(exc)})
        result['workerStatus'] = 'BLOCKED'
        return result

    if not arcpy.Exists(scratch):
        arcpy.CreateFileGDB_management(os.path.dirname(scratch),
                                       os.path.basename(scratch))
    spatial_reference = getattr(arcpy.Describe(land_path), 'spatialReference',
                                None)
    engine = ArcpyW3Engine(scratch, spatial_reference, tolerance)
    pair = PairEngine(engine)

    land = read_pair_layer(land_path, land_fields)
    old_boundary = read_pair_layer(boundary_path, ghdltb_field_names(boundary_path))
    jq_records = read_pair_layer(jqdlttb, jq_fields)
    cjdcq_line = village_boundary(engine, cjdcq)
    ctx = {'jq_records': jq_records, 'cjdcq': cjdcq_line,
           'sanxian_polygons': sanxian_polygons(old_boundary),
           'key_fields': {'landuse': 'BSM', 'boundary': 'BSM'}}

    keeps, keep_problems = _decode_keeps(job.get('carriedKeeps'))
    problems.extend(keep_problems)
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result
    entry = sliver_rules.entry_blocks(pair, {'landuse': land}, ctx)
    overrides, matched_keeps, keep_problems = _match_keeps(
        engine, land, keeps, entry.get('blocks') or [])
    result['carriedKeeps'] = matched_keeps
    problems.extend(keep_problems)
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    ledger = []
    review = []
    land_stats = {}
    land_out = []
    change_region = None
    derivation_facts = {}
    try:
        # Δ 要拿「规则跑之前的地类」与「跑完之后的地类」比: `clean_pair` 可能就地改
        # 记录字段, 所以先留一份只换字段容器的浅拷贝（几何仍共用）。
        land_before = [{'key': record.get('key'),
                        'geometry': record.get('geometry'),
                        'fields': dict(record.get('fields') or {})}
                       for record in land]
        sliver_rules.check_premises(pair, land, old_boundary, ctx)
        land_out, land_ledger, land_stats = sliver_rules.clean_pair(
            pair, {'landuse': land}, ctx, overrides)
        land_out = land_out['landuse']
        ledger.extend(land_ledger)
        # 早收（`clean_pair` 内部对**融合后、R07 之前**的地类收的残留）只作事实交出:
        # 它可能与终值地类不一致（SSBJLX 补写后重新融合会并掉／改变对象）。
        early = list(land_stats.get('review') or [])
        result['earlyLandReview'] = len(early)
        result['landPartsBeforeRewrite'] = len(land_out)

        # ---- 影响事实: 两种模式各自会改多少片、输入里本有多少处 R07 不一致 ----
        # 无论人选了哪种模式都算（§2.1 第 4 条）: 没有它, 人无法比较两种模式的代价。
        change_region = land_change_region(engine, land_before, land_out,
                                           tolerance)
        counts = rewrite_counts(engine, land_out, old_boundary, classify,
                                change_region, tolerance)
        derivation_facts = {
            'inheritedDeviations': inherited_deviations(
                engine, land_before, old_boundary, classify, tolerance),
            'fullRewrites': counts['fullRewrites'],
            'incrementalRewrites': counts['incrementalRewrites'],
            'changeRegionEmpty': change_region is None,
            'note': (u'估算: 按本次 plan 的默认处置算出的片数, 不是落库后的事实; '
                     u'inheritedDeviations 是输入里与 R07 不一致的 GKBJ 要素数'),
        }
        result['gkbjDerivationFacts'] = derivation_facts
        result['gkbjDerivation'] = derivation_mode

        if derivation_mode is None:
            # 缺模式: 不出片格、不判块——没有模式就没有"这一轮会改哪些片"可言。
            # py3 侧据此退 4 请人选定后重出 plan（新 --out-dir）。
            result['derivationModeMissing'] = True
            result['judged'] = False
            result['planBlocks'] = []
            result['workerStatus'] = 'PASS'
            return result

        # ---- 重建 GKBJ（片格只在内存）+ R07 补写 SSBJLX → 重新融合地类 ----
        pieces, ssbjlx_writes, derived, derived_gross = derive_boundary_pieces(
            engine, land_out, old_boundary, classify, derivation_mode,
            change_region, tolerance)
        result['derived'] = dict((key, round(value, 4))
                                 for key, value in derived.items())
        result['derivedGross'] = round(derived_gross, 4)
        if ssbjlx_writes:
            result['ssbjlxRewritten'] = len(ssbjlx_writes)
            land_out = sliver_rules.dissolve_by_key(
                pair, land_out, list(sliver_rules.LANDUSE_DISSOLVE_KEYS))
        result['landPartsFinal'] = len(land_out)
        boundary_in = sliver_rules.dissolve_by_key(
            pair, pieces, list(sliver_rules.BOUNDARY_DISSOLVE_KEYS))

        # ---- 终值地类上的残留收集（S1-8 的顺序纠正）----
        review = sliver_rules._collect_needles(pair, land_out,
                                               sliver_rules.ROLE_LANDUSE, ctx)
        review = _label_results(engine, land_out, review,
                                   land_stats.get('blocks') or [])
    except W3Error as exc:
        problems.append({'code': 'CLEAN_STOPPED',
                         'detail': exc.args[0] if exc.args else u'停下报告'})
        result['workerStatus'] = 'BLOCKED'
        result['ledger'] = ledger
        result['stats'] = _clean_stats(land_stats)
        return result
    except ValueError as exc:
        problems.append({'code': 'R07_UNEVALUABLE', 'detail': to_unicode(exc)})
        result['workerStatus'] = 'BLOCKED'
        result['ledger'] = ledger
        result['stats'] = _clean_stats(land_stats)
        return result

    ledger_stats = _clean_stats(land_stats)
    result['stats'] = ledger_stats
    result['ledger'] = ledger
    result['review'] = review
    result['consumption'] = list(ledger_stats.get('consumption') or [])
    result['reask'] = list(ledger_stats.get('reask') or [])
    if result['reask']:
        problems.append({'code': 'S1_DECISION_REASK',
                         'detail': u'本轮有 %d 条答复所指对象已不成立（B3 才接业务'
                                   u'前提, 本段先停下报告）' % len(result['reask'])})
        result['workerStatus'] = 'BLOCKED'
        return result

    land_final = pair_records_to_flat(land_out)
    boundary_final = pair_records_to_flat(boundary_in)
    # 地类段只判地类项与派生一致性: SC-14／SC-17 是管控层处置项,
    # 属 S2; 这里照实交给下游的是 SC-13／13b（增量口径下另有 SC-20）。
    # 同一份判据函数, 不改绿。
    all_checks = sliver_selfcheck(
        engine, land_final, boundary_final, ledger, tolerance, keeps,
        derivation=derivation_context(derivation_mode, change_region,
                                      pair_records_to_flat(old_boundary),
                                      u'S1 输入 GKBJ', run_sc20=True))
    result['selfcheck'] = dict((name, all_checks[name])
                               for name in S1_CHECK_NAMES
                               if name in all_checks)
    result['selfcheckDeferred'] = [
        {'id': 'SC-14', 'why': u'管控层处置项, 属 S2（本段不跑 K, 不判它）'},
        {'id': 'SC-17', 'why': u'管控层账目项, 属 S2'},
    ]
    result['selfcheckNotRun'] = [
        {'id': 'SC-09', 'why': u'S1 不跑 SC-09'},
        {'id': 'SC-19', 'why': u'写后原位置保护属 B3 的写后断言, 本段没有输出库'},
    ]

    blocks = list(land_stats.get('blocks') or [])
    plan_blocks = _plan_blocks(blocks, ledger, review)
    for block in plan_blocks:
        block['stage'] = u'clean入口'
    result['planBlocks'] = plan_blocks
    result['planNextStart'] = land_stats.get('nextBlockStart') or 1
    result['ghdltb'] = _flat_summary(pair, land_final)
    result['gkbj'] = _flat_summary(pair, boundary_final)
    # 「判过」这件事必须显式交出: 没有它, 空的块表分不清「没有碎面」与「没判」。
    result['judged'] = True
    result['workerStatus'] = 'PASS'
    return result


def _s1_pending_bsms(engine, records, review):
    """待审对象在**当前记录集**里的归属键（写库重编编号后仍能对上, 且不会串用）。

    返回的集合里只有一类键: `id(record)` —— **当前记录对象**的进程内标识。
    `records` 与 `sliver_selfcheck` 在同一次调用里拿的是同一个列表, 同一个对象的 id
    因此相同; 待审归属就绑在「这一次的这块对象」上, 与任何编号字符串无关。

    不加入 BSM／`主键`／`块号` 字符串: 它们都是**重编编号之前**的值, 写库后
    `renumber_*` 按 OID 重编, 旧串可能已经是**另一个对象**的当前 BSM, 那会把另一块
    的真错误降成「还没轮到」。台账行派生的红项（`missing_final`）
    没有记录对象, 由 `sliver_selfcheck` 在构造时按**台账行质心落在哪个待审对象的
    当前区域**里补 `recordId`, 同样不拿编号当身份。

    质心映射不猜归属: 一个待审条目对上**多条**当前记录时, 先用条目自己带的面积、
    再用 `主键` 收敛; 仍不能唯一确定就**不加任何键**——宁可让它的红项按真错误报出来
    并阻断, 也不把可能相关的对象全标待审。这里不新增「输入 BSM 必须唯一」的门槛。
    """
    records = list(records or [])
    by_centroid = {}
    for record in records:
        by_centroid.setdefault(
            sliver_rules._centroid_text(record.get('geometry')),
            []).append(record)

    def _narrow(candidates, item):
        """质心对上多条记录时只按条目自带的事实收敛（面积优先, 其次主键）。"""
        current = list(candidates)
        area = item.get(u'面积')
        if area is None:
            area = item.get(u'面积_m2')
        try:
            area = float(area)
        except (TypeError, ValueError):
            area = None
        if area is not None:
            matched = [record for record in current
                       if round(engine.area(record.get('geometry')), 4) ==
                       round(area, 4)]
            if matched:
                current = matched
        if len(current) > 1:
            key_text = to_unicode(item.get(u'主键')) or u''
            matched = [record for record in current
                       if (to_unicode(record.get('BSM')) or u'') == key_text]
            if matched:
                current = matched
        return current

    keys = set()
    for item in review or []:
        if not isinstance(item, dict):
            continue
        candidates = by_centroid.get(
            to_unicode(item.get(u'质心')) or u'') or []
        if len(candidates) > 1:
            candidates = _narrow(candidates, item)
        if len(candidates) != 1:
            continue
        record = candidates[0]
        keys.add(id(record))
    return keys


S1_APPLY_CHECKS = ('SC-13', 'SC-13b', 'SC-20')
S2_APPLY_CHECKS = ('SC-13', 'SC-13b', 'SC-14')


def _s1_check_split(selfcheck, names=S1_APPLY_CHECKS):
    """`(待审明细, 真错误项名单)`——只看 `pendingRows`／`errorRows`, 不改 `ok`。

    两段共用: 换的只是 `names`（S2 多一项 `SC-14` 管控层账目项）, 分类口径一个字
    不改——「只因未处置对象尚未完成」与「已执行项漏行／保留失配」必须分开。

    **只记事实的项**（`fact: True`, 例如显式标记的事实项）直接跳过: 它既不是通过也
    不是失败, 拿它拼 `errors` 会把"记了一条继承偏离"变成"写库前硬检未通过"。
    """
    pending = {}
    errors = []
    for name in names:
        item = (selfcheck or {}).get(name)
        if not isinstance(item, dict) or item.get('ok') or item.get('fact'):
            continue
        detail = item.get('detail') or {}
        pending_rows = list(detail.get('pendingRows') or [])
        error_rows = list(detail.get('errorRows') or [])
        if pending_rows:
            pending[name] = pending_rows
        if error_rows or 'pendingRows' not in detail:
            # 没有分类信息（例如没给 `pending_keys`）时一律按真错误处理:
            # 不能靠「没分类」把红项吞成待办。
            errors.append(name)
    return pending, errors


def _s1_keep_facts(pair, overrides, entry_stats, matched,
                   layer=GHDLTB_LAYER):
    """本次检查用的保留事实（写后已核实的那份, 私有几何来自**批准入口**）。

    几何取阶段入口的原始块（`clean_pair` 的 `entryGeometry`）, 不从最终部件反推:
    最终部件可能已经吸收了邻居, 拿它当原区会自证正确（与 verify 同一条理由）。

    两段共用: `layer` 只换**记哪一层**（S1 是 `GHDLTB`, S2 是 `GKBJ`）, 「从批准
    入口取几何、按块号对承接」这两条一个字不改。
    """
    old_of = dict((to_unicode(item.get(u'当前块号')) or u'',
                   to_unicode(item.get(u'旧块号')) or u'')
                  for item in matched or [])
    entry_geometry = entry_stats.get('entryGeometry') or {}
    entry_meta = entry_stats.get('entryMeta') or {}
    entry_identity = entry_stats.get('entryIdentity') or {}
    facts = []
    for row in overrides or []:
        if (to_unicode(ledger_value(row, u'决定')) or u'') != \
                sliver_rules.OVERRIDE_KEEP:
            continue
        if layer not in (to_unicode(ledger_value(row, u'层')) or u'').upper():
            continue
        label = to_unicode(ledger_value(row, u'块号')) or u''
        identity = entry_identity.get(label)
        if not label or not identity:
            continue
        facts.append({
            u'块号': label,
            u'旧块号': old_of.get(label) or u'',
            u'层': layer,
            u'身份': identity,
            u'类别': (entry_meta.get(identity) or {}).get('class') or u'',
            u'来源': (u'承接已核保留' if label in old_of and old_of.get(label)
                     else u'本次决定'),
            'geometry': pair.payload(entry_geometry.get(identity)),
        })
    return facts


def run_clean_landuse_apply(job):
    """S1 apply: 判到终值地类 → 两层一起落盘 → 写后重读核 SC-13／13b（增量口径另有 SC-20）＋SC-19。

    派生模式来自 plan（`job['gkbjDerivation']`）: apply **不接受**命令行再给一次,
    免得"plan 里写的"和"执行时选的"不是同一件事。缺模式即 BLOCKED（py3 侧退 2,
    请重出 plan）。
    """
    problems = []
    WRITE_FACTS.update({'started': False, 'completed': False, 'mode': 'clean'})
    result = {'workerStatus': 'PASS', 'problems': problems, 'mode': 'clean',
              'stage': CLEAN_STAGE_LANDUSE, 'planOnly': False,
              'written': False, 'writeStarted': False,
              'ledger': [], 'stats': {}, 'selfcheck': {}, 'review': [],
              'consumption': [], 'reask': [], 'deferredWrite': False,
              'derived': {}, 'derivedGross': None, 'ssbjlxRewritten': 0,
              'villageCodeSource': None, 'carriedKeeps': [], 'keeps': [],
              'pending': {}, 'checkErrors': [], 'ghdltb': {}, 'gkbj': {},
              'judged': False, 'stageComplete': None}
    village_db = job['villageDb']
    write_db = job.get('writeDb') or village_db
    scratch = job['scratch']
    tolerance = float(job.get('absoluteTolerance', 1e-6))
    layer_code = job.get('gkbjLayerCode', GKBJ_LAYER_CODE)
    ysdm_by_layer = job.get('ysdmByLayer') or {}
    derivation_mode = to_unicode(job.get('gkbjDerivation')) or None
    if derivation_mode not in DERIVATION_MODES:
        problems.append({'code': DERIVATION_MODE_REQUIRED,
                         'detail': u'job 没有可识别的派生模式（读到 %r）: apply 从 '
                                   u'plan 读, 缺了就重出 plan; 只认 %s'
                                   % (derivation_mode,
                                      u'／'.join(DERIVATION_MODES))})
        result['workerStatus'] = 'BLOCKED'
        return result

    land_path = feature_class_path(village_db, GHDLTB_LAYER)
    boundary_path = feature_class_path(village_db, GKBJ_LAYER)
    cjdcq = feature_class_path(village_db, 'CJDCQ')
    jqdlttb = feature_class_path(village_db, 'JQDLTB')
    for name, path in (('GHDLTB', land_path), ('GKBJ', boundary_path),
                       ('CJDCQ', cjdcq)):
        if path is None:
            problems.append({'code': 'MISSING_TARGET_LAYER',
                             'detail': u'输入库中找不到 %s' % name})
    if jqdlttb is None:
        problems.append({'code': 'MISSING_BASELINE_LAYER',
                         'detail': u'输入库中找不到 JQDLTB（基期取不到, 停下报告）'})
    # 输入与写目标必须是两份字节: 写目标就是输入时, 写库会毁掉唯一参照,
    # 写后 SC-19 也就无从判起。
    try:
        same_target = os.path.normcase(os.path.abspath(write_db)) == \
            os.path.normcase(os.path.abspath(village_db))
    except Exception:                                          # noqa: BLE001
        same_target = False
    if same_target:
        problems.append({'code': 'WRITE_TARGET_IS_INPUT',
                         'detail': u'写目标就是输入副本: 输入只读, 停下报告'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    land_fields = ghdltb_field_names(land_path)
    missing = [name for name in ('BSM', 'GHDLBM', 'GHDLMC', 'SSBJLX')
               if name not in land_fields]
    jq_fields = [name for name in ('JQDLBM', 'JQDLMC')
                 if find_field(jqdlttb, name)]
    if missing:
        problems.append({'code': 'MISSING_FIELD',
                         'detail': u'GHDLTB 缺必要字段 %s: 停下报告, 不猜、不补'
                                   % u'、'.join(missing)})
    if len(jq_fields) != 2:
        problems.append({'code': 'MISSING_BASELINE_FIELD',
                         'detail': u'JQDLTB 缺 JQDLBM/JQDLMC, 基期地类取不到, '
                                   u'停下报告'})
    if not find_field(boundary_path, 'GKBJLXDM') or \
            not find_field(boundary_path, 'GKBJLXMC'):
        problems.append({'code': 'MISSING_CONTEXT_FIELD',
                         'detail': u'GKBJ 缺 GKBJLXDM/GKBJLXMC, 重建分类取不到'
                                   u'旧类别'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # 单部件前提（既有操作前提, D5 没有取消它）。只判输入层。
    multipart = {'GHDLTB': _multipart_count(land_path),
                 'GKBJ': _multipart_count(boundary_path)}
    result['multipart'] = multipart
    for name, count in sorted(multipart.items()):
        if count:
            problems.append({'code': 'INPUT_MULTIPART',
                             'detail': u'输入 %s 有 %d 个多部件要素: 脚本不自动炸开'
                                       u' 输入, 停下报告' % (name, count)})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # D5: W3 签名只记事实, 不作准入。
    result['ghdltbW3Signature'] = ghdltb_w3_signature(land_path)

    try:
        village_code, code_source = _s1_village_code(job, land_path)
    except W3Error as exc:
        problems.append({'code': 'VILLAGE_CODE',
                         'detail': u'%s（写库必要标识缺, 零写）'
                                   % (exc.args[0] if exc.args else
                                      u'拿不到 12 位村码')})
        result['workerStatus'] = 'BLOCKED'
        return result
    result['villageCodeSource'] = code_source
    result['villageCodeValue'] = village_code

    try:
        classify = r07_classifier(job.get('r07Rules'))
    except Exception as exc:                                   # noqa: BLE001
        problems.append({'code': 'R07_RULES_UNAVAILABLE',
                         'detail': u'R07 规则读不到: %s' % to_unicode(exc)})
        result['workerStatus'] = 'BLOCKED'
        return result

    write_land = feature_class_path(write_db, GHDLTB_LAYER)
    write_boundary = feature_class_path(write_db, GKBJ_LAYER)
    if write_land is None or write_boundary is None:
        problems.append({'code': 'MISSING_WRITE_TARGET',
                         'detail': u'写目标里找不到 GHDLTB／GKBJ: 候选库结构不完整, '
                                   u'停下报告'})
        result['workerStatus'] = 'BLOCKED'
        return result

    if not arcpy.Exists(scratch):
        arcpy.CreateFileGDB_management(os.path.dirname(scratch),
                                       os.path.basename(scratch))
    spatial_reference = getattr(arcpy.Describe(write_land), 'spatialReference',
                                None)
    engine = ArcpyW3Engine(scratch, spatial_reference, tolerance)
    pair = PairEngine(engine)

    # SC-19 的参照: **S1 输入**的旧 GKBJ（写库之前读, 独立于写目标）。
    # 必须是**扁平**记录（字段在顶层）: `sc19_detail` 按 `GKBJLXDM`／`GKBJLXMC` 取
    # 字段, 而 `read_pair_layer` 把它们嵌在 `fields` 里——拿配对形状喂进去, 源侧
    # 每一类都会读成「0 m²」, 判据空转（永农被挖光也不红）。写后那侧同样是扁平。
    source_boundary_records = read_layer_records(
        boundary_path, ghdltb_field_names(boundary_path))

    # ---- S1-3: 写前修几何（独立模式自己跑, 只修写目标那份字节副本）----
    try:
        result['repairLand'] = repair_layer(write_land, u'GHDLTB（S1-3 写前修几何）')
        result['repairBoundary'] = repair_layer(
            write_boundary, u'GKBJ（S1-3 写前修几何）')
    except W3Error as exc:
        problems.append({'code': 'PREWRITE_REPAIR_FAILED',
                         'detail': exc.args[0] if exc.args else u'修几何失败'})
        result['workerStatus'] = 'BLOCKED'
        return result

    gkbj_fields = ghdltb_field_names(write_boundary)
    land = read_pair_layer(write_land, land_fields)
    old_boundary = read_pair_layer(write_boundary, gkbj_fields)
    jq_records = read_pair_layer(jqdlttb, jq_fields)
    cjdcq_line = village_boundary(engine, cjdcq)
    ctx = {'jq_records': jq_records, 'cjdcq': cjdcq_line,
           'sanxian_polygons': sanxian_polygons(old_boundary),
           'key_fields': {'landuse': 'BSM', 'boundary': 'BSM'},
           'blockIdStart': 1}

    # ---- 判定前承接已核保留（续审契约 §5）----
    keeps_in, keep_problems = _decode_keeps(job.get('carriedKeeps'))
    problems.extend(keep_problems)
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result
    entry = sliver_rules.entry_blocks(pair, {'landuse': land}, ctx)
    carried_overrides, matched_keeps, keep_problems = _match_keeps(
        engine, land, keeps_in, entry.get('blocks') or [])
    result['carriedKeeps'] = matched_keeps
    problems.extend(keep_problems)
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # 本次有效决定（F1）。同一块号上「当前明确改判」优先: 承接的保留行让位,
    # 旧事实只留历史（不改旧目录）。
    csv_overrides = [dict(item) for item in (job.get('overrides') or [])
                     if isinstance(item, dict)]
    csv_labels = set(to_unicode(ledger_value(row, u'块号')) or u''
                     for row in csv_overrides)
    for item in matched_keeps:
        if (to_unicode(item.get(u'当前块号')) or u'') in csv_labels:
            item[u'说明'] = u'本轮对当前 plan 明确改判: 旧保留只留历史, 当前取用本次答复'
    overrides = [row for row in carried_overrides
                 if (to_unicode(ledger_value(row, u'块号')) or '') not in csv_labels]
    overrides.extend(csv_overrides)

    ledger = []
    review = []
    land_stats = {}
    land_out = []
    change_region = None
    derivation_facts = {}
    try:
        land_before = [{'key': record.get('key'),
                        'geometry': record.get('geometry'),
                        'fields': dict(record.get('fields') or {})}
                       for record in land]
        sliver_rules.check_premises(pair, land, old_boundary, ctx)
        land_out, land_ledger, land_stats = sliver_rules.clean_pair(
            pair, {'landuse': land}, ctx, overrides)
        land_out = land_out['landuse']
        ledger.extend(land_ledger)
        result['earlyLandReview'] = len(land_stats.get('review') or [])
        result['landPartsBeforeRewrite'] = len(land_out)

        change_region = land_change_region(engine, land_before, land_out,
                                           tolerance)
        counts = rewrite_counts(engine, land_out, old_boundary, classify,
                                change_region, tolerance)
        derivation_facts = {
            'inheritedDeviations': inherited_deviations(
                engine, land_before, old_boundary, classify, tolerance),
            'fullRewrites': counts['fullRewrites'],
            'incrementalRewrites': counts['incrementalRewrites'],
            'changeRegionEmpty': change_region is None,
            'note': (u'按本次有效决定计算的片数, 不是写后重读事实; '
                     u'inheritedDeviations 是 S1 输入里与 R07 不一致的 GKBJ 要素数'),
        }
        result['gkbjDerivationFacts'] = derivation_facts
        result['gkbjDerivation'] = derivation_mode

        pieces, ssbjlx_writes, derived, derived_gross = derive_boundary_pieces(
            engine, land_out, old_boundary, classify, derivation_mode,
            change_region, tolerance)
        result['derived'] = dict((key, round(value, 4))
                                 for key, value in derived.items())
        result['derivedGross'] = round(derived_gross, 4)
        if ssbjlx_writes:
            result['ssbjlxRewritten'] = len(ssbjlx_writes)
            land_out = sliver_rules.dissolve_by_key(
                pair, land_out, list(sliver_rules.LANDUSE_DISSOLVE_KEYS))
        result['landPartsFinal'] = len(land_out)
        boundary_in = sliver_rules.dissolve_by_key(
            pair, pieces, list(sliver_rules.BOUNDARY_DISSOLVE_KEYS))

        review = sliver_rules._collect_needles(pair, land_out,
                                              sliver_rules.ROLE_LANDUSE, ctx)
        review = _label_results(engine, land_out, review,
                                   land_stats.get('blocks') or [])
    except W3Error as exc:
        problems.append({'code': 'CLEAN_STOPPED',
                         'detail': exc.args[0] if exc.args else u'停下报告'})
        result['workerStatus'] = 'BLOCKED'
        result['ledger'] = ledger
        result['stats'] = _clean_stats(land_stats)
        result['review'] = review
        return result
    except ValueError as exc:
        problems.append({'code': 'R07_UNEVALUABLE', 'detail': to_unicode(exc)})
        result['workerStatus'] = 'BLOCKED'
        result['ledger'] = ledger
        result['stats'] = _clean_stats(land_stats)
        result['review'] = review
        return result

    stats = _clean_stats(land_stats)
    result['stats'] = stats
    result['ledger'] = ledger
    result['review'] = review
    result['consumption'] = list(stats.get('consumption') or [])
    result['reask'] = list(stats.get('reask') or [])
    result['judged'] = True

    # ---- 1. 本次有效决定的业务前提（先于一切断言与写入）----
    premise = human_premise_problems(stats)
    if premise:
        # 答复的块号不在本轮入口、指定目标已消失: 这一份答复兑现不了, 交人重答（4）。
        result['reaskProblems'] = premise
        problems.extend(premise)
        result['workerStatus'] = 'BLOCKED'
        return result

    land_final = pair_records_to_flat(land_out)
    boundary_final = pair_records_to_flat(boundary_in)
    keeps = manual_keep_entries(overrides, ((u'GHDLTB', land_stats),))

    # ---- 2. 执行断言（内存结果）----
    execution = run_execution_assertions(
        pair, land_stats, {}, land_final, boundary_final, overrides, tolerance)
    result['keeps'] = _s1_keep_facts(pair, overrides, land_stats,
                                     matched_keeps)
    if execution:
        result['execution'] = execution
        for item in execution:
            problems.append({'code': item.get('code'),
                             'detail': item.get('detail')})
        problems.append({'code': 'EXECUTION_ASSERTION_FAILED',
                         'detail': u'执行断言未通过 %d 条（答复没有按答复兑现）: %s'
                                   % (len(execution),
                                      u'; '.join(item['detail']
                                                 for item in execution[:5]))})
        result['workerStatus'] = 'BLOCKED'
        return result

    # ---- 3. 写前 SC-13／13b（增量口径另有 SC-20）与派生一致性 ----
    pending_keys = _s1_pending_bsms(engine, land_final, review)
    derivation = derivation_context(derivation_mode, change_region,
                                    source_boundary_records,
                                    u'S1 输入 GKBJ', run_sc20=True)
    all_checks = sliver_selfcheck(engine, land_final, boundary_final, ledger,
                                  tolerance, keeps, pending_keys,
                                  derivation=derivation)
    precheck = dict((name, all_checks[name])
                    for name in S1_CHECK_NAMES
                    if name in all_checks)
    pending, errors = _s1_check_split(precheck)
    result['selfcheck'] = precheck
    result['pending'] = pending
    result['checkErrors'] = errors
    if errors:
        problems.append({'code': 'PREWRITE_SELFCHECK_FAILED',
                         'detail': u'写库前地类段硬检未通过（库未改动）: %s'
                                   % u','.join(errors)})
        result['workerStatus'] = 'BLOCKED'
        return result

    # ---- 4. 写库（两层一起）----
    WRITE_FACTS['started'] = True
    result['writeStarted'] = True
    write_ghdltb_records(write_land, land_final, land_fields)
    write_ghdltb_records(write_boundary, boundary_final, gkbj_fields)
    result['written'] = True
    WRITE_FACTS['completed'] = True
    result['repairLandAfterWrite'] = repair_layer(
        write_land, u'GHDLTB（写后修几何）')
    renumber_by_objectid(write_land, village_code, GHDLTB_LAYER_CODE)
    result['repairBoundaryAfterWrite'] = repair_layer(
        write_boundary, u'GKBJ（写后修几何）')
    renumber_gkbj_by_objectid(write_boundary, village_code, layer_code,
                              ysdm_by_layer.get('GKBJ'))

    # ---- 5. 写后重读（从实际落盘库的字节副本）----
    post_write = copy_write_target(write_db, job)
    post_land = feature_class_path(post_write, GHDLTB_LAYER)
    post_boundary = feature_class_path(post_write, GKBJ_LAYER)
    land_final = read_layer_records(post_land, land_fields)
    boundary_final = read_layer_records(post_boundary, gkbj_fields)
    result['postWriteCopy'] = post_write

    # ---- 5b. 写后重跑执行断言（同一份判据 + **入口保存的**几何／属性／身份）----
    # 写前那次判的是**内存结果**, 不能代替落盘正确: 写后处理／重读可能把兑现改坏,
    # 而 SC-13 不管 1–16 m²、SC-13b 不核类别。所以拿入口的 `land_stats`（含 entryGeometry／entryMeta／
    # entryIdentity, 不用写后数据重建）与本次 `overrides`, 对**重读后的**记录再判
    # 一次。非空即写后失败: 库已写、标不可用, 保留事实也不当作已核成功。
    post_execution = run_execution_assertions(
        pair, land_stats, {}, land_final, boundary_final, overrides, tolerance)
    if post_execution:
        result['postWriteExecution'] = post_execution
        result['keeps'] = []
        for item in post_execution:
            problems.append({'code': item.get('code'),
                             'detail': item.get('detail')})
        problems.append({'code': 'POSTWRITE_EXECUTION_FAILED',
                         'detail': u'写后执行断言未通过 %d 条（库已写, 标不可用）: %s'
                                   % (len(post_execution),
                                      u'; '.join(to_unicode(item.get('detail'))
                                                 for item in post_execution[:5]))})
        result['workerStatus'] = 'BLOCKED'
        return result

    post_pending_keys = _s1_pending_bsms(engine, land_final, review)
    post_checks = sliver_selfcheck(engine, land_final, boundary_final, ledger,
                                   tolerance, keeps,
                                   post_pending_keys, derivation=derivation)
    postcheck = dict((name, post_checks[name])
                     for name in S1_CHECK_NAMES
                     if name in post_checks)
    # D7: 复用既有 SC-19 原位置保护判据, 参照是**S1 自己的输入**（不引母版）。
    sc19 = sc19_detail(engine, source_boundary_records, boundary_final,
                       land_final)
    postcheck['SC-19'] = {'ok': sc19['ok'], 'blocking': True,
                          'detail': sc19,
                          'references': {u'本段输入': {
                              'note': u'单参照: 只核相对 S1 输入的原位置保护'
                                      u'（D7; 母版那一份属修正链 verify）'}}}
    pending, errors = _s1_check_split(postcheck)
    result['selfcheck'] = postcheck
    result['pending'] = pending
    result['checkErrors'] = errors
    if not sc19['ok'] and 'SC-19' not in errors:
        errors.append('SC-19')
    result['stageComplete'] = not review and not errors
    if errors:
        problems.append({'code': 'POSTWRITE_SELFCHECK_FAILED',
                         'detail': u'写后地类段硬检未通过（库已写, 标不可用）: %s'
                                   % u','.join(errors)})
        result['workerStatus'] = 'BLOCKED'
        return result

    result['ghdltb'] = summarize_layer(post_land)
    result['gkbj'] = summarize_layer(post_boundary)
    result['workerStatus'] = 'PASS'
    return result


def sc17_simulated(engine, records):
    """SC-17 模拟态: `records` 中 `< 1 m²` 的块数与面积和（只记事实, 不阻断）。

    与 `sliver_selfcheck` 的 SC-17 同一口径（`TINY_AREA = 1.0`）; 官方 3503 的层内
    合计 > 1 m² 是送检时的一级硬错, 这里只给审批台提前预警, 不替代质检软件。
    """
    total = 0.0
    count = 0
    for record in records or []:
        area = engine.area(record['geometry'])
        if area < TINY_AREA:
            total += area
            count += 1
    return {'ok': total <= 1.0, 'blocking': False, 'fact': True,
            'tiny': count, 'totalArea': round(total, 4)}


def run_clean_boundary_plan(job):
    """S2 只读计划: 判 K1–K3、出 P2, **永不写库**。"""
    problems = []
    WRITE_FACTS.update({'started': False, 'completed': False, 'mode': 'clean'})
    result = {'workerStatus': 'PASS', 'problems': problems, 'mode': 'clean',
              'stage': CLEAN_STAGE_BOUNDARY, 'planOnly': True,
              'written': False, 'writeStarted': False, 'judged': False,
              'ledger': [], 'stats': {}, 'selfcheck': {}, 'review': [],
              # 计划不消费任何决定: 消费事实属于执行, 交回空集而不是模拟出来的
              # 「已执行」结果（C1 只 planning）。
              'consumption': [], 'reask': [], 'carriedKeeps': [],
              'planBlocks': [], 'multipart': {}, 'gkbj': {}, 'boundaryParts': 0}
    village_db = job['villageDb']
    scratch = job['scratch']
    tolerance = float(job.get('absoluteTolerance', 1e-6))

    boundary_path = feature_class_path(village_db, GKBJ_LAYER)
    land_path = feature_class_path(village_db, GHDLTB_LAYER)
    cjdcq = feature_class_path(village_db, 'CJDCQ')
    jqdlttb = feature_class_path(village_db, 'JQDLTB')
    # 处置对象只有 GKBJ; 其余三层不写, 但它们是判据的输入（贴村界、基期、P-1 的
    # 永农内非耕地）。缺任何一层都说明这不是 S1 的完整输出, 停下报告。
    for name, path in (('GKBJ', boundary_path), ('GHDLTB', land_path),
                       ('CJDCQ', cjdcq)):
        if path is None:
            problems.append({'code': 'MISSING_TARGET_LAYER',
                             'detail': u'输入库中找不到 %s' % name})
    if jqdlttb is None:
        problems.append({'code': 'MISSING_BASELINE_LAYER',
                         'detail': u'输入库中找不到 JQDLTB（基期取不到, 停下报告）'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    land_fields = ghdltb_field_names(land_path)
    missing = [name for name in ('BSM', 'GHDLBM', 'GHDLMC')
               if name not in land_fields]
    jq_fields = [name for name in ('JQDLBM', 'JQDLMC')
                 if find_field(jqdlttb, name)]
    if missing:
        problems.append({'code': 'MISSING_FIELD',
                         'detail': u'GHDLTB 缺必要字段 %s: 停下报告, 不猜、不补'
                                   % u'、'.join(missing)})
    if len(jq_fields) != 2:
        problems.append({'code': 'MISSING_BASELINE_FIELD',
                         'detail': u'JQDLTB 缺 JQDLBM/JQDLMC, 基期地类取不到, '
                                   u'停下报告'})
    if not find_field(boundary_path, 'GKBJLXDM') or \
            not find_field(boundary_path, 'GKBJLXMC'):
        problems.append({'code': 'MISSING_CONTEXT_FIELD',
                         'detail': u'GKBJ 缺 GKBJLXDM／GKBJLXMC: 本段没有可判的类别'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # 单部件前提只判**本段处置的那一层**: GHDLTB 的单部件是 S1 的操作前提, 这里再
    # 判一次等于给手工能完成的事加一道段前门。
    multipart = {'GKBJ': _multipart_count(boundary_path)}
    result['multipart'] = multipart
    for name, count in sorted(multipart.items()):
        if count:
            problems.append({'code': 'INPUT_MULTIPART',
                             'detail': u'输入 %s 有 %d 个多部件要素: 脚本不自动炸开'
                                       u' 输入, 停下报告' % (name, count)})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    if not arcpy.Exists(scratch):
        arcpy.CreateFileGDB_management(os.path.dirname(scratch),
                                       os.path.basename(scratch))
    spatial_reference = getattr(arcpy.Describe(boundary_path),
                                'spatialReference', None)
    engine = ArcpyW3Engine(scratch, spatial_reference, tolerance)
    pair = PairEngine(engine)

    gkbj_fields = ghdltb_field_names(boundary_path)
    boundary = read_pair_layer(boundary_path, gkbj_fields)
    land = read_pair_layer(land_path, land_fields)
    jq_records = read_pair_layer(jqdlttb, jq_fields)
    cjdcq_line = village_boundary(engine, cjdcq)
    ctx = {'jq_records': jq_records, 'cjdcq': cjdcq_line,
           'sanxian_polygons': sanxian_polygons(boundary),
           'key_fields': {'landuse': 'BSM', 'boundary': 'BSM'},
           'blockIdStart': 1}

    # ---- 判定前承接已核管控保留（续审契约 §5）----
    keeps_in, keep_problems = _decode_keeps(job.get('carriedKeeps'),
                                            GKBJ_LAYER)
    problems.extend(keep_problems)
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result
    entry = sliver_rules.entry_blocks(pair, {'boundary': boundary}, ctx)
    overrides, matched_keeps, keep_problems = _match_keeps(
        engine, boundary, keeps_in, entry.get('blocks') or [],
        sliver_rules.ROLE_BOUNDARY)
    result['carriedKeeps'] = matched_keeps
    problems.extend(keep_problems)
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    ledger = []
    review = []
    boundary_stats = {}
    boundary_out = []
    try:
        # P-1 用本段输入的两层再核一次: 库没变就该通过, 变了就是「块已变化」的停点。
        sliver_rules.check_premises(pair, land, boundary, ctx)
        boundary_out, ledger, boundary_stats = sliver_rules.clean_pair(
            pair, {'boundary': boundary}, ctx, overrides)
        boundary_out = boundary_out['boundary']
        # 待答清单取**归并后**的结果（`clean_pair` 内部已按终态收集）: `K3` 针状块
        # 与 F3 顺延块都在这里, required 由它派生。
        review = list(boundary_stats.get('review') or [])
    except W3Error as exc:
        problems.append({'code': 'CLEAN_STOPPED',
                         'detail': exc.args[0] if exc.args else u'停下报告'})
        result['workerStatus'] = 'BLOCKED'
        result['ledger'] = ledger
        result['stats'] = _clean_stats(boundary_stats)
        return result
    except ValueError as exc:
        problems.append({'code': 'R07_UNEVALUABLE', 'detail': to_unicode(exc)})
        result['workerStatus'] = 'BLOCKED'
        result['ledger'] = ledger
        result['stats'] = _clean_stats(boundary_stats)
        return result

    stats = _clean_stats(boundary_stats)
    result['stats'] = stats
    result['ledger'] = ledger
    result['review'] = review
    if stats.get('reask'):
        problems.append({'code': 'S2_DECISION_REASK',
                         'detail': u'本轮有 %d 条承接事实所指对象已不成立: 停下报告'
                                   % len(stats.get('reask') or [])})
        result['workerStatus'] = 'BLOCKED'
        return result

    blocks = list(boundary_stats.get('blocks') or [])
    plan_blocks = _plan_blocks(blocks, ledger, review)
    for block in plan_blocks:
        block['stage'] = u'clean入口'
    result['planBlocks'] = plan_blocks
    result['boundaryParts'] = len(boundary_out)
    # SC-17 的**模拟态**事实: 按归并后的 `boundary_out` 统计 `< 1 m²` 的块数与面积和。
    # 与 `sliver_selfcheck` 的 SC-17 同一口径（`TINY_AREA`）, 只记事实、不阻断; 官方
    # 3503 的层内合计 > 1 m² 是送检时的一级硬错, 那是质检软件的结论, 这里只供审批台
    # 提前预警。`batch` 三键仍为 null（未实现, 不拿这个事实反算）。
    result['sc17Simulated'] = sc17_simulated(engine, boundary_out)
    result['gkbj'] = _flat_summary(pair, pair_records_to_flat(boundary_out))
    # 「判过」必须显式交出: 没有它, 空的块表分不清「没有碎面」与「没判」。
    result['judged'] = True
    result['workerStatus'] = 'PASS'
    return result


SC09_CHECK = u'SC-09'
S2_LAND_LAYER_NOTE = (u'GHDLTB 不修几何、不重编、不更新字段: 该层 OID＋全部属性＋几何'
                      u'的稳定字节摘要前后一致（不要求整个 MDB 文件哈希相等）')


def sc09_residuals(engine, layers, context, blocks=None, decided=None,
                   manual_keeps=None, start=1):
    """SC-09: 在**最终两层**上重判一次, 把还能处置的对象全量列出来。

    判据复用 `sliver_rules.classify_pair`（与 clean 同一条, **不改怎么算可并**）:
    `keep` 是规则保留（R6／R3／R5／K1／K3）, 不算残留; `merge`／`reclass`／`defer`
    都是「还能处置却没处置」, 进残留清单。

    三条边界:

    * **已核人工保留豁免**: 与写后断言共用同一份 `manual_keep_parts`（原区域完整落在
      同类别唯一部件里）, 台账文字不参与——否则改改台账就能让残留消失;
    * **已答过的块仍可处置 = 执行错误**: 那不是待办, 是决定没兑现。列进 `errors`,
      交调用方按失败处理, 不许降级成残留;
    * **只交定位事实**: 层、块号／结果定位号、建议动作、规则码。不交主键、几何、
      坐标或属性值。

    `start` 是结果定位号的起始序号: 接着 `_label_results` 给待审新对象分配的那一套
    编, 同一轮里不会出现两个 `W01`。能对应**本段原块号**的沿用块号; 融合后的新对象
    只给结果定位号, 并明确它不是可直接提交的旧决定号。
    """
    pair = PairEngine(engine)
    context = context or {}
    layers = layers or {}
    label_of_identity = {}
    decided_identities = {}
    decided = set(to_unicode(item) or u'' for item in (decided or ()))
    for block in blocks or []:
        identity = to_unicode(block.get('identity')) or u''
        label = to_unicode(block.get('id')) or u''
        if not identity or not label:
            continue
        label_of_identity.setdefault(identity, label)
        if label in decided:
            decided_identities[identity] = label

    covered = {}
    skipped = 0
    keeps = list(manual_keeps or [])
    for role, class_field in ((sliver_rules.ROLE_LANDUSE, 'GHDLMC'),
                              (sliver_rules.ROLE_BOUNDARY, 'GKBJLXMC')):
        layer_label = sliver_rules.LAYER_OF_ROLE[role]
        layer_keeps = [item for item in keeps
                       if item.get(u'层') == layer_label]
        records = layers.get(role) or []
        if not layer_keeps or not records:
            continue
        parts, _problems = sliver_rules.manual_keep_parts(
            pair, records, layer_keeps, class_field)
        covered[role] = parts

    try:
        pending = sliver_rules.classify_pair(
            pair, layers,
            {'jq_records': list(context.get('jq_records') or []),
             'cjdcq': context.get('cjdcq'),
             'sanxian_polygons': context.get('sanxian_polygons')})
    except sliver_rules.SliverError as exc:
        return {'ok': False, 'count': 0, 'items': [],
                'skippedManualKeep': 0,
                'errors': [{'code': 'SC09_UNEVALUABLE',
                            'detail': to_unicode(exc)}]}

    entries = []
    for role, record, decision in pending:
        action = to_unicode(decision[0]) or u''
        if action == 'keep':
            continue
        if id(record) in covered.get(role, {}):
            skipped += 1
            continue
        entries.append((sliver_rules.LAYER_OF_ROLE[role], role, record,
                        action, to_unicode(decision[1]) or u''))
    entries.sort(key=lambda item: (item[0], sliver_rules._key_text(item[2])))

    items = []
    errors = []
    counter = int(start)
    for layer_label, role, record, action, rule in entries:
        try:
            identity = to_unicode(
                sliver_rules.identity_of(pair, record, role)) or u''
        except Exception as exc:                           # noqa: BLE001
            errors.append({
                'code': 'SC09_UNEVALUABLE',
                u'层': layer_label,
                'detail': u'SC-09 无法计算残余对象身份: %s'
                          % to_unicode(exc)})
            continue
        suggested = sliver_rules.ACTION_LABEL.get(action) or action or u'—'
        item = {u'层': layer_label,
                u'建议动作': suggested,
                u'规则码': rule or u'',
                u'块号': u'',
                u'结果定位号': u''}
        decided_label = decided_identities.get(identity) or u''
        if decided_label:
            errors.append({
                'code': 'SC09_DECIDED_STILL_SOFT',
                u'层': layer_label, u'块号': decided_label,
                u'建议动作': suggested,
                'detail': u'已答过的块 %s 在结果里仍然可处置: 决定没有兑现, 这不是'
                          u'残留也不是待审' % decided_label})
            continue
        label = label_of_identity.get(identity) or u''
        if label:
            item[u'块号'] = label
        else:
            item[u'结果定位号'] = '%s%02d' % (RESIDUAL_PREFIX, counter)
            item[u'说明'] = u'融合后的新对象: 结果定位号不是可直接提交的旧决定号, ' \
                            u'请在本次输出库的新 plan 上作答'
            counter += 1
        items.append(item)
    return {'ok': not items and not errors, 'count': len(items),
            'items': items, 'errors': errors,
            'skippedManualKeep': skipped,
            'note': (u'SC-09 残留: 还能处置却没处置的对象（不含规则保留与已核人工保留）; '
                     u'它阻止本段完成与终态 verify, 不是「写坏了」')}


def _s2_village_code(job, boundary_path):
    """`(村码, 来源)`: 显式参数优先, 否则按既有 BSM 前 12 位推导（不猜、不回显值）。"""
    explicit = to_unicode(job.get('villageCode')) or u''
    if explicit:
        if not VILLAGE_CODE_12.match(explicit):
            raise W3Error(u'调用方给的村码不是 12 位数字: 停下报告（参数值不回显）')
        return explicit, 'explicit'
    bsms = []
    with arcpy.da.SearchCursor(boundary_path, ['BSM']) as cursor:
        for row in cursor:
            bsms.append(to_unicode(row[0]))
    return derive_village_code(bsms), 'derived'


def _boundary_checks(engine, land_final, boundary_final, ledger,
                     tolerance, keeps, pending_keys, source_boundary_records,
                     jqdlttb):
    """S2 的那一组检查: 两层账目项 + 跨层硬检（单参照 = **S2 输入**）。

    SC-13／13b／14 与独立 verify 走同一个 `sliver_selfcheck`; SC-11b／16／19 也
    是既有函数, 只把参照换成本段输入——SC-16 的「新增管控区」相对 S2 输入, SC-19 的
    「原位」相对 S2 输入的原位置。母版那一份属修正链, 本命令没有母版, 明细里明说
    「未执行」而不是假装核过。

    S2 不重跑 R07 或 SC-20; 模式仅由编排侧透传为来源事实。
    """
    checks = sliver_selfcheck(engine, land_final, boundary_final, ledger,
                              tolerance, keeps, pending_keys)
    yongnong_after = boundary_union(engine, boundary_final, 'GKBJLXDM',
                                    YONGNONG_CODE, 'GKBJLXMC', YONGNONG_NAME)
    checks['SC-11b'] = sc11b_detail(engine, land_final, yongnong_after,
                                    tolerance)
    checks['SC-16'] = sc16_detail(
        engine, land_final,
        added_managed_union(engine, source_boundary_records, boundary_final),
        jqdlttb, tolerance)
    sc19 = sc19_detail(engine, source_boundary_records, boundary_final,
                       land_final)
    checks['SC-19'] = {'ok': sc19['ok'], 'blocking': True, 'detail': sc19,
                       'references': {u'本段输入': {
                           'note': u'单参照: 只核相对 S2 输入的原位置保护; 母版那一'
                                   u'份属修正链, 本命令没有母版（未执行）'}}}
    return checks


def _sc15_fact(engine, boundary_before, boundary_after, ledger, tolerance):
    """SC-15 归并记账: **事实**, 不阻断也不充作通过。"""
    table = class_area_table(boundary_before, boundary_after, 'GKBJLXDM',
                             'GKBJLXMC', engine)
    total = float(table.get('totalBefore') or 0.0)
    after = float(table.get('totalAfter') or 0.0)
    merged = len([row for row in ledger or []
                  if ledger_layer(row) == GKBJ_LAYER
                  and ledger_action(row) == LEDGER_MERGED])
    return {'ok': abs(after - total) <= max(tolerance, total * 1e-8),
            'blocking': False,
            'detail': {'totalBefore': round(total, 4),
                       'totalAfter': round(after, 4),
                       'mergedRows': merged,
                       'note': u'只记事实: 不增加阻断, 也不算「检查通过」'}}


def run_clean_boundary_apply(job):
    """S2 apply: 决定兑现 → 只写 GKBJ → 写后重读, 地类摘要不变, 残留全量交人。

    状态: `PASS` 表示**本次处理成功**（库已发布）; 有待审／残留时 `stageComplete` 为
    false, 人读行会说「本段待审、不可交付」。任何技术前提不成立都是 `BLOCKED`
    （py3 侧按写前／写后分 2／3／4）。
    """
    problems = []
    WRITE_FACTS.update({'started': False, 'completed': False, 'mode': 'clean'})
    result = {'workerStatus': 'PASS', 'problems': problems, 'mode': 'clean',
              'stage': CLEAN_STAGE_BOUNDARY, 'planOnly': False,
              'written': False, 'writeStarted': False, 'judged': False,
              'ledger': [], 'stats': {}, 'selfcheck': {}, 'review': [],
              'consumption': [], 'reask': [], 'carriedKeeps': [],
              'carriedLandKeeps': [], 'keeps': [], 'pending': {},
              'checkErrors': [], 'gkbj': {}, 'ghdltb': {},
              'boundaryParts': 0, 'stageComplete': None,
              'landStable': {}, 'sc09': {}, 'residuals': [],
              'pendingChecks': {}}
    village_db = job['villageDb']
    write_db = job.get('writeDb') or village_db
    scratch = job['scratch']
    tolerance = float(job.get('absoluteTolerance', 1e-6))
    layer_code = job.get('gkbjLayerCode', GKBJ_LAYER_CODE)
    ysdm_by_layer = job.get('ysdmByLayer') or {}
    derivation_mode = to_unicode(job.get('gkbjDerivation')) or None

    boundary_path = feature_class_path(village_db, GKBJ_LAYER)
    land_path = feature_class_path(village_db, GHDLTB_LAYER)
    cjdcq = feature_class_path(village_db, 'CJDCQ')
    jqdlttb = feature_class_path(village_db, 'JQDLTB')
    for name, path in (('GKBJ', boundary_path), ('GHDLTB', land_path),
                       ('CJDCQ', cjdcq)):
        if path is None:
            problems.append({'code': 'MISSING_TARGET_LAYER',
                             'detail': u'输入库中找不到 %s' % name})
    if jqdlttb is None:
        problems.append({'code': 'MISSING_BASELINE_LAYER',
                         'detail': u'输入库中找不到 JQDLTB（基期取不到, 停下报告）'})
    try:
        same_target = os.path.normcase(os.path.abspath(write_db)) == \
            os.path.normcase(os.path.abspath(village_db))
    except Exception:                                          # noqa: BLE001
        same_target = False
    if same_target:
        problems.append({'code': 'WRITE_TARGET_IS_INPUT',
                         'detail': u'写目标就是输入库: 输入只读, 停下报告'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    land_fields = ghdltb_field_names(land_path)
    missing = [name for name in ('BSM', 'GHDLBM', 'GHDLMC')
               if name not in land_fields]
    jq_fields = [name for name in ('JQDLBM', 'JQDLMC')
                 if find_field(jqdlttb, name)]
    if missing:
        problems.append({'code': 'MISSING_FIELD',
                         'detail': u'GHDLTB 缺必要字段 %s: 停下报告, 不猜、不补'
                                   % u'、'.join(missing)})
    if len(jq_fields) != 2:
        problems.append({'code': 'MISSING_BASELINE_FIELD',
                         'detail': u'JQDLTB 缺 JQDLBM/JQDLMC, 基期地类取不到, '
                                   u'停下报告'})
    if not find_field(boundary_path, 'GKBJLXDM') or \
            not find_field(boundary_path, 'GKBJLXMC'):
        problems.append({'code': 'MISSING_CONTEXT_FIELD',
                         'detail': u'GKBJ 缺 GKBJLXDM／GKBJLXMC: 本段没有可判的类别'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # 单部件前提只判**本段处置的那一层**（与 P2 同口径）: 地类的单部件是 S1 的前提。
    multipart = {'GKBJ': _multipart_count(boundary_path)}
    result['multipart'] = multipart
    for name, count in sorted(multipart.items()):
        if count:
            problems.append({'code': 'INPUT_MULTIPART',
                             'detail': u'输入 %s 有 %d 个多部件要素: 脚本不自动炸开'
                                       u' 输入, 停下报告' % (name, count)})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    try:
        village_code, code_source = _s2_village_code(job, boundary_path)
    except W3Error as exc:
        problems.append({'code': 'VILLAGE_CODE',
                         'detail': u'%s（写库必要标识缺, 零写; 沿用输入库既有 BSM 的'
                                   u' 12 位前缀）'
                                   % (exc.args[0] if exc.args else
                                      u'拿不到 12 位村码')})
        result['workerStatus'] = 'BLOCKED'
        return result
    result['villageCodeSource'] = code_source

    write_boundary = feature_class_path(write_db, GKBJ_LAYER)
    if write_boundary is None:
        problems.append({'code': 'MISSING_WRITE_TARGET',
                         'detail': u'写目标里找不到 GKBJ: 候选库结构不完整, 停下报告'})
        result['workerStatus'] = 'BLOCKED'
        return result

    if not arcpy.Exists(scratch):
        arcpy.CreateFileGDB_management(os.path.dirname(scratch),
                                       os.path.basename(scratch))
    spatial_reference = getattr(arcpy.Describe(boundary_path),
                                'spatialReference', None)
    engine = ArcpyW3Engine(scratch, spatial_reference, tolerance)
    pair = PairEngine(engine)

    gkbj_fields = ghdltb_field_names(boundary_path)
    # 地类摘要在**写之前**取一次（输入副本）, 写后拿落盘库的字节副本再取一次:
    # 只写 GKBJ 的证明就是这份摘要一致, 不是整文件哈希。
    land_digest_before = table_digest(land_path, True)
    land = read_pair_layer(land_path, land_fields)
    boundary = read_pair_layer(boundary_path, gkbj_fields)
    # SC-16／19 的唯一参照: **本段输入**的 GKBJ（写库之前读, 独立于写目标）。
    source_boundary_records = read_layer_records(boundary_path, gkbj_fields)
    land_final = pair_records_to_flat(land)
    jq_records = read_pair_layer(jqdlttb, jq_fields)
    cjdcq_line = village_boundary(engine, cjdcq)
    ctx = {'jq_records': jq_records, 'cjdcq': cjdcq_line,
           'sanxian_polygons': sanxian_polygons(boundary),
           'blockIdStart': 1}

    # ---- 判定前承接已核管控保留（续审契约 §5）----
    keeps_in, keep_problems = _decode_keeps(job.get('carriedKeeps'), GKBJ_LAYER)
    problems.extend(keep_problems)
    # 地类段已核保留（S1 写后核实过的事实）: S2 不执行地类决定, 但 SC-13／SC-09 的
    # 资格要它, 否则继承下来的「人工保留的地类极小面」会被当成漏行。
    land_keeps_in, land_keep_problems = _decode_keeps(
        job.get('carriedLandKeeps'), GHDLTB_LAYER)
    problems.extend(land_keep_problems)
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result
    if land_keeps_in:
        # 地类没有被本段动过: 保留兑现仍应成立。不成立说明承接资料与这份库对不上,
        # 写前退 2（不静默撤销资格, 也不从台账文字补）。
        _covered_land, land_keep_issues = sliver_rules.manual_keep_parts(
            pair, land, land_keeps_in, 'GHDLMC')
        for item in land_keep_issues:
            problems.append({
                'code': 'LAND_KEEP_NOT_REALIZED',
                'detail': u'承接的地类已核保留 %s 在本次输入里不再成立: %s（资料与'
                          u'库对不上, 停下报告）'
                          % (to_unicode(item.get(u'块号')) or u'(无块号)',
                             to_unicode(item.get('detail')) or u'')})
        if problems:
            result['workerStatus'] = 'BLOCKED'
            return result

    entry = sliver_rules.entry_blocks(pair, {'boundary': boundary}, ctx)
    carried_overrides, matched_keeps, keep_problems = _match_keeps(
        engine, boundary, keeps_in, entry.get('blocks') or [],
        sliver_rules.ROLE_BOUNDARY)
    result['carriedKeeps'] = matched_keeps
    problems.extend(keep_problems)
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # 本次有效决定（F2）。同一块号上「当前明确改判」优先: 承接的保留让位, 旧事实
    # 只留历史（不改旧目录, 不重放旧 CSV）。
    csv_overrides = [dict(item) for item in (job.get('overrides') or [])
                     if isinstance(item, dict)]
    csv_labels = set(to_unicode(ledger_value(row, u'块号')) or u''
                     for row in csv_overrides)
    for item in matched_keeps:
        if (to_unicode(item.get(u'当前块号')) or u'') in csv_labels:
            item[u'说明'] = u'本轮对当前 plan 明确改判: 旧保留只留历史, 当前取用本次答复'
    overrides = [row for row in carried_overrides
                 if (to_unicode(ledger_value(row, u'块号')) or '') not in csv_labels]
    overrides.extend(csv_overrides)

    ledger = []
    review = []
    boundary_stats = {}
    boundary_out = []
    boundary_before = pair_records_to_flat(boundary)
    try:
        # P-1 用本段输入的两层再核一次: 库没变就该通过, 变了就是「块已变化」的停点。
        sliver_rules.check_premises(pair, land, boundary, ctx)
        boundary_out, ledger, boundary_stats = sliver_rules.clean_pair(
            pair, {'boundary': boundary}, ctx, overrides)
        boundary_out = boundary_out['boundary']
        review = list(boundary_stats.get('review') or [])
        review = _label_results(engine, boundary_out, review,
                                boundary_stats.get('blocks') or [])
    except W3Error as exc:
        problems.append({'code': 'CLEAN_STOPPED',
                         'detail': exc.args[0] if exc.args else u'停下报告'})
        result['workerStatus'] = 'BLOCKED'
        result['ledger'] = ledger
        result['stats'] = _clean_stats(boundary_stats)
        result['review'] = review
        return result
    except ValueError as exc:
        problems.append({'code': 'R07_UNEVALUABLE', 'detail': to_unicode(exc)})
        result['workerStatus'] = 'BLOCKED'
        result['ledger'] = ledger
        result['stats'] = _clean_stats(boundary_stats)
        result['review'] = review
        return result

    stats = _clean_stats(boundary_stats)
    result['stats'] = stats
    result['ledger'] = ledger
    result['review'] = review
    result['consumption'] = list(stats.get('consumption') or [])
    result['reask'] = list(stats.get('reask') or [])
    result['judged'] = True

    # ---- 1. 本次有效决定的业务前提（先于一切断言与写入）----
    premise = human_premise_problems(stats)
    if premise:
        result['reaskProblems'] = premise
        problems.extend(premise)
        result['workerStatus'] = 'BLOCKED'
        return result

    boundary_final = pair_records_to_flat(boundary_out)
    # 承接的完整台账（S1 的地类行 + 更早的管控行）要**一起**交给账目检查:
    # SC-13／13b 要拿最终两层去核台账行, 只看本轮管控行会把继承下来的地类保留行
    # 判成「台账漏行」——本段不重跑地类, 地类那半本账只能继承。
    inherited_ledger = [dict(row) for row in (job.get('previousLedger') or [])
                        if isinstance(row, dict)]
    check_ledger = inherited_ledger + list(ledger)
    result['ledgerInheritedRows'] = len(inherited_ledger)
    keeps = manual_keep_entries(overrides, ((GKBJ_LAYER, boundary_stats),))
    check_keeps = list(keeps)
    for item in land_keeps_in:
        check_keeps.append({u'块号': item.get(u'块号'), u'层': GHDLTB_LAYER,
                            'geometry': item.get('geometry'),
                            'class': item.get('class')})
    result['keeps'] = _s1_keep_facts(pair, overrides, boundary_stats,
                                     matched_keeps, layer=GKBJ_LAYER)
    result['carriedLandKeeps'] = [dict(item) for item in
                                  (job.get('carriedLandKeeps') or [])
                                  if isinstance(item, dict)
                                  and (item.get(u'层') or GHDLTB_LAYER) ==
                                  GHDLTB_LAYER]

    # ---- 2. 执行断言（内存结果; 并入的执行断言本批仍必测）----
    execution = run_execution_assertions(
        pair, {}, boundary_stats, [], boundary_final, overrides, tolerance)
    if execution:
        result['execution'] = execution
        for item in execution:
            problems.append({'code': item.get('code'),
                             'detail': item.get('detail')})
        problems.append({'code': 'EXECUTION_ASSERTION_FAILED',
                         'detail': u'执行断言未通过 %d 条（答复没有按答复兑现）: %s'
                                   % (len(execution),
                                      u'; '.join(item['detail']
                                                 for item in execution[:5]))})
        result['workerStatus'] = 'BLOCKED'
        return result

    # ---- 3. 写前检查（最终两层 + 单参照 = S2 输入）----
    pending_keys = _s1_pending_bsms(engine, boundary_final, review)
    result['gkbjDerivation'] = derivation_mode
    precheck = _boundary_checks(engine, land_final, boundary_final,
                                check_ledger, tolerance, check_keeps,
                                pending_keys, source_boundary_records, jqdlttb)
    precheck['SC-15'] = _sc15_fact(engine, boundary_before, boundary_final,
                                   check_ledger, tolerance)
    pending, errors = _s1_check_split(precheck, S2_APPLY_CHECKS)
    for name in ('SC-11b', 'SC-16', 'SC-19'):
        if not (precheck.get(name) or {}).get('ok'):
            errors.append(name)
    sc09_before = sc09_residuals(engine, {'landuse': land,
                                          'boundary': boundary_out}, ctx,
                                 blocks=boundary_stats.get('blocks'),
                                 decided=[to_unicode(ledger_value(row, u'块号'))
                                          for row in overrides],
                                 manual_keeps=check_keeps,
                                 start=len([item for item in review
                                            if item.get(u'结果定位号')]) + 1)
    result['selfcheck'] = precheck
    result['pending'] = dict(pending)
    result['sc09'] = {'before': sc09_before}
    for item in sc09_before.get('errors') or []:
        code = to_unicode(item.get('code')) or u''
        if code:
            errors.append(code)
    result['checkErrors'] = sorted(set(errors))
    if errors:
        problems.append({'code': 'PREWRITE_SELFCHECK_FAILED',
                         'detail': u'写库前管控段硬检未通过（库未改动）: %s'
                                   % u','.join(result['checkErrors'])})
        result['workerStatus'] = 'BLOCKED'
        return result

    # ---- 4. 只写 GKBJ（地类层不修几何、不重编、不更新字段）----
    WRITE_FACTS['started'] = True
    result['writeStarted'] = True
    write_ghdltb_records(write_boundary, boundary_final, gkbj_fields)
    result['written'] = True
    WRITE_FACTS['completed'] = True
    result['repairBoundaryAfterWrite'] = repair_layer(
        write_boundary, u'GKBJ（S2 写后修几何）')
    renumber_gkbj_by_objectid(write_boundary, village_code, layer_code,
                              ysdm_by_layer.get('GKBJ'))

    # ---- 5. 写后重读（从实际落盘库的字节副本）----
    post_write = copy_write_target(write_db, job)
    post_land = feature_class_path(post_write, GHDLTB_LAYER)
    post_boundary = feature_class_path(post_write, GKBJ_LAYER)
    result['postWriteCopy'] = post_write
    land_digest_after = table_digest(post_land, True)
    land_final = read_layer_records(post_land, land_fields)
    boundary_final = read_layer_records(post_boundary, gkbj_fields)
    result['landStable'] = {
        'ok': (land_digest_before.get('sha256') ==
               land_digest_after.get('sha256') and
               land_digest_before.get('count') ==
               land_digest_after.get('count')),
        'before': land_digest_before,
        'after': land_digest_after,
        'note': S2_LAND_LAYER_NOTE}
    if not result['landStable']['ok']:
        # 只写 GKBJ 的硬约束被破坏: 已经写了库, 按写后失败交回（5）, 不认证。
        result['keeps'] = []
        result['checkErrors'] = ['GHDLTB_CHANGED']
        problems.append({'code': 'GHDLTB_CHANGED',
                         'detail': u'本次只该写 GKBJ, 但地类层的稳定摘要变了（OID／'
                                   u'属性／几何任何一项）: 已写库, 标不可用'})
        result['workerStatus'] = 'BLOCKED'
        return result

    # ---- 5b. 写后重跑执行断言（同一份判据 + **入口保存的**几何／属性／身份）----
    # 与 S1 同一理由: 写前判的是内存结果, 落盘后可能已经改坏; 拿入口
    # 的 `boundary_stats`（含 entryGeometry／entryMeta／entryIdentity）与本次
    # `overrides` 对**重读后的**记录再判一次。非空即写后失败: 库已写、标不可用。
    post_execution = run_execution_assertions(
        pair, {}, boundary_stats, [], boundary_final, overrides, tolerance)
    if post_execution:
        result['postWriteExecution'] = post_execution
        result['keeps'] = []
        for item in post_execution:
            problems.append({'code': item.get('code'),
                             'detail': item.get('detail')})
        problems.append({'code': 'POSTWRITE_EXECUTION_FAILED',
                         'detail': u'写后执行断言未通过 %d 条（库已写, 标不可用）: %s'
                                   % (len(post_execution),
                                      u'; '.join(to_unicode(item.get('detail'))
                                                 for item in post_execution[:5]))})
        result['workerStatus'] = 'BLOCKED'
        return result

    post_pending_keys = _s1_pending_bsms(engine, boundary_final, review)
    postcheck = _boundary_checks(engine, land_final, boundary_final,
                                 check_ledger, tolerance, check_keeps,
                                 post_pending_keys, source_boundary_records,
                                 jqdlttb)
    postcheck['SC-15'] = _sc15_fact(engine, boundary_before, boundary_final,
                                    check_ledger, tolerance)
    post_pending, post_errors = _s1_check_split(postcheck, S2_APPLY_CHECKS)
    for name in ('SC-11b', 'SC-16', 'SC-19'):
        if not (postcheck.get(name) or {}).get('ok'):
            post_errors.append(name)
    post_land_pair = read_pair_layer(post_land, land_fields)
    post_boundary_pair = read_pair_layer(post_boundary, gkbj_fields)
    post_ctx = {'jq_records': jq_records, 'cjdcq': cjdcq_line,
                'sanxian_polygons': sanxian_polygons(post_boundary_pair),
                'blockIdStart': 1}
    sc09_after = sc09_residuals(engine, {'landuse': post_land_pair,
                                         'boundary': post_boundary_pair},
                                post_ctx,
                                blocks=boundary_stats.get('blocks'),
                                decided=[to_unicode(ledger_value(row, u'块号'))
                                         for row in overrides],
                                manual_keeps=check_keeps,
                                start=len([item for item in review
                                           if item.get(u'结果定位号')]) + 1)
    result['sc09'] = {'before': sc09_before, 'after': sc09_after}
    result['selfcheck'] = postcheck
    result['pending'] = dict(post_pending)
    for item in sc09_after.get('errors') or []:
        code = to_unicode(item.get('code')) or u''
        if code:
            post_errors.append(code)
    result['checkErrors'] = sorted(set(post_errors))
    if post_errors:
        problems.append({'code': 'POSTWRITE_SELFCHECK_FAILED',
                         'detail': u'写后管控段硬检未通过（库已写, 标不可用）: %s'
                                   % u','.join(result['checkErrors'])})
        result['workerStatus'] = 'BLOCKED'
        return result

    residuals = list(sc09_after.get('items') or [])
    result['residuals'] = residuals
    result['pendingChecks'] = dict(post_pending)
    if residuals:
        result['pending'] = dict(post_pending)
        result['pending'][SC09_CHECK] = residuals
    result['boundaryParts'] = len(boundary_final)
    result['ghdltb'] = summarize_layer(post_land)
    result['gkbj'] = summarize_layer(post_boundary)
    result['stageComplete'] = not review and not residuals
    result['workerStatus'] = 'PASS'
    return result


S2_VERIFY_CHECK = u'保留兑现'
S2_VERIFY_SCOPE = (u'本段通过 = 只核本次 S2 输入／输出与承接的已核事实（单参照＝S2 '
                   u'输入）; 不是整链通过, 不是官方质检通过, 更不是「SC-01…SC-19 全过」')
S2_VERIFY_NOT_RUN = (
    u'地类判据与地类写库（属 S1: verify 只读, 不重跑地类、不修几何、不重编）',
    u'R07 补写与地类派生量（属 S1）',
    u'独立 verify 的并入几何复核（未实现: 未复核并入）',
    u'形状判定的长宽比那一半（未实现: 只实现等效宽度 < 0.2 m）',
    u'母版参照 SC-16／SC-19 母版那一份（属修正链, 本命令没有母版）',
    u'问题库参照 SC-09 分组／SC-10 改动范围（属修正链, 本命令没有问题库）',
)


def _final_keep_name(record, layer):
    field = u'GHDLMC' if layer == GHDLTB_LAYER else u'GKBJLXMC'
    return to_unicode((record.get('fields') or {}).get(field)) or u''


def _resolve_final_keep_records(engine, selected_rows, layers, tolerance=1e-6):
    """把**绑定的台账保留行**对齐到终态库的真实要素（BSM／OBJECTID／面积）。

    `layers` 是 `{'GHDLTB': 终态记录, 'GKBJ': 终态记录}`（`read_pair_layer` 的 v6 形状,
    已带 `oid`）。每条保留行按层与类别先走「面积＋质心」精确匹配; 未命中（保留块吸收了
    并入它的同类邻居而长大）再走 `_ledger_row_matches_geometry`（台账质心落在终态要素
    内且终态面积不小于台账面积）。

    三条硬约束:

    * **绝不**拿台账旧 `主键` 冒充终态 `BSM`: 匹配不到就记入 `unresolved`,
      由 `clean verify` 在填报单告警区点名, 交人对着终态库核对;
    * 多块相邻同类保留融合成**同一个终态要素**时按 `(层, OBJECTID)` 聚合为 1 条, 合并
      来源块号与规则——这是融合的正常结果, 不误判冲突;
    * 终态面积已 `>= 16 m²` 的（官方 3501 不报）只计 `grownNonSliverCount`, 不列入
      待填报清单。
    """
    aggregated = {}
    unresolved = []
    for row in selected_rows or []:
        layer = to_unicode(row.get(u'层')) or u''
        records = layers.get(layer) or []
        if not records:
            unresolved.append({u'层': layer, u'块号': to_unicode(row.get(u'块号')) or u'',
                               'reason': u'本层没有终态记录'})
            continue
        row_area = ledger_area(row) or 0.0
        point = _centroid_xy(ledger_centroid(row))
        row_name = to_unicode(
            row.get(u'自身地类' if layer == GHDLTB_LAYER else u'自身类别')) or u''
        limit = max(tolerance, row_area * 1e-6, LEDGER_AREA_HALF_UNIT + 1e-9)
        exact = []
        loose = []
        for record in records:
            if row_name and _final_keep_name(record, layer) != row_name:
                continue
            record_area = engine.area(record['geometry'])
            same_area = abs(record_area - row_area) <= limit
            if same_area and point is not None:
                record_point = _centroid_key(engine, record['geometry'])
                got = _centroid_xy(record_point)
                if got is not None and abs(got[0] - point[0]) <= 0.02 and \
                        abs(got[1] - point[1]) <= 0.02:
                    exact.append(record)
                    continue
            if _ledger_row_matches_geometry(engine, row, record['geometry']):
                loose.append(record)
        if len(exact) == 1:
            record = exact[0]
        elif not exact and len(loose) == 1:
            record = loose[0]
        else:
            unresolved.append({
                u'层': layer, u'块号': to_unicode(row.get(u'块号')) or u'',
                'reason': (u'精确匹配 %d 个、质心包含匹配 %d 个, 无法唯一定位终态要素'
                           % (len(exact), len(loose)))})
            continue
        oid = record.get('oid')
        bsm = to_unicode((record.get('fields') or {}).get('BSM')) or u''
        if oid is None or not bsm:
            unresolved.append({
                u'层': layer, u'块号': to_unicode(row.get(u'块号')) or u'',
                'reason': u'终态要素缺 OBJECTID 或 BSM'})
            continue
        key = (layer, int(oid))
        item = aggregated.get(key)
        block = to_unicode(row.get(u'块号')) or u''
        if item is None:
            aggregated[key] = {
                'layer': layer, 'objectId': int(oid), 'bsm': bsm,
                'className': _final_keep_name(record, layer),
                'finalArea': round(engine.area(record['geometry']), 4),
                'rule': to_unicode(row.get(u'规则')) or u'',
                'caseCode': to_unicode(row.get(u'依据')) or u'',
                'sourceBlocks': [block] if block else [],
                'decisionSource': to_unicode(row.get(u'取用')) or u'',
            }
            continue
        if block and block not in item['sourceBlocks']:
            item['sourceBlocks'].append(block)
        if not item['rule']:
            item['rule'] = to_unicode(row.get(u'规则')) or u''
        if not item['caseCode']:
            item['caseCode'] = to_unicode(row.get(u'依据')) or u''
    items = []
    grown = 0
    for key in sorted(aggregated):
        item = aggregated[key]
        if float(item['finalArea']) >= SLIVER_MAX_AREA:
            # 吸收并入邻居后已不是碎面: 官方 3501 不报, 列进来反而让人对不上报错行。
            grown += 1
            continue
        items.append(item)
    items.sort(key=lambda entry: (entry.get('layer') or u'',
                                  int(entry.get('objectId') or 0)))
    return {'items': items, 'grownNonSliverCount': grown,
            'unresolved': unresolved, 'selected': len(selected_rows or [])}


def run_clean_boundary_verify(job):
    """S2 独立终态复核: 只读本次两端, 单参照＝S2 输入, **永不写库**。

    `job` 里的两端都是 py3 复制出来的 ASCII 运算副本; 本函数不打开任何真实路径,
    也就不可能改到人手里的库。
    """
    problems = []
    WRITE_FACTS.update({'started': False, 'completed': False, 'mode': 'clean'})
    result = {'workerStatus': 'PASS', 'problems': problems, 'mode': 'clean',
              'stage': CLEAN_STAGE_BOUNDARY, 'verifyOnly': True,
              'planOnly': False, 'judged': False,
              'written': False, 'writeStarted': False,
              'selfcheck': {}, 'review': [], 'residuals': [], 'keeps': [],
              'sc09': {}, 'landStable': {}, 'checkErrors': [],
              'pending': {}, 'gkbj': {}, 'ghdltb': {},
              'manualKeepsConsulted': 0, 'verifyScope': S2_VERIFY_SCOPE,
              'exceptionKeeps': {'items': [], 'grownNonSliverCount': 0,
                                 'unresolved': [], 'selected': 0},
              'verifyNotRun': list(S2_VERIFY_NOT_RUN)}
    input_db = job.get('villageDb')
    output_db = job.get('verifyDb')
    scratch = job['scratch']
    tolerance = float(job.get('absoluteTolerance', 1e-6))
    derivation_mode = to_unicode(job.get('gkbjDerivation')) or None

    if not output_db:
        problems.append({'code': 'VERIFY_NO_OUTPUT',
                         'detail': u'verify 没有本次输出库: 只核本次两端的结论无从下, '
                                   u'停下报告'})
        result['workerStatus'] = 'BLOCKED'
        return result
    try:
        same = os.path.normcase(os.path.abspath(output_db)) == \
            os.path.normcase(os.path.abspath(input_db))
    except Exception:                                          # noqa: BLE001
        same = False
    if same:
        problems.append({'code': 'VERIFY_SAME_DB',
                         'detail': u'输入库与输出库是同一份路径: 本段要核的是两份不同的'
                                   u'库（S2 的进与出）, 停下报告'})
        result['workerStatus'] = 'BLOCKED'
        return result

    in_boundary = feature_class_path(input_db, GKBJ_LAYER)
    in_land = feature_class_path(input_db, GHDLTB_LAYER)
    in_cjdcq = feature_class_path(input_db, 'CJDCQ')
    in_jq = feature_class_path(input_db, 'JQDLTB')
    out_boundary = feature_class_path(output_db, GKBJ_LAYER)
    out_land = feature_class_path(output_db, GHDLTB_LAYER)
    for name, path in (('输入 GKBJ', in_boundary), ('输入 GHDLTB', in_land),
                       ('输入 CJDCQ', in_cjdcq), ('输出 GKBJ', out_boundary),
                       ('输出 GHDLTB', out_land)):
        if path is None:
            problems.append({'code': 'MISSING_TARGET_LAYER',
                             'detail': u'%s 找不到: 核不了本段的两端' % name})
    if in_jq is None:
        problems.append({'code': 'MISSING_BASELINE_LAYER',
                         'detail': u'输入库中找不到 JQDLTB（基期取不到, 停下报告）'})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    land_fields = ghdltb_field_names(out_land)
    missing = [name for name in ('BSM', 'GHDLBM', 'GHDLMC')
               if name not in land_fields]
    if missing:
        problems.append({'code': 'MISSING_FIELD',
                         'detail': u'输出 GHDLTB 缺必要字段 %s: 停下报告, 不猜、不补'
                                   % u'、'.join(missing)})
    jq_fields = [name for name in ('JQDLBM', 'JQDLMC') if find_field(in_jq, name)]
    if len(jq_fields) != 2:
        problems.append({'code': 'MISSING_BASELINE_FIELD',
                         'detail': u'JQDLTB 缺 JQDLBM/JQDLMC, 基期地类取不到, '
                                   u'停下报告'})
    for side, path in (('输入', in_boundary), ('输出', out_boundary)):
        if not find_field(path, 'GKBJLXDM') or \
                not find_field(path, 'GKBJLXMC'):
            problems.append({'code': 'MISSING_CONTEXT_FIELD',
                             'detail': u'%s GKBJ 缺 GKBJLXDM／GKBJLXMC: 这一端没有可'
                                       u'核的类别' % side})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    ledger = [dict(row) for row in (job.get('previousLedger') or [])
              if isinstance(row, dict)]
    result['ledgerInheritedRows'] = len(ledger)

    if not arcpy.Exists(scratch):
        arcpy.CreateFileGDB_management(os.path.dirname(scratch),
                                       os.path.basename(scratch))
    spatial_reference = getattr(arcpy.Describe(out_boundary),
                                'spatialReference', None)
    engine = ArcpyW3Engine(scratch, spatial_reference, tolerance)
    pair = PairEngine(engine)

    gkbj_fields = ghdltb_field_names(out_boundary)
    in_boundary_records = read_layer_records(in_boundary,
                                             ghdltb_field_names(in_boundary))
    land_pair = read_pair_layer(out_land, land_fields)
    boundary_pair = read_pair_layer(out_boundary, gkbj_fields)
    land_final = pair_records_to_flat(land_pair)
    boundary_final = pair_records_to_flat(boundary_pair)
    jq_records = read_pair_layer(in_jq, jq_fields)
    cjdcq_line = village_boundary(engine, in_cjdcq)
    ctx = {'jq_records': jq_records, 'cjdcq': cjdcq_line,
           'sanxian_polygons': sanxian_polygons(boundary_pair)}

    # ---- 保留兑现: 资格只来自**有效决定集合 + 承接的已核事实**, 几何取自 plan ----
    entries = [dict(item) for item in (job.get('manualKeeps') or [])
               if isinstance(item, dict)]
    keeps, keep_check = verify_manual_keeps(engine, entries, land_final,
                                            boundary_final)
    result['keeps'] = [{u'块号': item.get(u'块号'), u'层': item.get(u'层')}
                       for item in keeps]
    result['manualKeepsConsulted'] = len(keeps)

    # ---- 只写 GKBJ 的独立证据: 地类层的稳定摘要（OID＋属性＋几何）两端一致 ----
    land_before = table_digest(in_land, True)
    land_after = table_digest(out_land, True)
    result['landStable'] = {
        'ok': (land_before.get('sha256') == land_after.get('sha256')
               and land_before.get('count') == land_after.get('count')),
        'before': land_before, 'after': land_after,
        'note': S2_LAND_LAYER_NOTE}

    # ---- 判过的那一组: 与 S2 apply 用**同一个** `_boundary_checks`（单参照＝输入）----
    result['gkbjDerivation'] = derivation_mode
    checks = _boundary_checks(engine, land_final, boundary_final, ledger,
                              tolerance, keeps, None,
                              in_boundary_records, in_jq)
    checks['SC-15'] = _sc15_fact(engine, in_boundary_records, boundary_final,
                                 ledger, tolerance)
    checks[S2_VERIFY_CHECK] = keep_check
    checks['GHDLTB'] = {'ok': result['landStable']['ok'], 'blocking': True,
                        'detail': result['landStable']}
    result['selfcheck'] = checks

    # ---- SC-09 重判（全量）: 已核人工保留照旧豁免, 不误报成残留 ----
    sc09 = sc09_residuals(engine, {'landuse': land_pair,
                                   'boundary': boundary_pair}, ctx,
                          blocks=job.get('planBlocks'),
                          decided=[to_unicode(item) or u''
                                   for item in (job.get('decided') or [])],
                          manual_keeps=keeps)
    result['sc09'] = sc09
    result['residuals'] = list(sc09.get('items') or [])

    errors = []
    for name in ('SC-13', 'SC-13b', 'SC-14', 'SC-11b', 'SC-16',
                 'SC-19', S2_VERIFY_CHECK):
        item = checks.get(name) or {}
        if item.get('blocking') is False:
            continue
        if not item.get('ok'):
            errors.append(name)
    if not result['landStable']['ok']:
        errors.append('GHDLTB')
    for item in sc09.get('errors') or []:
        code = to_unicode(item.get('code')) or u''
        if code:
            errors.append(code)
    result['checkErrors'] = sorted(set(errors))

    if sc09.get('items'):
        problems.append({
            'code': 'SC09_RESIDUAL',
            'detail': u'SC-09 残留 %d 条: 还能处置却没处置的对象存在, 本段不可判通过'
                      u'（全量明细见本次残留清单）; 这不是「写坏了」, 也不是通过'
                      % len(sc09['items'])})
    if errors:
        problems.append({
            'code': 'VERIFY_CHECK_FAILED',
            'detail': u'本段不可判通过（只读复核, 两端未改）: %s'
                      % u','.join(sorted(set(errors)))})
    if problems:
        result['workerStatus'] = 'BLOCKED'
        return result

    # ---- 保留例外对齐终态: 只在本段全部闸门通过后做, 不改任何库 ----
    selected_rows = [dict(item) for item in (job.get('selectedKeepRows') or [])
                     if isinstance(item, dict)]
    resolved = _resolve_final_keep_records(
        engine, selected_rows,
        {GHDLTB_LAYER: land_pair, GKBJ_LAYER: boundary_pair}, tolerance)
    result['exceptionKeeps'] = resolved
    # 定位不到终态要素的保留行只记事实: 出单, 未匹配清单随单交人核对, 不拿旧台账
    # 主键冒充终态 BSM; 不因此整段不出单。
    result['unmatchedKeeps'] = len(resolved['unresolved'])

    result['gkbj'] = summarize_layer(out_boundary)
    result['ghdltb'] = summarize_layer(out_land)
    result['judged'] = True
    result['workerStatus'] = 'PASS'
    return result


def main():
    job_path = sys.argv[1]
    with codecs.open(job_path, 'r', 'utf-8') as stream:
        job = json.load(stream)
    out_path = job['result']
    try:
        mode = job.get('mode')
        if mode == 'clean':
            payload = run_clean(job)
        else:
            raise WorkerError('unsupported mode')
    except Exception:
        payload = {'workerStatus': 'FAILED', 'classes': [], 'locate': [],
                   'problems': [{'code': 'WORKER_EXCEPTION',
                                 'detail': to_unicode(traceback.format_exc())}],
                   'notes': [], 'spatialRef': {}}
        # A2: 「已经动过库」是这一轮的事实, 顶层兜底也得把它交出去——否则 py3 只看到
        # 「没有 written」, 会把半写当成没写, 提示人原地补答重跑。
        payload.update(write_facts())
    write_result(out_path, payload)
    return 0 if payload.get('workerStatus') == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
