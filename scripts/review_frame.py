#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""看台共同装配与呈现原语（无业务身份）。

这里只放「任何一份看台都要用、且与审批资格无关」的部分：页面的字符串装配与静态自检、
MXD 符号 → 页面样式的换算、几何的二维适配，以及地类一级继承这类纯呈现能力。

搬进来的都是原样逻辑，只有路径常量参数化：审批台仍按 `templates/workbench/` 出页，
其他任务页经 `render(..., assets=...)` 指定自己的 slot／css／js；CSP 与 slot 机制只有一份。

import 本模块不触发 ArcPy／ACE／浏览器探测：只用标准库，也不读任何项目数据库。
"""

import base64
import csv
import hashlib
import json
import math
import re
import subprocess
from pathlib import Path

import host_env

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
FRAME = REPO / "templates" / "frame"
TEMPLATES = REPO / "templates" / "workbench"
VENDOR = TEMPLATES / "vendor" / "leaflet"
# 地类代码的权威来源：只读，不在本脚本另立规则／别名字典。
LANDUSE_RULES = REPO / "workflow_rules" / "规划地类代码表.csv"

WINDOW_FACTOR = 2.5
WINDOW_MIN = 4.0
WINDOW_MAX = 40.0
COORD_ROUND = 6             # 微米级取整：只作用于页面绘图，原生 payload 与面积不动

DEFAULT_FILL = "#E1E1E1"
DEFAULT_OUTLINE = "#6E6E6E"

# ArcGIS 磅 → 屏幕像素（96 dpi）。线宽与斜纹间距都按这个口径换算，
# 页面缩放时保持屏幕恒定，避免 0.4 pt 的细线在放大后糊成一片。
PX_PER_PT = 96.0 / 72.0


class Report(Exception):
    """生成过程中的可报告失败（不写半成品）。"""


# ------------------------------------------------------------------ 基础

def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_fact(path):
    path = Path(path)
    if not path.exists():
        raise Report("INPUT_MISSING: 输入不存在：%s" % path)
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": sha256_of(path)}


def get(git_args):
    try:
        code, text = host_env.git_rev_info(REPO, *git_args)
        return text if code == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def code_fact():
    """如实记录生成时的代码版本；旧证据不追改，新证据记当时状态。"""
    status = get(["status", "--porcelain"])
    return {
        "branch": get(["rev-parse", "--abbrev-ref", "HEAD"]) or "unknown",
        "head": get(["rev-parse", "HEAD"]) or "unknown",
        "dirty": bool(status),
        "dirty_files": status.splitlines()[:20],
    }


def hexcolor(value):
    if isinstance(value, str) and value.startswith("#") and len(value) in (7, 9):
        return value[:7].upper()
    return None


# ------------------------------------------------------------------ 几何（二维绘图适配）

def native_parts(payload):
    """payload → `[[[x, y], ...], ...]`（只读每点前两维，不做任何取整）。"""
    shape = (payload or {}).get("shape") or {}
    parts = shape.get("rings")
    if parts is None:
        parts = shape.get("paths")
    out = []
    for part in parts or []:
        ring = []
        for point in part:
            ring.append([float(point[0]), float(point[1])])
        if len(ring) >= 2:
            out.append(ring)
    return out


def page_parts(payload):
    """同上，但按 `COORD_ROUND` 取整：页面坐标，不参与任何判据。"""
    return [[[round(x, COORD_ROUND), round(y, COORD_ROUND)] for x, y in part]
            for part in native_parts(payload)]


def window_of(box):
    width = box[2] - box[0]
    height = box[3] - box[1]
    diag = math.hypot(width, height)
    raw = diag * WINDOW_FACTOR
    side = max(WINDOW_MIN, min(WINDOW_MAX, raw))
    return side, (raw < WINDOW_MIN or raw > WINDOW_MAX)


def bbox_of(parts):
    xs = []
    ys = []
    for part in parts:
        for x, y in part:
            xs.append(x)
            ys.append(y)
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def area_text(value):
    """面积按原生数值显示；小于显示精度的正值说成 `<0.01 m²`，不显示成零。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number <= 0:
        return "%.2f m²" % number
    if number < 0.01:
        return "<0.01 m²"
    return "%.2f m²" % number


