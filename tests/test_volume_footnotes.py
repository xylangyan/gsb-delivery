import re
from unittest import TestCase

from mistune import BlockState, create_markdown
from mistune.plugins.footnotes import (
    STATUS_BORROWED,
    STATUS_LOCAL,
    STATUS_UNAPPROVED,
    STATUS_UNDEFINED,
    begin_volume,
    cite_ref_anchor,
    end_volume,
    footnote_anchor,
    footnote_definition,
    footnote_statuses,
    merge_volumes,
    permit_footnote_borrow,
)


def _ids(html):
    return set(re.findall(r'id="([^"]+)"', html))


def _hrefs(html):
    return set(re.findall(r'href="#([^"]+)"', html))


VOLUME_A = (
    "Alpha paragraph [^note]. Alpha shared [^shared].\n\n"
    "[^note]: Alpha local note.\n\n"
    "[^shared]: Alpha shared note.\n\n"
    "[^private]: Alpha private note.\n"
)
VOLUME_B = (
    "Beta local [^note]. Beta borrows [^shared].\n"
    "Beta unapproved [^private]. Beta missing [^ghost].\n"
    "Literal code `[^note]` stays.\n\n"
    "[^note]: Beta local note.\n"
)


class TestMergedVolumeFootnotes(TestCase):
    def setUp(self):
        self.md = create_markdown(escape=False, plugins=["footnotes"])

    def test_same_named_local_notes_keep_separate_namespaces(self):
        html, state = merge_volumes(self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)])

        a_anchor = footnote_anchor("vol-a", "note")
        b_anchor = footnote_anchor("vol-b", "note")
        self.assertIn('id="' + a_anchor + '"', html)
        self.assertIn('id="' + b_anchor + '"', html)
        # each citation points at its own volume's definition
        self.assertIn('href="#' + a_anchor + '"', html)
        self.assertIn('href="#' + b_anchor + '"', html)
        self.assertIn("Alpha local note.", html)
        self.assertIn("Beta local note.", html)

        statuses = footnote_statuses(state)
        local = {(r["volume"], r["key"], r["status"]) for r in statuses if r["key"] == "NOTE"}
        self.assertEqual(
            local,
            {("vol-a", "NOTE", STATUS_LOCAL), ("vol-b", "NOTE", STATUS_LOCAL)},
        )

    def test_every_original_citation_gets_a_status_record(self):
        _, state = merge_volumes(self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)])
        keys = {(r["volume"], r["key"]) for r in footnote_statuses(state)}
        self.assertIn(("vol-a", "NOTE"), keys)
        self.assertIn(("vol-b", "SHARED"), keys)
        self.assertIn(("vol-b", "PRIVATE"), keys)
        self.assertIn(("vol-b", "GHOST"), keys)

    def test_borrow_requires_permit_and_stays_literal_without_one(self):
        html, state = merge_volumes(self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)])

        # the unapproved and undefined cross-volume citations stay visible text
        self.assertNotIn('<a href="#' + footnote_anchor("vol-a", "private") + '">', html)
        self.assertIn("[^private]", html)
        self.assertIn("[^ghost]", html)
        statuses = {(r["key"], r["status"]) for r in footnote_statuses(state)}
        self.assertIn(("PRIVATE", STATUS_UNAPPROVED), statuses)
        self.assertIn(("GHOST", STATUS_UNDEFINED), statuses)

    def test_permitted_borrow_resolves_to_owner_anchor(self):
        permits = {"vol-a": {"shared": ["vol-b"]}}
        html, state = merge_volumes(
            self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)], permits
        )

        owner_anchor = footnote_anchor("vol-a", "shared")
        self.assertIn('href="#' + owner_anchor + '"', html)
        self.assertIn("Alpha shared note.", html)
        borrowed = [r for r in footnote_statuses(state) if r["key"] == "SHARED"]
        self.assertEqual(
            {(r["volume"], r["status"]) for r in borrowed},
            {("vol-a", STATUS_LOCAL), ("vol-b", STATUS_BORROWED)},
        )
        # the borrowed definition's back-link returns to the borrower volume
        borrower_ref = cite_ref_anchor("vol-b", "shared", 1)
        self.assertIn('href="#' + borrower_ref + '"', html)

    def test_code_span_keeps_literal_footnote_marker(self):
        html, _ = merge_volumes(self.md, [("vol-b", VOLUME_B)])
        self.assertIn("<code>[^note]</code>", html)

    def test_all_anchors_and_back_links_resolve_in_page(self):
        permits = {"vol-a": {"shared": ["vol-b"]}}
        html, _ = merge_volumes(
            self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)], permits
        )
        ids = _ids(html)
        for target in _hrefs(html):
            self.assertIn(target, ids)

    def test_duplicate_citations_get_unique_in_volume_anchors(self):
        source = "First [^note]. Second [^note].\n\n[^note]: repeated.\n"
        html, _ = merge_volumes(self.md, [("vol-a", source)])
        refs = set(re.findall(r'id="(fnref-vol-a-note-\d+)"', html))
        self.assertEqual(refs, {"fnref-vol-a-note-1", "fnref-vol-a-note-2"})
        self.assertIn('href="#' + footnote_anchor("vol-a", "note") + '"', html)

    def test_anchors_survive_volume_reorder(self):
        permits = {"vol-a": {"shared": ["vol-b"]}}
        first, _ = merge_volumes(
            self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)], permits
        )
        reversed_order, _ = merge_volumes(
            self.md, [("vol-b", VOLUME_B), ("vol-a", VOLUME_A)], permits
        )
        self.assertEqual(_ids(first), _ids(reversed_order))
        # a borrower rendered first still resolves the foreign definition
        self.assertIn('href="#' + footnote_anchor("vol-a", "shared") + '"', reversed_order)

    def test_withdrawing_a_permit_only_changes_related_citations(self):
        permits = {"vol-a": {"shared": ["vol-b"]}}
        approved, _ = merge_volumes(
            self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)], permits
        )
        withdrawn, _ = merge_volumes(self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)])

        def unrelated(html):
            return {anchor for anchor in _ids(html) if "shared" not in anchor}

        self.assertEqual(unrelated(approved), unrelated(withdrawn))
        # the borrower's citation falls back to visible text; the owner's own
        # local citation of the same note is untouched
        self.assertIn("Beta borrows [^shared].", withdrawn)
        self.assertNotIn('id="' + cite_ref_anchor("vol-b", "shared", 1) + '"', withdrawn)
        self.assertIn('id="' + cite_ref_anchor("vol-a", "shared", 1) + '"', withdrawn)

    def test_local_definitions_are_queryable_per_volume(self):
        _, state = merge_volumes(self.md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)])
        alpha = footnote_definition(state, "vol-a", "note")
        beta = footnote_definition(state, "vol-b", "note")
        self.assertIsNotNone(alpha)
        self.assertIsNotNone(beta)
        self.assertEqual(alpha["anchor"], footnote_anchor("vol-a", "note"))
        self.assertEqual(beta["anchor"], footnote_anchor("vol-b", "note"))
        self.assertIn("Alpha local note.", alpha["text"])
        self.assertIsNone(footnote_definition(state, "vol-a", "missing"))

    def test_works_with_speedup_plugin(self):
        md = create_markdown(escape=False, plugins=["footnotes", "speedup"])
        permits = {"vol-a": {"shared": ["vol-b"]}}
        html, _ = merge_volumes(
            md, [("vol-a", VOLUME_A), ("vol-b", VOLUME_B)], permits
        )
        self.assertIn('href="#' + footnote_anchor("vol-a", "shared") + '"', html)
        self.assertEqual(_hrefs(html) - _ids(html), set())


