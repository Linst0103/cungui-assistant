#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""根据《村庄规划数据库.mdb》(空间库) 生成并覆盖/创建《规划表格.mdb》(表格库)。

正式运行会备份并原位更新受控工作副本内的表格库(同目录 *_backup_时间戳.mdb); 工作副本外既有库默认退 4 待授权; --no-write 供可选纯试算。
空间库只读(仅 SELECT, ACE Mode=Read); 表格库不存在时经 ArcPy worker 自建空库
(D1, 空模板已退役); 行政区代码/名称显式参数优先于空间库推导, 两者皆无则阻断
(不再沿用旧表格库值, 参数优先)。开工时按 R10 资产逐项校验输入。
参数与行为详见 --help; 规则契约详见 workflow_rules/R10_制表接口规则.json。

退出码分界 (与手工预期一致): 2 = 写前前提或试运行下的自检未过 (输入/护栏/结构
不满足); 3 = 已确认未写 (written: no) 的执行通道故障; 4 = 工作区外既有表库尚未
取得本次授权; 5 = 写入未认证 (write_unverified, 已写／写状态未知: 现场保留,
交人核实, written/backup 按现场实报)。
"""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
CLI_DIR = os.path.join(REPO_ROOT, "cli")
if CLI_DIR not in sys.path:
    sys.path.insert(0, CLI_DIR)

# 受控工作副本目录名 (项目侧 `_cungui_work`)。识别按**解析后的路径分量**,
# 不做字符串包含判定: `my_cungui_work_notes` / `_cungui_workspace` 都不是它。
WORK_COPY_DIRNAME = "_cungui_work"

import fs_publish  # noqa: E402
import host_env  # noqa: E402
import path_options  # noqa: E402
import r10_r11_rules  # noqa: E402
import result_block  # noqa: E402  (终端结果块, 定界/键名/code 闭集)

WORKER_T18 = Path(SCRIPT_DIR) / "arcpy_t18_create_table_gdb.py"
DEFAULT_R10 = r10_r11_rules.ASSET_R10

LANDUSE_CSV = os.path.join(SCRIPT_DIR, "..", "workflow_rules", "规划地类代码表.csv")
KJ_URBAN = ""
KJ_JCQS = ["1201-1206,1311", "15,1002,1003"]

# ACE adSchemaColumns DATA_TYPE -> esriFieldType 家族 (R10 前置校验 PC-05 用).
# 单一映射已移入 r10_r11_rules; 这里只保留同名薄入口给既有调用与 mock。
ACE_TYPES = r10_r11_rules.ACE_TYPES


# 写入状态的运行期单一来源。终端「[T18] 写入:」行与结果块 written/backup
# 同源于 write_summary 四态, 不另立判断。summary=None 表示尚未进入写库
# 分支 (前置失败/推导阻断等早退路径, 数据确定未动)。
WRITE_STATE = {"summary": None, "backup": None}

# 本次运行目录 (prepare_report_dir 校验通过后置位): 公开结果信封落
# <report_dir>/_agent/result.json; 自检报告隔离在 <report_dir>/_private/ 下, 只经
# 结果块 human_open_paths 交设计人员核查, 终端与 _agent/ 零私报诱导。
RUN_DIR = {"path": None}


def write_facts():
    """从 write_summary 派生结果块的 (written, backup)。

    backup 取值: none (确无备份) / 绝对路径 / unknown (无法给出路径: 「已更新
    （备份: 未知）」防御态与写库调用失败态——ps1 先备份后写, 失败点不可知,
    不能假称 none)。执行期通道中断 (summary 以「未知」开头) 的 written 恒为
    unknown, 但 backup 仍按现场如实给 none / 绝对路径 / unknown: 新建库写断时
    本来就没有旧版可备 (none), 备份已落盘时要报出真实路径供人工恢复。
    """
    summary = WRITE_STATE["summary"]
    backup = WRITE_STATE["backup"]
    if summary is None or summary.startswith("未写"):
        return "no", "none"
    if summary.startswith("已新建"):
        return "yes", "none"
    if summary.startswith("已更新"):
        if backup in (None, "unknown"):
            return "yes", "unknown"
        return "yes", os.path.abspath(backup)
    # 未知（写/读通道中断，数据可能已部分写入）
    if backup == "none":
        return "unknown", "none"
    if backup in (None, "unknown"):
        return "unknown", "unknown"
    return "unknown", os.path.abspath(backup)


def file_state(path):
    """(SHA-256, st_mtime_ns): 判"这个库是否被动过"的唯一依据。

    通道中断时无法从异常判断子进程走到哪一步, 只能重读磁盘比对写前状态;
    读不到就抛 OSError, 由调用方按"无法核实"处理 (绝不假设未写)。"""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest(), os.stat(path).st_mtime_ns


def _safe_state(path):
    """file_state 的容错版本: 读不到返回 None (调用方按"无法核实"处理)。"""
    try:
        return file_state(path)
    except OSError:
        return None


def emit_result(code_value, exit_code_value, summary, next_action,
                report_path=None, table_path=None, run_dir=None):
    """在终止点出结果块 (stdout 最后一段; 追加, 不替换既有中文行)。

    私有自检报告不进结果块: 只经 `human_open_paths` 把路径交给设计人员。传了
    `run_dir`（或 RUN_DIR 已置位）时公开信封先原子落盘 `<run_dir>/_agent/result.json`
    再打结果块; 成功出口的信封写不成时按 `written` 改走失败出口（确认未写退 `3`,
    已写／状态未知退 `5`）。
    """
    written, backup = write_facts()
    extra = {"written": written, "backup": backup}
    if table_path is not None:
        extra["table_path"] = str(table_path)
    if report_path is not None:
        extra["human_open_paths"] = result_block.format_human_open_paths(
            [report_path])
    extra[result_block.KEY_SUMMARY] = summary
    extra[result_block.KEY_NEXT_ACTION] = next_action
    effective_run_dir = run_dir if run_dir is not None else RUN_DIR["path"]
    actual = result_block.emit_with_fallback("tables", exit_code_value,
                                             code_value,
                                             run_dir=effective_run_dir, **extra)
    if actual != exit_code_value:
        sys.exit(actual)


def block_exit(msg):
    """阻断退出: 写前前提/参数错误或可判定的自检结论, 退出码 2。

    退出前出结果块 code: preflight。written 由 WRITE_STATE 如实派生——大多数
    调用点尚未进入写库分支 (written: no)。执行期通道故障不走这里, 见
    exec_exit (退出码 3)。"""
    print(msg, file=sys.stderr)
    written, backup = write_facts()
    if written == "no":
        summary = "前置校验或读取通路未通过，未写库"
        next_action = "按 stderr 错误提示检查输入参数、空间库结构或宿主环境后重跑 cungui tables"
    elif written == "unknown":
        summary = "写库调用中断，表格库写入状态未知（数据可能已部分写入）"
        next_action = "切勿盲目重跑覆盖；请先检查目标表格库与同目录 _backup_*.mdb 备份文件核清现场"
    else:
        summary = "前置中断但表格库已发生写入（备份: %s）" % backup
        next_action = "请先核查目标表格库与备份文件状态后再决定后续操作"
    emit_result(result_block.CODE_PREFLIGHT, 2, summary, next_action)
    sys.exit(2)


def exec_exit(msg, summary, next_action, report_path=None, table_path=None):
    """执行期故障退出: ACE/ArcPy 通道或写库子进程中断, 退出码按 written 分流。

    确认未写 (`written: no`) 退 3, 已写／状态未知 (`yes`／`unknown`) 退 5。
    与 block_exit (写前前提, 退 2) 分开: 手工在同样前提下会成功, 只有执行
    通道坏了才走到这里, 重跑未必有效, 必须先核现场。调用方按磁盘真实状态
    置位 WRITE_STATE 后调用, written/backup 由 write_facts 如实派生。"""
    print(msg, file=sys.stderr)
    exit_code = 3 if write_facts()[0] == "no" else 5
    emit_result(result_block.CODE_EXEC, exit_code, summary, next_action,
                report_path=report_path, table_path=table_path)
    sys.exit(exit_code)


def _readonly_ace_exit(exc):
    """只读阶段 ACE/PowerShell 子进程故障: 未进写库分支, 确未写库, 退 3 / code: exec。"""
    WRITE_STATE["summary"] = "未写（ACE 只读通道中断）"
    WRITE_STATE["backup"] = "none"
    exec_exit("[错误] 宿主通路失败（%s）" % type(exc).__name__,
              summary="ACE 只读通路中断（执行未完成），未写库",
              next_action="检查 ACE 驱动、空间库与表格库是否被独占打开与宿主环境后重跑 cungui tables")


def create_failed_exit(msg, table_db):
    """自建空库失败 (worker 失败/未过自检/发布被拒): 按磁盘现场定 written 与退出码。

    目标库不存在 -> 确未写入 (written: no) 退 3; 已落盘残留 -> written: unknown
    (新建库没有旧版可备, backup: none) 退 5; 连"存在与否"都查不了 (OSError)
    -> written: unknown, backup: unknown, 退 5。"""
    try:
        residue = os.path.exists(table_db)
    except OSError:
        residue = None
    if residue is None:
        WRITE_STATE["summary"] = "未知（自建库状态无法核实，ArcPy worker 未完成）"
        WRITE_STATE["backup"] = "unknown"
        summary = "自建空库状态无法核实（检查磁盘现场时出错），表格库未完成"
        table_path = None
    elif residue:
        WRITE_STATE["summary"] = "未知（自建库残留已落盘，ArcPy worker 未完成）"
        WRITE_STATE["backup"] = "none"
        summary = "自建空库残留已落盘但建库未完成，表格写入状态未知"
        table_path = os.path.abspath(table_db)
    else:
        WRITE_STATE["summary"] = "未写（自建空库未落盘）"
        WRITE_STATE["backup"] = "none"
        summary = "自建空库未落盘（ArcPy worker 失败），未写库"
        table_path = None
    exec_exit(msg, summary=summary,
              next_action="检查 ArcGIS 解释器、worker 日志与目标目录后重跑 cungui tables；"
                          "已存在的残留库先核清再决定是否清理",
              table_path=table_path)


def inside_controlled_work_copy(path):
    """该路径是否位于项目侧受控工作副本 `_cungui_work` 之内。

    取解析后的真实路径, 逐**路径分量**与 `_cungui_work` 比对 (大小写不敏感);
    只有分量相同才算, 目录名里"包含"这个字符串 (`my_cungui_work_notes`、
    `_cungui_workspace`) 都不算——否则改个名字就能绕开外部更新授权。
    """
    real = os.path.realpath(os.path.abspath(path))
    parts = [part for part in re.split(r"[\\/]+", real.rstrip("\\/")) if part]
    return any(part.casefold() == WORK_COPY_DIRNAME for part in parts)


def unique_backup_path(table_db, stamp=None):
    """本次写前备份的绝对路径: `<库名>_backup_<stamp>.mdb`, 已存在则追加序号。

    备份必须是**本次写前**的版本; 同一秒内重跑不能覆盖上一次的备份, 因此这里
    先把候选名落到一个当前不存在的路径, 再交给写入通路 (ps1 按此名复制)。
    """
    directory = os.path.dirname(os.path.abspath(table_db))
    name = os.path.splitext(os.path.basename(table_db))[0]
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = os.path.join(directory, "%s_backup_%s.mdb" % (name, stamp))
    counter = 1
    while os.path.exists(candidate):
        counter += 1
        candidate = os.path.join(directory, "%s_backup_%s_%d.mdb"
                                 % (name, stamp, counter))
    return candidate


def prepare_report_dir(args):
    """解析并校验报告落点; 返回 (报告目录, 问题列表)。

    默认落点是表库父目录。该处或显式 `--report-dir` 受保护（落在工具树内
    或送检成果包内，含联接解析后落入保护区）时写前拒绝。这里只校验路径，
    不提前建目录也不写探针文件；目录延迟到实际写报告时再创建。
    """
    problems = []
    if args.report_dir:
        report_dir = os.path.abspath(args.report_dir)
        label = "--report-dir"
    else:
        report_dir = os.path.dirname(os.path.abspath(args.table_db))
        label = "默认报告目录"
    reason = path_options.find_protected_write_reason(report_dir, REPO_ROOT)
    if reason is not None:
        kind, _target, desc = reason
        if kind == "tool_root":
            problems.append(
                "%s 必须在工具包目录之外: %s；请用 --report-dir 显式指定仓库外且在送检包之外的安全目录"
                % (label, report_dir))
        else:
            problems.append(
                "%s 不得落在%s内: %s；请用 --report-dir 显式指定送检包之外的安全目录"
                % (label, desc, report_dir))
        return report_dir, problems
    real_dir = os.path.realpath(report_dir)
    if os.path.exists(real_dir) and not os.path.isdir(real_dir):
        problems.append("报告路径已存在且不是目录: %s" % report_dir)
        return report_dir, problems
    probe_parent = real_dir
    while probe_parent and not os.path.exists(probe_parent):
        parent = os.path.dirname(probe_parent)
        if parent == probe_parent:
            break
        probe_parent = parent
    if probe_parent and os.path.exists(probe_parent) and not os.path.isdir(probe_parent):
        problems.append("报告目录的父路径不是目录: %s" % probe_parent)
    return report_dir, problems


def load_landuse_codes(path=None):
    target = path or LANDUSE_CSV
    code2name = {}
    with open(target, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            code2name[row["code"].strip()] = row["name"].strip()
    if not code2name:
        raise ValueError("规划地类代码表为空: %s" % target)
    return code2name


def code_matches_rule(rule, code):
    if not code:
        return False
    if code in rule.get("exclude", ()):
        return False
    if code in rule.get("exact", ()):
        return True
    return any(code.startswith(p) for p in rule.get("prefixes", ()))


def classify_code(rows, code, is_z):
    """返回命中的 YDLXBM；未命中返回 None；多行命中抛 ValueError。"""
    hits = []
    for row in rows:
        if row.get("isUrbanBucket"):
            if code_matches_rule(row, code):
                hits.append(row["ydlxbm"])
        elif code_matches_rule(row, code):
            hits.append(KJ_URBAN if (is_z and row.get("urbanSplit")) else row["ydlxbm"])
    unique = list(dict.fromkeys(hits))
    if len(unique) > 1:
        raise ValueError("地类代码 %r (is_z=%r) 命中多行: %r" % (code, is_z, unique))
    return unique[0] if unique else None


def ace_columns(db_win_path, workdir):
    """ACE 只读枚举一个 MDB 的全部用户表与列 (薄入口)。

    读取实现在 host_env.ace_columns; 这里保留同名符号给既有调用与 mock。"""
    return host_env.ace_columns(db_win_path, workdir)


def preflight_spatial(spatial_db, r10, workdir, errs):
    """R10 前置校验 PC-04/PC-05: 图层在、字段齐、类型对 (D5)。

    类型以 T01 结构快照为权威 (R10 加载器已把资产与快照比对过,
    这里只比对资产登记的字段与实际库)。返回 (图层存在与否已并入 errs)。"""
    tables = ace_columns(spatial_db, workdir)
    for layer, spec in r10["spatialInputs"].items():
        if not isinstance(spec, dict) or "fields" not in spec:
            continue
        actual = tables.get(layer)
        if actual is None:
            errs.append("空间库缺图层 %s" % layer)
            continue
        # ACE/Jet 列名大小写不敏感, 资产登记名与实际列名可能只是大小写不同
        # (实测: 资产登记 Shape_Area, 容器自管列返回 SHAPE_Area)。按大写折叠
        # 一次索引, 业务字段与管理字段都经它查——旧代码用精确大小写查 actual,
        # 会在字段齐全时报"缺字段/缺管理字段"的假拦截。折叠只改比较方式, 不放宽
        # 判据: 真正缺字段仍然报错, 报错文本保持原样。
        folded = {name.upper(): col for name, col in actual.items()}
        for field in spec["fields"]:
            col = folded.get(field["name"].upper())
            if col is None:
                errs.append("空间库图层 %s 缺字段 %s" % (layer, field["name"]))
                continue
            got = ACE_TYPES.get(col.get("DATA_TYPE"))
            if got != field["esriType"]:
                errs.append("空间库 %s.%s 类型不符: 期望 %s, 实测 %s (DATA_TYPE=%s)"
                            % (layer, field["name"], field["esriType"], got,
                               col.get("DATA_TYPE")))
        # 管理字段 (Shape_Area 等) 在资产里只登记名字与用途: 容器自管、类型
        # 因容器而异, 只查存在, 不断言类型 (PC-05 只对登记了 esriType 的
        # 业务字段做类型比对)。
        for field in spec.get("managedFields", []):
            if field["name"].upper() not in folded:
                errs.append("空间库图层 %s 缺管理字段 %s"
                            % (layer, field["name"]))


def check_table_structure(table_db, structure, workdir, tables=None):
    """D1 结构门薄入口: 读列后交给 r10_r11_rules.check_table_structure。

    只比对生成表 (R10 资产 PC-10 的 tables 清单, 默认全部); 制表器
    不写的表 (如 JQJSXMJHB) 不在比对范围。名称/类型/文本长度按名比对;
    OBJECTID/OBJECTID_1 是容器键, 记录不阻断 (模板旧表用 OBJECTID_1,
    自建表用 GDB 管理的 OBJECTID)。返回问题列表。"""
    cols = ace_columns(table_db, workdir)
    return r10_r11_rules.check_table_structure(cols, structure, tables)


def resolve_administrative(der_dm, der_mc, arg_dm, arg_mc):
    """显式参数优先于空间库推导; 两者皆无 -> 阻断。

    参数与推导值不一致时记提醒 (不阻断, 已采用参数)。derivation 参数是
    (值 or None, 失败原因 or None)。返回 (xzqdm, xzqdm_src, xzqmc, xzqmc_src,
    warns, blocks, notes); notes 是给报告的口径提醒 (推导名称需人工核对等)。"""
    warns, blocks, notes = [], [], []
    der_dm_v, der_dm_why = der_dm
    der_mc_v, der_mc_why = der_mc

    if arg_dm:
        xzqdm, xzqdm_src = arg_dm, "命令行参数"
        if der_dm_v and str(arg_dm) != str(der_dm_v):
            warns.append("行政区代码: 显式参数与空间库推导值 %s 不一致, 已采用参数" % der_dm_v)
    elif der_dm_v:
        xzqdm, xzqdm_src = der_dm_v, "空间库推导"
    else:
        xzqdm, xzqdm_src = None, None
        blocks.append("无法确定行政区代码: 空间库推导失败 (%s), 且未提供 --xzqdm "
                      "(旧表格库兜底已废除)" % der_dm_why)

    if arg_mc:
        xzqmc, xzqmc_src = arg_mc, "命令行参数"
        if der_mc_v and str(arg_mc) != str(der_mc_v):
            warns.append("行政区名称: 显式参数与空间库推导值不一致, 已采用参数"
                         " (推导值见报告, 终端不显示)")
            # 提醒文字声称"推导值见报告", 就要把推导值真的写进报告 (notes
            # 只进报告文件, 终端不显示)
            notes.append("行政区名称空间库推导值: %s" % der_mc_v)
    elif der_mc_v:
        xzqmc, xzqmc_src = der_mc_v, "空间库推导"
        notes.append("行政区名称由 JQDLTB.ZLDWMC 推导, 请核对; 不对时用 --xzqmc 指定")
    else:
        xzqmc, xzqmc_src = None, None
        blocks.append("无法确定行政区名称: 空间库推导失败 (%s), 且未提供 --xzqmc "
                      "(旧表格库兜底已废除)" % der_mc_why)
    return xzqdm, xzqdm_src, xzqmc, xzqmc_src, warns, blocks, notes


def create_table_library(table_db, r10, workdir, arcgis_python):
    """D1: 目标表格库不存在时, 经 ArcPy worker 在 ASCII TEMP 暂存自建空库,
    再无替换搬移到目标位置 (ArcGIS 10.8 不能直写 WSL UNC)。

    worker 自检结构与 R10 表结构逐字段一致, 不一致不发布。"""
    structure = r10["resolvedTableStructure"]
    payload = {"tables": [{"name": tname,
                           "fields": [{"name": f["name"], "esriType": f["esriType"],
                                       "length": f["length"]} for f in spec["fields"]]}
                          for tname, spec in sorted(structure.items())],
              "staging": None}
    run_dir = Path(tempfile.mkdtemp(prefix="t18-create-", dir=str(workdir)))
    staging = run_dir / ("t18-staging-%s.mdb" % uuid.uuid4().hex)
    payload["staging"] = host_env.host_path(str(staging))
    job, result = run_dir / "job.json", run_dir / "result.json"
    job.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if not host_env.as_host_path(arcgis_python).is_file():
        block_exit("[错误] ArcGIS Desktop Python 不存在: %s" % arcgis_python)
    proc, _ = host_env.run_arcpy(
        lambda _attempt: [arcgis_python, host_env.host_path(str(WORKER_T18)),
                          host_env.host_path(str(job)),
                          host_env.host_path(str(result))],
        phase="read_or_staging", timeout=900, attempt_parent=run_dir)
    (run_dir / "worker.log").write_bytes((proc.stdout or b'') + (proc.stderr or b''))
    if proc.returncode != 0 or not result.is_file():
        create_failed_exit("[错误] T18 建库 worker 失败 (exit %d); 详见 %s"
                           % (proc.returncode, run_dir / "worker.log"), table_db)
    worker_result = json.loads(result.read_text(encoding="utf-8"))
    if worker_result.get("workerStatus") != "PASS":
        # worker 原文 (可能是 traceback, 含路径/字段名等) 不再透传到
        # 终端; 原始输出已由上方写入 worker.log, 这里只给状态与日志路径
        # (JSON 侧只有字符串, 不拼接原文)。
        create_failed_exit("[错误] T18 建库 worker 未通过结构自检 (worker 报错); "
                           "原文见 %s" % (run_dir / "worker.log"), table_db)
    # 暂存库是本次
    # 刚建的, 发布用不覆盖搬移, 目标被占用时搬移自然失败。
    try:
        fs_publish.publish_mdb_no_replace(staging, Path(table_db), run_dir)
    except host_env.Blocked as exc:
        create_failed_exit("[错误] 自建空库发布失败 (不覆盖搬移被拒): %s" % exc,
                           table_db)
    return staging



def _as_single(x):
    """数值圆整到 IEEE 单精度 (以最邻近的 float64 表示返回)。"""
    return struct.unpack("f", struct.pack("f", float(x)))[0]


def _single_ulp(x):
    """单精度值 x 的 1 ulp (以 float64 表示)。

    按绝对值的位模式取相邻值: 旧写法把位模式当有符号整数再 ±1, x 为
    0.0 时下界算成 NaN (位模式 0xFFFFFFFF), -0.0 时 pack("i") 越界。
    """
    a = abs(_as_single(x))
    n = struct.unpack("<I", struct.pack("<f", a))[0]
    return struct.unpack("<f", struct.pack("<I", n + 1))[0] - a


def cell_bad(want, got, esri_type):
    """按列类型比较计算值与回读值。

    库按列类型保存: 单精度列回读是 float32 的最短十进制表示, 双精度
    列存全精度值, 都没有小数位限制。FLOAT 列两边圆整到单精度再比,
    允差 1 ulp (按绝对值取位模式, 见 _single_ulp); 超出单精度范围的
    值判不符, OverflowError 不冒出调用方。DOUBLE 列: 1e-6 绝对容差。
    TEXT/整数列: 精确比较。回读缺值判不符; 该列在 R10 表结构中查
    不到类型时也判不符 (调用方负责在报告中写明列名), 不静默跳过。
    写入值与圆整口径不变。
    """
    if got is None:
        return want is not None
    if want is None or esri_type is None:
        return True
    if esri_type == "FLOAT":
        try:
            w = _as_single(want)
            d = abs(_as_single(got) - w)
        except OverflowError:
            return True
        # d 为 NaN (如超出单精度范围的值被圆整成 inf) 时 d <= ulp 为
        # False, 同样判不符; 不让任何异常冒出 main。
        return not (d <= _single_ulp(w))
    if esri_type == "DOUBLE":
        return abs(float(got) - float(want)) > 1e-6
    return got != want


def column_types(structure, table_name):
    """R10 表结构中某表的 {字段名: esriType}; 表不在结构中返回 {}。"""
    spec = structure.get(table_name) or {}
    return {f["name"]: f["esriType"] for f in spec.get("fields", [])}


def compare_readback(computed_rows, readback_rows, key_field, types, table_name):
    """回读逐行比较, 返回 (mismatch, unknown_cols, row_problem)。

    mismatch: 不符的行数 (含主键缺失行); unknown_cols: 在 R10 表结构
    中查不到类型的回读列 (表名.列名); row_problem: 行数/主键异常时为
    (回读行数, 预期行数), 否则 None。列类型不在代码里写死, 全部来自
    types 参数。"""
    cols = sorted(name for name in (readback_rows[0] if readback_rows else {})
                  if not name.upper().startswith("OBJECTID"))
    unknown = ["%s.%s" % (table_name, c) for c in cols if c not in types]
    rb_keyed = {r[key_field]: r for r in readback_rows}
    mismatch = 0
    row_problem = None
    if len(readback_rows) != len(computed_rows) or len(set(rb_keyed)) != len(computed_rows):
        row_problem = (len(readback_rows), len(computed_rows))
        mismatch += 1
    for r in computed_rows:
        b = rb_keyed.get(r[key_field])
        if not b:
            mismatch += 1
            continue
        if any(cell_bad(r[c], b.get(c), types.get(c)) for c in cols if c in r):
            mismatch += 1
    return mismatch, unknown, row_problem


def check_4401(gh_groups, code2name):
    """4401: 地类代码/名称与规则库 03 表对照。只返回提示文本 (质检会报, 属空间库问题, 不改退出码)。"""
    bad_codes, bad_names = set(), []
    for code, _z, _a, mc in gh_groups:
        if code not in code2name:
            bad_codes.add(code)
        elif mc and mc != code2name[code]:
            bad_names.append((code, mc, code2name[code]))
    warns = []
    if bad_codes:
        warns.append(f"4401: 空间库存在非法地类代码: {sorted(bad_codes)} (不在规则库 03 表中; 提示, 质检会报, 属空间库问题)")
    if bad_names:
        warns.append("4401: 以下图斑地类名称与代码表不一致: " + "; ".join(f"{c}: 图中[{m}] 应为[{n}]" for c, m, n in bad_names))
    return warns


def check_2301(mj_mismatch_rows):
    """2301: GHDLMJ 与 Shape_Area 一致性 (软件要求 round 相等)。
    只返回提示文本, 不改退出码。"""
    mj_bad = int(mj_mismatch_rows[0]["N"]) if mj_mismatch_rows else 0
    if mj_bad:
        return [f"2301: GHDLTB 有 {mj_bad} 个图斑 GHDLMJ 与 Shape_Area 四舍五入到2位不一致 "
                "(提示, 质检会报, 属空间库问题, 请先修空间库)"]
    return []


def print_terminal_summary(errs, warns, xzqmc_src, write_summary=None):
    """终端只输出结论与条数; 报告正文 (表格数据、提醒与阻断原文,
    含名称/面积等数据值) 只写报告文件, 不上终端, 终端也不给私报路径。

    write_summary: 本次写入状态, 由 main 在写库分支内置位后传入;
    取值仅 "未写（试运行）" / "已更新（备份: <路径>）" / "已新建（无备份）" /
    "已更新（备份: 未知）"; None 时不输出该行 (纯函数既有调用不受影响)。执行期
    中断不走这里 (写阶段直接 exec_exit)。"""
    print(f"[T18] 结论: {'有不通过项' if errs else '通过'}")
    print(f"[T18] 不通过项: {len(errs)} 条; 提示: {len(warns)} 条")
    if write_summary is not None:
        print(f"[T18] 写入: {write_summary}")
    if xzqmc_src == "空间库推导":
        print("[T18] 行政区名称由 JQDLTB.ZLDWMC 推导, 请核对; 不对时用 --xzqmc 指定")


def as_list(x):
    """PowerShell 单行结果会被展开成对象, 统一成列表。"""
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def g(v):
    """None 安全地转 float。"""
    return float(v) if v is not None else 0.0


class DerivationBlocked(Exception):
    """D4: 行政区代码/名称推导失败且无参数。blocks 是给报告的列表。"""

    def __init__(self, blocks):
        super(DerivationBlocked, self).__init__("; ".join(blocks))
        self.blocks = blocks


def compute_rows(spatial_db, r10, current_pop, plan_pop, workdir,
                 arg_xzqdm=None, arg_xzqmc=None):
    """从空间库计算 KJGNJGTZB 与 GHZBB 的行 (main §1–§4, 也是 T19-5 复算
    走的同一代码路径)。D4 推导失败且无参数 -> DerivationBlocked。

    返回 dict: gh_groups/jq_groups/gk/total_ha/cjdcq_ha/rows02/code2name/
    kj_rows/ghzbb_rows/xzqdm/xzqdm_src/xzqmc/xzqmc_src/warns。
    """
    layers = {"ghdltb": "GHDLTB", "jqdltb": "JQDLTB", "gkbj": "GKBJ", "cjdcq": "CJDCQ"}
    warns = []

    # ---- 1. 读取空间库汇总 ----
    dump = host_env.run_powershell({"mode": "dump", "spatialDb": host_env.host_path(spatial_db), "layers": layers}, workdir)
    gh_groups = [(r["GHDLBM"], r["SSBJLX"], g(r["A"]), r.get("GHDLMC")) for r in as_list(dump["ghGroups"])]
    jq_groups = [(r["JQDLBM"], bool(r["ZF"]), g(r["A"])) for r in as_list(dump["jqGroups"])]
    gk = {r["GKBJLXDM"]: g(r["A"]) / 10000.0 for r in as_list(dump["gkGroups"])}
    total_ha = sum(gk.values())
    cj = as_list(dump["cjdcq"])
    cjdcq_ha = g(cj[0]["A"]) / 10000.0 if cj else 0.0

    rows02 = r10["kjgnjgtzbRows"]
    code2name = load_landuse_codes()

    # ---- 1.5 行政区代码/名称 (D4) ----
    zldwdms = [str(r["ZLDWDM"]).strip() for r in as_list(dump["cjdcqZldwdm"]) if r.get("ZLDWDM")]
    zldw_prefixes = {z[:12] for z in zldwdms if len(z) >= 12}
    zldwmcs = sorted({str(r["ZLDWMC"]).strip() for r in as_list(dump["jqZldwmc"]) if r.get("ZLDWMC")})

    if len(zldw_prefixes) == 1:
        der_dm = (zldw_prefixes.pop(), None)
    else:
        der_dm = (None, "CJDCQ.ZLDWDM 前 12 位不唯一" if zldw_prefixes else "CJDCQ 无 ZLDWDM")
    if len(zldwmcs) == 1:
        short = re.sub(r"^.*(县|市|区|镇|乡|街道)", "", zldwmcs[0]).strip()
        der_mc = ((short, None) if short
                  else (None, "JQDLTB.ZLDWMC 去前缀后为空 (%s)" % zldwmcs[0]))
    else:
        der_mc = (None, "JQDLTB.ZLDWMC 有 %d 个值" % len(zldwmcs) if zldwmcs
                  else "JQDLTB 无 ZLDWMC")

    xzqdm, xzqdm_src, xzqmc, xzqmc_src, d4warns, d4blocks, d4notes = \
        resolve_administrative(der_dm, der_mc, arg_xzqdm, arg_xzqmc)
    warns.extend(d4warns)
    if d4blocks:
        raise DerivationBlocked(d4blocks)

    # ---- 2. 按口径分类汇总 (Shape_Area 求和, 平方米 -> 公顷) ----
    gh_sum = {r["ydlxbm"]: 0.0 for r in rows02}
    jq_sum = {r["ydlxbm"]: 0.0 for r in rows02}
    for code, ssbjlx, area, _ in gh_groups:
        bm = classify_code(rows02, code, ssbjlx == "Z")
        if bm is not None:
            gh_sum[bm] += area
    for code, zf, area in jq_groups:
        bm = classify_code(rows02, code, bool(zf))
        if bm is not None:
            jq_sum[bm] += area
    gh_sum = {k: v / 10000.0 for k, v in gh_sum.items()}
    jq_sum = {k: v / 10000.0 for k, v in jq_sum.items()}

    # ---- 3. 生成 KJGNJGTZB ----
    kj_rows = []
    for r in rows02:
        bm = r["ydlxbm"]
        jq, ghv = jq_sum[bm], gh_sum[bm]
        kj_rows.append({
            "YDLXBM": bm, "YDLXMC": r["ydlx"],
            "JQXZNMJ": jq, "JQXZNBZ": jq / total_ha * 100.0,
            "GHMBNMJ": ghv, "GHMBNBZ": ghv / total_ha * 100.0,
            "GHQNMJZJ": ghv - jq,
        })

    kj_by_bm = {r["YDLXBM"]: r for r in kj_rows}
    s = lambda bms, k: sum(kj_by_bm[b][k] for b in bms)
    kj_village_codes = r10["kjVillageCodes"]
    kj_village_jq = s(kj_village_codes, "JQXZNMJ");  kj_village_gh = s(kj_village_codes, "GHMBNMJ")
    kj_urban_jq = kj_by_bm[KJ_URBAN]["JQXZNMJ"]; kj_urban_gh = kj_by_bm[KJ_URBAN]["GHMBNMJ"]

    # ---- 4. 生成 GHZBB (骨架读 R10 资产, 见 D2; 人口必填见 D3) ----
    ghz = {
        "村域建设用地总面积":       (kj_urban_jq + kj_village_jq + s(KJ_JCQS, "JQXZNMJ"),
                                     kj_urban_gh + kj_village_gh + s(KJ_JCQS, "GHMBNMJ")),
        "村域城乡建设用地面积":     (kj_urban_jq + kj_village_jq, kj_urban_gh + kj_village_gh),
        "村庄建设用地规模":         (kj_village_jq, kj_village_gh),
        "公共管理与公共服务用地规模": (kj_by_bm["08"]["JQXZNMJ"], kj_by_bm["08"]["GHMBNMJ"]),
        "公用设施用地规模":         (kj_by_bm["1301-1310,1312"]["JQXZNMJ"], kj_by_bm["1301-1310,1312"]["GHMBNMJ"]),
        "生态保护红线面积":         (gk.get("0102", 0.0), round(gk.get("0102", 0.0), 2)),
        "永久基本农田保护面积":     (gk.get("0202", 0.0), round(gk.get("0202", 0.0), 2)),
        "耕地保有量":               (kj_by_bm["01"]["JQXZNMJ"], kj_by_bm["01"]["GHMBNMJ"]),
        "林地保有量":               (kj_by_bm["03"]["JQXZNMJ"], kj_by_bm["03"]["GHMBNMJ"]),
        "湿地面积":                 (kj_by_bm["05"]["JQXZNMJ"], kj_by_bm["05"]["GHMBNMJ"]),
    }
    ghz["人均村庄建设用地面积"] = (kj_village_jq * 10000.0 / current_pop,
                                   kj_village_gh * 10000.0 / plan_pop)

    ghzbb_rows = []
    for entry in r10["ghzbbSkeleton"]["indicators"]:
        zbmc, zbsx, zbdw = entry["name"], entry["zbsx"], entry["zbdw"]
        if zbmc not in ghz:
            block_exit(f"[错误] R10 骨架指标 {zbmc} 无计算来源 — 资产与制表器逻辑出现偏差, 拒绝运行")
        ghzbb_rows.append({"ZBMC": zbmc, "ZBSX": zbsx, "ZBDW": zbdw,
                           "XZJQN": ghz[zbmc][0], "GHMBN": ghz[zbmc][1]})

    return {"gh_groups": gh_groups, "jq_groups": jq_groups, "gk": gk,
            "total_ha": total_ha, "cjdcq_ha": cjdcq_ha, "rows02": rows02,
            "code2name": code2name, "kj_rows": kj_rows, "ghzbb_rows": ghzbb_rows,
            "xzqdm": xzqdm, "xzqdm_src": xzqdm_src,
            "xzqmc": xzqmc, "xzqmc_src": xzqmc_src, "warns": warns,
            "notes": d4notes, "mj_mismatch": as_list(dump["mjMismatch"])}


# ---------------------------------------------------------------------------
# 子动作 `recent-projects`: 近期建设项目表 (JQJSXMJHB) 受控代填
#
# 与旧制表的分工: 旧制表从空间库算 GHZBB／KJGNJGTZB 并整表覆盖, 从不写
# JQJSXMJHB; 本动作只写 JQJSXMJHB, 不读空间库、不建库、不改结构、不需要 ArcPy。
# 内容由人给出, CLI 只做格式与字段校验和受控写入, 不替人分类或估算。
# ---------------------------------------------------------------------------

RECENT_ACTION = "recent-projects"
RECENT_TABLE = "JQJSXMJHB"
PEER_IDENTITY_TABLES = ("GHZBB", "KJGNJGTZB")
# 容器键由库分配: 出现在 JSON 里即拒绝 (不接受调用方指定系统键)。
RECENT_SYSTEM_KEYS = ("OBJECTID", "OBJECTID_1", "FID")
# 目标表没有库分配的自动 OBJECTID 时的两条出路: 只写这个事实, 不承诺自动换键,
# 也不把旧式库说成"不标准"——它是历史产物, 只是本动作不代填键。
RECENT_KEY_LAYOUT_HINT = (
    "① 在 Access 中把该表格库另存为新版标准表格库（主键为自动 OBJECTID）后重跑；"
    "② 由设计人员手工填表。本动作不按最大值代填键，也不试写换键。")

RECENT_EPILOG = """\
近期建设项目表 (JQJSXMJHB) 受控代填 —— 只写本表, 不计算、不建库、不改结构。

