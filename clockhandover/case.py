"""Signed-product case state machine: produce, sign, reopen, re-sign."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .model import now_iso, read_json, write_json
from .transfer import seal_manifest


class CaseStore:
    """Persists the open/signed lifecycle of one output directory."""

    def __init__(self, out_dir: str | Path, case_id: str = "clock-handover-case"):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.out_dir / "case-state.json"
        self.case_id = case_id

    def load(self) -> dict[str, Any]:
        if self.state_path.exists():
            return read_json(self.state_path)
        state = {
            "schema": "gsb1109-case-state/v1",
            "case_id": self.case_id,
            "state": "open",
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "events": [],
            "products": [],
        }
        self._save(state)
        return state

    def _save(self, state: dict[str, Any]) -> None:
        state["updated_at"] = now_iso()
        write_json(self.state_path, state)

    def record_event(self, event_type: str, **data: Any) -> dict[str, Any]:
        state = self.load()
        event = {
            "seq": len(state["events"]) + 1,
            "at": now_iso(),
            "type": event_type,
            **data,
        }
        state["events"].append(event)
        self._save(state)
        return event

    def register_produced(self, manifest_path: str | Path) -> dict[str, Any]:
        manifest_path = Path(manifest_path)
        manifest = read_json(manifest_path)
        state = self.load()
        product_id = f"P{len(state['products']) + 1}"
        manifest["product_id"] = product_id
        write_json(manifest_path, manifest)
        product = {
            "product_id": product_id,
            "manifest": manifest_path.name,
            "dtb": manifest["output_dtb"]["path"],
            "dtb_sha256": manifest["output_dtb"]["sha256"],
            "status": "produced",
            "produced_at": now_iso(),
            "seal": None,
        }
        state["products"].append(product)
        state["state"] = "open"
        self._save(state)
        self.record_event(
            "product_produced",
            product_id=product_id,
            dtb_sha256=product["dtb_sha256"],
        )
        return product

    def sign(self, signer: str = "clock-approval-board") -> dict[str, Any]:
        state = self.load()
        if not state["products"]:
            raise RuntimeError("cannot sign: no produced product in this case")
        product = state["products"][-1]
        manifest_path = self.out_dir / product["manifest"]
        sealed = seal_manifest(manifest_path, signer=signer)
        archive_dir = self.out_dir / "products" / product["product_id"]
        archive_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(manifest_path, archive_dir / "manifest.json")
        shutil.copy2(self.out_dir / product["dtb"], archive_dir / product["dtb"])
        product["status"] = "signed"
        product["signed_at"] = sealed["seal"]["signed_at"]
        product["signer"] = signer
        product["seal"] = sealed["seal"]
        state["state"] = "signed"
        self._save(state)
        self.record_event(
            "product_signed",
            product_id=product["product_id"],
            signer=signer,
            seal_digest=sealed["seal"]["digest"],
        )
        return product

    def reopen(self, reason: str, actor: str = "reviewer") -> dict[str, Any]:
        state = self.load()
        previous_state = state["state"]
        state["state"] = "open"
        self._save(state)
        return self.record_event(
            "product_reopened",
            actor=actor,
            reason=reason,
            previous_state=previous_state,
        )
