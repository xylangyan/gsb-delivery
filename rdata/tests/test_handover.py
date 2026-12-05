"""Tests for the offline handover planner and replay engine."""

from __future__ import annotations

import json
import time

import numpy as np
import pytest

from rdata.handover import (
    HandoverArchive,
    HandoverResult,
    archive_from_rdata,
    load_archive,
    plan_handover,
)
from rdata.handover._archive import HandoverError
from rdata.handover._engine import replay_ticket, values_equal
from rdata.handover._model import (
    EnvRef,
    NULL,
    UNDEFINED,
)
from rdata.parser._parser import (
    EnvironmentValue,
    RObject,
    RObjectInfo,
    RObjectType,
)


def _minimal_data(
    *,
    with_extra: bool = False,
) -> dict:
    environments = [
        {
            "id": "R",
            "parent": None,
            "bindings": [
                {"key": "rate", "value": 2, "droppable": False},
                {"key": "f", "value": {"@closure": "f"}, "droppable": False},
                {"key": "g", "value": {"@closure": "g"}, "droppable": False},
            ],
        },
        {
            "id": "P",
            "parent": "R",
            "bindings": [{"key": "rate", "value": 3}],
        },
        {
            "id": "E",
            "parent": "P",
            "bindings": [{"key": "rate", "value": 2}],
        },
    ]
    closures = [
        {
            "id": "f",
            "env": "E",
            "body": {"expr": "name", "symbol": "rate"},
        },
        {
            "id": "g",
            "env": "P",
            "body": {"expr": "name", "symbol": "rate"},
        },
    ]
    tickets = [
        {
            "id": "migrate-f",
            "closure": "f",
            "queries": [
                {
                    "expr": "call",
                    "callee": {"expr": "name", "symbol": "f"},
                }
            ],
        },
        {
            "id": "migrate-g",
            "closure": "g",
            "queries": [
                {
                    "expr": "call",
                    "callee": {"expr": "name", "symbol": "g"},
                }
            ],
        },
        {
            "id": "delete-e-rate",
            "closure": "f",
            "actions": [
                {"action": "delete", "env": "E", "key": "rate"}
            ],
            "queries": [
                {
                    "expr": "call",
                    "callee": {"expr": "name", "symbol": "f"},
                },
                {
                    "expr": "call",
                    "callee": {"expr": "name", "symbol": "g"},
                },
            ],
            "read_ports": [
                {"query": 0, "env": "P", "key": "rate"}
            ],
        },
    ]

    if with_extra:
        environments.append(
            {
                "id": "N",
                "parent": "R",
                "bindings": [{"key": "x", "value": None}],
            }
        )
        closures.append(
            {
                "id": "h",
                "env": "N",
                "body": {"expr": "name", "symbol": "rate"},
            }
        )
        tickets.extend(
            [
                {
                    "id": "explicit-null-and-undefined",
                    "closure": "h",
                    "queries": [
                        {
                            "expr": "is_null",
                            "operand": {
                                "expr": "name",
                                "symbol": "x",
                            },
                        },
                        {"expr": "name", "symbol": "y"},
                    ],
                },
                {
                    "id": "late-reparent",
                    "closure": "h",
                    "actions": [
                        {
                            "action": "reparent",
                            "env": "N",
                            "parent": "E",
                        }
                    ],
                    "queries": [
                        {"expr": "name", "symbol": "rate"}
                    ],
                },
            ]
        )

    return {
        "environments": environments,
        "closures": closures,
        "tickets": tickets,
    }


def test_minimal_example_keeps_both_private_rates() -> None:
    """Migrating f and g together retains E.rate and P.rate."""
    archive = load_archive(_minimal_data())
    result = plan_handover(archive)

    assert result.accepted
    assert result.cost == 2
    assert set(result.retained) == {("E", "rate"), ("P", "rate")}

    delete_ticket = next(
        replay
        for replay in result.replays
        if replay.ticket_id == "delete-e-rate"
    )
    assert all(query.replay == 3 for query in delete_ticket.queries)
    assert delete_ticket.queries[0].read_ports_ok


