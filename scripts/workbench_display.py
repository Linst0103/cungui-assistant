#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""审批台展示快照导出器（py3）。

一次导出只做一条链路：

    真实 plan + 本段输入 MDB ──校验绑定──▶ 输入副本（ASCII 暂存）
                              └──▶ 一次 ArcPy worker ──▶ display.json + evidence.json

**不判定、不选目标、不写库**：plan 是审批事实的唯一来源，这里只补页面需要的原生
几何与显示资料（图面、逐候选共边、偏离提醒、两层对应关系）。页面生成器只读 `display.json`
与 plan，不再连库、不再启动 ArcPy。

绑定纪律（缺一条都停下，不修补）：

* plan 经 `clean_shared.load_plan_document` 自证文件名＝内容哈希、schema 与合同；
  再经 `clean_shared._load_s1_plan`／`_load_boundary_plan` 核段、层范围、**本次实际输入**
  的内容身份与实现绑定——不另写一份 plan 校验器。
* 校验通过**之后**才建副本、启动 ArcPy；worker 只拿副本路径，原库全程只读。
* worker 回收后**再核**原输入与 plan 的完整 SHA；变了就拒绝发布 `display.json`。
* 副本核哈希与**已绑定**的本段输入 SHA 一致；拿“复制时重读的源文件”当依据，等于
  在夹具被换掉时自己给自己作证。
* worker 的响应说成功还不够：进程退出码也必须为零，否则 display 不校验、不发布。

    python scripts/workbench_display.py --plan <plan.json> --input-db <本段输入.mdb> \\
        --out <仓库外新目录> [--arcgis-python <ArcPy python.exe>]
"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
WORKER = SCRIPTS / "workbench_display_worker.py"
sys.path.insert(0, str(SCRIPTS))

import clean_shared  # noqa: E402 - 复用真实 plan 装载与段/输入/实现绑定
import host_env  # noqa: E402 - 宿主环境（不改，只调用）

DEFAULT_ARCGIS_PYTHON = host_env.DEFAULT_ARCGIS_PYTHON

