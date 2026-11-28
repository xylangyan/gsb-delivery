# coding=utf-8
"""供货站整包入仓流程的端到端回归测试。

包格式（解析规则只存在于本测试模块，库本身保持原样）：

    package    = "[" station "|" entries "]"
    entries    = entry (";" entry)*
    entry      = group / definition / reading
    group      = "{" entries "}"
    definition = alias "=" rhs
    rhs        = alias / device
    reading    = target "/" number
    target     = alias / device
    alias      = "@" name

两个采集入口各跑一遍同样的语义核对：

* :class:`~parsimonious.grammar.Grammar` 读 UTF-8 解码后的文本，节点区间是
  原件上的半开字节区间（多字节站名会让字符位置与字节位置错开）。
* :class:`~parsimonious.grammar.TokenGrammar` 读独立词法器切出的 token，
  每个 token 自带原件字节区间，区间语义与文本入口完全一致。

两个入口都实际调用 parse 并由 NodeVisitor 访问节点；期望结果在测试侧独立
计算，两个入口即使给出同样的错误答案，断言一样会失败。失败信息会带出原包
和被改的那处定义。
"""
from itertools import product
from unittest import TestCase

from parsimonious import Grammar, NodeVisitor, TokenGrammar
from parsimonious.exceptions import IncompleteParseError
from parsimonious.utils import Token

PACK_GRAMMAR = r'''
    package    = "[" station "|" entries "]"
    station    = ~r"[^\[\]|;{}]+"
    entries    = entry (";" entry)*
    entry      = group / definition / reading
    group      = "{" entries "}"
    definition = alias "=" rhs
    rhs        = alias / device
    reading    = target "/" number
    target     = alias / device
    alias      = "@" name
    name       = ~"[a-z]+"
    device     = digit+
    digit      = ~"[0-9]" / pct
    pct        = "%" ~"[0-9A-Fa-f]{2}"
    number     = ~"[0-9]+"
'''

TOKEN_GRAMMAR = r'''
    package    = "LBRACK" "STATION" "PIPE" entries "RBRACK"
    entries    = entry ("SEMI" entry)*
    entry      = group / definition / reading
    group      = "LBRACE" entries "RBRACE"
    definition = alias "EQ" rhs
    rhs        = alias / device
    reading    = target "SLASH" number
    target     = alias / device
    alias      = "AT" "NAME"
    device     = ("DIGIT" / "ESC")+
    number     = "DIGIT"+
'''

SPECIAL_TYPES = {
    '[': 'LBRACK', ']': 'RBRACK', '|': 'PIPE', ';': 'SEMI',
    '{': 'LBRACE', '}': 'RBRACE', '@': 'AT', '=': 'EQ', '/': 'SLASH',
}


# ---------------------------------------------------------------------------
# 词法器：把原件切成 TokenGrammar 需要的 token，并给每个 token 记下半开字节区间
# ---------------------------------------------------------------------------

class LexToken(Token):
    """带原件字节区间 [bs, be) 与原文片段的词法 token。"""

    __slots__ = ('bs', 'be', 'text')

    def __init__(self, type, bs, be, text):
        super().__init__(type)
        self.bs = bs
        self.be = be
        self.text = text


def tokenize(pack_text):
    """按包语法把文本切成 token，字节区间全部落在 UTF-8 原件上。"""
    data = pack_text.encode('utf-8')
    tokens = []
    i = 0
    length = len(pack_text)
    while i < length:
        ch = pack_text[i]
        bs = len(pack_text[:i].encode('utf-8'))
        # 站名固定位于 '[' 与 '|' 之间，内容可能含小写字母，整体切成一个
        # STATION token，避免与别名的 NAME 混淆。
        if tokens and tokens[-1].type == 'LBRACK':
            j = pack_text.index('|', i)
            be = len(pack_text[:j].encode('utf-8'))
            tokens.append(LexToken('STATION', bs, be,
                                   data[bs:be].decode('utf-8')))
            i = j
            continue
        if ch in SPECIAL_TYPES:
            tokens.append(LexToken(SPECIAL_TYPES[ch], bs, bs + 1, ch))
            i += 1
        elif ch == '%':
            tokens.append(LexToken('ESC', bs, bs + 3,
                                   data[bs:bs + 3].decode('ascii')))
            i += 3
        elif ch.isascii() and ch.islower():
            j = i + 1
            while (j < length and pack_text[j].isascii()
                   and pack_text[j].islower()):
                j += 1
            be = len(pack_text[:j].encode('utf-8'))
            tokens.append(LexToken('NAME', bs, be,
                                   data[bs:be].decode('ascii')))
            i = j
        elif ch.isdigit():
            tokens.append(LexToken('DIGIT', bs, bs + 1, ch))
            i += 1
        else:
            # 包外的尾内容（如更正单场景的 '!'）：逐字符切成语法里不存在的
            # token 类型，使 TokenGrammar 停在闭括号处报未读完，而不是误认站名。
            tokens.append(LexToken(ch, bs, bs + len(ch.encode('utf-8')), ch))
            i += 1
    return tokens, data


