"""Core engine: occurrence indexing, library export rendering, ticket checks,
minimum-cost assignment with approval-slip tie order, and PGN materialisation.

The export semantics implemented here are the exact ``pgn_read`` 2.7.3
routines:

* ``Game.get_all_movetext_in_pgn_export_format`` -- the full movetext export.
  A brace comment token sets ``insert_fullmove_number = True``, so a black
  move following a comment is printed with its ``N...`` indicator.
* ``Game.get_export_movetext_without_structured_comments`` -- the
  de-structured export.  A purely structured comment such as
  ``{[%clk 0:01:00]}`` is reduced to ``{}`` by ``structured_comment_re`` and
  then skipped by the ``continue`` branch, so no indicator flag is set and the
  following black move is printed without ``N...``.  A native ``{}`` token is
  emitted by the upstream routine and *does* set the flag; the task's
  de-structured exit additionally drops the pure structural placeholder
  (flavour ``structured_drop_empty``), matching the signed behaviour described
  in the brief.  Flavour ``no_comments`` uses
  ``get_movetext_without_comments_in_pgn_export_format``.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pgn_read.core.game import Game
from pgn_read.core.parser import PGN

FULL = "full"
DESTR_STRUCTURED = "destr_structured"
DESTR_DROP_EMPTY = "destr_drop_empty"
NO_COMMENTS = "no_comments"

DESTR_FLAVOURS = (DESTR_STRUCTURED, DESTR_DROP_EMPTY, NO_COMMENTS)

_MOVE_SUFFIX_RE = re.compile(r"[!?]+$")
_INDICATOR_WHITE_RE = re.compile(r"^\d+\.$")
_INDICATOR_BLACK_RE = re.compile(r"^\d+\.\.\.$")
_TOKEN_SPAN_RE = re.compile(r"\S+")


# ---------------------------------------------------------------------------
# Parsing and occurrence indexing
# ---------------------------------------------------------------------------

def parse_pgn_text(text: str, game_class: type = Game) -> Game:
    """Parse a PGN string through the native pgn-read entry point."""
    parser = PGN(game_class=game_class)
    games = list(parser.read_games(io.StringIO(text)))
    if not games:
        raise ValueError("pgn-read produced no game for the supplied PGN")
    return games[0]


def _walk_moves(tokens: list[str], offset: int, tags: dict[str, str]) -> list[dict[str, Any]]:
    """Walk movetext tokens with the same colour/number state as the exporter.

    Returns one record per real move (main line and RAVs) with its absolute
    index in ``game._text``, base SAN, fullmove number, colour and variation
    path (``[]`` for the main line).
    """
    fen = tags.get("FEN")
    if fen:
        parts = fen.split()
        fullmove_number = int(parts[5])
        active_color = parts[1]
    else:
        fullmove_number = 1
        active_color = "w"
    termination = tags.get("Result", "*")
    records: list[dict[str, Any]] = []
    fnas = [[fullmove_number, active_color]]
    rav_path: list[int] = []
    rav_counters: list[int] = []
    for rel, mvt in enumerate(tokens):
        abs_index = offset + rel
        if mvt.startswith("{") or mvt.startswith("$") or mvt.startswith(";"):
            continue
        if mvt == "(":
            fnas[-1] = [fullmove_number, active_color]
            active_color = {"w": "b", "b": "w"}[active_color]
            if active_color == "b":
                fullmove_number -= 1
            fnas.append([fullmove_number, active_color])
            rav_counters.append(rav_counters[-1] + 1 if rav_counters else 0)
            rav_path = list(rav_counters)
            continue
        if mvt == ")":
            del fnas[-1]
            fullmove_number, active_color = fnas[-1]
            rav_counters.pop()
            rav_path = list(rav_counters)
            continue
        if mvt == termination:
            continue
        base_san = _MOVE_SUFFIX_RE.sub("", mvt)
        record = {
            "token_index": abs_index,
            "san": base_san,
            "raw_token": mvt,
            "fullmove": fullmove_number,
            "color": active_color,
            "rav_path": list(rav_path),
        }
        records.append(record)
        if active_color == "w":
            active_color = "b"
        else:
            active_color = "w"
            fullmove_number += 1
    return records


def index_occurrences(game: Game, source_text: str) -> list[dict[str, Any]]:
    """Enumerate every whole brace annotation in movetext order.

    ``ordinal`` is the 1-based 原发生号 (original occurrence number) used by
    the approval slips.  Source spans are located by sequential exact matching
    against the original PGN text, so repeated annotation texts keep distinct
    occurrences in document order.
    """
    offset = game._movetext_offset
    tokens = game._text[offset:]
    moves = _walk_moves(tokens, offset, getattr(game, "_tags", {}))
    move_by_index = {m["token_index"]: m for m in moves}

    occurrences: list[dict[str, Any]] = []
    cursor = 0
    ordinal = 0
    current_move: dict[str, Any] | None = None
    for rel, token in enumerate(tokens):
        abs_index = offset + rel
        if abs_index in move_by_index:
            current_move = move_by_index[abs_index]
        if not token.startswith("{"):
            continue
        ordinal += 1
        start = source_text.find(token, cursor)
        if start < 0:
            raise ValueError(f"cannot locate annotation token {token!r} in source PGN")
        end = start + len(token)
        cursor = end
        occurrences.append(
            {
                "ordinal": ordinal,
                "token_index": abs_index,
                "token": token,
                "source_start": start,
                "source_end": end,
                "move": current_move,
            }
        )
    return occurrences


# ---------------------------------------------------------------------------
# Export rendering (parse once, render many)
# ---------------------------------------------------------------------------

def _export_key_for_flavour(flavour: str) -> str:
    return flavour


def render_exports(
    game: Game,
    token_list: list[str] | None = None,
) -> dict[str, str]:
    """Render all supported export strings from a token list.

    When ``token_list`` is None the parsed game's own token list is used.
    The library export routines are called directly on a swapped ``_text`` so
    candidate evaluations never re-parse the game.
    """
    original_text = game._text
    target = list(original_text) if token_list is None else list(token_list)
    try:
        game._text = target
        full = game.get_all_movetext_in_pgn_export_format()
        destr_structured = game.get_export_movetext_without_structured_comments()
        no_comments = game.get_movetext_without_comments_in_pgn_export_format()
        offset = game._movetext_offset
        drop_empty_list = [
            token
            for index, token in enumerate(target)
            if not (index >= offset and token == "{}")
        ]
        game._text = drop_empty_list
        destr_drop_empty = game.get_export_movetext_without_structured_comments()
    finally:
        game._text = original_text
    return {
        FULL: full,
        DESTR_STRUCTURED: destr_structured,
        DESTR_DROP_EMPTY: destr_drop_empty,
        NO_COMMENTS: no_comments,
    }


def _initial_number_state(tags: dict[str, str]) -> tuple[int, str]:
    fen = tags.get("FEN")
    if fen:
        parts = fen.split()
        return int(parts[5]), parts[1]
    return 1, "w"


def move_indicator_facts(
    movetext_tokens: list[str],
    flavour: str,
    tags: dict[str, str],
) -> list[dict[str, Any]]:
    """Mirror the pgn-read export state machine and record printed indicators.

    Returns one fact per real move in document order with ``printed`` and the
    indicator text (``N.`` for white, ``N...`` for black when the exporter's
    ``insert_fullmove_number`` flag is set).  This is the exact decision the
    library renderer makes for the chosen export flavour.
    """
    fullmove_number, active_color = _initial_number_state(tags)
    termination = tags.get("Result", "*")
    insert_fullmove_number = True
    fnas = [[fullmove_number, active_color]]
    facts: list[dict[str, Any]] = []
    structured_re = re.compile(r"^{(?:\s*\[\s*%.*\])+\s*", flags=re.DOTALL)

    for mvt in movetext_tokens:
        if mvt.startswith("{"):
            if flavour == FULL:
                insert_fullmove_number = True
                continue
            if flavour == DESTR_DROP_EMPTY:
                # The render input already had native {} removed; a remaining
                # {} cannot occur, but treat it as a dropped placeholder.
                if mvt == "{}":
                    continue
                reduced = structured_re.sub("{", mvt)
                if reduced == "{}":
                    continue
                insert_fullmove_number = True
                continue
            if flavour == DESTR_STRUCTURED:
                if mvt != "{}":
                    reduced = structured_re.sub("{", mvt)
                    if reduced == "{}":
                        continue
                insert_fullmove_number = True
                continue
            # NO_COMMENTS: brace comments are skipped without touching flags.
            continue
        if mvt.startswith("$") or mvt.startswith(";"):
            if mvt.startswith(";"):
                insert_fullmove_number = True
            continue
        if mvt == "(":
            fnas[-1] = [fullmove_number, active_color]
            active_color = {"w": "b", "b": "w"}[active_color]
            if active_color == "b":
                fullmove_number -= 1
            fnas.append([fullmove_number, active_color])
            insert_fullmove_number = True
            continue
        if mvt == ")":
            del fnas[-1]
            fullmove_number, active_color = fnas[-1]
            insert_fullmove_number = True
            continue
        if mvt == termination:
            continue
        base_san = _MOVE_SUFFIX_RE.sub("", mvt)
        if active_color == "w":
            facts.append({"san": base_san, "fullmove": fullmove_number,
                          "color": "w", "printed": True,
                          "indicator": f"{fullmove_number}."})
            active_color = "b"
            insert_fullmove_number = False
        else:
            if insert_fullmove_number:
                facts.append({"san": base_san, "fullmove": fullmove_number,
                              "color": "b", "printed": True,
                              "indicator": f"{fullmove_number}..."})
                insert_fullmove_number = False
            else:
                facts.append({"san": base_san, "fullmove": fullmove_number,
                              "color": "b", "printed": False, "indicator": None})
            active_color = "w"
            fullmove_number += 1
    return facts


def line_token_spans(export_text: str) -> list[list[dict[str, Any]]]:
    """Return per-line whitespace token spans with zero-based row/column."""
    rows: list[list[dict[str, Any]]] = []
    for row, line in enumerate(export_text.split("\n")):
        spans = []
        for match in _TOKEN_SPAN_RE.finditer(line):
            spans.append(
                {
                    "token": match.group(),
                    "row": row,
                    "col": match.start(),
                    "end_col": match.end(),
                }
            )
        rows.append(spans)
    return rows


def locate_fragment(export_text: str, fragment: str) -> list[dict[str, int]]:
    """All zero-based ``(row, col)`` locations of ``fragment`` in an export."""
    locations: list[dict[str, int]] = []
    for row, line in enumerate(export_text.split("\n")):
        start = line.find(fragment)
        while start >= 0:
            locations.append({"row": row, "col": start})
            start = line.find(fragment, start + 1)
    return locations


def analyze_move_facts(export_text: str, moves: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Align parse-side move records with rendered export tokens.

    Returns a mapping from parse move list index to rendered coordinate and
    printed-indicator facts derived from the actual library export string.
    """
    rows = line_token_spans(export_text)
    flat: list[dict[str, Any]] = []
    for row_spans in rows:
        flat.extend(row_spans)

    facts: dict[int, dict[str, Any]] = {}
    cursor = 0
    for move_index, move in enumerate(moves):
        san = move["san"]
        match_pos = None
        for pos in range(cursor, len(flat)):
            if flat[pos]["token"] == san:
                match_pos = pos
                break
        if match_pos is None:
            facts[move_index] = {
                "found": False,
                "san": san,
                "row": None,
                "col": None,
                "indicator": None,
                "indicator_row": None,
                "indicator_col": None,
                "printed": False,
            }
            continue
        token_span = flat[match_pos]
        prev_span = flat[match_pos - 1] if match_pos > 0 else None
        indicator = prev_span["token"] if prev_span else None
        if move["color"] == "w":
            printed = bool(indicator and _INDICATOR_WHITE_RE.match(indicator))
        else:
            printed = bool(indicator and _INDICATOR_BLACK_RE.match(indicator))
        facts[move_index] = {
            "found": True,
            "san": san,
            "row": token_span["row"],
            "col": token_span["col"],
            "indicator": indicator,
            "indicator_row": prev_span["row"] if prev_span else None,
            "indicator_col": prev_span["col"] if prev_span else None,
            "printed": printed,
        }
        cursor = match_pos + 1
    return facts