# ------------------------------------------------------------------ 样式（两份 MXD）

def norm_symbol(sym):
    """探针符号 JSON → 结构化描述（不折叠多层，不丢图案／线型／描边）。"""
    if not isinstance(sym, dict):
        return None
    kind = sym.get("type")
    if kind == "MultiLayerFill":
        layers = [norm_symbol(item) for item in (sym.get("layers") or [])]
        layers = [item for item in layers if item]
        if not layers:
            return None
        if len(layers) == 1:
            return layers[0]
        return {"kind": "stack", "layers": layers}
    if kind == "LineFillSymbol":
        line = sym.get("line") or {}
        outline = sym.get("outline") or {}
        return {
            "kind": "hatch",
            "color": hexcolor(sym.get("color")) or "#999999",
            "angle": float(sym.get("angle_deg") or 45.0),
            "separation_pt": float(sym.get("separation_pt") or 5.0),
            "line_pt": float(line.get("width_pt") or 0.5),
            "outline": hexcolor(outline.get("color")),
            "outline_pt": float(outline.get("width_pt") or 0.0),
        }
    if kind == "SimpleFill":
        outline = sym.get("outline") or {}
        style = sym.get("style")
        return {
            "kind": "fill",
            "fill": hexcolor(sym.get("color")),
            "fill_style": int(style) if isinstance(style, int) else None,
            "outline": hexcolor(outline.get("color")),
            "outline_pt": float(outline.get("width_pt") or 0.0),
        }
    if kind in ("SimpleLine", "LineSymbol", "SimpleLineSymbol"):
        # 生产快照的村界是 `SimpleLineSymbol`；旧合成夹具用 `SimpleLine`／`LineSymbol`。
        # 三个名字都落到同一条通路，免得生产结构被当成未知符号丢弃并回退默认红色。
        line = sym.get("line") or sym
        dash = line.get("dash_template") or {}
        readable = bool(dash.get("readable"))
        return {
            "kind": "line",
            "color": hexcolor(line.get("color")) or DEFAULT_OUTLINE,
            "width_pt": float(line.get("width_pt") or 0.0),
            "dash_present": (bool(dash.get("present")) if readable else None),
        }
    return None


