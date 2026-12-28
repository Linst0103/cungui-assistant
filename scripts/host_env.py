#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享宿主通路: Windows 原生路径、临时目录、PowerShell/ACE 调用与 UTF-8 标准流。

实现只有 Windows 原生一套 (AGENTS.md「环境」): 本模块不调用 `wslpath`、不做
WSL↔Windows 路径翻译, 也不接受 WSL 绝对路径——路径翻译只发生在启动器与开发
验证驱动的边界 (T2)。本模块按 Windows 目标语义比较路径, 因此目标既可以是盘符
路径, 也可以是 UNC 路径 (`\\\\wsl.localhost\\<发行版>\\...` 形式); 后者在仓库
位于 WSL 家目录时是常态, 仓库位于 Windows 盘时仅用于跨命名空间的调用。

模块导入时做**一次只读**的 ArcGIS py2.7 解释器路径解析 (`resolve_arcgis_python`,
见模块底部 `DEFAULT_ARCGIS_PYTHON`): 读注册表键与判断候选 `python.exe` 是否存在
都是只读判断; 不启动子进程、不写文件、无未捕获异常。WSL (`os.name != 'nt'`) 下
这一步直接返回字面兜底, 零注册表/磁盘操作; 因此 WSL 内的离线导入验证仍能在
`python3` 下直接 import 本模块。
**宿主边界**: `python3` 只指 **WSL 内**的开发/验证命令; Windows 原生的产品实现
一律用 `python`——原生侧（PowerShell／cmd）的 `python3` 是 WindowsApps 占位,
一跑就退 9009。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# ArcGIS Desktop 10.x 支持范围, 按 10.8 → 10.1 降序探测: 先命中新版本。
ARCGIS_VERSIONS = ('10.8', '10.7', '10.6', '10.5', '10.4', '10.3', '10.2', '10.1')
# 全都没探测到时的字面兜底; 现有 --arcgis-python 参数与环境变量仍可覆盖。
FALLBACK_ARCGIS_PYTHON = 'C:\\Python27\\ArcGIS10.8\\python.exe'
ENV_ARCGIS_PYTHON = 'CUNGUI_ARCGIS_PYTHON'
ENV_ASCII_TEMP = 'CUNGUI_ASCII_TEMP'
# 32 位 PowerShell 固定位置 (`arcmap_layout_p3.ps1` 只在 32 位下有 ArcObjects)。
PS32 = 'C:\\Windows\\SysWOW64\\WindowsPowerShell\\v1.0\\powershell.exe'
# py2.7 的默认安装根目录; 注册表 PythonDir 缺失时按它探 ArcGIS<ver>\python.exe。
ARCGIS_PY27_ROOTS = (r'C:\Python27',)

# ACE 通路 (adodb_mdb.ps1) 与结果 JSON; ps1 必须纯 ASCII, 中文只走 UTF-8 job JSON。
PS1 = Path(__file__).with_name('adodb_mdb.ps1')
PS_TIMEOUT = 600

# 设备/长路径前缀与 8.3 短名: 沿用原拒绝口径, 不为新通路放宽。
_UNSUPPORTED_PATH = re.compile(
    r'^(\\\\[?.]\\)|(^|[\\/])[^\\/ ]{1,7}~[0-9]+(?=[\\/]|$)')


class Blocked(Exception):
    """宿主前提不满足或外部调用失败。

    调用方按各自阶段映射退出码 (阻断 2 / 执行失败 3): 类名不等同退出码 2,
    也不表示所有失败都该归为阻断。
    """


GHDLMC_PRECHECK_ERROR = 'GHDLMC is empty or not a legal current planning name'
UNKNOWN_GATE_REASON = '未通过校验，公开信息不足以判定修正办法'
GATE_REVIEW_ACTION = '由人工在本地核对；助手不读取私有明细、不猜改数据，确认后再续跑'
_SAFE_GATE_REASONS = {
    'Source field collides with T02 fields': '源图层已有与 T02 过程字段重名的字段',
    'Source feature class empty': '源图层没有要素',
    'Boundary marker is not a legal flag': '三区三线标识存在非法值',
    'JQDLMC is empty, pending, or not a legal current name': 'JQDLMC 存在空值、待定或非法现状地类',
    GHDLMC_PRECHECK_ERROR: 'GHDLMC 存在空值或非法规划地类',
    'SSBJLX input is outside the legal domain (NULL, empty string, Z); blocking whole run':
        'SSBJLX 存在非法值',
    'GKBJLXMC must be a database-NULL or empty-string input; T11 refuses to overwrite existing values':
        '输入 GKBJLXMC 已有值，T11 不覆盖',
    'CJDCQ has no rows; the village code cannot be derived': 'CJDCQ 没有要素，无法取得村码',
}


def safe_gate_reason(error):
    """Translate only known worker messages; never copy their content."""
    return _SAFE_GATE_REASONS.get(error) if isinstance(error, str) else None


UNKNOWN_DIALECT_NOTE = ('未能从图层路径确定库类型；以上为 .gdb 写法，'
                        '请按 ArcMap 中实际数据源核对字段定界符。')


