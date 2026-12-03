"""Source ledger (来源账): per-output-sentence provenance and marker evidence."""

from __future__ import annotations

import json
import typing as T
from pathlib import Path

from .model import (
    ACTION_INJECTED,
    ACTION_KEPT,
    ProductBuild,
    selected_coordinate_set,
)


def ledger_dict(build: ProductBuild, sources_meta: T.Optional[dict] = None) -> dict:
    return build.ledger_dict(sources_meta=sources_meta)


def write_ledger(build: ProductBuild, path: T.Union[str, Path], sources_meta: T.Optional[dict] = None) -> Path:
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(ledger_dict(build, sources_meta), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output_path


def markers_from_unselected_sentences(build: ProductBuild) -> T.List[dict]:
    """List every emitted marker whose anchor sentence is not in the selection.

    This answers the audit question "which scope marker was taken from an
    original sentence that is not part of this finished product".  A marker
    kept on a selected sentence always anchors to that same selected sentence;
    injected ancestor markers usually anchor to an unselected marker sentence.
    """

    selected = selected_coordinate_set(build.selection)
    findings: T.List[dict] = []
    for entry in build.ledger_entries:
        for action in entry.actions:
            if action.action not in (ACTION_INJECTED, ACTION_KEPT):
                continue
            anchor = action.anchor
            anchor_source, anchor_sentence, anchor_line = anchor.source, anchor.sentence, anchor.line
            if (anchor_source, int(anchor_sentence)) in selected:
                continue
            findings.append(
                {
                    "product": build.product_id,
                    "output_position": entry.position,
                    "action": action.action,
                    "kind": action.kind,
                    "display": action.display,
                    "marker_line": action.raw,
                    "anchor": {
                        "source": anchor_source,
                        "sentence_index": int(anchor_sentence),
                        "marker_line_index": int(anchor_line),
                    },
                    "reason": action.reason,
                }
            )
    return findings


def attribution_index(build: ProductBuild) -> T.List[dict]:
    """Compact sentence-by-sentence source-range attribution for acceptance."""

    result: T.List[dict] = []
    for entry in build.ledger_entries:
        doc = entry.intended_scope.get("doc")
        par = entry.intended_scope.get("par")
        result.append(
            {
                "position": entry.position,
                "source": entry.source["source"],
                "sentence_index": entry.source["sentence_index"],
                "sent_id": entry.source["sent_id"],
                "start_line": entry.source["start_line"],
                "end_line": entry.source["end_line"],
                "doc_anchor": doc["key"] if doc else None,
                "par_anchor": par["key"] if par else None,
                "marker_actions": [
                    {
                        "action": action.action,
                        "anchor": action.anchor.as_list(),
                        "target_line_index": action.target_line_index,
                    }
                    for action in entry.actions
                ],
            }
        )
    return result
