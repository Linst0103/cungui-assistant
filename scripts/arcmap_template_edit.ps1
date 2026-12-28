# ASCII-only ArcObjects channel for ONE-TIME template surgery on a 10.8 host.
#
# Modes (job field "mode"):
#
#   The four single-op modes below each open the template, change one thing and
#   SaveAs a new file.  A template that needs several changes uses "surgery"
#   instead, which applies a whole list of operations in ONE Open / ONE SaveAs.
#
#   inspect          - open a template and report what is in it: layer names
#                      with data-source validity, the target layer's renderer
#                      field, class count, per-class value/label/fingerprint and
#                      the default symbol.  No SaveAs.  This is how a rebuilt
#                      template is re-checked (class count, field, no broken
#                      data sources) and how the D5 175-class renderer is
#                      verified against its own input.
#   dropLayer        - remove one layer from a template .mxd and save a copy.
#                      Used when a figure must not show a layer at all (the
#                      runtime pipeline then simply has one source fewer).
#   applyLyrRenderer - take the unique-value renderer of a .lyr and apply it to
#                      a layer of the template, WITHOUT adopting the .lyr's
#                      layer name or data source.  Classes the target already
#                      has and the .lyr does not are carried over, so a style
#                      swap never silently drops a category the real data has.
#   setClasses       - rebuild a layer's unique-value renderer from a job list:
#                      drop the named classes, add the named ones by CLONING the
#                      symbol of a named parent class.  Used to move the land-use
#                      renderers from the 2020 CZGH class list (169) to the 2023
#                      code table (175) without inventing any colour: a class the
#                      2023 table adds but CZGH never had inherits its parent's
#                      symbol, which is CZGH's own convention (whole families
#                      share one fill).  Every removal must exist and every
#                      parent must exist, otherwise the plan and the template
#                      disagree and the run stops.
#
# Read-only towards the input .mxd and the .lyr: only SaveAs writes, and it
# writes a NEW file.  Save the new file INTO the template directory, otherwise
# relative data-source paths are re-based on the new location.
# MUST run under 32-bit powershell.exe (ArcObjects 10.x COM is 32-bit), -File.
#
# Job fields: mode, mxd, saveAs, layer, outDir [, lyrPath]
#             [, expectField, expectClasses, remove, add [{name, parent}]]
#
# mode "surgery" job: mxd (read-only input), saveAs (must be inside the template
# directory), outDir, and ops: a list applied in order, each with an "op" field:
#   {op:"addLayer", name, dataset, insertIndex, definitionQuery}
#   {op:"copySymbol", srcMxd, srcLayer, layer, pick: "symbol"|"outlineLine"}
#   {op:"reorder", order: [top-to-bottom layer names]}
#   {op:"setDefinitionQuery", layer, query}
#   {op:"setTransparency", layer, pct}
#   {op:"setPicture", element, image, name, x0, y0, x1, y1}
#     imports the image into the layout's picture element, sets
#     SavePictureInDocument=true (the .mxd CARRIES the picture instead of
#     storing a path), keeps the aspect ratio, places it at the given page-cm
#     envelope and pins the element name.
# The result carries ops[] (one report per operation) and save (the readback of
# the saved file); surgery.txt in outDir is the full log.
#
# Reporting rule (AGENTS.md): only symbology metadata is emitted -- layer name,
# field name, standard enum labels, colours, widths, counts and booleans.

param(
    [Parameter(Mandatory = $true)][string]$JobFile
)

$ErrorActionPreference = 'Stop'
$job = Get-Content -Raw -Encoding UTF8 $JobFile | ConvertFrom-Json
$outPath = Join-Path $job.outDir 'template_edit_result.json'

$asmNames = 'ESRI.ArcGIS.Version', 'ESRI.ArcGIS.System', 'ESRI.ArcGIS.Geometry',
            'ESRI.ArcGIS.Display', 'ESRI.ArcGIS.Carto', 'ESRI.ArcGIS.Output',
            'ESRI.ArcGIS.Framework', 'ESRI.ArcGIS.ArcMap',
            'ESRI.ArcGIS.Geodatabase', 'ESRI.ArcGIS.DataSourcesGDB', 'stdole'
$refs = New-Object System.Collections.ArrayList
foreach ($n in $asmNames) {
    $a = [Reflection.Assembly]::LoadWithPartialName($n)
    if ($null -eq $a) { throw "cannot load $n" }
    $null = $refs.Add($a.Location)
}

$src = @'
using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Text;
using ESRI.ArcGIS;
using ESRI.ArcGIS.esriSystem;
using ESRI.ArcGIS.Geometry;   // IEnvelope for placing the picture element
using ESRI.ArcGIS.Carto;
using ESRI.ArcGIS.Display;
using ESRI.ArcGIS.Geodatabase;

namespace TplEdit
{
    public static class Runner
    {
        private static IAoInitialize _ao;
        private static StringBuilder _log;
        private static CultureInfo _inv = CultureInfo.InvariantCulture;

        private static void InitLicense()
        {
            if (!RuntimeManager.Bind(ProductCode.Desktop))
                throw new Exception("RuntimeManager.Bind(Desktop) failed");
            _ao = new AoInitializeClass();
            esriLicenseProductCode[] codes = new esriLicenseProductCode[] {
                esriLicenseProductCode.esriLicenseProductCodeAdvanced,
                esriLicenseProductCode.esriLicenseProductCodeStandard,
                esriLicenseProductCode.esriLicenseProductCodeBasic };
            bool ok = false;
            foreach (esriLicenseProductCode c in codes)
            {
                if (_ao.Initialize(c) == esriLicenseStatus.esriLicenseCheckedOut) { ok = true; break; }
            }
            if (!ok) throw new Exception("no Desktop license");
        }

        private static void L(string s) { _log.AppendLine(s); }

        internal static string Ex(Exception e)
        {
            while (e is System.Reflection.TargetInvocationException
                   && e.InnerException != null) e = e.InnerException;
            return e.GetType().Name + ": " + e.Message.Replace("\r", " ").Replace("\n", " ");
        }

        private static string C(IColor c)
        {
            if (c == null) return "-";
            try
            {
                IRgbColor r = c as IRgbColor;
                if (r != null) return string.Format("#{0:X2}{1:X2}{2:X2}", r.Red, r.Green, r.Blue);
                return "nonRGB";
            }
            catch { return "ERR"; }
        }

        private static string LineFp(ILineSymbol ls)
        {
            if (ls == null) return "-";
            ISimpleLineSymbol sl = ls as ISimpleLineSymbol;
            if (sl != null)
            {
                if (sl.Width <= 0.0001) return "L|none";
                return string.Format("L|{0}|w{1:0.###}|s{2}", C(sl.Color), sl.Width, (int)sl.Style);
            }
            // A cartographic line (and any other non-simple line) has no style
            // enum, so report width and whether a dash template is set:
            // otherwise two visually different lines fingerprint alike.
            return string.Format("Lother|{0}|w{1:0.###}|t{2}", C(ls.Color), ls.Width,
                                 HasDashTemplate(ls) ? 1 : 0);
        }

        private static bool HasDashTemplate(ILineSymbol ls)
        {
            ILineProperties lp = ls as ILineProperties;
            if (lp == null) return false;
            try { return lp.Template != null; }
            catch { return false; }
        }

