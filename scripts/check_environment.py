#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cungui doctor —— 环境自检 (T3)。

逐项报告这台 Windows 机器是否具备下列操作的环境前提, 说明缺什么、影响哪些操作、
下一步怎么办。列进影响面的操作:

  tables --no-write 试算 / tables 更新已有库 / tables 新建库 / tables 近期项目代填 /
  verify / qc-result (内部扩展命令，公开包不含) / draft/build/clean / map-export / map-compare

qc-run (内部扩展命令，公开包不含) 不在影响面内: 它要前台桌面与第三方质检软件, 环境自检覆盖不到 (不假装覆盖)。

只报告, 不安装、不修复、不改系统配置, 也不运行项目业务。检查项共 12 项 (逐项给
PASS / FAIL / SKIP / ERROR), 顺序即渲染顺序:

  python3        当前解释器是 Windows Python 3 (记录版本与位置)
  runtime-files  所需模块可导入、脚本可读, 按模块/文件区分消费者
  tables-assets  R10 制表接口规则与规划地类代码表能按现有加载器加载
  verify-assets  R11、标准图层结构快照、R08_R09 版本绑定来源与 schema 契约可加载
  temp           实际普通临时目录在工具目录外, 本次独占子目录可创建、写入、读回
  ascii-temp     ArcGIS 10.x py2 作业所需的纯 ASCII 暂存目录 (CUNGUI_ASCII_TEMP 可覆盖)
  powershell     与业务相同的 powershell.exe 可启动并执行受控作业
  ace            默认位数 ACE 通路能连接、读、写并回读, 只读连接拒绝写入; 摘要附
                 探测子进程实测位数 (只作事实, 不影响判据)。所有 ACE 消费者
                 (tables 四类操作／verify／qc-result［内部扩展命令，公开包不含］) 共用这条通路
  arcpy          指定 Python 是既有 worker 使用的 2.7 且能 import arcpy (按 10.x 分级)
  arcobjects     32 位 PowerShell 可只读加载 11 个 ArcObjects .NET Support 程序集
  map-assets     出图模板/契约的结构分档 (10.1~10.3 单流为兼容; 10.4+ 直存多流只在
                 本机实测 10.4~10.8 时放行并提示未逐份试开), 当前 Py3 可
                 import PIL.Image; `--template-dir` 只检查指定那套, 按固定图种逐个取
                 契约 templates[图种].file 检查 (契约漏写哪一种即失败)
  encoding       自己与受控子进程的中文标记经实际管道捕获仍为 UTF-8

终端输出走 result_block 四态结果块, 整屏总行数 <= 30 行; 分项明细不再上屏, 非通过项的
原始证据只落在本次私有现场。

退出码: 0 所有必需项完成并通过; 2 已确认的环境前提
不满足 (含参数错误), 自检本身没有失败; 3 自检自身失败或未完成 (优先于 2); 帮助退出 0。

边界: 不读项目库与真实数据内容; 只在普通临时目录下新建的本次独占子目录里写自建探测库、
受控标记与作业文件。Python/PowerShell/ArcPy 的原始 stdout、stderr、异常与堆栈只留在该
私有现场, 助手可见通道只给安全摘要。doctor 通过不等于项目数据正确、表格数值正确、交付包
完整或官方质检通过 (完整业务输出治理属 T4, 独立交付包属 T5)。
"""

import argparse
import ast
import hashlib
import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
TOOL_ROOT = SCRIPTS_DIR.parent
CLI_DIR = TOOL_ROOT / "cli"
if str(SCRIPTS_DIR) not in sys.path:
    # 工具自带的 scripts/ 优先, 不依赖外部 PYTHONPATH (与分发器同一口径)。
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

import host_env  # noqa: E402  (宿主通路; 导入只做一次只读的解释器路径解析)
import map_legend  # noqa: E402  (出图图种清单, 给契约不可读时的逐份提示, 不跑出图)
import result_block  # noqa: E402  (终端四态结果块; 纯函数)
try:
    from version import TOOLKIT_VERSION  # noqa: E402
except Exception:
    TOOLKIT_VERSION = "unknown"

PASS, FAIL, SKIP, ERROR = "PASS", "FAIL", "SKIP", "ERROR"


def _has_command_in_dispatcher(cmd_name):
    """只读解析 cli/cungui.py 的 COMMANDS 第一列集合（无导入副作用）；异常时保守返回 True。"""
    dispatcher_path = TOOL_ROOT / "cli" / "cungui.py"
    try:
        source = dispatcher_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(dispatcher_path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return True
    for node in tree.body:
        targets = []
        value = None
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        if not any(isinstance(t, ast.Name) and t.id == "COMMANDS" for t in targets):
            continue
        if not isinstance(value, (ast.Tuple, ast.List)):
            return True
        names = set()
        for elt in value.elts:
            if not isinstance(elt, (ast.Tuple, ast.List)) or not elt.elts:
                return True
            first = elt.elts[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                names.add(first.value)
            else:
                return True
        return cmd_name in names
    return True


_HAS_QC_RESULT = _has_command_in_dispatcher("qc-result")

OP_TRIAL = "tables 试算"
OP_UPDATE = "tables 更新已有库"
OP_CREATE = "tables 新建库"
OP_RECENT = "tables 近期项目代填"
OP_VERIFY = "verify"
OP_QC_RESULT = "qc-result"
OP_BUILD = "draft/build/clean"
OP_MAP_EXPORT = "map-export"
OP_MAP_COMPARE = "map-compare"
OP_TABLES = (OP_TRIAL, OP_UPDATE, OP_CREATE)
# 影响面按操作列举 (顺序也是汇总里的输出顺序); qc-run 不列入: 它要前台桌面与
# 第三方质检软件, 本命令覆盖不到, 列入只会造成"已检查"的假象。
# `tables 近期项目代填` 与其它 tables 操作共用同一条 ACE 通路, 所以 ACE 读写失败
# 时它一起进影响面; 没有单独的位数或前置条件。
if _HAS_QC_RESULT:
    ALL_OPS = (
        OP_TRIAL, OP_UPDATE, OP_CREATE, OP_RECENT, OP_VERIFY, OP_QC_RESULT,
        OP_BUILD, OP_MAP_EXPORT, OP_MAP_COMPARE,
    )
else:
    ALL_OPS = (
        OP_TRIAL, OP_UPDATE, OP_CREATE, OP_RECENT, OP_VERIFY,
        OP_BUILD, OP_MAP_EXPORT, OP_MAP_COMPARE,
    )
# 真依赖 ArcPy py2 的操作 (build_standard_layers / initialize_third_survey_draft /
# clean / 出图脚本都经 host_env 起 py2 worker): 纯 ACE 的试算/更新、qc-result 与
# 纯 Py3 的 map-compare 不在其中。近期项目代填只写单表, 不需要 ArcPy。
IMPACTS_ARCPY = (OP_CREATE, OP_VERIFY, OP_BUILD, OP_MAP_EXPORT)
# ACE 通路 (adodb_mdb.ps1 / powershell.exe + OLEDB) 的真实消费者:
# generate_planning_tables (含近期项目代填)、verify_database_pair、qc_result。
# 出图与 draft/build/clean 走 ArcPy 或 32 位 PowerShell (后者由 arcobjects 项单独
# 核验), 不受 ACE 影响。所有 ACE 消费者共用同一条默认位数通路, 所以读或写能力
# 不可用时它们一起进影响面。
if _HAS_QC_RESULT:
    IMPACTS_ACE = (OP_TRIAL, OP_UPDATE, OP_CREATE, OP_RECENT, OP_VERIFY, OP_QC_RESULT)
else:
    IMPACTS_ACE = (OP_TRIAL, OP_UPDATE, OP_CREATE, OP_RECENT, OP_VERIFY)

# 定界常量与 result_block 逐字相同。
SUMMARY_BEGIN = result_block.RESULT_BEGIN
SUMMARY_END = result_block.RESULT_END
TEMP_PREFIX = "cungui-doctor-"
# 受控探测值: 不同主键、非整数数值、中文与单引号 (单引号同时测 SQL 字面量转义)。
PROBE_ROWS = (
    {"PID": 1, "LABEL": "甲'乙", "AMOUNT": 1.5},
    {"PID": 2, "LABEL": "丙丁", "AMOUNT": 2.25},
)
AMOUNT_TOLERANCE = 1e-9

POWERSHELL_PROBE = ('"$($PSVersionTable.PSVersion.ToString())'
                    '|$([Environment]::Is64BitProcess)"')
POWERSHELL_TIMEOUT = 60
ARCPY_TIMEOUT = 120
ARCOBJECTS_TIMEOUT = 60
ENCODING_TIMEOUT = 60
ENCODING_MARKERS = ("cungui-标记-输出-①-ü", "cungui-标记-错误-②-ÿ")

# 运行依赖: (模块名, 受影响操作, 是否阻断)。消费者从实际调用复核, 不预运行业务。
RUNTIME_MODULES = (
    ("host_env", ALL_OPS, True),
    ("result_block", ALL_OPS, True),
    ("generate_planning_tables", OP_TABLES, True),
    ("fs_publish", OP_TABLES + (OP_RECENT, OP_BUILD), True),
    ("clean_shared", (OP_BUILD,), True),
    ("privacy", OP_TABLES + (OP_RECENT, OP_VERIFY, OP_BUILD, OP_MAP_EXPORT), True),
    ("initialize_third_survey_draft", (OP_CREATE,), True),
    ("r10_r11_rules", OP_TABLES + (OP_VERIFY,), True),
    ("verify_database_pair", (OP_VERIFY,), True),
    ("r08_r09_rules", (OP_VERIFY,), True),
    ("t06_rules", (OP_VERIFY,), True),
    ("draft_field_rules", (OP_VERIFY,), True),
) + (
    (("qc_result", (OP_QC_RESULT,), True),) if _HAS_QC_RESULT else ()
) + (
    # 出图图例几何 (arcmap_export_p3 / export_maps 共用); 只影响出图。
    ("map_legend", (OP_MAP_EXPORT,), True),
)
# py2 worker 由子进程按脚本启动, 不导入: 只核对可读。
RUNTIME_SCRIPTS = (
    ("arcpy_t18_create_table_gdb.py", (OP_CREATE,), True),
    ("arcpy_t19_spatial_check.py", (OP_VERIFY,), True),
    # ACE 通路: qc-result 读《质量检查记录.xls》也经它 (mode xlsrows)。
    ("adodb_mdb.ps1",
     OP_TABLES + ((OP_VERIFY, OP_QC_RESULT) if _HAS_QC_RESULT else (OP_VERIFY,)),
     True),
    # 出图链路: 导出编排、ArcObjects 版面/出图 worker 与其后处理。
    ("export_maps.py", (OP_MAP_EXPORT,), True),
    ("arcmap_export_p3.py", (OP_MAP_EXPORT,), True),
    ("arcmap_export_p3_post.py", (OP_MAP_EXPORT,), True),
    ("arcmap_layout_p3.ps1", (OP_MAP_EXPORT,), True),
    # 两版对比图拼版 (纯 Py3 + Pillow)。
    ("compose_compare_figure.py", (OP_MAP_COMPARE,), True),
)
# 入口文件也是运行依赖; WSL 启动器只影响 WSL 调用, 不据此否定 Windows 原生业务。
RUNTIME_ENTRIES = (
    ("cli/cungui.py", ALL_OPS, True),
    ("cli/cungui.cmd", ALL_OPS, True),
    ("cli/path_options.py", ALL_OPS, True),
    ("cli/version.py", ALL_OPS, True),
) + (
    (("cli/cungui", ALL_OPS, False),)
    if (_HAS_QC_RESULT or (TOOL_ROOT / "cli" / "cungui").exists())
    else ()
)

# 出图契约与模板 (10.1~10.8 全档可读的降级格式)。图种名 -> 默认模板文件名:
# 契约读不到时按这张表给逐份提示, 不按位置截取 (两张表顺序不同也不会错配)。
MAP_TEMPLATES = {"plan": "plan.mxd", "control": "control.mxd", "current": "current.mxd"}

# arcobjects 自检所需的 11 个程序集 (与 scripts/arcmap_layout_p3.ps1 严格一致)。
# 只用 32 位 PowerShell 内建反射只读加载: 不调 IAoInitialize (争抢浮动许可且偶发
# 0xC0000409 崩溃), 也不 Add-Type 编译 C# (冷编译慢且警告即错)。
ARCOBJECTS_ASSEMBLIES = (
    "ESRI.ArcGIS.Version", "ESRI.ArcGIS.System", "ESRI.ArcGIS.Geometry",
    "ESRI.ArcGIS.Display", "ESRI.ArcGIS.Carto", "ESRI.ArcGIS.Output",
    "ESRI.ArcGIS.Framework", "ESRI.ArcGIS.ArcMap",
    "ESRI.ArcGIS.Geodatabase", "ESRI.ArcGIS.DataSourcesGDB", "stdole",
)
ARCOBJECTS_PROBE = (
    "$n=%(names)s; $m=@(); "
    "foreach($x in $n){if($null -eq [Reflection.Assembly]::LoadWithPartialName($x))"
    "{$m+=$x}}; "
    "ConvertTo-Json -Compress -InputObject "
    "@{is64=[Environment]::Is64BitProcess; missing=$m}"
) % {"names": ",".join("'%s'" % name for name in ARCOBJECTS_ASSEMBLIES)}
ARCOBJECTS_NEXT_STEP = (
    "打开控制面板「程序和功能」→ 右键 ArcGIS Desktop 10.x 选择「更改(Change/Modify)」→ "
    "展开桌面组件勾选「.NET Support」完成安装后重跑 cungui doctor"
    "（仅影响 map-export 自动出图，建库/制表/检查不受影响）"
)
ARCPY_NEXT_STEP = ("用 --arcgis-python 指定本机 ArcGIS Desktop 10.x (10.1~10.8) 的 "
                   "python.exe，或设置环境变量 CUNGUI_ARCGIS_PYTHON")
ASCII_TEMP_NEXT_STEP = (
    "设置环境变量 CUNGUI_ASCII_TEMP=D:\\Temp\\cungui_scratch"
    "（纯英文可写目录，勿放在工具目录内）后重跑 cungui doctor，无需修改系统 TEMP"
)
# py2.7 受控探测: 只读环境事实, 不建库、不处理数据。结果 JSON 用 ASCII 转义写,
# 避开 py2 写含中文 JSON 的编码坑。
ARCPY_PROBE_SOURCE = '''# -*- coding: utf-8 -*-
"""T3 doctor 的 ArcPy 受控探测: 只报告解释器与 arcpy 导入事实。

