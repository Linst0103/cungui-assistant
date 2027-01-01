# -*- coding: utf-8 -*-
"""碎面判定与处置的纯函数实现（py2.7 / py3 双兼容）。

说明: 集中定义碎面判定、跨三线并入提示与管控边界增量派生口径。
硬约束: 不用 f-string、不用关键字专用参数、不用 `pathlib`; **不 import
arcpy**; **不读写文件**。几何原语由调用方注入的 `engine` 提供——只依赖这六个
具名原语: `area`／`intersect`／`intersect_area`／`shared_length`／`dissolve`／
`is_empty`（`dissolve` 收 `{'key','geometry','fields'}` 记录）。`intersect` 返回
交集几何本身（`sanxian_polygons` 的判据要用它取形状, 不只是面积）;
`shared_length(g, g)` 必须返回 g 的周长（等效宽度判定用）。

1. **`sanxian` 的判定权在本模块**。因 `K1` 的判据是「碎面自身就是永农／红线」, 模块
   必须认识「哪些 `GKBJLXDM` 算三线」（`SANXIAN_CODES`）才能独立完成 `K1` 判定;
   仍不认识村界以外的东西（村界几何由 `context['cjdcq']` 传入）, 也不认识层名／
   `BSM`／`SC-*`／成果目录。
2. **形状异常（`geom`）只做到「等效宽度 < 0.2 m」**。另一半「长宽比
   > 8」需要最小外接矩形, 而六个具名原语给不出; 本版不实现这半边, 只用
   `shared_length(g, g)` 取周长算等效宽度。模块**不修几何**: `RepairGeometry` 仍由
   调用方在 clean 之前做, 修掉的那块由调用方在台账记「修几何」。
3. **形状判定在归并之后, 且判到之后交人工裁决（HITL）**。原本把「形状异常就
   raise」放在第 0 步（归并之前）, 实测行不通: W3 沿图斑边界切分, 图斑边与地块边差
   约 9 cm, 会留下不贴村界、却各有可并邻居的针状余块——按 `R1`／`R4` 本该被并掉。
   故形状判定后移到归并（地类层 `R1`–`R5` 循环、管控层 `K1`–`K3`）之后, **只判归并
   后仍存活的 `< 16 m²` 记录**。被归并掉的针状面在台账 `标记` 列留 `原为形状异常`,
   规则码仍是它实际命中的 `R1`／`R2`／`R4`／`K2`（不漏行、不改码）。
   归并后仍存活的
   针状面**不再抛错硬停**, 改为**一次报全**成 `review` 清单交人（`_collect_needles`）。
   **真错误仍抛 `SliverError`**: `P-4` 孤立／缝隙、基期空洞、5 轮不收敛不进清单。
4. **`< 1 m²` 是无条件义务**。原本规则只在「候选池非空」
   时合并; 实测有一块 `< 1 m²` 的唯一共边邻居跨 `Z`, 被池规则排除后落 `R5` 保留,
   再被形状判定 `raise` 停库。故 `area < TINY` 一律必并: 候选池由 `pool`
   （同 `SSBJLX`）放宽为**全部共边邻居**（允许跨 `Z`, 台账记 `跨城镇开发边界`）,
   `R1` 语义候选（两侧基期同类、规划不同）优先, 否则 `R2` 就近并入共边最长者。
   **唯一例外**是碎面**自身即三线**（`>= 0.9·自身面积` 落在 `0202`／`0102` 内）→
   新增 `R6` 保留, 且**形状判定豁免**（不进入待裁决针状面清单）。`R3`／`R5` 的适用范围相应收窄
   到 `1 <= area < 16`（贴村界也不再是 `< 1 m²` 的保留理由）。
5. **碎面不得作并入目标**。`_decide_*`
   的候选池、plan 的候选枚举（`_block_info`）与待裁决清单的候选（`_candidate_list`）
   **一律只收 `area >= SLIVER_MAX` 的整块邻居**; 人工指定一个碎面作目标也一样不受理
   （走既有「未命中／要重答」通道, 不改选别的候选顶上）。相邻仍是共边判定, 池不因
   排除而变宽。于是 `R2`／`K2` 会出现「**有邻居、但邻居全是碎面**」——那不是 `P-4`
   （`N_all = ∅` 才是拓扑错误）, 而是**本轮无合法目标**: 本轮不合并, 进待审清单
   （`MARK_NO_BLOCK_NEIGHBOUR`）, 报文写「外围处置后下一轮再判」, 且**不授予保留
   资格**（`处置` 留空, 不记 `R3`／`R5`／`K3` 那种规则保留, 例外登记表也派生不出
   它）。`R6`／`K1`（自身即三线）的优先级不因本规则改变。`SLIVER_MAX`／`TINY` 等阈值
   与 `R`／`K` 码一个字没动。

**身份与块号**: 人工决定不再按
`(层, 主键)` 命中——同键组的每条记录都会拿到同一条决定，这正是「批了一组
而不是一块」的根因。现在阶段入口给每个待裁决块固定 `_block_id`（`B##`, 只是标签）,
记录带 `_identity`（层 + 完整几何 + 业务属性的摘要）, 决定按块号命中、目标按
**实质身份**绑定; 每块首次兑现记一条消费记录, 供上层做 `decided == applied` 对账。
"""

import hashlib
import json

import sliver_plan

SLIVER_MAX_AREA = 16.0       # m²，area < 16.0 才是碎面（恰好 16.0 不算）
SLIVER_MAX = SLIVER_MAX_AREA
TINY = 1.0                   # m²，area < 1.0 是极小碎面（恰好 1.0 属普通碎面）
EPS = 1e-6                   # 长度／面积容差
# 「原始块被部件完整覆盖」的坐标精度项（米）。块与部件不是同一套坐标: 部件走
# gp Dissolve 落 FeatureClass 再回读, 块是内存几何。两边差集折成沿边偏差常在 1 µm
# 量级, 却会超过上面那条绝对 1e-6 m²。
# 容差取 `max(EPS, 周长 × 该值)`。只加这一项精度, 不放过真正缺一块的情形。
COVERAGE_EDGE_TOLERANCE = 1e-4
MAX_ROUNDS = 5               # 地类层归并轮次上限
SELF_COVER = 0.5             # 「自身落在某管控区里」的面积占比门槛（P-1 用）
SELF_SANXIAN_RATIO = 0.9     # 面积 >= 该比例·自身面积落在三线内 → 「自身即三线」（R6）
BASE_SPLIT_RATIO = 0.9       # 基期最大覆盖 < 0.9·自身面积 → base_split
CROPLAND_PREFIX = '01'       # 三调耕地（0101 水田／0102 水浇地／0103 旱地）
NEEDLE_WIDTH = 0.2           # m，等效宽度低于它判形状异常（归并之后判）
SANXIAN_CODES = (u'0202', u'0102')   # 永久基本农田／生态保护红线
# 跨三线并入提示的两档（现行口径）。label／detail 只在这里写一次,
# 经 plan 的 `sanxianHint` 字段透传至审批台（`review_workbench`）,
# 免得同一句提示在两边各写一遍再慢慢漂移。
SANXIAN_HINT_CROSS_OUT = {
    'kind': 'cross_out', 'label': u'跨三线并入',
    'detail': u'该碎面压永农／生态红线，规则默认并入三线外的异类地块，'
              u'合并后会改变线内地类，建议人工审查。'}
SANXIAN_HINT_TARGET_ON_LINE = {
    'kind': 'target_on_line', 'label': u'并入目标压线',
    'detail': u'该碎面压永农／生态红线，规则默认并入的异类目标同样涉及三线，'
              u'合并后会改变线内地类，建议人工审查。'}
ROLE_LANDUSE = 'landuse'
ROLE_BOUNDARY = 'boundary'
LAYER_OF_ROLE = {ROLE_LANDUSE: 'GHDLTB', ROLE_BOUNDARY: 'GKBJ'}
LANDUSE_DISSOLVE_KEYS = ('GHDLMC', 'SSBJLX')
BOUNDARY_DISSOLVE_KEYS = ('GKBJLXDM', 'GKBJLXMC')

# 管控边界的派生模式（增量派生口径）。py2 worker 与
# py3 编排都读这一份: 同一串字面量在两个进程里各写一遍, 迟早有一边写成别的拼法,
# 而"模式认不出来"会退成阻断, 属于看不见的错。
DERIVATION_INCREMENTAL = 'incremental'
DERIVATION_FULL = 'full'
DERIVATION_MODES = (DERIVATION_INCREMENTAL, DERIVATION_FULL)
DERIVATION_LABELS = {DERIVATION_INCREMENTAL: u'增量派生',
                     DERIVATION_FULL: u'整体重算'}

DASH = u'\u2014'                     # —
ARROW = u'\u2192'                    # →

OVERRIDE_KEEP = u'保留'
OVERRIDE_MERGE = u'并入'
MARK_OVERRIDE = u'人工决定'
MARK_REJECT = u'人工决定不受理'
MARK_MISS = u'人工决定未命中'
# 人工决定造成「与自动判定方向相反」的结果时不再拒收: 受理并
# 警告留痕。`人工偏离` 同时是例外登记表「类别=偏离」的派生依据。
MARK_MANUAL_DEVIATION = u'人工偏离'
DEVIATION_SHRINK = u'缩小管控区'
DEVIATION_EXPAND = u'扩大管控区'
DEVIATION_R6_OUT = u'R6 并出'
DEVIATION_CROSS_Z = u'跨城镇开发边界'
MARK_BASE_SPLIT = u'base_split'
MARK_DEVIATION = u'deviation_from_r07'
MARK_TINY_UNMERGED = u'低于1m²未合并'
MARK_CROSS_Z = u'跨城镇开发边界'
MARK_SELF_SANXIAN = u'自身即三线'
MARK_NO_SANXIAN = u'无三线几何'
MARK_NEEDLE = u'原为形状异常'
# 共边邻居**全是碎面**时本轮没有合法
# 并入目标。它不是 `P-4`（那是真拓扑错误）, 也不是任何保留情形——是「顺延」: 本轮
# 不合并、进待审清单、报文写清外围处置后下一轮再判。`处置` 列因此留空（既不是
# `合并` 也不是 `保留`）, 例外登记表也派生不出这一类行。
MARK_NO_BLOCK_NEIGHBOUR = u'本轮无整块邻居'
REASON_NO_BLOCK_NEIGHBOUR = (u'本轮无整块邻居，外围处置后下一轮再判'
                             u'（共边邻居面积全部 < 16 m²）；本轮不合并，'
                             u'也不授予保留资格')
# 「决定」列只认 `保留`／`并入`。其余**非空**值不静默失效: 走同一「人工
# 决定不受理」路径（`标记` 记 `人工决定不受理`、`理由` 写明这条、`处置` 仍按自动
# 判定）; 空值仍是 no-op。
REJECT_UNKNOWN = u'决定值不可识别（只认「保留」或「并入」）'

ACTION_LABEL = {'merge': u'合并', 'reclass': u'合并', 'keep': u'保留',
                'geom': u'修几何', 'none': u''}

LEDGER_COLUMNS = (u'层', u'主键', u'块号', u'面积_m2', u'质心', u'自身地类',
                  u'自身类别', u'基期地类', u'规则', u'依据', u'处置', u'并入对象',
                  u'变更', u'轮次', u'标记', u'理由')

# 待裁决清单里「为什么规则处理不了」的一句话（按规则码给）。判据本身不在这里——
# 这里只把"该规则为什么只能保留"讲给人听。
REVIEW_WHY = {
    u'R3': u'贴村界被规划范围边界裁出（情形④），并进任何一侧都等于并到村界外，规则只能保留',
    u'R5': u'四周邻居全部跨城镇开发边界，没有可合并对象（情形兜底），规则只能保留',
    u'K1': u'碎面自身就是永农／红线，自动判定只能保留（情形⑤）；人工仍可并入，'
           u'但会记「人工偏离·缩小管控区」并在写库前由 SC-19 核对原位置',
    u'K3': u'被管控边界裁出（情形④⑤），并给哪一侧都会改变管控区范围，规则只能保留登记',
}
DEFAULT_REVIEW_WHY = u'规则对该块没有消除手段，只能交人工裁决'


