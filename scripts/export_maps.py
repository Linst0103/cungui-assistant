#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Runtime map export for one village: three figures, one .mxd + one A4 JPEG each.

This is the entry point.  It sequences the three halves of the pipeline and
stops at the first failure (fail-closed).  Existing deliverables are never
overwritten: they are moved into `<outdir>/历史版本/` with a timestamp first
(re-running after a data change is frequent, so the
old figures must be kept, not refused).  `--on-existing=stop` restores the
old "refuse to run" behaviour.

  scripts/arcmap_export_p3.py      py2 + arcpy   precheck / link / tables / deliver
  scripts/arcmap_layout_p3.ps1     32-bit PS     legend carrier + graphic tables
  scripts/arcmap_export_p3_post.py py3 + Pillow  JFIF dpi rewrite + page metrics

Order per figure (plan -> control -> current, strictly serial):

  precheck -> link -> [tables] -> legend placement -> deliver -> post

The legend placement step is a measure/place/verify loop.  ArcMap fits the
legend into its frame by choosing the column count itself, and it silently drops
rows when they do not fit, so the step places the frame on the contract's range,
exports, measures the content box on the page (including how many rows and
columns it drew, against the entry count), and translates the frame -- never
resizes it -- onto the requested alignment before verifying the result.  Only
the accepted placement is delivered.

The template .mxd is opened read-only; every write is a SaveAs/saveACopy to a
new path.  Intermediates (working copies, job JSONs, logs) live in
<work-dir>/_private, outside the repository.  The planning-table plan JSON
carries real cell text, so it is only ever written there.

--basemap takes ONE raster dataset path that ArcGIS can read (the user's own
imagery, e.g. a georeferenced TIFF).  It is added at the bottom of all three
figures and never enters the legend.  The dataset is only read: no conversion,
reprojection, clipping, resampling, pyramid building or statistics.  A basemap
that is requested but cannot be added fails the step instead of quietly
producing a vector-only figure; a run without --basemap reports the imagery as
"not requested", never as loaded.

Usage:
  cungui map-export --village-db <...>\\村庄规划数据库.mdb \\
      --tables-db <...>\\规划表格.mdb --title "<图名>" \\
      --basemap <...>\\img1.tif --outdir <...>\\出图目录
"""

import argparse
import csv
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from map_legend import FIGURES

import host_env
import result_block

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TEMPLATE_DIR = ROOT / 'templates' / 'map'
GHDL_CODE_CSV = ROOT / 'workflow_rules' / '规划地类代码表.csv'
ARCGIS_PYTHON = host_env.DEFAULT_ARCGIS_PYTHON
PS32 = host_env.PS32
# The Pillow interpreter is the interpreter running this script unless the
# caller names another one; `--pillow-python` is still honoured.
PILLOW_PYTHON_DEFAULT = None

# Exit-code contract shared with the single-step scripts: 0 =
# the step succeeded, 1 = a CLEAN failure (a gate or self-check said no, or the
# step raised) -- deterministic, so re-running it decides the same way.  Any
# other code is a host-level crash (ArcObjects 10.8 dies with 0xC0000409 =
# 3221226505 now and then), which is the only case worth a retry.
CLEAN_FAILURE_EXIT = 1

# Which classes count as construction land for the legend naming depth rule:
# the class itself or any of its ancestors is one of these 1st-level codes, plus
# 空闲地, which sits directly under 其他土地 (23) and is construction land on its
# own.  06 农业设施建设用地 is NOT in the set: the guide's appendix C files it
# under 农用地 and the 3rd-survey land-use conversion rules exclude it explicitly,
# so 农村道路/设施农用地 may merge up to their 1st-level class.  The rule and its
# rationale is defined in `templates/map/contract.json`.
CONSTRUCTION_TOPS = ('07', '08', '09', '10', '11', '12', '13', '14', '15', '16')
CONSTRUCTION_EXACT = ('2301',)

BACKUP_DIRNAME = '历史版本'
# 失败图种的隔离子目录（在 <work-dir>/_private 下）：没通过 post 认证、或动态维护图
# 没标上维护日期的同名文件一律挪出交付目录，留在这里给排障用。
ISOLATED_DIRNAME = '未通过认证'
CM_PER_PT = 0.0352778


def legend_pitch_cm(contract):
    """Row pitch the legend is asked to draw at, in cm.

    The contract's own patch height plus vertical gap (26 pt at 9.5 pt labels).
    The legend is verified against it because ArcMap shrinks the items to fit its
    frame when the requested column count cannot hold them -- measured on 10.8
    host: 19 entries drawn in one 10.57 cm frame at a 0.55 cm pitch
    instead of 0.92.
    """
    lg = contract['legend']
    return (lg['patch_pt'][1] + lg['vgap_pt']) * CM_PER_PT


def load_merge_rule(path=None):
    """The legend naming table, read from the land-use code table.

    Returned as parallel arrays so the layout job stays a flat ASCII-escaped
    object.  The ArcObjects side resolves an entry name as the deepest class
    that covers every member of a symbol group, and it needs the code hierarchy
    to do that: names give the labels, codes give the depth, levels give the
    '(一级)' style suffix the report prints.
    """
    p = Path(path) if path else GHDL_CODE_CSV
    if not p.is_file():
        raise SystemExit('class code table not found: %s' % p)
    names, codes, levels = [], [], []
    with p.open(encoding='utf-8-sig', newline='') as fh:
        for row in csv.DictReader(fh):
            names.append(row['name'].strip())
            codes.append(row['code'].strip())
            levels.append(row['level'].strip())
    if not names:
        raise SystemExit('class code table is empty: %s' % p)
    return {'names': names, 'codes': codes, 'levels': levels,
            'constructionTops': list(CONSTRUCTION_TOPS),
            'constructionExact': list(CONSTRUCTION_EXACT)}


def legend_range(contract, fig):
    """[left, bottom, width, height] in page cm: the box placed and checked."""
    return [float(v) for v in contract['legend']['range_cm'][fig]]


def legend_judge(contract, fig, entries):
    """The post job's legend block: what to measure and what to require."""
    lg = contract['legend']
    return {'range_cm': legend_range(contract, fig),
            'window_pad_cm': float(lg.get('window_pad_cm', 0.4)),
            'require': lg['require'],
            'reference_cm': lg['reference_cm'],
            'entries': int(entries),
            'row_pitch_cm': legend_pitch_cm(contract),
            'patch_h_cm': lg['patch_pt'][1] * CM_PER_PT}


def basemap_block(requested, link_bm, reopen_bm):
    """figures.<fig>.basemap: what was asked, what link added, what the
    delivered file reads back as.

    Without --basemap every field is None, i.e. "not applicable": a run that
    never asked for imagery must not look like a figure whose imagery loaded.
    With --basemap the flags are booleans read from the actual .mxd -- `added`,
    `visible`, `bottom`, `source_matches` and `frame_unchanged` from the link
    step, `reopen_ok` and `in_legend` from reopening the deliverable.
    """
    if not requested:
        return {'requested': False, 'added': None, 'visible': None,
                'bottom': None, 'source_matches': None, 'frame_unchanged': None,
                'reopen_ok': None, 'in_legend': None}
    link_bm = link_bm or {}
    reopen_bm = reopen_bm or {}
    return {
        'requested': True,
        'added': link_bm.get('added'),
        'visible': link_bm.get('visible'),
        'bottom': link_bm.get('bottom'),
        'source_matches': link_bm.get('source_matches'),
        'frame_unchanged': link_bm.get('frame_unchanged'),
        'reopen_ok': (None if not reopen_bm else bool(
            reopen_bm.get('present') and reopen_bm.get('visible')
            and reopen_bm.get('bottom') and reopen_bm.get('broken') is False
            and reopen_bm.get('source_matches'))),
        'in_legend': reopen_bm.get('in_legend') if reopen_bm else None,
    }


