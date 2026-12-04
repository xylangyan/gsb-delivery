#!/usr/bin/env python3
"""Canonical end-to-end demonstration for the 60007 shared-PGN task.

Builds a self-contained instance from the prompt's own worked material:

* occurrence 1 is the exact clock fragment ``1. e4 {[%clk 0:01:00]} e5`` with
  the signed full-export ``1...`` before e5 and a de-structured exit with no
  black number; approved actions cost 0 (delete), 1 (native ``{}``) and 2
  (``{[%redacted 0]}``), in slip order.
* occurrence 2 is a later structured note covered by a second approval with
  two same-kind replacements of different lengths.  Its coordinate-sensitive
  wrap behaviour is asserted separately in ``replay_redact/selfcheck.py``.
* a RAV variation tree and two untouched historical comments exercise the
  move/variation correspondence and the rule that only approved notes change.

The instance is written to ``examples/canonical/input/`` (the CLI can solve
it) and deliverables to ``examples/canonical/out/``.  Run:

    .venv/bin/python examples/canonical/demo.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKSPACE))

from replay_redact.engine import (  # noqa: E402
    DESTR_DROP_EMPTY,
    FULL,
    _walk_moves,
    build_shared_pgn,
    build_variables,
    evaluate_assignment,
    index_occurrences,
    load_instance,
    locate_fragment,
    parse_pgn_text,
    render_exports,
    solve,
    solve_per_ticket,
    verify_deliverable,
    write_json,
)

INPUT_DIR = Path(__file__).resolve().parent / "input"
OUT_DIR = Path(__file__).resolve().parent / "out"

CLOCK_TOKEN = "{[%clk 0:01:00]}"
WRAP_ORIG = "{[%clk 2:34:56]}"
WRAP_SHORT = "{[%redacted 0]}"
WRAP_LONG = "{[%redacted 123456789]}"
TAIL_EVAL = "{[%eval 0.2]}"

# A coherent legal line.  The wrap note sits after white 9.h3; the following
# black move is 9...Na5 (the earlier 3...a6 is a different move, so no
# duplicate-square error is triggered in the pgn-read board state).
MOVETEXT = (
    "1. e4 {clk} e5 (1... e6 2. Nf3) 2. Nf3 Nc6 3. Bb5 a6 4. Ba4 Nf6 "
    "5. O-O Be7 6. Re1 b5 7. Bb3 d6 8. c3 O-O 9. h3 {wrap} Na5 "
    "10. Qc2 {[%eval 0.2]} {A long historical coach note that is not part "
    "of any approval scope and must remain untouched.} Bb7 11. d4 *"
)


def build_pgn(clock_token: str = CLOCK_TOKEN, wrap_token: str = WRAP_ORIG) -> str:
    movetext = MOVETEXT.replace("{clk}", clock_token).replace("{wrap}", wrap_token)
    return "\n".join(
        [
            '[Event "Canonical Replay"]',
            '[Site "Studio"]',
            '[Date "2026.12.05"]',
            '[White "Coach"]',
            '[Black "Replay"]',
            '[Result "*"]',
            "",
            movetext,
            "",
        ]
    )


def anchor_for(export_text: str, fragment: str, check_id: str) -> dict:
    locs = locate_fragment(export_text, fragment)
    if not locs:
        raise AssertionError(f"anchor fragment {fragment!r} not found in export")
    loc = locs[0]
    return {"check_id": check_id, "row": loc["row"], "col": loc["col"],
            "fragment": fragment, "require_coordinate": True}


def brute_force_optimum(instance, variables):
    """Exhaustive reference over the small canonical menu using the engine's
    single-parse renderer (no per-permutation re-parse)."""
    menus = [v["actions"] for v in variables]
    best = None
    choice: dict[int, dict] = {}

    def rec(index: int, fee: int):
        nonlocal best
        if index == len(variables):
            evaluation = evaluate_assignment(instance, variables, dict(choice))
            key = [f"{v['approval_order']}:{v['ordinal']}:{choice[v['ordinal']].get('id')}"
                   for v in variables]
            candidate = (fee, key, evaluation)
            if evaluation["all_ok"] and (
                best is None or (fee, key) < (best[0], best[1])
            ):
                best = candidate
            return
        ordinal = variables[index]["ordinal"]
        for action in menus[index]:
            choice[ordinal] = action
            rec(index + 1, fee + int(action.get("fee", 0)))
        choice.pop(ordinal, None)

    rec(0, 0)
    return best


def main() -> int:
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    original_pgn = build_pgn()
    (INPUT_DIR / "canonical.pgn").write_text(original_pgn, encoding="utf-8")

    game = parse_pgn_text(original_pgn)
    assert getattr(game, "_state", None) is None, f"canonical PGN parse error state={game._state}"
    occurrences = index_occurrences(game, original_pgn)
    print(f"== occurrences: {len(occurrences)} ==")
    for occ in occurrences:
        move = occ.get("move") or {}
        print(f"  #{occ['ordinal']} {occ['token']!r} span "
              f"{occ['source_start']}:{occ['source_end']} near "
              f"{move.get('fullmove')}{move.get('color')} {move.get('san')} path={move.get('rav_path')}")
    assert [occ["ordinal"] for occ in occurrences] == [1, 2, 3, 4]
    assert occurrences[0]["token"] == CLOCK_TOKEN
    assert occurrences[1]["token"] == WRAP_ORIG

    approvals = {
        "question_id": "GSB1109-PERSONAL-60007-CANONICAL",
        "slip_order": ["ticket_coach_full", "ticket_replay_destr"],
        "approvals": [
            {
                "approval_id": "A-clock-e4-e5",
                "slip_order": 1,
                "occurrence": 1,
                "original_fragment": CLOCK_TOKEN,
                "actions": [
                    {"id": "clock_delete", "action": "delete", "replacement": None, "fee": 0},
                    {"id": "clock_empty", "action": "replace", "replacement": "{}", "fee": 1},
                    {"id": "clock_redact", "action": "replace",
                     "replacement": "{[%redacted 0]}", "fee": 2},
                ],
            },
            {
                "approval_id": "A-wrap-note",
                "slip_order": 2,
                "occurrence": 2,
                "original_fragment": WRAP_ORIG,
                "actions": [
                    {"id": "wrap_short", "action": "replace", "replacement": WRAP_SHORT, "fee": 1},
                    {"id": "wrap_long", "action": "replace", "replacement": WRAP_LONG, "fee": 2},
                ],
            },
        ],
    }
    write_json(INPUT_DIR / "approvals.json", approvals)

    orig_renders = render_exports(game)
    write_json(OUT_DIR / "original_exports.json", orig_renders)

    coach_ticket = {
        "ticket_id": "ticket_coach_full",
        "title": "Coach proofreading slip - full movetext export",
        "export": FULL,
        "export_method": "get_all_movetext_in_pgn_export_format",
        "coordinate_base": "export.split('\\n'), zero-based row and column",
        "move_number_records": [
            {"check_id": "coach:e5-number-printed",
             "move": {"fullmove": 1, "color": "b", "rav_path": []}, "san": "e5",
             "printed": True, "registered": "full export has 1... before e5"},
            {"check_id": "coach:wrap-black-number-printed",
             "move": {"fullmove": 9, "color": "b", "rav_path": []}, "san": "Na5",
             "printed": True},
            {"check_id": "coach:rav-e6-number-printed",
             "move": {"fullmove": 1, "color": "b", "rav_path": [0]}, "san": "e6",
             "printed": True},
        ],
        "fragment_anchors": [
            anchor_for(orig_renders[FULL], "1. e4", "coach:anchor-e4-prefix"),
        ],
    }
    write_json(INPUT_DIR / "ticket_coach_full.json", coach_ticket)

    replay_ticket = {
        "ticket_id": "ticket_replay_destr",
        "title": "Live replay slip - de-structured annotation export",
        "export": DESTR_DROP_EMPTY,
        "flavour": DESTR_DROP_EMPTY,
        "export_method": "get_export_movetext_without_structured_comments "
                         "with the task placeholder-drop policy",
        "coordinate_base": "export.split('\\n'), zero-based row and column",
        "move_number_records": [
            {"check_id": "replay:e5-number-absent",
             "move": {"fullmove": 1, "color": "b", "rav_path": []}, "san": "e5",
             "printed": False, "registered": "de-structured exit adds no 1... before e5"},
            {"check_id": "replay:wrap-black-number-absent",
             "move": {"fullmove": 9, "color": "b", "rav_path": []}, "san": "Na5",
             "printed": False},
        ],
        "fragment_anchors": [
            anchor_for(orig_renders[DESTR_DROP_EMPTY], "1. e4 e5", "replay:anchor-e4-e5"),
            anchor_for(orig_renders[DESTR_DROP_EMPTY], "2. Nf3", "replay:anchor-nf3"),
        ],
    }
    write_json(INPUT_DIR / "ticket_replay_destr.json", replay_ticket)

    instance = load_instance(
        INPUT_DIR / "canonical.pgn",
        INPUT_DIR / "approvals.json",
        [INPUT_DIR / "ticket_coach_full.json", INPUT_DIR / "ticket_replay_destr.json"],
    )
    variables = build_variables(instance)
    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        print(("PASS" if condition else "FAIL"), "-", name, detail)
        if not condition:
            failures.append(name)

    # Claim 1: ticket 1 alone -> native {} is the min-cost passing clock action;
    # whole deletion fails the signed full-export 1... before e5.
    coach_only = solve(instance, tickets=[coach_ticket])
    check("ticket1-only optimum feasible", coach_only.feasible)
    check("ticket1-only clock choice is native empty {}",
          bool(coach_only.choices.get(1) and coach_only.choices[1].get("replacement") == "{}"),
          f"choice={coach_only.choices.get(1)}")

    all_delete = {v["ordinal"]: next(a for a in v["actions"] if a["action"] == "delete")
                  for v in variables if any(a["action"] == "delete" for a in v["actions"])}
    for v in variables:
        if v["ordinal"] not in all_delete:
            all_delete[v["ordinal"]] = v["actions"][0]
    eval_del = evaluate_assignment(instance, variables, all_delete)
    coach_e5 = next(c for c in eval_del["checks"] if c.check_id == "coach:e5-number-printed")
    check("whole deletion fails coach 1... e5 sign-off", not coach_e5.ok, coach_e5.detail)

    # Claim 2: ticket 2 alone -> whole deletion is the fee-0 optimum.
    replay_only = solve(instance, tickets=[replay_ticket])
    check("ticket2-only optimum feasible", replay_only.feasible)
    clock_t2 = replay_only.choices.get(1)
    check("ticket2-only clock choice is whole deletion (fee 0)",
          bool(clock_t2 and clock_t2["action"] == "delete" and int(clock_t2["fee"]) == 0),
          f"choice={clock_t2}")

    # Claim 3: joint optimum and exact agreement with an independent brute force
    # over the small menu (same single-parse evaluation path).
    solution = solve(instance)
    check("joint solution satisfies all sign-offs", solution.feasible,
          f"fee={solution.total_fee} explored={solution.explored}")
    joint_clock = solution.choices.get(1)
    joint_wrap = solution.choices.get(2)
    check("joint clock delivery is native empty {} at fee 1",
          bool(joint_clock and joint_clock.get("replacement") == "{}"
               and int(joint_clock["fee"]) == 1), f"choice={joint_clock}")
    brute = brute_force_optimum(instance, variables)
    check("solver optimum matches exhaustive menu search",
          brute is not None and solution.total_fee == brute[0]
          and solution.order_key == brute[1],
          f"solver_fee={solution.total_fee} key={solution.order_key} brute_fee={brute[0] if brute else None} key={brute[1] if brute else None}")
    check("joint minimum fee equals 2 (clock {} fee1 + cheapest wrap fee1)",
          solution.total_fee == 2, f"total={solution.total_fee} wrap={joint_wrap}")

    per_ticket = solve_per_ticket(instance)
    check("per-ticket standalone analysis covers both slips",
          set(per_ticket) == {"ticket_coach_full", "ticket_replay_destr"})

    # Materialise the one shared PGN and independently re-read it via pgn-read.
    shared_path = build_shared_pgn(instance, solution, OUT_DIR / "shared.pgn")
    verification = verify_deliverable(shared_path, instance, solution)
    write_json(OUT_DIR / "verification.json", verification)
    write_json(OUT_DIR / "changed_positions.json", verification["changed_positions"])
    write_json(OUT_DIR / "replay_map.json", verification["replay_map"])
    write_json(OUT_DIR / "exports.json", verification["renders"])
    check("delivered shared.pgn re-reads with no parser error",
          verification["parse_error"] is None and verification["structure_preserved"],
          str(verification["parse_error"]))
    check("move/RAV/termination token sequence preserved", verification["structure_preserved"])
    check("signed tag pairs preserved", all(verification["tags_preserved"].values()),
          json.dumps(verification["tags_preserved"], ensure_ascii=False))
    check("fresh pgn-read re-read passes every ticket check",
          verification["all_checks_passed"],
          json.dumps([c for c in verification["checks"] if not c["ok"]], ensure_ascii=False))

    delivered_text = shared_path.read_text(encoding="utf-8")
    check("unapproved historical coach comment remains verbatim",
          "A long historical coach note" in delivered_text)
    check("unapproved eval comment remains verbatim", TAIL_EVAL in delivered_text)
    check("forbidden clock text is absent from the shared PGN",
          CLOCK_TOKEN not in delivered_text and "clk 0:01:00" not in delivered_text)
    check("approved wrap note replaced by chosen variant",
          WRAP_ORIG not in delivered_text and joint_wrap["replacement"] in delivered_text)

    print()
    print("== changed positions manifest ==")
    for change in verification["changed_positions"]:
        print(json.dumps({k: change[k] for k in (
            "ordinal", "approval_id", "action", "action_id", "fee",
            "original_token", "replacement_token", "source_start", "source_end")},
            ensure_ascii=False))

    print()
    if failures:
        print(f"DEMO FAILED: {len(failures)} assertion(s): {failures}")
        return 1
    print("CANONICAL DEMO ALL ASSERTIONS PASSED")
    print(f"Inputs:  {INPUT_DIR}")
    print(f"Outputs: {OUT_DIR}")
    print("Wrap coordinate-shift case: run  .venv/bin/python -m replay_redact.selfcheck")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
