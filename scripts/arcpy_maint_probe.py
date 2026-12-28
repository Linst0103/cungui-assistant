# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.x / Python 2.7 worker: 双库只读 SC-19 原位置守恒探测。

动态维护改完工作副本后, 或在 S5 后对 `.mdb` 做微调回退时, 需要回答一个只读
问题: 刚性管控区 (永久基本农田 0202 / 生态保护红线 0102) 有没有被覆盖、缩小或
挪位置, 「留白用地 + SSBJLX=Z」有没有压到三线上。

判据不在这里重写: 直接调用 `arcpy_spatial_ops.sc19_detail`, 与公开 clean
写前闸门同一份实现。本 worker 只负责把两库的三层读成它要的记录形状。

只读: 两个库都在调用方复制出的 ASCII 暂存目录里, 本 worker 不写任何用户数据。
面积数值只进结果 JSON (私有报告), 终端由 py3 侧出脱敏结果块。
"""
import codecs
import json
import os
import sys

import arcpy

import arcpy_spatial_ops as spatial_ops


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as stream:
        return json.load(stream)


def write_json(path, value):
    with codecs.open(path, 'w', 'utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def run_probe(job):
    base_mdb = job['baselineMdb']
    vill_mdb = job['villageMdb']
    base_gkbj = spatial_ops.feature_class_path(base_mdb, 'GKBJ')
    vill_gkbj = spatial_ops.feature_class_path(vill_mdb, 'GKBJ')
    vill_ghdltb = spatial_ops.feature_class_path(vill_mdb, 'GHDLTB')
    missing = [name for name, path in (('baseline GKBJ', base_gkbj),
                                       ('village GKBJ', vill_gkbj),
                                       ('village GHDLTB', vill_ghdltb))
               if not path or not arcpy.Exists(path)]
    if missing:
        return {'workerStatus': 'FAIL',
                'error': u'missing required layer(s): %s' % u', '.join(missing)}
    scratch = job['scratchGdb']
    if not os.path.isdir(os.path.dirname(scratch)):
        os.makedirs(os.path.dirname(scratch))
    if not arcpy.Exists(scratch):
        arcpy.CreateFileGDB_management(os.path.dirname(scratch),
                                       os.path.basename(scratch))
    # 三层坐标系先对齐再建引擎: 混着用时 `sc19_detail` 会拿两套坐标直接做几何运算,
    # 结论看似正常、实际无意义。
    frames = {}
    for label, path in (('baseline GKBJ', base_gkbj), ('village GKBJ', vill_gkbj),
                        ('village GHDLTB', vill_ghdltb)):
        sr = arcpy.Describe(path).spatialReference
        if sr is None or not sr.factoryCode:
            return {'workerStatus': 'FAIL',
                    'error': u'undefined spatial reference: %s' % label}
        frames[label] = sr.factoryCode
    if len(set(frames.values())) != 1:
        return {'workerStatus': 'FAIL',
                'error': u'spatial references differ: %s' % u', '.join(
                    u'%s=%s' % (label, code) for label, code in sorted(frames.items()))}
    # 两列都读: 历史成果出现过只对上名称列的行, 只读码会把永农/红线整类漏掉。
    base_gkbj_rows = spatial_ops.read_layer_records(base_gkbj, ['GKBJLXDM', 'GKBJLXMC'])
    vill_gkbj_rows = spatial_ops.read_layer_records(vill_gkbj, ['GKBJLXDM', 'GKBJLXMC'])
    vill_fields = spatial_ops.ghdltb_field_names(vill_ghdltb)
    vill_gh_rows = spatial_ops.read_layer_records(vill_ghdltb, vill_fields)
    spatial_reference = arcpy.Describe(vill_gkbj).spatialReference
    engine = spatial_ops.ArcpyW3Engine(scratch, spatial_reference)
    sc19 = spatial_ops.sc19_detail(engine, base_gkbj_rows, vill_gkbj_rows,
                                  vill_gh_rows)
    info = arcpy.GetInstallInfo()
    return {'workerStatus': 'PASS', 'sc19': sc19,
            'environment': {'arcgisVersion': info.get('Version'),
                            'arcgisBuild': info.get('BuildNumber'),
                            'python': sys.version},
            'counts': {'baselineGkbj': len(base_gkbj_rows),
                       'villageGkbj': len(vill_gkbj_rows),
                       'villageGhdltb': len(vill_gh_rows)}}


def main(path):
    job = read_json(path)
    try:
        result = run_probe(job)
    except Exception as exc:
        try:
            message = spatial_ops.to_unicode(exc)
        except Exception:
            message = repr(exc)
        result = {'workerStatus': 'FAIL', 'error': message}
    write_json(job['result'], result)
    return 0 if result.get('workerStatus') == 'PASS' else 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