# ---------------------------------------------------------------------------
# 解析后的中性记录（区间一律是原件上的半开字节区间）
# ---------------------------------------------------------------------------

class DefRec:
    """一条 `@名=右值` 定义。"""

    def __init__(self, name, rhs_is_alias, rhs_text, rhs_span, name_span):
        self.name = name
        self.rhs_is_alias = rhs_is_alias
        self.rhs_text = rhs_text
        self.rhs_span = rhs_span
        self.name_span = name_span
        self.group_depth = None


class ReadRec:
    """一条 `目标/读数` 读数。

    name 仅在目标是别名时使用（裸名字，用于查定义）；write_text 保留原件上
    的完整写法（如 ``@x``、``1%32``），用于冲突报告。
    """

    def __init__(self, target_is_alias, name, write_text, target_span, value):
        self.target_is_alias = target_is_alias
        self.name = name
        self.write_text = write_text
        self.target_span = target_span
        self.value = value
        self.group_depth = None


class Refuse(Exception):
    """整包拒收。``kind`` 是首个错误类型，``detail`` 是可逐件核对的原因。"""

    def __init__(self, kind, detail):
        super().__init__(kind)
        self.kind = kind
        self.detail = detail


def decode_device(device_text):
    """把设备写法还原成保留前导零的十进制字符串，处理 `%HH` 转义。"""
    out = []
    i = 0
    while i < len(device_text):
        if device_text[i] == '%':
            out.append(chr(int(device_text[i + 1:i + 3], 16)))
            i += 3
        else:
            out.append(device_text[i])
            i += 1
    return ''.join(out)


def byte_offsets(data, pack_text):
    """每个字符位置对应的原件字节偏移，末尾补上整包长度。"""
    offsets = [0]
    for ch in pack_text:
        offsets.append(offsets[-1] + len(ch.encode('utf-8')))
    assert offsets[-1] == len(data)
    return offsets


# ---------------------------------------------------------------------------
# 两个入口各自的 NodeVisitor：实际解析并访问节点，输出同构的中性记录
# ---------------------------------------------------------------------------

class TextPackVisitor(NodeVisitor):
    """Grammar（UTF-8 文本）入口，字符区间转成原件字节区间。"""

    grammar = Grammar(PACK_GRAMMAR)

    def __init__(self, data, offsets):
        self.data = data
        self.offsets = offsets

    def _span(self, node):
        return self.offsets[node.start], self.offsets[node.end]

    def visit_package(self, node, children):
        _lbr, station_span, _pipe, entries, _rbr = children
        return station_span, entries

    def visit_station(self, node, children):
        return self._span(node)

    def visit_entries(self, node, children):
        first, rest = children
        out = [first]
        for _semi, entry in rest:
            out.append(entry)
        return out

    def visit_entry(self, node, children):
        return children[0]

    def visit_group(self, node, children):
        _lb, entries, _rb = children
        return ('group', entries)

    def visit_definition(self, node, children):
        _is_alias, name, name_span = children[0]
        rhs_is_alias, rhs_text, rhs_span = children[2]
        return DefRec(name, rhs_is_alias, rhs_text, rhs_span, name_span)

    def visit_rhs(self, node, children):
        return children[0]

    def visit_reading(self, node, children):
        target_is_alias, target_text, target_span = children[0]
        number_node = children[2]
        if target_is_alias:
            record = ReadRec(True, target_text, '@' + target_text,
                             target_span, int(number_node.text))
        else:
            record = ReadRec(False, None, target_text, target_span,
                             int(number_node.text))
        return record

    def visit_target(self, node, children):
        return children[0]

    def visit_alias(self, node, children):
        _at, name_node = children
        return True, name_node.text, self._span(node)

    def visit_name(self, node, children):
        return node

    def visit_device(self, node, children):
        return False, node.text, self._span(node)

    def visit_number(self, node, children):
        return node

    def generic_visit(self, node, visited_children):
        return visited_children or node


def _first_leaf(node):
    while node.children:
        node = node.children[0]
    return node


def _leaves(node):
    if not node.children:
        return [node]
    out = []
    for child in node.children:
        out.extend(_leaves(child))
    return out


