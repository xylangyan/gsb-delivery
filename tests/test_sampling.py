import unittest
from textwrap import dedent

import pytest

from conllu import MergeProposal, SampleResult, SamplingError, parse, sample_sentence


def format_id(value):
    if isinstance(value, tuple):
        return "%d%s%d" % (value[0], value[1], value[2])
    return str(value)


def make_sentence(rows, metadata=None):
    data = []
    if metadata:
        data.extend("# %s = %s" % pair for pair in metadata.items())
    for row in rows:
        data.append("\t".join(format_id(value) if index == 0 else str(value)
                              for index, value in enumerate(row)))
    return parse("\n".join(data) + "\n\n")[0]


def plain_sentence(words, deps=None, empty=None, ranges=None):
    """Build 10-column CoNLL-U data from (id, form, head, deprel) tuples."""
    rows = []
    if ranges:
        rows.extend(ranges)
    for word_id, form, head, deprel in words:
        rows.append((word_id, form, form, "X", "_", "_", head, deprel, "_", "_"))
    if empty:
        rows.extend(empty)
    return make_sentence(rows)


class TestWorkedExample(unittest.TestCase):
    def make(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            (3, "c", "c", "X", "_", "_", 2, "dep", "1:ref", "_"),
            (4, "d", "d", "X", "_", "_", 3, "dep", "2:ref", "_"),
            ((2, ".", 1), "e", "e", "X", "_", "_", "_", "_", "2:enh", "_"),
        ]
        return make_sentence(rows)

    def proposals(self):
        from conllu.sampling import EnhancedEdge
        proposals = [MergeProposal(1, 2, "ab", 1), MergeProposal(3, 4, "cd", 3)]
        edges = [EnhancedEdge(3, 1, "ref"), EnhancedEdge(4, 2, "ref")]
        return proposals, edges

    def test_picks_first_group_and_renumbers(self):
        sentence = self.make()
        proposals, edges = self.proposals()
        result = sample_sentence(sentence, proposals, edges)

        self.assertIsInstance(result, SampleResult)
        self.assertEqual(result.selected, (proposals[0],))
        ordinary = [token for token in result.sentence if isinstance(token["id"], int)]
        self.assertEqual([token["id"] for token in ordinary], [1, 2, 3])
        self.assertEqual([token["form"] for token in ordinary], ["ab", "c", "d"])
        self.assertEqual([token["head"] for token in ordinary], [0, 1, 2])

    def test_empty_node_follows_merged_anchor(self):
        sentence = self.make()
        proposals, edges = self.proposals()
        result = sample_sentence(sentence, proposals, edges)

        ids = [token["id"] for token in result.sentence]
        self.assertEqual(ids, [1, (1, ".", 1), 2, 3])
        self.assertEqual(result.source_ledger.destination_of((2, ".", 1)), (1, ".", 1))

    def test_both_refs_stay_independent(self):
        sentence = self.make()
        proposals, edges = self.proposals()
        result = sample_sentence(sentence, proposals, edges)

        self.assertEqual(result.review_ledger.triples, [(2, 1, "ref"), (3, 1, "ref")])
        by_id = {token["id"]: token for token in result.sentence}
        self.assertEqual(by_id[2]["deps"], [("ref", 1)])
        self.assertEqual(by_id[3]["deps"], [("ref", 1)])

    def test_second_group_alone(self):
        sentence = self.make()
        proposals, edges = self.proposals()
        result = sample_sentence(sentence, [proposals[1]], edges)

        ordinary = [token for token in result.sentence if isinstance(token["id"], int)]
        self.assertEqual([token["id"] for token in ordinary], [1, 2, 3])
        self.assertEqual(result.review_ledger.triples, [(3, 1, "ref"), (3, 2, "ref")])

    def test_serialization_reads_back_with_native_parser(self):
        sentence = self.make()
        proposals, edges = self.proposals()
        result = sample_sentence(sentence, proposals, edges)

        reread = parse(result.serialize())[0]
        self.assertEqual([token["id"] for token in reread], [1, (1, ".", 1), 2, 3])
        self.assertEqual(
            [token["head"] for token in reread if isinstance(token["id"], int)],
            [0, 1, 2],
        )
        tree = reread.to_tree()
        self.assertEqual(tree.token["id"], 1)
        self.assertEqual(
            tree.serialize(),
            "1\tab\ta\tX\t_\t_\t0\troot\t_\t_\n"
            "2\tc\tc\tX\t_\t_\t1\tdep\t1:ref\t_\n"
            "3\td\td\tX\t_\t_\t2\tdep\t1:ref\t_\n\n",
        )


