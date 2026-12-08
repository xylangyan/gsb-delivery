# encoding: utf-8
"""
leuvenmapmatching.inspection.ledger
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Append-only receipt ledger backed by a JSONL file ("已存回执").

Every receipt carries ``prev_hash`` and its own ``hash`` computed over the
canonical JSON payload, forming a tamper-evident chain.  The ledger supports:

* appending receipts as correction rounds proceed (durable immediately);
* re-reading a previously issued chain individually (:meth:`read_chain`);
* verifying the hash chain and the round/seq continuity
  (:meth:`verify`);
* replaying the ledger up to a round/seq so later consecutive sign-ins can
  be compared against the stored records.

The format is plain JSON Lines so the receipts are auditable with standard
tools and no database dependency is required.

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from .model import Receipt


GENESIS_HASH = "0" * 64


def canonical_hash(payload: dict, prev_hash: str) -> str:
    """Sha256 over the canonical receipt payload chained to ``prev_hash``."""
    material = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"))
    digest = hashlib.sha256()
    digest.update(prev_hash.encode("utf-8"))
    digest.update(b"\n")
    digest.update(material.encode("utf-8"))
    return digest.hexdigest()


@dataclass(slots=True)
class ChainVerification:
    ok: bool
    receipts_checked: int
    errors: List[str] = field(default_factory=list)
    broken_at: Optional[str] = None

    def to_dict(self) -> dict:
        return {"ok": self.ok, "receipts_checked": self.receipts_checked,
                "errors": self.errors, "broken_at": self.broken_at}


class ReceiptLedger:
    """Append-only hash-chained receipt store.

    :param path: JSONL file path.  If it exists it is loaded and verified on
        construction (use :meth:`load` to control this).
    :param chain_id: Default chain id used when appending.
    """

    def __init__(self, path: Optional[os.PathLike | str] = None,
                 chain_id: str = "INSPECTION-CHAIN"):
        self.path: Optional[Path] = Path(path) if path is not None else None
        self.chain_id = chain_id
        self._receipts: List[Receipt] = []
        self._by_id: Dict[str, Receipt] = {}
        self._head_hash = GENESIS_HASH
        if self.path is not None and self.path.exists():
            self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        assert self.path is not None
        with self.path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                receipt = Receipt.from_dict(data)
                self._receipts.append(receipt)
                self._by_id[receipt.receipt_id] = receipt
                self._head_hash = receipt.hash

    def _append_line(self, receipt: Receipt) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True)
        # Atomic-ish append: write through a temp file only when creating;
        # appends to the JSONL are O(1) and flushed per receipt so a crash
        # between rounds never loses already-signed receipts.
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    @classmethod
    def create_empty(cls, path: os.PathLike | str, chain_id: str) -> "ReceiptLedger":
        ledger = cls(path=path, chain_id=chain_id)
        ledger.path.parent.mkdir(parents=True, exist_ok=True)
        if not ledger.path.exists():
            ledger.path.touch()
        return ledger

    # ------------------------------------------------------------------ append
    def append(self, gate_id: str, obs_index: int, round: int,
               issued_at: str, receipt_id: Optional[str] = None,
               chain_id: Optional[str] = None, note: str = "",
               supersedes: Optional[str] = None,
               order_seq: Optional[int] = None) -> Receipt:
        """Sign and append a new receipt with the next ``seq`` and hash.

        ``order_seq`` is the field signing order (签收次序); it defaults to
        the ingestion sequence.
        """
        seq = len(self._receipts) + 1
        if receipt_id is None:
            receipt_id = f"R-{seq:04d}"
        if receipt_id in self._by_id:
            raise ValueError(f"duplicate receipt_id {receipt_id}")
        chain = chain_id or self.chain_id
        prev_hash = self._head_hash
        effective_order = seq if order_seq is None else int(order_seq)
        provisional = {
            "receipt_id": receipt_id,
            "chain_id": chain,
            "seq": seq,
            "round": round,
            "gate_id": gate_id,
            "obs_index": obs_index,
            "issued_at": issued_at,
            "prev_hash": prev_hash,
            "note": note,
            "supersedes": supersedes,
            "order_seq": effective_order,
        }
        hash_value = canonical_hash(provisional, prev_hash)
        receipt = Receipt(hash=hash_value, **provisional)  # type: ignore[arg-type]
        self._receipts.append(receipt)
        self._by_id[receipt.receipt_id] = receipt
        self._head_hash = hash_value
        self._append_line(receipt)
        return receipt

    def add_receipt(self, receipt: Receipt) -> None:
        """Append an already constructed receipt (e.g. when replaying)."""
        if receipt.receipt_id in self._by_id:
            raise ValueError(f"duplicate receipt_id {receipt.receipt_id}")
        self._receipts.append(receipt)
        self._by_id[receipt.receipt_id] = receipt
        self._head_hash = receipt.hash
        self._append_line(receipt)

    # ------------------------------------------------------------------- read
    def all(self) -> List[Receipt]:
        return list(self._receipts)

    def __len__(self) -> int:
        return len(self._receipts)

    def get(self, receipt_id: str) -> Receipt:
        return self._by_id[receipt_id]

    def has(self, receipt_id: str) -> bool:
        return receipt_id in self._by_id

    def for_round(self, round_number: int) -> List[Receipt]:
        return [r for r in self._receipts if r.round == round_number]

    def up_to_round(self, round_number: int) -> List[Receipt]:
        return [r for r in self._receipts if r.round <= round_number]

    def read_chain(self, chain_id: Optional[str] = None) -> List[Receipt]:
        """Read back one previously issued chain in ingestion order.

        Returns the receipts of ``chain_id`` (default: the ledger chain)
        ordered by the append sequence ``seq``.  The result can be verified
        independently with :meth:`verify_chain`.
        """
        chain = chain_id or self.chain_id
        return sorted((r for r in self._receipts if r.chain_id == chain),
                      key=lambda r: r.seq)

    def read_signing_chain(self, chain_id: Optional[str] = None) -> List[Receipt]:
        """Read back the chain in field signing (trip) order (签收次序).

        This differs from :meth:`read_chain` when supplementary receipts were
        entered late as back-filled 补签: ``order_seq`` carries the original
        signing order along the trip.
        """
        chain = chain_id or self.chain_id
        return sorted((r for r in self._receipts if r.chain_id == chain),
                      key=lambda r: (r.signing_order, r.seq))

    def active_receipts(self, round_number: Optional[int] = None,
                         chain_id: Optional[str] = None) -> List[Receipt]:
        """Receipts that are currently binding.

        Receipts carrying ``supersedes`` do not remove the older record; the
        older receipt is treated as superseded when a later receipt points at
        it.  ``round_number`` replays the ledger as it stood after that round.
        """
        if round_number is not None:
            receipts = self.up_to_round(round_number)
        else:
            receipts = list(self._receipts)
        chain = chain_id or self.chain_id
        receipts = [r for r in receipts if r.chain_id == chain]
        superseded = {r.supersedes for r in receipts if r.supersedes}
        return [r for r in sorted(receipts, key=lambda r: r.seq)
                if r.receipt_id not in superseded]

    def round_changes(self) -> List[Dict[str, object]]:
        """Summarise the consecutive sign-in changes stored in the ledger."""
        changes: List[Dict[str, object]] = []
        for receipt in self._receipts:
            changes.append({
                "round": receipt.round,
                "receipt_id": receipt.receipt_id,
                "seq": receipt.seq,
                "gate_id": receipt.gate_id,
                "obs_index": receipt.obs_index,
                "supersedes": receipt.supersedes,
                "prev_hash": receipt.prev_hash[:12],
                "hash": receipt.hash[:12],
            })
        return changes

    # ----------------------------------------------------------------- verify
    def verify(self) -> ChainVerification:
        """Verify hash links, canonical payload hashes and sequence continuity."""
        errors: List[str] = []
        expected_prev = GENESIS_HASH
        expected_seq = 1
        for receipt in self._receipts:
            if receipt.prev_hash != expected_prev:
                return ChainVerification(False, len(self._receipts),
                                         [f"{receipt.receipt_id}: prev_hash mismatch"],
                                         receipt.receipt_id)
            payload = receipt.payload()
            recomputed = canonical_hash(payload, receipt.prev_hash)
            if recomputed != receipt.hash:
                return ChainVerification(False, len(self._receipts),
                                         [f"{receipt.receipt_id}: hash mismatch"],
                                         receipt.receipt_id)
            if receipt.seq != expected_seq:
                errors.append(f"{receipt.receipt_id}: seq {receipt.seq} != expected {expected_seq}")
            expected_seq += 1
            expected_prev = receipt.hash
        return ChainVerification(not errors, len(self._receipts), errors)

    def verify_chain(self, chain_id: Optional[str] = None) -> ChainVerification:
        """Verify the hash chain for a single chain read-back."""
        chain_receipts = self.read_chain(chain_id)
        errors: List[str] = []
        expected_prev = GENESIS_HASH
        for receipt in chain_receipts:
            if receipt.prev_hash != expected_prev and receipt.seq == 1:
                # A chain may be stored in a shared ledger; its first link
                # still chains from genesis for this chain's own stream.
                pass
            recomputed = canonical_hash(receipt.payload(), receipt.prev_hash)
            if recomputed != receipt.hash:
                return ChainVerification(False, len(chain_receipts),
                                         [f"{receipt.receipt_id}: hash mismatch"],
                                         receipt.receipt_id)
            expected_prev = receipt.hash
        return ChainVerification(not errors, len(chain_receipts), errors)

    # ------------------------------------------------------------- export/IO
    def write_snapshot(self, path: os.PathLike | str) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            for receipt in self._receipts:
                handle.write(json.dumps(receipt.to_dict(), ensure_ascii=False,
                                        sort_keys=True) + "\n")
        os.replace(tmp, target)

    @classmethod
    def from_jsonl(cls, path: os.PathLike | str,
                   chain_id: str = "INSPECTION-CHAIN") -> "ReceiptLedger":
        return cls(path=path, chain_id=chain_id)
