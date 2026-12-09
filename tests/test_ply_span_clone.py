# -*- coding: utf-8 -*-
"""
Regression tests for the PLY lexer extensions required by
GSB1109-PERSONAL-62402:

* every token marker keeps the original string character interval AND the
  corresponding UTF-8 byte interval (``lexpos``/``lexendpos`` plus
  ``bytelexpos``/``bytelexendpos``);
* ``Lexer.clone()`` gives each branch its own state stack, so a push/pop on
  one cloned branch can never remove a quote layer from another branch.

The grammar is the story's nested-quote record form:

    编号 : « " 物料 " » \n

with an exclusive OUTER state for the guillemet layer and an exclusive INNER
state for the ASCII-quote layer.
"""

import types
import sys

import pytest

import ply.lex as lex

TOKENS = (
    "ID", "COLON", "GUILLEMET_OPEN", "INNEROPEN", "MATERIAL",
    "INNERCLOSE", "OUTERCLOSE", "NEWLINE",
)
STATES = (("OUTER", "exclusive"), ("INNER", "exclusive"))


# --- grammar rules (module level so PLY source validation sees each once) --

def t_ID(t):
    r"[一-鿿A-Za-z0-9_]+"
    return t


t_COLON = r":"


# INITIAL rule: the outer opening guillemet.  Its name must not start with a
# declared state name because PLY parses ``t_<state>_<token>`` prefixes.
def t_GUILLEMET_OPEN(t):
    r"«"
    t.lexer.push_state("OUTER")
    return t


def t_NEWLINE(t):
    r"\n"
    return t


# OUTER state: the inner opening quote pushes the INNER layer.
def t_OUTER_INNEROPEN(t):
    r'"'
    t.lexer.push_state("INNER")
    return t


# OUTER state: the outer closing guillemet pops back to INITIAL.
def t_OUTER_OUTERCLOSE(t):
    r"»"
    t.lexer.pop_state()
    return t


# INNER state: the material run.
def t_INNER_MATERIAL(t):
    r"[一-鿿]+"
    return t


# INNER state: the inner closing quote pops back to OUTER.
def t_INNER_INNERCLOSE(t):
    r'"'
    t.lexer.pop_state()
    return t


def t_error(t):
    t.lexer.skip(1)
    return t


t_ignore = " \t"
t_OUTER_ignore = " \t"
t_INNER_ignore = " \t"
t_OUTER_error = t_error
t_INNER_error = t_error


def build_quote_lexer():
    module = types.ModuleType("gsb_quote_grammar_under_test")
    module.__file__ = __file__
    for name, value in dict(globals()).items():
        if name.startswith("t_") or name in ("TOKENS", "STATES"):
            setattr(module, name, value)
    module.tokens = TOKENS
    module.states = STATES
    return lex.lex(module=module, reflags=0)


RECORD = '甲:«"米箱"»\n'


def tokenize(lexer, text=RECORD):
    lexer.input(text)
    return list(lexer)


def test_nested_quote_grammar_tokenizes_full_record():
    lexer = build_quote_lexer()
    tokens = tokenize(lexer)
    assert [(token.type, token.value) for token in tokens] == [
        ("ID", "甲"),
        ("COLON", ":"),
        ("GUILLEMET_OPEN", "«"),
        ("INNEROPEN", '"'),
        ("MATERIAL", "米箱"),
        ("INNERCLOSE", '"'),
        ("OUTERCLOSE", "»"),
        ("NEWLINE", "\n"),
    ]
    # Every layer exits cleanly: state and stack are back at INITIAL.
    assert lexer.current_state() == "INITIAL"
    assert lexer.lexstatestack == []


