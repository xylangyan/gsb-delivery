# Copyright (C) 2026 Breezy Developers
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

"""Tests for route-aware line provenance."""

import unittest

import patiencediff
from patiencediff import provenance
from patiencediff._patiencediff_py import PatienceSequenceMatcher_py


BOOK = {
    "base": ["开单", "摘要 X", "摘要 Y", "合计"],
    "route_a": ["开单", "摘要 Y", "合计"],
    "route_b": ["开单", "摘要 X", "合计"],
    "final": ["开单", "摘要 X", "摘要 Y", "合计"],
}
BOOK_EDGES = [
    ("base", "route_a"),
    ("route_a", "final"),
    ("base", "route_b"),
    ("route_b", "final"),
]


class BookletTests(unittest.TestCase):
    def setUp(self):
        self.graph = provenance.ProvenanceGraph(BOOK, BOOK_EDGES)
        self.routes = self.graph.routes("final", "base")

    def test_two_complete_routes(self):
        self.assertEqual(2, len(self.routes))
        self.assertEqual(
            ("base", "route_a", "final"), self.routes[0].versions
        )
        self.assertEqual(
            ("base", "route_b", "final"), self.routes[1].versions
        )

    def test_route_assignments(self):
        fragment = provenance.RouteFragment(versions=("route_a",))
        a = self.graph.query("final", [1, 2], source="base", fragment=fragment)
        self.assertTrue(a.determined)
        self.assertEqual(
            [
                (provenance.OriginRecord("final", 1), "摘要 X"),
                (provenance.OriginRecord("base", 2), "摘要 Y"),
            ],
            [(item.record, item.text) for item in self._only_points(a)],
        )

        fragment = provenance.RouteFragment(versions=("route_b",))
        b = self.graph.query("final", [1, 2], source="base", fragment=fragment)
        self.assertTrue(b.determined)
        self.assertEqual(
            [
                (provenance.OriginRecord("base", 1), "摘要 X"),
                (provenance.OriginRecord("final", 2), "摘要 Y"),
            ],
            [(item.record, item.text) for item in self._only_points(b)],
        )

    def test_both_points_are_pending_without_receipt(self):
        query = self.graph.query("final", [1, 2], source="base")
        self.assertEqual("pending", query.status)
        for finding in query.findings:
            self.assertFalse(finding.determined)
            self.assertEqual(2, len(finding.origins))
            self.assertEqual(2, len(finding.evidence))
            self.assertNotEqual(
                finding.evidence[0].origin_for(finding.line).record,
                finding.evidence[1].origin_for(finding.line).record,
            )

    def test_source_ticket_selects_route_b(self):
        query = self.graph.query(
            "final", [1, 2], source="base", tickets=[(1, "base", 1)]
        )
        self.assertEqual("determined", query.status)
        self.assertEqual(
            [("base", "route_b", "final")],
            [item.route.versions for item in query.evidence],
        )
        self.assertEqual(
            provenance.OriginRecord("base", 1),
            query.finding_for(1).origins[0].record,
        )
        self.assertEqual(
            provenance.OriginRecord("final", 2),
            query.finding_for(2).origins[0].record,
        )
        self.assertEqual(
            "registered",
            [
                point
                for point in query.finding_for(2).evidence[0].points
                if point.line == 2
            ][0].status,
        )

    def test_two_tickets_have_no_common_route(self):
        query = self.graph.query(
            "final",
            [],
            source="base",
            tickets=[(1, "base", 1), (2, "base", 2)],
        )
        self.assertEqual("no_common_route", query.status)
        self.assertEqual((1, 2), query.lines)
        self.assertEqual([], list(query.evidence))
        self.assertEqual(2, len(query.ticket_feasibility))
        first, second = query.ticket_feasibility
        self.assertEqual(
            [("base", "route_b", "final")],
            [item.route.versions for item in first.evidence],
        )
        self.assertEqual(
            [("base", "route_a", "final")],
            [item.route.versions for item in second.evidence],
        )

    def _only_points(self, query):
        self.assertEqual(1, len(query.evidence))
        return query.evidence[0].points