本脚本会被当成"指定解释器能否作为既有 worker 解释器使用"的受控探测, 所以它自己
必须能被 py2 与 py3 都跑完 (用 Windows Python 3 充当 --arcgis-python 时, 结论是
"不是 2.7", 而不是让脚本自己崩掉)。
"""
import json
import sys
import traceback

try:
    text_type = unicode  # noqa: F821  (py2)
except NameError:
    text_type = str

out = {"pyVersion": ".".join(str(part) for part in sys.version_info[:3]),
       "pyExecutable": sys.executable,
       "arcpyImport": False}


def to_text(value):
    if isinstance(value, text_type):
        return value
    try:
        return text_type(value)
    except Exception:
        return text_type(str(value).decode("utf-8", "replace"))


try:
    import arcpy
except Exception:
    lines = traceback.format_exc().strip().splitlines()
    out["arcpyError"] = to_text(lines[-1] if lines else "unknown import failure")
else:
    out["arcpyImport"] = True
    try:
        info = arcpy.GetInstallInfo()
        out["install"] = {"productName": to_text(info.get("ProductName")),
                          "version": to_text(info.get("Version"))}
    except Exception as exc:
        out["installError"] = to_text(exc)

with open(sys.argv[1], "w") as stream:
    json.dump(out, stream, ensure_ascii=True)
'''


class Item:
    """一项检查的结论: 状态 + 中文说明 + 受影响操作 + 下一步。"""

    def __init__(self, check_id):
        self.id = check_id
        self.status = PASS
        self.summary = ""
        self.details = []
        self.impacts = []
        self.next_step = ""

    def mark(self, status, summary, impacts=(), next_step="", details=()):
        self.status = status
        self.summary = summary
        self.impacts = list(impacts)
        self.next_step = next_step
        self.details.extend(details)
        return self


def _kind(exc):
    """异常的类型名 (安全摘要); 原始异常文本只进私有现场, 不进可见通道。"""
    return type(exc).__name__


# 本次运行的私有记录: 原始异常文本、ACE 探测原始结果等, 只写本次独占临时根。
PRIVATE = {}


def note_private(name, payload):
    """记录一条私有证据; 由 flush_private 统一写进本次临时根。"""
    PRIVATE[name] = payload


def flush_private(root):
    """把本次私有证据写进本次独占临时根 (仓库外); 返回已落盘的文件名。"""
    written = []
    if root is None:
        return written
    for name, payload in PRIVATE.items():
        path = root / ("doctor-private-%s.json" % name)
        try:
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                            encoding="utf-8")
        except (OSError, TypeError, ValueError):
            continue
        written.append(path.name)
    return written


def private_note(root):
    """非通过项里对私有现场的固定说明 (不描述原始内容)。"""
    return ("原始错误只留在本次私有现场 (见汇总里的 diagnostics)" if root is not None
            else "原始错误未能保存 (本次没有可用的临时目录)")


# ---------------------------------------------------------------------- assets

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# .mxd 的结构分档 (按**真实复合文档的根级流**判, 不按文件里出现的字符串):
#   low      10.1~10.3 单流 'Mx Document', 且没有顶层 'Version';
#   high     10.4~10.8 直存的多流布局: 'Maps' / 'PageLayout' / 'Version' 齐备;
#   unknown  打不开、不是复合文档, 或根级流不符合任一已知布局。
MXD_LOW = "low"
MXD_HIGH = "high"
MXD_UNKNOWN = "unknown"
MXD_LOW_STREAM = "Mx Document"
MXD_HIGH_STREAMS = ("Maps", "PageLayout", "Version")
# 高版本直存格式只在实测过的宿主版本上放宽; 10.1~10.3、版本未知或不在支持范围
# 一律不放宽 (拿不到版本就不能声称读得动)。
MXD_HIGH_HOST_VERSIONS = ("10.4", "10.5", "10.6", "10.7", "10.8")
STGM_SHARE_EXCLUSIVE = 0x10
# StgOpenStorage 的打开模式: 只读 (0) + 拒绝并发写 (0x20)。
STGM_READ_DENY_WRITE = 0x20

STORAGE_WORDS = None
_OLE32 = None


def _ole32():
    """ole32 句柄 (进程内只加载一次); 非 Windows 返回 None。"""
    if os.name != "nt":
        return None
    global STORAGE_WORDS, _OLE32
    if _OLE32 is not None:
        return _OLE32
    import ctypes
    from ctypes import wintypes

    ole32 = ctypes.WinDLL("ole32")
    ole32.StgOpenStorage.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD,
                                     ctypes.c_void_p, wintypes.DWORD,
                                     ctypes.POINTER(ctypes.c_void_p)]
    ole32.StgOpenStorage.restype = ctypes.c_long
    STORAGE_WORDS = (ctypes, wintypes)
    _OLE32 = ole32
    return ole32


def _release(pointer):
    """IUnknown::Release (vtable 槽 2)。"""
    ctypes, wintypes = STORAGE_WORDS
    vtable = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])(pointer)


def _open_storage(path):
    """以只读、拒绝并发写的模式打开复合文档; 打不开抛 OSError (不带原始 HRESULT 文本)。"""
    ctypes, wintypes = STORAGE_WORDS
    storage = ctypes.c_void_p()
    result = _ole32().StgOpenStorage(str(path), None, STGM_READ_DENY_WRITE, None, 0,
                                     ctypes.byref(storage))
    if result != 0:
        raise OSError("StgOpenStorage failed (0x%08X)" % (result & 0xFFFFFFFF))
    return storage


def _has_root_stream(storage, name):
    """根级**真实流**是否存在: IStorage::OpenStream (槽 4) 成功即存在。"""
    ctypes, wintypes = STORAGE_WORDS
    vtable = ctypes.cast(storage, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    open_stream = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
    )(vtable[4])
    stream = ctypes.c_void_p()
    result = open_stream(storage, name, None, STGM_SHARE_EXCLUSIVE, 0,
                         ctypes.byref(stream))
    if result != 0:
        return False
    try:
        return True
    finally:
        _release(stream)


def classify_mxd(path):
    """按结构化存储的根级流给 .mxd 分档; 返回 (档, 说明)。

    只读打开、不启动 ArcObjects、不修改文件。这里**不用**"未通过低版本检测"推断
    高版本: 两类判据各自独立, 都不满足就是无法识别, 由调用方按失败处理。
    """
    if _ole32() is None:
        return MXD_UNKNOWN, "非 Windows 环境不做结构化存储识别"
    candidate = Path(path)
    if not candidate.is_file():
        return MXD_UNKNOWN, "文件不存在"
    try:
        storage = _open_storage(candidate)
    except OSError:
        return MXD_UNKNOWN, "无法作为复合文档打开"
    try:
        has_low_stream = _has_root_stream(storage, MXD_LOW_STREAM)
        has_version = _has_root_stream(storage, "Version")
        has_high_streams = all(_has_root_stream(storage, name)
                               for name in MXD_HIGH_STREAMS)
    finally:
        _release(storage)
    if has_low_stream and not has_version:
        return MXD_LOW, MXD_LOW_STREAM
    if has_high_streams:
        return MXD_HIGH, ",".join(MXD_HIGH_STREAMS)
    return MXD_UNKNOWN, "根级流不符合任一已知布局"


def is_mxd_10x_compatible(path):
    """核验 .mxd 是否为 10.1~10.3 兼容的单流格式 (严格布尔接口)。

    ArcGIS 10.4~10.8 直存 .mxd 时, 根目录把图面拆成 Maps / PageLayout / Version 等
    多个流, 10.1~10.3 的 ArcMap 读不了这种布局; 用 saveACopy(..., '10.1') 降级另存后,
    文件变成单流 'Mx Document' 且不再有顶层 'Version' 流。包内默认资产门仍只认这一档
    (高版本直存不等于随包可用), 判据与新分类器同一份, 不写第二套解析。
    """
    return classify_mxd(path)[0] == MXD_LOW


# --------------------------------------------------------------------------- checks

def check_python3():
    item = Item("python3")
    version = "%d.%d.%d" % sys.version_info[:3]
    if sys.version_info[0] != 3 or os.name != "nt":
        return item.mark(FAIL, "当前解释器不是 Windows Python 3: %s (%s)"
                         % (version, sys.platform), ALL_OPS,
                         "用 Windows Python 3 运行入口 (cli\\cungui.cmd); "
                         "在 WSL/Linux 直接运行本模块不构成环境验收。")
    item.summary = "Windows Python %s; 位置 %s" % (version, sys.executable)
    item.details.append("只记录实际版本; 未据未测试过的版本另设阻断门")
    return item


def check_runtime_files():
    item = Item("runtime-files")
    problems = []
    notes = []
    raw = {}
    checked = 0

    for name, impacts, blocking in RUNTIME_MODULES:
        checked += 1
        try:
            module = importlib.import_module(name)
        except Exception as exc:  # 缺模块/依赖失败都形成分项结论, 不让整段崩溃
            raw[name] = str(exc)
            problems.append((name, "无法导入 (%s)" % _kind(exc), impacts, blocking))
            continue
        located = getattr(module, "__file__", None)
        if not located:
            continue
        try:
            if not host_env.inside(Path(located).resolve(), TOOL_ROOT):
                problems.append((name, "导入到的不是工具自带的模块: %s" % located,
                                 impacts, blocking))
        except (host_env.Blocked, OSError, ValueError):
            pass

    for name, impacts, blocking in RUNTIME_SCRIPTS:
        checked += 1
        try:
            (SCRIPTS_DIR / name).read_bytes()
        except OSError as exc:
            problems.append((name, "无法读取: %s" % type(exc).__name__, impacts, blocking))

    for relative, impacts, blocking in RUNTIME_ENTRIES:
        checked += 1
        path = TOOL_ROOT / relative
        try:
            path.read_bytes()
        except OSError as exc:
            problems.append((relative, "无法读取: %s" % type(exc).__name__,
                             impacts, blocking))

    blocking_problems = [entry for entry in problems if entry[3]]
    for name, why, impacts, blocking in problems:
        line = "%s %s (影响: %s)" % (name, why, "、".join(impacts))
        if not blocking:
            line += " — 只影响 WSL 启动器调用, 不影响 Windows 原生业务操作"
            notes.append(line)
        else:
            item.details.append(line)
    item.details.extend(notes)
    if raw:
        item.details.append("原始导入错误只留在本次私有现场")
        note_private("runtime-files", raw)
    if blocking_problems:
        return item.mark(FAIL, "有 %d 项运行依赖不可用 (共核对 %d 项)"
                         % (len(blocking_problems), checked),
                         sorted({op for entry in blocking_problems for op in entry[2]},
                                key=ALL_OPS.index),
                         "按上面逐项说明补齐工具自带的模块/脚本/入口文件后重跑 cungui doctor。")
    item.summary = "必需模块可导入、脚本与入口可读 (共核对 %d 项)" % checked
    return item


def check_tables_assets():
    item = Item("tables-assets")
    impacts = []
    raw = {}
    try:
        r10_r11_rules = importlib.import_module("r10_r11_rules")
        r10_r11_rules.load_r10()
    except Exception as exc:
        # R10 同时影响 verify: T19 的结构门读它的 resolvedTableStructure。
        impacts.extend(OP_TABLES + (OP_VERIFY,))
        raw["R10"] = str(exc)
        item.details.append("R10 制表接口规则加载失败 (%s)" % _kind(exc))
    try:
        gpt = importlib.import_module("generate_planning_tables")
        gpt.load_landuse_codes()
    except Exception as exc:
        impacts.extend(OP_TABLES)
        raw["landuse_codes"] = str(exc)
        item.details.append("规划地类代码表加载失败 (%s)" % _kind(exc))
    if impacts:
        item.details.append("原始加载错误只留在本次私有现场")
        note_private("tables-assets", raw)
        return item.mark(FAIL, "制表资产不可加载",
                         sorted(set(impacts), key=ALL_OPS.index),
                         "检查 workflow_rules/R10_制表接口规则.json、规划地类代码表.csv 与标准图层结构"
                         "快照是否完整且与现行版本一致, 然后重跑 cungui doctor。")
    item.summary = "R10 制表接口规则与规划地类代码表按现有加载器加载通过"
    return item


def check_verify_assets():
    item = Item("verify-assets")
    problems = []
    impacts = {OP_VERIFY}
    raw = {}
    try:
        r10_r11_rules = importlib.import_module("r10_r11_rules")
        r10_r11_rules.load_r11()
    except Exception as exc:
        problems.append("R11 整库验收与版本记录加载失败 (%s)" % _kind(exc))
        raw["R11"] = str(exc)
    try:
        vdp = importlib.import_module("verify_database_pair")
        vdp.load_snapshot_layers()
    except Exception as exc:
        problems.append("标准图层结构快照解析失败 (%s)" % _kind(exc))
        raw["snapshot"] = str(exc)
    try:
        # schema 契约是建库/标准图层生成的输入, 与 verify 资产同批核对。
        schema = TOOL_ROOT / "templates" / "schema_xml" / "schema_templates.canonical.json"
        with open(schema, encoding="utf-8") as stream:
            json.load(stream)
    except (OSError, ValueError) as exc:
        problems.append("schema_templates.canonical.json 不可解析 (%s)" % _kind(exc))
        impacts.add(OP_BUILD)
        raw["schema_templates"] = str(exc)
    try:
        # T19 版本绑定只引用 R08_R09 的 JSON、ruleVersion 与 SHA-256 指纹;
        # 这里不跑包 B 全量规则加载。
        r08_r09_rules = importlib.import_module("r08_r09_rules")
        asset = r08_r09_rules.ASSET
        with open(asset, encoding="utf-8") as stream:
            version = json.load(stream).get("ruleVersion")
        if not version:
            problems.append("R08_R09 成果生成规则缺少非空 ruleVersion")
            raw["R08_R09"] = "ruleVersion is empty"
        r08_r09_rules.sha256_of(asset)
    except Exception as exc:
        problems.append("R08_R09 版本绑定来源不可用 (%s)" % _kind(exc))
        raw["R08_R09"] = str(exc)
    if problems:
        item.details.extend(problems)
        item.details.append("原始加载错误只留在本次私有现场")
        note_private("verify-assets", raw)
        return item.mark(FAIL, "verify 资产不可加载", sorted(impacts, key=ALL_OPS.index),
                         "检查 workflow_rules/R11_整库验收与版本记录.json、"
                         "workflow_rules/R08_R09_成果生成规则.json、标准图层结构快照与 "
                         "templates/schema_xml/schema_templates.canonical.json, "
                         "然后重跑 cungui doctor。")
    item.summary = "R11、标准图层结构快照、R08_R09 版本绑定来源与 schema 契约可加载"
    return item


def check_temp():
    item = Item("temp")
    try:
        base = host_env.host_temp()
    except host_env.Blocked as exc:
        return item.mark(FAIL, "没有可用的普通临时目录 (%s)" % exc, ALL_OPS,
                         "为本次 Windows 子进程设置可写的 TEMP/TMP 后重跑 cungui doctor; "
                         "不修改系统环境、不在固定盘符自动建全局目录。"), None
    if host_env.inside(base, TOOL_ROOT):
        return item.mark(FAIL, "普通临时目录落在工具目录内: %s" % base, ALL_OPS,
                         "把 TEMP/TMP 指到工具目录之外可写的位置后重跑 cungui doctor; "
                         "仓库内部不得成为运行现场。"), None
    try:
        root = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=str(base)))
    except OSError as exc:
        return item.mark(FAIL, "无法在普通临时目录下新建本次独占子目录 (%s)"
                         % type(exc).__name__, ALL_OPS,
                         "检查 TEMP/TMP 的权限与剩余空间后重跑 cungui doctor。"), None

    payload = "cungui doctor 暂存探测 中文标记\n".encode("utf-8") + os.urandom(16)
    marker = root / "doctor-temp-probe.bin"
    try:
        marker.write_bytes(payload)
        read_back = marker.read_bytes()
    except OSError as exc:
        return item.mark(FAIL, "本次独占子目录写入/读回失败 (%s)" % type(exc).__name__,
                         ALL_OPS,
                         "检查 TEMP/TMP 的权限后重跑 cungui doctor。"), root
    if read_back != payload:
        return item.mark(FAIL, "本次独占子目录写入后读回不一致: %s" % marker, ALL_OPS,
                         "检查该目录是否被同步/重定向工具改写后重跑 cungui doctor。"), root

    item.summary = "普通临时目录可用: %s" % root
    item.details.append("本项报告实际生效目录 (不是 TEMP 字面值); 本次现场在工具目录外")
    candidate = os.environ.get("TEMP") or os.environ.get("TMP") or ""
    if candidate:
        try:
            if not host_env.same_path(candidate, str(base)):
                item.details.append("环境变量候选 %s 不可用, 已按实际目录 %s 报告"
                                    % (candidate, base))
        except (host_env.Blocked, OSError, ValueError):
            pass
    return item, root


def check_ascii_temp(temp_item):
    """ArcGIS 10.x py2 作业所需的纯 ASCII 暂存目录 (CUNGUI_ASCII_TEMP 可覆盖)。

    只有显式设了 CUNGUI_ASCII_TEMP 才与 temp 项解耦; 否则先看 temp 是否通过, 不通过
    就 SKIP (不冒充通过)。Blocked 的原因可能是 TEMP 非 ASCII、工具目录内路径或不可写,
    可见摘要只写安全说明, 不回显原始异常文本。
    """
    item = Item("ascii-temp")
    override = (os.environ.get(host_env.ENV_ASCII_TEMP) or "").strip()
    if not override and temp_item.status != PASS:
        return item.mark(SKIP, "未检查: 依赖 temp 项", IMPACTS_ARCPY,
                         "先按 temp 项的说明处理, 再重跑 cungui doctor。")
    try:
        path = host_env.ascii_scratch()
    except host_env.Blocked as exc:
        reason = str(exc)
        note_private("ascii-temp", {"env": host_env.ENV_ASCII_TEMP,
                                    "override": override, "reason": reason})
        if not override:
            msg = "Windows TEMP 不是纯 ASCII 路径, ArcGIS 10.x 的 py2 作业无法启动"
        elif "outside the toolkit directory" in reason:
            msg = "环境变量 CUNGUI_ASCII_TEMP 落在工具目录内"
        elif "pure ASCII" in reason:
            msg = "环境变量 CUNGUI_ASCII_TEMP 仍含非 ASCII 字符"
        elif "is invalid" in reason:
            msg = "环境变量 CUNGUI_ASCII_TEMP 路径形式不合法"
        else:
            msg = "环境变量 CUNGUI_ASCII_TEMP 不可创建或不可写"
        return item.mark(FAIL, msg, IMPACTS_ARCPY, ASCII_TEMP_NEXT_STEP)
    item.summary = "纯 ASCII 暂存目录可用: %s" % path
    return item


def check_powershell():
    item = Item("powershell")
    command = ["powershell.exe", "-NoProfile", "-NonInteractive",
               "-ExecutionPolicy", "Bypass", "-Command", POWERSHELL_PROBE]
    try:
        proc = subprocess.run(command, capture_output=True, timeout=POWERSHELL_TIMEOUT)
    except OSError as exc:
        return item.mark(FAIL, "无法启动 powershell.exe (%s)" % type(exc).__name__,
                         IMPACTS_ACE,
                         "在可用的 Windows 环境里运行本工具; 业务命令的 ACE 通路依赖 "
                         "Windows PowerShell。")
    except subprocess.TimeoutExpired:
        return item.mark(FAIL, "powershell.exe 在 %d 秒内未完成受控作业"
                         % POWERSHELL_TIMEOUT, IMPACTS_ACE,
                         "检查本机 PowerShell 是否被策略或安全软件拦阻后重跑 "
                         "cungui doctor。")
    if proc.returncode != 0:
        return item.mark(FAIL, "powershell.exe 受控作业退出码 %d" % proc.returncode,
                         IMPACTS_ACE,
                         "检查本机 PowerShell 的执行策略与安装完整性后重跑 "
                         "cungui doctor。")
    text = proc.stdout.decode("utf-8", "replace").strip()
    version, _, bitness = text.partition("|")
    if version and bitness:
        item.summary = ("powershell.exe 可启动并执行受控作业 (PowerShell %s, %s)"
                        % (version, "64 位" if bitness.strip().lower() == "true" else "32 位"))
    else:
        item.summary = "powershell.exe 可启动并执行受控作业"
        item.details.append("受控作业输出未能解析出版本/位数, 不影响本项结论")
    return item


def _normalise_rows(value):
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return value
    return []


def compare_probe_rows(rows):
    """把只读回读结果与独立定义的受控预期对照; 返回差异说明 (空列表表示一致)。"""
    problems = []
    if len(rows) != len(PROBE_ROWS):
        return ["受控回读行数不符: 期望 %d 行, 实测 %d 行"
                % (len(PROBE_ROWS), len(rows))]
    for index, (want, got) in enumerate(zip(PROBE_ROWS, rows)):
        if not isinstance(got, dict):
            problems.append("第 %d 行不是记录" % (index + 1))
            continue
        if got.get("PID") != want["PID"]:
            problems.append("第 %d 行主键不符" % (index + 1))
        # Jet 的定长文本列会补尾随空格, 比较时去掉。
        if str(got.get("LABEL", "")).rstrip() != want["LABEL"]:
            problems.append("第 %d 行文本列不符" % (index + 1))
        try:
            if abs(float(got.get("AMOUNT")) - want["AMOUNT"]) > AMOUNT_TOLERANCE:
                problems.append("第 %d 行数值列不符" % (index + 1))
        except (TypeError, ValueError):
            problems.append("第 %d 行数值列不是数值" % (index + 1))
    return problems


# 一条 ACE 通路: 与 `tables`/`verify` 相同的 powershell.exe + OLEDB 调用形状, 不分
# 位数、不设第二条探针。位数由 worker 自报 (`is64`), 只进摘要当事实。
def check_ace(root, powershell_item):
    """单条 ACE 通路 (与 `tables`/`verify` 同一个解释器), 位数只作事实。

    探测库是本次独占临时根里新建的合成库, 不是规划成果。create 失败只说明「本次
    无法验证」, 不据此断言现有库业务不可用; 读、写、只读回读任一实际失败才是确定的
    能力缺失。进程位数如实写进摘要, 但不参与判定: 位数只决定进程能加载哪个驱动,
    不改变 .mdb 的格式与数据。
    """
    item = Item("ace")
    if powershell_item.status != PASS:
        return item.mark(SKIP, "未检查: 依赖 powershell 项", IMPACTS_ACE,
                         "先按 powershell 项的说明处理, 再重跑 cungui doctor。")
    if root is None:
        return item.mark(SKIP, "未检查: 依赖 temp 项 (没有本次独占临时根)", IMPACTS_ACE,
                         "先按 temp 项的说明处理, 再重跑 cungui doctor。")
    job = {"mode": "probe", "db": str(root / "doctor-probe.mdb"), "root": str(root),
           "rows": [dict(row) for row in PROBE_ROWS]}
    try:
        result = host_env.run_powershell(job, root)
    except host_env.Blocked as exc:
        note_private("ace-probe", {"blocked": str(exc)})
        return item.mark(ERROR, "自检未完成: 未取得可解析的 ACE 探测结果", IMPACTS_ACE,
                         "PowerShell 本身可用, 但 ACE 探测未交付结果; %s。"
                         % private_note(root))
    probe = result.get("probe")
    if not isinstance(probe, dict):
        note_private("ace-probe", result)
        return item.mark(ERROR, "自检未完成: ACE 探测结果缺少分项状态", IMPACTS_ACE,
                         "ACE 探测结果不符合约定; %s。" % private_note(root))
    note_private("ace-probe", {"probe": probe})
    create = probe.get("create") or {}
    read = probe.get("read") or {}
    write = probe.get("write") or {}
    readback = probe.get("readback") or {}
    read_only_write = probe.get("readOnlyWrite") or {}
    # 位数是事实: 探测结果没报就写「未知」, 不默认成 32 位。
    reported64 = probe.get("is64")
    if reported64 is None:
        bitness = "位数未知"
    else:
        bitness = "实测 64 位" if reported64 else "实测 32 位"

    if not create.get("ok"):
        # ADOX 只用来构造本次自检库, 不是 tables/verify 的新增业务依赖: 仅知容器
        # 构造失败时不能断言现有库业务不可用, 也不能据此判定缺 ACE。
        return item.mark(ERROR, "未能验证 ACE 能力: 探测容器无法构造", IMPACTS_ACE,
                         "在可写且有 ACE 的环境中重跑 cungui doctor; 若持续失败, 按本次"
                         "私有现场由人工判断 (%s)。" % private_note(root),
                         ["ADOX 只用于本次自检库, 该失败不表示现有 MDB 业务一定不可用"])
    if not read.get("ok"):
        return item.mark(FAIL, "ACE 读取能力不可用 (只读连接无法读取该库)", IMPACTS_ACE,
                         "确认本机 ACE 提供程序 (Microsoft.ACE.OLEDB.12.0) 已安装且可读后"
                         "重跑 cungui doctor。")
    if not write.get("ok"):
        return item.mark(FAIL, "ACE 写入能力不可用", (OP_UPDATE, OP_CREATE, OP_RECENT),
                         "ACE 读取正常; 检查临时目录与库文件的写权限/只读属性后重跑 "
                         "cungui doctor。tables 试算与 verify 的读取能力本项已确认。")
    if not readback.get("ok"):
        return item.mark(FAIL, "ACE 只读回读失败 (写入后重新只读打开读不回来)", IMPACTS_ACE,
                         "检查 ACE 提供程序与库文件状态后重跑 cungui doctor。")
    differences = compare_probe_rows(_normalise_rows(readback.get("rows")))
    if differences:
        note_private("ace-probe", {"probe": probe, "differences": differences})
        return item.mark(ERROR, "自检未完成: 受控回读与独立预期不符", IMPACTS_ACE,
                         "写入与回读通路存在未解释的差异; 按本次私有现场由人工判断 (%s)。"
                         % private_note(root), differences)
    if not read_only_write.get("rejected"):
        return item.mark(ERROR, "自检未完成: 只读连接未拒绝写入", IMPACTS_ACE,
                         "只读保护 (Mode=Read) 未按预期拒绝写入; 按本次私有现场由人工判断"
                         " (%s)。" % private_note(root))
    item.summary = ("ACE 可连接、可读、可写并只读回读一致, 且只读连接拒绝写入"
                    "（探测子进程%s）" % bitness)
    item.details.append("探测库为本次新建的临时库 (CUNGUI_DOCTOR_PROBE 表), 不是规划成果")
    return item


def _run_probe_retry_crash(command, timeout, env=None):
    """对齐 export_maps.run_retry: 仅当 32 位 COM 子进程遭遇 Windows SEH 异常崩溃时重试一次。

    ArcObjects/ArcPy 10.x 在 Windows 下偶发 0xC0000409 / 0xC0000005 无原因退出（下一次即好）；
    常规确定性失败（退出码 0..255）原样返回不重试，重试轨迹记入私有 details 供排查。
    """
    proc = subprocess.run(command, capture_output=True, timeout=timeout, env=env)
    attempts = [proc.returncode]
    if proc.returncode < 0 or proc.returncode > 255:
        proc = subprocess.run(command, capture_output=True, timeout=timeout, env=env)
        attempts.append(proc.returncode)
    return proc, attempts


def check_arcpy(interpreter, root):
    """检查指定的 2.7 解释器能 import arcpy; 返回 (item, arcgis_status, desktop_version)。

    arcgis_status 是事实分级 (参与结果块与汇总措辞):
      unavailable                未通过或 SKIP
      verified_10.8              10.8 上已完整验证
      compatible_10.x_unverified 10.1~10.7 兼容支持, 未全矩阵实测 (仍记 PASS)
      other                      其它可通过的版本, 如实记录
    desktop_version 是本次实测的 Desktop 小版本 (如 `10.4`), 只供 map-assets 判断
    "高版本直存格式能否在本机使用"; 拿不到就是 None, 不猜。
    """
    item = Item("arcpy")
    impacts = IMPACTS_ARCPY
    if root is None:
        return item.mark(SKIP, "未检查: 依赖 temp 项 (没有本次独占临时根)", impacts,
                         "先按 temp 项的说明处理, 再重跑 cungui doctor。"), "unavailable", None
    if not Path(interpreter).is_file():
        return item.mark(FAIL, "ArcGIS Desktop Python 不存在: %s" % interpreter, impacts,
                         ARCPY_NEXT_STEP + ", 或修复安装后重跑 cungui doctor。"
                         "ACE-only 的试算与更新不受影响。"), "unavailable", None
    script = root / "doctor-arcpy-probe.py"
    result = root / "doctor-arcpy-probe.json"
    log = root / "doctor-arcpy-worker.log"
    try:
        script.write_text(ARCPY_PROBE_SOURCE, encoding="utf-8")
    except OSError as exc:
        return item.mark(ERROR, "自检未完成: 无法写入受控探测脚本 (%s)"
                         % type(exc).__name__, impacts,
                         "检查本次临时根的权限后重跑 cungui doctor。"), "unavailable", None
    try:
        # 与生产 worker 同一套环境: 自动补齐 Desktop10.x\bin 与 COMMONPROGRAMFILES(x86)。
        proc, attempts = _run_probe_retry_crash(
            [interpreter, str(script), str(result)],
            timeout=ARCPY_TIMEOUT, env=host_env.arcpy_env()[0])
    except OSError as exc:
        return item.mark(FAIL, "指定的 Python 无法启动 (%s)" % type(exc).__name__,
                         impacts,
                         ARCPY_NEXT_STEP + " 后重跑 cungui doctor。"), "unavailable", None
    except subprocess.TimeoutExpired:
        return item.mark(ERROR, "自检未完成: 受控探测在 %d 秒内未结束" % ARCPY_TIMEOUT,
                         impacts,
                         "检查该解释器是否被安全软件拦阻后重跑 cungui doctor。"), \
            "unavailable", None
    if len(attempts) > 1:
        item.details.append("首次 SEH 异常退出后重试恢复: attempts=%r" % (attempts,))
    try:
        log.write_bytes(proc.stdout + proc.stderr)
    except OSError:
        pass
    if proc.returncode != 0 or not result.is_file():
        return item.mark(ERROR, "自检未完成: 受控探测未产出结果 (退出码 %d)"
                         % proc.returncode, impacts,
                         "受控探测脚本未能跑完, 环境原因未确认; 原始输出只留在本次私有"
                         "现场 (%s)。" % private_note(root)), "unavailable", None
    try:
        data = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return item.mark(ERROR, "自检未完成: 受控探测结果无法解析", impacts,
                         "受控探测结果不符合约定; 原始结果只留在本次私有现场 (%s)。"
                         % private_note(root)), "unavailable", None
    py_version = str(data.get("pyVersion") or "未知")
    if not py_version.startswith("2.7"):
        return item.mark(FAIL, "指定的 Python 不是既有 worker 使用的 Python 2.7 (实测 %s)"
                         % py_version, impacts,
                         ARCPY_NEXT_STEP + " 后重跑 cungui doctor。"), "unavailable", None
    if not data.get("arcpyImport"):
        return item.mark(FAIL, "该 Python 无法 import arcpy", impacts,
                         "确认 ArcGIS Desktop 10.x 安装完整后重跑 cungui doctor; 原始错误"
                         "只在本次私有现场, 不在本报告里回显。"), "unavailable", None
    install = data.get("install") or {}
    product = install.get("productName") or "ArcGIS"
    version = str(install.get("version") or "")
    # 实际 Desktop 小版本 (如 '10.4'): 只用于 map-assets 的格式分档, 不参与环境分级。
    match = re.match(r"^(\d+)\.(\d+)", version) if version else None
    desktop_version = ("%s.%s" % (match.group(1), match.group(2))) if match else None
    label = "%s %s" % (product, version or "版本未知")
    if version.startswith("10.8"):
        arcgis_status = "verified_10.8"
        item.summary = ("Python %s 可启动且可 import arcpy (%s); 已完整验证"
                        % (py_version, label))
    elif re.match(r"^10\.[1-7](?:\.|$)", version):
        arcgis_status = "compatible_10.x_unverified"
        item.summary = ("Python %s 可启动且可 import arcpy (%s); 兼容支持 (未全矩阵实测)"
                        % (py_version, label))
    else:
        arcgis_status = "other"
        item.summary = ("Python %s 可启动且可 import arcpy (%s); 版本不在 10.1~10.8 "
                        "实测档" % (py_version, label))
    return item, arcgis_status, desktop_version


def check_arcobjects():
    """32 位 PowerShell + 11 个 ArcObjects .NET Support GAC 程序集只读自检。

    只影响 map-export: arcobjects 版面脚本 (arcmap_layout_p3.ps1) 是唯一消费者。
    """
    item = Item("arcobjects")
    impacts = (OP_MAP_EXPORT,)
    if not Path(host_env.PS32).is_file():
        return item.mark(FAIL, "32 位 PowerShell 不存在: %s" % host_env.PS32, impacts,
                         "确认 Windows 的 SysWOW64 下 32 位 PowerShell 可用"
                         "（ArcObjects 只在 32 位进程里可加载）后重跑 cungui doctor；"
                         "仅影响 map-export 自动出图。")
    command = [host_env.PS32, "-NoProfile", "-NonInteractive",
               "-ExecutionPolicy", "Bypass", "-Command", ARCOBJECTS_PROBE]
    try:
        proc, attempts = _run_probe_retry_crash(command, timeout=ARCOBJECTS_TIMEOUT)
    except OSError as exc:
        return item.mark(ERROR, "自检未完成: 无法启动 32 位 PowerShell (%s)"
                         % type(exc).__name__, impacts,
                         "确认 32 位 PowerShell 可启动后重跑 cungui doctor。")
    except subprocess.TimeoutExpired:
        return item.mark(ERROR, "自检未完成: 32 位 PowerShell 在 %d 秒内未结束"
                         % ARCOBJECTS_TIMEOUT, impacts,
                         "重跑 cungui doctor; 持续超时按私有现场由人工判断。")
    if len(attempts) > 1:
        item.details.append("首次 SEH 异常退出后重试恢复: attempts=%r" % (attempts,))
    text = proc.stdout.decode("utf-8", "replace")
    data = None
    for row in reversed([line.strip() for line in text.splitlines() if line.strip()]):
        try:
            data = json.loads(row)
        except ValueError:
            continue
        break
    if proc.returncode != 0 or not isinstance(data, dict):
        note_private("arcobjects-probe", {
            "returncode": proc.returncode,
            "stdout": text[-2000:],
            "stderr": proc.stderr.decode("utf-8", "replace")[-2000:],
        })
        return item.mark(ERROR, "自检未完成: ArcObjects 自检没有可解析的结果 (退出码 %d)"
                         % proc.returncode, impacts,
                         "重跑 cungui doctor; 原始输出只留在本次私有现场, 不在本报告里"
                         "回显。")
    if data.get("is64"):
        return item.mark(FAIL, "32 位 PowerShell 实际运行在 64 位进程, ArcObjects 无法加载",
                         impacts,
                         "用 SysWOW64 下的 32 位 powershell.exe 重跑 cungui doctor；"
                         "仅影响 map-export 自动出图。")
    raw_missing = data.get("missing")
    if isinstance(raw_missing, str):     # 单元素数组被序列化成标量时的兜底
        raw_missing = [raw_missing]
    missing = [str(name) for name in (raw_missing or [])]
    if missing:
        return item.mark(FAIL, "缺少 %d 个 ArcObjects .NET Support GAC 程序集（如 %s 等）"
                         % (len(missing), missing[0]), impacts, ARCOBJECTS_NEXT_STEP)
    item.summary = ("32 位 PowerShell 可只读加载 %d 个 ArcObjects .NET Support GAC "
                    "程序集" % len(ARCOBJECTS_ASSEMBLIES))
    return item


def check_map_assets(desktop_version=None, template_dir=None):
    """出图契约/模板/格式分档/Pillow: 只影响 map-export 与 map-compare。

    `template_dir` 为空时检查工具根 `templates/map`; 显式给出时**只**检查那一套,
    不额外看默认套、不扫描、不回退。图种是固定的那张清单 (与 map-export 一致):
    逐种取该目录 `contract.json` 的 `templates[图种].file` 检查其声明的文件, 契约漏写
    哪一种都算失败 (不按契约写了什么决定查什么), 也不要求同目录 `demo.mdb`
    —— 包布局不是运行前提, 出图自检才判图例载体与实际能否出图。`desktop_version` 是
    本次探测到的实际 Desktop 小版本 (如 `10.4`): 高版本直存格式只在这个版本落在实测
    档内才放宽, 不用目录名、注册表候选或 arcgis_status 的汇总标签猜版本。
    """
    item = Item("map-assets")
    problems = []
    notes = []
    impacts = (OP_MAP_EXPORT,)
    custom = bool(template_dir)
    map_dir = TOOL_ROOT / "templates" / "map"
    if custom:
        try:
            map_dir = Path(host_env.host_path(template_dir))
        except host_env.Blocked:
            return item.mark(
                FAIL,
                "--template-dir 路径形式不合法（须 Windows 盘符或 UNC 的完整路径）",
                impacts,
                "用完整 Windows 路径重给 --template-dir 后重跑 cungui doctor。")
    contract = None
    try:
        with open(map_dir / "contract.json", encoding="utf-8") as stream:
            contract = json.load(stream)
    except (OSError, ValueError) as exc:
        problems.append(("contract.json 缺失或不可解析 (%s)" % _kind(exc), impacts))
    if not custom:
        # 随包默认套沿用既有门槛 (含同目录 demo.mdb); 显式目录只按契约查图种文件。
        demo = map_dir / "demo.mdb"
        try:
            demo_size = demo.stat().st_size
        except OSError:
            demo_size = 0
        if demo_size <= 0:
            problems.append(("demo.mdb 缺失或为空", impacts))
    targets = []
    if contract is not None:
        specs = contract.get("templates") if isinstance(contract, dict) else None
        specs = specs if isinstance(specs, dict) else {}
        # 按固定图种核声明: map-export 固定出这几张, 契约漏写哪一种都要在这里失败。
        # 契约里多出来的未知键忽略 (自定义契约可自行扩展, 不据此报错)。
        for kind in map_legend.FIGURES:
            spec = specs.get(kind)
            name = spec.get("file") if isinstance(spec, dict) else None
            if not name:
                problems.append(("contract.json 未声明图种 %s 的模板文件" % kind, impacts))
                continue
            targets.append((kind, str(name)))
    elif not custom:
        # 契约读不到时仍按既有命名给逐份提示 (只为现场可读, 结论已是失败)。
        targets = [(kind, MAP_TEMPLATES[kind]) for kind in map_legend.FIGURES
                   if kind in MAP_TEMPLATES]
    needs_high_host = False
    for kind, name in targets:
        path = map_dir / name
        if not path.is_file():
            problems.append(("出图模板缺失: %s（图种 %s）" % (name, kind), impacts))
            continue
        kind_found, detail = classify_mxd(path)
        if kind_found == MXD_LOW:
            continue
        if kind_found == MXD_HIGH:
            if desktop_version in MXD_HIGH_HOST_VERSIONS:
                notes.append("%s 为高版本直存格式、仅在相应宿主使用、未逐份试开"
                             "（本机实测 %s）" % (name, desktop_version))
                continue
            needs_high_host = True
            problems.append(("%s 是高版本直存格式（本机实测宿主 %s 不在 10.4~10.8 实测档，"
                             "不放宽）" % (name, desktop_version or "未知"), impacts))
            continue
        problems.append(("%s 无法识别为有效 .mxd 结构（%s）" % (name, detail), impacts))
    try:
        importlib.import_module("PIL.Image")
    except Exception as exc:
        problems.append(("当前 Python 3 无法 import PIL.Image (%s)" % _kind(exc),
                         (OP_MAP_EXPORT, OP_MAP_COMPARE)))
    if problems:
        affected = sorted({op for _text, ops in problems for op in ops},
                          key=ALL_OPS.index)
        next_steps = []
        if any("PIL.Image" not in text for text, _ops in problems):
            next_steps.append("补齐 %s 下 contract.json 声明的图种模板文件 "
                              "(需为 10.1 兼容格式) 后重跑 cungui doctor。"
                              % ("该模板目录" if custom else "templates/map"))
        if needs_high_host:
            next_steps.append("高版本直存模板只在实测过的 Desktop 10.4~10.8 上使用; "
                              "换用 10.1 兼容模板, 或在相应版本宿主上重跑。")
        if any("PIL.Image" in text for text, _ops in problems):
            next_steps.append("在当前 Python 3 环境执行 python -m pip install Pillow 后重跑 "
                              "cungui doctor。")
        details = [text for text, _ops in problems]
        return item.mark(FAIL, "；".join(details), affected, " ".join(next_steps),
                         details)
    summary = "出图契约与契约声明的 %d 个图种模板均为 10.1 兼容格式" % len(targets)
    if notes:
        summary = "出图契约与契约声明的图种模板可读；%s" % "；".join(notes)
    item.summary = summary + ", 当前 Python 3 可 import PIL.Image"
    return item


def check_encoding():
    item = Item("encoding")
    out_marker, err_marker = ENCODING_MARKERS
    code = ("import sys\n"
            "sys.path.insert(0, %r)\n"
            "import host_env\n"
            "host_env.use_utf8_stdio()\n"
            "sys.stdout.write(%r)\n"
            "sys.stderr.write(%r)\n") % (str(SCRIPTS_DIR), out_marker, err_marker)
    env = os.environ.copy()
    for name in ("PYTHONIOENCODING", "PYTHONUTF8", "PYTHONLEGACYWINDOWSSTDIO"):
        env.pop(name, None)  # 不靠外部强制编码变量证明
    try:
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env,
                              timeout=ENCODING_TIMEOUT)
    except OSError as exc:
        return item.mark(ERROR, "自检未完成: 受控编码子进程无法启动 (%s)"
                         % type(exc).__name__, ALL_OPS,
                         "检查 Python 3 安装后重跑 cungui doctor。")
    except subprocess.TimeoutExpired:
        return item.mark(ERROR, "自检未完成: 受控编码子进程未在 %d 秒内结束"
                         % ENCODING_TIMEOUT, ALL_OPS, "重跑 cungui doctor。")
    if proc.returncode != 0:
        return item.mark(ERROR, "自检未完成: 受控编码子进程退出码 %d" % proc.returncode,
                         ALL_OPS,
                         "受控子进程未能按约定写出标记; 本次现场见汇总里的 diagnostics。")
    problems = []
    for label, raw, want in (("stdout", proc.stdout, out_marker.encode("utf-8")),
                             ("stderr", proc.stderr, err_marker.encode("utf-8"))):
        try:
            raw.decode("utf-8")
            decoded = "严格 UTF-8 解码通过"
        except UnicodeDecodeError:
            decoded = "无法严格按 UTF-8 解码"
        if raw != want:
            problems.append("%s: %s, 期望 %d 字节, 实测 %d 字节"
                            % (label, decoded, len(want), len(raw)))
    if problems:
        item.details.extend(problems)
        return item.mark(FAIL, "助手可见输出通道不是 UTF-8", ALL_OPS,
                         "检查 Python 3 的 stdout/stderr 配置与调用方重定向方式后重跑 "
                         "cungui doctor。")
    item.summary = "受控中文标记经实际管道捕获为严格 UTF-8 (两条通道逐字节一致)"
    item.details.append("本项检查受控子进程的两条通道; doctor 自身输出的原始字节由本次"
                        "验收另行捕获核对 (报告正文即为中文标记)")
    return item


# --------------------------------------------------------------------------- 输出

HEADER = ("cungui doctor —— 环境自检 (只检查本机环境前提; 不安装、不修复、"
          "不运行项目业务)")
# 终端全屏行数上限 (含表头与结果块)。
TERMINAL_BUDGET = 30
# 交付包清单 (构建器落盘) 与三态; 三态只经告警行与结果块透出, 不加检查项、
# 不改 0/2/3 退出码。
MANIFEST_NAME = "manifest.json"
PACKAGE_OFFICIAL = "official"
PACKAGE_LOCAL_MODIFIED = "local_modified"
PACKAGE_RULES_MODIFIED = "rules_modified"
# 退出码到结果块 code 的映射 (全出口共用)。
CODE_BY_EXIT = {0: result_block.CODE_NONE, 2: result_block.CODE_PREFLIGHT,
                3: result_block.CODE_EXEC}
NEXT_ACTION = {
    0: "无需处理；更换机器、重装 ArcGIS 或改过 TEMP 之后重跑 cungui doctor 复核。",
    2: "按未通过项括注的下一步处理后，用同一条命令重跑 cungui doctor。",
    3: "按未完成项括注的下一步处理后重跑 cungui doctor；未验证的能力不得当作可用。",
}


def _pass_lines(passes, per_line):
    return [" | ".join("[PASS] %s %s" % (item.id, item.summary)
                       for item in passes[start:start + per_line])
            for start in range(0, len(passes), per_line)]


def _item_line(item):
    impacts = "、".join(item.impacts) if item.impacts else "未涉及具体操作"
    return "[%s] %s %s (影响: %s; 下一步: %s)" % (item.status, item.id, item.summary,
                                                  impacts, item.next_step)


def _other_lines(others, per_line):
    return [" | ".join(_item_line(item) for item in others[start:start + per_line])
            for start in range(0, len(others), per_line)]


def render_items(items, budget):
    """把 12 个分项压进 budget 行: 先试常规密度, 超预算整体切密集。

    常规: PASS 每行 3 项、非 PASS 每项独占 1 行 (含「影响/下一步」, 单行不换行);
    密集: PASS 每行 4 项、非 PASS 每行 2 项。12 项全非 PASS 时密集 = 6 行, 加上
    表头 1 行、交付包告警 0~1 行与结果块 (最多 15 行) <= 24 <= TERMINAL_BUDGET (30),
    必不超预算; budget 由调用方按「总上限 - 表头 - 告警行 - 块行数」算出。
    details 不再上屏 (非通过项明细随 note_private 落私有现场)。
    """
    passes = [item for item in items if item.status == PASS]
    others = [item for item in items if item.status != PASS]
    lines = []
    for per_pass, per_other in ((3, 1), (4, 2)):
        lines = _pass_lines(passes, per_pass) + _other_lines(others, per_other)
        if len(lines) <= budget:
            break
    return lines


def exit_code(items):
    if any(item.status == ERROR for item in items):
        return 3  # 自检自身失败/未完成, 优先于 2
    if any(item.status == FAIL for item in items):
        return 2
    return 0


def affected_operations(items):
    return sorted({op for item in items if item.status != PASS for op in item.impacts},
                  key=ALL_OPS.index)


def summarise(items, code, arcgis_status):
    """结果块的 summary: 单行中文, 写清结论与边界。

    「全部通过」只指 12 项必需项, 不代表项目数据或质检通过。
    """
    if code == 0:
        label = {
            "verified_10.8": "ArcGIS 10.8 已完整验证",
            "compatible_10.x_unverified": "ArcGIS 10.x 兼容支持，未全矩阵实测",
        }.get(arcgis_status, "ArcGIS 版本非 10.8 标准档，按实测记录")
        return ("环境自检 %d 项全部通过（%s）；仅代表运行环境就绪，不代表项目数据或质检"
                "通过" % (len(items), label))
    failed = sum(1 for item in items if item.status == FAIL)
    errors = sum(1 for item in items if item.status == ERROR)
    skipped = sum(1 for item in items if item.status == SKIP)
    affected = affected_operations(items)
    return ("环境自检 %d 项未全部通过: 未通过 %d 项、未完成 %d 项、跳过 %d 项; "
            "受影响操作 %d 项"
            % (len(items), failed, errors, skipped, len(affected)))


def _runtime_junk(rel):
    """`__pycache__/` 与 `*.pyc` 是运行垃圾, 不参与清单比对。"""
    return "__pycache__" in rel.split("/") or rel.lower().endswith(".pyc")


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package_integrity():
    """只读复算包根 `manifest.json` 与磁盘实况, 给出交付包三态 (不阻断、不改退出码)。

    返回 `(state, modified_rules)`:
    - `state` 为 `None`: 包清单不存在 (Git 源树按设计没有它), 跳过核验, 不吐告警,
      结果块也不加键;
    - `official`: 全部成员 size 与 sha256 一致;
    - `rules_modified`: 不一致的成员只有 `workflow_rules/*.json` 或 `*.csv`, 返回其文件名 (合规强红灯,
      两项同时命中时按它报);
    - `local_modified`: 清单存在但不可解析, 或其余成员不一致或缺失 (普通本地微调)。
    """
    manifest_path = TOOL_ROOT / MANIFEST_NAME
    if not manifest_path.is_file():
        return None, ()
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return PACKAGE_LOCAL_MODIFIED, ()
    members = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(members, list):
        return PACKAGE_LOCAL_MODIFIED, ()
    rules_changed, other_changed = [], []
    for member in members:
        if not isinstance(member, dict):
            return PACKAGE_LOCAL_MODIFIED, ()
        rel = member.get("path")
        expected_size = member.get("size")
        expected_sha = member.get("sha256")
        if not isinstance(rel, str) or not rel or not isinstance(expected_sha, str):
            return PACKAGE_LOCAL_MODIFIED, ()
        parts = rel.split("/")
        if any(part in ("", ".", "..") for part in parts) or "\\" in rel or ":" in rel:
            return PACKAGE_LOCAL_MODIFIED, ()
        if rel == MANIFEST_NAME or _runtime_junk(rel):
            continue
        path = TOOL_ROOT.joinpath(*parts)
        same = False
        try:
            if path.is_file() and (not isinstance(expected_size, int)
                                   or path.stat().st_size == expected_size):
                same = _sha256_file(path) == expected_sha.lower()
        except OSError:
            same = False
        if same:
            continue
        name = parts[-1]
        if len(parts) == 2 and parts[0] == "workflow_rules" and Path(name).suffix.lower() in (".json", ".csv"):
            rules_changed.append(name)
        else:
            other_changed.append(rel)
    if rules_changed:
        return PACKAGE_RULES_MODIFIED, tuple(sorted(rules_changed))
    if other_changed:
        return PACKAGE_LOCAL_MODIFIED, ()
    return PACKAGE_OFFICIAL, ()


def integrity_warning(package):
    """非 `official` 时的一行告警 (与分项行共用终端预算); 其余情形返回空列表。"""
    state, modified_rules = package
    if state is None or state == PACKAGE_OFFICIAL:
        return []
    text = "[WARN] 交付包完整性: %s" % state
    if state == PACKAGE_RULES_MODIFIED and modified_rules:
        text += " — 变动的规则资产: %s" % ",".join(modified_rules)
    return [text + "；请人工确认后继续（不阻断运行）"]


def build_result(items, code, diagnostics, arcgis_status, summary=None, next_action=None,
                 affected=None, package=None):
    """输出 (并返回) 四态结果块; 键顺序固定, 与既有单测的行匹配兼容。

    `affected` 只在自检根本没跑到分项时显式给出 (参数用法错误): 那时一项都没核过,
    不能报「无影响」让人以为其余操作可用。
    `package` 是 `package_integrity()` 的结果; 清单存在时在 `affected_operations` 与
    `summary` 之间平铺 `local_modified` 与 `rules_modified` (规则 CSV 变动再给
    `modified_rules`), 源树无清单时不加任何键, 结论与退出码不受影响。
    """
    affected = affected_operations(items) if affected is None else affected
    package = package_integrity() if package is None else package
    keys = {"written": "no",
            "toolkit_version": TOOLKIT_VERSION,
            "arcgis_status": arcgis_status,
            "affected_operations": "、".join(affected) if affected else "无"}
    if diagnostics is not None:
        keys["diagnostics"] = str(diagnostics)
    state, modified_rules = package
    if state is not None:
        keys["local_modified"] = "yes" if state == PACKAGE_LOCAL_MODIFIED else "no"
        keys["rules_modified"] = "yes" if state == PACKAGE_RULES_MODIFIED else "no"
        if state == PACKAGE_RULES_MODIFIED and modified_rules:
            keys["modified_rules"] = ",".join(modified_rules)
    keys["summary"] = summary or summarise(items, code, arcgis_status)
    keys["next_action"] = next_action or NEXT_ACTION[code]
    return result_block.emit("doctor", code, CODE_BY_EXIT[code], stream=io.StringIO(),
                             **keys)


def run(args):
    source = ("--arcgis-python" if args.arcgis_python is not None
              else "环境变量 %s" % host_env.ENV_ARCGIS_PYTHON)
    # 交付包三态只读复算一次, 告警行与结果块共用同一份结论, 不阻断、不改退出码。
    package = package_integrity()
    warn_lines = integrity_warning(package)
    try:
        interpreter = host_env.host_path(host_env.resolve_arcgis_python(args.arcgis_python))
    except host_env.Blocked:
        print("cungui doctor: %s 用法错误: 请给 Windows 盘符或 UNC 的完整路径" % source,
              file=sys.stderr)
        for line in warn_lines:
            print(line)
        for line in build_result(
                [], 2, None, "unavailable",
                summary="环境自检未执行: 指定的 ArcGIS 解释器路径形式不合法，一项都没有核过，不得当作环境可用",
                next_action="用完整的 Windows 盘符或 UNC 路径重设 %s 后重跑 cungui doctor。"
                            % source,
                affected=ALL_OPS, package=package):
            print(line)
        return 2

    items = [check_python3(), check_runtime_files(), check_tables_assets(),
             check_verify_assets()]
    temp_item, root = check_temp()
    items.append(temp_item)
    items.append(check_ascii_temp(temp_item))
    powershell_item = check_powershell()
    items.append(powershell_item)
    ace_item = check_ace(root, powershell_item)
    items.append(ace_item)
    arcpy_item, arcgis_status, desktop_version = check_arcpy(interpreter, root)
    items.append(arcpy_item)
    items.append(check_arcobjects())
    items.append(check_map_assets(desktop_version, args.template_dir))
    items.append(check_encoding())

    code = exit_code(items)
    diagnostics = None
    if root is not None:
        if code == 0:
            # 正常探测清理自己的小库、标记与作业。
            shutil.rmtree(str(root), ignore_errors=True)
        else:
            note_private("items-detail", {item.id: item.details for item in items
                                          if item.status != PASS and item.details})
            flush_private(root)
            diagnostics = root

    block = build_result(items, code, diagnostics, arcgis_status,
                         next_action=(ace_item.next_step or None), package=package)
    # 结果块先算出来再排版: 预算 = 总上限 - 表头 1 行 - 告警行 - 块行数 (11~15)。
    print(HEADER)
    for line in warn_lines:
        print(line)
    for line in render_items(items, TERMINAL_BUDGET - 1 - len(block) - len(warn_lines)):
        print(line)
    for line in block:
        print(line)
    return code


def build_parser():
    parser = argparse.ArgumentParser(
        prog="cungui doctor", formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        description=HELP_TEXT,
        epilog='示例:\n  cungui doctor --template-dir "<出图模板目录>"')
    parser.add_argument("--arcgis-python", default=None,
                        help="本机 ArcGIS Desktop 10.x (10.1~10.8) 的 python.exe "
                             "(既有 worker 解释器; 缺省按 CUNGUI_ARCGIS_PYTHON 与自动探测)")
    parser.add_argument("--template-dir", default=None,
                        help="要检查的出图模板目录 (含 contract.json 与契约声明的模板 "
                             "文件); 缺省检查工具根 templates/map, 显式给出时只检查该套, "
                             "不回退默认套")
    return parser


_HELP_TEXT_FULL = """\
cungui doctor —— 环境自检