        internal static string Fp(ISymbol sym)
        {
            if (sym == null) return "null";
            try
            {
                IMultiLayerFillSymbol m = sym as IMultiLayerFillSymbol;
                if (m != null)
                {
                    StringBuilder b = new StringBuilder("MF[");
                    for (int i = 0; i < m.LayerCount; i++)
                    {
                        IFillSymbol fl = null;
                        try { fl = m.get_Layer(i); } catch { }
                        b.Append(Fp(fl as ISymbol)).Append(";");
                    }
                    return b.Append("]").ToString();
                }
                // Patterned fills carry their whole appearance in angle,
                // spacing, colour and the line/marker they are made of, so
                // every one of those goes into the fingerprint.
                ILineFillSymbol lf = sym as ILineFillSymbol;
                if (lf != null)
                    return string.Format("LF|{0}|a{1:0.###}|sp{2:0.###}|of{3:0.###}|l[{4}]|o[{5}]",
                                         C(lf.Color), lf.Angle, lf.Separation, lf.Offset,
                                         LineFp(lf.LineSymbol), LineFp(lf.Outline));
                IMarkerFillSymbol mf = sym as IMarkerFillSymbol;
                if (mf != null)
                    return string.Format("MFP|{0}|ga{1:0.###}|s{2}|m[{3}]|o[{4}]",
                                         C(mf.Color), mf.GridAngle, (int)mf.Style,
                                         Fp((ISymbol)mf.MarkerSymbol), LineFp(mf.Outline));
                IDotDensityFillSymbol dd = sym as IDotDensityFillSymbol;
                if (dd != null)
                    return string.Format("DD|{0}|z{1:0.###}|sp{2:0.###}|fx{3}|o[{4}]",
                                         C(dd.Color), dd.DotSize, dd.DotSpacing,
                                         dd.FixedPlacement ? 1 : 0, LineFp(dd.Outline));
                ISimpleFillSymbol sf = sym as ISimpleFillSymbol;
                if (sf != null)
                    return string.Format("SF|{0}|s{1}|o[{2}]", C(sf.Color), (int)sf.Style,
                                         LineFp(sf.Outline));
                ISimpleLineSymbol sl = sym as ISimpleLineSymbol;
                if (sl != null) return LineFp(sl);
                ISimpleMarkerSymbol sm = sym as ISimpleMarkerSymbol;
                if (sm != null)
                    return string.Format("M|{0}|s{1}|z{2:0.##}", C(sm.Color), (int)sm.Style, sm.Size);
                IFillSymbol f2 = sym as IFillSymbol;
                if (f2 != null)
                    return "Fother|" + C(f2.Color) + "|o[" + LineFp(f2.Outline) + "]";
                ILineSymbol l2 = sym as ILineSymbol;
                if (l2 != null) return LineFp(l2);
                return "other|" + sym.GetType().Name;
            }
            catch (Exception e) { return "ERR:" + Ex(e); }
        }

        internal static ISymbol Clone(ISymbol s)
        {
            if (s == null) return null;
            try
            {
                IClone c = s as IClone;
                return (c == null) ? s : (ISymbol)c.Clone();
            }
            catch { return s; }
        }

        internal static string J(string s)
        {
            if (s == null) return "null";
            StringBuilder b = new StringBuilder();
            b.Append('"');
            foreach (char c in s)
            {
                if (c == '"') b.Append("\\\"");
                else if (c == '\\') b.Append("\\\\");
                else if (c == '\r') b.Append("\\r");
                else if (c == '\n') b.Append("\\n");
                else if (c == '\t') b.Append("\\t");
                else if (c < 32 || c > 126) b.Append("\\u").Append(((int)c).ToString("x4", _inv));
                else b.Append(c);
            }
            b.Append('"');
            return b.ToString();
        }

        internal static string Arr(List<string> xs)
        {
            StringBuilder b = new StringBuilder("[");
            for (int i = 0; i < xs.Count; i++)
                b.Append(i == 0 ? "" : ",").Append(J(xs[i]));
            return b.Append("]").ToString();
        }

        internal static ILayer FindLayer(IMap map, string name)
        {
            IEnumLayer e = map.get_Layers(null, true);
            e.Reset();
            ILayer l;
            while ((l = e.Next()) != null) if (l.Name == name) return l;
            return null;
        }

        internal static List<string> LayerNames(IMap map)
        {
            List<string> names = new List<string>();
            IEnumLayer e = map.get_Layers(null, true);
            e.Reset();
            ILayer l;
            while ((l = e.Next()) != null) names.Add(l.Name);
            return names;
        }

        // name + data-source validity + dataset name, one line per layer.  A
        // rebuilt template must still resolve every source: the renderer is
        // meaningless if the layer it belongs to is broken.
        internal static List<string> LayerInfo(IMap map)
        {
            List<string> info = new List<string>();
            IEnumLayer e = map.get_Layers(null, true);
            e.Reset();
            ILayer l;
            while ((l = e.Next()) != null)
            {
                bool valid = false;
                string ds = "-";
                try { valid = l.Valid; } catch { }
                try
                {
                    IDataLayer dl = l as IDataLayer;
                    if (dl != null)
                    {
                        // DataSourceName returns IName, not IDatasetName
                        IDatasetName dn = dl.DataSourceName as IDatasetName;
                        if (dn != null) ds = dn.Name;
                    }
                }
                catch { }
                info.Add(l.Name + " valid=" + (valid ? "true" : "false") + " ds=" + ds);
            }
            return info;
        }

        internal static bool HasValue(List<string> xs, string v)
        {
            for (int i = 0; i < xs.Count; i++) if (xs[i] == v) return true;
            return false;
        }

        // value -> label + fingerprint, for the classes of one renderer
        private static void ReadClasses(IUniqueValueRenderer uv, List<string> vals,
                                        List<string> labs, List<string> fps)
        {
            for (int i = 0; i < uv.ValueCount; i++)
            {
                string v = null, lb = null;
                try { v = uv.get_Value(i); } catch { }
                ISymbol sy = null;
                try { sy = uv.get_Symbol(v); } catch { }
                try { lb = uv.get_Label(v); } catch { }
                if (lb == null) lb = "";
                vals.Add(v);
                labs.Add(lb);
                fps.Add(Fp(sy));
            }
        }

