#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""stamp_maint_date: 在图框**外**、底栏线下方补一行「动态维护时间：XXXX年XX月」。

按备案成果板式：那一行不在底栏里，而是在
「底栏底线」与「页边线」之间那条空白带里，与「编制单位」分居两框、各不相干。
所以本脚本**只往空白带里画一行字**，框内的任何元素（编制单位、图面、图例、
表格）一个像素都不改——这是它与「遮白重画」方案的根本区别。

为什么在导出之后画，而不是做成模板里的文字元素（设计口径）
    动态维护前后对比图必须由 compose_compare_figure.py 拼，那张图上的字只能
    脚本画；为了口径一致，统一走脚本，三个模板保持原样不动。交付目录里只有
    jpg（2 库 + 4 图）、没有 mxd，所以不存在「mxd 另存就没这行字」的问题。

只对动态维护图加
    由 `export_maps.py --maint-date 2026-09` 打开；不传这个参数，本脚本不运行，
    图与模板都不受影响（新编村规等不传）。

做与不做
    只做位图几何与文字：不解码业务内容、不读图内已有文字、不判断图上对不对。
    输入只以只读方式打开；输出先写同目录临时文件、自检通过才原子替换，失败则
    原文件不动（不留半成品）。

退出码
    0  成功（自检全过，已替换）
    2  前提不满足，一个字都没写（输入不存在 / 找不到底栏线或页边线 / 带宽不足 /
       临时图写不下去或替换不了）
    3  自检失败（输出已丢弃，原文件未动）

用法
    python stamp_maint_date.py <job.json>

job.json 字段（UTF-8；由 export_maps 用 write_job 写，中文不进命令行）：
    jpeg      要改的 jpg 绝对路径（就地替换；临时图写它自己的目录，同卷才原子）
    outDir    报告目录（stamp_result.json 写这里，可以与被改的图不同盘）
    page      [宽, 高] cm，用于厘米换算像素
    band      [x0, y0, x1, y1] cm，底栏区域（用来定位底栏底线）
    right_cm  右对齐到哪一列的厘米坐标
    date      时间文本，形如 "2026年09月"
    font_pt   字号，默认 24（与模板里的「编制单位」同号，取自参考截图实测）
    quality   JPEG 质量，默认 95
