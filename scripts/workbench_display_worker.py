# -*- coding: utf-8 -*-
"""审批台展示快照 worker（py2 / ArcGIS Desktop 10.8）。

由 `workbench_display.py` 以**一次**子进程调用：读它给的**输入副本**（只读），按
`sliver_rules.identity_of` 的实质身份把本轮 plan 的块与候选对回原生要素，导出图面
几何、逐候选共边与偏离提醒、两层的对应关系。不判定、不选目标、不写库、不改副本。

    <ArcGIS python> workbench_display_worker.py <request.json> <response.json>

分工（本文件只做这三件事）：

* **对象**：两层（`GHDLTB`／`GKBJ`）当前输入的每条记录 → 完整原生 payload、面积、
  名称／编码、面内点（`labelPoint`）与真质心（`trueCentroid`）、可渲染状态。
* **逐候选**：plan 里每个块的每个候选 → 原生线交（`dimension=2`）的共边几何与
  长度、显示锚点（共边线中点）、偏离提醒（判据复用 `sliver_rules`，不另写一套）。
* **对应关系**：`GKBJ` 与 `GHDLTB` 一次求交，两个方向各出一份——管控面看它压在
  哪些地类上（对应地类），地类面看它被哪些管控分区覆盖（对应分区），都按交面积
  降序并保留全部条目（只作看图解释，不授权合并）。

判据全部在 `sliver_rules`（身份、三线、偏离）与 `arcpy_spatial_ops`（原生读取
原语）里；这里只做「按身份对号 + 取原生值」。**不重新选候选、不放宽容差**：plan
说什么就核什么，兑现不了就抛 `DisplayError` 让导出停下（`DISPLAY_*` 码）。

可测试性：判据与装配函数都不碰 arcpy（几何原语走传入的 `engine`），所以 py3 测试
可以在**替身引擎**下 import 本模块直接跑；`main()` 是唯一读库入口。
"""

import json
import os
import sys
import time
import traceback

import arcpy

import arcpy_spatial_ops as native
import sliver_rules

SCHEMA_REQUEST = 'fjrp.review.workbench.display.request/1'
SCHEMA_RESULT = 'fjrp.review.workbench.display.worker/1'

LAYERS = (u'GHDLTB', u'GKBJ')
ROLE_OF_LAYER = {u'GHDLTB': sliver_rules.ROLE_LANDUSE,
                 u'GKBJ': sliver_rules.ROLE_BOUNDARY}
NAME_FIELD = {u'GHDLTB': u'GHDLMC', u'GKBJ': u'GKBJLXMC'}
CODE_FIELD = {u'GHDLTB': u'GHDLBM', u'GKBJ': u'GKBJLXDM'}
VILLAGE_LAYERS = (u'CJDCQ', u'CJDCQJX')

# 沿边接触的最小噪声：原实现按 `4 * 1e-9 * 周长` 折算坐标偏差。本 worker
# 不重构几何（直接用原生面交），偏差项为零，只剩这个最小过滤。
LINK_GUARD = 4e-9

# 偏离提醒的措辞（判据在 `sliver_rules`；这里只把「选择这个候选会怎样」说清楚）。
# 不宣称一定能过或一定失败：写前保护是执行端的事，页面只提醒代价。
DEVIATION_TEXT = {
    sliver_rules.DEVIATION_SHRINK:
        u'本次选择会缩小原管控区范围（人工偏离：缩小管控区）；写前保护检查仍生效。',
    sliver_rules.DEVIATION_EXPAND:
        u'本次选择会扩大管控区范围（人工偏离：扩大管控区）；写前保护与派生检查仍生效。',
    sliver_rules.DEVIATION_R6_OUT:
        u'R6（自身即三线）人工改判并出；写前保护检查不会因此免除。',
    sliver_rules.DEVIATION_CROSS_Z:
        u'跨城镇开发边界并入；写前保护检查仍生效。',
}


class DisplayError(Exception):
    """可直接转成导出端可见的失败；明细留在私有结果 JSON 里。"""

    def __init__(self, code, detail=None):
        Exception.__init__(self, u'%s: %s' % (code, detail or u''))
        self.code = code
        self.detail = detail or u''


