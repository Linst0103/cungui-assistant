# -*- coding: utf-8 -*-
"""Read-only geometry/rule adapter for the private review kernel (py2/py3).

No cursor writes, repair, buffering, area-based identity, or execution engine.
Existing sliver_rules owns all R/K decisions. Backgrounds are complete inputs;
only actual local intersections and shared boundaries enter a block's basis.
"""
from __future__ import unicode_literals

import ast
import copy
import inspect
import json
import io
import token
import tokenize

import review_decisions as rd
import sliver_rules as rules

ATTRIBUTES = {
    'GHDLTB': ('GHDLMC', 'SSBJLX'),
    'GKBJ': ('GKBJLXDM', 'GKBJLXMC'),
}


def _number(value):
    rd._require(isinstance(value, rd.INTEGERS + (float,)) and
                not isinstance(value, bool))
    rd._finite(value)
    return float(value)


def _least_rotation(sequence):
    """Booth's algorithm; rings may contain many survey vertices."""
    sequence = tuple(sequence)
    size = len(sequence)
    doubled = sequence + sequence
    first, second, offset = 0, 1, 0
    while first < size and second < size and offset < size:
        a, b = doubled[first + offset], doubled[second + offset]
        if a == b:
            offset += 1
            continue
        if a > b:
            first += offset + 1
            if first == second:
                first += 1
        else:
            second += offset + 1
            if first == second:
                second += 1
        offset = 0
    start = min(first, second)
    return doubled[start:start + size]


def _ring(points):
    points = [tuple(_number(v) for v in point) for point in points]
    rd._require(all(len(point) == 2 for point in points), 'DEPENDENCY_MISSING')
    while len(points) > 1 and points[-1] == points[0]:
        points.pop()
    rd._require(len(points) >= 3, 'DEPENDENCY_MISSING')
    return min(_least_rotation(points), _least_rotation(tuple(reversed(points))))


def _inside(point, ring):
    x, y = point
    inside = False
    for a, b in zip(ring, ring[1:] + ring[:1]):
        cross = (x - a[0]) * (b[1] - a[1]) - (y - a[1]) * (b[0] - a[0])
        if cross == 0 and min(a[0], b[0]) <= x <= max(a[0], b[0]) and \
                min(a[1], b[1]) <= y <= max(a[1], b[1]):
            return None
        if (a[1] > y) != (b[1] > y):
            at = a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            if at > x:
                inside = not inside
    return inside


def _contained(inner, outer):
    for point in inner:
        answer = _inside(point, outer)
        if answer is not None:
            return answer
    raise rd.ReviewError('DEPENDENCY_MISSING')


def _spatial(payload):
    rd._fields(payload, dict(spatial_reference=lambda v: rd._fields(
        v, dict(definition=rd._text, xy_resolution=_number, xy_tolerance=_number)),
                             shape=lambda v: rd._require(isinstance(v, dict))), 'geometry')
    return payload['spatial_reference']


def geometry_digest(payload):
    """Exact binary64 key; curves keep their full representation, never chords."""
    spatial = _spatial(payload)
    shape = payload['shape']
    rd._finite(shape)
    if 'curveRings' in shape or 'curvePaths' in shape or shape.get('hasZ') or shape.get('hasM'):
        # Full typed JSON retains curve parameters. ArcPy can prove equivalent
        # representations later; inability to compare is a dependency failure.
        normalized = ['native', rd.typed(shape)]
    elif 'rings' in shape:
        rings = sorted(_ring(points) for points in shape['rings'])
        parents = []
        for index, ring in enumerate(rings):
            containers = [j for j, other in enumerate(rings)
                          if j != index and _contained(ring, other)]
            parents.append(containers)
        # Explicit nesting (outer/hole/island), not orientation or part order.
        normalized = ['polygon', [[len(parents[i]) % 2, rd.typed(ring),
                                   [rd.typed(rings[j]) for j in parents[i]]]
                                  for i, ring in enumerate(rings)]]
    elif 'paths' in shape:
        paths = []
        for path in shape['paths']:
            points = tuple(tuple(_number(v) for v in p) for p in path)
            rd._require(all(len(p) == 2 for p in points), 'DEPENDENCY_MISSING')
            paths.append(min(points, tuple(reversed(points))))
        normalized = ['polyline', rd.typed(sorted(paths))]
    else:
        raise rd.ReviewError('DEPENDENCY_MISSING')
    return rd.digest(dict(spatial=rd.typed(spatial), geometry=normalized))


