"""验证采购台共用语法的最少修改方案。

用原仓 parsimonious 完整解析：
  1. 已签语料（通过件：具名分支+范围；拒绝件：首错位置）在 v0 上基线回读；
  2. 最终语法 v1 必须保持全部旧件判定不变，并让 incoming 新收 N:ABC! 走 long；
  3. 两个被否候选的反例回读：
     - v_naive（只调换 code 先后顺序）：old 的 X:ABC! 由通过变拒绝；
     - v_bad（调换 code + old 改引 short 优先规则）：confirm 的已签拒绝件
       N:ABC 首错位置 4 -> 5 移动，且 N:ABC! 被 confirm 误收；
  4. 按共享规则可达性分组裁剪：每个候选只重解析受影响入口，不做笛卡儿积全量重解析。

运行：.venv/bin/python verify_grammar.py
"""

from parsimonious import Grammar
from parsimonious.exceptions import ParseError

# ---------------------------------------------------------------- 语法版本

V0 = '''
old      = "X:" code "C!"
incoming = "N:" code "!"
confirm  = "N:" code "!"
code     = short / long
short    = "AB"
long     = "ABC"
'''

# 最终方案：仅 2 处改动（incoming 的引用 + 新增 code_l），共享 code 不动
# 直接回读交付文件 grammar_final.txt（parsimonious 语法支持 # 注释与空行）
V1 = open('grammar_final.txt').read()

# 被否候选 A：只调换 code 先后顺序
V_NAIVE = '''
old      = "X:" code "C!"
incoming = "N:" code "!"
confirm  = "N:" code "!"
code     = long / short
short    = "AB"
long     = "ABC"
'''

# 被否候选 B：调换 code + old 改引"总先取 short"的新规则
V_BAD = '''
old      = "X:" code_s "C!"
incoming = "N:" code "!"
confirm  = "N:" code "!"
code     = long / short
code_s   = short / long
short    = "AB"
long     = "ABC"
'''

# ---------------------------------------------------------------- 已签语料

# 通过件：(入口, 文本, code 应走的具名分支, code 范围 [start, end))
SIGNED_ACCEPTS = [
    ('old',      'X:ABC!', 'short', (2, 4)),
    ('incoming', 'N:AB!',  'short', (2, 4)),
    ('confirm',  'N:AB!',  'short', (2, 4)),
]

# 拒绝件：(入口, 文本, 已签首错位置)
SIGNED_REJECTS = [
    ('old',      'X:ABD!', 4),   # code 取 short 后 "C!" 在 4 处失败
    ('old',      'X:AB!',  4),
    ('old',      'X:AC!',  2),   # short/long 都在 2 处失败
    ('incoming', 'N:AC!',  2),
    ('incoming', 'N:A',    2),
    ('confirm',  'N:ABD!', 4),
    ('confirm',  'N:AC!',  2),
    ('confirm',  'N:ABC',  4),   # 跨共享规则反例的载体
    ('confirm',  'N:ABC!', 4),   # confirm 不得新收长码
]

# 新增需求：incoming 收 N:ABC!，code 走 long，范围 [2,5)
NEW_ACCEPT = ('incoming', 'N:ABC!', 'long', (2, 5))

# ---------------------------------------------------------------- 工具

def parse_item(grammar, entry, text):
    """返回 ('ok', 分支名, (start, end)) 或 ('reject', 首错位置)。"""
    try:
        node = grammar[entry].parse(text)
    except ParseError as e:
        return ('reject', e.pos)
    # 入口均为 字面量 code引用 字面量 的序列，取中间的 code 节点
    code_node = node.children[1]
    branch = code_node.children[0]
    return ('ok', branch.expr.name, (branch.start, branch.end))


def read_back(grammar, accepts, rejects):
    """完整解析语料，返回 {(entry, text): 结果}。"""
    out = {}
    for entry, text, branch, span in accepts:
        out[(entry, text)] = parse_item(grammar, entry, text)
    for entry, text, pos in rejects:
        out[(entry, text)] = parse_item(grammar, entry, text)
    return out


# 静态引用图：规则 -> 直接引用的规则（用于按可达性裁剪重解析范围）
def refs_of(grammar_text):
    import re
    refs = {}
    for line in grammar_text.strip().splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        lhs, rhs = line.split('=', 1)
        name = lhs.strip()
        tokens = set(re.findall(r'[A-Za-z_]\w*', rhs))
        refs[name] = tokens - {name}
    return refs


def affected_entries(grammar_text, changed_rules):
    """从被改规则出发反向可达的入口集合（入口 = 不被任何规则引用的规则）。"""
    refs = refs_of(grammar_text)
    all_rules = set(refs)
    referenced = set().union(*refs.values())
    entries = all_rules - referenced
    rev = {}
    for name, targets in refs.items():
        for t in targets:
            rev.setdefault(t, set()).add(name)
    seen, stack = set(changed_rules), list(changed_rules)
    while stack:
        cur = stack.pop()
        for up in rev.get(cur, ()):
            if up not in seen:
                seen.add(up)
                stack.append(up)
    return entries & seen


