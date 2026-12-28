"use strict";
/* 碎面审批台：任务侧。审批状态按现行后端规则（B##／N##、按规则默认、必答、偏离提醒、
   理由选填、草稿绑定方案哈希、一键复制 7 列 CSV），启动编排与复制流程都在这里；
   地图、图面、标注避让与入口消歧等共同能力来自 createFrame（templates/frame/frame.js）。 */
(function () {
  var DATA = JSON.parse(document.getElementById("wb-data").textContent || "{}");
  var CFG = DATA.config || {};
  var PROBLEMS = DATA.problems || [];
  var THEMES = DATA.themes || {};
  var COLOR = CFG.colors || {};
  var META = DATA.planMeta || {};
  var SLIVER_MAX = Number(CFG.sliverMax || 16);

  var FRAME = COLOR.frame || "#c8102e";
  var CAND = COLOR.cand || "#0b7a3b";
  var PIN = COLOR.current || "#7a1030";

  // 草稿只认同版本、同**完整** plan 哈希的那一份；v1 草稿不读不删、不自动迁移 B/N。
  var STORE_PREFIX = "sliver-approval-v2:";
  var STORE_VERSION = 2;
  var STORE_KEY = STORE_PREFIX + (META.sha256 || "nosha");

  var current = null;
  var filter = "all";
  var answers = Object.create(null);      // id -> {action, target, reason}
  var copied = null;                      // 上一次复制出的文本
  var savedMessage = "草稿已保存";
  var storageOK = true;
  var badges = [];

  // 显示要素索引：候选只有共边线，完整轮廓要从同层同 identity 的显示要素取。
  // 键是 `层|identity`，不拿候选号当 OID，也不按名称／面积／anchor 猜对象。
  // 当前块的几何由框架按目标项的内联几何画，这里不再另存一份 OID 索引。
  var SURFACE = Object.create(null);
  Object.keys(THEMES).forEach(function (id) {
    (THEMES[id].layers || []).forEach(function (layer) {
      (layer.features || []).forEach(function (f) {
        var surface = { layer: layer.key, oid: String(f.oid), theme: id,
                        rings: f.rings, name: f.name, area: f.area };
        if (f.identity) { SURFACE[layer.key + "|" + f.identity] = surface; }
      });
    });
  });

  function surfaceOf(layer, identity) {
    if (!layer || !identity) { return null; }
    return SURFACE[layer + "|" + identity] || null;
  }

  // 恢复区 key 统一为 `层|sourceOid`：当前块、候选与普通面指向同一对象时共用同一个 key。
  function regionOf(surface) {
    if (!surface) { return null; }
    return { key: surface.layer + "|" + surface.oid, theme: surface.theme,
             rings: surface.rings };
  }

  // 任务侧只推「已选并入候选」的恢复区：当前块的框与恢复区由框架按目标清单给。
  function syncReveal() {
    var regions = [];
    if (current) {
      var chosen = effective(current);
      if (chosen && chosen.action === "并入" && chosen.target) {
        var cand = candidateOf(current, chosen.target);
        if (cand) {
          var region = regionOf(surfaceOf(current.layer, cand.identity));
          if (region && region.rings && region.rings.length) { regions.push(region); }
        }
      }
    }
    // 无 current、无合法目标时也走这里：把旧区域清干净。
    frame.setRevealRegions(regions);
  }

  var els = {
    stage: document.getElementById("stage-title"),
    stageSub: document.getElementById("stage-sub"),
    counts: document.getElementById("wb-counts"),
    sc17: document.getElementById("wb-sc17-banner"),
    notice: document.getElementById("wb-notice"),
    list: document.getElementById("wb-list"),
    countAll: document.getElementById("count-all"),
    countRequired: document.getElementById("count-required"),
    countAnswered: document.getElementById("count-answered"),
    title: document.getElementById("card-title"),
    themeNote: document.getElementById("card-theme-note"),
    area: document.getElementById("card-area"),
    state: document.getElementById("card-state"),
    hintBanner: document.getElementById("card-hint-banner"),
    clear: document.getElementById("card-clear"),
    facts: document.getElementById("card-facts"),
    basis: document.getElementById("card-basis"),
    actions: document.getElementById("card-actions"),
    options: document.getElementById("card-options"),
    warning: document.getElementById("card-warning"),
    reasonRow: document.getElementById("reason-row"),
    reason: document.getElementById("reason"),
    error: document.getElementById("item-error"),
    hint: document.getElementById("card-hint"),
    copy: document.getElementById("copy"),
    copyLabel: document.getElementById("copy-label"),
    payload: document.getElementById("payload"),
    save: document.getElementById("save-state")
  };

  // ------------------------------------------------------------------ 共同能力

  var frame = createFrame({
    data: DATA,
    theme: THEMES.plan ? "plan" : Object.keys(THEMES)[0],
    task: {
      labels: pinLabels,
      occupy: occupiedBoxes,
      focusBox: currentFocusBox,
      legendRows: legendRows,
      faceNote: faceNote,
      entryLabel: entryLabel,
      entryAct: function (entry) { return parseEntry(entry).kind === "cand" ? "merge" : "view"; },
      onEntry: runAction,
      near: nearEntries,
      onSelect: onSelect,
      theme: function (id) { setTheme(id, {}); },
      focusAnchor: function () {
        // 没有当前对象 → null（回到全域）；有对象但无锚点 → 只给空锚点，框架保持原视野。
        if (!current) { return null; }
        return { anchor: (current.target && current.target.anchor) || null,
                 window_m: current.window_m };
      }
    }
  });
  var map = frame.map;

  // ------------------------------------------------------------------ 审批模型

  function byId(id) {
    for (var i = 0; i < PROBLEMS.length; i++) { if (PROBLEMS[i].id === id) { return PROBLEMS[i]; } }
    return null;
  }

  function candidateOf(problem, candId) {
    var list = problem.candidates || [];
    for (var i = 0; i < list.length; i++) { if (list[i].id === candId) { return list[i]; } }
    return null;
  }

  function defaultTargetOf(p) {
    return p.defaultAction === "并入" ? (p.defaultTarget || "") : "";
  }

  // 当前生效的决定：显式答复优先，否则按规则默认（未改判）
  function effective(p) {
    if (answers[p.id]) { return answers[p.id]; }
    if (!p.hasDefault || !p.defaultAction) { return null; }
    return { action: p.defaultAction, target: defaultTargetOf(p), reason: "", derived: true };
  }

  // 人工答复是否**完整**：保留不得带目标；并入的目标必须是本块候选。
  // 目标失效的旧草稿算半份答复（页面上标「待补」并阻断复制），不静默丢弃。
  function validAnswer(p, a) {
    if (!a) { return false; }
    if (a.action === "保留") { return !a.target; }
    if (a.action !== "并入" || !a.target) { return false; }
    var list = p.candidates || [];
    for (var i = 0; i < list.length; i++) { if (list[i].id === a.target) { return true; } }
    return false;
  }

  function stateOf(p) {
    var a = answers[p.id];
    if (a) { return validAnswer(p, a) ? "answered" : "incomplete"; }
    if (p.carried) { return "carried"; }
    if (p.needsDecision) { return "required"; }
    return "default";
  }

  function pillText(state) {
    return { default: "规则", required: "待答", answered: "已答", carried: "已核",
             incomplete: "待补" }[state] || state;
  }

  function counts() {
    var required = 0, answered = 0, defaults = 0, incomplete = 0, carried = 0;
    var hints = 0;
    PROBLEMS.forEach(function (p) {
      var state = stateOf(p);
      if (state === "required") { required++; }
      else if (state === "incomplete") { incomplete++; required++; }
      else if (state === "answered") { answered++; }
      else if (state === "carried") { carried++; }
      else { defaults++; }
      if (p.sanxianHint) { hints++; }
    });
    return { total: PROBLEMS.length, required: required, answered: answered,
             defaults: defaults, incomplete: incomplete, carried: carried, hints: hints };
  }

  function stateText(p) {
    var state = stateOf(p);
    if (state === "incomplete") { return "并入未选目标，待补齐"; }
    if (state === "answered") {
      var a = answers[p.id];
      if (a.action === "保留") { return "人工保留（未交办）"; }
      var cand = candidateOf(p, a.target);
      return "人工并入 " + a.target + (cand ? " · " + cand.name : "") + "（未交办）";
    }
    if (state === "carried") { return "沿用已核保留（未改判）"; }
    if (state === "required") { return "未答，必须表态"; }
    if (!p.hasDefault) { return (p.defaultNote || "默认处置未取得") + "（未改判）"; }
    return "按规则：" + defaultLabel(p) + "（未改判）";
  }

  function defaultLabel(p) {
    if (p.defaultAction === "并入" && p.defaultTarget) {
      var cand = candidateOf(p, p.defaultTarget);
      return "并入 " + p.defaultTarget + (cand ? " · " + cand.name : "");
    }
    if (p.defaultAction === "保留") { return "保留"; }
    return p.defaultAction || "—";
  }

  // ------------------------------------------------------------------ 问题入口（交给框架的目标清单）

  // 审批台不再自画框与红点：把每块登记成框架的一个目标项，选中、命中、红点、当前框、
  // 前后切换全走框架那一套。外观调节（线宽／红点）因此在审批台自动生效。
  // 几何内联给框架（不改 display 的 payload）；没有几何的块也进清单——详情照常切，
  // refs 为空即「该项无法在图上定位」。
  function targetItems() {
    return PROBLEMS.map(function (p) {
      var refs = [];
      if (p.target && p.target.rings && p.target.rings.length) {
        var state = frameState(p.target);
        var ref = {
          theme: p.theme, layer: p.layer, oid: p.target.oid,
          rings: p.target.rings, anchor: p.target.anchor || null,
          // `pin` 只管红点：框是 #c8102e、红点一直是深酒红，两者不互相带跑。
          style: { stroke: FRAME, pin: PIN, dash: frameDash(p.target) },
          // 页面自己的验收按块号找轮廓（与改前自画框时的标记一致）。
          attrs: { "data-block": p.block, "data-face": state }
        };
        if (p.target.holes) { ref.holes = p.target.holes; }
        refs.push(ref);
      }
      return {
        key: p.id,
        label: entryLabel(entryOf(p.id)),
        refs: refs,
        entry: entryOf(p.id),
        view: { anchor: (p.target && p.target.anchor) || null, window_m: p.window_m }
      };
    });
  }

  function setupTargets() {
    // `pinLegend:false`：红点那一行审批台自己写（「红点：当前块」）；
    // `hoverTarget:false`：悬停不认识目标——框线、红点、块号上不出说明框，框内照旧讲底图。
    frame.setTargets(targetItems(),
                     { hit: "stroke", step: "all", keepOnThemeSwitch: false,
                       pinLegend: false, hoverTarget: false });
  }

  // 框架选中变了（点图、点块号、点清单、前后切换、复制前跳转都走这里）：
  // 审批台只做「镜像当前块 + 重画卡片与候选」，不另存一份当前。
  function onSelect(key) {
    current = key === null ? null : byId(key);
    document.body.setAttribute("data-current", current ? current.id : "");
    renderCard();
    renderList();
    renderCandidates();
    frame.thinLabels();
  }

  function frameState(target) {
    if (!target) { return "none"; }
    if (target.frameState) { return target.frameState; }
    return target.hasFace ? "face" : "locator";
  }

  function frameDash(target) {
    var state = frameState(target);
    if (state === "face") { return null; }
    if (state === "unverified") { return "7 4"; }   // 长虚线：本层有面但未核实对应
    return "8 5";                                    // 短虚线：本层无此面，只是登记位置
  }

  function renderCandidates() {
    frame.groups.cand.clearLayers();
    frame.groups.hit.clearLayers();
    badges.forEach(function (badge) { map.removeLayer(badge); });
    badges = [];
    if (!current) { syncReveal(); return; }
    var chosen = effective(current);
    var chosenTarget = chosen && chosen.action === "并入" ? chosen.target : "";
    (current.candidates || []).forEach(function (cand) {
      // 已选候选补完整面轮廓（共边线保留）：只描边，不填色，不接点击。
      if (chosenTarget === cand.id) {
        var surface = surfaceOf(current.layer, cand.identity);
        if (surface && surface.rings && surface.rings.length) {
          var faceLine = L.polygon(frame.toLatLngs(surface.rings), {
            className: "wb-cand-face", pane: "wb-cand", color: CAND, weight: 5,
            opacity: 1, fill: false, interactive: false
          });
          frame.groups.cand.addLayer(faceLine);
          frame.tag(faceLine, { "data-cand-face": cand.id });
        }
      }
      (cand.shared || []).forEach(function (segment) {
        if (segment.length < 2) { return; }
        var latlngs = segment.map(function (pt) { return [pt[1], pt[0]]; });
        var hitLine = L.polyline(latlngs, {
          className: "wb-cand-hit", pane: "wb-hit", color: CAND, weight: 12,
          opacity: 0, interactive: true, bubblingMouseEvents: false
        });
        hitLine.on("click", function (event) {
          frame.stopLeaflet(event);
          var picked = frame.resolveClick(event, candEntryOf(current.id, cand.id));
          if (picked) { runAction(picked); }
        });
        frame.groups.hit.addLayer(hitLine);
        frame.tag(hitLine, { "data-cand-hit": cand.id,
                             "data-entry": candEntryOf(current.id, cand.id) });

        var line = L.polyline(latlngs, {
          className: "wb-cand", pane: "wb-cand", color: CAND, weight: 3.5,
          opacity: 1, interactive: false
        });
        frame.groups.cand.addLayer(line);
        frame.tag(line, { "data-cand": cand.id });

        if (chosenTarget === cand.id) {
          var halo = L.polyline(segment.map(function (pt) { return [pt[1], pt[0]]; }), {
            className: "wb-cand-halo", pane: "wb-cand", color: CAND, weight: 7,
            opacity: 0.85, interactive: false
          });
          frame.groups.cand.addLayer(halo);
        }
      });
      var badge = L.marker([cand.anchor[1], cand.anchor[0]], {
        icon: L.divIcon({
          className: "wb-badge",
          html: "<span>" + frame.esc(cand.id) + "</span>",
          iconSize: [0, 0],
          iconAnchor: [0, 0]
        }),
        keyboard: false
      });
      badge.on("click", function (event) {
        frame.stopLeaflet(event);
        var picked = frame.resolveClick(event, candEntryOf(current.id, cand.id));
        if (picked) { runAction(picked); }
      });
      badge.addTo(map);
      badge.__entry = candEntryOf(current.id, cand.id);
      frame.tag(badge, { "data-cand": cand.id, "data-entry": badge.__entry });
      if (chosenTarget === cand.id) {
        var el = badge.getElement();
        if (el) { el.setAttribute("data-sel", "1"); }
      }
      badges.push(badge);
    });
    syncReveal();
  }

  // ------------------------------------------------------------------ 命中与消歧

  // 入口字符串用 "|" 分隔：问题 id 是「块号::层名」，不能再拿 ":" 当分隔符
  function entryOf(problemId) { return "problem|" + problemId; }
  function candEntryOf(problemId, candId) { return "cand|" + problemId + "|" + candId; }

  function parseEntry(entry) {
    var parts = String(entry || "").split("|");
    if (parts[0] === "problem") { return { kind: "problem", id: parts.slice(1).join("|") }; }
    if (parts[0] === "cand") {
      return { kind: "cand", id: parts.slice(1, -1).join("|"), candId: parts[parts.length - 1] };
    }
    if (parts[0] === "face") { return { kind: "face", layer: parts[1], oid: parts[2] }; }
    return { kind: "none" };
  }

  function entryLabel(entry) {
    var parsed = parseEntry(entry);
    if (parsed.kind === "problem") {
      var p = byId(parsed.id);
      return p ? ("查看问题 " + p.block + " · " + p.layerLabel) : "查看该问题";
    }
    if (parsed.kind === "cand") {
      var owner = byId(parsed.id);
      var cand = owner ? candidateOf(owner, parsed.candId) : null;
      if (!owner) { return "并入候选 " + parsed.candId; }
      return "把 " + owner.block + " 并入 " + parsed.candId + " " +
        (cand ? cand.name + "（共边 " + cand.shared_m + " m）" : "");
    }
    return entry;
  }

  // 交给共同框架的半径命中：红点的命中区由框架按可见红点提供，这里只补候选徽章。
  function nearEntries(x, y) {
    var near = [];
    badges.forEach(function (badge) {
      var el = badge.getElement();
      if (!el) { return; }
      var box = el.getBoundingClientRect();
      if (Math.abs(x - box.left) <= 10 && Math.abs(y - box.top) <= 10) {
        near.push({ entry: badge.__entry || "",
                    d: Math.hypot(x - box.left, y - box.top) });
      }
    });
    return near;
  }

  function problemsOfTheme() {
    return PROBLEMS.filter(function (p) { return p.theme === frame.theme(); });
  }

  // 标注项：块号跟着当前块走（当前块的标注优先落位，且允许压住占用区）。
  // 有锚点就出块号（不再依赖「有没有红点」：默认档只显示当前块的红点，块号照旧全部显示），
  // 并带 entry——点块号即选中该块，是红点隐藏后图上的入口。
  function pinLabels() {
    var items = [];
    problemsOfTheme().forEach(function (p) {
      if (!p.target || !p.target.anchor) { return; }
      items.push({
        kind: "pin", text: p.block, x: p.target.anchor[0], y: p.target.anchor[1],
        anchors: [p.target.anchor], area: 0, block: p.block, entry: entryOf(p.id),
        prio: function () { return current && p.block === current.block ? -3 : -2; },
        force: function () { return !!(current && p.block === current.block); }
      });
    });
    return items;
  }

  // 占用区：候选徽章与当前块中心不能被名称盖住；可见红点的占用由框架自动并入。
  function occupiedBoxes() {
    var out = [];
    badges.forEach(function (badge) {
      var el = badge.getElement();
      if (!el) { return; }
      var box = el.getBoundingClientRect();
      out.push([box.left - 12, box.top - 12, box.left + 12, box.top + 12]);
    });
    return out;
  }

  function currentFocusBox() {
    if (!current || !current.target || !current.target.anchor) { return null; }
    var mid = map.latLngToContainerPoint([current.target.anchor[1], current.target.anchor[0]]);
    return [mid.x - 55, mid.y - 55, mid.x + 55, mid.y + 55];
  }

  function legendRows() {
    var pinMode = frame.styleState().pinMode;
    return [["红框：问题碎面（实线＝已核实面／长虚线＝未核实／短虚线＝仅登记位置）", FRAME, "line"],
            ["绿边／绿圈：当前块可并入的整块邻居（N## ）", CAND, "line"],
            [pinMode === "current" ? "红点：当前块" : "红点：问题入口（可点）", PIN, "dot"]];
  }

  function faceNote(face) {
    var problem = null;
    PROBLEMS.forEach(function (p) {
      if (p.target && String(p.target.oid) === String(face.oid) && p.layer === face.key) {
        problem = p;
      }
    });
    return [problem ? "依据摘要：" + problem.rule + " · " + problem.classLabel
                    : "本面无问题登记",
            "只读浏览：不改当前块，也不改任何答复"];
  }

  function runAction(action) {
    if (!action) { return; }
    var parsed = parseEntry(action.entry);
    if (action.act === "problem") {
      frame.select(parsed.id, { move: false, via: "map" });
      return;
    }
    if (action.act === "cand") {
      var owner = byId(parsed.id);
      if (!owner || !current || owner.id !== current.id) { return; }
      toggleCandidate(parsed.candId);
    }
  }

  // ------------------------------------------------------------------ 列表与卡片

  function visibleProblems() {
    return PROBLEMS.filter(function (p) {
      var state = stateOf(p);
      if (filter === "required") { return state === "required" || state === "incomplete"; }
      if (filter === "answered") { return state === "answered" || state === "carried"; }
      return true;
    });
  }

  function renderList() {
    els.list.textContent = "";
    var rows = visibleProblems();
    if (!rows.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = filter === "answered" ? "还没有人工答复；规则默认不写行。"
        : "当前筛选下没有对象，可切回「全部」。";
      els.list.appendChild(empty);
    }
    rows.forEach(function (p) {
      var state = stateOf(p);
      var hint = p.sanxianHint;
      var button = document.createElement("button");
      button.type = "button";
      button.className = "queue-row" +
        (current && current.id === p.id ? " active" : "") + (hint ? " has-hint" : "");
      button.setAttribute("data-problem", p.id);
      button.setAttribute("data-kind", state);
      if (hint) { button.setAttribute("data-hint", hint.kind); }
      button.setAttribute("aria-current", current && current.id === p.id ? "true" : "false");
      button.title = p.block + " · " + (p.target && p.target.name ? p.target.name : "（无名称）") +
        " · " + pillText(state) + (hint ? " · " + hint.label : "");
      var id = document.createElement("span");
      id.className = "row-id";
      id.textContent = p.block;
      var name = document.createElement("span");
      name.className = "row-name";
      name.textContent = (p.target && p.target.name ? p.target.name : "（无名称）");
      var meta = document.createElement("span");
      meta.className = "row-meta";
      meta.textContent = p.layer + " · " + p.rule + " · " + stateText(p);
      name.appendChild(meta);
      if (hint) {
        var tag = document.createElement("span");
        tag.className = "hint-tag";
        tag.textContent = "⚠ " + hint.label;
        name.appendChild(tag);
      }
      var pill = document.createElement("span");
      pill.className = "pill " + state;
      pill.textContent = pillText(state);
      button.appendChild(id);
      button.appendChild(name);
      button.appendChild(pill);
      button.addEventListener("click", function () {
        frame.select(p.id, { move: true, via: "list" });
      });
      els.list.appendChild(button);
    });

    var c = counts();
    els.countAll.textContent = String(c.total);
    els.countRequired.textContent = String(c.required);
    els.countAnswered.textContent = String(c.answered);
    els.counts.textContent = "全部 " + c.total + " · 待答 " + c.required + " · 已答 " + c.answered +
      " · 规则默认 " + c.defaults + (c.unresolved ? " · 未核实 " + c.unresolved : "");
    if (c.hints) {
      var hintCount = document.createElement("span");
      hintCount.className = "hint-count";
      hintCount.textContent = " · ⚠ 提示 " + c.hints;
      els.counts.appendChild(hintCount);
    }
    document.body.setAttribute("data-pending", String(c.required));
    document.body.setAttribute("data-hints", String(c.hints));
    els.counts.setAttribute("data-hints", String(c.hints));
    Array.prototype.forEach.call(document.querySelectorAll("[data-filter]"), function (node) {
      node.classList.toggle("active", node.getAttribute("data-filter") === filter);
    });
  }

  // 管控段 SC-17 预警：官方 3503 是「层内 < 1 m² 碎面合计 > 1 m² → 一级硬错、不可填
  // 例外」。这里按**当前生效选择**（规则默认 + 已点选改判）实时重算预计留存的极小碎面，
  // 只提示风险：不锁死「复制结果」、不改任何答复、不阻断导出。
  var SC17_TINY = 1.0;
  var SC17_LIMIT = 1.0;

  function sc17State() {
    var stage = META.stage || "";
    var hasZone = PROBLEMS.some(function (p) { return p.layer === "GKBJ"; });
    if (stage !== "boundary" && !hasZone) {
      return { applies: false, exceeded: false, count: 0, total: 0 };
    }
    var count = 0;
    var total = 0;
    PROBLEMS.forEach(function (p) {
      if (p.layer !== "GKBJ" || !p.target) { return; }
      var area = Number(p.target.area);
      if (!(area >= 0) || area >= SC17_TINY) { return; }
      var eff = effective(p);
      // 只有**完整**的「并入本块候选」才真的不会留在这层；保留、未答、半份答复都算
      // 「预计留存」——那正是会累加成 3503 硬错的部分。
      if (eff && eff.action === "并入" && validAnswer(p, eff)) { return; }
      count += 1;
      total += area;
    });
    return { applies: true, exceeded: total > SC17_LIMIT + 1e-9,
             count: count, total: total };
  }

  function renderSc17Banner() {
    if (!els.sc17) { return; }
    var state = sc17State();
    if (!state.applies || !state.exceeded) {
      els.sc17.textContent = "";
      els.sc17.hidden = true;
      els.sc17.setAttribute("data-exceeded", "no");
      return;
    }
    els.sc17.textContent = "";
    var strong = document.createElement("strong");
    strong.textContent = "⚠ 3503 硬错预警：";
    els.sc17.appendChild(strong);
    els.sc17.appendChild(document.createTextNode(
      "当前管控段预计留存 " + state.count + " 块 < 1 m² 极小碎面（合计 " +
      state.total.toFixed(4) + " m² > 1.0 m²），送检时官方质检将报 3503 一级硬错" +
      "（扣 100 分且不允许填报例外）！建议将部分极小碎面改判并入相邻图斑" +
      "（本提示不锁死复制结果）。"));
    els.sc17.hidden = false;
    els.sc17.setAttribute("data-exceeded", "yes");
  }

  // 底图不完整的明示：非审批底图记录不能可靠呈现时，本页不画它、不伪造轮廓，
  // 也不静默漏掉——页头按层给准确条数。审批对象与候选集合不受影响（导出器另有硬门）。
  function renderNotice() {
    if (!els.notice) { return; }
    var missing = (DATA.meta && DATA.meta.renderMissing) || {};
    var parts = [];
    ["GHDLTB", "GKBJ"].forEach(function (layer) {
      var count = Number(missing[layer] || 0);
      if (count) {
        parts.push((layer === "GHDLTB" ? "规划地类层" : "管控边界层") + " " + count + " 条");
      }
    });
    var text = parts.length
      ? "底图不完整：有 " + parts.join("、") + " 记录无法可靠呈现（曲线或非面几何），" +
        "本页不画这些记录，也不伪造轮廓；审批对象与候选集合不受影响。"
      : "";
    if ((DATA.meta && DATA.meta.village) === "missing") {
      text += (text ? " " : "") + "村界资料缺失：" +
        ((DATA.meta && DATA.meta.villageError) || "本段输入找不到村界层") + "。";
    }
    els.notice.textContent = text;
    els.notice.hidden = !text;
    if (text) { els.notice.setAttribute("data-incomplete", String(parts.length > 0)); }
    else { els.notice.removeAttribute("data-incomplete"); }
  }

  // 跨三线并入提示条：只提示、不拦截（不改默认选中项、不要求写理由、不阻断复制）
  function renderHintBanner(p) {
    if (!els.hintBanner) { return; }
    var hint = p ? p.sanxianHint : null;
    if (!hint) {
      els.hintBanner.textContent = "";
      els.hintBanner.hidden = true;
      els.hintBanner.removeAttribute("data-hint");
      return;
    }
    els.hintBanner.textContent = "";
    var mark = document.createElement("strong");
    mark.textContent = "⚠ " + (hint.label || "跨三线并入");
    els.hintBanner.appendChild(mark);
    els.hintBanner.appendChild(document.createTextNode("：" + (hint.detail || "")));
    els.hintBanner.setAttribute("data-hint", hint.kind || "");
    els.hintBanner.hidden = false;
  }

  function renderCard() {
    if (!current) {
      els.title.textContent = "请从清单或地图选择一个碎面";
      els.themeNote.hidden = true;
      els.area.textContent = "—";
      els.state.textContent = "未选";
      els.state.setAttribute("data-kind", "none");
      els.facts.textContent = "";
      els.basis.textContent = "";
      els.actions.hidden = true;
      els.options.textContent = "";
      els.warning.hidden = true;
      els.reasonRow.hidden = true;
      els.clear.hidden = true;
      els.error.hidden = true;
      els.hint.textContent = "";
      renderHintBanner(null);
      return;
    }
    var p = current;
    var state = stateOf(p);
    var themeLabel = THEMES[p.theme] ? THEMES[p.theme].label : p.theme;

    els.title.textContent = p.block + " · " +
      (p.target && p.target.name ? p.target.name : "（无名称）") + " · " + p.layerLabel;
    if (p.theme !== frame.theme()) {
      els.themeNote.textContent = "当前块属于「" + themeLabel + "」，本页正在看另一张图；" +
        "点「定位当前」会自动切回去。";
      els.themeNote.hidden = false;
    } else {
      els.themeNote.hidden = true;
    }

    els.area.textContent = frame.areaText(p.target && p.target.area);
    els.state.textContent = stateText(p);
    els.state.setAttribute("data-kind", state);
    els.state.className = "pill " + state;
    renderHintBanner(p);

    els.facts.textContent = "";
    (p.facts || []).forEach(function (pair) {
      var dt = document.createElement("dt");
      dt.textContent = pair[0];
      var dd = document.createElement("dd");
      dd.textContent = pair[1];
      els.facts.appendChild(dt);
      els.facts.appendChild(dd);
    });
    if (p.defaultAction) {
      var dt2 = document.createElement("dt");
      dt2.textContent = "本轮默认";
      var dd2 = document.createElement("dd");
      dd2.textContent = defaultLabel(p);
      els.facts.appendChild(dt2);
      els.facts.appendChild(dd2);
    }
    if (p.needsDecision) {
      var dt3 = document.createElement("dt");
      dt3.textContent = "是否必答";
      var dd3 = document.createElement("dd");
      dd3.textContent = "是（未答可留待同段续审，不会被当成保留）";
      els.facts.appendChild(dt3);
      els.facts.appendChild(dd3);
    }
    if (p.classLabel) {
      var dt4 = document.createElement("dt");
      dt4.textContent = "分类依据";
      var dd4 = document.createElement("dd");
      dd4.textContent = p.classLabel;
      els.facts.appendChild(dt4);
      els.facts.appendChild(dd4);
    }
    if (p.defaultStatus === "unresolved") {
      var dt5 = document.createElement("dt");
      dt5.textContent = "默认处置";
      var dd5 = document.createElement("dd");
      dd5.textContent = (p.defaultNote || "默认处置未取得") +
        "（不预选，也不因此变成必答）";
      els.facts.appendChild(dt5);
      els.facts.appendChild(dd5);
    }

    els.basis.textContent = "";
    if ((p.basis || []).length) {
      var head = document.createElement("span");
      head.className = "lbl";
      head.textContent = "已审定依据：";
      els.basis.appendChild(head);
      var ul = document.createElement("ul");
      (p.basis || []).forEach(function (line) {
        var li = document.createElement("li");
        li.textContent = line;
        ul.appendChild(li);
      });
      els.basis.appendChild(ul);
    }

    els.options.textContent = "";
    els.error.hidden = true;

    els.actions.hidden = false;
    var selected = effective(p);
    var selectedValue = "original";
    if (answers[p.id]) {
      selectedValue = answers[p.id].action === "保留" ? "keep" : (answers[p.id].target || "keep");
    }

    function addOption(value, kind, text, hint, warning) {
      var label = document.createElement("label");
      label.className = "option" + (selectedValue === value ? " selected" : "");
      var input = document.createElement("input");
      input.type = "radio";
      input.name = "decision";
      input.value = value;
      input.setAttribute("data-opt", kind);
      if (value && value.indexOf("N") === 0) { input.setAttribute("data-cand", value); }
      input.checked = selectedValue === value;
      input.addEventListener("change", function () { chooseOption(kind, value); });
      var body = document.createElement("span");
      if (value && value.indexOf("N") === 0) {
        var mono = document.createElement("span");
        mono.className = "opt-n";
        mono.textContent = value;
        body.appendChild(mono);
      }
      body.appendChild(document.createTextNode(text));
      if (hint) {
        var small = document.createElement("span");
        small.className = "opt-hint";
        small.textContent = hint;
        body.appendChild(small);
      }
      if (warning) {
        var warn = document.createElement("span");
        warn.className = "opt-warn";
        warn.textContent = "⚠ 可能偏离";
        body.appendChild(warn);
      }
      label.appendChild(input);
      label.appendChild(body);
      els.options.appendChild(label);
    }

    // 顺序：默认项（未改判）→ 人工保留 → 其它候选
    if (p.carried) {
      addOption("original", "original", "沿用已核保留", "（上一轮已核实承接）");
    } else if (p.needsDecision) {
      addOption("keep", "keep", "人工保留", "本块无规则答案，保留需你明确表态");
    } else if (p.defaultAction === "并入" && p.defaultTarget) {
      var defCand = candidateOf(p, p.defaultTarget);
      addOption("original", "original", "按规则：并入 " + p.defaultTarget +
        (defCand ? " · " + defCand.name : ""), defCand ? "共边 " + defCand.shared_m + " m" : "",
        !!(defCand && defCand.warning));
      addOption("keep", "keep", "人工保留", "改判保留，不并入");
    } else if (p.hasDefault) {
      addOption("original", "original", "按规则：保留（" + p.rule + "）", "未改判时按此执行");
      // 不再渲染「人工保留（重申）」：按规则保留、本来不写行的块，被点一下就成了
      // 一条人工批复，违背「不把规则默认抄成人工批复」原则。
      // 唯一例外是旧草稿里已经存了这条答复——不显示选项会变成「有答复却没有对应
      // 单选」，那种状态更不可解释；用户可以点「清除答复」消掉它。
      if (answers[p.id] && answers[p.id].action === "保留") {
        addOption("keep", "keep", "人工保留（原草稿）", "旧草稿里的答复，可清除");
      }
    } else {
      addOption("keep", "keep", "人工保留", "");
      if (p.defaultStatus === "unresolved") {
        var noDefault = document.createElement("p");
        noDefault.className = "opt-hint";
        noDefault.textContent = (p.defaultNote || "默认处置未取得") +
          "：本页不预选，也不因此变成必答。";
        els.options.appendChild(noDefault);
      }
    }

    (p.candidates || []).forEach(function (cand) {
      if (cand.id === defaultTargetOf(p)) { return; }     // 默认项已单独成行
      addOption(cand.id, "merge", cand.name || "（无名称）",
        "共边 " + cand.shared_m + " m" + (cand.sanxian ? " · 三线邻居" : ""),
        !!cand.warning);
    });

    if (!(p.candidates || []).length && p.needsDecision) {
      var note = document.createElement("p");
      note.className = "opt-hint";
      note.textContent = "本块没有合法的整块共边邻居（邻居都是 < " + SLIVER_MAX +
        " m² 的碎面，或没有共边），只能人工保留或留待续审。";
      els.options.appendChild(note);
    }

    // 偏离提醒：跟着当前生效的并入目标走
    var eff = effective(p);
    var warnCand = eff && eff.action === "并入" ? candidateOf(p, eff.target) : null;
    if (warnCand && warnCand.warning) {
      els.warning.textContent = "";
      var strong = document.createElement("strong");
      strong.textContent = "⚠ 偏离提醒";
      els.warning.appendChild(strong);
      els.warning.appendChild(document.createTextNode(warnCand.warning));
      els.warning.hidden = false;
    } else {
      els.warning.hidden = true;
      els.warning.textContent = "";
    }

    var answer = answers[p.id];
    els.reasonRow.hidden = !answer;
    if (answer) {
      if (document.activeElement !== els.reason) { els.reason.value = answer.reason || ""; }
    } else {
      els.reason.value = "";
    }

    els.clear.hidden = !answer;
    els.clear.textContent = p.needsDecision ? "清除答复" : "恢复原方案";

    els.hint.textContent = answer
      ? "本块已有人工答复；复制时只写这一行。理由留空合法。"
      : (p.needsDecision
          ? "必须表态：未答可留待同段续审，不会被当成人工保留。"
          : "未改判时按规则执行，不写 CSV 行；改判才写行。");
  }

  function chooseOption(kind, value) {
    var p = current;
    if (!p) { return; }
    var previous = answers[p.id];
    var reason = previous ? (previous.reason || "") : "";
    if (kind === "original") {
      delete answers[p.id];
    } else if (kind === "keep") {
      answers[p.id] = { action: "保留", target: "", reason: reason };
    } else {
      answers[p.id] = { action: "并入", target: value, reason: reason };
    }
    afterChange(false);
  }

  function toggleCandidate(candId) {
    var p = current;
    if (!p) { return; }
    var previous = answers[p.id];
    answers[p.id] = { action: "并入", target: candId,
                      reason: previous ? (previous.reason || "") : "" };
    afterChange(false);
  }

  function clearAnswer() {
    var p = current;
    if (!p) { return; }
    delete answers[p.id];
    afterChange(false);
  }

  function afterChange(fromReason) {
    frame.hideFaceInfo();
    saveDraft();
    renderCard();
    renderList();
    renderCandidates();
    frame.thinLabels();
    renderSc17Banner();
    renderPayload();
    if (!fromReason) { markChanged(); }
  }

  // ------------------------------------------------------------------ 复制内容

  function csvCell(value) {
    var text = String(value === null || value === undefined ? "" : value);
    return /[",\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
  }

  function answerRows() {
    var rows = [];
    PROBLEMS.forEach(function (p) {
      var a = answers[p.id];
      if (!validAnswer(p, a)) { return; }   // 半份答复不写行，也不进预览
      rows.push({
        problem: p,
        cells: [META.stamp, p.layer, p.block, a.action,
                a.action === "并入" ? (a.target || "") : "",
                a.reason || "", META.fingerprint]
      });
    });
    return rows;
  }

  function incompleteProblem() {
    var bad = null;
    PROBLEMS.forEach(function (p) {
      var a = answers[p.id];
      if (a && !validAnswer(p, a) && !bad) { bad = p; }
    });
    return bad;
  }

  function payloadText() {
    var rows = answerRows();
    var c = counts();
    var lead = (!rows.length && c.required === 0)
      ? "本轮共 " + PROBLEMS.length + " 块，全部按规则默认处理（无需逐块改判），请执行。"
      : "请按以下审批结果执行本轮碎面处理。";
    var lines = [lead,
                 "方案：" + (META.filename || ("碎面处理_plan_" + (META.sha256 || "") + ".json")),
                 "运行戳,层,块号,决定,并入对象,理由,计划指纹"];
    rows.forEach(function (row) {
      lines.push(row.cells.map(csvCell).join(","));
    });
    return lines.join("\n");
  }

  function renderPayload() {
    var text = payloadText();
    els.payload.value = text;
    if (copied && copied !== text) {
      els.copyLabel.textContent = "重新复制结果";
      frame.copyStatus("内容已修改，需重新复制；已发出去的旧内容不会自动更新。", true);
    } else {
      els.copyLabel.textContent = "复制结果";
    }
  }

  function markChanged() {
    if (copied && copied !== payloadText()) {
      els.copyLabel.textContent = "重新复制结果";
      frame.copyStatus("内容已修改，需重新复制；已发出去的旧内容不会自动更新。", true);
    }
  }

  // 共同工具只负责复制、1.2 秒兜底与预览；能不能复制、复制后说什么仍由本任务判断。
  function copyResults() {
    var bad = incompleteProblem();
    if (bad) {
      frame.select(bad.id, { move: true, via: "api" });
      els.error.textContent = "这份人工答复尚未完整：请补齐并入目标，或明确清除本项答复。";
      els.error.hidden = false;
      var input = document.querySelector("#card-options input");
      if (input) { input.focus(); }
      frame.copyStatus(bad.block + " 的答复未填完整，尚未复制。", true);
      return;
    }
    var text = payloadText();
    var c = counts();
    frame.copy(text, function (outcome) {
      if (outcome === "ok") {
        copied = text;
        renderPayload();
        frame.copyStatus("已复制。" +
          (c.required ? "仍有 " + c.required + " 块待答，可留待同段续审。" : ""), false);
        return;
      }
      if (outcome === "manual") {
        frame.copyStatus("自动复制不可用，请在「查看复制内容」框里手动复制。", true);
        return;
      }
      frame.copyStatus("已请求复制；若粘贴为空，请展开「查看复制内容」手动复制。", false);
    });
  }

  // ------------------------------------------------------------------ 草稿

  function saveDraft() {
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify({
        version: STORE_VERSION, sha256: META.sha256 || "",
        answers: answers, current: current ? current.id : null
      }));
      storageOK = true;
    } catch (error) {
      storageOK = false;
    }
    els.save.className = "save" + (storageOK ? "" : " bad");
    els.save.textContent = storageOK ? savedMessage + "（仅本浏览器，不代表已批准）"
      : "⚠ 草稿未保存，刷新会丢失";
    els.save.title = "草稿键 " + STORE_KEY;
  }

  function restoreDraft() {
    answers = Object.create(null);
    current = PROBLEMS.length ? PROBLEMS[0] : null;
    savedMessage = "草稿已保存";
    try {
      var raw = localStorage.getItem(STORE_KEY);
      if (raw) {
        var draft = JSON.parse(raw);
        // 只认同版本、同完整 plan 哈希的草稿；v1／异 plan 一律不恢复（也不删）。
        if (draft && draft.version === STORE_VERSION &&
            draft.sha256 === (META.sha256 || "")) {
          var restored = draft.answers || {};
          Object.keys(restored).forEach(function (id) {
            var entry = restored[id];
            if (!byId(id) || !entry) { return; }
            if (entry.action !== "保留" && entry.action !== "并入") { return; }
            // 目标失效也保留：半份答复不能被悄悄丢弃，页面上标「待补」并阻断复制
            answers[id] = { action: entry.action, target: entry.target || "",
                            reason: String(entry.reason || "") };
          });
          if (draft.current && byId(draft.current)) { current = byId(draft.current); }
          savedMessage = "已恢复本轮草稿";
        }
      }
    } catch (error) {
      storageOK = false;
    }
    saveDraft();
  }

  // ------------------------------------------------------------------ events

  els.clear.addEventListener("click", clearAnswer);
  els.copy.addEventListener("click", copyResults);

  els.reason.addEventListener("input", function () {
    if (!current || !answers[current.id]) { return; }
    answers[current.id].reason = els.reason.value;
    saveDraft();
    els.payload.value = payloadText();
    markChanged();
  });

  Array.prototype.forEach.call(document.querySelectorAll("[data-filter]"), function (node) {
    node.addEventListener("click", function () {
      filter = node.getAttribute("data-filter");
      renderList();
    });
  });

  // ------------------------------------------------------------------ 图面

  function renderTheme() {
    frame.renderBase();
    frame.buildLabels();
    renderCandidates();
    frame.thinLabels();
  }

  function setTheme(id, opts) {
    if (!THEMES[id]) { return; }
    var was = frame.theme();
    frame.setTheme(id);
    renderTheme();
    renderCard();
    renderList();
    if (was !== id) { document.body.setAttribute("data-theme-switch", was + "->" + id); }
    if (!opts || opts.relayout !== false) { frame.thinLabels(); }
  }

  // ------------------------------------------------------------------ boot

  var stageLayers = [];
  PROBLEMS.forEach(function (p) { if (stageLayers.indexOf(p.layer) < 0) { stageLayers.push(p.layer); } });
  els.stage.textContent = stageLayers.length === 1
    ? (stageLayers[0] === "GHDLTB" ? "地类段" : "管控段") + " · 本轮碎面"
    : "地类＋管控 · 本轮碎面";
  els.stageSub.textContent = "方案 " + (META.stamp || "—") + " · 指纹 " +
    (META.fingerprint || "—") + (META.stage ? " · 段 " + META.stage : "");

  restoreDraft();
  if (current) {
    if (current.theme !== frame.theme()) { frame.setTheme(current.theme); }
  }
  frame.syncThemeRadios();
  // 目标清单先进框架：此后框、红点、命中、当前项、前后切换都由框架按它画。
  setupTargets();
  // 先把面板撑到实高再量地图：`.current` 要等 `renderCard()` 填进选项才有最终高度，
  // 之前就 `fitAll()` 量到的是「还没长高」的容器；面板一长高，地图下半部（含候选
  // 徽章）就落进裁切区。顺序：填面板 → 选中当前块 → 让 Leaflet 重算尺寸 → 画图面
  // → 取视野 → 画候选。
  renderList();
  renderNotice();
  renderSc17Banner();
  renderCard();
  frame.select(current ? current.id : null, { move: false, via: "api" });
  map.invalidateSize({ animate: false, pan: false });
  renderTheme();
  frame.fitAll();
  frame.updateResolution();
  frame.syncZoom();
  renderCandidates();
  renderPayload();

  window.__wb = {
    ready: true,
    data: DATA,
    planMeta: META,
    themes: Object.keys(THEMES),
    theme: function () { return frame.theme(); },
    setTheme: function (id) { setTheme(id, {}); },
    problems: PROBLEMS.map(function (p) {
      return {
        id: p.id, block: p.block, layer: p.layer, theme: p.theme, rule: p.rule,
        mode: p.mode, needsDecision: !!p.needsDecision, hasDefault: !!p.hasDefault,
        defaultStatus: p.defaultStatus || "complete",
        defaultNote: p.defaultNote || "",
        carried: !!p.carried,
        defaultAction: p.defaultAction || "", defaultTarget: p.defaultTarget || "",
        classLabel: p.classLabel, facts: p.facts,
        target: p.target ? { oid: p.target.oid, name: p.target.name,
                             area: p.target.area, anchor: p.target.anchor } : null,
        sanxianHint: p.sanxianHint ? { kind: p.sanxianHint.kind,
                                       label: p.sanxianHint.label,
                                       detail: p.sanxianHint.detail } : null,
        candidates: (p.candidates || []).map(function (c) {
          return { id: c.id, identity: c.identity, name: c.name, key: c.key,
                   sanxian: !!c.sanxian, area: c.area, shared_m: c.shared_m,
                   shared: c.shared, anchor: c.anchor, warning: c.warning || "",
                   deviation: c.deviation };
        })
      };
    }),
    map: map,
    // 共同地图：验收要读淡化／恢复状态；它本身不含任何审批数据。
    frame: frame,
    current: function () { return current ? current.id : null; },
    answers: function () { return JSON.parse(JSON.stringify(answers)); },
    answerOf: function (id) { return answers[id] ? JSON.parse(JSON.stringify(answers[id])) : null; },
    clearAll: function () {
      answers = Object.create(null);
      saveDraft();
      renderCard();
      renderList();
      renderCandidates();
      renderSc17Banner();
      renderPayload();
    },
    seedAnswers: function (seed) {
      // 验收脚本用：直接写入答复状态（含「并入但缺目标」的半份答复）
      answers = Object.create(null);
      Object.keys(seed || {}).forEach(function (id) {
        var entry = seed[id];
        if (!byId(id) || !entry) { return; }
        answers[id] = { action: entry.action, target: entry.target || "",
                        reason: entry.reason || "" };
      });
      saveDraft();
      renderCard();
      renderList();
      renderCandidates();
      renderSc17Banner();
      renderPayload();
    },
    labels: function () { return JSON.parse(JSON.stringify(frame.labelStats())); },
    resolution: function () { return Math.pow(2, map.getZoom()); },
    counts: counts,
    sc17: sc17State,
    selectProblem: function (id) { frame.select(id, { move: false, via: "api" }); },
    entries: function () {
      // 可见红点由图上的框架入口给（块号带 data-label-entry，红点带 data-entry）；
      // 两者都读 DOM，不另存一份。
      var out = [];
      Array.prototype.forEach.call(
        document.querySelectorAll(".wb-pin[data-entry]"), function (node) {
          out.push(node.getAttribute("data-entry"));
        });
      badges.forEach(function (badge) { if (badge.__entry) { out.push(badge.__entry); } });
      return out;
    },
    probe: function (x, y) { return frame.entriesAt(x, y); },
    menu: function () { return frame.menuState(); },
    clickAt: function (x, y) {
      var el = document.elementFromPoint(x, y) || map.getContainer();
      ["mousedown", "mouseup", "click"].forEach(function (type) {
        el.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true,
                                                clientX: x, clientY: y, view: window }));
      });
      return el;
    },
    payload: payloadText,
    incomplete: function () {
      var bad = incompleteProblem();
      return bad ? bad.block : null;
    },
    state: function () {
      return {
        current: current ? current.id : null,
        block: current ? current.block : null,
        theme: frame.theme(),
        pending: counts().required,
        answers: Object.keys(answers).length,
        labels: frame.labelStats(),
        ppm: Math.pow(2, map.getZoom()),
        menu: frame.menuOpen()
      };
    }
  };
})();