# ---------------------------------------------------------------------------
# Instance / ticket / approval loading
# ---------------------------------------------------------------------------

@dataclass
class CheckResult:
    ticket_id: str
    check_id: str
    kind: str
    ok: bool
    detail: str
    expected: Any = None
    observed: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "check_id": self.check_id,
            "kind": self.kind,
            "ok": self.ok,
            "detail": self.detail,
            "expected": self.expected,
            "observed": self.observed,
        }


@dataclass
class Instance:
    pgn_text: str
    source_path: Path | None
    approvals: list[dict[str, Any]]
    tickets: list[dict[str, Any]]
    game: Game = field(default=None)  # type: ignore[assignment]
    occurrences: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ticket_by_id(self) -> dict[str, dict[str, Any]]:
        return {ticket["ticket_id"]: ticket for ticket in self.tickets}


def _read_text(path: str | Path) -> str:
    """Read a text file, tolerating the latin-1 encodings common in PGN corpora."""
    raw = Path(path).read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("iso-8859-1")


def _read_json(path: str | Path) -> Any:
    return json.loads(_read_text(path))


def load_instance(
    pgn_path: str | Path,
    approvals_path: str | Path,
    ticket_paths: list[str | Path],
) -> Instance:
    pgn_text = _read_text(pgn_path)
    approvals_doc = _read_json(approvals_path)
    approvals = approvals_doc["approvals"] if isinstance(approvals_doc, dict) else approvals_doc
    tickets = [_read_json(path) for path in ticket_paths]
    for index, ticket in enumerate(tickets):
        ticket.setdefault("ticket_id", f"ticket_{index + 1}")
        ticket.setdefault("export", FULL if index == 0 else DESTR_DROP_EMPTY)
    game = parse_pgn_text(pgn_text)
    occurrences = index_occurrences(game, pgn_text)
    return Instance(
        pgn_text=pgn_text,
        source_path=Path(pgn_path),
        approvals=approvals,
        tickets=tickets,
        game=game,
        occurrences=occurrences,
    )


