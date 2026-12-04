"""
Tests for the joint analysis table module.

These tests follow the two-token Case/Number check: token 1 (甲) is approved for (Nom, Sing) and
(Acc, Plur), token 2 (乙) additionally for (Nom, Plur), while the old FEATS of both tokens read
back the same independent Case and Number value sets.
"""

import itertools

import pytest

from pyconll.analysis import (
    AnalysisError,
    AnalysisOrder,
    AnalysisTable,
    Status,
    _cartesian,
    solve,
)
from pyconll.conllu import conllu

OLD_TABLE = """# sent_id = case-number-1
# text = 甲乙
1\t甲\t甲\tNOUN\t_\tCase=Acc,Nom|Number=Plur,Sing\t2\tnsubj\t_\t_
2\t乙\t乙\tNOUN\t_\tCase=Acc,Nom|Number=Plur,Sing\t0\troot\t_\t_
"""

NOM_SING = {"Case": "Nom", "Number": "Sing"}
ACC_PLUR = {"Case": "Acc", "Number": "Plur"}
NOM_PLUR = {"Case": "Nom", "Number": "Plur"}


def make_order(words=("1", "2"), groups=("X", "Y", "Z", "W")):
    """
    Create the order of the two-token Case/Number check.
    """
    order = AnalysisOrder()
    if "X" in groups:
        order.register_group("X", {"Case": ["Nom"], "Number": ["Sing"]}, 2)
    if "Y" in groups:
        order.register_group("Y", {"Case": ["Acc"], "Number": ["Plur"]}, 2)
    if "Z" in groups:
        order.register_group("Z", {"Case": ["Nom"], "Number": ["Plur"]}, 1)
    if "W" in groups:
        order.register_group("W", {"Case": ["Nom", "Acc"], "Number": ["Plur"]}, 2)
    available = [gid for gid in ("X", "Y", "Z", "W") if gid in groups]
    if "1" in words:
        first_groups = [g for g in available if g != "W"]
        order.add_word("case-number-1", "1", [NOM_SING, ACC_PLUR], first_groups)
    if "2" in words:
        order.add_word("case-number-1", "2", [NOM_SING, ACC_PLUR, NOM_PLUR], available)
    return order


def test_old_table_roundtrips_unchanged():
    """
    The old table is read by pyconll as before and serializes back byte-identically.
    """
    sentences = conllu.load_from_string(OLD_TABLE)
    assert len(sentences) == 1
    sentence = sentences[0]
    for token in sentence.tokens:
        assert token.feats == {"Case": {"Nom", "Acc"}, "Number": {"Sing", "Plur"}}
    assert conllu.serialize_sentence(sentence) == OLD_TABLE


def test_feats_cartesian_overgenerates():
    """
    Multiplying out the old value sets of token 1 yields two unapproved combos.
    """
    (token,) = conllu.load_from_string(OLD_TABLE)[0].tokens[:1]
    combos = {
        tuple(sorted(zip(token.feats, values)))
        for values in itertools.product(*(token.feats[f] for f in token.feats))
    }
    approved = {tuple(sorted(a.items())) for a in (NOM_SING, ACC_PLUR)}
    assert len(combos) == 4
    assert combos - approved == {
        tuple(sorted(a.items())) for a in (NOM_PLUR, {"Case": "Acc", "Number": "Sing"})
    }


def test_joint_solve_shares_groups():
    """
    Jointly, the cheapest cover is X, Y, Z for a total cost of 5.
    """
    table = solve(make_order())
    assert table.chosen == ("X", "Y", "Z")
    assert table.cost == 5

    first = table.assignment("case-number-1", "1")
    assert first is not None
    assert first.claimed == ("X", "Y")
    assert [dict(a) for a in first.analyses] == [ACC_PLUR, NOM_SING]

    second = table.assignment("case-number-1", "2")
    assert second is not None
    assert second.claimed == ("X", "Y", "Z")
    assert [dict(a) for a in second.analyses] == [ACC_PLUR, NOM_PLUR, NOM_SING]


def test_single_word_prefers_w():
    """
    Solved for token 2 alone, X and W are the cheapest cover at a cost of 4.
    """
    table = solve(make_order(words=("2",)))
    assert table.chosen == ("W", "X")
    assert table.cost == 4
    second = table.assignment("case-number-1", "2")
    assert second is not None
    assert second.claimed == ("W", "X")


