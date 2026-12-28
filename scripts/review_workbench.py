#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""碎面审批台生成器（plan + display → 离线单 HTML，v4）。

**审批事实只认本段 plan；图面只认专用只读导出 `display.json`。** 页面不再猜对象、
不再重算候选、不再推导业务资格——这些都在 plan 里判过，或由导出器按实质身份对回
原生几何。链路：

    clean plan ──┐
                 ├─▶ 本脚本 ─▶ review-workbench.html + data-check.json + evidence.json
    display.json ┘      ▲
                        └─ 两份样式簿（style*.json）只给颜色／线宽／斜纹，不给身份

五参数全必需，没有暗中回落：`--plan` 自证（文件名＝内容哈希、合同、schema、当前
实现绑定），`--display` 与它全量相等（plan SHA、本段输入 SHA、段／层范围、
`approvalFacts`），同目录 `evidence.json` 的 display SHA 也要对上。拿不到样式就停下
报告缺少输入，不回退旧审批页。

页面数据全部内嵌，`external_resources = 0`；Leaflet 1.9.4 已 vendored 并内联。

技术自检（CSP 哈希、零外链、编号唯一、共边展示精度、坐标取整上界等）在内存页面
上算完才决定发布：任一不通过就退 2、不写 `review-workbench.html`，只在证据里留下
真实结果与 `page.sha256 = null`。外链与旧载荷扫描只看页面**可执行部分**（内嵌
`application/json` 数据块是数据，不执行也不发请求，不算违规）。

    python scripts/review_workbench.py --plan <plan.json> --display <display.json> \\
        --style <规划样式.json> --style-control <管控样式.json> --out <仓库外新目录>

