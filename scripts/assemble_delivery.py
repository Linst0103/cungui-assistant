#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Delivery-skeleton assembler driven by 成果目录规范.

Fixes a twice-done manual operation: build the delivery root (named from the
成果目录规范 template) with its six subdirectories (1.规划文本 .. 6.阳光系统公开
材料文件), copy the two script-produced MDB libraries (T16 spatial database,
T18 planning tables) into 3/4 under their rule names, then re-read the result
and check it against 成果目录规范.

Public entry: one script, three mutually exclusive modes (`cungui assemble`).
  --from-template <母版根>      只克隆母版到同名新根, 本轮两库与终检都不做;
                                母版根名必须与 成果目录规范 的规则根名一字不差.
  --table-mdb + --database-mdb  首次组装 (新根, 或已有预置 1./2./5./6. 与空
                                3./4. 的根) 或加 --replace 整对更新两库.
  --check-only                  对现有根做 成果目录规范 全目录只读终检: 不建根、
                                不拷库、不备份、不改写任何成员.
公共入口只接受 NORMAL/UPDATE 两档; 维护年月由 --maint-date YYYY-MM 在入口转
成 `YYYY年MM月`, NORMAL 不接维护时间.

Deliberately NOT done here by design:
- Manual materials are never generated: the M items of folders 1/2/5/6 are
  printed as 待人工补做 and the resulting 1101 errors are by design. O items
  (LDB/CGCG/PDF/...) are not created either.
- The MDB files are copied byte-for-byte; the script never reads their
  contents, so the ArcPy/ACE pathway is not involved.  A --replace opens the
  existing library for writing to stream the new bytes over it - that is an
  open, not a parse, and it is what makes an occupied library fail early.

--replace is selective: only the two script-produced MDBs are backed up (to
a sibling backup directory, outside the delivery root so nothing extra can
trip check 1101) and replaced; human materials in folders 1/2/5/6 are never
touched, and rule-external files there are reported, not removed. Extra
files inside folders 3/4 are a hard failure both before and after assembly -
that is the trap that actually hit 1101 once. Replaceable files are matched
by the folder's own 成果目录规范 rows (extension case-insensitive), so the
existing libraries may carry any casing; a --replace writes over the file it
found, so the delivered library keeps that file's name (casing included) -
the rule matching itself is case-insensitive by design.

Exit codes: 0 ok (two libraries written, or the read-only check found a complete
package); 2 preflight failure (nothing written, including the duplicate-library
and unrecognizable --replace states) **or** a 成果目录规范 structural error after a
successful write, **or** the read-only check found missing items; 3 failure
during assembly, scanning or writing the evidence report. A --replace backs both libraries up
into a sibling backup directory first, then writes the new library over the
existing file in place, under its own name: an occupied library fails when
the target is opened for writing, which is before a byte of it is truncated,
so the run stops with the old libraries intact; a write failure with the
first library already overwritten restores it from its backup copy. A
restore that itself fails is never silently glossed over: the
manual-handling section names the library (now holding the new version) and
the backup copy to restore it from. The backup directory and subdirectories
that were created are reported, never removed.

The replace deliberately never renames a library away or deletes one: that
"original name disappears, a new file takes its place, the old copy is
deleted" sequence is what a file encryptor does, and common endpoint
ransomware-protection software can flag and block it during automated runs.
An in-place overwrite is the
operation the user performs by hand (copy a backup, then write over the
original) and was never blocked.  See
the delivery assembly in-place replacement contract.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
CLI_DIR = os.path.join(REPO_ROOT, "cli")
if CLI_DIR not in sys.path:
    sys.path.insert(0, CLI_DIR)

import assemble_from_template as template_clone
import path_options
import r06_rules
import result_block
from r06_rules import RuleError

EXIT_OK = 0
EXIT_PRECONDITION = 2

TABLE_TEMPLATE = "规划表格"
DATABASE_TEMPLATE = "村庄规划数据库"

#: 脱敏缺件清单与公开结果信封的落点 `<report_dir>/_agent/`（未传 --report-dir 时零写入）。
AGENT_DIR_NAME = "_agent"
#: 本次运行目录: 给了合法 `--report-dir` 时置位, 否则保持 None（未传时零新增写）。
RUN_DIR = {"path": None}


class AssemblyFailed(OSError):
    """build 的任一失败路径（替换采用原地覆盖策略）。

    message 给终端；manual 是必须由人工处理的条目（每条写明路径与动作，
    如未能从备份恢复的库）；kept 是本次运行创建且保留的路径
    （备份目录、新建子目录）。已从备份恢复的旧库与半成品不会出现在任何
    一份里——旧提示把整个 progress 列成"可能已创建"，会让用户把恢复原名
    的旧库当半成品误删。
    """

    def __init__(self, message, manual=None, kept=None, written="unknown"):
        OSError.__init__(self, message)
        self.message = message
        self.manual = list(manual or [])
        self.kept = list(kept or [])
        self.written = written


def _restore_and_verify(items, manual, current_failed=None):
    """按写前哈希核验受影响库，并按备份写回；恢复后再读一次核对写前哈希。

    items 为 (target, saved, pre_hash) 列表。若当前失败库磁盘文件根本未动且
    实测哈希仍等于 pre_hash（如只读拦截 open("wb")），不误列入 manual；只要
    文件缺失、无法读取或写回后哈希不等于 pre_hash，一律列入 manual 并写明
    待恢复库路径、实际备份路径与不可继续使用范围。
    """
    for target, saved, pre_hash in items:
        if target == current_failed:
            try:
                if os.path.isfile(target) and _sha256(target) == pre_hash:
                    continue
            except OSError:
                pass
        restore_err = None
        try:
            shutil.copyfile(saved, target)
            restored_hash = _sha256(target)
        except OSError as exc:
            restore_err = str(exc)
            restored_hash = None
        if restore_err is not None:
            manual.append(
                "库已被本次运行影响且未能从备份恢复：%s（%s）；"
                "实际备份在 %s，受影响交付包不可继续用于送检或只读终检"
                % (target, restore_err, saved))
        elif restored_hash != pre_hash:
            manual.append(
                "库恢复后写前哈希核验未通过：%s（恢复状态无法证实为写前版本）；"
                "实际备份在 %s，受影响交付包不可继续用于送检或只读终检"
                % (target, saved))


def _overwrite_in_place(source, target):
    """把 source 的字节写进已存在的 target：同名、原地，不改名也不删除。

    先开来源、再开目标，顺序是有意的：来源不可读时目标一个字节都没动；库被
    占用（Access/ACE 打开着）时打开目标就失败，同样在截断之前停下——这正是
    旧设计用"旧库改名失败"换来的那条保证。写完 fsync，交付库不会停在页缓存
    里等着被断电吃掉。
    """
    with open(source, "rb") as src, open(target, "wb") as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
        dst.flush()
        os.fsync(dst.fileno())


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_fragment(value, what):
    """A name fragment becomes part of a directory name; keep it harmless."""
    if not value:
        return "%s 为空" % what
    for bad in ("/", "\\", os.sep, ".."):
        if bad in value:
            return "%s 含非法路径字符 %r" % (what, bad)
    return None