        public static string Edit(string mode, string mxdPath, string saveAs, string layerName,
                                  string lyrPath, string outDir, string expectField,
                                  int expectClasses, string[] remove, string[] addNames,
                                  string[] addParents)
        {
            InitLicense();
            _log = new StringBuilder();
            List<string> before = new List<string>(), after = new List<string>();
            List<string> added = new List<string>(), kept = new List<string>(), dropped = new List<string>();
            List<string> newVals = new List<string>(), newLabs = new List<string>(), newFps = new List<string>();
            List<string> rbVals = new List<string>(), rbLabs = new List<string>(), rbFps = new List<string>();
            List<string> layerInfo = new List<string>();
            List<string> rbInfo = new List<string>();
            string err = "", lyrField = "", tgtField = "", defFp = "", defLabel = "", rbField = "";
            int lyrCount = -1, tgtCount = -1, rbCount = -1, rbLegend = -1;
            bool saveOk = false;

            try
            {
                IMapDocument doc = new MapDocumentClass();
                doc.Open(mxdPath, "");
                try
                {
                    IMap map = doc.ActiveView.FocusMap;
                    before = LayerNames(map);
                    L("mode            : " + mode);
                    L("layers before   : " + string.Join("|", before.ToArray()));
                    layerInfo = LayerInfo(map);
                    foreach (string li in layerInfo) L("layer           : " + li);
                    ILayer target = FindLayer(map, layerName);
                    if (target == null) throw new Exception("layer not found: " + layerName);

                    if (mode == "inspect")
                    {
                        IGeoFeatureLayer ig = target as IGeoFeatureLayer;
                        if (ig == null) throw new Exception("target is not a feature layer");
                        IUniqueValueRenderer ir = ig.Renderer as IUniqueValueRenderer;
                        if (ir == null) throw new Exception("target has no unique-value renderer");
                        tgtField = ir.get_Field(0);
                        tgtCount = ir.ValueCount;
                        defLabel = ir.DefaultLabel;
                        defFp = Fp(ir.DefaultSymbol);
                        ReadClasses(ir, newVals, newLabs, newFps);
                        L("field           : " + tgtField);
                        L("classes         : " + tgtCount);
                        L("default label   : " + defLabel);
                        L("default fp      : " + defFp);
                        for (int i = 0; i < newVals.Count; i++)
                            L(string.Format("   {0,3}. value=[{1}] label=[{2}] fp={3}",
                                            i + 1, newVals[i], newLabs[i], newFps[i]));
                    }
                    else if (mode == "dropLayer")
                    {
                        map.DeleteLayer(target);
                        after = LayerNames(map);
                        L("layers after    : " + string.Join("|", after.ToArray()));
                        if (after.Count != before.Count - 1)
                            throw new Exception("layer count did not drop by one");
                    }
                    else if (mode == "applyLyrRenderer")
                    {
                        ILayerFile lf = new LayerFileClass();
                        lf.Open(lyrPath);
                        ILayer src = lf.Layer;
                        IUniqueValueRenderer sr = ((IGeoFeatureLayer)src).Renderer as IUniqueValueRenderer;
                        if (sr == null) throw new Exception("the .lyr has no unique-value renderer");
                        if (sr.FieldCount != 1) throw new Exception("the .lyr renderer has "
                                                                    + sr.FieldCount + " fields");
                        IGeoFeatureLayer tg = target as IGeoFeatureLayer;
                        if (tg == null) throw new Exception("target is not a feature layer");
                        IUniqueValueRenderer tr = tg.Renderer as IUniqueValueRenderer;
                        if (tr == null) throw new Exception("target has no unique-value renderer");
                        if (tr.FieldCount != 1) throw new Exception("target renderer has "
                                                                    + tr.FieldCount + " fields");

                        lyrField = sr.get_Field(0);
                        tgtField = tr.get_Field(0);
                        L("lyr field       : " + lyrField);
                        L("target field    : " + tgtField);

                        // the layer must keep rendering ITS OWN field: if the two
                        // names disagree the style cannot be applied blindly.
                        string field = tgtField;
                        if (lyrField != tgtField)
                            throw new Exception("field mismatch: lyr=" + lyrField
                                                + " target=" + tgtField);

                        List<string> sv = new List<string>(), sl = new List<string>(), sf = new List<string>();
                        ReadClasses(sr, sv, sl, sf);
                        List<string> tv = new List<string>(), tl = new List<string>(), tf = new List<string>();
                        ReadClasses(tr, tv, tl, tf);
                        lyrCount = sv.Count;
                        tgtCount = tv.Count;
                        L("lyr classes     : " + lyrCount);
                        L("target classes  : " + tgtCount);

                        // default stays the target's: a neutral "unknown" colour is
                        // safer than a pale green that reads as a real category.
                        defLabel = tr.DefaultLabel;
                        defFp = Fp(tr.DefaultSymbol);

                        IUniqueValueRenderer nr = new UniqueValueRendererClass();
                        nr.FieldCount = 1;
                        nr.set_Field(0, field);
                        nr.DefaultLabel = defLabel;
                        nr.DefaultSymbol = Clone(tr.DefaultSymbol);
                        Hashtable seen = new Hashtable();
                        for (int i = 0; i < sv.Count; i++)
                        {
                            nr.AddValue(sv[i], field, Clone(sr.get_Symbol(sv[i])));
                            try { nr.set_Label(sv[i], sl[i]); } catch (Exception e) { L("set_Label ERR " + Ex(e)); }
                            seen[sv[i]] = true;
                            added.Add(sv[i]);
                        }
                        for (int i = 0; i < tv.Count; i++)
                        {
                            if (seen.ContainsKey(tv[i])) continue;
                            nr.AddValue(tv[i], field, Clone(tr.get_Symbol(tv[i])));
                            try { nr.set_Label(tv[i], tl[i]); } catch (Exception e) { L("set_Label ERR " + Ex(e)); }
                            seen[tv[i]] = true;
                            kept.Add(tv[i] + " (label=" + tl[i] + ", fp=" + tf[i] + ")");
                        }
                        for (int i = 0; i < sv.Count; i++)
                        {
                            bool inTarget = false;
                            for (int j = 0; j < tv.Count; j++) if (tv[j] == sv[i]) { inTarget = true; break; }
                            if (!inTarget) dropped.Add(sv[i]);
                        }
                        tg.Renderer = (IFeatureRenderer)nr;
                        ReadClasses(nr, newVals, newLabs, newFps);
                        L("new classes     : " + newVals.Count);
                        for (int i = 0; i < newVals.Count; i++)
                            L(string.Format("   {0,2}. value=[{1}] label=[{2}] fp={3}",
                                            i + 1, newVals[i], newLabs[i], newFps[i]));
                        L("kept from target: " + (kept.Count == 0 ? "-" : string.Join("|", kept.ToArray())));
                        L("only in .lyr    : " + (dropped.Count == 0 ? "-" : string.Join("|", dropped.ToArray())));
                    }
                    else if (mode == "setClasses")
                    {
                        IGeoFeatureLayer tg = target as IGeoFeatureLayer;
                        if (tg == null) throw new Exception("target is not a feature layer");
                        IUniqueValueRenderer tr = tg.Renderer as IUniqueValueRenderer;
                        if (tr == null) throw new Exception("target has no unique-value renderer");
                        if (tr.FieldCount != 1) throw new Exception("target renderer has "
                                                                    + tr.FieldCount + " fields");
                        tgtField = tr.get_Field(0);
                        L("target field    : " + tgtField);
                        if (expectField.Length > 0 && tgtField != expectField)
                            throw new Exception("field mismatch: target=" + tgtField
                                                + " expected=" + expectField);

                        List<string> tv = new List<string>(), tl = new List<string>(), tf = new List<string>();
                        ReadClasses(tr, tv, tl, tf);
                        tgtCount = tv.Count;
                        L("target classes  : " + tgtCount);
                        if (expectClasses > 0 && tgtCount != expectClasses)
                            throw new Exception("class count mismatch: " + tgtCount
                                                + " != expected " + expectClasses);

                        // default stays the target's: it is the "no class for this
                        // value" colour and the runtime relies on it.
                        defLabel = tr.DefaultLabel;
                        defFp = Fp(tr.DefaultSymbol);
                        L("default label   : " + defLabel);
                        L("default fp      : " + defFp);

                        // Every removal must exist: a missing one means the plan
                        // and the template disagree, and a silent no-op would
                        // leave the old class in place.
                        Hashtable removeSet = new Hashtable();
                        for (int i = 0; i < remove.Length; i++)
                        {
                            if (!HasValue(tv, remove[i]))
                                throw new Exception("class to remove not found: " + remove[i]);
                            removeSet[remove[i]] = true;
                        }

                        IUniqueValueRenderer nr = new UniqueValueRendererClass();
                        nr.FieldCount = 1;
                        nr.set_Field(0, tgtField);
                        nr.DefaultLabel = defLabel;
                        nr.DefaultSymbol = Clone(tr.DefaultSymbol);
                        for (int i = 0; i < tv.Count; i++)
                        {
                            if (removeSet.ContainsKey(tv[i])) { dropped.Add(tv[i]); continue; }
                            nr.AddValue(tv[i], tgtField, Clone(tr.get_Symbol(tv[i])));
                            try { nr.set_Label(tv[i], tl[i]); }
                            catch (Exception e) { L("set_Label ERR " + Ex(e)); }
                            kept.Add(tv[i]);
                        }
                        for (int i = 0; i < addNames.Length; i++)
                        {
                            string nm = addNames[i];
                            string par = (i < addParents.Length) ? addParents[i] : "";
                            if (HasValue(tv, nm))
                                throw new Exception("class to add already present: " + nm);
                            if (!HasValue(tv, par))
                                throw new Exception("parent class not found: " + par
                                                    + " (needed by " + nm + ")");
                            ISymbol ps = tr.get_Symbol(par);
                            if (ps == null)
                                throw new Exception("parent class has no symbol: " + par
                                                    + " (needed by " + nm + ")");
                            nr.AddValue(nm, tgtField, Clone(ps));
                            // the label IS the entry name the runtime reads back,
                            // so it must be the 2023 class name itself.
                            try { nr.set_Label(nm, nm); }
                            catch (Exception e) { L("set_Label ERR " + Ex(e)); }
                            added.Add(nm + " <- " + par + " fp=" + Fp(ps));
                        }
                        tg.Renderer = (IFeatureRenderer)nr;
                        ReadClasses(nr, newVals, newLabs, newFps);
                        L("kept from target: " + kept.Count);
                        L("removed         : " + (dropped.Count == 0 ? "-" : string.Join("|", dropped.ToArray())));
                        L("added           : " + (added.Count == 0 ? "-" : string.Join("|", added.ToArray())));
                        L("new classes     : " + newVals.Count);
                        if (expectClasses > 0 && newVals.Count != expectClasses + addNames.Length
                                                - remove.Length)
                            throw new Exception("rebuilt class count " + newVals.Count
                                                + " != " + expectClasses + " - " + remove.Length
                                                + " + " + addNames.Length);
                    }
                    else throw new Exception("unknown mode: " + mode);

                    // store ABSOLUTE data-source paths?  No: the templates keep
                    // demo.mdb next to themselves, so relative stays correct as
                    // long as saveAs lands in the same directory.
                    if (mode != "inspect")
                    {
                        doc.SaveAs(saveAs, true, false);
                        saveOk = true;
                        L("saved           : " + saveAs);
                    }
                }
                finally { try { doc.Close(); } catch { } }
            }
            catch (Exception e) { err = Ex(e); L("FATAL " + err); }

            if (saveOk)
            {
                try
                {
                    IMapDocument d2 = new MapDocumentClass();
                    try
                    {
                        d2.Open(saveAs, "");
                        IMap m2 = d2.ActiveView.FocusMap;
                        after = LayerNames(m2);
                        L("reopen layers   : " + string.Join("|", after.ToArray()));
                        ILayer l2 = FindLayer(m2, layerName);
                        if (l2 != null)
                        {
                            IUniqueValueRenderer uv2 = ((IGeoFeatureLayer)l2).Renderer as IUniqueValueRenderer;
                            if (uv2 != null)
                            {
                                rbCount = uv2.ValueCount;
                                rbField = uv2.get_Field(0);
                                ReadClasses(uv2, rbVals, rbLabs, rbFps);
                                L("reopen classes  : " + rbCount + " field=" + rbField);
                                L("reopen default  : " + uv2.DefaultLabel
                                  + " fp=" + Fp(uv2.DefaultSymbol));
                            }
                            ILegendInfo li = l2 as ILegendInfo;
                            if (li != null && li.LegendGroupCount > 0)
                                rbLegend = li.get_LegendGroup(0).ClassCount;
                        }
                        rbInfo = LayerInfo(m2);
                        foreach (string li2 in rbInfo) L("reopen layer    : " + li2);
                    }
                    finally { try { d2.Close(); } catch { } }
                }
                catch (Exception e) { L("reopen ERR " + Ex(e)); }
            }

            string outJson = string.Format(
                "{{\"mode\":{0},\"layer\":{1},\"saveAs\":{2},\"saveOk\":{3},\"error\":{4}," +
                "\"layersBefore\":{5},\"layersAfter\":{6},\"lyrField\":{7},\"targetField\":{8}," +
                "\"lyrClasses\":{9},\"targetClasses\":{10},\"newClasses\":{11}," +
                "\"addedFromLyr\":{12},\"keptFromTarget\":{13},\"onlyInLyr\":{14}," +
                "\"defaultLabel\":{15},\"defaultFp\":{16},\"readbackClasses\":{17}," +
                "\"readbackLegendClasses\":{18},\"values\":{19},\"labels\":{20},\"fps\":{21}," +
                "\"layerInfo\":{22},\"readbackLayerInfo\":{23},\"readbackField\":{24}," +
                "\"readbackValues\":{25},\"readbackLabels\":{26},\"readbackFps\":{27}," +
                "\"keptCount\":{28}}}",
                J(mode), J(layerName), J(saveAs), saveOk ? "true" : "false", J(err),
                Arr(before), Arr(after), J(lyrField), J(tgtField),
                lyrCount, tgtCount, newVals.Count,
                Arr(added), Arr(kept), Arr(dropped),
                J(defLabel), J(defFp), rbCount, rbLegend,
                Arr(newVals), Arr(newLabs), Arr(newFps),
                Arr(layerInfo), Arr(rbInfo), J(rbField),
                Arr(rbVals), Arr(rbLabs), Arr(rbFps), kept.Count);

            System.IO.File.WriteAllText(System.IO.Path.Combine(outDir, "template_edit.txt"),
                                        _log.ToString(), new UTF8Encoding(false));
            try { _ao.Shutdown(); } catch { }
            return outJson;
        }
    }