def test_removed_group_cannot_be_shared_with_first_token():
    """
    Without Z, token 2 must claim W, but W carries (Nom, Plur) which token 1 never approved.
    """
    table = solve(make_order(groups=("X", "Y", "W")))
    assert table.chosen == ("W", "X", "Y")
    assert table.cost == 6

    first = table.assignment("case-number-1", "1")
    assert first is not None
    assert first.claimed == ("X", "Y")

    corpus = table.attach(conllu.load_from_string(OLD_TABLE))
    report = corpus.report("case-number-1", "1")
    verdicts = {verdict.gid: verdict for verdict in report.verdicts}
    assert not verdicts["W"].claimed
    assert [dict(a) for a in verdicts["W"].extra] == [NOM_PLUR]
    assert [dict(a) for a in verdicts["W"].missing] == [NOM_SING]


def test_tie_break_by_registered_group_id():
    """
    Equal-cost covers are decided by the sorted tuple of registered group ids.
    """
    order = AnalysisOrder()
    order.register_group("G2", {"Case": ["Nom"], "Number": ["Sing"]}, 1)
    order.register_group("G1", {"Case": ["Nom"], "Number": ["Sing"]}, 1)
    order.add_word("s", "1", [NOM_SING], ["G1", "G2"])
    table = solve(order)
    assert table.chosen == ("G1",)
    assert table.cost == 1


def test_infeasible_order_raises():
    """
    An approved analysis no available group can cover is reported, not silently dropped.
    """
    order = AnalysisOrder()
    order.register_group("X", {"Case": ["Nom"], "Number": ["Sing"]}, 2)
    order.add_word("s", "1", [NOM_SING, ACC_PLUR], ["X"])
    with pytest.raises(AnalysisError, match="Acc"):
        solve(order)


def test_unknown_and_duplicate_records_raise():
    """
    Unknown group references, duplicate groups, and duplicate tokens are rejected.
    """
    order = AnalysisOrder()
    order.register_group("X", {"Case": ["Nom"]}, 1)
    with pytest.raises(AnalysisError, match="Duplicate group"):
        order.register_group("X", {"Case": ["Acc"]}, 1)
    with pytest.raises(AnalysisError, match="Unknown groups"):
        order.add_word("s", "1", [NOM_SING], ["Q"])
    order.add_word("s", "1", [NOM_SING], ["X"])
    with pytest.raises(AnalysisError, match="Duplicate token"):
        order.add_word("s", "1", [NOM_SING], ["X"])


def test_repeated_templates_share_groups_and_products():
    """
    Many tokens with the same template are solved once and share the group products.
    """
    order = AnalysisOrder()
    order.register_group("X", {"Case": ["Nom"], "Number": ["Sing"]}, 2)
    order.register_group("X2", {"Case": ["Nom"], "Number": ["Sing"]}, 3)
    order.register_group("Y", {"Case": ["Acc"], "Number": ["Plur"]}, 2)
    for i in range(1, 51):
        order.add_word("s", str(i), [NOM_SING, ACC_PLUR], ["X", "X2", "Y"])

    assert order.groups["X"].analyses is order.groups["X2"].analyses
    hits_before = _cartesian.cache_info().hits
    table = solve(order)
    assert _cartesian.cache_info().hits > hits_before
    assert table.chosen == ("X", "Y")
    assert table.cost == 4
    assert len(table.words) == 50
    assert all(word.claimed == ("X", "Y") for word in table.words)


def test_irrelevant_features_are_not_multiplied_in():
    """
    Groups only multiply their own columns; unrelated FEATS features stay out of the product.
    """
    order = AnalysisOrder()
    order.register_group("X", {"Case": ["Nom"], "Number": ["Sing"]}, 2)
    order.register_group("Y", {"Case": ["Acc"], "Number": ["Plur"]}, 2)
    order.add_word("s", "1", [NOM_SING, ACC_PLUR], ["X", "Y"])
    table = solve(order)
    corpus_source = (
        "# sent_id = s\n"
        "# text = x\n"
        "1\tx\tx\tNOUN\t_\tCase=Acc,Nom|Gender=Fem,Masc|Number=Plur,Sing\t0\troot\t_\t_\n"
    )
    corpus = table.attach(conllu.load_from_string(corpus_source))
    report = corpus.report("s", "1")
    assert report.status == Status.OK
    assert len(report.legal) == 2
    for combo in report.legal:
        assert set(dict(combo.analysis)) == {"Case", "Number"}


