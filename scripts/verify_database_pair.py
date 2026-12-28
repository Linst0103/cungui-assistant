#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T19 整库验收: 对 (候选空间库, 表格库) 这对交付物做机器侧总检, 全程只读。

六个 gate 见 workflow_rules/R11_整库验收与版本记录.json (t19-1…t19-4、
t19-6 + 零写入守护): 双库可读 (ACE 只读)、空间结构对照标准图层结构快照
(T16 S02 口径, py2 只读 worker)、表格结构对照 R10 表结构、空间一致性
(factoryCode 4528 + 两两差集面积为 0, T16 S05 口径)、版本绑定四项、
前后 MD5 指纹不变。图与表的配对一致性不在验收范围 (本版本不纳入机器验收):
表与图对不上由官方质检暴露, 须由设计人员人工核验。

退出码 (与空间建库及制表命令分层一致): 0 = 全部机器 gate 通过 (人工待确认项单列);
2 = 前置/参数错误或任一 gate 不通过; 3 = worker 未产出结果或报告写盘失败。
报告 JSON 写 --report-dir (须在仓库外); 终端只输出状态与路径结论, 不输出
任何表格值或统计 (真实数据不外泄, 安全边界要求)。
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
CLI_DIR = os.path.join(REPO_ROOT, "cli")
sys.path.insert(0, SCRIPT_DIR)
if CLI_DIR not in sys.path:
    sys.path.insert(0, CLI_DIR)

import r10_r11_rules  # noqa: E402
import host_env  # noqa: E402
import path_options  # noqa: E402
import result_block  # noqa: E402  (终端结果块, 定界/键名/code 闭集)

WORKER_T19 = Path(SCRIPT_DIR) / "arcpy_t19_spatial_check.py"
SNAPSHOT = Path(REPO_ROOT) / "workflow_rules/标准图层结构快照.json"
R08_R09 = Path(REPO_ROOT) / "workflow_rules/R08_R09_成果生成规则.json"

# progress 的唯一来源是本次运行的 gates 字典 (分母 6, 不另算)。
# _run 开工后把 gates 字典挂进来; 早退路径 (尚未开工) 按 0/6 报。
_GATES = {"current": None}
# 人工待确认项与 JQJSXMJHB 状态同样只有一处来源: _run 判定到哪一步就写到哪一步,
# 早退路径保持 None / not_run——未判定不写成 0 或 empty。
_MANUAL = {"current": None}
_JQ_STATUS = {"current": "not_run"}

MANUAL_ORDER = ("MC-01", "MC-02", "MC-03")


def _progress_text():
    """结果块 progress 键值: 以 gates 字典长度为唯一来源 (分母 6)。"""
    gates = _GATES["current"]
    return "%d/6" % (0 if gates is None else len(gates))


def _manual_ids_text():
    """结果块 manual_ids: 适用编号, 固定顺序 (MC-01→03), 无重复。

    尚未判定完的早退路径按「已知无条件的 MC-02」报 (T19 不判碎面,
    MC-02 与本次检查结果无关); MC-01/MC-03 依赖实际数据, 不由猜测补上。
    """
    manual = _MANUAL["current"]
    if manual is None:
        return "MC-02"
    seen = []
    for mcid in [entry["id"] for entry in manual]:
        if mcid not in seen:
            seen.append(mcid)
    return ",".join(sorted(seen, key=MANUAL_ORDER.index)) or "MC-02"


def _failed_gates_text():
    """结果块 failed_gates: 实际失败的机器门; 未判完且尚无失败记 not_run。"""
    gates = _GATES["current"]
    if gates is None or not gates:
        return "not_run"
    failed = [gid for gid, gate in gates.items() if not gate["pass"]]
    if failed:
        return ",".join(failed)
    return "none" if len(gates) == 6 else "not_run"