def sql_ident(name, location):
    """按 Windows 路径组件里最近的 .gdb/.mdb 给字段定界; 纯词法, 不查库。

    返回 `(带定界的字段名, dialect)`, dialect 为 `gdb`／`mdb`／`unknown`。
    `.gdb` 用双引号、`.mdb` 用方括号; 无法判定时按 .gdb 写法并记 `unknown`,
    由调用方在提示里附一次兜底说明。不接用户任意 SQL, 只给固定物理字段名定界。
    """
    dialect = 'unknown'
    for part in reversed(re.split(r'[\\/]+', str(location or ''))):
        lowered = part.casefold()
        if lowered.endswith('.gdb'):
            dialect = 'gdb'
            break
        if lowered.endswith('.mdb'):
            dialect = 'mdb'
            break
    if dialect == 'mdb':
        return '[%s]' % str(name).replace(']', ']]'), 'mdb'
    return '"%s"' % str(name).replace('"', '""'), dialect


def as_host_path(value):
    """校验并规范化一个 Windows 绝对路径; 目标可以不预先存在。

    接受盘符绝对路径 (`X:\\...`) 与 UNC (`\\\\server\\share\\...`), 只做词法
    规范化 (不解析符号链接、不要求存在); 拒绝相对路径、WSL 绝对路径、
    设备/长路径前缀与短名形态。
    """
    text = str(value)
    if _UNSUPPORTED_PATH.search(text):
        raise Blocked('Unsupported path form')
    if not (re.match(r'^[A-Za-z]:[\\/]', text) or text.startswith('\\\\')
            or text.startswith('//')):
        raise Blocked('Use an absolute Windows drive or UNC path')
    return Path(os.path.normpath(text))


def host_path(value):
    """规范成供 Windows 子进程使用的路径字符串。

    相对路径按当前目录展开 (人工调用时的手感与旧 `wsl_to_win` 一致); 其余形态
    交给 `as_host_path` 校验, 不猜、不翻译。盘符根与 UNC 根形态保留。
    """
    text = str(value)
    if not re.match(r'^([A-Za-z]:|[\\/])', text):
        text = os.path.abspath(text)
    return str(as_host_path(text))


def _path_key(value):
    return host_path(value).rstrip('\\').casefold()


def same_path(a, b):
    """按 Windows 目标语义 (大小写不敏感、分隔符不敏感) 判断是否同一位置。"""
    return _path_key(a) == _path_key(b)


def inside(child, parent):
    """判断 child 是否等于 parent 或位于其下 (按路径组件, 允许相等)。

    跨盘或不同 UNC 返回 False, 不抛 `commonpath` 的跨盘异常; 同前缀的兄弟
    目录 (`C:\\ab` 与 `C:\\abc`) 不算包含。
    """
    child_key, parent_key = _path_key(child), _path_key(parent)
    return child_key == parent_key or child_key.startswith(parent_key + '\\')


def host_temp():
    """本次可用的 Windows 临时目录。

    普通 ACE 调用不附加 ASCII 条件; 需要 ASCII 的旧 worker 调用点用
    `ascii_scratch()`。不回退到写死的盘符路径, 拿不到就阻断。
    """
    path = as_host_path(tempfile.gettempdir())
    if not path.is_dir() or not os.access(str(path), os.W_OK):
        raise Blocked('Windows temporary directory is not usable')
    return path


def ascii_scratch(env=None):
    """ArcGIS 10.x py2 启动脚本/作业所需的纯 ASCII 暂存目录。

    优先读取环境变量 CUNGUI_ASCII_TEMP (供中文 Windows 用户名机器无需改系统
    TEMP 即可指定如 `D:\\Temp\\cungui_scratch` 的纯英文目录); 未设置时沿用
    `host_temp()` 并校验纯 ASCII。显式设置了非法/非 ASCII/工具目录内路径时直接
    Blocked, 不静默回退。

    这是既有具体调用点的约束, 不是全局 TEMP 前提:
    不满足时报告受影响的操作, 不要求设计人员改系统 TEMP。
    """
    environ = os.environ if env is None else env
    override = (environ.get(ENV_ASCII_TEMP) or '').strip()
    if override:
        try:
            path = as_host_path(override)
        except Blocked as exc:
            raise Blocked('%s is invalid (%s): %s' % (ENV_ASCII_TEMP, exc, override))
        if not str(path).isascii():
            raise Blocked('%s must be a pure ASCII Windows path: %s'
                          % (ENV_ASCII_TEMP, path))
        tool_root = Path(__file__).resolve().parent.parent
        if inside(path, tool_root):
            raise Blocked('%s must be outside the toolkit directory: %s'
                          % (ENV_ASCII_TEMP, path))
        try:
            os.makedirs(str(path), exist_ok=True)
        except OSError as exc:
            raise Blocked('Cannot create %s directory (%s): %s'
                          % (ENV_ASCII_TEMP, type(exc).__name__, path))
        if not path.is_dir() or not os.access(str(path), os.W_OK):
            raise Blocked('%s directory is not writable: %s'
                          % (ENV_ASCII_TEMP, path))
        return path
    path = host_temp()
    if not str(path).isascii():
        raise Blocked(
            'Windows TEMP must have an ASCII path for ArcGIS 10.x '
            '(set %s=D:\\Temp\\cungui_scratch to provide an ASCII directory)'
            % ENV_ASCII_TEMP)
    return path