class TestSelection(unittest.TestCase):
    def test_overlapping_proposals_are_never_combined(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 3, "dep"),
            (3, "c", 4, "dep"),
            (4, "d", 1, "dep"),
        ])
        proposals = [MergeProposal(2, 3, "bc", 3), MergeProposal(3, 4, "cd", 4)]
        result = sample_sentence(sentence, proposals)
        self.assertEqual(result.selected, (proposals[0],))
        self.assertEqual(len([t for t in result.sentence if isinstance(t["id"], int)]), 3)

    def test_ties_follow_registration_order(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
            (3, "c", 2, "dep"),
            (4, "d", 3, "dep"),
        ])
        proposals = [MergeProposal(2, 3, "bc", 2), MergeProposal(1, 2, "ab", 1)]
        result = sample_sentence(sentence, proposals)

        # 1-2 and 2-3 overlap; both save one line.  Registration order decides.
        self.assertEqual(result.selected, (proposals[0],))

    def test_representative_must_join_group_in_reverse(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 3, "dep"),
            (3, "c", 2, "dep"),
        ])
        with self.assertRaises(SamplingError):
            sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])

    def test_representative_may_be_root(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
        ])
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])
        self.assertEqual(result.sentence[0]["head"], 0)

    def test_representative_head_may_leave_group(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
            (3, "c", 2, "dep"),
            (4, "d", 3, "dep"),
        ])
        result = sample_sentence(sentence, [MergeProposal(2, 3, "bc", 2)])
        products = [t for t in result.sentence if isinstance(t["id"], int)]
        self.assertEqual([(t["id"], t["head"]) for t in products], [(1, 0), (2, 1), (3, 2)])
        self.assertEqual([t["form"] for t in products], ["a", "bc", "d"])
        self.assertEqual(products[1]["head"], 1)

    def test_group_must_be_connected_in_basic_tree(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
            (3, "c", 1, "dep"),
        ])
        with self.assertRaises(SamplingError):
            sample_sentence(sentence, [MergeProposal(2, 3, "bc", 2)])


class TestSources(unittest.TestCase):
    def test_merged_word_and_internal_edge_are_recorded(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
            (3, "c", 2, "dep"),
        ])
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])

        source = result.source_ledger
        self.assertEqual(source.destination_of(1), 1)
        self.assertEqual(source.destination_of(2), 1)
        self.assertEqual(
            [(entry.original_dependent, entry.original_head) for entry in source.edges()],
            [(2, 1)],
        )

    def test_cross_group_basic_head_follows_product_number(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
            (3, "c", 2, "dep"),
            (4, "d", 1, "dep"),
        ])
        result = sample_sentence(sentence, [MergeProposal(2, 3, "bc", 2)])
        products = {t["id"]: t for t in result.sentence if isinstance(t["id"], int)}
        self.assertEqual(products[2]["head"], 1)
        self.assertEqual(products[3]["head"], 1)

    def test_original_deps_heuristic_still_works(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
            (3, "c", 2, "dep"),
            (4, "d", 3, "dep"),
        ])
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])

        by_source = {
            entry.original_dependent: entry
            for entry in result.source_ledger.edges()
            if entry.original_dependent is not None
        }
        self.assertEqual(by_source[2].original_head, 1)


class TestEmptyNodes(unittest.TestCase):
    def test_empty_nodes_keep_order_and_renumber_decimals(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            ((2, ".", 1), "e1", "e1", "X", "_", "_", "_", "_", "_", "_"),
            ((2, ".", 3), "e3", "e3", "X", "_", "_", "_", "_", "_", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])

        empty_lines = [t for t in result.sentence if isinstance(t["id"], tuple)]
        self.assertEqual([t["id"] for t in empty_lines], [(1, ".", 1), (1, ".", 2)])
        self.assertEqual([t["form"] for t in empty_lines], ["e1", "e3"])

    def test_empty_anchor_merge_keeps_enhanced_head(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            ((2, ".", 1), "e", "e", "X", "_", "_", "_", "_", "2:enh", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])
        empty = [t for t in result.sentence if isinstance(t["id"], tuple)][0]
        self.assertEqual(empty["id"], (1, ".", 1))
        self.assertEqual(empty["deps"], [("enh", 1)])

    def test_empty_to_empty_edge_is_renumbered(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            ((2, ".", 1), "e1", "e1", "X", "_", "_", "_", "_", "2.3:enh", "_"),
            ((2, ".", 3), "e3", "e3", "X", "_", "_", "_", "_", "_", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])
        empty = {t["id"]: t for t in result.sentence if isinstance(t["id"], tuple)}
        self.assertEqual(empty[(1, ".", 1)]["deps"], [("enh", (1, ".", 2))])