def picture_spec(contract):
    """Where the wind rose must be, and what its ink has to show there.

    The picture is embedded in the template, so a wrong or emptied element draws
    a blank patch and no gate in arcpy can see it.  The post step measures the
    element's box on the export; `centre_ref_cm` is the SCALE BAR's horizontal
    centre (50.982), not the box's own centre --
    the box is deliberately offset so that the drawn graphic, which sits off
    centre inside its own jpg, lands on the scale bar.
    """
    pic = contract.get('picture') or {}
    if not pic.get('element'):
        return None
    x, y, w, h = pic['box_cm']
    return {'element': pic['element'],
            'box_cm': [x, y, w, h],
            'min_ink_pct': float(pic.get('min_ink_pct', 1.0)),
            'centre_ref_cm': float(pic['centre_ref_cm']),
            'centre_tol_cm': float(pic.get('centre_tol_cm', 0.1))}


def format_maint_date(text):
    """'2026-09' -> '2026年09月'。日期用 ASCII 传进来，中文只在脚本内拼。

    动态维护的月份来自命令行，命令行里不出现中文（仓库的既有约束）；月份必须
    能被解析，解析不了就整轮停下，不能出一张没有时间的图。
    """
    m = re.match(r'^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*月?\s*$', text or '')
    if not m:
        raise ValueError('--maint-date 应形如 2026-09，收到 %r' % text)
    year, month = int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        raise ValueError('--maint-date 的月份超出 1..12：%r' % text)
    return u'%04d年%02d月' % (year, month)


def apply_maint_date(args, contract, jpg, work):
    """在交付图上补「动态维护时间」这一行（图框外，见 contract.maint_date）。

    返回 (报告块, 是否成功)。只有传了 --maint-date 才会走到这里——新编村规等
    不传，模板与图都不受影响。
    """
    spec = contract.get('maint_date')
    if not spec:
        return {'error': 'contract has no maint_date block'}, False
    job = {'jpeg': str(jpg), 'outDir': str(work),
           'page': [contract['page']['width_cm'], contract['page']['height_cm']],
           'band': spec['band_probe_cm'],
           'right_cm': spec['right_cm'],
           'font_pt': spec.get('font_pt', 24),
           'date': format_maint_date(args.maint_date),
           'quality': 95}
    job_path = write_job(work / ('job_stamp_%s.json' % jpg.stem), job)
    res_path = work / 'stamp_result.json'
    if res_path.exists():
        res_path.unlink()
    _select('pillow', 'commit_publish')
    code, out, err = run([args.pillow_python,
                          str(ROOT / 'scripts' / 'stamp_maint_date.py'),
                          str(job_path)])
    if _host_crash(code):
        # 维护日期这一步写在交付图上: 宿主崩在这里, 交付目录已经不是原样。
        HOST_CRASHES.append(('maint_date', code, 'commit_publish'))
    res = load_json(res_path) if res_path.is_file() else None
    if res is not None:
        os.replace(res_path, work / ('stamp_%s.json' % jpg.stem))
    return ({'exit': code, 'result': res,
             'stderr': err.strip().splitlines()[-4:]},
            code == 0 and bool(res) and res.get('replaced') is True)


def table_seam_spec(contract, plan_json):
    """Where the planning table's last rule has to land (post-processing judge).

    Previously observed: the last rule of 空间功能结构调整表
    sits ~4 px above the bottom band rule.  The table box was moved down in the
    contract; this spec lets the page be checked instead of trusted: the table's
    last horizontal rule must reach the band rule with no white row between.

    Only geometry is taken from the plan JSON (x span, yBottom).  That file also
    carries the real cell text, which is never copied into the report.
    """
    plan = load_json(plan_json)
    kj = [t for t in (plan.get('tables') or []) if t.get('key') == 'KJ']
    if not kj:
        return None
    kj = kj[0]
    return {'x_cm': [kj['x0'], kj['x1']],
            'y_table_cm': kj['yBottom'],
            'y_rule_cm': contract['table']['bottom_rule_cm'],
            'row_h_cm': kj['rowH'],
            'tol_px': int(contract['table'].get('seam_tol_px', 2))}


def park_existing(paths, outdir, stamp):
    """Move existing deliverables into <outdir>/历史版本/ with a timestamp.

    Never deletes: a re-run must not be able to lose a delivered figure.  The
    move happens before the precheck, whose "no existing output" gate then
    still guards against writing on top of something.
    """
    bdir = outdir / BACKUP_DIRNAME
    moved = []
    for p in paths:
        if not p.exists():
            continue
        bdir.mkdir(parents=True, exist_ok=True)
        target = bdir / ('%s_%s%s' % (p.stem, stamp, p.suffix))
        n = 1
        while target.exists():
            n += 1
            target = bdir / ('%s_%s_%d%s' % (p.stem, stamp, n, p.suffix))
        os.replace(str(p), str(target))
        moved.append({'from': str(p), 'to': str(target)})
    return moved


def isolate_failed_outputs(fig, out_mxd, out_jpg, work):
    """把没通过认证的图纸从交付目录挪进 `<work-dir>/_private` 下的隔离目录留证。

    走到这里说明这张图已经写过一次交付目录（deliver 落盘），但 post 自检没过、
    或动态维护图没标上维护日期。这样的图既不是本轮成果、又占了交付目录里的同名
    位置：留着会被下一轮的 park_existing 当旧成果备份、也可能被当成可交付件发出
    去。所以一律移走，交付目录里不许有半成品。

    用 `shutil.move` 而不是 `os.replace`：省略 `--work-dir` 时 work 在系统临时盘、
    outdir 在项目盘，跨卷 rename 会失败。返回改写后的 `files`——磁盘上真实存在的
    新路径，从没生成过的位置给 `None`，`agent_detail.json` 的 failed 项因此不会
    留下指向已移走文件的悬空路径。
    """
    target_dir = Path(work) / ISOLATED_DIRNAME / fig
    isolated = {'mxd': None, 'jpg': None}
    for key, source in (('mxd', Path(out_mxd)), ('jpg', Path(out_jpg))):
        if not source.is_file():
            continue
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / source.name
        n = 1
        while target.exists():
            n += 1
            target = target_dir / ('%s_%d%s' % (source.stem, n, source.suffix))
        shutil.move(str(source), str(target))
        isolated[key] = str(target)
    return isolated


def parse_figures(text):
    """`--figures` 的值 -> (图种列表, 问题说明)。

    图种只能取 FIGURES 里的名字, 逗号分隔; 空值、空项、未知图种、重复图种一律
    在**写前**拒绝——选定图种才动它的同名输出与历史备份, 猜一个默认值会让用户
    以为没选的那两张也跟着更新。
    """
    if not text or not str(text).strip():
        return [], ('--figures 不能为空；可选 %s，逗号分隔'
                    % ','.join(FIGURES))
    selected, unknown, repeated = [], [], []
    for raw in str(text).split(','):
        name = raw.strip()
        if not name:
            return [], ('--figures 含有空项（逗号之间不能为空）：%r' % text)
        if name not in FIGURES:
            unknown.append(name)
        elif name in selected:
            repeated.append(name)
        else:
            selected.append(name)
    if unknown:
        return [], ('--figures 有未知图种 %s；只能取 %s'
                    % (','.join(unknown), ','.join(FIGURES)))
    if repeated:
        return [], ('--figures 图种重复 %s；每个图种只写一次'
                    % ','.join(repeated))
    return selected, None