SCHEMA = "fjrp.review.workbench.display/2"
EVIDENCE_SCHEMA = "fjrp.review.workbench.display.evidence/1"
REQUEST_SCHEMA = "fjrp.review.workbench.display.request/1"
WORKER_SCHEMA = "fjrp.review.workbench.display.worker/1"
INPUT_KIND = u"本段输入"
STRIP_ENV = ("PYTHONIOENCODING", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE")


class DisplayError(Exception):
    """导出端可见的失败；`code` 是稳定标识，`detail` 给人看。"""

    def __init__(self, code, detail=None):
        Exception.__init__(self, "%s: %s" % (code, detail or ""))
        self.code = code
        self.detail = detail or ""


# ---------------------------------------------------------------------------
# 绑定
# ---------------------------------------------------------------------------

def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def file_fact(path):
    target = Path(path)
    return {"path": str(target), "name": target.name,
            "bytes": target.stat().st_size, "sha256": sha256_file(target)}


def plan_input_sha(document):
    """plan 记的**本段输入**内容哈希（`inputs` 里那一项，不是 references）。"""
    for item in document.get("inputs") or []:
        if (item.get("kind") or "") == INPUT_KIND:
            return item.get("sha256")
    raise DisplayError("DISPLAY_PLAN_INPUT", "plan 没有「%s」项" % INPUT_KIND)


def loader_for(document):
    """按 plan 的段选既有装载器；别的段不是本导出的事。"""
    stage = document.get("stage")
    if stage == clean_shared.STAGE_LANDUSE:
        return clean_shared._load_s1_plan
    if stage == clean_shared.STAGE_BOUNDARY:
        return clean_shared._load_boundary_plan
    raise DisplayError("DISPLAY_STAGE", "plan 的段是 %r，本导出只受理 %s／%s"
                       % (stage, clean_shared.STAGE_LANDUSE, clean_shared.STAGE_BOUNDARY))


def bind_plan(plan_path, input_db):
    """真实绑定：plan 自证 + 本段输入内容身份 + 当前实现。"""
    document, _plan_sha, _target = clean_shared.load_plan_document(plan_path)
    loader = loader_for(document)
    input_sha = sha256_file(input_db)
    document, plan_sha = loader(plan_path, actual_input={"path": str(input_db),
                                                         "sha256": input_sha})
    return document, plan_sha


def verify_display_binding(display, document, plan_sha):
    """display ↔ plan 全量绑定与引用完整性；任何不一致都停下，不修补。

    导出器用它做发布前自检，页面生成器用同一份判断「这份快照配不配这份 plan」——
    两边各写一套就会一边放行、一边拒收。
    """
    if (display.get("schema") or "") != SCHEMA:
        # 旧快照（/1 的 `mothers[]`）不能手改字段名冒充新版：重跑导出才是唯一出路。
        raise DisplayError("DISPLAY_SCHEMA",
                           "display 的 schema 是 %r，不是 %s"
                           "（旧版导出请重跑 workbench_display.py，不要手改字段名）"
                           % (display.get("schema"), SCHEMA))
    if display.get("planSha256") != plan_sha:
        raise DisplayError("DISPLAY_PLAN_SHA",
                           "display 记的 plan 哈希与这份 plan 不符")
    if display.get("stage") != document.get("stage"):
        raise DisplayError("DISPLAY_STAGE", "display 的段 %r 与 plan 的 %r 不符"
                           % (display.get("stage"), document.get("stage")))
    if list(display.get("layers") or []) != list(document.get("layers") or []):
        raise DisplayError("DISPLAY_STAGE_LAYER",
                           "display 的层范围 %r 与 plan 的 %r 不符"
                           % (display.get("layers"), document.get("layers")))
    if display.get("approvalFacts") != document:
        raise DisplayError("DISPLAY_APPROVAL_FACTS",
                           "display 的 approvalFacts 与 plan 不是全量相等："
                           "审批事实被改写过")
    if display.get("inputSha256") != plan_input_sha(document):
        raise DisplayError("DISPLAY_INPUT_SHA",
                           "display 记的输入哈希与 plan 的本段输入不符")

    objects = {}
    for item in display.get("objects") or []:
        objects.setdefault((item.get("layer"), item.get("identity")), []).append(item)
    pairs = {}
    for item in display.get("pairs") or []:
        key = (item.get("blockId"), item.get("candidateId"))
        if key in pairs:
            raise DisplayError("DISPLAY_PAIR_DUPLICATE",
                               "同一块的同一候选出现两条共边记录：%r" % (key,))
        pairs[key] = item

    blocks = document.get("blocks") or []
    block_ids = set()
    seen_pairs = 0
    missing = 0
    unsupported = 0
    for block in blocks:
        block_id = block.get("id")
        if block_id in block_ids:
            raise DisplayError("DISPLAY_BLOCK_DUPLICATE", "plan 里块号重复：%r" % (block_id,))
        block_ids.add(block_id)
        key = (block.get("layer"), block.get("identity"))
        hits = objects.get(key) or []
        if len(hits) != 1:
            missing += 1
            raise DisplayError("DISPLAY_CARD_MISSING",
                               "块 %s 在 display 里命中 %d 条底图记录（必须恰好 1 条）"
                               % (block_id, len(hits)))
        if hits[0].get("renderStatus") != "available":
            unsupported += 1
            raise DisplayError("DISPLAY_GEOMETRY_UNSUPPORTED",
                               "块 %s 的源不可呈现：%s"
                               % (block_id, hits[0].get("renderError") or ""))
        for candidate in block.get("candidates") or []:
            pair = pairs.get((block_id, candidate.get("id")))
            if pair is None:
                raise DisplayError(
                    "DISPLAY_PAIR_MISSING",
                    "块 %s 的候选 %s 没有共边记录：快照不是对着这份 plan 导出的"
                    % (block_id, candidate.get("id")))
            if pair.get("sourceIdentity") != block.get("identity") or \
                    pair.get("targetIdentity") != candidate.get("identity"):
                raise DisplayError(
                    "DISPLAY_PAIR_BINDING",
                    "块 %s 的候选 %s 共边记录身份与 plan 不符"
                    % (block_id, candidate.get("id")))
            seen_pairs += 1
    if seen_pairs != len(pairs):
        raise DisplayError("DISPLAY_PAIR_EXTRA",
                           "display 里有 %d 条共边记录不对应任何 plan 候选"
                           % (len(pairs) - seen_pairs))
    return {"blocks": len(blocks), "objects": len(objects),
            "pairs": len(pairs), "missing": missing, "unsupported": unsupported}


# ---------------------------------------------------------------------------
# 暂存与 worker
# ---------------------------------------------------------------------------

def staging_dir():
    """ASCII 暂存目录：py2 侧不擅长中文路径，副本路径必须能安全传给 ArcPy。"""
    base = tempfile.gettempdir()
    if not base or not all(ord(ch) < 128 for ch in base):
        raise DisplayError("DISPLAY_STAGING_NOT_ASCII",
                           "系统临时目录不是 ASCII 路径，无法安全交给 ArcPy：%s" % base)
    return Path(tempfile.mkdtemp(prefix="fjrp_wb_display_"))


def stage_input(input_db, staging, expected_input_sha):
    """把输入按字节复制成 ASCII 名的副本，并核副本哈希与**已绑定**的输入哈希一致。

    `expected_input_sha` 由调用方传已核过 plan 绑定的那一份，不再拿“复制时重新读取的
    源文件”当依据：源文件在校验之后被换掉时，那种比法会自己给自己作证。
    """
    copy = Path(staging) / "input.mdb"
    shutil.copyfile(input_db, copy)
    actual = sha256_file(copy)
    if actual != expected_input_sha:
        raise DisplayError("DISPLAY_STAGING_MISMATCH",
                           "输入副本与已绑定输入哈希不一致：副本不可信"
                           "（副本 %s，已绑定 %s）" % (actual, expected_input_sha))
    return copy


def launch_worker(request_path, response_path, arcgis_python, timeout=None):
    """启动**一次** ArcPy worker（`-B`、剥掉会干扰编码的环境变量）。

    `timeout` 是硬上限：ArcGIS 许可弹窗或库被锁时 worker 可能永不返回，`communicate`
    会一直等下去。到点先 `kill` 再收尾，由调用方按「worker 超时」退 3 报告现场。
    """
    env, facts = host_env.arcpy_env()
    for name in STRIP_ENV:
        env.pop(name, None)
    command = [arcgis_python, "-B", str(WORKER), str(request_path), str(response_path)]
    started = time.time()
    root = host_env.host_run_root()
    attempt = 1
    cwd = host_env.attempt_dir(root / host_env.HOST_PRIVATE_DIR / "scratch")
    while True:
        process = subprocess.Popen(command, cwd=str(cwd), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env)
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
            timed_out = True
        if not timed_out and host_env._crash_code(process.returncode) and attempt == 1:
            # 崩溃只重跑一次; 第二次新建独立 cwd, 结果由调用方按响应文件判定。
            attempt += 1
            cwd = host_env.attempt_dir(root / host_env.HOST_PRIVATE_DIR / "scratch")
            continue
        break
    if process.returncode:
        host_env.write_host_log(root, "read_or_staging", attempt,
                                process.returncode,
                                [("stdout", stdout), ("stderr", stderr)])
    return {"command": command, "returncode": process.returncode,
            "stdout": stdout, "stderr": stderr, "timedOut": timed_out,
            "seconds": round(time.time() - started, 1), "env": facts}


def write_bytes(path, data):
    with open(path, "wb") as stream:
        stream.write(data)


def write_json(path, value):
    with open(path, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=1))
        stream.write("\n")


