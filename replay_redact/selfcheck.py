#!/usr/bin/env python3
"""Deterministic self-checks for the replay-redaction engine.

Run with the project virtualenv from the workspace root:

    .venv/bin/python -m replay_redact.selfcheck

These checks use the installed pgn_read library for every export string.  The
canonical end-to-end file flow is exercised by ``examples/canonical/demo.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .engine import (
    DESTR_DROP_EMPTY,
    FULL,
    Instance,
    _walk_moves,
    analyze_move_facts,
    evaluate_assignment,
    index_occurrences,
    load_instance,
    parse_pgn_text,
    render_exports,
    solve,
    solve_per_ticket,
)

WORKSPACE = Path(__file__).resolve().parents[1]

CLOCK_PGN = (
    '[Event "T"]\n[Site "X"]\n[Date "2026.12.05"]\n'
    '[White "W"]\n[Black "B"]\n[Result "*"]\n\n'
    "1. e4 {[%clk 0:01:00]} e5 *\n"
)

CLOCK_ACTIONS = [
    {"id": "delete", "action": "delete", "replacement": None, "fee": 0},
    {"id": "empty", "action": "replace", "replacement": "{}", "fee": 1},
    {"id": "redact", "action": "replace", "replacement": "{[%redacted 0]}", "fee": 2},
]


def clock_instance(replay_flavour: str = DESTR_DROP_EMPTY, actions=None,
                   extra_coach_anchors=None) -> Instance:
    game = parse_pgn_text(CLOCK_PGN)
    occurrences = index_occurrences(game, CLOCK_PGN)
    coach = {
        "ticket_id": "coach",
        "export": FULL,
        "move_number_records": [
            {"check_id": "coach:e5", "san": "e5",
             "move": {"fullmove": 1, "color": "b", "rav_path": []}, "printed": True},
        ],
        "fragment_anchors": extra_coach_anchors or [],
    }
    replay = {
        "ticket_id": "replay",
        "export": replay_flavour,
        "flavour": replay_flavour,
        "move_number_records": [
            {"check_id": "replay:e5", "san": "e5",
             "move": {"fullmove": 1, "color": "b", "rav_path": []}, "printed": False},
        ],
        "fragment_anchors": [],
    }
    approvals = [{"approval_id": "A1", "occurrence": 1,
                  "actions": actions if actions is not None else CLOCK_ACTIONS}]
    return Instance(CLOCK_PGN, None, approvals, [coach, replay], game, occurrences)


def check_prompt_export_mechanics() -> None:
    """The exact strings behind the brief's worked example."""
    game = parse_pgn_text(CLOCK_PGN)
    renders = render_exports(game)
    assert renders[FULL] == "\n1. e4 {[%clk 0:01:00]} 1... e5 *", renders[FULL]
    assert renders["destr_structured"] == "\n1. e4 e5 *", renders["destr_structured"]
    assert renders[DESTR_DROP_EMPTY] == "\n1. e4 e5 *", renders[DESTR_DROP_EMPTY]

    for token, expected_full, expected_destr in (
        ("{}", "\n1. e4 {} 1... e5 *", "\n1. e4 {} 1... e5 *"),
        ("{[%redacted 0]}", "\n1. e4 {[%redacted 0]} 1... e5 *", "\n1. e4 e5 *"),
    ):
        variant = CLOCK_PGN.replace("{[%clk 0:01:00]}", token)
        vgame = parse_pgn_text(variant)
        vr = render_exports(vgame)
        assert vr[FULL] == expected_full, (token, vr[FULL])
        assert vr["destr_structured"] == expected_destr, (token, vr["destr_structured"])

    deleted = CLOCK_PGN.replace("{[%clk 0:01:00]} ", "")
    dgame = parse_pgn_text(deleted)
    dr = render_exports(dgame)
    assert dr[FULL] == "\n1. e4 e5 *", dr[FULL]
    print("PASS - prompt example export mechanics (full vs de-structured indicators)")


