#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""cungui 终端结果块: 小写 ASCII 键 + 首尾定界, 追加在既有行之后。

本模块的两个定界常量与 check_environment.SUMMARY_BEGIN/SUMMARY_END 逐字一致。
这里只放定界常量、键名常量、五态退出码/code
闭集常量、公开信封原子落盘与 emit / emit_with_fallback 两个出口函数: 不做环境探测、不导入业务模块;
不传 run_dir 时 emit 无副作用。

解析规则 (已写进各命令 --help): 每行「键: 值」, 冒号后**整行**即为值 (去掉
一个前导空格), 不做转义、不加引号。键全小写 ASCII 字母／数字 + 下划线; 值单行原样输出
(支持 UTF-8 中文与含空格路径, 禁含 \r 或 \n)。
"""

import json
import os
import re
import sys
from pathlib import Path

RESULT_BEGIN = "----- cungui result -----"
RESULT_END = "----- end -----"

# status 与五态退出码 0/2/3/4/5 一一对应闭集。
STATUS = {
    0: "ok",
    2: "blocked",
    3: "error",
    4: "decision_required",
    5: "write_unverified",
}

# code 闭集: 消除"同一个退出码多种含义"。
CODE_NONE = "none"                        # 成功 (退 0)
CODE_PREFLIGHT = "preflight"              # 前置/环境前提不满足 (退 2)
CODE_BLOCKED = "blocked"                  # 数据/推导阻断 (退 2)
CODE_SELFCHECK = "selfcheck"              # 自检有不通过项 (试算退 2/no; 已写正式库退 5/yes)
CODE_GATE = "gate"                        # 机器 gate 不通过 (未写退 2/no; 已写部分产物或写后硬错退 5/yes)
CODE_EXEC = "exec"                        # 执行失败或未完成 (确认未写退 3/no; 已写或未知退 5)
CODE_DECISION = "decision_required"       # 需人工业务裁决或审批续审 (退 4, written: no|yes)
CODE_UNKNOWN = "unknown"                  # 未预期异常 (顶层兜底, 确认未写退 3/no; 可写未知退 5/unknown)
CODES = (CODE_NONE, CODE_PREFLIGHT, CODE_BLOCKED, CODE_SELFCHECK,
         CODE_GATE, CODE_EXEC, CODE_DECISION, CODE_UNKNOWN)

KEY_COMMAND = "command"
KEY_STATUS = "status"
KEY_EXIT_CODE = "exit_code"
KEY_CODE = "code"
KEY_WRITTEN = "written"
KEY_PROGRESS = "progress"
KEY_SUMMARY = "summary"
KEY_NEXT_ACTION = "next_action"

# 键名一律小写 ASCII 字母／数字 + 下划线 (业务标识如 t06_fc、lost_0202 带数字)。
_KEY_RE = re.compile(r"[a-z0-9_]+")

# 结果双视图: 只有这 11 个公开业务命令接受 `--json`, 且完整结果块
# 必须带齐七键、written 落在枚举内。冻结支线不参加这两项强检。
PUBLIC_COMMANDS = frozenset((
    'workspace', 'doctor', 'draft', 'build', 'maint-probe', 'clean',
    'tables', 'verify', 'map-export', 'map-compare', 'assemble'))
PUBLIC_REQUIRED_KEYS = frozenset((
    KEY_COMMAND, KEY_STATUS, KEY_EXIT_CODE, KEY_CODE, KEY_WRITTEN,
    KEY_SUMMARY, KEY_NEXT_ACTION))
WRITTEN_VALUES = frozenset(('yes', 'no', 'unknown'))
_FIXED_KEYS = (KEY_COMMAND, KEY_STATUS, KEY_EXIT_CODE, KEY_CODE)

# 公开结果信封: 传了受控运行目录时, 先原子落盘
# <run_dir>/_agent/result.json, 再打 stdout 结果块。不传 run_dir 的只读出口零新增写。
AGENT_DIR_NAME = "_agent"
AGENT_RESULT_NAME = "result.json"


class AgentResultError(OSError):
    """成功出口的公开信封落盘失败: 不打成功块, 由调用方改走执行失败出口。"""


def write_agent_result(run_dir, block):
    """先同目录临时文件写入再 os.replace 原子落盘 <run_dir>/_agent/result.json。"""
    agent_dir = Path(run_dir) / AGENT_DIR_NAME
    agent_dir.mkdir(parents=True, exist_ok=True)
    target = agent_dir / AGENT_RESULT_NAME
    tmp = agent_dir / (".result.json.%d.tmp" % os.getpid())
    payload = json.dumps(block, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(str(tmp), str(target))
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def format_human_open_paths(paths):
    """编码 human_open_paths 为紧凑单行 JSON 数组; 空列表返回 None。"""
    items = [str(p) for p in (paths or []) if p]
    if not items:
        return None
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def emit(command, exit_code, code, stream=None, run_dir=None, **keys):
    r"""输出结果块并返回块内各行 (供测试断言); stream 缺省为 sys.stdout。

    exit_code 必须是 0/2/3/4/5 (status 由此映射, 与退出码一一对应); code 必须在
    闭集内; 其余键 (written/backup/progress/summary/next_action 等) 按关键字
    传入, 依传入顺序排在 code 之后。值单行原样输出, 不转义、不加引号; command
    或任一键值含 \r/\n 或不在域内时立即抛 ValueError, 绝不出半截块。

    公开命令显式传 `written` 时强检 `yes|no|unknown` (None／bool 也非法); 省略
    不补键。与固定键重名的可冲突项一律拒绝。

    `run_dir` 非 None 时先把同序的公开信封原子落盘到 `<run_dir>/_agent/result.json`
    (严格先落盘再打 stdout)。落盘抛 OSError 时: 已失败出口静默跳过, 保留原
    结果块; 成功出口改抛 `AgentResultError`, 不打成功块, 由调用方改走执行失败出口。
    """
    if exit_code not in STATUS:
        raise ValueError("exit_code 必须是 0/2/3/4/5: %r" % (exit_code,))
    if code not in CODES:
        raise ValueError("code 不在闭集内: %r" % (code,))
    cmd_text = "%s" % (command,)
    if "\r" in cmd_text or "\n" in cmd_text:
        raise ValueError("command 不得含换行: %r" % (command,))
    public = cmd_text in PUBLIC_COMMANDS
    if public and KEY_WRITTEN in keys:
        written = keys[KEY_WRITTEN]
        if not isinstance(written, str) or written not in WRITTEN_VALUES:
            raise ValueError("written 必须是 yes/no/unknown: %r" % (written,))
    lines = [RESULT_BEGIN,
             "%s: %s" % (KEY_COMMAND, cmd_text),
             "%s: %s" % (KEY_STATUS, STATUS[exit_code]),
             "%s: %d" % (KEY_EXIT_CODE, exit_code),
             "%s: %s" % (KEY_CODE, code)]
    block = {KEY_COMMAND: cmd_text,
             KEY_STATUS: STATUS[exit_code],
             KEY_EXIT_CODE: int(exit_code),
             KEY_CODE: code}
    for key, value in keys.items():
        if not _KEY_RE.fullmatch(key):
            raise ValueError("键名必须是小写 ASCII 字母／数字 + 下划线: %r" % key)
        if public and key in _FIXED_KEYS:
            raise ValueError("键名与固定键冲突: %r" % key)
        val_text = "%s" % (value,)
        if "\r" in val_text or "\n" in val_text:
            raise ValueError("键值不得含换行 (%s): %r" % (key, value))
        lines.append("%s: %s" % (key, val_text))
        block[key] = val_text
    lines.append(RESULT_END)
    if run_dir is not None:
        try:
            write_agent_result(run_dir, block)
        except OSError as exc:
            if exit_code == 0:
                raise AgentResultError(
                    "公开结果信封落盘失败: %s" % type(exc).__name__)
    out = sys.stdout if stream is None else stream
    for line in lines:
        print(line, file=out)
    return lines


def emit_with_fallback(command, exit_code, code, stream=None, run_dir=None, **keys):
    """输出公开结果块并返回最终退出码; 成功出口信封落盘失败时按 written 分流。

    确认未写 (`written == "no"`) 退 3/exec; 已写或状态不明 (`yes`/`unknown`)
    退 5/exec, 并按退 5 铁律停机禁盲重试。
    """
    try:
        emit(command, exit_code, code, stream=stream, run_dir=run_dir, **keys)
        return exit_code
    except AgentResultError:
        fallback = dict(keys)
        written = fallback.get(KEY_WRITTEN, "no")
        fallback_exit = 3 if written == "no" else 5
        fallback[KEY_SUMMARY] = (
            "业务动作已按原路径走完，但公开结果信封落盘失败，不把本次当成功")
        if fallback_exit == 5:
            fallback[KEY_NEXT_ACTION] = (
                "停止原写入调用并严禁盲重试，核对运行目录写权限并由人工核实"
                "本次产物后再决定后续")
        else:
            fallback[KEY_NEXT_ACTION] = (
                "停下报告信封写失败，核对运行目录写权限且经确认后再重跑")
        emit(command, fallback_exit, CODE_EXEC, stream=stream, run_dir=None,
             **fallback)
        return fallback_exit


def _parse_lines(lines):
    """把块内行解析成有序 dict; 重复键／缺冒号／非法键即 ValueError。"""
    block, seen = {}, set()
    for line in lines:
        key, sep, value = line.partition(': ')
        if not sep or not _KEY_RE.fullmatch(key) or key in seen:
            raise ValueError('结果块行不合法或键重复')
        seen.add(key)
        block[key] = value
    return block


def read_public_block(text, command):
    r"""把 stdout 文本切成 `(块外普通行, 结果块 dict 或 None)`。

    只认**整行**定界: 没有定界标记时块为 None (透传, 覆盖帮助与旧合法无块出口);
    出现定界但不完整、多个块、键重复、缺七键、状态／退码／code／written 不匹配
    时抛 ValueError, 由调用方按新发现的实现错误兜底。
    """
    lines = [line[:-1] if line.endswith('\r') else line
             for line in text.split('\n')]
    if lines and lines[-1] == '':
        lines.pop()
    begins = [index for index, line in enumerate(lines) if line == RESULT_BEGIN]
    ends = [index for index, line in enumerate(lines) if line == RESULT_END]
    if not begins and not ends:
        return lines, None
    if len(begins) != 1 or len(ends) != 1 or begins[0] > ends[0]:
        raise ValueError('结果块定界不完整或不止一个')
    start, end = begins[0], ends[0]
    block = _parse_lines(lines[start + 1:end])
    missing = PUBLIC_REQUIRED_KEYS.difference(block)
    if missing:
        raise ValueError('结果块缺必需键: %s' % ','.join(sorted(missing)))
    if block[KEY_COMMAND] != command:
        raise ValueError('结果块 command 不符')
    if block[KEY_STATUS] not in STATUS.values() or block[KEY_CODE] not in CODES:
        raise ValueError('结果块 status/code 不在闭集内')
    if block[KEY_WRITTEN] not in WRITTEN_VALUES:
        raise ValueError('结果块 written 不在枚举内')
    try:
        exit_code = int(block[KEY_EXIT_CODE])
    except (TypeError, ValueError):
        raise ValueError('结果块 exit_code 不是整数')
    if exit_code not in STATUS or STATUS[exit_code] != block[KEY_STATUS]:
        raise ValueError('结果块 status 与 exit_code 不匹配')
    block[KEY_EXIT_CODE] = exit_code
    plain = lines[:start] + lines[end + 1:]
    return plain, block