    // -------------------------------------------------------------------------
    // Template surgery: ONE Open, a list of operations, ONE SaveAs.
    //
    // The single-op modes above each write a new .mxd, so a template that needs
    // several changes would be opened and saved once per change.  This class
    // keeps the open MapDocument alive across the operations instead, so the
    // whole plan for one template is one Open / one SaveAs.
    //
    // Operations (the job's "ops[].op"):
    //   addLayer           add a feature layer built from the template's OWN
    //                      demo database (located through a layer that is
    //                      already in the map -- the path is never hardcoded),
    //                      with a neutral placeholder symbol and an optional
    //                      definition query; asserts where it landed.
    //   copySymbol         take a symbol from another .mxd and give it to a
    //                      layer here.  pick=symbol copies the whole symbol
    //                      (both layers must have the same shape type);
    //                      pick=outlineLine takes the OUTLINE of an area symbol
    //                      -- and, if that outline is a multi-layer line with
    //                      exactly one sub-layer, that sub-layer -- for a
    //                      polyline target.  Nothing is rebuilt or recoloured:
    //                      the symbol object is moved, so a dash template that
    //                      cannot be read through the API still survives.
    //   reorder            the job gives the COMPLETE top-to-bottom layer order;
    //                      the current set must equal it (a layer that appears
    //                      or disappears is an error, not a merge), then every
    //                      layer is moved and the result re-read.
    //   setDefinitionQuery set or clear one layer's definition query.
    //   setTransparency    set one layer's transparency percentage (ILayerEffects,
    //                      0 = opaque, 100 = invisible) and assert the readback.
    //                      Used so the three
    //                      main fill layers sit at 10% so the basemap shows
    //                      through the colour blocks.
    //
    // Every operation asserts its own outcome and reports fingerprints; the
    // caller re-reads the saved file (SaveAndCheck) before trusting it.
    public static class Surgery
    {
        private static IAoInitialize _ao;
        private static StringBuilder _log;