class TestManualVolumeScope(TestCase):
    def test_begin_and_end_volume_isolate_definitions(self):
        md = create_markdown(escape=False, plugins=["footnotes"])
        state = BlockState()
        permit_footnote_borrow(state, "vol-a", "shared", ["vol-b"])

        begin_volume(state, "vol-a")
        child_a = state.child_state("Alpha [^note].\n\n[^note]: A note.\n\n[^shared]: S.\n")
        md.block.parse(child_a)
        end_volume(state, "vol-a")

        begin_volume(state, "vol-b")
        child_b = state.child_state("Beta [^note] [^shared].\n\n[^note]: B note.\n")
        md.block.parse(child_b)
        end_volume(state, "vol-b")

        begin_volume(state, "vol-a")
        rendered_a = md.render_state(child_a)
        end_volume(state, "vol-a")
        begin_volume(state, "vol-b")
        rendered_b = md.render_state(child_b)
        end_volume(state, "vol-b")

        self.assertIn('id="' + cite_ref_anchor("vol-a", "note", 1) + '"', rendered_a)
        self.assertIn('href="#' + footnote_anchor("vol-a", "shared") + '"', rendered_b)
        statuses = {(r["volume"], r["key"], r["status"]) for r in footnote_statuses(state)}
        self.assertIn(("vol-b", "SHARED", STATUS_BORROWED), statuses)


class TestLegacyFootnotesUnchanged(TestCase):
    def test_single_document_keeps_numeric_anchors(self):
        md = create_markdown(escape=False, plugins=["footnotes"])
        html = md("Text [^1].\n\n[^1]: legacy note.\n")
        self.assertIn('id="fnref-1"', html)
        self.assertIn('id="fn-1"', html)
        self.assertIn('href="#fn-1"', html)
        self.assertIn('href="#fnref-1"', html)
        self.assertNotIn("data-footnote-status", html)

    def test_undefined_marker_stays_literal(self):
        md = create_markdown(escape=False, plugins=["footnotes"])
        html = md("none [^1]\n")
        self.assertEqual(html, "<p>none [^1]</p>\n")