# 空间一致性数值容差 (平方米): 几何差集为 0 时通常精确为 0, 容差只为吸收
# 浮点噪声; 超过它按不通过处理, 不放宽口径。
AREA_TOL = 1e-6

COVERAGE_LAYERS = ("GHDLTB", "GKBJ", "CJDCQ")
FACILITY_LAYERS = ("GGJCSSD", "GHGGJCSSD")


# ------------------------------------------------------------------ helpers --

def emit_verify(exit_code, code, summary, next_action, manual_pending=None,
                run_dir=None):
    """统一出 verify 结果块 (全程只读, written 恒为 no)。

    私有报告落 `<report_dir>/_private/t19-<ts>.json`, 不进结果块; 传了 `run_dir`
    时公开信封先原子落盘 `<run_dir>/_agent/result.json` 再打结果块。
    """
    extra = {
        result_block.KEY_WRITTEN: "no",
        result_block.KEY_PROGRESS: _progress_text(),
    }
    if manual_pending is not None:
        extra["manual_pending"] = manual_pending
    extra["manual_ids"] = _manual_ids_text()
    extra["failed_gates"] = _failed_gates_text()
    extra["jqjsxmjh_status"] = _JQ_STATUS["current"]
    extra[result_block.KEY_SUMMARY] = summary
    extra[result_block.KEY_NEXT_ACTION] = next_action
    actual = result_block.emit_with_fallback("verify", exit_code, code,
                                             run_dir=run_dir, **extra)
    if actual != exit_code:
        sys.exit(actual)


def fail_preflight(msg):
    print(f"[错误] {msg}")
    emit_verify(
        2, result_block.CODE_PREFLIGHT,
        summary="前置条件未满足，未完成两库结构检查（两库未改动）",
        next_action="按错误提示核对两库路径、报告目录或 ArcGIS Python 解释器后重跑 cungui verify",
    )
    sys.exit(2)


def load_snapshot_layers():
    """从标准图层结构快照取七个要素类的期望结构 (R11 t19-2 authority)。"""
    with open(SNAPSHOT, encoding="utf-8") as f:
        snap = json.load(f)
    layers = []
    for fc in snap["featureClasses"]:
        layers.append({
            "name": fc["name"],
            "dataset": fc.get("container"),
            "geometryType": fc["shapeType"],
            "factoryCode": fc["spatialReference"]["factoryCode"],
            "fields": [{"name": f["name"], "type": f["type"],
                        "length": f.get("length")} for f in fc["fields"]],
        })
    return layers