# ---------------------------------------------------------------------------
# 宿主运行根与独占尝试目录
#
# 每次宿主调用都在**本次独占**的目录里跑: 子进程 cwd、作业文件、结果各自分开,
# 重试不共享任何可变结果。调用方给了仓外业务运行目录(通常已通过原有校验并创建)
# 就以它为运行根, 否则在 TEMP 下 mkdtemp 一个 `cungui-host-` 根——绝不从输入库父
# 目录、调用者 cwd 或工具目录推导默认根, 也绝不把 cwd 当作数据库/结果位置。
# ---------------------------------------------------------------------------

HOST_ROOT_PREFIX = 'cungui-host-'
HOST_LOG_NAME = 'host_worker.log'
HOST_PRIVATE_DIR = '_private'
CRASH_EXIT = 0xC0000409


def _tool_root():
    return Path(__file__).resolve().parent.parent


def host_run_root(evidence_dir=None, *, ascii=False):
    """本次宿主调用的运行根。

    `evidence_dir` 只接受调用方在**原有校验和目录创建成功以后**传入的、仓外的
    已存在业务目录 (--work-dir / --report-dir / --out-dir)。未提供时在
    `host_temp()` 下 `mkdtemp(prefix='cungui-host-')` 建独占根; `ascii=True` 时
    改用 `ascii_scratch()` (作业/结果需要 ASCII 通道)。TEMP 不可用或落在工具根
    下时安全失败, 不回退到 cwd。
    """
    tool_root = _tool_root()
    if evidence_dir is not None:
        root = as_host_path(evidence_dir)
        if not root.is_dir():
            raise Blocked('Host evidence directory does not exist: %s' % root.name)
        if same_path(root, tool_root) or inside(root, tool_root):
            raise Blocked('Host evidence directory must be outside the toolkit directory')
        return root
    base = ascii_scratch() if ascii else host_temp()
    if same_path(base, tool_root) or inside(base, tool_root):
        raise Blocked('Windows temporary directory resolves inside the toolkit directory')
    try:
        return Path(tempfile.mkdtemp(prefix=HOST_ROOT_PREFIX, dir=str(base)))
    except OSError as exc:
        raise Blocked('Cannot create the host run root (%s)' % type(exc).__name__)


def attempt_dir(parent, prefix='attempt-'):
    """在 parent 下建一个本次独占的尝试目录 (惰性创建 parent)。"""
    root = Path(parent)
    try:
        root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(root)))
    except OSError as exc:
        raise Blocked('Cannot create the host attempt directory (%s)'
                      % type(exc).__name__)


def _decode_host_output(data):
    """宿主流解码: 先严格 UTF-8, 再按 cp936 带 replace; 不回写父进程流。"""
    if not data:
        return ''
    if isinstance(data, str):
        return data
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return data.decode('cp936', 'replace')


def write_host_log(run_root, phase, attempt, returncode, streams):
    """把阶段、尝试序号、退出码与流正文写进私有 `host_worker.log`。

    写不成就返回 None——调用方报"日志不可用"这一事实, 不假称文件存在, 也不打印
    原始正文。二进制正文一律先解码成文本。
    """
    path = Path(run_root) / HOST_PRIVATE_DIR / HOST_LOG_NAME
    lines = ['phase=%s attempt=%d returncode=%d (0x%08X)'
             % (phase, attempt, returncode, returncode & 0xffffffff)]
    for label, data in streams:
        lines.append('--- %s ---' % label)
        if isinstance(data, bytes):
            lines.append(_decode_host_output(data))
        else:
            lines.append('%s' % (data,))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path), 'a', encoding='utf-8') as stream:
            stream.write('\n'.join(lines) + '\n')
    except OSError:
        return None
    return path


def _host_env(ascii_temp):
    env, facts = arcpy_env()
    env['TEMP'] = str(ascii_scratch() if ascii_temp else host_temp())
    env['TMP'] = env['TEMP']
    return env, facts


def _crash_code(code):
    return code is not None and (code & 0xffffffff) == CRASH_EXIT


def _raise_timeout(argv, timeout, out, err):
    raise subprocess.TimeoutExpired(argv, timeout, output=out, stderr=err)