        private static void InitLicense()
        {
            if (!RuntimeManager.Bind(ProductCode.Desktop))
                throw new Exception("RuntimeManager.Bind(Desktop) failed");
            _ao = new AoInitializeClass();
            esriLicenseProductCode[] codes = new esriLicenseProductCode[] {
                esriLicenseProductCode.esriLicenseProductCodeAdvanced,
                esriLicenseProductCode.esriLicenseProductCodeStandard,
                esriLicenseProductCode.esriLicenseProductCodeBasic };
            bool ok = false;
            foreach (esriLicenseProductCode c in codes)
            {
                if (_ao.Initialize(c) == esriLicenseStatus.esriLicenseCheckedOut) { ok = true; break; }
            }
            if (!ok) throw new Exception("no Desktop license");
        }

        private static void L(string s) { _log.AppendLine(s); }

        public static string Log() { return _log == null ? "" : _log.ToString(); }

        private static IMap MapOf(IMapDocument doc) { return doc.ActiveView.FocusMap; }

        private static string ShapeOf(ILayer l)
        {
            IFeatureLayer fl = l as IFeatureLayer;
            if (fl == null) return "not-a-feature-layer";
            try { return fl.FeatureClass.ShapeType.ToString(); }
            catch (Exception e) { return "ERR:" + Runner.Ex(e); }
        }

        // The template's own demo database, reached through a layer that is
        // already in the map: the surgery must never carry a database path.
        private static IFeatureClass OpenDemoFc(IMap map, string dataset)
        {
            IFeatureClass anchor = null;
            IEnumLayer e = map.get_Layers(null, true);
            e.Reset();
            ILayer l;
            while ((l = e.Next()) != null)
            {
                IFeatureLayer fl = l as IFeatureLayer;
                if (fl == null) continue;
                try { if (fl.FeatureClass != null) { anchor = fl.FeatureClass; break; } }
                catch { }
            }
            if (anchor == null)
                throw new Exception("no layer in this template exposes a feature class; "
                                    + "cannot locate the template's own database");
            IWorkspace ws = ((IDataset)anchor).Workspace;
            IFeatureWorkspace fws = ws as IFeatureWorkspace;
            if (fws == null) throw new Exception("the template's workspace is not a feature workspace");
            string fds = null, fcName = dataset;
            int k = dataset.IndexOf('\\');
            if (k > 0) { fds = dataset.Substring(0, k); fcName = dataset.Substring(k + 1); }
            // A workspace opens "FeatureDataset\\FeatureClass" directly; the
            // feature dataset itself hands out its members through
            // IFeatureClassContainer (IFeatureDataset has no OpenFeatureClass).
            // Try both, then check the name of whatever came back.
            IFeatureClass fc = null;
            try { fc = fws.OpenFeatureClass(dataset); } catch { fc = null; }
            if (fc == null && fds != null)
            {
                IFeatureDataset fdset = fws.OpenFeatureDataset(fds);
                IFeatureClassContainer cont = fdset as IFeatureClassContainer;
                if (cont == null)
                    throw new Exception("feature dataset does not expose IFeatureClassContainer: " + fds);
                IEnumFeatureClass ef = cont.Classes;
                ef.Reset();
                IFeatureClass c;
                while ((c = ef.Next()) != null)
                {
                    string nm = ((IDataset)c).Name;
                    if (nm != null && nm.IndexOf(fcName) >= 0) { fc = c; break; }
                }
            }
            if (fc == null) throw new Exception("cannot open " + dataset + " in the template's own database");
            string got = ((IDataset)fc).Name;
            if (got == null || got.IndexOf(fcName) < 0)
                throw new Exception("opened the wrong dataset: asked " + dataset + " got " + got);
            return fc;
        }

        private static ISymbol PlaceholderFill()
        {
            ISimpleFillSymbol f = new SimpleFillSymbolClass();
            f.Style = esriSimpleFillStyle.esriSFSSolid;
            IRgbColor c = new RgbColorClass();
            c.Red = 225; c.Green = 225; c.Blue = 225;
            f.Color = c;
            ISimpleLineSymbol ol = new SimpleLineSymbolClass();
            ol.Width = 0.4;
            IRgbColor oc = new RgbColorClass();
            oc.Red = 110; oc.Green = 110; oc.Blue = 110;
            ol.Color = oc;
            f.Outline = ol;
            return (ISymbol)f;
        }

        public static IMapDocument OpenDoc(string mxdPath)
        {
            InitLicense();
            _log = new StringBuilder();
            IMapDocument doc = new MapDocumentClass();
            doc.Open(mxdPath, "");
            L("opened          : " + mxdPath);
            L("layers before   : " + string.Join("|", Runner.LayerNames(MapOf(doc)).ToArray()));
            return doc;
        }

        public static void CloseDoc(IMapDocument doc)
        {
            try { doc.Close(); } catch { }
            try { _ao.Shutdown(); } catch { }
        }