def run_worker(spatial_db, layers, workdir, arcgis_python, timeout):
    """调 py2 只读 worker; 结果缺失或状态 ERROR -> None (exit 3)。"""
    run_dir = Path(workdir) / ("t19-check-%s" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    run_dir.mkdir(parents=True, exist_ok=True)
    job, result = run_dir / "job.json", run_dir / "result.json"
    job.write_text(json.dumps({"spatialDb": host_env.host_path(spatial_db),
                               "layers": layers}, ensure_ascii=False),
                   encoding="utf-8")
    interpreter = host_env.host_path(arcgis_python)
    if not Path(interpreter).is_file():
        fail_preflight(f"ArcGIS Desktop Python 不存在: {interpreter}")
    proc, _ = host_env.run_arcpy(
        lambda _attempt: [interpreter, host_env.host_path(str(WORKER_T19)),
                          host_env.host_path(str(job)), host_env.host_path(str(result))],
        phase="read_or_staging", timeout=timeout, attempt_parent=run_dir)
    (run_dir / "worker.log").write_bytes((proc.stdout or b'') + (proc.stderr or b''))
    if not result.is_file():
        print(f"[错误] T19 空间检查 worker 未产出结果 (exit {proc.returncode}); "
              f"详见 {run_dir / 'worker.log'}")
        return None
    try:
        worker = json.loads(result.read_text(encoding="utf-8"))
    except ValueError as exc:
        print(f"[错误] T19 worker 结果 JSON 无法解析（%s）" % type(exc).__name__)
        return None
    if worker.get("workerStatus") == "ERROR":
        # worker 原文 (可能是 traceback, 含路径/字段名等) 不再打到
        # stdout; 原始输出已由上方写入 worker.log, 只给状态与日志路径
        # (JSON 侧只有字符串, 不拼接原文)。worker 只把 traceback 写进结果
        # 文件, stdout/stderr 可能为空, 所以两个路径都给。
        print(f"[错误] T19 worker 执行失败 (worker 报错, exit {proc.returncode}); "
              f"原文见 {result}（worker.log: {run_dir / 'worker.log'}）")
        return None
    if proc.returncode != 0:
        # 新退出码契约下 ERROR 才会非零; 万一旧 worker/异常路径给出可读结果,
        # 仍按执行失败处理 (fail closed), 但把结果路径说清楚。
        print(f"[错误] T19 worker 退出码 {proc.returncode} 但结果可读 "
              f"({worker.get('workerStatus')}); 按执行失败处理; 结果: {result}")
        return None
    return worker


def read_tables(table_db, workdir, tables):
    res = host_env.run_powershell({"mode": "readtables", "db": host_env.host_path(table_db),
                      "tables": list(tables)}, workdir)
    return res["tables"]


def all_gates_pass(gates):
    """R11 退出码判据: 任一机器 gate 不通过即整体不通过。"""
    return all(g["pass"] for g in gates.values())


def conclusion_for(all_pass):
    """R11 reportContract.machineConclusion: 全过也不称『通过验收』。"""
    return "READY_FOR_MANUAL_REVIEW" if all_pass else "MACHINE_GATES_FAILED"


# -------------------------------------------------------------------- gates --

def gate_t19_3(r10, r11, table_db, workdir):
    """表格结构 vs R10 表结构 (复用制表器结构门逻辑; 比对范围是 R11
    t19-3 条目 tables 清单的三张表, 只检查字段属性合规, JQJSXMJHB 的内容
    不检查) + JQJSXMJHB 行数 (非空记人工核对事项, 不占用 R11 的 MC-03 编号;
    机器不裁决内容)。

    缺表是结构门的结论 (退 2 / code gate), 不是执行故障: 结构门已报
    『表格库缺表 JQJSXMJHB』时不再去读该表, 行数按 None (未判定) 返回——
    去读一张不存在的表只会换来 ACE 报错, 把结构缺陷说成现场不可用。

    ACE 通路异常 (除了上面这条缺表结论) 向上抛 (main 按执行失败处理, 退出码 3)。"""
    cols = host_env.ace_columns(host_env.host_path(table_db), workdir)
    problems = r10_r11_rules.check_table_structure(cols, r10["resolvedTableStructure"],
                                                   r11["t19_3Tables"])
    if "表格库缺表 JQJSXMJHB" in problems:
        return {"problems": problems, "jqjsxmjhRows": None}
    jq_rows = read_tables(table_db, workdir, ["JQJSXMJHB"])["JQJSXMJHB"]
    detail = {"problems": problems, "jqjsxmjhRows": len(jq_rows)}
    if len(jq_rows) != 0:
        # 0 行是预期; 非空是重大事实, 交人工核对内容 (R11 的 MC-03 专指
        # "0 行空表须人工填报", 这里不占用该编号), 机器不裁决该表内容
        detail["note"] = "JQJSXMJHB 非空，内容不由脚本检查，交人工核对"
    return detail


def gate_t19_4(worker):
    """t19-4 空间一致性: GHDLTB/GKBJ/CJDCQ 两两联合差集面积为 0 (T16 S05 口径)。

    worker 在非空覆盖层不足两层时会跳过差集 (返回 note + 空 layers)。**跳过不是
    通过**: 没有差集就无法声称"满覆盖", 按 gate 不通过记 (退 2 / code gate,
    不是执行失败); note 与 usable 一并写进 detail。

    COVERAGE_LAYERS 里存在但为空 (不在 usable) 的层同样记 detail 且不通过——
    只有两层非空时, 第三层为空也拿不到任何差集; worker 结果里缺这一层也按
    "层缺失"记 (核不到即不通过, 不静默放过)。
    """
    coverage = worker["coverage"]
    usable = coverage.get("usable")
    if not isinstance(usable, list):
        # 兼容没有 usable 字段的结果: 按要素数自行判断非空
        usable = [name for name in COVERAGE_LAYERS
                  if (worker["layers"].get(name) or {}).get("featureCount")]
    pairs, passed = {}, True
    for pair, areas in coverage.get("layers", {}).items():
        first, second = areas["firstOnlyArea"], areas["secondOnlyArea"]
        pair_ok = abs(first) <= AREA_TOL and abs(second) <= AREA_TOL
        passed = passed and pair_ok
        pairs[pair] = {"pass": pair_ok,
                       "firstOnlyArea": first, "secondOnlyArea": second}
    if len(usable) < 2:
        passed = False
        pairs["skipped"] = {"pass": False, "usable": list(usable),
                            "note": coverage.get("note")
                                    or "非空覆盖层不足两层, 未做差集"}
    for name in COVERAGE_LAYERS:
        detail = worker["layers"].get(name) or {}
        if detail.get("present") is not True:
            passed = False
            pairs[name] = {"pass": False, "note": "层缺失, 无法做差集"}
        elif name not in usable:
            passed = False
            pairs[name] = {"pass": False, "note": "层为空 (0 要素), 无法参与差集"}
    gate = {"pass": passed, "pairs": pairs, "usable": list(usable)}
    if coverage.get("note"):
        gate["note"] = coverage["note"]
    return gate


def version_binding(args):
    """四项版本绑定 + 实际资产绑定: 记实际传入的 R11/R10 资产
    版本号、仓库相对路径 (仓库外时完整路径) 与 SHA-256; R08_R09 为固定引用。"""
    import r08_r09_rules  # noqa: PLC0415  (sha256_of / asset_path_label)

    def rule_version(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f).get("ruleVersion")
        except (OSError, ValueError):
            return None

    def asset_entry(path):
        return {"ruleVersion": rule_version(path),
                "path": r08_r09_rules.asset_path_label(path),
                "sha256": r08_r09_rules.sha256_of(path)}

    try:
        code, text = host_env.git_rev_info(REPO_ROOT, "rev-parse", "HEAD")
        git_commit = text if code == 0 and text else "(not a git repository)"
    except Exception:
        git_commit = "(not a git repository)"
    return {
        "ruleAssets": {
            "R08_R09": asset_entry(R08_R09),
            "R10": asset_entry(args.r10_asset),
            "R11": asset_entry(args.rules),
        },
        "workflowRulesDir": sorted(
            p.name for p in Path(os.path.join(REPO_ROOT, "workflow_rules")).iterdir()
            if p.is_file() and p.suffix.lower() in (".json", ".csv")
        ),
        "gitCommit": git_commit,
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
    }


# --------------------------------------------------------------------- main --

def main():
    """CLI 入口: 宿主/路径前提失败按 T19 既有口径归为前置错误 (退出码 2);
    未预期异常退 3 (顶层兜底: 只给异常类型名, 不回显异常与堆栈)。"""
    host_env.use_utf8_stdio()
    _GATES["current"] = None
    _MANUAL["current"] = None
    _JQ_STATUS["current"] = "not_run"
    try:
        _run()
    except host_env.Blocked as exc:
        fail_preflight(f"宿主通路失败: {exc}")
    except Exception as exc:  # 顶层兜底, 未预期异常退 3, 不打印堆栈
        print("[错误] 未预期异常 (%s); 执行失败或未完成, 如有现场见私有目录"
              % type(exc).__name__, file=sys.stderr)
        emit_verify(
            3, result_block.CODE_UNKNOWN,
            summary="未预期异常（%s），检查未完成（两库只读未改动）" % type(exc).__name__,
            next_action="检查运行环境与私有临时目录现场后再重跑 cungui verify",
        )
        sys.exit(3)


def build_parser():
    ap = argparse.ArgumentParser(
        description="T19 整库验收 (只读)",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""退出码与结果块 (stdout 最后一段, 首尾定界 ----- cungui result ----- / ----- end -----):
  0  全部机器 gate 通过 (只表示可以进入人工复核, 不等于通过验收)   code: none
  2  preflight 前置失败 (修前提后可重跑; 已判定到几项看 progress)   code: preflight
     gate  任一机器 gate 不通过 (看 gate 明细与人工待办)           code: gate
  3  exec 执行失败或未完成 (worker/ACE/报告写盘): 先查现场, 别急着重跑  code: exec
     unknown  未预期异常                                        code: unknown

结果块解析: 每行「键: 值」, 冒号后整行为值 (去一个前导空格), 不转义、不加引号;
键一律小写 ASCII (command/status/exit_code/code/written/progress/manual_pending/
manual_ids/failed_gates/jqjsxmjh_status/summary/next_action),
status 与退出码 0/2/3/4 一一对应; written 恒为 no; progress: N/6 = 六项机器 gate
中已判定项数; manual_ids: 本次适用的人工待确认编号 (MC-01→MC-03 固定顺序、无重复);
failed_gates: 实际未过的机器门编号 (全过 none; 未判完又无失败记 not_run);
jqjsxmjh_status: empty|nonempty|not_run (近期建设项目表是真空、非空, 还是本次未判定)。
公开结果信封落 <report-dir>/_agent/result.json, 私有报告落 <report-dir>/_private/。

副作用与授权:
  全程只读: 两个库前后各取一次 MD5 指纹 (零写入守护), 不修改空间库、
  表格库与规则资产; 报告 JSON 写 --report-dir (须在仓库外)。

下一步:
  按终端给出的 gate 明细与人工待确认项 (MC-*) 逐项处理;
  gate 全过也只表示机器侧通过, 仍须人工复核并运行官方质检 (T20)。
示例:
  cungui verify --spatial-db "<空间库.mdb>" --table-db "<表格库.mdb>" --report-dir "<本次报告目录>"
""")
    ap.add_argument("--spatial-db", required=True, help="候选空间库 (只读)")
    ap.add_argument("--table-db", required=True, help="表格库候选副本 (只读)")
    ap.add_argument("--report-dir", required=True, help="报告输出目录 (须在仓库外)")
    ap.add_argument("--rules", default=str(r10_r11_rules.ASSET_R11),
                    help="R11 资产路径")
    ap.add_argument("--r10-asset", default=str(r10_r11_rules.ASSET_R10))
    ap.add_argument("--arcgis-python", default=host_env.DEFAULT_ARCGIS_PYTHON)
    ap.add_argument("--timeout", type=int, default=1800, help="py2 worker 超时秒数")
    return ap


def _run():
    args = build_parser().parse_args()

    # ---- 前置校验 (只查两库两个文件本身; 报告不进仓库) ----
    for label, p in (("--spatial-db", args.spatial_db), ("--table-db", args.table_db)):
        if not os.path.isfile(p):
            fail_preflight(f"文件不存在: {p} ({label})")
    if host_env.same_path(args.spatial_db, args.table_db):
        fail_preflight("--spatial-db 与 --table-db 指向同一个文件")
    report_dir = os.path.abspath(args.report_dir)
    reason = path_options.find_protected_write_reason(report_dir, REPO_ROOT)
    if reason is not None:
        _kind, _target, label = reason
        fail_preflight(f"--report-dir 不得落在{label}内 (收到 {report_dir})")
    if os.path.exists(report_dir) and not os.path.isdir(report_dir):
        fail_preflight(f"--report-dir 已存在且不是目录: {report_dir}")

    try:
        r11 = r10_r11_rules.load_r11(args.rules)
        r10 = r10_r11_rules.load_r10(args.r10_asset)
    except r10_r11_rules.RuleError as exc:
        fail_preflight(f"规则资产加载失败, 拒绝运行: {exc}")

    gates = {}
    _GATES["current"] = gates  # progress 唯一来源
    workdir = host_env.host_temp()
    fingerprints = {"before": {"spatialDb": r10_r11_rules.md5_of(args.spatial_db),
                               "tableDb": r10_r11_rules.md5_of(args.table_db)}}

    # t19-1 双库可读 (ACE 只读 columns)
    t19_1 = {"pass": True, "errors": []}
    for label, db in (("spatialDb", args.spatial_db), ("tableDb", args.table_db)):
        try:
            host_env.run_powershell({"mode": "columns", "db": host_env.host_path(db)}, workdir)
        except host_env.Blocked as exc:
            t19_1["pass"] = False
            t19_1["errors"].append(f"{label}: {exc}")
    gates["t19-1-both-present-readable"] = t19_1

    # t19-2 + t19-4: py2 只读 worker (结构 + 空间一致性)
    worker = run_worker(args.spatial_db, load_snapshot_layers(), workdir,
                        args.arcgis_python, args.timeout)
    if worker is None:
        # 执行失败时给出判定进度 (gates 字典长度即已判定数, 分母 6),
        # 不写"通过 N/6"冒充结论; 此时只判完 t19-1。
        print(f"[T19] 已判定 {len(gates)}/6; 未运行 {6 - len(gates)} 项")
        emit_verify(
            3, result_block.CODE_EXEC, run_dir=report_dir,
            summary=f"空间检查 worker 执行失败（已判定 {len(gates)}/6，两库只读未改动）",
            next_action="排查 ArcGIS 宿主环境后重跑 cungui verify，切勿当作检查通过",
        )
        sys.exit(3)
    t19_2, details = True, {}
    manual = []
    # 与结果块的 manual_ids 同源: 后面每追加一条, 结果块跟着变 (不另存快照)
    _MANUAL["current"] = manual
    for name, detail in worker["layers"].items():
        if name in FACILITY_LAYERS and (detail.get("present") is False
                                        or detail.get("featureCount") == 0):
            # MC-01: 设施点两层行数为 0 或层不存在 -> 人工确认, 不阻断
            manual.append({"id": "MC-01", "layer": name,
                           "item": "设施点层不存在或为空, 需人工确认 (R11 MC-01)"})
            if detail.get("present") is False:
                continue
        if detail.get("present") is False and name not in FACILITY_LAYERS:
            details[name] = {"pass": False, "note": "层缺失"}
            t19_2 = False
            continue
        details[name] = {"pass": detail.get("pass")}
        t19_2 = t19_2 and detail.get("pass") is True
    gates["t19-2-spatial-structure"] = {"pass": t19_2, "layers": details}

    gates["t19-4-spatial-consistency"] = gate_t19_4(worker)

    # t19-3 表格结构 + JQJSXMJHB 行数 (ACE 通路异常 -> 执行失败, 退出码 3)
    try:
        t19_3 = gate_t19_3(r10, r11, args.table_db, workdir)
    except host_env.Blocked as exc:
        print(f"[错误] t19-3 执行失败（ACE 通路异常）；不能声称验收通过")
        # 同上, 给出判定进度; 此时 6 项中已判定 t19-1/2/4 三项。
        print(f"[T19] 已判定 {len(gates)}/6; 未运行 {6 - len(gates)} 项")
        emit_verify(
            3, result_block.CODE_EXEC, run_dir=report_dir,
            summary=f"表格结构检查 ACE 通路异常（已判定 {len(gates)}/6，两库只读未改动）",
            next_action="检查 ACE 提供程序及表格库是否被其他程序独占打开后再重跑",
        )
        sys.exit(3)
    t19_3_pass = not t19_3["problems"]
    # JQJSXMJHB 状态只有三个来源: 读到 0 行 (empty, 须人工填报)、读到非空
    # (nonempty, 内容交人工核对)、缺表未读 (None -> 保持 not_run)。未判定
    # 不得写成 empty 或 nonempty, 否则结果块会把"没查"说成"查过且为空"。
    jq_rows = t19_3.get("jqjsxmjhRows")
    if jq_rows == 0:
        _JQ_STATUS["current"] = "empty"
        manual.append({"id": "MC-03", "item": "JQJSXMJHB 为 0 行空表, 交付前须人工填报 (R11 MC-03)"})
    elif isinstance(jq_rows, int) and jq_rows > 0:
        _JQ_STATUS["current"] = "nonempty"
    gates["t19-3-table-structure"] = {"pass": t19_3_pass, "detail": t19_3}

    # t19-6 版本绑定
    binding = version_binding(args)
    missing = [k for k, v in binding["ruleAssets"].items() if not v["ruleVersion"]]
    t19_6 = not missing
    gates["t19-6-version-binding"] = {"pass": t19_6,
                                      "missing": missing, "binding": binding}

    # 零写入守护
    fingerprints["after"] = {"spatialDb": r10_r11_rules.md5_of(args.spatial_db),
                             "tableDb": r10_r11_rules.md5_of(args.table_db)}
    unchanged = all(fingerprints["after"][k] == fingerprints["before"][k]
                    for k in fingerprints["before"])
    gates["t19-zero-write-guard"] = {"pass": unchanged}

    manual.append({"id": "MC-02", "item": "碎面: T19 不判碎面; 人工确认候选库已经 cungui clean 两段处置及独立复核, 并按本次终态《质检保留例外填报单》在质检软件逐条填写 3501 例外 (R11 MC-02)"})

    all_pass = all_gates_pass(gates)
    report = {
        "schemaVersion": 1,
        "tool": "verify_database_pair.py",
        "conclusion": conclusion_for(all_pass),
        "conclusionNote": ("机器 gate 全过, 但这不是『通过验收』: 人工待确认项仍须确认, "
                           "图与表的配对一致性未经机器验收 (T19-5 已撤除, 由官方质检 T20 暴露, "
                           "责任由用户承担), 且不等于通过官方质检 (T20 未运行)"),
        "versionBinding": binding,
        "gates": gates,
        "manualConfirm": manual,
        "fingerprints": fingerprints,
    }
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    private_report_dir = os.path.join(report_dir, "_private")
    report_path = os.path.join(private_report_dir, f"t19-{ts}.json")
    try:
        os.makedirs(private_report_dir, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    except OSError as exc:
        print(f"[错误] 报告写盘失败（%s）；此时不能声称验收通过"
              % type(exc).__name__)
        if unchanged:
            write_err_summary = f"检查报告写盘失败（{type(exc).__name__}，两库只读未改动）"
            write_err_next = "检查 --report-dir 目录写权限与磁盘剩余空间后重跑 cungui verify"
        else:
            write_err_summary = (
                f"检查报告写盘失败（{type(exc).__name__}），"
                "且核验期间至少一库文件指纹发生变化（不能视为只读未改动）"
            )
            write_err_next = (
                "立即停止送检或覆盖操作；先核对两库文件时间戳、外部占用进程与可用备份，"
                "确认变化来源并检查报告目录写权限与磁盘剩余空间后再决定是否重跑 cungui verify"
            )
        emit_verify(
            3, result_block.CODE_EXEC, run_dir=report_dir,
            summary=write_err_summary,
            next_action=write_err_next,
        )
        sys.exit(3)

    passed_cnt = sum(1 for g in gates.values() if g["pass"])
    failed_ids = [gid for gid, g in gates.items() if not g["pass"]]
    mc_labels = [f"{m['id']}({m['layer']})" if "layer" in m else m["id"] for m in manual]
    mc_ids = "、".join(dict.fromkeys(m["id"] for m in manual)) or "MC-01~MC-03"
    print(f"[T19] 结论: {report['conclusion']}")
    if failed_ids:
        print(f"[T19] 机器门: {passed_cnt}/{len(gates)} 通过; 未过: {', '.join(failed_ids)}")
    else:
        print(f"[T19] 机器门: {passed_cnt}/{len(gates)} 合规（未核跨库面积一致性与业务值合理性）")
    print(f"[T19] 人工待确认: {len(manual)} 项（{', '.join(mc_labels) if mc_labels else '无'}）")
    print(f"[T19] 报告: {report_path}")
    if all_pass:
        # 全过也只到这里: 说清"没核什么"与"必须人工做什么", 并区分近期建设
        # 项目表的两种人工处置——有项目补填后要重跑 verify, 确无项目经人工
        # 确认可直接继续 (未改动表库时不要求空转重跑)。
        end_summary = (
            f"两库结构与基础空间机器门 6/6 合规（未核跨库面积一致性与业务值合理性，"
            f"仍有 {len(manual)} 项人工待确认项）；交付前须过官方质检软件 T20，切勿声称质检已过"
        )
        if _JQ_STATUS["current"] == "empty":
            end_next = (
                f"向用户如实转达人工待确认事项（{mc_ids}）：近期建设项目表 JQJSXMJHB 为空表——"
                "若有近期建设项目，补填该表后须重新运行 cungui verify；"
                "确无项目经人工确认后可继续出图与组装（map-export / assemble）；"
                "交付前须过官方质检软件 T20（未核跨库面积一致性与业务值合理性，"
                "切勿声称质检已过）"
            )
        elif _JQ_STATUS["current"] == "nonempty":
            end_next = (
                f"人工核对 JQJSXMJHB 内容与人工待确认事项（{mc_ids}）后继续 "
                "map-export / assemble（未核跨库面积一致性与业务值合理性，"
                "交付前须过官方质检软件 T20，切勿声称质检已过）"
            )
        else:
            # 不可达 (t19-3 过则必读到行数), 留作诚实兜底: 未判定不得当空表。
            end_next = (
                f"人工核对近期建设项目表状态与人工待确认事项（{mc_ids}），"
                "确认后重跑 cungui verify（未核跨库面积一致性与业务值合理性，"
                "交付前须过官方质检软件 T20，切勿声称质检已过）"
            )
    else:
        if unchanged:
            end_summary = f"两库机器门有 {len(failed_ids)} 项未过（{', '.join(failed_ids)}），两库只读未改动"
            end_next = ("按 failed_gates 定位未过机器门修复空间库或重出表格库后，"
                        "重新运行 cungui verify")
        else:
            end_summary = (
                f"两库机器门有 {len(failed_ids)} 项未过（{', '.join(failed_ids)}）；"
                "核验期间至少一库文件指纹发生变化（不能视为只读未改动）"
            )
            end_next = (
                "立即停止送检或覆盖操作；先核对两库文件时间戳、外部占用进程与可用备份，"
                "确认变化来源后再决定是否重跑 cungui verify"
            )
            if len(failed_ids) > 1:
                end_next += "，并按 failed_gates 复查其余未过项"
    emit_verify(
        0 if all_pass else 2,
        result_block.CODE_NONE if all_pass else result_block.CODE_GATE,
        summary=end_summary,
        next_action=end_next,
        manual_pending=len(manual),
        run_dir=report_dir,
    )
    sys.exit(0 if all_pass else 2)


if __name__ == "__main__":
    main()