class TestRanges(unittest.TestCase):
    def test_range_is_renumbered_against_product_words(self):
        rows = [
            ((1, "-", 2), "a b", "_", "_", "_", "_", "_", "_", "_", "_"),
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            (3, "c", "c", "X", "_", "_", 2, "dep", "_", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])
        ids = [t["id"] for t in result.sentence]
        # The range shrank to the single product word, so it only remains in
        # the source ledger and no ordinary alive range line is emitted.
        self.assertEqual(ids, [1, 2])
        entry = result.source_ledger.entry_for((1, "-", 2))
        self.assertEqual(entry.action, "collapsed")

    def test_fully_merged_range_only_lives_in_source_ledger(self):
        rows = [
            ((2, "-", 3), "b c", "_", "_", "_", "_", "_", "_", "_", "_"),
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            (3, "c", "c", "X", "_", "_", 2, "dep", "_", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(2, 3, "bc", 2)])
        self.assertNotIn((1, "-", 2), [t["id"] for t in result.sentence])
        entry = result.source_ledger.entry_for((2, "-", 3))
        self.assertEqual(entry.action, "collapsed")

    def test_candidate_cannot_cut_a_range(self):
        rows = [
            ((1, "-", 2), "a b", "_", "_", "_", "_", "_", "_", "_", "_"),
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            (3, "c", "c", "X", "_", "_", 2, "dep", "_", "_"),
        ]
        sentence = make_sentence(rows)
        with self.assertRaises(SamplingError):
            sample_sentence(sentence, [MergeProposal(2, 3, "bc", 2)])

    def test_range_that_spans_groups_is_kept(self):
        rows = [
            ((2, "-", 4), "b c d", "_", "_", "_", "_", "_", "_", "_", "_"),
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            (3, "c", "c", "X", "_", "_", 2, "dep", "_", "_"),
            (4, "d", "d", "X", "_", "_", 3, "dep", "_", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(2, 3, "bc", 2)])
        self.assertEqual([t["id"] for t in result.sentence], [1, (2, "-", 3), 2, 3])
        entry = result.source_ledger.entry_for((2, "-", 4))
        self.assertEqual(entry.destination, (2, "-", 3))


class TestEnhancedEdges(unittest.TestCase):
    def test_circled_edge_must_start_as_an_original_edge(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
        ])
        with self.assertRaises(SamplingError):
            sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)], [(2, 1, "not-there")])

    def test_circled_edges_cannot_collapse_to_one_entry(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
            (3, "c", 1, "dep"),
        ])
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "1:ref", "_"),
            (3, "c", "c", "X", "_", "_", 1, "dep", "1:ref", "_"),
        ]
        sentence = make_sentence(rows)
        with self.assertRaises(SamplingError):
            sample_sentence(sentence, [MergeProposal(2, 3, "bc", 2), MergeProposal(1, 1, "a", 1)],
                            [(2, 1, "ref"), (3, 1, "ref")])

    def test_circled_edge_cannot_become_self_loop(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "2:ref", "_"),
        ]
        sentence = make_sentence(rows)
        with self.assertRaises(SamplingError):
            sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)], [(2, 2, "self")])

    def test_internal_and_duplicate_edges_are_folded_to_source_ledger(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "1:ref", "_"),
            (3, "c", "c", "X", "_", "_", 2, "dep", "1:ref", "_"),
            (4, "d", "d", "X", "_", "_", 3, "dep", "1:ref", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(
            sentence, [MergeProposal(1, 2, "ab", 1), MergeProposal(3, 4, "cd", 3)]
        )
        reasons = [entry.reason for entry in result.source_ledger.edges()]
        self.assertIn("internal", reasons)
        self.assertIn("duplicate", reasons)

    def test_uncircled_edges_still_reach_deps(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "_", "_"),
            (3, "c", "c", "X", "_", "_", 2, "dep", "1:extra", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])
        by_id = {t["id"]: t for t in result.sentence}
        self.assertEqual(by_id[2]["deps"], [("extra", 1)])
        self.assertEqual(result.review_ledger, [])

    def test_review_entry_records_original_endpoints(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "1:ref", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(2, 2, "b", 2)], [(2, 1, "ref")])
        entry = result.review_ledger[0]
        self.assertEqual(entry.triple, (2, 1, "ref"))
        self.assertEqual(entry.original_dependent, 2)
        self.assertEqual(entry.original_head, 1)