class SliverError(Exception):
    """碎面处理失败: 停下报告, 不静默放过（调用方转成自己的错误类型）。"""


try:                                   # py2/py3 双兼容
    _TEXT_TYPE = unicode               # noqa: F821
except NameError:
    _TEXT_TYPE = str


def to_unicode(value):
    """把 ArcPy 游标值统一成 unicode（json.dump 需要纯 unicode）。"""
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


def normalize_ssbjlx(value):
    """融合键归一: '' 与 NULL 统一按 NULL（None）; 其余原样（如 'Z'）。"""
    if value is None:
        return None
    text = value.strip() if hasattr(value, 'strip') else value
    if text == u'':
        return None
    return value


def _key_of(record, key_fields):
    return tuple(record.get(field) for field in key_fields)


def dissolve_records(engine, records, key_fields):
    """按融合键 Dissolve, 并用同键组首条回填其余属性。

    融合前必须把融合键的 `''` 与 NULL 归一, 否则同属性面会被 Dissolve 分成两组
    （实测坑）。`normalize_ssbjlx` 做的正是这件事（`''` → None）。
    """
    for record in records:
        for field in key_fields:
            record[field] = normalize_ssbjlx(record.get(field))
    # Dissolve 只保留融合键; 其余属性在同一键组内一致, 取该组首条回填。
    first_by_key = {}
    for record in records:
        first_by_key.setdefault(_key_of(record, key_fields), record)
    merged = []
    for record in engine.dissolve(records, list(key_fields)):
        item = dict(first_by_key.get(_key_of(record, key_fields), {}))
        item.update(record)
        merged.append(item)
    return merged


def _extent_touch(first, second):
    if first is None or second is None:
        return False
    return (first[0] <= second[2] and second[0] <= first[2]
            and first[1] <= second[3] and second[1] <= first[3])


# ==========================================================================
# 碎面判据对外接口（R1–R6 / K1–K3）
# ==========================================================================
#
# 本段只做碎面判据落点，不改判据、不新增情形。
#
# ── 设计裁决（以实现为准） ──────────────────────────────────────────────
# 1. **`sanxian` 的判定权在本模块**（见模块 docstring）。
# 2. **人工决定的受理留痕与不受理在模块内实现**：
#    ① 碎面自身是三线却决定「并入」→ **受理**，`理由` 记 `缩小管控区`；
#    ② 「并入对象」是三线而自身不是 → **受理**，`理由` 记 `扩大管控区`。
#    管控层这两类都按 `标记=人工偏离` 留痕，`处置` 照人工答复，能不能写库看实际几何的
#    SC-19／SC-11b／SC-16，不在这里拒收。
#    地类层另有「`R6` 并出」「跨城镇开发边界」两类，同样受理并记 `人工偏离`
#    （类别分别为 `R6 并出`／`跨城镇开发边界`）。
#    ③ 「决定」列非法值（非空、又不是 `保留`／`并入`，如抄了 `处置` 列的「合并」）
#    才是**不受理**：`标记` 记 `人工决定不受理`、`处置` 按自动判定、`理由` 写明这条。
#    `overrideRejected` 只数这一支，一律从台账数（两个层都算）。
#    **`运行戳` 的比对不在本模块**——调用方校验完再传进来，模块不认戳。
# 3. **台账由构造保证全量**：`clean_pair` 一进入就给「所有 `area < 16`
#    的要素」各建一行，判定后回填；找不到合并目标的块也有行（`处置=保留`）。
# 4. **收敛一轮之内顺序生效**：判一块、改一块，`dissolve` 只在轮末
#    做一次，5 轮上限，超了抛 `SliverError`。
# 5. **两层的融合键不同**：地类层 `(GHDLMC, SSBJLX)`，管控层
#    `(GKBJLXDM, GKBJLXMC)`。混用会把三线并进地类。
# 6. **模块不修几何、不写文件**。`RepairGeometry` 由调用方做；
#    形状判定（等效宽度 < 0.2 m）**在归并之后**：可并的针状
#    面由 `R1`／`R2`／`R4`／`K2` 并掉, 并完仍存活的进 `review` 清单**交人工裁决**，
#    不再 `raise` 硬停。
#    被并掉的针状面在台账 `标记` 列留 `原为形状异常`, 规则码不变。
#    等效宽度用 `2·面积／周长`，周长用 `shared_length(几何, 同一几何)` 取（与自身
#    求线交即整圈边界，只用具名原语、不透出 `dim`）。**引擎实现须保证
#    `shared_length(g, g)` 返回 g 的周长**。
#    只有「等效宽度 < 0.2 m」半边落地；「长宽比 > 8」半边需要最小外接矩形，具名
#    原语给不出，本版未实现。
# 7. **P-2（基期图斑本身不成碎面）不在本模块判**：它只对完整基期层成立，本模块按
#    格切片，且夹具的基期层与规划层同几何、天然带小块。P-2 归调用方在完整
#    `JQDLTB` 上判。


def _text(value):
    """统一成 unicode；None → u''。"""
    if value is None:
        return u''
    if isinstance(value, _TEXT_TYPE):
        return value
    if isinstance(value, bytes):
        try:
            return value.decode('utf-8')
        except Exception:
            return value.decode('utf-8', 'replace')
    return _TEXT_TYPE(value)


def _field(record, name):
    return (record.get('fields') or {}).get(name)


def _key_text(record):
    return _text(record.get('key'))


def _copy_record(record):
    copy = {'key': record.get('key'), 'geometry': record.get('geometry'),
            'fields': dict(record.get('fields') or {})}
    # 身份／块号／保留资格随记录走: `_dissolve` 与 `_copy_record` 都是「把这条记录
    # 原样带到下一步」, 丢掉 `_keep` 就会把人工保留在下一轮重新判掉。
    for name in ('_block', '_block_id', '_identity', '_identities', '_keep',
                 '_row_geom', '_rows'):
        if record.get(name) is not None:
            copy[name] = record.get(name)
    return copy


def _area_of(engine, record):
    return engine.area(record.get('geometry'))


def _zflag(record):
    return _text(_field(record, 'SSBJLX')) == u'Z'


def _code_of(record):
    return _text(_field(record, 'GKBJLXDM'))


def _name_of(record, role):
    field = 'GHDLMC' if role == ROLE_LANDUSE else 'GKBJLXMC'
    return _text(_field(record, field))


def sanxian(record):
    """`GKBJLXDM ∈ {0202, 0102}` 即自身是三线（永农／红线）。"""
    return _code_of(record) in SANXIAN_CODES


def base(engine, geometry, jq_records):
    """基期地类：取面交面积最大者，返回 `(地类名, base_split)`。

    * 最大覆盖 < 0.9·自身面积 → `base_split=True`（跨基期界）；
    * 两个基期图斑面交面积并列最大 → 取 `JQDLBM` 字典序小者，同样记 `base_split`；
    * 与基期层完全不相交 → 返回 `(None, False)`，由调用方抛错停下。
    """
    total = engine.area(geometry)
    best = None
    best_area = -1.0
    best_code = u''
    tie = False
    for record in jq_records or []:
        cover = engine.intersect_area(geometry, record.get('geometry'))
        if cover <= 0:
            continue
        code = _text(_field(record, 'JQDLBM'))
        if best is None or cover > best_area + EPS:
            best = record
            best_area = cover
            best_code = code
            tie = False
        elif abs(cover - best_area) <= EPS:
            tie = True
            if not best_code or (code and code < best_code):
                best = record
                best_code = code
    if best is None or best_area <= EPS:
        return None, False
    split = bool(tie) or best_area < BASE_SPLIT_RATIO * total
    return _text(_field(best, 'JQDLMC')), split


def _adjacent(engine, record, records):
    """共边邻居（`shared > EPS`）：`[(record, 共边长度)]`。点接、线接不算。"""
    geometry = record.get('geometry')
    result = []
    for other in records:
        if other is record:
            continue
        length = engine.shared_length(geometry, other.get('geometry'))
        if length > EPS:
            result.append((other, length))
    return result


def _on_cun(engine, geometry, village):
    """与村界有正长度共边。`village` 必须是**界线**，不是面。"""
    if village is None:
        return False
    return engine.shared_length(geometry, village) > EPS


def _is_sliver(engine, record):
    """`area < SLIVER_MAX` 即碎面（恰好 16.0 不算; 与判定入口同一口径）。"""
    return _area_of(engine, record) < SLIVER_MAX


def _solid_neighbours(engine, neighbours):
    """候选池只收**整块**邻居——碎面不得作并入目标（两层同口径）。

    入参是 `_adjacent` 的 `[(record, 共边长度)]`（共边邻居的**全部**事实）。排除只
    发生在这里: `P-4`（有没有邻居）仍按全部共边邻居判, 池不因为排除而变宽——相邻
    仍然是共边判定, 只是碎面不进池。
    """
    return [(record, length) for record, length in neighbours
            if not _is_sliver(engine, record)]


def _deferred(markers):
    """「顺延」: 有邻居但邻居全是碎面 → 本轮无合法目标。

    `处置`（`ACTION_LABEL` 没有 `defer`）留空、`规则` 也留空: 它不是 `R3`／`R5`／
    `K3` 那种规则保留, 台帐与待审清单只记「本轮无整块邻居」。上层据此把它摆进待审
    清单并提示人; 下一轮外围块处置完之后再判。
    """
    return _finding('defer', u'', REASON_NO_BLOCK_NEIGHBOUR, DASH, None, 0.0,
                    list(markers or []) + [MARK_NO_BLOCK_NEIGHBOUR])


def _pick_target(candidates, role):
    """共边长度降序 → 类别名字典序 → 主键升序（确定性定序）。"""
    ordered = sorted(candidates,
                     key=lambda item: (-item[1], _name_of(item[0], role),
                                       _key_text(item[0])))
    return ordered[0][0], ordered[0][1]


def _perimeter(engine, geometry):
    """周长：与自身求线交即整圈边界（只用具名原语 `shared_length`）。"""
    return engine.shared_length(geometry, geometry)


def _equiv_width(engine, geometry, area):
    perimeter = _perimeter(engine, geometry)
    if perimeter <= EPS:
        return 0.0
    return 2.0 * area / perimeter


def _is_needle(engine, geometry, area):
    width = _equiv_width(engine, geometry, area)
    return width < NEEDLE_WIDTH, width


def _centroid_text(geometry):
    try:
        point = geometry.trueCentroid
        return u'%.2f / %.2f' % (float(point.X), float(point.Y))
    except Exception:
        return DASH


def _inside_any(engine, geometry, area, polygons):
    for polygon in polygons:
        if engine.intersect_area(geometry, polygon.get('geometry')) >= SELF_COVER * area:
            return True
    return False


def _sanxian_total_overlap(engine, geometry, polygons):
    """与三线并集的相交面积（永农／红线各自求和）。

    只用来判「> EPS」这一个是非量（`_landuse_sanxian_hint` 的两条分支都是与 `EPS`
    比大小）, 所以三线彼此重叠导致的重复计入不影响结论。两条面交原语都认: 合成引擎
    与 `PairEngine` 给 `intersect_area`, worker 的 `ArcpyW3Engine` 只有面交几何 + `area`
    （与 `_covered_by` 同一套兼容写法）。
    """
    if geometry is None:
        return 0.0
    total = 0.0
    intersect_area = getattr(engine, 'intersect_area', None)
    for polygon in polygons or []:
        other = polygon.get('geometry')
        if other is None:
            continue
        if intersect_area is not None:
            total += intersect_area(geometry, other)
        else:
            total += engine.area(engine.intersect(geometry, other))
    return total


