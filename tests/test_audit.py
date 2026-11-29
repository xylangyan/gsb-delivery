"""Tests for offline authorship-credential auditing (``arxiv.Roster``)."""

import time

import arxiv

X, Y, Z = 1, 2, 3  # 甲, 乙, 丙


def result(version, names, source="math.AG"):
    return arxiv.Result(
        entry_id="https://arxiv.org/abs/" + version,
        title="Paper " + version,
        authors=[arxiv.Result.Author(name) for name in names],
        primary_category=source,
    )


def build_roster(groups=40):
    """The task's 40-group roster: A v(2i-1), A v(2i), B v(i), C_i v1."""
    roster = arxiv.Roster()
    for i in range(1, groups + 1):
        a1 = "Av{}".format(2 * i - 1)
        a2 = "Av{}".format(2 * i)
        b = "Bv{}".format(i)
        c = "C{}v1".format(i)
        roster.ingest(result(a1, ["x", "y"]))
        roster.ingest(result(a2, ["z", "x"]))
        roster.ingest(result(b, ["y", "z"]))
        roster.ingest(result(c, ["x"]))
    # B v1 arrives a second time from another discipline, unchanged.
    roster.ingest(result("Bv1", ["y", "z"], source="cs.LG"))
    return roster


def issue_base_credentials(roster, groups=40):
    for i in range(1, groups + 1):
        a1 = "Av{}".format(2 * i - 1)
        a2 = "Av{}".format(2 * i)
        b = "Bv{}".format(i)
        c = "C{}v1".format(i)
        roster.add_credential([(a1, 0, (X, Y)), (a1, 1, (X, Y))])
        roster.add_credential([(a2, 0, (X, Y, Z)), (a2, 1, (X, Y))])
        roster.add_credential([(b, 0, (X, Y)), (b, 1, (X, Y, Z))])
        roster.add_credential([(c, 0, (X, Y))])
        roster.add_same_person([(a1, 0), (a2, 1), (c, 0)])  # x
        roster.add_same_person([(a1, 1), (b, 0)])  # y
        roster.add_same_person([(a2, 0), (b, 1)])  # z


class TestScenario:
    def test_base_endpoints(self):
        roster = build_roster()
        issue_base_credentials(roster)
        audit = roster.audit(X)
        assert (audit.minimum, audit.maximum) == (2, 41)
        assert [ref.paper for ref in audit.definite] == ["A"]
        possible = {ref.paper for ref in audit.possible}
        assert "B" in possible
        assert sum(1 for paper in possible if paper.startswith("C")) == 40

    def test_one_paper_per_paper_not_version(self):
        roster = build_roster()
        issue_base_credentials(roster)
        high = roster.witness(X, len(roster), "max")
        papers = [assignment.paper for assignment in high.papers]
        assert len(papers) == len(set(papers))
        # A is one paper despite its 80 versions; the max endpoint trades B
        # for every C_i, so the count is bounded by A plus 40 other papers.
        assert "A" in papers
        assert high.count == 41

    def test_duplicate_arrival_kept_once_with_sources(self):
        roster = build_roster()
        issue_base_credentials(roster)
        assert roster.sources("Bv1") == ("math.AG", "cs.LG")
        low = roster.witness(X, len(roster), "min")
        b_assignment = next(item for item in low.papers if item.paper == "B")
        assert set(b_assignment.sources) == {"math.AG", "cs.LG"}

    def test_k1_raises_lower_bound(self):
        roster = build_roster()
        issue_base_credentials(roster)
        roster.add_credential([("C1v1", 0, X)])
        audit = roster.audit(X)
        assert (audit.minimum, audit.maximum) == (3, 41)

    def test_k2_alone_is_legal(self):
        roster = build_roster()
        issue_base_credentials(roster)
        roster.add_credential([("Bv1", 0, X)])
        audit = roster.audit(X)
        assert (audit.minimum, audit.maximum) == (2, 41)

    def test_k1_and_k2_conflict(self):
        roster = build_roster()
        issue_base_credentials(roster)
        roster.add_credential([("C1v1", 0, X)])
        roster.add_credential([("Bv1", 0, X)])
        try:
            roster.audit(X)
        except arxiv.CredentialConflict as conflict:
            positions = set(conflict.positions)
            assert ("Av1", 0) in positions
            assert ("Av1", 1) in positions
            assert ("C1v1", 0) in positions
            assert ("Bv1", 0) in positions
            assert conflict.core
        else:
            raise AssertionError("expected a conflict")

    def test_conflict_core_is_minimal(self):
        roster = build_roster()
        issue_base_credentials(roster)
        roster.add_credential([("C1v1", 0, X)])
        roster.add_credential([("Bv1", 0, X)])
        try:
            roster.audit(X)
        except arxiv.CredentialConflict as conflict:
            core = conflict.core
        else:
            raise AssertionError("expected a conflict")
        # Dropping any one credential must resolve it.
        for drop in core:
            remaining = arxiv.Roster()
            for number in sorted(roster._credentials):
                if number == drop:
                    continue
                credential = roster._credentials[number]
                replay = arxiv._audit._Credential(
                    number, allow=credential.allow, same=credential.same
                )
                remaining._credentials[number] = replay
            remaining._next_credential = roster._next_credential
            try:
                remaining.audit(X)
            except arxiv.CredentialConflict:
                raise AssertionError("core is not minimal: {} still conflicts".format(drop))

    def test_withdraw_k2_restores_interval(self):
        roster = build_roster()
        issue_base_credentials(roster)
        roster.add_credential([("C1v1", 0, X)])
        k2 = roster.add_credential([("Bv1", 0, X)])
        try:
            roster.audit(X)
        except arxiv.CredentialConflict:
            pass
        roster.withdraw(k2)
        audit = roster.audit(X)
        assert (audit.minimum, audit.maximum) == (3, 41)

    def test_reopen_original_revision(self):
        roster = build_roster()
        issue_base_credentials(roster)
        revision = len(roster)
        assert revision == 280
        roster.add_credential([("C1v1", 0, X)])
        roster.add_credential([("Bv1", 0, X)])
        original = roster.at(revision).audit(X)
        assert (original.minimum, original.maximum) == (2, 41)
        assert roster.at(revision).sources("Bv1") == ("math.AG", "cs.LG")

    def test_performance_and_memory(self):
        started = time.perf_counter()
        roster = build_roster()
        issue_base_credentials(roster)
        roster.audit(X)
        roster.witness(X, len(roster), "min")
        roster.witness(X, len(roster), "max")
        elapsed = time.perf_counter() - started
        assert elapsed < 30.0


