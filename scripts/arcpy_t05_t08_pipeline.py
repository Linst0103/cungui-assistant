# -*- coding: utf-8 -*-
"""ArcGIS Desktop 10.8 / Python 2.7 batch worker: T05 -> T08 in one process.

Four back-to-back ArcMap actions that a manual run performs without a stop in
between (the human review happens after the fourth step, at M2) become one
ArcPy start-up. Each step is the unmodified worker of its own stage: this file
only sequences them, verifies the same cross-layer facts the single-step CLIs
verify before publishing, and publishes each finished step in-process with the
same no-replace directory move. Business rules stay in the stage workers and
in the machine contracts; nothing here decides anything about the data.

Every path and Chinese value arrives through one UTF-8 JSON job. Output is one
chain result: per-step status, per-step exit code, which step failed and which
steps never ran.
"""
import codecs
import json
import os
import sys
import time

import arcpy

import arcpy_t05_initialize_draft as step_t05
import arcpy_t06_convert_draft as step_t06
import arcpy_t07_overlay_boundaries as step_t07
import arcpy_t08_initialize_planning_fields as step_t08

WORKERS = {'t05': step_t05, 't06': step_t06, 't07': step_t07, 't08': step_t08}
STEP_IDS = ('t05', 't06', 't07', 't08')
# T06 has no gates: it reports the current-name state of the draft and its
# business-review counters, and a pending name is a human stop, not a defect.
GATE_STEPS = ('t07', 't08')
EXIT_OK = 0
# A pending current name is the approved human stop; it must use the
# four-state decision code (4), never the historical 1.
EXIT_PENDING = 4
EXIT_BLOCKED = 3


def read_json(path):
    with codecs.open(path, 'r', 'utf-8') as stream:
        return json.load(stream)


