# -*- coding: utf-8 -*-
"""P3 runtime map export - arcpy half (ArcGIS Desktop 10.8 host Python 2.7).

One village, three figures (plan / control / current), each producing one
editable .mxd and one A4 JPEG.  This file owns everything arcpy can do; the
legend carrier and the graphic planning tables are ArcObjects work and live in
`scripts/arcmap_layout_p3.ps1` (32-bit PowerShell).

Modes (job["mode"]):

  precheck - validate the contract against the template, the village
             database, the planning-table database and the output paths.
             Fail-closed: every miss is listed in "gates" and clears "ok".
  link     - re-source the contract layers onto the village database, assert
             zero broken layers, frame the data frame (marginPct), rewrite
             TITLE / CREDIT, collect the distinct legend values, add the
             requested basemap raster at the bottom of the data frame, then
             saveACopy() a working copy.  No export happens here: exporting
             while a layer is broken yields a silent white map.
  tables   - read GHZBB + KJGNJGTZB (read-only) and lay both tables out as
             graphic text/line records (plan JSON).  No .mxd involved.
  deliver  - open the laid-out working copy, store absolute data-source paths,
             SaveAs the deliverable, export the 106 dpi JPEG, then reopen the
             deliverable and assert it reads back (including the basemap's
             position, visibility, data source and absence from the legend).

Discipline (AGENTS.md):
  * the template .mxd is only opened and saveACopy()'d; save() is never
    called, so the template file is never modified.
  * the village database and the planning-table database are read-only.
  * the basemap is the user's own raster dataset: it is only read, never
    converted, reprojected, clipped, resampled or written to; the delivered
    .mxd keeps an absolute reference to the original file.
  * no geometry, coordinate or attribute value reaches any report: only
    layer/field names, standard land-class names, counts, sizes, scales,
    durations and booleans.

Job fields: mode, template, contract, villageDb, tablesDb, outDir, title,
credit, legendOut, saveCopy, mxd, outMxd, outJpg, dpi, marginPct, planOut,
tableBox, tableFontPt, tableTitlePt, basemap
"""

import codecs
import json
import math
import os
import sys
import time
import traceback

import arcpy
import arcpy.mapping as mapping

RESULT = {'stages': [], 'errors': [], 'gates': []}
CM_PER_PT = 0.0352778          # 1 pt in cm (1/72 inch)
LINE_H = 1.32                  # measured single-line height / font size
EM = {'cjk': 1.0, 'digit': 0.5864, 'latin': 0.7036, 'space': 0.2959}


# --------------------------------------------------------------------- utils

def _u(v):
    """mxd names may arrive as raw GBK byte strings on a zh-CN host."""
    if isinstance(v, str):
        try:
            return v.decode('utf-8')
        except UnicodeDecodeError:
            for enc in ('gbk', 'cp936', 'latin-1'):
                try:
                    return v.decode(enc)
                except UnicodeDecodeError:
                    pass
        return repr(v)
    if isinstance(v, unicode):
        return v
    if isinstance(v, dict):
        return dict([(k, _u(x)) for k, x in v.items()])
    if isinstance(v, (list, tuple)):
        return [_u(x) for x in v]
    return v


def write_json(path, obj):
    f = codecs.open(path, 'w', 'ascii')
    try:
        f.write(json.dumps(_u(obj), ensure_ascii=True, indent=1))
    finally:
        f.close()


def gate(name, ok, detail=None):
    rec = {'gate': name, 'ok': bool(ok)}
    if detail is not None:
        rec['detail'] = detail
    RESULT['gates'].append(rec)
    return bool(ok)


class _Stage(object):
    def __init__(self, name):
        self.name = name
        self.data = {}
        self.t0 = None

    def __enter__(self):
        self.t0 = time.time()
        return self.data

    def __exit__(self, et, ev, tb):
        rec = {'stage': self.name, 'seconds': round(time.time() - self.t0, 2)}
        rec.update(self.data)
        if et is not None:
            rec['status'] = 'FAIL'
            rec['error'] = u'%s: %s' % (et.__name__, _u(u'%s' % (ev,)))
            RESULT['errors'].append({'stage': self.name, 'error': rec['error'],
                                     'trace': _u(traceback.format_exc())})
        elif 'status' not in rec:
            rec['status'] = 'OK'
        RESULT['stages'].append(rec)
        return True


def stage(name):
    return _Stage(name)


def _replace_mdb_source(lyr, mdb_path, spec):
    """Replace a layer's workspace to mdb_path (decide on datasetName + isBroken)."""
    cands = [spec['dataset']]
    if spec.get('feature_dataset'):
        cands.append(spec['feature_dataset'] + u'\\' + spec['dataset'])
    attempts = []
    for cand in cands:
        try:
            # measured on 10.8 host: the returned boolean is NOT a success flag
            # on this host -- decide on datasetName and isBroken instead.
            ret = lyr.replaceDataSource(mdb_path, 'ACCESS_WORKSPACE', cand, True)
            cur = None
            try:
                cur = None if lyr.isBroken else _u(lyr.datasetName)
            except Exception:
                pass
            attempts.append({'tried': cand, 'api_return': bool(ret),
                             'broken_after': bool(lyr.isBroken),
                             'dataset_after': cur})
            if (not lyr.isBroken) and cur == cand:
                return True, cand, attempts
        except Exception as e:
            attempts.append({'tried': cand, 'exception': _u(u'%s' % (e,))})
    return False, None, attempts


def _demo_db_path(contract, job):
    name = contract.get('demo_db')
    tdir = job.get('templateDir')
    return os.path.join(tdir, name) if name and tdir else None


def find_layer(mxd, name, df=None):
    pool = (mapping.ListLayers(mxd, '', df) if df is not None
            else mapping.ListLayers(mxd))
    for lyr in pool:
        if _u(lyr.name) == name:
            return lyr
    return None


def find_element(mxd, name, kind=None):
    """Layout elements are located by NAME (the P2 templates name them)."""
    pool = (mapping.ListLayoutElements(mxd, kind) if kind
            else mapping.ListLayoutElements(mxd))
    for el in pool:
        if _u(el.name) == name:
            return el
    return None


def count_features(lyr):
    try:
        return int(arcpy.GetCount_management(lyr).getOutput(0))
    except Exception:
        return None


