"""Target-stream assembly: minimal, context-aware scope marker placement.

For every selected source sentence the builder knows the source scope it belongs
to (coordinate identity).  Relative to the scope currently in force in the
target stream it decides the smallest marker sequence that makes a normal
CoNLL-U replay land on the intended scope:

* an original scope line that is still required is kept in place (reused);
* an ancestor marker living on an unselected sentence is copied verbatim and
  injected at the scope group;
* an original scope line that would restart a document/paragraph at the current
  target position is removed.

Token rows and every other comment line are never touched.
"""

from __future__ import annotations

import hashlib
import typing as T

from .model import (
    ACTION_INJECTED,
    ACTION_KEPT,
    ACTION_REMOVED,
    PendingIssue,
    PositionPlan,
    ProductBlock,
    ProductBuild,
    SelectionItem,
    ScopeMarker,
    ScopeState,
    MarkerAction,
    LedgerEntry,
    UnresolvedRef,
    render_blocks,
)
from .source import SourceArchive

REMOVED_DOC_REASON = (
    "current target context already has this document in force; "
    "the line would trigger an erroneous newdoc restart"
)
REMOVED_PAR_REASON = (
    "current target context already has this paragraph in force; "
    "the line would add a redundant newpar boundary"
)
KEPT_REASON = "original scope marker is required at this target position and is reused verbatim"
INJECTED_REASON = "ancestor scope marker reused from its original marker sentence (not carried by the selected block)"


def _marker_from_action(action: MarkerAction) -> ScopeMarker:
    return ScopeMarker(
        key=action.anchor,
        kind=action.kind,
        display=action.display,
        raw=action.raw,
        file_line=-1,
    )


def replay_actions(actions: T.Sequence[MarkerAction], initial: T.Optional[ScopeState] = None) -> ScopeState:
    """Replay emitted marker actions in target line order."""

    state = ScopeState(doc=initial.doc if initial else None, par=initial.par if initial else None)
    emitted = [action for action in actions if action.action in (ACTION_KEPT, ACTION_INJECTED)]
    emitted.sort(key=lambda action: action.target_line_index if action.target_line_index is not None else 1 << 30)
    for action in emitted:
        marker = _marker_from_action(action)
        if action.kind == "newdoc":
            state = ScopeState(doc=marker, par=None)
        elif action.kind == "newpar":
            state = ScopeState(doc=state.doc, par=marker)
    return state


def plan_position(
    position: int,
    sentence: T.Any,
    current: ScopeState,
    product_id: str,
) -> PositionPlan:
    """Compute the emitted block lines and marker actions for one selection."""

    intended = sentence.scope
    issues: T.List[PendingIssue] = []

    if intended.doc is None:
        issues.append(
            PendingIssue(
                code="missing_ancestor_marker",
                message=(
                    f"{product_id} position {position}: selected sentence "
                    f"{sentence.source}#{sentence.index} has no # newdoc ancestor in its source archive; "
                    "its document scope cannot be anchored and no adjacent document will be borrowed"
                ),
                product=product_id,
                position=position,
                ref={"source": sentence.source, "sentence_index": sentence.index, "sent_id": sentence.sent_id},
                details={"missing": "newdoc"},
            )
        )

    need_doc: T.Optional[ScopeMarker] = None
    if intended.doc is not None and (current.doc is None or current.doc.key != intended.doc.key):
        need_doc = intended.doc

    par_baseline_key = None if need_doc is not None else (current.par.key if current.par is not None else None)
    need_par: T.Optional[ScopeMarker] = None
    if intended.par is not None:
        if need_doc is not None or par_baseline_key != intended.par.key:
            need_par = intended.par
    elif current.par is not None and need_doc is None:
        issues.append(
            PendingIssue(
                code="scope_reset_unrepresentable",
                message=(
                    f"{product_id} position {position}: target already has a paragraph in force but the "
                    "selected source sentence has no paragraph anchor; CoNLL-U has no paragraph-end marker"
                ),
                product=product_id,
                position=position,
                ref={"source": sentence.source, "sentence_index": sentence.index},
            )
        )

    needed: T.List[ScopeMarker] = []
    if need_doc is not None:
        needed.append(need_doc)
    if need_par is not None:
        needed.append(need_par)
    needed_keys = {marker.key for marker in needed}
    own_marker_keys = {marker.key for marker in sentence.markers}

    remove_indices = {marker.key.line for marker in sentence.markers if marker.key not in needed_keys}

    base_lines: T.List[str] = []
    original_to_base: T.Dict[int, int] = {}
    for line_index, line in enumerate(sentence.lines):
        if line_index in remove_indices:
            continue
        original_to_base[line_index] = len(base_lines)
        base_lines.append(line)

    retained_scope_base_positions = [
        original_to_base[marker.key.line]
        for marker in sentence.markers
        if marker.key in needed_keys and marker.key.line in original_to_base
    ]
    insert_at = min(retained_scope_base_positions) if retained_scope_base_positions else 0

    injected_anchors = [marker for marker in needed if marker.key not in own_marker_keys]
    emitted_lines = list(base_lines)
    for offset, anchor in enumerate(injected_anchors):
        emitted_lines.insert(insert_at + offset, anchor.raw)
    injected_count = len(injected_anchors)

    actions: T.List[MarkerAction] = []

    for marker in sentence.markers:
        if marker.key in needed_keys:
            base_position = original_to_base[marker.key.line]
            target_index = base_position + injected_count if base_position >= insert_at else base_position
            actions.append(
                MarkerAction(
                    action=ACTION_KEPT,
                    kind=marker.kind,
                    display=marker.display,
                    raw=marker.raw,
                    anchor=marker.key,
                    reason=KEPT_REASON,
                    target_line_index=target_index,
                    source_line_index=marker.key.line,
                )
            )
        else:
            reason = REMOVED_DOC_REASON if marker.kind == "newdoc" else REMOVED_PAR_REASON
            actions.append(
                MarkerAction(
                    action=ACTION_REMOVED,
                    kind=marker.kind,
                    display=marker.display,
                    raw=marker.raw,
                    anchor=marker.key,
                    reason=reason,
                    source_line_index=marker.key.line,
                )
            )

    for offset, anchor in enumerate(injected_anchors):
        actions.append(
            MarkerAction(
                action=ACTION_INJECTED,
                kind=anchor.kind,
                display=anchor.display,
                raw=anchor.raw,
                anchor=anchor.key,
                reason=INJECTED_REASON,
                target_line_index=insert_at + offset,
            )
        )

    emitted_actions = [action for action in actions if action.action != ACTION_REMOVED]
    emitted_actions.sort(key=lambda action: action.target_line_index if action.target_line_index is not None else 0)
    removed_actions = [action for action in actions if action.action == ACTION_REMOVED]

    state_after = replay_actions(emitted_actions, initial=current)

    ordered_actions = emitted_actions + removed_actions
    return PositionPlan(
        position=position,
        source_sentence=sentence,
        intended_scope=intended,
        emitted_lines=emitted_lines,
        actions=ordered_actions,
        state_after=state_after,
        issues=issues,
    )