def test_tokens_carry_character_and_utf8_byte_intervals():
    lexer = build_quote_lexer()
    tokens = tokenize(lexer)
    by_value = {(token.type, token.value): token for token in tokens}

    material = by_value[("MATERIAL", "米箱")]
    assert material.lexpos == 4
    assert material.lexendpos == 6
    assert material.bytelexpos == 7
    assert material.bytelexendpos == 13

    outer_open = by_value[("GUILLEMET_OPEN", "«")]
    assert outer_open.lexpos == 2
    assert outer_open.lexendpos == 3
    assert outer_open.bytelexpos == 4
    assert outer_open.bytelexendpos == 6  # « is U+00AB -> two UTF-8 bytes

    outer_close = by_value[("OUTERCLOSE", "»")]
    assert outer_close.lexpos == 7
    assert outer_close.lexendpos == 8
    assert outer_close.bytelexpos == 14
    assert outer_close.bytelexendpos == 16

    newline = by_value[("NEWLINE", "\n")]
    assert (newline.lexpos, newline.lexendpos) == (8, 9)
    assert (newline.bytelexpos, newline.bytelexendpos) == (16, 17)

    ident = by_value[("ID", "甲")]
    assert (ident.lexpos, ident.lexendpos) == (0, 1)
    assert (ident.bytelexpos, ident.bytelexendpos) == (0, 3)

    # The byte interval of every token independently maps back to the source.
    for token in tokens:
        assert RECORD[token.lexpos:token.lexendpos] == token.value
        assert len(RECORD[:token.lexpos].encode("utf-8")) == token.bytelexpos
        assert len(RECORD[:token.lexendpos].encode("utf-8")) == token.bytelexendpos
        assert len(token.value.encode("utf-8")) == (
            token.bytelexendpos - token.bytelexpos
        )


def test_clone_lexers_have_independent_state_stacks():
    base = build_quote_lexer()
    first = base.clone()
    second = base.clone()

    assert first.lexstatestack == []
    assert second.lexstatestack == []
    assert first.lexstatestack is not base.lexstatestack
    assert second.lexstatestack is not base.lexstatestack
    assert first.lexstatestack is not second.lexstatestack

    # Branch one enters the outer layer and then the inner layer.
    first.push_state("OUTER")
    assert first.lexstate == "OUTER"
    assert first.lexstatestack == ["INITIAL"]
    first.push_state("INNER")
    assert first.lexstate == "INNER"
    assert first.lexstatestack == ["INITIAL", "OUTER"]

    # The other branch and the original are unaffected: no layer was stolen.
    assert second.lexstatestack == []
    assert second.lexstate == "INITIAL"
    assert base.lexstatestack == []
    assert base.lexstate == "INITIAL"

    # Branch one's normal exits restore its own stack one layer at a time.
    first.pop_state()
    assert first.lexstate == "OUTER"
    assert first.lexstatestack == ["INITIAL"]
    first.pop_state()
    assert first.lexstate == "INITIAL"
    assert first.lexstatestack == []

    assert second.lexstatestack == []
    assert base.lexstatestack == []


def test_cloned_branches_tokenize_shared_prefix_records_independently():
    first = build_quote_lexer().clone()
    second = build_quote_lexer().clone()

    jia = tokenize(first, '甲:«"米箱"»\n')
    yi = tokenize(second, '甲:«"米袋"»\n')

    assert jia[-4].value == "米箱"  # MATERIAL token
    assert yi[-4].value == "米袋"
    assert first.current_state() == "INITIAL"
    assert second.current_state() == "INITIAL"
    assert first.lexstatestack == []
    assert second.lexstatestack == []

    jia_material = next(t for t in jia if t.type == "MATERIAL")
    yi_material = next(t for t in yi if t.type == "MATERIAL")
    assert (jia_material.bytelexpos, jia_material.bytelexendpos) == (7, 13)
    assert (yi_material.bytelexpos, yi_material.bytelexendpos) == (7, 13)
    assert jia_material.value != yi_material.value


def test_original_ply_test_modules_still_importable():
    # Sanity: the lexer factory used above is a real PLY Lexer instance.
    lexer = build_quote_lexer()
    assert isinstance(lexer, lex.Lexer)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