def rule_semantics(layer):
    """Reachable existing rule implementation, independent of commit/rendering."""
    names = set(['_decide_landuse' if layer == 'GHDLTB' else '_decide_boundary',
                 '_is_needle'])
    functions, constants, done = {}, {}, set()
    while names - done:
        name = sorted(names - done)[0]
        done.add(name)
        value = getattr(rules, name, None)
        if inspect.isfunction(value):
            source = inspect.getsource(value)
            if isinstance(source, bytes):
                source = source.decode('utf-8')
            tree = ast.parse(source)
            first = tree.body[0].body[0]
            has_doc = isinstance(first, ast.Expr) and isinstance(first.value, ast.Str)
            # Token names and source tokens are stable on Python 2 and 3.
            # AST dumps are not (Num/Str vs Constant), so cannot bind this API.
            parts = []
            for kind, text, start, end, line in tokenize.generate_tokens(
                    io.StringIO(source).readline):
                # Python 2 reports the end line for multiline ast.Str nodes;
                # identify the first doc token, not its AST line number.
                if has_doc and kind == token.STRING and text.lstrip('uUrRbB').startswith(
                        ('"""', "'''")):
                    has_doc = False
                    continue
                if token.tok_name[kind] in ('NAME', 'NUMBER', 'STRING', 'OP'):
                    parts.append([token.tok_name[kind], rd._unicode_tree(text)])
            functions[name] = parts
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and hasattr(rules, node.id):
                    dependency = getattr(rules, node.id)
                    if inspect.isfunction(dependency):
                        names.add(node.id)
                    elif isinstance(dependency, (float, tuple, list, dict, bool)
                                    + rd.STRINGS + rd.INTEGERS):
                        constants[node.id] = rd.typed(dependency)
    return rd.digest(dict(functions=functions, constants=constants))