def make_extent(x0, y0, x1, y1, sr):
    try:
        return arcpy.Extent(x0, y0, x1, y1, None, None, None, None, sr)
    except Exception:
        return arcpy.Extent(x0, y0, x1, y1)


def expand_extent(ext, pct):
    """Push all four sides out by pct percent of the box width / height."""
    w, h = float(ext.width), float(ext.height)
    f = float(pct) / 100.0
    return make_extent(ext.XMin - w * f, ext.YMin - h * f,
                       ext.XMax + w * f, ext.YMax + h * f,
                       ext.spatialReference)


def covers(outer, inner):
    return (outer.XMin <= inner.XMin and outer.XMax >= inner.XMax
            and outer.YMin <= inner.YMin and outer.YMax >= inner.YMax)


def resolve_extent_layer(mxd, df, tspec, extent_layer):
    """The contract names the extent layer by DATASET (CJDCQJX); the layer in
    the template is named after the figure (村界).  Accept either form."""
    lyr = find_layer(mxd, extent_layer, df)
    if lyr is not None:
        return lyr, extent_layer
    for s in tspec['layers']:
        if s['dataset'] == extent_layer:
            lyr = find_layer(mxd, s['name'], df)
            if lyr is not None:
                return lyr, s['name']
    return None, None


def finalize_ok():
    """A step is OK only when every gate passed AND no stage raised."""
    RESULT['ok'] = (all(g['ok'] for g in RESULT['gates'])
                    and not RESULT['errors'])


def dataset_path(mdb, spec):
    """`<mdb>\\<feature_dataset>\\<dataset>` (P2 templates keep FCs in datasets)."""
    parts = [p for p in (spec.get('feature_dataset'), spec.get('dataset')) if p]
    return os.path.join(mdb, *parts)


def distinct_values(path, field):
    """Distinct trimmed values of one field.  Land-class names are allowed to
    be reported; no other attribute value is read."""
    vals = set()
    with arcpy.da.SearchCursor(path, [field]) as cur:
        for row in cur:
            v = row[0]
            if v is None:
                continue
            s = _u(v).strip() if isinstance(v, (str, unicode)) else u'%s' % (v,)
            if s:
                vals.add(s)
    return sorted(vals)


def em_width(s):
    w = 0.0
    for ch in s:
        o = ord(ch)
        if o < 128:
            if ch.isdigit():
                w += EM['digit']
            elif ch == ' ':
                w += EM['space']
            else:
                w += EM['latin']
        else:
            w += EM['cjk']
    return w


def text_width_cm(s, pt):
    return em_width(s) * pt * CM_PER_PT


# ------------------------------------------------------------------- basemap

# Internal layer name of the user-supplied raster.  A stable name (not the file
# name) is what the delivery checks look the layer up by; the layer itself keeps
# the user's dataset as its data source, so the delivered .mxd refers to the
# original file.
BASEMAP_LAYER = 'BASEMAP'


def raster_facts(path):
    """Can ArcGIS read `path` as a raster dataset?  Returns (ok, facts).

    The decision comes from the dataset description (a raster dataset reports
    bands), not from a file extension: some raster datasets are not a single
    plain file, and the same extension does not promise that this host's driver
    can read it.  This is an executable-precondition check only -- resolution,
    coverage, colour and whether the imagery lines up are the user's call.
    """
    facts = {'path': path}
    if not path:
        return False, facts
    facts['exists'] = bool(arcpy.Exists(path))
    if not facts['exists']:
        return False, facts
    try:
        d = arcpy.Describe(path)
        facts['dataType'] = _u(u'%s' % (d.dataType,))
        bands = getattr(d, 'bandCount', None)
        facts['bandCount'] = int(bands) if bands is not None else None
    except Exception as e:
        facts['describe_error'] = _u(u'%s' % (e,))
        return False, facts
    return (facts.get('bandCount') is not None), facts


def add_basemap(df, path):
    """Create a raster layer from `path` and put it at the BOTTOM of `df`.

    Native route only: MakeRasterLayer_management -> AddLayer(..., 'BOTTOM').
    Measured on 10.8 host (synthetic probe): the tool's output must be handed
    to AddLayer as-is -- wrapping it in mapping.Layer() raises on this host --
    and the layer then lands last in the drawing order, visible, unbroken, with
    the requested dataset as its source.

    Nothing here computes statistics, builds pyramids, defines or changes a
    projection, reprojects, clips or resamples: the layer is a view on the
    user's own dataset, and ArcMap's raster reading decides which formats work.
    Raises when the dataset cannot be turned into a layer: a requested basemap
    that fails must fail the step rather than quietly produce a vector-only
    figure.
    """
    ok, facts = raster_facts(path)
    if not ok:
        raise RuntimeError('basemap is not a readable raster dataset: %r'
                           % (facts,))
    res = arcpy.MakeRasterLayer_management(path, BASEMAP_LAYER)
    layer = res.getOutput(0)
    facts['layer_name'] = _u(layer.name)
    facts['is_raster_layer'] = bool(layer.isRasterLayer)
    mapping.AddLayer(df, layer, 'BOTTOM')
    return facts


def df_frame_state(df):
    """The parts of the data frame a basemap must NOT change.

    Scale, extent, spatial reference and the frame's own size on the page.
    Read before and after AddLayer: if the script changed any of them, the
    figure no longer matches the accepted framing and the step must stop
    rather than re-fit the map around the imagery.
    """
    st = {}
    try:
        st['scale'] = int(round(df.scale))
    except Exception as e:
        st['scale_error'] = _u(u'%s' % (e,))
    try:
        e0 = df.extent
        st['extent'] = [round(float(v), 4)
                        for v in (e0.XMin, e0.YMin, e0.XMax, e0.YMax)]
    except Exception as e:
        st['extent_error'] = _u(u'%s' % (e,))
    try:
        st['sr'] = _u(u'%s' % (df.spatialReference.name,))
    except Exception as e:
        st['sr_error'] = _u(u'%s' % (e,))
    try:
        st['frame_cm'] = [round(float(df.elementWidth), 4),
                          round(float(df.elementHeight), 4)]
    except Exception as e:
        st['frame_error'] = _u(u'%s' % (e,))
    return st