def read_landuse_codes(path=None):
    """权威地类表 → 只读索引：代码 →（名称, 一级前缀）, 名称 → 代码。

    只建立索引，不新增规则、不改写资产。代码按**字符串**保留前导零；一级类取前两位，
    所以 `16`（留白用地）只当一级类用，不生成 `1601` 这类子码。
    """
    target = Path(path or LANDUSE_RULES)
    if not target.is_file():
        raise Report("LANDUSE_TABLE_MISSING: 权威地类表不存在：%s" % target)
    codes = {}
    names = {}
    with open(target, "r", encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            code = (row.get("code") or "").strip()
            name = (row.get("name") or "").strip()
            if not code:
                continue
            codes[code] = {"name": name, "level": (row.get("level") or "").strip(),
                           "prefix": code[:2]}
            if name and name not in names:
                names[name] = code
    if not codes:
        raise Report("LANDUSE_TABLE_EMPTY: 权威地类表里没有可用的代码：%s" % target)
    return {"codes": codes, "names": names,
            "fact": {"path": str(target), "bytes": target.stat().st_size,
                     "sha256": sha256_of(target)}}


def read_book(path):
    """样式簿 → {layers: {...}, notes, source_mxd}；只读探针结果，不回写 MXD。"""
    with open(path, "r", encoding="utf-8-sig") as stream:
        doc = json.load(stream)
    layers = {}
    for raw in doc.get("layers") or []:
        name = (raw.get("name") or "").strip()
        classes = {}
        order = []
        for item in raw.get("classes") or []:
            value = (item.get("value") or "").strip()
            if not value:
                continue
            order.append(value)
            classes[value] = norm_symbol(item.get("symbol")) if item.get("has_symbol") else None
        single = raw.get("kind") == "single"
        layers[name] = {
            "kind": raw.get("kind"),
            "field": (raw.get("fields") or [None])[0],
            "classes": classes,
            "order": order,
            "default": norm_symbol(raw.get("symbol") if single else raw.get("default_symbol")),
            "transparency_pct": float(raw.get("transparency_pct") or 0.0),
            "visible": raw.get("visible"),
            "use_default": raw.get("use_default_symbol"),
        }
    return {
        "source_mxd": doc.get("source_mxd"),
        "map": doc.get("map") or {},
        "notes": doc.get("notes") or [],
        "layers": layers,
    }


def pick_unique_layer(book, field_hint=None):
    """取主题面的唯一值图层：优先字段匹配，其次第一个带 8 个以上类别的唯一值层。"""
    best = None
    for name, layer in book["layers"].items():
        if layer["kind"] != "unique" or not layer["classes"]:
            continue
        if field_hint and layer.get("field") == field_hint:
            return name
        if best is None or len(layer["classes"]) > len(book["layers"][best]["classes"]):
            best = name
    return best


def stack_of(node):
    if not node:
        return []
    if node["kind"] == "stack":
        return list(node["layers"])
    return [node]


def page_style(node, transparency_pct, gaps, label):
    """结构化符号 → 页面样式。

    `paintLayers` 按「底 → 顶」保留全部可表达的绘制层（平涂／斜纹）；`fills`、`hatch`、
    `stroke`、`strokePx`、`fillOpacity` 是同一份转换留下的兼容字段，不是第二套来源。
    页面与图例都读这一份，避免「平涂被斜纹顶掉」这种只在图上才看得见的丢失。
    """
    paints = []
    fills = []
    hatch = None
    stroke = None
    stroke_pt = 0.0

    def note(text):
        if text not in gaps:
            gaps.append(text)

    for item in stack_of(node):
        if item["kind"] == "fill":
            style_code = item.get("fill_style")
            if item.get("fill") and style_code in (None, 0):
                paints.append({"kind": "fill", "fill": item["fill"]})
                fills.append({"fill": item["fill"]})
            elif style_code not in (None, 0, 1):
                note("%s：填充图案（SimpleFill style=%s）探针只给码不给图案几何，"
                     "本页以主色平涂" % (label, style_code))
                if item.get("fill"):
                    paints.append({"kind": "fill", "fill": item["fill"]})
                    fills.append({"fill": item["fill"]})
            if item.get("outline"):
                stroke = item["outline"]
                stroke_pt = item.get("outline_pt") or 0.0
        elif item["kind"] == "hatch":
            note("斜纹间距按屏幕像素恒定（约 %.1f px），未按 MXD 的地面间距随比例尺缩放"
                 % max(4.0, min(18.0, item["separation_pt"] * PX_PER_PT)))
            layer = {
                "kind": "hatch",
                "color": item["color"],
                "angle": item["angle"],
                "separation_px": max(4.0, min(18.0, item["separation_pt"] * PX_PER_PT)),
                "line_px": max(0.5, item["line_pt"] * PX_PER_PT),
            }
            paints.append(layer)
            if hatch is None:
                hatch = {key: value for key, value in layer.items() if key != "kind"}
            if item.get("outline"):
                stroke = item["outline"]
                stroke_pt = item.get("outline_pt") or 0.0
        elif item["kind"] == "line":
            stroke = item["color"]
            stroke_pt = item["width_pt"]
            if item.get("dash_present"):
                note("%s：线型为虚线，探针读不到节距（ILineProperties 不可解），"
                     "本页按实线画" % label)
    if not paints:
        # 视觉透明的填充：仍带一个填充色占位，命中与读图都需要它存在
        paints = [{"kind": "fill", "fill": DEFAULT_FILL}]
        fills = [{"fill": DEFAULT_FILL}]
    return {
        "fills": fills,
        "hatch": hatch,
        "paintLayers": paints,
        "stroke": stroke or DEFAULT_OUTLINE,
        "strokePx": max(0.4, stroke_pt * PX_PER_PT),
        "fillOpacity": max(0.0, min(1.0, 1.0 - float(transparency_pct or 0.0) / 100.0)),
    }


STYLE_NOTE = {"exact": "", "inherited": "继承大类配色", "missing": "未取得配色"}


def legend_entry(name, style, note="", kind="exact"):
    return {
        "name": name,
        "note": note,
        "kind": kind,
        "fills": style["fills"],
        "hatch": style["hatch"],
        "paintLayers": style["paintLayers"],
        "stroke": style["stroke"],
        "strokePx": style["strokePx"],
        "fillOpacity": style["fillOpacity"],
    }


class LanduseStyles(object):
    """地类唯一值层的地类样式解析：精确优先，缺失按一级类继承，再缺失给明确灰。

    只做呈现：不改名称、代码、几何、面积与审批事实，也不动样式簿。一级类取代码前两位，
    代码一律按字符串处理（前导零有意义）。`16` 这种只有一级的类只当一级类用，不造子码。
    """

    def __init__(self, book, layer_name, table, theme, gaps, missing, label_prefix=""):
        self.layer = book["layers"][layer_name]
        self.table = table
        self.gaps = gaps
        self.missing = missing
        self.label_prefix = label_prefix
        field = str(self.layer.get("field") or "")
        # 类值是按代码分的层匹配原字符串代码；按名称分的层匹配数据名称。
        self.by_code = field.upper().endswith("BM")
        self.level_one = {code for code in table["codes"] if len(code) == 2}
        self.cache = {}

    def _symbol(self, value):
        return self.layer["classes"].get(value)

    @staticmethod
    def _usable(node):
        if node is None:
            return False
        try:
            return bool(stack_of(node))
        except (KeyError, TypeError):
            return False

    def _donor_code(self, value):
        value = (value or "").strip()
        if not value:
            return None
        if self.by_code:
            return value
        return self.table["names"].get(value)

    def resolve(self, name, code):
        key = ((name or "").strip(), (code or "").strip())
        if key not in self.cache:
            self.cache[key] = self._resolve(key[0], key[1])
        return self.cache[key]

    def _resolve(self, name, code):
        # 原代码为空就是缺失：不按名称去权威表反推一个代码来取得继承资格。
        # 名称样式的「精确匹配」仍由 exact_value = name 走，不依赖这里补码；
        # 供体归属反查（_donor_code）是另一条路径，不要一起删掉。
        exact_value = code if self.by_code else name
        if exact_value and self._usable(self._symbol(exact_value)):
            style = page_style(self._symbol(exact_value), self.layer["transparency_pct"],
                               self.gaps, self.label_prefix + name)
            return style, {"kind": "exact", "value": exact_value, "code": code,
                           "prefix": code[:2] if code else "", "donor": "",
                           "donorCode": "", "reason": ""}
        reason = ""
        prefix = code[:2] if code else ""
        if not code:
            reason = "代码缺失：无法定位一级类"
        elif prefix not in self.level_one:
            reason = "代码 %s 的一级类不在权威地类表里" % code
        else:
            # 旧细类码只要一级前缀明确就仍可继承；不要求出现在新版完整码表里。
            for value in self.layer["order"]:
                donor_code = self._donor_code(value)
                if not donor_code or donor_code[:2] != prefix:
                    continue
                node = self._symbol(value)
                if not self._usable(node):
                    continue
                style = page_style(node, self.layer["transparency_pct"], self.gaps,
                                   self.label_prefix + name)
                return style, {"kind": "inherited", "value": exact_value or "",
                               "code": code, "prefix": prefix, "donor": value,
                               "donorCode": donor_code, "reason": ""}
            reason = "一级类 %s 在样式簿里没有可用符号" % prefix
        style = {
            "fills": [{"fill": DEFAULT_FILL}],
            "hatch": None,
            "paintLayers": [{"kind": "fill", "fill": DEFAULT_FILL}],
            "stroke": DEFAULT_OUTLINE,
            "strokePx": max(0.4, 0.4 * PX_PER_PT),
            "fillOpacity": 1.0,
        }
        return style, {"kind": "missing", "value": exact_value or "", "code": code,
                       "prefix": prefix, "donor": "", "donorCode": "", "reason": reason}


def theme_style(book, layer_name, name, theme, gaps, missing, label_prefix=""):
    layer = book["layers"][layer_name]
    node = layer["classes"].get(name or "")
    if node is None:
        if name:
            missing[theme].append(label_prefix + (name or "（类目名缺失）"))
        node = layer.get("default")
    return page_style(node, layer["transparency_pct"], gaps[theme],
                      label_prefix + (name or "（类目名缺失）"))


def village_style(book, theme, gaps):
    layer = book["layers"].get("村界")
    if layer is None or not layer.get("default"):
        gaps[theme].append("样式簿缺少村界符号，村界按默认线画")
        return {"stroke": "#ff0000", "strokePx": 2.4, "dash": None, "opacity": 1.0}
    node = layer["default"]
    style = page_style(node, layer["transparency_pct"], gaps[theme], "村界")
    for item in stack_of(node):
        if item["kind"] == "line" and item.get("dash_present"):
            gaps[theme].append("村界：MXD 线型为虚线但探针读不到节距，本页按实线画")
    # 透明度取快照的图层不透明度；页面不再自带 0.95 这类非 MXD 来源的常数。
    return {"stroke": style["stroke"], "strokePx": max(1.0, style["strokePx"]),
            "dash": None, "opacity": style["fillOpacity"]}


# ------------------------------------------------------------------ 页面

def sha256_b64(text):
    return "sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


def build_csp(leaflet_js, page_js):
    """零外链：只允许这两段内联脚本（按内容哈希），样式只允许内联。"""
    return ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
            "script-src '%s' '%s'; connect-src 'none'; frame-src 'none'; "
            "base-uri 'none'; form-action 'none'" % (sha256_b64(leaflet_js),
                                                     sha256_b64(page_js)))