class DuplicateOccurrenceTests(unittest.TestCase):
    def test_new_occurrences_match_gaps(self):
        graph = provenance.ProvenanceGraph(
            {"base": ["开", "同", "尾"], "mid": ["开", "同", "同", "尾"]},
            [("base", "mid")],
        )
        self.assertEqual(
            (provenance.OriginRecord("mid", 2),),
            graph.new_occurrences("base", "mid"),
        )

    def test_identical_text_uses_actual_block(self):
        graph = provenance.ProvenanceGraph(
            {
                "base": ["开", "同", "同", "尾"],
                "mid": ["开", "同", "尾"],
                "final": ["开", "同", "尾"],
            },
            [("base", "mid"), ("mid", "final")],
        )
        # The actual matcher keeps base[0:2] and base[3], so the retained
        # "同" is base[1], not base[2].
        self.assertEqual(
            ((0, 0, 2), (3, 2, 1)), graph.edge_blocks("base", "mid")
        )
        route = graph.routes("final")[0]
        origin = graph.origin_at(route, 1)
        self.assertEqual(provenance.OriginRecord("base", 1), origin.record)

    def test_identical_text_can_be_newly_registered(self):
        graph = provenance.ProvenanceGraph(
            {
                "base": ["开", "同", "尾"],
                "mid": ["开", "同", "同", "尾"],
            },
            [("base", "mid")],
        )
        # The block keeps the first "同"; the second is new in mid.
        self.assertEqual(
            ((0, 0, 2), (2, 3, 1)), graph.edge_blocks("base", "mid")
        )
        result = graph.range_account("mid", 1, 3, source="base")
        self.assertEqual(1, len(result.accounts))
        account = result.accounts[0]
        self.assertEqual(
            [
                (1, 2, "base", 1, 2),
                (2, 3, "mid", 2, 3),
            ],
            [
                (
                    piece.target_start,
                    piece.target_end,
                    piece.origin_version,
                    piece.origin_start,
                    piece.origin_end,
                )
                for piece in account.pieces
            ],
        )
        collision = account.collisions[0]
        self.assertEqual("同", collision.text)
        self.assertEqual((1, 2), collision.target_lines)
        self.assertIn(
            provenance.OriginRecord("base", 1), collision.records
        )
        self.assertIn(
            provenance.OriginRecord("mid", 2), collision.records
        )


class RangeTests(unittest.TestCase):
    def test_booklet_range_accounts_do_not_mix_routes(self):
        graph = provenance.ProvenanceGraph(BOOK, BOOK_EDGES)
        result = graph.range_account("final", 0, 4, source="base")
        self.assertEqual("pending", result.status)
        self.assertEqual(2, len(result.accounts))
        for account in result.accounts:
            self.assertEqual(1, len(account.routes))
            self.assertEqual(4, sum(piece.length for piece in account.pieces))
            self.assertEqual(
                [0, 1, 2, 3],
                [
                    line
                    for piece in account.pieces
                    for line in range(piece.target_start, piece.target_end)
                ],
            )

    def test_range_account_with_one_route_is_determined(self):
        graph = provenance.ProvenanceGraph(BOOK, BOOK_EDGES)
        route = graph.routes("final", "base")[1]
        result = graph.range_account("final", 0, 4, route=route)
        self.assertEqual("determined", result.status)
        account = result.accounts[0]
        self.assertEqual(
            ("base", "route_b", "final"), account.routes[0].versions
        )
        self.assertEqual(
            [
                (0, 2, "base", 0, 2),
                (2, 3, "final", 2, 3),
                (3, 4, "base", 3, 4),
            ],
            [
                (
                    piece.target_start,
                    piece.target_end,
                    piece.origin_version,
                    piece.origin_start,
                    piece.origin_end,
                )
                for piece in account.pieces
            ],
        )

    def test_long_equal_block_is_one_span(self):
        text = [f"line {i}\n" for i in range(200)]
        graph = provenance.ProvenanceGraph(
            {"base": text, "final": text}, [("base", "final")]
        )
        route = graph.routes("final")[0]
        self.assertEqual(1, len(graph.route_spans(route)))
        result = graph.range_account("final", 0, 200, source="base")
        self.assertEqual(1, len(result.accounts[0].pieces))