def _landuse_sanxian_hint(engine, record, root, ctx):
    """「跨三线并入」提示（只提示、不拦截）：异类合并 + 碎面压线 + 目标三线位置。

    跨三线并入提示判据（三条同时成立才给标记）:

    * **A** 碎面与三线并集有正面积相交（整块落在三线内也算; 共边／共顶点为 0）;
    * **B** 目标 `root`（合并链末端）与三线并集相交面积 `<= EPS` → `cross_out`
      （并入三线外）; 否则 → `target_on_line`（目标自己压线）;
    * **C** 目标地类名与碎面地类名不同——同类合并不改地类, 不会产生 5109／5101。

    **失败降级是硬约束**: 任何几何求交异常一律返回 `None`, 绝不抛出、绝不改变
    `clean` 的退出码与写库结果。这里不改任何判据、不加 defer、不动 `required`。
    """
    try:
        polygons = ctx.get('sanxian_polygons')
        if not polygons or record is None or root is None:
            return None
        # 条件 C: 同类合并前后地类不变, 不打标。名称按去掉首尾空白后比——MDB 文本
        # 字段常有填充空格, 那属于编码形态而不是「不同地类」, 页面侧也是这么比的。
        own = _name_of(record, ROLE_LANDUSE).strip()
        other = _name_of(root, ROLE_LANDUSE).strip()
        if own == other:
            return None
        # 条件 A: 必须有正面积相交。
        if _sanxian_total_overlap(engine, record.get('geometry'), polygons) <= EPS:
            return None
        # 条件 B: 看默认并入目标落在三线的哪一侧。
        if _sanxian_total_overlap(engine, root.get('geometry'), polygons) <= EPS:
            return dict(SANXIAN_HINT_CROSS_OUT)
        return dict(SANXIAN_HINT_TARGET_ON_LINE)
    except Exception:                        # noqa: BLE001 - 提示一律降级为「无标记」
        return None


def _self_sanxian(engine, geometry, area, polygons):
    """「自身即三线」：`>= SELF_SANXIAN_RATIO·area` 落在任一三线多边形内。

    门槛与 `BASE_SPLIT_RATIO` 同口径（`< 0.9` 是跨界块, `>= 0.9` 才算「就是」）; 不能
    用 `SELF_COVER`（0.5）, 那会把跨三线界的块误判成自身三线而保留。
    """
    if geometry is None or area <= 0:
        return False
    for polygon in polygons or []:
        other = polygon.get('geometry')
        if other is None:
            continue
        if engine.intersect_area(geometry, other) >= SELF_SANXIAN_RATIO * area:
            return True
    return False


# --------------------------------------------------------------------------
# 判定（地类层 / 管控层）
# --------------------------------------------------------------------------
def _finding(action, rule, detail, why, target=None, shared=0.0, markers=None):
    return {'decision': (action, rule), 'target': target, 'shared': shared,
            'detail': detail, 'why': why, 'markers': list(markers or [])}


def _decide_landuse(engine, record, records, ctx):
    """判定顺序：R6 → R1 → R2 → R3 → R4 → R5（顺序不能换）。

    `< 1 m²` 是无条件义务（见模块 docstring 第 4 条）：候选池
    放开为**全部整块邻居**（允许跨 `Z`）, 唯一例外是自身即三线（`R6`）。`R3`／`R5`
    只对 `1 <= area < 16` 生效。

    **候选池只收整块邻居（见模块 docstring 第 5 条）**: 碎面不得作并入目标。于是
    `R2`／`R4`／`R5` 这一侧的池可能空着而邻居非空——那是「本轮无合法目标」, 顺延
    （`_deferred`）, 不是 `P-4`, 也不是任何一种保留。
    """
    area = _area_of(engine, record)
    if area >= SLIVER_MAX:
        return _finding('none', '', u'', u'')
    # 共边邻居的**全部**事实: `P-4`（有没有邻居）只认它。
    neighbours = _adjacent(engine, record, records)
    if not neighbours:
        raise SliverError(u'P-4：孤立图斑或图斑间存在缝隙（%s，面积 %.4f）'
                          % (_key_text(record), area))
    own_base, base_split = base(engine, record.get('geometry'), ctx['jq_records'])
    if not own_base:
        raise SliverError(u'基期层在碎面处无对应图斑（空洞）或基期版本不符：%s'
                          % _key_text(record))
    own_name = _name_of(record, ROLE_LANDUSE)
    markers = [MARK_BASE_SPLIT] if base_split else []

    # R6：< 1 m² 且自身即三线 → 保留（`< 1 m²` 唯一的例外; 形状判定豁免）
    if area < TINY:
        polygons = ctx.get('sanxian_polygons')
        if not polygons:
            markers = markers + [MARK_NO_SANXIAN]
        if _self_sanxian(engine, record.get('geometry'), area, polygons):
            return _finding('keep', 'R6',
                            u'自身即永久基本农田／生态保护红线，按情形⑥ 例外保留',
                            u'⑥', None, 0.0, markers + [MARK_SELF_SANXIAN])

    # 候选池：只收 `area >= SLIVER_MAX` 的邻居。`< 1 m²` 必并, 跨城镇开发
    # 边界也可并（允许跨 Z）; 其余只并同 `SSBJLX` 的邻居。
    solid = _solid_neighbours(engine, neighbours)
    pool = [(n, l) for n, l in solid if _zflag(n) == _zflag(record)]
    box = solid if area < TINY else pool
    cut = []
    for neighbour, length in box:
        their_base, _split = base(engine, neighbour.get('geometry'),
                                  ctx['jq_records'])
        if their_base and their_base == own_base and \
                _name_of(neighbour, ROLE_LANDUSE) != own_name:
            cut.append((neighbour, length))

    if cut:
        target, shared = _pick_target(cut, ROLE_LANDUSE)
        if _zflag(target) != _zflag(record):
            # 只可能发生在 `< 1 m²`（其它块的池已按 `zflag` 收窄）: 台账说明为何越池
            markers = markers + [MARK_CROSS_Z]
        return _finding(
            'merge', 'R1',
            u'与%s的分界两侧基期同为%s、规划不同 %s 规划改地类切出的边，并入%s'
            % (_name_of(target, ROLE_LANDUSE), own_base, ARROW,
               _name_of(target, ROLE_LANDUSE)),
            u'②', target, shared, markers)

    if area < TINY:
        if not box:
            # 有邻居、但邻居全是碎面: 不是 P-4, 本轮无合法目标（顺延）。
            return _deferred(markers)
        target, shared = _pick_target(box, ROLE_LANDUSE)
        if _zflag(target) != _zflag(record):
            markers = markers + [MARK_CROSS_Z]
        return _finding('merge', 'R2',
                        u'面积 %.4f m² < 1，就近并入%s'
                        % (area, _name_of(target, ROLE_LANDUSE)),
                        u'⑥', target, shared, markers)

    if _on_cun(engine, record.get('geometry'), ctx.get('cjdcq')):
        return _finding('keep', 'R3', u'贴村界，被规划范围边界裁出（情形④）',
                        u'④', None, 0.0, markers)

    if pool:
        target, shared = _pick_target(pool, ROLE_LANDUSE)
        return _finding('merge', 'R4',
                        u'就近并入共边最长的%s' % _name_of(target, ROLE_LANDUSE),
                        u'②', target, shared, markers)

    if solid:
        # 池空但有整块邻居: 全部跨城镇开发边界（`R5` 的既有兜底）。
        return _finding('keep', 'R5',
                        u'四周邻居全部跨城镇开发边界，无可合并对象；且不贴村界',
                        DASH, None, 0.0, markers)

    # 连一个整块邻居都没有: 本轮无合法目标（顺延）, 不记成 R5 那种规则保留。
    return _deferred(markers)


def _boundary_evidence(engine, record, neighbours, ctx):
    """管控层保留的命中依据，按定序返回 `[(情形, 说明)]`（可叠加、去重）。"""
    evidence = []

    def add(situation, description):
        item = (situation, description)
        if item not in evidence:
            evidence.append(item)

    for neighbour, _length in neighbours:
        if _code_of(neighbour) == u'0202':
            add(u'⑤', u'被永久基本农田边界裁出')
    for neighbour, _length in neighbours:
        if _code_of(neighbour) == u'0102':
            add(u'⑤', u'被生态保护红线边界裁出')
    if _on_cun(engine, record.get('geometry'), ctx.get('cjdcq')):
        add(u'④', u'贴村界，被规划范围边界裁出')
    for neighbour, _length in neighbours:
        if _code_of(neighbour) == u'0400':
            add(u'?', u'被城镇空间边界裁出，成因待核定')
    if not evidence:
        add(u'?', u'被其他管控边界裁出，需人工核定')
    return evidence


def _decide_boundary(engine, record, records, ctx):
    """判定顺序：K1 → K2 → K3（K1 优先于 K2，即便 < 1 m²）。

    **候选池只收整块邻居（见模块 docstring 第 5 条）**: `K2` 的「三线另一侧」不再
    包含碎面。于是 `< 1 m²` 的块可能出现「有邻居、但邻居全是碎面」——本轮无合法目标,
    顺延（`_deferred`）, 不并进 `K3` 那种规则保留, 也不 `raise`（`P-4` 只认真无邻居）。
    """
    area = _area_of(engine, record)
    if area >= SLIVER_MAX:
        return _finding('none', '', u'', u'')
    # 共边邻居的**全部**事实: `P-4`（有没有邻居）与 K3 的成因登记都只认它。
    neighbours = _adjacent(engine, record, records)
    if not neighbours:
        raise SliverError(u'P-4：孤立图斑或图斑间存在缝隙（%s，面积 %.4f）'
                          % (_key_text(record), area))
    solid = _solid_neighbours(engine, neighbours)
    other = [(n, l) for n, l in solid if not sanxian(n)]
    markers = []

    if sanxian(record):
        # `自身即三线` 与 `R6` 同义（法定必须保留）: 台账记这个记号, 供
        # `_needle_kept` 认「保留情形」并把该块挡在待裁决清单之外
        # （属于保留情形的不报错、不停下）。
        return _finding('keep', 'K1',
                        u'碎面自身即%s，并掉等于缩小管控区（情形⑤）'
                        % _name_of(record, ROLE_BOUNDARY), u'⑤', None, 0.0,
                        markers + [MARK_SELF_SANXIAN])

    if area < TINY and other:
        target, shared = _pick_target(other, ROLE_BOUNDARY)
        return _finding('reclass', 'K2',
                        u'面积 %.4f m² < 1，向三线另一侧并入%s（情形⑥）'
                        % (area, _name_of(target, ROLE_BOUNDARY)),
                        u'⑥', target, shared, [MARK_DEVIATION] + markers)

    if area < TINY and not solid:
        # 有邻居、但邻居全是碎面: 本轮无合法目标（顺延）。
        return _deferred(markers)

    if area < TINY:
        markers = markers + [MARK_TINY_UNMERGED]
    evidence = _boundary_evidence(engine, record, neighbours, ctx)
    detail = u'；'.join([item[1] for item in evidence])
    why = u';'.join([item[0] for item in evidence])
    detail = u'%s（情形%s）' % (detail, why)
    return _finding('keep', 'K3', detail, why, None, 0.0, markers)


def classify_pair(engine, layers, context):
    """不改数据的判定：`[(角色, record, (action, rule))]`。

    角色是 `'landuse'`／`'boundary'`（`layers` 的两个键），不是层名。
    `context` 至少要有 `jq_records`；`cjdcq` 缺失时贴村界判定恒为假。
    """
    context = context or {}
    jq_records = context.get('jq_records')
    if jq_records is None:
        raise SliverError(u'context 缺 jq_records：base() 无值，不能判碎面')
    ctx = {'jq_records': list(jq_records), 'cjdcq': context.get('cjdcq'),
           'sanxian_polygons': context.get('sanxian_polygons')}
    out = []
    for role in (ROLE_LANDUSE, ROLE_BOUNDARY):
        records = layers.get(role) or []
        decider = _decide_landuse if role == ROLE_LANDUSE else _decide_boundary
        for record in records:
            if _area_of(engine, record) >= SLIVER_MAX:
                continue
            finding = decider(engine, record, records, ctx)
            if finding['decision'][0] != 'none':
                out.append((role, record, finding['decision']))
    return out


