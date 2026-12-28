#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""compose_compare_figure: 把「维护前 / 维护后」两张图拼成一张左右并排的对比图。

为什么需要它：交付目录 ``6.阳光系统公开材料文件`` 里的
``动态维护前后对比图.jpg`` 要由设计人员在 Photoshop 里手工做——左旧右新、各自按
比例居中缩放、顶上写「维护前」「维护后」、定尺寸与 dpi、另存为同名 jpg。手工做
的问题在于每次都靠眼睛量：左右容易不等宽、图被拉伸或被裁掉一点、dpi 忘了设，
而且没有复检。

本脚本把这件事固定下来（``AGENTS.md``「脚本职能：固化手工操作」）：可重复、可自检。
它只做**纯图像拼接**——不解码业务内容、不读图内文字、不判断哪张图「更对」，只把
两张位图按下面的规则摆进同一张画布：

1. 白底画布，像素恰为 ``--size``（默认 ``9933x7017``）；左右两栏**等宽**（各
   ``W // 2``），**左 before、右 after**。
2. 每张图按比例缩放后**居中**放进自己的栏：先以「栏内可用高度」（画布高 − 标注带高）
   为基准等比缩放；若缩放后宽度超过栏宽，再改以栏宽为基准（此时高度变小）。
   **绝不裁切、绝不拉伸变形**（缩放后宽高比必须与源一致）。
3. 每栏**上方**居中写标注（默认 ``维护前`` / ``维护后``），字体
   ``C:\Windows\Fonts\msyh.ttc``，字号 = 栏宽的 3%（四舍五入），黑色；标注带高 =
   字号 × 1.6（向上取整）。标注完整落在画布内，且不越出自己那一栏。
4. 存盘：JPEG、``quality=95``、dpi 写进 JFIF 头。
5. 存完**自检**（替代手工「看一眼结果」）：重新打开输出，核对 ① 像素尺寸恰为
   ``--size`` ② dpi 读回与 ``--dpi`` 相差 < 0.5 ③ 两栏内容区矩形都在画布内且互不
   重叠 ④ 每个内容区宽高比与 plan 记的源尺寸一致 ⑤ 每个内容区内确有非白像素
   （图真的贴上了）⑥ 每个标注带内确有暗像素（标注画出来了）。

   ④ 是**对 plan 的自洽检查**：plan 的框本来就由源尺寸算出，所以它只说明「画到
   纸上的框」与「plan」一致，本身不证明没变形。**真正防变形的是 ``render()`` 里
   「实际打开的图尺寸 == plan 记的 ``src_size``」那条断言**——输入图被换掉时它先
   抛错，后面的等比缩放就不可能拿错比例。

不改输入、不丢旧图：两张输入图只以只读方式打开。新图先渲染到**同盘**临时
位置并完成自检，通过后才把既有成品移入同目录 ``历史版本`` 并发布新图——渲染或
自检失败时旧成品一个字节都不动。备份名带时间戳且不撞名，同一秒重跑也各留一份。

退出码（与仓库既有脚本一个口径）：
    0  成功（自检全过，新图已发布）
    2  前提不满足，一个字都没写（输入图不存在 / ``--size`` 解析不了 /
       ``--labels`` 不是两个 / ``--out`` 与输入图是同一个文件 /
       ``--out`` 指着目录、设备或父路径不是目录）
    3  运行或自检失败且旧成品未动（确认零写）
    5  写入未认证：旧成品已移入备份而新图未就位，成品位置当前为空
      （结果块如实给出成品与备份位置，停机交人核实，不自动用备份覆盖恢复）