def run_arcpy(make_argv, *, phase='read_or_staging', timeout, ascii_temp=False,
              attempt_parent=None, evidence_dir=None, merge_stderr=False,
              retry=True):
    """跑一次 py2 ArcPy 子进程; 返回 `(CompletedProcess, env_facts)`。

    `make_argv(attempt_dir)` 返回全绝对路径的 argv, 作业/结果文件按该目录组装;
    调用方以最后一次生成的作业路径读取结果。`attempt_parent` 有值时工作文件尝试
    目录在其下 mkdtemp, 与子进程私有 cwd 分开; 未传时用本次私有 cwd。

    只有 `read_or_staging` 阶段在 `0xC0000409` 崩溃时自动再跑一次; 第二次使用新的
    私有 cwd、作业目录与结果名。确定性失败、超时、启动异常都不重试。
    """
    root = host_run_root(evidence_dir,
                         ascii=ascii_temp and attempt_parent is None)
    env, facts = _host_env(ascii_temp)
    argv, code, out, err = [], None, b'', b''
    attempt = 0
    while True:
        attempt += 1
        cwd = attempt_dir(root / HOST_PRIVATE_DIR / 'scratch')
        work = attempt_dir(attempt_parent) if attempt_parent is not None else cwd
        argv = [str(item) for item in make_argv(work)]
        try:
            proc = subprocess.run(argv, cwd=str(cwd), env=env,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=timeout)
            code, out, err = (proc.returncode, getattr(proc, 'stdout', None) or b'',
                              getattr(proc, 'stderr', None) or b'')
        except subprocess.TimeoutExpired as exc:
            out = exc.output or b''
            err = exc.stderr or b''
            if merge_stderr and err:
                out += (b'\n' if out else b'') + err
                err = b''
            write_host_log(root, phase, attempt, 0,
                           [('timeout', '%ss' % timeout), ('stdout', out),
                            ('stderr', err)])
            shutil.rmtree(str(cwd), ignore_errors=True)
            _raise_timeout(argv, timeout, out, err)
        except OSError as exc:
            write_host_log(root, phase, attempt, 0,
                           [('startup_error', '%s: %s'
                             % (type(exc).__name__, getattr(exc, 'filename', '')))])
            shutil.rmtree(str(cwd), ignore_errors=True)
            raise
        if merge_stderr:
            out = out + ((b'\n' if out and err else b'') + err)
            err = b''
        if code != 0:
            write_host_log(root, phase, attempt, code,
                           [('stdout', out), ('stderr', err)])
        crashed = _crash_code(code)
        if crashed and retry and phase == 'read_or_staging' and attempt == 1:
            continue
        if not crashed and code == 0:
            # 无故障且结果目录保留在 attempt_parent 时, 只回收本次私有 cwd;
            # 本次自建的作业目录若为空也只删空目录 (非空留给证据/调用方)。
            if attempt_parent is not None:
                shutil.rmtree(str(cwd), ignore_errors=True)
                try:
                    work.rmdir()
                except OSError:
                    pass
        break
    return subprocess.CompletedProcess(argv, code, out, err), facts


def run_map_step(make_argv, *, kind, phase, timeout=900, attempt_parent=None,
                 evidence_dir=None):
    """出图链路的一步: 返回 `(code, stdout_text, stderr_text, attempts)`。

    `kind` 仅 `arcpy` / `arcobjects` / `pillow`; 保持原解释器与位数由调用方在
    argv 里给。仅 `read_or_staging` 在 `0xC0000409` 时重跑一次, 写/发布阶段只跑
    一次; 确定性非零不重试。超时与启动异常照旧抛出, 由调用方按既有分支处置。
    """
    if kind not in ('arcpy', 'arcobjects', 'pillow'):
        raise ValueError('unknown host step kind: %r' % (kind,))
    root = host_run_root(evidence_dir)
    argv, code, out, err, attempts = [], None, b'', b'', []
    attempt = 0
    while True:
        attempt += 1
        cwd = attempt_dir(root / HOST_PRIVATE_DIR / 'scratch')
        work = attempt_dir(attempt_parent) if attempt_parent is not None else cwd
        argv = [str(item) for item in make_argv(work)]
        try:
            proc = subprocess.run(argv, cwd=str(cwd),
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=timeout)
            code, out, err = (proc.returncode, getattr(proc, 'stdout', None) or b'',
                              getattr(proc, 'stderr', None) or b'')
        except subprocess.TimeoutExpired as exc:
            write_host_log(root, phase, attempt, 0,
                           [('timeout', '%ss' % timeout),
                            ('stdout', exc.output or b''),
                            ('stderr', exc.stderr or b'')])
            _raise_timeout(argv, timeout, exc.output or b'', exc.stderr or b'')
        except OSError as exc:
            write_host_log(root, phase, attempt, 0,
                           [('startup_error', type(exc).__name__)])
            raise
        attempts.append(code)
        if code != 0:
            write_host_log(root, phase, attempt, code,
                           [('stdout', out), ('stderr', err)])
        if _crash_code(code) and phase == 'read_or_staging' and attempt == 1:
            continue
        if code == 0:
            # 成功: 回收本次私有 cwd; 本次自建的作业目录为空时 rmdir, 非空保留。
            shutil.rmtree(str(cwd), ignore_errors=True)
            if attempt_parent is not None:
                try:
                    work.rmdir()
                except OSError:
                    pass
        break
    return code, _decode_host_output(out), _decode_host_output(err), attempts