def _leaf_token(node):
    return _first_leaf(node).full_text[_first_leaf(node).start]


class TokenPackVisitor(NodeVisitor):
    """TokenGrammar（预切分 token）入口，区间取自词法器记录的字节位置。"""

    grammar = TokenGrammar(TOKEN_GRAMMAR)

    def visit_package(self, node, children):
        station_tok = _leaf_token(children[1])
        entries = children[3]
        return (station_tok.bs, station_tok.be), entries

    def visit_entries(self, node, children):
        first, rest = children
        out = [first]
        for _semi, entry in rest:
            out.append(entry)
        return out

    def visit_entry(self, node, children):
        return children[0]

    def visit_group(self, node, children):
        _lb, entries, _rb = children
        return ('group', entries)

    def visit_definition(self, node, children):
        _is_alias, name, name_span = children[0]
        rhs_is_alias, rhs_text, rhs_span = children[2]
        return DefRec(name, rhs_is_alias, rhs_text, rhs_span, name_span)

    def visit_rhs(self, node, children):
        return children[0]

    def visit_reading(self, node, children):
        target_is_alias, target_text, target_span = children[0]
        number_node = children[2]
        value = int(''.join(t.full_text[t.start].text
                            for t in _leaves(number_node)))
        if target_is_alias:
            return ReadRec(True, target_text, '@' + target_text,
                           target_span, value)
        return ReadRec(False, None, target_text, target_span, value)

    def visit_target(self, node, children):
        return children[0]

    def visit_alias(self, node, children):
        at_tok = _leaf_token(children[0])
        name_tok = _leaf_token(children[1])
        return True, name_tok.text, (at_tok.bs, name_tok.be)

    def visit_device(self, node, children):
        tokens = [leaf.full_text[leaf.start] for leaf in _leaves(node)]
        text = ''.join(tok.text for tok in tokens)
        return False, text, (tokens[0].bs, tokens[-1].be)

    def visit_number(self, node, children):
        return node

    def generic_visit(self, node, visited_children):
        return visited_children or node


# ---------------------------------------------------------------------------
# 语义层：别名作用域、追定义、环检测、跨组判重与入仓
# ---------------------------------------------------------------------------

def flatten_entries(entries, depth=0):
    """按原件顺序展平嵌套组，给每条记录标上所在组深度。"""
    flat = []
    for item in entries:
        if isinstance(item, tuple) and item[0] == 'group':
            flat.extend(flatten_entries(item[1], depth + 1))
        else:
            item.group_depth = depth
            flat.append(item)
    return flat


def build_scopes(flat):
    """按组深度归集定义；同层重名立即拒收。"""
    max_depth = max((r.group_depth for r in flat), default=0)
    scopes = [[] for _ in range(max_depth + 1)]
    for record in flat:
        if isinstance(record, DefRec):
            scopes[record.group_depth].append(record)
    for depth, defs in enumerate(scopes):
        names = [d.name for d in defs]
        if len(set(names)) != len(names):
            duplicate = next(n for n in names if names.count(n) > 1)
            raise Refuse('duplicate_alias',
                         {'name': duplicate, 'depth': depth})
    return scopes


def nearest_def(scopes, name, depth):
    """从读数所在组向外找最近的别名定义；找不到返回 None。"""
    for current in range(depth, -1, -1):
        for definition in scopes[current]:
            if definition.name == name:
                return definition
    return None


def resolve(reading, scopes):
    """追定义直到落设备号。

    每追到一条定义，就从那条定义所在组解释它右边的名字。返回
    (设备号, 目标写法区间, 走过的定义右值区间列表)。查不到或成环时拒收，
    带上出错引用和已走过的定义右值范围。
    """
    if not reading.target_is_alias:
        return decode_device(reading.write_text), reading.target_span, []

    name = reading.name
    depth = reading.group_depth
    chain = []
    seen = set()
    while True:
        definition = nearest_def(scopes, name, depth)
        if definition is None:
            raise Refuse('unresolved', {
                'reference': name,
                'reference_span': reading.target_span,
                'walked_rhs': list(chain),
            })
        chain.append(definition.rhs_span)
        key = (definition.name, definition.group_depth)
        if key in seen:
            raise Refuse('cycle', {
                'reference': name,
                'reference_span': reading.target_span,
                'walked_rhs': list(chain),
            })
        seen.add(key)
        if not definition.rhs_is_alias:
            return decode_device(definition.rhs_text), reading.target_span, chain
        name = definition.rhs_text
        depth = definition.group_depth