class GeometryAdapter(object):
    """Engine protocol used by ArcPy and deliberately narrow synthetic tests.

    engine: decode(payload), equals(a,b), area(g), shared_length(a,b),
    intersect_area(a,b), intersection(a,b,dimension), union(geometries),
    payload(g). These use the same native primitives as existing execution.
    """
    def __init__(self, store, engine):
        self.store = store
        self.engine = engine
        self._geometry_cache = {}
        self._semantics = dict((layer, rule_semantics(layer)) for layer in rd.LAYERS)

    def geometry(self, reference):
        # Always validate bytes, even for a cached decoded geometry.
        payload = self.store.read(reference)
        key = reference['sha256']
        if key not in self._geometry_cache:
            _spatial(payload)
            self._geometry_cache[key] = self.engine.decode(payload)
        return self._geometry_cache[key]

    def equivalent(self, first, second):
        first_payload = self.store.read(first['geometry_ref'])
        second_payload = self.store.read(second['geometry_ref'])
        return self._payload_equivalent(first_payload, second_payload)

    def _payload_equivalent(self, first_payload, second_payload):
        if _spatial(first_payload) != _spatial(second_payload):
            return False
        if geometry_digest(first_payload) == geometry_digest(second_payload):
            return True
        # ArcPy equals is XY-topological. Do not discard Z/M or curve info
        # unless a native engine explicitly proves that additional dimension.
        if first_payload['shape'].get('hasZ') or first_payload['shape'].get('hasM') or \
                second_payload['shape'].get('hasZ') or second_payload['shape'].get('hasM'):
            raise rd.ReviewError('DEPENDENCY_MISSING')
        return self.engine.equals(self.engine.decode(first_payload),
                                  self.engine.decode(second_payload))

    def _attributes(self, layer, attributes):
        rd._fields(attributes, dict((name, lambda v: rd.typed(v))
                                    for name in ATTRIBUTES[layer]))
        return rd.value_digest(attributes)

    def _version(self, obj, context):
        attrs = self._attributes(obj['layer'], context['attributes'])
        geom = geometry_digest(self.store.read(obj['geometry_ref']))
        version = rd.digest(dict(geometry=geom, attributes=attrs))
        proof_ref = context['equivalence_ref']
        if proof_ref is not None:
            proof = self.store.read(proof_ref)
            rd._fields(proof, dict(geometry_ref=rd.ref_check, geometry_digest=rd._hash,
                                  attributes_digest=rd._hash, object_version=rd._hash),
                       'equivalence')
            rd._require(proof['geometry_digest'] == geometry_digest(
                self.store.read(proof['geometry_ref'])))
            rd._require(proof['attributes_digest'] == attrs and
                        proof['object_version'] == rd.digest(dict(
                            geometry=proof['geometry_digest'], attributes=attrs)))
            rd._require(self.equivalent(obj, proof), 'OBJECT_CHANGED')
            version = proof['object_version']
        return geom, attrs, version

    def _record(self, obj, context):
        return dict(key=obj['object_ref'], geometry=self.geometry(obj['geometry_ref']),
                    fields=context['attributes'])

    def _background(self, facts):
        background = {}
        for role, refs in facts['background'].items():
            records = []
            for reference in refs:
                value = self.store.read(reference)
                rd._fields(value, dict(geometry_ref=rd.ref_check,
                                       attributes=lambda v: rd.typed(v)), 'background')
                records.append(dict(geometry=self.geometry(value['geometry_ref']),
                                    fields=value['attributes']))
            background[role] = records
        return background

    def _local_background(self, geometry, background):
        result = {}
        for role, records in background.items():
            items = []
            for record in records:
                dimension = 2 if role == 'village' else 4
                clipped = self.engine.intersection(geometry, record['geometry'], dimension)
                if clipped is None:
                    continue
                size = (self.engine.shared_length(clipped, clipped) if dimension == 2
                        else self.engine.area(clipped))
                if size <= 0:
                    continue
                items.append([self.engine.payload(clipped),
                              rd.typed(record['fields'])])
            result[role] = sorted(items, key=rd.value_digest)
        return result

    def _basis_equivalent(self, first, second):
        if first['semantics'] != second['semantics'] or first['rule'] != second['rule']:
            return False
        if len(first['adjacent']) != len(second['adjacent']):
            return False
        for a, b in zip(first['adjacent'], second['adjacent']):
            if a[:2] != b[:2] or not self._payload_equivalent(a[2], b[2]):
                return False
        for role in ('base', 'village', 'sanxian'):
            remaining = list(second['local'][role])
            for shape, attributes in first['local'][role]:
                matches = [i for i, pair in enumerate(remaining) if pair[1] == attributes
                           and self._payload_equivalent(shape, pair[0])]
                if not matches:
                    return False
                remaining.pop(matches[0])
            if remaining:
                return False
        return True

    def _derive(self, facts):
        contexts, records = {}, {}
        for obj in facts['objects']:
            context = self.store.read(obj['context_ref'])
            rd._fields(context, dict(attributes=lambda v: rd.typed(v),
                                     rule_semantics=rd._hash,
                                     equivalence_ref=rd._nullable(rd.ref_check),
                                     basis_ref=rd._nullable(rd.ref_check),
                                     basis_equivalence_ref=rd._nullable(rd.ref_check)), 'context')
            rd._require(context['rule_semantics'] == self._semantics[obj['layer']],
                        'VERSION_UNSUPPORTED')
            contexts[obj['object_ref']] = context
            records[obj['object_ref']] = self._record(obj, context)
        background = self._background(facts)
        village_parts = [r['geometry'] for r in background['village']]
        village = self.engine.union(village_parts) if village_parts else None
        layers = dict(landuse=[], boundary=[])
        for obj in facts['objects']:
            role = 'landuse' if obj['layer'] == 'GHDLTB' else 'boundary'
            layers[role].append(records[obj['object_ref']])
        try:
            classified = rules.classify_pair(
                self.engine, layers, dict(jq_records=background['base'], cjdcq=village,
                                          sanxian_polygons=background['sanxian']))
        except rules.SliverError:
            # Details stay in the local source facts, not in the exception.
            raise rd.ReviewError('HARD_CONSTRAINT')
        findings = dict((record['key'], dict(action=action[0], rule=action[1]))
                        for role, record, action in classified)
        versions = dict((obj['object_ref'], self._version(
            obj, contexts[obj['object_ref']])) for obj in facts['objects'])
        derived = {}
        for obj in facts['objects']:
            key = obj['object_ref']
            record, context = records[key], contexts[key]
            finding = findings.get(key, dict(action='none', rule=''))
            adjacent = []
            for other in facts['objects']:
                if other['object_ref'] == key or other['layer'] != obj['layer']:
                    continue
                other_key = other['object_ref']
                length = self.engine.shared_length(record['geometry'],
                                                    records[other_key]['geometry'])
                if length > rules.EPS:
                    common = self.engine.intersection(record['geometry'],
                                                      records[other_key]['geometry'], 2)
                    adjacent.append([other_key, versions[other_key][2],
                                     self.engine.payload(common)])
            basis_data = dict(
                semantics=context['rule_semantics'], rule=finding,
                local=self._local_background(record['geometry'], background),
                adjacent=sorted(adjacent, key=lambda item: item[:2]))
            basis = rd.value_digest(basis_data)
            if context['basis_equivalence_ref'] is not None:
                proof = self.store.read(context['basis_equivalence_ref'])
                rd._fields(proof, dict(basis_digest=rd._hash,
                                      basis=lambda v: rd._require(isinstance(v, dict))),
                           'basis-equivalence')
                rd._require(rd.value_digest(proof['basis']) == proof['basis_digest'])
                rd._require(self._basis_equivalent(proof['basis'], basis_data), 'BASIS_CHANGED')
                basis = proof['basis_digest']
            # Only existing automatic retention (other than R6/K1) needs
            # confirmation. Ordinary automatic merges remain automatic.
            required = finding['action'] == 'keep' and finding['rule'] not in ('R6', 'K1')
            derived[key] = dict(geometry_digest=versions[key][0],
                                attributes_digest=versions[key][1],
                                object_version=versions[key][2], basis_digest=basis,
                                basis_data=basis_data,
                                rule_result=finding,
                                review_requirement='required' if required else 'not_required')
        return derived

    def verify_facts(self, snapshot, facts):
        derived = self._derive(facts)
        for obj in facts['objects']:
            basis_data = derived[obj['object_ref']].pop('basis_data')
            context = self.store.read(obj['context_ref'])
            rd._require(context['basis_ref'] is not None, 'DEPENDENCY_MISSING')
            basis = self.store.read(context['basis_ref'])
            rd._fields(basis, dict(basis=lambda v: rd._require(isinstance(v, dict))), 'basis')
            rd._require(basis['basis'] == basis_data, 'BASIS_CHANGED')
            for key, value in derived[obj['object_ref']].items():
                rd._require(obj[key] == value, 'SNAPSHOT_CHANGED')
            rd._unique(obj['options'], 'option_ref')
            rd._require(len(set((o['action'], o['target_ref']) for o in obj['options']))
                        == len(obj['options']))
            for option in obj['options']:
                rd._require(option['basis_digest'] == obj['basis_digest'])
        return True

    @rd.safe_api
    def build_facts(self, descriptors, background, previous=None):
        """Producer helper; no decision is created here.

        descriptors are private object_ref/layer/geometry_ref/attributes/aliases.
        A prior unique equivalent shape preserves its original identity version;
        ambiguous duplicates are deliberately not assigned by order or alias.
        """
        objects = []
        previous = previous or []
        for descriptor in descriptors:
            rd._fields(descriptor, dict(object_ref=rd._text, layer=rd._enum(rd.LAYERS),
                                        geometry_ref=rd.ref_check,
                                        attributes=lambda v: rd.typed(v),
                                        aliases=rd._list(rd._text)))
            obj = dict((k, descriptor[k]) for k in
                       ('object_ref', 'layer', 'geometry_ref', 'aliases'))
            equiv = None
            attrs = self._attributes(obj['layer'], descriptor['attributes'])
            matches = [old for old in previous if old['layer'] == obj['layer']
                       and old['attributes_digest'] == attrs and self.equivalent(old, obj)]
            if len(matches) == 1:
                old = matches[0]
                obj['object_ref'] = old['object_ref']
                old_context = self.store.read(old['context_ref'])
                if old_context['equivalence_ref'] is not None:
                    equiv = old_context['equivalence_ref']
                elif geometry_digest(self.store.read(old['geometry_ref'])) != \
                        geometry_digest(self.store.read(obj['geometry_ref'])):
                    equiv = self.store.put(dict(
                        schema=rd.PREFIX + 'equivalence/1',
                        **dict((k, old[k]) for k in ('geometry_ref', 'geometry_digest',
                                                    'attributes_digest', 'object_version'))))
            obj['context_ref'] = self.store.put(dict(
                schema=rd.PREFIX + 'context/1', attributes=descriptor['attributes'],
                rule_semantics=self._semantics[obj['layer']], equivalence_ref=equiv,
                basis_ref=None, basis_equivalence_ref=None))
            objects.append(obj)
        rd._unique(objects, 'object_ref')
        facts = dict(schema=rd.PREFIX + 'facts/1', objects=objects, background=background)
        derived = self._derive(facts)
        for obj in objects:
            values = derived[obj['object_ref']]
            basis_data = values.pop('basis_data')
            matching = [old for old in previous if old['object_ref'] == obj['object_ref']]
            if len(matching) == 1:
                old = matching[0]
                old_context = self.store.read(old['context_ref'])
                old_basis = self.store.read(old_context['basis_ref'])['basis']
                if old_context['basis_equivalence_ref'] is not None:
                    old_basis = self.store.read(old_context['basis_equivalence_ref'])['basis']
                if self._basis_equivalent(old_basis, basis_data):
                    context = self.store.read(obj['context_ref'])
                    context['basis_equivalence_ref'] = self.store.put(dict(
                        schema=rd.PREFIX + 'basis-equivalence/1',
                        basis_digest=old['basis_digest'], basis=old_basis))
                    values['basis_digest'] = old['basis_digest']
                    obj['context_ref'] = self.store.put(context)
            context = self.store.read(obj['context_ref'])
            context['basis_ref'] = self.store.put(dict(schema=rd.PREFIX + 'basis/1',
                                                       basis=basis_data))
            obj['context_ref'] = self.store.put(context)
            obj.update(values)
            obj['options'] = []
            if obj['rule_result']['action'] == 'none':
                continue
            obj['options'].append(dict(option_ref=uuid_ref(), action='keep', target_ref=None,
                                       basis_digest=obj['basis_digest'], supported=True))
            for target in objects:
                if self.legal_merge(obj, target):
                    obj['options'].append(dict(
                        option_ref=uuid_ref(), action='merge_into',
                        target_ref=target['object_ref'], basis_digest=obj['basis_digest'],
                        supported=True))
            obj['options'].append(dict(option_ref=uuid_ref(), action='repair_geometry',
                                       target_ref=None, basis_digest=obj['basis_digest'],
                                       supported=False))
        return facts

    def legal_merge(self, source, target):
        if source['layer'] != target['layer'] or source['object_ref'] == target['object_ref']:
            return False
        if self.engine.shared_length(self.geometry(source['geometry_ref']),
                                     self.geometry(target['geometry_ref'])) <= rules.EPS:
            return False
        if source['layer'] == 'GKBJ':
            a = self.store.read(source['context_ref'])['attributes']['GKBJLXDM']
            b = self.store.read(target['context_ref'])['attributes']['GKBJLXDM']
            if a in rules.SANXIAN_CODES or b in rules.SANXIAN_CODES:
                return False
        return True

    def verify_operation(self, receipt, evidence, before, after):
        inputs = [before[edge['object_ref']] for edge in receipt['inputs']]
        outputs = [after[edge['object_ref']] for edge in receipt['outputs']]
        if receipt['kind'] == 'repair_geometry':
            raise rd.ReviewError('DEPENDENCY_MISSING')
        contributions_in, contributions_out = {}, {}
        for relation in evidence['relations']:
            input_ref, output_ref = relation['input_ref'], relation['output_ref']
            if receipt['kind'] == 'rebuild_boundary':
                rd._require(after[output_ref]['layer'] == 'GKBJ', 'EXECUTION_UNKNOWN')
            else:
                rd._require(before[input_ref]['layer'] == after[output_ref]['layer'],
                            'EXECUTION_UNKNOWN')
            source = self.geometry(before[relation['input_ref']]['geometry_ref'])
            target = self.geometry(after[relation['output_ref']]['geometry_ref'])
            intersection = self.engine.intersection(source, target, 4)
            rd._require(intersection is not None and self.engine.area(intersection) > 0,
                        'EXECUTION_UNKNOWN')
            contributions_in.setdefault(input_ref, []).append(intersection)
            contributions_out.setdefault(output_ref, []).append(intersection)
        for obj, pieces in ((before, contributions_in), (after, contributions_out)):
            for key, contributions in pieces.items():
                rd._require(self.engine.equals(self.geometry(obj[key]['geometry_ref']),
                                               self.engine.union(contributions)),
                            'EXECUTION_UNKNOWN')
        source_union = self.engine.union([self.geometry(obj['geometry_ref']) for obj in inputs])
        output_union = self.engine.union([self.geometry(obj['geometry_ref']) for obj in outputs])
        rd._require(source_union is not None and output_union is not None and
                    self.engine.equals(source_union, output_union), 'EXECUTION_UNKNOWN')