SLOT_RE = re.compile(r"<!--\s*slot:([A-Za-z0-9_-]+)\s*-->")
SLOT_MARK_RE = re.compile(r"@@SLOT:([A-Za-z0-9_-]+)@@")
TEMPLATE_MARK_RE = re.compile(r"@@[A-Z_]*@@|@@SLOT:")
# 一次扫描替换用的合并标记：合法插入点、已知固定标记，以及残缺的 @@SLOT: 前缀
# （插入点名带非法字符时靠第三支在扫描时报错，不把残缺标记留在页里）。
TOKEN_RE = re.compile(r"@@SLOT:([A-Za-z0-9_-]+)@@|@@([A-Z_]+)@@|@@SLOT:")

# 默认装配＝审批台的共同框架 + 碎面片段。其他任务页经 `render(..., assets=...)` 换掉
# `slots`／`css`／`js`；CSP、slot 拆分与标记替换只有这一份实现。
DEFAULT_ASSETS = {
    "index": FRAME / "index.html",
    "slots": TEMPLATES / "slots.html",
    "css": (FRAME / "frame.css", TEMPLATES / "workbench.css"),
    "js": (FRAME / "frame.js", TEMPLATES / "workbench.js"),
    "leaflet_js": VENDOR / "leaflet.js",
    "leaflet_css": VENDOR / "leaflet.css",
}


