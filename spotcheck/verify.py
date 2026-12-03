"""Read-back validation: every finished product must parse as ordinary CoNLL-U.

Checks cover conllu parsing, unchanged token/enhanced-deps rows, preserved
sent_id, and line-level scope replay matching the planned attribution.
"""

from __future__ import annotations

import typing as T

import conllu

from .model import ProductBuild, render_blocks
from .source import parse_scope_comment, split_source_blocks


def replay_scope_stream(text: str) -> T.List[dict]:
    """Line-level scope replay of an arbitrary CoNLL-U product text.

    Returns one context record per block with the markers actually present and
    the display ids last established.  Coordinate identities are not available
    in the target text; callers correlate marker occurrences with the ledger.
    """

    records: T.List[dict] = []
    doc_display: T.Optional[str] = None
    par_display: T.Optional[str] = None
    for index, descriptor in enumerate(split_source_blocks(text)):
        markers: T.List[dict] = []
        sent_id: T.Optional[str] = None
        for line_index, line in enumerate(descriptor["lines"]):
            stripped = line.strip()
            if stripped.startswith("#") and "=" in stripped:
                key, value = stripped[1:].split("=", 1)
                if key.strip() == "sent_id":
                    sent_id = value.strip()
            parsed = parse_scope_comment(line)
            if parsed is None:
                continue
            kind, display = parsed
            markers.append(
                {
                    "line_index": line_index,
                    "kind": kind,
                    "display": display,
                    "raw": line,
                }
            )
        for marker in markers:
            if marker["kind"] == "newdoc":
                doc_display = marker["display"]
                par_display = None
            else:
                par_display = marker["display"]
        records.append(
            {
                "block_index": index,
                "sent_id": sent_id,
                "markers": markers,
                "doc_display": doc_display,
                "par_display": par_display,
                "lines": list(descriptor["lines"]),
            }
        )
    return records


def verify_product_text(text: str, build: ProductBuild) -> dict:
    """Validate a rendered product against its build plan."""

    checks: T.List[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    parsed_sentences = conllu.parse(text)
    add(
        "conllu_parse",
        len(parsed_sentences) == len(build.blocks),
        f"conllu parsed {len(parsed_sentences)} sentences, plan has {len(build.blocks)}",
    )

    stream_records = replay_scope_stream(text)

    for position, block in enumerate(build.blocks):
        plan = block.plan
        emitted_token_lines = [line for line in block.text.split("\n") if not line.startswith("#")]
        source_token_lines = plan.source_sentence.token_lines()
        add(
            f"token_rows_unchanged[{position}]",
            emitted_token_lines == source_token_lines,
            f"{len(source_token_lines)} token/deps rows preserved verbatim",
        )

        if position < len(parsed_sentences):
            parsed_sentence = parsed_sentences[position]
            metadata = parsed_sentence.metadata
            parsed_sent_id = metadata.get("sent_id") if hasattr(metadata, "get") else None
            add(
                f"sent_id_preserved[{position}]",
                parsed_sent_id == plan.source_sentence.sent_id,
                f"source sent_id={plan.source_sentence.sent_id!r}, read back={parsed_sent_id!r}",
            )

        if position < len(stream_records):
            record = stream_records[position]
        else:
            record = {"markers": [], "doc_display": None, "par_display": None}
        emitted_scope = [m for m in record["markers"]]
        planned_emitted = [
            action for action in plan.actions if action.action in ("kept", "injected")
        ]
        add(
            f"scope_marker_lines[{position}]",
            len(emitted_scope) == len(planned_emitted)
            and [m["raw"] for m in emitted_scope]
            == [action.raw for action in sorted(planned_emitted, key=lambda a: a.target_line_index or 0)],
            "emitted scope lines match the planned minimal marker sequence",
        )
        add(
            f"scope_state[{position}]",
            record["doc_display"] == (plan.state_after.doc.display if plan.state_after.doc else None)
            and record["par_display"] == (plan.state_after.par.display if plan.state_after.par else None),
            f"cumulative replay doc={record['doc_display']!r} par={record['par_display']!r}",
        )

    ok = all(check["ok"] for check in checks)
    return {
        "ok": ok,
        "checks": checks,
        "conllu_sentence_count": len(parsed_sentences),
        "block_count": len(build.blocks),
    }


def verify_build(build: ProductBuild) -> dict:
    return verify_product_text(render_blocks([block.text for block in build.blocks]), build)