def test_migrating_f_alone_prunes_both_private_rates() -> None:
    """Only f needs to travel: both private rates can be dropped."""
    data = _minimal_data()
    data["tickets"] = data["tickets"][:1]
    result = plan_handover(load_archive(data))

    assert result.accepted
    assert result.cost == 0
    assert result.retained == ()
    assert result.ablations == ()


def test_migrating_g_alone_keeps_p_rate() -> None:
    """Only g needs to travel: P.rate stays, E.rate goes."""
    data = _minimal_data()
    data["tickets"] = [data["tickets"][1]]
    result = plan_handover(load_archive(data))

    assert result.cost == 1
    assert result.retained == (("P", "rate"),)


def test_explicit_null_undefined_and_reparent() -> None:
    """NULL bindings, missing names and a late reparent edge."""
    archive = load_archive(_minimal_data(with_extra=True))
    result = plan_handover(archive)

    null_ticket = next(
        replay
        for replay in result.replays
        if replay.ticket_id == "explicit-null-and-undefined"
    )
    assert null_ticket.queries[0].replay is True
    assert null_ticket.queries[1].replay is UNDEFINED

    reparent_ticket = next(
        replay
        for replay in result.replays
        if replay.ticket_id == "late-reparent"
    )
    assert reparent_ticket.queries[0].replay == 2
    visited = {
        step.env_id
        for step in reparent_ticket.queries[0].trace
        if step.found
    }
    assert visited == {"E"}


def test_local_same_named_keys_are_not_flattened() -> None:
    """Two environments may keep distinct same-named local bindings."""
    archive = load_archive(_minimal_data())
    env_e = archive.environments["E"]
    env_p = archive.environments["P"]

    assert env_e.bindings["rate"].value == 2
    assert env_p.bindings["rate"].value == 3
    assert env_e.bindings["rate"] is not env_p.bindings["rate"]


def test_ablation_proves_every_paid_binding_necessary() -> None:
    """Removing any retained binding must break at least one ticket."""
    archive = load_archive(_minimal_data(with_extra=True))
    result = plan_handover(archive)

    assert result.cost == 3
    assert {record.binding for record in result.ablations} == set(
        result.retained
    )
    for record in result.ablations:
        reduced = set(result.retained) - {record.binding}
        failing = replay_ticket(
            archive,
            next(
                ticket
                for ticket in archive.tickets
                if ticket.ticket_id == record.failed_ticket_id
            ),
            frozenset(reduced),
        )
        assert not failing.accepted
        # The attached replay is the actual failed rerun, not the
        # successful sign-off produced under the full retention set.
        assert not record.replay.accepted
        assert record.replay.ticket_id == record.failed_ticket_id
        assert [
            (query.baseline, query.replay)
            for query in record.replay.queries
        ] == [
            (query.baseline, query.replay)
            for query in failing.queries
        ]


def test_tie_break_uses_input_binding_order() -> None:
    """Equal-cost same-value bindings resolve by input order."""
    data = {
        "environments": [
            {
                "id": "R",
                "parent": None,
                "bindings": [
                    {"key": "x", "value": 1},
                    {
                        "key": "h",
                        "value": {"@closure": "h"},
                        "droppable": False,
                    },
                ],
            },
            {
                "id": "P",
                "parent": "R",
                "bindings": [{"key": "x", "value": 1}],
            },
        ],
        "closures": [
            {
                "id": "h",
                "env": "P",
                "body": {"expr": "name", "symbol": "x"},
            }
        ],
        "tickets": [
            {
                "id": "read-x",
                "closure": "h",
                "queries": [
                    {
                        "expr": "call",
                        "callee": {"expr": "name", "symbol": "h"},
                    }
                ],
            }
        ],
    }
    # No read port: R.x (ordinal 0) and P.x (ordinal 1) both supply 1.
    result = plan_handover(load_archive(data))
    assert result.cost == 1
    assert result.retained == (("R", "x"),)

    # With a read port pinning P.x, the same-value ancestor is rejected.
    data["tickets"][0]["read_ports"] = [
        {"query": 0, "env": "P", "key": "x"}
    ]
    pinned = plan_handover(load_archive(data))
    assert pinned.retained == (("P", "x"),)