def _mdb_rules(prof):
    """The two M .MDB file rows (planning tables, spatial database)."""
    rules = []
    for template in (TABLE_TEMPLATE, DATABASE_TEMPLATE):
        hits = [f for f in prof.files
                if f.necessity == "M" and f.name_template == template
                and f.extensions == frozenset((".MDB",))]
        if len(hits) != 1:
            raise RuleError(
                "%s 档应恰有 1 行 M 必备、单扩展名 .MDB 且名称为 %r 的文件行，"
                "实得 %d 行" % (prof.profile, template, len(hits)))
        rules.append(hits[0])
    return rules[0], rules[1]


def _mdb_target_path(prof, rule, root_path):
    name = r06_rules.single_extension_name(rule)
    return os.path.join(root_path, *prof.folder_relpath(rule.parent_code),
                        name)


def _existing_library_file(prof, rule, root_path, xzqdm, xzqmc):
    """The actual file in this folder matching the library rule (extension
    case-insensitive), or None. Never assume the name's casing matches the
    template."""
    matches = _matching_library_files(prof, rule, root_path, xzqdm, xzqmc)
    return matches[0] if matches else None


def _matching_library_files(prof, rule, root_path, xzqdm, xzqmc):
    """Every file in this folder matching the library rule (extension
    case-insensitive), sorted by name."""
    folder_path = os.path.join(root_path, *prof.folder_relpath(rule.parent_code))
    if not os.path.isdir(folder_path):
        return []
    return [os.path.join(folder_path, name)
            for name in sorted(os.listdir(folder_path))
            if os.path.isfile(os.path.join(folder_path, name))
            and r06_rules.file_matches(rule, name, xzqdm, xzqmc)]


def preflight(args):
    """Check every precondition; return (state, problems).

    state is None unless all preconditions hold - nothing may be written
    before that.
    """
    problems = []
    prof = None
    try:
        prof = r06_rules.load_profile(args.profile)
    except RuleError as exc:
        problems.append("成果目录规范无法加载: %s" % exc)

    root_name = None
    if prof is not None:
        try:
            root_name = r06_rules.root_display_name(
                prof, args.xzqdm, args.xzqmc, args.root_name,
                args.maintenance_time)
        except RuleError as exc:
            problems.append(str(exc))

    for value, what in ((args.xzqdm, "--xzqdm"), (args.xzqmc, "--xzqmc"),
                        (args.root_name, "--root-name"),
                        (args.maintenance_time, "--maintenance-time")):
        if value is None:
            continue
        problem = _safe_fragment(value, what)
        if problem:
            problems.append(problem)

    if not os.path.isdir(args.target):
        problems.append("目标父目录不存在: %s" % args.target)

    sources = []
    for path, what in ((args.table_mdb, "--table-mdb"),
                       (args.database_mdb, "--database-mdb")):
        if not os.path.isfile(path):
            problems.append("%s 不存在或不是文件: %s" % (what, path))
            continue
        try:
            with open(path, "rb") as stream:
                stream.read(1)
        except OSError as exc:
            problems.append("%s 不可读: %s (%s)" % (what, path, exc))
            continue
        sources.append(path)

    if problems:
        return None, problems

    root_path = os.path.join(args.target, root_name)
    expected_root = os.path.join(os.path.realpath(args.target), root_name)
    if path_options.real_path_key(root_path) != os.path.normcase(expected_root):
        return None, ["交付根目录经联接指向另一位置，拒绝写入: %s" % root_path]
    _, report_problems = ensure_report_dir(args, root_path)
    problems.extend(report_problems)

    if os.path.exists(root_path):
        if not args.replace:
            # 首次写入允许落在**已预置**的根上 (设计人员先备好 1./2./5./6. 与空
            # 3./4.); 前提由 _preset_root_problems 判, 这里只放行。
            if not getattr(args, "preset_root", False):
                problems.append("交付根目录已存在: %s（如需选择性替换请加 --replace）"
                                % root_path)
        else:
            try:
                problems.extend(_replace_state_problems(prof, root_path,
                                                        args.xzqdm, args.xzqmc))
            except RuleError as exc:
                # 成果目录规范档位本身不合预期 (两库行缺失等) 也是前提失败
                problems.append(str(exc))
    elif args.replace:
        problems.append("--replace 仅用于更新已存在的交付包，交付根目录不存在: %s"
                        % root_path)

    if prof is not None and len(sources) == 2:
        try:
            table_rule, db_rule = _mdb_rules(prof)
        except RuleError:
            table_rule = db_rule = None
        if table_rule is not None and db_rule is not None:
            targets = []
            for rule in (table_rule, db_rule):
                if args.replace and os.path.isdir(root_path):
                    tgt = (_existing_library_file(prof, rule, root_path,
                                                  args.xzqdm, args.xzqmc)
                           or _mdb_target_path(prof, rule, root_path))
                else:
                    tgt = _mdb_target_path(prof, rule, root_path)
                expected_parent = os.path.join(
                    expected_root, *prof.folder_relpath(rule.parent_code))
                if os.path.dirname(path_options.real_path_key(tgt)) != os.path.normcase(expected_parent):
                    problems.append("包内库的实际写目标不在对应标准目录，拒绝写入: %s" % tgt)
                targets.append(tgt)
            for src_path, what in ((args.table_mdb, "--table-mdb"),
                                   (args.database_mdb, "--database-mdb")):
                src_key = path_options.real_path_key(src_path)
                for tgt in targets:
                    if tgt and src_key == path_options.real_path_key(tgt):
                        problems.append(
                            "%s 与包内实际写目标同址，拒绝原地截断: %s"
                            % (what, tgt))

    if problems:
        return None, problems
    return (prof, root_name, root_path), []


def _replace_state_problems(prof, root_path, xzqdm, xzqmc):
    """--replace only proceeds on a recognizable replaceable state."""
    problems = []
    if not os.path.isdir(root_path):
        return ["--replace 的目标不是目录: %s" % root_path]
    table_rule, db_rule = _mdb_rules(prof)
    for rule in (table_rule, db_rule):
        folder_rel = prof.folder_relpath(rule.parent_code)
        folder_path = os.path.join(root_path, *folder_rel)
        if not os.path.isdir(folder_path):
            problems.append("--replace 要求 %s 目录已存在，实未找到"
                            % "/".join(folder_rel))
            continue
        for name in sorted(os.listdir(folder_path)):
            member = os.path.join(folder_path, name)
            if not os.path.isfile(member):
                problems.append("两库目录内出现子目录，拒绝替换: %s"
                                % os.path.join(*folder_rel, name))
                continue
            # 规则内文件不阻止替换 (any_match, 扩展名不区分大小写);
            # 只有规则外文件和子目录才阻止
            if not r06_rules.any_match(prof.files_in(rule.parent_code),
                                       name, xzqdm, xzqmc):
                problems.append(
                    "两库目录 %s 内存在规则外文件 %s，拒绝替换（请先人工处理）"
                    % ("/".join(folder_rel), name))
        # 同一个库在目录中存在两份匹配文件 (如 x.mdb 与 x.MDB) 时
        # 无法唯一确定替换对象, 作为前提失败退出 2, 不写任何东西
        matches = _matching_library_files(prof, rule, root_path, xzqdm, xzqmc)
        if len(matches) > 1:
            problems.append(
                "同一库存在多份（%s 目录内 %d 个文件与 %s.MDB 的规则匹配, "
                "扩展名不区分大小写）: %s；拒绝替换，请先人工清理"
                % ("/".join(folder_rel), len(matches), rule.name_template,
                   ", ".join(sorted(os.path.basename(m) for m in matches))))
            continue
        if not matches:
            problems.append(
                "--replace 要求 %s 目录内已有本次要替换的旧库（%s.MDB, 名称不拘大"
                "小写），实未找到" % ("/".join(folder_rel), rule.name_template))
    return problems