# ---------------------------------------------------------------------------
# 几何 payload → 二维绘图资料
# ---------------------------------------------------------------------------

def shape_of(payload):
    return (payload or {}).get('shape') or {}


def draw_parts(payload):
    """payload → `[[[x, y], ...], ...]`；不可可靠呈现时返回 None。

    只读每点**前两维**：带 Z／M 的直线环／路径照常显示，完整原生 payload 与原生
    计算都不变。曲线（`curveRings`／`curvePaths`）本批不渲染，也不线性化源几何。
    """
    shape = shape_of(payload)
    if 'curveRings' in shape or 'curvePaths' in shape:
        return None
    parts = shape.get('rings')
    if parts is None:
        parts = shape.get('paths')
    if not isinstance(parts, list) or not parts:
        return None
    out = []
    for part in parts:
        if not isinstance(part, list) or len(part) < 2:
            return None
        ring = []
        for point in part:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                return None
            x, y = point[0], point[1]
            if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
                return None
            ring.append([float(x), float(y)])
        out.append(ring)
    return out


def render_status(payload):
    """`(status, error)`：`available` 或 `unsupported`（附原因）。"""
    shape = shape_of(payload)
    if not shape:
        return 'unsupported', u'几何 payload 为空'
    if 'curveRings' in shape or 'curvePaths' in shape:
        return 'unsupported', u'曲线几何（curveRings／curvePaths）本批不渲染'
    if draw_parts(payload) is None:
        return 'unsupported', u'几何没有可绘制的 rings／paths（或含非数值坐标）'
    return 'available', None


def _point_of(geometry, name):
    try:
        point = getattr(geometry, name)
    except Exception:
        return None
    if point is None:
        return None
    try:
        return [float(point.X), float(point.Y)]
    except Exception:
        return None


def _bbox_touch(first, second, pad=sliver_rules.EPS):
    if not first or not second:
        return False
    return not (first[2] + pad < second[0] or second[2] + pad < first[0] or
                first[3] + pad < second[1] or second[3] + pad < first[1])


# ---------------------------------------------------------------------------
# 身份对号
# ---------------------------------------------------------------------------

def index_records(engine, role, records):
    """`{identity: [record, ...]}`；身份由 `sliver_rules.identity_of` 唯一算法给。"""
    index = {}
    for record in records or []:
        identity = sliver_rules.identity_of(engine, record, role)
        record['identity'] = identity
        index.setdefault(identity, []).append(record)
    return index


def require_unique(index, identity, code, label=u''):
    """plan 引用的源／候选必须**唯一**命中；不唯一就是绑定失败，不猜。"""
    hits = index.get(identity) or []
    if len(hits) != 1:
        raise DisplayError(
            code, u'%s身份命中 %d 个要素（必须恰好 1 个）：不猜，停下报告'
                  % (label, len(hits)))
    return hits[0]


# ---------------------------------------------------------------------------
# 逐条记录 / 逐候选 / 两层对应关系
# ---------------------------------------------------------------------------

def object_fact(engine, layer, role, record):
    """一条原生记录 → `objects[]` 的条目（只取原生值，不重算面积／质心判身份）。"""
    geometry = record.get('geometry')
    payload = engine.payload(geometry)
    status, error = render_status(payload)
    fields = record.get('fields') or {}
    interior = _point_of(geometry, 'labelPoint')
    centre = _point_of(geometry, 'trueCentroid')
    if status == 'available' and interior is None:
        # 没有面内点就没有标签初始锚点，也画不出「这块在哪」——按不可呈现处理。
        status = 'unsupported'
        error = u'取不到面内点（labelPoint）'
    return {
        'layer': layer,
        'sourceOid': record.get('oid'),
        'identity': record.get('identity'),
        'geometry': payload,
        'area': float(engine.area(geometry)),
        'name': sliver_rules.to_unicode(fields.get(NAME_FIELD[layer])) or u'',
        'code': sliver_rules.to_unicode(fields.get(CODE_FIELD[layer])) or u'',
        'ssbjlx': sliver_rules.to_unicode(fields.get('SSBJLX')) or None,
        'interiorPoint': interior,
        'trueCentroid': centre,
        'renderStatus': status,
        'renderError': error,
    }


