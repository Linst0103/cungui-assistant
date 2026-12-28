#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R10/R11 asset loader for the table generator (T18) and the whole-database
verifier (T19).

The runtime authorities live in
``workflow_rules/R10_制表接口规则.json`` and
``workflow_rules/R11_整库验收与版本记录.json``. The loader validates both
assets against the T01 structure snapshot and resolves table schemas and
KJGNJGTZB classification rows directly from R10. Any drift fails closed
(RuleError) before a tool starts (exit code 2).
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "workflow_rules/标准图层结构快照.json"
ASSET_R10 = ROOT / "workflow_rules/R10_制表接口规则.json"
ASSET_R11 = ROOT / "workflow_rules/R11_整库验收与版本记录.json"

TABLE_NAMES = ("GHZBB", "KJGNJGTZB", "JQJSXMJHB")

ESRI_TEXT = "TEXT"
ESRI_DOUBLE = "DOUBLE"
ESRI_FLOAT = "FLOAT"
ESRI_LONG = "LONG"
ESRI_SHORT = "SHORT"
VALID_ESRI_TYPES = (ESRI_TEXT, ESRI_DOUBLE, ESRI_FLOAT, ESRI_LONG, ESRI_SHORT)
VALID_CONSTRAINTS = ("M", "C", "O")

# ACE adSchemaColumns DATA_TYPE -> esriFieldType 家族 (R10 前置校验 PC-05 用).
ACE_TYPES = {130: "String", 203: "String", 5: "Double", 4: "Single",
             3: "Integer", 2: "SmallInteger", 6: "Currency"}


class RuleError(Exception):
    """Any asset drift that must stop an R10/R11 tool before it runs."""


def _fail(msg):
    raise RuleError(msg)