逐项报告这台 Windows 机器是否具备下列操作的环境前提, 说明缺什么、影响哪些操作、
下一步怎么办。操作: tables 试算 (--no-write)、tables 更新已有库、tables 新建库、
tables 近期项目代填、verify、qc-result、draft/build/clean、map-export、map-compare
(qc-run 要前台桌面与第三方质检软件, 不在自检影响面内)。

检查项共 12 项 (逐项给 PASS / FAIL / SKIP / ERROR):
  python3        当前解释器是 Windows Python 3 (记录版本与位置)
  runtime-files  所需模块可导入、脚本与入口可读 (按模块/文件区分消费者)
  tables-assets  R10 制表接口规则与规划地类代码表能按现有加载器加载
                 (三种 tables 操作; R10 同时影响 verify)
  verify-assets  R11、标准图层结构快照、R08_R09 版本绑定来源与 schema 契约可加载
                 (verify; schema 契约缺失同时影响 draft/build/clean)
  temp           实际普通临时目录在工具目录外, 本次独占子目录可创建、写入、读回 (共同)
  ascii-temp     ArcGIS 10.x py2 作业所需的纯 ASCII 暂存目录
                 (影响 tables 新建库、verify、draft/build/clean、map-export;
                 可用环境变量 CUNGUI_ASCII_TEMP 指定纯英文目录, 无需改系统 TEMP)
  powershell     与业务相同的 powershell.exe 可启动并执行受控作业 (共同)
  ace            默认位数 ACE 通路能连接、读、写并只读回读, 只读连接拒绝写入;
                 摘要附探测子进程实测位数 (只作事实)。读取失败影响 tables 四种操作、
                 verify、qc-result; 仅写能力失败影响 tables 更新/新建/近期项目代填
  arcpy          指定 Python 是既有 worker 使用的 2.7 且能 import arcpy
                 (tables 新建、verify、draft/build/clean、map-export);
                 10.8 记已完整验证, 10.1~10.7 记兼容支持 (未全矩阵实测)
  arcobjects     32 位 PowerShell 可只读加载 11 个 ArcObjects .NET Support 程序集
                 (map-export 自动出图)
  map-assets     出图契约与契约声明的图种模板的结构分档 (10.1~10.3 单流格式为兼容;
                 10.4+ 直存多流只在实测的 Desktop 10.4~10.8 上放行并提示未逐份试开),
                 且当前 Python 3 可 import PIL.Image (map-export; Pillow 缺失同时影响
                 map-compare)。缺省那套同时要求同目录 demo.mdb; 显式目录按固定图种
                 逐个取 contract.json 的 templates[图种].file 检查
  encoding       自己与受控子进程的中文标记经实际管道捕获仍为 UTF-8 (共同的助手输出通路)