def deviation_fact(role, engine, source, target, block):
    """一对源／目标的偏离提醒：`{status, code, detail}`。

    判据复用执行端那一份（管控 `_boundary_deviation`、地类 `_landuse_deviation`），
    不在展示侧另判一套。单对计算失败只让这一对 `status=missing`——**不是「无风险」**。
    """
    auto = block.get('auto') or {}
    try:
        if role == sliver_rules.ROLE_BOUNDARY:
            code = sliver_rules._boundary_deviation(source, target)
        else:
            code = sliver_rules._landuse_deviation(
                engine, source, target, ('merge', auto.get('rule') or u''))
    except Exception as error:                      # noqa: BLE001 - 单对失败降级
        return {'status': 'missing', 'code': None,
                'detail': u'偏离提醒未取得（%s）；写前保护仍生效。'
                          % sliver_rules.to_unicode(error)}
    return {'status': 'available', 'code': code,
            'detail': DEVIATION_TEXT.get(code, u'')}


def pair_fact(engine, source, target, block, candidate, role):
    """一个候选的共边事实：原生线交几何、长度、显示锚点与偏离提醒。"""
    geometry = source.get('geometry')
    other = target.get('geometry')
    line = geometry.intersect(other, 2)            # 2 = 线交（4 才是面交）
    length = float(line.length) if line is not None else 0.0
    if line is None or length <= 0:
        raise DisplayError(
            'DISPLAY_SHARED_GEOMETRY',
            u'块 %s 的候选 %s 没有正长度共边：plan 的候选在这份输入上兑现不了'
            % (block.get('id'), candidate.get('id')))
    midpoint = line.positionAlongLine(0.5, True)
    point = midpoint.firstPoint if midpoint is not None else None
    anchor = [float(point.X), float(point.Y)] if point is not None else None
    if anchor is None:
        raise DisplayError('DISPLAY_SHARED_ANCHOR',
                           u'块 %s 的候选 %s 取不到共边中点'
                           % (block.get('id'), candidate.get('id')))
    return {
        'blockId': block.get('id'),
        'candidateId': candidate.get('id'),
        'sourceIdentity': block.get('identity'),
        'targetIdentity': candidate.get('identity'),
        'sharedLine': engine.payload(line),
        'sharedLength': length,
        'anchor': anchor,
        'deviation': deviation_fact(role, engine, source, target, block),
    }


