"""Tests for the single-pass nested-sequence review machinery.

The scenarios mirror the acceptance story: parent packages arrive in factory
order (Q, P, R), each carrying a child event stream that can be consumed only
once, and two acceptance views derive two different results from that single
read using their own parent/child conditions, projected fields and
post-selection slice positions.
"""

import builtins
import tempfile

import pytest

from pydap.handlers.lib import IterData
from pydap.review import (
    BatchRequest,
    BudgetExceeded,
    ParentSpec,
    RetainedField,
    StreamLedger,
    UpstreamPlanner,
    ViewSpec,
    byte_size,
    make_streaming_source,
    run_review,
)

PARENT_COLUMNS = ("marker", "payload")
CHILD_COLUMNS = ("kind", "note")


def _spec(retained=None, byte_budget=1 << 30):
    return ParentSpec(
        name="probe",
        parent_columns=PARENT_COLUMNS,
        child_columns=CHILD_COLUMNS,
        retained=tuple(retained or ()),
        byte_budget=byte_budget,
    )


def _streaming_rows():
    """Q, P, R with each nested stream exposed as a one-shot iterator.

    P's child stream yields event ``a`` (payload available early) before the
    later event ``b`` that serves as parent-condition evidence.
    """
    return [
        ("Q", "q-payload", iter([("q", "q-only")])),
        (
            "P",
            "p-payload",
            iter([("a", "a-early"), ("b", "b-evidence")]),
        ),
        ("R", "r-payload", iter([("r", "r-only")])),
    ]


def _has_kind(kind):
    def predicate(record):
        return any(event["kind"] == kind for event in record["child"])

    return predicate


def _is_marker(marker):
    return lambda record: record["marker"] == marker


def _marker_in(*markers):
    markers = set(markers)
    return lambda record: record["marker"] in markers


def test_source_is_iterdata_and_single_shot():
    spec = _spec()
    source = make_streaming_source(_streaming_rows(), spec)
    assert isinstance(source, IterData)

    rows = list(source)
    assert [row[0] for row in rows] == ["Q", "P", "R"]
    # The wrapped generator is exhausted after the one pass.
    assert list(source) == []


def test_worked_example_positions_and_early_a():
    """Scenario A: evidence on Q leaves P at parent position 0 for 甲 and 1 for 乙."""
    retained = (
        RetainedField("marker"),
        RetainedField("payload"),
        RetainedField("child.kind"),
        RetainedField("child.note"),
    )
    spec = _spec(retained)
    jia = ViewSpec(
        name="jia",
        parent_predicate=_has_kind("b"),
        child_predicate=lambda event: event["kind"] == "a",
        fields=("marker", "child.kind"),
        slice_=slice(0, 1),
    )
    yi = ViewSpec(
        name="yi",
        parent_predicate=_marker_in("P", "Q"),
        child_predicate=lambda event: event["kind"] == "a",
        fields=("marker", "child.kind"),
        slice_=slice(1, 2),
    )

    ledger = run_review(_streaming_rows(), spec, [jia, yi])

    assert ledger.results() == {"jia": [1], "yi": [0, 1]}

    jia_lines = ledger.release("jia")
    assert [line["parent_index"] for line in jia_lines] == [1]
    jia_line = jia_lines[0]
    # P is the first (position 0) package passing 甲's parent condition.
    assert jia_line["slice_position"] == 0
    assert jia_line["match_order"] == 0
    # 甲 takes the first child item, which is the early ``a`` seen before ``b``.
    assert jia_line["child"][0]["child_index"] == 0
    assert jia_line["child"][0]["content"] == {"kind": "a"}
    assert jia_line["fields"] == {"marker": "P"}

    yi_lines = ledger.release("yi")
    # 乙 keeps only the second package passing its other parent condition.
    assert [line["parent_index"] for line in yi_lines] == [1]
    yi_line = yi_lines[0]
    assert yi_line["slice_position"] == 0
    # P sits at parent order position 1 behind Q for 乙.
    assert yi_line["match_order"] == 1
    # 乙 only takes the first ``a`` actually encountered.
    assert yi_line["child"] == [
        {
            "parent_index": 1,
            "child_index": 0,
            "global_event": 1,
            "slice_position": 0,
            "content": {"kind": "a"},
        }
    ]