解释器来源: --arcgis-python > 环境变量 CUNGUI_ARCGIS_PYTHON > 本机 10.8→10.1 自动探测 >
字面兜底; 显式给了路径就按该路径报结论, 不静默回退。
模板目录: 缺省检查工具根 templates/map; `--template-dir` 显式给出时只检查该套
(不额外检查默认套、不扫描、不回退), 也不运行出图、不修改或转换模板。检查哪些图种
是固定的那张清单 (与 map-export 一致): 逐种取契约 `templates[图种].file` 的文件名,
契约漏写哪一种都算失败; 契约里多出来的键不检查也不报错。

输出: 每个分项一行结论, 末尾一个四态结果块 (command/status/exit_code/code/written/
toolkit_version/arcgis_status/affected_operations/summary/next_action); 整屏不超过 30 行,
非通过项的原始证据只落在本次私有现场 (结果块的 diagnostics 给路径)。

交付包清单: 包根 manifest.json 存在时只读复算成员, 在结果块的 affected_operations 与
summary 之间给 local_modified / rules_modified 两键: official 表示与发行字节一致,
local_modified 表示本地改过普通脚本, rules_modified 表示 workflow_rules/ 下的规则资产有变动并
用 modified_rules 列出文件名 (强红灯, 须人工确认规则是否被改松)。三态只告警、不阻断,
不改退出码; Git 源树按设计没有该清单, 那时跳过核验、不加键也不告警。