def link_facts(engine, zones, lands):
    """两层之间的覆盖关系，按两个方向各出一条：管控面 → 对应地类、地类面 → 对应分区。

    一次求交，两侧都只读原生面交面积。面积**直接读原生 `.area`**，不走共享
    `engine.area`：后者把异常吞成零，在这里就分不清「求值失败」和「正常无交面」——
    辅助资料坏了会被显示成「这块没有对应关系」。读取失败落 `missing`，真正的零面积
    相交（含 `None` 交面）仍是 `available, n=0`。

    `items` 全量保留（不截断）：真实项目里一块地类可能被二十几个管控面切碎，
    只留最大的那条会把「生态保护红线占 30%」这类事实藏掉。
    """
    zone_side = {}
    land_side = {}
    failures = {}

    def key_of(record):
        # 生产路径带实质身份；测试替身与旧记录可能只有 key／oid，逐级兜底。
        return record.get('identity') or record.get('key') or record.get('oid')

    for zone in zones or []:
        key = key_of(zone)
        try:
            geometry = zone.get('geometry')
            zone_extent = engine.extent(geometry)
            zone_area = float(geometry.area)
            guard = max(LINK_GUARD * float(engine.perimeter(geometry)), 1e-9)
            pieces = []
            for land in lands or []:
                if not _bbox_touch(zone_extent, engine.extent(land.get('geometry'))):
                    continue
                cover_geometry = engine.intersect(geometry, land.get('geometry'))
                cover = 0.0 if cover_geometry is None else float(cover_geometry.area)
                if cover <= guard:
                    continue
                pieces.append((land, cover))
            # 交面积降序、对方源 OID 升序：两侧的主次都按同一口径排。
            pieces.sort(key=lambda item: (-item[1], item[0].get('oid') or 0))
            zone_side[key] = (zone, zone_area, pieces)
            for land, cover in pieces:
                land_side.setdefault(key_of(land), []).append((zone, cover))
        except Exception as error:                  # noqa: BLE001 - 辅助资料失败降级
            detail = sliver_rules.to_unicode(error)[:200] or u'对应关系计算失败（原生异常无消息）'
            failures[key] = detail

    def name_of(record, layer):
        return sliver_rules.to_unicode(
            (record.get('fields') or {}).get(NAME_FIELD[layer])) or u''

    def fact(layer, record, items, total_covered, owner_area,
             missing_error=None, partial_error=None):
        key = record.get('identity')
        out = {'layer': layer, 'identity': key, 'sourceOid': record.get('oid'),
               'status': 'available', 'error': None,
               'name': u'', 'n': 0, 'share': None, 'covered': 0.0,
               'coverRatio': None, 'items': []}
        if missing_error:
            out.update({'status': 'missing', 'error': missing_error,
                        'covered': None, 'items': []})
            return out
        if partial_error is not None:
            # 一部分求交失败：已算出来的照常给，另标「不完整」。
            # 既不把「算不出来」说成「没有」，也不因为一条坏面丢掉其余可用事实。
            out['status'] = 'partial'
            out['error'] = partial_error
        out['n'] = len(items)
        out['covered'] = round(total_covered, 4)
        out['coverRatio'] = round(total_covered / owner_area, 4) if owner_area else None
        if items:
            out['items'] = items
            out['name'] = items[0]['name']
            out['share'] = items[0]['share']
        return out

    results = []
    for zone in zones or []:
        key = key_of(zone)
        if key in failures:
            results.append(fact('GKBJ', zone, [], 0.0, None, failures[key]))
            continue
        if key not in zone_side:
            results.append(fact('GKBJ', zone, [], 0.0, None,
                                u'对应地类未计算（本层求交未执行）'))
            continue
        _, zone_area, pieces = zone_side[key]
        items = [{'oid': land.get('oid'), 'name': name_of(land, 'GHDLTB'),
                  'cover': round(cover, 4),
                  'share': round(cover / zone_area, 6) if zone_area else 0.0}
                 for land, cover in pieces]
        results.append(fact('GKBJ', zone, items, sum(cover for _, cover in pieces), zone_area))

    for land in lands or []:
        pieces = land_side.get(key_of(land)) or []

        try:
            land_area = float(land.get('geometry').area)
        except Exception:                           # noqa: BLE001 - 辅助资料失败降级
            results.append(fact('GHDLTB', land, [], 0.0, None, u'地类面积读取失败'))
            continue
        pieces = sorted(pieces, key=lambda item: (-item[1], item[0].get('oid') or 0))
        items = [{'oid': zone.get('oid'), 'name': name_of(zone, 'GKBJ'),
                  'cover': round(cover, 4),
                  'share': round(cover / land_area, 6) if land_area else 0.0}
                 for zone, cover in pieces]
        if items:
            note = (u'%d 条管控面对应关系求交失败，覆盖情况不完整' % len(failures)
                    if failures else None)
            results.append(fact('GHDLTB', land, items, sum(cover for _, cover in pieces),
                                land_area, partial_error=note))
        elif failures:
            results.append(fact('GHDLTB', land, [], 0.0, None,
                                u'对应分区未取得（管控层求交失败）'))
        else:
            results.append(fact('GHDLTB', land, items, 0.0, land_area))

    return results


def zone_link(engine, zone, lands):
    """单条管控面 → 它的「对应地类」事实（只关心这一侧时用）。"""
    for item in link_facts(engine, [zone], lands):
        if item.get('layer') == u'GKBJ':
            return item
    return None


def land_link(engine, land, zones):
    """单条地类面 → 它的「对应分区」事实（只关心这一侧时用）。"""
    for item in link_facts(engine, zones, [land]):
        if item.get('layer') == u'GHDLTB':
            return item
    return None


def village_fact(engine, records):
    """村界辅助几何：命中一个层即用，都无则记资料缺失（不新增 clean 准入）。"""
    if not records:
        return {'status': 'missing',
                'error': u'本段输入里找不到村界层（CJDCQ／CJDCQJX）',
                'rings': []}
    rings = []
    try:
        for record in records:
            parts = draw_parts(engine.payload(record.get('geometry')))
            if parts is None:
                return {'status': 'missing',
                        'error': u'村界几何不可呈现（曲线或非数值坐标）', 'rings': []}
            rings.extend(parts)
    except Exception as error:                      # noqa: BLE001 - 仅辅助资料降级
        return {'status': 'missing',
                'error': sliver_rules.to_unicode(error)[:200], 'rings': []}
    return {'status': 'available', 'error': None, 'rings': rings}


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------