def check_out_dir(out_dir):
    target = Path(out_dir).resolve()
    if target.exists():
        raise DisplayError("DISPLAY_OUT_EXISTS", "输出目录已存在，不覆盖：%s" % target)
    if REPO == target or REPO in target.parents:
        raise DisplayError("DISPLAY_OUT_IN_REPO",
                           "导出目录必须在仓库外：%s" % target)
    return target


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run_export(plan_path, input_db, out_dir, arcgis_python=None,
               launch=None, bind=None, timeout=None):
    """导出一次展示快照；`launch`／`bind`／`timeout` 只给测试替换与超时控制（生产走真实实现）。"""
    launch = launch or launch_worker
    bind = bind or bind_plan
    arcgis_python = host_env.resolve_arcgis_python(arcgis_python)
    started = time.time()

    for label, path in (("plan", plan_path), ("输入", input_db)):
        if not Path(path).is_file():
            raise DisplayError("DISPLAY_INPUT_MISSING", "%s 不存在：%s" % (label, path))
    plan_before = file_fact(plan_path)
    input_before = file_fact(input_db)
    document, plan_sha = bind(plan_path, input_db)
    if plan_sha != plan_before["sha256"]:
        raise DisplayError("DISPLAY_PLAN_SHA", "plan 在校验期间被改过，停下报告")
    input_sha = input_before["sha256"]
    if input_sha != plan_input_sha(document):
        raise DisplayError("DISPLAY_INPUT_SHA",
                           "本次输入与 plan 记的本段输入不是同一份")

    target = check_out_dir(out_dir)
    target.mkdir(parents=True, exist_ok=False)

    evidence = {
        "schema": EVIDENCE_SCHEMA,
        "ok": False,
        "code": {"head": _git("rev-parse", "HEAD"), "dirty": _git_dirty()},
        "plan": plan_before,
        "input": input_before,
        "stage": document.get("stage"),
        "layers": list(document.get("layers") or []),
    }
    staging = None
    outcome = {}
    try:
        staging = staging_dir()
        copy = stage_input(input_db, staging, input_sha)
        request_path = target / "request.json"
        response_path = target / "worker-result.json"
        request = {
            "schema": REQUEST_SCHEMA,
            "planSha256": plan_sha,
            "inputSha256": input_sha,
            "stage": document.get("stage"),
            "layers": list(document.get("layers") or []),
            "inputCopy": str(copy),
            "plan": document,
        }
        write_json(request_path, request)
        if timeout:
            outcome = launch(request_path, response_path, arcgis_python,
                             timeout=timeout)
        else:
            outcome = launch(request_path, response_path, arcgis_python)
        write_bytes(target / "worker-stdout.bin", outcome.get("stdout") or b"")
        write_bytes(target / "worker-stderr.bin", outcome.get("stderr") or b"")

        # worker 回收后**再核**：原库与 plan 一个字节都不许变。
        if file_fact(plan_path)["sha256"] != plan_sha:
            raise DisplayError("DISPLAY_PLAN_CHANGED",
                               "导出期间 plan 被改过，不发布 display.json")
        if file_fact(input_db)["sha256"] != input_sha:
            raise DisplayError("DISPLAY_INPUT_CHANGED",
                               "导出期间本段输入被改过，不发布 display.json")

        if outcome.get("timedOut"):
            raise DisplayError(
                "DISPLAY_WORKER_TIMEOUT",
                "worker 超过 %s 秒未返回，已终止；原始输出见 worker-*.bin"
                % (timeout,))
        if not Path(response_path).is_file():
            raise DisplayError(
                "DISPLAY_WORKER_NO_RESULT",
                "worker 没有写出结果（退出码 %r）；原始输出见 worker-*.bin"
                % (outcome.get("returncode"),))
        with open(response_path, "r", encoding="utf-8") as stream:
            result = json.load(stream)
        if (result.get("schema") or "") != WORKER_SCHEMA:
            raise DisplayError("DISPLAY_WORKER_SCHEMA",
                               "worker 结果的 schema 是 %r" % result.get("schema"))
        if not result.get("ok"):
            error = result.get("error") or {}
            raise DisplayError(error.get("code") or "DISPLAY_WORKER_FAILED",
                               error.get("detail") or "")
        # 响应说成功还不够：进程自己没正常收尾时，这份 display 的来源就不可信
        # （崩溃前写下的半成品、或被中断的库读取都会留下“看起来成功”的结果文件）。
        if outcome.get("returncode") != 0:
            raise DisplayError(
                "DISPLAY_WORKER_FAILED",
                "worker 声称成功但进程退出码是 %r（应为 0）；不校验、不发布 display，"
                "原始输出见 worker-*.bin" % (outcome.get("returncode"),))
        display = result.get("display") or {}
        checks = verify_display_binding(display, document, plan_sha)
        display["metrics"] = dict(display.get("metrics") or {})

        display_path = target / "display.json"
        write_json(display_path, display)
        display_bytes = display_path.stat().st_size
        evidence.update({"ok": True, "display": file_fact(display_path),
                         "metrics": display["metrics"], "checks": checks})
    except Exception as error:
        evidence["error"] = {"code": getattr(error, "code", "DISPLAY_EXPORT_FAILED"),
                             "detail": str(error)}
        raise
    finally:
        # 成败都保留本次暂存材料；不能删掉失败请求所对应的输入副本。
        if staging is not None:
            keep = target / "staging"
            shutil.move(str(staging), str(keep))
            kept_copy = keep / "input.mdb"
            evidence["staging"] = {
                "path": str(kept_copy), "ascii": True,
                "copySha256": sha256_file(kept_copy) if kept_copy.is_file() else None}
        evidence["worker"] = {"returncode": outcome.get("returncode"),
                              "seconds": outcome.get("seconds"),
                              "stdoutBytes": len(outcome.get("stdout") or b""),
                              "stderrBytes": len(outcome.get("stderr") or b""),
                              "env": outcome.get("env")}
        evidence["seconds"] = round(time.time() - started, 1)
        write_json(target / "evidence.json", evidence)
    return {"out": str(target), "display": str(display_path),
            "sha256": evidence["display"]["sha256"], "bytes": display_bytes,
            "planSha256": plan_sha, "inputSha256": input_sha,
            "stage": document.get("stage"), "layers": list(document.get("layers") or []),
            "metrics": display["metrics"], "checks": checks}