def admit(flat):
    """按原件顺序处理读数，跨组按解出的设备号判重，返回 (入仓行, 追踪)。"""
    scopes = build_scopes(flat)
    rows = []
    traces = []
    seen = {}
    for reading in (r for r in flat if isinstance(r, ReadRec)):
        device, target_span, chain = resolve(reading, scopes)
        traces.append({
            'write': reading.write_text,
            'span': target_span,
            'device': device,
            'value': reading.value,
            'rhs': list(chain),
        })
        if device in seen:
            first = seen[device]
            if first['value'] != reading.value:
                raise Refuse('conflict', {
                    'device': device,
                    'first_write': first['write'],
                    'first_span': first['span'],
                    'first_rhs': first['rhs'],
                    'second_write': reading.write_text,
                    'second_span': target_span,
                    'second_rhs': list(chain),
                })
            continue
        seen[device] = {
            'value': reading.value,
            'write': reading.write_text,
            'span': target_span,
            'rhs': list(chain),
        }
        rows.append((device, reading.value))
    return rows, traces


def _refuse_trailing_text(offsets, preview):
    bracket_start = offsets[preview.end - 1]
    return Refuse('trailing', {
        'bracket_span': (bracket_start, bracket_start + 1),
    })


def run_text_entry(pack_text, data, offsets):
    """文本入口：实际解析、访问节点，并完成入仓或拒收判定。"""
    try:
        tree = TextPackVisitor.grammar.parse(pack_text)
    except IncompleteParseError:
        preview = TextPackVisitor.grammar.match(pack_text)
        raise _refuse_trailing_text(offsets, preview)
    station_span, entries = TextPackVisitor(data, offsets).visit(tree)
    flat = flatten_entries(entries)
    rows, traces = admit(flat)
    return station_span, rows, traces


def run_token_entry(tokens):
    """token 入口：实际解析、访问节点，并完成入仓或拒收判定。"""
    grammar = TokenPackVisitor.grammar
    try:
        tree = grammar.parse(tokens)
    except IncompleteParseError:
        preview = grammar.match(tokens)
        bracket_tok = preview.full_text[preview.end - 1]
        raise Refuse('trailing', {
            'bracket_span': (bracket_tok.bs, bracket_tok.be),
        })
    station_span, entries = TokenPackVisitor().visit(tree)
    flat = flatten_entries(entries)
    rows, traces = admit(flat)
    return station_span, rows, traces


def process_pack(pack_text):
    """两个入口都实际跑一遍，返回原件字节和各自的结局。"""
    tokens, data = tokenize(pack_text)
    offsets = byte_offsets(data, pack_text)
    outcomes = []
    # 顺序固定：先是 Grammar 文本入口，再是 TokenGrammar token 入口。
    runners = (lambda: run_text_entry(pack_text, data, offsets),
               lambda: run_token_entry(tokens))
    for runner in runners:
        try:
            outcomes.append(('ok', runner()))
        except Refuse as exc:
            outcomes.append(('refused', exc))
    return data, outcomes


# ---------------------------------------------------------------------------
# 可重复的原件 / 更正单生成器
# ---------------------------------------------------------------------------

def make_pack(station, writing, *, shadow, decl_before, duplicate, tail):
    """生成六维组合所需的原件。

    * writing：外层 ``@n`` 的设备写法，``12`` 原写或 ``1%32`` 转义。
    * shadow：内层同名定义 ``@n=13`` 遮蔽外层；否则用不重名的 ``@m=13``。
    * decl_before：定义放在首个引用之前还是之后。
    * duplicate：``same`` 追加同值读数，``diff`` 追加异值读数。
    * tail：完整包后是否加 ``!``。
    """
    outer_defs = '@x=@n;@n=' + writing
    dup_reading = '@x/' + ('9' if duplicate == 'diff' else '7')
    read_part = '@x/7;' + dup_reading
    outer = (outer_defs + ';' + read_part) if decl_before else (
        read_part + ';' + outer_defs)
    # 遮蔽时内层读数 @x/7 仍走外层链落设备 12（同值保留），@n/8 走内层
    # @n=13；不遮蔽时改用不重名的 @m，验证两条作用域路径。
    inner = '@n=13;@x/7;@n/8' if shadow else '@m=13;@m/8'
    pack = '[' + station + '|' + outer + ';{' + inner + '}]'
    return pack + '!' if tail else pack