输入 JSON (UTF-8) 根对象:
  {"XZQDM":"<12位村代码>","XZQMC":"<村名>","rows":[{"XMLX":"...","XMMC":"...","YDMJ":0}]}
  行的允许键: XMLX XMMC YDMJ GDCS FMGK JSNX TZE JYZJLY BZ; 拒绝未知键、重复键与
  由调用方指定的系统键 (OBJECTID／OBJECTID_1／FID)。XZQDM 为 12 位 ASCII 数字
  (保留前导零); 村名、项目类型、项目名称不能空白; 原文照存, 不裁剪、不改写。
  村代码与村名以根对象为准, 行内重复给出同一个值也照样接受 (写入仍取根对象); 行内
  值先按同一字段规则校验, 与根对象不一致才退 2 (报行号与字段名)。选填文本给空白
  字符串等同未填 (存 NULL); 数值超出 DOUBLE 可表示范围按输入不合约退 2。
  必填: XZQDM XZQMC XMLX XMMC YDMJ (YDMJ 为 >=0 的有限数值); 其余可缺省或显式 null。

模式:
  append   只追加本次清单, 旧键及其旧值全部保留; 不按名称匹配、不更新、不自动去重。
  replace  以本次清单替换该表全部业务行; 表内已有行时必须同时给 --confirm-replace。
  空表可直接 replace; append 带 --confirm-replace 视为参数错误。

