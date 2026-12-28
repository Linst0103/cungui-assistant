#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cungui workspace —— 工作区初始化、版本兼容校验、库结构只读探查与《项目状态.md》生成。

子命令:
  status         只读检测工作区、工具包与模板状态，可选 --expect-version <ver> 校验版本兼容性
  init           幂等建立 <根>\\villages，不含 Skill 安装
  state-init     按模板生成 <根>\\villages\\<12位码>_<村名>\\项目状态.md
  inspect-schema 只读枚举 .gdb/.mdb 的根对象名与字段名 (只出结构名，不取值)

退出码: 0 完成 / 2 前置或参数或写保护不满足 / 3 执行异常且确认未写 / 5 写入未认证。
"""

import argparse
import ast
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
TOOLKIT_ROOT = SCRIPTS_DIR.parent
CLI_DIR = TOOLKIT_ROOT / "cli"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

import host_env  # noqa: E402
import path_options  # noqa: E402
import result_block  # noqa: E402

TEMPLATE_REL = Path("templates") / "state" / "项目状态模板.md"
_VILLAGE_CODE_RE = re.compile(r"^[0-9]{12}$")
_BAD_NAME_CHARS = set('\\/:*?"<>|\r\n')
_EXT_VILLAGE_MARKERS = ("三调", "三区三线", "收资")


class _WorkspaceParser(argparse.ArgumentParser):
    """参数报错时同步输出结果块并退出 2。"""

    def error(self, message):
        print("cungui workspace: 参数错误: %s" % message, file=sys.stderr)
        result_block.emit(
            "workspace",
            2,
            result_block.CODE_PREFLIGHT,
            written="no",
            summary="参数校验未通过，未做任何写入",
            next_action="参数错误（%s）；请运行 cungui workspace --help 查看正确参数后重试" % message,
        )
        sys.exit(2)


def _read_toolkit_info(toolkit_root):
    cmd_file = toolkit_root / "cli" / "cungui.cmd"
    ver_file = toolkit_root / "cli" / "version.py"
    files_ok = cmd_file.is_file() and ver_file.is_file()
    version = "unknown"
    if ver_file.is_file():
        try:
            tree = ast.parse(ver_file.read_text(encoding="utf-8"), filename=str(ver_file))
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == "TOOLKIT_VERSION":
                            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                                version = node.value.value
        except (OSError, SyntaxError, UnicodeDecodeError):
            version = "unknown"
    return files_ok and version != "unknown", version


def _parse_abs_path(raw_value, label):
    if raw_value is None:
        return None
    text = str(raw_value)
    if not text.strip():
        raise host_env.Blocked("%s不能为空" % label)
    try:
        return Path(str(host_env.as_host_path(text)))
    except host_env.Blocked:
        raise host_env.Blocked("%s必须是 Windows 绝对路径（盘符或 UNC），禁止相对路径" % label)


def _resolve_workspace_root(explicit_ws, toolkit_root):
    if explicit_ws is not None:
        ws_path = explicit_ws
    else:
        ws_path = toolkit_root.parent
    files_ok, tk_version = _read_toolkit_info(toolkit_root)
    tk_real = Path(os.path.realpath(str(toolkit_root)))
    ws_real = Path(os.path.realpath(str(ws_path)))
    is_direct_child = (
        tk_real.parent != tk_real
        and path_options.real_path_key(tk_real) != path_options.real_path_key(ws_real)
        and path_options.real_path_key(tk_real.parent) == path_options.real_path_key(ws_real)
    )
    toolkit_ok = bool(files_ok and is_direct_child)
    return ws_path, toolkit_ok, tk_version


def _dir_has_ext_village_marker(directory):
    if not directory.is_dir():
        return False
    try:
        entries = list(directory.iterdir())
    except OSError:
        return False
    for entry in entries:
        ename = entry.name
        ename_cf = ename.casefold()
        if ename_cf == "_cungui_work" and entry.is_dir():
            return True
        if ename in _EXT_VILLAGE_MARKERS and entry.is_dir():
            return True
        if ename_cf.endswith(".mdb") or ename_cf.endswith(".gdb"):
            return True
    return False


def _looks_like_external_village_dir(target_path, ws_root, toolkit_root):
    real = Path(os.path.realpath(str(target_path)))
    ws_real = Path(os.path.realpath(str(ws_root)))
    tk_key = path_options.real_path_key(str(toolkit_root))

    # 1) 路径组件中直接含 _cungui_work
    current = real
    while True:
        if current.name.casefold() == "_cungui_work":
            return str(current)
        parent = current.parent
        if parent == current:
            break
        current = parent

    # 2) 只检查目标目录与工作区根自身（绝不往上跨到 %TEMP% 等共享父目录）
    check_dirs = [real, ws_real]
    # 若经联接/符号链接跳出了工作区根，一并检查实际目标的直接父目录
    if not path_options.inside_real(str(real), str(ws_real)) and real.parent != real:
        check_dirs.append(real.parent)

    for candidate in check_dirs:
        if path_options.real_path_key(str(candidate)) == tk_key:
            continue
        if _dir_has_ext_village_marker(candidate):
            return str(candidate)
    return None


def _expected_subtree_key(ws_root, *parts):
    # 只严格解析工作区根, 再词法拼允许子树: 不解析拼上的 villages,
    # 否则会把联接指向的错误树变成「允许树」。
    real_root = path_options.resolve_path_for_guard(str(ws_root))
    joined = os.path.join(real_root, *parts)
    return os.path.normcase(os.path.abspath(joined)).rstrip("\\/")


def _inside_expected_subtree(target_path, expected_key):
    target_key = path_options.real_path_key(str(target_path), strict=True)
    return target_key == expected_key or target_key.startswith(expected_key + os.sep)


def _check_write_target(target_path, ws_root, toolkit_root, external_root=None, allowed_key=None):
    reason = path_options.find_protected_write_reason(str(target_path), str(toolkit_root))
    if reason is not None:
        _kind, _matched, label = reason
        return "禁止写入保护目录（%s）: %s" % (label, target_path)
    if allowed_key is not None and not _inside_expected_subtree(target_path, allowed_key):
        return "禁止写入工作区允许子树之外（疑似联接或符号链接越界）: %s" % target_path
    if external_root is not None:
        if path_options.inside_real(str(target_path), str(external_root), strict=True):
            return "禁止将工作区目录写入外部项目根目录内: %s" % target_path
    ext_hit = _looks_like_external_village_dir(target_path, ws_root, toolkit_root)
    if ext_hit is not None:
        return "禁止写入外部村收资或受控工作区目录（命中 %s）: %s" % (ext_hit, target_path)
    return None


_SEMVER_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")


def _parse_semver(raw):
    """严格解析 ASCII 三段版本号 MAJOR.MINOR.PATCH；非法返回 None。"""
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.fullmatch(raw)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _emit_status_error(msg, next_action):
    print("cungui workspace status: %s" % msg, file=sys.stderr)
    result_block.emit(
        "workspace",
        2,
        result_block.CODE_PREFLIGHT,
        action="status",
        written="no",
        summary=msg,
        next_action=next_action,
    )
    return 2


def cmd_status(args):
    try:
        explicit_ws = _parse_abs_path(args.workspace, "工作区路径")
    except host_env.Blocked as exc:
        return _emit_status_error(str(exc), "请提供 Windows 绝对路径后重跑 cungui workspace status")

    expect_tuple = None
    if args.expect_version is not None:
        expect_tuple = _parse_semver(args.expect_version)
        if expect_tuple is None:
            return _emit_status_error(
                "期望版本号格式非法，必须为 MAJOR.MINOR.PATCH（如 0.1.0）",
                "请将 --expect-version 改为三段数字版本号（如 0.1.0）后重跑 cungui workspace status",
            )

    ws_root, toolkit_ok, tk_version = _resolve_workspace_root(explicit_ws, TOOLKIT_ROOT)
    villages_dir = ws_root / "villages"
    template_path = TOOLKIT_ROOT / TEMPLATE_REL

    missing = []
    if not toolkit_ok:
        missing.append("toolkit")
    if not villages_dir.is_dir():
        missing.append("villages")
    if not template_path.is_file():
        missing.append("template")

    tk_tuple = _parse_semver(tk_version) if toolkit_ok else None
    exit_code = 0
    code = result_block.CODE_NONE

    if expect_tuple is None:
        version_compat = "unchecked"
        complete = "yes" if not missing else "no"
        if "toolkit" in missing:
            summary = "当前工作区缺少有效工具包直接一级子目录，已如实列出缺项"
            next_action = "请确认工具包位于工作区根直接一级子目录并包含 cli/cungui.cmd 与 cli/version.py"
        elif missing:
            summary = "工作区尚未齐备，缺项：%s" % "、".join(missing)
            next_action = "请运行 cungui workspace init 补齐 villages 目录（缺模板请恢复 templates/state/项目状态模板.md）"
        else:
            summary = "工作区状态齐备（工具包 %s）" % tk_version
            next_action = "可运行 cungui workspace state-init 初始化或打开村庄《项目状态.md》"
    elif tk_tuple is None:
        version_compat = "toolkit_missing"
        exit_code = 2
        code = result_block.CODE_PREFLIGHT
        complete = "no"
        summary = "工作区缺少有效工具包或工具包版本号不可读，无法完成版本兼容校验"
        next_action = "请确认工具包位于工作区根直接一级子目录且 cli/version.py 有效后重跑 cungui workspace status"
    elif (tk_tuple[0], tk_tuple[1]) != (expect_tuple[0], expect_tuple[1]):
        version_compat = "incompatible"
        exit_code = 2
        code = result_block.CODE_PREFLIGHT
        complete = "no"
        summary = "工具包版本（%s）与期望版本（%s）跨主或次版不兼容，已止步" % (
            tk_version, args.expect_version
        )
        next_action = "请停机向用户报告双方版本号，更换同次版工具包或重新启用同次版助手后再继续"
    elif tk_tuple[2] != expect_tuple[2]:
        version_compat = "patch_diff"
        complete = "yes" if not missing else "no"
        if missing:
            summary = "工具包（%s）与期望版本（%s）同次版仅补丁差，建议择机升级对齐；工作区另缺：%s" % (
                tk_version, args.expect_version, "、".join(missing)
            )
            next_action = "向用户温和提示补丁版本差异，并运行 cungui workspace init 补齐缺失目录"
        else:
            summary = "工作区状态齐备；工具包（%s）与期望版本（%s）同次版仅补丁差，可正常使用，建议择机升级对齐" % (
                tk_version, args.expect_version
            )
            next_action = "向用户温和提示补丁版本差异后可继续正常业务，或运行 cungui workspace state-init 初始化村庄《项目状态.md》"
    else:
        version_compat = "exact"
        complete = "yes" if not missing else "no"
        if missing:
            summary = "工具包版本（%s）与期望版本一致，但工作区尚缺：%s" % (tk_version, "、".join(missing))
            next_action = "请运行 cungui workspace init 补齐 villages 目录（缺模板请恢复 templates/state/项目状态模板.md）"
        else:
            summary = "工作区状态齐备，工具包版本（%s）与期望版本一致" % tk_version
            next_action = "可运行 cungui workspace state-init 初始化或打开村庄《项目状态.md》"

    result_block.emit(
        "workspace",
        exit_code,
        code,
        action="status",
        written="no",
        workspace_root=str(ws_root),
        toolkit="present" if toolkit_ok else "missing",
        toolkit_path=str(TOOLKIT_ROOT),
        toolkit_version=tk_version,
        expect_version=args.expect_version if args.expect_version is not None else "none",
        version_compat=version_compat,
        villages_dir=str(villages_dir),
        template_path=str(template_path),
        missing=json.dumps(missing, ensure_ascii=False),
        workspace_complete=complete,
        summary=summary,
        next_action=next_action,
    )
    return exit_code


def _emit_init_block(exit_code, code, written, created, skipped,
                     tk_version, villages_dir, complete, missing,
                     summary, next_action):
    result_block.emit(
        "workspace",
        exit_code,
        code,
        action="init",
        written=written,
        created=json.dumps(created, ensure_ascii=False),
        skipped=json.dumps(skipped, ensure_ascii=False),
        toolkit_version=tk_version,
        villages_dir=str(villages_dir),
        workspace_complete=complete,
        missing=json.dumps(missing, ensure_ascii=False),
        summary=summary,
        next_action=next_action,
    )
    return exit_code


def cmd_init(args):
    try:
        explicit_ws = _parse_abs_path(args.workspace, "工作区路径")
    except host_env.Blocked as exc:
        return _emit_init_block(
            2, result_block.CODE_PREFLIGHT, "no", [], [],
            "unknown", "none", "no", ["toolkit"],
            str(exc), "请提供 Windows 绝对路径后重跑 cungui workspace init",
        )

    ws_root, toolkit_ok, tk_version = _resolve_workspace_root(explicit_ws, TOOLKIT_ROOT)
    villages_dir = ws_root / "villages"
    template_ok = (TOOLKIT_ROOT / TEMPLATE_REL).is_file()

    if not toolkit_ok:
        return _emit_init_block(
            2, result_block.CODE_PREFLIGHT, "no", [], [],
            tk_version, villages_dir, "no", ["toolkit"],
            "工作区根未包含当前完整工具包作为直接一级子目录（禁止工作区根等于工具包自身）",
            "请修正 --workspace 或将工具包放在工作区根直接一级子目录下后重试",
        )

    try:
        bad_reason = _check_write_target(
            villages_dir, ws_root, TOOLKIT_ROOT,
            allowed_key=_expected_subtree_key(ws_root, "villages"),
        )
    except path_options.PathResolutionError:
        return _emit_init_block(
            2, result_block.CODE_PREFLIGHT, "no", [], [],
            tk_version, villages_dir, "no", [],
            "无法安全判定工作区写目标的真实身份，已拒绝写入",
            "请将工作区放在普通 Windows 绝对路径下（不要经联接/符号链接/8.3 短名或扩展路径），确认后重试",
        )
    if bad_reason is not None:
        return _emit_init_block(
            2, result_block.CODE_PREFLIGHT, "no", [], [],
            tk_version, villages_dir, "no", [],
            bad_reason, "请将工作区放在非工具包、非送检成果包、非外部村收资目录且无越界联接的位置",
        )

    created = []
    skipped = []
    try:
        if villages_dir.is_dir():
            skipped.append("villages")
        else:
            villages_dir.mkdir(parents=True, exist_ok=True)
            created.append("villages")
    except OSError as exc:
        # 按磁盘事实分流: 目标目录确实没建出来 → 确认零写退 3; 已出现或核不了 → 5。
        try:
            exists = villages_dir.exists()
        except OSError:
            exists = True
        if not exists:
            return _emit_init_block(
                3, result_block.CODE_EXEC, "no", created, skipped,
                tk_version, villages_dir, "no", [],
                "初始化工作区写入失败（%s），目标目录未创建" % type(exc).__name__,
                "请检查工作区权限与磁盘空间后重跑 cungui workspace init",
            )
        return _emit_init_block(
            5, result_block.CODE_EXEC, "unknown", created, skipped,
            tk_version, villages_dir, "no", [],
            "初始化工作区写入异常（%s），目标目录已出现，写入状态不明"
            % type(exc).__name__,
            "停止原写入调用并严禁重试；请先核查工作区目录实际内容与权限，交人确认后再处理",
        )

    missing = [] if template_ok else ["template"]
    complete = "yes" if not missing else "no"
    written = "yes" if created else "no"

    if complete == "yes":
        summary = "工作区初始化完成（新建：%s；跳过：%s）" % (
            "、".join(created) if created else "无",
            "、".join(skipped) if skipped else "无",
        )
        next_action = "可使用 cungui workspace state-init 初始化各村《项目状态.md》"
    else:
        summary = "已建工作区村庄目录，但工具包缺少项目状态模板"
        next_action = "请恢复 templates/state/项目状态模板.md 后再运行 cungui workspace state-init"

    return _emit_init_block(
        0, result_block.CODE_NONE, written, created, skipped,
        tk_version, villages_dir, complete, missing, summary, next_action,
    )


def _emit_state_block(exit_code, code, state_path, village_code, village_name,
                      project_type, missing_params, state_complete, written,
                      summary, next_action):
    result_block.emit(
        "workspace",
        exit_code,
        code,
        action="state-init",
        state_path=str(state_path),
        village_code=village_code,
        village_name=village_name,
        project_type=project_type,
        missing_params=json.dumps(missing_params, ensure_ascii=False),
        state_complete=state_complete,
        written=written,
        summary=summary,
        next_action=next_action,
    )
    return exit_code


def _valid_village_name(name):
    if not name or not name.strip():
        return False
    stripped = name.strip()
    if stripped in (".", ".."):
        return False
    return not any(ch in _BAD_NAME_CHARS for ch in name)


def cmd_state_init(args):
    vcode = args.village_code or ""
    vname = args.village_name or ""
    ptype = args.project_type or ""

    def block_fail(msg, next_action="请核对参数后重跑 cungui workspace state-init"):
        return _emit_state_block(
            2, result_block.CODE_PREFLIGHT, "none", vcode or "none",
            vname or "none", ptype or "none", [], "no", "no", msg, next_action,
        )

    if not _VILLAGE_CODE_RE.fullmatch(vcode):
        return block_fail(
            "行政区划代码必须为恰好 12 位数字",
            "请把 --village-code 改成恰好 12 位 ASCII 数字（保留前导零）后重跑")
    if not _valid_village_name(vname):
        return block_fail(
            "村庄名称不合法",
            "请把 --village-name 改成非空且不含路径分隔符或非法文件名字符的名称后重跑")
    if ptype not in ("NORMAL", "UPDATE"):
        return block_fail(
            "项目类型必须为新编或动态维护",
            "请把 --project-type 改成 NORMAL 或 UPDATE 后重跑")

    try:
        explicit_ws = _parse_abs_path(args.workspace, "工作区路径")
        external_root = _parse_abs_path(args.external_root, "外部项目目录路径")
        delivery_parent = _parse_abs_path(args.delivery_parent, "送检目录父路径")
    except host_env.Blocked as exc:
        return block_fail(str(exc), "请提供合法的 Windows 绝对路径后重试")

    ws_root, toolkit_ok, _tk_version = _resolve_workspace_root(explicit_ws, TOOLKIT_ROOT)
    if not toolkit_ok:
        return block_fail(
            "工作区根未包含当前完整工具包作为直接一级子目录（禁止工作区根等于工具包自身）",
            "请修正 --workspace 或工具包放置位置后重试",
        )

    villages_dir = ws_root / "villages"
    state_path = villages_dir / ("%s_%s" % (vcode, vname.strip())) / "项目状态.md"

    try:
        bad_reason = _check_write_target(
            state_path,
            ws_root,
            TOOLKIT_ROOT,
            external_root=external_root,
            allowed_key=_expected_subtree_key(ws_root, "villages"),
        )
    except path_options.PathResolutionError:
        return block_fail(
            "无法安全判定项目状态文件的真实写目标，已拒绝写入",
            "请将工作区放在普通 Windows 绝对路径下（不要经联接/符号链接/8.3 短名或扩展路径）后重试",
        )
    if bad_reason is not None:
        return block_fail(bad_reason, "请将工作区放在允许位置且不与外部项目目录重叠")

    if state_path.exists() and not args.force:
        return _emit_state_block(
            2, result_block.CODE_PREFLIGHT, state_path, vcode, vname.strip(),
            ptype, [], "no", "no",
            "目标项目状态文件已存在，未获覆盖授权未写入",
            "如确认需要重置或覆盖，请征得同意后加 --force 重试",
        )

    template_path = TOOLKIT_ROOT / TEMPLATE_REL
    if not template_path.is_file():
        return _emit_state_block(
            2, result_block.CODE_PREFLIGHT, state_path, vcode, vname.strip(),
            ptype, [], "no", "no",
            "项目状态模板缺失：%s" % template_path,
            "请恢复 templates/state/项目状态模板.md 后重试",
        )
    try:
        tpl_text = template_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _emit_state_block(
            2, result_block.CODE_PREFLIGHT, state_path, vcode, vname.strip(),
            ptype, [], "no", "no",
            "无法读取项目状态模板（%s）" % type(exc).__name__,
            "请检查 templates/state/项目状态模板.md 编码与权限",
        )

    pending = "（待补）"
    missing_params = []

    def pick(val, param_name):
        if val is not None and str(val).strip():
            return str(val).strip()
        missing_params.append(param_name)
        return pending

    project_type_label = "新编 NORMAL" if ptype == "NORMAL" else "动态维护 UPDATE"
    project_title = pick(args.project_title, "project_title")
    compiler = pick(args.compiler, "compiler")
    current_pop = pick(args.current_population, "current_population")
    planned_pop = pick(args.planned_population, "planned_population")
    if ptype == "NORMAL":
        maintenance_month = "不适用"
    else:
        maintenance_month = pick(args.maintenance_month, "maintenance_month")

    if external_root is not None:
        ext_root_str = str(external_root)
        ctrl_work_str = str(external_root / "_cungui_work")
    else:
        ext_root_str = pending
        ctrl_work_str = pending
        missing_params.append("external_root")

    if delivery_parent is not None:
        deliv_str = str(delivery_parent)
    else:
        deliv_str = pending
        missing_params.append("delivery_parent")

    def _md_cell(val):
        return val.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|")

    replacements = {
        "{{项目类型}}": project_type_label,
        "{{XZQDM}}": vcode,
        "{{XZQMC}}": vname.strip(),
        "{{项目图名}}": _md_cell(project_title),
        "{{编制单位}}": _md_cell(compiler),
        "{{现状人口}}": _md_cell(current_pop),
        "{{规划人口}}": _md_cell(planned_pop),
        "{{动态维护年月}}": _md_cell(maintenance_month),
        "{{外部项目根目录}}": _md_cell(ext_root_str),
        "{{受控工作区目录}}": _md_cell(ctrl_work_str),
        "{{正式送检父目录}}": _md_cell(deliv_str),
    }
    rendered = tpl_text
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    rendered = rendered.replace("\r\n", "\n")
    if not rendered.endswith("\n"):
        rendered += "\n"

    state_complete = "yes" if not missing_params else "no"

    tmp_path = None
    replace_started = False
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".tmp_state_", suffix=".md", dir=str(state_path.parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as f:
            f.write(rendered.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        replace_started = True
        os.replace(str(tmp_path), str(state_path))
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        if not replace_started:
            # 原子替换之前失败: 临时文件已删、目标文件未动, 确认零写。
            return _emit_state_block(
                3, result_block.CODE_EXEC, state_path, vcode, vname.strip(),
                ptype, missing_params, state_complete, "no",
                "写入项目状态文件失败（%s），目标文件未改动" % type(exc).__name__,
                "请检查目标目录 %s 内容与权限后重跑 cungui workspace state-init"
                % state_path.parent,
            )
        return _emit_state_block(
            5, result_block.CODE_EXEC, state_path, vcode, vname.strip(),
            ptype, missing_params, state_complete, "unknown",
            "写入项目状态文件失败（%s），写入状态不明" % type(exc).__name__,
            "请检查目标目录 %s 内容与权限后手动核查" % state_path.parent,
        )

    if state_complete == "yes":
        summary = "已生成完整的《项目状态.md》（%s %s）" % (vcode, vname.strip())
        next_action = "可核对第 2 段数据源路径后推进后续入库环节"
    else:
        summary = "已生成《项目状态.md》（%s %s），仍有 %d 项基本参数待补" % (
            vcode, vname.strip(), len(missing_params)
        )
        next_action = "请向用户补齐基本参数待填项与数据源路径后再推进业务环节"

    return _emit_state_block(
        0, result_block.CODE_NONE, state_path, vcode, vname.strip(),
        ptype, missing_params, state_complete, "yes", summary, next_action,
    )


_SCHEMA_PY2 = r'''
import json, os, sys
import arcpy
job = json.load(open(sys.argv[1]))
parent, target, result = job['parent'], job['workspace'], job['result']
payload = {'ok': True, 'objects': []}
def write():
    handle = open(result, 'wb')
    handle.write(json.dumps(payload).encode('utf-8'))
    handle.close()
def field_names(name):
    return sorted([field.name for field in arcpy.ListFields(name)])
try:
    arcpy.env.workspace = parent if parent else None
    key = os.path.normcase(os.path.normpath(target))
    found = False
    for item in arcpy.ListWorkspaces('*', 'FileGDB') or []:
        if os.path.normcase(os.path.normpath(item)) == key:
            found = True
            break
    if not found:
        raise RuntimeError('target is not a file geodatabase')
    arcpy.env.workspace = target
    for name in sorted(arcpy.ListTables() or []):
        payload['objects'].append({'name': name, 'fields': field_names(name)})
    for name in sorted(arcpy.ListFeatureClasses() or []):
        payload['objects'].append({'name': name, 'fields': field_names(name)})
    for dataset in sorted(arcpy.ListDatasets('', 'Feature') or []):
        for name in sorted(arcpy.ListFeatureClasses('', '', dataset) or []):
            payload['objects'].append({'name': dataset + '/' + name,
                                       'fields': field_names(dataset + '/' + name)})
except Exception as exc:
    payload = {'ok': False, 'error': type(exc).__name__}
write()
if not payload.get('ok'):
    sys.exit(1)
'''


def _schema_gdb(host_path):
    """经 ArcPy 只读枚举文件地理库; 只回对象名与字段名, 不读任何记录。"""
    holder = {}

    def make_argv(attempt_dir):
        work = Path(attempt_dir)
        job_path = work / "schema_job.json"
        result_path = work / "schema_result.json"
        holder["result"] = result_path
        holder["attempt"] = work
        job_path.write_text(json.dumps({
            "parent": str(host_path.parent),
            "workspace": str(host_path),
            "result": str(result_path),
        }, ensure_ascii=True), encoding="utf-8")
        return [host_env.resolve_arcgis_python(), "-c", _SCHEMA_PY2, str(job_path)]

    proc, _facts = host_env.run_arcpy(make_argv, timeout=60,
                                      phase='read_or_staging', ascii_temp=True)
    result_path = holder.get("result")
    if proc.returncode != 0 or result_path is None or not result_path.is_file():
        raise OSError("schema worker failed")
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    if not payload.get("ok"):
        raise OSError("schema worker rejected the workspace")
    objects = [{"name": str(item.get("name")), "fields": list(item.get("fields") or [])}
               for item in payload.get("objects") or []]
    objects.sort(key=lambda item: item["name"])
    # 无故障且已读完本次结果, 回收自建的尝试目录; 失败路径保留现场。
    shutil.rmtree(str(holder["attempt"]), ignore_errors=True)
    return objects


def _schema_mdb(host_path):
    workdir = Path(tempfile.mkdtemp(prefix="cungui_schema_"))
    try:
        tables = host_env.ace_columns(str(host_path), workdir)
    finally:
        shutil.rmtree(str(workdir), ignore_errors=True)
    # Personal GDB 的要素类会附带 * _Shape_Index 内部表; 只回业务对象。
    return [{"name": name, "fields": sorted(columns)}
            for name, columns in sorted(tables.items())
            if not name.casefold().endswith("_shape_index")]


def cmd_inspect_schema(args):
    """只读枚举库结构: 只输出根对象名与字段名, 不启动工作流、不取属性值。"""
    try:
        host_path = Path(str(host_env.as_host_path(args.path)))
    except host_env.Blocked:
        print("cungui workspace inspect-schema: 需要存在的 .gdb 目录或 .mdb 文件的绝对路径",
              file=sys.stderr)
        return 2
    suffix = host_path.suffix.casefold()
    if not host_path.is_absolute() or suffix not in (".gdb", ".mdb"):
        print("cungui workspace inspect-schema: 需要存在的 .gdb 目录或 .mdb 文件的绝对路径",
              file=sys.stderr)
        return 2
    if suffix == ".gdb" and not host_path.is_dir():
        print("cungui workspace inspect-schema: 需要存在的 .gdb 目录或 .mdb 文件的绝对路径",
              file=sys.stderr)
        return 2
    if suffix == ".mdb" and not host_path.is_file():
        print("cungui workspace inspect-schema: 需要存在的 .gdb 目录或 .mdb 文件的绝对路径",
              file=sys.stderr)
        return 2
    try:
        objects = _schema_gdb(host_path) if suffix == ".gdb" else _schema_mdb(host_path)
    except Exception:  # noqa: BLE001 - 后端异常只给固定提示, 不回显宿主内容
        print("cungui workspace inspect-schema: 无法读取库结构，请检查宿主环境与库访问权限",
              file=sys.stderr)
        return 3
    print(json.dumps({"format": suffix[1:], "objects": objects},
                     ensure_ascii=False, indent=2))
    return 0


def build_parser():
    parser = _WorkspaceParser(
        prog="cungui workspace",
        description="工作区初始化、版本兼容校验、库结构只读探查与《项目状态.md》生成",
        allow_abbrev=False,
        epilog='示例:\n'
               '  cungui workspace status --workspace "<工作区根>" --expect-version "<期望版本号>"',
    )
    sub = parser.add_subparsers(dest="action",
                                metavar="{status,init,state-init,inspect-schema}")
    sub.required = True

    p_status = sub.add_parser(
        "status",
        prog="cungui workspace status",
        help="只读检查工作区、工具包与模板状态；可选校验期望版本兼容性",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n  cungui workspace status --workspace "<工作区根>" --expect-version "<期望版本号>"',
    )
    p_status.add_argument("--workspace", help="工作区根目录（Windows 绝对路径，缺省为工具包父目录）")
    p_status.add_argument("--expect-version", default=None,
                          help="期望的工具包版本号（MAJOR.MINOR.PATCH，用于校验当前激活助手与工具包版本兼容性）")
    p_status.set_defaults(handler=cmd_status)

    p_init = sub.add_parser(
        "init",
        prog="cungui workspace init",
        help="幂等建立 <工作区根>\\villages 目录（不含 Skill 安装）",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n  cungui workspace init --workspace "<工作区绝对路径>"',
    )
    p_init.add_argument("--workspace", help="工作区根目录（Windows 绝对路径，缺省为工具包父目录）")
    p_init.set_defaults(handler=cmd_init)

    p_state = sub.add_parser(
        "state-init",
        prog="cungui workspace state-init",
        help="按模板生成 <根>\\villages\\<12位码>_<村名>\\项目状态.md",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n'
               '  cungui workspace state-init --workspace "<工作区绝对路径>" '
               '--village-code "<12位行政区划代码>" --village-name "<村名>" --project-type NORMAL',
    )
    p_state.add_argument("--village-code", required=True, help="12 位行政区代码（保留前导零）")
    p_state.add_argument("--village-name", required=True, help="村庄名称（非空且不含路径分隔符）")
    p_state.add_argument("--project-type", required=True, choices=("NORMAL", "UPDATE"), help="项目类型")
    p_state.add_argument("--project-title", help="项目图名")
    p_state.add_argument("--compiler", help="编制单位")
    p_state.add_argument("--current-population", help="现状人口（人）")
    p_state.add_argument("--planned-population", help="规划人口（人）")
    p_state.add_argument("--maintenance-month", help="动态维护年月（仅 UPDATE 有效）")
    p_state.add_argument("--external-root", help="外部项目根目录（Windows 绝对路径）")
    p_state.add_argument("--delivery-parent", help="正式送检父目录（Windows 绝对路径）")
    p_state.add_argument("--workspace", help="工作区根目录（Windows 绝对路径，缺省为工具包父目录）")
    p_state.add_argument("--force", action="store_true",
                        help="经用户当次明确同意后覆盖已存在的《项目状态.md》")
    p_state.set_defaults(handler=cmd_state_init)

    p_schema = sub.add_parser(
        "inspect-schema",
        prog="cungui workspace inspect-schema",
        help="只读枚举 .gdb/.mdb 的根对象名与字段名（只出结构名，不取值）",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n  cungui workspace inspect-schema --path "<库.gdb 或 库.mdb>"',
    )
    # 新动作走普通 argparse 错误出口（缺参/未知选项: stderr 用法 + 退 2 + stdout 空）。
    p_schema.error = argparse.ArgumentParser.error.__get__(p_schema, argparse.ArgumentParser)
    p_schema.add_argument("--path", required=True,
                          help=".gdb 目录或 .mdb 文件的 Windows 绝对路径")
    p_schema.set_defaults(handler=cmd_inspect_schema)

    return parser


def main(argv=None):
    host_env.use_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