# --------------------------------------------------------------------------
# 人工决定
# --------------------------------------------------------------------------
def _first(mapping, names):
    for name in names:
        if name in mapping and mapping[name] not in (None, u''):
            return mapping[name]
    return None


def _index_overrides(overrides):
    """`(角色, 块号) → {decision, target, target_identity, reason}`。

    按**块号**命中: 同一融合组的多条记录不再共享一条决定。模块不认运行戳、
    不认 `N##`——候选号在 py3 侧就换成了目标的实质身份（`目标身份`）, 这里只按身份
    找目标, 不按 BSM 或「组首条」猜。
    """
    index = {}
    for item in overrides or []:
        if not isinstance(item, dict):
            continue
        layer = _text(_first(item, (u'层', 'layer'))).upper()
        label = _text(_first(item, (u'块号', 'block')))
        decision = _text(_first(item, (u'决定', 'decision')))
        target = _text(_first(item, (u'目标身份', 'targetIdentity')))
        role = None
        if 'GKBJ' in layer:
            role = ROLE_BOUNDARY
        elif 'GHDLTB' in layer:
            role = ROLE_LANDUSE
        if role is None or not label:
            continue
        index[(role, label)] = {
            'decision': decision, 'target': target,
            'reason': _text(_first(item, (u'理由', 'reason')))}
    return index


def _find_by_identity(records, identity):
    """按实质身份在当前记录里找目标; 找到多个即歧义（退 2, 不猜）。"""
    if not identity:
        return None, 0
    hits = [record for record in records
            if identity in (record.get('_identities')
                            or ([record.get('_identity')]
                                if record.get('_identity') else []))]
    if len(hits) > 1:
        raise SliverError(u'指定目标在本轮记录里命中 %d 个部件: 身份不可唯一定位, '
                          u'停下报告' % len(hits))
    return (hits[0] if hits else None), len(hits)


def _landuse_deviation(engine, record, target, auto):
    """地类层人工并入的偏离类型; 不偏离返回 None。"""
    if auto[1] == u'R6':
        return DEVIATION_R6_OUT
    if _zflag(target) != _zflag(record) and \
            _area_of(engine, record) >= TINY:
        return DEVIATION_CROSS_Z
    return None


def _boundary_deviation(record, target):
    """管控层人工并入的偏离类型; 不偏离返回 None。

    只判「这次并入会不会改变管控区范围」: 源自身是三线→缩小, 目标属三线→扩大,
    源目标都属三线仍走第一条（缩小优先）。判据只有这一份: 执行端
    （`_apply_boundary_override`）与审批台的逐候选提示都调它, 两边不会各判一套。
    """
    if sanxian(record):
        return DEVIATION_SHRINK
    if sanxian(target):
        return DEVIATION_EXPAND
    return None


def _apply_landuse_override(engine, record, records, finding, override):
    """`保留`／`并入` 覆盖自动判定; 其余**非空**值走「人工决定不受理」。

    「决定」列非法（如把台账 `处置` 列的「合并」写进去）以前两边都不匹配、静默
    失效（不报错、不计数）; 现在与管控层同走不受理路径: `标记` 记 `人工决定不受
    理`、`理由` 写明原因, `处置` 仍按自动判定。**地类层不适用管控区
    约束**, 故理由里不写管控区那两句。

    两类自动判定本来会挡住的人工并入**照收**: `R6`（自身即三线）被并出、
    跨城镇开发边界并入。它们不改变「人说了算」, 只把结果记成 `人工偏离` 交人复核;
    真正的安全网是写库前的 SC-11b／16／19 硬检查, 不是这里拒收。
    """
    decision = override.get('decision') or u''
    auto = finding['decision']
    if decision == OVERRIDE_KEEP:
        finding['detail'] = (u'[人工决定] 人工要求保留；自动判定为「%s」'
                             % finding['detail'])
        finding['decision'] = ('keep', auto[1])
        finding['target'] = None
        finding['shared'] = 0.0
        finding['markers'].append(MARK_OVERRIDE)
        # 跨轮仍然有效: 后续轮次据此跳过自动重判, 不再按融合键找决定。
        record['_keep'] = True
        _mark_consumed(record, 'keep', None)
    elif decision == OVERRIDE_MERGE:
        target, _hits = _find_by_identity(records, override.get('target'))
        if target is None:
            finding['markers'].append(MARK_MISS)
            _mark_reask(record, 'TARGET_GONE',
                        u'人工指定的并入目标在本轮已找不到（已被并走或改类）')
            return finding
        if _is_sliver(engine, target):
            # 碎面不得作并入目标（与自动判定同一口径）。答复对上的对象按口径
            # 不能当目标——走既有「未命中／要重答」通道: 要求重答（上层据此退 4
            # 零写）, 本轮不合并, 也不改选别的候选顶上。
            finding['detail'] = (u'[人工决定] 指定的并入目标是碎面（面积 < 16 m²），'
                                 u'按口径不得作并入目标；自动判定为「%s」'
                                 % finding['detail'])
            finding['decision'] = ('defer', u'')
            finding['target'] = None
            finding['shared'] = 0.0
            finding['markers'].append(MARK_MISS)
            _mark_reask(record, 'TARGET_GONE',
                        u'人工指定的并入目标是碎面（面积 < 16 m²），按口径不得作'
                        u'并入目标；本轮不合并，也不改选其它目标')
            return finding
        finding['detail'] = (u'[人工决定] 人工要求并入%s；自动判定为「%s」'
                             % (_name_of(target, ROLE_LANDUSE),
                                finding['detail']))
        deviation = _landuse_deviation(engine, record, target, auto)
        if deviation:
            finding['detail'] = u'%s（警告：%s）' % (finding['detail'], deviation)
            finding['markers'].append(MARK_MANUAL_DEVIATION)
        finding['decision'] = ('merge', auto[1] or 'R4')
        finding['target'] = target
        finding['shared'] = engine.shared_length(record.get('geometry'),
                                                 target.get('geometry'))
        finding['markers'].append(MARK_OVERRIDE)
        _mark_consumed(record, 'merge', override.get('target'))
    elif decision:
        finding['detail'] = u'%s（%s：%s）' % (finding['detail'], MARK_REJECT,
                                              REJECT_UNKNOWN)
        finding['markers'].append(MARK_REJECT)
    return finding


def _apply_boundary_override(engine, record, records, finding, override):
    """人工并入一律受理, 改变管控区范围的记 `人工偏离`。

    「自身即三线并出」「并入对象是三线」两类都由写库前的 SC-19（原位置保护）与
    SC-16 兜底——`缩小管控区` 会不会把保护区搬走, 得看实际几何, 不是看哪条分支先
    命中。
    """
    decision = override.get('decision') or u''
    auto = finding['decision']

    if decision == OVERRIDE_KEEP:
        finding['detail'] = (u'[人工决定] 人工要求保留；自动判定为「%s」'
                             % finding['detail'])
        finding['decision'] = ('keep', auto[1])
        finding['target'] = None
        finding['shared'] = 0.0
        finding['markers'].append(MARK_OVERRIDE)
        record['_keep'] = True
        _mark_consumed(record, 'keep', None)
        return finding

    if decision != OVERRIDE_MERGE:
        # 「决定」列非法（非空、又不是 保留／并入）: 不再静默失效, 与拒收同路径——
        # 标记、理由、计数都留痕, 处置仍按自动判定。
        if decision:
            finding['detail'] = u'%s（%s：%s）' % (finding['detail'], MARK_REJECT,
                                                  REJECT_UNKNOWN)
            finding['markers'].append(MARK_REJECT)
        return finding

    target, _hits = _find_by_identity(records, override.get('target'))
    if target is None:
        finding['markers'].append(MARK_MISS)
        _mark_reask(record, 'TARGET_GONE',
                    u'人工指定的并入目标在本轮已找不到（已被并走或改类）')
        return finding
    if _is_sliver(engine, target):
        # 碎面不得作并入目标（两层同口径）。与地类层同一条既有「未命中」通道。
        finding['detail'] = (u'[人工决定] 指定的并入目标是碎面（面积 < 16 m²），'
                             u'按口径不得作并入目标；自动判定为「%s」'
                             % finding['detail'])
        finding['decision'] = ('defer', u'')
        finding['target'] = None
        finding['shared'] = 0.0
        finding['markers'].append(MARK_MISS)
        _mark_reask(record, 'TARGET_GONE',
                    u'人工指定的并入目标是碎面（面积 < 16 m²），按口径不得作并入'
                    u'目标；本轮不合并，也不改选其它目标')
        return finding

    deviation = _boundary_deviation(record, target)

    finding['detail'] = (u'[人工决定] 人工要求并入%s；自动判定为「%s」'
                         % (_name_of(target, ROLE_BOUNDARY), finding['detail']))
    if deviation:
        finding['detail'] = u'%s（警告：%s）' % (finding['detail'], deviation)
        finding['markers'].append(MARK_MANUAL_DEVIATION)
    finding['decision'] = ('reclass', auto[1] or 'K3')
    finding['target'] = target
    finding['shared'] = engine.shared_length(record.get('geometry'),
                                             target.get('geometry'))
    # 与 K2 自动并入同口径: 管控类别被人工改掉也带 `deviation_from_r07`。
    finding['markers'].append(MARK_DEVIATION)
    finding['markers'].append(MARK_OVERRIDE)
    _mark_consumed(record, 'merge', override.get('target'))
    return finding


def _mark_consumed(record, action, target_identity):
    """记一条「本块首次兑现」的消费: 动作与绑定目标身份。

    只记在记录上, 由 `_clean_landuse`／`_clean_boundary` 在**判定的那一刻**取走并
    编号轮次; 记录随后被融合, 但消费事实已经独立留在统计里, 不会跟着几何一起没。
    """
    record['_consumed'] = {u'动作': action, u'目标身份': target_identity or None}

def _mark_reask(record, code, detail):
    """记一条「要重问」: 答复指向的对象在这一轮已经不成立（退 4）。"""
    record['_reask'] = {u'code': code, u'detail': detail}


# --------------------------------------------------------------------------
# 台账
# --------------------------------------------------------------------------
def _new_row(engine, role, record, ctx, origins):
    area = _area_of(engine, record)
    if role == ROLE_LANDUSE:
        own_class = _name_of(record, ROLE_LANDUSE) or DASH
        own_category = DASH
        try:
            base_name, split = base(engine, record.get('geometry'),
                                    ctx['jq_records'])
        except SliverError:
            base_name, split = None, False
        base_name = base_name or DASH
        own_code = _text(_field(record, 'GHDLBM'))
    else:
        own_class = DASH
        own_category = _name_of(record, ROLE_BOUNDARY) or DASH
        base_name, split = DASH, False
        own_code = _code_of(record)

    row = {
        u'层': LAYER_OF_ROLE[role],
        u'主键': _key_text(record),
        u'块号': _text(record.get('_block_id')),
        u'面积_m2': round(area, 4),
        u'质心': _centroid_text(record.get('geometry')),
        u'自身地类': own_class,
        u'自身类别': own_category,
        u'基期地类': base_name,
        u'规则': u'',
        u'依据': u'',
        u'处置': u'',
        u'并入对象': DASH,
        u'变更': DASH,
        u'轮次': 1,
        u'标记': u'',
        u'理由': u'',
    }
    if split:
        row[u'基期地类'] = u'%s（跨基期界）' % base_name
    origins[id(row)] = {'code': own_code, 'name': own_class if role == ROLE_LANDUSE
                        else own_category, 'z': _text(_field(record, 'SSBJLX')),
                        'split': split}
    return row


