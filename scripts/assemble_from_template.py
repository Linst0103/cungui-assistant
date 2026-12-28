#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""assemble_from_template: 以既有成果目录为母版，克隆出可送检的完整交付目录。

为什么需要它：问题图斑修正线的产物散在平铺的
``修正_<时间戳>\\`` 里（库、表格、两张图、清单与报告混在一起），而官方质检
软件按成果目录规范逐条查结构——根目录名、六个子目录、每个
目录允许的文件。要把修正结果送去质检，必须是一个**结构对齐的完整成果目录**。

做法就是用户手工做的那件事：整份复制母版，再把该换的文件换掉。脚本把它固定
下来，可重复、可自检（脚本职能：固化手工操作）：

1. 前置校验：母版根名符合所选档位、六个子目录齐、两库在 3/4 内唯一匹配、
   每个替换目标在母版内确实存在、目标根目录不存在（绝不覆盖已有成果）。
2. **整树复制**母版到新位置：只读母版，``shutil.copy2`` 逐文件复制，不建链接。
   ``修正_*`` / ``*.backup-*`` / ``*.replacing-*`` 这类工作目录被跳过（它们属于
   过程物，复制进交付目录就是成果目录规范的规则外目录，质检的 1101 会报）。
3. 在**副本**上原地覆盖替换文件：先开来源、再开目标，写完 ``flush`` + ``fsync``。
   全程不改名、不删除任何文件（改名+删除易被终端安全软件误判为勒索行为，见
   按交付组装原地替换安全契约执行）；目标被占用时
   ``open(target, 'wb')`` 在截断之前失败，母版与副本都还是原样。
4. 自检替代"手工看一眼结果"，分两类：
   * **阻断项（退出码 3）只查脚本有没有改坏**：目录清单、文件清单与母版一致；
     未替换文件字节与母版相同；替换文件字节与来源相同；**母版在运行前后字节
     完全未变**（这是"旧数据仍然是备份"的机器证据）。
   * **提醒项（不阻断，退出码仍为 0）**：成果目录规范的 M 项缺失、规则外目录
     或文件——这些是母版带进来的既有状态，不是本脚本造成的；如实列出交人判断，
     不在这里设数据质量门。

源只读：母版只 ``open(rb)``；三个替换来源只 ``open(rb)``。脚本从不解析 MDB，
只按字节复制与覆盖，所以 ACE/ArcPy 通路不参与，假字节文件即可单测。