def load_instance_from_dir(directory: str | Path) -> Instance:
    """Discover the conventional task-input layout in a directory."""
    base = Path(directory)
    pgn_candidates = [
        "original.pgn",
        "shared.pgn",
        "game.pgn",
        "source.pgn",
        "pgn.txt",
        "long_game.pgn",
    ]
    pgn_path = next((base / name for name in pgn_candidates if (base / name).is_file()), None)
    if pgn_path is None:
        pgns = sorted(base.glob("*.pgn"))
        if not pgns:
            raise FileNotFoundError(f"no PGN found in {base}")
        pgn_path = pgns[0]
    approval_candidates = ["approvals.json", "approval_slips.json", "approvals slip.json"]
    approvals_path = next((base / name for name in approval_candidates if (base / name).is_file()), None)
    if approvals_path is None:
        apps = [p for p in base.glob("*.json") if "approval" in p.name.lower()]
        if not apps:
            raise FileNotFoundError(f"no approvals sheet found in {base}")
        approvals_path = apps[0]
    ticket_paths = []
    for pattern in ("*ticket*.json", "*slip*.json", "*coach*.json", "*replay*.json", "*票*.json"):
        for path in sorted(base.glob(pattern)):
            if path == approvals_path:
                continue
            if path not in ticket_paths:
                ticket_paths.append(path)
    if not ticket_paths:
        raise FileNotFoundError(f"no ticket slips found in {base}")
    return load_instance(pgn_path, approvals_path, ticket_paths)