def validate_contract_figures(contract, figures):
    """校验出图契约对本次请求图种的声明是否齐全。

    只检查 ``figures`` 中请求图种对应的 ``templates.<图种>.file`` 与
    ``filenames.<图种>`` 非空字符串；按请求顺序收集全部缺失项，不校验未请求
    图种，也不回显契约中的其他内容。返回 ``(missing_figs, items)``。
    """
    if not isinstance(contract, dict):
        return list(figures), ['contract']

    templates = contract.get('templates')
    filenames = contract.get('filenames')
    templates_ok = isinstance(templates, dict)
    filenames_ok = isinstance(filenames, dict)

    items = []
    missing_figs = []
    if not templates_ok:
        items.append('templates')
    if not filenames_ok:
        items.append('filenames')

    for fig in figures:
        fig_missing = False
        if not templates_ok:
            fig_missing = True
        else:
            spec = templates.get(fig)
            if not isinstance(spec, dict):
                items.append('%s (templates.%s)' % (fig, fig))
                fig_missing = True
            else:
                file_val = spec.get('file')
                if not isinstance(file_val, str) or not file_val.strip():
                    items.append('%s (templates.%s.file)' % (fig, fig))
                    fig_missing = True

        if not filenames_ok:
            fig_missing = True
        else:
            fname = filenames.get(fig)
            if (fig not in filenames or not isinstance(fname, str)
                    or not fname.strip()):
                items.append('%s (filenames.%s)' % (fig, fig))
                fig_missing = True

        if fig_missing:
            missing_figs.append(fig)

    return missing_figs, items


def figure_requires_tables(contract, fig):
    u"""按模板契约 ``templates.<fig>.tables`` 判断单个图种是否需要规划表格库。

    表格库只是规划图（平面表格内容）的输入：现状图与管控边界图不画表，凭
    有效空间库就能单出草稿。判据只读契约，不硬编码图种名——自定义
    ``--template-dir`` 里哪个图种声明了 ``tables: true``，哪个就要表格库。
    """
    if not isinstance(contract, dict):
        return False
    templates = contract.get('templates')
    if not isinstance(templates, dict):
        return False
    spec = templates.get(fig)
    return bool(isinstance(spec, dict) and spec.get('tables'))


def figures_requiring_tables(contract, figures):
    u"""本次请求图种中契约声明需要规划表格库的那些（保持请求顺序）。"""
    return [fig for fig in figures if figure_requires_tables(contract, fig)]


def resolve_pillow(explicit):
    """Pillow 解释器: 显式指定优先, 否则就是当前解释器。"""
    return explicit or sys.executable