def build(prof, root_path, args, table_rule, db_rule, progress=None, stats=None):
    """Create the skeleton and copy the two libraries. Returns backup path.

    2026-10-19 (AV-safe replace): a --replace copies changed old libraries into
    the sibling backup directory first, then writes the new library's bytes over
    the existing file in place under its own name. Nothing is renamed away or
    deleted. Prior to backing up, SHA-256 hashes are compared so unchanged
    libraries are neither backed up nor rewritten; if neither library changed,
    returns None without touching disk.
    """
    progress = [] if progress is None else progress
    backup_path = None
    created_dirs = []  # 本次运行创建并保留的子目录
    manual = []        # 需人工处理的条目 (随 AssemblyFailed 上抛)
    # 预置目录 (1./2./5./6. 已备好、3./4. 还空) 走**首次写入**, 不是替换: 判据是
    # 两库实例在不在, 而不是根目录在不在 (根在、库不在 = 只补两库)。
    replacing = os.path.isdir(root_path) and not getattr(args, "preset_root", False)
    plan = []          # (旧库实际路径, 新库来源, 备份副本路径, 写前哈希)
    if replacing:
        changed = []   # (旧库实际路径, 新库来源, 写前哈希, rule)
        expected_hashes = {}
        for rule, source in ((table_rule, args.table_mdb),
                             (db_rule, args.database_mdb)):
            existing = _existing_library_file(prof, rule, root_path,
                                              args.xzqdm, args.xzqmc)
            if existing is None:  # preflight 已确认; 防御
                raise AssemblyFailed("旧库不存在, 无法备份: %s"
                                     % _mdb_target_path(prof, rule, root_path),
                                     written="no")
            try:
                pre_hash = _sha256(existing)
                src_hash = _sha256(source)
            except OSError as exc:
                raise AssemblyFailed(
                    "旧库读取失败（库可能正被占用，尚未改写任何库）: %s" % exc,
                    written="no")
            expected_hashes[existing] = src_hash
            if pre_hash != src_hash:
                changed.append((existing, source, pre_hash, rule))

        if not changed:
            if stats is not None:
                stats["written_targets"] = []
            return None

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = os.path.join(os.path.dirname(root_path),
                            os.path.basename(root_path)
                            + ".backup-" + stamp)
        backup_path = base
        counter = 1
        while os.path.exists(backup_path):  # 同秒多次替换: 追加序号
            counter += 1
            backup_path = "%s-%d" % (base, counter)
        os.makedirs(backup_path)
        progress.append(backup_path)
        for existing, source, pre_hash, rule in changed:
            saved = os.path.join(
                backup_path, *prof.folder_relpath(rule.parent_code),
                os.path.basename(existing))
            os.makedirs(os.path.dirname(saved), exist_ok=True)
            try:
                shutil.copy2(existing, saved)
                if _sha256(saved) != pre_hash:
                    raise OSError("备份与写前哈希不符: %s" % saved)
            except OSError as exc:
                raise AssemblyFailed(
                    "旧库备份失败（库可能正被占用，尚未改写任何库）: %s" % exc,
                    kept=[backup_path], written="no")
            plan.append((existing, source, saved, pre_hash))

    for folder in prof.folders:
        path = os.path.join(root_path, *prof.folder_relpath(folder.code))
        if not os.path.isdir(path):
            os.makedirs(path)
            created_dirs.append(path)
            progress.append(path)

    if replacing:
        # 只对有变动的库执行原地覆盖。任一覆盖或写后核验失败，按写前哈希核验恢复
        # 所有受影响成员（含流式中途截断的当前库）；无法证实恢复时精确报待恢复
        # 路径、实际备份与不可继续使用范围。
        affected = []   # (target, saved, pre_hash), 含已开始覆写的库
        for target, source, saved, pre_hash in plan:
            if not os.path.isfile(target):
                _restore_and_verify(affected, manual)
                manual.append("缺失库待恢复：%s；实际备份在 %s，受影响交付包不可继续使用"
                              % (target, saved))
                raise AssemblyFailed(
                    "旧库在覆盖写入前消失, 无法替换: %s" % target,
                    manual=manual, kept=[backup_path] + created_dirs)
            progress.append(target)
            affected.append((target, saved, pre_hash))
            try:
                _overwrite_in_place(source, target)
            except OSError as exc:
                _restore_and_verify(affected, manual, current_failed=target)
                if manual:
                    raise AssemblyFailed(
                        "旧库覆盖写入失败（库可能正被占用）: %s；受影响"
                        "库未能证实已从备份恢复，不可继续使用，见需人工处理项" % exc,
                        manual=manual, kept=[backup_path] + created_dirs)
                raise AssemblyFailed(
                    "旧库覆盖写入失败（库可能正被占用）: %s；已受影响的库已从备份"
                    "恢复为旧版内容（已按写前哈希核验），备份目录保留: %s"
                    % (exc, backup_path),
                    manual=manual, kept=[backup_path] + created_dirs,
                    written="no")
        mismatched = []
        for target, src_hash in expected_hashes.items():
            try:
                actual_hash = _sha256(target)
            except OSError:
                actual_hash = None
            if actual_hash != src_hash:
                mismatched.append(target)
        if mismatched:
            _restore_and_verify(affected, manual)
            written_targets = {target for target, _, _ in affected}
            for target in mismatched:
                if target not in written_targets:
                    manual.append("未改写库的现状也未能确认：%s（本轮无该库备份）" % target)
            if manual:
                raise AssemblyFailed(
                    "写后来源哈希核验不符（%s），且恢复未能证实为写前版本（"
                    "受影响交付包不可继续使用）" % ", ".join(mismatched),
                    manual=manual, kept=[backup_path] + created_dirs)
            raise AssemblyFailed(
                "写后来源哈希核验不符（%s），已按写前哈希核验从备份恢复所有"
                "受影响库为旧版，备份目录保留: %s"
                % (", ".join(mismatched), backup_path),
                manual=manual, kept=[backup_path] + created_dirs, written="no")
        if stats is not None:
            stats["written_targets"] = [t for t, *_ in plan]
    else:
        copied = []      # 本次复制出的新库路径
        copied_hashes = []
        try:
            for rule, source in ((table_rule, args.table_mdb),
                                 (db_rule, args.database_mdb)):
                target = _mdb_target_path(prof, rule, root_path)
                progress.append(target)
                # 复制失败也可能留下半成品: 目标先行登记, 回滚时一并清除
                copied.append(target)
                src_hash = _sha256(source)
                shutil.copyfile(source, target)
                copied_hashes.append((target, src_hash))
            for target, src_hash in copied_hashes:
                if _sha256(target) != src_hash:
                    raise OSError("写后来源哈希核验不符: %s" % target)
        except OSError as exc:
            # 任一复制或写后核验失败: 删除本次已复制的新文件 (它们是本次运行创建的)
            for target in copied:
                try:
                    os.remove(target)
                except FileNotFoundError:
                    pass
                except OSError:
                    manual.append("半成品新库未删除：%s（不可继续使用）" % target)
            if manual:
                raise AssemblyFailed(
                    "新库复制失败（%s），部分半成品未清除，见需人工处理项" % exc,
                    manual=manual, kept=[backup_path] + created_dirs)
            raise AssemblyFailed(
                "新库复制失败（%s），已删除本次复制的新库" % exc,
                manual=manual, kept=[backup_path] + created_dirs, written="no")
        if stats is not None:
            stats["written_targets"] = list(copied)
    return backup_path


