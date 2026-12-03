"""Signed published prefixes and revision handoff with freeze enforcement.

Each reader product first publishes a signed prefix (a confirmed breakpoint).
Later sheet revisions (replace a middle segment, then restore the old sentence)
are applied against the real product artifact on disk.  The frozen prefix is
reproduced byte-for-byte; suffix assembly is seeded with the last document and
paragraph actually effective in that prefix.  A revision that would require a
boundary or marker change inside the frozen positions stops only that handoff.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import typing as T
from pathlib import Path

from .builder import build_product, replay_actions
from .ledger import write_ledger
from .model import (
    SCHEMA_PREFIX,
    HandoffHalted,
    MarkerAction,
    PositionPlan,
    ProductBlock,
    ProductBuild,
    SelectionItem,
    ScopeState,
)
from .source import SourceArchive, split_source_blocks
from .verify import replay_scope_stream


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclasses.dataclass
class PrefixSignature:
    product_id: str
    prefix_length: int
    prefix_sha256: str
    prefix_text: str
    prefix_refs: T.List[dict]
    end_doc_key: T.Optional[T.List[T.Any]]
    end_par_key: T.Optional[T.List[T.Any]]
    sheet_sha256: str
    schema: str = SCHEMA_PREFIX

    def to_dict(self) -> dict:
        return {
            "schema": self.schema,
            "product": self.product_id,
            "prefix_length": self.prefix_length,
            "prefix_sha256": self.prefix_sha256,
            "prefix_refs": self.prefix_refs,
            "end_doc_key": self.end_doc_key,
            "end_par_key": self.end_par_key,
            "sheet_sha256": self.sheet_sha256,
        }

    def write(self, path: T.Union[str, Path]) -> Path:
        output = Path(path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return output

    @staticmethod
    def read(path: T.Union[str, Path]) -> "PrefixSignature":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return PrefixSignature(
            product_id=data["product"],
            prefix_length=int(data["prefix_length"]),
            prefix_sha256=data["prefix_sha256"],
            prefix_text="",
            prefix_refs=data.get("prefix_refs", []),
            end_doc_key=data.get("end_doc_key"),
            end_par_key=data.get("end_par_key"),
            sheet_sha256=data.get("sheet_sha256", ""),
            schema=data.get("schema", SCHEMA_PREFIX),
        )


@dataclasses.dataclass
class RevisionResult:
    revision: str
    build: ProductBuild
    reference: ProductBuild
    equivalence: dict
    context: dict
    output_path: Path
    ledger_path: Path


class HandoffSession:
    """One reader product's publish / revise / restore lifecycle."""

    def __init__(
        self,
        archive: SourceArchive,
        product_id: str,
        work_dir: T.Union[str, Path],
        prefix_length: int,
        initial_items: T.Sequence[SelectionItem],
    ):
        self.archive = archive
        self.product_id = product_id
        self.work_dir = Path(work_dir)
        self.prefix_length = prefix_length
        self.initial_items = list(initial_items)
        self.products_dir = self.work_dir / "products"
        self.ledger_dir = self.work_dir / "ledgers"
        self.prefix_dir = self.work_dir / "prefixes"
        for directory in (self.products_dir, self.ledger_dir, self.prefix_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.v1_path = self.products_dir / f"{product_id}.v1.conllu"
        self.current_path = self.products_dir / f"{product_id}.current.conllu"
        self.prefix_path = self.prefix_dir / f"{product_id}.prefix.conllu"
        self.signature_path = self.prefix_dir / f"{product_id}.signature.json"
        self.v1_ledger_path = self.ledger_dir / f"{product_id}.v1.ledger.json"
        self.current_ledger_path = self.ledger_dir / f"{product_id}.current.ledger.json"
        self.initial_build: T.Optional[ProductBuild] = None
        self.signature: T.Optional[PrefixSignature] = None

    def _write_product(self, build: ProductBuild, path: Path) -> Path:
        path.write_text(build.text, encoding="utf-8")
        return path

    def publish(self) -> ProductBuild:
        """Build the initial product and sign its leading prefix."""

        if not 1 <= self.prefix_length <= len(self.initial_items):
            raise HandoffHalted(
                self.product_id,
                "bad_prefix_length",
                f"prefix_length={self.prefix_length} outside selection length {len(self.initial_items)}",
            )
        build = build_product(self.archive, self.initial_items, self.product_id)
        if build.issues:
            raise HandoffHalted(
                self.product_id,
                "pending_verification",
                "initial product has unresolved scope references; nothing is published",
                {"issues": [issue.to_dict() for issue in build.issues]},
            )
        self.initial_build = build
        self._write_product(build, self.v1_path)
        self._write_product(build, self.current_path)
        write_ledger(build, self.v1_ledger_path, sources_meta=self.archive.meta())
        write_ledger(build, self.current_ledger_path, sources_meta=self.archive.meta())

        prefix_blocks = build.blocks[: self.prefix_length]
        prefix_text = "".join(block.text + "\n\n" for block in prefix_blocks)
        self.prefix_path.write_text(prefix_text, encoding="utf-8")

        end_state = prefix_blocks[-1].plan.state_after
        signature = PrefixSignature(
            product_id=self.product_id,
            prefix_length=self.prefix_length,
            prefix_sha256=sha256_text(prefix_text),
            prefix_text=prefix_text,
            prefix_refs=[
                {
                    "position": block.position,
                    "source": entry.source["source"],
                    "sentence_index": entry.source["sentence_index"],
                    "sent_id": entry.source["sent_id"],
                    "block_sha256": entry.block_sha256,
                }
                for block, entry in zip(prefix_blocks, build.ledger_entries[: self.prefix_length])
            ],
            end_doc_key=end_state.doc_key.as_list() if end_state.doc_key else None,
            end_par_key=end_state.par_key.as_list() if end_state.par_key else None,
            sheet_sha256=sha256_text(json.dumps([item.to_dict() for item in self.initial_items], sort_keys=True)),
        )
        signature.write(self.signature_path)
        self.signature = signature
        return build

    def _load_signature(self) -> PrefixSignature:
        if self.signature is not None:
            return self.signature
        signature = PrefixSignature.read(self.signature_path)
        self.signature = signature
        return signature

    def _frozen_blocks_from_disk(self, signature: PrefixSignature) -> T.List[ProductBlock]:
        """Reconstruct signed prefix blocks from the prefix file and ledger."""

        prefix_text = self.prefix_path.read_text(encoding="utf-8")
        if sha256_text(prefix_text) != signature.prefix_sha256:
            raise HandoffHalted(
                self.product_id,
                "prefix_signature_mismatch",
                "signed prefix file hash does not match the published signature",
            )
        descriptors = split_source_blocks(prefix_text)
        if len(descriptors) != signature.prefix_length:
            raise HandoffHalted(
                self.product_id,
                "prefix_block_count_mismatch",
                f"prefix file has {len(descriptors)} blocks, signature expects {signature.prefix_length}",
            )
        ledger_data = json.loads(self.v1_ledger_path.read_text(encoding="utf-8"))
        frozen: T.List[ProductBlock] = []
        current = ScopeState()
        for position, descriptor in enumerate(descriptors):
            entry = ledger_data["entries"][position]
            item = SelectionItem.from_dict(entry["selection"])
            source = self.archive.get(entry["source_range"]["source"])
            sentence = source.sentence(int(entry["source_range"]["sentence_index"]))
            actions = [MarkerAction.from_dict(action) for action in entry["marker_actions"]]
            state_after = replay_actions(actions, initial=current)
            plan = PositionPlan(
                position=position,
                source_sentence=sentence,
                intended_scope=sentence.scope,
                emitted_lines=list(descriptor["lines"]),
                actions=actions,
                state_after=state_after,
            )
            frozen.append(ProductBlock(position=position, plan=plan))
            current = state_after
        return frozen

    def _context_check(self, signature: PrefixSignature) -> dict:
        """Check the incoming revision against the real current product file."""

        current_text = self.current_path.read_text(encoding="utf-8")
        current_hash = sha256_text(current_text)
        context_records = replay_scope_stream(current_text)
        prefix_text = self.prefix_path.read_text(encoding="utf-8")
        prefix_intact = current_text.startswith(prefix_text) and sha256_text(prefix_text) == signature.prefix_sha256
        return {
            "current_product": str(self.current_path),
            "current_sha256": current_hash,
            "prefix_intact_in_current_product": prefix_intact,
            "current_blocks": [
                {
                    "block_index": record["block_index"],
                    "sent_id": record["sent_id"],
                    "doc_display": record["doc_display"],
                    "par_display": record["par_display"],
                    "scope_markers": [m["raw"] for m in record["markers"]],
                }
                for record in context_records
            ],
            "breakpoint": {
                "prefix_length": signature.prefix_length,
                "end_doc_key": signature.end_doc_key,
                "end_par_key": signature.end_par_key,
            },
        }

    def apply_revision(
        self,
        items: T.Sequence[SelectionItem],
        revision: str,
    ) -> RevisionResult:
        """Apply one sheet revision against the frozen published breakpoint."""

        signature = self._load_signature()
        context = self._context_check(signature)
        if not context["prefix_intact_in_current_product"]:
            raise HandoffHalted(
                self.product_id,
                "frozen_prefix_not_intact",
                "the real current product no longer contains the signed prefix byte-for-byte",
            )

        reference = build_product(self.archive, items, self.product_id)
        if reference.issues:
            raise HandoffHalted(
                self.product_id,
                "pending_verification",
                "revision contains unresolved or under-anchored ranges; recorded for verification",
                {"issues": [issue.to_dict() for issue in reference.issues]},
            )

        frozen_blocks = self._frozen_blocks_from_disk(signature)

        for position in range(signature.prefix_length):
            ref_block = reference.blocks[position]
            frozen_block = frozen_blocks[position]
            ref_ref = signature.prefix_refs[position]
            if (
                ref_block.text != frozen_block.text
                or ref_block.plan.source_sentence.index != int(ref_ref["sentence_index"])
                or ref_block.plan.source_sentence.source != ref_ref["source"]
            ):
                raise HandoffHalted(
                    self.product_id,
                    "boundary_inside_frozen_prefix",
                    "revision changes signed prefix position "
                    f"{position}; markers may only change at approved positions",
                    {
                        "position": position,
                        "signed_ref": ref_ref,
                        "new_ref": {
                            "source": ref_block.plan.source_sentence.source,
                            "sentence_index": ref_block.plan.source_sentence.index,
                        },
                    },
                )

        incremental = build_product(
            self.archive,
            items,
            self.product_id,
            frozen_blocks=frozen_blocks,
        )

        equivalence = self._equivalence(incremental, reference)
        if not equivalence["equal"]:
            raise HandoffHalted(
                self.product_id,
                "rebuild_equivalence_failed",
                "incremental handoff result diverges from a full reopen of the final sheet",
                {"differences": equivalence["differences"]},
            )

        output_path = self.products_dir / f"{self.product_id}.{revision}.conllu"
        ledger_path = self.ledger_dir / f"{self.product_id}.{revision}.ledger.json"
        self._write_product(incremental, output_path)
        write_ledger(incremental, ledger_path, sources_meta=self.archive.meta())
        self._write_product(incremental, self.current_path)
        write_ledger(incremental, self.current_ledger_path, sources_meta=self.archive.meta())

        return RevisionResult(
            revision=revision,
            build=incremental,
            reference=reference,
            equivalence=equivalence,
            context=context,
            output_path=output_path,
            ledger_path=ledger_path,
        )

    @staticmethod
    def _equivalence(incremental: ProductBuild, reference: ProductBuild) -> dict:
        differences: T.List[dict] = []
        if len(incremental.blocks) != len(reference.blocks):
            differences.append(
                {
                    "kind": "length",
                    "incremental": len(incremental.blocks),
                    "reference": len(reference.blocks),
                }
            )
        for position, (left, right) in enumerate(zip(incremental.blocks, reference.blocks)):
            if left.text != right.text:
                differences.append({"kind": "block_text", "position": position})
            left_ref = left.plan.source_sentence
            right_ref = right.plan.source_sentence
            if (left_ref.source, left_ref.index) != (right_ref.source, right_ref.index):
                differences.append(
                    {"kind": "source_range", "position": position,
                     "incremental": [left_ref.source, left_ref.index],
                     "reference": [right_ref.source, right_ref.index]}
                )
            left_actions = [(a.action, a.anchor.as_list(), a.raw) for a in left.plan.actions]
            right_actions = [(a.action, a.anchor.as_list(), a.raw) for a in right.plan.actions]
            if left_actions != right_actions:
                differences.append({"kind": "marker_evidence", "position": position})
        return {"equal": not differences, "differences": differences}

    def restore_initial(self, revision: str = "restore") -> RevisionResult:
        """Apply the restore-old-sentence revision (the original published sheet)."""

        return self.apply_revision(self.initial_items, revision=revision)