class CacheTests(unittest.TestCase):
    def test_edge_blocks_reused_between_queries(self):
        graph = provenance.ProvenanceGraph(BOOK, BOOK_EDGES)
        calls = []
        original = PatienceSequenceMatcher_py

        class CountingMatcher(original):
            def __init__(self, *args, **kwargs):
                calls.append(args)
                super().__init__(*args, **kwargs)

        graph._matcher = CountingMatcher
        graph.query("final", [1, 2], source="base")
        first = len(calls)
        self.assertEqual(4, first)
        graph.query("final", [2, 3], source="base")
        graph.range_account("final", 0, 4, source="base")
        self.assertEqual(first, len(calls))

    def test_edge_verification_uses_original_matcher(self):
        graph = provenance.ProvenanceGraph(BOOK, BOOK_EDGES)
        self.assertTrue(graph.verify_all_edges())


class DiffCompatibilityTests(unittest.TestCase):
    def test_unified_diff_output_is_unchanged(self):
        old = ["开单\n", "摘要 X\n", "摘要 Y\n", "合计\n"]
        new = ["开单\n", "摘要 Y\n", "合计\n"]
        expected = [
            "--- \n",
            "+++ \n",
            "@@ -1,4 +1,3 @@\n",
            " 开单\n",
            "-摘要 X\n",
            " 摘要 Y\n",
            " 合计\n",
        ]
        self.assertEqual(
            expected,
            list(
                patiencediff.unified_diff(
                    old, new, sequencematcher=PatienceSequenceMatcher_py
                )
            ),
        )


class SourceSetTests(unittest.TestCase):
    def test_two_sources_are_ranked_together(self):
        graph = provenance.ProvenanceGraph(
            {
                "left": ["同"],
                "right": ["同"],
                "final": ["同"],
            },
            [("left", "final"), ("right", "final")],
        )
        query = graph.query("final", [0], sources=["left", "right"])
        self.assertEqual(("left", "right"), query.sources)
        finding = query.findings[0]
        self.assertFalse(finding.determined)
        self.assertEqual(
            {("left", 0), ("right", 0)},
            {origin.record.as_tuple() for origin in finding.origins},
        )
        self.assertEqual(2, len(finding.evidence))

    def test_single_source_property_raises_for_many(self):
        graph = provenance.ProvenanceGraph(
            {"left": ["同"], "right": ["同"], "final": ["同"]},
            [("left", "final"), ("right", "final")],
        )
        query = graph.query("final", [0], sources=["left", "right"])
        with self.assertRaises(provenance.AmbiguousSourceError):
            query.source


class FragmentTests(unittest.TestCase):
    def test_fragment_narrows_routes_without_reordering_history(self):
        graph = provenance.ProvenanceGraph(BOOK, BOOK_EDGES)
        fragment = provenance.RouteFragment(edges=(("route_b", "final"),))
        routes = graph.routes("final", "base", fragment)
        self.assertEqual(
            [("base", "route_b", "final")],
            [route.versions for route in routes],
        )

    def test_origin_fragment_keeps_route_that_carries_record(self):
        graph = provenance.ProvenanceGraph(BOOK, BOOK_EDGES)
        fragment = provenance.RouteFragment(
            origins=(provenance.OriginRecord("base", 2),)
        )
        routes = graph.routes("final", "base", fragment)
        self.assertEqual(
            [("base", "route_a", "final")],
            [route.versions for route in routes],
        )


class CliTests(unittest.TestCase):
    def test_cli_point_query(self):
        from patiencediff import roots

        document = {
            "versions": BOOK,
            "edges": [list(edge) for edge in BOOK_EDGES],
            "target": "final",
            "source": "base",
            "lines": [2],
        }
        import io
        import json
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".json") as handle:
            json.dump(document, handle)
            handle.flush()
            output = io.StringIO()
            old_stdout = roots.sys.stdout
            roots.sys.stdout = output
            try:
                self.assertEqual(0, roots.main([handle.name]))
            finally:
                roots.sys.stdout = old_stdout
        payload = json.loads(output.getvalue())
        self.assertEqual("pending", payload["status"])
        self.assertEqual([2], payload["lines"])



if __name__ == "__main__":
    unittest.main()