def test_expression_subset_semantics() -> None:
    """if, addition, equality and is.null follow the stated rules."""
    data = {
        "environments": [
            {
                "id": "R",
                "parent": None,
                "bindings": [
                    {"key": "one", "value": 1},
                    {"key": "flag", "value": True},
                    {"key": "nothing", "value": None},
                    {
                        "key": "k",
                        "value": {"@closure": "k"},
                        "droppable": False,
                    },
                ],
            }
        ],
        "closures": [
            {
                "id": "k",
                "env": "R",
                "body": {
                    "expr": "add",
                    "left": {"expr": "name", "symbol": "one"},
                    "right": {"expr": "name", "symbol": "flag"},
                },
            }
        ],
        "tickets": [
            {
                "id": "expr",
                "closure": "k",
                "queries": [
                    {
                        "expr": "call",
                        "callee": {"expr": "name", "symbol": "k"},
                    },
                    {
                        "expr": "eq",
                        "left": {"expr": "name", "symbol": "flag"},
                        "right": {"expr": "lit", "value": 1},
                    },
                    {
                        "expr": "is_null",
                        "operand": {
                            "expr": "name",
                            "symbol": "nothing",
                        },
                    },
                    {
                        "expr": "if",
                        "condition": {"expr": "name", "symbol": "flag"},
                        "true": {"expr": "lit", "value": 7},
                        "false": {"expr": "lit", "value": 9},
                    },
                ],
            }
        ],
    }
    result = plan_handover(load_archive(data))
    replay = result.replays[0]
    assert [query.replay for query in replay.queries] == [
        2,
        True,
        True,
        7,
    ]


def test_set_override_and_deleting_missing_key() -> None:
    """Set overwrites the local state; deleting an absent key is a no-op."""
    data = {
        "environments": [
            {
                "id": "R",
                "parent": None,
                "bindings": [
                    {"key": "v", "value": 1},
                    {
                        "key": "k",
                        "value": {"@closure": "k"},
                        "droppable": False,
                    },
                ],
            }
        ],
        "closures": [
            {
                "id": "k",
                "env": "R",
                "body": {"expr": "name", "symbol": "v"},
            }
        ],
        "tickets": [
            {
                "id": "override",
                "closure": "k",
                "actions": [
                    {"action": "delete", "env": "R", "key": "ghost"},
                    {"action": "set", "env": "R", "key": "v", "value": 5},
                ],
                "queries": [
                    {"expr": "name", "symbol": "v"}
                ],
            },
            {
                "id": "baseline",
                "closure": "k",
                "queries": [
                    {"expr": "name", "symbol": "v"}
                ],
            },
        ],
    }
    result = plan_handover(load_archive(data))
    values = {
        replay.ticket_id: replay.queries[0].replay
        for replay in result.replays
    }
    assert values == {"override": 5, "baseline": 1}


def test_failed_read_port_rejects_value_substitution() -> None:
    """Same value elsewhere cannot satisfy a required read port."""
    data = _minimal_data()
    data["tickets"][2]["read_ports"] = [
        {"query": 0, "env": "R", "key": "rate"}
    ]
    archive = load_archive(data)
    full = archive.baseline_retention()
    replay = replay_ticket(archive, archive.tickets[2], full)
    assert not replay.accepted
    assert replay.queries[0].matches
    assert not replay.queries[0].read_ports_ok


def test_values_equal_handles_references_null_and_undefined() -> None:
    assert values_equal(EnvRef("E1"), EnvRef("E1"))
    assert not values_equal(EnvRef("E1"), EnvRef("E2"))
    assert values_equal(NULL, NULL)
    assert values_equal(UNDEFINED, UNDEFINED)
    assert not values_equal(NULL, UNDEFINED)
    assert values_equal(True, 1)
    assert not values_equal(True, "TRUE")


