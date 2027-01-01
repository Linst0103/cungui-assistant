# -*- coding: utf-8 -*-
"""Pure geometry identity & ArcPy decode primitives (py2.7 / py3).

Shared by the clean, maint-probe, and mother-repo fix spatial chains.
Standard library only at import time; decode_geometry lazily imports arcpy
unless an arcpy module is passed explicitly.
"""
from __future__ import unicode_literals

import collections
import copy
import hashlib
import json
import math
import struct
import sys

try:
    TEXT = unicode
    STRINGS = (str, unicode)
    INTEGERS = (int, long)
except NameError:
    TEXT = str
    STRINGS = (str,)
    INTEGERS = (int,)

_SCHEMA = 'fjrp.review.geometry/1'


class _IdentityError(ValueError):
    """Internal fixed-code error; keeps external `except ValueError` intact."""


def _require(ok, reason='INVALID_PAYLOAD'):
    if not ok:
        raise _IdentityError(reason)


def _finite(value):
    if isinstance(value, float):
        _require(not math.isnan(value) and not math.isinf(value))
    elif isinstance(value, dict):
        for key, item in value.items():
            _require(isinstance(key, STRINGS))
            _finite(item)
    elif isinstance(value, list):
        for item in value:
            _finite(item)


def _unicode_tree(value):
    if isinstance(value, bytes):
        return value.decode('utf-8')
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            key = key.decode('utf-8') if isinstance(key, bytes) else key
            _require(key not in result)
            result[key] = _unicode_tree(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_unicode_tree(item) for item in value]
    return value


