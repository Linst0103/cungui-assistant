# -*- coding: utf-8 -*-
"""碎面审批闭环的 plan 数据面与决定文件。

本模块只做**纯数据**: 块号标签、规范 JSON、决定文件解析与校验、三源并集、
`decided == applied` 对账。不读 ArcPy、不碰 MDB、不判几何——几何身份由 worker
在 `geometry_identity.geometry_digest` 上算好交进来, 判据仍只有 `sliver_rules`
那一份。

py2/py3 双兼容: worker（py2.7）与 CLI（py3）都要 import 同一份常量与解析,
两边各写一套判定必然分叉。

设计上的三条边界（照计划, 不自行加码）:

* 块号 `B##` ---------- 只是标签, 不是 OID／BSM／几何身份。按阶段入口的稳定排序
  分配, 第二段按**实质身份**沿用旧号, 旧号不回收。
* 候选号 `N##` -------- 也只是标签。决定文件里写 `N##`, 由本模块换成本块的
  `B##` 再交给 worker; 判据层不读文件、不认识 CSV。
* 计划指纹 ------------ `计划指纹` 列只有 SHA256 前 16 位, 供人抄录防混批;
  程序内部一律用完整哈希, 短串不作对象身份。
"""
from __future__ import unicode_literals

import csv
import hashlib
import io
import json

PLAN_SCHEMA = 'fjrp.sliver.plan/1'

# 表头白名单: 列名与顺序必须完全等于这里, 否则退 2。
DECISION_COLUMNS = ('运行戳', '层', '块号', '决定', '并入对象', '理由', '计划指纹')

DECISION_KEEP = '保留'
DECISION_MERGE = '并入'
DECISION_VALUES = (DECISION_KEEP, DECISION_MERGE)

LAYER_LANDUSE = 'GHDLTB'
LAYER_BOUNDARY = 'GKBJ'
LAYERS = (LAYER_LANDUSE, LAYER_BOUNDARY)

BLOCK_PREFIX = 'B'
CANDIDATE_PREFIX = 'N'
FINGERPRINT_LENGTH = 16

# 消费动作: 与 `sliver_rules.ACTION_LABEL` 的键一致（merge／reclass 都是「合并」）。
CONSUMED_KEEP = 'keep'
CONSUMED_MERGE = 'merge'


class PlanError(Exception):
    """plan／决定文件本身不可信。

    与「答复兑现不了」分开: 这里是文件、表头、绑定、值域的问题, 不是人的业务判断
    有问题。混在一起会让人以为重新回答一次就能过。

    `kind` 只做**最小错误类别元信息**（独立 clean 的新入口要按 F5 区分退 2 与退 4）:

    * `format` —— 文件形态问题（表头／旧列／值域／保留带目标／并入目标写成
      BSM）: 技术拒收, 退 2;
    * `binding` —— 这份答复**不是对着这一份 plan／这一套块**写的（运行戳或计划指纹
      不符、块号不在 plan 内、层不符、指定的并入对象不是本块候选）: 业务前提不成立,
      退 4 请人重答。

    解析校验本身一个字没动: 类别只在 `raise` 处标注, 判定条件与顺序保持原样。
    """

    def __init__(self, message, kind='format'):
        Exception.__init__(self, message)
        self.kind = kind


try:                                   # py2/py3 双兼容
    _TEXT_TYPE = unicode               # noqa: F821
except NameError:
    _TEXT_TYPE = str


def to_text(value):
    """py2/py3 统一的文本取值（CSV 读出来可能是 bytes）。"""
    if value is None:
        return None
    if isinstance(value, _TEXT_TYPE):
        return value
    if isinstance(value, bytes):
        for codec in ('utf-8', 'gbk'):
            try:
                return value.decode(codec)
            except UnicodeDecodeError:
                continue
        return value.decode('utf-8', 'replace')
    return _TEXT_TYPE(value)


def _clean(value):
    text = to_text(value)
    return text.strip() if text is not None else ''


# ---------------------------------------------------------------------------
# 规范 JSON 与文件名
# ---------------------------------------------------------------------------

