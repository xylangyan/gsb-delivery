"""把旧词法的 ``_ambig`` 解析树展开为全部解释，并按布尔语义归并。

Earley 返回的原始树数量随操作符数量呈 Catalan 级增长（例如 8 个操作符
有 1430 棵树），但其中大量只是同一布尔函数的不同括号组合。本模块：

1. 递归展开所有 ``_ambig`` 节点得到全部具体解析树；
2. 用“完全括号化”的字符串做语法去重；
3. 用真值表签名把树归并为若干语义解释（Interpretation 级别）；
4. 对无法由域约束判定真假的片段保留 UNKNOWN，避免擅自下结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from lark import Token, Tree

from .grammar import build_ambiguous_parser

_UNKNOWN = None  # 域约束不足以决定该条件


@dataclass(frozen=True)
class Interpretation:
    """一种可命中的布尔解释（可能对应多棵同构括号树）。"""

    paren_form: str
    truth_signature: tuple
    tree: Tree
    raw_tree_count: int = 1


@dataclass
class AmbiguitySpan:
    """原文中一处可以按两种以上说法读通的词范围（半开区间）。"""

    start: int
    end: int
    text: str
    paren_options: list[str] = field(default_factory=list)


def _expand(node) -> list:
    """展开 _ambig，返回该节点下所有具体树/Token 的列表。"""
    if isinstance(node, Token):
        return [node]
    if node.data == "_ambig":
        out: list = []
        for alternative in node.children:
            out.extend(_expand(alternative))
        return out
    child_choices = [_expand(child) for child in node.children]
    combinations: list[list] = [[]]
    for choices in child_choices:
        combinations = [acc + [choice] for acc in combinations for choice in choices]
    return [Tree(node.data, children, node.meta) for children in combinations]


def _paren_form(node) -> str:
    if isinstance(node, Token):
        return node.value
    data = str(node.data)
    if data in ("start", "cond_node"):
        return _paren_form(node.children[0])
    if data == "or_node":
        return f"({_paren_form(node.children[0])} or {_paren_form(node.children[2])})"
    if data == "and_node":
        return f"({_paren_form(node.children[0])} and {_paren_form(node.children[2])})"
    raise ValueError(f"unexpected node: {node.data}")


def _root_form(node) -> str:
    """完全括号化形式，但只拆掉最外层的一对括号。"""
    form = _paren_form(node)
    if form.startswith("(") and form.endswith(")"):
        return form[1:-1]
    return form


def _variables(tree: Tree) -> list[str]:
    return sorted(
        {
            token.value
            for token in tree.scan_values(lambda v: isinstance(v, Token))
            if token.type == "COND"
        }
    )


def _eval(node, env: dict) -> bool | None:
    if isinstance(node, Token):
        return env[node.value]
    data = str(node.data)
    if data in ("start", "cond_node"):
        return _eval(node.children[0], env)
    left = _eval(node.children[0], env)
    right = _eval(node.children[2], env)
    if left is _UNKNOWN or right is _UNKNOWN:
        return _UNKNOWN
    if data == "or_node":
        return left or right
    if data == "and_node":
        return left and right
    raise ValueError(f"unexpected node: {node.data}")


def _truth_signature(tree: Tree, variables: list[str]) -> tuple:
    signature = []
    for mask in range(1 << len(variables)):
        env = {name: bool(mask >> index & 1) for index, name in enumerate(variables)}
        signature.append(_eval(tree, env))
    return tuple(signature)


def interpretations_of(text: str) -> list[Interpretation]:
    """枚举旧串在无域约束下的全部互异布尔解释。"""
    parsed = build_ambiguous_parser().parse(text)
    raw_trees = _expand(parsed)
    grouped: dict[tuple, Interpretation] = {}
    for tree in raw_trees:
        variables = _variables(tree)
        signature = _truth_signature(tree, variables)
        existing = grouped.get(signature)
        if existing is None:
            grouped[signature] = Interpretation(
                paren_form=_root_form(tree),
                truth_signature=signature,
                tree=tree,
                raw_tree_count=1,
            )
        else:
            object.__setattr__(
                existing, "raw_tree_count", existing.raw_tree_count + 1
            )
    return sorted(grouped.values(), key=lambda item: item.paren_form)


def ambiguous_spans(text: str) -> list[AmbiguitySpan]:
    """收集原文中每一处 _ambig 覆盖的词范围及其可选括法。"""
    parsed = build_ambiguous_parser().parse(text)
    spans: dict[tuple[int, int], set[str]] = {}

    def walk(node) -> None:
        if isinstance(node, Token):
            return
        if node.data == "_ambig":
            tokens = list(node.scan_values(lambda v: isinstance(v, Token)))
            start = min(token.start_pos for token in tokens)
            end = max(token.end_pos for token in tokens)
            options = {
                _root_form(concrete)
                for alternative in node.children
                for concrete in _expand(alternative)
            }
            spans.setdefault((start, end), set()).update(options)
        for child in node.children:
            walk(child)

    walk(parsed)
    return [
        AmbiguitySpan(start, end, text[start:end], sorted(options))
        for (start, end), options in sorted(spans.items())
    ]