        public static string AddLayer(IMapDocument doc, string name, string dataset,
                                      int insertIndex, string defQuery)
        {
            IMap map = MapOf(doc);
            if (Runner.FindLayer(map, name) != null)
                throw new Exception("layer already present: " + name);
            if (insertIndex < 0 || insertIndex > map.LayerCount)
                throw new Exception("insertIndex " + insertIndex + " out of range 0.." + map.LayerCount);
            IFeatureClass fc = OpenDemoFc(map, dataset);
            int count = fc.FeatureCount(null);

            IFeatureLayer fl = new FeatureLayerClass();
            fl.FeatureClass = fc;
            fl.Name = name;
            ISimpleRenderer sr = new SimpleRendererClass();
            sr.Symbol = PlaceholderFill();
            ((IGeoFeatureLayer)fl).Renderer = (IFeatureRenderer)sr;
            if (defQuery != null && defQuery.Length > 0)
            {
                IFeatureLayerDefinition fd = fl as IFeatureLayerDefinition;
                if (fd == null) throw new Exception("layer cannot carry a definition query: " + name);
                fd.DefinitionExpression = defQuery;
            }
            fl.Visible = true;

            map.AddLayer(fl);
            map.MoveLayer(fl, insertIndex);
            ILayer at = map.get_Layer(insertIndex);
            string landed = (at == null) ? "null" : at.Name;
            if (landed != name)
                throw new Exception("layer landed at " + insertIndex + " as [" + landed + "], not [" + name + "]");
            string dq = "";
            IFeatureLayerDefinition fd2 = fl as IFeatureLayerDefinition;
            if (fd2 != null) dq = fd2.DefinitionExpression;

            L("addLayer        : " + name + " dataset=" + dataset + " at=" + insertIndex
              + " shape=" + ShapeOf(fl) + " features=" + count + " dq=[" + dq + "]");
            return "{\"op\":\"addLayer\",\"layer\":" + Runner.J(name)
                 + ",\"dataset\":" + Runner.J(dataset)
                 + ",\"insertIndex\":" + insertIndex
                 + ",\"shapeType\":" + Runner.J(ShapeOf(fl))
                 + ",\"featureCount\":" + count
                 + ",\"definitionQuery\":" + Runner.J(dq)
                 + ",\"placeholderFp\":" + Runner.J(Runner.Fp(sr.Symbol)) + "}";
        }

        public static string CopySymbol(IMapDocument doc, string srcMxd, string srcLayer,
                                        string target, string pick)
        {
            IMap tmap = MapOf(doc);
            ILayer tgt = Runner.FindLayer(tmap, target);
            if (tgt == null) throw new Exception("target layer not found: " + target);
            IGeoFeatureLayer tg = tgt as IGeoFeatureLayer;
            if (tg == null) throw new Exception("target is not a feature layer: " + target);
            ISimpleRenderer tr = tg.Renderer as ISimpleRenderer;
            if (tr == null)
                throw new Exception("target renderer is not a simple renderer (pick cannot be applied): " + target);

            ISymbol srcSym = null;
            string srcShape = "?", srcFp = "null";
            IMapDocument sdoc = new MapDocumentClass();
            sdoc.Open(srcMxd, "");
            try
            {
                ILayer sl = Runner.FindLayer(sdoc.ActiveView.FocusMap, srcLayer);
                if (sl == null) throw new Exception("source layer not found: " + srcLayer);
                IGeoFeatureLayer sg = sl as IGeoFeatureLayer;
                if (sg == null) throw new Exception("source is not a feature layer: " + srcLayer);
                ISimpleRenderer sr = sg.Renderer as ISimpleRenderer;
                if (sr == null) throw new Exception("source renderer is not a simple renderer: " + srcLayer);
                srcSym = sr.Symbol;
                if (srcSym == null) throw new Exception("source layer has no symbol: " + srcLayer);
                srcShape = ShapeOf(sl);
                srcFp = Runner.Fp(srcSym);
            }
            finally { try { sdoc.Close(); } catch { } }

            string tgtShape = ShapeOf(tgt);
            ISymbol outSym;
            if (pick == "symbol")
            {
                if (tgtShape != srcShape)
                    throw new Exception("pick=symbol needs the same shape type: source=" + srcShape
                                        + " target=" + tgtShape);
                outSym = srcSym;
            }
            else if (pick == "outlineLine")
            {
                IFillSymbol fs = srcSym as IFillSymbol;
                if (fs == null) throw new Exception("pick=outlineLine needs an area symbol as the source");
                ILineSymbol ol = fs.Outline;
                if (ol == null) throw new Exception("the source symbol has no outline");
                IMultiLayerLineSymbol mll = ol as IMultiLayerLineSymbol;
                if (mll != null)
                {
                    if (mll.LayerCount != 1)
                        throw new Exception("the source outline is a multi-layer line with "
                                            + mll.LayerCount + " sub-layers; there is no unique one to pick");
                    ol = mll.get_Layer(0);
                }
                if (tgtShape != "esriGeometryPolyline")
                    throw new Exception("pick=outlineLine needs a polyline target, got " + tgtShape);
                // the interop does not declare ILineSymbol : ISymbol, so the
                // cast is explicit; every ArcObjects line symbol implements
                // ISymbol at runtime.
                outSym = (ISymbol)ol;
            }
            else throw new Exception("unknown pick: " + pick);

            string before = Runner.Fp(tr.Symbol);
            string want = Runner.Fp(outSym);
            tr.Symbol = Runner.Clone(outSym);
            tg.Renderer = (IFeatureRenderer)tr;
            string applied = Runner.Fp(tr.Symbol);
            if (applied != want)
                throw new Exception("symbol did not take: want " + want + " got " + applied);

            L("copySymbol      : " + target + " <- " + srcLayer + " (" + pick + ") src=" + srcFp
              + " before=" + before + " applied=" + applied);
            return "{\"op\":\"copySymbol\",\"layer\":" + Runner.J(target)
                 + ",\"srcLayer\":" + Runner.J(srcLayer) + ",\"pick\":" + Runner.J(pick)
                 + ",\"srcShapeType\":" + Runner.J(srcShape) + ",\"targetShapeType\":" + Runner.J(tgtShape)
                 + ",\"srcFp\":" + Runner.J(srcFp) + ",\"beforeFp\":" + Runner.J(before)
                 + ",\"appliedFp\":" + Runner.J(applied) + "}";
        }

        public static string Reorder(IMapDocument doc, string[] order)
        {
            IMap map = MapOf(doc);
            List<string> cur = Runner.LayerNames(map);
            if (cur.Count != order.Length)
                throw new Exception("layer count " + cur.Count + " != the requested order's " + order.Length);
            foreach (string n in order)
                if (!Runner.HasValue(cur, n))
                    throw new Exception("the requested order names a layer that is not in the map: " + n);
            List<string> want = new List<string>(order);
            foreach (string n in cur)
                if (!Runner.HasValue(want, n))
                    throw new Exception("the map has a layer the requested order does not name: " + n);
            for (int i = 0; i < order.Length; i++)
            {
                ILayer l = Runner.FindLayer(map, order[i]);
                if (l == null) throw new Exception("layer vanished during reorder: " + order[i]);
                map.MoveLayer(l, i);
            }
            List<string> after = Runner.LayerNames(map);
            for (int i = 0; i < order.Length; i++)
                if (after[i] != order[i])
                    throw new Exception("reorder did not take at " + i + ": want " + order[i]
                                        + " got " + after[i]);
            L("reorder         : " + string.Join("|", after.ToArray()));
            return "{\"op\":\"reorder\",\"layers\":" + Runner.Arr(after) + "}";
        }

        public static string SetDefinitionQuery(IMapDocument doc, string layer, string query)
        {
            IMap map = MapOf(doc);
            ILayer l = Runner.FindLayer(map, layer);
            if (l == null) throw new Exception("layer not found: " + layer);
            IFeatureLayerDefinition fd = l as IFeatureLayerDefinition;
            if (fd == null) throw new Exception("layer cannot carry a definition query: " + layer);
            string before = fd.DefinitionExpression;
            string want = (query == null) ? "" : query;
            fd.DefinitionExpression = want;
            string after = fd.DefinitionExpression;
            if (after == null) after = "";
            if (after.Trim() != want.Trim())
                throw new Exception("definition query not applied: want [" + want + "] got [" + after + "]");
            L("defQuery        : " + layer + " before=[" + before + "] after=[" + after + "]");
            return "{\"op\":\"setDefinitionQuery\",\"layer\":" + Runner.J(layer)
                 + ",\"before\":" + Runner.J(before) + ",\"after\":" + Runner.J(after) + "}";
        }