# ---------------------------------------------------------------------------
# Assignment construction and ticket evaluation
# ---------------------------------------------------------------------------

def _approval_occurrence_ordinals(approval: dict[str, Any]) -> list[int]:
    if "occurrences" in approval:
        return [int(value) for value in approval["occurrences"]]
    if "occurrence" in approval:
        return [int(approval["occurrence"])]
    scope = approval.get("scope") or {}
    if "occurrences" in scope:
        return [int(value) for value in scope["occurrences"]]
    if "occurrence" in scope:
        return [int(scope["occurrence"])]
    if "occurrence_range" in scope:
        low, high = scope["occurrence_range"]
        return list(range(int(low), int(high) + 1))
    raise ValueError(f"approval {approval.get('approval_id')!r} declares no occurrence scope")


def build_variables(instance: Instance) -> list[dict[str, Any]]:
    """Flatten the approval sheet into ordered decision variables.

    Order is the approval-sheet order (the tie-break authority) and within an
    approval the original occurrence order.  Each variable carries the action
    menu in the order printed on the slip.
    """
    by_ordinal = {occ["ordinal"]: occ for occ in instance.occurrences}
    variables: list[dict[str, Any]] = []
    for approval_order, approval in enumerate(instance.approvals):
        ordinals = _approval_occurrence_ordinals(approval)
        actions = approval["actions"]
        for ordinal in sorted(ordinals):
            if ordinal not in by_ordinal:
                raise ValueError(
                    f"approval {approval.get('approval_id')!r} references occurrence "
                    f"{ordinal}, but the PGN has {len(instance.occurrences)} brace annotations"
                )
            variables.append(
                {
                    "approval_order": approval_order,
                    "approval_id": approval.get("approval_id", f"approval_{approval_order + 1}"),
                    "ordinal": ordinal,
                    "occurrence": by_ordinal[ordinal],
                    "actions": actions,
                }
            )
    return variables