def check_clock_optimization_narrative() -> None:
    inst = clock_instance()
    solution = solve(inst)
    assert solution.feasible, [c.to_dict() for c in solution.evaluation["checks"] if not c.ok]
    assert solution.total_fee == 1
    assert solution.choices[1]["id"] == "empty"

    coach_only = solve(inst, tickets=[inst.tickets[0]])
    assert coach_only.feasible and coach_only.choices[1]["id"] == "empty"

    replay_only = solve(inst, tickets=[inst.tickets[1]])
    assert replay_only.feasible and replay_only.choices[1]["id"] == "delete"
    assert replay_only.total_fee == 0
    print("PASS - clock scope: ticket1->{} , ticket2->delete , joint min cost {} fee1")


def check_tie_break_by_slip_order() -> None:
    actions = [
        {"id": "first_listed_same_fee", "action": "replace",
         "replacement": "{[%redacted 1]}", "fee": 1},
        {"id": "second_listed_same_fee", "action": "replace",
         "replacement": "{[%redacted 2]}", "fee": 1},
    ]
    inst = clock_instance(actions=actions)
    solution = solve(inst)
    assert solution.feasible
    assert solution.choices[1]["id"] == "first_listed_same_fee", solution.choices[1]
    print("PASS - equal fees resolve by approval-slip action order")


def check_infeasible_fallback() -> None:
    impossible_anchor = [{
        "check_id": "impossible", "row": 1, "col": 0,
        "fragment": "ZZZ_FRAGMENT_NEVER_IN_EXPORT_9f3", "require_coordinate": True,
    }]
    inst = clock_instance(extra_coach_anchors=impossible_anchor)
    joint = solve(inst)
    assert not joint.feasible
    assert joint.failure_report, "expected aggregated failure positions"
    per_ticket = solve_per_ticket(inst)
    assert not per_ticket["coach"].feasible
    assert per_ticket["replay"].feasible and per_ticket["replay"].total_fee == 0
    print("PASS - impossible sign-off -> no joint solution; replay ticket still achievable alone")