页面装配、样式换算与静态自检在同目录 `review_frame.py`（共用、无审批身份）；本文件
只留审批专属装配（块／候选／默认处置）与 CLI。
"""

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clean_shared  # noqa: E402 - plan 自证与实现绑定
import sliver_plan  # noqa: E402 - 计划指纹与层名
import sliver_rules  # noqa: E402 - 整块门槛（只读常数）
import workbench_display  # noqa: E402 - display ↔ plan 绑定（与导出器同一份判断）
from clean_shared import GK_NAMES  # noqa: E402 - 分区码兜底名称（展示用，非分类规则）
from review_frame import (  # noqa: E402 - 共用装配与呈现原语；显式再导出供测试与调用方
    COORD_ROUND, FRAME, LanduseStyles, PX_PER_PT, REPO, STYLE_NOTE, TEMPLATE_MARK_RE,
    TEMPLATES, VENDOR, WINDOW_FACTOR, WINDOW_MAX, WINDOW_MIN, Report, active_document,
    area_text, bbox_of, build_csp, code_fact, csp_hashes, file_fact, get, legend_entry,
    native_parts, norm_symbol, page_parts, page_style, pick_unique_layer, read_book,
    read_landuse_codes, render, sha256_of, static_checks, theme_style, village_style,
    window_of,
)

SCHEMA = "fjrp.review.workbench/4"
DATACHECK = "fjrp.review.workbench.datacheck/4"

LAYERS = ("GHDLTB", "GKBJ")
LAYER_LABEL = {"GHDLTB": "规划地类层 GHDLTB", "GKBJ": "管控边界层 GKBJ"}
THEME_OF_LAYER = {"GHDLTB": "plan", "GKBJ": "control"}
THEME_LABEL = {"plan": "规划图", "control": "管控分区图"}

MODE_DEFAULT = "default"        # 有规则默认，可改判
MODE_REQUIRED = "required"      # 必答
MODE_CARRIED = "carried"        # 沿用已核保留
DEFAULT_COMPLETE = "complete"   # 默认完整（未改判时不写行）
DEFAULT_UNRESOLVED = "unresolved"   # 默认不完整：不预选，仍可人工选择

COLORS = {
    "frame": "#c8102e",
    "cand": "#0b7a3b",
    "current": "#7a1030",
}

# ------------------------------------------------------------------ 图面

def link_groups(link):
    """按名称合并同类项，占比相加。

    同名多条不是多个「分区」，而是同一块地被切成了多个图斑：实际库里一个地类面
    可能被多条同类管控图斑覆盖，本质上只是少数几类管控分区。
    逐块列会得到一长串同名行，反而看不出这块被什么管控。明细仍留在
    `display.json` 的 `items` 里，页面只拿合并结果。
    """
    merged = {}
    for entry in (link or {}).get("items") or []:
        name = entry.get("name") or "（无名称）"
        row = merged.get(name)
        if row is None:
            row = merged[name] = {"name": name, "share": 0.0, "cover": 0.0, "count": 0}
        row["share"] += float(entry.get("share") or 0.0)
        row["cover"] += float(entry.get("cover") or 0.0)
        row["count"] += 1
    rows = sorted(merged.values(), key=lambda row: (-row["share"], row["name"]))
    return [{"name": row["name"], "share": round(row["share"], 6),
             "cover": round(row["cover"], 4), "count": row["count"]}
            for row in rows]


def link_for_page(item, layer=None):
    """两层覆盖关系 → 页面浮层要的形状（不带几何，只带合并后的同类项）。

    `groups` 不截断：并完之后通常只有一两行，最多也不过九行（真实库最坏情形），
    所以不需要再截；`items` 不在页面里重复一份，明细看 `display.json`。

    抬头与无覆盖文案由这里显式给出（`title`／`emptyText`／`missingText`），页面不再
    按 `GHDLTB` 猜「对应分区／对应地类」；方向仍由参与比较的那一层决定。
    """
    target = (item or {}).get("layer") or layer
    copy = {"title": LINK_LABEL.get(target, ""),
            "emptyText": LINK_EMPTY.get(target, ""),
            "missingText": "对应关系未取得"}
    if item is None:
        out = {"layer": target, "status": "missing", "n": 0, "name": "", "groups": [],
               "error": "对应关系未取得"}
        out.update(copy)
        return out
    out = {"layer": target,
           # available／missing／partial（一部分求交失败，条目仍然可用但不完整）
           "status": item.get("status") or "missing",
           "n": item.get("n") or 0,
           "name": item.get("name") or "",
           "share": item.get("share"),
           "covered": item.get("covered"),
           "error": item.get("error"),
           "groups": link_groups(item)}
    out.update(copy)
    return out


def face_feature(item, style, name, extra=None, link=None, link_layer=None):
    anchor = item.get("interiorPoint")
    out = {
        "oid": item.get("sourceOid"),
        "name": name or "",
        "area": float(item.get("area") or 0.0),
        "rings": page_parts(item.get("geometry")),
        "anchor": anchor,
        "anchors": [anchor] if anchor else [],
        "style": style,
    }
    # 没有这一层的对应记录就不挂 link：页面也就没有关系区（审批页现状）。
    if link is not None:
        out["link"] = link_for_page(link, link_layer)
    if extra:
        out.update(extra)
    return out


def build_themes(display, plan_book, control_book):
    """display 的两层记录 + 两份样式簿 → 两张互斥图面、村界与事实计数。"""
    land = [item for item in display.get("objects") or [] if item.get("layer") == "GHDLTB"]
    zone = [item for item in display.get("objects") or [] if item.get("layer") == "GKBJ"]
    links = {}
    for item in display.get("links") or []:
        links[(item.get("layer"), item.get("identity"))] = item
    gaps = {"plan": [], "control": []}
    missing = {"plan": [], "control": []}
    dropped = {"GHDLTB": sum(1 for item in land
                             if item.get("renderStatus") != "available"),
               "GKBJ": sum(1 for item in zone
                           if item.get("renderStatus") != "available")}

    plan_layer_name = pick_unique_layer(plan_book)
    control_layer_name = pick_unique_layer(control_book, "GKBJLXMC")
    if not plan_book["layers"].get(plan_layer_name or ""):
        raise Report("STYLE_PLAN_LAYER: 规划样式簿里找不到唯一值图层（plan.mxd 探针不完整）")
    if not control_book["layers"].get(control_layer_name or ""):
        raise Report("STYLE_CONTROL_LAYER: 管控样式簿里找不到 GKBJLXMC 唯一值图层")

    # 规划图：地类唯一值层 + 自身两张三线专题 + 村界
    table = read_landuse_codes()
    resolver = LanduseStyles(plan_book, plan_layer_name, table, "plan", gaps["plan"],
                             missing["plan"])
    features = []
    # 图例按 (名称, 代码) 收口，不按名称：同名不同代码（或同一名称分别精确／继承）
    # 是两种符号，按名称合并会把其中一种吃掉。生产快照按名称分类，所以平时只有一条，
    # 但按代码分类的样式层（`GHDLBM`）会撞上，这里必须先挡住。
    rows = []
    seen_rows = set()
    for item in land:
        if item.get("renderStatus") != "available":
            continue
        name = (item.get("name") or "").strip()
        code = (item.get("code") or "").strip()
        style, source = resolver.resolve(name, code)
        if (name, code) not in seen_rows:
            seen_rows.add((name, code))
            rows.append((name, code, style, source))
        features.append(face_feature(
            item, style, name,
            {"dm": code, "identity": item.get("identity"), "styleSource": source},
            # 地类面这一侧是「对应分区」：它被哪些管控分区覆盖。抬头与无覆盖文案
            # 由 link_for_page 按这一层的键显式给出，页面不再猜方向。
            link=links.get(("GHDLTB", item.get("identity"))), link_layer="GHDLTB"))
        # `styleMissing` 仍是「未精确匹配的请求类别」：找到继承色不等于原类值存在。
        if source["kind"] != "exact" and name and name not in missing["plan"]:
            missing["plan"].append(name)
    plan_layer = plan_book["layers"][plan_layer_name]
    order_index = {value: index for index, value in enumerate(plan_layer["order"])}

    def order_of(row):
        return order_index.get(row[3].get("value") or row[0], len(order_index))

    exact_rows = sorted([row for row in rows if row[3]["kind"] == "exact"], key=order_of)
    derived_rows = [row for row in rows if row[3]["kind"] != "exact"]
    name_count = {}
    for row in rows:
        name_count[row[0]] = name_count.get(row[0], 0) + 1
    plan_legend = []
    for name, code, style, source in exact_rows + derived_rows:
        # 同名条目不止一条时带上代码，否则图例里会出现两个同名色块，
        # 看的人分不清哪个是本类的图斑。
        label = name if name_count[name] == 1 else "%s（%s）" % (
            name or "（无名称）", code or "无代码")
        plan_legend.append(legend_entry(label, style, note=STYLE_NOTE[source["kind"]],
                                        kind=source["kind"]))
    topics = []
    topic_count = 0
    for code, layer_name in (("0202", "永久基本农田"), ("0102", "生态保护红线")):
        topic = plan_book["layers"].get(layer_name)
        if topic is None or not topic.get("default"):
            gaps["plan"].append("规划图缺少「%s」专题符号" % layer_name)
            continue
        style = page_style(topic["default"], topic["transparency_pct"], gaps["plan"],
                           "规划图·" + layer_name)
        rows = [face_feature(item, style, layer_name,
                             {"dm": code, "identity": item.get("identity")},
                             link=links.get(("GKBJ", item.get("identity"))),
                             link_layer="GKBJ")
                for item in zone
                if item.get("renderStatus") == "available"
                and (item.get("code") or "").strip() == code]
        topic_count += len(rows)
        topics.append({"key": "TOPIC:" + code, "label": layer_name,
                       "draw": "hatch" if style["hatch"] else "fill", "features": rows})
        plan_legend.append(legend_entry(layer_name + "（专题）", style))

    # 继承／未取得的明细也按 (名称, 代码) 出行：同名不同代码是两件事，不能只留一条。
    style_inherited = [{"name": row[0], "donor": row[3]["donor"],
                        "donorCode": row[3]["donorCode"],
                        "prefix": row[3]["prefix"],
                        "code": row[3]["code"]}
                       for row in derived_rows if row[3]["kind"] == "inherited"]
    style_unresolved = [{"name": row[0], "code": row[3]["code"],
                         "reason": row[3]["reason"]}
                        for row in derived_rows if row[3]["kind"] == "missing"]

    plan_theme = {
        "id": "plan",
        "label": THEME_LABEL["plan"],
        "mxd": plan_book.get("source_mxd"),
        "faceLayer": plan_layer_name,
        "faceField": plan_layer.get("field"),
        "layers": [{"key": "GHDLTB", "label": "规划地类", "draw": "fill",
                    "features": features}] + topics,
        "legend": plan_legend,
        "styleGaps": gaps["plan"],
        "styleMissing": missing["plan"],
        "styleInherited": style_inherited,
        "styleUnresolved": style_unresolved,
    }

    # 管控分区图：完整 GKBJ 分区按 control.mxd 的类符号，无地类底图
    control_features = []
    control_used = []
    for item in zone:
        if item.get("renderStatus") != "available":
            continue
        code = (item.get("code") or "").strip()
        name = (item.get("name") or "").strip() or GK_NAMES.get(code, "").strip()
        style = theme_style(control_book, control_layer_name, name, "control", gaps, missing)
        exact = bool(name) and control_book["layers"][control_layer_name]["classes"].get(name) \
            is not None
        control_features.append(face_feature(
            item, style, name,
            {"dm": code, "identity": item.get("identity"),
             "styleSource": {"kind": "exact" if exact else "missing", "value": name,
                             "code": code, "prefix": "", "donor": "", "donorCode": "",
                             "reason": "" if exact else "管控类别在样式簿里没有精确符号"}},
            link=links.get(("GKBJ", item.get("identity"))), link_layer="GKBJ"))
        if name and name not in control_used:
            control_used.append(name)
    control_layer = control_book["layers"][control_layer_name]
    control_theme = {
        "id": "control",
        "label": THEME_LABEL["control"],
        "mxd": control_book.get("source_mxd"),
        "faceLayer": control_layer_name,
        "faceField": control_layer.get("field"),
        "layers": [{"key": "GKBJ", "label": "管控分区", "draw": "fill",
                    "features": control_features}],
        "legend": [legend_entry(name, theme_style(control_book, control_layer_name, name,
                                                  "control", gaps, missing))
                   for name in [entry for entry in control_layer["order"]
                                if entry in control_used]],
        "styleGaps": gaps["control"],
        "styleMissing": missing["control"],
        # 管控类别不套地类一级继承：这里如实为空，不用 `0202` 当园地代码。
        "styleInherited": [],
        "styleUnresolved": [],
    }

    raw_village = display.get("village") or {}
    rings = [[[round(float(x), COORD_ROUND), round(float(y), COORD_ROUND)]
              for x, y in ring]
             for ring in raw_village.get("rings") or [] if len(ring) >= 2]
    village = {"plan": [rings] if rings else [], "control": [rings] if rings else []}
    village_styles = {"plan": village_style(plan_book, "plan", gaps),
                      "control": village_style(control_book, "control", gaps)}
    facts = {
        "dropped": dropped,
        "village": raw_village.get("status") or "missing",
        "villageError": raw_village.get("error"),
        "villageRings": len(rings),
        "drawn": {"plan": {"GHDLTB": len(features), "GKBJ": topic_count},
                  "control": {"GKBJ": len(control_features)}},
        "layerNames": {"plan": plan_layer_name, "control": control_layer_name},
        "mxd": {"plan": plan_book.get("source_mxd"),
                "control": control_book.get("source_mxd")},
        # 呈现证据：地类表来源与继承／缺失明细。不参与 clean 实现指纹或审批资格。
        "landuseTable": table["fact"],
        "inherited": {"plan": style_inherited, "control": []},
        "unresolved": {"plan": style_unresolved, "control": []},
    }
    return {"plan": plan_theme, "control": control_theme}, village, village_styles, facts


def extent_of(display):
    xs = []
    ys = []
    for item in display.get("objects") or []:
        if item.get("renderStatus") != "available":
            continue
        for part in native_parts(item.get("geometry")):
            for x, y in part:
                xs.append(x)
                ys.append(y)
    for ring in (display.get("village") or {}).get("rings") or []:
        for x, y in ring:
            xs.append(float(x))
            ys.append(float(y))
    if not xs:
        raise Report("EXTENT_EMPTY: 两层都没有可绘制的几何，无法确定显示范围")
    # CRS.Simple 的 transformation 已是 (1,0,-1,0)，lat 直接取 y（页面不再取负）
    return [[round(min(ys), 3), round(min(xs), 3)], [round(max(ys), 3), round(max(xs), 3)]]


# ------------------------------------------------------------------ 审批事实

def default_text(action, target):
    if action == "并入" and target:
        return "并入 %s" % target
    return action or ""


def warning_text(deviation):
    """逐候选偏离提醒的页面文案；`missing` 不是「无风险」。"""
    if not deviation:
        return ""
    status = deviation.get("status")
    if status == "missing":
        return deviation.get("detail") or "偏离提醒未取得；写前保护仍生效。"
    return deviation.get("detail") or ""


def candidate_facts(block, pairs, stats):
    out = []
    for candidate in block.get("candidates") or []:
        pair = pairs.get((block.get("id"), candidate.get("id")))
        if pair is None:
            raise Report("DISPLAY_PAIR_MISSING: 块 %s 的候选 %s 没有共边记录"
                         % (block.get("id"), candidate.get("id")))
        deviation = pair.get("deviation") or {"status": "missing", "code": None,
                                              "detail": ""}
        if deviation.get("status") == "missing":
            stats["deviation_missing"] += 1
        if candidate.get("sanxian") == "是":
            stats["sanxian_candidates"] += 1
        length = float(pair.get("sharedLength") or 0.0)
        if length > 0:
            if stats["shared_min"] is None or length < stats["shared_min"]:
                stats["shared_min"] = length
            stats["shared_max"] = max(stats["shared_max"], length)
        item = {
            "id": candidate.get("id"),
            "identity": candidate.get("identity"),
            "name": candidate.get("name") or "",
            "key": candidate.get("key") or "",
            "area": float(candidate.get("area") or 0.0),
            "sanxian": candidate.get("sanxian") == "是",
            "shared_m": length,
            "shared": page_parts(pair.get("sharedLine")),
            "anchor": pair.get("anchor"),
            "deviation": {"status": deviation.get("status"),
                          "code": deviation.get("code")},
            "warning": warning_text(deviation),
        }
        if item["warning"]:
            stats["warning_candidates"] += 1
        out.append(item)
    return out


def problem_of(block, objects, pairs, links, stats):
    """一个 plan 块 → 一条页面问题（`id`／`block` 原样取后端块号）。"""
    layer = block.get("layer") or ""
    identity = block.get("identity") or ""
    source = objects.get((layer, identity))
    if source is None:
        raise Report("DISPLAY_CARD_MISSING: 块 %s 在 display 里没有底图记录"
                     % block.get("id"))
    auto = block.get("auto") or {}
    rule = (auto.get("rule") or "").strip()
    action = (auto.get("action") or "").strip()
    target_id = (auto.get("target") or "").strip()
    reason = (auto.get("reason") or "").strip()
    verified = block.get("verifiedKeep") or None
    required = bool(block.get("required"))
    if required and verified:
        # plan 期已对有效已核保留设 required=false；两者并存是装配回归，不是业务分支。
        raise Report("ASSEMBLY_REQUIRED_WITH_VERIFIED_KEEP: 块 %s 既必答又已核承接"
                     % block.get("id"))

    candidates = candidate_facts(block, pairs, stats)
    mode = MODE_DEFAULT
    has_default = False
    default_action = ""
    default_target = ""
    default_status = DEFAULT_COMPLETE
    default_note = ""
    if required:
        mode = MODE_REQUIRED
        statement = ("归并后仍存活的形状异常针状块：请挑一个整块邻居并入，或人工保留。"
                     "未答可留待同段续审。")
        if (block.get("requiredWhy") or "").strip():
            statement = "%s（%s）" % (statement, block["requiredWhy"].strip())
    elif verified:
        mode = MODE_CARRIED
        has_default = True
        default_action = "保留"
        statement = ("上一轮的人工保留已由后端核实承接，本轮无需重复回答；"
                     "仍可改判并入整块邻居。")
    elif action == "保留":
        has_default = True
        default_action = "保留"
        statement = "规则已判保留；采纳或改判都由你定，改判要能说出理由。"
    elif action == "合并":
        if target_id and any(candidate["id"] == target_id for candidate in candidates):
            has_default = True
            default_action = "并入"
            default_target = target_id
            statement = "规则已给出默认并入对象；采纳或改判都由你定。"
        elif target_id:
            # 非空目标不在本块候选 = 引用装配矛盾，停止发布，不猜一个顶上。
            raise Report("DISPLAY_AUTO_TARGET: 块 %s 的自动并入目标 %s 不在本块候选里"
                         % (block.get("id"), target_id))
        else:
            default_status = DEFAULT_UNRESOLVED
            default_note = "自动并入目标未唯一指明"
            stats["default_missing_target"] += 1
            statement = ("自动处置要并入，但目标没有唯一指明（零命中或多命中）：不预选，"
                         "请你人工保留或挑一个整块邻居。")
    else:
        default_status = DEFAULT_UNRESOLVED
        default_note = "默认处置未取得"
        stats["default_missing_action"] += 1
        statement = "本轮没有可表达的默认处置；不预选，仍可人工保留或选本块候选。"

    rings = page_parts(source.get("geometry"))
    box = bbox_of(rings)
    side, _clamped = window_of(box) if box else (None, False)
    link = links.get((layer, identity))
    facts = face_facts(source, layer, candidates, link, has_default,
                       default_text(default_action, default_target), side)
    anchor = source.get("interiorPoint")
    item = {
        "id": block.get("id"),
        "block": block.get("id"),
        "layer": layer,
        "layerLabel": LAYER_LABEL.get(layer, layer or "（层不明）"),
        "theme": THEME_OF_LAYER.get(layer, "plan"),
        "rule": rule or "—",
        "basis": [line for line in reason.splitlines() if line.strip()],
        "mode": mode,
        "classLabel": class_label(mode, has_default, default_action, default_target,
                                  default_note),
        "statement": statement,
        "needsDecision": required,
        "hasDefault": has_default,
        "defaultStatus": default_status,
        "defaultNote": default_note,
        "defaultAction": default_action,
        "defaultTarget": default_target,
        "carried": mode == MODE_CARRIED,
        "verifiedKeep": verified,
        "sanxianHint": block.get("sanxianHint"),
        "target": {
            "oid": source.get("sourceOid"),
            "name": source.get("name") or "",
            "area": float(source.get("area") or 0.0),
            "rings": rings,
            "anchor": anchor,
            "anchors": [anchor] if anchor else [],
            "frameState": "face",
        },
        "candidates": candidates,
        "facts": facts,
        "window_m": round(side, 2) if side else None,
    }
    stats["has_default"] += 1 if has_default else 0
    stats["carried"] += 1 if mode == MODE_CARRIED else 0
    stats["required"] += 1 if required else 0
    stats["default_targets"] += 1 if default_target else 0
    if not candidates:
        stats["candidates_empty"] += 1
    stats["candidates_total"] += len(candidates)
    if block.get("sanxianHint"):
        stats["sanxian_hints"] += 1
    return item


def class_label(mode, has_default, default_action, default_target, default_note):
    if mode == MODE_REQUIRED:
        return "必答 · 待你表态"
    if mode == MODE_CARRIED:
        return "已核保留 · 承接上一轮"
    if has_default:
        return "按规则：%s · 可改判" % default_text(default_action, default_target)
    return "%s · 需人工选择" % (default_note or "默认处置未取得")


# 两层各自那一行事实的抬头：管控面看它压在哪些地类上，地类面看它被哪些管控分区覆盖。
LINK_LABEL = {"GKBJ": "对应地类", "GHDLTB": "对应分区"}
LINK_EMPTY = {"GKBJ": "未落在任何规划地类图斑内", "GHDLTB": "没有被任何管控分区覆盖"}


def link_percent(value):
    """交面积占比：小于 10% 时给一位小数，再小给「<0.1%」——不把「很小」写成「0%」。"""
    pct = float(value or 0.0) * 100.0
    if 0.0 < pct < 0.1:
        return "<0.1%"
    if pct < 10.0:
        return "%.1f%%" % pct
    return "%.0f%%" % pct


def link_text(link):
    """卡片里的一行：合并后的同类项，多块的补一句「，19 块」。

    块数不是凑长度：它说明这块地被切成了几块，碎面复核时要看这个数。
    `link` 可能是页面形状（有 `groups`）或 `display.json` 的原始记录（只有 `items`），
    两种都接受，免得调用点各写一份合并。
    """
    rows = (link or {}).get("groups")
    if rows is None:
        rows = link_groups(link)
    parts = []
    for row in rows:
        count = row.get("count") or 1
        note = "，%d 块" % count if count > 1 else ""
        parts.append("%s（占 %s%s）" % (row.get("name") or "（无名称）",
                                       link_percent(row.get("share")), note))
    return "、".join(parts)


def face_facts(source, layer, candidates, link, has_default, default_label, side):
    """卡片「依据 ⌄」里的事实行（只陈述，不作判据）。"""
    facts = []
    name = (source.get("name") or "").strip()
    code = (source.get("code") or "").strip()
    label = "自身地类" if layer == "GHDLTB" else "自身类别"
    facts.append([label, ("%s（%s）" % (name or "（空）", code)) if code
                  else (name or "（空）")])
    facts.append(["面积（几何）", area_text(source.get("area"))])
    link_label = LINK_LABEL.get(layer)
    if link_label:
        if link is None or link.get("status") == "missing":
            facts.append([link_label, "对应关系未取得"])
        elif link.get("status") == "partial":
            facts.append([link_label, link_text(link) + "（覆盖不完整）"])
        elif link.get("n"):
            facts.append([link_label, link_text(link)])
        else:
            facts.append([link_label, LINK_EMPTY.get(layer, "没有对应记录")])
    if has_default:
        facts.append(["规则默认", default_label])
    facts.append(["允许并入", ("%d 个（整块共边邻居，含三线邻居）" % len(candidates))
                  if candidates else "0 个（没有合法的整块共边邻居）"])
    if side:
        facts.append(["标准视窗", "%g m（对角 × %g，夹在 %g–%g m）"
                      % (side, WINDOW_FACTOR, WINDOW_MIN, WINDOW_MAX)])
    return facts


def assemble_problems(plan, display):
    """`plan.blocks` + `display.pairs` → 页面问题表；顺序与 plan 完全一致。

    这是本脚本**唯一**的业务装配：块号、候选号、默认处置、必答、已核承接全部原样
    取自 plan；几何与共边取自 display；两者按 `(层, 实质身份)` 关联。任何一侧缺项
    都停下报告，不补默认、不重编号、不按名称／长度／面积猜目标。
    """
    objects = {}
    for item in display.get("objects") or []:
        objects[(item.get("layer"), item.get("identity"))] = item
    pairs = {}
    for item in display.get("pairs") or []:
        pairs[(item.get("blockId"), item.get("candidateId"))] = item
    links = {}
    for item in display.get("links") or []:
        links[(item.get("layer"), item.get("identity"))] = item

    stats = {"rows": 0, "required": 0, "carried": 0, "has_default": 0,
             "default_targets": 0, "default_missing_target": 0,
             "default_missing_action": 0, "candidates_total": 0,
             "candidates_empty": 0, "sanxian_candidates": 0,
             "warning_candidates": 0, "deviation_missing": 0,
             "sanxian_hints": 0, "shared_min": None, "shared_max": 0.0,
             "blocks": [], "candidate_ids": []}
    problems = []
    for block in plan.get("blocks") or []:
        problems.append(problem_of(block, objects, pairs, links, stats))
    stats["rows"] = len(problems)
    stats["blocks"] = [item["block"] for item in problems]
    stats["candidate_ids"] = sorted({candidate["id"] for item in problems
                                     for candidate in item["candidates"]})
    return problems, stats


# ------------------------------------------------------------------ 页面（审批专属）

def decision_payload_present(page):
    """页面可执行部分是否还带着退役的旧审批载荷或旧脚本引用。"""
    return bool(re.search(r"fjrp\.review\.(s2-batch|s2-reply)|review_s2\.py",
                          active_document(page), re.I))


def layer_check(objects, layer):
    """展示层对照：条数、环、点、多部件、绘图取整偏差、面积是否为原生值。"""
    items = [item for item in objects if item.get("layer") == layer]
    available = [item for item in items if item.get("renderStatus") == "available"]
    rings = points = multipart = 0
    delta = 0.0
    tiny = 0
    nonpositive = 0
    for item in available:
        page = page_parts(item.get("geometry"))
        native = native_parts(item.get("geometry"))
        rings += len(page)
        points += sum(len(part) for part in page)
        multipart += 1 if len(page) > 1 else 0
        for got, want in zip(page, native):
            for a, b in zip(got, want):
                delta = max(delta, abs(a[0] - b[0]), abs(a[1] - b[1]))
        area = float(item.get("area") or 0.0)
        if 0 < area < 0.01:
            tiny += 1
        if area <= 0:
            nonpositive += 1
    return {
        "objects": len(items),
        "available": len(available),
        "unsupported": len(items) - len(available),
        "rings": rings,
        "points": points,
        "multipart": multipart,
        "coord_round_max_delta": round(delta, 9),
        "coord_round_bound": 0.5 * 10 ** -COORD_ROUND + 1e-12,
        "area_positive_under_display_precision": tiny,
        "area_nonpositive": nonpositive,
    }


def plan_meta(plan_path, document, plan_sha):
    """方案元数据：草稿隔离键与复制出的 7 列 CSV 都吃这一份，两者必须同源。"""
    stamp = str(document.get("stamp") or "").strip() or Path(plan_path).stem
    return {"stamp": stamp, "sha256": plan_sha,
            "fingerprint": sliver_plan.fingerprint(plan_sha),
            "source": "plan", "path": str(plan_path),
            "filename": sliver_plan.plan_file_name(plan_sha),
            "stage": document.get("stage"),
            "layers": list(document.get("layers") or [])}


def load_display(path, document, plan_sha):
    """读 display 并核**两处**绑定：display 自身 ↔ plan，同目录导出证据 ↔ display。"""
    target = Path(path)
    if not target.is_file():
        raise Report("DISPLAY_MISSING: display 文件不存在：%s" % target)
    with open(target, "r", encoding="utf-8") as stream:
        display = json.load(stream)
    checks = workbench_display.verify_display_binding(display, document, plan_sha)

    evidence_path = target.parent / "evidence.json"
    if not evidence_path.is_file():
        raise Report("DISPLAY_EVIDENCE_MISSING: 导出目录里没有 evidence.json：%s"
                     % evidence_path)
    with open(evidence_path, "r", encoding="utf-8") as stream:
        evidence = json.load(stream)
    if (evidence.get("schema") or "") != workbench_display.EVIDENCE_SCHEMA:
        raise Report("DISPLAY_EVIDENCE_SCHEMA: 导出证据 schema 是 %r"
                     % evidence.get("schema"))
    if (evidence.get("plan") or {}).get("sha256") != plan_sha:
        raise Report("DISPLAY_EVIDENCE_PLAN: 导出证据里的 plan 哈希与这份 plan 不符")
    if (evidence.get("input") or {}).get("sha256") != display.get("inputSha256"):
        raise Report("DISPLAY_EVIDENCE_INPUT: 导出证据里的输入哈希与 display 不符")
    if (evidence.get("display") or {}).get("sha256") != sha256_of(target):
        raise Report("DISPLAY_EVIDENCE_DISPLAY: display.json 的内容与导出证据不符")
    if evidence.get("stage") != display.get("stage") or \
            list(evidence.get("layers") or []) != list(display.get("layers") or []):
        raise Report("DISPLAY_EVIDENCE_STAGE: 导出证据的段／层范围与 display 不符")
    checks["evidence"] = {"path": str(evidence_path),
                          "displaySha256": evidence["display"]["sha256"],
                          "planSha256": evidence["plan"]["sha256"],
                          "inputSha256": evidence["input"]["sha256"],
                          "worker": evidence.get("worker"),
                          "metrics": evidence.get("metrics")}
    return display, checks


def check_out_dir(out_dir):
    target = Path(out_dir).resolve()
    if target.exists():
        raise Report("OUT_EXISTS: 输出目录已存在，不覆盖：%s" % target)
    if REPO == target or REPO in target.parents:
        raise Report("OUT_IN_REPO: 页面目录必须在仓库外：%s" % target)
    return target


def shared_length_matches_plan(raw, planned):
    """原生共边长度是否落在 plan 记录的三位小数展示精度内。

    plan 的 `candidate.shared` 由 py2（ArcGIS 的 Python 2.7）按三位小数生成，display
    保留原生未舍入 `sharedLength`。两边**不能**用同一个舍入函数对齐：本机
    `round(0.0625, 3)` 在 py2 是 `0.063`（half away from zero）、在 py3 是 `0.062`
    （银行家舍入，且浮点表示本身也有误差），拿 py3 重算再要求相等，会把一份正确的
    快照判成自检失败。这里只判断原始数值是否落在三位小数的展示精度内，`1e-9` 是比较
    本身的数值余量。
    """
    return abs(float(raw or 0.0) - float(planned or 0.0)) <= 0.0005 + 1e-9


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", required=True)
    parser.add_argument("--display", required=True)
    parser.add_argument("--style", required=True)
    parser.add_argument("--style-control", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    started = time.time()
    try:
        return generate(args, started)
    except workbench_display.DisplayError as error:
        sys.stderr.write("%s\n" % error)
        return 2
    except clean_shared.Blocked as error:
        # plan 自证、`validate_plan`、实现绑定都经 `load_plan_document` 抛 `Blocked`；
        # 它是「一句话 + 退 2」的预期拒绝，不该以裸 traceback（退出码 1）收场。
        sys.stderr.write("%s\n" % error)
        return 2
    except Report as error:
        sys.stderr.write("%s\n" % error)
        return 2


def generate(args, started):
    document, plan_sha, _target = clean_shared.load_plan_document(args.plan)
    # 实现绑定：plan 生成后判据／编排被改过，就不拿旧 plan 重发正式页面。
    clean_shared.bind_implementation(document)
    display, binding = load_display(args.display, document, plan_sha)

    out_dir = check_out_dir(args.out)
    plan_book = read_book(args.style)
    control_book = read_book(args.style_control)
    themes, village, village_styles, style_facts = build_themes(
        display, plan_book, control_book)
    problems, stats = assemble_problems(document, display)
    plan_meta_fact = plan_meta(args.plan, document, plan_sha)
    # SC-17 的**默认态**（plan 归并后的模拟事实）: 页面横幅按当前改判实时重算, 这个
    # 值只供 `clean workbench` 的结果块透出 `sc17_exceeded`。地类段不跑 SC-17, 记
    # `False`/`0` 而不是 `None`（它确实不是本段的检查项）; 管控段缺这个事实时记
    # `None`——不把「没判过」写成「没超标」。
    simulated = document.get('sc17Simulated')
    if document.get('stage') == "boundary":
        if isinstance(simulated, dict):
            stats["sc17_exceeded"] = simulated.get("ok") is False
            stats["sc17_tiny_kept_count"] = int(simulated.get("tiny") or 0)
        else:
            stats["sc17_exceeded"] = None
            stats["sc17_tiny_kept_count"] = None
    else:
        stats["sc17_exceeded"] = False
        stats["sc17_tiny_kept_count"] = 0

    payload = {
        "schema": SCHEMA,
        "config": {
            "minZoom": -24,
            "maxZoom": 6,
            "windowFactor": WINDOW_FACTOR,
            "windowMin": WINDOW_MIN,
            "windowMax": WINDOW_MAX,
            "colors": COLORS,
            "pxPerPt": PX_PER_PT,
            "sliverMax": float(sliver_rules.SLIVER_MAX),
        },
        "meta": {
            "counts": {layer: len([item for item in display.get("objects") or []
                                   if item.get("layer") == layer]) for layer in LAYERS},
            "problems": len(problems),
            "stage": document.get("stage"),
            "layers": list(document.get("layers") or []),
            "renderMissing": style_facts["dropped"],
            "village": style_facts["village"],
            "villageError": style_facts.get("villageError"),
            "styleMissing": {key: len(value) for key, value in
                             {"plan": themes["plan"]["styleMissing"],
                              "control": themes["control"]["styleMissing"]}.items()},
        },
        "extent": extent_of(display),
        "themes": themes,
        "village": village,
        "villageStyle": village_styles,
        "problems": problems,
        "planMeta": plan_meta_fact,
    }

    out_dir.mkdir(parents=True, exist_ok=False)
    checks_layers = {layer: layer_check(display.get("objects") or [], layer)
                     for layer in LAYERS}
    data_check = {
        "schema": DATACHECK,
        "layers": checks_layers,
        "problems": stats,
        "binding": binding,
        "display": {
            "schema": display.get("schema"),
            "planSha256": display.get("planSha256"),
            "inputSha256": display.get("inputSha256"),
            "stage": display.get("stage"),
            "layers": display.get("layers"),
            "objects": len(display.get("objects") or []),
            "pairs": len(display.get("pairs") or []),
            "links": len(display.get("links") or []),
            "village": (display.get("village") or {}).get("status"),
            "metrics": display.get("metrics"),
        },
        "style": style_facts,
        "planMeta": plan_meta_fact,
    }

    # 先在内存里出页面、算完技术自检，再决定要不要发布：发布是最后一步，不是第一步。
    page = render(payload, data_check)
    page_bytes = page.encode("utf-8")
    page_sha = hashlib.sha256(page_bytes).hexdigest()
    hashes = csp_hashes(page)
    html_out = getattr(args, "html_out", None)
    page_path = Path(html_out) if html_out else (out_dir / "review-workbench.html")
    (out_dir / "data-check.json").write_text(
        json.dumps(data_check, ensure_ascii=False, indent=1), encoding="utf-8",
        newline="\n")

    static = static_checks(page)
    block_ids = [item["block"] for item in problems]
    candidate_index = {}
    for item in problems:
        for candidate in item["candidates"]:
            candidate_index.setdefault((item["layer"], candidate["identity"]),
                                       set()).add(candidate["id"])
    shared_round_ok = True
    for block in document.get("blocks") or []:
        for candidate in block.get("candidates") or []:
            pair = next((item for item in display.get("pairs") or []
                         if item.get("blockId") == block.get("id")
                         and item.get("candidateId") == candidate.get("id")), None)
            if pair is None:
                shared_round_ok = False
                continue
            if not shared_length_matches_plan(pair.get("sharedLength"),
                                              candidate.get("shared")):
                shared_round_ok = False
    verdicts = {
        "cards_match_plan": [item["id"] for item in problems] == \
                            [block.get("id") for block in document.get("blocks") or []],
        "block_ids_unique": len(set(block_ids)) == len(block_ids) and
                            all(re.match(r"^B\d{2,}$", block) for block in block_ids),
        "candidate_ids_global": all(len(ids) == 1 and re.match(r"^N\d{2,}$", list(ids)[0])
                                    for ids in candidate_index.values()),
        "defaults_are_chosen": all(item["defaultAction"] in ("", "保留", "并入")
                                   for item in problems),
        "default_targets_in_candidates": all(
            item["defaultTarget"] in [candidate["id"] for candidate in item["candidates"]]
            for item in problems if item["defaultTarget"]),
        "targets_renderable": all(item["target"]["rings"] for item in problems),
        "shared_round_matches_plan": shared_round_ok,
        "drawn_matches_available": (
            style_facts["drawn"]["plan"]["GHDLTB"] ==
            checks_layers["GHDLTB"]["available"] and
            style_facts["drawn"]["control"]["GKBJ"] ==
            checks_layers["GKBJ"]["available"]),
        "coord_round_within_bound": all(
            item["coord_round_max_delta"] <= item["coord_round_bound"]
            for item in checks_layers.values()),
        "no_external_resource": static["external_resources"] == 0,
        "no_decision_payload": not decision_payload_present(page),
        "csp_hashes_match": static["csp_hashes"] == len(hashes),
        "two_themes": sorted(payload["themes"].keys()) == ["control", "plan"],
    }
    ok = all(verdicts.values())
    evidence = {
        "schema": SCHEMA,
        "ok": ok,
        "code": code_fact(),
        "inputs": {
            "plan": file_fact(args.plan),
            "display": file_fact(args.display),
            "style_plan": file_fact(args.style),
            "style_control": file_fact(args.style_control),
        },
        "planMeta": plan_meta_fact,
        "binding": binding,
        "assets": {
            "leaflet_version": "1.9.4",
            "leaflet_js": file_fact(VENDOR / "leaflet.js"),
            "leaflet_css": file_fact(VENDOR / "leaflet.css"),
            # 实际装入的共同呈现与碎面片段分开记录，旧键名不强求保持。
            "frame": {"index": file_fact(FRAME / "index.html"),
                      "css": file_fact(FRAME / "frame.css"),
                      "js": file_fact(FRAME / "frame.js")},
            "task": {"slots": file_fact(TEMPLATES / "slots.html"),
                     "css": file_fact(TEMPLATES / "workbench.css"),
                     "js": file_fact(TEMPLATES / "workbench.js")},
        },
        "layers": checks_layers,
        "counts": payload["meta"]["counts"],
        "problems": stats,
        "style": {
            "plan": {"mxd": style_facts["mxd"]["plan"],
                     "layer": style_facts["layerNames"]["plan"],
                     "missing": themes["plan"]["styleMissing"],
                     "inherited": themes["plan"]["styleInherited"],
                     "unresolved": themes["plan"]["styleUnresolved"],
                     "gaps": themes["plan"]["styleGaps"]},
            "control": {"mxd": style_facts["mxd"]["control"],
                        "layer": style_facts["layerNames"]["control"],
                        "missing": themes["control"]["styleMissing"],
                        "inherited": [],
                        "unresolved": [],
                        "gaps": themes["control"]["styleGaps"]},
            "landuseTable": style_facts["landuseTable"],
            "renderMissing": style_facts["dropped"],
            "village": style_facts["village"],
            "villageError": style_facts.get("villageError"),
        },
        # 没有发布文件时 SHA 必须是 null：给一个算出来的值等于替不存在的产物背书。
        "page": dict(static, sha256=(page_sha if ok else None), csp_script_hashes=hashes,
                     seconds=round(time.time() - started, 1)),
        "checks": verdicts,
    }
    if not ok:
        (out_dir / "evidence.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8",
            newline="\n")
        raise Report("PAGE_SELF_CHECK_FAILED: 页面技术自检未通过：%s；"
                     "证据与失败项见 %s" % ("、".join(name for name, passed
                                                     in verdicts.items() if not passed),
                                          out_dir))
    # 成功 SHA 与落盘字节同源：不为取哈希先发布文件，再回头核一次实际文件。
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_bytes(page_bytes)
    (out_dir / "evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8",
        newline="\n")

    sys.stdout.write(json.dumps({
        "out": str(out_dir),
        "html": str(page_path),
        "bytes": static["bytes"],
        "sha256": evidence["page"]["sha256"],
        "planMeta": {key: plan_meta_fact[key] for key in ("stamp", "fingerprint", "source")},
        "problems": {key: stats.get(key) for key in
                     ("rows", "required", "carried", "has_default", "default_targets",
                      "default_missing_target", "default_missing_action",
                      "candidates_total", "candidates_empty", "sanxian_candidates",
                      "warning_candidates", "deviation_missing", "sanxian_hints")},
        "blocks": "%s..%s (%d)" % (block_ids[0], block_ids[-1], len(block_ids))
                  if block_ids else "-",
        "candidate_ids": len(stats.get("candidate_ids") or []),
        "renderMissing": style_facts["dropped"],
        "village": style_facts["village"],
        "checks": verdicts,
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