def _count_vertices(objects):
    total = 0
    for item in objects:
        parts = draw_parts(item.get('geometry'))
        for part in parts or []:
            total += len(part)
    return total


def build_display(document, plan_sha, input_sha, records, engine, village_records=None):
    """plan + 原生记录 → `display` 段（不含 planSha256 等绑定字段的核对）。"""
    started = time.time()
    metrics = {'processes': 1, 'objects': {}, 'vertices': 0, 'pairs': 0,
               'links': 0, 'villageFeatures': len(village_records or []),
               'seconds': {}}

    objects = []
    lookup = {}
    for layer in LAYERS:
        role = ROLE_OF_LAYER[layer]
        rows = records.get(layer) or []
        stamp = time.time()
        index = index_records(engine, role, rows)
        metrics['seconds']['identity_' + layer] = round(time.time() - stamp, 3)
        metrics['objects'][layer] = len(rows)
        for identity, hits in index.items():
            for record in hits:
                lookup.setdefault((layer, identity), []).append(record)
        for record in rows:
            objects.append(object_fact(engine, layer, role, record))
    metrics['vertices'] = _count_vertices(objects)

    by_key = {}
    for item in objects:
        by_key.setdefault((item['layer'], item['identity']), []).append(item)

    def require_renderable(layer, identity, label):
        facts = by_key.get((layer, identity)) or []
        if len(facts) != 1:
            raise DisplayError('DISPLAY_IDENTITY_BINDING',
                               u'%s身份命中 %d 条记录（必须恰好 1 条）'
                               % (label, len(facts)))
        if facts[0]['renderStatus'] != 'available':
            raise DisplayError(
                'DISPLAY_GEOMETRY_UNSUPPORTED',
                u'%s不可呈现：%s' % (label, facts[0].get('renderError') or u''))

    stamp = time.time()
    pairs = []
    for block in document.get('blocks') or []:
        layer = block.get('layer')
        role = ROLE_OF_LAYER.get(layer)
        if role is None:
            raise DisplayError('DISPLAY_BLOCK_LAYER',
                               u'块 %s 的层 %r 不在两层范围内'
                               % (block.get('id'), layer))
        source = require_unique(lookup, (layer, block.get('identity')),
                                'DISPLAY_IDENTITY_BINDING', u'块 %s 的源' % block.get('id'))
        payload = engine.payload(source.get('geometry'))
        if payload != block.get('geometry'):
            raise DisplayError(
                'DISPLAY_BLOCK_GEOMETRY',
                u'块 %s 的原生几何 payload 与 plan 记的不一致' % block.get('id'))
        require_renderable(layer, block.get('identity'), u'块 %s 的源' % block.get('id'))
        for candidate in block.get('candidates') or []:
            target = require_unique(
                lookup, (layer, candidate.get('identity')), 'DISPLAY_IDENTITY_BINDING',
                u'块 %s 的候选 %s' % (block.get('id'), candidate.get('id')))
            require_renderable(layer, candidate.get('identity'),
                               u'块 %s 的候选 %s' % (block.get('id'), candidate.get('id')))
            pairs.append(pair_fact(engine, source, target, block, candidate, role))
    metrics['seconds']['pairs'] = round(time.time() - stamp, 3)
    metrics['pairs'] = len(pairs)

    stamp = time.time()
    lands = [record for record in (records.get(u'GHDLTB') or [])]
    links = link_facts(engine, records.get(u'GKBJ') or [], lands)
    metrics['seconds']['links'] = round(time.time() - stamp, 3)
    metrics['links'] = len(links)

    stamp = time.time()
    village = village_fact(engine, village_records)
    metrics['seconds']['village'] = round(time.time() - stamp, 3)
    metrics['seconds']['total'] = round(time.time() - started, 3)

    return {
        'schema': u'fjrp.review.workbench.display/2',
        'planSha256': plan_sha,
        'inputSha256': input_sha,
        'stage': document.get('stage'),
        'layers': list(document.get('layers') or []),
        'approvalFacts': document,
        'objects': objects,
        'pairs': pairs,
        'village': village,
        'links': links,
        'metrics': metrics,
    }