写目标: 只写真实路径落在受控工作副本 _cungui_work 路径分量下、已存在的规划表格
.mdb; 工具树、已知送检成果包、标准送检子目录与工作副本之外一律退 2 (无旁路)。
输入 JSON 只读, 不得与写目标指向同一文件。
村码与村名核对: 目标库已有规划指标表 (GHZBB／KJGNJGTZB) 提供村码、村名时, 清单顶层
须与其一致 (按数据库文本口径对称忽略尾随空格, 不改清单原文); 已有指标表身份冲突或
与清单不一致时写前退 2、零写、不备份 (不回显具体值)。指标表无可用身份时仅放行,
不代表已完成官方村名核验。
容器键: 只支持库分配的自动 OBJECTID。目标表只有旧式显式主键 OBJECTID_1 (或没有
自动 OBJECTID) 时写前退 2、零写、不备份——两条出路: 在 Access 中把该表格库另存为
新版标准表格库 (主键为自动 OBJECTID) 后重跑, 或由设计人员手工填表。本动作不按
最大值代填键、不试写换键, 也不承诺自动转换。

版本绑定: 只读预备时取目标库哈希与「键 → 旧行」快照; 采样前后库变即视为已作废 (退 3,
未写库)。备份写在同目录 <库名>_backup_<时间戳>.mdb, 不复用旧备份、不覆盖同名文件;
事务首条 DML 之前复核备份哈希与旧行完整值 (不只比行数), 锁冲突、同条数改值、换键或
备份不符都停住、不写库。

