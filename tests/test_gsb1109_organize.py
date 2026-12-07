"""Regression tests for the GSB1109 offline INI organizer.

These tests encode the scrolls and rulings from the task brief:

* duplicate ``[ingest]`` sections with case-different ``Port``/``PORT`` and the
  one-backup-two-tickets occupation conflict;
* the two ``empty_lines_in_values`` readings and the continuation-swallow
  trap around a blank line;
* two backup blocks sharing one socket, the signed emission order and the
  alternative ``Port`` socket that keeps every ticket valid;
* a stack of same-value spares picked through one- and two-delete chains;
* the JSON work-order API and the command-line entry point.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from configupdater import organize as organize_module
from configupdater.organize import (
    OrganizeError,
    Organizer,
    ReaderSpec,
    WorkOrder,
    organize,
    organize_work_order,
)

SRC_DIR = Path(organize_module.__file__).resolve().parents[1]

# --- Fixture scrolls (byte-exact layouts from the brief) -------------------

SCROLL_1 = "[ingest]\nPort=cold\n[ingest]\nPORT=warm\n[retry]\nPort=hot\n"

SCROLL_2 = "[ingest]\n  Port=cold\n  Gate=steady\nRate=0\n\n[backup]\n  PORT=warm\n"

SCROLL_3 = (
    "[ingest]\n"
    "  Port=cold\n"
    "  Gate=steady\n"
    "Rate=0\n"
    "[relsec]\n"
    "Relay=armed\n"
    "[portsec]\n"
    "  PORT=warm\n"
)

SCROLL_STACK = (
    "[ingest]\n"
    "Port=cold\n"
    "Gate=steady\n"
    "Rate=0\n"
    "[spare-a]\n"
    "PORT=warm\n"
    "[spare-b]\n"
    "PORT=warm\n"
)

DEFAULT_READER = {"strict": False, "optionxform": "lower"}


def _readers(**overrides: Any) -> dict[str, dict[str, Any]]:
    return {"default": {**DEFAULT_READER, **overrides}}


def _port_ticket(
    ticket_id: str, section: str, *, final_origin: str = "warm"
) -> dict[str, Any]:
    return {
        "id": ticket_id,
        "reader": "default",
        "section": section,
        "steps": [
            {
                "op": "read",
                "key": "port",
                "expect": {
                    "state": "value",
                    "value": _cold_value(section),
                    "origin": _cold_origin(section),
                },
            },
            {"op": "delete_first", "key": "port"},
            {
                "op": "read",
                "key": "port",
                "expect": {"state": "value", "value": "warm", "origin": final_origin},
            },
        ],
    }


def _cold_value(section: str) -> str:
    return "hot" if section == "retry" else "cold"


def _cold_origin(section: str) -> str:
    occurrence = 0
    raw_key = "Port"
    return f"{section}#{occurrence}:{raw_key}#0"


def _s1_order(
    *, tickets: list[dict[str, Any]], warm_sockets: list[str]
) -> dict[str, Any]:
    return {
        "source": SCROLL_1,
        "readers": _readers(),
        "blocks": [
            {
                "id": "warm",
                "location": {
                    "section": "ingest",
                    "section_occurrence": 1,
                    "option": "PORT",
                },
                "raw_text": "PORT=warm\n",
                "sockets": warm_sockets,
            }
        ],
        "sockets": [
            {
                "id": "s-ingest",
                "section": "ingest",
                "anchor": {"kind": "option", "raw_key": "Port", "occurrence": 0},
                "position": "after",
            },
            {
                "id": "s-retry",
                "section": "retry",
                "anchor": {"kind": "option", "raw_key": "Port", "occurrence": 0},
                "position": "after",
            },
        ],
        "tickets": tickets,
    }


# --- Scenario 1: one backup, two sections, competing tickets ----------------


def test_s1_jia_alone_moves_warm_after_first_ingest_port() -> None:
    order = _s1_order(
        tickets=[_port_ticket("jia", "ingest")], warm_sockets=["s-ingest", "s-retry"]
    )
    result = organize_work_order(order)

    assert result["ok"] is True
    assert result["summary"]["moves"] == 1
    assert result["summary"]["assignment"] == {"warm": "s-ingest"}
    assert result["summary"]["byte_line_multiset_preserved"] is True

    scroll = result["scroll"]
    assert scroll is not None
    assert scroll == ("[ingest]\nPort=cold\nPORT=warm\n[ingest]\n[retry]\nPort=hot\n")
    # Section headers keep their original order; the emptied second ingest
    # header is preserved and the warm original line occurs exactly once.
    assert scroll.count("[ingest]\n") == 2
    assert scroll.count("PORT=warm\n") == 1
    assert (
        scroll.index("Port=cold\n")
        < scroll.index("PORT=warm\n")
        < scroll.index("[ingest]\n", 1)
    )

    move = result["moves"][0]
    assert move["block_id"] == "warm"
    assert move["exact_text"] == "PORT=warm\n"
    assert move["original"]["section"] == "ingest"
    assert move["original"]["section_occurrence"] == 1
    assert move["original"]["start_line"] == 4
    assert move["destination"]["section"] == "ingest"
    assert move["destination"]["socket_id"] == "s-ingest"
    assert move["destination"]["position"] == "after"

    report = result["ticket_reports"][0]
    assert report["id"] == "jia"
    assert report["passed"] is True
    final_step = report["steps"][-1]
    assert final_step["passed"] is True
    observation = final_step["observation"]
    assert observation["state"] == "value"
    assert observation["raw_key"] == "PORT"
    assert observation["value"] == "warm"
    assert observation["origin"] == "warm"


def test_s1_yi_alone_moves_warm_after_retry_port() -> None:
    order = _s1_order(tickets=[_port_ticket("yi", "retry")], warm_sockets=["s-retry"])
    result = organize_work_order(order)

    assert result["ok"] is True
    assert result["summary"]["assignment"] == {"warm": "s-retry"}
    assert result["scroll"] == (
        "[ingest]\nPort=cold\n[ingest]\n[retry]\nPort=hot\nPORT=warm\n"
    )
    report = result["ticket_reports"][0]
    assert report["passed"] is True
    assert report["steps"][-1]["observation"]["origin"] == "warm"
    assert report["steps"][-1]["observation"]["value"] == "warm"


def test_s1_both_tickets_conflict_produces_no_scroll_and_names_occupation() -> None:
    jia = _port_ticket("jia", "ingest")
    yi = _port_ticket("yi", "retry")
    order = _s1_order(tickets=[jia, yi], warm_sockets=["s-ingest", "s-retry"])

    result = organize_work_order(order)

    assert result["ok"] is False
    assert result["scroll"] is None
    assert result["moves"] == []
    kinds = {diagnostic["kind"] for diagnostic in result["diagnostics"]}
    assert "mutual_occupation" in kinds

    occupation = next(
        d for d in result["diagnostics"] if d["kind"] == "mutual_occupation"
    )
    assert occupation["details"]["block_id"] == "warm"
    claim_sections = {claim["section"] for claim in occupation["details"]["claims"]}
    assert claim_sections == {"ingest", "retry"}
    assert {
        socket["socket_id"] for socket in occupation["details"]["approved_sockets"]
    } == {
        "s-ingest",
        "s-retry",
    }

    reports = {report["id"]: report for report in result["ticket_reports"]}
    assert reports["jia"]["passed"] is True
    assert reports["yi"]["passed"] is False
    final_yi = reports["yi"]["steps"][-1]["observation"]
    assert final_yi["state"] == "missing"


# --- Scenario 2: empty-line continuation readings ---------------------------


def _scenario2_ticket(reader_id: str) -> dict[str, Any]:
    return {
        "id": f"t-{reader_id}",
        "reader": reader_id,
        "section": "ingest",
        "steps": [
            {
                "op": "read",
                "key": "port",
                "expect": {
                    "state": "value",
                    "value": "cold",
                    "origin": "ingest#0:Port#0",
                },
            },
            {
                "op": "read",
                "key": "gate",
                "expect": {"state": "value", "value": "steady"},
            },
            {"op": "read", "key": "rate", "expect": {"state": "value", "value": "0"}},
            {"op": "delete_first", "key": "port"},
            {
                "op": "read",
                "key": "port",
                "expect": {"state": "value", "value": "warm", "origin": "warm"},
            },
        ],
    }


def _scenario2_order(approved_sockets: list[str]) -> dict[str, Any]:
    readers = {
        "keep": {"strict": False, "empty_lines_in_values": True},
        "end": {"strict": False, "empty_lines_in_values": False},
    }
    tickets = [_scenario2_ticket(reader_id) for reader_id in ("keep", "end")]
    return {
        "source": SCROLL_2,
        "readers": readers,
        "blocks": [
            {
                "id": "warm",
                "location": {"section": "backup", "option": "PORT"},
                "raw_text": "  PORT=warm\n",
                "sockets": approved_sockets,
            }
        ],
        "sockets": [
            {
                "id": "s-gate",
                "section": "ingest",
                "anchor": {"kind": "option", "raw_key": "Gate"},
                "position": "after",
            },
            {
                "id": "s-rate-pre",
                "section": "ingest",
                "anchor": {"kind": "option", "raw_key": "Rate"},
                "position": "after",
            },
            {
                "id": "s-blank-post",
                "section": "ingest",
                "anchor": {"kind": "space_after_option", "raw_key": "Rate"},
                "position": "after",
            },
        ],
        "tickets": tickets,
    }


def test_s2_gate_socket_passes_both_empty_line_readings() -> None:
    order = _scenario2_order(["s-gate", "s-rate-pre", "s-blank-post"])
    result = organize_work_order(order)

    assert result["ok"] is True
    assert result["summary"]["assignment"] == {"warm": "s-gate"}
    scroll = result["scroll"]
    assert scroll is not None
    assert "  Gate=steady\n  PORT=warm\nRate=0\n" in scroll
    for report in result["ticket_reports"]:
        assert report["passed"] is True
        rate_step = report["steps"][2]
        assert rate_step["observation"]["value"] == "0"
        assert report["steps"][-1]["observation"]["value"] == "warm"
        assert report["steps"][-1]["observation"]["origin"] == "warm"


def test_s2_after_blank_only_names_swallowed_owner_and_losing_ticket() -> None:
    order = _scenario2_order(["s-blank-post"])
    result = organize_work_order(order)

    assert result["ok"] is False
    assert result["scroll"] is None
    segments = [d for d in result["diagnostics"] if d["kind"] == "blocking_segment"]
    assert len(segments) == 1
    segment = segments[0]
    assert segment["details"]["ticket"] == "t-keep"
    assert segment["details"]["block_id"] == "warm"
    assert segment["details"]["segment"] == "  PORT=warm\n"
    owner = segment["details"]["actual_owner"]
    assert owner["section"] == "ingest"
    assert owner["raw_key"] == "Rate"
    assert owner["value"] == "0\n\nPORT=warm"

    reports = {report["id"]: report for report in result["ticket_reports"]}
    assert reports["t-end"]["passed"] is True
    assert reports["t-keep"]["passed"] is False
    rate_obs = reports["t-keep"]["steps"][2]["observation"]
    assert rate_obs["value"] == "0\n\nPORT=warm"
    assert rate_obs["swallowed"][0]["block_id"] == "warm"
    final_obs = reports["t-keep"]["steps"][-1]["observation"]
    assert final_obs["state"] == "missing"


def test_s2_rate_before_blank_swallowed_under_both_readings() -> None:
    order = _scenario2_order(["s-rate-pre"])
    result = organize_work_order(order)

    assert result["ok"] is False
    segments = [d for d in result["diagnostics"] if d["kind"] == "blocking_segment"]
    tickets_named = {segment["details"]["ticket"] for segment in segments}
    assert tickets_named == {"t-keep", "t-end"}
    for segment in segments:
        assert segment["details"]["actual_owner"]["raw_key"] == "Rate"
        assert segment["details"]["actual_owner"]["value"] == "0\nPORT=warm"


# --- Scenario 3: shared socket, signed order, alternative socket ------------


def _scenario3_order(
    sign_order: list[str],
    *,
    allow_alt: bool = False,
    port_socket_order: list[str] | None = None,
) -> dict[str, Any]:
    sockets: list[dict[str, Any]] = [
        {
            "id": "s-common",
            "section": "ingest",
            "anchor": {"kind": "option", "raw_key": "Gate"},
            "position": "after",
            "sign_order": sign_order,
        }
    ]
    if allow_alt:
        sockets.append(
            {
                "id": "s-alt-port",
                "section": "ingest",
                "anchor": {"kind": "option", "raw_key": "Gate"},
                "position": "before",
            }
        )
    blocks = [
        {
            "id": "relay",
            "location": {"section": "relsec", "option": "Relay"},
            "raw_text": "Relay=armed\n",
            "sockets": ["s-common"],
        },
        {
            "id": "port",
            "location": {"section": "portsec", "option": "PORT"},
            "raw_text": "  PORT=warm\n",
            "sockets": port_socket_order or ["s-common"],
        },
    ]
    tickets = [
        {
            "id": "relay-ticket",
            "reader": "default",
            "section": "ingest",
            "steps": [
                {
                    "op": "read",
                    "key": "relay",
                    "expect": {"state": "value", "value": "armed", "origin": "relay"},
                },
                {
                    "op": "read",
                    "key": "rate",
                    "expect": {"state": "value", "value": "0"},
                },
            ],
        },
        _port_ticket("port-ticket", "ingest", final_origin="port"),
    ]
    return {
        "source": SCROLL_3,
        "readers": _readers(),
        "blocks": blocks,
        "sockets": sockets,
        "tickets": tickets,
    }


def test_s3_common_relay_first_swallows_port_and_fails_both_tickets() -> None:
    result = organize_work_order(_scenario3_order(["relay", "port"]))

    assert result["ok"] is False
    assert result["scroll"] is None
    segments = [d for d in result["diagnostics"] if d["kind"] == "blocking_segment"]
    assert segments, "expected a blocking_segment diagnostic for the shared socket"
    segment = next(s for s in segments if s["details"]["block_id"] == "port")
    owner = segment["details"]["actual_owner"]
    assert owner["raw_key"] == "Relay"
    assert owner["value"] == "armed\nPORT=warm"

    reports = {report["id"]: report for report in result["ticket_reports"]}
    relay_step = reports["relay-ticket"]["steps"][0]
    assert relay_step["passed"] is False
    assert relay_step["observation"]["value"] == "armed\nPORT=warm"
    assert relay_step["observation"]["swallowed"][0]["block_id"] == "port"
    port_final = reports["port-ticket"]["steps"][-1]["observation"]
    assert port_final["state"] == "missing"


def test_s3_common_port_first_order_shares_socket_successfully() -> None:
    result = organize_work_order(_scenario3_order(["port", "relay"]))

    assert result["ok"] is True
    assert result["summary"]["moves"] == 2
    assert result["summary"]["assignment"] == {"relay": "s-common", "port": "s-common"}
    scroll = result["scroll"]
    assert scroll is not None
    assert "  Gate=steady\n  PORT=warm\nRelay=armed\nRate=0\n" in scroll

    orders = {
        move["block_id"]: move["destination"]["socket_order"]
        for move in result["moves"]
    }
    assert orders == {"port": 0, "relay": 1}
    reports = {report["id"]: report for report in result["ticket_reports"]}
    assert reports["relay-ticket"]["passed"] is True
    assert reports["port-ticket"]["passed"] is True
    assert reports["port-ticket"]["steps"][-1]["observation"]["origin"] == "port"


@pytest.mark.parametrize("reader_mode", ["keep", "end"])
@pytest.mark.parametrize("block_id", ["relay", "port"])
def test_s3_each_backup_alone_at_common_is_independent_under_both_readers(
    reader_mode: str, block_id: str
) -> None:
    reader_opts = {"strict": False, "empty_lines_in_values": reader_mode == "keep"}
    if block_id == "relay":
        order: dict[str, Any] = {
            "source": SCROLL_3,
            "readers": {"r": reader_opts},
            "blocks": [
                {
                    "id": "relay",
                    "location": {"section": "relsec", "option": "Relay"},
                    "sockets": ["s-common"],
                }
            ],
            "sockets": [
                {
                    "id": "s-common",
                    "section": "ingest",
                    "anchor": {"kind": "option", "raw_key": "Gate"},
                    "position": "after",
                }
            ],
            "tickets": [
                {
                    "id": "r",
                    "reader": "r",
                    "section": "ingest",
                    "steps": [
                        {
                            "op": "read",
                            "key": "relay",
                            "expect": {
                                "state": "value",
                                "value": "armed",
                                "origin": "relay",
                            },
                        },
                        {
                            "op": "read",
                            "key": "rate",
                            "expect": {"state": "value", "value": "0"},
                        },
                    ],
                }
            ],
        }
    else:
        order = {
            "source": SCROLL_3,
            "readers": {"r": reader_opts},
            "blocks": [
                {
                    "id": "port",
                    "location": {"section": "portsec", "option": "PORT"},
                    "sockets": ["s-common"],
                }
            ],
            "sockets": [
                {
                    "id": "s-common",
                    "section": "ingest",
                    "anchor": {"kind": "option", "raw_key": "Gate"},
                    "position": "after",
                }
            ],
            "tickets": [
                {
                    "id": "p",
                    "reader": "r",
                    "section": "ingest",
                    "steps": [
                        {
                            "op": "read",
                            "key": "port",
                            "expect": {
                                "state": "value",
                                "value": "cold",
                                "origin": "ingest#0:Port#0",
                            },
                        },
                        {"op": "delete_first", "key": "port"},
                        {
                            "op": "read",
                            "key": "port",
                            "expect": {
                                "state": "value",
                                "value": "warm",
                                "origin": "port",
                            },
                        },
                    ],
                }
            ],
        }
    result = organize_work_order(order)
    assert result["ok"] is True, result["diagnostics"]
    assert result["ticket_reports"][0]["passed"] is True


def test_s3_alternative_port_socket_keeps_relay_and_post_delete_warm() -> None:
    order = _scenario3_order(
        ["relay", "port"], allow_alt=True, port_socket_order=["s-common", "s-alt-port"]
    )
    result = organize_work_order(order)

    assert result["ok"] is True, result["diagnostics"]
    assert result["summary"]["assignment"] == {
        "relay": "s-common",
        "port": "s-alt-port",
    }
    scroll = result["scroll"]
    assert scroll is not None
    assert ("  Port=cold\n  PORT=warm\n  Gate=steady\nRelay=armed\nRate=0\n") in scroll
    reports = {report["id"]: report for report in result["ticket_reports"]}
    assert reports["relay-ticket"]["passed"] is True
    assert reports["port-ticket"]["passed"] is True
    assert reports["port-ticket"]["steps"][-1]["observation"]["origin"] == "port"
    port_move = next(move for move in result["moves"] if move["block_id"] == "port")
    assert port_move["destination"]["socket_id"] == "s-alt-port"
    assert port_move["destination"]["position"] == "before"


# --- Generalized stack: same-value spares, one vs two deletes --------------


def test_stack_same_value_spares_chain_through_one_and_two_deletes() -> None:
    order = {
        "source": SCROLL_STACK,
        "readers": _readers(),
        "blocks": [
            {
                "id": "warm-a",
                "location": {"section": "spare-a", "option": "PORT"},
                "sockets": ["s-early", "s-late"],
            },
            {
                "id": "warm-b",
                "location": {"section": "spare-b", "option": "PORT"},
                "sockets": ["s-early", "s-late"],
            },
        ],
        "sockets": [
            {
                "id": "s-early",
                "section": "ingest",
                "anchor": {"kind": "option", "raw_key": "Port"},
                "position": "after",
            },
            {
                "id": "s-late",
                "section": "ingest",
                "anchor": {"kind": "option", "raw_key": "Gate"},
                "position": "after",
            },
        ],
        "tickets": [
            {
                "id": "one-del",
                "reader": "default",
                "section": "ingest",
                "steps": [
                    {"op": "delete_first", "key": "port"},
                    {
                        "op": "read",
                        "key": "port",
                        "expect": {
                            "state": "value",
                            "value": "warm",
                            "origin": "warm-a",
                        },
                    },
                ],
            },
            {
                "id": "two-del",
                "reader": "default",
                "section": "ingest",
                "steps": [
                    {"op": "delete_first", "key": "port"},
                    {"op": "delete_first", "key": "port"},
                    {
                        "op": "read",
                        "key": "port",
                        "expect": {
                            "state": "value",
                            "value": "warm",
                            "origin": "warm-b",
                        },
                    },
                ],
            },
        ],
    }

    result = organize_work_order(order)
    assert result["ok"] is True, result["diagnostics"]
    # Minimum two moves; the tie-break picks the earlier socket for both and
    # the shared socket keeps work-order block order (a before b).
    assert result["summary"]["moves"] == 2
    assert result["summary"]["assignment"] == {"warm-a": "s-early", "warm-b": "s-early"}
    assert result["scroll"].count("PORT=warm\n") == 2

    reports = {report["id"]: report for report in result["ticket_reports"]}
    one_final = reports["one-del"]["steps"][-1]["observation"]
    assert one_final["origin"] == "warm-a"
    assert one_final["value"] == "warm"

    two_steps = reports["two-del"]["steps"]
    assert two_steps[1]["op"] == "delete_first"
    assert two_steps[1]["observation"]["deleted"]["origin"] == "warm-a"
    two_final = two_steps[-1]["observation"]
    assert two_final["origin"] == "warm-b"
    assert two_final["value"] == "warm"


def test_minimal_move_count_prefers_fewer_blocks() -> None:
    # A single ticket can be satisfied by moving the only backup; the planner
    # must not move blocks that are not needed.
    order = _s1_order(
        tickets=[_port_ticket("jia", "ingest")], warm_sockets=["s-ingest"]
    )
    result = organize_work_order(order)
    assert result["ok"] is True
    assert result["summary"]["moves"] == 1
    assert len(result["moves"]) == 1


# --- Native state distinctions and direct API ------------------------------


def test_observation_states_empty_valueless_and_missing() -> None:
    source = "[s]\nEmpty=\nBlank: \nNoValue\n"
    order = WorkOrder.coerce(
        {
            "source": source,
            "organizer_reader": {"strict": False, "allow_no_value": True},
            "readers": {"nv": {"strict": False, "allow_no_value": True}},
            "blocks": [],
            "sockets": [],
            "tickets": [
                {
                    "id": "states",
                    "reader": "nv",
                    "section": "s",
                    "steps": [
                        {
                            "op": "read",
                            "key": "empty",
                            "expect": {"state": "empty", "value": ""},
                        },
                        {
                            "op": "read",
                            "key": "blank",
                            "expect": {"state": "empty", "value": ""},
                        },
                        {
                            "op": "read",
                            "key": "novalue",
                            "expect": {"state": "no_value"},
                        },
                        {"op": "read", "key": "absent", "expect": {"state": "missing"}},
                    ],
                }
            ],
        }
    )
    result = Organizer(order).run()
    assert result.ok is True
    report = result.tickets[0]
    states = [step.observation.state for step in report.steps]
    assert states == ["empty", "empty", "no_value", "missing"]
    assert report.passed is True


def test_organize_accepts_work_order_object_and_returns_result() -> None:
    order = WorkOrder.coerce(
        _s1_order(tickets=[_port_ticket("jia", "ingest")], warm_sockets=["s-ingest"])
    )
    result = organize(order)
    assert isinstance(result, organize_module.OrganizeResult)
    assert result.ok is True


def test_unknown_socket_reference_raises() -> None:
    order = _s1_order(
        tickets=[_port_ticket("jia", "ingest")], warm_sockets=["does-not-exist"]
    )
    with pytest.raises(OrganizeError, match="unknown socket"):
        organize_work_order(order)


def test_reader_spec_open_applies_case_folding() -> None:
    reader = ReaderSpec(name="keep", optionxform="keep")
    updater = reader.open("[s]\nPort=cold\nPORT=warm\n")
    section = updater["s"]
    assert section["Port"].raw_key == "Port"
    assert section["PORT"].raw_key == "PORT"
    with pytest.raises(KeyError):
        section["port"]


# --- Fast model agrees with the real parser on the trap geometries ----------


def test_fast_model_matches_native_continuation_boundaries() -> None:
    from configupdater.organize import FastReader

    geometries = [
        (
            "gate",
            SCROLL_2.replace("Rate=0\n\n[backup]", "  PORT=warm\nRate=0\n\n[backup]"),
            {"empty_lines_in_values": True},
        ),
        (
            "blank-keep",
            SCROLL_2.replace("Rate=0\n\n[backup]", "Rate=0\n\n  PORT=warm\n[backup]"),
            {"empty_lines_in_values": True},
        ),
        (
            "blank-end",
            SCROLL_2.replace("Rate=0\n\n[backup]", "Rate=0\n\n  PORT=warm\n[backup]"),
            {"empty_lines_in_values": False},
        ),
        (
            "relay-first",
            SCROLL_3.replace(
                "Rate=0\n[relsec]", "Relay=armed\n  PORT=warm\nRate=0\n[relsec]"
            ),
            {"empty_lines_in_values": True},
        ),
    ]
    for name, text, opts in geometries:
        reader = ReaderSpec(name=name, **opts)
        fast_doc = FastReader(reader).parse(
            text.splitlines(keepends=True), [None] * len(text.splitlines())
        )
        from configupdater import ConfigUpdater

        native = ConfigUpdater(strict=False, **opts)
        native.read_string(text)
        native_ingest = native["ingest"]
        fast_ingest = next(s for s in fast_doc.sections if s.name == "ingest")
        native_by_key = {o.raw_key: o.value for o in native_ingest.option_blocks()}
        fast_by_key = {o.raw_key: o.value for o in fast_ingest.options}
        for raw_key, native_value in native_by_key.items():
            assert fast_by_key.get(raw_key) == native_value, name


# --- Command line entry point ----------------------------------------------


def _run_cli(work_order: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "configupdater.organize", str(work_order), *extra],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parents[1]),
        check=False,
    )


def test_cli_success_writes_scroll_and_report(tmp_path: Path) -> None:
    work_order = tmp_path / "order.json"
    work_order.write_text(
        json.dumps(
            _s1_order(
                tickets=[_port_ticket("jia", "ingest")], warm_sockets=["s-ingest"]
            )
        ),
        encoding="utf-8",
    )
    scroll_out = tmp_path / "scroll.ini"
    report_out = tmp_path / "report.json"
    proc = _run_cli(
        work_order, "--scroll-out", str(scroll_out), "--report-out", str(report_out)
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert scroll_out.read_text(encoding="utf-8") == report["scroll"]
    assert "PORT=warm" in scroll_out.read_text(encoding="utf-8")


def test_cli_conflict_exits_2_and_writes_no_scroll(tmp_path: Path) -> None:
    work_order = tmp_path / "order.json"
    work_order.write_text(
        json.dumps(
            _s1_order(
                tickets=[_port_ticket("jia", "ingest"), _port_ticket("yi", "retry")],
                warm_sockets=["s-ingest", "s-retry"],
            )
        ),
        encoding="utf-8",
    )
    scroll_out = tmp_path / "scroll.ini"
    report_out = tmp_path / "report.json"
    proc = _run_cli(
        work_order, "--scroll-out", str(scroll_out), "--report-out", str(report_out)
    )
    assert proc.returncode == 2
    assert "mutual_occupation" in proc.stderr
    assert not scroll_out.exists()
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert any(d["kind"] == "mutual_occupation" for d in report["diagnostics"])


def test_cli_reads_source_path_relative_to_order(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "original.ini").write_text(SCROLL_1, encoding="utf-8")
    order = _s1_order(tickets=[_port_ticket("yi", "retry")], warm_sockets=["s-retry"])
    order.pop("source")
    order["source_path"] = "original.ini"
    work_order = work_dir / "order.json"
    work_order.write_text(json.dumps(order), encoding="utf-8")
    proc = _run_cli(work_order, "--pretty")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["ok"] is True
    assert report["summary"]["assignment"] == {"warm": "s-retry"}