def test_report_distinguishes_missing_records():
    """
    Missing tokens, non-ordinary tokens, and tokens without a joint analysis are distinct.
    """
    corpus_source = (
        "# sent_id = s\n"
        "# text = a b\n"
        "1-2\tab\t_\t_\t_\t_\t_\t_\t_\t_\n"
        "1\ta\ta\tNOUN\t_\tCase=Nom|Number=Sing\t2\tnsubj\t_\t_\n"
        "2\tb\tb\tVERB\t_\tCase=Nom|Number=Sing\t0\troot\t_\t_\n"
        "2.1\tc\tc\tVERB\t_\tCase=Nom|Number=Sing\t2\tconj\t_\t_\n"
    )
    order = AnalysisOrder()
    order.register_group("X", {"Case": ["Nom"], "Number": ["Sing"]}, 2)
    order.add_word("s", "1", [NOM_SING], ["X"])
    corpus = solve(order).attach(conllu.load_from_string(corpus_source))

    assert corpus.report("s", "9").status == Status.MISSING_TOKEN
    assert corpus.report("s", "1-2").status == Status.NOT_ORDINARY_TOKEN
    assert corpus.report("s", "2.1").status == Status.NOT_ORDINARY_TOKEN
    assert corpus.report("s", "2").status == Status.NO_JOINT_ANALYSIS
    ok = corpus.report("s", "1")
    assert ok.status == Status.OK
    assert ok.feats == {"Case": frozenset({"Nom"}), "Number": frozenset({"Sing"})}


def test_report_flags_features_absent_from_feats():
    """
    A group feature that does not exist in the token's FEATS is called out per record.
    """
    corpus_source = (
        "# sent_id = s\n"
        "# text = x\n"
        "1\tx\tx\tNOUN\t_\tNumber=Sing\t0\troot\t_\t_\n"
    )
    order = AnalysisOrder()
    order.register_group("X", {"Case": ["Nom"], "Number": ["Sing"]}, 2)
    order.add_word("s", "1", [NOM_SING], ["X"])
    corpus = solve(order).attach(conllu.load_from_string(corpus_source))
    report = corpus.report("s", "1")
    assert report.status == Status.OK
    (verdict,) = report.verdicts
    assert verdict.gid == "X"
    assert verdict.unknown_features == ("Case",)
    (combo,) = report.legal
    positions = {(p.feature, p.value): p.present for p in combo.positions}
    assert positions == {("Case", "Nom"): False, ("Number", "Sing"): True}


def test_legal_combos_and_feats_positions():
    """
    Each token exposes its truly legal combos and where they sit in the original FEATS.
    """
    corpus = solve(make_order()).attach(conllu.load_from_string(OLD_TABLE))
    report = corpus.report("case-number-1", "1")
    assert report.status == Status.OK
    assert [dict(combo.analysis) for combo in report.legal] == [ACC_PLUR, NOM_SING]
    for combo in report.legal:
        assert all(position.present for position in combo.positions)
        assert {p.feature for p in combo.positions} == {"Case", "Number"}


def test_attach_leaves_corpus_unmodified():
    """
    Overlaying the table changes nothing: forms, basic edges, DEPS, and empty nodes serialize
    back exactly as read.
    """
    corpus_source = (
        "# sent_id = s\n"
        "# text = a b c\n"
        "1\ta\ta\tNOUN\t_\tCase=Acc,Nom|Number=Plur,Sing\t2\tnsubj\t2:nsubj\t_\n"
        "2\tb\tb\tVERB\t_\tCase=Acc,Nom|Number=Plur,Sing\t0\troot\t0:root\t_\n"
        "2.1\tc\tc\tVERB\t_\tCase=Nom|Number=Sing\t2\tconj\t2:conj\t_\n"
    )
    sentences = conllu.load_from_string(corpus_source)
    order = AnalysisOrder()
    order.register_group("X", {"Case": ["Nom"], "Number": ["Sing"]}, 2)
    order.register_group("Y", {"Case": ["Acc"], "Number": ["Plur"]}, 2)
    order.add_word("s", "1", [NOM_SING, ACC_PLUR], ["X", "Y"])
    corpus = solve(order).attach(sentences)
    list(corpus.reports())
    assert conllu.serialize_sentence(sentences[0]) == corpus_source


def test_table_serialization_roundtrip(tmp_path):
    """
    A dumped table loads back exactly and still validates each token's claimed union.
    """
    table = solve(make_order())
    path = tmp_path / "analysis_table.json"
    table.dump(path)
    loaded = AnalysisTable.load(path)
    assert loaded.chosen == table.chosen
    assert loaded.cost == table.cost
    assert loaded.words == table.words
    assert loaded.groups == table.groups

    data = table.to_dict()
    data["words"][0]["claimed"] = ["X"]
    with pytest.raises(AnalysisError, match="union"):
        AnalysisTable.from_dict(data)


def test_order_serialization_roundtrip(tmp_path):
    """
    A dumped order loads back into an equal registration.
    """
    order = make_order()
    path = tmp_path / "order.json"
    order.dump(path)
    loaded = AnalysisOrder.load(path)
    assert loaded.groups == order.groups
    assert loaded.words == order.words