def make_corrections(pack_text, writing, inner_writing='13'):
    """从同一原件分别制作只改一处定义的两份更正。

    内层更正把内层定义的设备写法（``13`` 或转义形式如 ``1%33``）改成
    ``14``；外层更正把外层 ``@n`` 的写法改成 ``14``。返回
    (标签, 新包, 被改定义在原件上的字节区间)。
    """
    data = pack_text.encode('utf-8')
    offsets = byte_offsets(data, pack_text)

    inner_anchor = pack_text.index('{')
    inner_pos = pack_text.index(inner_writing, inner_anchor)
    inner_span = (offsets[inner_pos], offsets[inner_pos + len(inner_writing)])
    inner_pack = (pack_text[:inner_pos] + '14'
                  + pack_text[inner_pos + len(inner_writing):])

    outer_anchor = pack_text.index('@n=')
    outer_pos = pack_text.index(writing, outer_anchor)
    outer_span = (offsets[outer_pos], offsets[outer_pos + len(writing)])
    outer_pack = (pack_text[:outer_pos] + '14'
                  + pack_text[outer_pos + len(writing):])

    return [('inner', inner_pack, inner_span),
            ('outer', outer_pack, outer_span)]


def byte_span_of(pack_text, fragment, occurrence=0):
    """测试侧独立计算：第 occurrence 个 fragment 在原件上的半开字节区间。"""
    data = pack_text.encode('utf-8')
    offsets = byte_offsets(data, pack_text)
    pos = -1
    for _ in range(occurrence + 1):
        pos = pack_text.index(fragment, pos + 1)
    return offsets[pos], offsets[pos + len(fragment)]


def _iter_spans(value):
    """递归取出结构里所有 (int, int) 半开字节区间。"""
    if (isinstance(value, tuple) and len(value) == 2
            and all(isinstance(part, int) for part in value)):
        yield value
    elif isinstance(value, dict):
        for part in value.values():
            yield from _iter_spans(part)
    elif isinstance(value, (list, tuple)):
        for part in value:
            yield from _iter_spans(part)


def assert_ranges_live_in_data(testcase, data, value, context):
    """每个区间都必须落在原件内且非空，采购才能据此找回字节。"""
    for lo, hi in _iter_spans(value):
        testcase.assertTrue(
            0 <= lo < hi <= len(data),
            '区间越界 %r（原件长度 %d）\n%s' % ((lo, hi), len(data), context))
        testcase.assertTrue(data[lo:hi],
                            '区间在原件上取到空字节：%r\n%s' % ((lo, hi), context))


def assert_entries_agree(testcase, outcomes, context):
    """两个入口必须给出同构答案；一起错也照样失败。"""
    text_outcome, token_outcome = outcomes
    testcase.assertEqual(text_outcome[0], token_outcome[0], context)
    if text_outcome[0] == 'ok':
        testcase.assertEqual(text_outcome[1], token_outcome[1], context)
    else:
        testcase.assertEqual(text_outcome[1].kind, token_outcome[1].kind,
                             context)
        testcase.assertEqual(text_outcome[1].detail, token_outcome[1].detail,
                             context)


# ---------------------------------------------------------------------------
# 题目给定的核心样例
# ---------------------------------------------------------------------------

