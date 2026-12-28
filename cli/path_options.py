#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""路径选项白名单与写目标元数据 —— 两个公共入口共用的启动边界元数据。

统一入口的合同: 路径选项只接受下列完整名称, 不猜测缩写。
白名单只有这一份, 两端都从这里读, 避免各写一份后漂移:

- Windows 分发器 (cli/cungui.py) 在分发前用它拒绝路径选项缩写, 并对实际写目标做防污染检查;
- WSL 启动器 (cli/cungui) 在转换路径值前用同一个函数拒绝缩写。

这里共用选项名称、缩写判定、写目标提取和保护区判定, 不定义业务参数默认值;
路径值的转换语义只在 WSL 启动器里, 其余业务参数的判定归 Windows 侧既有解析器。
底层业务脚本独立调用时, argparse 自身的历史行为不受本文件影响。
"""

import errno
import os
import re
import stat

# 子命令 -> 路径选项白名单 (完整名称)。
PATH_OPTIONS = {
    # `--input-json` 是 `tables recent-projects` 的**只读**输入 (近期建设项目清单),
    # 与 `--table-db` 一起进白名单: 两个都要拒绝缩写, 但只有表库是写目标。
    "tables": ("--spatial-db", "--table-db", "--input-json", "--report-dir",
               "--r10-asset", "--arcgis-python"),
    "verify": ("--spatial-db", "--table-db", "--report-dir", "--rules",
               "--r10-asset", "--arcgis-python"),
    # 出图: 两个库与模板只读, 写目标是 --outdir 与 --work-dir (连同默认暂存与
    # 派生历史目录同一边界); 宿主/底图路径只作转发, 仍进这份表以拒绝缩写。
    "map-export": ("--village-db", "--tables-db", "--outdir", "--template-dir",
                   "--work-dir", "--arcgis-python", "--powershell32",
                   "--pillow-python", "--basemap"),
    # 对比图: 两张输入只读, --out 是唯一写目标 (旧图备份落在同目录 历史版本)。
    "map-compare": ("--before", "--after", "--out"),
    # 组装: 母版与两库来源只读, 写目标是 --target (交付根父目录) 与 --report-dir
    # (包外证据); --check-only 时只有报告目录是写目标。
    "assemble": ("--target", "--from-template", "--table-mdb", "--database-mdb",
                 "--report-dir"),
    # 碎面处理: 库进库出, 两个库、plan、决定文件、承接来源、审批台证据目录与本次
    # 运行目录全是路径; `--workbench-dir` 是**只读**证据目录 (不进写目标表), 登记在
    # 这里只为拒绝缩写与 WSL 侧转换。
    # `--stage`／`--stamp`／`--village-code`／`--ack-defaults`／`--timeout` 不是路径,
    # 不进这份表 (它们不需要缩写拒绝, 也不需要 WSL 侧转换)。
    "clean": ("--input-db", "--output-db", "--plan-file", "--decisions",
              "--source-run", "--out-dir", "--workbench-dir",
              "--continue-from", "--from-apply", "--arcgis-python"),
    # doctor 只有两个路径选项: 解释器与可选的模板目录。两者都只读, 都不进写目标表。
    "doctor": ("--arcgis-python", "--template-dir"),
    # 底稿与建库是**库进库出**的两段主链, 全是路径参数: 底稿段的四个源图层、输入
    # 清单、工作目录、底稿 GDB、私有报告目录与 T07 报告都是路径; 建库段除同名的
    # 设计稿／母本／五个送检图层外, 还有两类**显式设施源**(`--ggjcssd-source`／
    # `--ghggjcssd-source`, 显式缺层即断)与已定版库(`--input-db`)。
    # `--village-code`／`--village-name`／`--output-feature-class`／`--timeout` 等
    # 不是路径, 不进这份表 (不需要缩写拒绝, 也不需要 WSL 侧转换)。
    "draft": ("--source-fc", "--permanent-basic-farmland", "--ecological-redline",
              "--urban-development-boundary", "--input-manifest", "--work-dir",
              "--output-gdb", "--report-dir", "--t07-report", "--arcgis-python"),
    "build": ("--design-fc", "--source-fc", "--baseline", "--jqdltb-fc",
              "--third-survey-fc", "--survey-gdb", "--ghdltb-fc", "--gkbj-fc",
              "--cjdcq-fc", "--cjdcqjx-fc", "--ggjcssd-source", "--ghggjcssd-source",
              "--facility-source", "--input-db", "--output-db", "--output-mdb",
              "--output-gdb", "--work-dir", "--report-dir", "--rules", "--r07-rules",
              "--arcgis-python"),
    # 维护守恒探测只读两库, 唯一的写目标是本次运行的私有报告目录。
    "maint-probe": ("--baseline-db", "--village-db", "--report-dir", "--arcgis-python"),
    # 离线看台: 四个嵌套子命令的并集。子命令合法性由对应看台模块判定,
    # 这里只登记路径值, 供缩写拒绝与 WSL 侧转换使用。
    # 工作区初始化与项目状态模板: 路径选项均须为绝对路径并拒绝缩写; 写入仅限
    # <workspace>\villages, 写保护在 workspace.py 内按策略校验。
    # `--path` 属只读 `inspect-schema`, 是只读路径, 不是写目标。
    "workspace": ("--workspace", "--external-root", "--delivery-parent", "--path"),
}


# 标准送检成果包六个一级子目录（对应 workflow_rules/成果目录结构规范.json，禁绕过 assemble 直写）。
DELIVERY_SUBFOLDERS = (
    "1.规划文本",
    "2.规划图件",
    "3.规划表格",
    "4.规划数据库",
    "5.其他文件",
    "6.阳光系统公开材料文件",
)

# 当前活跃命令的实际写目标选项 (只登记已接入的活跃命令, 不预填未来命令;
# clean 各子命令仅向 --out-dir 写入, --output-db 仅为 clean verify 的只读被复核库)。
# draft／build 的 --work-dir 与 --report-dir 也是写目标: 前者放中间件、后者放私有
# 报告, 两者都必须落在仓库外; maint-probe 只写私有报告目录。
# `--t07-report` 是 plan-init 读进来的历史 T07 私有报告, `--input-db` 是已定版库
# (新库由 `--output-mdb` 出), `--facility-source` 是被读取的设施源, 皆只读, 不入表。
WRITE_PATH_OPTIONS = {
    "tables": ("--table-db", "--report-dir"),
    "verify": ("--report-dir",),
    "map-export": ("--outdir", "--work-dir"),
    "map-compare": ("--out",),
    "assemble": ("--target", "--report-dir"),
    "clean": ("--out-dir",),
    "draft": ("--work-dir", "--output-gdb", "--report-dir"),
    "build": ("--work-dir", "--output-gdb", "--output-mdb", "--output-db",
              "--report-dir"),
    "maint-probe": ("--report-dir",),
    # 工作区只有 init／state-init 会写 <workspace>\villages;
    # `--path`／`--external-root`／`--delivery-parent` 都不是写目标。
    "workspace": ("--workspace",),
}


def looks_like_path_option(name, options):
    """该选项名可被业务解析器当作白名单路径选项的缩写吗 (完整名称以外)。"""
    return len(name) > 2 and any(opt.startswith(name) for opt in options)


_DELIVERY_PART_MAP = {name.strip().casefold(): name for name in DELIVERY_SUBFOLDERS}


class PathResolutionError(ValueError):
    """严格路径归一无法确认真实身份时抛出; 只带固定安全说明, 不回显路径或异常。"""

    def __init__(self):
        ValueError.__init__(self, "无法安全判定路径的真实身份")


_UNRESOLVED_REASON = ("unresolved", "", "无法安全判定写目标")

# 普通 Win32 分量里不允许出现的字符 (冒号同时覆盖 ADS `文件:流`)。
_WIN_ILLEGAL = re.compile(r'[<>:"|?*]')
_WIN_DEVICE = re.compile(
    r'^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$', re.IGNORECASE)
_WIN_DRIVE_ABS = re.compile(r'^[A-Za-z]:\\')
_WIN_DRIVE_REL = re.compile(r'^[A-Za-z]:')
# 8.3 外形: 基本名至多 8 字符、非空前缀 + `~` + 数字, 可带 1-3 字符扩展名。
_SHORT_BASE = re.compile(r'^([^~]+)~([0-9]+)$')


class _Unresolved(Exception):
    """内部信号: 枚举过程中条目消失/无法确认类型。"""


def _has_control(text):
    return any(ord(ch) < 32 for ch in text)


def _is_missing(exc):
    """只有确定「不存在」才允许继续剥尾; Windows 认 winerror 2/3, POSIX 认 ENOENT。"""
    if os.name == "nt":
        return getattr(exc, "winerror", None) in (2, 3)
    return getattr(exc, "errno", None) == errno.ENOENT


def _looks_like_short_name(part):
    """按 8.3 外形识别疑似短名; 不把所有含 `~` 的名字都当短名。"""
    if "~" not in part:
        return False
    base, dot, ext = part.rpartition(".")
    if dot:
        if not (1 <= len(ext) <= 3):
            return False
    else:
        base = part
    match = _SHORT_BASE.match(base)
    if match is None:
        return False
    return len(base) <= 8


def _strip_extended_windows(text):
    """识别并去掉 `\\\\?\\X:\\...` 与 `\\\\?\\UNC\\server\\share\\...`; 其余扩展空间拒绝。"""
    if text.startswith("\\\\?\\"):
        rest = text[4:]
        if rest[:4].lower() == "unc\\":
            return "\\\\" + rest[4:], True
        if _WIN_DRIVE_ABS.match(rest):
            return rest, True
        raise PathResolutionError()
    if text.startswith("\\\\.\\") or text.startswith("\\\\?"):
        raise PathResolutionError()
    return text, False


def _split_windows_anchor(text):
    """拆成 (锚点, 尾巴); 锚点是盘符根或 UNC share 根, 不逐级探测裸 server。"""
    if _WIN_DRIVE_ABS.match(text):
        return text[:3], text[3:]
    if text.startswith("\\\\"):
        parts = text[2:].split("\\")
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise PathResolutionError()
        anchor = "\\\\" + parts[0] + "\\" + parts[1]
        return anchor, "\\".join(parts[2:])
    if _WIN_DRIVE_REL.match(text):
        raise PathResolutionError()  # 盘符相对 C:foo
    if text.startswith("\\"):
        raise PathResolutionError()  # 单根斜杠 (含直接传入的 WSL /mnt/...)
    return _split_windows_anchor(os.path.abspath(text))


def _join_windows(anchor, comps):
    if _WIN_DRIVE_ABS.match(anchor):
        return anchor + "\\".join(comps)
    return anchor + (("\\" + "\\".join(comps)) if comps else "")


def _windows_parts(normalized):
    """把规范路径拆成 (锚点, 分量列表)。"""
    anchor, rest = _split_windows_anchor(normalized)
    return anchor, [part for part in rest.split("\\") if part]


def _validate_windows_components(normalized):
    _anchor, parts = _windows_parts(normalized)
    for part in parts:
        if part in (".", "..") or part != part.rstrip(" ."):
            raise PathResolutionError()  # 尾空格/尾点与词法点段不当另一个对象
        if _WIN_ILLEGAL.search(part):
            raise PathResolutionError()  # 非法字符与 ADS
        if _WIN_DEVICE.match(part):
            raise PathResolutionError()  # DOS 设备名


def _normalize_windows(text):
    if not text or _has_control(text):
        raise PathResolutionError()
    text = text.replace("/", "\\")
    text, extended = _strip_extended_windows(text)
    anchor, tail = _split_windows_anchor(text)
    if extended:
        for part in tail.split("\\"):
            if part and (part in (".", "..") or part != part.rstrip(" .")):
                raise PathResolutionError()
    joined = _join_windows(anchor, [tail]) if tail else _join_windows(anchor, [])
    normalized = os.path.normpath(joined)
    _validate_windows_components(normalized)
    return normalized


def _longest_existing_windows(anchor, components):
    probe = list(components)
    while True:
        path = _join_windows(anchor, probe)
        try:
            os.lstat(path)
            return path, probe
        except FileNotFoundError as exc:
            if not _is_missing(exc) or not probe:
                raise PathResolutionError()
            probe.pop()
        except OSError:
            raise PathResolutionError()


def _resolve_windows(text):
    normalized = _normalize_windows(text)
    anchor, components = _windows_parts(normalized)
    prefix, existing = _longest_existing_windows(anchor, components)
    try:
        real_prefix = os.path.realpath(prefix, strict=True)
    except OSError:
        raise PathResolutionError()
    real_prefix, _extended = _strip_extended_windows(real_prefix)
    missing = components[len(existing):]
    if missing:
        try:
            info = os.stat(real_prefix)
        except OSError:
            raise PathResolutionError()
        if not stat.S_ISDIR(info.st_mode):
            raise PathResolutionError()
    for part in _windows_parts(real_prefix)[1]:
        if _looks_like_short_name(part):
            raise PathResolutionError()
    for part in missing:
        if _looks_like_short_name(part):
            raise PathResolutionError()
    real = os.path.join(real_prefix, *missing) if missing else real_prefix
    return normalized, os.path.normpath(real)


def _resolve_posix(text):
    if not text or "\x00" in text:
        raise PathResolutionError()
    normalized = os.path.abspath(text)
    probe = normalized
    missing = []
    while True:
        try:
            os.lstat(probe)
            break
        except FileNotFoundError as exc:
            parent = os.path.dirname(probe)
            if not _is_missing(exc) or parent == probe:
                raise PathResolutionError()
            missing.insert(0, os.path.basename(probe))
            probe = parent
        except OSError:
            raise PathResolutionError()
    try:
        real_prefix = os.path.realpath(probe, strict=True)
    except OSError:
        raise PathResolutionError()
    if missing:
        try:
            info = os.stat(real_prefix)
        except OSError:
            raise PathResolutionError()
        if not stat.S_ISDIR(info.st_mode):
            raise PathResolutionError()
        real = os.path.join(real_prefix, *missing)
    else:
        real = real_prefix
    return normalized, os.path.normpath(real)


def _resolve_pair(path):
    """返回 (入参规范名, 严格归一后的真实地址); 无法确认时抛 PathResolutionError。"""
    if os.name == "nt":
        return _resolve_windows(str(path))
    return _resolve_posix(str(path))


def resolve_path_for_guard(path):
    """严格、只读地返回归一后的真实绝对路径 (保留实际名字大小写)。"""
    return _resolve_pair(path)[1]


def _key_of(path):
    return os.path.normcase(str(path)).rstrip("\\/")


def real_path_key(path, *, strict=False):
    """路径比较键; strict=True 走严格归一, False 保留原有 best-effort 合同。"""
    if strict:
        real = resolve_path_for_guard(path)
    else:
        real = os.path.realpath(os.path.abspath(str(path)))
        if os.name == "nt":
            try:
                real, _extended = _strip_extended_windows(real)
            except PathResolutionError:
                pass
    return _key_of(real)


def _key_inside(child_key, parent_key):
    return child_key == parent_key or child_key.startswith(parent_key + os.sep)


def inside_real(child, parent, *, strict=False):
    """经 realpath 解析后判断 child 是否等于或位于 parent 之内。

    strict=True 走严格归一, 无法确认时抛 PathResolutionError (不返回 False);
    False 保留原有 best-effort 合同。
    """
    child_key = real_path_key(child, strict=strict)
    parent_key = real_path_key(parent, strict=strict)
    return _key_inside(child_key, parent_key)


def _stat_or_none(path):
    """stat 目标; 确定不存在返回 None, 其余错误一律视为无法确认。"""
    try:
        return os.stat(path)
    except FileNotFoundError as exc:
        if _is_missing(exc):
            return None
        raise _Unresolved()
    except OSError:
        raise _Unresolved()


def _real_delivery_keys(directory):
    """统计已存在目录下命中标准名的真实子目录; 无法确认返回 None (不是空集)。"""
    try:
        entries = os.listdir(directory)
    except OSError:
        return None
    matched = set()
    for entry in entries:
        key = entry.strip().rstrip(". ").casefold()
        if key not in _DELIVERY_PART_MAP:
            continue
        try:
            info = os.stat(os.path.join(directory, entry))
        except OSError:
            return None  # 枚举后条目消失也算无法确认
        if stat.S_ISDIR(info.st_mode):
            matched.add(key)
    return matched


def _delivery_reason(address):
    """从 address 向根回溯送检包判据; 命中返回三元组, 安全返回 None。"""
    current = address
    while True:
        try:
            info = _stat_or_none(current)
            if info is not None and stat.S_ISDIR(info.st_mode):
                keys = _real_delivery_keys(current)
                if keys is None:
                    return _UNRESOLVED_REASON
                if len(keys) >= 2:
                    return ("delivery_package", current, "已知送检成果包目录")
            parent, name = os.path.split(current)
            if not name:
                return None
            matched = _DELIVERY_PART_MAP.get(name.strip().rstrip(". ").casefold())
            if matched is not None:
                parent_info = _stat_or_none(parent)
                if parent_info is None or not stat.S_ISDIR(parent_info.st_mode):
                    return ("delivery_subfolder", matched,
                            "标准送检子目录 %s" % matched)
                keys = _real_delivery_keys(parent)
                if keys is None:
                    return _UNRESOLVED_REASON
                if len(keys) >= 2:
                    return ("delivery_subfolder", matched,
                            "标准送检子目录 %s" % matched)
        except _Unresolved:
            return _UNRESOLVED_REASON
        if parent == current:
            return None
        current = parent


def find_protected_write_reason(target_path, tool_root):
    """检查写目标是否落在工具树或送检包内。

    对入参规范名与严格归一后的真实地址各判一次 (同一地址只查一次): 先判工具根
    身份, 再回溯送检祖先。命中返回 (kind, target, label); 已判安全返回 None;
    无法确认返回 ('unresolved', '', '无法安全判定写目标'), 不让调用方收到异常。
    """
    try:
        normalized, real = _resolve_pair(target_path)
        tool_real = resolve_path_for_guard(tool_root)
    except PathResolutionError:
        return _UNRESOLVED_REASON
    tool_key = _key_of(tool_real)
    addresses = []
    seen = set()
    for address in (normalized, real):
        key = _key_of(address)
        if key in seen:
            continue
        seen.add(key)
        addresses.append(address)
    for address in addresses:
        if _key_inside(_key_of(address), tool_key):
            return ("tool_root", address, "工具包自身目录")
    for address in addresses:
        reason = _delivery_reason(address)
        if reason is not None:
            return reason
    return None


def iter_write_option_values(command, argv):
    """提取 `--` 之前当前命令实际会写入的 `(opt_name, raw_value)` 列表。

    `tables` 带 `--no-write` 只读试算开关时不建库不写库: 此时只把 `--table-db`
    从写目标里摘掉, `--report-dir` 仍是写目标——试算同样要写自检报告, 报告目录
    照样不能落在工具树或送检子目录里。该豁免**只服务旧制表**: `tables
    recent-projects` 不接受 `--no-write`, 夹带它也不能免掉表库护栏, 所以按第一个
    业务位置参数区分, 新动作照常把 `--table-db` 当写目标。只扫描完整路径选项名
    的值 (`--opt val` 或 `--opt=val`), 缺值跳过; 显式空值照样收集, 由严格护栏拒止。
    """
    write_opts = WRITE_PATH_OPTIONS.get(command, ())
    if not write_opts:
        return []
    head = []
    for token in argv:
        if token == "--":
            break
        head.append(token)
    if "-h" in head or "--help" in head:
        return []
    # 工作区只有 init／state-init 写 <workspace>\villages; 其余动作显式零写目标。
    if command == "workspace" and head[:1] not in (["init"], ["state-init"]):
        return []
    recent_projects = command == "tables" and head[:1] == ["recent-projects"]
    if command == "tables" and "--no-write" in head and not recent_projects:
        write_opts = tuple(opt for opt in write_opts if opt != "--table-db")
    if command == "assemble" and "--check-only" in head:
        # 只读终检不建根、不拷库: --target 只是被扫描的既有包父目录, 不是写目标
        write_opts = tuple(opt for opt in write_opts if opt != "--target")
    all_path_opts = PATH_OPTIONS.get(command, ())
    pairs = []
    index = 0
    while index < len(head):
        token = head[index]
        if token.startswith("--"):
            name, sep, value = token.partition("=")
            if name in all_path_opts:
                if sep:
                    if name in write_opts:
                        pairs.append((name, value))
                    index += 1
                elif index + 1 < len(head) and not head[index + 1].startswith("-"):
                    if name in write_opts:
                        pairs.append((name, head[index + 1]))
                    index += 2
                else:
                    index += 1
                continue
        index += 1
    return pairs
