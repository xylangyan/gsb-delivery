"""两套词法/语法的 Lark 定义。

``legacy``（旧串）：``or`` 与 ``and`` 平级、均为左结合的二元规则，
没有优先级声明，因此 ``A or B and C`` 这类串在 Earley 下天然有歧义，
用 ``ambiguity='explicit'`` 可把所有可能解释枚举出来。

``canonical``（新词法）：``and`` 优先级高于 ``or``，语法无歧义，
对应“按标准规则选树”的既有调用；旧语法在默认消歧下选出的树与它一致。
"""

from __future__ import annotations

from lark import Lark, Tree

_TERMINALS = r"""
OR.2: "or"i
AND.2: "and"i
COND: /[A-Za-z_][A-Za-z0-9_]*/
%ignore /[ \t\r\n]+/
"""

LEGACY_GRAMMAR = r"""
start: expr
?expr: expr OR expr    -> or_node
      | expr AND expr  -> and_node
      | atom
?atom: COND            -> cond_node
     | "(" expr ")"
""" + _TERMINALS

CANONICAL_GRAMMAR = r"""
start: or_expr
?or_expr: or_expr OR and_expr  -> or_node
        | and_expr
?and_expr: and_expr AND atom   -> and_node
         | atom
?atom: COND                    -> cond_node
     | "(" or_expr ")"
""" + _TERMINALS


def build_ambiguous_parser() -> Lark:
    """旧词法解析器：保留全部歧义（``_ambig`` 节点）。"""
    return Lark(LEGACY_GRAMMAR, parser="earley", ambiguity="explicit")


def build_legacy_standard_parser() -> Lark:
    """旧词法 + Lark 标准消歧规则选树（既有调用保持不变）。"""
    return Lark(LEGACY_GRAMMAR, parser="earley", ambiguity="resolve")


def build_canonical_parser(parser: str = "earley") -> Lark:
    """新词法解析器：and 优先级高于 or，语法本身无歧义。"""
    return Lark(CANONICAL_GRAMMAR, parser=parser)


def parse_canonical(text: str) -> Tree:
    return build_canonical_parser().parse(text)


def parse_legacy_standard(text: str) -> Tree:
    """旧串走标准消歧得到唯一树，供与新词法结果对账。"""
    return build_legacy_standard_parser().parse(text)