# ---------------------------------------------------------------- 执行

def main():
    g0 = Grammar(V0)
    g1 = Grammar(V1)

    print('== 1. 基线回读：v0 完整解析已签语料 ==')
    base = read_back(g0, SIGNED_ACCEPTS, SIGNED_REJECTS)
    for (entry, text, branch, span) in SIGNED_ACCEPTS:
        got = base[(entry, text)]
        assert got == ('ok', branch, span), (entry, text, got)
        print(f'  通过件 {entry:8s} {text!r:10s} -> 分支 {branch}, 范围 {span}  ✓')
    for (entry, text, pos) in SIGNED_REJECTS:
        got = base[(entry, text)]
        assert got == ('reject', pos), (entry, text, got)
        print(f'  拒绝件 {entry:8s} {text!r:10s} -> 首错位置 {pos}  ✓')
    # 新增件在 v0 下本应被拒（否则谈不上"新增"）
    assert parse_item(g0, *NEW_ACCEPT[:2])[0] == 'reject'
    print(f'  新增件 incoming {NEW_ACCEPT[1]!r} 在 v0 下拒绝（首错 4），确属新增  ✓')

    print()
    print('== 2. 最终语法 v1：旧件不变 + 新增长码 ==')
    final = read_back(g1, SIGNED_ACCEPTS, SIGNED_REJECTS)
    affected_old = []
    for key, signed in base.items():
        got = final[key]
        if got != signed:
            affected_old.append((key, signed, got))
    if affected_old:
        for key, signed, got in affected_old:
            print(f'  ✗ 旧件变动 {key}: {signed} -> {got}')
        raise SystemExit('v1 破坏了已签语料')
    print(f'  全部 {len(base)} 件旧语料判定逐件一致（分支/范围/首错位置均未动）  ✓')
    got_new = parse_item(g1, *NEW_ACCEPT[:2])
    assert got_new == ('ok', NEW_ACCEPT[2], NEW_ACCEPT[3]), got_new
    print(f'  新增件 incoming {NEW_ACCEPT[1]!r} -> 分支 long, 范围 (2, 5)  ✓')

    print()
    print('== 3. 被否候选的反例回读 ==')
    g_naive = Grammar(V_NAIVE)
    r = parse_item(g_naive, 'old', 'X:ABC!')
    print(f'  候选A（只调换 code 顺序）: old X:ABC! -> {r}  ✗ 已签通过件变拒绝')
    assert r[0] == 'reject'

    g_bad = Grammar(V_BAD)
    r1 = parse_item(g_bad, 'old', 'X:ABC!')
    r2 = parse_item(g_bad, 'confirm', 'N:ABC')
    r3 = parse_item(g_bad, 'confirm', 'N:ABC!')
    print(f'  候选B（调换+old改引short优先）: old X:ABC! -> {r1}（本件保住了）')
    print(f'    但 confirm N:ABC  -> {r2}  ✗ 已签首错 4 被移到 5')
    print(f'    且 confirm N:ABC! -> {r3}  ✗ 已签拒绝件被误收')
    assert r1 == ('ok', 'short', (2, 4))
    assert r2 == ('reject', 5) and r3[0] == 'ok'

    print()
    print('== 4. 按共享规则可达性分组裁剪（不做笛卡儿积全量重解析） ==')
    for label, text, changed in [
        ('候选A/B 改共享 code（及 code_s）', V_BAD, ['code', 'code_s']),
        ('最终方案 改 incoming 的引用', V1, ['incoming', 'code_l']),
    ]:
        entries = affected_entries(text, changed)
        n = sum(1 for (e, _) in base if e in entries)
        print(f'  {label}: 受影响入口 {sorted(entries)}，'
              f'只需重解析 {n}/{len(base)} 件')

    print()
    print('== 结论 ==')
    print('  最少修改 = 2 处：incoming 的 code 引用 -> code_l；新增 code_l = long / short')
    print('  被改决定实际影响的旧件：0 件（共享 code 未动，old/confirm 完全不受影响；')
    print('  incoming 旧件 N:AB! 仍走 short [2,4)，各已签拒绝件首错位置不变）')
    print()
    print('== 边界说明（不在已签语料内，仅供评审知悉） ==')
    r0 = parse_item(g0, 'incoming', 'N:ABD!')
    r1 = parse_item(g1, 'incoming', 'N:ABD!')
    print(f'  未签拒绝件 incoming N:ABD! 的首错回报 {r0[1]} -> {r1[1]}：')
    print('  code_l 先试具名 long 会在 2 处留下具名失败记录，parsimonious 据此')
    print('  压制后续 4 处无名 "!" 失败的回报（expressions.py 的 error 记录条件）。')
    print('  要保持具名 long 分支，该位移在"只改引用/有序选择"的约束下不可避免；')
    print('  已签语料不含此类件，故不违反签约。')


if __name__ == '__main__':
    main()