def check_wrap_coordinate_choice() -> None:
    """Near the 79-column native wrap limit, two same-kind replacements of
    different lengths keep move numbers correct but one shifts a signed
    zero-based row/column in the full export.  The strict coordinate ticket
    forces the length-preserving substitute even when it costs more."""
    host = parse_pgn_text('[Event "W"]\n[Result "*"]\n\n1. e4 *\n')
    tags = host._tags

    def stream(npad: int, note: str, anchor: str = "Na5"):
        tokens: list[str] = []
        for i in range(npad):
            tokens.append(f"Pa{i}")
            tokens.append(f"Pb{i}")
        tokens.append(note)
        tokens.append(anchor)
        tokens.append("*")
        return tokens

    def anchor_coord(tokens):
        host._text = ['[Event "W"]', '[Result "*"]'] + tokens
        host._movetext_offset = 2
        renders = render_exports(host)
        moves = _walk_moves(tokens[:-1], 2, tags)
        facts = analyze_move_facts(renders[FULL], moves)
        return facts[len(moves) - 1], renders[FULL], moves[-1]

    orig_note = "{[" + "x" * 10 + "]}"
    safe_note = "{[" + "y" * 10 + "]}"          # same rendered length as original
    unsafe_note = "{[" + "z" * 14 + "]}"        # same kind, different length
    chosen_npad = None
    for npad in range(6, 16):
        c0, _, move = anchor_coord(stream(npad, orig_note))
        cs, _, _ = anchor_coord(stream(npad, unsafe_note))
        if c0["found"] and cs["found"] and (cs["row"], cs["col"]) != (c0["row"], c0["col"]):
            chosen_npad = npad
            break
    assert chosen_npad is not None, "could not construct coordinate-sensitive wrap case"

    orig_tokens = stream(chosen_npad, orig_note)
    c0, full_orig, move = anchor_coord(orig_tokens)
    signed_row, signed_col = c0["row"], c0["col"]
    assert full_orig.split("\n")[signed_row][signed_col:signed_col + len(move["san"])] == move["san"]

    occ_index = 2 + chosen_npad * 2  # absolute index of the note in game._text
    occurrences = [{
        "ordinal": 1, "token_index": occ_index, "token": orig_note,
        "source_start": 0, "source_end": len(orig_note), "move": None,
    }]
    coach = {
        "ticket_id": "coach_wrap",
        "export": FULL,
        "move_number_records": [
            {"check_id": "wrap:anchor-number", "san": move["san"],
             "move": {"fullmove": move["fullmove"], "color": move["color"], "rav_path": []},
             "printed": True},
        ],
        "fragment_anchors": [{
            "check_id": "wrap:signed-coordinate", "row": signed_row, "col": signed_col,
            "fragment": move["san"], "require_coordinate": True,
        }],
    }
    replay = {"ticket_id": "replay_wrap", "export": DESTR_DROP_EMPTY,
              "flavour": DESTR_DROP_EMPTY, "move_number_records": [], "fragment_anchors": []}
    approvals = [{"approval_id": "A-wrap", "occurrence": 1, "actions": [
        {"id": "wrap_cheap_shifts_coordinate", "action": "replace",
         "replacement": unsafe_note, "fee": 1},
        {"id": "wrap_pricy_preserves_coordinate", "action": "replace",
         "replacement": safe_note, "fee": 2},
    ]}]
    inst = Instance("".join(orig_tokens), None, approvals, [coach, replay], host, occurrences)
    variables = __import__("replay_redact.engine", fromlist=["build_variables"]).build_variables(inst)

    unsafe_choice = {1: approvals[0]["actions"][0]}
    eval_unsafe = evaluate_assignment(inst, variables, unsafe_choice)
    anchor_check = next(c for c in eval_unsafe["checks"] if c.check_id == "wrap:signed-coordinate")
    assert not anchor_check.ok, "the length-shifting variant must break the signed coordinate"

    solution = solve(inst)
    assert solution.feasible, [c.to_dict() for c in solution.evaluation["checks"] if not c.ok]
    assert solution.choices[1]["id"] == "wrap_pricy_preserves_coordinate", solution.choices[1]
    assert solution.total_fee == 2
    print(f"PASS - wrap case (npad={chosen_npad}, signed=({signed_row},{signed_col})): "
          f"cheap length variant shifts signed coordinate; solver selects coordinate-preserving "
          f"same-length substitute at fee 2")


def check_canonical_inputs_regression() -> None:
    input_dir = WORKSPACE / "examples" / "canonical" / "input"
    pgn = input_dir / "canonical.pgn"
    if not pgn.is_file():
        print("SKIP - canonical inputs not built (run examples/canonical/demo.py)")
        return
    inst = load_instance(pgn, input_dir / "approvals.json",
                         [input_dir / "ticket_coach_full.json",
                          input_dir / "ticket_replay_destr.json"])
    assert len(inst.occurrences) == 4
    assert all(occ["move"] is not None for occ in inst.occurrences), \
        "every occurrence must map to its enclosing real move"
    solution = solve(inst)
    assert solution.feasible
    print("PASS - canonical input suite loads, occurrence->move mapping populated, joint optimum feasible")


def main() -> int:
    tests = [
        check_prompt_export_mechanics,
        check_clock_optimization_narrative,
        check_tie_break_by_slip_order,
        check_infeasible_fallback,
        check_wrap_coordinate_choice,
        check_canonical_inputs_regression,
    ]
    failures = []
    for test in tests:
        try:
            test()
        except Exception as exc:  # noqa: BLE001
            failures.append((test.__name__, exc))
            print(f"FAIL - {test.__name__}: {type(exc).__name__}: {exc}")
    print()
    if failures:
        print(f"SELFCHECK FAILED: {len(failures)} test(s)")
        return 1
    print(f"ALL {len(tests)} SELF-CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