def _safe_dataset_name(lyr):
    """datasetName, or None: raster layers may not expose one."""
    try:
        return _u(lyr.datasetName)
    except Exception:
        return None


def basemap_source_candidates(lyr):
    """Every way ArcMap may report where a raster layer reads from."""
    out = []
    for attr in ('dataSource', 'workspacePath'):
        try:
            v = getattr(lyr, attr, None)
        except Exception:
            v = None
        if v:
            out.append(_u(v))
    try:
        ws, ds = lyr.workspacePath, lyr.datasetName
        if ws and ds:
            out.append(os.path.join(_u(ws), _u(ds)))
    except Exception:
        pass
    return out


def _norm_path(p):
    return os.path.normcase(os.path.abspath(p)) if p else None


def basemap_state(mxd, df, path, legend_names=None):
    """Facts about the basemap layer inside an open .mxd.

    `bottom` is decided by position in the drawing order: ListLayers returns the
    TOC order (topmost first, drawn last), so the layer drawn underneath
    everything is the LAST one.  `source_matches` compares the layer's data
    source with the dataset the run asked for, so a layer that lost its source
    or points elsewhere is caught instead of assumed fine.  `in_legend` is None
    when the legend item list could not be read -- unknown, not "fine".
    """
    names = [_u(l.name) for l in mapping.ListLayers(mxd, '', df)]
    out = {'requested': True, 'path': path, 'layer_names': names,
           'present': BASEMAP_LAYER in names}
    lyr = find_layer(mxd, BASEMAP_LAYER, df)
    if lyr is None:
        out.update({'visible': None, 'bottom': None, 'broken': None,
                    'source': None, 'source_matches': None, 'in_legend': None})
        return out
    out['visible'] = bool(lyr.visible)
    out['bottom'] = bool(names and names[-1] == BASEMAP_LAYER)
    out['broken'] = bool(lyr.isBroken)
    try:
        out['is_raster_layer'] = bool(lyr.isRasterLayer)
    except Exception as e:
        out['is_raster_layer_error'] = _u(u'%s' % (e,))
    cands = basemap_source_candidates(lyr)
    out['source'] = cands[0] if cands else None
    out['source_candidates'] = cands
    want = _norm_path(path)
    out['source_matches'] = any(_norm_path(c) == want for c in cands)
    out['in_legend'] = (None if legend_names is None
                        else BASEMAP_LAYER in legend_names)
    return out


def basemap_ok(st):
    """A basemap state is acceptable when every fact we can decide is right.

    `in_legend` is only a failure when it is True: a legend item list we could
    not read stays unknown rather than blocking a correct figure.
    """
    return bool(st and st.get('present') and st.get('visible')
                and st.get('bottom') and st.get('broken') is False
                and st.get('source_matches') and st.get('in_legend') is not True)


# ------------------------------------------------------------------ precheck

