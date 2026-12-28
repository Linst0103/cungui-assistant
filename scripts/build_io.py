#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build 系列共用: 写前位置检查、作业 I/O、暂存发布事实与私有报告写入。

只放共用原生文件操作: 写前位置判据、作业 I/O、暂存发布、私有报告写入与
宿主暂存路径形态核对; 不导入 build 或四个操作模块, 不决定执行顺序、
图层、规则、提示或公开退码。
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
CLI_DIR = os.path.join(REPO_ROOT, "cli")
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
if CLI_DIR not in sys.path:
    sys.path.insert(0, CLI_DIR)

import fs_publish  # noqa: E402
import host_env  # noqa: E402
import path_options  # noqa: E402


def guard_writes(targets, containers):
    """Reject write targets inside the repository or any source container.

    Uses both the lexical Windows path comparison and the strict real-path
    resolution, so a junction/symlink pointing back into a source or the
    repository is refused as well. Unresolvable paths fail closed.
    """
    protected = [fs_publish.ROOT, *containers]
    try:
        for target in targets:
            for root in protected:
                if (host_env.inside(target, root) or
                        path_options.inside_real(target, root, strict=True)):
                    raise host_env.Blocked('Write path inside source or repository')
    except path_options.PathResolutionError as exc:
        raise host_env.Blocked('Cannot verify write location') from exc


def preflight_write(output, report_dir, containers, extra_targets=()):
    """Shared side-effect-free write-location preflight.

    Rejects overwrite, missing output/report parent directories, report and
    output overlap, and any write target inside the repository or a source
    container (lexical and strict real path via guard_writes).  Callers list
    the write locations unique to their entry; no directory is created here.
    Returns the ASCII scratch directory for callers that need it.
    """
    if output.exists() or output.is_symlink():
        raise host_env.Blocked('Output already exists; never overwrite')
    if not output.parent.is_dir() or not report_dir.parent.is_dir():
        raise host_env.Blocked('Output and report parent directories must exist')
    if host_env.inside(output, report_dir) or host_env.inside(report_dir, output):
        raise host_env.Blocked('Report and output must be independent')
    scratch = host_env.ascii_scratch()
    guard_writes([output, output.parent, report_dir, report_dir.parent,
                  scratch, *extra_targets], containers)
    if host_env.inside(scratch, output):
        raise host_env.Blocked('Windows TEMP overlaps protected locations')
    return scratch


def reported_path_matches(reported, staging, leaf):
    """Check the shape of a worker-reported staging path.

    Accept the expected leaf directly under this staging path, or under the
    host crash-retry copy ``<attempt-*>/staging__<staging name>/<leaf>`` with
    the same staging directory name.  Only the reported path shape is checked;
    this does not prove the attempt belongs to this run.
    """
    parts = str(reported).replace('\\', '/').rstrip('/').rsplit('/', 1)
    if len(parts) != 2 or parts[1] != leaf:
        return False
    expected = host_env.host_path(staging).replace('\\', '/').rstrip('/')
    if parts[0] == expected:
        return True
    if '/' not in parts[0]:
        return False
    parent, base = parts[0].rsplit('/', 1)
    return (base == 'staging__' + expected.rsplit('/', 1)[-1]
            and parent.rsplit('/', 1)[-1].startswith('attempt-'))


def run_worker(python, worker, extras, payload, run_dir, timeout):
    """Prepare and run one isolated ArcPy job; read its result file once.

    Returns ``(returncode, worker_result_or_None)``.  The worker log is saved
    in the same private run directory.
    """
    job = run_dir / 'job.json'
    copied = run_dir / 'worker.py'
    job.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    shutil.copyfile(worker, copied)
    for extra in extras:
        shutil.copyfile(extra, run_dir / extra.name)
    proc, _ = host_env.run_arcpy_job(
        [str(python), host_env.host_path(copied), host_env.host_path(job)],
        str(run_dir), timeout)
    (run_dir / 'worker.log').write_bytes(proc.stdout)
    try:
        data = json.loads(Path(payload['result']).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = None
    return proc.returncode, data if isinstance(data, dict) else None


def publish_staging(move, staging, output, run_dir, status):
    """Move a checked staging artifact into place without replacement.

    Only the move call itself is guarded here.  On failure the target's disk
    state decides whether the write is confirmed absent ('no') or unknown
    ('unknown'); 'yes' means the move returned successfully.  ``status`` is
    updated with the publish error/stage for the private report only.
    """
    status['stage'] = 'publish'
    try:
        move(staging, output, run_dir)
    except (host_env.Blocked, OSError, subprocess.TimeoutExpired) as exc:
        status['error'] = str(exc) or type(exc).__name__
        try:
            output.lstat()
        except FileNotFoundError:
            written = 'no'
        except OSError:
            written = 'unknown'
        else:
            written = 'unknown'
        return written
    status['stage'] = 'complete'
    return 'yes'


def finish(report, status, exit_code, written, run_dir=None, worker_result=None):
    """Attach the private evidence and write the report once."""
    report_error = None
    try:
        # Private traceability: only files that actually exist get located;
        # a run that never created them must not claim them.
        if run_dir is not None:
            worker_log = run_dir / 'worker.log'
            if worker_log.is_file():
                status['workerLog'] = str(worker_log)
            result = run_dir / 'result.json'
            if result.is_file():
                status['workerResult'] = str(result)
                if worker_result is not None:
                    status['worker'] = worker_result
        report.write_text(json.dumps(status, ensure_ascii=False, indent=2),
                          encoding='utf-8')
    except (OSError, TypeError, ValueError) as exc:
        report_error = type(exc).__name__
        exit_code = 3
    return {'rc': exit_code, 'written': written, 'detail': status,
            'report_error': report_error}
