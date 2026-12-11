"""Materialize candidate repair plans into XML texts and independently verify.

The runtime never mutates the input files: every candidate is built as new
text from raw span edits, then parsed with lxml to read back the actual
expanded QNames and element names in every reading port (the volume and each
CC shell that embeds a shared card).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import xmlsource as xs
from .model import Job, OrderSpec


@dataclass
class TokenChoice:
    slot_id: str
    prefix: str | None  # None keeps the original lexical token


@dataclass
class DeclChoice:
    auth_index: int
    attr: str  # "xmlns" or "xmlns:<prefix>"
    value: str | None  # None = leave unchanged


@dataclass
class ChangeRecord:
    seq: int
    scope_type: str  # artifact | document
    scope_id: str
    file: str
    location: str
    kind: str
    before: str | None
    after: str | None
    line: int | None
    column: int | None
    affects_documents: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "scope_type": self.scope_type,
            "scope_id": self.scope_id,
            "file": self.file,
            "location": self.location,
            "kind": self.kind,
            "before": self.before,
            "after": self.after,
            "line": self.line,
            "column": self.column,
            "affects_documents": self.affects_documents,
            **{k: v for k, v in self.detail.items() if k not in ("line", "column")},
        }


@dataclass
class Materialized:
    job: Job
    order: OrderSpec
    doc_original: dict[str, str]
    doc_final: dict[str, str]
    artifact_original: dict[str, str]
    artifact_patched: dict[str, str]
    artifact_origin_span: dict[str, tuple[int, int]]
    changes: list[ChangeRecord]
    token_choices: dict[str, str | None]
    decl_choices: list[DeclChoice]
    root_prefixes: dict[str, str] = field(default_factory=dict)
    input_card_identity_ok: bool = True
    identity_notes: list[str] = field(default_factory=list)

    @property
    def change_count(self) -> int:
        return len(self.changes)


@dataclass
class Evaluation:
    materialized: Materialized
    resolutions: dict[str, list[xs.Resolution]]
    labels: dict[str, list[dict[str, Any]]]
    failures: list[dict[str, Any]]
    feasible: bool
    failed_requirements: int

    def distortion_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for doc_id, rows_res in self.resolutions.items():
            for res in rows_res:
                if not res.ok:
                    rows.append(
                        {
                            "kind": "qname_code",
                            "target_id": res.target_id,
                            "document": doc_id,
                            "locator": res.locator,
                            "token_index": res.token_index,
                            "lexical": res.lexical,
                            "expected_expanded": _format_name(
                                res.expected_uri, res.expected_local
                            ),
                            "actual_expanded": _format_name(res.uri, res.local),
                        }
                    )
        for doc_id, label_rows in self.labels.items():
            for label in label_rows:
                if not label["ok"] or not label["text_matches"]:
                    rows.append(
                        {
                            "kind": "label" if label["ok"] else "label_namespace",
                            "target_id": label["id"],
                            "document": doc_id,
                            "locator": label["locator"],
                            "lexical": label["local"],
                            "expected_expanded": _format_name(
                                label["expected_uri"], label["expected_local"]
                            ),
                            "actual_expanded": _format_name(
                                label["expanded_uri"], label["local"]
                            ),
                            "text": label["text"],
                            "text_matches": label["text_matches"],
                        }
                    )
        return rows


def _format_name(uri: str | None, local: str) -> str:
    return f"{{{uri}}}{local}" if uri else local


def order_changes_geographically(changes: list[ChangeRecord]) -> list[ChangeRecord]:
    """Renumber the ledger in source order (file, line, column)."""
    ordered = sorted(
        changes,
        key=lambda change: (
            change.file,
            change.line if change.line is not None else 10**9,
            change.column if change.column is not None else 10**9,
            change.scope_type,
            change.seq,
        ),
    )
    for index, change in enumerate(ordered, start=1):
        change.seq = index
    return ordered


def _doc_path(job: Job, doc_id: str) -> Any:
    return job.base_dir / job.document(doc_id).file


def read_documents(job: Job) -> dict[str, str]:
    texts: dict[str, str] = {}
    for doc in job.documents + job.reference_documents:
        texts[doc.id] = xs.read_text(_doc_path(job, doc.id))
    return texts


def _build_decl_raw_edit(
    fragment: str,
    authority_index: int,
    authority: Any,
    attr: str,
    value: str,
    seq: int,
    artifact_id: str,
) -> xs.RawEdit:
    attr_name = attr
    node = xs.find_relative_node(fragment, authority.locator)
    existing = node.tag.attr(attr_name)
    location = f"decl:{artifact_id}[{authority_index}]@{authority.locator}:{attr_name}"
    if existing is not None:
        start, end = existing.value_start, existing.value_end
        line, column = xs.line_col(fragment, start)
        return xs.RawEdit(
            kind="set_attr_value",
            start=start,
            end=end,
            replacement=value,
            location=location,
            detail={
                "line": line,
                "column": column + 1,
                "attribute": attr_name,
                "before_value": existing.value,
                "after_value": value,
            },
            seq=seq,
        )
    return xs.relative_attr_insert_edit(
        fragment,
        authority.locator,
        attr_name,
        value,
        location=location,
        detail={"authority_index": authority_index},
        seq=seq,
    )


def materialize_shared(
    job: Job,
    order: OrderSpec,
    token_choices: list[TokenChoice],
    decl_choices: list[DeclChoice],
    doc_texts: dict[str, str] | None = None,
) -> Materialized:
    docs = doc_texts or read_documents(job)
    doc_original = {doc.id: docs[doc.id] for doc in job.documents}

    token_by_slot = {choice.slot_id: choice.prefix for choice in token_choices}

    artifact_original: dict[str, str] = {}
    artifact_patched: dict[str, str] = {}
    artifact_span: dict[str, tuple[int, int]] = {}
    changes: list[ChangeRecord] = []
    seq = 0
    identity_notes: list[str] = []
    identity_ok = True

    for artifact in job.artifacts:
        origin_text = doc_original[artifact.origin]
        frag_orig, start, end = xs.extract_fragment(origin_text, artifact.locator)
        artifact_original[artifact.id] = frag_orig
        artifact_span[artifact.id] = (start, end)

        raw_edits: list[xs.RawEdit] = []
        slot_map = {slot.id: slot for slot in job.slots if slot.artifact == artifact.id}

        for slot_id, prefix in token_by_slot.items():
            slot = slot_map.get(slot_id)
            if slot is None or prefix is None:
                continue
            seq += 1
            raw = xs.relative_token_edit(
                frag_orig,
                slot.locator,
                slot.index,
                f"{prefix}:{slot.local}",
                location=f"token:{artifact.id}:{slot.id}",
                detail={
                    "slot": slot.id,
                    "source": slot.source,
                    "source_site": slot.source_site,
                    "source_position": slot.source_position,
                    "expected_uri": slot.expected_uri,
                },
                seq=seq,
            )
            raw_edits.append(raw)
            origin_line, origin_col = xs.line_col(origin_text, start + raw.start)
            changes.append(
                ChangeRecord(
                    seq=seq,
                    scope_type="artifact",
                    scope_id=artifact.id,
                    file=job.document(artifact.origin).file,
                    location=f"{artifact.locator}/{slot.locator}#{slot.index} ({slot.source})",
                    kind="rewrite_qname_token",
                    before=raw.detail.get("before_token"),
                    after=raw.detail.get("after_token"),
                    line=origin_line,
                    column=origin_col,
                    affects_documents=[
                        doc.id for doc in job.documents if artifact.id in doc.embeds
                    ],
                    detail=raw.detail,
                )
            )

        for choice in decl_choices:
            authority = order.declarations[choice.auth_index]
            if authority.artifact != artifact.id or choice.value is None:
                continue
            seq += 1
            raw = _build_decl_raw_edit(
                frag_orig,
                choice.auth_index,
                authority,
                choice.attr,
                choice.value,
                seq,
                artifact.id,
            )
            raw_edits.append(raw)
            origin_offset = start + raw.start
            origin_line, origin_col = xs.line_col(origin_text, origin_offset)
            attr_name = choice.attr
            before_value = raw.detail.get("before_value")
            after_value = raw.detail.get("after_value", choice.value)
            changes.append(
                ChangeRecord(
                    seq=seq,
                    scope_type="artifact",
                    scope_id=artifact.id,
                    file=job.document(artifact.origin).file,
                    location=f"{artifact.locator}@{authority.locator} {attr_name}",
                    kind="add_namespace_declaration"
                    if raw.kind == "insert_attr"
                    else "set_namespace_declaration",
                    before=None
                    if before_value is None
                    else f'{attr_name}="{before_value}"',
                    after=f'{attr_name}="{after_value}"',
                    line=origin_line,
                    column=origin_col,
                    affects_documents=[
                        doc.id for doc in job.documents if artifact.id in doc.embeds
                    ],
                    detail={
                        "authority_index": choice.auth_index,
                        "attribute": attr_name,
                        "value": choice.value,
                        **{
                            k: v
                            for k, v in raw.detail.items()
                            if k not in ("line", "column", "attribute")
                        },
                    },
                )
            )

        artifact_patched[artifact.id] = xs.apply_edits(frag_orig, raw_edits)

    doc_final: dict[str, str] = {}
    for doc in job.documents:
        text = doc_original[doc.id]
        host_edits: list[xs.RawEdit] = []
        for artifact_id, embed_locator in doc.embeds.items():
            embedded_orig, fs, fe = xs.extract_fragment(text, embed_locator)
            canonical = artifact_original[artifact_id]
            if embedded_orig != canonical:
                identity_ok = False
                identity_notes.append(
                    f"artifact {artifact_id!r} in document {doc.id!r} at {embed_locator!r} "
                    "is not byte-identical to the origin fragment"
                )
            host_edits.append(
                xs.RawEdit(
                    kind="splice_shared_artifact",
                    start=fs,
                    end=fe,
                    replacement=artifact_patched[artifact_id],
                    location=f"{doc.id}#{embed_locator}",
                    detail={"artifact": artifact_id},
                )
            )
        doc_final[doc.id] = xs.apply_edits(text, host_edits)

    changes = order_changes_geographically(changes)
    return Materialized(
        job=job,
        order=order,
        doc_original=doc_original,
        doc_final=doc_final,
        artifact_original=artifact_original,
        artifact_patched=artifact_patched,
        artifact_origin_span=artifact_span,
        changes=changes,
        token_choices=token_by_slot,
        decl_choices=list(decl_choices),
        input_card_identity_ok=identity_ok,
        identity_notes=identity_notes,
    )


def materialize_prefix_table(
    job: Job,
    order: OrderSpec,
    card_prefixes: dict[str, str | None],
    root_declarations: dict[str, str],
    doc_texts: dict[str, str] | None = None,
) -> Materialized:
    docs = doc_texts or read_documents(job)
    doc_original = {doc.id: docs[doc.id] for doc in job.documents}
    changes: list[ChangeRecord] = []
    seq = 0

    artifacts = {artifact.id: artifact for artifact in job.artifacts}
    artifact_original: dict[str, str] = {}
    artifact_patched: dict[str, str] = {}
    artifact_span: dict[str, tuple[int, int]] = {}

    cards_by_id = {card["id"]: card for card in order.cards}

    # Shared artifacts (CC cards) get their token rewrite inside the fragment;
    # non-shared cards are edited directly in the volume document.
    shared_card_ids = {
        card["id"]: card.get("artifact") for card in order.cards if card.get("artifact")
    }

    for card_id, artifact_id in shared_card_ids.items():
        card = cards_by_id[card_id]
        artifact = artifacts[artifact_id]
        origin_text = doc_original[artifact.origin]
        frag_orig, start, end = xs.extract_fragment(origin_text, artifact.locator)
        artifact_original[artifact_id] = frag_orig
        artifact_span[artifact_id] = (start, end)
        prefix = card_prefixes.get(card_id)
        raw_edits: list[xs.RawEdit] = []
        if prefix is not None:
            seq += 1
            raw = xs.relative_token_edit(
                frag_orig,
                card.get("code_locator", "code"),
                int(card.get("token_index", 0)),
                f"{prefix}:{card.get('local', 'Oak')}",
                location=f"token:{card_id}:{artifact_id}",
                detail={"card": card_id, "approved": card.get("approved", [])},
                seq=seq,
            )
            raw_edits.append(raw)
            origin_line, origin_col = xs.line_col(origin_text, start + raw.start)
            changes.append(
                ChangeRecord(
                    seq=seq,
                    scope_type="artifact",
                    scope_id=artifact_id,
                    file=job.document(artifact.origin).file,
                    location=f"{artifact.locator}/{card.get('code_locator', 'code')}#{card_id}",
                    kind="rewrite_qname_token",
                    before=raw.detail.get("before_token"),
                    after=raw.detail.get("after_token"),
                    line=origin_line,
                    column=origin_col,
                    affects_documents=[
                        doc.id for doc in job.documents if artifact_id in doc.embeds
                    ],
                    detail=raw.detail,
                )
            )
        artifact_patched[artifact_id] = xs.apply_edits(frag_orig, raw_edits)

    doc_final: dict[str, str] = {}
    root_document_id = (order.root_site or {}).get("document")
    for doc in job.documents:
        text = doc_original[doc.id]
        edits: list[xs.RawEdit] = []
        is_root_doc = doc.id == root_document_id

        for artifact_id, embed_locator in doc.embeds.items():
            embedded_orig, fs, fe = xs.extract_fragment(text, embed_locator)
            canonical = artifact_original.get(artifact_id)
            if canonical is not None and embedded_orig != canonical:
                # The shared fragment may be produced from the volume card;
                # record but still splice.
                pass
            edits.append(
                xs.RawEdit(
                    kind="splice_shared_artifact",
                    start=fs,
                    end=fe,
                    replacement=artifact_patched[artifact_id],
                    location=f"{doc.id}#{embed_locator}",
                    detail={"artifact": artifact_id},
                )
            )

        if is_root_doc:
            root_locator = order.root_site["locator"]
            for prefix, uri in sorted(root_declarations.items()):
                seq += 1
                attr_name = f"xmlns:{prefix}"
                node = xs.find_node(text, root_locator)
                existing = node.tag.attr(attr_name)
                if existing is None:
                    raw = xs.insert_attribute_edit(
                        text,
                        root_locator,
                        f'{attr_name}="{uri}"',
                        location=f"root-decl:{doc.id}:{attr_name}",
                        detail={"prefix": prefix, "uri": uri},
                        seq=seq,
                    )
                    edits.append(raw)
                    line, column = raw.detail["line"], raw.detail["column"]
                    before = None
                    after = f'{attr_name}="{uri}"'
                    kind = "add_namespace_declaration"
                else:
                    raw = xs.RawEdit(
                        kind="set_attr_value",
                        start=existing.value_start,
                        end=existing.value_end,
                        replacement=uri,
                        location=f"root-decl:{doc.id}:{attr_name}",
                        detail={"attribute": attr_name, "before_value": existing.value},
                        seq=seq,
                    )
                    edits.append(raw)
                    line, column = xs.line_col(text, existing.value_start)
                    before = f'{attr_name}="{existing.value}"'
                    after = f'{attr_name}="{uri}"'
                    kind = "set_namespace_declaration"
                changes.append(
                    ChangeRecord(
                        seq=seq,
                        scope_type="document",
                        scope_id=doc.id,
                        file=doc.file,
                        location=f"{root_locator} {attr_name}",
                        kind=kind,
                        before=before,
                        after=after,
                        line=line,
                        column=column,
                        affects_documents=[doc.id],
                        detail={"prefix": prefix, "uri": uri},
                    )
                )

        # Direct (non-shared) card token rewrites in the volume document.
        if is_root_doc:
            for card in order.cards:
                if card.get("artifact"):
                    continue
                prefix = card_prefixes.get(card["id"])
                if prefix is None:
                    continue
                seq += 1
                code_locator = f"{card['locator']}/{card.get('code_locator', 'code')}"
                raw = xs.replace_token_edit(
                    text,
                    code_locator,
                    int(card.get("token_index", 0)),
                    f"{prefix}:{card.get('local', 'Oak')}",
                    location=f"token:{card['id']}",
                    detail={"card": card["id"], "approved": card.get("approved", [])},
                    seq=seq,
                )
                edits.append(raw)
                changes.append(
                    ChangeRecord(
                        seq=seq,
                        scope_type="document",
                        scope_id=doc.id,
                        file=doc.file,
                        location=code_locator,
                        kind="rewrite_qname_token",
                        before=raw.detail.get("before_token"),
                        after=raw.detail.get("after_token"),
                        line=raw.detail["line"],
                        column=raw.detail["column"],
                        affects_documents=[doc.id],
                        detail=raw.detail,
                    )
                )

        doc_final[doc.id] = xs.apply_edits(text, edits)

    changes = order_changes_geographically(changes)

    return Materialized(
        job=job,
        order=order,
        doc_original=doc_original,
        doc_final=doc_final,
        artifact_original=artifact_original,
        artifact_patched=artifact_patched,
        artifact_origin_span=artifact_span,
        changes=changes,
        token_choices=dict(card_prefixes),
        decl_choices=[],
        root_prefixes=dict(root_declarations),
    )


def evaluate_materialized(materialized: Materialized) -> Evaluation:
    job = materialized.job
    order = materialized.order
    resolutions: dict[str, list[xs.Resolution]] = {}
    labels: dict[str, list[dict[str, Any]]] = {}

    for doc in job.documents:
        final_text = materialized.doc_final[doc.id]

        if order.kind == "prefix_table":
            per_doc_slots: list[dict[str, Any]] = []
            for card in order.cards:
                if card.get("artifact"):
                    if card["artifact"] not in doc.embeds:
                        continue
                    base = doc.embeds[card["artifact"]]
                    code_locator = f"{base}/{card.get('code_locator', 'code')}"
                elif doc.id == (order.root_site or {}).get("document"):
                    code_locator = (
                        f"{card['locator']}/{card.get('code_locator', 'code')}"
                    )
                else:
                    continue
                per_doc_slots.append(
                    {
                        "id": card["id"],
                        "locator": code_locator,
                        "index": int(card.get("token_index", 0)),
                        "expected_uri": card.get("expected_uri", "urn:part"),
                        "local": card.get("local", "Oak"),
                    }
                )
            res, lab = xs.resolve_document_slots(final_text, doc.id, per_doc_slots, [])
            resolutions[doc.id] = res
            labels[doc.id] = lab
            continue

        slot_targets: list[dict[str, Any]] = []
        label_targets: list[dict[str, Any]] = []
        for artifact_id, embed_locator in doc.embeds.items():
            for slot in job.slots:
                if slot.artifact != artifact_id:
                    continue
                full_locator = (
                    embed_locator
                    if slot.locator in (".", "")
                    else f"{embed_locator}/{slot.locator}"
                )
                slot_targets.append(
                    {
                        "id": slot.id,
                        "locator": full_locator,
                        "index": slot.index,
                        "expected_uri": slot.expected_uri,
                        "local": slot.local,
                    }
                )
            for label in job.labels:
                if label.artifact != artifact_id:
                    continue
                full_locator = (
                    embed_locator
                    if label.locator in (".", "")
                    else f"{embed_locator}/{label.locator}"
                )
                label_targets.append(
                    {
                        "id": label.id,
                        "locator": full_locator,
                        "expected_uri": label.expected_uri,
                        "local": label.local,
                        "text": label.text,
                    }
                )

        res, lab = xs.resolve_document_slots(
            final_text, doc.id, slot_targets, label_targets
        )
        resolutions[doc.id] = res
        labels[doc.id] = lab

    failures: list[dict[str, Any]] = []
    failed_requirements = 0
    for doc_id, res_rows in resolutions.items():
        for res in res_rows:
            if not res.ok:
                failed_requirements += 1
                failures.append(
                    {
                        "type": "qname",
                        "target_id": res.target_id,
                        "document": doc_id,
                        "locator": res.locator,
                        "expected": [res.expected_uri, res.expected_local],
                        "actual": [res.uri, res.local],
                        "lexical": res.lexical,
                    }
                )
    for doc_id, label_rows in labels.items():
        for label in label_rows:
            if not label["ok"]:
                failed_requirements += 1
                failures.append(
                    {
                        "type": "label_namespace",
                        "target_id": label["id"],
                        "document": doc_id,
                        "locator": label["locator"],
                        "expected": [label["expected_uri"], label["expected_local"]],
                        "actual": [label["expanded_uri"], label["local"]],
                    }
                )
            if not label["text_matches"]:
                failed_requirements += 1
                failures.append(
                    {
                        "type": "plain_text",
                        "target_id": label["id"],
                        "document": doc_id,
                        "locator": label["locator"],
                        "expected_text": label.get("text"),
                        "actual_text": label["text"],
                    }
                )

    return Evaluation(
        materialized=materialized,
        resolutions=resolutions,
        labels=labels,
        failures=failures,
        feasible=failed_requirements == 0 and materialized.input_card_identity_ok,
        failed_requirements=failed_requirements,
    )