本命令做什么、不做什么:
  - 只读检查: 不安装、不修复、不改权限、不改系统配置, 也不自动重试或回滚。
  - 只在普通临时目录下新建的本次独占子目录里写一个自建探测库 (MDB)、受控标记与作业
    文件; 不接触任何项目库, 不读真实数据内容。正常结束后清理本次现场; 失败时保留现场
    并在汇总里给出路径, 由用户决定后续处置。
  - arcobjects 只用 32 位 PowerShell 内建反射只读加载程序集: 不调 IAoInitialize
    (争抢浮动许可), 也不编译 C#。
  - 不运行项目业务; 不检查 Git、WorkBuddy、官方质检软件本身、其余主链命令或延后维护
    工具 (qc-result 只按它走的 ACE 读取通路计入影响面, 不检查软件是否装好、能不能跑)。
  - 通过只代表本次环境检查满足, 不证明项目数据正确、表格数值正确、实际交付包完整或
    官方质检通过（不代表完整业务输出治理或独立交付包已就绪）。

退出码:
  0  所有必需项完成并通过
  2  已确认的环境前提不满足 (含参数错误); 自检本身没有失败
  3  自检自身失败或未完成 (优先于 2); 未确定的能力只说"未验证"
  帮助本身不运行任何探测, 退出 0。

