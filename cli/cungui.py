#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cungui —— 村规入库助手统一入口 (Windows 原生分发实现)。

工具根按本文件位置确定, 与调用者的当前目录无关; 选中命令后把 argv 交给该命令
既有的 argparse 解析器与 main(), 退出码原样透出——不拦截、不重分类、不预加载
未选命令, 也不先探测 ACE/ArcPy。

退出码透出覆盖两种写法: `sys.exit(码)`/`raise SystemExit(码)` 与 `main()` **返回**
整数。业务脚本实际两种都有, 只认前者会把「待裁决 4」「阻断 2」压成 0, 调用方以为成功。`main()` 返回 None 仍是 0。

`--cungui-job` 是 WSL 启动器 (cli/cungui) 专用的内部作业入口: 从 UTF-8 JSON
还原 argv 与调用方工作目录, 再进入同一分发逻辑。它不是业务子命令之一, 不在
帮助里列出, 也不提供通用脚本执行能力。
"""

import argparse
import contextlib
import importlib
import io
import json
import os
import sys
import traceback
from pathlib import Path

MIN_PYTHON_VERSION = (3, 10)
if __name__ == "__main__" and tuple(sys.version_info[:2]) < MIN_PYTHON_VERSION:
    _reconfigure = getattr(sys.stderr, "reconfigure", None)
    if _reconfigure is not None:
        try:
            _reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass
    sys.stderr.write(
        "cungui: 当前 Windows Python 版本过低（实测 %d.%d.%d，需要 Python %d.%d+）。\n"
        "请安装或切换至 Python %d.%d+，或设置环境变量 CUNGUI_PYTHON 指向可用 python.exe 的完整路径。\n"
        % (sys.version_info[0], sys.version_info[1], sys.version_info[2],
           MIN_PYTHON_VERSION[0], MIN_PYTHON_VERSION[1],
           MIN_PYTHON_VERSION[0], MIN_PYTHON_VERSION[1])
    )
    sys.exit(2)

CLI_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = CLI_DIR.parent / "scripts"
JOB_FLAG = "--cungui-job"

# 入口拒绝与只读查询都不该在工具树内留下 __pycache__: 导入任何仓内模块前禁写字节码。
sys.dont_write_bytecode = True

# 业务模块只从本工具自带的 scripts/ 导入, 不依赖外部 PYTHONPATH。
sys.path.insert(0, str(SCRIPTS_DIR))
# 路径选项白名单是两个公共入口共用的启动边界元数据, 与分发器同目录。
sys.path.insert(0, str(CLI_DIR))

try:
    import host_env  # noqa: E402  (只取 UTF-8 标准流与词法路径规范化; 无环境探测)
    import result_block  # noqa: E402
    from version import TOOLKIT_VERSION  # noqa: E402
    from path_options import (  # noqa: E402
        PATH_OPTIONS,
        find_protected_write_reason,
        iter_write_option_values,
        looks_like_path_option,
    )
    BOOTSTRAP_ERROR = None
except Exception as _bootstrap_exc:  # 只接 Exception; KeyboardInterrupt 不吞
    host_env = result_block = None
    TOOLKIT_VERSION = "unknown"
    BOOTSTRAP_ERROR = _bootstrap_exc

TOOL_ROOT = CLI_DIR.parent

# 子命令 -> (业务模块名, 用途); 模块名与用途只用于分发与帮助。
COMMANDS = (
    ("tables", "generate_planning_tables", "生成规划表格 (试算、新建、获授权后备份更新)"),
    ("verify", "verify_database_pair", "整库机器检查 (只读; 机器 gate 结论与人工待办)"),
    ("map-export", "export_maps", "标准三图出图 (按图种单出/组合; 维护月标注; 目视待办)"),
    ("map-compare", "compose_compare_figure", "动态维护前后对比图 (旧图自动备份后发布)"),
    ("assemble", "assemble_delivery", "送检目录组装与目录规范终检 (克隆/首次/替换/只读)"),
    ("draft", "draft", "工作底稿流水线与单步动作 (T05→T06→T07→T08)"),
    ("build", "build", "规划成果生成与空间建库 (T11→T14→T15→T16 及单步/补设施点)"),
    ("maint-probe", "maint_probe", "动态维护原位置守恒探测 (SC-19 双库只读核查)"),
    ("clean", "clean", "碎面处理 (地类段／管控段 plan、workbench、apply; 管控终态独立 verify)"),
    ("doctor", "check_environment", "环境自检 (逐项检查环境前提; 不安装、不修复)"),
    ("workspace", "workspace", "工作区初始化、版本校验、库结构探查与《项目状态.md》生成 (status/init/state-init/inspect-schema)"),
)
MODULES = {name: module for name, module, _ in COMMANDS}

# 公开命令的写属性: 只读命令与只读动作照实反射, 不靠猜。
_READONLY_COMMANDS = frozenset(("doctor", "maint-probe", "verify"))
_READONLY_ACTIONS = frozenset((
    ("workspace", "status"), ("workspace", "inspect-schema"),
    ("draft", "names-check"), ("clean", "verify")))
_TABLES_ACTION = "recent-projects"


def _option_flags(parser):
    """本层解析器自己定义的选项名 (含别名与自动 help; 不含 --json)。"""
    flags = set()
    for action in parser._actions:
        for option in action.option_strings:
            if option != "--json":
                flags.add(option)
    return sorted(flags)


def _subparser_action(parser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _node(mutating, flags, actions):
    return {"mutating": bool(mutating), "flags": sorted(flags), "actions": actions}


def _command_parser(command):
    return importlib.import_module(MODULES[command]).build_parser()


def _reflect_command(command, parser):
    mutating = command not in _READONLY_COMMANDS
    flags = _option_flags(parser)
    actions = {}
    sub = _subparser_action(parser)
    if sub is not None:
        for name, subparser in sub.choices.items():
            actions[name] = _node(
                False if (command, name) in _READONLY_ACTIONS else mutating,
                _option_flags(subparser), {})
        return _node(mutating, flags, actions)
    if command == "tables":
        recent = importlib.import_module(MODULES[command])._recent_parser()
        actions[_TABLES_ACTION] = _node(True, _option_flags(recent), {})
    # assemble 的模式是 flag 不是子解析器: 不列动作。
    return _node(mutating, flags, actions)


def build_capabilities():
    commands = {}
    for name, _module, _purpose in COMMANDS:
        if name in _PUBLIC_NAMES:
            commands[name] = _reflect_command(name, _command_parser(name))
    return {
        "version": TOOLKIT_VERSION,
        "exit_codes": {str(code): label for code, label in result_block.STATUS.items()},
        "commands": commands,
    }


def run_capabilities(argv):
    """只做反射: 不调用任何 main()、不跑工作流、不探测宿主。"""
    if argv == ["--json"]:
        sys.stdout.write(json.dumps(build_capabilities(), ensure_ascii=False,
                                    separators=(",", ":")) + "\n")
        return 0
    if argv in (["--help"], ["-h"]):
        print("用法: cungui capabilities --json")
        print("输出本入口的命令、动作、选项名与退出码反射（只读装配）。")
        return 0
    print("cungui: 用法为 cungui capabilities --json（或 --help）", file=sys.stderr)
    return 2


def print_help(stream):
    lines = ["cungui —— 村规入库助手统一入口", "", "用法:"]
    for name, _, purpose in COMMANDS:
        lines.append("  cungui %-10s %s" % (name, purpose))
    lines.append("")
    lines.append("  cungui capabilities --json")
    lines.append("")
    lines.append("查看某个命令的完整选项与退出码:")
    for name, _, _ in COMMANDS:
        lines.append("  cungui %s --help" % name)
    lines.append("")
    lines.append("doctor 逐项报告本机环境前提并说明影响哪些操作; 它只检查环境,")
    lines.append("不安装、不修复, 通过也不等于项目数据正确或官方质检通过。")
    stream.write("\n".join(lines) + "\n")


def fail_entry(message):
    """入口自身的错误 (未知命令/参数/作业/解释器): 安全摘要写 stderr, 退出 2。"""
    print("cungui: %s" % message, file=sys.stderr)
    sys.exit(2)


def system_exit_code(exc):
    """复刻 Python 对 SystemExit 的语义: None -> 0, 整数 -> 原码, 其他 -> 打印后 1。"""
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    print(code, file=sys.stderr)
    return 1


def run_business(command, module_name, rest):
    """把 argv 交给业务模块既有的 argparse 与 main(); 退出码原样透出。

    两种表达都透: `sys.exit(码)`／`SystemExit` 与 `main()` 返回整数。后者不是多余
    的兼容——只认 SystemExit 会把它们压成 0。返回 None（或非整数）仍是 0。
    """
    module = importlib.import_module(module_name)
    # prog 用调用者看到的名字; 选项表与判定仍全部来自业务解析器本身。
    sys.argv = ["cungui %s" % command] + list(rest)
    try:
        outcome = module.main()
    except SystemExit as exc:
        return system_exit_code(exc)
    if isinstance(outcome, int) and not isinstance(outcome, bool):
        return outcome
    return 0


def find_path_abbreviation(command, argv):
    """argv 里第一个会被当作白名单路径选项缩写的名字; 没有则 None。

    与 WSL 启动器同一份白名单与判定 (cli/path_options.py): 只扫描选项名,
    完整路径选项的值与 `=` 之后的文字不扫描, `--` 之后不再扫描, 缺值时不把
    下一个选项当值。其余业务参数 (含非路径选项) 的缩写判定仍归业务解析器。
    """
    options = PATH_OPTIONS.get(command, ())
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            return None
        if token.startswith("--"):
            name, sep, _ = token.partition("=")
            if name in options:
                if sep:
                    index += 1
                elif index + 1 < len(argv) and not argv[index + 1].startswith("-"):
                    index += 2  # 跳过它的值: 值是任意文字, 不扫描
                else:
                    index += 1  # 缺值: 原样交业务解析器报错, 不吞下一选项
                continue
            if looks_like_path_option(name, options):
                return name
        index += 1
    return None


def guard_block_extra(command, argv):
    """新动作 `tables recent-projects` 在入口被拒时补 action／backup。

    只给它补: 其余命令的拒绝格式保持不变 (下游按 `command` 认块, 多出来的键会
    让人误以为旧制表也有动作与备份语义)。
    """
    if command == "tables" and list(argv[:1]) == ["recent-projects"]:
        return {"action": "recent-projects", "backup": "none"}
    return {}


def _reject_unresolved_write_target(command, argv, opt_name):
    """严格护栏无法确认或公开路径语法不满足: 入口退 2, 不回显异常与路径。"""
    extra = guard_block_extra(command, argv)
    print("cungui: 无法安全判定写目标 %s" % opt_name, file=sys.stderr)
    result_block.emit(
        command, 2, result_block.CODE_PREFLIGHT,
        written="no", **extra,
        summary="无法安全判定写目标，已拒绝执行且未写入任何文件",
        next_action="请将 %s 改为仓库外工作目录的普通 Windows 绝对路径（如 D:\\项目\\_cungui_work）后重跑"
                    % opt_name,
    )
    return 2


def check_write_guardrails(command, argv):
    """对已登记活跃命令的写目标做防污染检查; 命中或无法判定一律退 2。"""
    for opt_name, raw_value in iter_write_option_values(command, argv):
        reason = find_protected_write_reason(raw_value, TOOL_ROOT)
        if reason is not None and reason[0] == "unresolved":
            return _reject_unresolved_write_target(command, argv, opt_name)
        if reason is not None:
            kind, matched, _label = reason
            extra = guard_block_extra(command, argv)
            if kind == "tool_root":
                print("cungui: 拒绝将写目标指向工具包自身目录 (%s)" % opt_name,
                      file=sys.stderr)
                result_block.emit(
                    command, 2, result_block.CODE_PREFLIGHT,
                    written="no", **extra,
                    summary="写目标路径指向工具包自身目录，已拒绝执行且未写入任何文件",
                    next_action="请将 %s 改为仓库外的工作目录（如项目旁 _cungui_work 目录）后重跑" % opt_name,
                )
                return 2
            if kind == "delivery_package":
                print("cungui: 拒绝将写目标指向已知送检成果包 (%s)" % opt_name,
                      file=sys.stderr)
                result_block.emit(
                    command, 2, result_block.CODE_PREFLIGHT,
                    written="no", **extra,
                    summary="写目标路径落在已知送检成果包目录内，已拒绝直写且未改动任何文件",
                    next_action="请先将 %s 指向送检包之外的工作目录（如项目旁 _cungui_work 目录），"
                                "需更新送检包两库时改走 assemble 组包流程" % opt_name,
                )
                return 2
            print("cungui: 拒绝绕过 assemble 直写标准送检子目录 %s (%s)"
                  % (matched, opt_name), file=sys.stderr)
            result_block.emit(
                command, 2, result_block.CODE_PREFLIGHT,
                written="no", **extra,
                summary="写目标路径命中标准送检子目录 %s，已拒绝直写且未改动任何文件"
                        % matched,
                next_action="请先将 %s 指向项目工作目录（如 _cungui_work），"
                            "需更新正式送检目录时改走 assemble 组包流程" % opt_name,
            )
            return 2
        try:
            host_env.host_path(raw_value)
        except host_env.Blocked:
            # 公开路径语法约束不满足: 与严格护栏同样在入口退 2, 不 continue。
            return _reject_unresolved_write_target(command, argv, opt_name)
    return None


_PUBLIC_NAMES = frozenset((
    "workspace", "doctor", "draft", "build", "maint-probe", "clean",
    "tables", "verify", "map-export", "map-compare", "assemble"))
_FALLBACK_SUMMARY = "发生未预期错误，本次操作未完成"
_FALLBACK_NEXT = "停止后续操作并交人工核对；未确认现场前请勿重跑"


def _capture_text(raw):
    return raw.getvalue().decode("utf-8", "replace")


def _replay(text):
    """按原始字节回放; 有 buffer 时绕开文本层的换行改写。"""
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
    else:
        sys.stdout.write(text)


def _block_lines(block):
    return [result_block.RESULT_BEGIN] + \
        ["%s: %s" % (key, value) for key, value in block.items()] + \
        [result_block.RESULT_END]


def _render_fallback(command, written, json_view):
    """安全兜底恰为七键: 确认未写退 3/error, 写后状态未认证退 5/write_unverified。

    不额外发结果键, 不读原异常做判断。
    """
    exit_code = 5 if written == "unknown" else 3
    block = {"command": command, "status": result_block.STATUS[exit_code],
             "exit_code": exit_code, "code": "unknown", "written": written,
             "summary": ("发生未预期错误，写入状态未认证" if exit_code == 5
                         else _FALLBACK_SUMMARY),
             "next_action": ("停止原写入调用并严禁重试，保留现场交人工核实"
                             if exit_code == 5 else _FALLBACK_NEXT)}
    if json_view:
        sys.stdout.write(json.dumps(block, ensure_ascii=False,
                                    separators=(",", ":")) + "\n")
    else:
        for line in _block_lines(block):
            print(line)
    return exit_code


def _first_action(rest):
    return rest[0] if rest and not rest[0].startswith("-") else None


def _fallback_written(command, rest, phase):
    """导入/护栏阶段是 no; 已知只读动作也是 no; 其余 unknown。"""
    if phase.get("stage") != "execute":
        return "no"
    action = _first_action(rest)
    if command in ("doctor", "verify", "maint-probe"):
        return "no"
    if command == "workspace" and action in ("status", "inspect-schema"):
        return "no"
    if command == "draft" and action == "names-check":
        return "no"
    if command == "assemble" and (action == "verify" or "--check-only" in rest):
        return "no"
    if command == "clean" and action in ("plan", "workbench", "verify"):
        return "no"
    return "unknown"


def _log_private_exception(exc):
    """原异常只进独占私有宿主日志; 返回真实日志路径或 None。"""
    try:
        root = host_env.host_run_root()
        path = host_env.write_host_log(
            root, "cli", 1, 0,
            [("exception", "%s\n%s" % (type(exc).__name__,
                                       traceback.format_exc()))])
        return path
    except Exception:  # 日志不可写不改变兜底内容, 只报"不可用"
        return None


def _extract_json(rest):
    """只认 `--` 之前、无显式值、恰好一次的 `--json`; 返回 (其余参数, 开关, 错误)。"""
    out, seen, index = [], False, 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            out.extend(rest[index:])
            break
        if token == "--json":
            if seen:
                return None, True, "只能出现一次"
            seen = True
        elif token.startswith("--json="):
            return None, True, "只接受纯布尔开关，不接受显式值"
        else:
            out.append(token)
        index += 1
    return out, seen, None


def _execute_public(command, rest, phase):
    abbreviation = find_path_abbreviation(command, rest)
    if abbreviation is not None:
        print("cungui: 路径选项 %s 不支持缩写, 请写完整名称 (如 %s)"
              % (abbreviation, ", ".join(PATH_OPTIONS[command])), file=sys.stderr)
        return 2
    guard_exit = check_write_guardrails(command, rest)
    if guard_exit is not None:
        return guard_exit
    phase["stage"] = "execute"
    return run_business(command, MODULES[command], rest)


def _uncaught(command, rest, text, phase, exc, json_view):
    path = _log_private_exception(exc)
    note = ("诊断见 %s" % path) if path else "私有诊断不可用"
    print("cungui: 发生未预期错误（%s）；%s"
          % (type(exc).__name__, note), file=sys.stderr)
    try:
        _plain, block = result_block.read_public_block(text, command)
    except ValueError:
        block = None
    if block is not None and block.get("exit_code") != 0:
        # 已生成合法非零失败块: 保留该块与原退码, 丢弃其他暂存 stdout。
        if json_view:
            sys.stdout.write(json.dumps(block, ensure_ascii=False,
                                        separators=(",", ":")) + "\n")
        else:
            for line in _block_lines(block):
                print(line)
        return block["exit_code"]
    return _render_fallback(command, _fallback_written(command, rest, phase),
                            json_view)


def run_public(command, rest, json_view):
    """公开命令: 命令边界缓冲 stdout; 默认回放, JSON 只写唯一完整块。"""
    raw = io.BytesIO()
    # 业务模块可能经 sys.stdout.buffer 写字节; 捕获层必须同时提供 text 与 buffer。
    buffer = io.TextIOWrapper(raw, encoding="utf-8", newline="", write_through=True)
    phase = {"stage": "guard"}
    try:
        with contextlib.redirect_stdout(buffer):
            code = _execute_public(command, rest, phase)
    except Exception as exc:  # 不用 BaseException: KeyboardInterrupt 照旧外抛
        buffer.flush()
        return _uncaught(command, rest, _capture_text(raw), phase, exc, json_view)
    buffer.flush()
    text = _capture_text(raw)
    if code not in result_block.STATUS:
        # 对外退码闭集以 result_block.STATUS 为唯一来源; 集合外整数与
        # 字符串 SystemExit 等非合同码不猜含义。
        print("cungui: 命令返回非合同退码 %r，按实现错误兜底" % (code,),
              file=sys.stderr)
        return _render_fallback(command, _fallback_written(command, rest, phase),
                                json_view)
    try:
        _plain, block = result_block.read_public_block(text, command)
    except ValueError:
        print("cungui: 结果块残缺或重复，按实现错误兜底", file=sys.stderr)
        return _render_fallback(command, _fallback_written(command, rest, phase),
                                json_view)
    if block is None:
        _replay(text)
        return code
    if block["exit_code"] != code:
        print("cungui: 结果块退码与实际退码不符，按实现错误兜底", file=sys.stderr)
        return _render_fallback(command, _fallback_written(command, rest, phase),
                                json_view)
    if json_view:
        sys.stdout.write(json.dumps(block, ensure_ascii=False,
                                    separators=(",", ":")) + "\n")
    else:
        _replay(text)
    return code


def _bootstrap_failure(argv):
    command = argv[0] if argv else ""
    before = argv[:argv.index("--")] if "--" in argv else argv
    if command in _PUBLIC_NAMES:
        return _render_fallback(command, "no", "--json" in before)
    print("cungui: 启动失败", file=sys.stderr)
    return 3


def dispatch(argv):
    if not argv or argv[0] in ("--help", "-h"):
        print_help(sys.stdout)
        return 0
    if argv[0] == "--version" or argv[0].startswith("--version="):
        if argv == ["--version"]:
            sys.stdout.write(TOOLKIT_VERSION + "\n")
            return 0
        print("cungui: --version 不接受额外参数", file=sys.stderr)
        return 2
    command, rest = argv[0], argv[1:]
    if command == "capabilities":
        return run_capabilities(rest)
    if command in MODULES:
        if command in _PUBLIC_NAMES:
            rest, json_view, error = _extract_json(rest)
            if error is not None:
                print("cungui: --json %s" % error, file=sys.stderr)
                return 2
            return run_public(command, rest, json_view)
        abbreviation = find_path_abbreviation(command, rest)
        if abbreviation is not None:
            print("cungui: 路径选项 %s 不支持缩写, 请写完整名称 (如 %s)"
                  % (abbreviation, ", ".join(PATH_OPTIONS[command])), file=sys.stderr)
            return 2
        guard_exit = check_write_guardrails(command, rest)
        if guard_exit is not None:
            return guard_exit
        return run_business(command, MODULES[command], rest)
    print("cungui: 未知命令 %r; 可用命令见 cungui --help" % command, file=sys.stderr)
    return 2


def restore_job(argv):
    """内部作业模式: 还原 argv 与调用方工作目录 (内容不可用即退出 2)。"""
    if len(argv) != 2:
        fail_entry("内部作业参数用法错误")
    path = argv[1]
    try:
        with open(path, encoding="utf-8") as f:
            job = json.load(f)
    except (OSError, ValueError) as exc:
        fail_entry("内部作业无法读取 (%s): %s" % (type(exc).__name__, path))
    argv = job.get("argv") if isinstance(job, dict) else None
    cwd = job.get("cwd") if isinstance(job, dict) else None
    if (not isinstance(argv, list) or not all(isinstance(a, str) for a in argv)
            or not isinstance(cwd, str) or not cwd):
        fail_entry("内部作业内容不可用: %s" % path)
    try:
        os.chdir(cwd)
    except OSError as exc:
        fail_entry("无法进入调用方工作目录 (%s): %s" % (type(exc).__name__, cwd))
    return argv


def main():
    saved_argv = list(sys.argv)
    saved_stdout = sys.stdout
    try:
        if BOOTSTRAP_ERROR is not None:
            return _bootstrap_failure(saved_argv[1:])
        host_env.use_utf8_stdio()
        argv = list(saved_argv[1:])
        if argv and argv[0] == JOB_FLAG:
            argv = restore_job(argv)
        return dispatch(argv)
    finally:
        sys.argv = saved_argv
        sys.stdout = saved_stdout


if __name__ == "__main__":
    sys.exit(main())