def do_precheck(job):
    contract = json.load(codecs.open(job['contract'], 'r', 'utf-8'))
    fig = job['figure']
    tspec = contract['templates'][fig]

    with stage('precheck_template') as d:
        path = os.path.join(job['templateDir'], tspec['file'])
        d['template'] = path
        d['exists'] = os.path.isfile(path)
        if not d['exists']:
            gate('G1_names', False, 'template missing')
            return
        mxd = mapping.MapDocument(path)
        try:
            d['page_cm'] = [round(mxd.pageSize.width, 4), round(mxd.pageSize.height, 4)]
            df = mapping.ListDataFrames(mxd)[0]
            d['dataframe'] = _u(df.name)
            d['layers'] = [_u(l.name) for l in mapping.ListLayers(mxd, '', df)]
            d['elements'] = [_u(e.name) for e in mapping.ListLayoutElements(mxd)
                             if _u(e.name)]
            missing_layers = [s['name'] for s in tspec['layers']
                              if s['name'] not in d['layers']]
            missing_layers += [contract['carrier']['layer']
                               for _ in [0]
                               if contract['carrier']['layer'] not in d['layers']]
            missing_el = [e for e in (contract['elements']['title']['name'],
                                      contract['elements']['subtitle']['name'],
                                      contract['elements']['credit']['name'],
                                      contract['elements']['legend_label']['name'])
                          if e not in d['elements']]
            d['missing_layers'] = missing_layers
            d['missing_elements'] = missing_el
            gate('G1_names', not missing_layers and not missing_el,
                 {'missing_layers': missing_layers, 'missing_elements': missing_el})
            want = [contract['page']['width_cm'], contract['page']['height_cm']]
            ok_page = (abs(d['page_cm'][0] - want[0]) < 0.01
                       and abs(d['page_cm'][1] - want[1]) < 0.01)
            d['page_expected'] = want
            gate('G3_page', ok_page, {'got': d['page_cm'], 'want': want})

            # A layer the contract says must carry a definition query has to
            # carry exactly that query in the TEMPLATE.  This is not a data
            # quality gate (an empty result is fine and the run continues): it
            # protects our own asset, because a template that lost its query
            # would draw all eight control-boundary classes with one symbol and
            # nobody would see the mistake in the run report.
            want_dq = dict((s['name'], s['definition_query'])
                           for s in tspec['layers'] if s.get('definition_query'))
            got_dq = {}
            for lyr in mapping.ListLayers(mxd, '', df):
                nm = _u(lyr.name)
                if nm in want_dq:
                    try:
                        got_dq[nm] = _u(lyr.definitionQuery or u'')
                    except Exception as e:
                        got_dq[nm] = u'<unreadable: %s>' % (e,)
            d['definition_query_expected'] = want_dq
            d['definition_query_got'] = got_dq
            bad_dq = [{'layer': nm, 'want': q, 'got': got_dq.get(nm)}
                      for nm, q in sorted(want_dq.items())
                      if (got_dq.get(nm) or u'').strip() != q.strip()]
            gate('G1d_definition_query', not bad_dq, bad_dq)

            # Same purpose as the query gate above: protect the asset.  A layer
            # the contract says must sit at a given transparency is checked in
            # the TEMPLATE, because a template that lost its 10% would still draw
            # a complete, plausible figure -- just with solid colour blocks and
            # no basemap showing through -- and nothing in the report would say
            # so.  Not a data gate: it never looks at the village data.
            want_tr = dict((s['name'], int(s['transparency_pct']))
                           for s in tspec['layers']
                           if s.get('transparency_pct') is not None)
            got_tr = {}
            for lyr in mapping.ListLayers(mxd, '', df):
                nm = _u(lyr.name)
                if nm in want_tr:
                    try:
                        got_tr[nm] = int(lyr.transparency)
                    except Exception as e:
                        got_tr[nm] = u'<unreadable: %s>' % (e,)
            d['transparency_expected'] = want_tr
            d['transparency_got'] = got_tr
            bad_tr = [{'layer': nm, 'want': v, 'got': got_tr.get(nm)}
                      for nm, v in sorted(want_tr.items())
                      if got_tr.get(nm) != v]
            gate('G1e_transparency', not bad_tr, bad_tr)

            # The wind rose is a picture element.  Ours used to store a path to
            # the map author's desktop, so it drew nothing and said nothing --
            # the figure looked complete apart from a missing decoration that
            # only a designer notices.  Here only the element's identity and its
            # box are checked: arcpy cannot read SavePictureInDocument (whether
            # the .mxd actually carries the pixels), so that half is judged on
            # the export by the post step's `picture_ink`.  Not a data gate.
            pic = contract.get('picture') or {}
            if pic.get('element'):
                want_box = pic['box_cm']
                tol = float(pic.get('box_tol_cm', 0.05))
                got_box = None
                for el in mapping.ListLayoutElements(mxd, 'PICTURE_ELEMENT'):
                    if _u(el.name) == pic['element']:
                        got_box = [round(float(el.elementPositionX), 4),
                                   round(float(el.elementPositionY), 4),
                                   round(float(el.elementWidth), 4),
                                   round(float(el.elementHeight), 4)]
                        break
                d['picture_expected_box'] = want_box
                d['picture_got_box'] = got_box
                bad_pic = [{'element': pic['element'], 'got': got_box,
                            'want': want_box}]
                ok_pic = got_box is not None and all(
                    abs(a - b) <= tol for a, b in zip(got_box, want_box))
                gate('G1f_picture', ok_pic, [] if ok_pic else bad_pic)
            # Templates store absolute demo.mdb paths from the build machine.
            # Rebind in memory (never save) so moving the toolkit directory
            # does not make every contract layer fail G1g_broken, while stray
            # broken TableViews or unknown broken layers are still caught.
            demo_path = _demo_db_path(contract, job)
            if demo_path and os.path.isfile(demo_path):
                rebound = []
                specs = [(s['name'], s) for s in tspec['layers']]
                cs = contract.get('carrier') or {}
                if cs.get('layer') and cs.get('dataset'):
                    specs.append((cs['layer'], cs))
                for lname, spec in specs:
                    lyr = find_layer(mxd, lname, df)
                    if lyr is not None:
                        ok_r, used_r, _att = _replace_mdb_source(lyr, demo_path, spec)
                        rebound.append({'layer': lname, 'ok': ok_r, 'dataset_used': used_r})
                d['demo_db'] = demo_path
                d['demo_rebound'] = rebound
            else:
                d['demo_db_present'] = False
            broken = [_u(l.name) for l in mapping.ListBrokenDataSources(mxd)]
            d['broken_count'] = len(broken)
            d['broken_layers'] = broken
            gate('G1g_broken', len(broken) == 0, broken)
        finally:
            del mxd

    with stage('precheck_village_db') as d:
        rows = []
        for s in tspec['layers']:
            row = {'layer': s['name'], 'dataset': s['dataset']}
            p = dataset_path(job['villageDb'], s)
            row['exists'] = arcpy.Exists(p)
            row['count'] = (int(arcpy.GetCount_management(p).getOutput(0))
                            if row['exists'] else None)
            if row['exists'] and s.get('field'):
                fields = [f.name for f in arcpy.ListFields(p)]
                row['field'] = s['field']
                row['field_present'] = s['field'] in fields
                row['field_count'] = len(fields)
            rows.append(row)
        d['layers'] = rows
        ok = all(r['exists'] and (not r.get('field') or r.get('field_present'))
                 for r in rows)
        gate('G1b_village_db', ok, rows)

    with stage('precheck_tables_db') as d:
        if not tspec.get('tables'):
            d['skipped'] = 'figure has no tables'
        else:
            arcpy.env.workspace = job['tablesDb']
            names = [t for t in (arcpy.ListTables() or [])]
            d['tables'] = names
            ok = True
            for t in contract['table']['tables']:
                present = t in names
                d['table_%s' % t] = present
                ok = ok and present
            gate('G1c_tables_db', ok, {'tables': names,
                                       'want': contract['table']['tables']})

    with stage('precheck_outputs') as d:
        outs = [job['outMxd'], job['outJpg']]
        d['outputs'] = [{'path': p, 'exists': os.path.exists(p)} for p in outs]
        gate('G4_no_overwrite', not any(o['exists'] for o in d['outputs']),
             d['outputs'])

    with stage('precheck_basemap') as d:
        if not job.get('basemap'):
            d['skipped'] = 'no basemap requested'
        else:
            ok, facts = raster_facts(job['basemap'])
            d.update(facts)
            gate('G5_basemap_pre', ok, facts)

    RESULT['contract_layers'] = tspec['layers']
    finalize_ok()


# ---------------------------------------------------------------------- link