重跑:
  处理完报告里的"下一步"后用同一条命令重跑。--arcgis-python 与 tables/verify 含义一致;
  检查的是正在运行的 Windows Python 3 (由 cli\\cungui.cmd 按 CUNGUI_PYTHON / py -3 选择),
  不另选解释器。
"""

_HELP_TEXT_PUBLIC = """\
cungui doctor —— 环境自检

逐项报告这台 Windows 机器是否具备下列操作的环境前提, 说明缺什么、影响哪些操作、
下一步怎么办。操作: tables 试算 (--no-write)、tables 更新已有库、tables 新建库、
tables 近期项目代填、verify、draft/build/clean、map-export、map-compare。

检查项共 12 项 (逐项给 PASS / FAIL / SKIP / ERROR):
  python3        当前解释器是 Windows Python 3 (记录版本与位置)
  runtime-files  所需模块可导入、脚本与入口可读 (按模块/文件区分消费者)
  tables-assets  R10 制表接口规则与规划地类代码表能按现有加载器加载
                 (三种 tables 操作; R10 同时影响 verify)
  verify-assets  R11、标准图层结构快照、R08_R09 版本绑定来源与 schema 契约可加载
                 (verify; schema 契约缺失同时影响 draft/build/clean)
  temp           实际普通临时目录在工具目录外, 本次独占子目录可创建、写入、读回 (共同)
  ascii-temp     ArcGIS 10.x py2 作业所需的纯 ASCII 暂存目录
                 (影响 tables 新建库、verify、draft/build/clean、map-export;
                 可用环境变量 CUNGUI_ASCII_TEMP 指定纯英文目录, 无需改系统 TEMP)
  powershell     与业务相同的 powershell.exe 可启动并执行受控作业 (共同)
  ace            默认位数 ACE 通路能连接、读、写并只读回读, 只读连接拒绝写入;
                 摘要附探测子进程实测位数 (只作事实)。读取失败影响 tables 四种操作、
                 verify; 仅写能力失败影响 tables 更新/新建/近期项目代填
  arcpy          指定 Python 是既有 worker 使用的 2.7 且能 import arcpy
                 (tables 新建、verify、draft/build/clean、map-export);
                 10.8 记已完整验证, 10.1~10.7 记兼容支持 (未全矩阵实测)
  arcobjects     32 位 PowerShell 可只读加载 11 个 ArcObjects .NET Support 程序集
                 (map-export 自动出图)
  map-assets     出图契约与契约声明的图种模板的结构分档 (10.1~10.3 单流格式为兼容;
                 10.4+ 直存多流只在实测的 Desktop 10.4~10.8 上放行并提示未逐份试开),
                 且当前 Python 3 可 import PIL.Image (map-export; Pillow 缺失同时影响
                 map-compare)。缺省那套同时要求同目录 demo.mdb; 显式目录按固定图种
                 逐个取 contract.json 的 templates[图种].file 检查
  encoding       自己与受控子进程的中文标记经实际管道捕获仍为 UTF-8 (共同的助手输出通路)