def test_switching_yi_evidence_from_q_to_r_moves_p_to_position_zero():
    """Scenario B: moving 乙's signature from Q to R moves P from 1 to 0."""
    retained = (RetainedField("marker"), RetainedField("child.kind"))
    spec = _spec(retained)
    jia = ViewSpec(
        name="jia",
        parent_predicate=_has_kind("b"),
        child_predicate=lambda event: event["kind"] == "a",
        fields=("marker", "child.kind"),
        slice_=slice(0, 1),
    )
    yi_q = ViewSpec(
        name="yi",
        parent_predicate=_marker_in("P", "Q"),
        fields=("marker",),
        slice_=slice(1, 2),
    )
    yi_r = ViewSpec(
        name="yi",
        parent_predicate=_marker_in("P", "R"),
        fields=("marker",),
        slice_=slice(0, 1),
    )

    ledger_q = run_review(_streaming_rows(), spec, [jia, yi_q])
    p_for_yi_q = next(
        line for line in ledger_q.release("yi") if line["parent_index"] == 1
    )
    # With Q as the accompanying signature, Q precedes P for 乙.
    assert p_for_yi_q["match_order"] == 1

    ledger_r = run_review(_streaming_rows(), spec, [jia, yi_r])
    assert ledger_r.results()["yi"] == [1, 2]
    p_for_yi_r = next(
        line for line in ledger_r.release("yi") if line["parent_index"] == 1
    )
    # With R as the signature, P now precedes R and moves from position 1 to 0.
    assert p_for_yi_r["match_order"] == 0
    assert p_for_yi_r["slice_position"] == 0

    # Even after switching 乙's signature, 甲 still reads the pre-consumed ``a``.
    jia_lines = ledger_r.release("jia")
    assert jia_lines[0]["parent_index"] == 1
    assert jia_lines[0]["child"][0]["content"] == {"kind": "a"}


def test_both_views_share_one_physical_traversal():
    class CountingSource:
        def __init__(self, rows):
            self._rows = rows
            self.parent_pulls = 0
            self.child_pulls = 0

        def __iter__(self):
            for row in self._rows:
                self.parent_pulls += 1
                marker, payload, children = row

                def count_children(events=children):
                    for event in events:
                        self.child_pulls += 1
                        yield event

                yield marker, payload, count_children()

    retained = (RetainedField("marker"), RetainedField("child.kind"))
    spec = _spec(retained)
    counting = CountingSource(_streaming_rows())
    jia = ViewSpec("jia", _has_kind("b"), lambda e: e["kind"] == "a", ("marker",))
    yi = ViewSpec("yi", _marker_in("P", "Q"), lambda e: e["kind"] == "a", ("marker",))

    ledger = run_review(counting, spec, [jia, yi])
    ledger.release("jia")
    ledger.release("yi")

    # Three parent packages and four child events were traversed exactly once,
    # even though two views each applied their own conditions.
    assert counting.parent_pulls == 3
    assert counting.child_pulls == 4


def test_unprojected_field_still_decides_parent_condition():
    """A parent condition may read a field that is never projected/retained."""
    spec = _spec(retained=(RetainedField("marker"),))
    view = ViewSpec(
        name="secret",
        parent_predicate=lambda record: record["payload"] == "p-payload",
        fields=("marker",),
    )
    ledger = run_review(_streaming_rows(), spec, [view])
    # Before release the staged package keeps the marker for projection but has
    # already dropped the unauthorised ``payload`` that only drove the predicate.
    staged = ledger._held[1]
    assert staged.full_parent["marker"] == "P"
    assert "payload" not in staged.full_parent
    lines = ledger.release("secret")
    assert [line["parent_index"] for line in lines] == [1]
    assert "payload" not in lines[0]["fields"]