def do_link(job):
    contract = json.load(codecs.open(job['contract'], 'r', 'utf-8'))
    fig = job['figure']
    tspec = contract['templates'][fig]
    carrier = contract['carrier']['layer']
    template = os.path.join(job['templateDir'], tspec['file'])

    mxd = mapping.MapDocument(template)
    try:
        with stage('open') as d:
            d['template'] = template
            d['page_cm'] = [round(mxd.pageSize.width, 4), round(mxd.pageSize.height, 4)]
            df = mapping.ListDataFrames(mxd)[0]
            d['dataframe'] = _u(df.name)
            d['broken_before'] = len(mapping.ListBrokenDataSources(mxd))
            # The delivered .mxd is copied elsewhere; store absolute paths.
            try:
                mxd.relativePaths = False
                d['relative_paths'] = bool(mxd.relativePaths)
            except Exception as e:
                d['relative_paths_error'] = _u(u'%s' % (e,))

        with stage('replace_datasource') as d:
            rows = []
            for s in tspec['layers']:
                row = {'layer': s['name'], 'dataset': s['dataset']}
                lyr = find_layer(mxd, s['name'], df)
                if lyr is None:
                    row['status'] = 'LAYER_NOT_FOUND'
                    rows.append(row)
                    continue
                row['symbology_before'] = _u(lyr.symbologyType)
                row['broken_before'] = bool(lyr.isBroken)
                ok, used, attempts = _replace_mdb_source(lyr, job['villageDb'], s)
                if ok:
                    row['dataset_used'] = used
                row['attempts'] = attempts
                row['status'] = 'OK' if ok else 'FAILED'
                if ok:
                    row['count'] = count_features(lyr)
                    row['symbology_after'] = _u(lyr.symbologyType)
                    row['symbology_kept'] = (row['symbology_after']
                                             == row['symbology_before'])
                rows.append(row)
            d['layers'] = rows
            # Rebind the legend carrier onto this installation's demo.mdb so
            # relocated toolkits do not leave it pointing at the build machine.
            demo_path = _demo_db_path(contract, job)
            cs = contract.get('carrier') or {}
            if cs.get('layer') and cs.get('dataset'):
                crow = {'layer': cs['layer'], 'dataset': cs['dataset']}
                if demo_path and os.path.isfile(demo_path):
                    clyr = find_layer(mxd, cs['layer'], df)
                    if clyr is None:
                        crow['status'] = 'LAYER_NOT_FOUND'
                    else:
                        cbefore = _u(clyr.symbologyType)
                        ok_c, used_c, att_c = _replace_mdb_source(clyr, demo_path, cs)
                        crow['attempts'] = att_c
                        crow['status'] = 'OK' if ok_c else 'FAILED'
                        if ok_c:
                            crow['dataset_used'] = used_c
                            crow['workspace'] = demo_path
                            crow['symbology_before'] = cbefore
                            crow['symbology_after'] = _u(clyr.symbologyType)
                else:
                    crow['status'] = 'DEMO_DB_MISSING'
                d['carrier'] = crow
            broken = [_u(l.name) for l in mapping.ListBrokenDataSources(mxd)]
            d['broken_count_after'] = len(broken)
            d['broken_layers_after'] = broken
            gate('G2_broken', len(broken) == 0, broken)
            gate('G2b_symbology_kept', all(r.get('symbology_kept', False) for r in rows),
                 [{'layer': r['layer'], 'before': r.get('symbology_before'),
                   'after': r.get('symbology_after')} for r in rows])

        with stage('extent_scale') as d:
            name = contract['extent']['layer']
            lyr, resolved = resolve_extent_layer(mxd, df, tspec, name)
            if lyr is None:
                raise RuntimeError('extent layer not found: %r' % (name,))
            d['extent_layer'] = resolved
            d['extent_layer_contract_value'] = name
            count = count_features(lyr)
            d['extent_feature_count'] = count
            gate('G2c_extent_nonempty', count is not None and count > 0,
                 {'layer': resolved, 'contract_value': name, 'count': count})
            if not count or count <= 0:
                d['status'] = 'FAIL'
                finalize_ok()
                return
            ext_src = lyr.getExtent()
            d['src_w_km'] = round(ext_src.width / 1000.0, 3)
            d['src_h_km'] = round(ext_src.height / 1000.0, 3)
            pct = float(job.get('marginPct', contract['extent']['margin_pct']))
            ext = expand_extent(ext_src, pct)
            df.extent = ext
            raw = int(round(df.scale))
            snapped = int(math.ceil(raw / 100.0) * 100)
            df.scale = snapped
            d['margin_pct'] = pct
            d['scale_raw'] = raw
            d['scale'] = int(round(df.scale))
            d['frame_cm'] = [round(float(df.elementWidth), 3),
                             round(float(df.elementHeight), 3)]
            d['df_w_km'] = round(df.extent.width / 1000.0, 3)
            d['df_h_km'] = round(df.extent.height / 1000.0, 3)
            d['contains_extent'] = covers(df.extent, ext)

        with stage('text') as d:
            rows = []
            el = find_element(mxd, contract['elements']['title']['name'], 'TEXT_ELEMENT')
            if el is None:
                raise RuntimeError('TITLE element not found by name')
            design_w = float(contract['elements']['title']['design_width_cm'])
            el.text = job['title']
            w0 = float(el.elementWidth)
            row = {'element': 'TITLE', 'chars': len(job['title']),
                   'design_width_cm': design_w, 'width_cm': round(w0, 3),
                   'font_pt': float(el.fontSize)}
            if w0 > design_w + 0.01:
                # measured on 10.8 host: width is strictly linear in font size,
                # so one proportional shrink converges.
                newpt = math.floor(float(el.fontSize) * design_w / w0 * 10.0) / 10.0
                el.fontSize = newpt
                row['font_shrunk_to'] = newpt
                row['width_after_cm'] = round(float(el.elementWidth), 3)
            row['overflows_design_width'] = bool(float(el.elementWidth) > design_w + 0.01)
            rows.append(row)
            credit = job.get('credit')
            if credit:
                ce = find_element(mxd, contract['elements']['credit']['name'],
                                  'TEXT_ELEMENT')
                if ce is None:
                    raise RuntimeError('CREDIT element not found by name')
                ce.text = credit
                rows.append({'element': 'CREDIT', 'chars': len(credit),
                             'width_cm': round(float(ce.elementWidth), 3)})
            d['rows'] = rows

        with stage('legend_values') as d:
            srcs, expects = [], []
            for s in tspec['layers']:
                if s['kind'] != 'unique':
                    continue
                p = dataset_path(job['villageDb'], s)
                vals = distinct_values(p, s['field'])
                srcs.append({'layer': s['name'], 'values': vals,
                             'expect_classes': s.get('classes')})
                expects.append(s['name'])
                d['%s_values' % s['name']] = len(vals)
            singles = []
            for s in tspec['layers']:
                if s['kind'] == 'single':
                    singles.append({'layer': s['name'], 'label': s['name']})
            d['sources'] = [s['layer'] for s in srcs]
            d['singles'] = [s['layer'] for s in singles]
            # land-class names are standard enum values: allowed to be reported
            d['value_names'] = dict([(s['layer'], s['values']) for s in srcs])
            RESULT['legend_sources'] = srcs
            RESULT['legend_singles'] = singles

        with stage('basemap') as d:
            bm = job.get('basemap')
            if not bm:
                d['skipped'] = 'no basemap requested'
                RESULT['basemap'] = {'requested': False}
            else:
                # Re-source and framing are done; the imagery goes in last, at
                # the bottom, and must not move the frame that was just set.
                before = df_frame_state(df)
                facts = add_basemap(df, bm)
                after = df_frame_state(df)
                state = basemap_state(mxd, df, bm)
                state['added'] = True
                state['frame_unchanged'] = (before == after)
                d.update(facts)
                d['frame_before'] = before
                d['frame_after'] = after
                d['state'] = state
                RESULT['basemap'] = state
                gate('G5_basemap_added', basemap_ok(state), state)
                gate('G5b_frame_unchanged', before == after,
                     {'before': before, 'after': after})

        with stage('save_copy') as d:
            mxd.saveACopy(job['saveCopy'])
            d['saved_to'] = job['saveCopy']
            d['bytes'] = os.path.getsize(job['saveCopy'])
    finally:
        del mxd

    finalize_ok()