def _file_list(value):
    """一个文件或一组文件 → 路径序列（单个路径不能被当成字符序列拆开）。"""
    if isinstance(value, (str, Path)):
        return [Path(value)]
    return [Path(item) for item in value]


def assets_of(assets=None):
    """默认装配 + 调用方覆盖 → 具体文件路径。

    `assets` 只需给要换的键，形状与 `DEFAULT_ASSETS` 相同：`index`／`slots` 各一个文件，
    `css`／`js` 是**有序**文件序列（先共同、后任务），`leaflet_js`／`leaflet_css` 一般不动。
    `slots` 也可以直接是「插入点名 → 内容」的映射（调用方在内存里拼片段时用），
    除此之外不改变默认的文件装配。
    """
    spec = dict(DEFAULT_ASSETS)
    for key, value in (assets or {}).items():
        if value is not None:
            spec[key] = value
    slots = spec["slots"]
    return {
        "index": Path(spec["index"]),
        "slots": slots if isinstance(slots, dict) else Path(slots),
        "css": _file_list(spec["css"]),
        "js": _file_list(spec["js"]),
        "leaflet_js": Path(spec["leaflet_js"]),
        "leaflet_css": Path(spec["leaflet_css"]),
    }


def slots_of(value):
    """装配用的插入点内容：路径按 `read_slots` 拆，映射原样（去掉多余空白）。"""
    if isinstance(value, dict):
        return {str(name): str(body).strip() for name, body in value.items()}
    return read_slots(Path(value))