def uuid_ref():
    import uuid
    return uuid.uuid4().hex


def arcpy_payload(geometry):
    """ArcPy 几何 → `review_geometry` 认可的 payload——**只有这一份**。

    空间参考用 `exportToString()` 的完整定义（含精度域与容差）, 形状用
    `Geometry.JSON`（曲线保留 `curveRings`／`curvePaths`, 不在这里线性化）。

    由 `review_geometry.ArcPyEngine.payload` 与 clean 链路里的
    `ArcpyW3Engine.payload` 共用: 两边各写一遍, schema 或 SR 字段一改就会
    只改一半, 而摘要／身份判定正是拿这份 payload 算的。
    """
    sr = geometry.spatialReference
    return dict(schema=rd.PREFIX + 'geometry/1', spatial_reference=dict(
        definition=sr.exportToString(), xy_resolution=float(sr.XYResolution),
        xy_tolerance=float(sr.XYTolerance)), shape=json.loads(geometry.JSON))


class ArcPyEngine(object):
    def __init__(self):
        try:
            import arcpy
        except ImportError:
            raise rd.ReviewError('DEPENDENCY_MISSING')
        self.arcpy = arcpy

    def decode(self, payload):
        _spatial(payload)
        try:
            native = copy.deepcopy(payload['shape'])
            if 'rings' in native and not native.get('hasZ') and not native.get('hasM'):
                # ESRI JSON uses winding to distinguish outer rings and holes.
                # Canonical storage equivalence must not turn a reversed outer
                # into a hole when passing it to the native geometry engine.
                rings = [_ring(points) for points in native['rings']]
                oriented = []
                for index, ring in enumerate(rings):
                    depth = sum(_contained(ring, other) for j, other in enumerate(rings)
                                if j != index)
                    signed = sum(a[0] * b[1] - b[0] * a[1]
                                 for a, b in zip(ring, ring[1:] + ring[:1]))
                    if (signed > 0) == (depth % 2 == 0):
                        ring = tuple(reversed(ring))
                    oriented.append([list(point) for point in ring + ring[:1]])
                native['rings'] = oriented
            shape = self.arcpy.AsShape(native, True)
            sr = self.arcpy.SpatialReference()
            sr.loadFromString(payload['spatial_reference']['definition'])
            if shape.type.lower() not in ('polygon', 'polyline'):
                raise rd.ReviewError('DEPENDENCY_MISSING')
            # Do not reconstruct an already exact native shape: doing so may
            # linearize curves or resnap coordinates. Custom precision domains
            # need an explicit native construction, with no curve flattening.
            if shape.spatialReference.exportToString() != sr.exportToString():
                rd._require(not any(k in payload['shape'] for k in
                                    ('curveRings', 'curvePaths')), 'DEPENDENCY_MISSING')
                parts = self.arcpy.Array()
                for part in shape:
                    array = self.arcpy.Array()
                    for point in part:
                        array.add(point)
                    parts.add(array)
                constructor = (self.arcpy.Polygon if shape.type.lower() == 'polygon'
                               else self.arcpy.Polyline)
                shape = constructor(parts, sr, payload['shape'].get('hasZ', False),
                                    payload['shape'].get('hasM', False))
            rd._require(shape.spatialReference.exportToString() == sr.exportToString(),
                        'DEPENDENCY_MISSING')
            return shape
        except rd.ReviewError:
            raise
        except Exception:
            raise rd.ReviewError('DEPENDENCY_MISSING')

    def payload(self, geometry):
        return arcpy_payload(geometry)

    def equals(self, first, second):
        try:
            return bool(first.equals(second))
        except Exception:
            raise rd.ReviewError('DEPENDENCY_MISSING')

    def area(self, geometry):
        return float(geometry.area) if geometry is not None else 0.0

    def shared_length(self, first, second):
        if first is None or second is None:
            return 0.0
        if first is second:
            return float(first.length)
        return float(first.intersect(second, 2).length)

    def intersect_area(self, first, second):
        if first is None or second is None:
            return 0.0
        return float(first.intersect(second, 4).area)

    def intersection(self, first, second, dimension):
        if first is None or second is None:
            return None
        result = first.intersect(second, dimension)
        return result if result.pointCount else None

    def union(self, geometries):
        result = None
        for geometry in geometries:
            result = geometry if result is None else result.union(geometry)
        return result


class ArcPyAdapter(GeometryAdapter):
    def __init__(self, store):
        GeometryAdapter.__init__(self, store, ArcPyEngine())
