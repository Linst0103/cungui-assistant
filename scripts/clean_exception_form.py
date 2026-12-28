#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""《质检保留例外填报单》的筛选与渲染（**唯一出口**）。

这张单子只有一个用途：让设计人员在官方质检软件的 3501（< 16 m² 碎片多边形）报错列表
里，按**终态 BSM** 一行一行对号填说明。它不是送检材料，也不代写说明文字——理由与现场
事实只有设计人员知道。

数据来源与边界：

* **资格**只来自 S2 apply 那次运行绑定的台账取用行（`执行核对.json` 的
  `ledger.usedForExceptions`，行号绑定那份台账的字节哈希）。台账里的文字本身不授权：
  已合并的历史行、同段续审改判并入而作废的旧行、`类别=偏离` 的人工偏离行都不进本单。
* **BSM / OBJECTID / 面积**取**终态库重排后的真实值**，由 arcpy worker 在本次 `clean
  verify` 的只读副本上对齐（台账里的 `主键` 是融合重编前的旧号，不能直接抄）。
* 终态面积已 `>= 16 m²` 的保留块（吸收了并入它的邻居）不列入本单，只计
  `grown_non_sliver_count` 备查——官方 3501 不会报它，列进来反而让人在质检软件里
  找不到对应报错行。

本模块**不写库**、不读 MDB、不起 ArcPy；几何对齐在 `arcpy_clean_worker` 的 verify
分支里做，这里只接收已经对齐好的条目。
"""

import csv
import html
from pathlib import Path

import clean_shared

FORM_HTML = u'质检保留例外填报单.html'
FORM_CSV = u'质检保留例外填报单.csv'

CSV_COLUMNS = (u'序号', u'图层', u'终态BSM', u'终态OBJECTID', u'地类或管控类型',
               u'终态面积_m2', u'判定规则', u'官方情形依据',
               u'填报说明_由设计人员在质检软件自填')

LAYER_LABEL = {u'GHDLTB': u'GHDLTB（规划地类图斑）', u'GKBJ': u'GKBJ（管控边界）'}

BANNER = (u'本单仅供设计人员在官方质检软件（3501 碎片多边形检查）按终态 BSM 对号手工'
          u'填报保留例外说明参考；严禁放入正式送检成果目录（1.～6. 子夹）！'
          u'工具不代写送检例外说明文字。')
SC17_WARNING = (u'管控段 < 1 m² 极小碎面累计面积 > 1.0 m²：送检时官方质检将报 3503 '
                u'一级硬错（扣 100 分且不允许填报例外）。本单不能替代对该段的处理，'
                u'请先把极小碎面并入相邻图斑再送检。')
UNBOUND_NOTE = (u'未取得与本次输出绑定的台账取用记录（来源.json／执行核对.json 未登记 '
                u'ledger）：本单**不证明**「保留例外为 0 条」，请先确认本轮 S2 apply '
                u'的记录完整后重跑 clean verify。')


def select_bound_keep_rows(ledger_rows, dossier, ledger_path, record_evidence):
    """按绑定的取用行筛出**当前仍有效**的保留例外（剔除偏离、历史、作废、待审）。

    `dossier` 是 S2 apply 的 `执行核对.json`（可为 `None`）；`record_evidence` 是产出
    本次输出那次运行的 `来源.json` 里 `evidence` 段。两者只要有一处登记了 `ledger`，
    就按 `clean_shared.exception_rows_from_selection`（唯一权威的校验与派生）取行：
    台账字节、行号、块号、层与类别逐条复核，任何失配都由它抛 `Blocked`，这里转成
    `CleanFailure`（退 2、不出单）。

    两处都没登记 `ledger` 时（只出现在历史合成单测桩）**不读裸台账文字授资格**：返回
    `bound=False`，页面按「未绑定」如实标注，不写成「本村 0 条」。
    """
    dossier = dossier if isinstance(dossier, dict) else {}
    evidence = record_evidence if isinstance(record_evidence, dict) else {}
    bound = isinstance(dossier.get('ledger'), dict) or \
        isinstance(evidence.get('ledger'), dict)
    if not bound:
        return {'bound': False, 'rows': [], 'usedLines': [],
                'ledgerSha256': None, 'note': UNBOUND_NOTE}
    try:
        selection = clean_shared.exception_rows_from_selection(
            ledger_rows, dossier, ledger_path)
    except clean_shared.Blocked as exc:
        raise clean_shared.CleanFailure(
            u'保留例外取用行不受理（%s）: 台账与执行核对对不上, 不出具填报单; 这不是'
            u'「0 条」, 是资料不可信' % exc,
            clean_shared.EXIT_TECHNICAL, clean_shared.WRITE_FALSE,
            code='VERIFY_LEDGER_SELECTION')
    used = {}
    for item in (dossier.get('ledger') or {}).get('usedForExceptions') or []:
        if isinstance(item, dict) and item.get('line') is not None:
            used[int(item['line'])] = item.get(u'取用')
    rows = []
    for item in (selection.get('rows') or []):
        if not isinstance(item, dict) or item.get('kind') != u'保留':
            # 物理剔除 `类别=偏离` 的人工偏离行：它不是质检例外。
            continue
        # 取用行号由 `exception_rows_from_selection` 逐行校验后随行交回: 同一
        # `(层, 主键)` 在台账里常有多行, 按 key 反查会取到历史行。
        line = item['line']
        raw = ledger_rows[line - 2]
        rows.append({
            u'层': item.get('layer') or u'',
            u'块号': u'%s' % (raw.get(u'块号') or u''),
            u'主键': item.get('bsm') or u'',
            u'面积_m2': item.get('area'),
            u'质心': item.get('centroid') or u'',
            u'自身地类': u'%s' % (raw.get(u'自身地类') or u''),
            u'自身类别': u'%s' % (raw.get(u'自身类别') or u''),
            u'规则': item.get('rule') or u'',
            u'依据': item.get('case') or u'',
            u'标记': u'%s' % (raw.get(u'标记') or u''),
            u'取用': used.get(line) or u'',
        })
    return {'bound': True, 'rows': rows,
            'usedLines': list(selection.get('usedLines') or []),
            'ledgerSha256': selection.get('ledgerSha256'),
            'note': u'只取执行核对登记的取用行中类别为「保留」的条目'}


def _area_text(value):
    try:
        return u'%.4f' % float(value)
    except (TypeError, ValueError):
        return u''


def _rules_text(item):
    rule = (item.get('rule') or u'').strip()
    case = (item.get('case') or item.get('caseCode') or u'').strip()
    if rule and case:
        return u'%s · %s' % (rule, case)
    return rule or case


def _bsm_cell(value):
    """CSV 里的 20 位 BSM 用 Excel 文本公式锁: 双击打开不会变成科学计数法。

    格式 `="3501..."`。单元格显示与复制出的值都是纯 20 位数字,
    末 5 位不会被打成 `00000`。
    """
    text = (u'%s' % (value or u'')).strip()
    if not text:
        return u''
    return u'="%s"' % text.replace(u'"', u'""')


def render_form_html(items, *, bound=True, grown_non_sliver=0,
                     sc17_exceeded=False, unmatched=None):
    """整页 HTML（UTF-8、零外链、内联样式与一段内联复制脚本）。"""
    rows = [item for item in (items or []) if isinstance(item, dict)]
    unmatched = [item for item in (unmatched or []) if isinstance(item, dict)]
    parts = [
        u'<!DOCTYPE html>',
        u'<html lang="zh-CN"><head><meta charset="utf-8">',
        u'<meta name="viewport" content="width=device-width, initial-scale=1">',
        u'<title>质检保留例外填报单</title>',
        u'<style>',
        u'body{margin:0;padding:18px 20px 40px;font:14px/1.6 "Microsoft YaHei",'
        u'"微软雅黑",sans-serif;color:#1f2a24;background:#fbfcfb}',
        u'h1{font-size:20px;margin:0 0 4px}',
        u'.sub{color:#5d6b62;font-size:12.5px;margin:0 0 14px}',
        u'.warn{margin:0 0 10px;padding:9px 11px;border:2px solid #c8102e;'
        u'border-left-width:6px;border-radius:4px;background:#fff4f4;color:#8f2233;'
        u'font-weight:600}',
        u'.note{margin:0 0 12px;padding:8px 10px;border-left:3px solid #c9d2c4;'
        u'background:#f2f6f2;color:#3d4a41;font-size:12.5px}',
        u'.empty{margin:16px 0;padding:14px 16px;border:1px solid #b7d7bd;'
        u'border-radius:6px;background:#eef8ef;color:#1f5b2c;font-weight:600}',
        u'.empty.unbound{border-color:#d8c9a6;background:#fdf7e8;color:#6e4700}',
        u'table{border-collapse:collapse;width:100%;background:#fff}',
        u'th,td{border:1px solid #d5ded7;padding:5px 7px;vertical-align:top;'
        u'text-align:left;font-size:12.5px}',
        u'th{background:#eef3ec;font-weight:600;white-space:nowrap}',
        u'td.bsm{white-space:nowrap;font-family:Consolas,monospace}',
        u'td.num{text-align:right;font-variant-numeric:tabular-nums}',
        u'button{margin-left:6px;padding:1px 6px;border:1px solid #9fb3a4;'
        u'border-radius:3px;background:#f6faf6;font-size:11px;cursor:pointer}',
        u'.hint{color:#7a4a12}',
        u'</style></head><body>',
        u'<h1>质检保留例外填报单</h1>',
        (u'<p class="sub">按终态 BSM 对号填写的保留例外参考单 · 共 %d 条</p>'
         % len(rows)) if bound else
        (u'<p class="sub">按终态 BSM 对号填写的保留例外参考单 · 条数未核实'
         u'（台账未绑定）</p>'),
        u'<p class="warn">%s</p>' % html.escape(BANNER),
    ]
    if sc17_exceeded:
        parts.append(u'<p class="warn">%s</p>' % html.escape(SC17_WARNING))
    if grown_non_sliver:
        parts.append(
            u'<p class="note">另有 %d 条保留块在融合后终态面积已 ≥ 16 m²（吸收并入的'
            u'邻居长大），官方 3501 不报，因此未列入本单；原保留记录仍完整保存在'
            u'《碎面处理台账.csv》与《执行核对.json》中。</p>' % grown_non_sliver)
    if not bound:
        parts.append(u'<div class="empty unbound">%s</div>' % html.escape(UNBOUND_NOTE))
    elif not rows and not unmatched:
        parts.append(
            u'<div class="empty">本村终态空间库无 &lt; 16 m² 保留碎面例外（0 条），'
            u'官方质检 3501 无需填报碎面保留例外说明。'
            u'（此结论只针对 3501；管控段极小碎面合计的另一条硬错见上方提示。）</div>')
    if unmatched:
        where = u'、'.join(
            u'%s %s' % (html.escape(LAYER_LABEL.get((item.get(u'层') or u'').strip(),
                                                    (item.get(u'层') or u'—'))),
                        html.escape(u'%s' % (item.get(u'块号') or u'—')))
            for item in unmatched)
        parts.append(
            u'<p class="warn">另有 %d 条台账保留行在终态库里定位不到唯一对应要素'
            u'（%s）：未列入上表，也未拿旧台账主键冒充终态 BSM，'
            u'请对着终态库人工核对。</p>' % (len(unmatched), where))
    if rows:
        parts.append(u'<table><thead><tr>'
                     u'<th>序号</th><th>图层</th><th>终态BSM</th>'
                     u'<th>终态OBJECTID</th><th>地类/管控类型</th>'
                     u'<th>终态面积(m²)</th><th>规则与官方情形依据</th>'
                     u'<th>质检软件填报提示</th></tr></thead><tbody>')
        for index, item in enumerate(rows, start=1):
            layer = (item.get('layer') or u'').strip()
            bsm = u'%s' % (item.get('bsm') or u'')
            parts.append(
                u'<tr><td class="num">%d</td><td>%s</td>'
                u'<td class="bsm"><span class="bsm-text">%s</span>'
                u'<button type="button" class="copy-bsm" data-bsm="%s">复制 BSM</button>'
                u'</td><td class="num">%s</td><td>%s</td><td class="num">%s</td>'
                u'<td>%s</td><td class="hint">请由设计人员结合现场实际在质检软件中'
                u'自行填写（工具不预填套话）</td></tr>'
                % (index, html.escape(LAYER_LABEL.get(layer, layer or u'—')),
                   html.escape(bsm), html.escape(bsm),
                   html.escape(u'%s' % (item.get('objectId') if
                                        item.get('objectId') is not None else u'')),
                   html.escape(u'%s' % (item.get('className') or u'—')),
                   html.escape(_area_text(item.get('finalArea'))),
                   html.escape(_rules_text(item))))
        parts.append(u'</tbody></table>')
    parts += [
        u'<script>',
        u'document.querySelectorAll(".copy-bsm").forEach(function (node) {',
        u'  node.addEventListener("click", function () {',
        u'    var text = node.getAttribute("data-bsm") || "";',
        u'    if (navigator.clipboard && navigator.clipboard.writeText) {',
        u'      navigator.clipboard.writeText(text);',
        u'      node.textContent = "已复制";',
        u'      setTimeout(function () { node.textContent = "复制 BSM"; }, 1200);',
        u'    } else {',
        u'      var range = document.createRange();',
        u'      range.selectNodeContents(node.parentNode.querySelector(".bsm-text"));',
        u'      var selection = window.getSelection();',
        u'      selection.removeAllRanges(); selection.addRange(range);',
        u'    }',
        u'  });',
        u'});',
        u'</script>',
        u'</body></html>',
    ]
    return u'\n'.join(parts) + u'\n'


def write_form(out_dir, *, items, bound=True, grown_non_sliver=0,
               sc17_exceeded=False, unmatched=None):
    """在本次 `clean verify` 的目录下写 HTML＋CSV（0 条也写）, 返回落盘事实。

    定位不到终态要素的保留行（`unmatched`）只在 HTML 告警区逐条点名, 不进
    CSV 表格: 那张表每一行都要有真实终态 BSM 与面积, 未匹配的行给不出。
    """
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    rows = [item for item in (items or []) if isinstance(item, dict)]
    html_path = target / FORM_HTML
    html_path.write_text(
        render_form_html(rows, bound=bound, grown_non_sliver=grown_non_sliver,
                         sc17_exceeded=sc17_exceeded, unmatched=unmatched),
        encoding='utf-8', newline='\n')
    csv_path = target / FORM_CSV
    with open(str(csv_path), 'w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(list(CSV_COLUMNS))
        for index, item in enumerate(rows, start=1):
            layer = (item.get('layer') or u'').strip()
            writer.writerow([
                index, LAYER_LABEL.get(layer, layer or u''),
                _bsm_cell(item.get('bsm')),
                (u'' if item.get('objectId') is None else item.get('objectId')),
                u'%s' % (item.get('className') or u''),
                _area_text(item.get('finalArea')),
                u'%s' % (item.get('rule') or u''),
                u'%s' % (item.get('caseCode') or u''),
                u'',
            ])
    return {'count': len(rows), 'html': str(html_path), 'csv': str(csv_path),
            'htmlBytes': html_path.stat().st_size,
            'csvBytes': csv_path.stat().st_size,
            'bound': bool(bound),
            'unmatchedKeeps': len([item for item in (unmatched or [])
                                   if isinstance(item, dict)]),
            'grownNonSliver': int(grown_non_sliver or 0)}