class WorkedExampleTests(TestCase):
    ORIGINAL = ('[北站|@x/7;@x=@n;@n=1%32;'
                '{@x/7;@n=1%33;@n/8;12/8}]')

    def _assert_refused(self, pack_text, kind, expected_detail):
        data, outcomes = process_pack(pack_text)
        self.assertEqual(len(outcomes), 2)
        assert_entries_agree(self, outcomes, '原包=%r' % (pack_text,))
        assert_ranges_live_in_data(self, data, expected_detail,
                                   '原包=%r' % (pack_text,))
        for index, (status, result) in enumerate(outcomes):
            entry = 'Grammar' if index == 0 else 'TokenGrammar'
            self.assertEqual(status, 'refused',
                             '%s 应拒收却入仓；原包=%r' % (entry, pack_text))
            self.assertEqual(result.kind, kind,
                             '%s 首个错误类型不符；原包=%r' % (entry, pack_text))
            for key, value in expected_detail.items():
                self.assertEqual(
                    result.detail.get(key), value,
                    '%s 字段 %s 不符：%r\n原包=%r' % (
                        entry, key, result.detail, pack_text))
        return data

    def _assert_admitted(self, pack_text, expected_station_span, expected_rows):
        data, outcomes = process_pack(pack_text)
        assert_entries_agree(self, outcomes, '原包=%r' % (pack_text,))
        assert_ranges_live_in_data(self, data, [expected_station_span],
                                   '原包=%r' % (pack_text,))
        for index, (status, result) in enumerate(outcomes):
            entry = 'Grammar' if index == 0 else 'TokenGrammar'
            self.assertEqual(status, 'ok',
                             '%s 应入仓却拒收：%r；原包=%r' % (
                                 entry,
                                 getattr(result, 'detail', result),
                                 pack_text))
            station_span, rows, _traces = result
            self.assertEqual(station_span, expected_station_span,
                             '%s 站名区间不符；原包=%r' % (entry, pack_text))
            self.assertEqual(rows, expected_rows,
                             '%s 保留行顺序不符；原包=%r' % (entry, pack_text))
        return data

    def test_original_conflict_ranges(self):
        data = self._assert_refused(self.ORIGINAL, 'conflict', {
            'first_span': (8, 10),
            'second_span': (46, 48),
            'first_rhs': [(16, 18), (22, 26)],
            'second_rhs': [],
            'first_write': '@x',
            'second_write': '12',
        })
        # 区间必须能在原件上找回对应字节。
        self.assertEqual(data[8:10], '@x'.encode('utf-8'))
        self.assertEqual(data[46:48], b'12')
        self.assertEqual(data[16:18], '@n'.encode('utf-8'))
        self.assertEqual(data[22:26], b'1%32')

    def test_inner_correction_shifts_only_later_ranges(self):
        label, corrected, changed_span = make_corrections(
            self.ORIGINAL, '1%32', inner_writing='1%33')[0]
        self.assertEqual(label, 'inner')
        self.assertEqual(
            self.ORIGINAL.encode('utf-8')[changed_span[0]:changed_span[1]],
            b'1%33')
        self._assert_refused(corrected, 'conflict', {
            'first_span': (8, 10),
            'second_span': (44, 46),
            'first_rhs': [(16, 18), (22, 26)],
        })

    def test_outer_correction_admits_in_order(self):
        label, corrected, changed_span = make_corrections(
            self.ORIGINAL, '1%32', inner_writing='1%33')[1]
        self.assertEqual(label, 'outer')
        self.assertEqual(
            self.ORIGINAL.encode('utf-8')[changed_span[0]:changed_span[1]],
            b'1%32')
        self._assert_admitted(corrected, (1, 7),
                              [('14', 7), ('13', 8), ('12', 8)])

    def test_trailing_content_preview_finds_bracket_but_rejects_pack(self):
        tailed = self.ORIGINAL + '!'
        data, outcomes = process_pack(tailed)
        assert_entries_agree(self, outcomes, '原包=%r' % (tailed,))
        for index, (status, result) in enumerate(outcomes):
            entry = 'Grammar' if index == 0 else 'TokenGrammar'
            self.assertEqual(status, 'refused', entry)
            self.assertEqual(result.kind, 'trailing', entry)
            self.assertNotEqual(result.kind, 'conflict')
            lo, hi = result.detail['bracket_span']
            self.assertEqual(data[lo:hi], b']')
            self.assertEqual(hi, len(data) - 1)
            assert_ranges_live_in_data(self, data, result.detail,
                                       '原包=%r' % (tailed,))


# ---------------------------------------------------------------------------
# 六维组合：原件与两份更正都要实际跑到
# ---------------------------------------------------------------------------