def test_empty_child_sequence_kept_but_dropped_when_child_required():
    rows = [
        ("Q", "q", [("q", "q-only")]),
        ("P", "p", []),
        ("R", "r", [("r", "r-only")]),
    ]
    retained = (RetainedField("marker"), RetainedField("child.kind"))
    spec = _spec(retained)

    tolerant = ViewSpec(
        name="tolerant",
        parent_predicate=lambda record: record["marker"] in {"P", "R"},
        fields=("marker",),
    )
    strict = ViewSpec(
        name="strict",
        parent_predicate=lambda record: record["marker"] in {"P", "R"},
        child_predicate=lambda event: event["kind"] == "r",
        require_child=True,
        fields=("marker",),
    )
    ledger = run_review(rows, spec, [tolerant, strict])

    # The empty package survives for the tolerant view and is flagged empty.
    tolerant_lines = ledger.release("tolerant")
    empty_line = next(line for line in tolerant_lines if line["parent_index"] == 1)
    assert empty_line["empty_child_sequence"] is True
    assert empty_line["child"] == []

    # The strict view drops the empty package under its own child condition.
    strict_lines = ledger.release("strict")
    assert [line["parent_index"] for line in strict_lines] == [2]


def test_unauthorised_payload_is_cleared_after_predicates():
    retained = (RetainedField("marker"), RetainedField("child.kind"))
    spec = _spec(retained)
    view = ViewSpec(
        name="v",
        parent_predicate=_has_kind("b"),
        child_predicate=lambda event: event["note"] == "a-early",
        fields=("marker", "child.kind"),
    )
    ledger = run_review(_streaming_rows(), spec, [view])
    held = ledger._held[1]
    # The child predicate read ``note``, but it was not retained afterwards.
    assert all("note" not in event for event in held.child)
    assert "payload" not in held.full_parent
    # The retained marker and kind survive.
    assert held.full_parent["marker"] == "P"
    assert held.child[0]["kind"] == "a"


def test_shared_staging_counts_once_and_releases_per_view():
    retained = (
        RetainedField("marker"),
        RetainedField("payload"),
        RetainedField("child.kind"),
        RetainedField("child.note"),
    )
    spec = _spec(retained)
    jia = ViewSpec("jia", _has_kind("b"), fields=("marker",))
    yi = ViewSpec("yi", _is_marker("P"), fields=("marker",))
    ledger = run_review(_streaming_rows(), spec, [jia, yi])

    shared_cost = (
        byte_size("P")
        + byte_size("p-payload")
        + byte_size("a")
        + byte_size("a-early")
        + byte_size("b")
        + byte_size("b-evidence")
    )
    p_record = ledger._held[1]
    assert p_record.retained_bytes == shared_cost
    held_before = ledger.live_bytes

    ledger.release("jia")
    # 乙 still needs the package, so the shared bytes remain staged once.
    assert ledger.live_bytes == held_before
    assert 1 in ledger._held

    ledger.release("yi")
    assert ledger.live_bytes == 0
    assert ledger._held == {}


def test_budget_exceeded_carries_original_event_evidence():
    retained = (
        RetainedField("marker"),
        RetainedField("payload"),
        RetainedField("child.kind"),
        RetainedField("child.note"),
    )
    # Allow Q to be staged but not Q + P together.
    q_cost = (
        byte_size("Q")
        + byte_size("q-payload")
        + byte_size("q")
        + byte_size("q-only")
    )
    spec = _spec(retained, byte_budget=q_cost + 1)
    jia = ViewSpec("jia", _has_kind("b"), fields=("marker",))
    yi = ViewSpec("yi", _is_marker("Q"), fields=("marker",))

    with pytest.raises(BudgetExceeded) as excinfo:
        run_review(_streaming_rows(), spec, [jia, yi])

    evidence = excinfo.value.evidence
    q_events = [entry for entry in evidence if entry["parent_index"] == 0]
    assert q_events, "the already-held Q package must be reported"
    only_event = q_events[0]
    assert only_event["global_event"] == 0
    assert only_event["event_index"] == 0
    # The two views read the same source bytes but require Q at different
    # next-release positions: 乙 awaits it, 甲 does not match it.
    assert only_event["waiting"]["yi"]["awaited_slice_position"] == 0
    assert only_event["waiting"]["jia"]["awaited_slice_position"] is None