def run_publish_move(argv, *, timeout=60, evidence_dir=None):
    """发布搬移: 固定 `commit_publish`, 一律只跑一次 (不重试)。"""
    root = host_run_root(evidence_dir)
    cwd = attempt_dir(root / HOST_PRIVATE_DIR / 'scratch')
    argv = [str(item) for item in argv]
    try:
        proc = subprocess.run(argv, cwd=str(cwd), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        write_host_log(root, 'commit_publish', 1, 0,
                       [('timeout', '%ss' % timeout),
                        ('stdout', exc.output or b'')])
        _raise_timeout(argv, timeout, exc.output or b'', exc.stderr or b'')
    if proc.returncode:
        write_host_log(root, 'commit_publish', 1, proc.returncode,
                       [('stdout', getattr(proc, 'stdout', None) or b''),
                        ('stderr', getattr(proc, 'stderr', None) or b'')])
    return proc


def git_rev_info(root, *args, timeout=60):
    """唯一的 git 读取: 返回 `(returncode, text)`; 启动/超时异常交给调用方映射。"""
    proc = subprocess.run(['git', '-C', str(root)] + [str(item) for item in args],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=timeout)
    return proc.returncode, proc.stdout.decode('utf-8', 'replace').strip()


def _copy_attempt_output(src, dst):
    if src.is_dir():
        if dst.exists():
            shutil.rmtree(str(dst))
        shutil.copytree(str(src), str(dst))
    elif src.is_file():
        shutil.copyfile(str(src), str(dst))


def _unique_path(path):
    """不覆盖已有证据: 同名存在时追加 .1/.2。"""
    path = Path(path)
    if not path.exists():
        return path
    index = 1
    while True:
        candidate = path.with_name('%s.%d' % (path.name, index))
        if not candidate.exists():
            return candidate
        index += 1


def run_arcpy_job(cmd, cwd, timeout, *, phase='read_or_staging',
                  rewrite=('staging', 'result', 'scratch'), merge_stderr=True):
    """首轮沿用调用方 job/结果路径; 仅崩溃后的第二轮新建独占 attempt。

    首轮行为与旧 ``launch`` 完全一致 (测试桩看到的就是这份 job/结果路径)。
    `read_or_staging` 收到 `0xC0000409` 时, 第二轮才建新 cwd、新作业目录与新
    结果名, 并复制一份该尝试专属 worker; job 只按已知键逐键显式改写绝对路径,
    禁止对 JSON 做全局文本替换。首轮崩溃现场 (结果/候选/日志) 原样保留为证据。

    第二轮成功后把 result 接回原位置; 只有结果明确 PASS 才把 staging 接回原
    候选位置, 让调用方既有发布逻辑继续使用首轮那个已知路径。
    """
    cmd = [str(item) for item in cmd]
    first = {}

    def first_argv(attempt):
        first['work'] = attempt
        return cmd

    # 首轮: 完全沿用调用方的 job/结果/staging, 与旧 launch 可观察行为一致。
    proc, facts = run_arcpy(first_argv, phase=phase, timeout=timeout,
                            ascii_temp=True, attempt_parent=cwd,
                            merge_stderr=merge_stderr, retry=False)
    if phase != 'read_or_staging' or not _crash_code(proc.returncode):
        return proc, facts

    worker_path, job_path = Path(cmd[1]), Path(cmd[2])
    base = json.loads(job_path.read_text(encoding='utf-8'))
    base_result = Path(base.get('result', '')) if base.get('result') else None
    if base_result is not None and base_result.is_file():
        # 首轮可能留下半截结果; 移到私有证据名, 避免第二轮失败时被误读成本轮结果。
        try:
            os.replace(str(base_result),
                       str(_unique_path(Path(cwd) /
                                        ('attempt1_%s_result.json' % worker_path.stem))))
        except OSError:
            pass
    # 首轮 staging 不能留到第二轮 copy-back 时被覆盖: 先移进首轮作业目录留证。
    staging = base.get('staging')
    if isinstance(staging, str) and staging and first.get('work'):
        try:
            source = Path(staging)
            if source.exists():
                shutil.move(str(source), str(_unique_path(
                    Path(first['work']) /
                    ('attempt1_%s_staging' % worker_path.stem))))
        except OSError:
            pass
    attempts = []

    def make_argv(attempt):
        for extra in worker_path.parent.glob('*.py'):
            shutil.copyfile(str(extra), str(attempt / extra.name))
        copied = attempt / worker_path.name
        payload = dict(base)
        mapping = {}
        for key in rewrite:
            value = payload.get(key)
            if not isinstance(value, str) or not value:
                continue
            target = attempt / ('%s__%s' % (key, Path(value).name))
            mapping[key] = (target, Path(value))
            payload[key] = host_path(target)
        new_job = attempt / 'job.json'
        new_job.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                           encoding='utf-8')
        attempts.append((Path(payload.get('result', '')), mapping))
        return [cmd[0], host_path(copied), host_path(new_job)]

    proc2, facts2 = run_arcpy(make_argv, phase=phase, timeout=timeout,
                              ascii_temp=True, attempt_parent=cwd,
                              merge_stderr=merge_stderr, retry=False)
    if proc2.returncode == 0 and attempts:
        result_path, mapping = attempts[-1]
        if result_path.is_file() and 'result' in mapping:
            _copy_attempt_output(result_path, mapping['result'][1])
        data = None
        if result_path.is_file():
            try:
                data = json.loads(result_path.read_text(encoding='utf-8'))
            except (ValueError, OSError):
                data = None
        passed = isinstance(data, dict) and (
            data.get('workerStatus') == 'PASS' or data.get('status') == 'PASS'
            or data.get('ok') is True)
        if passed:
            for key, (src, dst) in mapping.items():
                if key in ('result', 'scratch'):
                    continue
                if src.exists():
                    _copy_attempt_output(src, dst)
    return proc2, facts2


# ---------------------------------------------------------------------------
# ArcPy 子进程环境: 宿主重建环境后要补的两处
#
# 受限宿主重建子进程环境时会把 PATH 从全量塌缩到 System32
# 一类项, 连 COMMONPROGRAMFILES 也不设 (PATH + COMMONPROGRAMFILES 仅满足 ACE
# 最小运行集, 不含 ArcGIS bin 目录)。`cli/cungui.cmd` 只补 PATH 里的
# PowerShell 目录与 COMMONPROGRAMFILES, **不补 ArcGIS 的 bin**——于是 ArcPy 的
# Personal GDB 工作空间工厂找不到自己的 DLL: 建库 `CreatePersonalGDB` 报
# ERROR 999999 (错误串为空), 既有 `.mdb` 内的 DDL 静默失败, 而 File GDB 建库与
# 「列既有 .mdb 的目录」照常——症状看起来像"读库失败", 实际是个人 GDB 的
# 建库与 DDL 全废。
#
# 放在这里而不是 `.cmd`: 启动器字节按 `.gitattributes` 冻结, 且这一段服务的是
# **ArcPy 子进程**, 不是 PowerShell/ACE 通路。正常桌面 (ArcGIS 已把 bin 写进
# 系统 PATH) 上补的是空集, 是 no-op。
# ---------------------------------------------------------------------------

