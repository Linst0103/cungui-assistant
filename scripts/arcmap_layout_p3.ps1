# ASCII-only ArcObjects channel for the P3 runtime map layout (10.8 host).
#
# Why a separate ArcObjects script is used here: the runtime
# figure needs three things arcpy cannot do -- rewrite the legend CARRIER layer
# renderer (the legend is a renderer-native property since P2, not an AddClass
# attachment), PLACE the legend frame on the range the caller hands in (size
# unchanged -- the caller derives it from the page, see "The frame is PLACED,
# not sized" below), and draw the two
# planning tables as graphic text + lines (ArcMap 10.8 has no layout table
# element).  All three are one Open / SaveAs pass.
#
# Read-only towards the input .mxd: only SaveAs writes, and it writes a NEW
# file.  MUST run under 32-bit powershell.exe (ArcObjects 10.x COM is 32-bit).
#
# Job fields:
#   mode      "layout" (or "selftest": check the symbol fingerprint function on
#             in-memory symbols and report the fingerprints; no .mxd, no data)
#   mxd       source .mxd (read-only)
#   saveAs    output .mxd (SaveAs(path, true, false): no thumbnail)
#   outDir    where ps_layout_result.json and ps_layout.txt are written
#   flags     subset of "KLFMT"
#               K  rewrite the carrier renderer + assert the source renderers
#               L  rebuild the carrier legend group and bind the legend item
#               F  legend formats (label size, patch, gaps)
#               M  legend frame geometry (place the frame at legend.box,
#                  with legend.columns columns)
#               T  draw the planning tables from planPath
#   legend    carrier, sources ["<layer>\u0001<v1>\u0002<v2>..."],
#             expectClasses [n,...], singles ["<layer>\u0001<label>"], field,
#             labelSize, patchW, patchH, vgap, hgap,
#             box [x,y,w,h] (the legend RANGE, page cm), columns (explicit)
#   planPath  optional plan JSON produced by arcmap_export_p3.py (tables)
#   fontName  table font, default Microsoft YaHei
#
# The frame is PLACED, not sized: the caller decides the range and the column
# count from the content box measured on the exported page, because nothing in
# the object model reports the drawn legend content (ILegend.QueryBounds echoes
# the box it is given; ILegendItem.Graphics is a synthetic single-column stack
# in points -- both verified on 10.8 host).  M therefore requires box and columns and throws without them.
#
# Derived-only reporting: entry labels are standard land-class names, which
# AGENTS.md allows to be recorded; no coordinate or attribute value is emitted.

param(
    [Parameter(Mandatory = $true)][string]$JobFile
)

$ErrorActionPreference = 'Stop'
$job = Get-Content -Raw -Encoding UTF8 $JobFile | ConvertFrom-Json
$outPath = Join-Path $job.outDir 'ps_layout_result.json'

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
using System.IO;
using System.Text;
using ESRI.ArcGIS;
using ESRI.ArcGIS.esriSystem;
using ESRI.ArcGIS.Carto;
using ESRI.ArcGIS.Display;
using ESRI.ArcGIS.Geodatabase;
using ESRI.ArcGIS.Geometry;

namespace LayoutTool
{
    public class Entry
    {
        public string Label;
        public string Code;
        public string Fp;
        public ISymbol Sym;
        public List<string> Members = new List<string>();
        public string Note = "";
        // why this entry ended up with this name: the class the members were
        // merged up to, its level, or the reason no single name could be found
        public string Category = "";
        public string Level = "";
        public string Why = "";
    }

