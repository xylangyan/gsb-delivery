"""Signed-slice issuance and verification.

Signatures are HMAC-SHA256 over the canonical binding in
:class:`cold_archive.model.SignedSlice`.  A real deployment would use an
asymmetric signer; HMAC keeps the local double deterministic and dependency
free while still giving us forgery/tamper detection and per-signer keys.

Each signer offer has a ``fee`` (the signing cost).  When the same contiguous
slice range has several valid offers the planner selects the cheapest one, and
the chosen proof is shared by every member whose tiling uses it.
"""

from __future__ import annotations

import hmac
import hashlib
import secrets
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .model import SignedSlice, VolumeVersion, crc32_bytes, sha256_hex
from .errors import ProofError


class SigningAuthority:
    """Holds per-signer signing keys and mints signed slices."""

    def __init__(self, signer_fees: Optional[Dict[str, int]] = None):
        # signer id -> (fee per slice, secret key)
        self._keys: Dict[str, bytes] = {}
        self.fees: Dict[str, int] = {}
        for signer, fee in (signer_fees or {"review-signer": 1, "standard-signer": 1, "premium-signer": 5}).items():
            self.register_signer(signer, fee)

    def register_signer(self, signer: str, fee: int, key: Optional[bytes] = None) -> None:
        self._keys[signer] = key or secrets.token_bytes(32)
        self.fees[signer] = fee

    def sign_slice(
        self,
        volume: VolumeVersion,
        start: int,
        end: int,
        *,
        signer: str,
        proof_id: Optional[str] = None,
        fee: Optional[int] = None,
    ) -> SignedSlice:
        if signer not in self._keys:
            raise KeyError(f"unknown signer {signer!r}")
        payload = volume.slice(start, end)
        length = len(payload)
        crc = crc32_bytes(payload)
        proof = SignedSlice(
            proof_id=proof_id or f"proof-{volume.version}-{start}-{end}-{signer}",
            volume_id=volume.volume_id,
            version=volume.version,
            start=start,
            end=end,
            length=length,
            crc32=crc,
            payload_sha256=sha256_hex(payload),
            payload=payload,
            signer=signer,
            fee=self.fees[signer] if fee is None else fee,
            signature="",
        )
        signature = hmac.new(self._keys[signer], proof.signed_message(), hashlib.sha256).hexdigest()
        # dataclass is frozen; object.__setattr__ is the supported escape hatch
        object.__setattr__(proof, "signature", signature)
        return proof

    def verify(self, proof: SignedSlice) -> None:
        """Verify signature plus payload self-consistency; raise ProofError."""
        if proof.signer not in self._keys:
            raise ProofError(f"unknown signer {proof.signer!r} for proof {proof.proof_id}")
        if not proof.self_consistent():
            raise ProofError(
                f"proof {proof.proof_id} payload/length/CRC32/SHA256 self-check failed"
            )
        expected = hmac.new(self._keys[proof.signer], proof.signed_message(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, proof.signature):
            raise ProofError(f"proof {proof.proof_id} has an invalid signature")

    def is_valid(self, proof: SignedSlice) -> bool:
        try:
            self.verify(proof)
        except ProofError:
            return False
        return True


class ProofPool:
    """The set of signed slices available to the planner.

    Indexed by exact ``(version, start, end)`` range.  Multiple offers
    (different signers/fees) may exist for the same range.
    """

    def __init__(self, authority: SigningAuthority, proofs: Iterable[SignedSlice] = ()):
        self.authority = authority
        self._proofs: List[SignedSlice] = []
        for proof in proofs:
            self.add(proof)

    def add(self, proof: SignedSlice) -> None:
        self._proofs.append(proof)

    def all(self) -> List[SignedSlice]:
        return list(self._proofs)

    def verified(self, version: VolumeVersion) -> List[SignedSlice]:
        """All proofs that are cryptographically valid and bound to ``version``."""
        out: List[SignedSlice] = []
        for proof in self._proofs:
            if proof.volume_id != version.volume_id or proof.version != version.version:
                continue
            if self.authority.is_valid(proof):
                out.append(proof)
        return out

    def offers_for(self, version: VolumeVersion, start: int, end: int) -> List[SignedSlice]:
        return [
            p
            for p in self.verified(version)
            if p.start == start and p.end == end
        ]

    def cheapest_offer(self, version: VolumeVersion, start: int, end: int) -> Optional[SignedSlice]:
        offers = self.offers_for(version, start, end)
        if not offers:
            return None
        # Lowest signing fee; deterministic tie-break by proof id.
        return sorted(offers, key=lambda p: (p.fee, p.proof_id, p.signer))[0]

    def find(self, proof_id: str) -> Optional[SignedSlice]:
        for proof in self._proofs:
            if proof.proof_id == proof_id:
                return proof
        return None