def scan_root(prof, root_path, table_rule, db_rule, xzqdm, xzqmc):
    """按成果目录规范全目录扫描一个既有交付根; 结构硬错、缺件、提醒分列。

    返回 {"hard": [...], "missing": [...], "lines": [...], "ready": n,
    "reminders": n}。`missing` 每条都带档位、规则行编号、相对子目录与名称/后缀
    要求, 调用方直接转述缺什么, 不用去读私有报告。只有目录与文件完整度, 不声称
    来源字节一致 (那要 --replace 才有的核对)。
    """
    scan = {"hard": [], "missing": [], "lines": [], "ready": 0, "reminders": 0}
    mdb_folder_codes = {table_rule.parent_code, db_rule.parent_code}

    # 1. Directory structure, line by line against the chosen profile.
    expected_dirs = {prof.folder_relpath(f.code) for f in prof.folders}
    actual_dirs = set()
    for dirpath, _dirnames, _filenames in os.walk(root_path):
        rel = os.path.relpath(dirpath, root_path)
        if rel != ".":
            actual_dirs.add(tuple(rel.split(os.sep)))
    for rel in sorted(expected_dirs):
        if rel not in actual_dirs:
            scan["hard"].append("目录缺失: %s" % "/".join(rel))
    for rel in sorted(actual_dirs - expected_dirs):
        scan["hard"].append("规则外目录: %s" % "/".join(rel))
    # 成果目录规范 has no file rows under the root itself; a stray file there
    # would hit check 1101 just the same.
    for name in sorted(os.listdir(root_path)):
        if os.path.isfile(os.path.join(root_path, name)):
            scan["hard"].append("交付根目录下的规则外文件: %s" % name)

    # 2. Folders 3/4: bidirectional check - no rule-external files at all
    #    (they have no *_99 wildcard line; extras there hit check 1101).
    for folder in prof.folders:
        if folder.code not in mdb_folder_codes:
            continue
        folder_path = os.path.join(root_path,
                                   *prof.folder_relpath(folder.code))
        if not os.path.isdir(folder_path):
            continue          # 已在目录缺失里报过
        # 只算文件: 同名子目录 (如 `1.规划文本\管控规则.PDF\`) 不是"已就位
        # 文件", 走 os.listdir 全量会把目录当成员, 让缺件凭空消失。
        file_names = [n for n in sorted(os.listdir(folder_path))
                      if os.path.isfile(os.path.join(folder_path, n))]
        for name in file_names:
            if not r06_rules.any_match(prof.files_in(folder.code), name,
                                       xzqdm, xzqmc):
                scan["hard"].append(
                    "两库目录 %s 内有规则外文件: %s"
                    % ("/".join(prof.folder_relpath(folder.code)), name))

    # 3. Every folder's M items (missing ones are the expected product of a
    #    first assembly, never a structural error). Rule-external files are
    #    reminders (without touching them) only in folders 1/2/5/6.
    for folder in prof.folders:
        rel = "/".join(prof.folder_relpath(folder.code))
        folder_path = os.path.join(root_path, *prof.folder_relpath(folder.code))
        file_names = [n for n in sorted(os.listdir(folder_path))
                      if os.path.isfile(os.path.join(folder_path, n))] \
            if os.path.isdir(folder_path) else []
        for rule in prof.files_in(folder.code):
            if rule.necessity != "M":
                continue
            hit = next((n for n in file_names
                        if r06_rules.file_matches(rule, n, xzqdm, xzqmc)),
                       None)
            if hit:
                scan["ready"] += 1
                scan["lines"].append("[已就绪] %s: %s（匹配文件 %s）"
                                     % (rel, rule.name_template, hit))
            else:
                scan["missing"].append({
                    "profile": prof.profile,
                    "rule_code": rule.code,
                    "folder": rel,
                    "name_template": rule.name_template,
                    "extensions": sorted(rule.extensions),
                })
                scan["lines"].append("[待人工补做] %s: %s"
                                     % (rel, rule.name_template))
        if folder.code in mdb_folder_codes:
            continue
        for name in file_names:
            if not r06_rules.any_match(prof.files_in(folder.code), name,
                                       xzqdm, xzqmc):
                scan["reminders"] += 1
                scan["lines"].append("[提醒] %s 中存在规则外文件（未改动）: %s"
                                     % (rel, name))
    return scan


# ------------------------------------------------------------------ 公共入口 --

def maint_date_cn(text):
    """`YYYY-MM` -> `YYYY年MM月` (成果目录规范的 UPDATE 根名与图框外标注口径)。

    月份一律补零成两位: 图面标注由 `export_maps.format_maint_date` 拼成
    `YYYY年MM月`, 包根名必须逐字等于那个串, 否则 2026-01 会变成 `2026年1月`
    与图上的 `2026年01月` 对不上。格式不对就抛 ValueError, 不猜一个月份替用户交件。
    """
    match = re.fullmatch(r"\s*(\d{4})-(\d{2})\s*", text or "")
    if not match:
        raise ValueError("--maint-date 须写成 YYYY-MM（如 2026-12），实得 %r"
                         % text)
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        raise ValueError("--maint-date 的月份须在 01~12 之间，实得 %r" % text)
    return "%04d年%02d月" % (year, month)