解释器来源: --arcgis-python > 环境变量 CUNGUI_ARCGIS_PYTHON > 本机 10.8→10.1 自动探测 >
字面兜底; 显式给了路径就按该路径报结论, 不静默回退。
模板目录: 缺省检查工具根 templates/map; `--template-dir` 显式给出时只检查该套
(不额外检查默认套、不扫描、不回退), 也不运行出图、不修改或转换模板。检查哪些图种
是固定的那张清单 (与 map-export 一致): 逐种取契约 `templates[图种].file` 的文件名,
契约漏写哪一种都算失败; 契约里多出来的键不检查也不报错。

输出: 每个分项一行结论, 末尾一个四态结果块 (command/status/exit_code/code/written/
toolkit_version/arcgis_status/affected_operations/summary/next_action); 整屏不超过 30 行,
非通过项的原始证据只落在本次私有现场 (结果块的 diagnostics 给路径)。

交付包清单: 包根 manifest.json 存在时只读复算成员, 在结果块的 affected_operations 与
summary 之间给 local_modified / rules_modified 两键: official 表示与发行字节一致,
local_modified 表示本地改过普通脚本, rules_modified 表示 workflow_rules/ 下的规则资产有变动并
用 modified_rules 列出文件名 (强红灯, 须人工确认规则是否被改松)。三态只告警、不阻断,
不改退出码; Git 源树按设计没有该清单, 那时跳过核验、不加键也不告警。