def assignment_token_list(
    instance: Instance,
    variables: list[dict[str, Any]],
    choice_by_ordinal: dict[int, dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Build the candidate ``game._text`` token list and the change manifest."""
    token_list = list(instance.game._text)
    removals: set[int] = set()
    changes: list[dict[str, Any]] = []
    for variable in variables:
        ordinal = variable["ordinal"]
        action = choice_by_ordinal[ordinal]
        occ = variable["occurrence"]
        index = occ["token_index"]
        kind = action.get("action", "replace")
        if kind == "delete":
            removals.add(index)
            replacement_token = None
        else:
            replacement_token = action["replacement"]
            if not (replacement_token.startswith("{") and replacement_token.endswith("}")):
                raise ValueError(
                    f"replacement for occurrence {ordinal} must be a whole brace annotation, "
                    f"got {replacement_token!r}"
                )
            token_list[index] = replacement_token
        changes.append(
            {
                "ordinal": ordinal,
                "approval_id": variable["approval_id"],
                "original_token": occ["token"],
                "source_start": occ["source_start"],
                "source_end": occ["source_end"],
                "move": occ["move"],
                "action_id": action.get("id"),
                "action": kind,
                "replacement_token": replacement_token,
                "fee": int(action.get("fee", 0)),
            }
        )
    if removals:
        token_list = [token for index, token in enumerate(token_list) if index not in removals]
    return token_list, changes


def _ticket_export_key(ticket: dict[str, Any]) -> str:
    flavour = ticket.get("flavour") or ticket.get("export") or DESTR_DROP_EMPTY
    if flavour == FULL or flavour == "full":
        return FULL
    if flavour in DESTR_FLAVOURS:
        return flavour
    method = ticket.get("export_method", "")
    if "without_structured" in method:
        return DESTR_STRUCTURED
    if "without_comments" in method:
        return NO_COMMENTS
    return DESTR_DROP_EMPTY


def evaluate_ticket(
    ticket: dict[str, Any],
    renders: dict[str, str],
    moves: list[dict[str, Any]],
    indicator_facts: list[dict[str, Any]] | None = None,
) -> list[CheckResult]:
    key = _ticket_export_key(ticket)
    export_text = renders[key]
    coordinate_facts = analyze_move_facts(export_text, moves)
    if indicator_facts is None:
        indicator_facts = [
            {"printed": fact["printed"], "indicator": fact["indicator"]}
            for fact in coordinate_facts.values()
        ]
    results: list[CheckResult] = []
    ticket_id = ticket["ticket_id"]

    move_index_by_identity: dict[tuple[Any, ...], int] = {}
    for index, move in enumerate(moves):
        move_index_by_identity[
            (move["fullmove"], move["color"], tuple(move["rav_path"]), move["san"])
        ] = index

    for record in ticket.get("move_number_records", []):
        check_id = record.get("check_id", f"move_number:{record.get('san')}")
        ref = record["move"] if "move" in record else record
        identity = (
            int(ref["fullmove"]),
            ref["color"],
            tuple(ref.get("rav_path", [])),
            record.get("san") or ref.get("san"),
        )
        move_index = move_index_by_identity.get(identity)
        if move_index is None or move_index >= len(indicator_facts):
            results.append(
                CheckResult(ticket_id, check_id, "move_number", False,
                            "referenced real move not found in parsed game", expected=identity)
            )
            continue
        fact = indicator_facts[move_index]
        coord = coordinate_facts.get(move_index, {})
        expected_printed = bool(record.get("printed", record.get("expected_printed", True)))
        ok = bool(fact.get("printed") == expected_printed)
        results.append(
            CheckResult(
                ticket_id,
                check_id,
                "move_number",
                ok,
                (
                    f"move {identity[0]}{identity[1]} {identity[3]} "
                    f"indicator={fact.get('indicator')!r} printed={fact.get('printed')} "
                    f"expected_printed={expected_printed} export coordinate="
                    f"({coord.get('row')},{coord.get('col')})"
                ),
                expected={"printed": expected_printed},
                observed={"printed": fact.get("printed"), "indicator": fact.get("indicator"),
                          "row": coord.get("row"), "col": coord.get("col")},
            )
        )

    for anchor in ticket.get("fragment_anchors", []):
        check_id = anchor.get("check_id", f"anchor:r{anchor['row']}c{anchor['col']}")
        row = int(anchor["row"])
        col = int(anchor["col"])
        fragment = anchor["fragment"]
        lines = export_text.split("\n")
        observed_fragment = None
        coordinate_match = False
        if 0 <= row < len(lines):
            line = lines[row]
            observed_fragment = line[col : col + len(fragment)]
            coordinate_match = observed_fragment == fragment
        actual_locations = locate_fragment(export_text, fragment)
        ok = coordinate_match
        if anchor.get("require_coordinate", True):
            detail = (
                f"signed ({row},{col}) fragment {fragment!r}; observed at coordinate "
                f"{observed_fragment!r}; fragment locations in candidate export: {actual_locations}"
            )
        else:
            ok = bool(actual_locations)
            detail = f"fragment {fragment!r} presence only; locations: {actual_locations}"
        results.append(
            CheckResult(
                ticket_id,
                check_id,
                "fragment_anchor",
                ok,
                detail,
                expected={"row": row, "col": col, "fragment": fragment},
                observed={"at_signed_coordinate": observed_fragment,
                          "locations": actual_locations},
            )
        )

    for custom in ticket.get("custom_checks", []):
        # Extension point for slip-specific checks; the canonical schema uses
        # move_number_records and fragment_anchors only.
        results.append(
            CheckResult(ticket_id, custom.get("check_id", "custom"), "custom",
                        False, "custom checks are not implemented in this engine")
        )
    return results


def evaluate_assignment(
    instance: Instance,
    variables: list[dict[str, Any]],
    choice_by_ordinal: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    token_list, changes = assignment_token_list(instance, variables, choice_by_ordinal)
    renders = render_exports(instance.game, token_list)
    offset = instance.game._movetext_offset
    tags = getattr(instance.game, "_tags", {})
    original_moves = _walk_moves(
        instance.game._text[offset:], offset, tags
    )
    candidate_movetext = token_list[offset:]
    check_results: list[CheckResult] = []
    for ticket in instance.tickets:
        flavour = _ticket_export_key(ticket)
        indicator_facts = move_indicator_facts(candidate_movetext, flavour, tags)
        check_results.extend(
            evaluate_ticket(ticket, renders, original_moves, indicator_facts)
        )
    total_fee = sum(int(choice_by_ordinal[v["ordinal"]].get("fee", 0)) for v in variables)
    return {
        "choice_by_ordinal": choice_by_ordinal,
        "changes": changes,
        "renders": renders,
        "checks": check_results,
        "all_ok": all(result.ok for result in check_results),
        "total_fee": total_fee,
    }


# ---------------------------------------------------------------------------
# Optimisation: minimum cost, slip-order tie break
# ---------------------------------------------------------------------------

@dataclass
class Solution:
    feasible: bool
    total_fee: int | None
    choices: dict[int, dict[str, Any]]
    evaluation: dict[str, Any] | None
    order_key: list[str]
    explored: int
    failure_report: list[dict[str, Any]] = field(default_factory=list)

    def to_manifest(self) -> list[dict[str, Any]]:
        if self.evaluation is None:
            return []
        return self.evaluation["changes"]


def _order_key(variables: list[dict[str, Any]], choice_by_ordinal: dict[int, dict[str, Any]]) -> list[str]:
    key: list[str] = []
    for variable in variables:
        action = choice_by_ordinal[variable["ordinal"]]
        key.append(f"{variable['approval_order']}:{variable['ordinal']}:{action.get('id')}")
    return key


def solve(
    instance: Instance,
    tickets: list[dict[str, Any]] | None = None,
    max_assignments: int = 2_000_000,
) -> Solution:
    """Find the minimum-fee assignment satisfying every supplied ticket.

    Iterative cost budgets give an exact optimum for integer fees.  Variables
    and actions are enumerated in approval-sheet order, so the first feasible
    assignment at the minimum budget is the slip-order tie-break winner.
    """
    active_tickets = tickets if tickets is not None else instance.tickets
    if tickets is not None:
        original_tickets = instance.tickets
        instance.tickets = active_tickets  # noqa: PERF401 - small instance
    variables = build_variables(instance)
    action_menus = [variable["actions"] for variable in variables]
    max_fee = sum(max(int(action.get("fee", 0)) for action in menu) for menu in action_menus)

    best: Solution | None = None
    explored = 0
    failure_report: list[dict[str, Any]] = []

    for budget in range(0, max_fee + 1):
        if explored >= max_assignments:
            break

        def dfs(index: int, spent: int, choices: dict[int, dict[str, Any]]) -> Solution | None:
            nonlocal explored
            if spent > budget:
                return None
            if index == len(variables):
                explored += 1
                evaluation = evaluate_assignment(instance, variables, choices)
                if evaluation["all_ok"]:
                    return Solution(
                        feasible=True,
                        total_fee=evaluation["total_fee"],
                        choices=dict(choices),
                        evaluation=evaluation,
                        order_key=_order_key(variables, choices),
                        explored=explored,
                    )
                failed = [result.to_dict() for result in evaluation["checks"] if not result.ok]
                failure_report.append(
                    {"budget": budget, "fee": evaluation["total_fee"], "failed": failed}
                )
                return None
            variable = variables[index]
            for action in variable["actions"]:
                fee = int(action.get("fee", 0))
                if spent + fee > budget:
                    continue
                choices[variable["ordinal"]] = action
                found = dfs(index + 1, spent + fee, choices)
                if found is not None:
                    return found
                del choices[variable["ordinal"]]
            return None

        found = dfs(0, 0, {})
        if found is not None:
            best = found
            break

    if tickets is not None:
        instance.tickets = original_tickets  # type: ignore[possibly-undefined]

    if best is not None:
        return best

    # No joint solution: summarise the irreconcilable check positions from the
    # cheapest evaluated assignments.
    aggregated: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in failure_report:
        for failed in entry["failed"]:
            key = (failed["ticket_id"], failed["check_id"])
            aggregated.setdefault(key, failed)
    return Solution(
        feasible=False,
        total_fee=None,
        choices={},
        evaluation=None,
        order_key=[],
        explored=explored,
        failure_report=list(aggregated.values()),
    )


def solve_per_ticket(instance: Instance) -> dict[str, Solution]:
    """Best assignment satisfying each ticket alone (the fallback deliverable)."""
    results: dict[str, Solution] = {}
    for ticket in instance.tickets:
        results[ticket["ticket_id"]] = solve(instance, tickets=[ticket])
    return results


# ---------------------------------------------------------------------------
# Materialisation and independent re-verification
# ---------------------------------------------------------------------------

def build_shared_pgn(
    instance: Instance,
    solution: Solution,
    output_path: str | Path,
) -> Path:
    """Write the single shared PGN by surgical whole-annotation span edits."""
    if not solution.feasible or solution.evaluation is None:
        raise ValueError("cannot materialise a PGN from an infeasible solution")
    text = instance.pgn_text
    edits: list[tuple[int, int, str]] = []
    for change in solution.evaluation["changes"]:
        start = change["source_start"]
        end = change["source_end"]
        replacement = change["replacement_token"] or ""
        if change["action"] == "delete":
            # Consume one adjacent ASCII separator so deletion leaves clean
            # whitespace; the recorded original span stays the annotation span.
            if end < len(text) and text[end] == " ":
                end += 1
            elif start > 0 and text[start - 1] == " ":
                start -= 1
        edits.append((start, end, replacement))
    for start, end, replacement in sorted(edits, key=lambda item: item[0], reverse=True):
        text = text[:start] + replacement + text[end:]
    output_path = Path(output_path)
    output_path.write_text(text, encoding="utf-8")
    return output_path


def structural_token_sequence(game: Game) -> list[str]:
    """Move/RAV/termination/NAG token sequence with brace comments removed."""
    offset = game._movetext_offset
    return [
        token
        for token in game._text[offset:]
        if not token.startswith("{")
    ]


def verify_deliverable(
    pgn_path: str | Path,
    instance: Instance,
    solution: Solution | None = None,
) -> dict[str, Any]:
    """Independently re-read the written PGN through pgn-read and re-check."""
    delivered_text = Path(pgn_path).read_text(encoding="utf-8")
    delivered_game = parse_pgn_text(delivered_text)
    delivered_occurrences = index_occurrences(delivered_game, delivered_text)
    renders = render_exports(delivered_game)
    moves = _walk_moves(
        delivered_game._text[delivered_game._movetext_offset :],
        delivered_game._movetext_offset,
        getattr(delivered_game, "_tags", {}),
    )
    check_results: list[CheckResult] = []
    delivered_offset = delivered_game._movetext_offset
    delivered_tags = getattr(delivered_game, "_tags", {})
    for ticket in instance.tickets:
        flavour = _ticket_export_key(ticket)
        indicator_facts = move_indicator_facts(
            delivered_game._text[delivered_offset:], flavour, delivered_tags
        )
        check_results.extend(
            evaluate_ticket(ticket, renders, moves, indicator_facts)
        )

    original_seq = structural_token_sequence(instance.game)
    delivered_seq = structural_token_sequence(delivered_game)
    structure_preserved = original_seq == delivered_seq

    signed_tag_names = ["Result", "FEN", "Event", "Site", "Date", "White", "Black"]
    tags_preserved = {
        name: instance.game._tags.get(name) == delivered_game._tags.get(name)
        for name in signed_tag_names
        if name in instance.game._tags or name in delivered_game._tags
    }

    replay_map = []
    delivered_facts_by_flavour = {
        key: analyze_move_facts(renders[key], moves) for key in renders
    }
    for index, move in enumerate(moves):
        entry = {
            "move": move,
            "delivered_coordinates": {
                key: {
                    "row": delivered_facts_by_flavour[key].get(index, {}).get("row"),
                    "col": delivered_facts_by_flavour[key].get(index, {}).get("col"),
                    "printed": delivered_facts_by_flavour[key].get(index, {}).get("printed"),
                    "indicator": delivered_facts_by_flavour[key].get(index, {}).get("indicator"),
                }
                for key in renders
            },
        }
        replay_map.append(entry)

    manifest = solution.to_manifest() if solution is not None else []
    return {
        "pgn_path": str(pgn_path),
        "parse_error": getattr(delivered_game, "_error", None),
        "delivered_annotation_count": len(delivered_occurrences),
        "structure_preserved": structure_preserved,
        "tags_preserved": tags_preserved,
        "checks": [result.to_dict() for result in check_results],
        "all_checks_passed": all(result.ok for result in check_results),
        "renders": renders,
        "replay_map": replay_map,
        "changed_positions": manifest,
    }


def instance_moves(instance: Instance) -> list[dict[str, Any]]:
    return _walk_moves(
        instance.game._text[instance.game._movetext_offset :],
        instance.game._movetext_offset,
        getattr(instance.game, "_tags", {}),
    )


def write_json(path: str | Path, payload: Any) -> Path:
    path = Path(path)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
