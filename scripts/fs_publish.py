#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Publish helpers: T02 contract, source container, no-replace Windows Move.
Both entry points share one private implementation that differs only in the .NET
Move method; the rest of the behaviour, including report writing, is unchanged.
"""
import json, subprocess, sys
from pathlib import Path

import host_env

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = ROOT / 'workflow_rules/工作底稿字段契约.json'

def source_container(source):
    for part in (source,) + tuple(source.parents):
        if part.suffix.lower() in ('.gdb', '.mdb'):
            return part
    # Standalone data source: conservatively protect its whole directory.
    if source.suffix.lower() == '.shp':
        return source.parent
    raise host_env.Blocked('Source container not recognized (.gdb, .mdb, .shp)')

def fields_from_contract(path=CONTRACT):
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    names, definitions = data['authorizedNewFieldNames'], data['fields']
    if data['contractId'] != 'T02-working-draft-fields' or data['schemaVersion'] != 1 or len(names) != 8 or len(set(n.casefold() for n in names)) != 8 or [f['physicalName'] for f in definitions] != names:
        raise host_env.Blocked('T02 field contract mismatch')
    result = []
    for field in definitions:
        d = field['physicalDefinition']
        if d['type'] not in ('Text', 'esriFieldTypeString') or not isinstance(d['length'], int) or not 1 <= d['length'] <= 255 or d['nullable'] is not True or d['required'] is not False or d['defaultValue'] is not None or d['domain'] is not None:
            raise host_env.Blocked('T02 physical field definition mismatch')
        result.append({'name': field['physicalName'], 'length': d['length'], 'alias': d['alias']})
    return result

def _publish_move(staging, output, run_dir, method):
    """Windows <method> never replaces; UTF-8 publish.json, quoted paths, 60 s timeout, staging retained.

    Failure carries the exception type only: whether the target already exists is
    the caller's decision (3/no when it is confirmed absent, 5/unknown otherwise),
    so the publish step must not claim "nothing was written" by itself."""
    data = run_dir / 'publish.json'
    data.write_text(json.dumps({'staging': host_env.host_path(staging), 'output': host_env.host_path(output)}, ensure_ascii=False), encoding='utf-8')
    quoted = host_env.host_path(data).replace("'", "''")
    command = ("$ErrorActionPreference='Stop';"
               "$j=Get-Content -Raw -Encoding UTF8 -LiteralPath '%s' | ConvertFrom-Json;"
               "try { [System.IO.%s]::Move($j.staging,$j.output) } catch { exit 3 }" % (quoted, method))
    try:
        proc = host_env.run_publish_move(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
            timeout=60, evidence_dir=run_dir)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise host_env.Blocked('Windows no-replace publish aborted (%s); staging retained'
                               % type(exc).__name__)
    if proc.returncode:
        raise host_env.Blocked('Windows no-replace publish failed; staging retained')

def publish_no_replace(staging, output, run_dir):
    return _publish_move(staging, output, run_dir, 'Directory')  # .gdb directory

def publish_mdb_no_replace(staging, output, run_dir):
    return _publish_move(staging, output, run_dir, 'File')  # .mdb file

def write_status_report(path, status, label):
    """Write one private report; a write failure never certifies an output."""
    try:
        path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError as exc:
        print('%s report write failed (%s); no report on disk; output, if published, is NOT certified' % (label, type(exc).__name__), file=sys.stderr)
        return 3
    print('%s %s; private report in requested report directory' % (label, status['status']))
    return 0
