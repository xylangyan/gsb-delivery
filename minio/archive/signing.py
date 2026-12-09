"""Ed25519 signatures for catalogs.

A signature covers the catalog digest, which covers the packeted evidence,
entries and object states.  It deliberately excludes ``generated_at`` and the
signature block so a catalog can be re-signed or re-opened with extra evidence
without pretending the old signature still applies.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from typing import Any, Iterable, Optional


class SigningUnavailable(RuntimeError):
    """Raised when no Ed25519 implementation is installed."""


def _load_private_key(private_key: str):
    try:
        from Crypto.PublicKey import ECC
    except ImportError as exc:
        raise SigningUnavailable(
            "pycryptodome is required for catalog signing") from exc
    try:
        return ECC.import_key(private_key)
    except (ValueError, IndexError) as exc:
        raise ValueError("invalid Ed25519 private key") from exc


def _load_public_key(public_key: str):
    try:
        from Crypto.PublicKey import ECC
    except ImportError as exc:
        raise SigningUnavailable(
            "pycryptodome is required for catalog verification") from exc
    try:
        return ECC.import_key(public_key)
    except (ValueError, IndexError) as exc:
        raise ValueError("invalid Ed25519 public key") from exc


def _pem(key: Any) -> str:
    exported = key.export_key(format="PEM")
    return (
        exported.decode("utf-8") if isinstance(exported, bytes) else exported
    )


def public_key_of(private_key: str) -> str:
    """Derive the PEM public key for a private key."""
    return _pem(_load_private_key(private_key).public_key())


def _message(digest: str) -> bytes:
    return (
        b"minio-archive-catalog-v1\n" + digest.encode("ascii")
    )


def sign_digest(digest: str, private_key: str) -> dict[str, Any]:
    """Produce one signature record over a catalog digest."""
    from Crypto.Signature import eddsa

    key = _load_private_key(private_key)
    if key.curve != "Ed25519":
        raise ValueError("catalog signing requires an Ed25519 key")
    signature = eddsa.new(key, "rfc8032").sign(_message(digest))
    return {
        "algorithm": "ed25519",
        "public_key": public_key_of(private_key),
        "signature": base64.b64encode(signature).decode("ascii"),
        "signed_at": datetime.now(timezone.utc).isoformat().replace(
            "+00:00", "Z"),
        "digest": digest,
    }


def attach_signature(catalog: Any, private_key: str) -> dict[str, Any]:
    """Sign a catalog in place and return the signature record."""
    digest = catalog.digest()
    record = sign_digest(digest, private_key)
    catalog.signatures = [
        existing for existing in catalog.signatures
        if existing.get("public_key") != record["public_key"]
    ]
    catalog.signatures.append(record)
    return record


def verify_signatures(
        catalog: Any,
        public_keys: Iterable[str],
) -> dict[str, Any]:
    """Verify at least one supplied key signs the current catalog digest."""
    from Crypto.Signature import eddsa

    problems: list[str] = []
    verified: list[str] = []
    digest = catalog.digest()
    allowed = set()
    for key in public_keys:
        try:
            allowed.add(_normalize(key))
        except ValueError as exc:
            problems.append(str(exc))
    for record in catalog.signatures:
        if record.get("digest") != digest:
            problems.append(
                f"signature by {record.get('public_key', '?')[:32]}... "
                "does not cover the current catalog digest")
            continue
        if allowed and _normalize(record.get("public_key", "")) not in allowed:
            problems.append(
                f"signature by {record.get('public_key', '?')[:32]}... "
                "uses a key that was not supplied")
            continue
        try:
            verifier = eddsa.new(
                _load_public_key(record["public_key"]), "rfc8032")
            verifier.verify(
                _message(digest),
                base64.b64decode(record["signature"], validate=True),
            )
        except (ValueError, TypeError) as exc:
            problems.append(
                f"signature by {record.get('public_key', '?')[:32]}... "
                f"is invalid: {exc}")
            continue
        verified.append(record["public_key"])
    if not verified and not problems:
        problems.append("catalog has no signature from a supplied key")
    return {
        "ok": not problems and bool(verified),
        "problems": problems,
        "verified": verified,
        "digest": digest,
    }


def _normalize(pem: str) -> str:
    if not pem:
        raise ValueError("empty public key")
    try:
        key = _load_public_key(pem)
    except ValueError as exc:
        raise ValueError(f"invalid public key: {exc}") from exc
    if key.curve != "Ed25519":
        raise ValueError("catalog keys must be Ed25519")
    return key.public_key().export_key(format="DER").hex()


def generate_keypair() -> tuple[str, str]:
    """Create a fresh Ed25519 private/public key pair in PEM form."""
    from Crypto.PublicKey import ECC

    key = ECC.generate(curve="Ed25519")
    return (
        key.export_key(format="PEM"),
        key.public_key().export_key(format="PEM"),
    )