def check_pillow(python):
    """Pillow 是否可用 -> None 或一句写前说明 (不起 ArcObjects, 不写任何图)。"""
    try:
        code, _out, _err, _attempts = host_env.run_map_step(
            lambda _attempt: [python, '-c', 'import PIL.Image'],
            kind='pillow', phase='read_or_staging', timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return ('--pillow-python 无法执行 (%s)：%s' % (type(exc).__name__, python))
    if code != 0:
        return ('--pillow-python 缺少 Pillow（PIL.Image 导入失败）：%s；请改用装'
                '了 Pillow 的 python.exe，或用 --pillow-python 指定' % python)
    return None


def figure_paths(outdir, contract, fig):
    """本图种实际交付的 (mxd, jpg) 路径; 图纸名的取法与主流程完全一致。"""
    stem = outdir.name.replace('村庄规划出图', '') or '村'
    suffix = contract['filenames'][fig]
    return outdir / ('%s%s.mxd' % (stem, suffix)), outdir / ('%s%s.jpg' % (stem, suffix))


def stop_conflicts(outdir, contract, figures, on_existing):
    """`--on-existing stop` 时已存在的交付图; 非 stop 或没有冲突时为空。"""
    if on_existing != 'stop':
        return []
    found = []
    for fig in figures:
        mxd, jpg = figure_paths(outdir, contract, fig)
        for path in (mxd, jpg):
            if path.exists():
                found.append(str(path))
    return found


def _select(kind, phase):
    """按角色显式选宿主步类型与阶段; run/run_retry 只读这个上下文。"""
    _STEP['kind'] = kind
    _STEP['phase'] = phase
    # 最终发布阶段一次写到底: 不重建 job、不改输出路径、不重试。
    _STEP['rewrite'] = phase != 'commit_publish'


_STEP = {'kind': 'arcpy', 'phase': 'read_or_staging', 'rewrite': False}
_DELIVER = {'final': False}
# 本步**写**出去的文件键; `jpeg` 不在这里: post／stamp 只把它当输入原地改写
# (JFIF 密度、维护日期戳), 当成输出键重定址, 下一步就会去尝试目录里找一个不存在
# 的图。
_OUT_KEYS = ('saveCopy', 'planOut', 'saveAs', 'outMxd', 'outJpg')
_RESULT_NAMES = ('post_result.json', 'stamp_result.json',
                 'ps_layout_result.json', 'ps_layout.txt')


def _job_index(cmd):
    """argv 里最后一个 .json 就是作业文件 (py2/pillow 末参, PS 的 -JobFile)。"""
    for index in range(len(cmd) - 1, -1, -1):
        if str(cmd[index]).lower().endswith('.json'):
            return index
    return None


def _step_parent(cmd):
    """attempt 作业目录落在原 outDir 下, 成功恢复后再回收空目录。"""
    index = _job_index(cmd)
    if index is not None:
        try:
            payload = json.loads(Path(cmd[index]).read_text(encoding='utf-8'))
            out_dir = payload.get('outDir')
            if isinstance(out_dir, str) and Path(out_dir).is_dir():
                return Path(out_dir)
        except (ValueError, OSError):
            pass
    return Path(tempfile.mkdtemp(prefix='export-step-'))


def _rewrite_job(cmd, attempt):
    """把本尝试的 job 复制进 attempt, 只逐键改写显式输出键; 只读键不动。"""
    index = _job_index(cmd)
    if index is None or attempt is None:
        return list(cmd), None
    job_path = Path(cmd[index])
    if not job_path.is_file():
        return list(cmd), None
    try:
        payload = json.loads(job_path.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return list(cmd), None
    mapping = {}
    for key in ('outDir',) + _OUT_KEYS:
        value = payload.get(key)
        if not isinstance(value, str) or not value:
            continue
        original = Path(value)
        if key != 'outDir' and original.suffix.lower() == '.mxd':
            # MXD 一律原地落盘, 不随尝试目录迁移。ArcObjects 的 SaveAs 以 MXD
            # **自身所在目录**为基准写数据源相对路径(`_private/ps_layout.txt`
            # 记录 `RelativePaths property absent on IMapDocument`, 关不掉),
            # 先写进 attempt 再搬回原目录, 相对步数就错一层: deliver 重新打开时
            # 5 个图层与底图断源(G2_broken/G5_basemap)。MXD 都是 `_private/` 里的
            # 中间件, 不参与发布, 原地重跑即覆盖, 不需要尝试隔离。
            continue
        target = Path(attempt) if key == 'outDir' else Path(attempt) / original.name
        mapping[key] = (target, original)
        payload[key] = host_env.host_path(target)
    new_job = Path(attempt) / job_path.name
    new_job.write_text(json.dumps(payload, ensure_ascii=True, indent=1),
                       encoding='ascii')
    argv = list(cmd)
    argv[index] = host_env.host_path(new_job)
    return argv, {'attempt': Path(attempt), 'payload': payload,
                  'mapping': mapping}


def _replace_path(src, dst):
    src, dst = Path(src), Path(dst)
    if src == dst or not src.exists():
        return
    if dst.exists():
        if dst.is_dir():
            shutil.rmtree(str(dst))
        else:
            dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(str(src), str(dst))
    else:
        shutil.copyfile(str(src), str(dst))


def _restore_attempt(meta, published):
    """把最后一次尝试的结果交回原 outDir; 仅成功时交回发布产物。"""
    attempt, payload, mapping = meta['attempt'], meta['payload'], meta['mapping']
    out_dir = mapping.get('outDir', (None, Path(payload.get('outDir') or attempt)))[1]
    if published:
        for key, (src, dst) in mapping.items():
            if key == 'outDir':
                continue
            if src.exists():
                _replace_path(src, dst)
    names = list(_RESULT_NAMES)
    if payload.get('figure') and payload.get('mode'):
        names.insert(0, 'result_%s_%s.json' % (payload['figure'], payload['mode']))
    for name in names:
        src = attempt / name
        if src.is_file():
            _replace_path(src, Path(out_dir) / name)


def _run_step(cmd, timeout):
    """一趟宿主步; read_or_staging 时每次尝试有自己的 job/outDir/结果。"""
    if not _STEP['rewrite']:
        return host_env.run_map_step(
            lambda _attempt: cmd, kind=_STEP['kind'], phase=_STEP['phase'],
            timeout=timeout)
    attempts = []

    def make_argv(attempt):
        argv, meta = _rewrite_job(cmd, attempt)
        attempts.append(meta)
        return argv

    result = host_env.run_map_step(
        make_argv, kind=_STEP['kind'], phase=_STEP['phase'],
        timeout=timeout, attempt_parent=_step_parent(cmd))
    if attempts and attempts[-1]:
        _restore_attempt(attempts[-1], result[0] == 0)
    return result


def run(cmd, timeout=900):
    """一个外部步; 类型/阶段由 `_select` 按角色显式设定。"""
    code, out, err, _attempts = _run_step(cmd, timeout)
    return code, out, err


def run_retry(cmd, timeout=900):
    """一个外部步。只有 `read_or_staging` 的宿主崩溃重跑一次。

    确定性失败 (码 1/2) 只跑一次; 最终发布阶段 (`commit_publish`) 一律只跑一次。
    """
    return _run_step(cmd, timeout)


def write_job(path, payload):
    """Job JSON is written ASCII-escaped: Chinese never enters a command line."""
    with open(path, 'w', encoding='ascii') as fh:
        json.dump(payload, fh, ensure_ascii=True, indent=1)
    return path


def load_json(path):
    with open(path, 'r', encoding='utf-8') as fh:
        return json.load(fh)


# 本轮里出现过的宿主级崩溃 (步名, 退出码, 阶段); 公共退码据此区分 2、3 与 5。
# 阶段取 `_STEP['phase']`: commit_publish 段的崩溃意味着交付目录已被动过。
HOST_CRASHES = []


def _host_crash(code):
    """是不是宿主级崩溃 (如 ArcObjects `0xC0000409`)。

    各单步脚本自己的确定性失败码 (post/stamp 的 `1`／`2`／`3`) 不算崩溃: 那是
    「这道门说不」, 按交付目录的磁盘事实报 2 还是 5, 不能一律当写入未认证。
    """
    return code is not None and (code & 0xffffffff) == host_env.CRASH_EXIT


def step_arcpy(python, script, job, work, label, results):
    job_path = write_job(work / ('job_%s.json' % label), job)
    res_path = work / ('result_%s_%s.json' % (job.get('figure'), job['mode']))
    # Drop a leftover result of an earlier run first.  The step writes its
    # result under this exact name, so a stale file from a previous run would be
    # read back as this run's result -- turning a failed step into a passed one.
    # The layout / post / stamp steps already delete theirs; this is the same
    # order for the py2 step.
    if res_path.exists():
        try:
            res_path.unlink()
        except OSError as exc:
            # 删不掉旧结果时不能继续: 读回旧结果会把失败的一步变成通过。
            # 但也不该让 unlink 的 traceback 把整轮打断、连 run_report 都不留;
            # 按一次干净失败记下来, 由调用方停下并写报告。
            results[label] = {'exit': CLEAN_FAILURE_EXIT, 'attempts': [],
                              'result': None, 'stdout': [],
                              'stderr': ['cannot remove stale result %s: %s'
                                         % (res_path, exc)]}
            return None, CLEAN_FAILURE_EXIT
    final = _DELIVER['final']
    if job.get('outMxd'):
        try:
            final = final or not Path(job['outMxd']).resolve().is_relative_to(
                Path(work).resolve())
        except (AttributeError, OSError):
            pass
    _select('arcpy', 'commit_publish' if final and 'deliver' in label
            else 'read_or_staging')
    code, out, err, attempts = run_retry([python, str(script), str(job_path)])
    if code not in (0, CLEAN_FAILURE_EXIT):
        # 宿主级崩溃 (ArcObjects 0xC0000409 之类) 与"某道门说不"分开记:
        # 前者是执行环境问题 (公共退码 3), 后者是数据/自检结论 (公共退码 2)。
        HOST_CRASHES.append((label, code, _STEP['phase']))
    res = load_json(res_path) if res_path.is_file() else None
    results[label] = {'exit': code, 'attempts': attempts, 'result': res,
                      'stdout': out.strip().splitlines()[-4:],
                      'stderr': err.strip().splitlines()[-4:]}
    return res, code


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog='示例:\n'
                                        '  cungui map-export --village-db "<空间库.mdb>" '
                                        '--tables-db "<表格库.mdb>" --title "<图名>" '
                                        '--outdir "<出图目录>"\n'
                                        '  cungui map-export --village-db "<空间库.mdb>" '
                                        '--figures current --title "<图名>" '
                                        '--outdir "<草稿出图目录>"')
    ap.add_argument('--village-db', required=True)
    ap.add_argument(
        '--tables-db', default=None,
        help='规划表格库 .mdb（所选图种的模板契约声明 tables=true 时必填，如 plan；'
             '仅出无表单图如 current/control 草稿时可省略）')
    ap.add_argument('--title', required=True)
    ap.add_argument('--outdir', required=True)
    ap.add_argument('--credit', default=None,
                    help='编制单位; default keeps the template value')
    ap.add_argument('--template-dir', default=str(DEFAULT_TEMPLATE_DIR))
    ap.add_argument('--work-dir', default=None)
    ap.add_argument('--figures', default=','.join(FIGURES))
    ap.add_argument('--arcgis-python', default=None)
    ap.add_argument('--powershell32', default=PS32)
    ap.add_argument('--pillow-python', default=PILLOW_PYTHON_DEFAULT)
    ap.add_argument('--on-existing', default='backup', choices=('backup', 'stop'),
                    help="what to do when a deliverable already exists: 'backup' "
                         "(default) moves it into <outdir>/%s/ with a timestamp, "
                         "'stop' refuses to run" % BACKUP_DIRNAME)
    ap.add_argument('--maint-date', default=None,
                    help="动态维护图的维护月份，形如 2026-09：给了就在每张交付图"
                         "的图框外补「动态维护时间：XXXX年XX月」，不给就一个字都"
                         "不画（新编村规等别传）。")
    ap.add_argument('--basemap', default=None,
                    help='path to ONE raster dataset ArcGIS can read (e.g. a '
                         'georeferenced TIFF); it is added at the bottom of all '
                         'three figures and never appears in the legend. '
                         'Omitted -> no imagery is requested and the figures '
                         'are vector-only.')
    return ap


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.arcgis_python = host_env.resolve_arcgis_python(args.arcgis_python)
    HOST_CRASHES[:] = []

    # 图种在写前定下来: 空、未知、重复都不动手 (选定图种才动它的同名输出)
    figures, figures_problem = parse_figures(args.figures)
    if figures_problem is not None:
        return blocked_exit(figures_problem,
                            '未选定合法图种，未写任何图纸',
                            '按提示改用 %s 的子集重跑 cungui map-export'
                            % ','.join(FIGURES))

    if args.maint_date:
        try:
            format_maint_date(args.maint_date)
        except ValueError as exc:
            return blocked_exit(str(exc),
                                '维护月份格式不合要求，未写任何图纸',
                                '按 YYYY-MM（如 2026-09）给出 --maint-date 后重跑；'
                                '新编不传该参数')

    # Pillow 解释器: 默认就是当前解释器; 先确认它能用, 别跑到第一张图的
    # 中途才由 subprocess 抛 traceback。
    args.pillow_python = resolve_pillow(args.pillow_python)
    if not Path(args.pillow_python).is_file():
        parser.error('--pillow-python 指向的解释器不存在：%s（默认值是当前解释器；'
                 '换机请用 --pillow-python 指定一个装了 Pillow 的 python.exe）'
                 % args.pillow_python)
    pillow_problem = check_pillow(args.pillow_python)
    if pillow_problem is not None:
        return blocked_exit(pillow_problem,
                            '出图依赖 Pillow 不可用，未写任何图纸',
                            '改用装了 Pillow 的 python.exe（或安装 Pillow）后重跑 '
                            'cungui map-export')

    template_dir = Path(args.template_dir)
    contract_path = template_dir / 'contract.json'
    contract = load_json(contract_path)
    missing_figs, contract_items = validate_contract_figures(contract, figures)
    if contract_items:
        return blocked_exit(
            '出图契约缺少请求图种声明：%s' % '、'.join(contract_items),
            '出图契约（contract.json）缺少本次请求图种（%s）的模板或输出名声明，'
            '未写任何图纸' % ','.join(missing_figs),
            '用 cungui doctor --template-dir 核对该模板目录，或补齐 '
            'contract.json 中对应图种的 templates.<图种>.file 与 '
            'filenames.<图种> 后重跑 cungui map-export')

    # 表格库按模板契约判: 无表单图(如现状图、管控边界图)不传也合法, 有表图
    # (如规划图)缺表就在写前拒止——任何目录都还没建, 旧图也还没挪。
    need_tables = figures_requiring_tables(contract, figures)
    tables_db_arg = (args.tables_db.strip()
                     if isinstance(args.tables_db, str) else '')
    if need_tables:
        if not tables_db_arg:
            return blocked_exit(
                '所选图种（%s）按模板契约需要规划表格库，但未提供表格库路径'
                % ','.join(need_tables),
                '所选图种需要规划表格库但尚未提供，未写任何图纸',
                '传入有效的 --tables-db 后重跑 cungui map-export，'
                '或仅用 --figures 指定无需表格库的图种')
        if not Path(tables_db_arg).is_file():
            return blocked_exit(
                '规划表格库不存在或不是文件：%s' % tables_db_arg,
                '指定的规划表格库不存在，未写任何图纸',
                '检查 --tables-db 路径指向已生成的有效工作表格库后重跑 '
                'cungui map-export')
    effective_tables_db = tables_db_arg if tables_db_arg else None

    merge_rule = load_merge_rule()
    script_py2 = ROOT / 'scripts' / 'arcmap_export_p3.py'
    script_ps = ROOT / 'scripts' / 'arcmap_layout_p3.ps1'
    script_post = ROOT / 'scripts' / 'arcmap_export_p3_post.py'

    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    # Intermediates (working copies, job JSONs, the table plan with its real
    # cell text) must stay OUTSIDE the repository.  Default to a stamp-named
    # directory under the system temp dir to avoid hard-coding a
    # machine-specific drive path.
    work = (Path(args.work_dir) if args.work_dir
            else Path(tempfile.gettempdir()) / 'p3_run' / stamp)
    work.mkdir(parents=True, exist_ok=True)
    # 双区: 数据面（作业 JSON、试排、中间 MXD、隔离留证、私有
    # 总报）全部落 <work>/_private/; 公开脱敏清单与结果信封落 <work>/_agent/; 交付
    # 成品图留在 <outdir>/ 原位不动。
    private_dir = work / '_private'
    agent_dir = work / '_agent'
    private_dir.mkdir(parents=True, exist_ok=True)
    agent_dir.mkdir(parents=True, exist_ok=True)
    outdir = Path(args.outdir)

    # `--on-existing stop` 的冲突在整轮写前定下来: 一旦开跑就会先挪旧图,
    # 后面某张才卡住等于把前面几张的旧图白挪一遍。
    conflicts = stop_conflicts(outdir, contract, figures, args.on_existing)
    if conflicts:
        return blocked_exit(
            '--on-existing stop 但交付图已存在：%s' % '、'.join(
                os.path.basename(path) for path in conflicts),
            '目标交付图已存在，按不覆盖策略未改写任何交付图',
            '改用 --on-existing backup（旧图移入 %s）或先人工移走既有交付图后重跑'
            % BACKUP_DIRNAME)

    outdir.mkdir(parents=True, exist_ok=True)
    basemap_requested = bool(args.basemap)
    report = {'village_db': args.village_db, 'tables_db': effective_tables_db,
              'title': args.title, 'credit': args.credit, 'outdir': str(outdir),
              'maint_date': (format_maint_date(args.maint_date)
                             if args.maint_date else None),
              'work_dir': str(work), 'stamp': stamp,
              'on_existing': args.on_existing,
              'basemap': {'requested': basemap_requested,
                          'path': args.basemap if basemap_requested else None},
              'figures': {}}

    common = {'contract': str(contract_path), 'templateDir': str(template_dir),
              'villageDb': args.village_db, 'tablesDb': effective_tables_db,
              'outDir': str(private_dir), 'title': args.title, 'credit': args.credit,
              'dpi': contract['export']['dpi'], 'fontName': 'Microsoft YaHei',
              'basemap': args.basemap}

    for fig in figures:
        tspec = contract['templates'][fig]
        # the file stem comes from the output directory name; the title is
        # passed in whole and is never guessed from the path.
        out_mxd, out_jpg = figure_paths(outdir, contract, fig)
        fig_rep = {'files': {'mxd': str(out_mxd), 'jpg': str(out_jpg)},
                   'basemap': basemap_block(basemap_requested, None, None)}
        report['figures'][fig] = fig_rep

        if args.on_existing == 'backup':
            moved = park_existing([out_mxd, out_jpg], outdir, stamp)
            if moved:
                fig_rep['backed_up'] = moved
                print(json.dumps({'backed_up': moved}, ensure_ascii=True))
        elif out_mxd.exists() or out_jpg.exists():
            fig_rep['stopped'] = 'output already exists; nothing is overwritten'
            report['stopped_at'] = fig
            break

        # ---- 1. precheck -------------------------------------------------
        pre_res, code = step_arcpy(args.arcgis_python, script_py2,
                                   dict(common, mode='precheck', figure=fig,
                                        outMxd=str(out_mxd), outJpg=str(out_jpg)),
                                   private_dir, 'precheck_%s' % fig, fig_rep)
        if code != 0 or not pre_res or not pre_res.get('ok'):
            stopped_msg, failed_gates = _format_step_failure('precheck', pre_res)
            fig_rep['stopped'] = stopped_msg
            if failed_gates:
                fig_rep['failed_gates'] = failed_gates
            report['stopped_at'] = fig
            break
        fig_rep['precheck'] = pre_res['gates']

        # ---- 2. link -----------------------------------------------------
        save_copy = private_dir / ('%s_link.mxd' % fig)
        link_res, code = step_arcpy(args.arcgis_python, script_py2,
                                    dict(common, mode='link', figure=fig,
                                         saveCopy=str(save_copy)),
                                    private_dir, 'link_%s' % fig, fig_rep)
        if code != 0 or not link_res or not link_res.get('ok'):
            stopped_msg, failed_gates = _format_step_failure('link', link_res)
            fig_rep['stopped'] = stopped_msg
            if failed_gates:
                fig_rep['failed_gates'] = failed_gates
            report['stopped_at'] = fig
            break
        ls = {s['stage']: s for s in link_res['stages']}
        fig_rep['link'] = {
            'scale': ls.get('extent_scale', {}).get('scale'),
            'scale_raw': ls.get('extent_scale', {}).get('scale_raw'),
            'src_km': [ls.get('extent_scale', {}).get('src_w_km'),
                       ls.get('extent_scale', {}).get('src_h_km')],
            'df_km': [ls.get('extent_scale', {}).get('df_w_km'),
                      ls.get('extent_scale', {}).get('df_h_km')],
            'frame_cm': ls.get('extent_scale', {}).get('frame_cm'),
            'layers': ls.get('replace_datasource', {}).get('layers'),
            'text': ls.get('text', {}).get('rows'),
            'basemap': link_res.get('basemap'),
            'gates': link_res['gates'],
        }
        fig_rep['basemap'] = basemap_block(basemap_requested,
                                           link_res.get('basemap'), None)

        # ---- 3. tables (plan only) ---------------------------------------
        plan_json = None
        if tspec.get('tables'):
            plan_json = private_dir / ('%s_tables.json' % fig)
            tables_res, code = step_arcpy(args.arcgis_python, script_py2,
                                          dict(common, mode='tables', figure=fig,
                                               planOut=str(plan_json)),
                                          private_dir, 'tables_%s' % fig, fig_rep)
            if code != 0 or not tables_res or not tables_res.get('ok'):
                fig_rep['stopped'] = 'tables failed'
                report['stopped_at'] = fig
                break
            fig_rep['tables'] = tables_res.get('table_summary')

        # 4. legend layout -> deliver -> post (single-shot) ---------------
        rng = legend_range(contract, fig)
        lg_cfg = contract['legend']
        max_cols = int(lg_cfg.get('max_columns', 3))
        rows_per_col = int(lg_cfg.get('rows_per_col', 11))
        # ArcMap ILegend anchors at frame.YMin and grows upward; 4 pt strokes
        # (e.g. village boundary on the bottom row) and 106 dpi anti-aliasing
        # can dip ~0.05 cm below YMin. Inset bottom by 0.20 cm inside range_cm
        # without relaxing any post-export gate (11 rows max ~9.9 cm still
        # leaves ~0.47 cm headroom at top).
        LEGEND_BOTTOM_INSET_CM = 0.20
        box = [
            rng[0],
            round(rng[1] + LEGEND_BOTTOM_INSET_CM, 4),
            rng[2],
            round(rng[3] - LEGEND_BOTTOM_INSET_CM, 4),
        ]

        layout_mxd = private_dir / ('%s_layout_final.mxd' % fig)
        layout_job = dict(
            common, mode='layout', figure=fig,
            mxd=str(save_copy), saveAs=str(layout_mxd),
            flags='KLFMT' if plan_json else 'KLFM',
            legend=build_legend_spec(
                contract, link_res, fig, box, 0, merge_rule,
                rows_per_col=rows_per_col, max_columns=max_cols),
            planPath=str(plan_json) if plan_json else None)
        job_path = write_job(
            private_dir / ('job_layout_%s_final.json' % fig), layout_job)
        ps_result_path = private_dir / 'ps_layout_result.json'
        if ps_result_path.exists():
            ps_result_path.unlink()
        _select('arcobjects', 'read_or_staging')
        code, out, err, attempts = run_retry(
            [args.powershell32, '-NoProfile', '-ExecutionPolicy', 'Bypass',
             '-File', str(script_ps), '-JobFile', str(job_path)])
        ps_res = load_json(ps_result_path) if ps_result_path.is_file() else None
        if ps_res is not None:
            os.replace(ps_result_path,
                       private_dir / ('ps_layout_%s_final.json' % fig))
        fig_rep['layout_final'] = {
            'exit': code, 'attempts': attempts,
            'errors': (ps_res or {}).get('errors'),
            'result': (ps_res or {}).get('result'),
            'stdout': out.strip().splitlines()[-4:],
            'stderr': err.strip().splitlines()[-4:]}
        if _host_crash(code):
            HOST_CRASHES.append(('layout_%s_final' % fig, code, 'read_or_staging'))
        if code != 0 or not ps_res or ps_res.get('error_count'):
            fig_rep['stopped'] = 'legend layout failed'
            report['stopped_at'] = fig
            break

        layout_res = ps_res.get('result') or {}
        n_entries = int(layout_res.get('entryCount') or 0)
        cols_used = int(layout_res.get('columns') or 0)
        fig_rep['entries'] = n_entries
        fig_rep['entry_labels'] = layout_res.get('entries')
        fig_rep['entry_detail'] = layout_res.get('entryDetail')
        fig_rep['unresolved_groups'] = layout_res.get('unresolved') or []
        fig_rep['values_without_class'] = layout_res.get('valuesWithoutClass') or []
        if n_entries <= 0:
            fig_rep['stopped'] = 'legend has no entries'
            report['stopped_at'] = fig
            break

        _DELIVER['final'] = True
        del_res, dcode = step_arcpy(
            args.arcgis_python, script_py2,
            dict(common, mode='deliver', figure=fig, mxd=str(layout_mxd),
                 outMxd=str(out_mxd), outJpg=str(out_jpg)),
            private_dir, 'deliver_%s_final' % fig, fig_rep)
        _DELIVER['final'] = False
        if dcode != 0 or not del_res or not del_res.get('ok'):
            fig_rep['stopped'] = 'deliver failed'
            fig_rep['files'] = isolate_failed_outputs(
                fig, out_mxd, out_jpg, private_dir)
            report['stopped_at'] = fig
            break
        ds = {s['stage']: s for s in del_res['stages']}
        deliver = {
            'mxd_bytes': ds.get('save_deliverable', {}).get('bytes'),
            'jpg_bytes': ds.get('export', {}).get('bytes'),
            'export_seconds': ds.get('export', {}).get('seconds'),
            'reopen_broken': ds.get('reopen_deliverable', {}).get('broken'),
            'layers': ds.get('reopen_deliverable', {}).get('layers'),
            'df_box_cm': ds.get('open_working', {}).get('df_box_cm'),
            'basemap': del_res.get('basemap'),
            'gates': del_res['gates'],
        }

        post_job = {
            'mode': 'all', 'jpeg': str(out_jpg),
            'outDir': str(private_dir),
            'page': [contract['page']['width_cm'], contract['page']['height_cm']],
            'dpi_px': contract['export']['pixels'],
            'jfif_dpi': contract['export']['jfif_dpi'],
            'regions': {'dataframe': deliver['df_box_cm']},
            'judge_region': 'dataframe',
            'legend': legend_judge(contract, fig, n_entries),
        }
        pic = picture_spec(contract)
        if pic:
            post_job['picture'] = pic
        seam = table_seam_spec(contract, plan_json) if plan_json else None
        if seam:
            post_job['table_seam'] = seam
            fig_rep['table_seam_final'] = seam
        post_path = write_job(
            private_dir / ('job_post_%s_final.json' % fig), post_job)
        post_result_path = private_dir / 'post_result.json'
        if post_result_path.exists():
            post_result_path.unlink()
        _select('pillow', 'commit_publish')
        pcode, pout, perr = run([args.pillow_python, str(script_post),
                                 str(post_path)])
        post_res = (load_json(post_result_path)
                    if post_result_path.is_file() else None)
        if post_res is not None:
            os.replace(post_result_path,
                       private_dir / ('post_%s_final.json' % fig))
        fig_rep['post_final'] = {
            'exit': pcode, 'result': post_res,
            'stderr': perr.strip().splitlines()[-4:]}
        if _host_crash(pcode):
            # 交付图的 post 写在交付目录里: 宿主崩在这里, 目录已不完全可控。
            HOST_CRASHES.append(('post_final', pcode, 'commit_publish'))
        lg = ((post_res or {}).get('measure') or {}).get('legend')
        fig_rep['legend'] = {
            'range_cm': rng, 'columns': cols_used, 'entries': n_entries,
            'frame_cm': box, 'final': lg}
        fig_rep['deliver'] = deliver
        fig_rep['post'] = {'result': post_res}
        fig_rep['basemap'] = basemap_block(
            basemap_requested, (fig_rep.get('link') or {}).get('basemap'),
            deliver.get('basemap'))
        if pcode != 0 or not post_res or post_res.get('ok') is not True:
            fig_rep['stopped'] = ('deliverable post failed (jfif / pixels / '
                                  'data frame ink / legend / table seam)')
            fig_rep['files'] = isolate_failed_outputs(
                fig, out_mxd, out_jpg, private_dir)
            report['stopped_at'] = fig
            break

        # 4e. 动态维护时间：图框外的一行字，只对动态维护图加。
        # 放在 post 之后，是因为 post 会改写 JFIF 的 dpi 字节；这里再存一次图
        # 会把它覆盖掉。脚本自带自检（框内墨迹不变、两条线仍在、右缘对位），
        # 失败就整轮停——宁可不交付，也不要一张没有时间的动态维护图。
        if args.maint_date:
            st_rep, st_ok = apply_maint_date(args, contract, out_jpg, private_dir)
            fig_rep['maint_date'] = st_rep
            if not st_ok:
                fig_rep['stopped'] = 'maint-date stamp failed (see maint_date)'
                fig_rep['files'] = isolate_failed_outputs(fig, out_mxd, out_jpg,
                                                          private_dir)
                report['stopped_at'] = fig
                break

    report['ok'] = 'stopped_at' not in report
    report['manual_review'] = {
        fig: detail['legend']['final']['manual_review']
        for fig, detail in report['figures'].items()
        if ((detail.get('legend') or {}).get('final') or {}).get('manual_review')}
    report['legend_verified'] = report['ok'] and not report['manual_review']
    with open(private_dir / 'run_report.json', 'w', encoding='ascii') as fh:
        json.dump(report, fh, ensure_ascii=True, indent=1)
    print(json.dumps({'ok': report['ok'], 'stopped_at': report.get('stopped_at'),
                      'outdir': str(outdir), 'work_dir': str(work),
                      'figures': sorted(report['figures']),
                      'basemap_requested': basemap_requested,
                      'basemap': {f: (report['figures'][f] or {}).get('basemap')
                                  for f in sorted(report['figures'])},
                      'legend_verified': report['legend_verified'],
                      'manual_review': report['manual_review']}, ensure_ascii=True))
    return emit_outcome(report, figures, outdir, work, basemap_requested)


def emit_outcome(report, figures, outdir, work, basemap_requested):
    """结果块 + 脱敏产物清单; 返回公共退出码 (0 / 2 / 3 / 5)。

    5/write_unverified 分两态: 发布阶段宿主崩溃 → `written: unknown`（交付目录
    已被动过、结果不可认证）; 前序图种已认证落盘或旧图已挪走 → `written: yes`
    （写入真实发生, 只是整套没齐, 绝不分发半套图）。

    终端只给状态、图种与路径: 详细图例条目、表格文字、底图信息本来就只在
    `<work>/_private/run_report.json` (私有) 与本函数写的
    `<work>/_agent/agent_detail.json` (只有路径与计数)。
    失败图种的 `failed` 项里只写**磁盘上真实存在**的路径——没生成过、或已被挪进
    隔离目录的位置一律给 `null`，调用方不必去核对一个不存在的文件。
    """
    certified, failed, backups = {}, {}, {}
    for fig in figures:
        # `report['figures']` 里没有 = 这一轮根本没走到它: 一张图都没出过, 路径给
        # None 而不是猜它"应该在"哪——那个位置上可能有上一轮的旧图。
        detail = report['figures'].get(fig)
        files = (detail or {}).get('files') or {}
        if detail is not None and detail.get('deliver') and not detail.get('stopped'):
            certified[fig] = {'jpg': files.get('jpg'), 'mxd': files.get('mxd')}
        else:
            entry = {'stopped': ('出图未完成' if detail is not None
                                 else 'not reached'),
                     'jpg': _on_disk(files.get('jpg')),
                     'mxd': _on_disk(files.get('mxd'))}
            if detail is not None and detail.get('failed_gates'):
                entry['failed_gates'] = detail['failed_gates']
            if detail is not None and detail.get('backed_up'):
                entry['backed_up'] = detail['backed_up']
            failed[fig] = entry
        if detail is not None and detail.get('backed_up'):
            backups[fig] = detail['backed_up']
    uncompleted = [fig for fig in figures if fig not in certified]

    detail_payload = {
        'command': 'map-export',
        'figures_requested': list(figures),
        'outdir': str(outdir),
        'certified': certified,
        'failed': failed,
        'backups': backups,
        'uncompleted_figures': uncompleted,
        'legend_verified': 'yes' if report['legend_verified'] else 'no',
        'manual_review_figures': sorted(report['manual_review']),
        'manual_review': dict(report.get('manual_review') or {}),
        'basemap_requested': bool(basemap_requested),
    }
    detail_path = Path(work) / '_agent' / 'agent_detail.json'
    detail_path.parent.mkdir(parents=True, exist_ok=True)
    with open(detail_path, 'w', encoding='utf-8') as fh:
        json.dump(detail_payload, fh, ensure_ascii=False, indent=1)

    legend_verified = 'yes' if report['legend_verified'] else 'no'
    # 已经挪过旧图进 历史版本、或已有认证图, 就是"本轮确实写过交付目录"; 只报
    # certified 会把"旧图被挪走、新图没出来"说成没写过, 让调用方以为目录没动过。
    written = 'yes' if (certified or backups) else 'no'
    open_jpgs = [certified[fig]['jpg'] for fig in figures
                 if fig in certified and certified[fig].get('jpg')]
    human_paths = result_block.format_human_open_paths(open_jpgs)
    crashes = list(HOST_CRASHES)
    # 发布阶段的宿主崩溃意味着交付目录已被写过, 不能再说"未认证写入"以外的话。
    commit_crash = any(phase == 'commit_publish'
                       for _label, _code, phase in crashes)
    if report['ok']:
        review_names = '、'.join(sorted(report['manual_review'])) or '本次出图'
        next_action = ('请设计人员目视核对三图（表格/图例可读性、影像套合如有底图），'
                       '再按成果目录规范分发进送检目录')
        if legend_verified == 'no':
            next_action = ('请设计人员重点目视图例（%s 的图例自检未判为已验证），'
                           '再按成果目录规范分发进送检目录' % review_names)
        extra = {'human_open_paths': human_paths} if human_paths else {}
        return result_block.emit_with_fallback(
            'map-export', 0, result_block.CODE_NONE, run_dir=work,
            written=written, legend_verified=legend_verified,
            detail_json=str(detail_path),
            summary='已按契约出图 %d 张（%s）；图面观感仍须人工目视，未分发'
                    % (len(certified), ','.join(sorted(certified))),
            next_action=next_action, **extra)
    stopped = report.get('stopped_at')
    done_text = '、'.join(fig for fig in figures if fig in certified) or '无'
    left_text = '、'.join(uncompleted) or '无'
    backup_text = ('；已挪走的旧图在 %s，需要时从那里取回'
                   % (Path(outdir) / BACKUP_DIRNAME)) if backups else ''
    refill_text = ('；排障后用同一输入版本与同一 --maint-date 调 '
                   'cungui map-export --figures %s 只补未完成图种'
                   % ','.join(uncompleted)) if uncompleted else ''
    counts = ('已确认图种 %s，未完成图种 %s%s；整套未齐前不得分发'
              % (done_text, left_text, backup_text))
    if commit_crash:
        result_block.emit(
            'map-export', 5, result_block.CODE_EXEC, run_dir=work,
            written='unknown', legend_verified=legend_verified,
            detail_json=str(detail_path),
            summary='出图在 %s 处遇到发布阶段宿主级失败，交付目录写入状态未认证；%s'
                    % (stopped, counts),
            next_action='停止原出图调用并严禁重试、严禁换 --outdir 绕开；先按 '
                        'detail_json 与 %s 核对交付目录实有内容，人工确认后再决定%s'
                        % (BACKUP_DIRNAME, refill_text))
        return 5
    if written == 'yes':
        # 前序图种已认证落盘或旧图已挪走: 写入确实发生了, 只是整套没齐。
        result_block.emit(
            'map-export', 5,
            result_block.CODE_EXEC if crashes else result_block.CODE_GATE,
            run_dir=work, written=written, legend_verified=legend_verified,
            detail_json=str(detail_path),
            summary='出图在 %s 处停下；%s' % (stopped, counts),
            next_action='按 detail_json 的已确认图种与未完成图种核清现场%s；'
                        '绝不分发半套图' % refill_text)
        return 5
    if crashes:
        result_block.emit(
            'map-export', 3, result_block.CODE_EXEC, run_dir=work,
            written=written, legend_verified=legend_verified,
            detail_json=str(detail_path),
            summary='出图在 %s 处遇到宿主级失败；%s；证据见 detail_json'
                    % (stopped, counts),
            next_action='查看 detail_json 中 failed 项及留存路径，'
                        '排查 ArcGIS/PowerShell 宿主问题%s；不要把未完成的图发给'
                        '分发端' % refill_text)
        return 3
    result_block.emit(
        'map-export', 2, result_block.CODE_GATE, run_dir=work,
        written=written, legend_verified=legend_verified,
        detail_json=str(detail_path),
        summary='出图在 %s 处停下；%s'
                % (stopped, counts),
        next_action='按 detail_json 的 failed 项定位 '
                    'precheck/link/tables/图例问题%s；未完成的图不得分发'
                    % refill_text)
    return 2


def _sanitize_failed_gates(res):
    """从 py2 步骤结果中提取不通过门禁的脱敏摘要。"""
    gates = (res or {}).get('gates')
    if not isinstance(gates, list):
        return []
    out = []
    for g in gates:
        if not isinstance(g, dict) or g.get('ok'):
            continue
        name = str(g.get('gate') or 'unknown')
        detail = g.get('detail')
        item = {'gate': name}
        if name == 'G2c_extent_nonempty' and isinstance(detail, dict):
            layer = str(detail.get('layer') or detail.get('contract_value') or '').strip()
            count = detail.get('count')
            item['layer'] = layer
            item['count'] = count
            count_text = '未知' if count is None else str(count)
            item['reason'] = '取范围图层 %s 要素数为 %s' % (layer or '未知', count_text)
        elif name == 'G1_names' and isinstance(detail, dict):
            ml = [str(x) for x in (detail.get('missing_layers') or [])]
            me = [str(x) for x in (detail.get('missing_elements') or [])]
            if ml:
                item['missing_layers'] = ml
            if me:
                item['missing_elements'] = me
            item['reason'] = '缺少图层 %s / 元素 %s' % (','.join(ml) or '无', ','.join(me) or '无')
        elif name == 'G1b_village_db' and isinstance(detail, list):
            bad = [str(r.get('layer') or r.get('dataset') or '')
                   for r in detail
                   if isinstance(r, dict) and (not r.get('exists') or (r.get('field') and not r.get('field_present')))]
            if bad:
                item['layers'] = bad
                item['reason'] = '村库图层或字段缺失: %s' % ','.join(bad)
        elif name == 'G2_broken' and isinstance(detail, list):
            broken = [str(x) for x in detail]
            if broken:
                item['broken_layers'] = broken
                item['reason'] = '图层数据源断链: %s' % ','.join(broken)
        elif name == 'G4_no_overwrite' and isinstance(detail, list):
            existing = [os.path.basename(str(r.get('path') or ''))
                        for r in detail if isinstance(r, dict) and r.get('exists')]
            if existing:
                item['existing_files'] = existing
                item['reason'] = '目标输出已存在: %s' % ','.join(existing)
        out.append(item)
    return out


def _format_step_failure(step_name, res):
    """构造 precheck/link 失败的脱敏 stopped 文本与 failed_gates 列表。"""
    failed_gates = _sanitize_failed_gates(res)
    if not failed_gates:
        return '%s failed' % step_name, []
    parts = []
    for fg in failed_gates:
        if fg.get('reason'):
            parts.append('%s (%s)' % (fg['gate'], fg['reason']))
        else:
            parts.append(fg['gate'])
    joined = ' '.join(('; '.join(parts)).splitlines())
    return '%s failed: %s' % (step_name, joined), failed_gates


def _on_disk(path):
    """详情清单里的路径: 磁盘上真实存在就给绝对路径, 否则给 None。"""
    if not path:
        return None
    return path if os.path.isfile(str(path)) else None


def blocked_exit(message, summary, next_action):
    """写前拒绝的统一出口: 一句话原因 + 结果块, 返回 2 (未写任何图纸)。"""
    print('[前提不满足] %s' % message, file=sys.stderr)
    result_block.emit('map-export', 2, result_block.CODE_PREFLIGHT,
                      written='no', legend_verified='no',
                      summary=summary, next_action=next_action)
    return 2


def build_legend_spec(contract, link_res, fig, box, columns, merge_rule,
                      rows_per_col=None, max_columns=None):
    """Assemble the layout job's legend block from the link result."""
    legend = contract['legend']
    sources = [{'layer': s['layer'], 'values': s['values']}
               for s in (link_res.get('legend_sources') or [])]
    expects = [(s.get('expect_classes') if s.get('expect_classes') is not None else -1)
               for s in (link_res.get('legend_sources') or [])]
    singles = [{'layer': s['layer'], 'label': s['label']}
               for s in (link_res.get('legend_singles') or [])]
    spec = {
        'carrier': contract['carrier']['layer'],
        'field': contract['carrier']['field'],
        'sources': sources,
        'expectClasses': expects,
        'singles': singles,
        'labelSize': legend['label_pt'],
        'patchW': legend['patch_pt'][0],
        'patchH': legend['patch_pt'][1],
        'vgap': legend['vgap_pt'],
        'hgap': legend['hgap_pt'],
        'box': [round(float(v), 4) for v in box],
        'columns': int(columns),
        'mergeRule': merge_rule,
    }
    if rows_per_col is not None:
        spec['rowsPerCol'] = int(rows_per_col)
    if max_columns is not None:
        spec['maxColumns'] = int(max_columns)
    return spec


if __name__ == '__main__':
    sys.exit(main())