def _missing_row(role, key):
    """块号在本轮阶段入口找不到的人工决定, 一行没有对应块的异常记录, 排在表末。

    按块号而不是主键: 人的答复对着的是 plan 里的 `B##`, 找不到就说明这份
    答复和这一轮不是同一套块——列里如实写块号, 不再拿主键去对号。
    """
    return {u'层': LAYER_OF_ROLE[role], u'主键': DASH, u'块号': key,
            u'面积_m2': DASH, u'质心': DASH, u'自身地类': DASH,
            u'自身类别': DASH, u'基期地类': DASH, u'规则': DASH,
            u'依据': DASH, u'处置': u'', u'并入对象': DASH, u'变更': DASH,
            u'轮次': DASH, u'标记': MARK_MISS,
            u'理由': u'人工决定的块号在本轮阶段入口找不到；停下报告'}


def _change_text(role, origin, new_record):
    if role == ROLE_LANDUSE:
        old_name = (origin or {}).get('name') or DASH
        new_name = _name_of(new_record, ROLE_LANDUSE) or DASH
        parts = [u'地类 %s%s%s' % (old_name, ARROW, new_name)]
        old_z = (origin or {}).get('z') or u''
        new_z = _text(_field(new_record, 'SSBJLX'))
        if old_z != new_z:
            parts.append(u'SSBJLX %s%s%s' % (old_z or u'空', ARROW, new_z or u'空'))
        return u'; '.join(parts)
    old_code = (origin or {}).get('code') or DASH
    new_code = _code_of(new_record) or DASH
    return u'类别 %s%s%s' % (old_code, ARROW, new_code)


def _fill_row(row, finding, merged_into, round_no, origins):
    """回填一行；**第一次判定为准**（一块一行，不按轮次重复出行）。"""
    if row.get(u'处置'):
        return
    role = ROLE_BOUNDARY if row.get(u'层') == LAYER_OF_ROLE[ROLE_BOUNDARY] \
        else ROLE_LANDUSE
    action, rule = finding['decision']
    origin = origins.get(id(row)) or {}
    row[u'规则'] = rule or u''
    row[u'依据'] = finding.get('why') or DASH
    row[u'处置'] = ACTION_LABEL.get(action, u'')
    row[u'轮次'] = round_no
    row[u'理由'] = finding.get('detail') or u''
    markers = []
    if origin.get('split'):
        markers.append(MARK_BASE_SPLIT)
    for marker in finding.get('markers') or []:
        if marker not in markers:
            markers.append(marker)
    row[u'标记'] = u';'.join(markers)
    if merged_into is not None and action in ('merge', 'reclass'):
        row[u'并入对象'] = u'%s %s 共边 %.3f' % (
            _key_text(merged_into), _name_of(merged_into, role),
            finding.get('shared') or 0.0)
        row[u'变更'] = _change_text(role, origin, merged_into)
    else:
        row[u'并入对象'] = DASH
        row[u'变更'] = DASH


def _fill_rows(record, finding, merged_into, round_no, origins):
    for row in record.get('_rows') or []:
        _fill_row(row, finding, merged_into, round_no, origins)


# --------------------------------------------------------------------------
# 动作与融合
# --------------------------------------------------------------------------
def _apply_merge(record, target, role):
    """MERGE／RECLASS：几何不动，只继承目标的类别字段。"""
    fields = record.setdefault('fields', {})
    their = target.get('fields') or {}
    if role == ROLE_LANDUSE:
        for name in ('GHDLBM', 'GHDLMC', 'SSBJLX'):
            fields[name] = their.get(name)
    else:
        for name in ('GKBJLXDM', 'GKBJLXMC'):
            fields[name] = their.get(name)


def _resolve(record, parent):
    seen = set()
    while id(record) in parent and id(record) not in seen:
        seen.add(id(record))
        record = parent[id(record)]
    return record


def coverage_limit(engine, block):
    """「完整覆盖」允许的差集面积上限: `max(EPS, 块周长 × COVERAGE_EDGE_TOLERANCE)`。

    精度项按周长折算——沿边偏 1e-4 m 时, 差集面积大致是「周长 × 偏差」, 所以同样
    的偏差在细长块上产生的面积差比在方块上大得多, 用绝对面积一刀切会两头不讨好。

    引擎没有 `perimeter` 原语时只用 `EPS`: 宁可判得更严, 也不拿猜的周长放宽。
    """
    perimeter = getattr(engine, 'perimeter', None)
    if perimeter is None:
        return EPS
    try:
        length = float(perimeter(block))
    except Exception:                               # noqa: BLE001
        return EPS
    if length <= 0:
        return EPS
    return max(EPS, length * COVERAGE_EDGE_TOLERANCE)


def _covered_by(engine, block, geometry):
    """原始块是否被最终部件**完整覆盖**。

    判据是差集面积, 不是质心落入、不是正面积相交、也不是最终部件更大。容差是
    `coverage_limit`: 绝对 `1e-6 m²` 加上「周长 × 1e-4 m」的坐标精度项, 后者是因为
    台账面积是四位小数, 拿台账的量化容差判断
    会把「几何没变、只是被截断」的块判成没盖住; 而只认绝对 1e-6, 会把「实际盖住、
    只是两边坐标不同源」的块判成没盖住。

    面交面积两条原语都认: `PairEngine` 给的是 `intersect_area`（它没有 `intersect`）,
    worker 自己的 `ArcpyW3Engine` 给的是面交几何 + `area`。判据只有一份, 不因为
    调用方手里是哪个引擎就换一种说法——实测漏掉这一点的后果是
    `AttributeError` 直接让 apply 退出 4, 而库、答复、几何其实都没问题。
    """
    if block is None or geometry is None:
        return False
    intersect_area = getattr(engine, 'intersect_area', None)
    if intersect_area is not None:
        cover = intersect_area(block, geometry)
    else:
        cover = engine.area(engine.intersect(block, geometry))
    gap = engine.area(block) - cover
    return gap <= coverage_limit(engine, block)


def _class_of(record, field):
    """记录上的类别值: 兼容扁平记录（字段在顶层）与 v6 记录（字段在 `fields` 里）。"""
    value = record.get(field)
    if value is None:
        value = _field(record, field)
    return _text(value)


def manual_keep_parts(engine, records, keeps, class_field):
    """人工保留块的兑现部件——判据只有这一份。

    `keeps` 每项 `{'块号', 'geometry', 'class'}`; `geometry` 是**阶段入口**的原始块
    区域, 不是融合后长出来的部件（拿最终部件跟自己比, 任何错误都会自证正确）。
    返回 `(covered, problems)`:

    * `covered` —— `{id(record): 块号}`: 该最终部件**完整覆盖**了某保留块的原始区域,
      且类别一致。`id()` 只在同一次判定的记录列表内有效; 调用方用它判「这一块是不是
      某个合法人工保留的兑现」（`SC-13` 的资格、`SC-09` 的跨轮跳过）。
    * `problems` —— 未兑现的每个块一条, code 与 `assert_execution` 一致
      （`EXEC_BLOCK_MISSING`／`EXEC_PART_NOT_UNIQUE`／`EXEC_CLASS_MISMATCH`）:
      同一件事不该有两套说法。

    覆盖一律按**差集面积**判（`_covered_by`）——质心落入、正面积相交、最终部件更大
    都不算。台账写「保留」在这里不提供任何资格: 进函数的只有有效集合与几何。
    """
    covered = {}
    problems = []
    for item in keeps or []:
        label = _text(item.get(u'块号'))
        block = item.get('geometry')
        want = _text(item.get('class'))
        if block is None:
            problems.append({'code': 'EXEC_BLOCK_MISSING', u'块号': label,
                             'detail': u'块 %s 的阶段入口几何没有留存, 无法断言'
                                       % label})
            continue
        parts = [record for record in records or []
                 if _covered_by(engine, block, record.get('geometry'))]
        if len(parts) != 1:
            problems.append({'code': 'EXEC_PART_NOT_UNIQUE', u'块号': label,
                             'detail': u'块 %s 的原区域被 %d 个最终部件覆盖（应为 1）'
                                       % (label, len(parts))})
            continue
        got = _class_of(parts[0], class_field)
        if want and got != want:
            problems.append({'code': 'EXEC_CLASS_MISMATCH', u'块号': label,
                             'detail': u'块 %s 要求保留为「%s」, 最终类别是「%s」'
                                       % (label, want, got)})
            continue
        covered[id(parts[0])] = label
    return covered, problems


def geometry_payload(engine, geometry):
    """几何的完整 payload（`blocks[].geometry`）; 引擎没有该原语时返回 None。

    与 `_geometry_material` 分工不同: 那个是**算身份**用的, 取不到就抛错（不拿面积／
    质心猜同一块）; 这里是为了让独立 verify 能在另一个进程里把同一块几何**还原**
    出来核保留兑现, 取不到只说明这份 plan 支撑不了那一步（调用方据此阻断, 不静默
    降级成看台账记号）。
    """
    if geometry is None:
        return None
    resolver = getattr(engine, 'payload', None)
    if resolver is None:
        return None
    return resolver(geometry)


def _block_geom(record):
    """该记录当前代表的**原始块**几何（历轮融合后是上一次的部件几何）。"""
    return record.get('_row_geom') if record.get('_row_geom') is not None \
        else record.get('geometry')


def _block_text(record):
    """决定对号用的**块号**。

    只认阶段入口固定的 `_block_id`。**不再退回主键**: 退回主键等于恢复「按 (层, 主键)
    命中」, 同键组会共享一条决定。没有块号的记录（多源融合出来的部件）就是
    没有可命中的决定, 由上层对账发现「未兑现」而不是在这里猜。
    """
    return _text(record.get('_block_id'))


IDENTITY_FIELDS = {
    ROLE_LANDUSE: ('GHDLBM', 'GHDLMC', 'SSBJLX'),
    ROLE_BOUNDARY: ('GKBJLXDM', 'GKBJLXMC'),
}


def _geometry_material(engine, geometry):
    """几何身份的**完整**表示: 有 `identity` 原语就用它, 否则不许猜。

    生产引擎（`ArcpyW3Engine`）用 `geometry_identity.geometry_digest`——边序、环与洞的
    嵌套、空间参考、原生曲线都保留。合成测试引擎若没有这个原语, 只有在几何本身可以
    稳定序列化时才能退回 `repr(sorted(...))`（单元格集合就是完整几何, 没有丢精度）;
    ArcPy 几何对象排序会直接抛错, 于是**生产环境不可能悄悄走这条退路**。
    """
    if geometry is None:
        return 'empty'
    resolver = getattr(engine, 'identity', None)
    if resolver is not None:
        return resolver(geometry)
    try:
        return 'sorted:%s' % repr(sorted(geometry))
    except TypeError:
        raise SliverError(
            u'几何引擎没有 identity() 原语, 该几何又不可稳定序列化: 取不到实质身份, '
            u'停下报告（不拿面积／质心猜同一块）')