def resolve_mode(args):
    """三个模式 (克隆 / 两库写入 / 只读终检) 只能选一个; 返回 (模式, 问题)。"""
    problems = []
    clone = bool(args.from_template)
    check = bool(args.check_only)
    table = bool(args.table_mdb)
    database = bool(args.database_mdb)
    sources = table or database
    chosen = [name for name, flag in (("clone", clone), ("check", check),
                                      ("write", sources)) if flag]
    if len(chosen) > 1:
        problems.append("克隆 (--from-template)、两库写入 (--table-mdb/"
                        "--database-mdb) 与只读终检 (--check-only) 只能选一个；"
                        "本次同时给了: %s" % "、".join(chosen))
        return None, problems
    if not chosen:
        problems.append("未指定要做哪一种组装：--from-template <母版根>、"
                        "--table-mdb + --database-mdb，或 --check-only")
        return None, problems
    mode = chosen[0]
    if mode == "write" and not (table and database):
        problems.append("首次组装/替换需要同时给 --table-mdb 与 --database-mdb")
    if mode != "write" and args.replace:
        problems.append("--replace 只用于两库写入模式")
    return mode, problems


def ensure_report_dir(args, root_path):
    """包外证据目录: 不许落在被检查/被组装的包内、其他已知送检包或工具包自身目录里。

    合法且给了 `--report-dir` 时同时置位 RUN_DIR: 公开结果信封落
    `<report_dir>/_agent/result.json`; 未传或被拒时保持 None（严格零新增写）。
    """
    problems = []
    if not args.report_dir:
        RUN_DIR["path"] = None
        return None, problems
    report_dir = os.path.abspath(args.report_dir)
    if path_options.inside_real(report_dir, root_path):
        problems.append("--report-dir 不得落在被组装的交付包内: %s" % report_dir)
    if path_options.inside_real(report_dir, REPO_ROOT):
        problems.append("--report-dir 必须在工具包目录之外: %s" % report_dir)
    else:
        reason = path_options.find_protected_write_reason(report_dir, REPO_ROOT)
        if reason is not None and not problems:
            _kind, _target, desc = reason
            problems.append("--report-dir 不得落在%s内: %s" % (desc, report_dir))
    RUN_DIR["path"] = report_dir if not problems else None
    return report_dir, problems


def write_detail(args, root_path, payload):
    """把缺件/结构清单写到包外 `--report-dir` 的 `_agent/`; 返回 (路径或 None, 问题或 None)。"""
    report_dir, problems = ensure_report_dir(args, root_path)
    if problems:
        return None, problems[0]
    if report_dir is None:
        return None, None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    agent_dir = os.path.join(report_dir, AGENT_DIR_NAME)
    path = os.path.join(agent_dir, "assemble-%s.json" % stamp)
    try:
        os.makedirs(agent_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=1)
    except OSError as exc:
        return None, ("--report-dir 写入失败 (%s): %s"
                      % (type(exc).__name__, report_dir))
    return path, None


def emit_assemble(exit_code, code, summary, next_action, written="no",
                  delivery_root=None, delivery_complete=None, missing_count=None,
                  detail_json=None, backup="none", run_dir=None):
    """组装结果块: 只放状态、计数与路径, 明细在 detail_json。

    `backup` 恒定出现: 没备份写 `none` (读者不必猜"这条命令是不是不备份"),
    真备份了写备份目录的绝对路径。

    给了合法 `--report-dir` 时（RUN_DIR 已置位）公开信封先原子落盘
    `<report_dir>/_agent/result.json` 再打结果块; 未传 `--report-dir` 时严格零新增写。
    成功出口的信封写不成时按 `written` 改走执行失败出口（确认未写退 `3`,
    已写／状态未知退 `5`）。
    """
    extra = {"written": written}
    if delivery_root is not None:
        extra["delivery_root"] = str(delivery_root)
    if delivery_complete is not None:
        extra["delivery_complete"] = delivery_complete
    if missing_count is not None:
        extra["missing_count"] = int(missing_count)
    extra["backup"] = "none" if not backup else str(backup)
    if detail_json is not None:
        extra["detail_json"] = str(detail_json)
    extra[result_block.KEY_SUMMARY] = summary
    extra[result_block.KEY_NEXT_ACTION] = next_action
    effective_run_dir = run_dir if run_dir is not None else RUN_DIR["path"]
    actual = result_block.emit_with_fallback("assemble", exit_code, code,
                                             run_dir=effective_run_dir, **extra)
    if actual != exit_code:
        sys.exit(actual)