        public static string SetTransparency(IMapDocument doc, string layer, int pct)
        {
            IMap map = MapOf(doc);
            ILayer l = Runner.FindLayer(map, layer);
            if (l == null) throw new Exception("layer not found: " + layer);
            ILayerEffects eff = l as ILayerEffects;
            if (eff == null) throw new Exception("layer has no ILayerEffects: " + layer);
            if (pct < 0 || pct > 100)
                throw new Exception("transparency out of range 0..100: " + pct);
            int before = (int)eff.Transparency;
            eff.Transparency = (short)pct;
            int after = (int)eff.Transparency;
            if (after != pct)
                throw new Exception("transparency did not take: want " + pct + " got " + after);
            L("transparency    : " + layer + " " + before + " -> " + after);
            return "{\"op\":\"setTransparency\",\"layer\":" + Runner.J(layer)
                 + ",\"before\":" + before + ",\"after\":" + after + "}";
        }

        // setPicture: put an image into the layout's picture element and make
        // the DOCUMENT carry it.
        //
        // Two switches matter here and neither is reachable from arcpy:
        //   SavePictureInDocument  false = the .mxd stores a PATH (that is how
        //                          the wind rose ended up pointing at the map
        //                          author's desktop and drawing nothing for
        //                          months); true = the pixels live in the .mxd,
        //                          so the delivery copy has no external source.
        //   MaintainAspectRatio    false = the picture is stretched to whatever
        //                          box the element has, so a square rose in a
        //                          tall box becomes an oval.
        // Importing also resets the element to the picture's intrinsic size and
        // RENAMES it to the file stem, so the geometry is written after the
        // import and the name is pinned last.
        public static string SetPicture(IMapDocument doc, string element, string image,
                                        double x0, double y0, double x1, double y1,
                                        string newName)
        {
            if (!System.IO.File.Exists(image))
                throw new Exception("picture not found: " + image);
            if (!(x1 > x0) || !(y1 > y0))
                throw new Exception("bad picture box: " + x0 + "," + y0 + "," + x1 + "," + y1);

            IPageLayout pl = doc.ActiveView as IPageLayout;
            if (pl == null) throw new Exception("document has no page layout");
            IGraphicsContainer gc = (IGraphicsContainer)pl;
            gc.Reset();
            IElement el;
            IPictureElement pic = null;
            string beforeName = "";
            int picCount = 0;
            while ((el = gc.Next()) != null)
            {
                IPictureElement p = el as IPictureElement;
                if (p == null) continue;
                picCount++;
                string nm = "";
                IElementProperties ep = el as IElementProperties;
                if (ep != null) nm = ep.Name == null ? "" : ep.Name;
                if (element != null && element.Length > 0 && nm != element) continue;
                pic = p;
                beforeName = nm;
                break;
            }
            if (pic == null)
                throw new Exception("picture element not found: " + element);
            if ((element == null || element.Length == 0) && picCount != 1)
                throw new Exception("element name not given and the layout has "
                                    + picCount + " picture elements; name the one to set");
            string beforeDoc = pic.SavePictureInDocument.ToString();
            double beforeAspect = pic.PictureAspectRatio;

            pic.ImportPictureFromFile(image);
            pic.SavePictureInDocument = true;
            pic.MaintainAspectRatio = true;

            IElement pel = (IElement)pic;
            IEnvelope env = new EnvelopeClass();
            env.PutCoords(x0, y0, x1, y1);
            pel.Geometry = env;

            IElementProperties pelp = pel as IElementProperties;
            if (pelp != null && newName != null && newName.Length > 0) pelp.Name = newName;

            IEnvelope got = ((IGeometry)pel.Geometry).Envelope;
            string nm2 = (pelp != null && pelp.Name != null) ? pelp.Name : "";
            double dx0 = Math.Abs(got.XMin - x0), dy0 = Math.Abs(got.YMin - y0);
            double dx1 = Math.Abs(got.XMax - x1), dy1 = Math.Abs(got.YMax - y1);
            if (dx0 > 0.02 || dy0 > 0.02 || dx1 > 0.02 || dy1 > 0.02)
                throw new Exception("picture box did not take: want "
                    + x0 + "," + y0 + "," + x1 + "," + y1 + " got "
                    + got.XMin + "," + got.YMin + "," + got.XMax + "," + got.YMax);
            if (!pic.SavePictureInDocument)
                throw new Exception("SavePictureInDocument did not take");
            if (pic.PictureAspectRatio <= 0)
                throw new Exception("picture carries no image data after import");

            L("picture         : " + beforeName + " -> " + nm2
              + " saveInDoc " + beforeDoc + " -> " + pic.SavePictureInDocument
              + " aspect " + beforeAspect.ToString("0.####") + " -> " + pic.PictureAspectRatio.ToString("0.####")
              + " box " + x0.ToString("0.###") + "," + y0.ToString("0.###") + ","
              + x1.ToString("0.###") + "," + y1.ToString("0.###"));

            return "{\"op\":\"setPicture\",\"element\":" + Runner.J(nm2)
                 + ",\"beforeName\":" + Runner.J(beforeName)
                 + ",\"beforeSaveInDoc\":" + Runner.J(beforeDoc)
                 + ",\"saveInDoc\":" + Runner.J(pic.SavePictureInDocument.ToString())
                 + ",\"aspect\":" + pic.PictureAspectRatio.ToString("0.####",
                       System.Globalization.CultureInfo.InvariantCulture)
                 + ",\"maintainAspect\":" + Runner.J(pic.MaintainAspectRatio.ToString())
                 + ",\"box\":[" + x0.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture)
                 + "," + y0.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture)
                 + "," + x1.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture)
                 + "," + y1.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture) + "]}";
        }

        public static string SaveAndCheck(IMapDocument doc, string saveAs)
        {
            doc.SaveAs(saveAs, true, false);
            L("saved           : " + saveAs);
            string layers = "", info = "", queries = "", transps = "", pics = "";
            IMapDocument d2 = new MapDocumentClass();
            try
            {
                d2.Open(saveAs, "");
                IMap m2 = d2.ActiveView.FocusMap;
                layers = string.Join("|", Runner.LayerNames(m2).ToArray());
                info = string.Join(" || ", Runner.LayerInfo(m2).ToArray());
                List<string> qs = new List<string>();
                List<string> ts = new List<string>();
                IEnumLayer e = m2.get_Layers(null, true);
                e.Reset();
                ILayer l;
                while ((l = e.Next()) != null)
                {
                    string q = "";
                    IFeatureLayerDefinition fd = l as IFeatureLayerDefinition;
                    if (fd != null) { try { q = fd.DefinitionExpression; } catch { } }
                    if (q == null) q = "";
                    qs.Add(l.Name + " dq=[" + q + "]");
                    int t = -1;
                    ILayerEffects eff = l as ILayerEffects;
                    if (eff != null) { try { t = (int)eff.Transparency; } catch { } }
                    ts.Add(l.Name + "=" + t);
                }
                queries = string.Join(" || ", qs.ToArray());
                transps = string.Join(" || ", ts.ToArray());

                // Pictures: the readback that proves the document CARRIES the
                // image instead of pointing at a file.  saveInDoc=false is the
                // broken state (it was the wind rose's state for months).
                List<string> ps = new List<string>();
                IPageLayout pl2 = d2.ActiveView as IPageLayout;
                if (pl2 != null)
                {
                    IGraphicsContainer gc2 = (IGraphicsContainer)pl2;
                    gc2.Reset();
                    IElement e2;
                    while ((e2 = gc2.Next()) != null)
                    {
                        IPictureElement p2 = e2 as IPictureElement;
                        if (p2 == null) continue;
                        IElementProperties ep2 = e2 as IElementProperties;
                        IEnvelope b2 = e2.Geometry.Envelope;
                        ps.Add(((ep2 != null && ep2.Name != null) ? ep2.Name : "")
                            + " saveInDoc=" + p2.SavePictureInDocument
                            + " aspect=" + p2.PictureAspectRatio.ToString("0.####",
                                  System.Globalization.CultureInfo.InvariantCulture)
                            + " box=" + b2.XMin.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture)
                            + "," + b2.YMin.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture)
                            + "," + b2.XMax.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture)
                            + "," + b2.YMax.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture));
                    }
                }
                pics = string.Join(" || ", ps.ToArray());
                L("reopen layers   : " + layers);
                L("reopen info     : " + info);
                L("reopen queries  : " + queries);
                L("reopen transp   : " + transps);
                L("reopen pictures : " + pics);
            }
            finally { try { d2.Close(); } catch { } }
            return "{\"layers\":" + Runner.J(layers) + ",\"info\":" + Runner.J(info)
                 + ",\"queries\":" + Runner.J(queries)
                 + ",\"transparency\":" + Runner.J(transps)
                 + ",\"pictures\":" + Runner.J(pics) + "}";
        }
    }
}
'@