def md5_of(path):
    import hashlib
    return hashlib.md5(Path(path).read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# snapshot helpers
# ---------------------------------------------------------------------------

def _snapshot():
    with open(SNAPSHOT, encoding="utf-8") as stream:
        return json.load(stream)


def snapshot_fields(layer):
    """{FIELD_NAME: field dict} for one layer of the T01 snapshot."""
    snap = _snapshot()
    matches = [fc for fc in snap["featureClasses"] if fc["name"] == layer]
    if len(matches) != 1:
        _fail("structure snapshot has no unique entry for layer %s" % layer)
    return dict((field["name"].upper(), field) for field in matches[0]["fields"])


# ---------------------------------------------------------------------------
# R10 (tabulator input interface)
# ---------------------------------------------------------------------------

def _check_spatial_inputs_against_snapshot(spatial_inputs):
    for layer, spec in spatial_inputs.items():
        if not isinstance(spec, dict) or "fields" not in spec:
            continue
        snap = snapshot_fields(layer)
        for field in spec["fields"]:
            name = field["name"].upper()
            if name not in snap:
                _fail("R10 field %s.%s is not in the structure snapshot"
                      % (layer, field["name"]))
            actual = snap[name]["type"]
            expect = "esriFieldType" + field["esriType"]
            if actual != expect:
                _fail("R10 field %s.%s type drift: snapshot %s, asset %s"
                      % (layer, field["name"], actual, expect))


def _resolve_table_schemas(schemas):
    structure = {}
    for table in TABLE_NAMES:
        spec = schemas.get(table)
        if not isinstance(spec, dict) or not spec.get("key") or not spec.get("fields"):
            _fail("R10 tableSchemas.%s 缺少 key 或 fields" % table)
        fields = []
        seen = set()
        for idx, item in enumerate(spec["fields"], 1):
            if not isinstance(item, dict):
                _fail("R10 tableSchemas.%s 字段项非法" % table)
            name = (item.get("name") or "").strip()
            etype = item.get("esriType")
            constraint = item.get("constraint")
            length = item.get("length")
            if not name or name in seen:
                _fail("R10 tableSchemas.%s 字段名为空或重复: %r" % (table, name))
            seen.add(name)
            if etype not in VALID_ESRI_TYPES:
                _fail("R10 tableSchemas.%s.%s 非法 esriType: %r" % (table, name, etype))
            if constraint not in VALID_CONSTRAINTS:
                _fail("R10 tableSchemas.%s.%s 非法 constraint: %r" % (table, name, constraint))
            if etype == ESRI_TEXT:
                if not isinstance(length, int) or isinstance(length, bool) or length <= 0:
                    _fail("R10 tableSchemas.%s.%s 文本字段须有正整数 length" % (table, name))
            elif length is not None:
                _fail("R10 tableSchemas.%s.%s 非文本字段 length 应为 null" % (table, name))
            fields.append({"name": name, "esriType": etype, "length": length,
                           "constraint": constraint, "order": idx})
        structure[table] = {"key": spec["key"], "fields": fields}
    return structure


def _validate_kj_rows(rows):
    if not isinstance(rows, list) or len(rows) != 29:
        _fail("R10 kjgnjgtzbRows 必须恰好为 29 行")
    bms = [r.get("ydlxbm") for r in rows]
    if len(set(bms)) != 29:
        _fail("R10 kjgnjgtzbRows ydlxbm 必须唯一")
    urban = [r for r in rows if r.get("isUrbanBucket")]
    if len(urban) != 1 or urban[0].get("ydlxbm") != "":
        _fail("R10 kjgnjgtzbRows 必须恰有 1 行 isUrbanBucket=True 且 ydlxbm 为空串")
    return sorted(rows, key=lambda r: r["rowIndex"])


def load_r10(path=None):
    """Load and validate the R10 asset; returns the resolved dict."""
    path = Path(path) if path else ASSET_R10
    try:
        with open(path, encoding="utf-8") as stream:
            asset = json.load(stream)
    except (OSError, ValueError) as exc:
        _fail("R10 asset unreadable: %s" % exc)
    if asset.get("schemaVersion") != 1:
        _fail("R10 asset schemaVersion is not 1")
    for section in ("spatialInputs", "derivations", "parameters",
                    "ghzbbSkeleton", "tableCreation", "tableSchemas",
                    "kjgnjgtzbRows", "runtimeChecks"):
        if not asset.get(section):
            _fail("R10 asset is missing section %s" % section)
    names = [entry["name"] for entry in asset["ghzbbSkeleton"]["indicators"]]
    if len(names) != len(set(names)):
        _fail("R10 GHZBB skeleton has duplicate indicator names")
    _check_spatial_inputs_against_snapshot(asset["spatialInputs"])
    structure = _resolve_table_schemas(asset["tableSchemas"])
    kj_rows = _validate_kj_rows(asset["kjgnjgtzbRows"])
    asset["kjgnjgtzbRows"] = kj_rows
    asset["kjVillageCodes"] = [r["ydlxbm"] for r in kj_rows if r.get("urbanSplit")]
    pc10 = next((item for item in asset["runtimeChecks"]["items"]
                 if item.get("id") == "PC-10"), None)
    scope = (pc10 or {}).get("tables")
    if not scope:
        _fail("R10 runtimeChecks PC-10 must list the generated tables to compare")
    unknown = [name for name in scope if name not in structure]
    if unknown:
        _fail("R10 PC-10 names tables absent from R10 表结构: %s" % unknown)
    asset["pc10Tables"] = list(scope)
    asset["resolvedTableStructure"] = structure
    asset["assetPath"] = str(path)
    return asset


# ---------------------------------------------------------------------------
# R11 (whole-database acceptance and version binding)
# ---------------------------------------------------------------------------

def load_r11(path=None):
    """Load and validate the R11 asset; returns the resolved dict."""
    path = Path(path) if path else ASSET_R11
    try:
        with open(path, encoding="utf-8") as stream:
            asset = json.load(stream)
    except (OSError, ValueError) as exc:
        _fail("R11 asset unreadable: %s" % exc)
    if asset.get("schemaVersion") != 1:
        _fail("R11 asset schemaVersion is not 1")
    for section in ("gates", "versionBinding", "manualConfirm", "exitCodes"):
        if not asset.get(section):
            _fail("R11 asset is missing section %s" % section)
    gates = asset["gates"]
    ids = [gate["id"] for gate in gates]
    if ids != sorted(ids) or len(ids) != len(set(ids)):
        _fail("R11 gate ids are not sorted-unique: %s" % ids)
    expected = {gate["id"] for gate in gates}
    required = {"t19-1-both-present-readable", "t19-2-spatial-structure",
                "t19-3-table-structure", "t19-4-spatial-consistency",
                "t19-6-version-binding", "t19-zero-write-guard"}
    if expected != required:
        _fail("R11 gate set drifted: %s" % sorted(expected ^ required))
    manual_ids = [item["id"] for item in asset["manualConfirm"]]
    if len(manual_ids) != len(set(manual_ids)):
        _fail("R11 manualConfirm ids are not unique")
    binding = asset["versionBinding"]
    for key in ("ruleAssets", "workflowRulesDir", "gitCommitCommand", "generatedAtField"):
        if not binding.get(key):
            _fail("R11 versionBinding lacks %s" % key)
    t19_3 = next((gate for gate in gates
                  if gate.get("id") == "t19-3-table-structure"), None)
    scope = (t19_3 or {}).get("tables")
    if not scope:
        _fail("R11 t19-3 must list the tables to compare")
    unknown = [name for name in scope if name not in TABLE_NAMES]
    if unknown:
        _fail("R11 t19-3 names tables absent from R10 表结构: %s" % unknown)
    asset["t19_3Tables"] = list(scope)
    asset["assetPath"] = str(path)
    return asset


def check_table_structure(cols, structure, tables=None):
    """D1 structure gate: compare an already-read column map to R10 表结构.

    Only tables the generator writes are compared (R10 asset PC-10
    ``tables``; all when ``tables`` is empty). Tables the generator never
    writes (e.g. JQJSXMJHB) are out of scope. Names / types / text lengths are
    compared by name; OBJECTID/OBJECTID_1 are container keys and do not block.
    ``cols`` is the host-read ``{table: {column: info}}`` map, so this function
    does no ACE call itself. Returns the list of problems, in stable order."""
    problems = []
    for tname in sorted(tables if tables else structure):
        spec = structure.get(tname)
        if spec is None:
            problems.append("结构门范围含 R10 表结构未定义的表 %s" % tname)
            continue
        actual = cols.get(tname)
        if actual is None:
            problems.append("表格库缺表 %s" % tname)
            continue
        actual_fields = {n: c for n, c in actual.items()
                         if n.upper() not in ("OBJECTID", "OBJECTID_1")}
        expected = {f["name"]: f for f in spec["fields"]}
        for name in sorted(set(actual_fields) - set(expected)):
            problems.append("表格库 %s 多出字段 %s" % (tname, name))
        for fname, field in expected.items():
            col = actual_fields.get(fname)
            if col is None:
                problems.append("表格库 %s 缺字段 %s" % (tname, fname))
                continue
            got = ACE_TYPES.get(col.get("DATA_TYPE"))
            want = {"TEXT": "String", "DOUBLE": "Double", "FLOAT": "Single",
                    "LONG": "Integer", "SHORT": "SmallInteger"}[field["esriType"]]
            if got != want:
                problems.append("表格库 %s.%s 类型不符: 期望 %s, 实测 %s"
                                % (tname, fname, want, got))
                continue
            if field["esriType"] == "TEXT":
                actual_len = col.get("CHARACTER_MAXIMUM_LENGTH")
                if actual_len is not None and int(actual_len) != field["length"]:
                    problems.append("表格库 %s.%s 文本长度不符: 期望 %s, 实测 %s"
                                    % (tname, fname, field["length"], actual_len))
    return problems