def _ledger_entry(
    position: int,
    item: SelectionItem,
    block: ProductBlock,
    issues: T.List[PendingIssue],
) -> LedgerEntry:
    plan = block.plan
    return LedgerEntry(
        position=position,
        item=item,
        source=plan.source_sentence.scope_dict(),
        intended_scope=plan.intended_scope.to_ref(),
        actions=list(plan.actions),
        block_sha256=hashlib.sha256(block.text.encode("utf-8")).hexdigest(),
        issues=issues,
    )


def build_product(
    archive: SourceArchive,
    selection: T.Sequence[SelectionItem],
    product_id: str,
    initial_state: T.Optional[ScopeState] = None,
    frozen_blocks: T.Optional[T.Sequence[ProductBlock]] = None,
) -> ProductBuild:
    """Assemble one target product from an ordered review-sheet selection.

    ``frozen_blocks`` reproduces a signed published prefix byte-for-byte; suffix
    planning is seeded with the scope state last effective in that prefix.
    """

    issues: T.List[PendingIssue] = []
    blocks: T.List[ProductBlock] = []
    entries: T.List[LedgerEntry] = []
    current = initial_state if initial_state is not None else ScopeState()
    frozen = list(frozen_blocks) if frozen_blocks else []

    for selection_position, item in enumerate(selection):
        if selection_position < len(frozen):
            frozen_block = frozen[selection_position]
            blocks.append(frozen_block)
            entries.append(_ledger_entry(len(blocks) - 1, item, frozen_block, list(frozen_block.plan.issues)))
            current = frozen_block.plan.state_after
            continue

        try:
            source = archive.get(item.source)
            sentence = source.resolve(item.sentence_index, item.sent_id)
        except UnresolvedRef as error:
            issues.append(
                PendingIssue(
                    code=error.code,
                    message=str(error),
                    product=product_id,
                    position=len(blocks),
                    ref=error.ref,
                )
            )
            continue

        plan = plan_position(len(blocks), sentence, current, product_id)
        issues.extend(plan.issues)
        block = ProductBlock(position=len(blocks), plan=plan)
        blocks.append(block)
        entries.append(_ledger_entry(len(blocks) - 1, item, block, plan.issues))
        current = plan.state_after

    return ProductBuild(
        product_id=product_id,
        blocks=blocks,
        ledger_entries=entries,
        issues=issues,
        selection=list(selection),
    )


def render_product(build: ProductBuild) -> str:
    return render_blocks([block.text for block in build.blocks])