$res = [ordered]@{ steps = @(); errors = @(); result = $null }
function Step($name, $scriptBlock) {
    $t0 = Get-Date
    $rec = [ordered]@{ step = $name }
    try {
        $v = & $scriptBlock
        if ($null -ne $v) { $rec['value'] = "$v" }
        $rec['status'] = 'OK'
    }
    catch {
        $rec['status'] = 'FAIL'
        $rec['error'] = $_.Exception.Message
        $script:res.errors += [ordered]@{ step = $name; error = $_.Exception.Message }
    }
    $rec['ms'] = [int]((Get-Date) - $t0).TotalMilliseconds
    $script:res.steps += $rec
    Write-Output ("{0} {1} {2}ms" -f $name, $rec.status, $rec.ms)
}

Step 'compile' {
    Add-Type -TypeDefinition $src -ReferencedAssemblies $refs.ToArray() -ErrorAction Stop
    @{ compiled = $true }
}

Step 'run' {
    if ($job.mode -eq 'surgery') { return @{ skipped = 'surgery runs in its own step' } }
    $expectField = ''
    if ($null -ne $job.expectField) { $expectField = [string]$job.expectField }
    $expectClasses = 0
    if ($null -ne $job.expectClasses) { $expectClasses = [int]$job.expectClasses }
    $rm = @()
    if ($null -ne $job.remove) { foreach ($x in $job.remove) { $rm += [string]$x } }
    $addNames = @()
    $addParents = @()
    if ($null -ne $job.add) {
        foreach ($a in $job.add) {
            $addNames += [string]$a.name
            $addParents += [string]$a.parent
        }
    }
    $msg = [TplEdit.Runner]::Edit([string]$job.mode, [string]$job.mxd, [string]$job.saveAs,
                                  [string]$job.layer, [string]$job.lyrPath, [string]$job.outDir,
                                  $expectField, $expectClasses,
                                  [string[]]$rm, [string[]]$addNames, [string[]]$addParents)
    $script:res.result = ($msg | ConvertFrom-Json)
    @{ bytes = 0 }
}

Step 'surgery' {
    if ($job.mode -ne 'surgery') { return @{ skipped = 'not a surgery job' } }
    $doc = [TplEdit.Surgery]::OpenDoc([string]$job.mxd)
    try {
        $done = @()
        foreach ($o in $job.ops) {
            $op = [string]$o.op
            if ($op -eq 'addLayer') {
                $msg = [TplEdit.Surgery]::AddLayer($doc, [string]$o.name, [string]$o.dataset,
                                                   [int]$o.insertIndex, [string]$o.definitionQuery)
            }
            elseif ($op -eq 'copySymbol') {
                $msg = [TplEdit.Surgery]::CopySymbol($doc, [string]$o.srcMxd, [string]$o.srcLayer,
                                                     [string]$o.layer, [string]$o.pick)
            }
            elseif ($op -eq 'reorder') {
                $msg = [TplEdit.Surgery]::Reorder($doc, [string[]]@($o.order))
            }
            elseif ($op -eq 'setDefinitionQuery') {
                $msg = [TplEdit.Surgery]::SetDefinitionQuery($doc, [string]$o.layer, [string]$o.query)
            }
            elseif ($op -eq 'setTransparency') {
                $msg = [TplEdit.Surgery]::SetTransparency($doc, [string]$o.layer, [int]$o.pct)
            }
            elseif ($op -eq 'setPicture') {
                $msg = [TplEdit.Surgery]::SetPicture($doc, [string]$o.element, [string]$o.image,
                                                     [double]$o.x0, [double]$o.y0,
                                                     [double]$o.x1, [double]$o.y1,
                                                     [string]$o.name)
            }
            else { throw ("unknown op: " + $op) }
            $done += ,($msg | ConvertFrom-Json)
            Write-Output ("  op {0} OK" -f $op)
        }
        $saved = [TplEdit.Surgery]::SaveAndCheck($doc, [string]$job.saveAs)
        $script:res.result = @{ ops = $done; save = ($saved | ConvertFrom-Json) }
        @{ ops = $done.Count; saveAs = [string]$job.saveAs }
    }
    finally {
        try { [TplEdit.Surgery]::CloseDoc($doc) } catch { }
        try {
            $logPath = Join-Path ([string]$job.outDir) 'surgery.txt'
            [System.IO.File]::WriteAllText($logPath, [TplEdit.Surgery]::Log(),
                (New-Object System.Text.UTF8Encoding($false)))
        } catch { }
    }
}

# Exit-code contract (see export_maps.py CLEAN_FAILURE_EXIT and the operating
# card): 0 = every step finished, 1 = a clean, DETERMINISTIC failure (a step
# threw or a check said no), which the caller must NOT retry.  A host-level
# crash (0xC0000409) never reaches this line -- the process dies and Windows
# reports its own code.  The result file is written first, so a driver can
# still read error_count either way.  (The template-surgery drivers live
# outside this repository.)
$res['error_count'] = $res.errors.Count
[System.IO.File]::WriteAllText($outPath, ($res | ConvertTo-Json -Depth 8),
    (New-Object System.Text.UTF8Encoding($false)))
Write-Output ("DONE errors=" + $res.error_count)
if ($res.error_count -gt 0) { exit 1 }
exit 0
