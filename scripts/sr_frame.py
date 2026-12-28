# -*- coding: utf-8 -*-
"""Shared fixed-frame spatial-reference equivalence for T14/T15/T16.

Equivalence rule: a source spatial reference passes
the fixed CGCS2000 zone-40 frame check when its factoryCode is 4528, or when
its factoryCode is 0 (custom/renamed reference) and every projection
parameter matches arcpy.SpatialReference(4528). Measured that writing
such a source into a 4528 feature class moves no coordinate, so blocking it
would stop data a hand run accepts. Any differing parameter still blocks.

Runtime check for the ArcGIS workers only (needs arcpy to build the frame);
the CLIs carry just the factory code. The T14/T15/T16 CLIs copy this file
next to each worker they stage, exactly like draft_field_rules.py.
"""
try:
    TEXT_TYPES = (str, unicode)  # noqa: F821  (py2: unicode exists)
except NameError:
    TEXT_TYPES = (str,)

TARGET_FACTORY_CODE = 4528
# Absolute tolerance for the projection parameters: differences below
# any meaningful geodesic magnitude count as equal.
FLOAT_TOLERANCE = 1e-9


def frame_differences(sr, target_factory_code=TARGET_FACTORY_CODE):
    """Every differing projection parameter vs the fixed frame, as
    (label, expected, actual) triples; empty list means equivalent.

    Callers must already know ``sr.factoryCode`` is not the target code
    (equal codes pass without this comparison) and need arcpy importable.
    """
    import arcpy
    reference = arcpy.SpatialReference(target_factory_code)
    checks = (
        (u'地理坐标系基准 GCS.datumName', reference.GCS.datumName, sr.GCS.datumName),
        (u'投影方法 projectionName', reference.projectionName, sr.projectionName),
        (u'中央经线 centralMeridian', reference.centralMeridian, sr.centralMeridian),
        (u'东偏移 falseEasting', reference.falseEasting, sr.falseEasting),
        (u'北偏移 falseNorthing', reference.falseNorthing, sr.falseNorthing),
        (u'比例因子 scaleFactor', reference.scaleFactor, sr.scaleFactor),
        (u'原点纬度 latitudeOfOrigin', reference.latitudeOfOrigin, sr.latitudeOfOrigin),
        (u'线性单位 linearUnitName', reference.linearUnitName, sr.linearUnitName),
    )
    differences = []
    for label, expected, actual in checks:
        if isinstance(expected, TEXT_TYPES) or isinstance(actual, TEXT_TYPES):
            same = expected == actual
        else:
            same = abs((0.0 if actual is None else actual)
                       - (0.0 if expected is None else expected)) <= FLOAT_TOLERANCE
        if not same:
            differences.append((label, expected, actual))
    return differences


def check_sr(fc, factory_code, label, facts=None):
    """Fixed-frame precondition shared by the T14/T15/T16 workers:
    factoryCode equal to the target passes; factoryCode 0 passes only when
    every projection parameter equals the frame, with the equivalence noted
    in the private report via ``facts``; anything else blocks."""
    import arcpy
    desc = arcpy.Describe(fc)
    sr = desc.spatialReference
    if sr.factoryCode == factory_code:
        return desc
    if sr.factoryCode == 0:
        differences = frame_differences(sr, factory_code)
        if not differences:
            if facts is not None:
                facts.setdefault('srEquivalenceNotes', []).append(
                    {'layer': label, 'sourceName': sr.name})
            return desc
        raise ValueError(u'%s spatial reference is not equivalent to the '
                         u'fixed CGCS2000 zone-40 frame; differing: %s; '
                         u'blocking (no reprojection)'
                         % (label, u', '.join(item[0] for item in differences)))
    raise ValueError('%s spatial reference does not match the fixed '
                     'CGCS2000 zone-40 frame; blocking (no reprojection)'
                     % label)