def identity_of(engine, record, role):
    """实质身份 = 层 + 完整几何 + 业务属性的 SHA256。

    自动规则码、解释、推荐目标**不进身份**: 它们变化不使人工决定失效。
    """
    fields = record.get('fields') or {}
    material = {
        'layer': LAYER_OF_ROLE[role],
        'geometry': _geometry_material(engine, record.get('geometry')),
        'attributes': dict((name, normalize_ssbjlx(fields.get(name)))
                           for name in IDENTITY_FIELDS[role]),
    }
    text = json.dumps(material, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'))
    if not isinstance(text, bytes):
        text = text.encode('utf-8')
    return hashlib.sha256(text).hexdigest()


def _block_info(engine, record, role, label, records, reused):
    """一块的 plan 数据面（不含 `auto`／`required`, 那两项由调用方按判定结果补）。

    候选枚举与 `_decide_*` 的**同一个**口径: 只给整块邻居, 碎面不进候选。plan
    里出现的候选必须真能被并入——否则人按 plan 填的答复会在执行时被判「指定的目标
    是碎面」不受理。
    """
    area = _area_of(engine, record)
    ordered = sorted(_solid_neighbours(engine,
                                       _adjacent(engine, record, records)),
                     key=lambda item: (-item[1], _name_of(item[0], role),
                                       _key_text(item[0])))
    candidates = []
    for index, (neighbour, length) in enumerate(ordered, start=1):
        candidates.append({
            'id': sliver_plan.candidate_label(index),
            'block': neighbour.get('_block_id'),
            'key': _key_text(neighbour),
            'identity': neighbour.get('_identity'),
            'name': _name_of(neighbour, role),
            'shared': round(length, 3),
            'area': round(_area_of(engine, neighbour), 4),
            'sanxian': (u'是' if (role == ROLE_BOUNDARY and sanxian(neighbour))
                        else u'否'),
        })
    return {
        'id': label,
        'layer': LAYER_OF_ROLE[role],
        'key': _key_text(record),
        'identity': record.get('_identity'),
        # `blocks[].geometry`: 独立 verify 另进程核保留兑现要还原这块几何。
        # 只给**块**（< 16 m², 小）存 payload; 候选邻居可能整个村那么大, 仍只存摘要。
        'geometry': geometry_payload(engine, record.get('geometry')),
        'reused': bool(reused),
        'area': round(area, 4),
        'centroid': _centroid_text(record.get('geometry')),
        'own': _name_of(record, role) or DASH,
        'candidates': candidates,
    }


def _capture_entries(records, role, geometry_out, meta_out, identity_out):
    """记下阶段入口的原始几何与业务属性（写后断言要用它比）。

    断言的对象是「**原始块**的区域」, 不是融合后长出来的部件: 拿最终部件跟自己比,
    任何错误都会自证正确。所以这里存的是入口那一眼的几何对象引用（只读, 不参与判定）。
    """
    for record in records:
        identity = record.get('_identity')
        if not identity:
            continue
        geometry_out[identity] = record.get('geometry')
        meta_out[identity] = {'class': _name_of(record, role),
                              'code': _code_of(record)}
        label = _text(record.get('_block_id'))
        if label:
            identity_out[label] = identity


def _annotate_entries(engine, records, role, start):
    """给阶段入口记录标 `_block`／`_identity`／`_block_id`, 返回 `(块表, 下一个号)`。

    只有 `< SLIVER_MAX` 的记录是**待裁决块**（台账列的也是它们）, 故只给它们块号;
    更大的邻居只作为候选出现（`N##`）, 不占块号。

    稳定排序用 `(面积四位, 主键, 实质身份)`——不依赖游标偶然顺序; 同面积同主键时再以
    完整身份破同序（「同面积才以完整身份稳定破同序」）。
    """
    for record in records:
        record['_block'] = _key_text(record)
        record['_identity'] = identity_of(engine, record, role)
    targets = [record for record in records
               if _area_of(engine, record) < SLIVER_MAX]
    targets.sort(key=lambda record: (round(_area_of(engine, record), 4),
                                     _key_text(record),
                                     record.get('_identity') or u''))
    labels = sliver_plan.allocate_blocks(
        [{'identity': record.get('_identity')} for record in targets], start)
    for record, label in zip(targets, labels):
        record['_block_id'] = label
    info = [_block_info(engine, record, role, label, records, False)
            for record, label in zip(targets, labels)]
    next_start = max(start, sliver_plan.max_block_index(labels) + 1)
    return info, next_start


def entry_blocks(engine, layers, context=None):
    """阶段入口的块表与候选（**只读**, 不跑判定、不改调用方的记录）。

    与 `clean_pair` 内部用的是同一个 `_annotate_entries`, 所以测试拿它把「主键」翻成
    块号／候选号时, 翻出来的就是执行时真正会命中的那些号——不是另写一套编号。
    """
    context = context or {}
    start = int(context.get('blockIdStart') or 1)
    blocks = []
    for role in (ROLE_LANDUSE, ROLE_BOUNDARY):
        records = [_copy_record(record) for record in (layers.get(role) or [])]
        if not records:
            continue
        info, start = _annotate_entries(engine, records, role, start)
        blocks.extend(info)
    return {'blocks': blocks, 'nextStart': start}





def _dissolve(engine, records, key_fields):
    """按融合键 Dissolve；`''` 与 NULL 先归一（否则同属性面会被分成两组）。

    行（台账）**按原始块几何**挂到输出部件上: 不再把整组行发给
    组内每个部件——同键不同簇时那样会让每簇都挂着别人的行; 也不再靠「组首条」找
    决定。一个原始块只归一个部件, 前提是部件把该块完整覆盖。
    """
    groups = {}
    for record in records:
        fields = record.setdefault('fields', {})
        for name in key_fields:
            fields[name] = normalize_ssbjlx(fields.get(name))
        key = tuple(fields.get(name) for name in key_fields)
        bucket = groups.get(key)
        if bucket is None:
            bucket = groups[key] = []
        bucket.append(record)
    merged = []
    parts = []
    for item in engine.dissolve(records, list(key_fields)):
        fields = item.get('fields') or {}
        key = tuple(fields.get(name) for name in key_fields)
        geometry = item.get('geometry')
        if geometry is None or engine.is_empty(geometry):
            continue
        parts.append((key, item, fields, geometry))

    # 归属先算清再建记录: 每个**带行的原始块**必须被恰好一个部件完整覆盖。
    owners = {}
    for index, item in enumerate(parts):
        key, _raw, _fields, geometry = item
        for record in groups.get(key) or []:
            if not record.get('_rows'):
                continue
            if _covered_by(engine, _block_geom(record), geometry):
                owners.setdefault(id(record), []).append(index)
    for record in records:
        if not record.get('_rows'):
            continue
        hits = owners.get(id(record)) or []
        if len(hits) != 1:
            raise SliverError(
                u'融合后行归属错误（%s）：原始块被 %d 个部件覆盖，应为 1 个；'
                u'停下报告，不猜归属' % (_label_of(record), len(hits)))

    for index, item in enumerate(parts):
        key, raw, fields, geometry = item
        sources = [record for record in (groups.get(key) or [])
                   if owners.get(id(record)) == [index]]
        rows = []
        for record in sources:
            rows.extend(record.get('_rows') or [])
        blocks = [record.get('_block') for record in sources
                  if record.get('_block')]
        block_ids = [record.get('_block_id') for record in sources
                     if record.get('_block_id')]
        # 块号在**单一来源**时继承。多源部件优先继承「保留」那一支的块号: 一个保留块
        # 吸收邻居之后仍是一块, 待裁决清单与台账都要说是哪一块被批了; 让位给邻居的
        # 号会把人的答复挂到别人的块上。
        keep_ids = [record.get('_block_id') for record in sources
                    if record.get('_keep') and record.get('_block_id')]
        inherited = None
        if len(keep_ids) == 1:
            inherited = keep_ids[0]
        elif len(block_ids) == 1:
            inherited = block_ids[0]
        # 部件里**包含哪些原始块**的实质身份: 指定目标可能已经融进更大的部件, 按身份
        # 找到这个部件才是对的（A→B 后 B→C 的链语义）。找不到才算目标消失。
        identities = []
        for record in sources:
            identities.extend(record.get('_identities')
                              or ([record['_identity']]
                                  if record.get('_identity') else []))
        merged.append({'key': raw.get('key'), 'geometry': geometry,
                       'fields': dict(fields), '_rows': rows,
                       # 下一轮以本部件为「原始块」做归属; 保留资格随行一起过来。
                       '_row_geom': geometry,
                       '_keep': any(record.get('_keep') for record in sources),
                       '_block': blocks[0] if len(blocks) == 1 else None,
                       '_block_id': inherited,
                       '_identities': identities})
    return merged


# --------------------------------------------------------------------------
# 数据前提（P-1；P-4 在判定里随碎面抛）
# --------------------------------------------------------------------------
# 「基期图斑本身不成碎面」**不在这里判**：它只对完整基期层成立，而本模块按格
# 切片收数据，且夹具的基期层与规划层同几何、天然带小块；按 `area < 16`
# 一刀切会把正常情形判红。P-2 归调用方在完整 `JQDLTB` 上判。
def _check_premises(engine, land, boundary, ctx):
    yongnong = [r for r in boundary if _code_of(r) == u'0202']
    if not yongnong:
        return
    for record in land:
        area = _area_of(engine, record)
        if area <= 0:
            continue
        if _inside_any(engine, record.get('geometry'), area, yongnong) and \
                not _text(_field(record, 'GHDLBM')).startswith(CROPLAND_PREFIX):
            raise SliverError(
                u'P-1：永久基本农田内出现非耕地（%s，%s），停下报告'
                % (_key_text(record), _name_of(record, ROLE_LANDUSE)))
    for record in ctx['jq_records']:
        area = _area_of(engine, record)
        if area <= 0:
            continue
        if _inside_any(engine, record.get('geometry'), area, yongnong) and \
                not _text(_field(record, 'JQDLBM')).startswith(CROPLAND_PREFIX):
            raise SliverError(
                u'P-1：永久基本农田内基期地类非耕地（%s），停下报告'
                % _key_text(record))


# --------------------------------------------------------------------------
# 两层执行
# --------------------------------------------------------------------------
def check_premises(engine, land, boundary, context):
    """数据前提（P-1：永农内不得是非耕地）。

    修正链分两次调 `clean_pair`（先只给地类层, 重建 `GKBJ` 后再给管控层）, 地类层那
    一次拿不到 `boundary`——故由调用方在进来时用**旧 `GKBJ`** 单独判一次, 免得 P-1
    因为接线方式而静默失效。
    """
    context = context or {}
    ctx = {'jq_records': list(context.get('jq_records') or []),
           'cjdcq': context.get('cjdcq')}
    _check_premises(engine, land, boundary, ctx)


def _label_of(record):
    """报错用的定位串：优先用台账行里记的原始主键（`dissolve` 后 key 只剩融合键）。"""
    for row in record.get('_rows') or []:
        key = _text(row.get(u'主键'))
        if key:
            return key
    return _key_text(record)


def _row_kept(row):
    """单条台账行是否**本身就具备保留资格**（行内部分）。

    `R6`／`K1` 是规则给出的合法自动保留, 带 `人工决定` 的是人批过的保留; 其余
    （`R3`／`R5`／`K3` 这种「规则只能保留」的）只是**自动判定**, 不等于人表过态。
    """
    if _text(row.get(u'处置')) != u'保留':
        return False
    if _text(row.get(u'规则')) in (u'R6', u'K1'):
        return True
    return MARK_OVERRIDE in _text(row.get(u'标记'))


def _needle_kept(record):
    """归并后仍存活的针状面是否**已获豁免**（四条同时满足）。

    取代原来的 `_self_sanxian_kept`（只认 `R6`／`K1`）。只看那两类的时候, 人工批了
    「保留」的针状块下一轮仍进待裁决清单——人答一次返回退出码 4、再答还是 4, HITL
    永远收不了口。现在:

    * 保留行集合非空（空集合不能因 `all([])` 放行）;
    * 每条保留行都是 `R6`／`K1` 合法自动保留, 或带 `人工决定` 的有效人工保留;
    * 整个部件里没有 `人工决定不受理`／`人工决定未命中` 的行（那些行的处置还按自动
      判定, 不能拿它们冒充答复）;
    * 合并行不提供资格（只看 `处置=保留` 的行）。

    **这不是放宽硬检查**: 豁免的只是「还要不要再问人」, 原区域与类别仍由
    写后断言与 SC-19／11b／16 核对, SC-13b 的质心回退也不当兑现证据。
    """
    rows = record.get('_rows') or []
    kept = [row for row in rows if _text(row.get(u'处置')) == u'保留']
    if not kept:
        return False
    for row in rows:
        markers = _text(row.get(u'标记'))
        if MARK_REJECT in markers or MARK_MISS in markers:
            return False
    return all(_row_kept(row) for row in kept)


def _pending_row(record):
    """这一部件里**仍缺保留表态**的那一行; 全都表过态（或没有保留行）时退回第一行。

    待裁决清单记的是「还差谁表态」, 与台账的「块号跟保留块走」不是一回事。
    混合部件（已批保留块吸收了同键未批块）里两行挂在同一处, 清单若照台账取号, 会
    点名**已经答过**的那块: 人照着清单再答一遍, 那一行早就有标记, 清单一条不动;
    真正该答的那块又没有任何地方提示——HITL 只能靠猜才能推进。
    """
    rows = record.get('_rows') or []
    for row in rows:
        if _text(row.get(u'处置')) != u'保留':
            continue
        if not _row_kept(row):
            return row
    return _first_row(record)


def _mixed_note(record, row):
    """混合部件的补充说明: 本部件里哪几块已经批过、本条点的是哪块。

    不写这一句, 人看到「待裁决」而库里已有自己批过的块, 会以为工具没认那份答复。
    """
    rows = record.get('_rows') or []
    approved = [_text(item.get(u'块号')) or _text(item.get(u'主键'))
                for item in rows if _row_kept(item)]
    own = _text(row.get(u'块号')) or _text(row.get(u'主键'))
    if not approved or own in approved:
        return u''
    return u'本部件含已批保留块 %s；本块 %s 尚未表态' % (u'、'.join(approved), own)


def _first_row(record):
    """该记录（`dissolve` 之后）挂的第一条有判定的台账行；没有判定行返回 None。"""
    rows = record.get('_rows') or []
    for row in rows:
        if _text(row.get(u'规则')):
            return row
    return rows[0] if rows else None


def _record_identity(record):
    """记录当前可绑定的实质身份: 单一来源用自己的, 多源部件取确定性的一个。

    多源部件（保留块吸收了邻居）仍代表那一块面, 决定绑到它身上是对的——执行时按
    `_identities` 成员判定就能找到这个部件（链语义）。
    """
    identity = record.get('_identity')
    if identity:
        return identity
    identities = record.get('_identities') or []
    return sorted(identities)[0] if identities else None


def _candidate_list(engine, record, role, records):
    """共边候选：**归并后**的共边邻居, 共边长度降序 → 名称 → 主键（确定性定序）。

    管控层候选多带一个 `三线` 标记（`GKBJLXDM ∈ {0202, 0102}`）: 建议动作要用它
    排除「并入三线」这种会扩大管控区范围的建议（人仍可决定并入, 受理并留痕）。

    `身份` 是决定文件 `并入对象` 最终绑定到的东西（`N##` → 身份 → 执行时找到那个
    部件）; `主键` 只是给人读的定位串。

    **候选与自动判定同一口径**: 只列整块邻居, 碎面不进候选——清单上给出的
    候选必须真能被并入, 否则人照着填的答复会被判「目标是碎面」不受理。
    """
    ordered = sorted(_solid_neighbours(engine,
                                       _adjacent(engine, record, records)),
                     key=lambda item: (-item[1], _name_of(item[0], role),
                                       _key_text(item[0])))
    out = []
    for neighbour, length in ordered:
        item = {u'主键': _label_of(neighbour),
                u'共边': round(length, 3),
                u'名称': _name_of(neighbour, role),
                u'身份': _record_identity(neighbour),
                u'块号': _text(neighbour.get('_block_id'))}
        if role == ROLE_BOUNDARY:
            item[u'三线'] = u'是' if sanxian(neighbour) else u'否'
        out.append(item)
    return out


def _deferred_rows(record):
    """该部件的台账行里有没有「顺延」行（本轮无整块邻居）。"""
    for row in record.get('_rows') or []:
        if MARK_NO_BLOCK_NEIGHBOUR in _text(row.get(u'标记')):
            return True
    return False


def _review_item(engine, record, role, ctx, records, area, width):
    """一块待裁决碎面的明细（层／主键／尺寸／自动判定／候选／建议依据）。

    `块号`／`主键` 取的是**仍缺表态**的那行（`_pending_row`）, 不是台账的首行: 混合
    部件里首行往往是已经答过的保留块, 照它出清单, 人按清单答一遍不收敛。
    """
    geometry = record.get('geometry')
    row = _pending_row(record)
    rule = _text(row.get(u'规则')) if row else u''
    action = _text(row.get(u'处置')) if row else u''
    if role == ROLE_LANDUSE:
        self_sanxian = _self_sanxian(engine, geometry, area, ctx.get('sanxian_polygons'))
    else:
        self_sanxian = sanxian(record)
    candidates = _candidate_list(engine, record, role, records)
    if _deferred_rows(record):
        # 顺延: 说明必须写清「本轮无整块邻居、外围处置后下一轮再判」, 不能借用
        # 「规则只能保留」那句——它不是保留, 只是还没到能判的时候。
        note = REASON_NO_BLOCK_NEIGHBOUR
    else:
        note = REVIEW_WHY.get(rule, DEFAULT_REVIEW_WHY)
    mixed = _mixed_note(record, row) if row else u''
    return {
        u'类型': u'待裁决',
        u'层': LAYER_OF_ROLE[role],
        u'主键': (_text(row.get(u'主键')) if row else u'') or _label_of(record),
        u'块号': (_text(row.get(u'块号')) if row else u'') or
                _text(record.get('_block_id')),
        u'面积': round(area, 4),
        u'质心': _centroid_text(geometry),
        u'等效宽度': round(width, 4),
        u'规则码': rule,
        u'处置': action,
        u'依据': (_text(row.get(u'依据')) if row else u''),
        u'贴村界': u'是' if _on_cun(engine, geometry, ctx.get('cjdcq')) else u'否',
        u'自身即三线': u'是' if self_sanxian else u'否',
        u'候选': candidates,
        u'共边最长候选': dict(candidates[0]) if candidates else None,
        u'说明': (note + u'；' + mixed) if mixed else note,
        u'理由': (_text(row.get(u'理由')) if row else u''),
    }


def _collect_needles(engine, records, role, ctx):
    """**归并之后**仍存活的待审对象 → 待人工裁决清单。

    现行口径: 形状异常不再
    硬停, 改为**一次报全**、交人裁决。所以本函数**收集并返回列表**, 不再 `raise`。
    判据（`SLIVER_MAX_AREA`／`TINY`／`NEEDLE_WIDTH`）一个字没动, 动的只是"判到之后
    怎么办"。**真错误仍抛 `SliverError`**（`P-4` 孤立／缝隙、基期空洞、5 轮不收敛
    在判定阶段就抛了, 走不到这里），那些不进清单。

    进清单的有两档（都不许静默）:

    * **形状异常**（等效宽度 < `NEEDLE_WIDTH`）: 归并后仍存活的（`R3`／`R5`／`K3`
      保留）说明 `RepairGeometry` 没修掉、也没有合法的消除手段; `R6`（地类层）与
      `K1`（管控层）保留的「自身即三线」块**继续豁免**（法定必须保留的保留情形
      不改报错停下, 不交人裁决）。
    * **顺延块**（`MARK_NO_BLOCK_NEIGHBOUR`）: 共边邻居全是碎面, 本轮没有合法
      并入目标。它不一定针状, 但同样必须让人看见——本轮不合并, 下一轮再判。

    候选一律取**归并后**的邻居——就是本函数拿到的 `records` 里的共边者, 不回头用
    归并前的层（那层的 `BSM` 已经因为 `dissolve` 平移了）。
    """
    review = []
    for record in records:
        area = _area_of(engine, record)
        if area <= 0 or area >= SLIVER_MAX:
            continue
        if _needle_kept(record):
            # 已获豁免: 顺延块被人批了保留的, 也在这里收口——否则人答
            # 一次还是退 4、再答还是 4, HITL 永远收不了口。
            continue
        needle, width = _is_needle(engine, record.get('geometry'), area)
        if needle or _deferred_rows(record):
            review.append(_review_item(engine, record, role, ctx, records,
                                       area, width))
    return review


def _clean_landuse(engine, records, ctx, overrides, origins):
    stats = {'rounds': 0, 'consumption': [], 'reask': [], 'sanxianHints': {}}
    round_no = 0
    while True:
        round_no += 1
        if round_no > MAX_ROUNDS:
            raise SliverError(u'碎面归并未收敛：%d 轮后仍有可合并碎面，停下报告'
                              % MAX_ROUNDS)
        pending = []
        for record in records:
            if record.get('_keep'):
                # 人工保留跨轮有效: 部件里有已验证的人工保留行, 就不再自动
                # 重判、也不作为合并源; 它仍可当别人的合并目标（允许吸收邻居）。
                continue
            area = _area_of(engine, record)
            if area < SLIVER_MAX:
                pending.append((area, _key_text(record), record))
        pending.sort(key=lambda item: (item[0], item[1]))

        parent = {}
        absorbed = {}
        merged = False
        for area, _key, record in pending:
            if id(record) in parent:
                continue
            finding = _decide_landuse(engine, record, records, ctx)
            # 跨三线并入提示（现行口径）: 它描述的是**规则默认
            # 建议**, 所以在人工改判（`_apply_landuse_override`）**之前**按自动判定算
            # ——改判后仍保留这一条, 页面据此提人看「规则本来会怎么并」; 若放在改判
            # 之后, 文案就会变成「规则默认并入…」而规则其实判的是保留, 或跟着人工目标
            # 变, 与标记的语义不符。只在本轮建议为合并时算, 失败一律降级为无标记。
            # 每块只记一次: 第 1 轮是阶段入口的原样几何, 后续轮次的部件可能已经长大。
            block_label = _block_text(record)
            if block_label and block_label not in stats['sanxianHints'] and \
                    finding['decision'][0] == 'merge' and \
                    finding['target'] is not None:
                hint = _landuse_sanxian_hint(engine, record,
                                             _resolve(finding['target'], parent), ctx)
                if hint is not None:
                    stats['sanxianHints'][block_label] = hint
            override = overrides.get((ROLE_LANDUSE, block_label))
            if override is not None:
                finding = _apply_landuse_override(engine, record, records,
                                                  finding, override)
            _take_consumption(record, ROLE_LANDUSE, round_no, stats)
            target = finding['target']
            if finding['decision'][0] == 'merge' and target is not None:
                # 形状判定后移后, 被并掉的针状面仍要在台账留痕（规则码不动）;
                # `R6` 保留的自身三线块形状判定豁免, 不记 `原为形状异常`。
                needle, _width = _is_needle(engine, record.get('geometry'), area)
                if needle and finding['decision'][1] != u'R6' and \
                        MARK_NEEDLE not in finding['markers']:
                    finding['markers'].append(MARK_NEEDLE)
                root = _resolve(target, parent)
                _apply_merge(record, root, ROLE_LANDUSE)
                absorbed[id(record)] = record
                parent[id(record)] = root
                merged = True
                _fill_rows(record, finding, root, round_no, origins)
            else:
                _fill_rows(record, finding, None, round_no, origins)

        if not merged:
            break
        # 轮末把最终归属补到整条合并链上（互指时不留旧键）
        for record in absorbed.values():
            root = _resolve(record, parent)
            if root is not record:
                _apply_merge(record, root, ROLE_LANDUSE)
        records = _dissolve(engine, records, LANDUSE_DISSOLVE_KEYS)

    stats['rounds'] = round_no
    return records, stats


def _clean_boundary(engine, records, ctx, overrides, origins):
    """一次性，不循环；判一块改一块。"""
    stats = {'reclass': 0, 'kept': 0, 'consumption': [], 'reask': []}
    pending = []
    for record in records:
        area = _area_of(engine, record)
        if area < SLIVER_MAX:
            pending.append((area, _key_text(record), record))
    pending.sort(key=lambda item: (item[0], item[1]))

    for area, _key, record in pending:
        finding = _decide_boundary(engine, record, records, ctx)
        override = overrides.get((ROLE_BOUNDARY, _block_text(record)))
        if override is not None:
            finding = _apply_boundary_override(engine, record, records,
                                               finding, override)
        _take_consumption(record, ROLE_BOUNDARY, 1, stats)
        if finding['decision'][0] == 'reclass' and finding['target'] is not None:
            needle, _width = _is_needle(engine, record.get('geometry'), area)
            # 这一支只可能是 `K2`——自身即三线的 `K1` 走的是保留分支。与注释／口径
            # 同口径地拿 `K1` 比（与 `_collect_needles` 里 `R6`／`K1` 豁免一致）。
            if needle and finding['decision'][1] != u'K1' and \
                    MARK_NEEDLE not in finding['markers']:
                finding['markers'].append(MARK_NEEDLE)
            _apply_merge(record, finding['target'], ROLE_BOUNDARY)
            stats['reclass'] += 1
        elif finding['decision'][0] == 'defer':
            # 顺延（有邻居、但邻居全是碎面）: 既没合并也没保留, 不能记进
            # `kept`——否则「管控层保留 N 条」会把这一轮还没判的块算成已保留,
            # 与台账里 `处置` 留空自相矛盾。它只进待人工裁决清单。
            stats['deferred'] = stats.get('deferred', 0) + 1
        else:
            stats['kept'] += 1
        _fill_rows(record, finding, finding['target']
                   if finding['decision'][0] == 'reclass' else None, 1, origins)
    return records, stats


def _take_consumption(record, role, round_no, stats):
    """把记录上「刚刚首次兑现」的消费与「要重问」摘进统计。

    消费事实必须独立于记录保留下来: 记录随后会被融合、几何会长大, 而「这一块被批过
    并且真的按批的做了」是给 `decided == applied` 对账用的事实, 不能跟着几何一起没。
    每块只记一次——`_consumed` 只在本块第一次判定时挂上, 之后 `_keep` 直接跳过。
    """
    consumed = record.pop('_consumed', None)
    if consumed is not None:
        stats.setdefault('consumption', []).append({
            u'块号': _text(record.get('_block_id')),
            u'层': LAYER_OF_ROLE[role],
            u'动作': consumed.get(u'动作'),
            u'目标身份': consumed.get(u'目标身份'),
            u'轮次': round_no,
        })
    reask = record.pop('_reask', None)
    if reask is not None:
        stats.setdefault('reask', []).append({
            u'块号': _text(record.get('_block_id')),
            u'层': LAYER_OF_ROLE[role],
            u'code': reask.get(u'code'),
            u'detail': reask.get(u'detail'),
        })


def dissolve_by_key(engine, records, key_fields):
    """按融合键融合并保留台账挂载（`_rows`）。

    调用方重建 `GKBJ` 之后要用同一步把同键相邻的片合上, 台账行挂在片上的
    事实不能因为融合丢掉。
    """
    return _dissolve(engine, records, key_fields)


EXCEPTION_KIND_KEEP = u'保留'
EXCEPTION_KIND_DEVIATION = u'偏离'


def exception_registry(ledger, text_of, area_of):
    """台账 → 例外登记表行——**判据只有这一份**。

    `text_of(row, 列名)` 与 `area_of(row)` 由调用方提供: py3 直接读 dict（值可能
    是 `None`）, py2 的 worker 走 `ledger_value` + `to_unicode`。两边的列名与数值
    表示不同, 但「取哪些行、哪一列放什么」不能各写一遍——写两遍就会分叉: 一边给
    `处置=保留` 记「保留」, 另一边把偏离漏掉, 人在登记表里就看不到那条决定改了
    管控区。

    口径:
    * `标记` 含 `人工偏离` → 类别 `偏离`, **优先**于保留判定——一条决定既是保留
      又跨了 Z 时, 人要先看到「它动了管控区范围」;
    * 否则 `处置=保留` → 类别 `保留`。
    * 缺失文本统一空串; 原值本来就是 `—` 的**原样保留**, 不抹成空串——`—` 是
      「规则／依据确实没有」的写法, 和「这一格没填」不是一回事。
    """
    rows = []
    for row in ledger or []:
        if MARK_MANUAL_DEVIATION in text_of(row, u'标记'):
            kind = EXCEPTION_KIND_DEVIATION
        elif text_of(row, u'处置') == OVERRIDE_KEEP:
            kind = EXCEPTION_KIND_KEEP
        else:
            continue
        rows.append({
            'layer': text_of(row, u'层'),
            'bsm': text_of(row, u'主键'),
            'area': area_of(row),
            'centroid': text_of(row, u'质心'),
            'rule': text_of(row, u'规则'),
            'case': text_of(row, u'依据'),
            'kind': kind,
            'advice': text_of(row, u'理由'),
        })
    return rows


def clean_pair(engine, layers, context, overrides):
    """v6 主入口：`(layers_out, ledger, stats)`。

    执行顺序：地类层判→融合→收形状异常 → 管控层判→融合→收形状异常。
    形状判定只判**归并后仍存活**的 `< 16 m²` 记录（见模块
    docstring 第 3 条），判到的进 `stats['review']` 交人工裁决，不再硬停；
    本模块不认识 R07，也不负责 `GKBJ` 重建（均在调用方完成）。
    **必须先完成基期回填再调本函数**，否则 `R1` 的基期侧是错的。

    `layers` 里缺哪一层就跳过哪一层——修正链接线是「地类层跑完 → 重建 `GKBJ` →
    管控层跑」，所以会分两次调用（先只给 `landuse`，再只给 `boundary`），`overrides`
    也按层分开传（否则另半层的决定会被误判成「未命中」）。

    `stats['review']` 是**待人工裁决清单**：归并后仍存活的
    针状碎面一块一项（层／主键／面积／质心／等效宽度／规则码／处置／依据／贴村界／
    自身即三线／候选及共边长度／共边最长候选／说明）, 无待裁决时为空列表。其余键与
    台账结构保持原样（下游在用）。

    台账列（`—` 表示空）：层／主键／**块号**／面积_m2／质心／自身地类／
    自身类别／基期地类／规则／依据／处置／并入对象／变更／轮次／标记／理由。

    `stats` 里另有三个给审批闭环用的键（都不是判据）: `blocks`（阶段入口的块与候选,
    plan 的数据面）、`consumption`（每块首次兑现的消费事实）、`reask`（答复所指对象
    已不成立, 要人重答）。`overrides` 按**块号**命中, 目标按**实质身份**绑定。
    """
    context = context or {}
    jq_records = context.get('jq_records')
    if jq_records is None:
        raise SliverError(u'context 缺 jq_records：base() 无值，不能判碎面')
    ctx = {'jq_records': list(jq_records), 'cjdcq': context.get('cjdcq'),
           'sanxian_polygons': context.get('sanxian_polygons')}

    land = [_copy_record(r) for r in (layers.get(ROLE_LANDUSE) or [])]
    boundary = [_copy_record(r) for r in (layers.get(ROLE_BOUNDARY) or [])]
    # 块号在入口固定: 之后 `dissolve` 会重排主键, 人工决定要靠块号兑现,
    # 不能靠「融合组首条」的主键——那正是跨轮丢决定的根因。两个层共用一套号:
    # 地类在前、管控在后, 管控从地类用完的号之后续编。
    start = int(context.get('blockIdStart') or 1)
    blocks = []
    entry_geometry = {}
    entry_meta = {}
    entry_identity = {}
    for role, records in ((ROLE_LANDUSE, land), (ROLE_BOUNDARY, boundary)):
        if not records:
            continue
        info, start = _annotate_entries(engine, records, role, start)
        blocks.extend(info)
        _capture_entries(records, role, entry_geometry, entry_meta, entry_identity)

    overrides_index = _index_overrides(overrides)
    origins = {}
    ledger = []
    # 台账由构造保证全量：先进来就把每一块 < 16 的建行，判定后回填
    for role, records in ((ROLE_LANDUSE, land), (ROLE_BOUNDARY, boundary)):
        for record in records:
            if _area_of(engine, record) >= SLIVER_MAX:
                continue
            row = _new_row(engine, role, record, ctx, origins)
            record.setdefault('_rows', []).append(row)
            ledger.append(row)

    _check_premises(engine, land, boundary, ctx)

    entry_keys = {ROLE_LANDUSE: set([_text(r.get('_block_id')) for r in land
                                     if r.get('_block_id')]),
                  ROLE_BOUNDARY: set([_text(r.get('_block_id')) for r in boundary
                                      if r.get('_block_id')])}

    land_stats = {'rounds': 0, 'consumption': [], 'reask': []}
    boundary_stats = {'reclass': 0, 'kept': 0, 'deferred': 0,
                      'consumption': [], 'reask': []}
    review = []
    if land:
        land, land_stats = _clean_landuse(engine, land, ctx, overrides_index,
                                          origins)
        land = _dissolve(engine, land, LANDUSE_DISSOLVE_KEYS)
        # 形状判定在归并之后：可并的针状面已被并掉,
        # 并完仍存活的收集成待裁决清单（HITL）, 不再硬停。
        review.extend(_collect_needles(engine, land, ROLE_LANDUSE, ctx))
    if boundary:
        boundary, boundary_stats = _clean_boundary(engine, boundary, ctx,
                                                   overrides_index, origins)
        boundary = _dissolve(engine, boundary, BOUNDARY_DISSOLVE_KEYS)
        review.extend(_collect_needles(engine, boundary, ROLE_BOUNDARY, ctx))

    # 「答复的块号在本轮阶段入口找不到」：没有对应块, 另起一行排在表末（不静默）。
    # 这不是格式问题, 是这一份答复对着的块已经不存在了——上层据此退 4 请人重答。
    unmatched = []
    for role, label in sorted(overrides_index.keys()):
        if label not in entry_keys.get(role, ()):
            ledger.append(_missing_row(role, label))
            unmatched.append({'块号': label, '层': LAYER_OF_ROLE[role],
                              'code': 'DECISION_UNMATCHED',
                              'detail': u'答复的块号不在本轮阶段入口里（plan 与输入'
                                        u'已不是同一套块）'})

    missing = 0
    rejected = 0
    merged_rows = 0
    kept_rows = 0
    land_label = LAYER_OF_ROLE[ROLE_LANDUSE]
    for row in ledger:
        markers = _text(row.get(u'标记'))
        if MARK_MISS in markers:
            missing += 1
        # 不受理的行两个层都可能出现（「决定」列非法值）: 一律从
        # 台账数——按行计既不会像逐次判定那样在多轮里重复算, 也把地类层算进来。
        if MARK_REJECT in markers:
            rejected += 1
        if row.get(u'层') != land_label:
            continue
        action = _text(row.get(u'处置'))
        if u'合并' in action:
            merged_rows += 1
        elif action == u'保留':
            kept_rows += 1
    consumption = list(land_stats.get('consumption') or []) + \
        list(boundary_stats.get('consumption') or [])
    reask = list(land_stats.get('reask') or []) + \
        list(boundary_stats.get('reask') or []) + unmatched
    # 跨三线提示挂到**阶段入口的块 dict 上**（现行口径）: 下面重建
    # `stats` 时 `blocks` 是同一个列表, 挂在这里不会丢; 管控层的块一律 `None`。
    hints = land_stats.get('sanxianHints') or {}
    for block in blocks:
        block['sanxianHint'] = hints.get(_text(block.get('id'))) or None
    stats = {
        'ruleVersion': 'v6',
        'ledgerRows': len(ledger),
        'rounds': land_stats['rounds'],
        'merged': merged_rows,
        'kept': kept_rows,
        'reclass': boundary_stats['reclass'],
        'boundaryKept': boundary_stats['kept'],
        # 顺延（有邻居、但邻居全是碎面）: 不并、不保留, 只进 `review`。单列一项,
        # 免得它被 `boundaryKept` 吞掉后没人看得见。
        'boundaryDeferred': boundary_stats.get('deferred') or 0,
        'deviationFromR07': boundary_stats['reclass'],
        'overrideRejected': rejected,
        'overrideMissing': missing,
        # 待人工裁决清单: 空列表 = 本轮没有要问人的块。
        'review': review,
        # 每块首次兑现的消费事实, 与「要重问」的原因（退 4 通道）。
        'consumption': consumption,
        'reask': reask,
        # 阶段入口的块与候选（plan 的数据面; 不改判据）。
        'blocks': blocks,
        'nextBlockStart': start,
        # 阶段入口的原始几何／属性／块号→身份映射（写后断言拿它做基准）。
        'entryGeometry': entry_geometry,
        'entryMeta': entry_meta,
        'entryIdentity': entry_identity,
    }
    return {'landuse': land, 'boundary': boundary}, ledger, stats