def compact_diagnostics(missing, hard_errors, reminders):
    """把全量诊断压成单行紧凑 JSON (CR/LF 由 json 转义), 供 next_action 后缀。"""
    payload = {
        "missing": list(missing or []),
        "hard_errors": [str(item) for item in (hard_errors or [])],
        "reminders": [str(item) for item in (reminders or [])],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _reminder_lines(scan):
    return [line for line in scan.get("lines") or [] if line.startswith("[提醒]")]


def with_diagnostics(next_action, missing, hard_errors, reminders):
    return "%s；完整定位：%s" % (
        next_action, compact_diagnostics(missing, hard_errors, reminders))


def preflight_exit(problems, delivery_root=None):
    """写前拒绝的统一出口: 全部原因单行打包进动作提示, 返回 2 (未写任何文件)。"""
    emit_assemble(
        2, result_block.CODE_PREFLIGHT,
        "组装前提不满足（%d 项），未创建/未改写任何文件" % len(problems),
        with_diagnostics("按动作提示逐条修前提后用同一命令重跑；没有文件被写入",
                         [], problems, []),
        delivery_root=delivery_root)
    return 2


def _public_scan_lines(scan):
    for line in scan["lines"]:
        print(line)


def run_check(args, prof, root_name, root_path):
    """`--check-only`: 只读终检。不建根、不拷库、不备份、不改写任何成员。

    `--report-dir` 选填: 只读终检本身不写包、不写库, 缺件清单已经逐条打到
    stdout; 为了"必须留证"而拒绝整轮只读检查, 是给手工能做完的事加门槛。
    """
    _, report_problems = ensure_report_dir(args, root_path)
    if report_problems:
        return preflight_exit(report_problems, delivery_root=root_path)
    if not os.path.isdir(root_path):
        return preflight_exit(["交付根目录不存在，无法只读终检: %s" % root_path],
                              delivery_root=root_path)
    try:
        table_rule, db_rule = _mdb_rules(prof)
    except RuleError as exc:
        return preflight_exit([str(exc)], delivery_root=root_path)
    scan = scan_root(prof, root_path, table_rule, db_rule, args.xzqdm, args.xzqmc)
    missing_count = len(scan["missing"])
    complete = missing_count == 0 and not scan["hard"]
    detail, problem = write_detail(args, root_path, {
        "command": "assemble",
        "mode": "check-only",
        "profile": prof.profile,
        "delivery_root": root_path,
        "delivery_complete": "yes" if complete else "no",
        "missing_count": missing_count,
        "missing": scan["missing"],
        "hard_errors": scan["hard"],
        "reminder_count": scan["reminders"],
    })
    if detail is not None:
        # 显式给了 --report-dir: 明细已落盘, 终端仍可逐项显示。
        _public_scan_lines(scan)
    if problem:
        print("[错误] %s" % problem, file=sys.stderr)
        emit_assemble(3, result_block.CODE_EXEC,
                      "只读终检完成但脱敏清单写盘失败，结论未能留证",
                      with_diagnostics(
                          "检查 --report-dir 写权限后重跑 cungui assemble --check-only",
                          scan["missing"], scan["hard"], _reminder_lines(scan)),
                      delivery_root=root_path, delivery_complete="no",
                      missing_count=missing_count)
        return 3
    print("[终检] 缺件 %d 项；结构硬错 %d 项" % (missing_count, len(scan["hard"])))
    print("[终检] 交付根目录: %s" % root_path)
    if complete:
        emit_assemble(0, result_block.CODE_NONE,
                      "成果目录规范 %s 档目录与文件完整度终检通过（%d 项 M 件就位）"
                      % (prof.profile, scan["ready"]),
                      "只读终检只证完整度，不证来源字节一致；"
                      "可继续人工核对盖章件与后续官方质检",
                      delivery_root=root_path, delivery_complete="yes",
                      missing_count=0, detail_json=detail)
        return 0
    first = scan["hard"][0] if scan["hard"] else (
        "%s: %s" % (scan["missing"][0]["folder"],
                    scan["missing"][0]["name_template"]) if missing_count else "")
    hint = ("按 detail_json 的 missing/hard_errors" if detail else
            "按动作提示里的完整定位清单")
    next_action = ("%s 补齐或纠正后重跑 cungui assemble --check-only；"
                   "缺件不得当作已完备" % hint)
    if detail is None:
        next_action = with_diagnostics(next_action, scan["missing"], scan["hard"],
                                       _reminder_lines(scan))
    emit_assemble(2, result_block.CODE_GATE,
                  "成果目录规范 %s 档终检未过：缺件 %d 项、结构硬错 %d 项（%s）"
                  % (prof.profile, missing_count, len(scan["hard"]), first),
                  next_action,
                  delivery_root=root_path, delivery_complete="no",
                  missing_count=missing_count, detail_json=detail)
    return 2


def run_clone(args, prof, root_name, root_path):
    """`--from-template`: 只克隆母版, 不写入本轮两库, 也不发终检完成结论。"""
    template = os.path.abspath(args.from_template)
    problems = []
    _, report_problems = ensure_report_dir(args, root_path)
    problems.extend(report_problems)
    if not os.path.isdir(template):
        problems.append("母版成果目录不存在或不是目录: %s" % template)
        return preflight_exit(problems, delivery_root=root_path)

    # 母版根名原字克隆: 显式档位/村/年月推导出来的规则根名必须与它一
    # 字不差, 否则是档位错配或年月不对, 写前拒绝 (不改母版、不另猜名字)。
    template_name = os.path.basename(template.rstrip("\\/"))
    if template_name != root_name:
        problems.append(
            "母版根名与成果目录规范 %s 档的规则根名不一致：母版为 %r，规则根名为 %r；"
            "请核对 --profile/--xzqdm/--xzqmc/--maint-date 后再克隆（不猜名字、"
            "不改母版）" % (prof.profile, template_name, root_name))
    if os.path.exists(root_path):
        problems.append("交付根目录已存在（不覆盖已有成果）: %s" % root_path)
    if (path_options.inside_real(root_path, template)
            or path_options.inside_real(template, root_path)):
        problems.append("交付根目录与母版路径重叠: %s / %s" % (root_path, template))
    if problems:
        return preflight_exit(problems, delivery_root=root_path)

    # 沿用的克隆与快照核对就是 assemble_from_template 里那一份, 不另写实现。
    state = {"template": template, "out_parent": os.path.dirname(root_path),
             "root_name": root_name, "root_path": root_path, "profile": prof,
             "xzqdm": args.xzqdm, "xzqmc": args.xzqmc, "replaced": {}}
    before_dirs, before_files, skipped = template_clone._snapshot(template)
    print("母版: %s" % template)
    print("交付: %s" % root_path)
    try:
        template_clone.assemble(state)
    except template_clone.AssemblyFailed as exc:
        kept = ["本次已创建且保留的路径: %s" % path for path in exc.kept or []]
        emit_assemble(5, result_block.CODE_EXEC,
                      "母版克隆失败，交付根目录可能只建了一半；母版未改动",
                      with_diagnostics("停止原克隆调用并严禁重试；按完整定位里的保留"
                                       "路径人工核清后重跑；不要当作克隆完成",
                                       [], [exc.message] + kept, []),
                      written="unknown", delivery_root=root_path)
        return 5
    except OSError as exc:
        emit_assemble(5, result_block.CODE_EXEC,
                      "母版克隆中断（%s），写入状态不明；母版未改动"
                      % type(exc).__name__,
                      with_diagnostics("停止原克隆调用并严禁重试，先核查交付根目录实际"
                                       "内容，再决定人工清理或重跑",
                                       [], [type(exc).__name__], []),
                      written="unknown", delivery_root=root_path)
        return 5

    problems, lines = template_clone._verify(state, before_dirs, before_files)
    if problems:
        emit_assemble(5, result_block.CODE_SELFCHECK,
                      "母版克隆完成但自检不通过（%d 项），交付目录不得当作可用"
                      % len(problems),
                      with_diagnostics("按完整定位的差异项核对克隆结果后再决定处置",
                                       [], problems, lines),
                      written="yes", delivery_root=root_path)
        return 5
    print("克隆完成: %d 个文件 / %d 个目录（跳过 %d 个过程目录）"
          % (len(before_files), len(before_dirs), len(skipped)))
    emit_assemble(0, result_block.CODE_NONE,
                  "已按母版克隆出交付目录（%d 个文件），本轮两库尚未写入、未做终检"
                  % len(before_files),
                  "先按成果目录规范分发图件，再用同一组装参数加 --table-mdb/"
                  "--database-mdb --replace 写入两库",
                  written="yes", delivery_root=root_path)
    return 0


def _preset_root_problems(prof, root_path, xzqdm, xzqmc):
    """已有预置目录的首次写入前提: 结构在、两库都还没有实例、3/4 无规则外文件。"""
    problems = []
    try:
        table_rule, db_rule = _mdb_rules(prof)
    except RuleError as exc:
        return [str(exc)]
    for folder in prof.folders:
        rel = prof.folder_relpath(folder.code)
        if not os.path.isdir(os.path.join(root_path, *rel)):
            problems.append("已有交付根缺成果目录规范 %s 档目录: %s"
                            % (prof.profile, "/".join(rel)))
    mdb_folder_codes = {table_rule.parent_code, db_rule.parent_code}
    for folder in prof.folders:
        if folder.code not in mdb_folder_codes:
            continue
        folder_path = os.path.join(root_path, *prof.folder_relpath(folder.code))
        if not os.path.isdir(folder_path):
            continue
        for name in sorted(os.listdir(folder_path)):
            if not r06_rules.any_match(prof.files_in(folder.code), name,
                                       xzqdm, xzqmc):
                problems.append(
                    "两库目录 %s 内存在规则外文件 %s，拒绝首次写入（请先人工处理）"
                    % ("/".join(prof.folder_relpath(folder.code)), name))
    for rule in (table_rule, db_rule):
        matches = _matching_library_files(prof, rule, root_path, xzqdm, xzqmc)
        if matches:
            problems.append(
                "交付根目录里已经有 %s 库实例（%s），首次写入不覆盖既有库；"
                "整对更新请改用 --replace"
                % (rule.name_template,
                   ", ".join(sorted(os.path.basename(m) for m in matches))))
    return problems


def _backup_from_kept(kept):
    """从失败现场里取出本轮真的建出来的备份目录 (交付根之外的 `.backup-*`)。

    失败时 `build()` 没有返回值, 但备份目录可能已经建好并写过旧库; 结果块若统一
    写 `backup: none`, 调用方就找不到可恢复的旧库——那是谎报现场。"""
    for path in kept or []:
        if not path:
            continue
        name = os.path.basename(str(path).rstrip("\\/"))
        if ".backup-" in name and os.path.isdir(str(path)):
            return path
    return None


def run_write(args, prof, root_name, root_path):
    """两库写入 (首次 / 预置目录首次 / --replace)。返回公共退出码。"""
    try:
        table_rule, db_rule = _mdb_rules(prof)
    except RuleError as exc:
        return preflight_exit([str(exc)], delivery_root=root_path)

    preset_root = bool(getattr(args, "preset_root", False))
    if preset_root:
        print("已有预置交付目录: %s（两库尚未写入，按标准名补写）" % root_path)

    progress = []
    backup_path = None
    build_stats = {}
    try:
        backup_path = build(prof, root_path, args, table_rule, db_rule,
                            progress, stats=build_stats)
    except AssemblyFailed as exc:
        manual_summary = ("；" + "；".join(exc.manual)) if exc.manual else ""
        actual_backup = _backup_from_kept(exc.kept)
        # 磁盘事实决定退码: 确认未动或已按写前哈希证实干净恢复 → 3; 真未知 → 5。
        exit_code = 3 if exc.written == "no" else 5
        if exit_code == 5:
            next_act = ("停止原写入调用、严禁盲重试；受影响交付包不可用于送检或只读"
                        "终检；请先按完整定位核清并处理未确认成员")
        else:
            next_act = ("确认未写或已按写前哈希恢复旧库；请先报告并排障，经确认后再"
                        "重跑（备份与半成品都不自动删除）")
        kept = ["本次已创建且保留的路径: %s" % path for path in exc.kept if path]
        emit_assemble(exit_code, result_block.CODE_EXEC,
                      "两库写入失败: %s%s" % (exc.message, manual_summary),
                      with_diagnostics(next_act, [], [exc.message] + kept + list(exc.manual), []),
                      written=exc.written, delivery_root=root_path,
                      backup=actual_backup)
        return exit_code
    except OSError as exc:
        kept = ["可能已创建（不删除，请人工处理）: %s" % path for path in progress]
        emit_assemble(5, result_block.CODE_EXEC,
                      "组装中断（%s），写入状态不明" % type(exc).__name__,
                      with_diagnostics("停止原写入调用并严禁重试，按完整定位的保留路径"
                                       "核清现场后交人核实", [], [type(exc).__name__] + kept, []),
                      written="unknown", delivery_root=root_path,
                      backup=_backup_from_kept(progress))
        return 5

    written_targets = build_stats["written_targets"]
    actual_written = "yes" if written_targets else "no"
    write_desc = ("本次已写入：%s" % "、".join(written_targets) if written_targets
                  else "两库与本次来源哈希一致，本次未写库")
    print("交付根目录: %s" % root_path)
    if backup_path:
        print("变更库的写前版本已备份到（交付根之外）: %s" % backup_path)
    elif args.replace and actual_written == "no":
        print("两库与来源字节完全一致，本次跳过备份与写库")
    try:
        scan = scan_root(prof, root_path, table_rule, db_rule,
                         args.xzqdm, args.xzqmc)
    except OSError as exc:
        scan_exit = 5 if actual_written == "yes" else 3
        emit_assemble(scan_exit, result_block.CODE_EXEC,
                      "%s，但交付目录扫描失败，齐套状态未确认" % write_desc,
                      with_diagnostics(
                          ("停止原写入调用；两库已写, 保留两库与实有写前备份（不自动"
                           "覆盖恢复）, 待目录可读后仅用只读 --check-only 补核齐套"
                           if scan_exit == 5 else
                           "按完整定位核清现场，待目录可读后再做只读终检"),
                          [], [type(exc).__name__], []),
                      written=actual_written, delivery_root=root_path,
                      delivery_complete="no", backup=backup_path)
        return scan_exit
    problems = scan["hard"]
    missing_count = len(scan["missing"])
    complete = (missing_count == 0 and not problems)
    detail, problem = write_detail(args, root_path, {
        "command": "assemble",
        "mode": "replace" if args.replace else ("first-write-preset"
                                                if preset_root else "first-write"),
        "profile": prof.profile,
        "delivery_root": root_path,
        "delivery_complete": "yes" if complete else "no",
        "missing_count": missing_count,
        "missing": scan["missing"],
        "hard_errors": list(problems),
        "reminder_count": scan["reminders"],
        "backup": backup_path,
        "written": actual_written,
    })
    if detail is not None:
        # 显式给了 --report-dir: 明细已落盘, 终端仍可逐项显示。
        for line in scan["lines"]:
            print(line)
    if problem:
        print("[错误] %s" % problem, file=sys.stderr)
        report_exit = 5 if actual_written == "yes" else 3
        emit_assemble(report_exit, result_block.CODE_EXEC,
                      "%s，但包外证据报告写盘失败；缺件 %d 项、结构硬错 %d 项，证据缺失"
                      % (write_desc, missing_count, len(problems)),
                      with_diagnostics(
                          ("两库已写且来源哈希已核: 保留两库与实有备份、不重写两库, "
                           "改用可写包外 --report-dir 重跑 cungui assemble --check-only 补留证"
                           if report_exit == 5 else
                           "实际库状态已按 written/backup 落盘；请改用可写的包外 "
                           "--report-dir 重跑 cungui assemble --check-only 补留终检证据"),
                          scan["missing"], problems, _reminder_lines(scan)),
                      written=actual_written, delivery_root=root_path,
                      delivery_complete="no", missing_count=missing_count,
                      detail_json=None, backup=backup_path)
        return report_exit
    if problems:
        detail_hint = ("按 detail_json 的 hard_errors" if detail else
                       "按动作提示里的完整定位清单")
        next_action = ("%s 纠正目录/文件后再跑 cungui assemble --check-only；"
                       "不要把结构硬错当作已完备" % detail_hint)
        if detail is None:
            next_action = with_diagnostics(next_action, scan["missing"], problems,
                                           _reminder_lines(scan))
        # 两库已写但写后结构终检未过: 权威结论是「写入未认证」, 不是零写拒止。
        hard_exit = 5 if actual_written == "yes" else 2
        emit_assemble(hard_exit, result_block.CODE_GATE,
                      "%s，但成果目录规范自检有 %d 项不通过（缺件 %d 项）"
                      % (write_desc, len(problems), missing_count),
                      next_action,
                      written=actual_written, delivery_root=root_path,
                      delivery_complete="no", missing_count=missing_count,
                      detail_json=detail, backup=backup_path)
        return hard_exit
    print("自检通过: 目录结构与成果目录规范 %s 档一致，两库字节一致，"
          "两库目录无规则外文件" % prof.profile)
    if missing_count:
        first_missing = "%s: %s" % (scan["missing"][0]["folder"],
                                    scan["missing"][0]["name_template"])
        next_action = ("补件后先跑 cungui assemble --check-only（只读，不重写两库），"
                       "再交官方质检")
        if detail is None:
            next_action = with_diagnostics(next_action, scan["missing"], [],
                                           _reminder_lines(scan))
        emit_assemble(0, result_block.CODE_NONE,
                      "%s；人工材料仍缺 %d 项（如 %s），交付尚不完备"
                      % (write_desc, missing_count, first_missing),
                      next_action,
                      written=actual_written, delivery_root=root_path,
                      delivery_complete="no", missing_count=missing_count,
                      detail_json=detail, backup=backup_path)
        return 0
    emit_assemble(0, result_block.CODE_NONE,
                  "%s，成果目录规范 %s 档 M 项全部就位"
                  % (write_desc, prof.profile),
                  "再跑一次 cungui assemble --check-only 留只读终检证据，"
                  "再交官方质检",
                  written=actual_written, delivery_root=root_path,
                  delivery_complete="yes", missing_count=0,
                  detail_json=detail, backup=backup_path)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""三个模式只能选一个 (不能混用):
  --from-template <母版根>   只克隆母版到同名新根, 不写入本轮两库
  --table-mdb + --database-mdb  首次组装或 (加 --replace) 整对更新两库
  --check-only              对现有根做成果目录规范全目录只读终检
示例:
  cungui assemble --profile NORMAL --xzqdm "<12位行政区划代码>" --xzqmc "<村名>" --from-template "<母版根>" --target "<交付根父目录>" --report-dir "<本次报告目录>"
  cungui assemble --check-only --profile NORMAL --xzqdm "<12位行政区划代码>" --xzqmc "<村名>" --target "<送检根的父目录>"

退出码:
  0  命令自身完成 (含"两库已写入但人工材料仍缺件": delivery_complete: no)
  2  前提不满足或终检缺件/结构硬错且本次未写库 (written: no)
  3  执行故障且确认未写或已按写前哈希证实干净恢复/清理 (written: no)
  4  需人工裁决 (工作区外表格库授权等), 零业务写 (written: no)
  5  写入未认证 (write_unverified): written: unknown 写入结果未知,
     written: yes 两库已写但后续核验/留证未完或结构硬错——停机严禁盲重试

结果块解析: 每行「键: 值」, 冒号后整行为值; 键见下:
  command/status/exit_code/code/written/delivery_root/delivery_complete/
  missing_count/backup/detail_json/summary/next_action
written: yes|no|unknown; delivery_complete: yes|no; backup: 绝对路径|none。
--report-dir 选填: 给定时缺件与结构硬错另存该包外目录 (结果块 detail_json 指向它);
省略时结论仍完整, 明细压成 next_action 末尾的单行「完整定位」JSON——提示按该处处理,
不要去逐个找不存在的文件。""")
    parser.add_argument("--profile", required=True,
                        choices=("NORMAL", "UPDATE"),
                        help="成果目录规范档位 (公共入口只接受 NORMAL/UPDATE)")
    parser.add_argument("--xzqdm", required=True, help="12 位村级行政区划代码")
    parser.add_argument("--xzqmc", required=True, help="乡镇/村名称（根目录名 * 位）")
    parser.add_argument("--target", required=True,
                        help="交付根目录的父目录（根目录由脚本按模板命名）")
    parser.add_argument("--from-template", default=None,
                        help="母版成果目录（只读）；只克隆，不写入本轮两库")
    parser.add_argument("--table-mdb", default=None,
                        help="T18 产出的规划表格库路径")
    parser.add_argument("--database-mdb", default=None,
                        help="T16 产出的空间规划数据库路径")
    parser.add_argument("--replace", action="store_true",
                        help="交付根目录已存在时，选择性替换两库并保留人工材料")
    parser.add_argument("--check-only", action="store_true",
                        help="只对现有交付根做成果目录规范全目录终检（不建根、不拷库）")
    parser.add_argument("--maint-date", default=None,
                        help="UPDATE 档的动态维护月份 YYYY-MM（入口转 YYYY年MM月）")
    parser.add_argument("--report-dir", default=None,
                        help="包外证据目录（缺件/结构清单写这里）")
    parser.add_argument("--root-name", default=None,
                        help="整串覆盖交付根目录名（默认按成果目录规范模板）")
    parser.add_argument("--maintenance-time", default=None,
                        help="UPDATE 档根目录第二个 *（动态维护时间，如 2026年10月）")
    return parser


def parse_args(argv=None):
    return build_parser().parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    RUN_DIR["path"] = None

    mode, problems = resolve_mode(args)
    if problems:
        return preflight_exit(problems)

    maintenance_time = args.maintenance_time
    if args.maint_date:
        if args.maintenance_time:
            return preflight_exit(["--maint-date 与 --maintenance-time 不能同时传入"])
        if args.profile != "UPDATE":
            return preflight_exit(["--maint-date 只用于 UPDATE 档；新编 (NORMAL) "
                                   "不接维护时间"])
        try:
            maintenance_time = maint_date_cn(args.maint_date)
        except ValueError as exc:
            return preflight_exit([str(exc)])
    args.maintenance_time = maintenance_time

    try:
        prof = r06_rules.load_profile(args.profile)
    except RuleError as exc:
        return preflight_exit(["成果目录规范无法加载: %s" % exc])

    try:
        root_name = r06_rules.root_display_name(
            prof, args.xzqdm, args.xzqmc, args.root_name, maintenance_time)
    except RuleError as exc:
        return preflight_exit([str(exc)])
    for value, what in ((args.xzqdm, "--xzqdm"), (args.xzqmc, "--xzqmc"),
                        (root_name, "交付根目录名")):
        problem = _safe_fragment(value, what)
        if problem:
            return preflight_exit([problem])

    target = os.path.abspath(args.target)
    root_path = os.path.join(target, root_name)

    if mode == "check":
        return run_check(args, prof, root_name, root_path)
    if mode == "clone":
        return run_clone(args, prof, root_name, root_path)

    # 两库写入: 沿用既有 preflight/build/verify 的判据, 只补两类前提
    if not os.path.isdir(target):
        return preflight_exit(["目标父目录不存在: %s" % target],
                              delivery_root=root_path)
    args.preset_root = False
    if os.path.isdir(root_path) and not args.replace:
        preset_problems = _preset_root_problems(prof, root_path, args.xzqdm,
                                                args.xzqmc)
        if preset_problems:
            return preflight_exit(preset_problems, delivery_root=root_path)
        args.preset_root = True
    state, problems = preflight(args)
    if problems:
        return preflight_exit(problems, delivery_root=root_path)
    prof, root_name, root_path = state
    return run_write(args, prof, root_name, root_path)


if __name__ == "__main__":
    sys.exit(main())