class TestNormalParsingUnchanged(unittest.TestCase):
    def test_parse_serialize_still_round_trips(self):
        text = dedent("""\
            1\tThe\tthe\tDET\tDT\t_\t2\tdet\t_\t_
            2\tdog\tdog\tNOUN\tNN\t_\t0\troot\t_\t_

        """)
        self.assertEqual(parse(text)[0].serialize(), text)

    def test_range_and_empty_are_not_consumed_by_parse_tree(self):
        text = dedent("""\
            1-2\tican't\t_\t_\t_\t_\t_\t_\t_\t_
            1\tI\tI\tPRON\tPRP\t_\t2\tnsubj\t_\t_
            2\tcan't\tcan\tVERB\tMD\t_\t0\troot\t_\t_
            2.1\tnot\tnot\tPART\tRB\t_\t_\t_\t2:neg\t_

        """)
        tokenlist = parse(text)[0]
        self.assertEqual(
            [token["id"] for token in tokenlist],
            [(1, "-", 2), 1, 2, (2, ".", 1)],
        )
        self.assertEqual(tokenlist.serialize(), text)


class TestInputForms(unittest.TestCase):
    def test_tuples_and_dicts_are_accepted(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
        ])
        by_tuple = sample_sentence(sentence, [(1, 2, "ab", 1)])
        by_dict = sample_sentence(sentence, [{"start": 1, "end": 2, "form": "ab", "representative": 1}])
        self.assertEqual(by_tuple.serialize(), by_dict.serialize())

    def test_proposal_words_form(self):
        proposal = MergeProposal(words=[1, 2, 3], form="abc", representative=3)
        self.assertEqual(proposal.words, (1, 2, 3))
        self.assertEqual(proposal.representative, 3)

    def test_invalid_proposals_are_rejected(self):
        with self.assertRaises(SamplingError):
            MergeProposal(2, 1, "x", 2)
        with self.assertRaises(SamplingError):
            MergeProposal(1, 2, "x", 3)
        with self.assertRaises(SamplingError):
            MergeProposal(words=[1, 3], form="x", representative=1)

    def test_sample_corpus(self):
        from conllu import sample_corpus

        sentences = [
            plain_sentence([(1, "a", 0, "root"), (2, "b", 1, "dep")]),
            plain_sentence([(1, "c", 0, "root"), (2, "d", 1, "dep")]),
        ]
        results = sample_corpus(sentences, [[MergeProposal(1, 2, "ab", 1)], []])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].sentence[0]["form"], "ab")
        self.assertEqual(results[1].sentence[0]["form"], "c")

    def test_no_selection_keeps_everything(self):
        sentence = plain_sentence([
            (1, "a", 0, "root"),
            (2, "b", 1, "dep"),
        ])
        result = sample_sentence(sentence, [])
        self.assertEqual([t["id"] for t in result.sentence], [1, 2])
        self.assertEqual(result.selected, ())


class TestEnhancedToEmptyNodes(unittest.TestCase):
    def test_deps_to_empty_node_renumbers_and_reads_back(self):
        rows = [
            (1, "a", "a", "X", "_", "_", 0, "root", "_", "_"),
            (2, "b", "b", "X", "_", "_", 1, "dep", "2.3:ref", "_"),
            ((2, ".", 1), "e1", "e1", "X", "_", "_", "_", "_", "_", "_"),
            ((2, ".", 3), "e3", "e3", "X", "_", "_", "_", "_", "_", "_"),
        ]
        sentence = make_sentence(rows)
        result = sample_sentence(sentence, [MergeProposal(1, 2, "ab", 1)])
        self.assertEqual(result.sentence[0]["deps"], [("ref", (1, ".", 2))])
        reread = parse(result.serialize())[0]
        self.assertEqual(reread[0]["deps"], [("ref", (1, ".", 2))])