def read_slots(path):
    """把碎面片段拆成「插入点名 → 内容」。

    碎片文件只用 `<!--slot:名字-->` 分段，不引入另一套模板语法：段内容原样成为框架
    对应区域的孩子，不额外包一层元素。缺名、重名或段外有内容都直接报错，不产出半成品。
    """
    text = path.read_text(encoding="utf-8")
    parts = SLOT_RE.split(text)
    preamble = re.sub(r"<!--.*?-->", "", parts[0], flags=re.S)
    if preamble.strip():
        raise Report("SLOT_FILE_STRAY: %s 在第一个插入点之前还有内容" % path)
    slots = {}
    for name, body in zip(parts[1::2], parts[2::2]):
        if name in slots:
            raise Report("SLOT_DUPLICATED: %s 里插入点 %s 出现多次" % (path, name))
        slots[name] = body.strip()
    return slots


def render(payload, data_check, assets=None):
    """payload + 自检结果 → 单 HTML。

    不给 `assets` 就是审批台今天那份装配（`templates/workbench/slots.html` ＋
    `workbench.css` ＋ `workbench.js`，共同部分取 `templates/frame/`）。
    """
    spec = assets_of(assets)
    index = spec["index"].read_text(encoding="utf-8")
    slots = slots_of(spec["slots"])
    used = set(SLOT_MARK_RE.findall(index))
    missing = sorted(used - set(slots))
    unused = sorted(set(slots) - used)
    if missing:
        raise Report("TEMPLATE_SLOT_MISSING: 框架插入点没有对应内容：%s" % "、".join(missing))
    if unused:
        raise Report("TEMPLATE_SLOT_UNUSED: 碎面内容没有对应插入点：%s" % "、".join(unused))
    # 共同样式在前、碎面样式在后。两份文件的选择器互不重叠，跨文件的先后不参与级联；
    # 各自文件内仍保留拆分前的规则先后。
    css = "\n".join([path.read_text(encoding="utf-8") for path in spec["css"]])
    # 共同 JS 与任务 JS 拼为一个内联脚本，各自保留函数边界（createFrame／任务闭包）。
    js = "\n".join([path.read_text(encoding="utf-8") for path in spec["js"]])
    leaflet_js = spec["leaflet_js"].read_bytes().decode("utf-8")
    leaflet_css = spec["leaflet_css"].read_bytes().decode("utf-8")
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    check_json = json.dumps(data_check, ensure_ascii=False, separators=(",", ":"))
    markers = {
        "@@CSP@@": build_csp(leaflet_js, js),
        "@@LEAFLET_CSS@@": leaflet_css,
        "@@CSS@@": css,
        "@@LEAFLET_JS@@": leaflet_js,
        "@@JS@@": js,
        "@@DATA@@": data_json.replace("</", "<\\/"),
        "@@CHECK@@": check_json.replace("</", "<\\/"),
    }
    # 模板完整性只对原始模板检查：缺段见上，未知标记在这里拒绝。
    # 数据与任务片段是内容、不是模板：不参与标记替换，也不被当成漏替换拦下——
    # 它们里的 @@CSS@@、@@CHECK@@ 之类字样必须原样进页面。
    unknown = sorted(set(TEMPLATE_MARK_RE.findall(index)) - set(markers) - {"@@SLOT:"})
    if unknown:
        raise Report("TEMPLATE_MARK_UNKNOWN: 框架里有未知插入标记：%s" % "、".join(unknown))

    def replace_token(match):
        name = match.group(1)
        if name is not None:
            return slots[name]
        if match.group(2) is not None:
            token = "@@%s@@" % match.group(2)
            if token not in markers:      # 未知标记已在上面拒绝；这里只是兜底
                raise Report("TEMPLATE_MARK_UNKNOWN: 框架里有未知插入标记：%s" % token)
            return markers[token]
        raise Report("TEMPLATE_MARK_UNKNOWN: 框架里有未知插入标记：@@SLOT:")

    # 一次扫描替换全部标记：正则只落在原始模板上，替换进去的内容不再被扫描，
    # 所以「数据里恰有 @@CHECK@@」「片段里恰有 @@CSS@@」都不会被后续替换覆盖。
    return TOKEN_RE.sub(replace_token, index)