ARCGIS_REGISTRY_KEYS = tuple(
    key for ver in ARCGIS_VERSIONS
    for key in (r'SOFTWARE\Wow6432Node\ESRI\Desktop' + ver,
                r'SOFTWARE\ESRI\Desktop' + ver))


def _registry_value(key, name):
    """读 HKLM 下一个键的值; 非 Windows 或读不到返回 None。"""
    if os.name != 'nt':
        return None
    try:
        import winreg
    except ImportError:                      # pragma: no cover - 非 Windows
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:
            value, _kind = winreg.QueryValueEx(handle, name)
    except OSError:
        return None
    return value


def _registry_install_dir():
    """注册表里的 ArcGIS Desktop 安装目录; 非 Windows 或读不到返回 None。

    按 `ARCGIS_REGISTRY_KEYS` (10.8 → 10.1) 顺序查 `InstallDir`: 目录存在立即
    返回; 注册表残留了值但目录已不存在时, 记首个非空值作兜底 (不因此改判成
    "没装 ArcGIS")。
    """
    first = None
    for key in ARCGIS_REGISTRY_KEYS:
        value = _registry_value(key, 'InstallDir')
        if not value:
            continue
        path = Path(value)
        if path.is_dir():
            return path
        if first is None:
            first = path
    return first


def _desktop_sort_key(path):
    """`ArcGIS/Desktop10.x` 的排序键; 不认识的目录名排最后。"""
    match = re.search(r'Desktop(\d+)\.(\d+)$', path.name, re.IGNORECASE)
    if not match:
        return (0, 0, path.name)
    return (int(match.group(1)), int(match.group(2)), path.name)


def arcgis_install_dir():
    """ArcGIS Desktop 安装目录: 注册表为准, 读不到再按标准路径探测。

    文件系统兜底按解析出的版本号降序挑选: 原实现 `sorted(glob(...))` 是字典序
    升序, 会先命中 `Desktop10.1` 而不是 `Desktop10.8`。
    """
    found = _registry_install_dir()
    if found is not None:
        return found
    for root in (os.environ.get('ProgramW6432'),
                 os.environ.get('ProgramFiles(x86)'),
                 os.environ.get('ProgramFiles')):
        if not root:
            continue
        try:
            candidates = sorted(Path(root).glob('ArcGIS/Desktop*'),
                                key=_desktop_sort_key, reverse=True)
        except OSError:
            continue
        for candidate in candidates:
            if candidate.is_dir():
                return candidate
    return None


def _registry_python_dir(ver):
    """注册表 `Python<ver>` 的 `PythonDir`(py2.7 的**父**目录); 读不到返回 None。"""
    for key in (r'SOFTWARE\Wow6432Node\ESRI\Python' + ver,
                r'SOFTWARE\ESRI\Python' + ver):
        value = _registry_value(key, 'PythonDir')
        if value:
            return value
    return None


def _probe_arcgis_python():
    """按 10.8 → 10.1 探测实际存在的 py2.7 解释器; 全都没有返回 None。

    `PythonDir` 是父目录 (本机实测 `Python10.8` → `C:\\Python27\\`), 因此先拼
    `ArcGIS<ver>\\python.exe`, 再看该目录下的 `python.exe`; 最后看默认 py27 根
    目录, 以覆盖注册表缺失的自定义盘符安装。
    """
    for ver in ARCGIS_VERSIONS:
        py_dir = _registry_python_dir(ver)
        if py_dir:
            for candidate in (Path(py_dir) / ('ArcGIS' + ver) / 'python.exe',
                              Path(py_dir) / 'python.exe'):
                if candidate.is_file():
                    return str(candidate)
        for root in ARCGIS_PY27_ROOTS:
            candidate = Path(root) / ('ArcGIS' + ver) / 'python.exe'
            if candidate.is_file():
                return str(candidate)
    return None


def resolve_arcgis_python(explicit=None, env=None):
    """解析要启动的 ArcGIS py2.7 解释器 (严格优先级, 不静默回退)。

    1) 显式参数 (`--arcgis-python`) 非空 → 原样返回, **不检查存在**;
    2) `CUNGUI_ARCGIS_PYTHON` 非空 → 原样返回;
    3) 非 Windows → `FALLBACK_ARCGIS_PYTHON`, 零注册表/磁盘操作;
    4) Windows 上按 10.8 → 10.1 探测;
    5) 全都没命中 → `FALLBACK_ARCGIS_PYTHON`。

    1、2 两条不校验 `.is_file()`: 用户配错路径时要让下游报出**那个路径**,
    偷偷回退到本机 10.8 会把配置错误永远藏起来。
    """
    if explicit is not None:
        text = str(explicit).strip()
        if text:
            return text
    environ = os.environ if env is None else env
    configured = (environ.get(ENV_ARCGIS_PYTHON) or '').strip()
    if configured:
        return configured
    if os.name != 'nt':
        return FALLBACK_ARCGIS_PYTHON
    found = _probe_arcgis_python()
    if found:
        return found
    return FALLBACK_ARCGIS_PYTHON