退出码与结果块 (stdout 最后一段, 首尾定界 ----- cungui result ----- / ----- end -----):
  0  提交并经只读回读通过                code: none, written: yes; 给 rows_before/rows_submitted/rows_after
  2  入参/路径/结构前提拒绝, 未写库        code: preflight, written: no, backup: none
  3  确认未写的执行故障 (首条 DML 前停止、已明确回滚、只读预备中断或库变)
     code: exec, written: no
  4  非空表替换缺少本次明确确认, 未写库    code: decision_required, written: no, backup: none
  5  write_unverified 写入未认证 (已写／状态未知): 停机核现场, 严禁盲重试
     code: exec|selfcheck|unknown; CommitTrans() 成功但回读失败/不符给 written: yes;
     提交/回滚无法确认、写通道中断且无法证实未写或顶层未预期异常给 written: unknown;
     backup 给 none／已核实存在且与写前版本一致的路径／unknown。

结果块键: command／status／exit_code／code／action／written／backup／rows_before／
rows_submitted／rows_after／table_path／summary／next_action。
本动作不自动运行 cungui verify, 也不等同官方质检通过: 写入后请设计人员核对业务值
并运行 cungui verify。
示例:
  cungui tables recent-projects --table-db "<规划表格.mdb>" --input-json "<清单.json>" --mode append"""


class ArgumentRejected(Exception):
    """本动作的参数错误: 只带可安全回显的固定摘要, 不含原始参数值。"""


def _safe_parse_reason(message):
    """把 argparse 原文压成不回显参数的固定摘要。

    直接透传 argparse 文本会把 `unrecognized arguments: --x=业务值` 里的值打到
    stderr; 这里只保留选项名一类安全信息。
    """
    text = str(message)
    if "expected one argument" in text:
        return "有选项缺少取值"
    if "unrecognized arguments" in text:
        return "有无法识别的参数（选项名不在本动作支持范围内）"
    if "the following arguments are required" in text:
        names = text.split(":", 1)[1].strip() if ":" in text else ""
        return ("缺少必需参数 %s" % names) if names else "缺少必需参数"
    return "参数不合法"


class _SafeParser(argparse.ArgumentParser):
    """参数错误只抛固定摘要; `--help` 仍走 argparse 正常输出并退 0。"""

    def error(self, message):
        raise ArgumentRejected(_safe_parse_reason(message))


def _recent_parser():
    ap = _SafeParser(
        prog="cungui tables recent-projects", allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="近期建设项目表 (JQJSXMJHB) 受控代填: 按人工确认的清单追加或替换",
        epilog=RECENT_EPILOG)
    ap.add_argument("--table-db", required=True,
                    help="规划表格 .mdb 路径 (写目标: 须已存在且真实路径在 _cungui_work 内)")
    ap.add_argument("--input-json", required=True,
                    help="近期建设项目清单 (UTF-8 JSON, 只读; 不得与 --table-db 同一文件)")
    ap.add_argument("--mode", required=True,
                    help="append 只追加本次清单; replace 以本次清单替换全部业务行")
    ap.add_argument("--confirm-replace", action="store_true",
                    help="replace 且表内已有行时的本次明确确认 (取得后方可清表重写)")
    return ap


def _recent_block(exit_code, code, summary, next_action, **extra):
    """本动作的终端结果块: command 恒为 tables, 另给 action 与写入事实。"""
    keys = {"action": RECENT_ACTION, "written": "no", "backup": "none"}
    keys.update(extra)
    keys[result_block.KEY_SUMMARY] = summary
    keys[result_block.KEY_NEXT_ACTION] = next_action
    result_block.emit("tables", exit_code, code, **keys)
    return exit_code


def _recent_reject(reason, next_action=None, **extra):
    """写前拒绝 (退 2 / preflight): 未写库、无备份。reason 只含行号/字段名一类安全信息。"""
    print("[错误] 近期项目代填: %s" % reason, file=sys.stderr)
    return _recent_block(
        2, result_block.CODE_PREFLIGHT,
        summary="近期项目代填的前置条件不满足（%s），未写库" % reason,
        next_action=next_action or ("按 stderr 的提示修正清单／路径／目标结构后重跑 "
                                    "cungui tables recent-projects"),
        **extra)


class _RecentInputError(Exception):
    """清单不合合约: 只带行号与字段名一类安全信息 (不回显任意键与值)。"""

    def __init__(self, reason, row=None, field=None):
        self.reason, self.row, self.field = reason, row, field
        super(_RecentInputError, self).__init__(self.message())

    def message(self):
        parts = []
        if self.row is not None:
            parts.append("第 %d 行" % self.row)
        if self.field is not None:
            parts.append("字段 %s" % self.field)
        parts.append(self.reason)
        return "，".join(parts)


class _Pairs(dict):
    """带重复键记录的解析结果 (object_pairs_hook 用)。"""

    duplicates = ()


def _pairs_hook(pairs):
    """记录重复键: JSON 允许同名键, 这里不静默取最后一个。"""
    seen, duplicates = set(), []
    for key, _value in pairs:
        if key in seen:
            duplicates.append(key)
        seen.add(key)
    obj = _Pairs(pairs)
    obj.duplicates = duplicates
    return obj


def _reject_constant(name):
    """NaN／Infinity 不是标准 JSON 数值; 解析期就拒, 不留到转换阶段。"""
    raise _RecentInputError("清单不是合法 JSON: 含非标准数值 (%s)，JSON 数值必须有限" % name)


def load_recent_input(path):
    """读 UTF-8 清单并解析; 结构错误抛 `_RecentInputError` (不含文件内容)。"""
    try:
        with open(path, "rb") as stream:
            raw = stream.read()
    except OSError as exc:
        raise _RecentInputError("清单文件无法读取（%s）" % type(exc).__name__)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _RecentInputError("清单不是 UTF-8 文本")
    try:
        return json.loads(text, object_pairs_hook=_pairs_hook,
                          parse_constant=_reject_constant)
    except _RecentInputError:
        raise
    except ValueError as exc:
        line = getattr(exc, "lineno", None)
        where = ("（第 %d 行附近）" % line) if isinstance(line, int) else ""
        raise _RecentInputError("清单不是合法 JSON%s" % where)


def _recent_text_value(value, field, row):
    """文本字段: 必填不能空白; 选填空白按未填写 (NULL), 与省略、显式 null 一致。

    非空原文一字不改 (不裁剪、不折叠空格), 只按字段声明的字符上限检查; 实际可写
    长度另由目标表的既有列判定, 不在这里猜。
    """
    if not isinstance(value, str):
        raise _RecentInputError("必须是文本", row, field["name"])
    if not value.strip():
        if field.get("constraint") == "M":
            raise _RecentInputError("不能空白", row, field["name"])
        return None
    limit = field.get("length")
    if limit and len(value) > limit:
        raise _RecentInputError("超出字段长度上限 %d" % limit, row, field["name"])
    return value


def _recent_number_value(value, field, row):
    """数值字段: 布尔、数值字符串与 NaN／无穷都不当作数字。"""
    name = field["name"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _RecentInputError("必须是 JSON 数值", row, name)
    if isinstance(value, float) and not math.isfinite(value):
        raise _RecentInputError("必须是有限数值", row, name)
    esri = field["esriType"]
    if esri == "SHORT":
        if not isinstance(value, int):
            raise _RecentInputError("必须是整数", row, name)
        if not (-32768 <= value <= 32767):
            raise _RecentInputError("超出 SHORT 取值范围", row, name)
        return value
    if esri == "LONG":
        if not isinstance(value, int):
            raise _RecentInputError("必须是整数", row, name)
        if not (-2147483648 <= value <= 2147483647):
            raise _RecentInputError("超出 LONG 取值范围", row, name)
        return value
    try:
        number = float(value)
    except OverflowError:
        # 大整数字面量在 JSON 里合法, 但转 DOUBLE 会溢出: 按输入不合约处理,
        # 不让它掉进执行异常 (退 3)。
        raise _RecentInputError("超出 DOUBLE 可表示范围", row, name)
    if not math.isfinite(number):
        raise _RecentInputError("必须是有限数值", row, name)
    if name == "YDMJ" and number < 0:
        raise _RecentInputError("不能为负数", row, name)
    return number


def _recent_xzqdm_value(value, row=None):
    """村代码: 12 位 ASCII 数字, 保留前导零, 原文照存。"""
    if (not isinstance(value, str) or len(value) != 12 or not value.isascii()
            or not value.isdigit()):
        raise _RecentInputError("必须是 12 位 ASCII 数字（保留前导零）", row, "XZQDM")
    return value


def validate_recent_input(payload, fields):
    """按 R10 表结构的 JQJSXMJHB 行校验清单; 返回 (XZQDM, XZQMC, 行列表)。"""
    allowed = {field["name"]: field for field in fields}
    if not isinstance(payload, dict):
        raise _RecentInputError("根对象必须是 JSON 对象")
    for key in getattr(payload, "duplicates", ()):
        raise _RecentInputError("重复键", field=(key if key in ("XZQDM", "XZQMC", "rows")
                                                else "未知字段"))
    for key in payload:
        if key not in ("XZQDM", "XZQMC", "rows"):
            raise _RecentInputError("不在本动作支持范围内", field="未知字段")
    if "XZQDM" not in payload:
        raise _RecentInputError("缺少必填字段", field="XZQDM")
    xzqdm = _recent_xzqdm_value(payload["XZQDM"])
    if "XZQMC" not in payload:
        raise _RecentInputError("缺少必填字段", field="XZQMC")
    xzqmc = _recent_text_value(payload["XZQMC"], allowed["XZQMC"], None)
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise _RecentInputError("rows 必须是数组", field="rows")
    if not rows:
        raise _RecentInputError("清单为空（rows 至少一行）", field="rows")

    result = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise _RecentInputError("必须是 JSON 对象", index)
        for key in getattr(row, "duplicates", ()):
            raise _RecentInputError("重复键", index,
                                    (key if key in allowed else "未知字段"))
        for key in row:
            if key in ("XZQDM", "XZQMC"):
                # 顶层仍是唯一来源; 行内重复给出同一个值是冗余而非歧义, 按字段规则
                # 校验后逐字符比对: 相同就放过, 不同才拒——那时写进去的村代码与
                # 清单不符, 必然过不了 `XZQDM='[XZQDM]'` 的质检。
                same = (_recent_xzqdm_value(row[key], index) if key == "XZQDM"
                        else _recent_text_value(row[key], allowed[key], index))
                expected = xzqdm if key == "XZQDM" else xzqmc
                if same != expected:
                    raise _RecentInputError("与顶层取值不一致", index, key)
                continue
            if key in RECENT_SYSTEM_KEYS:
                raise _RecentInputError("不接受调用方指定的系统键", index, key)
            if key not in allowed:
                raise _RecentInputError("不在本动作支持范围内", index, "未知字段")
        values = {}
        for field in fields:
            name = field["name"]
            if name in ("XZQDM", "XZQMC"):
                # 行内不接受这两个键; 值只来自根对象, 在下面逐行填入。
                continue
            if name not in row or row[name] is None:
                if field.get("constraint") == "M":
                    raise _RecentInputError("缺少必填字段", index, name)
                values[name] = None   # 缺省与显式 null 都不代编, 按空值写入
                continue
            if field["esriType"] == "TEXT":
                values[name] = _recent_text_value(row[name], field, index)
            else:
                values[name] = _recent_number_value(row[name], field, index)
        # 村代码与村名以根对象为准逐行填入, 不从旧行或来源库推导 (行内不接受这两个键)。
        values["XZQDM"] = xzqdm
        values["XZQMC"] = xzqmc
        result.append(values)
    return xzqdm, xzqmc, result


def recent_target_problems(table_win, structure, workdir, rows):
    """只读核实写目标: 表在、列齐、类型对、既有列容得下本次输入。

    只查辨认写目标与执行赋值所需的结构, 不执行整库质检。返回 (问题列表, 键列名,
    文本列的实际长度, 目标库中存在的指标主表名列表); 实际长度用于绑定参数的长度上限,
    不拿结构声明值替代。
    """
    columns = ace_columns(table_win, workdir)
    peer_tables = []
    for want in PEER_IDENTITY_TABLES:
        for name in columns:
            if str(name).upper() == want:
                peer_tables.append(name)
                break
    actual = columns.get(RECENT_TABLE)
    if actual is None:
        return ["目标库缺表 %s（不是标准规划表格库副本）" % RECENT_TABLE], None, {}, []
    folded = {name.upper(): col for name, col in actual.items()}
    problems = []
    key_name = None
    actual_lengths = {}
    if "OBJECTID" in folded:
        # 库分配的自动容器键, 写入时由库自增。迁移后的旧库可能同时留着 OBJECTID_1
        # 一类的遗留字段: 有自动键就以它为准, 遗留字段不拦写入, 其旧值也不改写。
        key_name = "OBJECTID"
    elif "OBJECTID_1" in folded:
        # 旧式库的主键是手填的 OBJECTID_1, 没有库分配的自动键。写进去的键由谁负责
        # 必须唯一确定: 本动作不猜键、不按最大值代填、也不试写一次看行不行。
        problems.append("目标表 %s 只有旧式主键 OBJECTID_1（没有自动 OBJECTID）：%s"
                        % (RECENT_TABLE, RECENT_KEY_LAYOUT_HINT))
    else:
        problems.append("目标表 %s 缺自动 OBJECTID 容器键：%s"
                        % (RECENT_TABLE, RECENT_KEY_LAYOUT_HINT))
    want_types = {"TEXT": "String", "DOUBLE": "Double", "SHORT": "SmallInteger",
                  "LONG": "Integer"}
    for field in structure[RECENT_TABLE]["fields"]:
        col = folded.get(field["name"].upper())
        if col is None:
            problems.append("目标表 %s 缺列 %s" % (RECENT_TABLE, field["name"]))
            continue
        got = ACE_TYPES.get(col.get("DATA_TYPE"))
        want = want_types[field["esriType"]]
        if got != want:
            problems.append("目标表列 %s 类型不符: 期望 %s, 实测 %s"
                            % (field["name"], want, got))
            continue
        if field["esriType"] != "TEXT":
            continue
        actual_len = col.get("CHARACTER_MAXIMUM_LENGTH")
        if actual_len is None:
            continue
        actual_lengths[field["name"]] = int(actual_len)
        for index, row in enumerate(rows, 1):
            value = row.get(field["name"])
            if value is not None and len(value) > int(actual_len):
                problems.append("目标表列 %s 的既有长度 %d 容不下第 %d 行输入（不截断、不扩列）"
                                % (field["name"], int(actual_len), index))
                break
    return problems, key_name, actual_lengths, peer_tables


def _recent_row_value(row, name):
    """按列名取值 (ACE 返回的列名大小写可能不同); 缺列返回 None。"""
    if name in row:
        return row[name]
    for key, value in row.items():
        if str(key).upper() == name.upper():
            return value
    return None


def _peer_identity_problem(tables_map, peer_tables, xzqdm, xzqmc):
    """比对目标表格库已有指标表（GHZBB/KJGNJGTZB）的村码与村名; 不回显真实值。

    按数据库文本口径对称忽略尾随空格进行比较，不修改清单原文。
    无可用身份依据（表缺失或全为空行）时返回 None 放行，不声称已核验官方村名。
    """
    identities = set()
    for table_name in peer_tables:
        for row in as_list(tables_map.get(table_name)):
            raw_dm = _recent_row_value(row, "XZQDM")
            raw_mc = _recent_row_value(row, "XZQMC")
            dm = "" if raw_dm is None else str(raw_dm).rstrip(" ")
            mc = "" if raw_mc is None else str(raw_mc).rstrip(" ")
            if not dm and not mc:
                continue
            identities.add((dm, mc))
    if not identities:
        return None
    if len(identities) > 1:
        return ("目标表格库已有规划指标表内行政区代码或名称不唯一，未写库；"
                "请先核对目标表格库并刷新指标表后再代填")
    want_dm, want_mc = next(iter(identities))
    if not want_dm or not want_mc:
        return ("目标表格库已有规划指标表缺少完整的行政区代码或名称，未写库；"
                "请先核对目标表格库并刷新指标表后再代填")
    mismatch = []
    if want_dm != str(xzqdm).rstrip(" "):
        mismatch.append("XZQDM")
    if want_mc != str(xzqmc).rstrip(" "):
        mismatch.append("XZQMC")
    if mismatch:
        return ("清单顶层 %s 与目标表格库已有规划指标表不一致，未写库；"
                "请在本机核对清单村码与官方要求的全称村名后再重跑"
                % "/".join(mismatch))
    return None


def _recent_cell_equal(want, got, esri_type):
    if want is None or got is None:
        return want is None and got is None
    if esri_type == "TEXT":
        return str(got).rstrip(" ") == str(want).rstrip(" ")
    if esri_type == "DOUBLE":
        try:
            return abs(float(got) - float(want)) <= 1e-6
        except (TypeError, ValueError):
            return False
    try:
        return int(got) == int(want)
    except (TypeError, ValueError):
        return False


def _recent_compare_rows(expected, readback, fields, table_name):
    """提交后只读回读与本次清单的业务值多重集比对; 返回问题描述 (不含数据值)。"""
    if len(readback) != len(expected):
        return ["%s 行数不符（期望 %d 行，回读 %d 行）"
                % (table_name, len(expected), len(readback))]
    names = [field["name"] for field in fields]
    types = [field["esriType"] for field in fields]
    unmatched = list(range(len(readback)))
    mismatched = 0
    for want in expected:
        hit = None
        for index in unmatched:
            got = [_recent_row_value(readback[index], name) for name in names]
            if all(_recent_cell_equal(w, g, t) for w, g, t in zip(want, got, types)):
                hit = index
                break
        if hit is None:
            mismatched += 1
        else:
            unmatched.remove(hit)
    if mismatched:
        return ["%s 有 %d 行与本次清单等值匹配不上" % (table_name, mismatched)]
    return []


def _recent_exec_from_disk(table_path, backup_path, pre_state, rows_before, submitted):
    """写入通道中断: 按磁盘现场定 written, 不拿"进程失败"推断没写。"""
    now = _safe_state(str(table_path))
    backup_exists = os.path.isfile(backup_path)
    backup_state = os.path.abspath(backup_path) if backup_exists else "none"
    if now is not None and now == pre_state:
        written = "no"          # 库与写前完全一致, 且没有发生写入
    else:
        written = "unknown"     # 无法证实提交或回滚
    return _recent_block(
        3 if written == "no" else 5, result_block.CODE_EXEC,
        summary="写入通路中断（执行未完成），按磁盘现场报 written: %s" % written,
        next_action="先按 written 与备份状态核目标表格库现场，确认是否已写入再决定重跑；"
                    "不要盲目重放或覆盖恢复",
        written=written, backup=backup_state, rows_before=rows_before,
        rows_submitted=submitted, table_path=os.path.abspath(str(table_path)))


def recent_projects(argv):
    """`tables recent-projects` 的入口: 解析参数, 交给执行函数, 返回退出码。"""
    try:
        args = _recent_parser().parse_args(argv)
    except ArgumentRejected as exc:
        print("[错误] 近期项目代填: 入参不合约（%s）" % exc, file=sys.stderr)
        return _recent_block(
            2, result_block.CODE_PREFLIGHT,
            summary="近期项目代填的入参不合约，未写库",
            next_action="入参不合约（%s）；按 cungui tables recent-projects --help 修正参数后重跑" % exc)
    try:
        return _recent_projects_run(args)
    except host_env.Blocked as exc:
        # 只可能发生在调子进程之前的路径语法/临时目录前提检查上。
        return _recent_block(
            2, result_block.CODE_PREFLIGHT,
            summary="宿主通路前提不满足（%s），未写库" % type(exc).__name__,
            next_action="检查 Windows 临时目录与路径形式后重跑")


def _recent_projects_run(args):
    """执行 `tables recent-projects`: 只读准备 → 备份 → 单事务写入 → 回读。"""
    try:
        r10 = r10_r11_rules.load_r10(DEFAULT_R10)
    except r10_r11_rules.RuleError as exc:
        return _recent_reject("R10 制表接口资产加载失败（%s）" % type(exc).__name__)
    structure = r10["resolvedTableStructure"]
    if RECENT_TABLE not in structure:
        return _recent_reject("R10 资产未定义表结构 %s" % RECENT_TABLE)
    fields = structure[RECENT_TABLE]["fields"]

    if args.mode not in ("append", "replace"):
        return _recent_reject("模式不合法：只接受 append 或 replace")
    if args.mode == "append" and args.confirm_replace:
        return _recent_reject("追加模式不支持清表确认开关：追加不需要清表确认，"
                              "要替换请改用替换模式")
    try:
        table_path = host_env.host_path(args.table_db)
        json_path = host_env.host_path(args.input_json)
    except host_env.Blocked:
        return _recent_reject("目标表格库与清单路径必须是 Windows 盘符或 UNC 绝对路径")
    if not table_path.lower().endswith(".mdb"):
        return _recent_reject("目标表格库必须是规划表格 .mdb")
    if not os.path.isfile(table_path):
        return _recent_reject("目标表格库不存在：本动作只更新已有库，不建库")
    if not os.path.isfile(json_path):
        return _recent_reject("清单文件不存在")
    if host_env.same_path(table_path, json_path):
        return _recent_reject("清单路径与目标表格库指向同一文件：清单只读，不能当写目标")
    if not inside_controlled_work_copy(table_path):
        return _recent_reject("目标表格库不在受控工作副本 %s 内" % WORK_COPY_DIRNAME)
    backup_dir = os.path.dirname(os.path.abspath(str(table_path)))
    reason = path_options.find_protected_write_reason(backup_dir, REPO_ROOT)
    if reason is not None:
        return _recent_reject("目标表格库或备份目录不得落在%s内" % reason[2])

    try:
        # 村代码/村名已按根对象逐行填入 rows, 这里只做校验与取值; 不从来源库推导。
        xzqdm, xzqmc, rows = validate_recent_input(load_recent_input(json_path), fields)
    except _RecentInputError as exc:
        return _recent_reject("清单内容不合约：%s" % exc.message())

    try:
        workdir = host_env.host_temp()
    except host_env.Blocked:
        return _recent_reject("Windows 临时目录不可用")
    try:
        problems, key_name, actual_lengths, peer_tables = recent_target_problems(
            host_env.host_path(table_path), structure, workdir, rows)
    except host_env.Blocked:
        return _recent_block(
            3, result_block.CODE_EXEC,
            summary="ACE 只读通道中断（执行未完成），未写库",
            next_action="检查 ACE 驱动与目标表格库是否被独占打开后重跑")
    if problems:
        return _recent_reject("目标表格库结构不合约：%s" % "；".join(problems))

    # 只读预备: 目标库哈希与「键 → 旧行」快照必须在同一次采样里取到。采样前后
    # 库字节/时间戳变了就说明别人刚改过, 本次确认已不作数——不带陈旧快照继续。
    hash_before = _safe_state(str(table_path))
    if hash_before is None:
        return _recent_reject("目标表格库状态无法核实（读取失败），未写库")
    try:
        read = host_env.run_powershell(
            {"mode": "readtables", "db": host_env.host_path(table_path),
             "tables": [RECENT_TABLE] + list(peer_tables)}, workdir)
    except host_env.Blocked:
        return _recent_block(
            3, result_block.CODE_EXEC,
            summary="ACE 只读通道中断（读旧行未完成），未写库",
            next_action="检查 ACE 驱动与目标表格库是否被独占打开后重跑")
    before_rows = as_list((read.get("tables") or {}).get(RECENT_TABLE))
    rows_before = len(before_rows)
    hash_after = _safe_state(str(table_path))
    if hash_after is None:
        return _recent_reject("目标表格库状态无法核实（读取后复查失败），未写库")
    if hash_after != hash_before:
        return _recent_block(
            3, result_block.CODE_EXEC,
            summary="只读预备期间目标表格库发生变化（采样快照已作废），未写库",
            next_action="确认没有其他程序正在改这个库，重新核对清单并取得本次确认后再重跑",
            written="no", backup="none", rows_before=rows_before,
            table_path=os.path.abspath(str(table_path)))

    peer_problem = _peer_identity_problem(
        read.get("tables") or {}, peer_tables, xzqdm, xzqmc)
    if peer_problem:
        return _recent_reject(peer_problem)

    if args.mode == "replace" and rows_before > 0 and not args.confirm_replace:
        return _recent_block(
            4, result_block.CODE_DECISION,
            summary="目标表已有 %d 行；按确认清单替换需本次明确确认，未备份未写入" % rows_before,
            next_action="取得本次明确确认后加 --confirm-replace 重跑，或改用 --mode append 只追加",
            rows_before=rows_before, table_path=os.path.abspath(str(table_path)))

    # 写前状态就是这次采样到的版本: 备份与写入都以它为准, 不在稍后重采样。
    pre_state = hash_after
    old_keys = []
    old_values = []
    for row in before_rows:
        key_value = _recent_row_value(row, key_name)
        if key_value is None:
            return _recent_reject("目标表已有行缺容器键 %s，未写库" % key_name)
        old_keys.append(key_value)
        old_values.append([_recent_row_value(row, field["name"]) for field in fields])
    backup_path = unique_backup_path(str(table_path))
    submitted = [[row[field["name"]] for field in fields] for row in rows]
    # expected 只给提交后的只读回读比较用 (_recent_compare_rows), 不作为 worker 入参:
    # worker 在事务内按提交清单 (replace) 或本次新增行 (append) 自己比对。
    expected = list(old_values) if args.mode == "append" else []
    expected.extend(submitted)
    job = {"mode": "recentproj", "db": host_env.host_path(table_path),
           "table": RECENT_TABLE, "action": args.mode,
           "columns": [{"name": f["name"], "esriType": f["esriType"],
                        "length": actual_lengths.get(f["name"], f.get("length"))}
                       for f in fields],
           "rows": submitted,
           "oldKeys": old_keys, "oldRows": old_values,
           "dbSha256": pre_state[0],
           "keyName": key_name,
           "backupPath": host_env.host_path(backup_path)}
    try:
        wres = host_env.run_powershell(job, workdir)
    except host_env.Blocked:
        return _recent_exec_from_disk(table_path, backup_path, pre_state,
                                      rows_before, len(rows))

    backup_actual = wres.get("backup")
    if backup_actual and os.path.isfile(backup_actual):
        backup_state = os.path.abspath(backup_actual)
    elif backup_actual:
        backup_state = "unknown"
    else:
        backup_state = "none"
    facts = {"backup": backup_state, "rows_before": rows_before,
             "rows_submitted": len(rows), "table_path": os.path.abspath(str(table_path))}
    if wres.get("commitUnknown"):
        # 提交或回滚都无法确认: 既不能报已写, 也不能报未写。
        return _recent_block(
            5, result_block.CODE_EXEC,
            summary="提交/回滚结果无法确认（连接或事务中断），写入状态未知；不得当作已写或未写",
            next_action="按磁盘现场与备份核实目标表格库后再决定；确认前不要重放、恢复或继续下游",
            written="unknown", **facts)
    if wres.get("committed") is not True:
        # worker 交付的确定结论: 首条 DML 前已停止, 或写入后已明确回滚。
        stage = str(wres.get("stopStage") or "")
        if wres.get("dmlStarted"):
            summary = "写入事务已回滚（锁冲突或事务错误），未写库"
            next_action = ("先核对目标库与本次备份；若是库被他人占用，等其释放后重新核对清单"
                           "并取得本次确认再重跑")
        elif stage in ("version", "rows"):
            summary = "写入前发现目标库已变化（版本或旧行与采样快照不一致），未写库"
            next_action = ("重新核对目标库与清单，重新取得本次明确确认后再重跑；"
                           "不要按上一次的确认继续")
        elif stage == "backup":
            summary = "写前备份未能建立或与写前版本不符，未写库"
            next_action = "核对备份目录（同名文件、权限、空间）后重跑；不要删改已有备份"
        else:
            summary = "写入前已停止（未进入写库步骤），未写库"
            next_action = "按现场核实目标库与备份后重跑；未验证的写入不得当作已完成"
        return _recent_block(3, result_block.CODE_EXEC, summary=summary,
                             next_action=next_action, written="no", **facts)
    if wres.get("readbackError"):
        return _recent_block(
            5, result_block.CODE_EXEC,
            summary="已确认提交，但提交后的只读回读失败，写入结果未核实（不得当作通过）",
            next_action="按 written: yes 与备份状态核目标库现场后再决定；不要盲目重放",
            written="yes", **facts)
    readback = as_list(wres.get("readback"))
    rows_after = len(readback)
    differences = _recent_compare_rows(expected, readback, fields, RECENT_TABLE)
    if differences:
        return _recent_block(
            5, result_block.CODE_SELFCHECK,
            summary="已提交但只读回读与本次清单不一致（%s），需人工核对" % "；".join(differences),
            next_action="按 written: yes 核目标库与备份现场，改由设计人员核对后再决定后续",
            written="yes", rows_after=rows_after, **facts)
    return _recent_block(
        0, result_block.CODE_NONE,
        summary="近期建设项目表已按 %s 写入 %d 行并通过只读回读（写入前 %d 行，写入后 %d 行）；"
                "仍需 verify 与人工核对业务值" % ("追加" if args.mode == "append" else "替换",
                                                len(rows), rows_before, rows_after),
        next_action="运行 cungui verify 检查整库（含本表非空），并由设计人员核对业务值；"
                    "本动作通过不等于官方质检通过",
        written="yes", rows_after=rows_after, **facts)


def main():
    """CLI 入口: 写前前提不满足按公开口径退 2; 执行期 ACE/ArcPy 通道故障按 written
    分流 (确认未写退 3, 已写／状态未知退 5, 写阶段的中断已在调用点按磁盘现场定值,
    不到这里); 未预期异常同样按 written 分流 (3 或 5)
    (顶层兜底: 只给异常类型名, 不回显异常与堆栈)。

    第一个业务参数是 `recent-projects` 时改走子动作 `recent-projects`，原制表的
    参数语义与退出码全部保持原样（不重定义、不共享解析器）。"""
    host_env.use_utf8_stdio()
    WRITE_STATE["summary"] = None
    WRITE_STATE["backup"] = None
    RUN_DIR["path"] = None
    if sys.argv[1:2] == [RECENT_ACTION]:
        # 子动作有自己的解析器与结果块, 不写 WRITE_STATE (旧制表的写入状态不能串过来)。
        try:
            sys.exit(recent_projects(sys.argv[2:]))
        except SystemExit:
            raise
        except Exception as exc:  # 顶层兜底: 只给类型名, 不回显异常与堆栈
            print("[错误] 近期项目代填出现未预期异常 (%s); 执行失败或未完成"
                  % type(exc).__name__, file=sys.stderr)
            sys.exit(_recent_block(
                5, result_block.CODE_UNKNOWN,
                summary="近期项目代填出现未预期异常（%s），写入状态未核实" % type(exc).__name__,
                next_action="停止原写入调用并严禁重试；先按备份与目标库现场核清是否已"
                            "写入并交人核实；原始堆栈只在本地运行现场",
                written="unknown"))
    try:
        _run()
    except host_env.Blocked as exc:
        # 调子进程之前的路径语法/临时目录前提异常 (same_path / as_host_path / host_temp):
        # 归为写前前提不满足 (退 2 / preflight); 真正的只读/写库 ACE 调用已在各自调用点转退 3。
        block_exit("[错误] 宿主通路失败: %s" % exc)
    except Exception as exc:  # 顶层兜底, 未预期异常按 written 分流, 不打印堆栈
        print("[错误] 未预期异常 (%s); 执行失败或未完成, 如有现场见私有目录"
              % type(exc).__name__, file=sys.stderr)
        written, backup = write_facts()
        if written == "no":
            summary = "未预期异常（%s），未写库" % type(exc).__name__
            next_action = "检查运行环境与私有临时目录现场后重跑 cungui tables"
        else:
            summary = "未预期异常（%s），写入状态 %s（备份: %s）" % (
                type(exc).__name__, written, backup)
            next_action = ("停止原写入调用并严禁盲重试；先按备份状态核清目标表格库现场，"
                           "交人核实后再决定后续")
        exit_code = 3 if written == "no" else 5
        emit_result(result_block.CODE_UNKNOWN, exit_code, summary, next_action)
        sys.exit(exit_code)


def build_parser():
    ap = argparse.ArgumentParser(
        description="根据空间库生成规划表格.mdb (覆盖 + 自动备份)",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""退出码与结果块 (stdout 最后一段, 首尾定界 ----- cungui result ----- / ----- end -----):
  0  命令自身通过 (自检无不通过项; 写入时回读通过)        code: none
  2  preflight 写前前提不满足 (修前提后可重跑)             code: preflight
     blocked  推导阻断待裁决 (未写入, 重跑无用, 须交人工)  code: blocked
     selfcheck 试运行自检不通过 (零写, 库未动)             code: selfcheck
  3  exec 已确认未写的执行通道故障                         code: exec
     unknown  未预期异常且确认未写库                      code: unknown
  4  decision_required 更新工作区外既有表格库尚未获本次授权  code: decision_required
     (未写库; 先复制到项目 _cungui_work 作副本, 或先取得授权再加 --allow-external-update)
  5  write_unverified 写入未认证 (已写／写状态未知): 停机核现场  code: exec|selfcheck|unknown
     已写但后续读回/报告/自检未完, 或事务结果无法确认; 严禁盲重试与续用

结果块解析: 每行「键: 值」, 冒号后整行为值 (去一个前导空格), 不转义、不加引号;
键一律小写 ASCII (command/status/exit_code/code/written/backup/table_path/report/summary/next_action),
status 与退出码 0/2/3/4/5 一一对应; written: yes|no|unknown; backup: none|绝对路径|unknown;
table_path 只在本轮真的把该库当写目标时给出 (试算不给)。

副作用与授权:
  受控工作副本 (_cungui_work) 内的表格库在获当次作业授权后直接备份并原位更新;
  工作副本之外的既有表格库默认退 4 (未写库), 须复制到 _cungui_work 或获授权加 --allow-external-update;
  --no-write 只计算和自检, 不建库、不写库 (可选试运行, 报告仍写在 --report-dir)。
  备份为本次写前版本 (`<库名>_backup_<时间戳>.mdb`), 同一秒重跑也不覆盖前次备份。
  报告默认落在表库父目录; 该处在工具包目录或送检成果包内时必须用 --report-dir 显式指定。
  空间库全程只读; 表格库不存在时经 ArcPy 自建空库后写入, 不覆盖已有文件。

子动作 近期建设项目代填 (只写 JQJSXMJHB, 不计算、不建库、不改结构):
  cungui tables recent-projects --table-db <规划表格.mdb> --input-json <清单.json> --mode append|replace [--confirm-replace]
  只写受控工作副本 _cungui_work 内已存在的规划表格库; 入参、模式、退码与结果块见
  `cungui tables recent-projects --help`。本命令自身的 --no-write 只属上面的试算通路。

下一步:
  受控工作副本内直接运行本命令写入并回读自检, 通过后运行 cungui verify;
  自检不通过时按自检报告处理问题后重跑;
  命令自身通过不等于通过官方质检, 人工复核仍不可省略。
示例:
  cungui tables --spatial-db "<空间库.mdb>" --table-db "<表格库.mdb>" --current-pop 1200 --plan-pop 1500 --no-write
""")
    ap.add_argument("--spatial-db", required=True, help="空间库 村庄规划数据库.mdb 路径 (Windows 路径, 只读)")
    ap.add_argument("--table-db", required=True, help="表格库 规划表格.mdb 路径 (生成目标: 不存在时自建空库, 已存在时备份后覆盖)")
    ap.add_argument("--r10-asset", default=str(DEFAULT_R10),
                    help="R10 制表接口资产 (默认: workflow_rules/R10_制表接口规则.json)")
    ap.add_argument("--arcgis-python", default=host_env.DEFAULT_ARCGIS_PYTHON,
                    help="ArcGIS Desktop py2.7 解释器 (自建空库 worker 用)")
    ap.add_argument("--xzqdm", default=None, help="行政区代码 (12 位村级; 优先于空间库推导, 不一致记提醒)")
    ap.add_argument("--xzqmc", default=None, help="行政区名称 (优先于空间库推导, 不一致记提醒)")
    ap.add_argument("--current-pop", type=int, required=True,
                    help="现状人口(人), 必填: 人均村庄建设用地面积一行要用 (D3)")
    ap.add_argument("--plan-pop", type=int, required=True,
                    help="规划人口(人), 必填 (D3)")
    ap.add_argument("--no-write", action="store_true", help="只计算和自检, 不写库、不建库 (试运行)")
    ap.add_argument("--report-dir", default=None,
                    help="自检报告输出目录 (默认: 表库父目录; 该处受保护时必须显式指定仓库外目录)")
    ap.add_argument("--allow-external-update", action="store_true",
                    help="已获本次授权的显式表达: 允许更新不在 _cungui_work 工作副本内的既有表格库")
    return ap


