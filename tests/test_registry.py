"""Registry tests for the archived-page handoff ledger.

These tests are fully offline: the registry only reconstructs chains from
documents that are already present and must never fetch a missing URL.
"""

# pypi
import pytest
import requests

# local
import metadata_parser
from metadata_parser.registry import ArchiveGroup
from metadata_parser.registry import Declaration
from metadata_parser.registry import HandoffLine
from metadata_parser.registry import HandoffOption
from metadata_parser.registry import Registry
from metadata_parser.registry import STATUS_RESOLVED
from metadata_parser.registry import STATUS_UNRESOLVED
from metadata_parser.registry import build_page
from metadata_parser.registry import build_pages


BASE = "http://archive.local"
P = BASE + "/new/p.html"
Q = BASE + "/new/q.html"
R = BASE + "/new/r.html"
S = BASE + "/new/s.html"
U = BASE + "/new/u.html"
OLD_P = BASE + "/old/p.html"
OLD_Q = BASE + "/old/q.html"
GHOST = BASE + "/new/ghost.html"

# P only declares a relative canonical that must resolve inside /new.
P_HTML = '<html><head><link rel="canonical" href="q.html"></head></html>'
# Q's primary canonical points back at P; its secondary og:url points at R.
Q_HTML = (
    '<html><head>'
    '<link rel="canonical" href="p.html">'
    '<meta property="og:url" content="r.html">'
    "</head></html>"
)
# R is a fully described homepage with no further declarations.
R_HTML = "<html><head><title>Home R</title></head><body>complete record</body></html>"
# S can only leave through Q.
S_HTML = '<html><head><link rel="canonical" href="q.html"></head></html>'
U_HTML = "<html><head><title>Home U</title></head><body>complete record</body></html>"
# A genuinely archived copy living in a different response directory.  It carries
# the same relative link text as Q but is a separate piece of evidence.
OLD_Q_HTML = (
    '<html><head>'
    '<link rel="canonical" href="p.html">'
    '<meta property="og:url" content="r.html">'
    "</head></html>"
)
OLD_P_HTML = P_HTML
# Points at a distinct URL that was never archived; it must not be pulled.
GHOST_HTML = '<html><head><link rel="canonical" href="missing.html"></head></html>'


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def unexpected_fetch(*args, **kwargs):
        pytest.fail("the registry must never fetch an unarchived URL")

    monkeypatch.setattr(requests.Session, "get", unexpected_fetch)
    if metadata_parser.USE_TLDEXTRACT:
        extract = metadata_parser.tldextract.TLDExtract(
            suffix_list_urls=(), cache_dir=None
        )
        monkeypatch.setattr(metadata_parser.tldextract, "extract", extract)


def make_documents():
    return {
        P: P_HTML,
        Q: Q_HTML,
        R: R_HTML,
        S: S_HTML,
        U: U_HTML,
        OLD_P: OLD_P_HTML,
        OLD_Q: OLD_Q_HTML,
        GHOST: GHOST_HTML,
    }


def make_lines():
    # canonical is the first/primary option, og:url the secondary one.  The
    # secondary declaration is given the cheaper price.
    options = (
        HandoffOption(kind="canonical", cost=5),
        HandoffOption(kind="og:url", cost=2),
    )
    return (
        HandoffLine(entry_url=P, archive="G1", options=options),
        HandoffLine(entry_url=S, archive="G1", options=options),
    )


def make_registry(groups=None, lines=None):
    pages = build_pages(make_documents())
    if groups is None:
        groups = [ArchiveGroup("G1", homepages={R})]
    if lines is None:
        lines = make_lines()
    return Registry(pages, groups, lines)


# --------------------------------------------------------------------------
# independent declarations resolved in each page's own response context
# --------------------------------------------------------------------------

def test_relative_declaration_uses_local_response_context():
    pages = build_pages(make_documents())
    p_canonical = pages[P].declaration("canonical")
    assert isinstance(p_canonical, Declaration)
    # The relative "q.html" is answered by P's own /new directory, never /old.
    assert p_canonical.target_raw == "q.html"
    assert p_canonical.target_url == Q