本命令做什么、不做什么:
  - 只读检查: 不安装、不修复、不改权限、不改系统配置, 也不自动重试或回滚。
  - 只在普通临时目录下新建的本次独占子目录里写一个自建探测库 (MDB)、受控标记与作业
    文件; 不接触任何项目库, 不读真实数据内容。正常结束后清理本次现场; 失败时保留现场
    并在汇总里给出路径, 由用户决定后续处置。
  - arcobjects 只用 32 位 PowerShell 内建反射只读加载程序集: 不调 IAoInitialize
    (争抢浮动许可), 也不编译 C#。
  - 不运行项目业务; 不检查 Git、官方质检软件本身或其余命令。
  - 通过只代表本次环境检查满足, 不证明项目数据正确、表格数值正确、实际交付包完整或
    官方质检通过（不代表完整业务输出治理或独立交付包已就绪）。

退出码:
  0  所有必需项完成并通过
  2  已确认的环境前提不满足 (含参数错误); 自检本身没有失败
  3  自检自身失败或未完成 (优先于 2); 未确定的能力只说"未验证"
  帮助本身不运行任何探测, 退出 0。

重跑:
  处理完报告里的"下一步"后用同一条命令重跑。--arcgis-python 与 tables/verify 含义一致;
  检查的是正在运行的 Windows Python 3 (由 cli\\cungui.cmd 按 CUNGUI_PYTHON / py -3 选择),
  不另选解释器。
"""

HELP_TEXT = _HELP_TEXT_FULL if _HAS_QC_RESULT else _HELP_TEXT_PUBLIC


def main():
    host_env.use_utf8_stdio()
    args = build_parser().parse_args()
    try:
        code = run(args)
    except Exception as exc:  # 顶层兜底: 未知错误也给安全摘要, 不回显异常与堆栈
        print("cungui doctor: 自检自身出现未预期错误 (%s); 本次环境检查未完成。"
              % type(exc).__name__, file=sys.stderr)
        for line in result_block.emit(
                "doctor", 3, result_block.CODE_UNKNOWN, stream=io.StringIO(),
                written="no",
                toolkit_version=TOOLKIT_VERSION,
                arcgis_status="unavailable",
                affected_operations="、".join(ALL_OPS),
                summary="自检自身出现未预期错误，环境检查未完成；受影响操作按全部操作"
                        "保守列出，未验证的能力不得当作可用",
                next_action="处理后重跑 cungui doctor；日志与堆栈只留在本次私有现场。"):
            print(line)
        code = 3
    # 退出码经 SystemExit 透出: 0/2/3 三种码都走这一行, 入口分发器
    # (cli/cungui.py) 捕获 SystemExit 后原样返回; T18/T19 的非零出口走同一条
    # 通路 (T18 的成功出口是正常返回, 由入口记 0, 对外语义相同)。
    sys.exit(code)


if __name__ == "__main__":
    main()