class MatrixRegressionTests(TestCase):
    STATIONS = ('北站', 'north')          # 多字节 / 一字节站名
    WRITINGS = ('12', '1%32')             # 原写 / 转义数字
    SHADOWS = (True, False)               # 内层有 / 没有同名定义
    ORDERS = (True, False)                # 声明在首个引用前 / 后
    DUPLICATES = ('same', 'diff')         # 同值 / 异值重复
    TAILS = (True, False)                 # 有尾内容 / 刚好读完

    def test_full_matrix_originals_and_two_corrections(self):
        combos = list(product(self.STATIONS, self.WRITINGS, self.SHADOWS,
                              self.ORDERS, self.DUPLICATES, self.TAILS))
        self.assertEqual(len(combos), 64)

        for station, writing, shadow, order, duplicate, tail in combos:
            pack = make_pack(station, writing, shadow=shadow,
                             decl_before=order, duplicate=duplicate,
                             tail=tail)
            self._check_original(pack, station, writing, shadow, duplicate,
                                 tail)
            for label, corrected, changed_span in make_corrections(
                    pack, writing):
                self._check_correction(pack, corrected, label, changed_span,
                                       writing, duplicate, tail)

    def _check_original(self, pack, station, writing, shadow, duplicate, tail):
        data, outcomes = process_pack(pack)
        context = ('原件 station=%r writing=%r shadow=%r duplicate=%r '
                   'tail=%r\n原包=%r' % (
                       station, writing, shadow, duplicate, tail, pack))
        expected_station = (1, 1 + len(station.encode('utf-8')))
        assert_entries_agree(self, outcomes, context)

        for index, (status, result) in enumerate(outcomes):
            entry = 'Grammar' if index == 0 else 'TokenGrammar'
            if tail:
                self.assertEqual(status, 'refused', '%s\n%s' % (entry, context))
                self.assertEqual(result.kind, 'trailing',
                                 '%s\n%s' % (entry, context))
                lo, hi = result.detail['bracket_span']
                self.assertEqual(data[lo:hi], b']', context)
                assert_ranges_live_in_data(self, data, result.detail, context)
                continue

            if duplicate == 'diff':
                self.assertEqual(status, 'refused', '%s\n%s' % (entry, context))
                self.assertEqual(result.kind, 'conflict',
                                 '%s\n%s' % (entry, context))
                self.assertEqual(result.detail['first_write'], '@x', context)
                self.assertEqual(result.detail['second_write'], '@x', context)
                first_read = byte_span_of(pack, '@x/7')
                second_read = byte_span_of(pack, '@x/9')
                self.assertEqual(
                    result.detail['first_span'],
                    (first_read[0], first_read[0] + 2), context)
                self.assertEqual(
                    result.detail['second_span'],
                    (second_read[0], second_read[0] + 2), context)
                # 冲突报告里的每个区间都要能在原件上找回字节。
                assert_ranges_live_in_data(self, data, result.detail, context)
                continue

            self.assertEqual(status, 'ok',
                             '%s 误拒收：%r\n%s' % (
                                 entry,
                                 getattr(result, 'detail', result),
                                 context))
            station_span, rows, traces = result
            self.assertEqual(station_span, expected_station, context)
            self.assertEqual(rows, [('12', 7), ('13', 8)], context)
            # 同值重复的首条保留：两条 @x/7 只留一行。
            self.assertEqual(rows.count(('12', 7)), 1, context)
            # 入仓追踪里的写法区间同样要落回原件。
            assert_ranges_live_in_data(self, data, [station_span]
                                       + [t['span'] for t in traces]
                                       + [s for t in traces
                                          for s in t['rhs']], context)
            # 内层读数的作用域路径：遮蔽时写 @n（内层定义一层），
            # 不遮蔽时写 @m；遮蔽组里的 @x 仍要穿过外层两层定义。
            inner_trace = traces[-1]
            self.assertEqual(inner_trace['write'], '@n' if shadow else '@m',
                             context)
            self.assertEqual(len(inner_trace['rhs']), 1, context)
            if shadow:
                shadowed = next(t for t in traces if t['write'] == '@x'
                                and len(t['rhs']) == 2)
                self.assertEqual(shadowed['device'], '12', context)

    def _check_correction(self, original, corrected, label, changed_span,
                          writing, duplicate, tail):
        old_bytes = ('13' if label == 'inner' else writing).encode('utf-8')
        original_data = original.encode('utf-8')
        self.assertEqual(
            original_data[changed_span[0]:changed_span[1]], old_bytes,
            '更正 %s 改错了定义\n原包=%r\n更正=%r' % (
                label, original, corrected))

        data, outcomes = process_pack(corrected)
        context = ('更正=%s duplicate=%r tail=%r 被改定义原件区间=%r\n'
                   '原包=%r\n更正=%r' % (
                       label, duplicate, tail, changed_span, original,
                       corrected))
        assert_entries_agree(self, outcomes, context)
        for index, (status, result) in enumerate(outcomes):
            entry = 'Grammar' if index == 0 else 'TokenGrammar'
            if tail:
                self.assertEqual(status, 'refused', context)
                self.assertEqual(result.kind, 'trailing', context)
                lo, hi = result.detail['bracket_span']
                self.assertEqual(data[lo:hi], b']', context)
                assert_ranges_live_in_data(self, data, result.detail, context)
                continue
            if duplicate == 'diff':
                # 两处异值读数都在被改定义的同一侧，更正不消除冲突。
                self.assertEqual(status, 'refused', '%s\n%s' % (entry, context))
                self.assertEqual(result.kind, 'conflict',
                                 '%s\n%s' % (entry, context))
                assert_ranges_live_in_data(self, data, result.detail, context)
                continue
            self.assertEqual(status, 'ok',
                             '%s 更正后应入仓：%r\n%s' % (
                                 entry, getattr(result, 'detail', result),
                                 context))
            station_span, rows, traces = result
            expected = ([('12', 7), ('14', 8)] if label == 'inner'
                        else [('14', 7), ('13', 8)])
            self.assertEqual(rows, expected, '%s\n%s' % (entry, context))
            assert_ranges_live_in_data(self, data, [station_span]
                                       + [t['span'] for t in traces]
                                       + [s for t in traces
                                          for s in t['rhs']], context)


