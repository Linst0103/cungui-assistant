"use strict";
/* 共同框架：地图与看图能力。六个固定 pane、MXD 符号、斜纹、标注避让、多入口消歧、
   缩放与定位、只读面信息，以及「目标清单＋当前项」这套唯一的选中模型。
   这里不读取审批状态，也不要求调用方提供 PROBLEMS、plan 或候选。

   调用契约（只有实际跨边界调用，没有插件注册或通用生命周期）：

     var frame = createFrame({
       data: DATA,            // 呈现材料：extent／config／themes／village／villageStyle／meta
       theme: "plan",         // 初始图面键；缺省取 themes 的第一个键
       task: {                // 任务侧实现，全部可选
         labels:     function () { return []; },   // 任务补充的标注项（可带 entry）
         occupy:     function () { return []; },   // 任务入口占用区（客户端坐标）
         focusBox:   function () { return null; }, // 当前对象的核心区（容器坐标）
         legendRows: function () { return []; },   // 任务补充的图例行 [文案, 颜色, "line"|"dot"]
         faceNote:   function (face) { return []; },// 面信息里由任务补的行
         entryLabel: function (entry) { return entry; }, // 消歧菜单文案
         entryAct:   function (entry) { return "view"; },// 菜单按钮 data-act
         onEntry:    function (action) {},         // 地图入口交给任务处理
         near:       function (x, y) { return []; },// 任务标记的半径命中
         theme:      function (id) {},             // 图面切换（任务重新编排绘制）
         focusAnchor:function () { return null; }, // 定位/标准视窗的目标
         onSelect:   function (key, via) {}        // 每次选中都调（via: list|map|step|api）
       }
     });

   `role="focus"` 的图层由框架按默认档画（红框、只描边、不淡化、不填色）。
   「目标清单＋当前项」只有框架这一份：

     frame.setTargets(items, opts);   // 登记清单（顺序＝全清单顺序）；opts 见下文 setTargets 注释
     frame.select(key, { move });     // 唯一的选中入口；key 为 null 即清除
     frame.selected();                // 当前 key 或 null
     frame.markList();                // 任务重画清单后重新标选中态
     frame.step(+1|-1);               // 前后切换（顺序由 opts.step 定）
     frame.setStyle({targetWidth, currentScale, pinSize, pinMode});  // 与「样式调节」面板同效
     frame.styleState();              // 上面三项的当前取值与范围

   item 为 `{key, label, refs: [ref…], entry?, view?}`：ref 是 `{theme, layer, oid}`
   （几何从材料查）或带 `rings／holes／anchor／paths／points／x／y` 的内联几何；
   ref 还可带 `style`（`pin` 单独定红点色）与 `attrs`（写到它的外框与命中层上）。
   清单项写 `data-target="<key>"` 即与图上选中联动；详情写在 `task.onSelect`，
   前后切换与样式调节（线宽／红点）都由框架给。没调 setTargets 的页面按 `role=focus`
   的要素自动成项。选中不动视野；`move:true` 才居中。

   标注项可带 prio、area、anchors、rings、block；prio 与 force 可以是函数，按当前状态求值。
   标注项带 `entry` 时该标注可点（与红点走同一条消歧路径）。 */
// ------------------------------------------------------------------ 复制／答复（不依赖地图）

/* 剪贴板、复制预览与「本轮要回传的文本」是看台共同能力，不属于地图，也不属于某一份任务：
   没有 createFrame（无地图页）时同样可用。任务只决定文本与提示语，不重写这段逻辑。

   公开形状（脚本加载即挂好，不依赖 map／L／fitBounds 或任何地图事件）：

     window.__wbReply = {
       copy:       function (text, done) {},   // 同 createFrame().copy，done 收到 ok／manual／maybe
       copyStatus: function (text, bad) {},    // 同 createFrame().copyStatus
       setReply:   function (text) {}          // "" 隐藏答复区并清空；非空则显示并让复制按钮复制它
     };

   答复区隐藏态由 body 上的 `data-reply="off"` 表达（规则在 frame.css）。审批页不设这个
   属性、也不调 setReply，外观与行为都不变。 */

// 只负责把文本写进剪贴板、1.2 秒兜底与展开预览：不判断内容能不能复制，
// 也不替任务决定「复制成功后要说什么」。outcome 为 "ok"／"manual"／"maybe"。
// isCurrent 可选：答复已更新时让在途的旧请求失效，不再碰当前 DOM 与状态；
// 不传就是原合同（审批页的调用不变）。
function wbCopy(text, done, isCurrent) {
  var payload = document.getElementById("payload");
  var preview = document.getElementById("payload-preview");
  var settled = false;
  var timer = null;
  // 剪贴板 API 在没有用户激活或被策略拦下时可能既不兑现也不拒绝：
  // 到点就如实质疑「没复制上」，展开预览让人手动复制，不假装成功。
  function finish(outcome) {
    if (settled) { return; }
    settled = true;
    if (timer) { clearTimeout(timer); timer = null; }
    if (isCurrent && !isCurrent()) { return; }
    if (outcome !== "ok") {
      preview.open = true;
      payload.value = text;
      payload.scrollTop = 0;
      if (outcome === "manual") {
        payload.focus();
        payload.select();
      }
    }
    if (done) { done(outcome); }
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    timer = setTimeout(function () { finish("maybe"); }, 1200);
    navigator.clipboard.writeText(text).then(function () { finish("ok"); },
                                             function () { finish("manual"); });
    return;
  }
  finish("manual");
}

function wbCopyStatus(text, bad) {
  var node = document.getElementById("copy-status");
  node.hidden = false;
  node.className = "copy-status" + (bad ? " bad" : "");
  node.textContent = text;
}

// 当前要回传的文本：预览框与复制入口读的是同一份，复制出去的就是框里显示的那一串。
var replyText = "";
var replyBound = false;
// 每次 setReply 都换一代；在途的旧复制请求据此失效（成功／拒绝／超时都算）。
var replyGeneration = 0;

function replyOutcome(outcome) {
  if (outcome === "ok") {
    wbCopyStatus("已复制。", false);
  } else if (outcome === "manual") {
    wbCopyStatus("自动复制不可用，请在「查看复制内容」框里手动复制。", true);
  } else {
    wbCopyStatus("已请求复制；若粘贴为空，请展开「查看复制内容」手动复制。", false);
  }
}

function replyCopy() {
  if (!replyText) { return; }
  var generation = replyGeneration;
  wbCopy(replyText, replyOutcome,
         function () { return generation === replyGeneration; });
}

// 只在真的用答复区时接管复制按钮：审批页有任务自己的点击处理，不能被再挂一个。
function bindReplyCopy() {
  if (replyBound) { return; }
  var button = document.getElementById("copy");
  if (!button) { return; }
  button.addEventListener("click", replyCopy);
  replyBound = true;
}

// 换答复文本：预览与复制入口同步；旧「已复制」提示作废，因为它说的是上一份内容。
// 只碰答复区，不改任务载荷、不拼 CSV、不写任务专用文案进 #copy-label。
function wbSetReply(text) {
  var value = (text === null || text === undefined) ? "" : String(text);
  replyGeneration += 1;          // 旧的在途请求立即作废，包括复制状态与预览
  replyText = value;
  var preview = document.getElementById("payload-preview");
  var payload = document.getElementById("payload");
  var status = document.getElementById("copy-status");
  if (status) {
    status.hidden = true;
    status.className = "copy-status";
    status.textContent = "";
  }
  if (payload) {
    payload.value = value;
    payload.scrollTop = 0;
  }
  if (preview) { preview.open = false; }
  if (value) {
    document.body.setAttribute("data-reply", "on");
    bindReplyCopy();
  } else {
    document.body.setAttribute("data-reply", "off");
  }
}

window.__wbReply = { copy: wbCopy, copyStatus: wbCopyStatus, setReply: wbSetReply };