def test_second_ingest_of_same_ledger_is_rejected():
    spec = _spec()
    ledger = StreamLedger(spec, [ViewSpec("v", lambda record: True)])
    ledger.ingest(make_streaming_source(_streaming_rows(), spec))
    with pytest.raises(RuntimeError):
        ledger.ingest(make_streaming_source(_streaming_rows(), spec))


def test_unauthorised_bytes_are_never_spilled_to_disk(tmp_path, monkeypatch):
    forbidden = {"open": [], "mkstemp": [], "NamedTemporaryFile": []}
    real_open = builtins.open

    def guarded_open(*args, **kwargs):
        path = args[0] if args else kwargs.get("file")
        if isinstance(path, (str, bytes)) and str(path).startswith(str(tmp_path)):
            forbidden["open"].append(path)
            raise AssertionError("unauthorised payload must not be spilled to disk")
        return real_open(*args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    def guarded_mkstemp(*args, **kwargs):
        forbidden["mkstemp"].append(args)
        raise AssertionError("temporary files are not permitted")

    def guarded_named(*args, **kwargs):
        forbidden["NamedTemporaryFile"].append(args)
        raise AssertionError("temporary files are not permitted")

    monkeypatch.setattr(tempfile, "mkstemp", guarded_mkstemp)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", guarded_named)

    retained = (RetainedField("marker"), RetainedField("child.kind"))
    spec = _spec(retained)
    view = ViewSpec(
        "v",
        _has_kind("b"),
        child_predicate=lambda event: event["note"] == "a-early",
        fields=("marker", "child.kind"),
    )
    ledger = run_review(_streaming_rows(), spec, [view])
    ledger.release("v")
    assert forbidden == {"open": [], "mkstemp": [], "NamedTemporaryFile": []}


def test_global_event_positions_are_continuous_across_packages():
    retained = (RetainedField("marker"), RetainedField("child.kind"))
    spec = _spec(retained)
    view = ViewSpec(
        "all",
        lambda record: True,
        child_predicate=lambda event: True,
        fields=("marker", "child.kind"),
    )
    ledger = run_review(_streaming_rows(), spec, [view])
    lines = ledger.release("all")
    flat = [event["global_event"] for line in lines for event in line["child"]]
    # Q's one event, then P's two, then R's one: continuous original positions.
    assert flat == [0, 1, 2, 3]


def test_planner_tiles_long_archive_without_scanning_full_dataset():
    retained = (
        RetainedField("marker"),
        RetainedField("payload"),
        RetainedField("child.kind"),
    )
    spec = _spec(retained)
    views = [ViewSpec("v", lambda record: True)]
    planner = UpstreamPlanner(
        spec=spec,
        views=views,
        max_field_length={
            "marker": 8,
            "payload": 16,
            "child.kind": 4,
        },
        max_child_events=3,
        byte_budget=100,
        max_packages_per_request=2,
        fetch_only=("child.note",),
    )

    # marker(8) + payload(16) + up to three child kinds (3 * 4) = 36.
    assert planner.worst_case_bytes_per_package == 36
    assert planner.packages_per_batch() == 2
    assert "child.note" in planner.required_fetch_paths()

    requests = planner.plan(total_parent_packages=5)
    assert len(requests) == 3
    assert [(r.parent_start, r.parent_stop) for r in requests] == [
        (0, 2),
        (2, 4),
        (4, 5),
    ]
    # Event positions run continuously across batches with no gap or overlap.
    assert [(r.event_start, r.event_stop) for r in requests] == [
        (0, 6),
        (6, 12),
        (12, 15),
    ]
    assert all(isinstance(request, BatchRequest) for request in requests)
    assert all(request.estimated_bytes <= 100 for request in requests)


def test_planner_rejects_infeasible_worst_case_input():
    retained = (RetainedField("payload"),)
    spec = _spec(retained)
    planner = UpstreamPlanner(
        spec=spec,
        views=[],
        max_field_length={"payload": 50},
        max_child_events=1,
        byte_budget=10,
    )
    assert planner.feasible is False
    with pytest.raises(Exception):
        planner.packages_per_batch()