# -------------------------------------------------------------------- tables

SPEC = [
    {
        'key': 'KJ',
        'title': u'空间功能结构调整表',
        'note': u'（面积单位：公顷）',
        'table': 'KJGNJGTZB',
        'cols': [
            ('YDLXMC', 'text', u'用地类型'),
            ('YDLXBM', 'text', u'地类\n编码'),
            ('GHMBNMJ', 'num', u'规划\n目标年\n面积'),
            ('GHMBNBZ', 'num', u'规划\n目标年\n比重'),
            ('JQXZNMJ', 'num', u'现状年\n面积'),
            ('JQXZNBZ', 'num', u'现状年\n比重'),
        ],
    },
    {
        'key': 'GH',
        'title': u'规划指标表',
        'note': u'',
        'table': 'GHZBB',
        'cols': [
            ('ZBMC', 'text', u'指标名称'),
            ('ZBSX', 'text', u'指标\n属性'),
            ('ZBDW', 'text', u'单位'),
            ('GHMBN', 'num', u'规划\n目标年'),
            ('XZJQN', 'num', u'现状年'),
        ],
    },
]


def fmt_num(v):
    if v is None:
        return u''
    try:
        return u'%.2f' % float(v)
    except Exception:
        return _u(u'%s' % (v,))


def load_rows(mdb, spec):
    rows = []
    fields = [c[0] for c in spec['cols']]
    arcpy.env.workspace = mdb
    with arcpy.da.SearchCursor(spec['table'], fields) as cur:
        for r in cur:
            cells = []
            for i, (fld, kind, _hdr) in enumerate(spec['cols']):
                v = r[i]
                cells.append(fmt_num(v) if kind == 'num' else (v or u'').strip())
            rows.append(cells)
    return rows


def col_content(rows, cols, pt):
    """Column widths from the text alone -- no cell padding.

    Padding is deliberately not part of this: when the table band is narrower
    than the natural table, the padding shrinks first and the text width is
    left alone, so cell text never runs into the grid lines.
    """
    w = []
    for i, (fld, kind, hdr) in enumerate(cols):
        hw = max([text_width_cm(line, pt) for line in hdr.split('\n')])
        dw = max([text_width_cm(r[i], pt) for r in rows] or [0.0])
        w.append(max(hw, dw))
    return w