def test_cycle_and_unknown_parent_are_rejected() -> None:
    cyclic = {
        "environments": [
            {"id": "A", "parent": "B", "bindings": []},
            {"id": "B", "parent": "A", "bindings": []},
        ],
        "closures": [],
        "tickets": [],
    }
    with pytest.raises(HandoverError):
        load_archive(cyclic)

    dangling = {
        "environments": [
            {"id": "A", "parent": "ghost", "bindings": []}
        ],
        "closures": [],
        "tickets": [],
    }
    with pytest.raises(HandoverError):
        load_archive(dangling)


def test_load_archive_from_json_file(tmp_path) -> None:  # noqa: ANN001
    path = tmp_path / "archive.json"
    path.write_text(json.dumps(_minimal_data()), encoding="utf-8")
    archive = load_archive(path)
    assert isinstance(archive, HandoverArchive)
    assert plan_handover(archive).accepted


def _info(object_type: RObjectType) -> RObjectInfo:
    return RObjectInfo(
        type=object_type,
        object=False,
        attributes=False,
        tag=False,
        gp=0,
        reference=0,
    )


def _symbol(text: str) -> RObject:
    char = RObject(
        info=_info(RObjectType.CHAR),
        value=text.encode(),
        attributes=None,
    )
    return RObject(
        info=_info(RObjectType.SYM),
        value=char,
        attributes=None,
    )


def _pair(key: str, value: RObject, cdr: RObject) -> RObject:
    return RObject(
        info=_info(RObjectType.LIST),
        value=(value, cdr),
        attributes=None,
        tag=_symbol(key),
    )


def _frame(pairs: list[tuple[str, RObject]], nil: RObject) -> RObject:
    head: RObject = nil
    for key, value in reversed(pairs):
        head = _pair(key, value, head)
    return head


def _integer(value: int) -> RObject:
    return RObject(
        info=_info(RObjectType.INT),
        value=np.array([value], dtype=np.int32),
        attributes=None,
    )


def _environment(
    parent: RObject,
    pairs: list[tuple[str, RObject]],
    nil: RObject,
    *,
    hash_entries: list[list[tuple[str, RObject]]] | None = None,
) -> RObject:
    hash_table = nil
    if hash_entries is not None:
        hash_table = RObject(
            info=_info(RObjectType.VEC),
            value=[_frame(entry, nil) for entry in hash_entries],
            attributes=None,
        )
    return RObject(
        info=_info(RObjectType.ENV),
        value=EnvironmentValue(
            locked=False,
            enclosure=parent,
            frame=_frame(pairs, nil),
            hash_table=hash_table,
        ),
        attributes=None,
    )


def _closure(environment: RObject, body: RObject, nil: RObject) -> RObject:
    return RObject(
        info=_info(RObjectType.CLO),
        value=(nil, body),
        attributes=None,
        tag=environment,
    )


def _reference(target: RObject) -> RObject:
    return RObject(
        info=_info(RObjectType.REF),
        value=None,
        attributes=None,
        referenced_object=target,
    )


