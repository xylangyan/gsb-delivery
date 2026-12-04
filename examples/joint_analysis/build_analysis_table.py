#
# Build the joint analysis table for the two-token Case/Number check.
#
# The old CoNLL-U table (old_table.conllu) is read with pyconll exactly as before; the order
# (order.json) registers the feature groups X, Y, Z, W with their costs and lists, per ordinary
# token, the exact approved analyses and the groups the token may claim. The solved table is
# written to analysis_table.json, and a variant with group Z withdrawn is printed for comparison.
#
# Format
#   build_analysis_table.py
#

from pathlib import Path

from pyconll.analysis import AnalysisOrder, WordReport, solve
from pyconll.conllu import conllu

HERE = Path(__file__).resolve().parent


def print_report(report: WordReport) -> None:
    """
    Print one token's legal combos and the verdict of every registered group.
    """
    print(f"  {report.sentence}:{report.token} [{report.status}]")
    for combo in report.legal:
        slots = ", ".join(
            f"{p.feature}={p.value}{'' if p.present else ' (not in FEATS)'}"
            for p in combo.positions
        )
        print(f"    legal: {slots}")
    for verdict in report.verdicts:
        mark = "claimed" if verdict.claimed else "not claimed"
        print(f"    group {verdict.gid} ({mark}):")
        for analysis in verdict.extra:
            print(f"      carries unapproved: {dict(analysis)}")
        for analysis in verdict.missing:
            print(f"      misses approved:    {dict(analysis)}")
        for feature in verdict.unknown_features:
            print(f"      feature absent from FEATS: {feature}")


def restrict_order(order: AnalysisOrder, tokens=(), without_groups=()) -> AnalysisOrder:
    """
    Create a variant of an order limited to some tokens and without some groups.
    """
    variant = AnalysisOrder()
    dropped = set(without_groups)
    for gid, group in order.groups.items():
        if gid not in dropped:
            variant.register_group(gid, dict(group.columns), group.cost)
    for word in order.words:
        if not tokens or word.token in tokens:
            gids = [gid for gid in word.groups if gid not in dropped]
            variant.add_word(word.sentence, word.token, [dict(a) for a in word.approved], gids)
    return variant


def main() -> None:
    """
    Solve the joint order, write the analysis table, and compare the Z-withdrawn variant.
    """
    sentences = conllu.load_from_file(HERE / "old_table.conllu")
    order = AnalysisOrder.load(HERE / "order.json")

    table = solve(order)
    table.dump(HERE / "analysis_table.json")
    print(f"joint cover: groups {table.chosen}, cost {table.cost}")
    for report in table.attach(sentences).reports():
        print_report(report)

    solo_table = solve(restrict_order(order, tokens=("2",)))
    print(f"token 2 alone: groups {solo_table.chosen}, cost {solo_table.cost}")

    variant_table = solve(restrict_order(order, without_groups=("Z",)))
    print(f"with Z withdrawn: groups {variant_table.chosen}, cost {variant_table.cost}")
    for report in variant_table.attach(sentences).reports():
        print_report(report)


if __name__ == "__main__":
    main()