    // Everything the entry naming needs, all of it derived from land-use code table by the
    // caller: class name -> code, name -> level, code -> name, and the codes that
    // make a class "construction land" (the merge for those may not go above the
    // 2nd level).
    public class Naming
    {
        public Hashtable CodeOf = new Hashtable();
        public Hashtable LevelOf = new Hashtable();
        public Hashtable NameOfCode = new Hashtable();
        public Hashtable ConsTops = new Hashtable();
        public Hashtable ConsExact = new Hashtable();
        public List<string> Unresolved = new List<string>();
        // values the source renderer has no class for: they are drawn in the
        // default symbol, which is the gap the user accepted (a 2020 class name
        // with no 2023 counterpart), not a naming problem.
        public List<string> NoRenderer = new List<string>();
    }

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
            string seen = "";
            foreach (esriLicenseProductCode c in codes)
            {
                esriLicenseStatus st = _ao.Initialize(c);
                seen += c.ToString() + "=" + st.ToString() + ";";
                if (st == esriLicenseStatus.esriLicenseCheckedOut) { ok = true; break; }
            }
            if (!ok) throw new Exception("no Desktop license: " + seen);
        }

        private static void L(string s) { _log.AppendLine(s); }

        private static string Ex(Exception e)
        {
            while (e is System.Reflection.TargetInvocationException
                   && e.InnerException != null) e = e.InnerException;
            return e.GetType().Name + ": " + e.Message.Replace("\r", " ").Replace("\n", " ");
        }

        // -------------------------------------------------------------- symbols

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
            // otherwise two visually different lines fingerprint alike and the
            // legend merges them into one entry.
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

        private static string Fp(ISymbol sym)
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
                return "other";
            }
            catch (Exception e) { return "ERR:" + Ex(e); }
        }

        private static ISymbol Clone(ISymbol s)
        {
            if (s == null) return null;
            try
            {
                IClone c = s as IClone;
                return (c == null) ? s : (ISymbol)c.Clone();
            }
            catch { return s; }
        }

        private static ISymbol MakeFill(int r, int g, int b)
        {
            ISimpleFillSymbol f = new SimpleFillSymbolClass();
            f.Style = esriSimpleFillStyle.esriSFSSolid;
            IRgbColor c = new RgbColorClass();
            c.Red = r; c.Green = g; c.Blue = b;
            f.Color = c;
            return (ISymbol)f;
        }

        // -------------------------------------------------------------- lookups

        private static ILayer FindLayer(IMap map, string name)
        {
            IEnumLayer e = map.get_Layers(null, true);
            e.Reset();
            ILayer l;
            while ((l = e.Next()) != null) if (l.Name == name) return l;
            return null;
        }

        private static IUniqueValueRenderer UvOf(ILayer l)
        {
            IGeoFeatureLayer g = l as IGeoFeatureLayer;
            if (g == null) return null;
            return g.Renderer as IUniqueValueRenderer;
        }

        private static IMapSurroundFrame FindLegendFrame(IPageLayout layout)
        {
            IGraphicsContainer gc = (IGraphicsContainer)layout;
            gc.Reset();
            IElement el = gc.Next();
            while (el != null)
            {
                IMapSurroundFrame msf = el as IMapSurroundFrame;
                if (msf != null)
                {
                    IMapSurround ms = null;
                    try { ms = msf.MapSurround; } catch { }
                    if (ms is ILegend) return msf;
                }
                el = gc.Next();
            }
            return null;
        }

        // ------------------------------------------------------------ naming
        //
        // The legend shows one entry per symbol fingerprint, but the entry name
        // is a CATEGORY name, not a list of member names: values that share a
        // symbol are merged up to the deepest class that covers all of them
        // (2023 land-use code table).  Two constraints come from the class
        // depth rules in the conversion-rules document (section 3.1):
        //
        //   * non-construction land may merge all the way up to a 1st-level
        //     class (two kinds of forest land become "forest land");
        //   * construction land may NOT: it may merge to a 2nd-level class at
        //     most, so a group that shares a 1st-level ancestor but not a
        //     2nd-level one stays split (two road classes are both
        //     transportation land and share one fill, but they are two entries).
        //
        // When no single name can be derived (a member has no class in
        // land-use code table, or the members share no ancestor class at all) the entry
        // falls back to the joined member names and is reported as unresolved --
        // the figure is still produced, the user decides.

        private static bool IsConstruction(string code, Naming nm)
        {
            if (code == null || code.Length < 2) return false;
            if (nm.ConsExact.ContainsKey(code)) return true;
            return nm.ConsTops.ContainsKey(code.Substring(0, 2));
        }

        // deepest prefix shared by every code that is itself a class, or null
        private static string CommonAncestor(List<string> codes, Naming nm)
        {
            string best = null;
            for (int len = 2; len <= 6; len += 2)
            {
                string p = null;
                bool all = true;
                for (int i = 0; i < codes.Count; i++)
                {
                    string c = codes[i];
                    if (c == null || c.Length < len) { all = false; break; }
                    if (p == null) p = c.Substring(0, len);
                    else if (c.Substring(0, len) != p) { all = false; break; }
                }
                if (!all) break;
                // a shared prefix that is not a class means there is no class at
                // that depth, and none deeper either
                if (!nm.NameOfCode.ContainsKey(p)) break;
                best = p;
            }
            return best;
        }

        private static Entry Split(Entry g, List<string> members)
        {
            Entry e = new Entry();
            e.Fp = g.Fp;
            e.Sym = g.Sym;
            e.Note = g.Note;
            e.Label = members[0];
            e.Members = new List<string>(members);
            return e;
        }

        private static void Unresolved(Naming nm, string label, string reason, List<string> members)
        {
            nm.Unresolved.Add(label + " reason=" + reason
                              + " members=" + string.Join("|", members.ToArray()));
        }

        private static void Named(Entry e, string category, Naming nm)
        {
            e.Label = category;
            e.Category = category;
            object lv = nm.LevelOf[category];
            e.Level = (lv == null) ? "" : (string)lv;
        }

        private static List<Entry> NameGroup(Entry g, Naming nm)
        {
            List<Entry> outl = new List<Entry>();
            List<string> ms = g.Members;
            if (ms.Count == 1)
            {
                Entry one = Split(g, ms);
                if (nm.CodeOf.ContainsKey(ms[0]))
                {
                    Named(one, ms[0], nm);
                }
                else
                {
                    one.Why = "no class in land-use code table";
                }
                outl.Add(one);
                return outl;
            }

            List<string> unknown = new List<string>();
            foreach (string m in ms)
            {
                if (!nm.CodeOf.ContainsKey(m)) unknown.Add(m);
            }
            if (unknown.Count > 0)
            {
                Entry e = Split(g, ms);
                e.Label = string.Join("\u3001", ms.ToArray());
                e.Why = "member without a class in land-use code table: " + string.Join("|", unknown.ToArray());
                Unresolved(nm, e.Label, "no-class", unknown);
                outl.Add(e);
                return outl;
            }

            List<string> codes = new List<string>();
            bool anyCons = false;
            foreach (string m in ms)
            {
                string c = (string)nm.CodeOf[m];
                codes.Add(c);
                if (IsConstruction(c, nm)) anyCons = true;
            }

            if (!anyCons)
            {
                string anc = CommonAncestor(codes, nm);
                if (anc == null)
                {
                    Entry e = Split(g, ms);
                    e.Label = string.Join("\u3001", ms.ToArray());
                    e.Why = "no common ancestor class";
                    Unresolved(nm, e.Label, "no-common-ancestor", ms);
                    outl.Add(e);
                    return outl;
                }
                Entry m1 = Split(g, ms);
                Named(m1, (string)nm.NameOfCode[anc], nm);
                outl.Add(m1);
                return outl;
            }

            // construction land is in the group: split by 2nd-level ancestor
            // first, so no entry can be named after a 1st-level class.  A member
            // that IS a 1st-level class is its own group (it cannot be merged
            // with anything without naming it after a 1st-level class).
            List<string> keys = new List<string>();
            Hashtable byKey = new Hashtable();
            foreach (string m in ms)
            {
                string c = (string)nm.CodeOf[m];
                string k = (c.Length >= 4) ? c.Substring(0, 4) : c;
                if (!byKey.ContainsKey(k))
                {
                    byKey[k] = new List<string>();
                    keys.Add(k);
                }
                ((List<string>)byKey[k]).Add(m);
            }
            foreach (string k in keys)
            {
                List<string> sub = (List<string>)byKey[k];
                if (sub.Count == 1)
                {
                    Entry s = Split(g, sub);
                    Named(s, sub[0], nm);
                    outl.Add(s);
                    continue;
                }
                List<string> subCodes = new List<string>();
                foreach (string m in sub) subCodes.Add((string)nm.CodeOf[m]);
                string anc = CommonAncestor(subCodes, nm);
                if (anc == null)
                {
                    Entry s = Split(g, sub);
                    s.Label = string.Join("\u3001", sub.ToArray());
                    s.Why = "no common ancestor class within the 2nd level";
                    Unresolved(nm, s.Label, "no-common-ancestor-2nd-level", sub);
                    outl.Add(s);
                    continue;
                }
                Entry s2 = Split(g, sub);
                Named(s2, (string)nm.NameOfCode[anc], nm);
                outl.Add(s2);
            }
            return outl;
        }

        // -------------------------------------------------------- entry assembly

        // sources: one string per source layer, fields separated by \u0001
        //   layer \u0001 v1 \u0002 v2 ...      (values come from the real data)
        private static List<Entry> BuildEntries(IMap map, string[] sources,
                                                int[] expectClasses, List<string> sourceReport,
                                                Naming nm)
        {
            List<Entry> list = new List<Entry>();
            Hashtable byFp = new Hashtable();
            List<string> order = new List<string>();
            for (int si = 0; si < sources.Length; si++)
            {
                string[] parts = sources[si].Split(new char[] { (char)1 });
                string lname = parts[0];
                ILayer lyr = FindLayer(map, lname);
                if (lyr == null) { L("source layer missing: " + lname); continue; }
                IUniqueValueRenderer uv = UvOf(lyr);
                if (uv == null) { L("source layer has no unique renderer: " + lname); continue; }
                string field = uv.FieldCount > 0 ? uv.get_Field(0) : "?";
                int classes = uv.ValueCount;
                int expect = (expectClasses != null && si < expectClasses.Length)
                             ? expectClasses[si] : -1;
                Hashtable symOf = new Hashtable();
                Hashtable labOf = new Hashtable();
                for (int i = 0; i < uv.ValueCount; i++)
                {
                    string v;
                    try { v = uv.get_Value(i).Trim(); } catch { continue; }
                    ISymbol sy = null;
                    string lb = "";
                    try { sy = uv.get_Symbol(v); } catch { }
                    try { lb = uv.get_Label(v); } catch { }
                    if (lb == null) lb = "";
                    lb = lb.Trim();
                    if (lb.Length == 0) lb = v;
                    symOf[v] = sy;
                    labOf[v] = lb;
                }
                string[] vals = parts.Length > 1
                    ? parts[1].Split(new char[] { (char)2 }) : new string[0];
                int miss = 0;
                StringBuilder missNames = new StringBuilder();
                foreach (string raw in vals)
                {
                    string v = raw.Trim();
                    if (v.Length == 0) continue;
                    ISymbol sy;
                    string lb;
                    if (symOf.ContainsKey(v))
                    {
                        sy = (ISymbol)symOf[v];
                        lb = (string)labOf[v];
                    }
                    else
                    {
                        sy = uv.DefaultSymbol;
                        lb = v;
                        miss++;
                        missNames.Append(missNames.Length == 0 ? "" : "|").Append(v);
                        if (!nm.NoRenderer.Contains(v)) nm.NoRenderer.Add(v);
                    }
                    string fp = Fp(sy);
                    if (!byFp.ContainsKey(fp))
                    {
                        Entry e = new Entry();
                        e.Fp = fp;
                        e.Sym = Clone(sy);
                        e.Note = symOf.ContainsKey(v) ? "" : "default-symbol (no class in the renderer)";
                        e.Members.Add(lb);
                        byFp[fp] = e;
                        order.Add(fp);
                    }
                    else
                    {
                        Entry e = (Entry)byFp[fp];
                        if (!e.Members.Contains(lb)) e.Members.Add(lb);
                    }
                }
                string rep = string.Format(
                    "source={0} field={1} renderer_classes={2} expect={3} classes_match={4} data_values={5} unmatched={6} unmatched_names={7}",
                    lname, field, classes, expect, (expect < 0 || classes == expect) ? "true" : "false",
                    vals.Length, miss, missNames.Length == 0 ? "-" : missNames.ToString());
                L(rep);
                sourceReport.Add(rep);
            }
            foreach (string fp in order)
            {
                Entry e = (Entry)byFp[fp];
                // one symbol may produce MORE than one entry: values that share a
                // symbol but may not be merged into one name are split apart here
                // (see NameGroup).
                foreach (Entry x in NameGroup(e, nm)) list.Add(x);
            }
            return list;
        }

        private static List<Entry> BuildSingleEntries(IMap map, string[] specs,
                                                      Hashtable byFp, List<Entry> list)
        {
            foreach (string spec in specs)
            {
                string[] parts = spec.Split(new char[] { (char)1 });
                ILayer lyr = FindLayer(map, parts[0]);
                if (lyr == null) { L("single layer missing: " + parts[0]); continue; }
                ISymbol sy = null;
                IGeoFeatureLayer g = lyr as IGeoFeatureLayer;
                if (g != null)
                {
                    ISimpleRenderer sr = g.Renderer as ISimpleRenderer;
                    if (sr != null) sy = sr.Symbol;
                }
                if (sy == null && lyr is ILegendInfo)
                {
                    ILegendInfo li = (ILegendInfo)lyr;
                    if (li.LegendGroupCount > 0 && li.get_LegendGroup(0).ClassCount > 0)
                        sy = li.get_LegendGroup(0).get_Class(0).Symbol;
                }
                string fp = Fp(sy);
                string lab = parts.Length > 1 ? parts[1] : parts[0];
                if (byFp.ContainsKey(fp)) { L("single deduped into existing: " + lab); continue; }
                Entry e = new Entry();
                e.Fp = fp;
                e.Sym = Clone(sy);
                e.Label = lab;
                e.Members.Add(lab);
                byFp[fp] = e;
                list.Add(e);
            }
            return list;
        }

        // -------------------------------------------------------------- selftest

        // The fingerprint decides whether two symbols become one legend entry,
        // so a branch that silently drops a property (the angle of a hatch, the
        // dash template of a cartographic line) merges two visibly different
        // entries into one -- with no error anywhere.  This builds the symbols
        // in memory and returns their fingerprints; no .mxd, no data.
        public static string Selftest(string outDir)
        {
            InitLicense();
            _log = new StringBuilder();
            List<string> names = new List<string>();
            List<string> fps = new List<string>();
            string err = "";
            bool templateSet = false;
            string colorAfterSet = "", colorAfterLine = "";
            try
            {
                IRgbColor blue = Rgb(0, 52, 156);
                IRgbColor green = Rgb(85, 255, 0);
                IRgbColor red = Rgb(255, 0, 0);

                ICartographicLineSymbol thin = new CartographicLineSymbolClass();
                thin.Width = 0.5;
                thin.Color = blue;
                ICartographicLineSymbol thick = new CartographicLineSymbolClass();
                thick.Width = 1.0;
                thick.Color = blue;
                ICartographicLineSymbol greenLine = new CartographicLineSymbolClass();
                greenLine.Width = 0.5;
                greenLine.Color = green;

                // A line fill carries its own Color AND a LineSymbol.  Record
                // what each of them reads back as, so the fingerprint's two
                // colour slots are not mistaken for two independent settings.
                ILineFillSymbol probe = new LineFillSymbolClass();
                probe.Color = green;
                colorAfterSet = C(probe.Color);
                probe.LineSymbol = thin;
                colorAfterLine = C(probe.Color);

                Add(names, fps, "linefill_45_5_line0.5_blue", MakeLineFill(green, 45, 5, thin));
                Add(names, fps, "linefill_30_5_line0.5_blue", MakeLineFill(green, 30, 5, thin));
                Add(names, fps, "linefill_45_10_line0.5_blue", MakeLineFill(green, 45, 10, thin));
                Add(names, fps, "linefill_45_5_line0.5_green", MakeLineFill(green, 45, 5, greenLine));
                Add(names, fps, "linefill_45_5_line1.0_blue", MakeLineFill(green, 45, 5, thick));

                ICartographicLineSymbol dash = new CartographicLineSymbolClass();
                dash.Width = 4;
                dash.Color = red;
                try
                {
                    ILineProperties lp = dash as ILineProperties;
                    ITemplate t = new TemplateClass();
                    t.AddPatternElement(8, 0);
                    t.AddPatternElement(3, 0);
                    lp.Template = t;
                    templateSet = (lp.Template != null);
                }
                catch (Exception e) { err = "template: " + Ex(e); }
                ICartographicLineSymbol solid = new CartographicLineSymbolClass();
                solid.Width = 4;
                solid.Color = red;
                Add(names, fps, "carto_dashed", dash);
                Add(names, fps, "carto_solid", solid);

                ISimpleLineSymbol simple = new SimpleLineSymbolClass();
                simple.Width = 4;
                simple.Color = red;
                simple.Style = esriSimpleLineStyle.esriSLSSolid;
                Add(names, fps, "simpleline", simple);

                ISimpleFillSymbol fill = new SimpleFillSymbolClass();
                fill.Style = esriSimpleFillStyle.esriSFSSolid;
                fill.Color = Rgb(225, 225, 225);
                ISimpleLineSymbol outline = new SimpleLineSymbolClass();
                outline.Width = 0.4;
                outline.Color = Rgb(110, 110, 110);
                fill.Outline = outline;
                Add(names, fps, "simplefill", fill);

                IMarkerFillSymbol mk = new MarkerFillSymbolClass();
                mk.Color = blue;
                mk.GridAngle = 0;
                ISimpleMarkerSymbol dot4 = new SimpleMarkerSymbolClass();
                dot4.Size = 4;
                dot4.Color = blue;
                mk.MarkerSymbol = dot4;
                Add(names, fps, "markerfill_z4", mk);
                IMarkerFillSymbol mk6 = new MarkerFillSymbolClass();
                mk6.Color = blue;
                mk6.GridAngle = 0;
                ISimpleMarkerSymbol dot6 = new SimpleMarkerSymbolClass();
                dot6.Size = 6;
                dot6.Color = blue;
                mk6.MarkerSymbol = dot6;
                Add(names, fps, "markerfill_z6", mk6);

                IDotDensityFillSymbol dd = new DotDensityFillSymbolClass();
                dd.Color = blue;
                dd.DotSize = 2;
                Add(names, fps, "dotdensity_z2", dd);
                IDotDensityFillSymbol dd4 = new DotDensityFillSymbolClass();
                dd4.Color = blue;
                dd4.DotSize = 4;
                Add(names, fps, "dotdensity_z4", dd4);
            }
            catch (Exception e) { err = err.Length > 0 ? err : Ex(e); }

            string outJson = "{\"error\":" + J(err)
                           + ",\"templateSet\":" + (templateSet ? "true" : "false")
                           + ",\"colorAfterSet\":" + J(colorAfterSet)
                           + ",\"colorAfterLine\":" + J(colorAfterLine)
                           + ",\"names\":" + Arr(names)
                           + ",\"fps\":" + Arr(fps) + "}";
            System.IO.File.WriteAllText(System.IO.Path.Combine(outDir, "ps_selftest.txt"),
                                        _log.ToString(), new UTF8Encoding(false));
            try { _ao.Shutdown(); } catch { }
            return outJson;
        }

        private static IRgbColor Rgb(int r, int g, int b)
        {
            IRgbColor c = new RgbColorClass();
            c.Red = r; c.Green = g; c.Blue = b;
            return c;
        }

        private static ISymbol MakeLineFill(IColor color, double angle, double separation,
                                            ILineSymbol lineSym)
        {
            ILineFillSymbol lf = new LineFillSymbolClass();
            lf.Color = color;
            lf.Angle = angle;
            lf.Separation = separation;
            lf.Offset = 0;
            lf.LineSymbol = lineSym;
            return (ISymbol)lf;
        }

        // The interop does not declare the symbol interfaces as deriving from
        // ISymbol, so the cast is explicit; every ArcObjects symbol implements
        // ISymbol at runtime.
        private static void Add(List<string> names, List<string> fps, string name, object sym)
        {
            names.Add(name);
            fps.Add(Fp((ISymbol)sym));
        }

        // ---------------------------------------------------------------- layout

        public static string Layout(string mxd, string saveAs, string outDir, string flags,
                                    object legendIn, string[] textSpecs, string[] lineSpecs,
                                    string fontName)
        {
            InitLicense();
            _log = new StringBuilder();
            bool doK = flags.IndexOf('K') >= 0;
            bool doL = flags.IndexOf('L') >= 0;
            bool doF = flags.IndexOf('F') >= 0;
            bool doM = flags.IndexOf('M') >= 0;
            bool doT = flags.IndexOf('T') >= 0;

            string carrierName = null;
            string carrierField = "LEG_LABEL";
            string[] srcSpecs = new string[0];
            string[] singleSpecs = new string[0];
            int[] expectClasses = new int[0];
            double labelSize = 9.5, patchW = 40, patchH = 20, vgap = 6, hgap = 8;
            int columnsIn = 0;
            int rowsPerColIn = 11;
            int maxColumnsIn = 3;
            bool boxGiven = false;
            double bx = 0, by = 0, bw = 0, bh = 0;
            Naming nm = new Naming();
            if (legendIn != null)
            {
                Hashtable j = (Hashtable)legendIn;
                if (j.ContainsKey("carrier")) carrierName = (string)j["carrier"];
                if (j.ContainsKey("sources")) srcSpecs = (string[])j["sources"];
                if (j.ContainsKey("singles")) singleSpecs = (string[])j["singles"];
                if (j.ContainsKey("expectClasses")) expectClasses = (int[])j["expectClasses"];
                if (j.ContainsKey("field")) carrierField = (string)j["field"];
                if (j.ContainsKey("labelSize")) labelSize = Convert.ToDouble(j["labelSize"], _inv);
                if (j.ContainsKey("patchW")) patchW = Convert.ToDouble(j["patchW"], _inv);
                if (j.ContainsKey("patchH")) patchH = Convert.ToDouble(j["patchH"], _inv);
                if (j.ContainsKey("vgap")) vgap = Convert.ToDouble(j["vgap"], _inv);
                if (j.ContainsKey("hgap")) hgap = Convert.ToDouble(j["hgap"], _inv);
                if (j.ContainsKey("columns")) columnsIn = Convert.ToInt32(j["columns"], _inv);
                if (j.ContainsKey("rowsPerCol")) rowsPerColIn = Convert.ToInt32(j["rowsPerCol"], _inv);
                if (j.ContainsKey("maxColumns")) maxColumnsIn = Convert.ToInt32(j["maxColumns"], _inv);
                if (j.ContainsKey("box"))
                {
                    double[] b = (double[])j["box"];
                    bx = b[0]; by = b[1]; bw = b[2]; bh = b[3];
                    boxGiven = true;
                }
                // the naming table: parallel arrays straight from land-use code table
                if (j.ContainsKey("mergeNames"))
                {
                    string[] mn = (string[])j["mergeNames"];
                    string[] mc = (string[])j["mergeCodes"];
                    string[] ml = (string[])j["mergeLevels"];
                    for (int i = 0; i < mn.Length; i++)
                    {
                        nm.CodeOf[mn[i]] = (i < mc.Length) ? mc[i] : null;
                        nm.LevelOf[mn[i]] = (i < ml.Length) ? ml[i] : "";
                        if (i < mc.Length) nm.NameOfCode[mc[i]] = mn[i];
                    }
                    if (j.ContainsKey("constructionTops"))
                        foreach (string t in (string[])j["constructionTops"]) nm.ConsTops[t] = true;
                    if (j.ContainsKey("constructionExact"))
                        foreach (string t in (string[])j["constructionExact"]) nm.ConsExact[t] = true;
                }
            }

            IMapDocument doc = new MapDocumentClass();
            int nText = 0, nLine = 0, classesAfter = -1, itemsAfter = -1;
            string frameAfter = "-";
            List<string> entryLabels = new List<string>();
            List<string> entryDetail = new List<string>();
            List<string> sourceReport = new List<string>();
            int columnsUsed = 0;
            double widthUsed = 0;
            try
            {
                doc.Open(mxd, "");
                IMap map = doc.ActiveView.FocusMap;
                IPageLayout layout = doc.PageLayout;
                IMapSurroundFrame frame = FindLegendFrame(layout);
                ILegend leg = (frame == null) ? null : (ILegend)frame.MapSurround;
                ILayer carrier = null;
                if (carrierName != null && carrierName.Length > 0)
                {
                    carrier = FindLayer(map, carrierName);
                    if (carrier == null) throw new Exception("carrier layer not found: " + carrierName);
                }

                List<Entry> entries = new List<Entry>();
                if ((doK || doL) && carrier != null)
                {
                    if (nm.CodeOf.Count == 0)
                        throw new Exception("legend.mergeRule is required: the entry names "
                                            + "are resolved against land-use code table");
                    entries = BuildEntries(map, srcSpecs, expectClasses, sourceReport, nm);
                    Hashtable fpSet = new Hashtable();
                    foreach (Entry e in entries) fpSet[e.Fp] = e;
                    entries = BuildSingleEntries(map, singleSpecs, fpSet, entries);
                    L("entries=" + entries.Count);
                    for (int i = 0; i < entries.Count; i++)
                    {
                        Entry e = entries[i];
                        e.Code = "C" + (i + 1).ToString("00", _inv);
                        entryLabels.Add(e.Label);
                        entryDetail.Add(string.Format(
                            "label={0} category={1} level={2} members={3} fp={4} note={5} why={6}",
                            e.Label, e.Category, e.Level,
                            string.Join("|", e.Members.ToArray()), e.Fp, e.Note, e.Why));
                        L(string.Format(
                            "   {0,2}. code={1} label=[{2}] category=[{3}]({4}) members=[{5}] fp={6} {7}{8}",
                            i + 1, e.Code, e.Label, e.Category, e.Level,
                            string.Join("|", e.Members.ToArray()), e.Fp, e.Note,
                            e.Why.Length == 0 ? "" : " why=" + e.Why));
                    }
                    L("unresolved groups: " + nm.Unresolved.Count);
                    foreach (string u in nm.Unresolved) L("   unresolved: " + u);
                    L("values with no class in the renderer (drawn default): "
                      + nm.NoRenderer.Count);
                    foreach (string u in nm.NoRenderer) L("   default-symbol: " + u);
                }

                if (doK && carrier != null)
                {
                    IFeatureLayer fl = carrier as IFeatureLayer;
                    if (fl != null && fl.FeatureClass != null
                        && fl.FeatureClass.Fields.FindField(carrierField) < 0)
                        throw new Exception("carrier FC has no field: " + carrierField);
                    IUniqueValueRenderer nr = new UniqueValueRendererClass();
                    nr.FieldCount = 1;
                    nr.set_Field(0, carrierField);
                    nr.DefaultSymbol = MakeFill(225, 225, 225);
                    foreach (Entry e in entries)
                    {
                        nr.AddValue(e.Code, carrierField, Clone(e.Sym));
                        try { nr.set_Label(e.Code, e.Label); }
                        catch (Exception ex) { L("set_Label ERR " + Ex(ex)); }
                    }
                    ((IGeoFeatureLayer)carrier).Renderer = (IFeatureRenderer)nr;
                    L("carrier renderer: field=" + carrierField + " classes=" + nr.ValueCount);
                }

                if (doL && leg != null && carrier != null)
                {
                    ILegendGroup grp = ((ILegendInfo)carrier).get_LegendGroup(0);
                    grp.ClearClasses();
                    try { grp.Heading = ""; } catch { }
                    try { grp.Visible = true; } catch { }
                    Type lcT = Type.GetTypeFromProgID("esriCarto.LegendClass");
                    if (lcT == null) throw new Exception("esriCarto.LegendClass absent");
                    foreach (Entry e in entries)
                    {
                        ILegendClass lc = (ILegendClass)Activator.CreateInstance(lcT);
                        lc.Label = e.Label;
                        if (e.Sym != null) lc.Symbol = Clone(e.Sym);
                        grp.AddClass(lc);
                    }
                    L("carrier group classes=" + grp.ClassCount);

                    while (leg.ItemCount > 1) leg.RemoveItem(leg.ItemCount - 1);
                    if (leg.ItemCount == 0) throw new Exception("legend has no item to bind");
                    ILegendItem item = leg.get_Item(0) as ILegendItem;
                    item.Layer = carrier;
                    item.ShowHeading = false;
                    item.ShowLayerName = false;
                    item.ShowLabels = true;
                    item.KeepTogether = false;
                    leg.AutoAdd = false;
                    L("legend item bound to carrier");
                }

                // Place the frame at the caller's box. When columnsIn <= 0,
                // compute column count deterministically from entries.Count
                // using caller-supplied rowsPerColIn and maxColumnsIn.
                if (doM)
                {
                    if (leg == null) throw new Exception("M: legend frame not found");
                    if (!boxGiven) throw new Exception("M: legend.box is required");
                    int targetCols = columnsIn;
                    if (targetCols <= 0)
                    {
                        if (rowsPerColIn <= 0) throw new Exception("M: legend.rowsPerCol must be > 0");
                        if (maxColumnsIn <= 0) maxColumnsIn = 3;
                        int nEnt = entries.Count;
                        if (nEnt <= 0) throw new Exception("M: auto columns requires entries.Count > 0");
                        targetCols = (nEnt + rowsPerColIn - 1) / rowsPerColIn;
                        if (targetCols < 1) targetCols = 1;
                        if (targetCols > maxColumnsIn) targetCols = maxColumnsIn;
                        L(string.Format(_inv,
                            "auto columns: entries={0} rowsPerCol={1} maxColumns={2} -> columns={3}",
                            nEnt, rowsPerColIn, maxColumnsIn, targetCols));
                    }
                    ILegend3 l3 = leg as ILegend3;
                    if (l3 != null)
                    {
                        try { l3.AutoColumns = false; } catch (Exception e) { L("autoColumns ERR " + Ex(e)); }
                        try { L("legend3: autoColumns=" + l3.AutoColumns + " autoFit=" + l3.AutoFit); }
                        catch { }
                    }
                    columnsUsed = targetCols;
                    widthUsed = bw;
                    L(string.Format(_inv,
                        "place box: x={0:0.###} y={1:0.###} w={2:0.###} h={3:0.###} columns={4} entries={5}",
                        bx, by, bw, bh, columnsUsed, entries.Count));
                }

                if (doL && leg != null)
                {
                    ILegendItem item = leg.get_Item(0) as ILegendItem;
                    item.Columns = (short)(columnsUsed > 0 ? columnsUsed : item.Columns);
                    L("item columns=" + item.Columns);
                }

                if (doF && leg != null)
                {
                    ILegendItem item = leg.get_Item(0) as ILegendItem;
                    Type cfT = Type.GetTypeFromProgID("esriCarto.LegendClassFormat");
                    if (cfT != null && item != null)
                    {
                        ILegendClassFormat cf = (ILegendClassFormat)Activator.CreateInstance(cfT);
                        ITextSymbol ts = null;
                        try { ts = (ITextSymbol)((IClone)item.LegendClassFormat.LabelSymbol).Clone(); }
                        catch { }
                        if (ts != null)
                        {
                            ts.Size = labelSize;
                            cf.LabelSymbol = ts;
                            cf.DescriptionSymbol = ts;
                        }
                        cf.PatchHeight = patchH;
                        cf.PatchWidth = patchW;
                        item.LegendClassFormat = cf;
                    }
                    ILegendFormat fmt = leg.Format;
                    fmt.ShowTitle = false;
                    fmt.DefaultPatchHeight = patchH;
                    fmt.DefaultPatchWidth = patchW;
                    fmt.VerticalPatchGap = vgap;
                    fmt.VerticalItemGap = vgap;
                    fmt.HorizontalPatchGap = hgap;
                    fmt.TextGap = hgap;
                    fmt.GroupGap = vgap;
                    fmt.HeadingGap = vgap;
                    fmt.LayerNameGap = vgap;
                    fmt.TitleGap = 0;
                    leg.Format = fmt;
                    L(string.Format("legend format: label={0} patch={1}x{2} vgap={3} hgap={4}",
                        labelSize, patchW, patchH, vgap, hgap));
                }

                if (doM && frame != null)
                {
                    IEnvelope ng = new EnvelopeClass();
                    ng.PutCoords(bx, by, bx + bw, by + bh);
                    ((IElement)frame).Geometry = ng;
                    L(string.Format("legend frame: x={0} y={1} w={2} h={3}", bx, by, bw, bh));
                }

                if (leg != null)
                {
                    leg.Refresh();
                    L("refreshed");
                }

                if (doT && textSpecs != null)
                {
                    IGraphicsContainer gc = (IGraphicsContainer)layout;
                    IActiveView av = (IActiveView)layout;
                    IDisplay disp = av.ScreenDisplay;
                    if (string.IsNullOrEmpty(fontName)) fontName = "Microsoft YaHei";
                    foreach (string spec in textSpecs)
                    {
                        string[] p = spec.Split(new char[] { (char)1 });
                        ITextElement te = new TextElementClass();
                        te.Text = p[1];
                        ITextSymbol ts = new TextSymbolClass();
                        stdole.IFontDisp fnt = (stdole.IFontDisp)ts.Font;
                        fnt.Name = fontName;
                        // sizePt arrives as a string such as "7.5": the font
                        // takes an int, the text symbol keeps the exact size.
                        fnt.Size = (int)Math.Round(Convert.ToDouble(p[4], _inv));
                        fnt.Bold = Convert.ToBoolean(p[7]);
                        ts.Font = fnt;
                        ts.Size = Convert.ToDouble(p[4], _inv);
                        ts.HorizontalAlignment = (esriTextHorizontalAlignment)Convert.ToInt32(p[5]);
                        ts.VerticalAlignment = (esriTextVerticalAlignment)Convert.ToInt32(p[6]);
                        IRgbColor black = new RgbColorClass();
                        black.Red = 0; black.Green = 0; black.Blue = 0;
                        ts.Color = black;
                        te.Symbol = ts;
                        IElement el = (IElement)te;
                        IPoint pt = new PointClass();
                        pt.PutCoords(Convert.ToDouble(p[2], _inv), Convert.ToDouble(p[3], _inv));
                        el.Geometry = pt;
                        IElementProperties ep = (IElementProperties)el;
                        if (ep != null) ep.Name = p[0];
                        gc.AddElement(el, 0);
                        nText++;
                    }
                    Dictionary<string, ILineSymbol> symCache = new Dictionary<string, ILineSymbol>();
                    foreach (string spec in lineSpecs)
                    {
                        string[] p = spec.Split(new char[] { (char)1 });
                        IPoint p1 = new PointClass();
                        p1.PutCoords(Convert.ToDouble(p[0], _inv), Convert.ToDouble(p[1], _inv));
                        IPoint p2 = new PointClass();
                        p2.PutCoords(Convert.ToDouble(p[2], _inv), Convert.ToDouble(p[3], _inv));
                        IPolyline pline = new PolylineClass();
                        pline.FromPoint = p1;
                        pline.ToPoint = p2;
                        string key = p[4];
                        ILineSymbol sym;
                        if (!symCache.TryGetValue(key, out sym))
                        {
                            ISimpleLineSymbol sl = new SimpleLineSymbolClass();
                            IRgbColor black = new RgbColorClass();
                            black.Red = 0; black.Green = 0; black.Blue = 0;
                            sl.Color = black;
                            sl.Width = Convert.ToDouble(p[4], _inv);
                            sl.Style = esriSimpleLineStyle.esriSLSSolid;
                            sym = (ILineSymbol)sl;
                            symCache[key] = sym;
                        }
                        ILineElement le = new LineElementClass();
                        le.Symbol = sym;
                        IElement el = (IElement)le;
                        el.Geometry = pline;
                        IElementProperties ep = (IElementProperties)el;
                        if (ep != null) ep.Name = p[5];
                        gc.AddElement(el, 0);
                        nLine++;
                    }
                    av.PartialRefresh(esriViewDrawPhase.esriViewGraphics, null, null);
                    L("tables added: texts=" + nText + " lines=" + nLine);
                }

                if (frame != null)
                {
                    IEnvelope gnow = ((IElement)frame).Geometry.Envelope;
                    frameAfter = string.Format("{0:0.###},{1:0.###},{2:0.###},{3:0.###}",
                                               gnow.XMin, gnow.YMin, gnow.Width, gnow.Height);
                }

                // Store ABSOLUTE data-source paths (the runtime copies the .mxd
                // to the delivery directory).  The property is not compile
                // visible on IMapDocument here, so set it via reflection.
                try
                {
                    System.Reflection.PropertyInfo rp =
                        typeof(IMapDocument).GetProperty("RelativePaths");
                    if (rp != null && rp.CanWrite)
                    {
                        rp.SetValue(doc, false, null);
                        L("relative paths set via reflection");
                    }
                    else L("RelativePaths property absent on IMapDocument");
                }
                catch (Exception e) { L("RelativePaths ERR " + Ex(e)); }

                doc.SaveAs(saveAs, true, false);
                L("saved: " + saveAs);
            }
            finally
            {
                try { doc.Close(); } catch { }
            }

            // reopen: does everything survive a round trip?
            try
            {
                IMapDocument d2 = new MapDocumentClass();
                try
                {
                    d2.Open(saveAs, "");
                    IMapSurroundFrame f2 = FindLegendFrame(d2.PageLayout);
                    ILegend l2 = (ILegend)f2.MapSurround;
                    itemsAfter = l2.ItemCount;
                    if (itemsAfter > 0)
                    {
                        ILegendItem it2 = l2.get_Item(0) as ILegendItem;
                        if (it2.Layer != null)
                        {
                            classesAfter = ((ILegendInfo)it2.Layer).get_LegendGroup(0).ClassCount;
                            L("reopen: carrier=[" + it2.Layer.Name + "] classes=" + classesAfter);
                        }
                    }
                    IEnvelope gg = ((IElement)f2).Geometry.Envelope;
                    L(string.Format("reopen: items={0} frame={1:0.###},{2:0.###},{3:0.###},{4:0.###}",
                                    itemsAfter, gg.XMin, gg.YMin, gg.Width, gg.Height));
                }
                finally { try { d2.Close(); } catch { } }
            }
            catch (Exception e) { L("reopen ERR " + Ex(e)); }

            StringBuilder entriesJson = new StringBuilder("[");
            for (int i = 0; i < entryLabels.Count; i++)
                entriesJson.Append(i == 0 ? "" : ",").Append(J(entryLabels[i]));
            entriesJson.Append("]");
            StringBuilder detailJson = new StringBuilder("[");
            for (int i = 0; i < entryDetail.Count; i++)
                detailJson.Append(i == 0 ? "" : ",").Append(J(entryDetail[i]));
            detailJson.Append("]");
            StringBuilder srcJson = new StringBuilder("[");
            for (int i = 0; i < sourceReport.Count; i++)
                srcJson.Append(i == 0 ? "" : ",").Append(J(sourceReport[i]));
            srcJson.Append("]");
            string outJson = string.Format(
                "{{\"entries\":{0},\"entryCount\":{1},\"columns\":{2},\"frameWidthCm\":{3:0.###},\"frame\":{4},\"addedText\":{5},\"addedLines\":{6},\"reopenClasses\":{7},\"reopenItems\":{8},\"sources\":{9},\"entryDetail\":{10},\"unresolved\":{11},\"valuesWithoutClass\":{12}}}",
                entriesJson.ToString(), entryLabels.Count, columnsUsed,
                Math.Round(widthUsed, 4),
                J(frameAfter), nText, nLine, classesAfter, itemsAfter, srcJson.ToString(),
                detailJson.ToString(), Arr(nm.Unresolved), Arr(nm.NoRenderer));

            // System.IO.Path, not ESRI.ArcGIS.Geometry.Path
            File.WriteAllText(System.IO.Path.Combine(outDir, "ps_layout.txt"),
                              _log.ToString(), new UTF8Encoding(false));
            try { _ao.Shutdown(); } catch { }
            return outJson;
        }

        private static string J(string s)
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

        private static string Arr(List<string> xs)
        {
            StringBuilder b = new StringBuilder("[");
            for (int i = 0; i < xs.Count; i++)
                b.Append(i == 0 ? "" : ",").Append(J(xs[i]));
            return b.Append("]").ToString();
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
        if ($v -is [System.Collections.IDictionary]) { foreach ($k in $v.Keys) { $rec[$k] = $v[$k] } }
        elseif ($null -ne $v) { $rec['value'] = "$v" }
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

function Join($arr, $sep) {
    if ($null -eq $arr) { return @() }
    $out = @()
    foreach ($x in $arr) { $out += ([string]$x) }
    return $out
}

Step 'compile' {
    Add-Type -TypeDefinition $src -ReferencedAssemblies $refs.ToArray() -ErrorAction Stop
    @{ compiled = $true; refs = $refs.Count }
}

Step 'run' {
    if ($job.mode -eq 'selftest') {
        $msg = [LayoutTool.Runner]::Selftest([string]$job.outDir)
        $script:res.result = ($msg | ConvertFrom-Json)
        return @{ selftest = 'done' }
    }
    if ($job.mode -ne 'layout') { throw ("unknown mode: " + $job.mode) }

    $leg = $null
    if ($null -ne $job.legend) {
        $srcs = @()
        foreach ($s in $job.legend.sources) {
            $vals = Join $s.values ([string][char]2)
            if ($vals.Count -eq 0) { $srcs += [string]$s.layer }
            else { $srcs += ([string]$s.layer + [char]1 + ($vals -join [char]2)) }
        }
        $sng = @()
        if ($null -ne $job.legend.singles) {
            foreach ($s in $job.legend.singles) {
                $sng += ([string]$s.layer + [char]1 + [string]$s.label)
            }
        }
        $exp = @()
        if ($null -ne $job.legend.expectClasses) {
            foreach ($n in $job.legend.expectClasses) { $exp += [int]$n }
        }
        $box = $null
        if ($null -ne $job.legend.box) { $box = @($job.legend.box | ForEach-Object { [double]$_ }) }
        $leg = @{
            carrier = [string]$job.legend.carrier
            sources = [string[]]$srcs
            singles = [string[]]$sng
            expectClasses = [int[]]$exp
            field = [string]$job.legend.field
            labelSize = [double]$job.legend.labelSize
            patchW = [double]$job.legend.patchW
            patchH = [double]$job.legend.patchH
            vgap = [double]$job.legend.vgap
            hgap = [double]$job.legend.hgap
            columns = [int]$job.legend.columns
        }
        if ($null -ne $box) { $leg['box'] = [double[]]$box }
        if ($null -ne $job.legend.rowsPerCol) { $leg['rowsPerCol'] = [int]$job.legend.rowsPerCol }
        if ($null -ne $job.legend.maxColumns) { $leg['maxColumns'] = [int]$job.legend.maxColumns }
        if ($null -ne $job.legend.mergeRule) {
            $mr = $job.legend.mergeRule
            $leg['mergeNames'] = [string[]]@($mr.names)
            $leg['mergeCodes'] = [string[]]@($mr.codes)
            $leg['mergeLevels'] = [string[]]@($mr.levels)
            $leg['constructionTops'] = [string[]]@($mr.constructionTops)
            $leg['constructionExact'] = [string[]]@($mr.constructionExact)
        }
    }

    $texts = @()
    $lines = @()
    if ($null -ne $job.planPath -and ([string]$job.planPath).Length -gt 0) {
        $plan = Get-Content -Raw -Encoding UTF8 ([string]$job.planPath) | ConvertFrom-Json
        foreach ($t in $plan.texts) {
            $texts += (@([string]$t.name, [string]$t.s, [string]$t.x, [string]$t.y,
                         [string]$t.sizePt, [string]$t.hAlign, [string]$t.vAlign,
                         [string]$t.bold) -join [char]1)
        }
        foreach ($l in $plan.lines) {
            $lines += (@([string]$l[0], [string]$l[1], [string]$l[2], [string]$l[3],
                         [string]$l[4], [string]$l[5]) -join [char]1)
        }
    }

    $msg = [LayoutTool.Runner]::Layout([string]$job.mxd, [string]$job.saveAs,
                [string]$job.outDir, [string]$job.flags, $leg,
                [string[]]$texts, [string[]]$lines, [string]$job.fontName)
    # the C# side returns JSON: parse it so the result nests as an object
    $parsed = $msg | ConvertFrom-Json
    $script:res.result = $parsed
    @{ bytes = (Get-Item $job.saveAs).Length;
       addedText = $texts.Count; addedLines = $lines.Count }
}

# Exit-code contract (see export_maps.py CLEAN_FAILURE_EXIT and the operating
# card): 0 = every step finished, 1 = a clean, DETERMINISTIC failure (a step
# threw or a check said no), which the caller must NOT retry.  A host-level
# crash (0xC0000409) never reaches this line -- the process dies and Windows
# reports its own code, which is the only case the caller retries.  The result
# file is written first, so the caller can still read error_count either way.
$res['error_count'] = $res.errors.Count
[System.IO.File]::WriteAllText($outPath, ($res | ConvertTo-Json -Depth 6),
    (New-Object System.Text.UTF8Encoding($false)))
Write-Output ("DONE errors=" + $res.error_count)
if ($res.error_count -gt 0) { exit 1 }
exit 0