def test_same_link_text_in_two_directories_is_distinct_evidence():
    pages = build_pages(make_documents())
    new_q = pages[Q].declaration("canonical")
    old_q = pages[OLD_Q].declaration("canonical")
    # Identical raw text, but each resolves against its own response URL.
    assert new_q.target_raw == old_q.target_raw == "p.html"
    assert new_q.target_url == P
    assert old_q.target_url == OLD_P
    assert new_q.target_url != old_q.target_url
    assert pages[Q].actual_url != pages[OLD_Q].actual_url


def test_q_declarations_are_independent_sources():
    pages = build_pages(make_documents())
    q = pages[Q]
    assert q.declaration("canonical").target_url == P
    assert q.declaration("og:url").target_url == R


def test_homepage_without_declarations_has_none():
    pages = build_pages(make_documents())
    assert pages[R].declarations == ()


# --------------------------------------------------------------------------
# least-cost legal chains ending on an approved, documented homepage
# --------------------------------------------------------------------------

def test_p_uses_primary_then_q_secondary_and_reaches_r_in_two_links():
    registry = make_registry()
    entry = registry.query(P)
    assert entry.status == STATUS_RESOLVED
    assert entry.home == R
    assert entry.total_cost == 7
    assert [(link.page_url, link.kind, link.target_url) for link in entry.links] == [
        (P, "canonical", Q),
        (Q, "og:url", R),
    ]
    assert entry.declaration_kinds == ("canonical", "og:url")


def test_s_reaches_r_only_through_q():
    registry = make_registry()
    entry = registry.query(S)
    assert entry.status == STATUS_RESOLVED
    assert entry.home == R
    assert [(link.page_url, link.kind) for link in entry.links] == [
        (S, "canonical"),
        (Q, "og:url"),
    ]


def test_ledger_contains_one_entry_per_line_and_is_queryable():
    registry = make_registry()
    entries = registry.ledger()
    assert {entry.entry_url for entry in entries} == {P, S}
    assert all(entry.home == R for entry in entries)


def test_cheapest_available_declaration_is_selected_per_page():
    # At Q both declarations exist; the cheaper secondary og:url wins.  At P
    # only the canonical exists, so the primary is used despite its higher price.
    registry = make_registry()
    p_entry = registry.query(P)
    q_hop = next(link for link in p_entry.links if link.page_url == Q)
    p_hop = next(link for link in p_entry.links if link.page_url == P)
    assert q_hop.kind == "og:url" and q_hop.cost == 2
    assert p_hop.kind == "canonical" and p_hop.cost == 5


def test_equal_cost_keeps_handoff_declaration_order():
    pages = build_pages(make_documents())
    # Both of Q's declarations lead to a permitted, documented homepage at the
    # same price, so the handoff's declaration order must break the tie.
    group = ArchiveGroup("G1", homepages={P, R})
    options = (
        HandoffOption(kind="canonical", cost=3),
        HandoffOption(kind="og:url", cost=3),
    )
    line = HandoffLine(entry_url=Q, archive="G1", options=options)
    registry = Registry(pages, [group], [line])
    entry = registry.query(Q)
    assert entry.status == STATUS_RESOLVED
    # canonical precedes og:url in the handoff, so its homepage (P) wins.
    assert entry.home == P
    assert entry.declaration_kinds == ("canonical",)
    assert entry.total_cost == 3


# --------------------------------------------------------------------------
# archive boundaries: no fetching, no cross-directory substitution
# --------------------------------------------------------------------------

def test_unarchived_target_is_not_fetched():
    pages = build_pages(make_documents())
    missing = BASE + "/new/missing.html"
    assert missing not in pages
    group = ArchiveGroup("G1", homepages=set())
    line = HandoffLine(
        entry_url=GHOST,
        archive="G1",
        options=(HandoffOption(kind="canonical", cost=1),),
    )
    registry = Registry(pages, [group], [line])
    entry = registry.query(GHOST)
    assert entry.status == STATUS_UNRESOLVED
    assert entry.home is None
    # No legal chain exists, so no hops are signed and the unarchived target is
    # never pulled into the archive to manufacture one (the autouse fixture
    # fails the test if any network fetch is attempted).
    assert entry.links == ()
    assert missing not in registry.pages


def test_archived_old_copy_cannot_resolve_p_relative_name():
    registry = make_registry()
    entry = registry.query(P)
    # The chain's first hop lands on the /new Q, never the /old archive copy.
    assert entry.links[0].target_url == Q
    assert all(link.page_url != OLD_Q for link in entry.links)


