#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P3 runtime map export - post-processing half (python3 + Pillow).

Two jobs arcpy cannot do: rewrite the JPEG's JFIF density marker from the
export dpi (106) to 300 without re-encoding, and measure the produced page
programmatically.  No image is ever displayed and no image content is read by
a human: every number below is a pixel count, a size or a boolean.

Modes (job["mode"]):

  jfif    - rewrite the 4 density bytes at the JFIF APP0 marker, then read the
            file back with Pillow and assert 300 dpi.  File size must not
            change (the rewrite is byte-for-byte length preserving).
  measure - page pixel size, ink ratio inside the data frame (the white-map
            judgement: a broken data source exports 0.27 %, a normal page
            21-27 %, so 2 % is the threshold), plus the legend judgement when
            a legend block is given.
  all     - jfif then measure.

The legend judgement is what D2 asks for and is entirely geometric: the content
box is the ink bounding box inside the legend RANGE (expanded by
legend.window_pad_cm), and J1 (content left - legend title right edge), J2
(content bottom - bottom band rule) and "inside the
range" all follow from it.  Nothing in the ArcObjects object model reports the
drawn legend content, so the page is the only source of truth here.

Job fields: mode, jpeg, outDir, page [w_cm,h_cm], dpi_px [w,h], jfif_dpi,
regions {name: [x_cm, y_cm_bottom_up, w_cm, h_cm]}, legend {range_cm,
window_pad_cm, require {...}, reference_cm {...}},
table_seam {x_cm: [x0,x1], y_table_cm, y_rule_cm, row_h_cm, tol_px} (planning
figure only: the table's last rule must sit on the bottom band rule with no
white row between; the row pitch is what identifies the table's own grid, since
an aligned pair shows as a single rule)
"""

import json
import math
import os
import struct
import sys
from statistics import median

from PIL import Image

INK = 240          # grey level below which a pixel counts as ink
INK_LIMIT = 245    # the legend measurement uses a slightly looser threshold
COLOR_DELTA = 18   # channel spread above which a pixel counts as colour
WHITE_MAP_INK_PCT = 2.0


def write_json(path, obj):
    with open(path, 'w', encoding='ascii') as fh:
        fh.write(json.dumps(obj, ensure_ascii=True, indent=1))


# ---------------------------------------------------------------------- jfif

def jfif_rewrite(path, want_dpi):
    """Set the JFIF APP0 densities to want_dpi.  Returns a report dict.

    The JFIF APP0 segment layout is: FF D8 | FF E0 | len(2) | 'JFIF\\0' |
    version(2) | units(1) | Xdensity(2) | Ydensity(2) ... so units is at
    offset 13 and the two densities at 14-17.  P1 measured the ArcMap export
    as units=1 with 106/106 there.
    """
    with open(path, 'rb') as fh:
        data = bytearray(fh.read())
    size_before = len(data)
    out = {'jpeg': path, 'bytes_before': size_before}
    if data[0:2] != b'\xff\xd8':
        raise SystemExit('not a JPEG (no SOI): %s' % path)
    if data[2:4] != b'\xff\xe0':
        raise SystemExit('no APP0 marker at offset 2 (not JFIF): %s' % path)
    if bytes(data[6:11]) != b'JFIF\x00':
        raise SystemExit('APP0 is not a JFIF identifier')
    out['units_before'] = data[13]
    out['density_before'] = list(struct.unpack('>HH', bytes(data[14:18])))
    struct.pack_into('>HH', data, 14, want_dpi, want_dpi)
    with open(path, 'wb') as fh:
        fh.write(bytes(data))
    out['bytes_after'] = os.path.getsize(path)
    out['bytes_unchanged'] = out['bytes_after'] == size_before
    with Image.open(path) as im:
        dpi = im.info.get('dpi')
    out['dpi_readback'] = [int(round(v)) for v in dpi] if dpi else None
    out['dpi_ok'] = bool(dpi and abs(dpi[0] - want_dpi) < 0.5
                         and abs(dpi[1] - want_dpi) < 0.5)
    return out


# -------------------------------------------------------------------- metrics

def region_box(box_cm, page, pxcm, size):
    x, y, w, h = box_cm
    x0 = max(0, int(round(x * pxcm)))
    x1 = min(size[0], int(round((x + w) * pxcm)))
    y0 = max(0, int(round((page[1] - (y + h)) * pxcm)))
    y1 = min(size[1], int(round((page[1] - y) * pxcm)))
    return x0, y0, x1, y1


def measure_region(gray, rgb, box_cm, page, pxcm):
    x0, y0, x1, y1 = region_box(box_cm, page, pxcm, gray.size)
    g = gray.crop((x0, y0, x1, y1))
    w, h = g.size
    px = g.load()
    cpx = rgb.crop((x0, y0, x1, y1)).load()
    dark = colour = 0
    rows = [0] * h
    minx, miny, maxx, maxy = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            if px[x, y] < INK:
                dark += 1
                rows[y] += 1
                if x < minx:
                    minx = x
                if y < miny:
                    miny = y
                if x > maxx:
                    maxx = x
                if y > maxy:
                    maxy = y
                r, gg, b = cpx[x, y][:3]
                if max(r, gg, b) - min(r, gg, b) > COLOR_DELTA:
                    colour += 1
    out = {'px': [w, h], 'ink_px': dark,
           'ink_pct': round(100.0 * dark / (w * h), 3) if w * h else None,
           'colour_pct': round(100.0 * colour / (w * h), 3) if w * h else None}
    if maxx >= 0:
        out['bbox_px'] = [minx, miny, maxx, maxy]
        out['right_gap_px'] = w - 1 - maxx
        out['bottom_gap_px'] = h - 1 - maxy
    return out


def measure_picture(gray, rgb, spec, page, pxcm):
    """Is the wind-rose picture actually on the page?

    The picture element carries a bitmap inside the .mxd.  When that image is
    missing -- a dead source path, or SavePictureInDocument=False, which is the
    state this template was in for months -- ArcMap draws NOTHING and reports
    no error, so the figure looked finished except for one missing decoration.
    The judge is therefore ink inside the element's own box, measured on the
    export like the legend and the table seam.  The drawn ink's bounding box is
    also reported: a square rose that comes out non-square means the picture was
    stretched into the box instead of keeping its aspect ratio.
    """
    m = measure_region(gray, rgb, spec['box_cm'], page, pxcm)
    need = float(spec.get('min_ink_pct', 1.0))
    m['min_ink_pct'] = need
    m['ok'] = bool(m.get('ink_pct') is not None and m['ink_pct'] >= need)
    if m.get('bbox_px'):
        x0, y0, x1, y1 = m['bbox_px']
        m['ink_aspect'] = round((x1 - x0 + 1) / float(y1 - y0 + 1), 4)
        m['ink_centre_x_cm'] = round(spec['box_cm'][0]
                                     + (x0 + x1 + 1) / 2.0 / pxcm, 3)
        ref = spec.get('centre_ref_cm')
        if ref is not None:
            # The user asked for the wind rose and the scale bar to line up
            # horizontally.  That is a claim about the DRAWN
            # graphic, not about the element box: the jpg's content sits off
            # centre inside its own canvas, so the box is offset on purpose.
            tol = float(spec.get('centre_tol_cm', 0.1))
            dx = round(m['ink_centre_x_cm'] - float(ref), 3)
            m['centre_ref_cm'] = float(ref)
            m['centre_tol_cm'] = tol
            m['centre_dx_cm'] = dx
            m['centre_ok'] = abs(dx) <= tol
            m['ok'] = bool(m['ok'] and m['centre_ok'])
    return m


def measure_structure(gray, lbrt, page, pxcm):
    """Rows and columns of the drawn legend inside the measured content box.

    ArcMap fits the legend to its frame by choosing the column count itself, so
    the question that matters is whether (rows drawn) x (columns drawn) can hold
    every entry -- a legend that runs out of room silently loses the extra rows.
    Columns are the patch plateaus of the column ink profile: a patch column is
    dense over nearly the whole content height, while labels and gaps are not.
    Rows are the ink bands; the columns are row-aligned, so the bands are the
    rows of the tallest column.
    """
    left, bottom, right, top = lbrt
    x0, y0, x1, y1 = region_box([left, bottom, right - left, top - bottom],
                                page, pxcm, gray.size)
    w, h = x1 - x0, y1 - y0
    out = {'rows_drawn': 0, 'columns_drawn': 0, 'capacity': 0}
    if w <= 0 or h <= 0:
        return out
    px = gray.crop((x0, y0, x1, y1)).load()
    prof = [sum(1 for j in range(h) if px[i, j] < INK_LIMIT) for i in range(w)]
    plateau = 0.35 * h                      # a patch column is ~0.5-0.8 of h
    min_run = int(round(0.6 * pxcm))        # the patch is 40 pt = 1.41 cm wide
                                            # (narrower when ArcMap shrinks it)
    runs = []
    cur = None
    for i, v in enumerate(prof):
        if v >= plateau:
            if cur is None:
                cur = [i, i]
            cur[1] = i
        elif cur is not None:
            if cur[1] - cur[0] + 1 >= min_run:
                runs.append(cur)
            cur = None
    if cur is not None and cur[1] - cur[0] + 1 >= min_run:
        runs.append(cur)
    rows = [sum(1 for i in range(w) if px[i, j] < INK_LIMIT) for j in range(h)]
    bands = 0
    inband = False
    for v in rows:
        if v > 0 and not inband:
            bands += 1
            inband = True
        elif v == 0:
            inband = False
    out['rows_drawn'] = bands
    out['columns_drawn'] = len(runs)
    out['capacity'] = bands * len(runs)
    if runs:
        out['column_x_cm'] = [[round((x0 + r[0]) / pxcm, 3),
                               round((x0 + r[1] + 1) / pxcm, 3)] for r in runs]
        # rows per column, counted over that column's own patch strip: the sum is
        # the number of entries actually drawn (a line patch shows as a thin band
        # just like an area patch, and every entry has one patch at the column's
        # left edge).
        slice_px = int(round(1.45 * pxcm))
        per_col = []
        row_gaps = []
        for r in runs:
            a = r[0]
            b = min(w, a + slice_px)
            strip = [sum(1 for i in range(a, b) if px[i, j] < INK_LIMIT)
                     for j in range(h)]
            centres = []
            start = None
            for j, v in enumerate(strip + [0]):
                if v > 0 and start is None:
                    start = j
                elif v == 0 and start is not None:
                    centres.append((start + j - 1) / 2.0)
                    start = None
            per_col.append(len(centres))
            row_gaps.extend((b - a) / pxcm
                            for a, b in zip(centres, centres[1:]))
        out['rows_per_column'] = per_col
        out['drawn_entries'] = sum(per_col)
        out['row_gaps_cm'] = row_gaps
    return out


def measure_legend(gray, legend, page, pxcm):
    """Measure the legend content box and judge it against the contract.

    The measurement window is the legend RANGE expanded by legend.window_pad_cm
    on every side: far enough out that content overflowing the range is still
    seen (the window is deliberately NOT the frame, which ArcMap moves around
    inside the range), yet clear of the neighbouring layout elements -- the
    planning table band, the page border line, the credit line, the bottom band
    rule, the data frame and the legend title.  The range itself holds nothing
    but legend content, so no border-line stripping is needed.
    """
    rng = [float(v) for v in legend['range_cm']]
    pad = float(legend.get('window_pad_cm', 0.4))
    win = [rng[0] - pad, rng[1] - pad, rng[2] + 2 * pad, rng[3] + 2 * pad]
    req = legend['require']
    ref = legend['reference_cm']
    tol_cm = req['fit_tol_px'] / pxcm
    x0, y0, x1, y1 = region_box(win, page, pxcm, gray.size)
    out = {'range_cm': [round(v, 3) for v in rng],
           'window_cm': [round(v, 3) for v in win],
           'require': req}
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return dict(out, measured=False, ok=False,
                    reason='empty measurement window')
    g = gray.crop((x0, y0, x1, y1))
    px = g.load()
    minx, miny, maxx, maxy = w, h, -1, -1
    ink = 0
    for j in range(h):
        for i in range(w):
            if px[i, j] < INK_LIMIT:
                ink += 1
                if i < minx:
                    minx = i
                if j < miny:
                    miny = j
                if i > maxx:
                    maxx = i
                if j > maxy:
                    maxy = j
    out['window_px'] = [w, h]
    out['ink_px'] = ink
    if maxx < 0:
        return dict(out, measured=False, ok=False,
                    reason='no ink inside the measurement window')
    left = (x0 + minx) / pxcm
    right = (x0 + maxx + 1) / pxcm
    bottom = page[1] - (y0 + maxy + 1) / pxcm
    top = page[1] - (y0 + miny) / pxcm
    out['measured'] = True
    out['content_cm'] = [round(left, 3), round(bottom, 3),
                         round(right - left, 3), round(top - bottom, 3)]
    out['content_lbrt_cm'] = [round(left, 3), round(bottom, 3),
                              round(right, 3), round(top, 3)]
    out['inside_range'] = bool(left >= rng[0] - tol_cm
                              and right <= rng[0] + rng[2] + tol_cm
                              and bottom >= rng[1] - tol_cm
                              and top <= rng[1] + rng[3] + tol_cm)
    out['j1_cm'] = round(left - ref['legend_title_right'], 3)
    out['j2_cm'] = round(bottom - ref['bottom_rule_y'], 3)
    # a clipped box means the content ran into the window edge, so the reported
    # width/height are lower bounds and the range check is the reliable signal
    out['clipped'] = bool(left <= win[0] + tol_cm
                          or bottom <= win[1] + tol_cm
                          or right >= win[0] + win[2] - tol_cm
                          or top >= win[1] + win[3] - tol_cm)
    # ArcMap fits the legend to its frame.  Two things must be verified from the
    # drawing: the columns it used times the rows it drew must be able to hold
    # every entry (it drops the surplus silently), and the rows must be at the
    # pitch the contract asks for (it shrinks them instead of dropping when the
    # requested column count is too small).  These pixel heuristics cannot
    # always recognise line patches.  Unknown means manual review, not a pass
    # and not proof that the correctly rendered legend should be blocked.
    entries = int(legend.get('entries') or 0)
    out['entries'] = entries
    out.update(measure_structure(gray, out['content_lbrt_cm'], page, pxcm))
    out['entries_drawn_ok'] = None
    if entries > 0 and out['columns_drawn'] > 0:
        out['entries_drawn_ok'] = bool(out['drawn_entries'] >= entries)
    pitch = float(legend.get('row_pitch_cm') or 0)
    rows = out['rows_drawn']
    out['pitch_ok'] = None
    out['pitch_applicable'] = rows > 1
    gaps = out.get('row_gaps_cm', [])
    if pitch > 0 and gaps:
        out['row_pitch_drawn_cm'] = round(median(gaps), 3)
        out['pitch_ok'] = all(abs(gap - pitch) <= 0.15 * pitch for gap in gaps)
    elif rows == 1:
        # A single row has no inter-row spacing to compress.
        out['pitch_ok'] = True
    checks = {'inside_range': out['inside_range'],
              'j1': out['j1_cm'] >= req['label_gap_cm'],
              'j2': out['j2_cm'] >= req['bottom_gap_cm'],
              'entries_drawn': out['entries_drawn_ok'],
              'pitch': out['pitch_ok']}
    out['checks'] = checks
    out['manual_review'] = ['legend.' + key for key, value in checks.items()
                            if value is None]
    out['ok'] = all(value is not False for value in checks.values())
    out['verified'] = out['ok'] and not out['manual_review']
    return out


# ---------------------------------------------------------------- table seam

def measure_table_seam(gray, spec, page, pxcm):
    """Does the planning table's last rule sit ON the bottom band rule?

    The table band is pinned to a box (contract table.box_cm_x0y0x1y1) and the
    table itself is drawn as graphics, so the drawn result is only knowable from
    the page: between the table's last horizontal rule and the band rule below
    it there must be no white row.  A single white row was exactly the 4 px seam
    previously observed (table rule at y 2.84, band rule at 2.72).

    spec: {x_cm: [x0, x1], y_table_cm, y_rule_cm, row_h_cm, tol_px}

    Which rule is the table's and which is the band's cannot be told from the
    ink alone: where they are aligned there is only ONE rule to see.  The grid
    is what tells them apart -- the table's last rule has a sibling one row
    pitch above it, the band rule has blank page above it.  So a rule only
    counts as "the table's bottom" when another full-width rule sits row_h_cm
    above it (the band rule does not qualify on a page where the table stops
    short, which is exactly the state the user rejected).

    Fail-closed: no grid rule near the pinned box bottom, no band rule near its
    reference, or any white row between them -- all are failures.
    """
    x0, x1 = [float(v) for v in spec['x_cm']]
    y_t = float(spec['y_table_cm'])
    y_r = float(spec['y_rule_cm'])
    row_h = float(spec['row_h_cm'])
    tol = int(spec.get('tol_px', 2))
    pad = 0.10                       # scan a little past both rules
    out = {'x_cm': [round(x0, 3), round(x1, 3)],
           'y_table_expected_cm': round(y_t, 3),
           'y_rule_expected_cm': round(y_r, 3),
           'row_h_cm': round(row_h, 4), 'tol_px': tol}
    c0 = int(round(x0 * pxcm)) + 3
    c1 = int(round(x1 * pxcm)) - 3
    if c1 - c0 < 10:
        return dict(out, measured=False, ok=False, reason='x span too narrow')
    # the band must reach past one full row pitch above the table's last rule,
    # otherwise the grid test below has no sibling to compare against
    top = max(y_t, y_r) + max(pad, row_h * 1.5)
    bot = min(y_t, y_r) - pad
    r0 = int(math.floor((page[1] - top) * pxcm))
    r1 = int(math.ceil((page[1] - bot) * pxcm))
    rows = []
    for r in range(r0, r1 + 1):
        ink = 0
        for c in range(c0, c1):
            if gray.getpixel((c, r)) < INK:
                ink += 1
        rows.append((r, ink / float(c1 - c0), page[1] - (r + 0.5) / pxcm))
    if not rows:
        return dict(out, measured=False, ok=False, reason='empty scan band')

    rules = [row[0] for row in rows if row[1] >= 0.80]
    out['rules_px'] = rules
    if not rules:
        return dict(out, measured=True, ok=False,
                    reason='no full-width rule inside the scan band')
    pitch = row_h * pxcm
    grid = [r for r in rules
            if any(abs((r - pitch) - other) <= 3.0 for other in rules)]
    out['grid_rules_px'] = grid
    out['row_pitch_px'] = round(pitch, 2)

    def nearest(cands, target_y):
        best = None
        for r in cands:
            d = abs(r - (page[1] - target_y) * pxcm)
            if best is None or d < best[0]:
                best = (d, r)
        return best

    t_hit = nearest(grid, y_t)
    r_hit = nearest(rules, y_r)
    out['table_found_px'] = None if t_hit is None else t_hit[1]
    out['rule_found_px'] = None if r_hit is None else r_hit[1]
    if t_hit is None:
        return dict(out, measured=True, ok=False,
                    reason='no table grid rule in the scan band')
    y_of = dict((row[0], row[2]) for row in rows)
    if t_hit[1] in y_of:
        out['y_table_got_cm'] = round(y_of[t_hit[1]], 3)
    if not (r_hit is None) and r_hit[1] in y_of:
        out['y_rule_got_cm'] = round(y_of[r_hit[1]], 3)
    out['table_offset_px'] = int(round(t_hit[0]))
    out['rule_offset_px'] = None if r_hit is None else int(round(r_hit[0]))
    if r_hit is None:
        return dict(out, measured=True, ok=False,
                    reason='no bottom band rule found near its measured centre')
    lo, hi = min(t_hit[1], r_hit[1]), max(t_hit[1], r_hit[1])
    between = [row for row in rows if lo < row[0] < hi]
    out['rows_between'] = len(between)
    out['dy_px'] = int(r_hit[1] - t_hit[1])
    white = [row for row in between if row[1] < 0.35]
    out['white_rows_px'] = len(white)
    out['between_max_ink_frac'] = (round(max([row[1] for row in between]), 3)
                                   if between else None)
    checks = {'table_rule_at_box_bottom': bool(t_hit[0] <= tol),
              'table_rule_not_below_band': bool(r_hit[1] >= t_hit[1]),
              'band_rule_near_reference': bool(r_hit[0] <= tol),
              'no_white_seam': bool(not white)}
    out['checks'] = checks
    out['ok'] = all(checks.values())
    if not out['ok']:
        out['reason'] = ('table rule at row %s (expected within %d px of row %.0f), '
                         'band rule at row %s, %d px apart, %d white row(s) '
                         'between them'
                         % (out['table_found_px'], tol,
                            (page[1] - y_t) * pxcm, out['rule_found_px'],
                            out['dy_px'], len(white)))
    return out


def do_measure(job):
    page = job.get('page', [59.409, 84.102])
    with Image.open(job['jpeg']) as im:
        gray = im.convert('L')
        rgb = im.convert('RGB')
        size = list(gray.size)
        pxcm = size[0] / page[0]
        out = {'jpeg': job['jpeg'], 'size_px': size, 'pxcm': round(pxcm, 4)}
        if job.get('dpi_px'):
            out['expected_px'] = job['dpi_px']
            out['pixel_ok'] = size == list(job['dpi_px'])
        for name, box in (job.get('regions') or {}).items():
            out[name] = measure_region(gray, rgb, box, page, pxcm)
        if job.get('picture'):
            out['picture'] = measure_picture(gray, rgb, job['picture'], page, pxcm)
        if job.get('legend'):
            out['legend'] = measure_legend(gray, job['legend'], page, pxcm)
        if job.get('table_seam'):
            out['table_seam'] = measure_table_seam(gray, job['table_seam'],
                                                   page, pxcm)
    ink = None
    for name in (job.get('regions') or {}):
        if name == job.get('judge_region', 'dataframe'):
            ink = out[name].get('ink_pct')
    out['white_map_threshold_pct'] = WHITE_MAP_INK_PCT
    out['ink_pct'] = ink
    out['ink_ok'] = bool(ink is not None and ink >= WHITE_MAP_INK_PCT)
    return out


def main():
    with open(sys.argv[1], 'r', encoding='utf-8') as fh:
        job = json.load(fh)
    os.makedirs(job['outDir'], exist_ok=True)
    res = {'mode': job['mode'], 'jpeg': job['jpeg']}
    if job['mode'] in ('jfif', 'all'):
        res['jfif'] = jfif_rewrite(job['jpeg'], int(job.get('jfif_dpi', 300)))
        res['jfif_ok'] = res['jfif']['dpi_ok'] and res['jfif']['bytes_unchanged']
    if job['mode'] in ('measure', 'all'):
        res['measure'] = do_measure(job)
    checks = [res[k] for k in ('jfif_ok',) if k in res]
    if 'measure' in res:
        checks += [res['measure'].get('pixel_ok'), res['measure'].get('ink_ok')]
        ts = res['measure'].get('table_seam')
        if ts is not None:
            checks.append(ts.get('ok'))
        pc = res['measure'].get('picture')
        if pc is not None:
            checks.append(pc.get('ok'))
        lg = res['measure'].get('legend')
        if lg is not None:
            checks.append(lg.get('ok'))
    res['ok'] = all(bool(c) for c in checks) if checks else None
    lg = (res.get('measure') or {}).get('legend') or {}
    if lg:
        res['manual_review'] = lg.get('manual_review', [])
        res['legend_verified'] = lg.get('verified', False)
    write_json(os.path.join(job['outDir'], 'post_result.json'), res)
    print(json.dumps(res, ensure_ascii=True, indent=1))


if __name__ == '__main__':
    main()