def _git(*args):
    try:
        code, text = host_env.git_rev_info(REPO, *args)
        return text if code == 0 else None
    except Exception:                                 # noqa: BLE001 - 只记事实
        return None


def _git_dirty():
    try:
        code, text = host_env.git_rev_info(REPO, "status", "--porcelain")
    except Exception:                                 # noqa: BLE001 - 只记事实
        return None
    return bool(text.strip()) if code == 0 else None


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", required=True)
    parser.add_argument("--input-db", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--arcgis-python", default=None)
    args = parser.parse_args(argv)
    try:
        summary = run_export(args.plan, args.input_db, args.out, args.arcgis_python)
    except DisplayError as error:
        sys.stderr.write("%s\n" % error)
        return 2
    except clean_shared.Blocked as error:
        # `Blocked` 的既定契约就是「一句话 + 退 2」（见其 docstring）：plan 自证、
        # 段/层范围、本段输入绑定、实现绑定都在 `bind_plan` 里走它。不接住就会把
        # 一次**预期拒绝**打成 traceback，退出码也从 2 变成 1。
        sys.stderr.write("%s\n" % error)
        return 2
    except clean_shared.CleanFailure as error:
        # `_load_s1_plan` / `_load_boundary_plan` 把「这份 plan 不是对这份库出的」
        # 报成 `CleanFailure`（自带退出码与写状态）。它同样是预期拒绝，不是未处理
        # 异常：照它自己的退出码收住，别降级成 traceback。
        sys.stderr.write("%s\n" % error)
        return error.exit_code
    sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