def test_entry_page_must_be_archived():
    pages = build_pages(make_documents())
    group = ArchiveGroup("G1", homepages={R})
    line = HandoffLine(
        entry_url=BASE + "/new/never-archived.html",
        archive="G1",
        options=(HandoffOption(kind="canonical", cost=1),),
    )
    registry = Registry(pages, [group], [line])
    entry = registry.query(line.entry_url)
    assert entry.status == STATUS_UNRESOLVED
    assert "not archived" in entry.reason


# --------------------------------------------------------------------------
# permission revisions: same-ledger updates and group isolation
# --------------------------------------------------------------------------

def test_revising_q_route_changes_p_and_s_in_one_accounting():
    registry = make_registry()
    before_p = registry.query(P)
    before_s = registry.query(S)
    assert before_p.home == R and before_s.home == R

    # Switch Q's approved declaration by pricing the canonical below og:url and
    # permitting P itself as the alternative, fully documented homepage.
    registry.set_home_permission("G1", P, permitted=True)
    revised_options = (
        HandoffOption(kind="canonical", cost=1),
        HandoffOption(kind="og:url", cost=9),
    )
    registry.replace_line(HandoffLine(P, "G1", revised_options))
    registry.replace_line(HandoffLine(S, "G1", revised_options))

    after_p = registry.query(P)
    after_s = registry.query(S)
    assert after_p.status == STATUS_RESOLVED and after_p.home == P
    assert after_s.status == STATUS_RESOLVED and after_s.home == P
    # Both dependent entries move together, both now route via Q's canonical.
    assert after_p.declaration_kinds == ("canonical", "canonical")
    assert after_s.declaration_kinds == ("canonical", "canonical")
    assert after_p.total_cost == 2 and after_s.total_cost == 2


def test_permission_revision_does_not_reissue_other_group_records():
    pages = build_pages(make_documents())
    groups = [
        ArchiveGroup("G1", homepages={R}),
        ArchiveGroup("G2", homepages={R}),
    ]
    g2_line = HandoffLine(
        entry_url=S,
        archive="G2",
        options=(
            HandoffOption(kind="canonical", cost=5),
            HandoffOption(kind="og:url", cost=2),
        ),
    )
    lines = make_lines() + (g2_line,)
    registry = Registry(pages, groups, lines)

    g2_before = registry.query(S, "G2")
    # A G1-only revision must leave the G2 ledger object exactly as issued.
    registry.set_home_permission("G1", R, permitted=False)
    g2_after = registry.query(S, "G2")
    assert g2_before is g2_after

    g1_entry = registry.query(P)
    assert g1_entry.status == STATUS_UNRESOLVED


def test_second_group_without_q_permission_surfaces_conflict():
    # G2 may only use homepage U, which the P->Q->R chain never reaches.  The
    # shared Q declarations cannot be re-signed as if they were separate
    # evidence, so the conflict is reported rather than fabricated.
    pages = build_pages(make_documents())
    groups = [
        ArchiveGroup("G1", homepages={R}),
        ArchiveGroup("G2", homepages={U}),
    ]
    options = (
        HandoffOption(kind="canonical", cost=5),
        HandoffOption(kind="og:url", cost=2),
    )
    lines = (
        HandoffLine(P, "G1", options),
        HandoffLine(P, "G2", options),
    )
    registry = Registry(pages, groups, lines)

    g1 = registry.ledger()
    g1_entry = next(entry for entry in g1 if entry.archive == "G1")
    g2_entry = next(entry for entry in g1 if entry.archive == "G2")
    assert g1_entry.status == STATUS_RESOLVED and g1_entry.home == R
    assert g2_entry.status == STATUS_UNRESOLVED
    assert g2_entry.home is None
    # G2 cannot reach its only permitted homepage U through the shared Q text.
    assert g2_entry.links == ()
    # Every signed hop stays inside the /new response directory; the genuinely
    # archived /old copies are never substituted to fabricate a route.
    touched = {g1_entry.home}
    for link in g1_entry.links:
        touched.add(link.page_url)
        touched.add(link.target_url)
    assert all("/new/" in url for url in touched)
    assert not any("/old/" in url for url in touched)


def test_build_page_exposes_absolute_targets_without_fetching():
    page = build_page(P, P_HTML)
    assert page.actual_url == P
    (declaration,) = page.declarations
    assert declaration.kind == "canonical"
    assert declaration.target_url == Q
    assert declaration.position == 0