只处理位图字节与几何，不涉及任何业务数据。
"""
import argparse
import math
import os
import re
import shutil
import sys
import time

import result_block

EXIT_OK = 0
EXIT_PRECONDITION = 2
EXIT_FAILED = 3

DEFAULT_SIZE = "9933x7017"
DEFAULT_DPI = 300
DEFAULT_LABELS = u"维护前,维护后"
# 旧对比图的备份位置: 输出目录下的同名子目录 (与出图同一口径), 重跑不撞名。
BACKUP_DIRNAME = u"历史版本"

LABEL_FONT_PATH = r"C:\Windows\Fonts\msyh.ttc"
LABEL_FONT_RATIO = 0.03   # 字号 = 栏宽 × 该比例
LABEL_BAND_RATIO = 1.6    # 标注带高 = 字号 × 该比例（向上取整）
JPEG_QUALITY = 95
ASPECT_TOLERANCE = 0.02   # 内容区宽高比相对容差
WHITE = (255, 255, 255)
BLACK = (0, 0, 0)

_SIZE_RE = re.compile(r"^\s*(\d+)\s*[xX]\s*(\d+)\s*$")


class PreconditionError(Exception):
    """前提不满足（退出码 2）。"""


class ComposeFailed(Exception):
    """运行或自检失败（退出码 3）。"""


def parse_size(text):
    u"""``'9933x7017'`` -> ``(9933, 7017)``；解析不了抛 PreconditionError。"""
    match = _SIZE_RE.match(text or "")
    if not match:
        raise PreconditionError("--size 无法解析为 WxH: %r" % (text,))
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise PreconditionError("--size 必须为正整数: %r" % (text,))
    return (width, height)


def parse_labels(text):
    u"""逗号分隔的两个非空标注；不是两个抛 PreconditionError。"""
    parts = [part.strip() for part in (text or "").split(",")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise PreconditionError("--labels 必须是逗号分隔的两个非空标注: %r" % (text,))
    return parts


def fit_into_box(src_size, box_w, box_h):
    u"""等比缩放 src_size 到 box 内，返回 ``(new_w, new_h, scale)``。

    以「先填满高度、宽度超了就改按宽度」的规则取缩放比（等价于取
    ``min(box_w/sw, box_h/sh)``），所以宽高比恒等于源——不裁切、不变形。
    """
    src_w, src_h = src_size
    if src_w <= 0 or src_h <= 0:
        raise ComposeFailed("源图尺寸非法: %r" % (src_size,))
    if box_w <= 0 or box_h <= 0:
        raise ComposeFailed("栏内可用区域非正: %dx%d" % (box_w, box_h))
    scale = min(box_w / float(src_w), box_h / float(src_h))
    new_w = max(1, int(round(src_w * scale)))
    new_h = max(1, int(round(src_h * scale)))
    return new_w, new_h, scale


def build_plan(before_size, after_size, canvas_size, labels):
    u"""由两张源图尺寸算出画布几何（内容区、标注带、字号、缩放比），不读像素。"""
    width, height = canvas_size
    col_w = width // 2
    if col_w <= 0:
        raise ComposeFailed("画布太窄，无法分栏: %dx%d" % (width, height))
    font_size = max(1, int(round(col_w * LABEL_FONT_RATIO)))
    band_h = int(math.ceil(font_size * LABEL_BAND_RATIO))
    avail_h = height - band_h
    if avail_h <= 0:
        raise ComposeFailed("标注带高 %d 不小于画布高 %d" % (band_h, height))
    columns = []
    for index, (src_size, label) in enumerate(
            ((before_size, labels[0]), (after_size, labels[1]))):
        col_x = index * col_w
        new_w, new_h, scale = fit_into_box(src_size, col_w, avail_h)
        x0 = col_x + (col_w - new_w) // 2
        y0 = band_h + (avail_h - new_h) // 2
        columns.append({
            "label": label,
            "src_size": (int(src_size[0]), int(src_size[1])),
            "content": (x0, y0, x0 + new_w, y0 + new_h),
            "scale": scale,
            "label_rect": (col_x, 0, col_x + col_w, band_h),
        })
    return {
        "canvas_size": (int(width), int(height)),
        "col_w": col_w,
        "font_size": font_size,
        "band_h": band_h,
        "columns": columns,
    }


def render(plan, before_path, after_path, out_path, dpi):
    u"""按 plan 把两张图贴上、写标注、存 JPEG（只读输入，只新建 out_path）。"""
    from PIL import Image, ImageDraw, ImageFont

    width, height = plan["canvas_size"]
    canvas = Image.new("RGB", (width, height), WHITE)
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype(LABEL_FONT_PATH, plan["font_size"])
    except OSError as exc:
        raise ComposeFailed("无法加载标注字体 %s: %s" % (LABEL_FONT_PATH, exc))

    for path, column in zip((before_path, after_path), plan["columns"]):
        try:
            with Image.open(path) as source:
                image = source.convert("RGB")
        except OSError as exc:
            raise ComposeFailed("无法打开输入图 %s: %s" % (path, exc))
        if image.size != column["src_size"]:
            raise ComposeFailed("输入图尺寸在计划后发生变化: %s" % (path,))

        x0, y0, x1, y1 = column["content"]
        resized = image.resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS)
        canvas.paste(resized, (x0, y0))

        label = column["label"]
        left, top, right, bottom = (int(v) for v in font.getbbox(label))
        text_w, text_h = right - left, bottom - top
        col_x, _col_y, col_right, _band = column["label_rect"]
        if text_w > (col_right - col_x):
            raise ComposeFailed("标注 %r 宽 %d 超出栏宽 %d"
                                % (label, text_w, col_right - col_x))
        text_x = col_x + ((col_right - col_x) - text_w) // 2 - left
        text_y = (plan["band_h"] - text_h) // 2 - top
        draw.text((text_x, text_y), label, font=font, fill=BLACK)

    canvas.save(out_path, "JPEG", quality=JPEG_QUALITY, dpi=(dpi, dpi))
    return out_path


def _has_nonwhite(region):
    u"""区域内存在明显非白像素（容 250，避开 JPEG 噪声）。"""
    return any(low < 250 for low, _high in region.getextrema())


def _has_dark(region):
    u"""区域内存在明显暗像素（亮度 < 128，标注文字的黑芯）。"""
    return region.convert("L").getextrema()[0] < 128


def _disjoint(rects):
    u"""所有矩形两两不重叠（仅共边不算重叠）。"""
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            a, b = rects[i], rects[j]
            if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                return False
    return True


def verify(plan, out_path, dpi):
    u"""重新打开输出，逐项核对；返回 ``(problems, checks, read_dpi)``。"""
    from PIL import Image

    problems = []
    checks = {}
    width, height = plan["canvas_size"]
    read_dpi = None
    with Image.open(out_path) as opened:
        opened.load()
        checks["format_jpeg"] = (opened.format == "JPEG")
        if not checks["format_jpeg"]:
            problems.append("输出不是 JPEG: %s" % opened.format)
        checks["size_ok"] = (opened.size == (width, height))
        if not checks["size_ok"]:
            problems.append("输出像素尺寸 %s 不等于 --size %dx%d"
                            % (opened.size, width, height))
        read_dpi = opened.info.get("dpi")
        if read_dpi is None:
            checks["dpi_ok"] = False
            problems.append("输出 JPEG 未带 dpi 信息")
        else:
            checks["dpi_ok"] = (abs(float(read_dpi[0]) - float(dpi)) < 0.5
                                and abs(float(read_dpi[1]) - float(dpi)) < 0.5)
            if not checks["dpi_ok"]:
                problems.append("输出 dpi 读回 %s 与 --dpi %s 相差不小于 0.5"
                                % (read_dpi, dpi))
        image = opened.convert("RGB")

    inside = True
    aspect = True
    nonwhite = True
    label_dark = True
    for column in plan["columns"]:
        x0, y0, x1, y1 = column["content"]
        if not (0 <= x0 and 0 <= y0 and x1 <= width and y1 <= height
                and x0 < x1 and y0 < y1):
            inside = False
            problems.append("内容区 %s 越出画布" % (column["content"],))
        # 对 plan 的自洽检查：框由源尺寸算出，所以这条只说明输出与 plan 一致。
        # 真正防变形的是 render() 里的 src_size 断言（输入被换掉时它先抛错）。
        src_w, src_h = column["src_size"]
        expected = src_w / float(src_h)
        actual = (x1 - x0) / float(y1 - y0)
        if abs(actual - expected) > ASPECT_TOLERANCE * expected:
            aspect = False
            problems.append("内容区宽高比 %.4f 与源 %.4f 不一致（疑被拉伸/裁切）"
                            % (actual, expected))
        if not _has_nonwhite(image.crop((x0, y0, x1, y1))):
            nonwhite = False
            problems.append("内容区 %s 内没有非白像素（图未贴上）"
                            % (column["content"],))
        if not _has_dark(image.crop(column["label_rect"])):
            label_dark = False
            problems.append("标注带 %s 内没有暗像素（标注未画出）"
                            % (column["label_rect"],))

    no_overlap = _disjoint([column["content"] for column in plan["columns"]])
    if not no_overlap:
        problems.append("两栏内容区互相重叠")

    checks["inside_canvas"] = inside
    checks["no_overlap"] = no_overlap
    checks["aspect_ok"] = aspect
    checks["nonwhite_ok"] = nonwhite
    checks["label_dark_ok"] = label_dark
    return problems, checks, read_dpi


def _probe_size(path):
    u"""只读打开取像素尺寸。"""
    from PIL import Image

    try:
        with Image.open(path) as image:
            return image.size
    except OSError as exc:
        raise ComposeFailed("无法读取输入图 %s: %s" % (path, exc))


def _emit(line):
    u"""打印一行；控制台编码放不下时退回 ASCII 转义，绝不让摘要本身报错。"""
    try:
        sys.stdout.write(line + "\n")
    except UnicodeEncodeError:
        sys.stdout.write(line.encode("ascii", "backslashreplace").decode("ascii") + "\n")


def unique_backup_path(out_path, stamp=None):
    u"""旧对比图的备份落点: `<输出目录>/历史版本/<名>-<时间戳>.jpg`, 撞名追加序号。

    备份必须是**本轮写前**的那张图; 同一秒内重跑不能覆盖上一次的备份。
    """
    out_path = os.path.abspath(out_path)
    folder = os.path.join(os.path.dirname(out_path), BACKUP_DIRNAME)
    stem, ext = os.path.splitext(os.path.basename(out_path))
    stamp = stamp or time.strftime("%Y%m%d_%H%M%S")
    candidate = os.path.join(folder, "%s-%s%s" % (stem, stamp, ext))
    counter = 1
    while os.path.exists(candidate):
        counter += 1
        candidate = os.path.join(folder, "%s-%s-%d%s" % (stem, stamp, counter, ext))
    return candidate


def same_file(a, b):
    u"""两条路径是否指向同一个文件 (存在即比真实路径, 否则比绝对路径)。"""
    def key(path):
        absolute = os.path.abspath(path)
        if os.path.exists(absolute):
            return os.path.normcase(os.path.realpath(absolute))
        return os.path.normcase(absolute)
    return key(a) == key(b)


def out_target_problem(out_path):
    u"""`--out` 是否指着一个"不可能是成品图"的位置; 是就返回一句话原因。

    用户把 `--out` 写成目录（或以分隔符结尾、或指向已存在的目录/设备）时，旧图
    会被移进 `历史版本`、临时图随后发布失败，目录里的成品变成"没有"。这类错误
    在写前就能判死，所以一律退 2、目录与两张输入图分毫不动。

    写目标落在工具包自身／已知送检包内的防护由统一入口 (`cli/path_options.py`)
    承担，这里不重复造第二道判据。
    """
    text = str(out_path)
    if text.endswith(("/", "\\")):
        return u"--out 必须写成成品图文件路径，不能以目录分隔符结尾: %s" % text
    if os.path.isdir(text):
        return u"--out 指向一个已存在的目录，拒绝把成品图写成目录: %s" % text
    if os.path.exists(text) and not os.path.isfile(text):
        return u"--out 指向的不是普通文件（可能是设备/链接/特殊文件）: %s" % text
    parent = os.path.dirname(os.path.abspath(text))
    if os.path.exists(parent) and not os.path.isdir(parent):
        return u"--out 的父路径已存在但不是目录: %s" % parent
    return None


def _emit_summary(args, plan, checks, read_dpi):
    """终端只给结论与几何; 自检细节留在返回的结果块与调用方报告里。"""
    width, height = plan["canvas_size"]
    _emit("out: %s" % args.out)
    _emit("size: %dx%d  dpi: %d (readback %s)" % (width, height, args.dpi,
                                                  read_dpi))
    _emit("label_band_h: %d" % plan["band_h"])
    for index, column in enumerate(plan["columns"]):
        name = "before" if index == 0 else "after"
        x0, y0, x1, y1 = column["content"]
        _emit("content_%s: [%d,%d,%d,%d]" % (name, x0, y0, x1, y1))
    failed = [key for key in sorted(checks) if not checks.get(key)]
    _emit("checks: %d/%d ok%s" % (len(checks) - len(failed), len(checks),
                                  ("" if not failed else " (failed: %s)"
                                   % ",".join(failed))))
    _emit("result: %s" % ("ok" if checks and not failed else "FAILED"))


def build_parser():
    parser = argparse.ArgumentParser(
        prog="cungui map-compare",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=u"把维护前/维护后两张图拼成左右并排的对比图（纯图像拼接，可自检）。",
        epilog=u'示例:\n  cungui map-compare --before "<旧版图.jpg>" '
               u'--after "<新版图.jpg>" --out "<出图目录>\\动态维护前后对比图.jpg"')
    parser.add_argument("--before", required=True, help=u"旧版图路径（只读）")
    parser.add_argument("--after", required=True, help=u"新版图路径（只读）")
    parser.add_argument("--out", required=True,
                        help=u"输出 jpg 文件路径（给目录、以分隔符结尾或父路径不是目录"
                             u"一律写前拒绝）; 已存在时旧图先移入同目录 %s 再发布新图"
                             % BACKUP_DIRNAME)
    parser.add_argument("--size", default=DEFAULT_SIZE,
                        help=u"画布像素 WxH（默认 %s）" % DEFAULT_SIZE)
    parser.add_argument("--dpi", type=int, default=DEFAULT_DPI,
                        help=u"写进 JFIF 头的 dpi（默认 %d）" % DEFAULT_DPI)
    parser.add_argument("--labels", default=DEFAULT_LABELS,
                        help=u"逗号分隔的两个标注文字（默认 %s）" % DEFAULT_LABELS)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    problems = []
    if not os.path.isfile(args.before):
        problems.append("输入 --before 不存在或不是文件: %s" % args.before)
    if not os.path.isfile(args.after):
        problems.append("输入 --after 不存在或不是文件: %s" % args.after)
    if same_file(args.out, args.before) or same_file(args.out, args.after):
        problems.append("--out 与输入图是同一个文件，拒绝把成品写在输入上: %s"
                        % args.out)
    out_problem = out_target_problem(args.out)
    if out_problem:
        problems.append(out_problem)
    size = labels = None
    try:
        size = parse_size(args.size)
    except PreconditionError as exc:
        problems.append(str(exc))
    try:
        labels = parse_labels(args.labels)
    except PreconditionError as exc:
        problems.append(str(exc))
    if problems:
        for problem in problems:
            sys.stderr.write("[前提不满足] %s\n" % problem)
        return _fail_block(EXIT_PRECONDITION, result_block.CODE_PREFLIGHT,
                           args.out,
                           "前提不满足，未写入任何文件，旧成品未动",
                           "按 stderr 提示核对 --before/--after/--out 与 --size/--labels 后重跑")

    # 先渲染到**同盘**临时位置: 渲染或自检失败时旧成品一个字节都不动, 只有
    # 新图通过自检才把旧图移进历史版本并发布。
    out_dir = os.path.dirname(os.path.abspath(args.out)) or "."
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        sys.stderr.write("[合成失败] 输出目录不可用: %s\n" % exc)
        return _fail_block(EXIT_FAILED, result_block.CODE_EXEC, args.out,
                           "输出目录不可用，未写入任何文件，旧成品未动",
                           "检查 --out 所在目录的写权限后重跑")
    temp_path = os.path.join(out_dir, ".%s.partial-%d.jpg"
                             % (os.path.basename(args.out), os.getpid()))
    backup_path = "none"
    published = False
    try:
        plan = build_plan(_probe_size(args.before), _probe_size(args.after),
                          size, labels)
        render(plan, args.before, args.after, temp_path, args.dpi)
        problems, checks, read_dpi = verify(plan, temp_path, args.dpi)
        if problems:
            raise ComposeFailed("自检不通过: %s" % "; ".join(problems))
        _emit_summary(args, plan, checks, read_dpi)
        if os.path.exists(args.out):
            backup_path = unique_backup_path(args.out)
            os.makedirs(os.path.dirname(backup_path), exist_ok=True)
            shutil.move(args.out, backup_path)
        os.replace(temp_path, args.out)
        published = True
    except ComposeFailed as exc:
        sys.stderr.write("[合成失败] %s\n" % exc)
        _discard(temp_path)
        return _fail_block(EXIT_FAILED, result_block.CODE_GATE, args.out,
                           "合成或自检不通过，未发布新图；旧成品未动",
                           "按 stderr 提示核对输入图与 --size/--dpi 后重跑；旧成品仍存在")
    except OSError as exc:
        sys.stderr.write("[合成失败] %s\n" % exc)
        _discard(temp_path)
        if backup_path != "none" and not os.path.exists(args.out):
            return _fail_block(
                5, result_block.CODE_EXEC, args.out,
                "发布失败：旧对比图已移入备份、新图未就位，成品位置当前为空（写入未认证）",
                "停止原发布调用并严禁重试；把备份 %s 复制回原名 %s 后再重跑；"
                "不要当作本轮已出新图" % (backup_path, args.out),
                backup=backup_path, written="unknown")
        return _fail_block(EXIT_FAILED, result_block.CODE_EXEC, args.out,
                           "合成失败（可能为磁盘/权限问题），旧成品未动",
                           "查看 stderr 排查后重跑")

    if not published:
        return _fail_block(EXIT_FAILED, result_block.CODE_EXEC, args.out,
                           "合成未完成，未发布新图", "重跑 cungui map-compare")
    result_block.emit(
        "map-compare", 0, result_block.CODE_NONE,
        written="yes", output_path=os.path.abspath(args.out),
        backup=os.path.abspath(backup_path) if backup_path != "none" else "none",
        summary="动态维护前后对比图已生成（%dx%d, %d dpi）%s"
                % (plan["canvas_size"][0], plan["canvas_size"][1], args.dpi,
                   "；旧图已备份" if backup_path != "none" else ""),
        next_action="这是维护对比图，不代替图面目视：请设计人员看一眼左旧右新与标注，"
                    "再按成果目录规范分发进 6.阳光系统公开材料文件")
    return EXIT_OK


def _discard(path):
    u"""删掉本次渲染的临时图 (删不掉只留一个半成品, 不影响旧成品)。"""
    try:
        os.remove(path)
    except OSError:
        pass


def _fail_block(exit_code, code, out_path, summary, next_action, backup="none",
                written="no"):
    u"""失败出口: 如实写明写没写、旧成品与备份在哪, 不把旧图说成本轮新图。"""
    result_block.emit("map-compare", exit_code, code, written=written,
                      output_path=os.path.abspath(out_path), backup=backup,
                      summary=summary, next_action=next_action)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