def do_tables(job):
    contract = json.load(codecs.open(job['contract'], 'r', 'utf-8'))
    tconf = contract['table']
    body = float(job.get('tableFontPt', tconf['font_pt']))
    body_floor = float(tconf.get('font_pt_floor', body))
    title_pt = float(job.get('tableTitlePt', 10.0))
    box = [float(v) for v in job.get('tableBox', tconf['box_cm_x0y0x1y1'])]
    x0, y0, x1, y1 = box
    avail_w, avail_h = x1 - x0, y1 - y0
    gap = float(tconf.get('gap_cm', 0.3))
    pad = float(tconf.get('pad_cm', 0.12))
    pad_min = float(tconf.get('pad_cm_min', pad))

    with stage('read_tables') as d:
        data = []
        for spec in SPEC:
            rows = load_rows(job['tablesDb'], spec)
            empty = sum(1 for r in rows for c in r if c == u'')
            data.append({'spec': spec, 'rows': rows})
            d[spec['key']] = {'table': spec['table'], 'rows': len(rows),
                              'cols': len(spec['cols']), 'empty_cells': empty}
            if not rows:
                raise RuntimeError('table %s is empty' % spec['table'])

    with stage('layout_tables') as d:
        # The band is PINNED (design decision): the table's right edge must land
        # on the band's right edge, which is the right column frame line (the
        # scale bar box's left side).  The natural width is therefore no longer
        # a pass/fail number: the padding absorbs the difference first, then the
        # font, and if neither can, this step stops with the numbers instead of
        # drawing past the frame.
        ntables = len(data)
        ncols = sum(len(x['spec']['cols']) for x in data)

        def content_widths(pt):
            return [col_content(x['rows'], x['spec']['cols'], pt) for x in data]

        def fixed_cm(contents):
            return sum(sum(ws) for ws in contents) + gap * (ntables - 1)

        font_used = body
        contents = content_widths(font_used)
        pad_used = min(pad, (avail_w - fixed_cm(contents)) / (2.0 * ncols))
        font_reduced = False
        while pad_used < pad_min - 1e-9:
            if font_used - 0.1 < body_floor - 1e-9:
                raise RuntimeError(
                    'tables do not fit the %.3f cm band: content alone needs %.3f cm at '
                    '%.2f pt, padding floor %.3f cm, font floor %.2f pt'
                    % (avail_w, fixed_cm(contents), font_used, pad_min, body_floor))
            font_used = round(font_used - 0.1, 2)
            font_reduced = True
            contents = content_widths(font_used)
            pad_used = min(pad, (avail_w - fixed_cm(contents)) / (2.0 * ncols))
        widths = [[c + 2.0 * pad_used for c in ws] for ws in contents]
        slack = avail_w - (sum(sum(ws) for ws in widths) + gap * (ntables - 1))
        csum = sum(sum(ws) for ws in contents) or 1.0
        for ti, ws in enumerate(contents):
            for ci, c in enumerate(ws):
                widths[ti][ci] += slack * (c / csum)
        total = sum(sum(w) for w in widths) + gap * (ntables - 1)
        if abs(total - avail_w) > 5e-4:
            raise RuntimeError('table width %.4f cm != band %.4f cm after fitting'
                               % (total, avail_w))
        title_h = title_pt * CM_PER_PT * LINE_H
        line_h = font_used * CM_PER_PT * LINE_H
        hdr_lines = 1
        for x in data:
            for c in x['spec']['cols']:
                hdr_lines = max(hdr_lines, len(c[2].split('\n')))
        hdr_h = hdr_lines * line_h
        n_max = max(len(x['rows']) for x in data)
        row_h = (avail_h - title_h - 0.06 - hdr_h) / n_max
        d.update({'body_pt_requested': body, 'body_pt': font_used,
                  'font_reduced': font_reduced, 'body_pt_floor': body_floor,
                  'pad_cm_used': round(pad_used, 4), 'pad_cm_min': pad_min,
                  'title_pt': title_pt, 'total_width_cm': round(total, 4),
                  'avail_width_cm': round(avail_w, 4), 'band_left_cm': round(x0, 4),
                  'band_right_cm': round(x1, 4), 'right_edge_cm': round(x0 + total, 4),
                  'fit': True, 'row_h_cm': round(row_h, 4),
                  'line_h_cm': round(line_h, 4), 'header_lines': hdr_lines,
                  'column_widths_cm': [[round(w, 4) for w in ws] for ws in widths]})
        d['row_height_ok'] = not (row_h < line_h * 1.02)

        plan = {'fontName': job.get('fontName', 'Microsoft YaHei'),
                'texts': [], 'lines': [], 'tables': [], 'fit': True,
                'summary': {}}
        x = x0
        for item, ws in zip(data, widths):
            spec, rows = item['spec'], item['rows']
            n = len(rows)
            tw = sum(ws)
            th = title_h + 0.06 + hdr_h + n * row_h
            plan['texts'].append({
                'name': 'TBL_%s_TITLE' % spec['key'],
                's': spec['title'] + spec['note'],
                'x': round(x + tw / 2.0, 4), 'y': round(y1 - title_h / 2.0, 4),
                'sizePt': title_pt, 'hAlign': 1, 'vAlign': 1, 'bold': True})
            grid_top = y1 - title_h - 0.06
            xs = [x]
            for w in ws:
                xs.append(xs[-1] + w)
            for i, xv in enumerate(xs):
                wpt = 0.6 if i in (0, len(xs) - 1) else 0.2
                plan['lines'].append([round(xv, 4), round(grid_top - hdr_h - n * row_h, 4),
                                      round(xv, 4), round(grid_top, 4), wpt,
                                      'TBL_%s_V%d' % (spec['key'], i)])
            ys = [grid_top, grid_top - hdr_h]
            for r in range(n):
                ys.append(grid_top - hdr_h - (r + 1) * row_h)
            for j, yv in enumerate(ys):
                wpt = 0.6 if j in (0, 1, len(ys) - 1) else 0.2
                plan['lines'].append([round(x, 4), round(yv, 4), round(x + tw, 4),
                                      round(yv, 4), wpt, 'TBL_%s_HL%d' % (spec['key'], j)])
            # ArcMap anchors a multi-line text on its FIRST line, so the header
            # anchor sits half a line below the cell top, not at its centre.
            for i, (fld, kind, hdr) in enumerate(spec['cols']):
                plan['texts'].append({
                    'name': 'TBL_%s_H%d' % (spec['key'], i), 's': hdr,
                    'x': round((xs[i] + xs[i + 1]) / 2.0, 4),
                    'y': round(grid_top - line_h / 2.0, 4),
                    'sizePt': font_used, 'hAlign': 1, 'vAlign': 1, 'bold': True})
            for r, row in enumerate(rows):
                cy = grid_top - hdr_h - (r + 0.5) * row_h
                for i, (fld, kind, hdr) in enumerate(spec['cols']):
                    if kind == 'num':
                        hx, ha = xs[i + 1] - pad_used, 2
                    else:
                        hx, ha = xs[i] + pad_used, 0
                    plan['texts'].append({
                        'name': 'TBL_%s_R%dC%d' % (spec['key'], r, i), 's': row[i],
                        'x': round(hx, 4), 'y': round(cy, 4),
                        'sizePt': font_used, 'hAlign': ha, 'vAlign': 1, 'bold': False})
            plan['tables'].append({
                'key': spec['key'], 'x0': round(x, 4), 'x1': round(x + tw, 4),
                'yTop': round(y1, 4), 'yBottom': round(y1 - th, 4),
                'w': round(tw, 4), 'h': round(th, 4), 'rows': n,
                'cols': len(spec['cols']), 'rowH': round(row_h, 4),
                'hdrH': round(hdr_h, 4), 'bodyPt': font_used, 'titlePt': title_pt})
            x += tw + gap
        plan['summary'] = {'bodyPt': font_used, 'rowH': round(row_h, 4),
                           'lineH': round(line_h, 4), 'titlePt': title_pt,
                           'totalW': round(x - gap - x0, 4),
                           'textCount': len(plan['texts']),
                           'lineCount': len(plan['lines'])}
        d['text_count'] = len(plan['texts'])
        d['line_count'] = len(plan['lines'])
        # the plan carries real table cell text: it is written to the private
        # work directory only, never into the repository.
        write_json(job['planOut'], plan)
        d['plan_out'] = job['planOut']
        RESULT['table_summary'] = d

    finalize_ok()


# ------------------------------------------------------------------- deliver

