"""发布检查复核脚本：用仓库现有 hjson 读取方式逐段核对调齐结果。"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import hjson  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
ORIG = HERE / "collection-rules.original.hjson"
ADJ = HERE / "collection-rules.hjson"

orig_text = ORIG.read_text(encoding="utf-8")
adj_text = ADJ.read_text(encoding="utf-8")
orig = hjson.loads(orig_text)
adj = hjson.loads(adj_text)

EXPECTED = "X\n  Y"
ok = True

def check(name, cond, detail):
    global ok
    ok = ok and cond
    print(f"[{'PASS' if cond else 'FAIL'}] {name}: {detail}")

# 段 A：调齐后值必须与原值一致
check("段A sampleFull 原值", orig["sampleFull"] == EXPECTED, repr(orig["sampleFull"]))
check("段A sampleFull 调齐后值", adj["sampleFull"] == EXPECTED, repr(adj["sampleFull"]))

# 段 B：保持原样，值不变
check("段B sampleLocked 未动且值不变",
      adj["sampleLocked"] == orig["sampleLocked"] == EXPECTED,
      repr(adj["sampleLocked"]))

# 段 B 反证：若只移定界行到 2 空格（X 行锁定），值会被改坏
hypo = "{\n  k:\n  '''\n    X\n      Y\n  '''\n}"
hypo_val = hjson.loads(hypo)["k"]
check("段B 反证：强移定界行后值改变",
      hypo_val != EXPECTED, f"会变成 {hypo_val!r}，挡住行：'    X'（已盖章）")

# 段 C / 段 D：值正确且原始字节未动
check("段C alreadyAligned 值", adj["alreadyAligned"] == EXPECTED, repr(adj["alreadyAligned"]))
check("段D escapedNote 值", adj["escapedNote"] == EXPECTED, repr(adj["escapedNote"]))

def segment_lines(text, start_key, nlines):
    lines = text.splitlines(keepends=True)
    start = next(i for i, l in enumerate(lines) if start_key in l)
    return lines[start:start + nlines]

# 段 C 值区共 5 行：alreadyAligned: / ''' / X / Y / '''
c_orig = segment_lines(orig_text, "alreadyAligned:", 5)
c_adj = segment_lines(adj_text, "alreadyAligned:", 5)
check("段C 原始字节未动", c_orig == c_adj, f"{len(c_orig)} 行逐字节一致")

d_orig = [l for l in orig_text.splitlines(keepends=True) if "escapedNote" in l]
d_adj = [l for l in adj_text.splitlines(keepends=True) if "escapedNote" in l]
check("段D 原始字节未动", d_orig == d_adj, d_adj[0].rstrip("\n"))

# 段 A 调齐后非缩进字节核对：去掉每行前导空格后，正文/定界字节序列一致
def strip_indents(text, key, nlines):
    lines = text.splitlines(keepends=True)
    start = next(i for i, l in enumerate(lines) if key in l)
    body = lines[start + 1: start + 1 + nlines]
    return [l.lstrip(" ") for l in body]

a_orig = strip_indents(orig_text, "sampleFull:", 4)
a_adj = strip_indents(adj_text, "sampleFull:", 4)
check("段A 非缩进字节与换行方式保留", a_orig == a_adj, repr(a_adj))

print("\n总体:", "全部通过" if ok else "存在失败项")
sys.exit(0 if ok else 1)