def _env_lookup(env, target):
    """在普通字典中按大小写无关查找环境变量，返回 `(原键名或 None, 去首尾空白后的值)`。"""
    folded = target.upper()
    for key in env:
        if key.upper() == folded:
            return key, (env.get(key) or '').strip()
    return None, ''


def _resolve_x86_common(env, install, existing_x86):
    """解析 32 位 ArcPy 的共享 Common Files 目录。

    已有非空环境变量由调用方保持原样；需要补值时使用此处解析结果，
    DLL 搜索路径则独立优先采用实际含 `ArcGIS\\bin` 的候选目录（防自定义盘空同名目录遮蔽）。
    候选优先级: 已有非空 x86 环境值 → 宿主 ProgramFiles(x86)\\Common Files →
    安装树旁 install.parent.parent\\Common Files → SystemDrive 约定 x86 路径。
    """
    raw = []
    if existing_x86:
        raw.append(Path(existing_x86))
    _pf_key, pf86 = _env_lookup(env, 'ProgramFiles(x86)')
    if pf86:
        raw.append(Path(pf86) / 'Common Files')
    raw.append(install.parent.parent / 'Common Files')
    _sd_key, sys_drive = _env_lookup(env, 'SystemDrive')
    drive_prefix = (sys_drive or 'C:').rstrip('\\/') + '\\'
    raw.append(Path(drive_prefix) / 'Program Files (x86)' / 'Common Files')

    candidates = []
    seen = set()
    for item in raw:
        key = _path_key(str(item))
        if key not in seen:
            seen.add(key)
            candidates.append(item)
    for item in candidates:
        if (item / 'ArcGIS' / 'bin').is_dir():
            return item
    for item in candidates:
        if item.is_dir():
            return item
    return None


def arcpy_env(base=None):
    """给 ArcPy 子进程用的环境: 缺才补 `bin`、`COMMONPROGRAMFILES` 与 32 位那一份。

    返回 `(env, facts)`。`facts` 是**事实**, 供报告引用, 不参与判定:

        {'installDir': <str|None>, 'installDirFound': <bool>, 'pathAdded': [<dir>],
         'pathAlreadyHad': [<dir>], 'commonProgramFiles': <str|None>,
         'commonProgramFilesFilled': <bool>, 'commonProgramFilesX86': <str|None>,
         'commonProgramFilesX86Filled': <bool>}

    已有非空环境变量保持原样；需要补值时按大小写无关查找原键并原地回填，不制造异形重复键。
    DLL 搜索路径独立优先采用实际含 `ArcGIS\\bin` 的共享目录。
    找不到 ArcGIS 时原样返回, 让 ArcPy 用自己报错, 不伪造路径。
    """
    env = dict(os.environ if base is None else base)
    facts = {'installDir': None, 'installDirFound': False, 'pathAdded': [],
             'pathAlreadyHad': [], 'commonProgramFiles': None,
             'commonProgramFilesFilled': False, 'commonProgramFilesX86': None,
             'commonProgramFilesX86Filled': False}
    install = arcgis_install_dir()
    if install is None:
        return env, facts
    facts['installDir'] = str(install)
    facts['installDirFound'] = True

    x86_key, x86_val = _env_lookup(env, 'COMMONPROGRAMFILES(x86)')
    cpf_key, cpf_val = _env_lookup(env, 'COMMONPROGRAMFILES')
    common = _resolve_x86_common(env, install, x86_val)

    path_key, _ = _env_lookup(env, 'PATH')
    target_path_key = path_key or 'PATH'
    candidates = [install / 'bin']
    if common is not None:
        candidates.append(common / 'ArcGIS' / 'bin')
    current_path = env.get(target_path_key) or ''
    present = set(_path_key(item) for item in
                  current_path.split(os.pathsep) if item.strip())
    missing = []
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        if _path_key(str(candidate)) in present:
            facts['pathAlreadyHad'].append(str(candidate))
        else:
            missing.append(str(candidate))
            facts['pathAdded'].append(str(candidate))
    if missing:
        env[target_path_key] = os.pathsep.join(
            missing + ([current_path] if current_path else []))

    if not cpf_val and common is not None:
        target_cpf = cpf_key or 'COMMONPROGRAMFILES'
        env[target_cpf] = str(common)
        facts['commonProgramFilesFilled'] = True
        cpf_val = str(common)
    facts['commonProgramFiles'] = cpf_val or None

    if not x86_val and common is not None:
        target_x86 = x86_key or 'COMMONPROGRAMFILES(x86)'
        env[target_x86] = str(common)
        facts['commonProgramFilesX86Filled'] = True
        x86_val = str(common)
    facts['commonProgramFilesX86'] = x86_val or None
    return env, facts