function createFrame(opts) {
  var options = opts || {};
  var task = options.task || {};
  var DATA = options.data || {};
  var CFG = DATA.config || {};
  var THEMES = DATA.themes || {};
  var VILLAGE = DATA.village || {};
  var VILLAGE_STYLE = DATA.villageStyle || {};
  var theme = (options.theme && THEMES[options.theme]) ? options.theme
    : Object.keys(THEMES)[0];

  var labels = [];
  var labelStats = { placed: 0, skipped: 0, offscreen: 0 };
  // 缩放滑块的待提交值与待执行帧；声明提前到状态区，避免正文前半段
  // 的地图操作碰到未初始化值。提交逻辑与挂接在滑块接线处。
  var pendingZoom = null;
  var zoomFrame = 0;
  var menuOpen = false;
  // 底图常态浓度：MXD 原不透明度乘这个系数（不是减 15 个百分点，也不是保留 15%）。
  // 默认半淡化，看台里可用图例的滑块现场调；1.0 等于不淡化。
  var DIM_ALPHA_DEFAULT = 0.5;
  var DIM_ALPHA_MIN = 0.3;
  var DIM_ALPHA_MAX = 1.0;
  var dimAlpha = DIM_ALPHA_DEFAULT;
  // 悬停只弹说明框，不碰图面；停稳这么久才弹，扫过时不闪。
  var HOVER_MS = 300;
  // 说明框与光标的距离（右下偏移），贴边时翻到另一侧。
  var TIP_OFFSET = 14;
  var BROWSE_COLOR = "#2c6b8a";   // 只在面自己没有描边色时兜底
  var BASE_FACE_STROKE = "#6E6E6E";  // 底图面缺描边色时的中性值（与画面上那条边一致）
  // 线与点缺样式时的中性默认：画出来并如实列进图例缺口，不静默丢弃。
  var LINE_DEFAULT = { stroke: "#5c6a70", strokePx: 1.2 };
  var DOT_DEFAULT = { color: "#7a1030", radiusPx: 4 };
  // 参与淡化／局部恢复的三个底图 pane（专题与村界同属底图，不单独处理）。
  // focus 有意不加入：目标层不淡化，加入即会被乘上 0.5。
  var BASE_PANES = ["base", "topic", "village"];

  // ------------------------------------------------------------------ 目标默认档（框架写死）

  // 分类（一套是几类、每类什么颜色／虚实）由材料的层或要素 style 定；线宽与红点大小
  // 归页面统一调节，材料写不了（`validate_map` 拒绝 strokePx）。两处尺寸只有一处来源：
  // frame.css 的 `:root` 变量，本文件只读它、写回它，不再各存一份常数。
  var FOCUS_STROKE = "#c8102e";
  var FOCUS_PIN_COLOR = "#7a1030";
  var FOCUS_PAD = 24;
  var FOCUS_WINDOW_M = 10;
  var FOCUS_MISSING_TEXT = "该项无法在图上定位";
  var STYLE_VAR = { targetWidth: "--wb-target-w", pinSize: "--wb-pin-size" };
  var STYLE_LIMIT = { width: [0.4, 3.5], pin: [6, 14], scale: [1, 3] };
  // 选中加粗倍数：当前目标与点选的底图面共用这一份，默认 2（「样式调节」里可改）。
  // 看得见的线细到 0.6px 后，「点描边」还要有原来的手感：每个目标另画一条透明命中线。
  var HIT_WIDTH = 3.5;

  var styleState = { targetWidth: 0.6, pinSize: 10, pinMode: "current", currentScale: 2 };

  // 目标清单（任务登记或按 role=focus 自动成项）与当前项：框架内只有这一份。
  var targets = [];
  var targetOpts = { hit: "area", step: "list", keepOnThemeSwitch: true,
                     pinLegend: true, hoverTarget: true };
  // 调过 setTargets 就只用登记的清单：空清单＝没有目标，不再退回「按 role=focus 自动成项」。
  var targetsRegistered = false;
  var selectedKey = null;
  var autoTargets = null;       // 没调 setTargets 时按 role=focus 要素生成的项

  // 跨图面目标索引：面在 base／focus，线点在 geom，切图面后仍要找到同一个目标。
  var targetIndex = Object.create(null);
  var pins = [];                // 当前可见红点 [{key, ref, entry, pin}]
  var focusNote = "";           // 地图信息区里的定位失败提示
  var currentGroup = null;      // 当前框：wb-frame pane 的独立图层，不进 groups.frame

  function targetKey(themeId, layerKey, oid) {
    return String(themeId) + "\u0000" + String(layerKey) + "\u0000" + String(oid);
  }

  function lookupTarget(ref) {
    return ref ? (targetIndex[targetKey(ref.theme, ref.layer, ref.oid)] || null) : null;
  }

  function targetStroke(item) {
    return item.style.stroke || item.layerStyle.stroke || FOCUS_STROKE;
  }
  function targetDash(item) {
    return item.style.dash || item.layerStyle.dash || null;
  }
  function targetPinColor(item) {
    // 取色顺序：`style.pin`（只管红点）→ 要素色 → 层色 → #7a1030。
    // 审批台的框是红、红点却一直是深酒红；它显式给 `pin`，两者才不互相带跑。
    return item.style.pin || item.style.stroke || item.layerStyle.stroke || FOCUS_PIN_COLOR;
  }

  function buildTargetIndex() {
    Object.keys(THEMES).forEach(function (themeId) {
      var model = THEMES[themeId] || {};
      (model.layers || []).forEach(function (layer) {
        (layer.features || []).forEach(function (f) {
          targetIndex[targetKey(themeId, layer.key, f.oid)] = {
            theme: themeId, layer: layer.key, oid: f.oid,
            draw: layer.draw || "fill", role: layer.role || "base",
            label: layer.label, name: f.name, area: f.area, dm: f.dm || "",
            link: f.link || null, anchor: f.anchor,
            rings: f.rings, holes: f.holes, paths: f.paths,
            points: f.points, x: f.x, y: f.y,
            style: f.style || {}, layerStyle: layer.style || {}
          };
        });
      });
    });
  }
  buildTargetIndex();

  // 样式两处尺寸：读 CSS 变量（缺省值写在 frame.css），写回同两个变量。
  function readStyleVar(name, fallback) {
    var raw = "";
    try {
      raw = window.getComputedStyle(document.documentElement).getPropertyValue(name) || "";
    } catch (error) {
      raw = "";
    }
    var value = parseFloat(String(raw).trim());
    return isFinite(value) && value > 0 ? value : fallback;
  }

  function writeStyleVars() {
    var root = document.documentElement;
    if (!root || !root.style || !root.style.setProperty) { return; }
    root.style.setProperty(STYLE_VAR.targetWidth, String(styleState.targetWidth) + "px");
    root.style.setProperty(STYLE_VAR.pinSize, String(styleState.pinSize) + "px");
  }

  styleState.targetWidth = readStyleVar(STYLE_VAR.targetWidth, styleState.targetWidth);
  styleState.pinSize = readStyleVar(STYLE_VAR.pinSize, styleState.pinSize);

  var els = {
    res: document.getElementById("wb-res"),
    info: document.getElementById("wb-info"),
    tip: document.getElementById("wb-hover-tip"),
    legend: document.getElementById("wb-legend"),
    legendToggle: document.getElementById("wb-legend-toggle"),
    menu: document.getElementById("wb-menu"),
    zoom: document.getElementById("zoom")
  };

  // ------------------------------------------------------------------ map

  var renderer = L.svg({ padding: 0.4 });
  var map = L.map("map", {
    crs: L.CRS.Simple,
    minZoom: CFG.minZoom,
    maxZoom: CFG.maxZoom,
    zoomSnap: 0,
    zoomDelta: 0.5,
    wheelPxPerZoomLevel: 240,
    zoomControl: false,
    attributionControl: false,
    preferCanvas: false,
    renderer: renderer,
    boxZoom: false,
    doubleClickZoom: false,
    keyboard: true,
    fadeAnimation: false,
    zoomAnimation: false
  });

  // 必须先有视野：Leaflet 在 map._loaded 之前只登记图层、不建 DOM 元素，
  // 那样 getElement() 全是 null、data-* 标不上去、标注也量不到宽度。
  map.fitBounds(DATA.extent, { padding: [12, 12], animate: false });

  // 固定层级：用 pane 而不是加入顺序。移除再加回来也不会改变谁压着谁。
  // geom 放底图与村界之间：线／点不是面，不参与淡化与局部恢复。
  var PANE_Z = { base: 410, topic: 420, geom: 425, village: 430,
                 focus: 435, frame: 440, cand: 450, hit: 460 };
  Object.keys(PANE_Z).forEach(function (name) {
    map.createPane("wb-" + name);
    map.getPane("wb-" + name).style.zIndex = String(PANE_Z[name]);
  });

  var groups = {};
  Object.keys(PANE_Z).forEach(function (name) {
    groups[name] = L.layerGroup([], { pane: "wb-" + name }).addTo(map);
  });
  // 当前目标框借 wb-frame pane 的层级，但不进 groups.frame（审批台在用，不能被本步清掉）。
  currentGroup = L.layerGroup([], { pane: "wb-frame" }).addTo(map);

  // `rings` 是「每个部件一个外环」：多部件就是多个环，各自独立成面（审批 display 的形状）。
  // 孔洞由 `holes` 显式给出，与 `rings` 按下标一一对应（`holes[i]` 是第 i 个部件的洞）。
  // 不用嵌套深度或环的绕向去猜孔洞——那会把相邻部件误认成洞。
  function ringLatLngs(ring) {
    var out = [];
    for (var i = 0; i < ring.length; i++) { out.push([ring[i][1], ring[i][0]]); }
    return out;
  }

  function toLatLngs(rings) {
    return (rings || []).map(function (ring) { return [ringLatLngs(ring)]; });
  }

  // 带孔洞的部件：外环 + holes[i]，Leaflet 用 even-odd 填充，洞内不填。
  function faceLatLngs(feature) {
    var rings = (feature && feature.rings) || [];
    var holes = feature && feature.holes;
    if (!holes) { return toLatLngs(rings); }
    return rings.map(function (ring, index) {
      var part = [ringLatLngs(ring)];
      (holes[index] || []).forEach(function (hole) { part.push(ringLatLngs(hole)); });
      return part;
    });
  }

  // 把外环与孔洞都摊平成「环的列表」：恢复区、标注命中与轮廓只认环。
  function flatRings(feature) {
    if (Array.isArray(feature)) { return feature.slice(); }
    var rings = (feature && feature.rings) || [];
    var holes = (feature && feature.holes) || [];
    var out = [];
    rings.forEach(function (ring) { out.push(ring); });
    holes.forEach(function (list) {
      (list || []).forEach(function (ring) { out.push(ring); });
    });
    return out;
  }

  // 环列表的外接框 `[minX, minY, maxX, maxY]`（坐标同 rings：[经度, 纬度]）。
  // 只服务视野外标注的兜底探测预筛：点不在框内必然不在面内。
  function ringsBBox(rings) {
    var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    (rings || []).forEach(function (ring) {
      ring.forEach(function (p) {
        if (p[0] < minX) { minX = p[0]; }
        if (p[0] > maxX) { maxX = p[0]; }
        if (p[1] < minY) { minY = p[1]; }
        if (p[1] > maxY) { maxY = p[1]; }
      });
    });
    return isFinite(minX) ? [minX, minY, maxX, maxY] : null;
  }

  function esc(text) {
    return String(text === null || text === undefined ? "" : text)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function tag(layer, attrs) {
    function apply() {
      var el = layer.getElement && layer.getElement();
      if (!el) { return; }
      Object.keys(attrs).forEach(function (key) { el.setAttribute(key, attrs[key]); });
    }
    apply();
    layer.on("add", apply);
  }

  // ------------------------------------------------------------------ 符号

  var patternCount = 0;
  var patternIds = Object.create(null);
  var defs = null;
  // 每次重建图面时清空；线与点缺样式的说明随图例一起给出。
  var geometryGaps = [];

  function svgDefs() {
    if (defs && defs.ownerDocument) { return defs; }
    // 每个 pane 有自己的 <svg>；图案统一放在文档级隐藏 svg 里，跨 pane 引用才可靠
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", "0");
    svg.setAttribute("height", "0");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("data-wb", "defs");
    svg.style.position = "absolute";
    svg.style.left = "-9999px";
    svg.style.top = "0";
    defs = document.createElementNS("http://www.w3.org/2000/svg", "defs");
    svg.appendChild(defs);
    document.body.appendChild(svg);
    return defs;
  }

  function hatchPattern(hatch) {
    var key = [hatch.color, hatch.angle, hatch.separation_px, hatch.line_px].join("|");
    if (patternIds[key]) { return patternIds[key]; }
    var holder = svgDefs();
    if (!holder) { return null; }
    patternCount += 1;
    var id = "wb-hatch-" + patternCount;
    var box = Math.max(3, hatch.separation_px);
    var pattern = document.createElementNS("http://www.w3.org/2000/svg", "pattern");
    pattern.setAttribute("id", id);
    pattern.setAttribute("width", String(box));
    pattern.setAttribute("height", String(box));
    pattern.setAttribute("patternUnits", "userSpaceOnUse");
    pattern.setAttribute("patternTransform", "rotate(" + (-hatch.angle) + ")");
    var bg = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    bg.setAttribute("width", String(box));
    bg.setAttribute("height", String(box));
    bg.setAttribute("fill", "#ffffff");
    bg.setAttribute("fill-opacity", "0");
    var line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("x1", "0");
    line.setAttribute("y1", "0");
    line.setAttribute("x2", "0");
    line.setAttribute("y2", String(box));
    line.setAttribute("stroke", hatch.color);
    line.setAttribute("stroke-width", String(hatch.line_px));
    pattern.appendChild(bg);
    pattern.appendChild(line);
    holder.appendChild(pattern);
    patternIds[key] = "url(#" + id + ")";
    return patternIds[key];
  }

  function fillOf(style) {
    // 平涂取最上面一层平涂；斜纹是叠在它上面的另一层，不再顶掉底色。
    var paints = style.paintLayers || [];
    for (var i = paints.length - 1; i >= 0; i--) {
      if (paints[i].kind === "fill" && paints[i].fill) { return paints[i].fill; }
    }
    var fills = style.fills || [];
    if (!fills.length) { return "#E1E1E1"; }
    return fills[fills.length - 1].fill;
  }

  // 斜纹层：按样式里给出的顺序叠在平涂之上，与图例用同一份 paintLayers。
  function hatchLayers(style) {
    if ((style.paintLayers || []).length) {
      return style.paintLayers.filter(function (item) { return item.kind === "hatch"; });
    }
    return style.hatch ? [style.hatch] : [];
  }

  function addHatches(latlngs, style, pane, group) {
    hatchLayers(style).forEach(function (hatch) {
      var url = hatchPattern(hatch);
      if (!url) { return; }
      var overlay = L.polygon(latlngs, {
        className: "wb-hatch",
        pane: pane,
        stroke: false,
        fill: true,
        fillColor: url,
        fillOpacity: (style.fillOpacity === undefined ? 1 : style.fillOpacity),
        interactive: false
      });
      group.addLayer(overlay);
      tag(overlay, { "data-hatch": "1" });
    });
  }

  function addFace(f, layer, role) {
    var focus = role === "focus";
    var style = f.style || {};
    var layerStyle = layer.style || {};
    var latlngs = faceLatLngs(f);
    var path = L.polygon(latlngs, {
      className: focus ? "wb-target" : "wb-face",
      pane: focus ? "wb-focus" : "wb-base",
      color: focus ? (style.stroke || layerStyle.stroke || FOCUS_STROKE) : (style.stroke || BASE_FACE_STROKE),
      // 目标层线宽只认页面调节（材料写了 strokePx 在 build 阶段已退 MAP_FOCUS_WIDTH）。
      weight: focus ? styleState.targetWidth : Math.max(0.4, style.strokePx || 0.4),
      opacity: 1,
      dashArray: focus ? (style.dash || layerStyle.dash || null) : null,
      lineJoin: "round",
      // 目标层不画填充：框内点到的是下面的底图面（或框架给的命中面），说明框才讲得清。
      fill: !focus,
      fillColor: focus ? null : fillOf(style),
      fillOpacity: focus ? 0 : (style.fillOpacity === undefined ? 1 : style.fillOpacity),
      // 目标层本身不接点击：可点的是框架按「目标清单」另铺的命中面／命中线，
      // 没被任何目标引用的目标要素因此只画描边、点击穿到底图。
      interactive: !focus,
      bubblingMouseEvents: false
    });
    path.__face = {
      key: layer.key, regionKey: String(layer.key) + "|" + String(f.oid),
      label: layer.label, oid: f.oid, name: f.name, area: f.area,
      dm: f.dm || "", identity: f.identity || "", focus: focus,
      link: f.link || null, theme: theme, rings: f.rings, holes: f.holes,
      // 点选时用它自己的颜色加粗（与画面上这条边同色），不再另设一套蓝边。
      stroke: focus ? (style.stroke || layerStyle.stroke || FOCUS_STROKE)
                    : (style.stroke || BASE_FACE_STROKE)
    };
    if (!focus) {
      path.on("click", function (event) {
        stopLeaflet(event);
        browseFace(path.__face);
      });
      groups.base.addLayer(path);
      addHatches(latlngs, style, "wb-base", groups.base);
    } else {
      // 目标层的描边归「样式调节」管：标出来，线宽改了才找得到它。
      path.__targetOutline = true;
      path.__draw = "fill";
      groups.focus.addLayer(path);
    }
    var attrs = { "data-face-oid": String(f.oid), "data-face-layer": layer.key };
    if (focus) { attrs["data-role"] = "focus"; }
    tag(path, attrs);
    return path;
  }

  function addTopic(item) {
    (item.features || []).forEach(function (f) {
      var style = f.style || {};
      var latlngs = faceLatLngs(f);
      var path = L.polygon(latlngs, {
        className: "wb-topic",
        pane: "wb-topic",
        color: style.stroke || "#000000",
        weight: Math.max(0.4, style.strokePx || 0.4),
        // 透明度只来自快照（fillOpacity）；不再固定 0.85 这类非 MXD 来源的常数。
        opacity: 1,
        fill: true,
        fillColor: fillOf(style),
        fillOpacity: style.fillOpacity === undefined ? 1 : style.fillOpacity,
        interactive: false
      });
      groups.topic.addLayer(path);
      addHatches(latlngs, style, "wb-topic", groups.topic);
      tag(path, { "data-topic": item.key });
    });
  }

  // 非面对象（线／点／多点）只按材料给的最简样式画，不扩展成符号引擎：
  // 缺样式就用中性默认，并把缺口记进图例（不静默丢弃）。
  function noteGeometryGap(text) {
    if (geometryGaps.indexOf(text) < 0) { geometryGaps.push(text); }
  }

  function addLine(layer) {
    (layer.features || []).forEach(function (f) {
      var style = f.style || {};
      var stroke = style.stroke || LINE_DEFAULT.stroke;
      var strokePx = style.strokePx || LINE_DEFAULT.strokePx;
      if (!style.stroke || !style.strokePx) {
        noteGeometryGap("线层「" + (layer.label || layer.key) + "」缺描边样式，用中性默认");
      }
      (f.paths || []).forEach(function (part) {
        if (!part || part.length < 2) { return; }
        var line = L.polyline(part.map(function (p) { return [p[1], p[0]]; }), {
          className: "wb-line",
          pane: "wb-geom",
          color: stroke,
          weight: Math.max(0.5, strokePx),
          opacity: 1,
          // 不简化：材料给的每个折点都要落到页面上。
          smoothFactor: 0,
          dashArray: style.dash || null,
          interactive: false
        });
        line.__face = { key: layer.key, regionKey: String(layer.key) + "|" + String(f.oid),
                        label: layer.label, oid: f.oid, name: f.name, area: null,
                        dm: f.dm || "", identity: f.identity || "", focus: false,
                        link: f.link || null, theme: theme, rings: null, holes: null };
        groups.geom.addLayer(line);
        tag(line, { "data-line-layer": layer.key, "data-line-oid": String(f.oid) });
      });
    });
  }

  function addPoint(layer) {
    (layer.features || []).forEach(function (f) {
      var style = f.style || {};
      var dot = style.dot || {};
      var color = dot.color || DOT_DEFAULT.color;
      var radius = dot.radiusPx || DOT_DEFAULT.radiusPx;
      if (!dot.color || !dot.radiusPx) {
        noteGeometryGap("点层「" + (layer.label || layer.key) + "」缺点样式，用中性默认");
      }
      var points = f.points;
      if (!points || !points.length) {
        points = (typeof f.x === "number" && typeof f.y === "number") ? [[f.x, f.y]] : [];
      }
      points.forEach(function (p, index) {
        var mark = L.circleMarker([p[1], p[0]], {
          className: "wb-point",
          pane: "wb-geom",
          radius: Math.max(1, radius),
          color: color,
          weight: 1,
          opacity: 1,
          fill: true,
          fillColor: color,
          fillOpacity: 1,
          interactive: false
        });
        mark.__face = { key: layer.key, regionKey: String(layer.key) + "|" + String(f.oid),
                        label: layer.label, oid: f.oid, name: f.name, area: null,
                        dm: f.dm || "", identity: f.identity || "", focus: false,
                        link: f.link || null, theme: theme, rings: null, holes: null };
        groups.geom.addLayer(mark);
        tag(mark, { "data-point-layer": layer.key, "data-point-oid": String(f.oid),
                    "data-point-index": String(index) });
      });
    });
  }

  function addVillage() {
    var style = VILLAGE_STYLE[theme] || {};
    (VILLAGE[theme] || []).forEach(function (rings) {
      rings.forEach(function (ring) {
        if (ring.length < 2) { return; }
        var line = L.polyline(ring.map(function (p) { return [p[1], p[0]]; }), {
          className: "wb-village",
          pane: "wb-village",
          color: style.stroke || "#ff0000",
          weight: Math.max(1, style.strokePx || 2.4),
          // 村界透明度取自快照，不再固定 0.95。
          opacity: style.opacity === undefined ? 1 : style.opacity,
          dashArray: style.dash || null,
          interactive: false
        });
        groups.village.addLayer(line);
      });
    });
  }


  // ------------------------------------------------------------------ 图面

  // 只画共同呈现：底图面、关注层、村界、图例，并同步 body 上的图面键。
  // 标记、标注、候选与避让的先后由任务侧编排（它们各自持有任务状态）。
  function renderBase() {
    // 重建底图前先废弃浏览状态与旧 defs 引用：旧面对象已经不在了，不能带着它们的
    // 轮廓、计时器和 mask 引号进入新底图。
    dim.token += 1;
    clearHoverTimer();
    dim.hoverKey = null;
    dim.hover = null;
    dim.click = null;
    if (browseLine) { map.removeLayer(browseLine); browseLine = null; }
    dim.regions = [];
    Object.keys(groups).forEach(function (name) {
      if (name === "frame" || name === "cand" || name === "hit") { return; }
      groups[name].clearLayers();
    });
    clearPins();
    var model = THEMES[theme] || {};
    geometryGaps = [];
    (model.layers || []).forEach(function (layer) {
      if (layer.role === "focus") {
        // 目标层的 draw 由 build 校验只能配面；这里不再走 addFace 的缺省分支。
        (layer.features || []).forEach(function (f) { addFace(f, layer, "focus"); });
      } else if (layer.draw === "fill") {
        (layer.features || []).forEach(function (f) { addFace(f, layer); });
      } else if (layer.draw === "line") {
        addLine(layer);
      } else if (layer.draw === "point") {
        addPoint(layer);
      } else {
        addTopic(layer);
      }
    });
    addVillage();
    rebuildDefs();
    renderLegend();
    // 目标清单与当前项都在框架手里：换图面后按新图面重铺命中面与红点，
    // 当前框与恢复区只在该项所属图面（keepOnThemeSwitch=true 时留在新图面）。
    renderTargets();
    renderPins();
    drawCurrent();
    paintInfo();
    layoutReveal();
    document.body.setAttribute("data-theme", theme);
  }

  function setLegendOpen(open) {
    els.legend.hidden = !open;
    els.legendToggle.setAttribute("aria-expanded", open ? "true" : "false");
    els.legendToggle.textContent = open ? "收起" : "图例与样式";
  }

  function renderLegend() {
    var model = THEMES[theme] || {};
    els.legend.textContent = "";
    var head = document.createElement("div");
    head.className = "lg-head";
    head.textContent = "图面符号：取自 " +
      (model.mxd ? String(model.mxd).split(/[\\/]/).pop() : "模板");
    els.legend.appendChild(head);
    // 「样式调节」放在标题下面：图例有 29 项时会滚，放到末尾就等于看不见。
    // 这一节集中放全部图示调节项，新项往里加一行，不再各占一处。
    els.legend.appendChild(stylePanel());
    var list = document.createElement("div");
    list.className = "lg-items";
    (model.legend || []).forEach(function (entry) { list.appendChild(legendItem(entry)); });
    els.legend.appendChild(list);
    // 目标层的图例行由框架自动出，任务 legendRows 接在后面；文字取层的 label。
    var auto = document.createElement("div");
    auto.className = "lg-marks lg-focus-marks";
    appendMarkRows(auto, focusLegendRows(model));
    if (auto.childNodes.length) { els.legend.appendChild(auto); }
    var marks = document.createElement("div");
    marks.className = "lg-marks";
    appendMarkRows(marks, task.legendRows ? task.legendRows() : []);
    els.legend.appendChild(marks);
    var gaps = (model.styleGaps || []).concat(geometryGaps);
    if (gaps.length) {
      var gap = document.createElement("div");
      gap.className = "lg-gap";
      gap.textContent = "样式缺口（如实列出，不冒充一致）：" + gaps.join("；");
      els.legend.appendChild(gap);
    }
    var renderMissing = (DATA.meta && DATA.meta.renderMissing) || {};
    // 「底图不完整」按当前图面的面层统计，层键取自数据本身，不写死具体层名。
    var faceLayer = fillLayerKey(model);
    if (faceLayer && Number(renderMissing[faceLayer] || 0)) {
      var incomplete = document.createElement("div");
      incomplete.className = "lg-gap";
      incomplete.textContent = "底图不完整：" + renderMissing[faceLayer] +
        " 条记录无法呈现（不画、不伪造轮廓）";
      els.legend.appendChild(incomplete);
    }
  }

  // -------------------------------------------------- 样式调节（只改本页呈现）

  // 一个面板、一组 id：底图淡化在首行（旧 id 不变），页面有目标时再列线宽、
  // 红点大小与红点显示。不做「注册表式」面板：新项就在这里加一行。
  function stylePanel() {
    var wrap = document.createElement("div");
    wrap.className = "lg-tune";
    var title = document.createElement("div");
    title.className = "lg-tune-head";
    title.textContent = "样式调节";
    wrap.appendChild(title);
    wrap.appendChild(dimControl());
    if (items().length) {
      wrap.appendChild(rangeControl({
        id: "wb-target-width", label: "目标线宽", testid: "wb-target-width",
        min: STYLE_LIMIT.width[0], max: STYLE_LIMIT.width[1], step: 0.1,
        value: styleState.targetWidth, digits: 1,
        title: "线越细整村视图越不挤；点描边手感的宽度不随它变",
        apply: function (value) { return setStyle({ targetWidth: value }); }
      }));
      wrap.appendChild(rangeControl({
        id: "wb-current-scale", label: "选中加粗", testid: "wb-current-scale",
        min: STYLE_LIMIT.scale[0], max: STYLE_LIMIT.scale[1], step: 0.1,
        value: styleState.currentScale, digits: 1,
        title: "当前目标与点选的底图面按线宽 × 这个倍数描边",
        apply: function (value) { return setStyle({ currentScale: value }); }
      }));
      wrap.appendChild(rangeControl({
        id: "wb-pin-size", label: "红点大小", testid: "wb-pin-size",
        min: STYLE_LIMIT.pin[0], max: STYLE_LIMIT.pin[1], step: 1,
        value: styleState.pinSize, digits: 0,
        title: "只改可见圆点，可点范围仍是 22px",
        apply: function (value) { return setStyle({ pinSize: value }); }
      }));
      wrap.appendChild(modeControl());
    }
    return wrap;
  }

  function rangeControl(spec) {
    var row = document.createElement("div");
    row.className = "lg-tune-row";
    var label = document.createElement("label");
    label.setAttribute("for", spec.id);
    label.textContent = spec.label;
    var input = document.createElement("input");
    input.type = "range";
    input.id = spec.id;
    input.setAttribute("data-testid", spec.testid);
    input.min = String(spec.min);
    input.max = String(spec.max);
    input.step = String(spec.step);
    input.value = String(spec.value);
    input.title = spec.title || "";
    var shown = document.createElement("span");
    shown.className = "lg-tune-val";
    shown.textContent = Number(spec.value).toFixed(spec.digits);
    input.addEventListener("input", function () {
      var value = spec.apply(Number(input.value));
      shown.textContent = Number(value).toFixed(spec.digits);
    });
    row.appendChild(label);
    row.appendChild(input);
    row.appendChild(shown);
    return row;
  }

  function modeControl() {
    var row = document.createElement("div");
    row.className = "lg-tune-row lg-tune-mode";
    var label = document.createElement("span");
    label.textContent = "红点显示";
    var wrap = document.createElement("span");
    wrap.className = "lg-tune-switch";
    [["current", "仅当前"], ["all", "全部"]].forEach(function (pair) {
      var button = document.createElement("button");
      button.type = "button";
      button.id = "wb-pin-mode-" + pair[0];
      button.setAttribute("data-pin-mode", pair[0]);
      button.setAttribute("data-testid", "wb-pin-mode-" + pair[0]);
      button.textContent = pair[1];
      button.className = styleState.pinMode === pair[0] ? "active" : "";
      button.addEventListener("click", function () { setStyle({ pinMode: pair[0] }); });
      wrap.appendChild(button);
    });
    // 容器带 wb-pin-mode 这个 id，验收与 task 都能定位「红点显示」这一组。
    wrap.id = "wb-pin-mode";
    row.appendChild(label);
    row.appendChild(wrap);
    return row;
  }

  // 图例里的淡化调节：只改这一页的呈现，不写库、不改判定、不进复制结果。
  function dimControl() {
    var row = document.createElement("div");
    row.className = "lg-dim";
    var label = document.createElement("label");
    label.setAttribute("for", "wb-dim");
    label.textContent = "底图淡化";
    var input = document.createElement("input");
    input.type = "range";
    input.id = "wb-dim";
    input.setAttribute("data-testid", "wb-dim");
    input.min = String(DIM_ALPHA_MIN);
    input.max = String(DIM_ALPHA_MAX);
    input.step = "0.05";
    input.value = String(dimAlpha);
    input.title = "向右更清楚（1.00 完全不淡化）";
    var shown = document.createElement("span");
    shown.className = "lg-dim-val";
    shown.textContent = dimAlpha.toFixed(2);
    input.addEventListener("input", function () {
      setDimAlpha(Number(input.value));
    });
    row.appendChild(label);
    row.appendChild(input);
    row.appendChild(shown);
    return row;
  }

  function setDimAlpha(value) {
    if (typeof value !== "number" || !isFinite(value)) { return dimAlpha; }
    dimAlpha = Math.max(DIM_ALPHA_MIN, Math.min(DIM_ALPHA_MAX, value));
    var input = document.getElementById("wb-dim");
    if (input && Number(input.value) !== dimAlpha) { input.value = String(dimAlpha); }
    if (els.legend) {
      var shown = els.legend.querySelector(".lg-dim-val");
      if (shown) { shown.textContent = dimAlpha.toFixed(2); }
    }
    applyDimMask(revealRegions());
    return dimAlpha;
  }

  function appendMarkRows(container, rows) {
    (rows || []).forEach(function (row) {
      var span = document.createElement("span");
      var swatch = document.createElement("i");
      swatch.className = row[2] === "dot" ? "lg-dot" : "lg-swatch";
      // 线用 border 画、点用 background 画，两处都要吃传入颜色；
      // 不传颜色时保留样式表里的默认（线 --frame、点 --pin）。
      if (row[1]) {
        if (row[2] === "dot") { swatch.style.background = row[1]; }
        else { swatch.style.borderColor = row[1]; }
      }
      if (row[2] !== "dot" && row[3]) { swatch.style.borderTopStyle = "dashed"; }
      span.appendChild(swatch);
      span.appendChild(document.createTextNode(row[0]));
      container.appendChild(span);
    });
  }

  // 目标层的图例行：一层一条线样，有红点时再一条点样。红点那一行的说法随
  // 「红点显示」变——只显示当前项时它不再是「位置」而是「当前目标」。
  function focusLegendRows(model) {
    var rows = [], hasPin = false, pinColor = FOCUS_PIN_COLOR, first = true;
    (model.layers || []).forEach(function (layer) {
      if (layer.role !== "focus") { return; }
      var ls = layer.style || {};
      rows.push([layer.label || layer.key, ls.stroke || FOCUS_STROKE, "line", ls.dash]);
      if (first) { pinColor = ls.stroke || FOCUS_PIN_COLOR; first = false; }
      (layer.features || []).forEach(function (f) { if (f.anchor) { hasPin = true; } });
    });
    items().forEach(function (item) {
      item.refs.forEach(function (ref) {
        var geom = geometryOf(ref);
        if (!geom) { return; }
        if (pinAnchor(geom)) { hasPin = true; }
        if (first) { pinColor = targetPinColor(geom); first = false; }
      });
    });
    if (hasPin && targetOpts.pinLegend) {
      rows.push([styleState.pinMode === "current" ? "红点：当前目标" : "红点：目标位置（可点）",
                 pinColor, "dot"]);
    }
    return rows;
  }

  // 目标层排在首位时不能拿它当「底图不完整」的层键：它不是底图。
  function fillLayerKey(model) {
    var layers = (model && model.layers) || [];
    for (var i = 0; i < layers.length; i++) {
      if (layers[i].role === "focus") { continue; }
      if (layers[i].draw === "fill") { return layers[i].key; }
    }
    return null;
  }

  function legendText(entry) {
    var name = document.createElement("span");
    name.textContent = (entry.name || "（未命名）") +
      (entry.note ? "（" + entry.note + "）" : "");
    return name;
  }

  function legendItem(entry) {
    var wrap = document.createElement("span");
    wrap.className = "lg-item";
    if (entry.note) { wrap.className += " lg-note"; }
    var swatch = document.createElement("i");
    // 线与点没有面填充：图例按材料给的最简形状画，不自造色块。
    if (entry.shape === "line") {
      swatch.className = "lg-line";
      swatch.style.borderTopColor = entry.stroke || LINE_DEFAULT.stroke;
      swatch.style.borderTopWidth = String(Math.max(1, entry.strokePx || 2)) + "px";
      if (entry.dash) { swatch.style.borderTopStyle = "dashed"; }
      wrap.appendChild(swatch);
      wrap.appendChild(legendText(entry));
      return wrap;
    }
    if (entry.shape === "dot") {
      swatch.className = "lg-dot";
      swatch.style.background = (entry.dot && entry.dot.color) || DOT_DEFAULT.color;
      wrap.appendChild(swatch);
      wrap.appendChild(legendText(entry));
      return wrap;
    }
    swatch.className = "lg-swatch";
    var paints = entry.paintLayers || [];
    var base = "";
    for (var i = paints.length - 1; i >= 0; i--) {
      if (paints[i].kind === "fill" && paints[i].fill) { base = paints[i].fill; break; }
    }
    if (!base) {
      var fills = entry.fills || [];
      base = fills.length ? fills[fills.length - 1].fill : "#E1E1E1";
    }
    swatch.style.backgroundColor = base;
    var hatch = null;
    for (var h = 0; h < paints.length; h++) {
      if (paints[h].kind === "hatch") { hatch = paints[h]; break; }
    }
    if (!hatch && entry.hatch) { hatch = entry.hatch; }
    if (hatch) {
      swatch.style.backgroundImage = "repeating-linear-gradient(" + (-(hatch.angle || 45)) +
        "deg," + hatch.color + " 0 1px,transparent 1px " +
        Math.max(3, hatch.separation_px) + "px)";
    }
    // 图例不随选择跳动、不额外淡化：用原符号的原不透明度，取消 0.25 的下限钳制。
    swatch.style.opacity = String(entry.fillOpacity === undefined ? 1 : entry.fillOpacity);
    swatch.style.borderColor = entry.stroke || "#333";
    wrap.appendChild(swatch);
    wrap.appendChild(legendText(entry));
    if (entry.note) { wrap.setAttribute("data-note", entry.kind || "note"); }
    return wrap;
  }

  // ------------------------------------------------------------------ 命中与消歧

  function entryKind(entry) {
    return String(entry || "").split("|")[0];
  }

  function parseFace(entry) {
    var parts = String(entry || "").split("|");
    return { kind: "face", layer: parts[1], oid: parts[2] };
  }

  function entriesAt(x, y) {
    // 真实命中分两拨收：带 `data-entry` 的图元，与带 entry 的标注。
    // 标注优先级最低——块号现在可点，它压在候选徽标或别的框线上时不能把原来的直达动作
    // 变成两项菜单；只有「这一点上只有这个标注」时，才由它来选中。
    var hits = [], labelHits = [];
    function push(list, entry) {
      if (entry && list.indexOf(entry) < 0) { list.push(entry); }
    }
    var stack = document.elementsFromPoint ? document.elementsFromPoint(x, y) : [];
    for (var i = 0; i < stack.length; i++) {
      var node = stack[i];
      if (!node || !node.closest) { continue; }
      var hit = node.closest("[data-entry]");
      if (hit) {
        push(hit.hasAttribute("data-label-entry") ? labelHits : hits,
             hit.getAttribute("data-entry"));
      }
      var face = node.closest("[data-face-oid]");
      if (face) {
        push(hits, "face|" + face.getAttribute("data-face-layer") + "|" +
                   face.getAttribute("data-face-oid"));
      }
    }
    var found = hits.slice();
    var others = hits.filter(function (entry) { return entryKind(entry) !== "face"; });
    if (!others.length) { labelHits.forEach(function (entry) { push(found, entry); }); }
    // 可见红点的命中区比圆点大（旧版是 11px 方框）：半径内的入口按距离排在真实命中之后。
    // 隐藏的红点不在 `pins` 里，也就不会被这里的半径算进来。
    var near = [];
    pins.forEach(function (row) {
      var el = row.pin.getElement();
      if (!el) { return; }
      var box = el.getBoundingClientRect();
      if (Math.abs(x - box.left) <= 11 && Math.abs(y - box.top) <= 11) {
        near.push({ entry: row.entry, d: Math.hypot(x - box.left, y - box.top) });
      }
    });
    // 任务标记的半径命中接在后面（排序只在同一层内比较，视觉层次仍优先于距离）。
    (task.near ? task.near(x, y) : []).forEach(function (item) { near.push(item); });
    near.sort(function (a, b) { return a.d - b.d; });
    near.forEach(function (item) { push(found, item.entry); });
    return found;
  }

  // 面是只读浏览；其余入口都由任务处理（problem／cand 等由任务定义）
  function actionableEntries(entries) {
    return entries.filter(function (entry) { return entryKind(entry) !== "face"; });
  }

  // 点击时先取「这一点上有哪些可点对象」：多个就列出来让用户点，不默认任何一项。
  function resolveClick(event, preferred) {
    var point = pointerPoint(event);
    if (!point) { return preferred ? { act: entryKind(preferred), entry: preferred } : null; }
    var actionable = actionableEntries(entriesAt(point[0], point[1]));
    if (!actionable.length) {
      return preferred ? { act: entryKind(preferred), entry: preferred } : null;
    }
    if (actionable.length === 1) {
      return { act: entryKind(actionable[0]), entry: actionable[0] };
    }
    openMenu(actionable, point);
    return null;
  }

  function pointerPoint(event) {
    var dom = event && (event.originalEvent || event);
    if (dom && typeof dom.clientX === "number" && (dom.clientX || dom.clientY)) {
      return [dom.clientX, dom.clientY];
    }
    var ll = event && event.latlng;
    if (!ll) { return null; }
    var pt = map.latLngToContainerPoint(ll);
    var rect = map.getContainer().getBoundingClientRect();
    return [rect.left + pt.x, rect.top + pt.y];
  }

  // 消歧菜单的文案：目标清单里的项用自己的 label（材料/任务给的那句话），
  // 其余入口交给任务的 entryLabel。
  function labelForEntry(entry) {
    var item = itemByEntry(entry);
    if (item) { return item.label; }
    return task.entryLabel ? task.entryLabel(entry) : entry;
  }

  function openMenu(entries, point) {
    els.menu.textContent = "";
    var head = document.createElement("p");
    head.className = "wb-menu-head";
    head.textContent = "这里叠着 " + entries.length + " 个可点对象，先选一个（不默认任何一项）";
    els.menu.appendChild(head);
    entries.forEach(function (entry) {
      var kind = entryKind(entry);
      if (kind === "face") { return; }
      var button = document.createElement("button");
      button.type = "button";
      button.setAttribute("data-act", task.entryAct ? task.entryAct(entry) : kind);
      button.setAttribute("data-entry", entry);
      button.textContent = labelForEntry(entry);
      button.addEventListener("click", function () {
        closeMenu();
        handleEntry({ act: kind, entry: entry });
      });
      els.menu.appendChild(button);
    });
    var cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "wb-menu-cancel";
    cancel.setAttribute("data-act", "cancel");
    cancel.textContent = "关闭（不改任何答复）";
    cancel.addEventListener("click", function () { closeMenu(); });
    els.menu.appendChild(cancel);

    var rect = map.getContainer().getBoundingClientRect();
    els.menu.hidden = false;
    menuOpen = true;
    var width = els.menu.offsetWidth;
    var height = els.menu.offsetHeight;
    var left = Math.min(Math.max(8, point[0] - rect.left), Math.max(8, rect.width - width - 8));
    var top = Math.min(Math.max(8, point[1] - rect.top), Math.max(8, rect.height - height - 8));
    els.menu.style.left = left + "px";
    els.menu.style.top = top + "px";
    document.body.setAttribute("data-menu", "1");
  }

  function closeMenu() {
    els.menu.hidden = true;
    els.menu.textContent = "";
    menuOpen = false;
    document.body.removeAttribute("data-menu");
  }

  function dispatch(action) {
    if (task.onEntry) { task.onEntry(action); }
  }

  function stopLeaflet(event) {
    if (!event) { return; }
    if (event.originalEvent) { L.DomEvent.stopPropagation(event.originalEvent); }
    else if (event.stopPropagation) { event.stopPropagation(); }
  }

  // ------------------------------------------------------------------ labels

  function buildLabels() {
    labels.forEach(function (row) { if (row.marker) { map.removeLayer(row.marker); } });
    labels = [];
    var items = [];
    (task.labels ? task.labels() : []).forEach(function (item) { items.push(item); });
    var model = THEMES[theme] || {};
    (model.layers || []).forEach(function (layer) {
      var prio = layer.draw === "hatch" ? 0 : 1;
      (layer.features || []).forEach(function (f) {
        if (!f.name || !f.anchor) { return; }
        items.push({ kind: layer.draw === "hatch" ? "zone" : "land", text: f.name,
                     x: f.anchor[0], y: f.anchor[1], anchors: f.anchors || [f.anchor],
                     rings: flatRings(f), prio: prio, area: f.area || 0 });
      });
    });
    items.forEach(function (item) {
      var marker = L.marker([item.y, item.x], {
        icon: L.divIcon({
          className: "wb-label wb-label-" + item.kind,
          html: "<span>" + esc(item.text) + "</span>",
          iconSize: [0, 0],
          iconAnchor: [0, 0]
        }),
        keyboard: false,
        // 带 entry 的标注（如块号）也是图上入口：点它等于点那一项，走同一条消歧路径。
        interactive: !!item.entry
      });
      if (item.entry) {
        marker.on("click", function (event) {
          stopLeaflet(event);
          var picked = resolveClick(event, item.entry);
          if (picked) { handleEntry(picked); }
        });
      }
      marker.addTo(map);
      if (item.entry) {
        tag(marker, { "data-entry": item.entry, "data-label-entry": String(item.entry) });
      }
      labels.push({ marker: marker, el: null, item: item, w: 0, h: 0,
                    bbox: item.rings ? ringsBBox(item.rings) : null });
    });
    // 标注尺寸在这里一次量完：此刻全部标注可见、尚未做避让摆放，量完才算完，
    // 只触发一次同步布局；thinLabels 只读这份缓存（量不到的行由它开头集中补量）。
    labels.forEach(function (row) {
      row.el = row.marker.getElement();
      if (!row.el) { return; }
      var span = row.el.firstChild;
      row.w = span ? span.offsetWidth : 0;
      row.h = span ? span.offsetHeight : 0;
    });
  }

  function valueOf(value) {
    return typeof value === "function" ? value() : value;
  }

  function effectivePriority(item) {
    return valueOf(item.prio);
  }

  function thinLabels() {
    var size = map.getSize();
    var boxes = [];
    var placed = 0, skipped = 0, off = 0;
    var rect = map.getContainer().getBoundingClientRect();
    // 尺寸已在 buildLabels 末尾量好；缓存为 0 的行（量时地图区被收起等）在这里
    // 集中补量一次：先读后写，不与下面的摆放写交替。
    var unmeasured = [];
    labels.forEach(function (row) {
      if (row.w && row.h) { return; }
      if (!row.el) { row.el = row.marker.getElement(); }
      if (!row.el) { return; }
      var span = row.el.firstChild;
      unmeasured.push([row, span ? span.offsetWidth : 0, span ? span.offsetHeight : 0]);
    });
    unmeasured.forEach(function (entry) { entry[0].w = entry[1]; entry[0].h = entry[2]; });
    // 可点入口的占用区先进盒：名称不能盖住入口标记与当前对象中心
    (task.occupy ? task.occupy() : []).forEach(function (box) {
      boxes.push([box[0] - rect.left, box[1] - rect.top,
                  box[2] - rect.left, box[3] - rect.top]);
    });
    // 可见红点的占用区由框架自己并入：任务不必知道框架画了几个红点。
    pins.forEach(function (entry) {
      var el = entry.pin.getElement();
      if (!el) { return; }
      var box = el.getBoundingClientRect();
      boxes.push([box.left - 13 - rect.left, box.top - 13 - rect.top,
                  box.left + 13 - rect.left, box.top + 13 - rect.top]);
    });
    var focus = task.focusBox ? task.focusBox() : null;
    if (focus) { boxes.push(focus); }
    var queue = labels.slice().sort(function (a, b) {
      var pa = effectivePriority(a.item), pb = effectivePriority(b.item);
      if (pa !== pb) { return pa - pb; }
      return (b.item.area || 0) - (a.item.area || 0);
    });
    for (var i = 0; i < queue.length; i++) {
      var row = queue[i];
      if (!row.el) { row.el = row.marker.getElement(); }
      if (!row.el) { skipped++; continue; }
      var w = row.w, h = row.h;
      var pad = 2;   // 亚像素宽度会让「刚好相接」变成贴字，留 2px 余量
      var anchors = row.item.anchors || [];
      if (!anchors.length) { anchors = [[row.item.x, row.item.y]]; }
      var spots = [];
      for (var k = 0; k < anchors.length; k++) {
        var probe = map.latLngToContainerPoint([anchors[k][1], anchors[k][0]]);
        if (probe.x >= w / 2 + 2 && probe.y >= h / 2 + 2 &&
            probe.x <= size.x - w / 2 - 2 && probe.y <= size.y - h / 2 - 2) {
          spots.push({ pt: probe, ll: [anchors[k][1], anchors[k][0]] });
        }
      }
      // 锚点全在视野外、但视野中心落在该面里：就地给个空位，否则放大后没有地名。
      // 先用外接框排除：探测点不在框内必然不在面内，被跳过的面本来就得不到位置。
      if (!spots.length && row.item.rings) {
        var hull = row.bbox || null;
        var offsets = [[0, 0], [0, 34], [0, -34], [70, 0], [-70, 0], [0, 68], [0, -68]];
        for (var o = 0; o < offsets.length; o++) {
          var ll = map.containerPointToLatLng([size.x / 2 + offsets[o][0],
                                               size.y / 2 + offsets[o][1]]);
          if (hull && (ll.lng < hull[0] || ll.lng > hull[2] ||
                       ll.lat < hull[1] || ll.lat > hull[3])) { continue; }
          if (!pointInRings([ll.lng, ll.lat], row.item.rings)) { continue; }
          spots.push({ pt: map.latLngToContainerPoint(ll), ll: ll });
        }
      }
      if (!spots.length) {
        row.marker.setLatLng([anchors[0][1], anchors[0][0]]);
        markOff(row, "offscreen");
        off++;
        continue;
      }
      var forced = !!valueOf(row.item.force);
      var placedHere = null;
      for (var s1 = 0; s1 < spots.length; s1++) {
        var spot = spots[s1];
        var box = [spot.pt.x - w / 2 - pad, spot.pt.y - h / 2 - pad,
                   spot.pt.x + w / 2 + pad, spot.pt.y + h / 2 + pad];
        var clash = false;
        for (var j = 0; j < boxes.length; j++) {
          var other = boxes[j];
          if (!(box[2] < other[0] || box[0] > other[2] ||
                box[3] < other[1] || box[1] > other[3])) { clash = true; break; }
        }
        if (clash && !forced) { continue; }
        placedHere = { box: box, ll: spot.ll };
        break;
      }
      if (!placedHere) {
        row.marker.setLatLng([anchors[0][1], anchors[0][0]]);
        markOff(row, "overlap");
        skipped++;
        continue;
      }
      row.marker.setLatLng(placedHere.ll);
      markOff(row, "");
      boxes.push(placedHere.box);
      placed++;
    }
    labelStats = { placed: placed, skipped: skipped, offscreen: off };
    document.body.setAttribute("data-labels-placed", String(placed));
    document.body.setAttribute("data-labels-skipped", String(skipped));
    document.body.setAttribute("data-labels-offscreen", String(off));
  }

  function pointInRings(point, rings) {
    var inside = false;
    for (var r = 0; r < rings.length; r++) {
      var ring = rings[r];
      for (var i = 0, n = ring.length; i < n; i++) {
        var a = ring[i], b = ring[(i + 1) % n];
        if ((a[1] > point[1]) !== (b[1] > point[1])) {
          var cross = (b[0] - a[0]) * (point[1] - a[1]) / (b[1] - a[1]) + a[0];
          if (point[0] < cross) { inside = !inside; }
        }
      }
    }
    return inside;
  }

  function markOff(row, reason) {
    if (!row.el) { return; }
    if (!reason) {
      row.el.classList.remove("wb-label-off");
      row.el.removeAttribute("data-hidden");
      return;
    }
    row.el.classList.add("wb-label-off");
    row.el.setAttribute("data-hidden", reason);
  }

  // ------------------------------------------------------------------ 视图

  function windowZoom(side) {
    var size = map.getSize();
    var span = Math.min(size.x, size.y);
    return Math.log(Math.max(span, 1) / Math.max(side, 0.001)) / Math.LN2;
  }

  function updateResolution() {
    var ppm = Math.pow(2, map.getZoom());
    els.res.textContent = ppm >= 1 ? ppm.toFixed(2) + " px/m" : (1 / ppm).toFixed(2) + " m/px";
    els.res.setAttribute("data-ppm", ppm.toFixed(4));
    document.body.setAttribute("data-ppm", ppm.toFixed(4));
  }

  function syncZoom(zoom) {
    if (!els.zoom) { return; }
    var value = zoom === undefined ? map.getZoom() : zoom;
    if (String(els.zoom.value) !== String(Math.round(value * 100) / 100)) {
      els.zoom.value = String(value);
    }
  }

  function fitAll() {
    // 滑块拖动中可能留有待提交值：先提交再读地图状态，旧帧不再覆盖这里的视野。
    commitPendingZoom();
    map.fitBounds(DATA.extent, { padding: [12, 12], animate: false });
    updateResolution();
    syncZoom();
    // 标注避让已随本次 fitBounds 的 moveend 跑过，不重跑。
  }

  function centerOn(anchor, side) {
    if (!anchor) { return; }
    commitPendingZoom();
    var zoom = windowZoom(side || 10);
    map.setView([anchor[1], anchor[0]], zoom, { animate: false });
    updateResolution();
    syncZoom();
    // 标注避让已随本次 setView 的 moveend 跑过，不重跑。
  }

  // 手机单列布局里图在上、任务内容在下：从清单点一项或翻页时，图往往已经滚出屏，
  // 改完一块要手动上滑才看得见几何。只在地图基本不可见时才把页面拉回来，
  // 已看得见时不动——否则在图上点选也会跳一下。
  // 是不是单列，按「图面占不占满整行」判，不复制 CSS 里的断点数字。
  function revealMap() {
    var wrap = document.querySelector(".wb-map-wrap");
    if (!wrap) { return; }
    var box = wrap.getBoundingClientRect();
    if (box.width < window.innerWidth - 8) { return; }
    var seen = Math.min(box.bottom, window.innerHeight) - Math.max(box.top, 0);
    if (seen >= box.height * 0.6) { return; }
    var offset = window.pageYOffset || document.documentElement.scrollTop || 0;
    window.scrollTo(0, Math.max(0, box.top + offset - 6));
  }

  // ------------------------------------------------------------------ 淡化与局部恢复

  // 两个互斥的绘制区：常态底图乘 DIM_ALPHA 并被 mask 排除恢复区；恢复副本只在
  // 恢复区内可见。不在仍可见的淡化面上再叠一张原面（半透明底色会因此叠深）。
  var dim = {
    gen: 0,
    mask: null,
    white: null,
    clip: null,
    regions: [],
    click: null,
    // 悬停面只用于说明框：不参与恢复区、不画描边，也不改点击态。
    hover: null,
    hoverKey: null,
    tipSuppressed: null,
    timer: null,
    token: 0,
    copies: []
  };
  var SVG_NS = "http://www.w3.org/2000/svg";
  var browseLine = null;

  function svgEl(name) {
    return document.createElementNS(SVG_NS, name);
  }

  function paneParts(name) {
    var pane = map.getPane("wb-" + name);
    if (!pane) { return null; }
    var svg = pane.querySelector("svg");
    if (!svg) { return null; }
    var group = svg.querySelector("g");
    if (!group) { return null; }
    var reveal = svg.querySelector("g[data-wb-reveal]");
    if (!reveal) {
      reveal = svgEl("g");
      reveal.setAttribute("data-wb-reveal", "1");
      reveal.setAttribute("pointer-events", "none");
      svg.appendChild(reveal);
    }
    return { svg: svg, group: group, reveal: reveal };
  }

  // mask／clip 每次重建底图都换一套 id：旧 defs 引用不会跟新图面混用。
  function rebuildDefs() {
    var holder = svgDefs();
    if (!holder) { return; }
    if (dim.mask && dim.mask.parentNode) { dim.mask.parentNode.removeChild(dim.mask); }
    if (dim.clip && dim.clip.parentNode) { dim.clip.parentNode.removeChild(dim.clip); }
    dim.gen += 1;
    var extent = 100000;
    dim.mask = svgEl("mask");
    dim.mask.setAttribute("id", "wb-dim-mask-" + dim.gen);
    dim.mask.setAttribute("maskUnits", "userSpaceOnUse");
    dim.mask.setAttribute("maskContentUnits", "userSpaceOnUse");
    dim.mask.setAttribute("x", String(-extent));
    dim.mask.setAttribute("y", String(-extent));
    dim.mask.setAttribute("width", String(extent * 2));
    dim.mask.setAttribute("height", String(extent * 2));
    dim.white = svgEl("rect");
    dim.white.setAttribute("x", String(-extent));
    dim.white.setAttribute("y", String(-extent));
    dim.white.setAttribute("width", String(extent * 2));
    dim.white.setAttribute("height", String(extent * 2));
    dim.white.setAttribute("fill", "#ffffff");
    dim.mask.appendChild(dim.white);
    holder.appendChild(dim.mask);
    dim.clip = svgEl("clipPath");
    dim.clip.setAttribute("id", "wb-reveal-clip-" + dim.gen);
    dim.clip.setAttribute("clipPathUnits", "userSpaceOnUse");
    holder.appendChild(dim.clip);
    dim.copies = [];
  }

  // 一个对象的全部环合成一条 even-odd 路径：孔洞与多部件都按真实轮廓走。
  // 不同对象各自一条路径，不能用一条 even-odd 路径拼所有对象，否则重叠处会互相抵消。
  function regionPath(feature) {
    var out = [];
    flatRings(feature).forEach(function (ring) {
      for (var i = 0; i < ring.length; i++) {
        var pt = map.latLngToLayerPoint([ring[i][1], ring[i][0]]);
        out.push((i === 0 ? "M" : "L") + pt.x.toFixed(2) + " " + pt.y.toFixed(2));
      }
      out.push("Z");
    });
    return out.join("");
  }

  function applyDimMask(regions) {
    BASE_PANES.forEach(function (name) {
      var parts = paneParts(name);
      if (!parts) { return; }
      // 常态浓度是无条件的：底图始终按 MXD 原不透明度乘当前系数，只有恢复区开洞。
      parts.group.setAttribute("opacity", String(dimAlpha));
      if (!regions.length) {
        parts.group.removeAttribute("mask");
        return;
      }
      parts.group.setAttribute("mask", "url(#" + dim.mask.getAttribute("id") + ")");
    });
    while (dim.mask.childNodes.length > 1) { dim.mask.removeChild(dim.mask.lastChild); }
    regions.forEach(function (region) {
      var path = svgEl("path");
      path.setAttribute("d", regionPath(region));
      path.setAttribute("fill", "#000000");
      path.setAttribute("fill-rule", "evenodd");
      dim.mask.appendChild(path);
    });
  }

  function applyClip(regions) {
    while (dim.clip.firstChild) { dim.clip.removeChild(dim.clip.firstChild); }
    regions.forEach(function (region) {
      var path = svgEl("path");
      path.setAttribute("d", regionPath(region));
      path.setAttribute("clip-rule", "evenodd");
      dim.clip.appendChild(path);
    });
    BASE_PANES.forEach(function (name) {
      var parts = paneParts(name);
      if (!parts) { return; }
      if (regions.length) {
        parts.reveal.setAttribute("clip-path", "url(#" + dim.clip.getAttribute("id") + ")");
      } else {
        parts.reveal.removeAttribute("clip-path");
      }
    });
  }

  // 恢复副本：只复制与恢复区相交的底图图元，去掉入口属性与逻辑要素类，
  // 不克隆 DOM id、不注册 Leaflet 事件、不参与消歧。
  function buildCopies(regions) {
    BASE_PANES.forEach(function (name) {
      var parts = paneParts(name);
      if (parts) { parts.reveal.textContent = ""; }
    });
    dim.copies = [];
    if (!regions.length) { return; }
    var bounds = null;
    regions.forEach(function (region) {
      flatRings(region).forEach(function (ring) {
        ring.forEach(function (pt) {
          var ll = L.latLng(pt[1], pt[0]);
          bounds = bounds ? bounds.extend(ll) : L.latLngBounds(ll, ll);
        });
      });
    });
    if (!bounds) { return; }
    BASE_PANES.forEach(function (name) {
      var parts = paneParts(name);
      if (!parts) { return; }
      groups[name].eachLayer(function (layer) {
        if (!layer.getBounds || !layer._path) { return; }
        if (!bounds.intersects(layer.getBounds())) { return; }
        var copy = layer._path.cloneNode(false);
        ["class", "data-face-oid", "data-face-layer", "data-entry",
         "data-topic", "data-hatch", "tabindex"].forEach(function (attr) {
          copy.removeAttribute(attr);
        });
        // 去掉 class 就丢了 `path.wb-face{vector-effect:non-scaling-stroke}`：
        // 副本描边会随缩放变粗，和底图对不上。属性写在节点上，缩放前后一致。
        copy.setAttribute("vector-effect", "non-scaling-stroke");
        copy.setAttribute("pointer-events", "none");
        parts.reveal.appendChild(copy);
        dim.copies.push({ layer: layer, node: copy });
      });
    });
  }

  // 当前项自己的面状恢复区（键一律 `层|OID`）。当前块的原色恢复由框架按目标清单给，
  // 不经过任务的 `setRevealRegions`；判断「这面是不是已经有自己的轮廓」时也要算上它，
  // 否则点当前块框内会再叠一层蓝边。
  function currentFaceRegions() {
    var out = [];
    var item = itemOf(selectedKey);
    if (!item) { return out; }
    (item.refs || []).forEach(function (ref) {
      var geom = geometryOf(ref);
      if (!geom || geom.draw === "line" || geom.draw === "point") { return; }
      if (!geom.rings || !geom.rings.length) { return; }
      out.push({ key: String(geom.layer) + "|" + String(geom.oid), geom: geom,
                 rings: geom.rings, holes: geom.holes });
    });
    return out;
  }

  function isTaskRegion(key) {
    for (var i = 0; i < dim.regions.length; i++) {
      if (dim.regions[i].key === key) { return true; }
    }
    var mine = currentFaceRegions();
    for (var j = 0; j < mine.length; j++) {
      if (mine[j].key === key) { return true; }
    }
    return false;
  }

  function revealRegions() {
    var out = [];
    var seen = Object.create(null);
    function push(region) {
      if (!region || !region.rings || !region.rings.length) { return; }
      if (region.theme && region.theme !== theme) { return; }
      var key = String(region.key || "");
      if (!key || seen[key]) { return; }
      seen[key] = true;
      out.push({ key: key, theme: region.theme || theme, rings: region.rings,
                 holes: region.holes });
    }
    dim.regions.forEach(push);
    // 当前项的恢复区：keepOnThemeSwitch 为真时有意不按图面过滤（手动切图面后框与恢复区
    // 都留在新图面上，新旧对比不用重找）；审批台为假，当前块只在它所属图面恢复。
    // 线、点目标不进面状恢复区（现行规则）。
    currentFaceRegions().forEach(function (row) {
      push({ key: row.key, theme: targetOpts.keepOnThemeSwitch ? null : row.geom.theme,
             rings: row.rings, holes: row.holes });
    });
    // 悬停不进来：悬停只出说明框，恢复区只属点击（以及任务给的当前／候选）。
    // 点击面按 `layer|oid` 入表：与任务区同一口径才能去重——否则点当前块时同一块几何
    // 进两次，且所有点击都用层名当键，`seen` 会把后到的恢复区一律吃掉。
    if (dim.click) {
      push({ key: dim.click.regionKey, theme: dim.click.theme,
             rings: dim.click.rings, holes: dim.click.holes });
    }
    return out;
  }

  function layoutReveal() {
    if (!dim.mask || !dim.mask.ownerDocument) { rebuildDefs(); }
    var regions = revealRegions();
    buildCopies(regions);
    applyClip(regions);
    applyDimMask(regions);
    document.body.setAttribute("data-dim", regions.length ? "1" : "0");
    document.body.setAttribute("data-reveal", String(regions.length));
    return regions.length;
  }

  // Leaflet 的尺寸变化可能把重投影放到下一帧：先立即重画，再在下一帧补一次，
  // 免得副本停在旧坐标上。开销只有一次属性写入与少量 clone。
  var revealFrame = null;
  function scheduleReveal() {
    layoutReveal();
    if (revealFrame || typeof window.requestAnimationFrame !== "function") { return; }
    revealFrame = window.requestAnimationFrame(function () {
      revealFrame = null;
      layoutReveal();
    });
  }

  // 任务侧只给「哪些对象要恢复」；点击／悬停由框架自己合并，任务不必知道。
  function setRevealRegions(regions) {
    dim.regions = (regions || [])
      .filter(function (item) { return item && item.rings && item.rings.length; })
      .map(function (item) {
        return { key: String(item.key || ""), theme: item.theme || null,
                 rings: item.rings, holes: item.holes };
      });
    return layoutReveal();
  }

  // ------------------------------------------------------------------ 目标清单与当前项

  // 目标并集：面取全部环，线取全部折点，点取全部点位；锚点一并计入。
  function targetBounds(geom) {
    var bounds = L.latLngBounds([]);
    function add(x, y) {
      if (typeof x === "number" && typeof y === "number" && isFinite(x) && isFinite(y)) {
        bounds.extend([y, x]);
      }
    }
    (geom.rings || []).forEach(function (ring) {
      ring.forEach(function (p) { add(p[0], p[1]); });
    });
    (geom.paths || []).forEach(function (part) {
      (part || []).forEach(function (p) { add(p[0], p[1]); });
    });
    (geom.points || []).forEach(function (p) { add(p[0], p[1]); });
    if (geom.anchor) { add(geom.anchor[0], geom.anchor[1]); }
    add(geom.x, geom.y);
    return bounds.isValid() ? bounds : null;
  }

  function unionTargetBounds(geoms) {
    var union = null;
    geoms.forEach(function (geom) {
      var box = targetBounds(geom);
      if (!box) { return; }
      union = union ? union.extend(box) : box;
    });
    return union;
  }

  function fitTargets(geoms, opts) {
    var options = opts || {};
    var bounds = unionTargetBounds(geoms);
    if (!bounds) { return false; }
    commitPendingZoom();
    var pad = typeof options.pad === "number" ? options.pad : FOCUS_PAD;
    // 标准视窗与 centerOn 同口径：并集比它小时按它居中，不把人拉到贴脸的缩放。
    var standard = windowZoom(FOCUS_WINDOW_M);
    map.fitBounds(bounds, { padding: [pad, pad], animate: false, maxZoom: standard });
    updateResolution();
    syncZoom();
    // 标注避让与恢复区已随本次 fitBounds 的 moveend 跑过，不重跑。
    return true;
  }

  // ref 的几何：内联几何（任务直接给）优先，否则按 {theme, layer, oid} 从材料查。
  // 审批台走内联（不改它现有的 payload）；看台走引用。两种写法在下面一律摊成同一个形状。
  function geometryOf(ref) {
    if (!ref) { return null; }
    if (ref.theme === undefined || ref.layer === undefined || ref.oid === undefined) {
      return null;
    }
    var inline = (ref.rings && ref.rings.length) || (ref.paths && ref.paths.length) ||
      (ref.points && ref.points.length) || typeof ref.x === "number";
    if (inline) {
      return {
        theme: ref.theme, layer: ref.layer, oid: ref.oid, role: "target",
        draw: ref.draw || (ref.rings ? "fill" : (ref.paths ? "line" : "point")),
        rings: ref.rings || null, holes: ref.holes || null,
        paths: ref.paths || null, points: ref.points || null,
        x: ref.x, y: ref.y, anchor: ref.anchor || null,
        style: ref.style || {}, layerStyle: {},
        label: "", name: "", area: null, dm: "", link: null
      };
    }
    return lookupTarget(ref);
  }

  function pinAnchor(geom) {
    if (!geom) { return null; }
    if (geom.anchor) { return geom.anchor; }
    if (typeof geom.x === "number" && typeof geom.y === "number") { return [geom.x, geom.y]; }
    if (geom.points && geom.points.length) { return geom.points[0]; }
    return null;
  }

  // 没调 setTargets 的页面：按 `role="focus"` 的要素自动成项（key 用材料键）。
  // 这些项没有清单可联动，但图上选中、定位、样式调节照常生效。
  function autoItems() {
    if (autoTargets) { return autoTargets; }
    var out = [];
    Object.keys(THEMES).forEach(function (themeId) {
      var model = THEMES[themeId] || {};
      (model.layers || []).forEach(function (layer) {
        if (layer.role !== "focus") { return; }
        (layer.features || []).forEach(function (f) {
          out.push({
            key: String(themeId) + "|" + String(layer.key) + "|" + String(f.oid),
            label: f.name || layer.label || String(f.oid),
            refs: [{ theme: themeId, layer: layer.key, oid: f.oid }],
            entry: null, view: null
          });
        });
      });
    });
    autoTargets = out;
    return out;
  }

  // 空清单是「没有目标」，不是「没登记」：只有从没调过 setTargets 的页面才自动成项。
  function items() { return targetsRegistered ? targets : autoItems(); }

  function itemOf(key) {
    if (key === null || key === undefined) { return null; }
    var list = items();
    for (var i = 0; i < list.length; i++) {
      if (String(list[i].key) === String(key)) { return list[i]; }
    }
    return null;
  }

  // 图上的入口字符串：缺省 `target|<key>`；任务可给 entry 覆盖（审批台用 problem|<id>）。
  function entryOfItem(item) { return item.entry || ("target|" + item.key); }

  function itemByEntry(entry) {
    var list = items();
    for (var i = 0; i < list.length; i++) {
      if (entryOfItem(list[i]) === entry) { return list[i]; }
    }
    return null;
  }

  function locatedRefs(item) {
    var out = [];
    (item ? item.refs : []).forEach(function (ref) {
      var geom = geometryOf(ref);
      if (geom) { out.push({ ref: ref, geom: geom }); }
    });
    return out;
  }

  function normalizeItems(list) {
    var out = [];
    (list || []).forEach(function (item) {
      if (!item || item.key === undefined || item.key === null) { return; }
      out.push({
        key: String(item.key),
        label: (item.label === undefined || item.label === null) ? String(item.key)
          : String(item.label),
        refs: (item.refs || []).filter(function (ref) {
          return ref && ref.theme !== undefined && ref.layer !== undefined &&
            ref.oid !== undefined;
        }),
        entry: item.entry ? String(item.entry) : null,
        view: item.view || null
      });
    });
    return out;
  }

  // 登记目标清单：顺序＝全清单顺序（前后切换与「下一项」都按它）。
  // opts 认五项：hit（area｜stroke）、step（list｜all）、keepOnThemeSwitch、
  // pinLegend（false 时框架不出自动红点行，页面自己写）、hoverTarget（false 时悬停不认目标）。
  function setTargets(list, opts) {
    targets = normalizeItems(list);
    targetsRegistered = true;
    var options = opts || {};
    if (options.hit === "area" || options.hit === "stroke") { targetOpts.hit = options.hit; }
    if (options.step === "list" || options.step === "all") { targetOpts.step = options.step; }
    if (typeof options.keepOnThemeSwitch === "boolean") {
      targetOpts.keepOnThemeSwitch = options.keepOnThemeSwitch;
    }
    if (typeof options.pinLegend === "boolean") { targetOpts.pinLegend = options.pinLegend; }
    if (typeof options.hoverTarget === "boolean") {
      targetOpts.hoverTarget = options.hoverTarget;
    }
    renderTargets();
    if (selectedKey !== null && !itemOf(selectedKey)) {
      // 当前项被移出清单：走完整的清除路径（框、恢复区、「无法定位」提示、清单选中态，
      // 并让任务收到 onSelect(null)）。只把 key 置空会留下不该留的框和提示。
      select(null, { via: "api" });
    } else {
      renderPins();
      drawCurrent();
      markList();
      updateSteps();
    }
    // 清单变了，图例与样式面板也跟着变：先 renderBase 后 setTargets 的页面原本没有
    // 线宽／红点两项，就是这里补上的。
    renderLegend();
    return targets.length;
  }

  function setStyle(values) {
    var next = values || {};
    if (next.targetWidth !== undefined && isFinite(next.targetWidth)) {
      styleState.targetWidth = Math.max(STYLE_LIMIT.width[0],
        Math.min(STYLE_LIMIT.width[1], Number(next.targetWidth)));
    }
    if (next.pinSize !== undefined && isFinite(next.pinSize)) {
      styleState.pinSize = Math.max(STYLE_LIMIT.pin[0],
        Math.min(STYLE_LIMIT.pin[1], Number(next.pinSize)));
    }
    if (next.currentScale !== undefined && isFinite(next.currentScale)) {
      styleState.currentScale = Math.max(STYLE_LIMIT.scale[0],
        Math.min(STYLE_LIMIT.scale[1], Number(next.currentScale)));
    }
    var modeChanged = false;
    if (next.pinMode === "current" || next.pinMode === "all") {
      modeChanged = next.pinMode !== styleState.pinMode;
      styleState.pinMode = next.pinMode;
    }
    writeStyleVars();
    restyleOutlines();
    if (modeChanged) {
      renderPins();
      renderLegend();
      // 红点数量变了就换了占用区：块号要重新排一次，否则会压在刚出现的红点上。
      thinLabels();
    } else {
      syncStyleControls();
    }
    return styleStateNow();
  }

  function styleStateNow() {
    return {
      targetWidth: styleState.targetWidth, pinSize: styleState.pinSize,
      pinMode: styleState.pinMode, currentScale: styleState.currentScale,
      widthMin: STYLE_LIMIT.width[0], widthMax: STYLE_LIMIT.width[1],
      pinMin: STYLE_LIMIT.pin[0], pinMax: STYLE_LIMIT.pin[1],
      scaleMin: STYLE_LIMIT.scale[0], scaleMax: STYLE_LIMIT.scale[1],
      hit: targetOpts.hit, step: targetOpts.step,
      keepOnThemeSwitch: targetOpts.keepOnThemeSwitch,
      selected: selectedKey, targets: items().length, pins: pins.length
    };
  }

  // 面板展开时把控件值拉回同一份状态（不重建 DOM，拖动中的滑块不会被抽掉）。
  function syncStyleControls() {
    [["wb-target-width", styleState.targetWidth, 1],
     ["wb-current-scale", styleState.currentScale, 1],
     ["wb-pin-size", styleState.pinSize, 0]].forEach(function (row) {
      var input = document.getElementById(row[0]);
      if (!input) { return; }
      if (Number(input.value) !== row[1]) { input.value = String(row[1]); }
      var shown = input.parentNode ? input.parentNode.querySelector(".lg-tune-val") : null;
      if (shown) { shown.textContent = Number(row[1]).toFixed(row[2]); }
    });
    Array.prototype.forEach.call(
      document.querySelectorAll("#wb-pin-mode button[data-pin-mode]"), function (button) {
        var on = button.getAttribute("data-pin-mode") === styleState.pinMode;
        button.className = on ? "active" : "";
        button.setAttribute("aria-pressed", on ? "true" : "false");
      });
  }

  // 线宽只有一个来源：改了就改所有目标轮廓（命中线恒为 3.5px，不跟着缩）。
  // 当前项按同一来源乘「选中加粗倍数」：滑块一动，普通框与当前框一起变。
  function restyleOutlines() {
    var width = styleState.targetWidth;
    groups.focus.eachLayer(function (layer) {
      if (!layer.__targetOutline || !layer.setStyle) { return; }
      layer.setStyle({ weight: width });
    });
    currentGroup.eachLayer(function (layer) {
      if (!layer.__targetOutline || !layer.setStyle) { return; }
      layer.setStyle({ weight: width * styleState.currentScale });
    });
    if (browseLine && dim.click) {
      browseLine.setStyle({
        color: faceStroke(dim.click), weight: width * styleState.currentScale
      });
    }
  }

  // ---------------------------------------------------------------- 图上的目标

  function targetClick(item) {
    return function (event) {
      stopLeaflet(event);
      var picked = resolveClick(event, entryOfItem(item));
      if (picked) { handleEntry(picked); }
    };
  }

  // 目标在图上占两层：看得见的描边（随样式调节）＋透明命中层（眼睛看不见、手感不变）。
  // 面在 `hit:"area"` 时再铺一层透明填充，框内也算选中；`hit:"stroke"` 则只认描边。
  // ref 可带 `attrs`（审批台的 data-block／data-face）：写到这一项的可见外框与命中层上，
  // 页面自己的验收与样式选择器才找得到「这一块」的轮廓。
  function drawTargetOverlay(item, ref) {
    var geom = geometryOf(ref);
    if (!geom || geom.theme !== theme) { return; }
    var color = targetStroke(geom), dash = targetDash(geom);
    var outlineExists = geom.role === "focus";   // 目标层的描边由 addFace 画，别叠第二层
    var entry = entryOfItem(item);
    var attrs = { "data-entry": entry, "data-target-key": String(item.key) };
    var extra = ref.attrs || null;

    // 自己画的（外框与命中层用同一个标记，重铺时一并清掉）。
    function drawn(layer, draw) {
      layer.__targetDrawn = true;
      layer.__draw = draw;
      if (extra) { tag(layer, extra); }
      return layer;
    }

    function outline(layer, draw) {
      drawn(layer, draw);
      layer.__targetOutline = true;   // 线宽由「样式调节」统一改
      groups.focus.addLayer(layer);
      return layer;
    }

    function attach(layer, kind) {
      drawn(layer, geom.draw);
      layer.on("click", targetClick(item));
      tag(layer, attrs);
      tag(layer, { "data-target-hit": kind });
      groups.focus.addLayer(layer);
      return layer;
    }

    if (geom.draw === "line") {
      (geom.paths || []).forEach(function (part) {
        if (!part || part.length < 2) { return; }
        var latlngs = part.map(function (p) { return [p[1], p[0]]; });
        if (!outlineExists) {
          outline(L.polyline(latlngs, {
            className: "wb-target", pane: "wb-focus", color: color,
            weight: styleState.targetWidth, opacity: 1, dashArray: dash,
            smoothFactor: 0, interactive: false
          }), "line");
        }
        attach(L.polyline(latlngs, {
          className: "wb-target-hit", pane: "wb-focus", color: color, weight: HIT_WIDTH,
          opacity: 0, smoothFactor: 0, interactive: true, bubblingMouseEvents: false
        }), "stroke");
      });
      return;
    }

    if (geom.draw === "point") {
      var points = geom.points ||
        (typeof geom.x === "number" && typeof geom.y === "number" ? [[geom.x, geom.y]] : []);
      points.forEach(function (p) {
        if (!outlineExists) {
          outline(L.circleMarker([p[1], p[0]], {
            className: "wb-target", pane: "wb-focus", radius: 6,
            color: color, weight: styleState.targetWidth, opacity: 1,
            fill: false, interactive: false
          }), "point");
        }
        // 点目标的命中圆单独一个类：`pointer-events: all`，圆心点到就算选中
        // （沿用 `pointer-events: stroke` 时只有 1px 的环可点）。
        attach(L.circleMarker([p[1], p[0]], {
          className: "wb-target-hit wb-target-dot", pane: "wb-focus", radius: 9,
          color: color, weight: 1, opacity: 0, fill: true, fillColor: color,
          fillOpacity: 0, interactive: true, bubblingMouseEvents: false
        }), "stroke");
      });
      return;
    }

    if (!geom.rings || !geom.rings.length) { return; }
    var latlngs = faceLatLngs(geom);
    if (!outlineExists) {
      outline(L.polygon(latlngs, {
        className: "wb-target", pane: "wb-focus", color: color,
        weight: styleState.targetWidth, opacity: 1, dashArray: dash,
        fill: false, interactive: false
      }), "fill");
    }
    attach(L.polygon(latlngs, {
      className: "wb-target-hit", pane: "wb-focus", color: color, weight: HIT_WIDTH,
      opacity: 0, fill: false, interactive: true, bubblingMouseEvents: false
    }), "stroke");
    if (targetOpts.hit === "area") {
      // 透明填充：只用来接住「点框内」，不参与淡化、也不进 MAP_FOCUS_FILLED 的材料校验。
      attach(L.polygon(latlngs, {
        className: "wb-target-area", pane: "wb-focus", stroke: false, fill: true,
        fillColor: color, fillOpacity: 0, interactive: true, bubblingMouseEvents: false
      }), "area");
    }
  }

  // 重铺命中层与「非目标层引用」的描边；目标层自身的描边在 renderBase 里画。
  // 清的依据是「自己画过」而不是「有命中入口」：不在目标层上的 ref 只有外框，
  // 按命中入口清会留下点不了的残影。
  function renderTargets() {
    var stale = [];
    groups.focus.eachLayer(function (layer) {
      if (layer.__targetDrawn) { stale.push(layer); }
    });
    stale.forEach(function (layer) { groups.focus.removeLayer(layer); });
    items().forEach(function (item) {
      (item.refs || []).forEach(function (ref) { drawTargetOverlay(item, ref); });
    });
  }

  function clearPins() {
    pins.forEach(function (entry) { map.removeLayer(entry.pin); });
    pins = [];
  }

  // 红点：只显示当前项，或全部显示。隐藏的红点不渲染，也不进半径命中与标注占用区。
  function renderPins() {
    clearPins();
    items().forEach(function (item) {
      if (styleState.pinMode === "current" && item.key !== selectedKey) { return; }
      var entry = entryOfItem(item);
      item.refs.forEach(function (ref) {
        var geom = geometryOf(ref);
        if (!geom || geom.theme !== theme) { return; }
        var anchor = pinAnchor(geom);
        if (!anchor) { return; }
        var color = targetPinColor(geom);
        var pin = L.marker([anchor[1], anchor[0]], {
          icon: L.divIcon({
            className: "wb-pin",
            html: "<span class=\"dot\" title=\"" + esc(geom.name || item.label) + "\"></span>",
            iconSize: [0, 0], iconAnchor: [0, 0]
          }),
          keyboard: false
        });
        pin.on("click", targetClick(item));
        pin.on("add", function () {
          var el = pin.getElement();
          if (!el) { return; }
          var dot = el.querySelector(".dot");
          if (dot && color !== FOCUS_PIN_COLOR) { dot.style.background = color; }
          if (item.key === selectedKey) { el.setAttribute("data-current", "1"); }
        });
        pin.addTo(map);
        tag(pin, { "data-entry": entry, "data-target-key": String(item.key) });
        pins.push({ key: item.key, ref: ref, entry: entry, pin: pin });
      });
    });
    document.body.setAttribute("data-pins", String(pins.length));
    syncPinCurrent();
  }

  function syncPinCurrent() {
    pins.forEach(function (entry) {
      var el = entry.pin.getElement();
      if (!el) { return; }
      if (entry.key === selectedKey) { el.setAttribute("data-current", "1"); }
      else { el.removeAttribute("data-current"); }
    });
  }

  // 当前框画在 wb-frame pane 的独立图层：面、线、点同一口径——描边取线宽 × 选中倍数、
  // 无光晕，另有红点加圈与框内恢复底图原色。线宽来源只有 styleState.targetWidth。
  function drawCurrent() {
    currentGroup.clearLayers();
    document.body.setAttribute("data-current-key",
      selectedKey === null ? "" : String(selectedKey));
    var item = itemOf(selectedKey);
    if (!item) { syncPinCurrent(); return; }
    item.refs.forEach(function (ref) {
      var geom = geometryOf(ref);
      if (!geom) { return; }
      if (!targetOpts.keepOnThemeSwitch && geom.theme !== theme) { return; }
      var color = targetStroke(geom), dash = targetDash(geom);
      // 当前框也要带 ref 的 attrs：页面按 data-block 找「这一块的当前框」。
      function add(layer, draw) {
        layer.__targetOutline = true;
        layer.__draw = draw;
        if (ref.attrs) { tag(layer, ref.attrs); }
        currentGroup.addLayer(layer);
      }
      if (geom.draw === "line") {
        (geom.paths || []).forEach(function (part) {
          if (!part || part.length < 2) { return; }
          add(L.polyline(part.map(function (p) { return [p[1], p[0]]; }), {
            className: "wb-target wb-target-current", pane: "wb-frame",
            color: color, weight: styleState.targetWidth * styleState.currentScale, opacity: 1,
            dashArray: dash, smoothFactor: 0, interactive: false
          }), "line");
        });
        return;
      }
      if (geom.draw === "point") {
        var points = geom.points ||
          (typeof geom.x === "number" && typeof geom.y === "number" ? [[geom.x, geom.y]] : []);
        points.forEach(function (p) {
          add(L.circleMarker([p[1], p[0]], {
            className: "wb-target wb-target-current", pane: "wb-frame",
            radius: 6, color: color, weight: styleState.targetWidth * styleState.currentScale,
            opacity: 1, fill: false, interactive: false
          }), "point");
        });
        return;
      }
      if (!geom.rings || !geom.rings.length) { return; }
      add(L.polygon(faceLatLngs(geom), {
        className: "wb-target wb-target-current", pane: "wb-frame",
        color: color, weight: styleState.targetWidth * styleState.currentScale, opacity: 1,
        dashArray: dash, fill: false, interactive: false
      }), "fill");
    });
    syncPinCurrent();
  }

  // ---------------------------------------------------------------- 选中

  // 切图面走「人点图面单选」的同一条路：任务接管就交给任务，否则框架自己走完底图、
  // 标注与避让——只换底图会让标注停在上一张图面上。
  function switchThemeTo(id) {
    if (!THEMES[id] || id === theme) { return; }
    if (task.theme) { task.theme(id); return; }
    setTheme(id);
    renderBase();
    buildLabels();
    thinLabels();
  }

  function viewAnchor(found) {
    for (var i = 0; i < found.length; i++) {
      var anchor = pinAnchor(found[i].geom);
      if (anchor) { return anchor; }
    }
    var box = unionTargetBounds(found.map(function (row) { return row.geom; }));
    if (!box) { return null; }
    var mid = box.getCenter();
    // 与 anchor 同口径：`[x, y]`（Leaflet 的 LatLng 是 `(lat, lng)`）。
    return [mid.lng, mid.lat];
  }

  function moveToItem(item) {
    var found = locatedRefs(item);
    // 任务给了显式锚点（如「结构对比」这类没有具体块、但要回到全村的项）就按它走：
    // 这是任务自己给的位置，不是「定位不到」。
    if (item.view && item.view.anchor) {
      centerOn(item.view.anchor, item.view.window_m || FOCUS_WINDOW_M);
      return true;
    }
    if (!found.length) { return false; }
    if (item.view) {
      var anchor = viewAnchor(found);
      if (anchor) { centerOn(anchor, item.view.window_m || FOCUS_WINDOW_M); return true; }
    }
    fitTargets(found.map(function (row) { return row.geom; }), {});
    return true;
  }

  // 定位不到：既没有可解析的 ref，也没有任务给的显式锚点。
  function unlocatable(item) {
    if (!item) { return false; }
    if (item.view && item.view.anchor) { return false; }
    return locatedRefs(item).length === 0;
  }

  // 唯一的选中入口。顺序固定：记 key → 关只读面信息 → 必要时切图面 → 重画当前项 →
  // 维护清单选中态与切换条 → 回调任务（写详情）→ 定位不到的如实说 → 按 move 移视野。
  // 移视野放在回调之后：审批台原来就是先更新卡片再居中；面板一变高，先居中会被随后的
  // invalidateSize 带走（米级偏移）。任务只能镜像这份「当前」，不得另存一份。
  // `select(null)` 是清除；给一个不在清单里的 key 不改任何状态（`ok:false`），也不回调。
  function select(key, options) {
    var opts = options || {};
    var via = opts.via || "api";
    if (key !== null && key !== undefined && !itemOf(key)) {
      return { ok: false, key: selectedKey, located: 0, moved: false, theme: theme };
    }
    var item = itemOf(key);
    selectedKey = item ? item.key : null;
    hideFaceInfo();
    if (item) {
      var located = locatedRefs(item);
      if (located.length && located[0].geom.theme !== theme) {
        switchThemeTo(located[0].geom.theme);
      }
    }
    focusNote = "";
    drawCurrent();
    paintInfo();
    layoutReveal();
    if (currentItemNeedsPins()) { renderPins(); }
    markList();
    // 清单选中态里已带一次 updateSteps（markList 末尾），这里不再重跑一遍。
    if (task.onSelect) { task.onSelect(selectedKey, via); }
    if (unlocatable(item)) {
      // 定位不到的项仍然选中：详情与清单照常切，只把旧框与恢复区清掉、如实说明。
      focusNote = FOCUS_MISSING_TEXT;
      paintInfo();
    }
    var moved = false;
    if (opts.move && item) {
      // 面板刚被回调改过高度：先把尺寸量准，否则居中会被紧随的 resize 修正带偏。
      map.invalidateSize({ animate: false, pan: false });
      moved = moveToItem(item);
      if (moved) { revealMap(); }
    }
    return { ok: !!item, key: selectedKey, located: item ? locatedRefs(item).length : 0,
             moved: moved, theme: theme };
  }

  // 红点只在当前项（默认档）时，换选中就要换红点：这里判断是否需要重铺。
  function currentItemNeedsPins() {
    return styleState.pinMode === "current";
  }

  // 清单联动（框架默认能力）：`#wb-list` 里写 data-target 的元素即清单项，点它等于
  // 选中那一项。任务重画清单后调 `markList()` 重新标记，结果须与 `selected()` 一致；
  // 清单变了，前后切换的顺序与进度也随之重算。
  function markList() {
    var nodes = document.querySelectorAll("#wb-list [data-target]");
    Array.prototype.forEach.call(nodes, function (node) {
      var on = selectedKey !== null && node.getAttribute("data-target") === String(selectedKey);
      if (on) {
        node.classList.add("active");
        node.setAttribute("aria-current", "true");
      } else {
        node.classList.remove("active");
        node.removeAttribute("aria-current");
      }
    });
    updateSteps();
  }

  function listKeys() {
    var out = [];
    Array.prototype.forEach.call(
      document.querySelectorAll("#wb-list [data-target]"), function (node) {
        if (!node.getClientRects().length) { return; }   // 被筛掉／隐藏的不进顺序
        var key = node.getAttribute("data-target");
        if (itemOf(key)) { out.push(String(key)); }
      });
    return out;
  }

  function stepOrder() {
    if (targetOpts.step === "all") {
      return items().map(function (item) { return item.key; });
    }
    return listKeys();
  }

  function updateSteps() {
    var bar = document.getElementById("wb-steps");
    var order = stepOrder();
    var show = order.length > 0;
    if (bar) { bar.hidden = !show; }
    document.body.setAttribute("data-steps", show ? "on" : "off");
    var progress = document.getElementById("card-progress");
    if (!progress) { return; }
    var total = targetOpts.step === "all" ? items().length : order.length;
    var index = selectedKey === null ? -1 : order.indexOf(String(selectedKey));
    if (!show) {
      progress.textContent = "0 / 0";
      syncStepGap();
      return;
    }
    if (index < 0) {
      progress.textContent = (targetOpts.step === "all" ? "0" : "—") + " / " + total;
    } else {
      progress.textContent = (index + 1) + " / " + total;
    }
    // 进度文字变了，条就变宽：让标题按条的实际宽度让位（不能写死 60px——
    // 到「123 / 456」时标题末尾会被盖住）。
    syncStepGap();
  }

  // 标题右侧的让位宽度＝切换条实际宽度＋旧 `.current-head` 的间距（6px），但不小于
  // frame.css 里那个固定值——进度短的时候布局与迁移前逐像素一致（差 1px 就可能让标题
  // 多折一行，整块变高）。CSS 的固定值只在 JS 还没跑过时兜底。
  function stepGapFloor() {
    var narrow = window.matchMedia && window.matchMedia("(max-width: 560px)").matches;
    return narrow ? 96 : 60;
  }

  function syncStepGap() {
    var head = document.querySelector(".current-head");
    var bar = document.getElementById("wb-steps");
    if (!head) { return; }
    if (!bar || bar.hidden || !bar.getClientRects().length) {
      head.style.paddingRight = "";
      return;
    }
    var width = Math.ceil(bar.getBoundingClientRect().width) + 6;
    head.style.paddingRight = String(Math.max(stepGapFloor(), width)) + "px";
  }

  // 进度文字被别的路径直接改写（验收会这么干）时，条宽变了而 updateSteps 不一定被调：
  // 文字一变就重算让位。尺寸观察再兜住字体与视口变化——两条都不靠「谁记得再调一次」。
  if (typeof window.MutationObserver === "function") {
    var progressNode = document.getElementById("card-progress");
    if (progressNode) {
      new window.MutationObserver(function () { syncStepGap(); }).observe(progressNode,
        { childList: true, characterData: true, subtree: true });
    }
  }
  if (typeof window.ResizeObserver === "function") {
    var stepsBar = document.getElementById("wb-steps");
    if (stepsBar) {
      new window.ResizeObserver(function () { syncStepGap(); }).observe(stepsBar);
    }
  }

  // 前后切换：`step:"list"` 按当前可见清单顺序，`step:"all"` 按全清单；都到头循环。
  // 还没选中时：全清单从第一项开始，两个方向都是第一项（旧审批台 `step()` 就是这样）；
  // 可见清单保持「‹ 取最后一项」——人在筛过的清单里按上一项，期望是末尾那一项。
  function step(delta) {
    var order = stepOrder();
    if (!order.length) { return null; }
    var index = selectedKey === null ? -1 : order.indexOf(String(selectedKey));
    var next;
    if (index < 0) {
      next = (delta < 0 && targetOpts.step !== "all") ? order.length - 1 : 0;
    } else { next = (index + delta + order.length) % order.length; }
    select(order[next], { move: true, via: "step" });
    return order[next];
  }

  function handleEntry(action) {
    if (!action || !action.entry) { return; }
    var item = itemByEntry(action.entry);
    if (item) { select(item.key, { move: false, via: "map" }); return; }
    if (entryKind(action.entry) === "target") {
      var key = String(action.entry).split("|").slice(1).join("|");
      if (itemOf(key)) { select(key, { move: false, via: "map" }); return; }
    }
    dispatch(action);
  }

  // 点选底图面：用它自己的描边色、按「选中加粗倍数」画一圈（不再另设蓝边）。
  function faceStroke(face) {
    return (face && face.stroke) || BROWSE_COLOR;
  }

  function drawBrowseOutline() {
    if (browseLine) { map.removeLayer(browseLine); browseLine = null; }
    var face = dim.click;
    if (!face) { return; }
    // 已作为问题／候选选中的面有自己的轮廓，不再叠第二层。
    if (isTaskRegion(face.regionKey)) { return; }
    browseLine = L.polygon(faceLatLngs(face), {
      className: "wb-browse",
      pane: "wb-frame",
      color: faceStroke(face),
      weight: styleState.targetWidth * styleState.currentScale,
      opacity: 1,
      fill: false,
      interactive: false
    });
    map.addLayer(browseLine);
  }

  function clearHoverTimer() {
    if (dim.timer) { clearTimeout(dim.timer); dim.timer = null; }
  }

  // 取消悬停的待触发与已触发的说明框；点击态与业务恢复区都不受影响。
  function cancelHover() {
    dim.token += 1;
    clearHoverTimer();
    dim.hoverKey = null;
    dim.hover = null;
    hideHoverTip();
  }

  // 悬停探测：光标下是哪个目标、哪块底图面，以及有没有「压在底图上的其他可点对象」。
  // 看台的框内也算目标，目标自己的命中层不算遮挡——它下面那块底图正是说明框要讲的
  // （「框下是什么地类」由悬停给出）。审批台传 `hoverTarget:false`：它原来的悬停
  // 不认识目标，指针落在框线、红点或块号上都按「有可点入口」处理，不弹说明框；
  // 框内落到的是底图面，所以框内的悬停照旧出底图说明。
  function hoverProbe(x, y) {
    var stack = document.elementsFromPoint ? document.elementsFromPoint(x, y) : [];
    var out = { item: null, face: null, blocked: false };
    // 旧规则：任务标出的半径命中（审批台的红点／徽章）也算可点入口，不在其上启动面悬停。
    if (task.near && task.near(x, y).length) { out.blocked = true; }
    for (var i = 0; i < stack.length; i++) {
      var node = stack[i];
      if (!node || !node.closest) { continue; }
      if (!targetOpts.hoverTarget &&
          (node.closest("[data-target-key]") || node.closest("[data-label-entry]"))) {
        out.blocked = true;
      }
      if (!out.item && targetOpts.hoverTarget) {
        var marker = node.closest("[data-target-key]");
        if (marker) { out.item = itemOf(marker.getAttribute("data-target-key")); }
      }
      if (!out.face) {
        var faceNode = node.closest("[data-face-oid]");
        if (faceNode) {
          var path = findFace(faceNode.getAttribute("data-face-layer"),
                              faceNode.getAttribute("data-face-oid"));
          // 目标层的面只描边、不填色，不拿它当「框下是什么地类」的答案。
          if (path && path.__face && !path.__face.focus) { out.face = path.__face; }
        }
      }
      if (!out.item) {
        var entryNode = node.closest("[data-entry]");
        if (entryNode) {
          var entry = entryNode.getAttribute("data-entry");
          if (entryKind(entry) !== "face" && !itemByEntry(entry)) { out.blocked = true; }
        }
      }
      if (out.item && out.face) { break; }
    }
    return out;
  }

  function hoverKeyOf(probe) {
    return (probe.item ? "target:" + probe.item.key : "") + "|" +
      (probe.face ? probe.face.regionKey : "");
  }

  // 说明框要讲的那一份：框下底图面 + 目标名（有目标时首行加「目标：…」）。
  function tipFaceOf(probe) {
    var label = probe.item ? probe.item.label : "";
    if (!probe.face) {
      return { name: "", dm: "", area: null, label: "", link: null, oid: "", target: label };
    }
    var copy = {};
    Object.keys(probe.face).forEach(function (key) { copy[key] = probe.face[key]; });
    copy.target = label;
    return copy;
  }

  function faceAt(x, y) {
    var probe = hoverProbe(x, y);
    if (probe.blocked || (!probe.face && !probe.item)) { return null; }
    return tipFaceOf(probe);
  }

  // 悬停计时用最近一次光标位置：定时器回调拿不到 event。
  var pointerAt = { x: 0, y: 0 };

  // 拖图／地图运动期间不许「重新」启动悬停：movestart 只撤一次，
  // 之后每一次 pointermove 都会再压一个 300ms 计时，光撤一次挡不住。
  var pointerHeld = false;
  var mapMoving = false;
  function hoverLocked() { return pointerHeld || mapMoving; }

  function onPointerMove(event) {
    pointerAt = { x: event.clientX, y: event.clientY };
    // 按住键移动（含拖图途中）或地图正在动：撤掉待触发的框，且不重新计时。
    // 松开、运动结束之后要等「新的移动」才会再次启动，不自动补开。
    if (hoverLocked() || (event.buttons && event.buttons !== 0)) {
      cancelHover();
      return;
    }
    if (menuOpen) { cancelHover(); return; }
    var probe = hoverProbe(event.clientX, event.clientY);
    if (probe.blocked || (!probe.face && !probe.item)) { cancelHover(); return; }
    // 刚点过的面不再弹说明框（否则框会压在点击信息上），移到别的面才恢复。
    if (dim.tipSuppressed && probe.face && probe.face.regionKey === dim.tipSuppressed) {
      cancelHover();
      return;
    }
    if (dim.tipSuppressed && (!probe.face || probe.face.regionKey !== dim.tipSuppressed)) {
      dim.tipSuppressed = null;
    }
    var key = hoverKeyOf(probe);
    if (dim.hoverKey === key) {
      // 同一点上仍是同一对象：只挪说明框，不重置计时，也不重新取面。
      if (!els.tip.hidden && dim.hover) { placeHoverTip(event.clientX, event.clientY); }
      return;
    }
    dim.hoverKey = key;
    hideHoverTip();
    dim.token += 1;
    clearHoverTimer();
    var token = dim.token;
    dim.timer = setTimeout(function () {
      // 回调可能晚到：失效序号、当前对象、抑制状态、拖动状态都要再核对一次。
      if (token !== dim.token || dim.hoverKey !== key || menuOpen || hoverLocked()) { return; }
      var again = hoverProbe(pointerAt.x, pointerAt.y);
      if (again.blocked || (!again.face && !again.item)) { return; }
      if (dim.tipSuppressed && again.face && again.face.regionKey === dim.tipSuppressed) {
        return;
      }
      dim.timer = null;
      // 只弹框：不恢复原色、不描边、不 layoutReveal。
      dim.hover = tipFaceOf(again);
      renderHoverTip(dim.hover, pointerAt.x, pointerAt.y);
    }, HOVER_MS);
  }

  // ------------------------------------------------------------------ 普通面信息（只读）

  // 面积按原生数值显示；小于显示精度的正值说成 `<0.01 m²`，不显示成零。
  function areaText(value) {
    if (typeof value !== "number" || !isFinite(value)) { return "—"; }
    if (value > 0 && value < 0.01) { return "<0.01 m²"; }
    return value.toFixed(2) + " m²";
  }

  // 交面积占比：0.4% 以下不写成「占 0%」——那是把「很小」说成「没有」。
  function percentText(value) {
    var pct = Number(value || 0) * 100;
    if (pct > 0 && pct < 0.1) { return "<0.1%"; }
    if (pct < 10) { return (Math.round(pct * 10) / 10) + "%"; }
    return Math.round(pct) + "%";
  }

  // 一个面对另一层的**全部**条目，每条一行（名称 + 占本面比例）。不截断：
  // 真实项目里一块地类可能被二十几个管控面切碎，只报最大的会把「生态保护红线
  // 占 30%」这类事实藏掉。
  //
  // 抬头与无覆盖文案都由材料显式给（`link.title`／`link.emptyText`／
  // `link.missingText`），不由层键猜「对应分区／对应地类」；没有 link 就没有关系区。
  function appendLinks(container, face) {
    var link = face.link;
    if (!link) { return; }
    var title = (link.title === null || link.title === undefined) ? "" : String(link.title).trim();
    // 有 link 无抬头是材料错误（装配端拒绝）；这里不制造一块没有抬头的关系区。
    if (!title) { return; }
    var head = document.createElement("div");
    head.className = "link-head";
    head.textContent = title;
    container.appendChild(head);
    // groups 是生成端按名称合并好的同类项：同名多块已经加在一起，不再逐块列。
    var groups = link.groups || [];
    if (link.status === "missing" || !groups.length) {
      var note = document.createElement("div");
      note.className = "link-empty";
      if (link.status === "missing") {
        note.textContent = link.missingText || "对应关系未取得";
      } else if (link.status === "partial" && link.error) {
        note.textContent = link.error;
      } else {
        note.textContent = link.emptyText || "";
      }
      if (note.textContent) { container.appendChild(note); }
      return;
    }
    var list = document.createElement("div");
    list.className = "link-list";
    groups.forEach(function (entry) {
      var row = document.createElement("div");
      row.className = "link-row";
      var name = document.createElement("span");
      name.className = "link-name";
      name.textContent = entry.name || "（无名称）";
      var share = document.createElement("span");
      share.className = "link-share";
      share.textContent = percentText(entry.share);
      row.appendChild(name);
      row.appendChild(share);
      // 块数只在合并过（>1 块）时出现：一块就写「1 块」是噪声。
      if ((entry.count || 1) > 1) {
        var count = document.createElement("span");
        count.className = "link-count";
        count.textContent = entry.count + " 块";
        row.appendChild(count);
      }
      list.appendChild(row);
    });
    container.appendChild(list);
    // 一部分求交失败：条目照给，另说一句不完整——不把残缺说成全部。
    if (link.status === "partial" && link.error) {
      var warn = document.createElement("div");
      warn.className = "link-partial";
      warn.textContent = link.error;
      container.appendChild(warn);
    }
  }

  // 面积、「对应地类／对应分区」和任务补注：点击信息框与悬停说明框共用同一套。
  function appendFaceBody(container, face, withNotes) {
    var area = document.createElement("div");
    area.textContent = "面积 " + areaText(face.area);
    container.appendChild(area);
    appendLinks(container, face);
    if (!withNotes) { return; }
    (task.faceNote ? task.faceNote(face) : []).forEach(function (line) {
      var row = document.createElement("div");
      row.className = "face-note";
      row.textContent = line;
      container.appendChild(row);
    });
  }

  function renderFaceInfo(face) {
    els.info.textContent = "";
    // 窄屏时这张卡片落到底部当面板用，需要一只手能关掉；宽屏仍靠「点空白／Esc」。
    var close = document.createElement("button");
    close.type = "button";
    close.className = "wb-info-close";
    close.setAttribute("aria-label", "关闭");
    close.textContent = "×";
    close.addEventListener("click", function () { hideFaceInfo(); });
    els.info.appendChild(close);
    var title = document.createElement("div");
    var strong = document.createElement("b");
    strong.textContent = face.name || "（无名称）";
    title.appendChild(strong);
    title.appendChild(document.createTextNode(" · " + face.label +
      (THEMES[face.theme] ? "（" + THEMES[face.theme].label + "）" : "")));
    els.info.appendChild(title);
    var body = document.createElement("div");
    body.className = "info-body";
    appendFaceBody(body, face, true);
    els.info.appendChild(body);
    els.info.hidden = false;
    document.body.setAttribute("data-face-info", String(face.oid));
  }

  // 点击信息框：只认点击（只读驻留）。悬停不再借用它，两条路彻底分开。
  function paintInfo() {
    var face = dim.click;
    if (!face) {
      if (focusNote) {
        els.info.textContent = "";
        var note = document.createElement("div");
        note.className = "wb-focus-note";
        note.setAttribute("data-testid", "wb-focus-note");
        note.textContent = focusNote;
        els.info.appendChild(note);
        els.info.hidden = false;
      } else {
        els.info.hidden = true;
        els.info.textContent = "";
      }
      document.body.removeAttribute("data-face-info");
      document.body.removeAttribute("data-face-source");
      return;
    }
    renderFaceInfo(face);
    document.body.setAttribute("data-face-source", "click");
  }

  // ------------------------------------------------------- 悬停说明框（像资源管理器悬停提示）

  // 悬停只弹这一块，不恢复原色、不画描边、不动点击态：它回答「这是什么」，
  // 不表达「已选中」。点击才会恢复与描边，两者互不顶替。
  function renderHoverTip(face, x, y) {
    if (!els.tip) { return; }
    els.tip.textContent = "";
    // 有目标时首行先说清「这是哪个目标」：框下那块地类由下面几行回答。
    if (face.target) {
      var target = document.createElement("div");
      target.className = "tip-target";
      target.textContent = "目标：" + face.target;
      els.tip.appendChild(target);
    }
    if (face.name) {
      var head = document.createElement("div");
      head.className = "tip-head";
      var name = document.createElement("b");
      name.textContent = face.name;
      head.appendChild(name);
      if (face.dm) {
        var code = document.createElement("span");
        code.className = "tip-code";
        code.textContent = face.dm;
        head.appendChild(code);
      }
      els.tip.appendChild(head);
      var body = document.createElement("div");
      body.className = "tip-body";
      appendFaceBody(body, face, false);
      els.tip.appendChild(body);
    }
    els.tip.hidden = false;
    if (face.oid !== "" && face.oid !== undefined && face.oid !== null) {
      document.body.setAttribute("data-hover-tip", String(face.oid));
    } else {
      document.body.removeAttribute("data-hover-tip");
    }
    placeHoverTip(x, y);
  }

  // 跟着光标走，靠边时翻到另一侧：框不能被地图边界切掉。
  function placeHoverTip(x, y) {
    if (!els.tip || els.tip.hidden) { return; }
    var wrap = map.getContainer().getBoundingClientRect();
    var box = els.tip.getBoundingClientRect();
    var left = x - wrap.left + TIP_OFFSET;
    var top = y - wrap.top + TIP_OFFSET;
    if (left + box.width > wrap.width - 6) { left = x - wrap.left - box.width - TIP_OFFSET; }
    if (top + box.height > wrap.height - 6) { top = y - wrap.top - box.height - TIP_OFFSET; }
    els.tip.style.left = Math.max(4, left) + "px";
    els.tip.style.top = Math.max(4, top) + "px";
  }

  function hideHoverTip() {
    if (!els.tip || els.tip.hidden) { return; }
    els.tip.hidden = true;
    els.tip.textContent = "";
    document.body.removeAttribute("data-hover-tip");
  }

  // 普通面点击：只读驻留，不切问题卡片、不改候选与答复。
  function browseFace(face) {
    if (!face) { return; }
    dim.token += 1;
    clearHoverTimer();
    dim.hoverKey = null;
    dim.hover = null;
    // 刚点过的面不再弹说明框（否则框会压在点击信息上），移到别的面才恢复。
    dim.tipSuppressed = face.regionKey;
    hideHoverTip();
    dim.click = face;
    paintInfo();
    drawBrowseOutline();
    layoutReveal();
  }

  // 「关闭只读浏览」：取消悬停计时、清掉悬停与点击驻留效果，不清业务恢复区。
  function hideFaceInfo() {
    dim.token += 1;
    clearHoverTimer();
    dim.hoverKey = null;
    dim.hover = null;
    dim.click = null;
    hideHoverTip();
    paintInfo();
    drawBrowseOutline();
    layoutReveal();
  }

  function findFace(layerKey, oid) {
    // 目标层在 focus、线／点在 geom：只遍历 base 会给目标的悬停／点击答错对象。
    var hit = null;
    ["base", "focus", "geom"].forEach(function (name) {
      if (hit || !groups[name]) { return; }
      groups[name].eachLayer(function (layer) {
        if (hit || !layer.__face) { return; }
        if (layer.__face.key === layerKey && String(layer.__face.oid) === String(oid)) {
          hit = layer;
        }
      });
    });
    return hit;
  }

  // ------------------------------------------------------------------ 复制／答复

  // 工具在文件顶层（`wbCopy`／`wbCopyStatus`／`wbSetReply`）：剪贴板与预览不依赖地图，
  // 无 createFrame 的页面同样可用；这里只把同一对函数交给任务。

  // ------------------------------------------------------------------ events

  var downPoint = null;
  map.getContainer().addEventListener("pointerdown", function (event) {
    downPoint = [event.clientX, event.clientY];
    pointerHeld = true;
    // 按下即撤掉待触发／已触发的临时悬停：拖图、缩放、点击都不该保留它。
    cancelHover();
  }, true);
  // 松手可能发生在地图外：在 document 上收，避免拖动状态永远卡住。
  function releasePointer() { pointerHeld = false; }
  document.addEventListener("pointerup", releasePointer, true);
  document.addEventListener("pointercancel", releasePointer, true);
  map.getContainer().addEventListener("pointermove", onPointerMove);
  // 指针离开地图就收起说明框：框说的是某个面，光标都不在图上就没有对象了。
  map.getContainer().addEventListener("pointerleave", function () { cancelHover(); });

  function draggedSinceDown(event) {
    if (!downPoint) { return false; }
    var dx = event.clientX - downPoint[0];
    var dy = event.clientY - downPoint[1];
    return Math.sqrt(dx * dx + dy * dy) > 4;
  }

  map.on("click", function (event) {
    if (menuOpen) { closeMenu(); return; }
    var dom = event.originalEvent;
    if (dom && draggedSinceDown(dom)) { return; }
    var point = pointerPoint(event);
    if (!point) { return; }
    var entries = entriesAt(point[0], point[1]);
    var faces = entries.filter(function (entry) { return entryKind(entry) === "face"; });
    var actionable = actionableEntries(entries);
    if (actionable.length > 1) { openMenu(actionable, point); return; }
    if (actionable.length === 1) {
      handleEntry({ act: entryKind(actionable[0]), entry: actionable[0] });
      return;
    }
    if (faces.length) {
      var parsed = parseFace(faces[0]);
      var path = findFace(parsed.layer, parsed.oid);
      // 普通点击与底图面自身的 click 走同一套只读逻辑：点击立即驻留，不等悬停门限。
      if (path && path.__face) { browseFace(path.__face); return; }
    }
    // 真正空白：只关浮层。任务侧的已选答复绝不被这里清除。
    hideFaceInfo();
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") { return; }
    if (menuOpen) { closeMenu(); return; }
    hideFaceInfo();
  });

  // 地图一动（拖动、缩放）就先撤临时效果；动完由新的鼠标移动重新计时。
  map.on("movestart", function () { mapMoving = true; cancelHover(); });
  map.on("zoomstart", function () { mapMoving = true; cancelHover(); });
  window.addEventListener("blur", function () { cancelHover(); });
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { cancelHover(); }
  });

  map.on("zoomend", function () {
    // 缩放后的标注避让与恢复区重算由随后的 moveend 完成（Leaflet 的 _resetView
    // 先 zoomend 后 moveend）；这里只留分辨率、滑块同步与运动标志，
    // 不把同一次重算跑两遍。
    mapMoving = false;
    updateResolution();
    syncZoom();
  });
  map.on("moveend", function () { mapMoving = false; thinLabels(); scheduleReveal(); });
  map.on("viewreset", function () { scheduleReveal(); });
  map.on("resize", function () { scheduleReveal(); });

  function locate() {
    var target = task.focusAnchor ? task.focusAnchor() : null;
    // 三种情形要分开：没有当前对象 → 回到全域；有当前对象且有锚点 → 定位；
    // 有当前对象但无锚点 → 什么都不做（缩到全域会让人以为对象被清掉了）。
    if (!target) { fitAll(); return; }
    if (target.anchor) { centerOn(target.anchor, target.window_m || 10); }
  }

  document.getElementById("btn-all").addEventListener("click", fitAll);
  document.getElementById("btn-window").addEventListener("click", locate);
  document.getElementById("btn-locate").addEventListener("click", locate);
  els.legendToggle.addEventListener("click", function () { setLegendOpen(els.legend.hidden); });

  // 前后切换条在框架的详情区固定位置（index.html），由框架自己接线：任务不必再接一遍。
  var prevBtn = document.getElementById("btn-prev");
  if (prevBtn) { prevBtn.addEventListener("click", function () { step(-1); }); }
  var nextBtn = document.getElementById("btn-next");
  if (nextBtn) { nextBtn.addEventListener("click", function () { step(1); }); }

  // 清单联动（默认能力）：`#wb-list` 里写 data-target 的元素点了就选中那一项。
  // 任务重画清单后调 `frame.markList()` 重新标记即可，不必自己接选中逻辑。
  var listHost = document.getElementById("wb-list");
  if (listHost) {
    listHost.addEventListener("click", function (event) {
      var node = event.target && event.target.closest
        ? event.target.closest("[data-target]") : null;
      if (!node || !listHost.contains(node)) { return; }
      var key = node.getAttribute("data-target");
      if (itemOf(key)) { select(key, { move: true, via: "list" }); }
    });
  }
  updateSteps();

  // 图面单选可能由材料重建（见 syncThemeRadios），所以事件挂在容器上而不是逐个 input。
  var themesEl = document.getElementById("wb-themes");
  if (themesEl) {
    themesEl.addEventListener("change", function (event) {
      var input = event.target;
      if (!input || input.name !== "wb-theme" || !input.checked) { return; }
      if (task.theme) { task.theme(input.value); }
      else {
        // 任务没接管切图时，框架自己要把这条路径走完整：底图、标注、避让。
        // 只换底图会让标注停在上一张图面上（标着旧图面的名字）。
        setTheme(input.value);
        renderBase();
        buildLabels();
        thinLabels();
      }
    });
  }

  // 缩放滑块按帧合并：拖动时每个 input 只记最新值并挂一个 rAF，
  // 一帧最多 setZoom 一次；change 或其他要读地图状态的操作（放大／缩小按钮、
  // 全域、定位、选中移视野）先提交未处理值。提交时先清待处理值并取消待执行帧，
  // 再调用 setZoom，保证旧回调不会覆盖后来的操作。
  function commitPendingZoom() {
    if (pendingZoom === null) { return; }
    var value = pendingZoom;
    pendingZoom = null;
    if (zoomFrame) {
      if (typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(zoomFrame);
      }
      zoomFrame = 0;
    }
    map.setZoom(value, { animate: false });
    updateResolution();
  }
  els.zoom.addEventListener("input", function () {
    pendingZoom = Number(els.zoom.value);
    if (zoomFrame) { return; }
    if (typeof window.requestAnimationFrame !== "function") {
      commitPendingZoom();                 // 无 rAF 的环境退回逐次提交
      return;
    }
    zoomFrame = window.requestAnimationFrame(function () {
      zoomFrame = 0;
      commitPendingZoom();
    });
  });
  els.zoom.addEventListener("change", commitPendingZoom);
  document.getElementById("zoom-in").addEventListener("click", function () {
    commitPendingZoom();
    map.setZoom(Math.min(CFG.maxZoom, map.getZoom() + 0.5), { animate: false });
    syncZoom();
  });
  document.getElementById("zoom-out").addEventListener("click", function () {
    commitPendingZoom();
    map.setZoom(Math.max(CFG.minZoom, map.getZoom() - 0.5), { animate: false });
    syncZoom();
  });

  // 顶部图面单选与 `theme` 变量必须同源：任务侧起手会按首块所属图面改 `theme`，
  // 只改变量不勾 radio，就会出现「画的是管控图、单选还停在规划图」。
  //
  // 单选按材料的图面顺序生成（不用字典序，也不能让纯数字 id 被 JS 的整数键重排；
  // build 端已拒绝纯数字 id）。index.html 的两条静态单选是无 JS 回退，只有现状与
  // 材料不一致时才重建——审批页的 plan／control 与静态两条完全一致，DOM 不变。
  function radioRows() {
    return Array.prototype.map.call(
      document.querySelectorAll('#wb-themes input[name="wb-theme"]'),
      function (input) {
        var label = input.parentNode;
        return { value: input.value,
                 label: label ? String(label.textContent || "").trim() : "" };
      });
  }

  function themeLabel(id) {
    var model = THEMES[id] || {};
    return (model.label === undefined || model.label === null) ? id : String(model.label);
  }

  function radiosMatch(keys) {
    var current = radioRows();
    if (current.length !== keys.length) { return false; }
    for (var i = 0; i < keys.length; i++) {
      if (current[i].value !== keys[i]) { return false; }
      if (current[i].label !== themeLabel(keys[i]).trim()) { return false; }
    }
    return true;
  }

  function rebuildThemeRadios(keys) {
    var host = document.getElementById("wb-themes");
    if (!host) { return; }
    host.textContent = "";
    keys.forEach(function (id) {
      var radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "wb-theme";
      radio.id = "theme-" + id;
      radio.value = id;
      radio.setAttribute("data-testid", "theme-" + id);
      var label = document.createElement("label");
      label.appendChild(radio);
      label.appendChild(document.createTextNode(" " + themeLabel(id)));
      host.appendChild(label);
    });
    host.setAttribute("data-themes-rebuilt", "1");
  }

  function syncThemeRadios() {
    var keys = Object.keys(THEMES);
    if (keys.length && !radiosMatch(keys)) { rebuildThemeRadios(keys); }
    Array.prototype.forEach.call(document.querySelectorAll('input[name="wb-theme"]'),
      function (input) { input.checked = input.value === theme; });
  }

  function setTheme(id) {
    if (!THEMES[id]) { return theme; }
    // 只读驻留的撤销在 renderBase 里做（rebuild 前先清 click／hover）：这里不重复。
    theme = id;
    syncThemeRadios();
    return theme;
  }

  // 容器尺寸变化（窗口缩放、面板展开、窄视口切换）时自己重算，不靠人点「标准视窗」。
  // 加了尺寸比较：`invalidateSize` 会让 Leaflet 触发 resize，无节制回调会来回抖。
  if (typeof window.ResizeObserver === "function") {
    var mapWrap = document.querySelector(".wb-map-wrap") || map.getContainer();
    var lastBox = { width: 0, height: 0 };
    new window.ResizeObserver(function () {
      var box = map.getContainer().getBoundingClientRect();
      if (!box.width || !box.height) { return; }
      if (Math.abs(box.width - lastBox.width) < 0.5 &&
          Math.abs(box.height - lastBox.height) < 0.5) { return; }
      lastBox = { width: box.width, height: box.height };
      cancelHover();
      map.invalidateSize({ animate: false, pan: false });
      thinLabels();
      scheduleReveal();
    }).observe(mapWrap);
  }

  els.zoom.min = String(CFG.minZoom);
  els.zoom.max = String(CFG.maxZoom);
  syncThemeRadios();

  return {
    map: map,
    groups: groups,
    toLatLngs: toLatLngs,
    faceLatLngs: faceLatLngs,
    esc: esc,
    tag: tag,
    stopLeaflet: stopLeaflet,
    areaText: areaText,
    theme: function () { return theme; },
    setTheme: setTheme,
    syncThemeRadios: syncThemeRadios,
    renderBase: renderBase,
    buildLabels: buildLabels,
    thinLabels: thinLabels,
    labelStats: function () { return labelStats; },
    fitAll: fitAll,
    centerOn: centerOn,
    updateResolution: updateResolution,
    syncZoom: syncZoom,
    revealMap: revealMap,
    entriesAt: entriesAt,
    entryKind: entryKind,
    resolveClick: resolveClick,
    pointerPoint: pointerPoint,
    menuOpen: function () { return menuOpen; },
    menuState: function () {
      return { open: menuOpen, items: els.menu.hidden ? [] :
        Array.prototype.map.call(els.menu.querySelectorAll("button"), function (node) {
          return { act: node.getAttribute("data-act"),
                   entry: node.getAttribute("data-entry"),
                   text: node.textContent.slice(0, 60) };
        }) };
    },
    hideFaceInfo: hideFaceInfo,
    setRevealRegions: setRevealRegions,
    layoutReveal: layoutReveal,
    // 目标清单与选中：框架只有这一份「当前」，任务只能在 onSelect 里镜像。
    setTargets: setTargets,
    select: select,
    selected: function () { return selectedKey; },
    markList: markList,
    step: step,
    // 样式调节：面板与程序化设值同效（验收用它，任务一般不用）。
    setStyle: setStyle,
    styleState: styleStateNow,
    // 滑块之外也允许程序化设值：验收用它核对「调了之后 mask 真的跟着变」。
    setDimAlpha: setDimAlpha,
    // 只给验收看状态，不给任务接业务：这里没有 plan、候选号或 answers。
    revealState: function () {
      var regions = revealRegions();
      var currentItem = itemOf(selectedKey);
      return {
        dim: regions.length > 0,
        alpha: dimAlpha,
        alphaMin: DIM_ALPHA_MIN,
        alphaMax: DIM_ALPHA_MAX,
        hoverMs: HOVER_MS,
        regions: regions.map(function (item) { return item.key; }),
        taskRegions: dim.regions.map(function (item) { return item.key; }),
        // 当前项：key 与它的 refs 键（切图面后仍在，供验收核对「框与恢复区保留」）。
        selected: selectedKey,
        targets: currentItem ? locatedRefs(currentItem).map(function (row) {
          return String(row.geom.layer) + "|" + String(row.geom.oid);
        }) : [],
        targetTheme: currentItem && locatedRefs(currentItem).length
          ? locatedRefs(currentItem)[0].geom.theme : null,
        missing: currentItem ? currentItem.refs.length - locatedRefs(currentItem).length : 0,
        pins: pins.length,
        style: styleStateNow(),
        copies: dim.copies.length,
        // hover 仅表示「说明框现在说的是哪个面」，不代表恢复区。
        hover: dim.hover ? dim.hover.regionKey : null,
        // 只报「说的是哪一块、说了什么」：量框的尺寸会强制同步布局，
        // 真实项目那种几百个面的页面上会把读状态的调用拖到超时。
        tip: (els.tip && !els.tip.hidden) ? {
          oid: document.body.getAttribute("data-hover-tip"),
          text: els.tip.textContent
        } : null,
        click: dim.click ? dim.click.regionKey : null,
        mode: dim.click ? "click" : "none",
        pending: !!dim.timer
      };
    },
    copy: wbCopy,
    copyStatus: wbCopyStatus
  };
}
