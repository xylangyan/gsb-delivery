"""Persistent catalog versions and incremental corrections."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from edtf.catalog.model import Catalog
from edtf.catalog.planner import plan_catalog, plan_recipient


class CatalogConflict(ValueError):
    """Raised when a correction would rewrite an issued historical row."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


class CatalogStore:
    """A directory-backed catalog with immutable delivery snapshots.

    ``state.json`` holds the current catalog. Each accepted correction records
    the complete resulting catalog in ``snapshots/`` and a plan for the affected
    recipients in ``deliveries/``. A correction never rewrites an earlier
    snapshot, so historical claims remain inspectable.
    """

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)
        self.index_path = self.root / "index.json"
        self.state_path = self.root / "state.json"
        self.snapshots_dir = self.root / "snapshots"
        self.corrections_dir = self.root / "corrections"
        self.deliveries_dir = self.root / "deliveries"
        from edtf.catalog.verify import VerificationCache

        self._verifier = VerificationCache()
        self._verification_totals: list[dict] = []

    # -- lifecycle -----------------------------------------------------------

    def init(self, catalog: dict | Catalog, version: int = 0) -> dict:
        if self.index_path.exists():
            raise FileExistsError(f"catalog store already initialised at {self.root}")
        for directory in (
            self.root,
            self.snapshots_dir,
            self.corrections_dir,
            self.deliveries_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        catalog_obj = (
            catalog if isinstance(catalog, Catalog) else Catalog.from_json(catalog)
        )
        catalog_obj.version = version
        state = catalog_obj.to_json()
        self._write_json(self.state_path, state)
        index = {
            "next_correction": 1,
            "next_snapshot": 1,
            "current_version": version,
            "versions": [],
        }
        snapshot = self._write_snapshot(
            index, state, "init", affected=list(state["recipients"])
        )
        deliveries = self._write_deliveries(
            state, snapshot["id"], list(catalog_obj.recipients)
        )
        index["next_snapshot"] = 2
        index["versions"].append(
            {
                "version": version,
                "snapshot": snapshot["id"],
                "snapshot_sha256": snapshot["sha256"],
                "correction": None,
                "state_sha256": snapshot["sha256"],
                "deliveries": deliveries,
                "created_at": snapshot["created_at"],
            }
        )
        self._write_index(index)
        return self.read_index()

    def read_index(self) -> dict:
        return self._read_json(self.index_path)

    @property
    def cumulative_verification_seconds(self) -> float:
        return sum(item["seconds"] for item in self._verification_totals)

    def current(self) -> Catalog:
        return Catalog.from_json(self._read_json(self.state_path))

    def read_state(self, version: int | None = None) -> dict:
        if version is None:
            return self._read_json(self.state_path)
        entry = self._version_entry(version)
        return self._read_snapshot(entry["snapshot"])

    def plan(self, recipient_ids: list[str] | None = None) -> dict:
        return plan_catalog(self.current(), recipient_ids)

    def reissue(
        self, recipient_id: str, expected_plan_sha256: str | None = None
    ) -> dict:
        """Re-run issuance for the current version and refuse silent swaps."""

        index = self.read_index()
        version = index["current_version"]
        entry = self._version_entry(version)
        existing = entry["deliveries"].get(recipient_id)
        result = self.issue(recipient_id, version)
        if expected_plan_sha256 and result["plan_sha256"] != expected_plan_sha256:
            if existing:
                original = self.read_delivery(existing)
                if original["plan_sha256"] == expected_plan_sha256:
                    raise CatalogConflict(
                        f"recipient {recipient_id} would replace issued delivery "
                        f"{original['delivery']} with a different product"
                    )
            raise CatalogConflict(
                f"recipient {recipient_id} product changed from expected "
                f"{expected_plan_sha256}"
            )
        return result

    def issue(self, recipient_id: str, version: int | None = None) -> dict:
        """Return one recipient's issued product, reusing an earlier delivery.

        Re-issuing the same catalog version must never mint a second claim for
        the same signature. If the recipient was already delivered at this
        version, the stored delivery is returned verbatim.
        """

        index = self.read_index()
        if version is None:
            version = index["current_version"]
        entry = self._version_entry(version)
        delivery_id = entry["deliveries"].get(recipient_id)
        if delivery_id:
            record = self.read_delivery(delivery_id)
            return {**record, "reused": True}

        state = self._read_snapshot(entry["snapshot"])
        catalog = Catalog.from_json(state)
        if recipient_id not in catalog.recipients:
            raise KeyError(f"unknown recipient: {recipient_id}")
        plan = plan_recipient(catalog, recipient_id).to_json()
        if not plan["complete"]:
            raise CatalogConflict(
                f"recipient {recipient_id} cannot be completely delivered: "
                f"gaps={plan['gaps']} conflicts={[item['kind'] for item in plan['conflicts']]}"
            )
        delivery_id = f"{entry['snapshot']}-{recipient_id}"
        record = {
            "delivery": delivery_id,
            "version": version,
            "recipient": recipient_id,
            "plan": plan,
            "rows": plan["rows"],
            "plan_sha256": _digest(plan),
        }
        self._write_json(self.deliveries_dir / f"{delivery_id}.json", record)
        entry["deliveries"][recipient_id] = delivery_id
        for item in index["versions"]:
            if item["version"] == version:
                item["deliveries"] = entry["deliveries"]
        self._write_index(index)
        return {**record, "reused": False}

    def claim_rows(self, version: int | None = None) -> dict[str, set[str]]:
        """Map signature id to the recipients that issued it at a version."""

        index = self.read_index()
        if version is None:
            version = index["current_version"]
        entry = self._version_entry(version)
        claims: dict[str, set[str]] = {}
        for recipient_id, delivery_id in entry["deliveries"].items():
            record = self.read_delivery(delivery_id)
            for row in record["rows"]:
                signature = row.get("signature")
                if signature:
                    claims.setdefault(signature, set()).add(recipient_id)
        return claims

    def verify(
        self, recipient_ids: list[str] | None = None, legacy: bool = True
    ) -> dict:
        from edtf.catalog.verify import verify_plans

        return verify_plans(self.current(), self._verifier, recipient_ids, legacy)

    def history(self) -> list[dict]:
        index = self.read_index()
        return [
            {
                "version": entry["version"],
                "snapshot": entry["snapshot"],
                "correction": entry["correction"],
                "deliveries": entry["deliveries"],
                "created_at": entry["created_at"],
            }
            for entry in index["versions"]
        ]

    # -- corrections ---------------------------------------------------------

    def apply(self, correction: dict) -> dict:
        """Apply a correction and return the affected plans and version.

        Supported operations:

        * ``add_label`` / ``upsert_label``: add or replace a candidate label.
        * ``revoke_label``: revoke a label globally or for named recipients.
        * ``add_signature``: register a newly arrived signature.
        * ``set_retained``: replace a recipient's retained-row list.
        * ``set_scope`` / ``set_targets``: adjust a recipient's signed scope.
        * ``replace_state``: wholesale catalog replacement (still versioned).
        """

        index = self.read_index()
        state = self._read_json(self.state_path)
        previous = copy.deepcopy(state)
        correction_id = int(correction.get("id", index["next_correction"]))
        if correction_id < index["next_correction"]:
            raise ValueError(
                f"correction id {correction_id} was already applied; next is {index['next_correction']}"
            )
        operations = correction.get("operations")
        if not operations and correction.get("op"):
            operations = [correction]
        if not isinstance(operations, list) or not operations:
            raise ValueError("correction needs at least one operation")

        affected: set[str] = set()
        for operation in operations:
            affected.update(self._apply_operation(state, operation))

        catalog = Catalog.from_json(state)
        plans = {}
        coverage_cache: dict = {}
        for recipient_id in sorted(affected):
            if recipient_id not in catalog.recipients:
                raise ValueError(f"correction names unknown recipient: {recipient_id}")
            plan = plan_recipient(catalog, recipient_id, coverage_cache)
            plans[recipient_id] = plan.to_json()

        # Only retained/issued rows are immutable. New rows from the previous
        # plan may be superseded by a later correction; issued rows may not.
        self._guard_issued_history(previous, state, affected)

        state["version"] = correction_id
        self._write_json(self.state_path, state)
        verify_started = time.perf_counter()
        snapshot = self._write_snapshot(
            index, state, f"correction-{correction_id}", sorted(affected)
        )
        deliveries = self._write_deliveries(state, snapshot["id"], sorted(affected))
        issue_seconds = time.perf_counter() - verify_started
        record = {
            "id": correction_id,
            "operations": operations,
            "affected": sorted(affected),
            "snapshot": snapshot["id"],
            "state_sha256": snapshot["sha256"],
            "created_at": snapshot["created_at"],
            "deliveries": deliveries,
        }
        self._write_json(
            self.corrections_dir / f"{correction_id:06d}.json",
            record,
        )
        index["next_correction"] = max(index["next_correction"], correction_id + 1)
        index["next_snapshot"] = max(
            index["next_snapshot"], int(snapshot["id"].split("-")[-1]) + 1
        )
        index["current_version"] = correction_id
        index["versions"].append(
            {
                "version": correction_id,
                "snapshot": snapshot["id"],
                "snapshot_sha256": snapshot["sha256"],
                "correction": correction_id,
                "state_sha256": snapshot["sha256"],
                "deliveries": deliveries,
                "created_at": snapshot["created_at"],
            }
        )
        self._write_index(index)
        from edtf.catalog.verify import verify_plans

        verification = verify_plans(catalog, self._verifier, sorted(affected))
        verification_seconds = (
            float(verification.get("stats", {}).get("seconds", 0.0)) + issue_seconds
        )
        self._verification_totals.append(
            {
                "version": correction_id,
                "seconds": verification_seconds,
            }
        )
        return {
            "version": correction_id,
            "correction": correction_id,
            "snapshot": snapshot["id"],
            "affected": sorted(affected),
            "plans": plans,
            "verification": {
                "ok": verification["ok"],
                "complete": verification["complete"],
                "stats": verification["stats"],
                "seconds": verification_seconds,
            },
        }

    # -- verification --------------------------------------------------------

    def read_output(
        self,
        version: int | None = None,
        recipient_ids: list[str] | None = None,
        legacy: bool = True,
    ) -> dict:
        """Re-read issued rows through the legacy catalog reader entry point."""

        from edtf.catalog.output import read_delivery

        return read_delivery(
            self, version=version, recipient_ids=recipient_ids, legacy=legacy
        )

    # -- internals -----------------------------------------------------------

    def _apply_operation(self, state: dict, operation: dict) -> set[str]:
        op = operation.get("op")
        if op in {"add_signature", "upsert_signature"}:
            signature = dict(operation.get("signature") or {})
            if not signature.get("id"):
                raise ValueError("add_signature needs an signature.id")
            signatures = state.setdefault("signatures", [])
            for existing in signatures:
                if existing.get("id") == signature["id"]:
                    if op == "add_signature":
                        raise ValueError(f"signature already exists: {signature['id']}")
                    existing.clear()
                    existing.update(signature)
                    return set()
            signatures.append(signature)
            return set()

        if op in {"add_label", "upsert_label"}:
            label = dict(operation.get("label") or {})
            if not label.get("id"):
                raise ValueError("add_label needs a label.id")
            labels = state.setdefault("labels", [])
            for existing in labels:
                if existing.get("id") == label["id"]:
                    if op == "add_label":
                        raise ValueError(f"label already exists: {label['id']}")
                    existing.clear()
                    existing.update(label)
                    return set(label.get("approvals") or {})
            labels.append(label)
            return set(label.get("approvals") or {})

        if op == "revoke_label":
            label_id = operation.get("label")
            if not label_id:
                raise ValueError("revoke_label needs a label")
            labels = state.setdefault("labels", [])
            for label in labels:
                if label.get("id") != label_id:
                    continue
                recipients = operation.get("recipients", operation.get("for"))
                if recipients:
                    revoked_for = set(label.get("revoked_for", []))
                    revoked_for.update(str(value) for value in recipients)
                    label["revoked_for"] = sorted(revoked_for)
                    return set(revoked_for)
                label["revoked"] = True
                return set(label.get("approvals") or {})
            raise ValueError(f"unknown label: {label_id}")

        if op == "set_retained":
            recipient_id = operation.get("recipient")
            if not recipient_id:
                raise ValueError("set_retained needs a recipient")
            recipients = state.setdefault("recipients", [])
            for recipient in recipients:
                if recipient.get("id") != recipient_id:
                    continue
                retained = operation.get("retained", operation.get("rows", []))
                recipient["retained"] = retained
                return {recipient_id}
            raise ValueError(f"unknown recipient: {recipient_id}")

        if op in {"set_scope", "set_targets"}:
            recipient_id = operation.get("recipient")
            if not recipient_id:
                raise ValueError(f"{op} needs a recipient")
            recipients = state.setdefault("recipients", [])
            for recipient in recipients:
                if recipient.get("id") != recipient_id:
                    continue
                if op == "set_scope":
                    recipient["scope"] = operation.get("scope")
                    recipient.pop("targets", None)
                else:
                    recipient["targets"] = operation.get("targets")
                return {recipient_id}
            raise ValueError(f"unknown recipient: {recipient_id}")

        if op == "replace_state":
            replacement = operation.get("catalog") or operation.get("state")
            if not isinstance(replacement, dict):
                raise ValueError("replace_state needs a catalog object")
            affected = {
                str(item.get("id"))
                for item in state.get("recipients", [])
                if isinstance(item, dict) and item.get("id") is not None
            }
            state.clear()
            state.update(copy.deepcopy(replacement))
            return affected

        if op == "set_metadata":
            state.setdefault("metadata", {}).update(operation.get("metadata") or {})
            return set()

        raise ValueError(f"unsupported correction operation: {op!r}")

    def _guard_issued_history(
        self, previous: dict, state: dict, affected: set[str]
    ) -> None:
        previous_recipients = {
            recipient.get("id"): recipient
            for recipient in previous.get("recipients", [])
        }
        for recipient in state.get("recipients", []):
            recipient_id = recipient.get("id")
            if recipient_id not in affected:
                continue
            before = {
                row.get("row_id", row.get("id")): row
                for row in (previous_recipients.get(recipient_id) or {}).get(
                    "retained", []
                )
                if not row.get("retired")
            }
            after = {
                row.get("row_id", row.get("id")): row
                for row in recipient.get("retained", [])
                if not row.get("retired")
            }
            for row_id, row in before.items():
                if row_id not in after:
                    raise CatalogConflict(
                        f"recipient {recipient_id}: issued row {row_id} would be dropped"
                    )
                if after[row_id] != row:
                    raise CatalogConflict(
                        f"recipient {recipient_id}: issued row {row_id} would be modified"
                    )

    def _version_entry(self, version: int) -> dict:
        for entry in self.read_index()["versions"]:
            if entry["version"] == version:
                return entry
        raise KeyError(f"unknown version: {version}")

    def _snapshot_path(self, snapshot_id: str) -> Path:
        return self.snapshots_dir / f"{snapshot_id}.json"

    def _read_snapshot(self, snapshot_id: str) -> dict:
        payload = self._read_json(self._snapshot_path(snapshot_id))
        return payload.get("state", payload)

    def _write_snapshot(
        self, index: dict, state: dict, reason: str, affected: list[str] | None = None
    ) -> dict:
        snapshot_id = f"snapshot-{index['next_snapshot']:06d}"
        payload = {
            "id": snapshot_id,
            "reason": reason,
            "created_at": self._next_time(index),
            "affected": affected or [],
            "state": state,
        }
        path = self._snapshot_path(snapshot_id)
        self._write_json(path, payload)
        return {
            "id": snapshot_id,
            "sha256": self._file_sha256(path),
            "created_at": payload["created_at"],
        }

    def _write_deliveries(
        self, state: dict, snapshot_id: str, recipients: list[str]
    ) -> dict:
        catalog = Catalog.from_json(state)
        delivery_records = {}
        coverage_cache: dict = {}
        for recipient_id in recipients:
            plan = plan_recipient(catalog, recipient_id, coverage_cache).to_json()
            delivery_id = f"{snapshot_id}-{recipient_id}"
            record = {
                "delivery": delivery_id,
                "version": catalog.version,
                "recipient": recipient_id,
                "plan": plan,
                "rows": plan["rows"],
                "plan_sha256": _digest(plan),
            }
            self._write_json(self.deliveries_dir / f"{delivery_id}.json", record)
            delivery_records[recipient_id] = delivery_id
        return delivery_records

    def read_delivery(self, delivery_id: str) -> dict:
        return self._read_json(self.deliveries_dir / f"{delivery_id}.json")

    def _next_time(self, index: dict) -> str:
        # A monotonic timestamp keeps snapshots ordered even when tests run fast.
        last = index["versions"][-1]["created_at"] if index.get("versions") else ""
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if now <= last:
            now = last
        return now

    def _write_index(self, value: dict) -> None:
        self._write_json(self.index_path, value)

    @staticmethod
    def _read_json(path: Path) -> Any:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    @staticmethod
    def _write_json(path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
