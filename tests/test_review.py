import json
import sqlite3
from pathlib import Path

import pytest

from db_to_sqlite.review import (
    InjectedInterruption,
    ReviewConfig,
    build_review,
    load_config,
)


def _make_source(path, tickets, allowances):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE work_tickets(
            id INTEGER PRIMARY KEY, ticket_no TEXT, status TEXT, amount REAL
        );
        CREATE TABLE allowances(
            id INTEGER PRIMARY KEY, ticket_id INTEGER, memo TEXT,
            FOREIGN KEY(ticket_id) REFERENCES work_tickets(id)
        );
        """
    )
    conn.executemany("insert into work_tickets values (?, ?, ?, ?)", tickets)
    conn.executemany("insert into allowances values (?, ?, ?)", allowances)
    conn.commit()
    conn.close()


def _build(
    tmp_path, source, delivery="D-1", state=None, batch="B1", rekeys=(), allowed=None
):
    config = ReviewConfig(
        source=str(source),
        target=str(tmp_path / "review.db"),
        state=str(state or (tmp_path / "state.sqlite")),
        delivery_id=delivery,
        rekeys=tuple(rekeys),
        allowed_references=allowed,
    )
    return build_review(config, batch_id=batch)


def _rows(path, sql):
    conn = sqlite3.connect(path)
    try:
        return list(conn.execute(sql))
    finally:
        conn.close()


def test_same_visible_value_still_two_tickets_and_linked_details(tmp_path):
    source = tmp_path / "source.db"
    _make_source(
        source,
        [(101, "P-101", "open", 10.0), (202, "P-202", "open", 10.0)],
        [(1, 101, "one"), (2, 202, "two"), (3, 202, "three"), (4, None, "none")],
    )
    result = _build(tmp_path, source)
    assert result["ticket_rows"] == 2
    assert _rows(
        tmp_path / "review.db",
        "select id from work_tickets order by id",
    ) == [("***",), ("***",)]
    keys = _rows(
        tmp_path / "review.db",
        "select ticket_key from work_tickets order by ticket_key",
    )
    assert len({key for (key,) in keys}) == 2
    linked = _rows(
        tmp_path / "review.db",
        "select a.memo, t.ticket_no from allowances a "
        "join work_tickets t on a.ticket_key = t.ticket_key order by a.id",
    )
    assert [("one", "P-101"), ("two", "P-202"), ("three", "P-202")] == linked
    assert _rows(
        tmp_path / "review.db",
        "select ticket_key, ticket_ref_status from allowances where memo='none'",
    ) == [(None, "no_reference")]
    assert _rows(tmp_path / "review.db", "pragma foreign_key_check(allowances)") == []


def test_supplemental_import_is_stable_under_reordered_rows(tmp_path):
    state = tmp_path / "state.sqlite"
    first = tmp_path / "first.db"
    second = tmp_path / "second.db"
    _make_source(
        first,
        [(101, "P-101", "open", 10.0), (202, "P-202", "open", 10.0)],
        [(1, 101, "one"), (2, 202, "two")],
    )
    _make_source(
        second,
        [(202, "P-202", "open", 10.0), (101, "P-101", "closed", 10.0)],
        [(2, 202, "two"), (1, 101, "one")],
    )
    _build(tmp_path, first, state=state, batch="B1")
    old = tmp_path / "old.db"
    old.write_bytes((tmp_path / "review.db").read_bytes())
    keys_before = dict(_rows(old, "select ticket_no, ticket_key from work_tickets"))
    links_before = dict(_rows(old, "select memo, ticket_key from allowances"))
    _build(tmp_path, second, state=state, batch="B2")
    keys_after = dict(
        _rows(
            tmp_path / "review.db",
            "select ticket_no, ticket_key from work_tickets",
        )
    )
    links_after = dict(
        _rows(tmp_path / "review.db", "select memo, ticket_key from allowances")
    )
    assert keys_before == keys_after
    assert links_before == links_after
    assert (
        _rows(
            tmp_path / "review.db",
            "select status, ticket_key from work_tickets where ticket_no='P-101'",
        )[0][0]
        == "closed"
    )
    assert links_after["two"] == keys_after["P-202"]


def test_delivery_ids_are_independent_and_old_files_stay_readable(tmp_path):
    source = tmp_path / "source.db"
    _make_source(
        source,
        [(101, "P-101", "open", 10.0)],
        [(1, 101, "one")],
    )
    state = tmp_path / "state.sqlite"
    _build(tmp_path, source, delivery="D-OLD", state=state, batch="O1")
    old = tmp_path / "old.db"
    old.write_bytes((tmp_path / "review.db").read_bytes())
    _build(tmp_path, source, delivery="D-NEW", state=state, batch="N1")
    old_key = _rows(old, "select ticket_key from work_tickets")[0][0]
    new_key = _rows(tmp_path / "review.db", "select ticket_key from work_tickets")[0][0]
    assert old_key != new_key
    assert _rows(
        old,
        "select a.memo from allowances a join work_tickets t "
        "on a.ticket_key=t.ticket_key",
    ) == [("one",)]


def test_approved_rekey_keeps_surrogate_and_merges_late_old_reference(tmp_path):
    state = tmp_path / "state.sqlite"
    source = tmp_path / "source.db"
    _make_source(
        source,
        [(101, "P-101", "open", 10.0)],
        [(1, 101, "early")],
    )
    _build(tmp_path, source, state=state, batch="B1")
    original = tmp_path / "original.db"
    original.write_bytes((tmp_path / "review.db").read_bytes())
    surrogate = _rows(
        original,
        "select ticket_key from work_tickets where ticket_no='P-101'",
    )[0][0]

    rekeyed = tmp_path / "rekeyed.db"
    _make_source(
        rekeyed,
        [(901, "P-101", "open", 10.0)],
        [(2, 901, "new"), (3, 101, "late-old")],
    )
    result = _build(
        tmp_path,
        rekeyed,
        state=state,
        batch="B2",
        rekeys=[{"old": 101, "new": 901, "approval": "A-1"}],
    )
    assert result["pending"] == 0
    assert _rows(
        tmp_path / "review.db",
        "select ticket_key from work_tickets where ticket_no='P-101'",
    ) == [(surrogate,)]
    assert _rows(
        tmp_path / "review.db",
        "select ticket_key from allowances where memo='late-old'",
    ) == [(surrogate,)]
    assert _rows(
        tmp_path / "review.db",
        "select a.memo, t.ticket_no from allowances a join work_tickets t "
        "on a.ticket_key=t.ticket_key order by a.id",
    ) == [("new", "P-101"), ("late-old", "P-101")]


def test_candidate_key_of_issued_ticket_stays_pending(tmp_path):
    state = tmp_path / "state.sqlite"
    source = tmp_path / "source.db"
    _make_source(
        source,
        [(901, "P-901", "open", 99.0), (202, "P-202", "open", 10.0)],
        [(10, 901, "detail-901")],
    )
    _build(tmp_path, source, state=state, batch="B1")

    later = tmp_path / "later.db"
    _make_source(
        later,
        [
            (901, "P-901", "open", 99.0),
            (101, "P-101", "open", 10.0),
            (202, "P-202", "open", 10.0),
        ],
        [(10, 901, "detail-901"), (1, 101, "detail-101")],
    )
    result = _build(
        tmp_path,
        later,
        state=state,
        batch="B2",
        rekeys=[{"old": 101, "new": 901, "approval": "A-1"}],
    )
    assert result["ticket_rows"] == 3
    keys = _rows(
        tmp_path / "review.db",
        "select ticket_no, ticket_key from work_tickets order by ticket_no",
    )
    assert [row[0] for row in keys] == ["P-101", "P-202", "P-901"]
    assert len({row[1] for row in keys}) == 3
    pending = _rows(
        tmp_path / "review.db",
        "select kind, status, reason from _review_pending",
    )
    assert [
        ("rekey", "pending_review", "new key is issued to another ticket")
    ] == pending


def test_same_values_without_approval_are_not_merged(tmp_path):
    source = tmp_path / "source.db"
    _make_source(
        source,
        [(101, "P-101", "open", 10.0), (901, "P-101", "open", 10.0)],
        [(1, 101, "one"), (2, 901, "two")],
    )
    _build(tmp_path, source, batch="B1")
    keys = _rows(
        tmp_path / "review.db",
        "select ticket_key from work_tickets order by ticket_key",
    )
    assert len({key for (key,) in keys}) == 2


def test_permissions_withdrawal_and_late_detail(tmp_path):
    state = tmp_path / "state.sqlite"
    source = tmp_path / "source.db"
    _make_source(
        source,
        [(101, "P-101", "open", 10.0), (202, "P-202", "open", 20.0)],
        [(1, 101, "a"), (2, 202, "b-first")],
    )
    allowed_all = {"tickets": [101, 202]}
    _build(tmp_path, source, state=state, batch="N", allowed=allowed_all)
    old = tmp_path / "old.db"
    old.write_bytes((tmp_path / "review.db").read_bytes())

    conn = sqlite3.connect(source)
    conn.execute("insert into allowances values (3, 202, 'b-late')")
    conn.commit()
    conn.close()
    _build(
        tmp_path,
        source,
        state=state,
        batch="N1",
        allowed={"tickets": [202], "allowances": [2, 3]},
    )
    assert _rows(
        tmp_path / "review.db",
        "select memo from allowances where ticket_key is not null order by id",
    ) == [("b-first",), ("b-late",)]
    assert _rows(
        tmp_path / "review.db",
        "select ticket_ref_status from allowances where memo='a'",
    ) == [("not_permitted",)]
    assert _rows(
        old,
        "select count(*) from allowances a join work_tickets t "
        "on a.ticket_key=t.ticket_key",
    ) == [(2,)]
    assert _rows(
        tmp_path / "review.db",
        "select count(*) from allowances a join work_tickets t "
        "on a.ticket_key=t.ticket_key",
    ) == [(2,)]


def test_interrupted_build_leaves_previous_snapshot_and_replay_is_clean(tmp_path):
    source = tmp_path / "source.db"
    _make_source(
        source,
        [(101, "P-101", "open", 10.0), (202, "P-202", "open", 10.0)],
        [(1, 101, "one"), (2, 202, "two")],
    )
    config = ReviewConfig(
        source=str(source),
        target=str(tmp_path / "review.db"),
        state=str(tmp_path / "state.sqlite"),
        delivery_id="D-1",
    )
    build_review(config, batch_id="B1")
    before = Path(tmp_path / "review.db").read_bytes()

    def stop(name):
        if name == "before_install":
            raise InjectedInterruption(name)

    with pytest.raises(InjectedInterruption):
        build_review(config, batch_id="B2", interrupt=stop)
    assert Path(tmp_path / "review.db").read_bytes() == before
    assert list(tmp_path.glob(".review-*")) == []

    result = build_review(config, batch_id="B2")
    assert result["version"] == 2

    # Simulate a process dying after the file was installed but before the
    # sidecar transaction committed: the published file is complete, and a
    # replay of the same batch must not produce a half-updated foreign key.
    def stop_after_install(name):
        if name == "after_install_before_state_commit":
            raise InjectedInterruption(name)

    with pytest.raises(InjectedInterruption):
        build_review(config, batch_id="B3", interrupt=stop_after_install)
    assert _rows(tmp_path / "review.db", "pragma foreign_key_check(allowances)") == []
    result = build_review(config, batch_id="B3")
    assert result["version"] in (3, 4)
    assert _rows(tmp_path / "review.db", "pragma foreign_key_check(allowances)") == []
    assert _rows(tmp_path / "review.db", "select id from work_tickets") == [
        ("***",),
        ("***",),
    ]
    assert _rows(tmp_path / "review.db", "pragma foreign_key_check(allowances)") == []
    assert (
        _rows(
            tmp_path / "review.db", "select ticket_key from allowances where memo='two'"
        )[0][0]
        is not None
    )


def test_manifest_loader_accepts_cli_overrides(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "source": "relative-source.db",
                "target": "relative-target.db",
                "delivery_id": "D-M",
                "allowed_references": [101],
            }
        )
    )
    config = load_config(str(manifest), target=str(tmp_path / "override.db"))
    assert config.target == str(tmp_path / "override.db")
    assert config.delivery_id == "D-M"


def test_replay_after_install_keeps_surrogates_identical(tmp_path):
    source = tmp_path / "source.db"
    _make_source(
        source,
        [(101, "P-101", "open", 10.0), (202, "P-202", "open", 10.0)],
        [(1, 101, "one"), (2, 202, "two")],
    )
    config = ReviewConfig(
        source=str(source),
        target=str(tmp_path / "review.db"),
        state=str(tmp_path / "state.sqlite"),
        delivery_id="D-1",
    )
    build_review(config, batch_id="B1")
    before_keys = _rows(
        tmp_path / "review.db", "select ticket_no, ticket_key from work_tickets"
    )
    before_links = _rows(
        tmp_path / "review.db", "select memo, ticket_key from allowances"
    )

    def stop_after_install(name):
        if name == "after_install_before_state_commit":
            raise InjectedInterruption(name)

    with pytest.raises(InjectedInterruption):
        build_review(config, batch_id="B2", interrupt=stop_after_install)
    # The interrupted run replaced the file before dying, but the mapping in
    # that file must already be the stable one.
    after_keys = _rows(
        tmp_path / "review.db", "select ticket_no, ticket_key from work_tickets"
    )
    after_links = _rows(
        tmp_path / "review.db", "select memo, ticket_key from allowances"
    )
    assert before_keys == after_keys
    assert before_links == after_links

    build_review(config, batch_id="B2")
    replay_keys = _rows(
        tmp_path / "review.db", "select ticket_no, ticket_key from work_tickets"
    )
    replay_links = _rows(
        tmp_path / "review.db", "select memo, ticket_key from allowances"
    )
    assert replay_keys == before_keys
    assert replay_links == before_links