class TestSemantics:
    def test_names_irrelevant(self):
        roster = arxiv.Roster()
        roster.ingest(result("Pv1", ["Alice", "Bob"]))
        roster.add_credential([("Pv1", 0, X)])
        roster.add_credential([("Pv1", 1, X)])
        # Same person at two positions of one version is a conflict regardless
        # of the names on the byline.
        try:
            roster.audit(X)
        except arxiv.CredentialConflict:
            pass
        else:
            raise AssertionError("expected a conflict")

    def test_distinct_positions_within_version(self):
        roster = arxiv.Roster()
        roster.ingest(result("Pv1", ["a", "b"]))
        roster.add_credential([("Pv1", 0, X), ("Pv1", 1, X)])
        roster.add_same_person([("Pv1", 0), ("Pv1", 1)])
        try:
            roster.audit(X)
        except arxiv.CredentialConflict:
            pass
        else:
            raise AssertionError("expected a conflict")

    def test_same_person_across_versions(self):
        roster = arxiv.Roster()
        roster.ingest(result("Pv1", ["a"]))
        roster.ingest(result("Pv2", ["a"]))
        roster.add_credential([("Pv1", 0, (X, Y))])
        roster.add_credential([("Pv2", 0, (X, Y))])
        roster.add_same_person([("Pv1", 0), ("Pv2", 0)])
        audit = roster.audit(X)
        # One paper, counted once, possible for X.
        assert (audit.minimum, audit.maximum) == (0, 1)

    def test_unmentioned_versions_not_counted(self):
        roster = arxiv.Roster()
        roster.ingest(result("Pv1", ["a"]))
        roster.ingest(result("Qv1", ["a"]))
        roster.add_credential([("Pv1", 0, X)])
        audit = roster.audit(X)
        assert audit.minimum == 1
        assert [ref.paper for ref in audit.definite] == ["P"]

    def test_credential_for_undelivered_version_not_counted(self):
        roster = arxiv.Roster()
        roster.add_credential([("Neverv1", 0, X)])
        audit = roster.audit(X)
        assert (audit.minimum, audit.maximum) == (0, 0)
        assert audit.papers == ()

    def test_result_audit_entry_point(self):
        roster = arxiv.Roster()
        item = result("Pv1", ["a"])
        returned = item.audit(roster)
        assert returned is item
        assert roster.versions == ("Pv1",)
        assert item.authors[0].name == "a"

    def test_client_results_and_authors_unchanged(self):
        # Regression: the offline entry point must not alter the import path.
        client = arxiv.Client()
        item = next(client.results(arxiv.Search(id_list=["1605.08386"])))
        roster = arxiv.Roster()
        assert item.audit(roster) is item
        assert len(item.authors) > 0
        assert roster.versions == (item.get_short_id(),)