def write_json(path, value):
    # Same writer as the stage workers: every string in `value` must already be
    # unicode (see to_unicode), because json.dump cannot encode raw bytes.
    with codecs.open(path, 'w', 'utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def to_unicode(value):
    """ArcPy messages arrive as non-ASCII bytes; never crash the handler."""
    if isinstance(value, unicode):
        return value
    if isinstance(value, Exception):
        raw = value.args[0] if value.args and isinstance(value.args[0], basestring) else None
        return to_unicode(raw if raw is not None else value.__class__.__name__)
    if isinstance(value, basestring):
        for codec in ('utf-8', 'mbcs'):
            try:
                return unicode(value, codec)
            except (UnicodeDecodeError, LookupError):
                pass
        return unicode(value, 'utf-8', 'replace')
    return unicode(value)


def gates_pass(data, gate_ids):
    """The same fail-closed gate check the single-step CLIs apply."""
    gates = data.get('gates') or {}
    if not gate_ids or sorted(gates) != sorted(gate_ids):
        return False
    return all(isinstance(gates[gate], dict) and gates[gate].get('pass') is True
               for gate in gate_ids)


def staging_ready(data, staging, feature_class):
    final = data.get('finalFeatureClass') or ''
    try:
        count = int(data.get('finalCount'))
    except (TypeError, ValueError):
        return False
    if count <= 0 or not os.path.isdir(staging):
        return False
    parts = final.replace('\\', '/').rsplit('/', 1)
    expected = staging.replace('\\', '/').rstrip('/')
    return (len(parts) == 2 and parts[0].rstrip('/') == expected
            and parts[1] == feature_class)


def publish_no_replace(staging, output):
    """Move the finished staging GDB onto its final path, never replacing.

    The single-step CLIs do this from Python 3 through Directory.Move; inside
    one ArcPy process os.rename has the same no-replace contract (a second
    move onto an existing directory raises OSError instead of overwriting), and
    the workspace cache is cleared first so the GDB is not held open.
    """
    if os.path.exists(output):
        raise ValueError('Output already exists; never overwrite')
    arcpy.ClearWorkspaceCache_management()
    os.rename(staging, output)
    if not os.path.isdir(output):
        raise ValueError('Publish did not produce the output GDB')


def normalize(step_id, returned):
    """Stage workers report differently: a count, a name-status, or gates."""
    if isinstance(returned, dict):
        data = dict(returned)
        if 'workerStatus' not in data:
            # T05 worker 用历史键 `status`: FAIL 必须原样升格, 不能默认 PASS,
            # 否则数据失败会被下游说成"发布未产出目录"。
            data['workerStatus'] = 'FAIL' if data.get('status') == 'FAIL' else 'PASS'
        return data
    return {'workerStatus': 'PASS', 'count': returned}


def step_outcome(step_id, data, gate_ids):
    """(ok, exit_code, reason) for one finished worker call."""
    if data.get('workerStatus') != 'PASS':
        return False, EXIT_BLOCKED, to_unicode(
            data.get('error') or 'worker did not PASS')
    if step_id == 't06':
        state = data.get('status')
        if state == 'READY_FOR_T07':
            return True, EXIT_OK, None
        # A pending current name is the approved human stop, not a defect: the
        # step still publishes, exactly as the single-step CLI does.
        return state == 'PENDING_MANUAL', EXIT_PENDING, None
    return True, EXIT_OK, None


def run_chain(job):
    steps = job['steps']
    gate_ids = job.get('gateIds') or {}
    chain = []
    for index, step in enumerate(steps):
        step_id = step['id']
        staging = step['staging']
        output = step['output']
        started = time.time()
        record = {'id': step_id, 'output': output, 'published': False,
                  'exitCode': None, 'result': None}
        try:
            data = normalize(step_id, WORKERS[step_id].execute(step['payload']))
        except Exception as exc:
            data = {'workerStatus': 'FAIL', 'error': to_unicode(exc)}
        ok, exit_code, reason = step_outcome(step_id, data, gate_ids.get(step_id))
        record['result'] = step['result']
        write_json(step['result'], data)
        if ok and step_id in GATE_STEPS:
            if not gates_pass(data, gate_ids.get(step_id)):
                ok, exit_code = False, EXIT_BLOCKED
                reason = 'final gates did not all pass'
            elif not staging_ready(data, staging, step['payload']['featureClass']):
                ok, exit_code = False, EXIT_BLOCKED
                reason = 'staging does not hold the expected final feature class'
        record['elapsedSeconds'] = round(time.time() - started, 1)
        if not ok:
            record.update(status='BLOCKED', exitCode=exit_code, error=reason)
            chain.append(record)
            return {'workerStatus': 'FAIL', 'failedStep': step_id,
                    'exitCode': exit_code, 'steps': chain,
                    'notExecuted': [item['id'] for item in steps[index + 1:]],
                    'elapsedSeconds': round(
                        sum(item.get('elapsedSeconds') or 0 for item in chain), 1)}
        try:
            publish_no_replace(staging, output)
            record['published'] = True
        except Exception as exc:
            record.update(status='BLOCKED', exitCode=EXIT_BLOCKED,
                          error=to_unicode(exc))
            chain.append(record)
            return {'workerStatus': 'FAIL', 'failedStep': step_id,
                    'exitCode': EXIT_BLOCKED, 'steps': chain,
                    'notExecuted': [item['id'] for item in steps[index + 1:]],
                    'elapsedSeconds': round(
                        sum(item.get('elapsedSeconds') or 0 for item in chain), 1)}
        record.update(status=data.get('status') or 'PUBLISHED',
                      exitCode=exit_code)
        chain.append(record)
        if step_id == 't06' and data.get('status') == 'PENDING_MANUAL':
            # A pending current name is the approved human stop: T06 is
            # published, then the chain ends with exit 4; T07/T08 never run and
            # are reported as not executed, not as failures. The step keeps its
            # PENDING_MANUAL status; only the chain stops.
            return {'workerStatus': 'FAIL', 'failedStep': step_id,
                    'exitCode': EXIT_PENDING, 'steps': chain,
                    'notExecuted': [item['id'] for item in steps[index + 1:]],
                    'elapsedSeconds': round(
                        sum(item.get('elapsedSeconds') or 0 for item in chain), 1)}
    return {'workerStatus': 'PASS', 'failedStep': None, 'exitCode': EXIT_OK,
            'steps': chain, 'notExecuted': [],
            'elapsedSeconds': round(
                sum(item.get('elapsedSeconds') or 0 for item in chain), 1)}


def main(path):
    job = read_json(path)
    try:
        result = run_chain(job)
    except Exception as exc:
        result = {'workerStatus': 'FAIL', 'failedStep': None, 'exitCode': EXIT_BLOCKED,
                  'steps': [], 'notExecuted': [], 'error': to_unicode(exc)}
    write_json(job['result'], result)
    return result['exitCode']


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))