# ---------------------------------------------------------------------------
# 追名字失败、环、重名、转义与前导零
# ---------------------------------------------------------------------------

class ResolutionFailureTests(TestCase):

    def _both(self, pack):
        data, outcomes = process_pack(pack)
        assert_entries_agree(self, outcomes, '原包=%r' % (pack,))
        for _status, result in outcomes:
            if _status == 'refused':
                assert_ranges_live_in_data(
                    self, data, result.detail, '原包=%r' % (pack,))
        return data, outcomes

    def test_unresolved_name_names_reference_and_walked_definitions(self):
        pack = '[站|@x/7;@x=@y;@y=@z]'
        data, outcomes = self._both(pack)
        for status, result in outcomes:
            self.assertEqual(status, 'refused')
            self.assertEqual(result.kind, 'unresolved')
            self.assertEqual(result.detail['reference'], 'z')
            self.assertEqual(len(result.detail['walked_rhs']), 2)
            lo, hi = result.detail['walked_rhs'][0]
            self.assertEqual(data[lo:hi], '@y'.encode('utf-8'))
            lo, hi = result.detail['walked_rhs'][1]
            self.assertEqual(data[lo:hi], '@z'.encode('utf-8'))

    def test_wrong_group_would_falsely_report_cycle(self):
        # 外层 @a=@b、@b=@a 成环；内层自己定义 @a=12，内层读数必须追内层，
        # 绝不能被外层的环误伤。
        safe = '[站|@a=@b;@b=@a;{@a=12;@a/9}]'
        data, outcomes = self._both(safe)
        for status, result in outcomes:
            self.assertEqual(status, 'ok',
                             '追错组会误报环：%r' % (
                                 getattr(result, 'detail', result),))
            station_span, rows, traces = result
            self.assertEqual(rows, [('12', 9)])
            self.assertEqual(len(traces[0]['rhs']), 1)
            assert_ranges_live_in_data(
                self, data,
                [station_span] + [t['span'] for t in traces]
                + [s for t in traces for s in t['rhs']],
                '原包=%r' % (safe,))

    def test_right_group_reveals_the_cycle(self):
        cyclic = '[站|@a=@b;@b=@a;{@a/9}]'
        data, outcomes = self._both(cyclic)
        for status, result in outcomes:
            self.assertEqual(status, 'refused')
            self.assertEqual(result.kind, 'cycle')
            self.assertEqual(result.detail['reference'], 'a')
            self.assertEqual(len(result.detail['walked_rhs']), 3)

    def test_unresolved_reading_has_empty_walk_and_reference_span(self):
        pack = '[站|@q/1]'
        data, outcomes = self._both(pack)
        for status, result in outcomes:
            self.assertEqual(status, 'refused')
            self.assertEqual(result.kind, 'unresolved')
            self.assertEqual(result.detail['reference'], 'q')
            self.assertEqual(result.detail['walked_rhs'], [])
            self.assertEqual(result.detail['reference_span'],
                             byte_span_of(pack, '@q'))
            lo, hi = result.detail['reference_span']
            self.assertEqual(data[lo:hi], '@q'.encode('utf-8'))

    def test_nested_groups_resolve_to_nearest_definition(self):
        # 三层嵌套：最内层读数先命中最近的 @a=12，外层 @a=99 被遮蔽。
        pack = '[站|@a=99;{@a=12;{@a/5}}]'
        _data, outcomes = self._both(pack)
        for status, result in outcomes:
            self.assertEqual(status, 'ok')
            station_span, rows, traces = result
            self.assertEqual(rows, [('12', 5)])
            self.assertEqual(traces[0]['rhs'], [byte_span_of(pack, '12')])

    def test_duplicate_alias_same_layer_rejected(self):
        _data, outcomes = self._both('[站|@a=1;@a=2;@a/3]')
        for status, result in outcomes:
            self.assertEqual(status, 'refused')
            self.assertEqual(result.kind, 'duplicate_alias')
            self.assertEqual(result.detail['name'], 'a')

    def test_escaped_digits_and_leading_zeros_are_preserved(self):
        pack = '[站|007/5;1%32/6]'
        data, outcomes = self._both(pack)
        for index, (status, result) in enumerate(outcomes):
            entry = 'Grammar' if index == 0 else 'TokenGrammar'
            self.assertEqual(status, 'ok', entry)
            station_span, rows, traces = result
            self.assertEqual(rows, [('007', 5), ('12', 6)])
            self.assertEqual(traces[1]['span'], byte_span_of(pack, '1%32'))
            lo, hi = traces[1]['span']
            self.assertEqual(data[lo:hi], b'1%32')