# ---------------------------------------------------------------------------
# 原生读取（唯一碰 arcpy 的入口）
# ---------------------------------------------------------------------------

def _pair_record(row, role):
    """`read_layer_records` 的扁平记录 → `sliver_rules` 认的 `{'key','geometry','fields'}`。"""
    fields = {}
    for name in sliver_rules.IDENTITY_FIELDS[role]:
        fields[name] = row.get(name)
    return {'key': sliver_rules.to_unicode(row.get('oid')),
            'geometry': row.get('geometry'), 'fields': fields,
            'oid': row.get('oid')}


def read_layer(mdb, layer):
    role = ROLE_OF_LAYER[layer]
    path = native.feature_class_path(mdb, layer)
    if path is None:
        raise DisplayError('DISPLAY_LAYER_MISSING', u'本段输入里找不到 %s' % layer)
    rows = native.read_layer_records(path, list(sliver_rules.IDENTITY_FIELDS[role]))
    return [_pair_record(row, role) for row in rows], path


def read_village(mdb):
    """村界按 `CJDCQ`、`CJDCQJX` 顺序寻找；命中一个即用。只读几何。"""
    for name in VILLAGE_LAYERS:
        path = native.feature_class_path(mdb, name)
        if path is None:
            continue
        rows = native.read_layer_records(path, [])
        return [{'key': u'', 'geometry': row.get('geometry'), 'fields': {},
                 'oid': row.get('oid')} for row in rows]
    return []


def run(request):
    """按请求读副本、装配 display；返回 `(display, metrics)`。"""
    document = request.get('plan') or {}
    copy_path = request.get('inputCopy')
    if not copy_path or not os.path.isfile(copy_path):
        raise DisplayError('DISPLAY_INPUT_COPY', u'输入副本不存在：%s' % copy_path)
    records = {}
    paths = {}
    for layer in LAYERS:
        records[layer], paths[layer] = read_layer(copy_path, layer)
    village_error = None
    try:
        village = read_village(copy_path)
    except Exception as error:                      # noqa: BLE001 - 仅辅助读取降级
        village = []
        village_error = sliver_rules.to_unicode(error)[:200]
    reference = arcpy.Describe(paths[u'GHDLTB']).spatialReference
    # `ArcpyW3Engine` 的暂存工作空间只给 Dissolve 用；展示导出不融合，传 None。
    engine = native.ArcpyW3Engine(None, reference)
    display = build_display(document, request.get('planSha256'),
                            request.get('inputSha256'), records, engine, village)
    if village_error is not None:
        display['village'] = {'status': 'missing', 'error': village_error, 'rings': []}
    return display


def main(argv):
    request_path, response_path = argv[1], argv[2]
    with open(request_path, 'rb') as stream:
        request = json.loads(stream.read().decode('utf-8'))
    try:
        display = run(request)
        result = {'schema': SCHEMA_RESULT, 'ok': True, 'error': None,
                  'display': display}
        code = 0
    except DisplayError as error:
        result = {'schema': SCHEMA_RESULT, 'ok': False,
                  'error': {'code': error.code, 'detail': error.detail}}
        code = 2
    except Exception:
        result = {'schema': SCHEMA_RESULT, 'ok': False,
                  'error': {'code': 'DISPLAY_WORKER_FAILED',
                            'detail': traceback.format_exc()[-1200:]}}
        code = 3
    with open(response_path, 'wb') as stream:
        stream.write(json.dumps(result, ensure_ascii=False).encode('utf-8'))
    summary = {'ok': result['ok'],
               'error': (result.get('error') or {}).get('code'),
               'objects': ((result.get('display') or {}).get('metrics') or {}).get('objects'),
               'pairs': ((result.get('display') or {}).get('metrics') or {}).get('pairs')}
    sys.stdout.write(json.dumps(summary, ensure_ascii=False) + '\n')
    return code


if __name__ == '__main__':
    sys.exit(main(sys.argv))