def do_deliver(job):
    contract = json.load(codecs.open(job['contract'], 'r', 'utf-8'))
    fig = job['figure']
    tspec = contract['templates'][fig]

    mxd = mapping.MapDocument(job['mxd'])
    try:
        with stage('open_working') as d:
            d['mxd'] = job['mxd']
            d['page_cm'] = [round(mxd.pageSize.width, 4), round(mxd.pageSize.height, 4)]
            df = mapping.ListDataFrames(mxd)[0]
            d['scale'] = int(round(df.scale))
            d['df_box_cm'] = [round(float(df.elementPositionX), 3),
                              round(float(df.elementPositionY), 3),
                              round(float(df.elementWidth), 3),
                              round(float(df.elementHeight), 3)]
            d['broken'] = len(mapping.ListBrokenDataSources(mxd))
            d['elements'] = len(mapping.ListLayoutElements(mxd))
            leg = mapping.ListLayoutElements(mxd, 'LEGEND_ELEMENT')
            d['legend_items'] = ([_u(li.name) for li in leg[0].listLegendItemLayers()]
                                 if leg else None)
            d['layers'] = [{'name': _u(l.name), 'broken': bool(l.isBroken),
                            'visible': bool(l.visible),
                            'is_raster': bool(l.isRasterLayer),
                            'count': None if l.isRasterLayer else count_features(l)}
                           for l in mapping.ListLayers(mxd, '', df)]
            try:
                mxd.relativePaths = False
                d['relative_paths'] = bool(mxd.relativePaths)
            except Exception as e:
                d['relative_paths_error'] = _u(u'%s' % (e,))
            gate('G2_broken', d['broken'] == 0, d['broken'])
            gate('G3_page', abs(d['page_cm'][0] - contract['page']['width_cm']) < 0.01
                 and abs(d['page_cm'][1] - contract['page']['height_cm']) < 0.01,
                 d['page_cm'])
            if job.get('basemap'):
                st = basemap_state(mxd, df, job['basemap'],
                                   legend_names=d['legend_items'])
                d['basemap'] = st
                gate('G5_basemap', basemap_ok(st), st)

        with stage('save_deliverable') as d:
            mxd.saveACopy(job['outMxd'])
            d['saved_to'] = job['outMxd']
            d['bytes'] = os.path.getsize(job['outMxd'])

        with stage('export') as d:
            t0 = time.time()
            mapping.ExportToJPEG(mxd, job['outJpg'], 'PAGE_LAYOUT',
                                 resolution=int(job.get('dpi', 106)),
                                 jpeg_quality=100)
            d['jpeg'] = job['outJpg']
            d['bytes'] = os.path.getsize(job['outJpg'])
            d['seconds'] = round(time.time() - t0, 2)
    finally:
        del mxd

    with stage('reopen_deliverable') as d:
        m2 = mapping.MapDocument(job['outMxd'])
        try:
            d['page_cm'] = [round(m2.pageSize.width, 4), round(m2.pageSize.height, 4)]
            df2 = mapping.ListDataFrames(m2)[0]
            d['scale'] = int(round(df2.scale))
            d['broken'] = len(mapping.ListBrokenDataSources(m2))
            d['broken_layers'] = [_u(l.name) for l in mapping.ListBrokenDataSources(m2)]
            d['layers'] = [{'name': _u(l.name),
                            'workspace_absolute': os.path.isabs(_u(l.workspacePath or u'')),
                            'workspace': _u(l.workspacePath or u''),
                            'dataset': _safe_dataset_name(l), 'broken': bool(l.isBroken)}
                           for l in mapping.ListLayers(m2, '', df2)]
            names = [_u(e.name) for e in mapping.ListLayoutElements(m2) if _u(e.name)]
            d['named_elements'] = names
            d['missing_elements'] = [n for n in (contract['elements']['title']['name'],
                                                 contract['elements']['subtitle']['name'],
                                                 contract['elements']['credit']['name'],
                                                 contract['elements']['legend_label']['name'])
                                     if n not in names]
            leg2 = mapping.ListLayoutElements(m2, 'LEGEND_ELEMENT')
            d['legend_items'] = ([_u(li.name) for li in leg2[0].listLegendItemLayers()]
                                 if leg2 else None)
            if job.get('basemap'):
                st = basemap_state(m2, df2, job['basemap'],
                                   legend_names=d['legend_items'])
                d['basemap'] = st
                RESULT['basemap'] = st
                gate('G5_basemap', basemap_ok(st), st)
            gate('G2_broken', d['broken'] == 0, d['broken_layers'])
            gate('G3_page', abs(d['page_cm'][0] - contract['page']['width_cm']) < 0.01
                 and abs(d['page_cm'][1] - contract['page']['height_cm']) < 0.01,
                 d['page_cm'])
            gate('G1_names', not d['missing_elements'], d['missing_elements'])
        finally:
            del m2

    finalize_ok()


# ---------------------------------------------------------------------- main

def main():
    job = json.load(codecs.open(sys.argv[1], 'r', 'utf-8'))
    if not os.path.isdir(job['outDir']):
        os.makedirs(job['outDir'])
    RESULT['mode'] = job.get('mode')
    RESULT['figure'] = job.get('figure')
    t0 = time.time()
    mode = job.get('mode')
    if mode == 'precheck':
        do_precheck(job)
    elif mode == 'link':
        do_link(job)
    elif mode == 'tables':
        do_tables(job)
    elif mode == 'deliver':
        do_deliver(job)
    else:
        raise SystemExit('unknown mode: %r' % (mode,))
    RESULT['total_seconds'] = round(time.time() - t0, 2)
    write_json(os.path.join(job['outDir'],
                            'result_%s_%s.json' % (job.get('figure'), mode)), RESULT)
    for rec in RESULT['stages']:
        print(rec['stage'], rec['status'], rec['seconds'])
    for g in RESULT['gates']:
        print('gate', g['gate'], 'OK' if g['ok'] else 'FAIL')
    print('TOTAL', RESULT['total_seconds'], 'ERRORS', len(RESULT['errors']),
          'OK', RESULT.get('ok'))
    # Exit-code contract (see export_maps.py CLEAN_FAILURE_EXIT): 0 = every gate passed and no stage raised; 1 = a clean,
    # DETERMINISTIC failure, so the caller must not retry it.  A host-level
    # crash (0xC0000409) never gets here -- the process dies and Windows
    # reports its own code, which is the only case export_maps retries.
    return 0 if RESULT.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