def csp_hashes(page):
    hashes = []
    for match in re.finditer(r"<script(?![^>]*\bsrc=)(?![^>]*application/json)[^>]*>(.*?)</script>",
                             page, re.S):
        digest = hashlib.sha256(match.group(1).encode("utf-8")).digest()
        hashes.append("sha256-" + base64.b64encode(digest).decode("ascii"))
    return hashes


INERT_JSON_BLOCK = re.compile(
    r"<script\b[^>]*\btype=\"application/json\"[^>]*>.*?</script>", re.S | re.I)


def active_document(page):
    """去掉内嵌惰性 JSON 数据块后的页面文本。

    事实与统计经 `<script type="application/json">` 内嵌：里面的路径、文件名与数值是
    **数据**，浏览器既不执行也不发请求。整页文本扫描会把输入目录名里的 `@import`、
    `review_s2.py` 这类字样当成外链或旧审批载荷，把合法页面拦在发布之前。数据块的
    闭合标签已在 `render()` 里转义，正则不会跨块。
    """
    return INERT_JSON_BLOCK.sub("", page)


# 负向后顾排除 Leaflet 里 _getIconUrl(／_stripUrl( 这类 JS 函数名，只认 CSS 的 url(
CSS_URL_RE = re.compile(
    r"(?<![A-Za-z0-9_$\-])url\(\s*(?:(['\"])(.*?)\1|([^)'\"]*))\s*\)",
    re.I | re.S)


def relative_css_urls(text):
    """CSS 里指向本地文件的 url() 数。

    data: 内联、# 片段引用、绝对/协议相对 URL 都不是本地文件依赖；
    外链另由 css_external_url 计入 external_resources。
    """
    count = 0
    for match in CSS_URL_RE.finditer(text):
        ref = (match.group(2) if match.group(1) else match.group(3) or "").strip()
        if not ref or ref.startswith("#") or ref.lower().startswith("data:"):
            continue
        if re.match(r"^(?:[a-z][a-z0-9+.\-]*:)?//", ref, re.I):
            continue
        if re.match(r"^[a-z][a-z0-9+.\-]*:", ref, re.I):
            continue
        count += 1
    return count


def static_checks(page):
    active = active_document(page)
    script_src = len(re.findall(r"<script\b[^>]*\bsrc\s*=", active, re.I))
    link_href = len(re.findall(r"<link\b[^>]*\bhref\s*=", active, re.I))
    img_src = len(re.findall(r"<img\b[^>]*\bsrc\s*=", active, re.I))
    iframe_src = len(re.findall(r"<iframe\b[^>]*\bsrc\s*=", active, re.I))
    css_import = len(re.findall(r"@import", active, re.I))
    css_external = len(re.findall(r"url\(\s*['\"]?(?:https?:)?//", active, re.I))
    return {
        "bytes": len(page.encode("utf-8")),
        "external_resources": script_src + link_href + img_src + iframe_src + css_import + css_external,
        "script_src": script_src,
        "link_href": link_href,
        "img_src": img_src,
        "iframe_src": iframe_src,
        "css_import": css_import,
        "css_external_url": css_external,
        "css_relative_url": relative_css_urls(active),
        "url_literals": len(re.findall(r"https?://", active, re.I)),
        "anchor_href": len(re.findall(r"<a\b[^>]*\bhref\s*=", page, re.I)),
        "inline_scripts": len(re.findall(r"<script(?![^>]*\bsrc=)(?![^>]*application/json)[^>]*>",
                                         page, re.I)),
        "inline_styles": len(re.findall(r"<style[^>]*>", page, re.I)),
        "csp_hashes": len(re.findall(r"sha256-[A-Za-z0-9+/=]{43}", page)),
        "data_blocks": len(re.findall(r'<script id="wb-data"', page)),
    }