def canonical_json(document):
    """规范 JSON 的字节串: 固定编码、键稳定序、无时间戳／随机临时路径。

    同一份内容必须给出逐字节相同的结果, 所以:
    `sort_keys`、紧凑分隔符、`ensure_ascii=False`、单一结尾换行。
    """
    text = json.dumps(document, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'))
    if not isinstance(text, bytes):      # py2 在含 unicode 时给出 unicode
        text = text.encode('utf-8')
    if not text.endswith(b'\n'):
        text += b'\n'
    return text


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def plan_file_name(sha):
    """文件名用**文件自身**的完整 SHA256; 同名即同内容。"""
    return '碎面处理_plan_%s.json' % sha


def fingerprint(sha):
    """决定文件 `计划指纹` 列: 全哈希前 16 位, 只供人工防混批。"""
    return sha[:FINGERPRINT_LENGTH]


# ---------------------------------------------------------------------------
# 块号 / 候选号
# ---------------------------------------------------------------------------

def block_label(index):
    return '%s%02d' % (BLOCK_PREFIX, index)


def candidate_label(index):
    return '%s%02d' % (CANDIDATE_PREFIX, index)


def label_index(label, prefix):
    """`B07` → 7; 形态不对返回 0。"""
    text = _clean(label)
    if not text or not text.startswith(prefix):
        return 0
    rest = text[len(prefix):]
    if not rest.isdigit():
        return 0
    return int(rest)


def max_block_index(labels):
    indexes = [label_index(label, BLOCK_PREFIX) for label in labels or []]
    return max(indexes) if indexes else 0


def allocate_blocks(entries, start=1):
    """按已稳定排序的阶段入口对象顺序分配本轮唯一块号, 返回标签列表。

    同形块（同层同几何同属性）允许重复, 各自获得本轮唯一块号, 由完整几何与
    业务属性消歧。历史跨计划块号继承机制已退出。
    """
    return [block_label(start + index) for index, _entry in enumerate(entries)]


# ---------------------------------------------------------------------------
# 计划文档
# ---------------------------------------------------------------------------

def plan_document(stamp, counts, inputs, references, based_on, blocks,
                  neighbors, frozen_landuse_decisions=None,
                  carried_boundary_decisions=None, invalidated_decisions=None,
                  batch=None, selfcheck=None, implementation=None):
    """按计划契约拼一份 plan。

    只做**组装与排序**, 不做校验之外的判断: 字段少了会在 `validate_plan` 报错,
    而不是在这里悄悄补默认值。

    `implementation`（A9）是这次判定用的代码与规则（相对仓库根的路径 + 全哈希）,
    与 `inputs`（这次运行的数据）分开存: 变了的原因不同, 给的话也不同。
    """
    document = {
        'schema': PLAN_SCHEMA,
        'stamp': stamp,
        'counts': dict(counts or {}),
        'inputs': list(inputs or []),
        'references': list(references or []),
        'implementation': list(implementation or []),
        'based_on': based_on,
        'blocks': list(blocks or []),
        'neighbors': list(neighbors or []),
        'frozen_landuse_decisions': list(frozen_landuse_decisions or []),
        'carried_boundary_decisions': list(carried_boundary_decisions or []),
        'invalidated_decisions': list(invalidated_decisions or []),
        'batch': dict(batch or {}),
        'selfcheck': dict(selfcheck or {}),
    }
    return document


_REQUIRED_BLOCK_KEYS = ('id', 'layer', 'identity')
_REQUIRED_REF_KEYS = ('path', 'sha256')


def validate_plan(document):
    """计划文档的最小自洽性; 不合规抛 `PlanError`。"""
    if not isinstance(document, dict):
        raise PlanError('plan 不是 JSON 对象')
    schema = document.get('schema')
    if schema != PLAN_SCHEMA:
        raise PlanError('plan schema 不是 %s（读到 %r）: 版本不符, 停下报告'
                        % (PLAN_SCHEMA, schema))
    if not _clean(document.get('stamp')):
        raise PlanError('plan 缺 stamp')
    for name in ('inputs', 'references'):
        items = document.get(name)
        if not isinstance(items, list) or not items:
            raise PlanError('plan 缺 %s（绑定不完整, 停下报告）' % name)
        for item in items:
            if not isinstance(item, dict) or \
                    any(not _clean(item.get(key)) for key in _REQUIRED_REF_KEYS):
                raise PlanError('plan 的 %s 里有条目缺 path／sha256' % name)
    # 实现绑定不是可选项。缺了就没法证明这份计划是按哪一版判据算出来的,
    # 静默放行等于允许「plan 存一列哈希、运行时随便用另一份实现」。
    implementation = document.get('implementation')
    if not isinstance(implementation, list) or not implementation:
        raise PlanError('plan 缺 implementation（实现绑定）: 这份计划没有绑定判据'
                        '版本, 请重新 --plan 生成, 停下报告')
    for item in implementation:
        if not isinstance(item, dict) or \
                any(not _clean(item.get(key)) for key in _REQUIRED_REF_KEYS):
            raise PlanError('plan 的 implementation 里有条目缺 path／sha256')
    blocks = document.get('blocks')
    if not isinstance(blocks, list):
        raise PlanError('plan 缺 blocks')
    seen = set()
    for block in blocks:
        if not isinstance(block, dict) or \
                any(not _clean(block.get(key)) for key in _REQUIRED_BLOCK_KEYS):
            raise PlanError('plan 的 blocks 里有条目缺 id／layer／identity')
        label = _clean(block['id'])
        if label in seen:
            raise PlanError('plan 里块号重复: %s' % label)
        seen.add(label)
        if _clean(block['layer']) not in LAYERS:
            raise PlanError('plan 里块 %s 的层不可识别: %r'
                            % (label, block['layer']))
        # 落盘自检: 自动建议目标必须是**该块最终候选**里的号。候选重编号后
        # 没刷新时, 号可能落在集合外（或落在别人的号上）——那是输出自洽性缺陷,
        # 退 2、不落 plan, 不能让人按一个指错地方的号下决定。
        target = _clean((block.get('auto') or {}).get('target'))
        if target:
            ids = [_clean(candidate.get('id'))
                   for candidate in block.get('candidates') or []]
            if target not in ids:
                raise PlanError('块 %s 的自动建议目标 %s 不是该块的候选（候选重编号'
                                '后没有刷新, 停下报告）' % (label, target))
    known = set(block['id'] for block in blocks)
    for block in blocks:
        for candidate in block.get('candidates') or []:
            # 候选可能是**不成块**的大邻居（它不占块号）, 那时只按实质身份绑定;
            # 有块号字段就必须落在 plan 的块里, 不许指向一个不存在的块。
            linked = _clean(candidate.get('block'))
            if linked and linked not in known:
                raise PlanError('块 %s 的候选指向不存在的块 %r'
                                % (block['id'], linked))
            if not _clean(candidate.get('identity')):
                raise PlanError('块 %s 的候选缺实质身份（要求按身份绑定目标）'
                                % block['id'])
    return document


def plan_blocks_by_id(document):
    return dict((_clean(block['id']), block) for block in document['blocks'])


def required_blocks(document):
    """需要人明确回答的块号（`required`）; 顺序按块号。"""
    labels = [_clean(block['id']) for block in document['blocks']
              if block.get('required')]
    return sorted(labels, key=lambda item: (label_index(item, BLOCK_PREFIX), item))


# ---------------------------------------------------------------------------
# 决定文件
# ---------------------------------------------------------------------------

def _header_line(columns):
    return u','.join(columns)


def read_decision_rows(path):
    """读决定文件, 返回 `(表头, 行列表)`; 文件不存在返回 `(None, [])`。"""
    if path is None:
        return None, []
    try:
        with io.open(path, encoding='utf-8-sig', newline='') as stream:
            reader = csv.DictReader(stream)
            header = reader.fieldnames
            rows = list(reader)
    except IOError:
        return None, []
    return (tuple(header) if header else None), rows


def _row_is_blank(row):
    return not any(_clean(value) for value in row.values())


def parse_decisions(path, document, plan_sha):
    """解析并逐行校验决定文件; 返回按块号排好的有效行。

    `document` 是所绑定的 plan（已过 `validate_plan`）; `plan_sha` 是**完整**文件
    哈希, `计划指纹` 列只比前 16 位。

    拒收口径（绑定类 `PlanError` = 退 4，形态类 `PlanError` = 退 2）: 表头不符／整份指纹或运行戳不一致／
    块号重复／块号不在 plan 内／层与 plan 不符／决定值非法／保留带目标／并入缺目标或
    目标不是本块候选／空决定带了目标或理由。

    `理由` 是**选填**的说明: 非空决定可以不带理由, 留空即空列;
    有值就原样保留, 不代写、不因内容另加判据。空决定仍不许带理由——那一行不是答复。
    """
    header, rows = read_decision_rows(path)
    if header is None and not rows:
        return []
    if header != DECISION_COLUMNS:
        raise PlanError('决定文件表头不符: 读到 %r, 必须是 %r（列名与顺序都要一致）'
                        % (header, DECISION_COLUMNS))
    if not rows:
        return []

    stamp = _clean(document.get('stamp'))
    expected = fingerprint(plan_sha)
    blocks = plan_blocks_by_id(document)
    seen = set()
    parsed = []
    for index, row in enumerate(rows, start=1):
        if _row_is_blank(row):
            continue
        row_stamp = _clean(row.get('运行戳'))
        if row_stamp != stamp:
            raise PlanError(
                '决定文件第 %d 行的运行戳「%s」不等于所绑 plan 的 %s: 整份拒绝'
                '（防混批; 换戳后要人工搬决定）' % (index, row_stamp, stamp),
                'binding')
        row_print = _clean(row.get('计划指纹'))
        if row_print != expected:
            raise PlanError(
                '决定文件第 %d 行的计划指纹「%s」不等于所绑 plan 的 %s: 整份拒绝'
                '（这份答复不是对着这个 plan 写的）'
                % (index, row_print, expected), 'binding')
        label = _clean(row.get('块号'))
        if not label:
            raise PlanError('决定文件第 %d 行缺块号' % index)
        if label in seen:
            raise PlanError('决定文件里块号 %s 出现两行: 同一块不能有两个答复'
                            % label)
        seen.add(label)
        block = blocks.get(label)
        if block is None:
            raise PlanError('决定文件第 %d 行的块号 %s 不在所绑 plan 里'
                            % (index, label), 'binding')
        layer = _clean(row.get('层'))
        if layer != _clean(block.get('layer')):
            raise PlanError('决定文件第 %d 行（块 %s）的层是 %r, plan 里是 %r'
                            % (index, label, layer, block.get('layer')),
                            'binding')
        decision = _clean(row.get('决定'))
        target = _clean(row.get('并入对象'))
        reason = _clean(row.get('理由'))
        if not decision:
            if target or reason:
                raise PlanError(
                    '决定文件第 %d 行（块 %s）决定为空却带了并入对象／理由: '
                    '空决定只表示按规则默认, 这两个必须也为空'
                    % (index, label))
            continue
        if decision not in DECISION_VALUES:
            raise PlanError('决定文件第 %d 行（块 %s）的决定「%s」不可识别: '
                            '只认「保留」或「并入」' % (index, label, decision))
        target_identity = None
        target_block = None
        if decision == DECISION_KEEP:
            if target:
                raise PlanError('决定文件第 %d 行（块 %s）是保留却带了并入对象 '
                                '「%s」: 保留没有目标' % (index, label, target))
        else:
            if not target:
                raise PlanError('决定文件第 %d 行（块 %s）是并入却没写并入对象'
                                % (index, label))
            candidate = _resolve_candidate(block, target, index)
            # 目标按**实质身份**绑定: 候选号只是给人抄的标签, 执行端认身份,
            # 这样 P1→P2 重编候选号也不会把答复指到别处。
            target_identity = _clean(candidate.get('identity'))
            target_block = _clean(candidate.get('block')) or None
        parsed.append({
            '块号': label,
            '层': layer,
            '决定': decision,
            '并入对象': target,
            '目标身份': target_identity,
            '目标块号': target_block,
            '理由': reason,
            '来源': 'csv',
        })
    parsed.sort(key=lambda item: (label_index(item['块号'], BLOCK_PREFIX),
                                  item['块号']))
    return parsed


def _resolve_candidate(block, target, index):
    """`N##` → 该候选指向的块号; 不是本块候选即拒收。"""
    wanted = _clean(target)
    for candidate in block.get('candidates') or []:
        if _clean(candidate.get('id')) == wanted:
            return candidate
    if not wanted.startswith(CANDIDATE_PREFIX):
        raise PlanError(
            '决定文件第 %d 行（块 %s）的并入对象「%s」不是候选号: 这里要写 plan '
            '里该块的 N##，不是 BSM／块号' % (index, block['id'], wanted))
    raise PlanError(
        '决定文件第 %d 行（块 %s）的并入对象「%s」不是该块的合法候选'
        '（候选必须同层、非自身、当前有正共边）' % (index, block['id'], wanted),
        'binding')


def attach_neighbors(blocks):
    """把各块候选的 `N##` 统一成**全局**编号, 返回 `(blocks, neighbors)`。

    候选原本按块各自从 `N01` 编, 直接用会撞号（不同块的 `N01` 指向不同地方, 人抄进
    决定文件就分不清）。这里按块序、候选序重建全局号, 同一实质身份只占一个号——
    两个块挨着同一个邻居时, 那个邻居只有一个 `N##`。

    邻居**不存几何 payload**: 身份摘要本身就是「层 + 完整几何 + 业务属性」算出来的,
    绑定语义由它承担; 再存一份几何只会让 plan 体积翻倍而不增加可核性。
    """
    order = []
    index = {}
    for block in blocks or []:
        for candidate in block.get('candidates') or []:
            identity = _clean(candidate.get('identity'))
            key = (block.get('layer'), identity)
            if key not in index:
                index[key] = len(order) + 1
                order.append({'id': candidate_label(index[key]),
                              'layer': block.get('layer'),
                              'identity': identity,
                              'key': _clean(candidate.get('key')),
                              'name': _clean(candidate.get('name')),
                              'area': candidate.get('area')})
            candidate['id'] = candidate_label(index[key])
    refresh_auto_targets(blocks)
    return blocks, order


def unique_candidate_by_key(candidates, key):
    """按 key（台账显示串的主键段）**唯一**命中候选; 零个或多个都返回 `None`。

    多个部件共用同一个 BSM 是合法输入（管控层片格沿用源面 BSM）: 这时 key 指不出
    身份, 猜一个等于给误选结果补一个说法。宁可留空让人自己填。
    """
    wanted = _clean(key)
    if not wanted:
        return None
    hits = [candidate for candidate in candidates or []
            if _clean(candidate.get('key')) == wanted]
    return hits[0] if len(hits) == 1 else None


def refresh_auto_targets(blocks):
    """候选重编号之后刷新每块的 `auto.target`。

    编号会变（`attach_neighbors` 全局化）, 「这条自动建议指向哪个身份」不变。所以按
    key 重新唯一命中一次, 不把重编号前的块内号留在 plan 里——那种号在决定文件里
    指的是另一个身份。
    """
    for block in blocks or []:
        auto = block.get('auto')
        if not isinstance(auto, dict):
            continue
        hit = unique_candidate_by_key(block.get('candidates'),
                                      auto.get('targetKey'))
        auto['target'] = _clean(hit.get('id')) if hit else None
    return blocks


# ---------------------------------------------------------------------------
# 有效决定集合
# ---------------------------------------------------------------------------

def effective_decisions(rows):
    """汇总当前 CSV 的有效决定, 返回 `(决策表, 来源映射)`。

    `decided` 是集合内**唯一块号数**, 不是 CSV 行数。同一块号重复出现即
    冲突, 默认退 2, 即使内容一样也不接收。
    """
    decisions = {}
    sources = {}

    def _put(item, origin):
        label = _clean(item.get('块号'))
        if not label:
            raise PlanError('plan 的 %s 里有条目缺块号' % origin)
        if label in decisions:
            raise PlanError(
                '块 %s 在 %s 中重复出现: 同一块号不能有多条决定, 退 2'
                % (label, origin))
        if _clean(item.get('层')) not in LAYERS:
            raise PlanError('plan 的 %s 里块 %s 的层不可识别'
                            % (origin, label))
        decision = _clean(item.get('决定'))
        if decision not in DECISION_VALUES:
            raise PlanError('plan 的 %s 里块 %s 的决定不可识别' % (origin, label))
        record = {
            '块号': label,
            '层': _clean(item.get('层')),
            '决定': decision,
            '目标身份': _clean(item.get('目标身份')) or None,
            '目标块号': _clean(item.get('目标块号')) or None,
            '并入对象': _clean(item.get('并入对象')),
            '理由': _clean(item.get('理由')),
            '来源': origin,
        }
        if decision == DECISION_KEEP and record['目标身份']:
            raise PlanError('plan 的 %s 里块 %s 是保留却带了目标' % (origin, label))
        if decision == DECISION_MERGE and not record['目标身份']:
            raise PlanError('plan 的 %s 里块 %s 是并入却没有目标绑定'
                            % (origin, label))
        decisions[label] = record
        sources[label] = {'来源': origin,
                          '绑定': item.get('来源绑定')}

    for item in rows or []:
        _put(item, '当前CSV')
    return decisions, sources


def decided_count(decisions):
    return len(decisions)


# ---------------------------------------------------------------------------
# 消费对账
# ---------------------------------------------------------------------------

def reconcile(decisions, consumption):
    """`decided == applied` 且逐块核动作／目标一致; 返报告字典。

    `consumption` 是 worker 交回的消费记录: `{块号, 层, 动作, 目标块号, 轮次}`,
    `动作` 取 `keep`／`merge`。**每块只应有的第一次兑现**; 重复消费、未消费、
    误消费都算不齐。

    返回 `{'decided', 'applied', 'ok', 'problems', 'byBlock'}`; `problems` 每项
    `{code, 块号, detail}`, 由调用方决定退出码（这些都是退 4: 答复兑现不了）。
    """
    problems = []
    by_block = {}
    for item in consumption or []:
        label = _clean(item.get('块号'))
        if not label:
            problems.append({'code': 'CONSUMPTION_UNLABELLED',
                             'detail': '消费记录缺块号'})
            continue
        if label in by_block:
            problems.append({'code': 'CONSUMED_TWICE', '块号': label,
                             'detail': '块 %s 被消费了两次（每块只应有首次兑现）'
                                       % label})
            continue
        by_block[label] = item

    for label in sorted(decisions, key=lambda item: (label_index(item,
                                                                 BLOCK_PREFIX),
                                                     item)):
        decision = decisions[label]
        item = by_block.pop(label, None)
        if item is None:
            problems.append({'code': 'DECISION_NOT_APPLIED', '块号': label,
                             'detail': '块 %s 的答复没有兑现（未消费）' % label})
            continue
        expected = CONSUMED_KEEP if decision['决定'] == DECISION_KEEP \
            else CONSUMED_MERGE
        if _clean(item.get('动作')) != expected:
            problems.append({
                'code': 'CONSUMPTION_MISMATCH', '块号': label,
                'detail': '块 %s 答复是「%s」, 实际动作是「%s」'
                          % (label, decision['决定'], _clean(item.get('动作')))})
            continue
        if expected == CONSUMED_MERGE:
            wanted = decision['目标身份']
            actual = _clean(item.get('目标身份'))
            if wanted and actual != wanted:
                problems.append({
                    'code': 'TARGET_MISMATCH', '块号': label,
                    'detail': '块 %s 并入的目标身份应为 %s, 实际去了 %s'
                              % (label, (wanted or '')[:12], (actual or '（未记）')[:12])})
                continue

    for label in sorted(by_block, key=lambda item: (label_index(item,
                                                                BLOCK_PREFIX),
                                                    item)):
        problems.append({'code': 'UNEXPECTED_CONSUMPTION', '块号': label,
                         'detail': '块 %s 有消费记录但没有有效答复（误消费）'
                                   % label})

    applied = consumption_by_block(consumption)
    return {
        'decided': len(decisions),
        'applied': len(applied),
        'ok': not problems,
        'problems': problems,
        'byBlock': dict((label, {'动作': _clean(item.get('动作')),
                                 '目标身份': _clean(item.get('目标身份')) or None,
                                 '轮次': item.get('轮次')})
                        for label, item in applied.items()),
    }


def consumption_by_block(consumption):
    """消费记录按块号索引（首次为准, 重复的忽略——重复本身已记问题）。"""
    index = {}
    for item in consumption or []:
        label = _clean(item.get('块号'))
        if label and label not in index:
            index[label] = item
    return index