def _canonical(value):
    def no_float(item):
        _require(not isinstance(item, float))
        if isinstance(item, dict):
            for key, val in item.items():
                _require(isinstance(key, STRINGS))
                no_float(val)
        elif isinstance(item, (list, tuple)):
            for val in item:
                no_float(val)
    no_float(value)

    def ordered(item):
        if isinstance(item, dict):
            # Python 2's narrow Unicode build otherwise sorts surrogate pairs
            # as UTF-16 units, not Unicode codepoints.
            keys = sorted(item, key=lambda key: key.encode('utf-32-be'))
            return collections.OrderedDict((key, ordered(item[key])) for key in keys)
        if isinstance(item, (list, tuple)):
            return [ordered(val) for val in item]
        return item

    return json.dumps(ordered(_unicode_tree(value)), ensure_ascii=True, sort_keys=False,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _typed(value):
    if value is None:
        return ['null']
    if isinstance(value, bool):
        return ['bool', value]
    if isinstance(value, INTEGERS):
        return ['int', TEXT(value)]
    if isinstance(value, float):
        _finite(value)
        return ['binary64', struct.pack('<d', 0.0 if value == 0 else value).hex()
                if sys.version_info[0] >= 3 else
                struct.pack('<d', 0.0 if value == 0 else value).encode('hex')]
    if isinstance(value, STRINGS):
        return ['text', _unicode_tree(value)]
    if isinstance(value, (list, tuple)):
        return ['array', [_typed(item) for item in value]]
    if isinstance(value, dict):
        _require(all(isinstance(key, STRINGS) for key in value))
        value = _unicode_tree(value)
        return ['object', [[key, _typed(value[key])] for key in sorted(value)]]
    raise _IdentityError('INVALID_PAYLOAD')


def _digest(value):
    return TEXT(hashlib.sha256(_canonical(value)).hexdigest())


def _number(value):
    _require(isinstance(value, INTEGERS + (float,)) and not isinstance(value, bool))
    _finite(value)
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
    _require(all(len(point) == 2 for point in points), 'INVALID_RING_POINT_DIM')
    while len(points) > 1 and points[-1] == points[0]:
        points.pop()
    _require(len(points) >= 3, 'DEGENERATE_RING')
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
    raise _IdentityError('RING_CONTAINMENT_AMBIGUOUS')


def validate_spatial(payload):
    _require(isinstance(payload, dict))
    _require(payload.get('schema') == _SCHEMA, 'VERSION_UNSUPPORTED')
    _require(set(payload.keys()) == set(('schema', 'spatial_reference', 'shape')))
    sr = payload['spatial_reference']
    _require(isinstance(sr, dict))
    _require(set(sr.keys()) == set(('definition', 'xy_resolution', 'xy_tolerance')))
    _require(isinstance(sr['definition'], STRINGS) and bool(sr['definition']))
    _number(sr['xy_resolution'])
    _number(sr['xy_tolerance'])
    _require(isinstance(payload['shape'], dict))
    return sr


def geometry_digest(payload):
    """Exact binary64 key; curves keep their full representation, never chords."""
    spatial = validate_spatial(payload)
    shape = payload['shape']
    _finite(shape)
    if 'curveRings' in shape or 'curvePaths' in shape or shape.get('hasZ') or shape.get('hasM'):
        normalized = ['native', _typed(shape)]
    elif 'rings' in shape:
        rings = sorted(_ring(points) for points in shape['rings'])
        parents = []
        for index, ring in enumerate(rings):
            containers = [j for j, other in enumerate(rings)
                          if j != index and _contained(ring, other)]
            parents.append(containers)
        normalized = ['polygon', [[len(parents[i]) % 2, _typed(ring),
                                   [_typed(rings[j]) for j in parents[i]]]
                                  for i, ring in enumerate(rings)]]
    elif 'paths' in shape:
        paths = []
        for path in shape['paths']:
            points = tuple(tuple(_number(v) for v in p) for p in path)
            _require(all(len(p) == 2 for p in points), 'INVALID_PATH_POINT_DIM')
            paths.append(min(points, tuple(reversed(points))))
        normalized = ['polyline', _typed(sorted(paths))]
    else:
        raise _IdentityError('UNSUPPORTED_SHAPE_TYPE')
    return _digest(dict(spatial=_typed(spatial), geometry=normalized))


def arcpy_payload(geometry):
    """ArcPy geometry -> canonical payload (exact SR definition + full JSON)."""
    sr = geometry.spatialReference
    return dict(schema=_SCHEMA, spatial_reference=dict(
        definition=sr.exportToString(), xy_resolution=float(sr.XYResolution),
        xy_tolerance=float(sr.XYTolerance)), shape=json.loads(geometry.JSON))


def decode_geometry(payload, arcpy_mod=None):
    """Reconstruct native ArcPy Polygon/Polyline from canonical geometry payload."""
    validate_spatial(payload)
    if arcpy_mod is None:
        try:
            import arcpy as arcpy_mod
        except ImportError:
            raise _IdentityError('DEPENDENCY_MISSING: arcpy')
    native = copy.deepcopy(payload['shape'])
    if 'rings' in native and not native.get('hasZ') and not native.get('hasM'):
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
    shape = arcpy_mod.AsShape(native, True)
    sr = arcpy_mod.SpatialReference()
    sr.loadFromString(payload['spatial_reference']['definition'])
    if shape.type.lower() not in ('polygon', 'polyline'):
        raise _IdentityError('UNSUPPORTED_GEOMETRY_TYPE: %s' % shape.type)
    if shape.spatialReference.exportToString() != sr.exportToString():
        _require(not any(k in payload['shape'] for k in
                         ('curveRings', 'curvePaths')), 'CURVE_SR_MISMATCH')
        parts = arcpy_mod.Array()
        for part in shape:
            array = arcpy_mod.Array()
            for point in part:
                array.add(point)
            parts.add(array)
        constructor = (arcpy_mod.Polygon if shape.type.lower() == 'polygon'
                       else arcpy_mod.Polyline)
        shape = constructor(parts, sr, payload['shape'].get('hasZ', False),
                            payload['shape'].get('hasM', False))
    _require(shape.spatialReference.exportToString() == sr.exportToString(),
             'SR_MISMATCH_AFTER_DECODE')
    return shape