def test_rdata_adapter_preserves_shared_identity() -> None:
    """REFs to one environment resolve to one archive environment."""
    nil = RObject(
        info=_info(RObjectType.NILVALUE),
        value=None,
        attributes=None,
    )
    root_env = _environment(nil, [("rate", _integer(2))], nil)
    child = _environment(root_env, [("rate", _integer(3))], nil)
    grandchild = _environment(child, [("rate", _integer(2))], nil)
    closure_f = _closure(grandchild, _symbol("rate"), nil)
    closure_g = _closure(child, _symbol("rate"), nil)
    root_env.value.frame = _frame(
        [
            ("rate", _integer(2)),
            ("f", closure_f),
            ("g", _reference(closure_g)),
        ],
        nil,
    )

    tickets = [
        {
            "id": "f",
            "closure": "F0",
            "queries": [
                {
                    "expr": "call",
                    "callee": {"expr": "name", "symbol": "f"},
                }
            ],
        },
        {
            "id": "g",
            "closure": "F1",
            "queries": [
                {
                    "expr": "call",
                    "callee": {"expr": "name", "symbol": "g"},
                }
            ],
        },
    ]
    archive = archive_from_rdata(
        grandchild,
        tickets=tickets,
        droppable={
            ("E2", "rate"): False,
            ("E2", "f"): False,
            ("E2", "g"): False,
        },
    )

    assert archive.closures["F0"].env_id == "E0"
    assert archive.closures["F1"].env_id == "E1"
    assert archive.environments["E0"].parent_id == "E1"
    assert archive.environments["E1"].parent_id == "E2"

    result = plan_handover(archive)
    assert result.accepted
    assert set(result.retained) == {("E0", "rate"), ("E1", "rate")}


def test_rdata_adapter_reads_hash_table_bindings() -> None:
    """Bindings stored in the serialized hash table are ingested."""
    nil = RObject(
        info=_info(RObjectType.NILVALUE),
        value=None,
        attributes=None,
    )
    environment = _environment(
        nil,
        [],
        nil,
        hash_entries=[[("rate", _integer(4))]],
    )
    closure = _closure(environment, _symbol("rate"), nil)
    archive = archive_from_rdata(
        closure,
        tickets=[
            {
                "id": "read",
                "closure": "F0",
                "queries": [
                    {
                        "expr": "call",
                        "callee": {"expr": "lit",
                                   "value": {"@closure": "F0"}},
                    }
                ],
            }
        ],
    )
    assert archive.environments["E0"].bindings["rate"].value == 4
    assert plan_handover(archive).accepted


def test_scale_35_bindings_200_tickets() -> None:
    """The exact search stays fast at the stated maximum size."""
    rng = np.random.default_rng(7)
    environments: list[dict] = []
    bindings_count = 0
    env_count = 12
    for index in range(env_count):
        parent = None if index == 0 else f"e{index - 1}"
        bindings = []
        while bindings_count < 35 and len(bindings) < 3:
            bindings.append(
                {"key": f"k{bindings_count}", "value": int(rng.integers(8))}
            )
            bindings_count += 1
        environments.append(
            {"id": f"e{index}", "parent": parent, "bindings": bindings}
        )

    closures = [
        {
            "id": "c0",
            "env": "e11",
            "body": {"expr": "name", "symbol": "k0"},
        }
    ]
    environments[0]["bindings"].append(
        {
            "key": "c0",
            "value": {"@closure": "c0"},
            "droppable": False,
        }
    )

    tickets = []
    for index in range(200):
        actions = []
        if index % 3 == 0:
            env_id = f"e{int(rng.integers(env_count))}"
            key = next(iter(archive_binding_keys(environments, env_id)), None)
            if key is not None:
                actions.append(
                    {"action": "delete", "env": env_id, "key": key}
                )
        tickets.append(
            {
                "id": f"t{index}",
                "closure": "c0",
                "actions": actions,
                "queries": [
                    {
                        "expr": "call",
                        "callee": {"expr": "name", "symbol": "c0"},
                    }
                ],
            }
        )

    archive = load_archive(
        {"environments": environments, "closures": closures, "tickets": tickets}
    )
    assert len(archive.droppable_bindings) == 35

    start = time.perf_counter()
    result = plan_handover(archive)
    elapsed = time.perf_counter() - start

    assert isinstance(result, HandoverResult)
    assert result.accepted
    assert len(result.ablations) == result.cost
    assert elapsed < 10.0


def archive_binding_keys(
    environments: list[dict],
    env_id: str,
) -> list[str]:
    """Helper returning the local binding keys of an environment."""
    environment = next(item for item in environments if item["id"] == env_id)
    return [
        binding["key"]
        for binding in environment["bindings"]
        if binding.get("droppable", True)
    ]