"""
import json
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFont

EXIT_OK = 0
EXIT_PRECONDITION = 2
EXIT_FAILED = 3

FONT_PATH = r"C:\Windows\Fonts\msyh.ttc"   # 与模板文字（Microsoft YaHei）同一字体
DATE_TEXT = u"动态维护时间：%s"

LINE_DARK = 180       # 认定「线」的灰度阈值
LINE_FRACTION = 0.5   # 一行里超过这个比例是暗的，就算横线
MIN_GAP_PX = 2        # 字迹与上下两条线之间至少留几像素
FRAME_DIFF_MIN = 32          # 单像素灰度变化达到该值视为非 JPEG 量化抖动的实质改动
FRAME_DIFF_MAX_RATIO = 1e-4  # 图框内实质改动像素占比上限（防局部误绘与整图失真）


def _gray(im):
    return im.convert("L")


def find_h_lines(gray, y_from, y_to, x_from, x_to):
    """在指定行区间里找出「整行大面积是暗的」行号（像素）。

    不写死行号：换 dpi、换图幅都会变，这里按实测找线。
    """
    px = gray.load()
    wide = x_to - x_from
    out = []
    for y in range(max(0, y_from), min(gray.size[1], y_to)):
        n = sum(1 for x in range(x_from, x_to) if px[x, y] < LINE_DARK)
        if n >= wide * LINE_FRACTION:
            out.append(y)
    return out


def stamp(job):
    """按 job 干活，返回 (退出码, 报告 dict)。"""
    src = job["jpeg"]
    if not os.path.isfile(src):
        return EXIT_PRECONDITION, {"error": "input not found: %s" % src}

    im = Image.open(src)
    im.load()
    W, H = im.size
    page_w, page_h = [float(v) for v in job["page"]]
    px_cm = W / page_w
    rep = {"jpeg": src, "pixels": [W, H], "px_per_cm": round(px_cm, 4),
           "dpi_read": list(im.info.get("dpi") or [])}

    if abs(H / page_h - px_cm) / px_cm > 0.005:
        return EXIT_PRECONDITION, dict(
            rep, error="page aspect mismatch: %.4f px/cm vs %.4f px/cm"
                       % (px_cm, H / page_h))

    bx0, by0, bx1, by1 = [float(v) for v in job["band"]]
    win_x0 = max(0, int(round(bx0 * px_cm)))
    win_x1 = min(W, int(round(bx1 * px_cm)))
    gray = _gray(im)

    # 1. 底栏底线：底栏窗口里最后一条整行暗线
    slop = max(3, int(round(0.08 * px_cm)))
    band_rows = find_h_lines(gray, int(round(H - by1 * px_cm)) - slop,
                             int(round(H - by0 * px_cm)) + slop,
                             win_x0, win_x1)
    if not band_rows:
        return EXIT_PRECONDITION, dict(
            rep, error="band bottom line not found in y %s" % (job["band"],))
    band_bottom = band_rows[-1]

    # 2. 页边线：底线下方第一条整行暗线（模板的页边矩形），拿不到就用图底
    below = find_h_lines(gray, band_bottom + 2, H, win_x0, win_x1)
    page_line = below[0] if below else H - 1
    top = band_bottom + MIN_GAP_PX
    bottom = page_line - MIN_GAP_PX
    rep.update({"band_bottom_px": band_bottom, "page_line_px": page_line,
                "strip_px": [top, bottom],
                "strip_h_cm": round((bottom - top + 1) / px_cm, 4)})
    if bottom - top < 8:
        return EXIT_PRECONDITION, dict(
            rep, error="strip between the band line and the page border is too "
                       "thin: %d px" % (bottom - top + 1))

    text_right = int(round(float(job["right_cm"]) * px_cm))
    font_pt = float(job.get("font_pt", 24))
    font_px = max(6, int(round(font_pt / 72.0 * 2.54 * px_cm)))
    font = ImageFont.truetype(FONT_PATH, font_px)
    txt = DATE_TEXT % job["date"]

    draw = ImageDraw.Draw(im)
    # 先量字迹高度，再把整块垂直居中放进带里（不让字贴着任何一条线）
    probe = draw.textbbox((0, 0), txt, font=font, anchor="rt")
    ink_h = probe[3] - probe[1]
    if ink_h > bottom - top + 1:
        return EXIT_PRECONDITION, dict(
            rep, error="text %d px does not fit the strip %d px"
                       % (ink_h, bottom - top + 1))
    ink_top = top + int(round((bottom - top + 1 - ink_h) / 2.0))
    y_anchor = ink_top - probe[1]
    draw.text((text_right, y_anchor), txt, font=font, fill=(0, 0, 0),
              anchor="rt")
    bb = draw.textbbox((text_right, y_anchor), txt, font=font, anchor="rt")
    rep["text"] = {"text": txt, "font_pt": font_pt, "font_px": font_px,
                   "bbox_px": [int(v) for v in bb]}

    # 3. 写临时文件，自检通过才替换。
    # 临时图必须落在**目标图同目录同卷**：job["outDir"] 是中间产物目录（省略
    # --work-dir 时在系统临时盘），与 --outdir 常不在同一个盘，跨卷 os.replace
    # 直接失败，交付目录里就留下一张「已导出、未标维护日期」的半成品。文件名带
    # pid 防同目录并发互撞；保存、自检、替换任一失败都在 finally 里删掉残件。
    src_dir = os.path.dirname(os.path.abspath(src)) or "."
    tmp = os.path.join(src_dir, "._stamp_%d_%s.tmp.jpg"
                       % (os.getpid(),
                          os.path.splitext(os.path.basename(src))[0]))
    try:
        want_dpi = im.info.get("dpi") or (px_cm * 2.54, px_cm * 2.54)
        try:
            im.save(tmp, "JPEG", quality=int(job.get("quality", 95)),
                    dpi=want_dpi, subsampling=0)
        except OSError as exc:
            return EXIT_PRECONDITION, dict(
                rep, error="cannot write the temp jpeg next to the figure: %s"
                           % exc)
        rep["bytes"] = [os.path.getsize(src), os.path.getsize(tmp)]

        ok, checks = _verify(src, tmp, rep, band_bottom, page_line, top, bottom,
                             text_right, ink_h, px_cm)
        rep["checks"] = checks
        if not ok:
            return EXIT_FAILED, rep
        try:
            os.replace(tmp, src)
        except OSError as exc:
            return EXIT_PRECONDITION, dict(
                rep, error="cannot replace the figure with the stamped copy: %s"
                           % exc)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    rep["replaced"] = True
    return EXIT_OK, rep


def _verify(src, tmp, rep, band_bottom, page_line, top, bottom, text_right,
            ink_h, px_cm):
    """自检：替代手工「看一眼结果」。

    ① 像素尺寸不变 ② 底栏底线与页边线仍在原位
    ③ 带内墨迹行的跨度 ≥ 0.6 × 字高（只卡下限，不判行数）
    ④ 右缘落在 right_cm 附近
    ⑤ **框内墨迹量不变**——证明除这条带以外一个像素都没动（编制单位、图面、
       图例、表格都在这一侧）
    """
    checks = []
    before = _gray(Image.open(src))
    after = _gray(Image.open(tmp))
    ok = True

    def add(name, good, detail=""):
        nonlocal ok
        checks.append({"check": name, "ok": bool(good), "detail": detail})
        ok = ok and bool(good)

    add("same_size", before.size == after.size,
        "%s -> %s" % (before.size, after.size))
    pa, pb = before.load(), after.load()
    w = before.size[0]

    def line_ink(img, y):
        p = img.load()
        return sum(1 for x in range(w) if p[x, y] < LINE_DARK)

    add("band_bottom_line", line_ink(after, band_bottom) >= w * 0.9,
        "row %d ink=%d" % (band_bottom, line_ink(after, band_bottom)))
    add("page_border_line", line_ink(after, page_line) >= w * 0.9,
        "row %d ink=%d" % (page_line, line_ink(after, page_line)))

    # 页边矩形的竖线在每一行都占一个像素，统计文字行时必须排除它们，
    # 否则「每行都有墨」和「右缘等于页边线」这两个结论都会被它们带偏。
    def border_cols(img):
        p = img.load()
        tall = img.size[1]
        out = []
        for x in range(w):
            if sum(1 for y in range(0, tall, 4) if p[x, y] < LINE_DARK) \
                    >= tall / 4.0 * 0.8:
                out.append(x)
        return out

    borders = set(border_cols(after))
    span = [x for x in range(w) if x not in borders]

    rows = []
    for y in range(top, bottom):
        rows.append(sum(1 for x in span if pb[x, y] < LINE_DARK))
    ink_rows = [y for y, n in zip(range(top, bottom), rows) if n]
    if ink_rows:
        # 判据只有下限：墨迹行跨度 ≥ 0.6 × 字高。它不判行数，也不判有没有溢出到带外。
        add("one_text_line", (ink_rows[-1] - ink_rows[0] + 1) >= 0.6 * ink_h,
            "rows %d..%d of strip %d..%d, ink_h=%d"
            % (ink_rows[0], ink_rows[-1], top, bottom, ink_h))
    else:
        add("one_text_line", False, "no ink in the strip")

    x_max = 0
    for y in ink_rows or range(top, bottom):
        for x in range(w - 1, 0, -1):
            if x in borders:
                continue
            if pb[x, y] < LINE_DARK:
                x_max = max(x_max, x)
                break
    add("right_edge", abs(x_max - text_right) <= 0.25 * px_cm,
        "x=%d want=%d (%.3f cm)" % (x_max, text_right, x_max / px_cm))

    box = (0, 0, w, band_bottom)
    diff = ImageChops.difference(before.crop(box), after.crop(box))
    hist = diff.histogram()
    total = w * band_bottom or 1
    changed = sum(hist[FRAME_DIFF_MIN:])
    ratio = changed / float(total)
    add("inside_frame_unchanged", ratio < FRAME_DIFF_MAX_RATIO,
        "changed(|d|>=%d) %d/%d (%.6f)"
        % (FRAME_DIFF_MIN, changed, total, ratio))
    return ok, checks


def main(argv):
    if len(argv) != 2:
        sys.stderr.write("usage: stamp_maint_date.py <job.json>\n")
        return EXIT_PRECONDITION
    with open(argv[1], encoding="utf-8") as fh:
        job = json.load(fh)
    code, rep = stamp(job)
    out_dir = job.get("outDir") or os.path.dirname(job["jpeg"])
    if out_dir and os.path.isdir(out_dir):
        with open(os.path.join(out_dir, "stamp_result.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(rep, fh, ensure_ascii=False, indent=1)
    sys.stdout.write(json.dumps(rep, ensure_ascii=False, indent=1)[:4000] + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