退出码：0 成功（可能有提醒）；2 前提不满足（一个字都没写）；3 复制/覆盖/自检
失败（此时新目录可能已部分存在，报告里逐条列出，绝不说"已恢复"）。
"""
import argparse
import fnmatch
import hashlib
import os
import re
import shutil
import sys
from datetime import datetime

import r06_rules
from r06_rules import RuleError

EXIT_OK = 0
EXIT_PRECONDITION = 2
EXIT_FAILED = 3

#: 母版里属于过程物、不进交付目录的顶层目录名（也按名字在任意层匹配）
SKIP_DIR_PATTERNS = ("修正_*", "*.backup-*", "*.replacing-*")

_XZQDM = re.compile(r"^(\d{12})")
_ROOT_TAIL = "村庄规划成果"


class AssemblyFailed(OSError):
    """复制/覆盖/自检失败。kept 列出本次创建且保留的路径。"""

    def __init__(self, message, kept=None):
        OSError.__init__(self, message)
        self.manual = []
        self.kept = list(kept or [])


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _overwrite_in_place(source, target):
    """把 source 的字节原地写进已存在的 target（不改名、不删除）。"""
    with open(source, "rb") as src:
        with open(target, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
            dst.flush()
            os.fsync(dst.fileno())


def _skipped(name):
    return any(fnmatch.fnmatch(name, pattern) for pattern in SKIP_DIR_PATTERNS)


def _snapshot(root):
    """母版中**将被复制**的内容：(目录元组集合, {相对路径: sha256}, 跳过的目录)。"""
    dirs = set()
    files = {}
    skipped = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        base = () if rel == "." else tuple(rel.split(os.sep))
        keep = []
        for name in sorted(dirnames):
            if _skipped(name):
                skipped.append("/".join(base + (name,)))
                continue
            keep.append(name)
        dirnames[:] = keep
        if base:
            dirs.add(base)
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            files["/".join(base + (name,))] = _sha256(path)
    return dirs, files, skipped


def _copy_tree(source, target, progress=None):
    for dirpath, dirnames, filenames in os.walk(source):
        rel = os.path.relpath(dirpath, source)
        base = () if rel == "." else tuple(rel.split(os.sep))
        dirnames[:] = [d for d in sorted(dirnames) if not _skipped(d)]
        target_dir = os.path.join(target, *base)
        os.makedirs(target_dir, exist_ok=True)
        for name in sorted(filenames):
            shutil.copy2(os.path.join(dirpath, name),
                         os.path.join(target_dir, name))
        if progress is not None:
            progress.append("/".join(base) or ".")


def _derive_xzqdm(root_name):
    match = _XZQDM.match(root_name)
    return match.group(1) if match else None


def _derive_xzqmc(root_name, xzqdm):
    """根名形如 [XZQDM]<村名>村庄规划成果…时取出 <村名>；取不出返回空串。"""
    if not root_name.startswith(xzqdm):
        return ""
    index = root_name.rfind(_ROOT_TAIL, len(xzqdm))
    if index <= len(xzqdm):
        return ""
    return root_name[len(xzqdm):index]


def _detect_profile(root_name, xzqdm, explicit, template=None, xzqmc=""):
    """按根目录名在成果目录规范各档位里唯一匹配一档；--profile 给定时只校验该档。"""
    candidates = (explicit,) if explicit else r06_rules.PROFILES
    hits = []
    for name in candidates:
        prof = r06_rules.load_profile(name)
        pattern = r06_rules.name_pattern(prof.root_template, xzqdm, "")
        if pattern.fullmatch(root_name):
            hits.append(prof)
    if len(hits) == 1:
        return hits[0], None
    if not hits:
        return None, ("根目录名 %r 不匹配任何一个档位的根模板（--profile %s）"
                      % (root_name, explicit or "/".join(r06_rules.PROFILES)))
    # NORMAL 与 SIMPLE 的根模板一字不差，光看名字分不开；用"M 项缺几个"再筛一次，
    # 只有一个档位零缺失才认它，否则交人工指定——不靠猜。
    if template and os.path.isdir(template):
        clean = []
        for prof in hits:
            if not _missing_required(prof, template, xzqdm, xzqmc):
                clean.append(prof)
        if len(clean) == 1:
            return clean[0], None
    return None, ("根目录名 %r 同时匹配多个档位（%s），请用 --profile 指定"
                  % (root_name, "、".join(p.profile for p in hits)))


def _missing_required(prof, root, xzqdm, xzqmc):
    missing = []
    for folder in prof.folders:
        folder_path = os.path.join(root, *prof.folder_relpath(folder.code))
        if not os.path.isdir(folder_path):
            missing.append("/".join(prof.folder_relpath(folder.code)))
            continue
        names = sorted(os.listdir(folder_path))
        for rule in prof.files_in(folder.code):
            if rule.necessity != "M":
                continue
            if not any(r06_rules.file_matches(rule, name, xzqdm, xzqmc)
                       for name in names):
                missing.append("/".join(prof.folder_relpath(folder.code)
                                        + (rule.name_template,)))
    return missing


def _folder_by_name(prof, name):
    for folder in prof.folders:
        if folder.name == name:
            return folder
    return None


def _unique_library(prof, root, folder_name, what, xzqdm, xzqmc):
    """该目录里与库行（.MDB）匹配的文件必须恰好一个，替换对象才能唯一确定。"""
    folder = _folder_by_name(prof, folder_name)
    if folder is None:
        return None, ["成果目录规范的 %s 档没有 %s 目录行" % (prof.profile, folder_name)]
    rel_folder = prof.folder_relpath(folder.code)
    folder_path = os.path.join(root, *rel_folder)
    if not os.path.isdir(folder_path):
        return None, ["母版缺 %s 目录: %s" % (what, "/".join(rel_folder))]
    hits = []
    for name in sorted(os.listdir(folder_path)):
        if not os.path.isfile(os.path.join(folder_path, name)):
            continue
        if not name.upper().endswith(".MDB"):
            continue
        if any(r06_rules.file_matches(rule, name, xzqdm, xzqmc)
               for rule in prof.files_in(folder.code)):
            hits.append("/".join(rel_folder + (name,)))
    if len(hits) == 1:
        return hits[0], []
    if not hits:
        return None, ["%s 目录内没有与规则匹配的 .MDB 库文件: %s"
                      % (what, "/".join(rel_folder))]
    return None, ["%s 目录内有多份 .MDB（无法唯一确定替换对象）: %s"
                  % (what, "、".join(hits))]


def _parse_images(values):
    """--image '相对路径=来源文件' -> [(相对路径, 来源)]；重复目标即前提失败。"""
    parsed = []
    problems = []
    seen = {}
    for raw in values or []:
        rel, sep, source = raw.partition("=")
        rel = rel.strip().replace("\\", "/").strip("/")
        source = source.strip()
        if not sep or not rel or not source:
            problems.append("--image 需写成 '相对路径=来源文件'，实得: %r" % raw)
            continue
        if rel in seen:
            problems.append("--image 重复指定同一个目标: %s" % rel)
            continue
        seen[rel] = source
        parsed.append((rel, source))
    return parsed, problems


def preflight(args):
    """检查全部操作前提；任何一条不满足都返回 problems，此时一个字都不写。"""
    problems = []
    template = os.path.abspath(args.template)
    out_parent = os.path.abspath(args.out_parent)

    if not os.path.isdir(template):
        problems.append("母版成果目录不存在或不是目录: %s" % template)
        return None, problems

    root_name = args.root_name or os.path.basename(template.rstrip("\\/"))
    if not root_name or not root_name.strip():
        problems.append("取不到交付根目录名: %s" % template)
    elif any(c in root_name for c in '<>:"|?*'):
        problems.append("--root-name 含非法字符: %r" % root_name)

    xzqdm = args.xzqdm or _derive_xzqdm(root_name)
    if not xzqdm:
        problems.append("无法从根目录名推导 12 位行政区代码，请用 --xzqdm 指定")
        return None, problems
    xzqmc = args.xzqmc if args.xzqmc is not None else _derive_xzqmc(root_name, xzqdm)

    prof = None
    try:
        prof, error = _detect_profile(root_name, xzqdm, args.profile, template,
                                      xzqmc)
        if error:
            problems.append(error)
    except RuleError as exc:
        problems.append("成果目录规范无法加载: %s" % exc)

    for path, what in ((args.database_mdb, "--database-mdb"),
                       (args.table_mdb, "--table-mdb")):
        if not os.path.isfile(path):
            problems.append("%s 不存在或不是文件: %s" % (what, path))
            continue
        try:
            with open(path, "rb") as stream:
                stream.read(1)
        except OSError as exc:
            problems.append("%s 不可读: %s (%s)" % (what, path, exc))

    images, image_problems = _parse_images(args.image)
    problems.extend(image_problems)

    if os.path.isdir(template) and root_name:
        replaced = {}
        if prof is not None and not problems:
            delivery_root = os.path.join(out_parent, root_name)
            if os.path.abspath(delivery_root) == template:
                problems.append("交付目录与母版是同一个目录，拒绝执行: %s" % delivery_root)
            elif os.path.exists(delivery_root):
                problems.append("交付目录已存在（不覆盖已有成果）: %s" % delivery_root)
            for folder_name, source, what in (
                    ("3.规划表格", args.table_mdb, "表格库"),
                    ("4.规划数据库", args.database_mdb, "空间库")):
                rel, found = _unique_library(prof, template, folder_name, what,
                                             xzqdm, xzqmc)
                if found:
                    problems.extend(found)
                elif rel:
                    replaced[rel] = os.path.abspath(source)
            for rel, source in images:
                member = os.path.join(template, *rel.split("/"))
                if not os.path.isfile(member):
                    problems.append("母版中不存在替换目标，无法原地覆盖: %s" % rel)
                    continue
                if not os.path.isfile(source):
                    problems.append("替换来源不存在或不是文件: %s" % source)
                    continue
                replaced[rel] = os.path.abspath(source)
            for rel in sorted(replaced):
                # rel 是**这一个**替换目标, 不是上一个循环漏出来的旧值:
                # 旧写法在 any(...) 之后用 % rel 报错, 命中的是别处路径。
                if any(_skipped(part) for part in rel.split("/")):
                    problems.append("替换目标落在被跳过的工作目录里: %s" % rel)

    if problems:
        return None, problems
    state = {
        "template": template,
        "out_parent": out_parent,
        "root_name": root_name,
        "root_path": os.path.join(out_parent, root_name),
        "profile": prof,
        "xzqdm": xzqdm,
        "xzqmc": xzqmc,
        "replaced": replaced,
    }
    return state, []


def _structure_reminders(prof, root, xzqdm, xzqmc):
    """成果目录规范的提醒项：母版带进来的既有状态，不阻断。"""
    lines = []
    expected = {prof.folder_relpath(f.code) for f in prof.folders}
    actual = set()
    for dirpath, _dirnames, _filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        if rel != ".":
            actual.add(tuple(rel.split(os.sep)))
    for rel in sorted(expected - actual):
        lines.append("[提醒] 成果目录规范要求的目录缺失: %s" % "/".join(rel))
    for rel in sorted(actual - expected):
        lines.append("[提醒] 规则外目录: %s" % "/".join(rel))

    for rel in sorted(_missing_required(prof, root, xzqdm, xzqmc)):
        if "/" not in rel:
            continue      # 目录已在上面的「目录缺失」里报过
        folder, _, item = rel.rpartition("/")
        lines.append("[提醒] M 项缺失（待人工补做）%s: %s" % (folder, item))

    for folder_name in ("3.规划表格", "4.规划数据库"):
        folder = _folder_by_name(prof, folder_name)
        if folder is None:
            continue
        rel_folder = "/".join(prof.folder_relpath(folder.code))
        folder_path = os.path.join(root, *prof.folder_relpath(folder.code))
        if not os.path.isdir(folder_path):
            continue
        for name in sorted(os.listdir(folder_path)):
            if os.path.isfile(os.path.join(folder_path, name)) and \
                    not r06_rules.any_match(prof.files_in(folder.code), name,
                                            xzqdm, xzqmc):
                lines.append("[提醒] 两库目录内有规则外文件（质检 1101 会报）: %s/%s"
                             % (rel_folder, name))
    return lines


def _verify(state, before_dirs, before_files):
    """自检：只查本脚本有没有改坏，返回 (problems, lines)。problems 阻断。"""
    problems = []
    lines = []
    root = state["root_path"]
    replaced = state["replaced"]

    after_dirs, after_files, _skipped_after = _snapshot(root)
    if after_dirs != before_dirs:
        missing = sorted(before_dirs - after_dirs)
        extra = sorted(after_dirs - before_dirs)
        problems.append("目录清单与母版不一致（缺 %d 个、多 %d 个）"
                        % (len(missing), len(extra)))
        for rel in missing:
            problems.append("  目录缺失: %s" % "/".join(rel))
        for rel in extra:
            problems.append("  规则外目录: %s" % "/".join(rel))
    else:
        lines.append("[通过] 目录清单与母版一致（%d 个）" % len(after_dirs))

    if set(after_files) != set(before_files):
        missing = sorted(set(before_files) - set(after_files))
        extra = sorted(set(after_files) - set(before_files))
        problems.append("文件清单与母版不一致（缺 %d 个、多 %d 个）"
                        % (len(missing), len(extra)))
        for rel in missing:
            problems.append("  文件缺失: %s" % rel)
        for rel in extra:
            problems.append("  规则外文件: %s" % rel)
    else:
        lines.append("[通过] 文件清单与母版一致（%d 个）" % len(after_files))

    drifted = [rel for rel, digest in sorted(before_files.items())
               if rel not in replaced and after_files.get(rel) != digest]
    if drifted:
        problems.append("未替换文件与母版字节不一致（%d 个）" % len(drifted))
        for rel in drifted:
            problems.append("  被改动: %s" % rel)
    else:
        lines.append("[通过] 未替换的 %d 个文件字节与母版相同"
                     % (len(before_files) - len(replaced)))

    mismatched = [rel for rel, source in sorted(replaced.items())
                  if after_files.get(rel) != _sha256(source)]
    if mismatched:
        problems.append("替换文件与来源字节不一致（%d 个）" % len(mismatched))
        for rel in mismatched:
            problems.append("  不一致: %s" % rel)
    else:
        lines.append("[通过] %d 个替换文件字节与来源相同" % len(replaced))

    template_drift = [rel for rel, digest in sorted(before_files.items())
                      if _sha256(os.path.join(state["template"],
                                              *rel.split("/"))) != digest]
    if template_drift:
        problems.append("母版在运行过程中被改动（%d 个文件），这不是本脚本该做的事"
                        % len(template_drift))
        for rel in template_drift:
            problems.append("  已变化: %s" % rel)
    else:
        lines.append("[通过] 母版未被改动（%d 个文件 SHA-256 前后相同）"
                     % len(before_files))

    lines.extend(_structure_reminders(state["profile"], root,
                                      state["xzqdm"], state["xzqmc"]))
    return problems, lines


def assemble(state, progress=None):
    root = state["root_path"]
    kept = []
    if not os.path.isdir(state["out_parent"]):
        os.makedirs(state["out_parent"])
        kept.append(state["out_parent"])
    if os.path.exists(root):
        raise AssemblyFailed("交付目录已存在（不覆盖已有成果）: %s" % root, kept)
    os.makedirs(root)
    kept.append(root)

    _copy_tree(state["template"], root, progress)
    for rel, source in sorted(state["replaced"].items()):
        target = os.path.join(root, *rel.split("/"))
        try:
            _overwrite_in_place(source, target)
        except OSError as exc:
            raise AssemblyFailed("替换写入失败（文件可能正被占用或为只读）: %s (%s)"
                                 % (rel, exc), kept)
    return kept


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="以既有成果目录为母版，克隆出结构对齐的完整交付目录")
    parser.add_argument("--template", required=True,
                        help="母版成果目录（含 1.规划文本…6.阳光系统公开材料文件；只读）")
    parser.add_argument("--out-parent", required=True,
                        help="交付目录的父目录（不存在则创建）；交付根目录名沿用母版")
    parser.add_argument("--root-name", default=None,
                        help="交付根目录名（默认沿用母版目录名；改了就必须仍匹配成果目录规范）")
    parser.add_argument("--profile", default=None,
                        help="成果目录规范档位 NORMAL/SIMPLE/UPDATE（默认按根目录名自动识别）")
    parser.add_argument("--xzqdm", default=None, help="12 位行政区代码（默认从根名推导）")
    parser.add_argument("--xzqmc", default=None, help="行政区名称（默认从根名推导）")
    parser.add_argument("--table-mdb", required=True, help="新的规划表格库（只读来源）")
    parser.add_argument("--database-mdb", required=True, help="新的村庄规划数据库（只读来源）")
    parser.add_argument("--image", action="append", default=[],
                        metavar="相对路径=来源文件",
                        help="用来源文件原地覆盖母版中的某个图件，可重复")
    parser.add_argument("--dry-run", action="store_true",
                        help="只做前置校验并打印计划，不复制任何文件")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    state, problems = preflight(args)
    if state is None:
        sys.stderr.write("[前提不满足] 未写入任何文件\n")
        for problem in problems:
            sys.stderr.write("  - %s\n" % problem)
        return EXIT_PRECONDITION

    if args.dry_run:
        print("模板: %s" % state["template"])
        print("交付: %s" % state["root_path"])
        print("档位: %s（%s）" % (state["profile"].profile,
                                 "指定" if args.profile else "按根目录名识别"))
        print("替换 %d 个文件:" % len(state["replaced"]))
        for rel, source in sorted(state["replaced"].items()):
            print("  [计划] %s <- %s" % (rel, source))
        print("[dry-run] 未复制、未写入任何文件")
        return EXIT_OK

    before_dirs, before_files, skipped = _snapshot(state["template"])
    print("模板: %s" % state["template"])
    print("交付: %s" % state["root_path"])
    print("档位: %s（%s）" % (state["profile"].profile,
                             "指定" if args.profile else "按根目录名识别"))
    print("复制母版: %d 个文件 / %d 个目录；跳过 %d 个过程目录%s"
          % (len(before_files), len(before_dirs), len(skipped),
             ("（%s）" % "、".join(skipped)) if skipped else ""))
    print("替换 %d 个文件:" % len(state["replaced"]))
    for rel, source in sorted(state["replaced"].items()):
        print("  [替换] %s <- %s" % (rel, source))

    try:
        assemble(state)
    except AssemblyFailed as exc:
        sys.stderr.write("[组装失败] %s\n" % exc)
        if exc.kept:
            sys.stderr.write("  本次已创建且保留的路径:\n")
            for path in exc.kept:
                sys.stderr.write("    %s\n" % path)
        return EXIT_FAILED
    except OSError as exc:
        sys.stderr.write("[组装失败] %s\n" % exc)
        return EXIT_FAILED

    problems, lines = _verify(state, before_dirs, before_files)
    print("自检:")
    for line in lines:
        print("  %s" % line)
    if problems:
        sys.stderr.write("[自检不通过] 交付目录可能不完整，请勿直接送检:\n")
        for problem in problems:
            sys.stderr.write("  - %s\n" % problem)
        return EXIT_FAILED

    reminders = sum(1 for line in lines if line.startswith("[提醒]"))
    print("结论: ok（替换 %d 个文件，提醒 %d 条）"
          % (len(state["replaced"]), reminders))
    print("时间: %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