def _run():
    args = build_parser().parse_args()

    # ---- 报告落点 (与 --no-write 无关: 试算同样要写报告) ----
    report_dir, report_problems = prepare_report_dir(args)
    if report_problems:
        block_exit("[错误] 报告目录不可用:\n"
                   + "\n".join("[错误]   - " + p for p in report_problems))
    # 公开信封落点等私区目录真的建得起来才置位: 报告目录不可写时不新增任何目录。
    RUN_DIR["path"] = None

    # ---- R10 前置校验 (D5): 开工前把前提查清, 缺失即明确报错 ----
    if not os.path.isfile(args.spatial_db):
        block_exit(f"[错误] 文件不存在: {args.spatial_db} (PC-01)")
    # 空间库只读: 两个路径指向同一文件时直接拒绝 (写入分支会 DELETE/INSERT, 不能拿空间库冒险)
    if host_env.same_path(args.spatial_db, args.table_db):
        block_exit("[错误] --spatial-db 与 --table-db 指向同一个文件; 空间库只读, 拒绝执行 (PC-02)")
    if not args.no_write and os.path.isfile(args.table_db):
        backup_dir = os.path.dirname(os.path.abspath(args.table_db))
        reason = path_options.find_protected_write_reason(backup_dir, REPO_ROOT)
        if reason is not None:
            block_exit(f"[错误] 表库备份目录不得落在{reason[2]}内: {backup_dir}")
    if args.current_pop <= 0 or args.plan_pop <= 0:
        block_exit("[错误] --current-pop/--plan-pop 必须为正整数 (人口为 0/负数会导致人均指标无意义) (PC-08)")

    # ---- 更新工作区外既有表格库: 须本次明确授权 (退 4, 不预选、不自动继续) ----
    if (not args.no_write and os.path.isfile(args.table_db)
            and not inside_controlled_work_copy(args.table_db)
            and not args.allow_external_update):
        print("[错误] 目标表格库在工作副本之外, 更新既有库须本次明确授权",
              file=sys.stderr)
        emit_result(
            result_block.CODE_DECISION, 4,
            summary="目标表格库不在受控工作副本内, 更新既有库尚未获得本次授权, 未写库",
            next_action=("先把旧表格库完整复制到项目 _cungui_work 目录并以副本作 --table-db, "
                         "或取得本次写入授权后加 --allow-external-update 重跑"),
            table_path=None,
        )
        sys.exit(4)

    try:
        r10 = r10_r11_rules.load_r10(args.r10_asset)
    except r10_r11_rules.RuleError as exc:
        block_exit(f"[错误] R10 资产加载失败, 拒绝运行: {exc}")

    workdir = host_env.host_temp()
    preflight_errs = []
    spatial_win = host_env.host_path(args.spatial_db)
    try:
        preflight_spatial(spatial_win, r10, workdir, preflight_errs)
    except host_env.Blocked as exc:
        _readonly_ace_exit(exc)
    if preflight_errs:
        block_exit("[错误] R10 前置校验未通过 (PC-04/05):\n"
                         + "\n".join("[错误]   - " + e for e in preflight_errs))

    # ---- 1–4. 读取空间库并计算行 (与 T19-5 配对新鲜度复算共用同一代码路径) ----
    report, warns, errs = [], [], []
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report.append(f"# 规划表格生成自检报告  {ts}\n")
    try:
        ctx = compute_rows(args.spatial_db,
                           r10, args.current_pop, args.plan_pop, workdir,
                           arg_xzqdm=args.xzqdm, arg_xzqmc=args.xzqmc)
    except DerivationBlocked as exc:
        report.append("\n## 自检结论\n")
        for b in exc.blocks:
            report.append(f"- **[阻断]** {b}")
        private_report_dir = os.path.join(report_dir, "_private")
        report_path = os.path.join(private_report_dir, f"规划表格_自检报告_{ts}.md")
        try:
            os.makedirs(private_report_dir, exist_ok=True)
            RUN_DIR["path"] = report_dir
            with open(report_path, "w", encoding="utf-8") as f:
                f.write("\n".join(report) + "\n")
        except OSError as report_error:
            RUN_DIR["path"] = None
            print(f"[错误] 阻断报告写盘失败 ({type(report_error).__name__}): {report_dir}",
                  file=sys.stderr)
            emit_result(
                result_block.CODE_EXEC, 3,
                summary=f"行政区代码或名称推导阻断（{len(exc.blocks)} 项），未写库；阻断报告未生成",
                next_action="改用可写的包外 --report-dir 保存阻断报告，或由设计人员确认后显式传 --xzqdm / --xzqmc",
            )
            sys.exit(3)
        # 阻断原文可能含名称推导值等数据, 只进报告; 终端给条数, 路径经结果块
        # human_open_paths 交人。
        print(f"[T18] 阻断: {len(exc.blocks)} 项, 原文见 human_open_paths 指向的私报",
              file=sys.stderr)
        emit_result(
            result_block.CODE_BLOCKED, 2,
            summary=f"行政区代码或名称推导阻断（{len(exc.blocks)} 项），未写库",
            next_action="请设计人员确认行政区代码与名称后通过 --xzqdm / --xzqmc 显式传参重跑",
            report_path=report_path,
        )
        sys.exit(2)
    except host_env.Blocked as exc:
        # 路径语法已由上方 host_path 校验, 这里只可能是 ACE 子进程故障
        _readonly_ace_exit(exc)
    for w in ctx["warns"]:
        warns.append(w)
    for note in ctx.get("notes", []):
        report.append(f"- [口径] {note}")
    xzqdm, xzqdm_src = ctx["xzqdm"], ctx["xzqdm_src"]
    xzqmc, xzqmc_src = ctx["xzqmc"], ctx["xzqmc_src"]
    kj_rows, ghzbb_rows = ctx["kj_rows"], ctx["ghzbb_rows"]
    report.append(f"- 行政区代码: {xzqdm}  [{xzqdm_src}];  行政区名称: {xzqmc}  [{xzqmc_src}]")

    # ---- 5. 自检 ----
    gk, total_ha, cjdcq_ha = ctx["gk"], ctx["total_ha"], ctx["cjdcq_ha"]
    code2name = ctx["code2name"]
    report.append(f"- 空间库: `{args.spatial_db}`")
    report.append(f"- 表格库: `{args.table_db}`{' (试运行, 未写库)' if args.no_write else ''}")
    report.append(f"- 村域总面积 (GKBJ 图层合计): {total_ha:.4f} 公顷; CJDCQ 合计: {cjdcq_ha:.4f} 公顷")
    if abs(total_ha - cjdcq_ha) > 0.01:
        warns.append(f"村域总面积两处来源不一致: GKBJ 合计 {total_ha:.4f} vs CJDCQ 合计 {cjdcq_ha:.4f} 公顷 (比重按 GKBJ 合计计算)")

    # 4401/2301: 只产生提示、不改退出码
    warns.extend(check_4401(ctx["gh_groups"], code2name))
    warns.extend(check_2301(ctx["mj_mismatch"]))

    # 4201/4304 需要村庄建设用地目标值 (取自计算上下文)
    kj_village_gh = sum(r["GHMBNMJ"] for r in kj_rows if r["YDLXBM"] in r10["kjVillageCodes"])

    # 4201: 红线 + 永基 + 村庄建设用地 < 村域总面积
    v4201 = gk.get("0102", 0.0) + gk.get("0202", 0.0) + kj_village_gh
    if v4201 >= total_ha:
        errs.append(f"4201: 生态红线 {gk.get('0102',0):.2f} + 永基 {gk.get('0202',0):.2f} + 村庄建设用地 {kj_village_gh:.2f} "
                    f"= {v4201:.2f} 公顷, 未小于村域总面积 {total_ha:.2f}")
    else:
        report.append(f"- 4201 通过: 红线+永基+村庄建设用地 = {v4201:.2f} < 村域总面积 {total_ha:.2f} 公顷")

    # 4202: 基期合计 = 目标合计 (容差 0.1 公顷)
    jq_total, gh_total = sum(r["JQXZNMJ"] for r in kj_rows), sum(r["GHMBNMJ"] for r in kj_rows)
    if abs(jq_total - gh_total) > 0.1:
        errs.append(f"4202: 调整表基期合计 {jq_total:.4f} 与目标合计 {gh_total:.4f} 之差 {abs(jq_total-gh_total):.4f} 超过 0.1 公顷")
    else:
        report.append(f"- 4202 通过: 基期合计 {jq_total:.4f} ≈ 目标合计 {gh_total:.4f} 公顷 (差 {abs(jq_total-gh_total):.4f})")

    # 4304: GKBJ 0301 集中建设区 ≤ 村庄建设用地目标值
    a0301 = gk.get("0301", 0.0)
    if a0301 > kj_village_gh:
        errs.append(f"4304: GKBJ(0301) 集中建设区面积 {a0301:.2f} 公顷 大于 村庄建设用地目标 {kj_village_gh:.2f} 公顷")
    else:
        report.append(f"- 4304 通过: GKBJ(0301) {a0301:.2f} ≤ 村庄建设用地目标 {kj_village_gh:.2f} 公顷")

    # ---- 6. 写库 (D1: 目标不存在 -> worker 自建空库; 已存在 -> 结构门 + 备份后更新) ----
    backup = None
    # 写入状态四态; 未进写库分支 (--no-write) 保持"未写", 写库成功
    # 时在下方置位。只报状态, 不新增字段。
    # 同一状态镜像进 WRITE_STATE, 供各终止点的结果块派生 written/backup。
    # 执行期中断 (ACE/ArcPy 通道) 不走 block_exit: 写阶段按磁盘现场定值后
    # exec_exit 退 3 (written: no 只在目标库确与写前一致时才成立)。
    write_summary = "未写（试运行）"
    WRITE_STATE["summary"] = write_summary
    if not args.no_write:
        created = False
        if os.path.isfile(args.table_db):
            table_win = host_env.host_path(args.table_db)
            try:
                structure_problems = check_table_structure(
                    table_win, r10["resolvedTableStructure"],
                    workdir, r10["pc10Tables"])
            except host_env.Blocked as exc:
                _readonly_ace_exit(exc)
            if structure_problems:
                block_exit("[错误] R10 前置校验未通过 (PC-10, 目标表格库与 R10 表结构不一致):\n"
                                 + "\n".join("[错误]   - " + p for p in structure_problems))
        else:
            create_table_library(args.table_db, r10, workdir, args.arcgis_python)
            created = True
            WRITE_STATE["summary"] = "未知（新建空库已落盘，尚未写表）"
            WRITE_STATE["backup"] = "none"
            report.append("- 表格库为新文件 (ArcPy 自建空库, 结构按 R10 表结构)")

        for r in kj_rows:
            r.update({"XZQDM": xzqdm, "XZQMC": xzqmc})
        for r in ghzbb_rows:
            r.update({"XZQDM": xzqdm, "XZQMC": xzqmc})

        data_path = os.path.join(workdir, f"data_{os.getpid()}.json")
        with open(data_path, "w", encoding="utf-8") as f:
            json.dump({"ghzbb": ghzbb_rows, "kjgnjgtzb": kj_rows}, f, ensure_ascii=False)
        # 备份名先在 py3 侧定好 (当前不存在的路径), 同一秒重跑也不覆盖前次备份
        backup_path = None if created else unique_backup_path(args.table_db)
        # 写前状态: 通道中断时异常里看不出子进程走到哪一步 (ps1 先备份再
        # DELETE/INSERT), 只能靠磁盘比对。新建分支没有旧版可备, 不取值。
        pre_state = None if created else _safe_state(args.table_db)
        try:
            wres = host_env.run_powershell({"mode": "write", "tableDb": host_env.host_path(args.table_db), "dataJson": host_env.host_path(data_path),
                           "skipBackup": created,
                           "backupPath": host_env.host_path(backup_path) if backup_path else None},
                           workdir)
        except host_env.Blocked as exc:
            # 写库调用中断 -> 执行未完成, 确认未写退 3, 其余退 5:
            # written: no 的唯一合法条件是「新建未落盘 / 无备份且目标库
            # (sha256, st_mtime_ns) 与写前完全一致」; 其余一律 unknown。
            print("[T18] 写入: 未知（写库调用中断，按磁盘现场核）", file=sys.stderr)
            suspect_backup = False
            if created:
                # 新建空库已经落盘 (created 即已发布成功), ACE 只是写表失败: 未知。
                WRITE_STATE["summary"] = "未知（新建空库已落盘，ACE 写表中断）"
                WRITE_STATE["backup"] = "none"
            else:
                if not backup_path:
                    actual_backup = "unknown"
                    suspect_backup = True
                else:
                    try:
                        backup_exists = os.path.isfile(backup_path)
                    except OSError:
                        actual_backup = "unknown"
                        suspect_backup = True
                        backup_exists = None
                    if backup_exists is False:
                        actual_backup = "none"
                    elif backup_exists is True:
                        backup_state = _safe_state(backup_path)
                        if (pre_state is not None
                                and backup_state is not None
                                and backup_state[0] == pre_state[0]):
                            actual_backup = os.path.abspath(backup_path)
                        else:
                            actual_backup = "unknown"
                            suspect_backup = True
                unchanged = (pre_state is not None
                             and _safe_state(args.table_db) == pre_state)
                if actual_backup == "none" and unchanged:
                    WRITE_STATE["summary"] = "未写（写库调用中断，目标库与写前一致）"
                    WRITE_STATE["backup"] = "none"
                elif suspect_backup:
                    WRITE_STATE["summary"] = (
                        "未知（写库调用中断，检测到疑似不完整或不可核验的备份文件，"
                        "数据可能已部分写入）"
                    )
                    WRITE_STATE["backup"] = actual_backup
                else:
                    WRITE_STATE["summary"] = "未知（写库调用中断，数据可能已部分写入）"
                    WRITE_STATE["backup"] = actual_backup
            exec_summary = ("写库调用中断（%s），按磁盘现场如实报 written/backup"
                            % type(exc).__name__)
            exec_next = ("先按 written/backup 核目标表格库与 _backup_*.mdb 现场，"
                         "确认数据是否已写入后再决定是否重跑 cungui tables")
            if suspect_backup:
                exec_summary = (
                    "写库调用中断（%s）；检测到疑似不完整或不可核验的备份文件，"
                    "切勿直接用于覆盖恢复，请人工核对目标库与同目录 _backup_*.mdb"
                    % type(exc).__name__
                )
                exec_next = (
                    "切勿直接用异常备份覆盖恢复；先人工核对目标表格库与同目录 "
                    "_backup_*.mdb 的完整性与修改时间，确认现场后再决定后续操作"
                )
            exec_exit("[错误] 写库调用中断（ACE 通道异常，%s）"
                      % type(exc).__name__,
                      summary=exec_summary,
                      next_action=exec_next,
                      table_path=os.path.abspath(args.table_db))
        backup = wres.get("backup")
        if backup:
            report.append(f"- 原表备份: `{backup}`")
        if created:
            write_summary = "已新建（无备份）"
        elif backup:
            write_summary = f"已更新（备份: {backup}）"
        else:
            # 更新已有库时 ps1 必先备份并回传路径 (adodb_mdb.ps1 write 模式),
            # 走到这里说明 worker 未回传备份路径: 不假称"无备份", 如实标未知。
            write_summary = "已更新（备份: 未知）"
        WRITE_STATE["summary"] = write_summary
        WRITE_STATE["backup"] = ("none" if created else (backup or "unknown"))
        # 临时数据 JSON 的删除放在状态置位之后, 并容忍 OSError: 删不掉只影响
        # 暂存文件, 不改变"数据已写入"这一结论。此前它夹在写库成功与状态
        # 置位之间, 删除失败会把已写入报成 written: no 并退 3。
        try:
            os.remove(data_path)
        except OSError:
            pass

        # 回读校验 (4301/4302 等效: 回读返回的每一列都与计算值比较;
        # 按列类型比较, FLOAT 列按单精度圆整, 允差 1 ulp)
        rb = wres["readback"]
        rb_kj_rows = as_list(rb["kj"])
        rb_ghz_rows = as_list(rb["ghzbb"])

        def rb_cols(rows):
            """回读实际返回的用户列 (排除 OBJECTID/OBJECTID_1 容器键)。"""
            if not rows:
                return []
            return sorted(name for name in rows[0]
                          if not name.upper().startswith("OBJECTID"))

        structure = r10["resolvedTableStructure"]
        mismatch = 0
        for rows, rb_rows, key, tname in (
                (kj_rows, rb_kj_rows, "YDLXMC", "KJGNJGTZB"),
                (ghzbb_rows, rb_ghz_rows, "ZBMC", "GHZBB")):
            types = column_types(structure, tname)
            m, unknown, row_problem = compare_readback(rows, rb_rows, key, types, tname)
            if row_problem:
                errs.append(f"回读校验: {tname} 行数/主键异常 (库中 {row_problem[0]} 行, 预期 {row_problem[1]})")
            if unknown:
                errs.append("回读校验: %s 以下列在 R10 表结构中查不到类型, 无法核对, 判为不符: %s"
                            % (tname, ", ".join(unknown)))
            mismatch += m
        kj_cols, ghz_cols = rb_cols(rb_kj_rows), rb_cols(rb_ghz_rows)
        if mismatch:
            errs.append(f"回读校验: {mismatch} 行/项写入库后与计算值不一致 (写入失败?)")
        else:
            # 只声称实际核对过的列; 未核对的内容 (如 JQJSXMJHB) 不声称
            report.append(f"- 回读校验通过: KJGNJGTZB {wres.get('kjInserted')} 行, GHZBB {wres.get('ghzbbInserted')} 行; "
                          f"已核对列 KJGNJGTZB: {','.join(kj_cols)}; GHZBB: {','.join(ghz_cols)} "
                          "(FLOAT 列按单精度圆整允差 1 ulp, DOUBLE 1e-6, 文本/整数精确)")
    else:
        report.append("- 试运行模式: 未写库")

    # ---- 7. 报告 ----
    report.append("\n## 土地利用结构调整表 KJGNJGTZB (生成值)\n")
    report.append("| 序 | 地类编码 | 地类 | 基期面积 | 基期比重% | 规划面积 | 规划比重% | 增减 |")
    report.append("|---|---|---|---|---|---|---|---|")
    for i, r in enumerate(kj_rows, 1):
        report.append(f"| {i} | {r['YDLXBM']} | {r['YDLXMC']} | {r['JQXZNMJ']:.4f} | {r['JQXZNBZ']:.4f} "
                      f"| {r['GHMBNMJ']:.4f} | {r['GHMBNBZ']:.4f} | {r['GHQNMJZJ']:.4f} |")
    report.append("\n## 规划指标表 GHZBB (生成值)\n")
    report.append("| 指标名称 | 属性 | 单位 | 现状(XZJQN) | 目标(GHMBN) |")
    report.append("|---|---|---|---|---|")
    for r in ghzbb_rows:
        report.append(f"| {r['ZBMC']} | {r['ZBSX']} | {r['ZBDW']} | {r['XZJQN']:.6f} | {r['GHMBN']:.6f} |")
    report.append("\n- 说明: 生态保护红线面积/永久基本农田保护面积取自 GKBJ 图层 (0102/0202) 面积汇总, "
                  "非上级下达值; 如与备案口径不一致, 需人工核对后用 --xzqdm 等参数或修改空间库处理。")
    report.append("\n## 自检结论\n")
    for e in errs:
        report.append(f"- **[不通过]** {e}")
    for w in warns:
        report.append(f"- [提示] {w}")
    if not errs:
        report.append("- 全部内置自检项通过。表格侧数据与图一致; 空间拓扑/布局类检查取决于空间数据本身。")

    # 结果块里的 table_path 只描述本次真正的写目标; 试算 --no-write 不建库不写库
    write_target = None if args.no_write else os.path.abspath(args.table_db)
    private_report_dir = os.path.join(report_dir, "_private")
    report_path = os.path.join(private_report_dir, f"规划表格_自检报告_{ts}.md")
    try:
        os.makedirs(private_report_dir, exist_ok=True)
        RUN_DIR["path"] = report_dir
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("\n".join(report) + "\n")
    except OSError as exc:
        RUN_DIR["path"] = None
        # 报告写盘失败 -> 退 3 (执行失败或未完成); 只给异常类型名,
        # 不给堆栈。此时数据可能已写入 (写库分支在本步之前完成), 不声称零改动。
        print(f"[错误] 报告写盘失败 ({type(exc).__name__}); 不能声称零改动, "
              "数据可能已写入")
        written, backup = write_facts()
        report_exit = 5 if written == "yes" else 3
        emit_result(
            result_block.CODE_EXEC, report_exit,
            summary=f"自检报告写盘失败（{type(exc).__name__}），写入状态 {written}（备份: {backup}）",
            next_action="检查报告输出目录写权限及目标表格库与备份现场，切勿当作未改动",
            table_path=write_target,
        )
        sys.exit(report_exit)

    # 终端只输出结论与条数; 报告正文 (表格数据、提醒与阻断原文, 含
    # 名称/面积等数据值) 只写报告文件, 路径只经结果块 human_open_paths 交人。
    print_terminal_summary(errs, warns, xzqmc_src, write_summary)
    if errs:
        end_summary = (
            f"试运行自检有 {len(errs)} 项不通过（提示 {len(warns)} 条），未写库"
            if args.no_write else
            f"表格已写入但自检有 {len(errs)} 项不通过（提示 {len(warns)} 条）"
        )
        end_next = ("停止推进下游，将 human_open_paths 交设计人员核查空间库指标或"
                    "回读不符项，修正后重跑 cungui tables")
    elif args.no_write:
        end_summary = f"试运行自检通过（不通过 0 条，提示 {len(warns)} 条），未写库"
        end_next = "获写入授权后去掉 --no-write 正式写入表格库，随后运行 cungui verify"
    else:
        end_summary = f"规划表格已写入并通过回读自检（不通过 0 条，提示 {len(warns)} 条）"
        end_next = "继续运行 cungui verify 检查两库结构合规与近期建设项目表状态"
    # 最后一个终止点; selfcheck + written: yes 是合法且必须能表达的组合。
    # 自检不通过时: 试运行零写退 2, 已写库退 5（写入未认证, 停机核现场）。
    written, _backup = write_facts()
    if errs:
        exit_code = 2 if written == "no" else 5
    else:
        exit_code = 0
    emit_result(result_block.CODE_SELFCHECK if errs else result_block.CODE_NONE,
                exit_code, end_summary, end_next, report_path=report_path,
                table_path=write_target)
    if errs:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