def run_powershell(job, workdir, powershell_exe=None, *, evidence_dir=None):
    """写 UTF-8 job JSON → 调 adodb_mdb.ps1 → 读回结果 JSON (ok 必须为真)。

    job/out 文件用调用方给的 workdir 与命名; 子进程 cwd 是本次独占的尝试目录,
    与 workdir 分离。结果**只认**本次私有 `outJson`, 要求 `returncode == 0`、是
    对象且 `ok is True`; 不再从 stdout 抢救 JSON。失败抛 `Blocked`: 原始
    stdout/stderr 与 `error/errorInner` 只写私有 `host_worker.log`, 可见异常只带
    模式、退出码与真实存在的日志路径 (日志写不出就报"不可用", 不假称存在)。

    `powershell_exe` 是按名启动之外的**显式**位数选择（现仅 ArcObjects／出图链使用 `PS32`；
    ACE 与制表／`verify` 走默认解释器）; 不传即原命令 `powershell.exe`。按名字启动不能推定位数: 名字相同
    也可能是另一个位数, 所以需要 32 位的调用点必须显式给路径, 由调用方核实
    子进程实际位数——这里不做回落。
    """
    workdir = as_host_path(workdir)
    mode = job['mode']
    payload = dict(job)
    job_path = workdir / ('job_%d_%s.json' % (os.getpid(), mode))
    out_path = workdir / ('out_%d_%s.json' % (os.getpid(), mode))
    payload['outJson'] = str(out_path)
    try:
        job_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    except OSError as exc:
        raise Blocked('Cannot write the ACE job file (%s)' % type(exc).__name__)
    root = host_run_root(evidence_dir)
    cwd = attempt_dir(root / HOST_PRIVATE_DIR / 'scratch')
    phase = 'commit_publish' if mode in ('write', 'recentproj') else 'read_or_staging'
    command = [powershell_exe or 'powershell.exe', '-NoProfile', '-ExecutionPolicy',
               'Bypass', '-File', str(PS1), '-JobFile', str(job_path)]
    try:
        proc = subprocess.run(command, cwd=str(cwd), capture_output=True,
                              timeout=PS_TIMEOUT)
    except OSError as exc:
        write_host_log(root, phase, 1, 0,
                       [('startup_error', type(exc).__name__)])
        raise Blocked('Cannot start PowerShell for the ACE call (%s)'
                      % type(exc).__name__)
    except subprocess.TimeoutExpired as exc:
        write_host_log(root, phase, 1, 0,
                       [('timeout', '%ss' % PS_TIMEOUT),
                        ('stdout', exc.output or b''), ('stderr', exc.stderr or b'')])
        raise Blocked('ACE call timed out (mode=%s)' % mode)
    result = None
    if out_path.is_file():
        try:
            result = json.loads(out_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            result = None
    if proc.returncode != 0 or not isinstance(result, dict) \
            or result.get('ok') is not True:
        streams = [('stdout', proc.stdout or b''), ('stderr', proc.stderr or b'')]
        if isinstance(result, dict):
            streams.append(('error', result.get('error')))
            streams.append(('errorInner', result.get('errorInner')))
        log_path = write_host_log(root, phase, 1, proc.returncode, streams)
        note = ('; private diagnostics: %s' % log_path) if log_path \
            else '; private diagnostics unavailable'
        raise Blocked('ACE call failed (mode=%s, exit=%d)%s'
                      % (mode, proc.returncode, note))
    for leftover in (job_path, out_path):
        try:
            leftover.unlink()
        except OSError:
            pass
    shutil.rmtree(str(cwd), ignore_errors=True)
    return result


def run(cmd, timeout=900):
    """Run one external step; return (exit, UTF-8 stdout, UTF-8 stderr).

    The two output streams are decoded with ``replace`` so a half-written
    console code page can never raise in the caller."""
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    return proc.returncode, proc.stdout.decode('utf-8', 'replace'), \
        proc.stderr.decode('utf-8', 'replace')


def _as_list(value):
    """PowerShell 单行结果会被展开成对象, 统一成列表。"""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def ace_columns(db_win_path, workdir):
    """ACE 只读枚举一个 MDB 的全部用户表与列 (adSchemaColumns)。

    返回 {表名: {列名: 列信息}}; 系统表 (MSys*/GDB_*) 已滤除。这是唯一读取
    实现, 制表器与核验器都经它读列, 不另立第二份 ACE 通路。"""
    res = run_powershell({"mode": "columns", "db": db_win_path}, workdir)
    tables = {}
    for col in _as_list(res.get("columns")):
        tname = str(col.get("TABLE_NAME") or "")
        cname = str(col.get("COLUMN_NAME") or "")
        if not tname or tname.upper().startswith(("MSYS", "GDB_")) or not cname:
            continue
        tables.setdefault(tname, {})[cname] = col
    return tables


def use_utf8_stdio():
    """受影响 py3 CLI 的 stdout/stderr 显式按 UTF-8 写。

    不依赖调用者设置 `PYTHONIOENCODING`/`PYTHONUTF8`; 只重配具备
    `reconfigure` 的真实流, 测试用的替代流 (StringIO) 原样跳过。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding='utf-8')
        except (OSError, ValueError):
            # 流不可重配时保持原状: 编码由调用方环境决定, 不因此中断命令。
            pass


# 导入时解析一次 (只读注册表/磁盘判断, 不启动子进程): 全仓引用
# `host_env.DEFAULT_ARCGIS_PYTHON` 的脚本自动获得 10.8 → 10.1 探测结果。
DEFAULT_ARCGIS_PYTHON = resolve_arcgis_python()
