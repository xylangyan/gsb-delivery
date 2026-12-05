"""Tests for the replenishment batch subsystem and the file/dump type fix.

The GSB1109-PERSONAL-60060 scenario is exercised with an in-process HTTP
double (``httpx2.MockTransport``) that scripts two libraries (A and B), each
with item K and licensed name ``field.pdf``:

* A serves a PDF and lands as ``A/K/field.pdf``;
* B serves an ``text/html`` snapshot whose response is identified first and
  whose body is paused while A is submitted, then resumes and lands as
  ``B/K/field.zip``;
* a lost A receipt is re-claimed in a fresh runner instance and reused only
  after library/item/version/content verification;
* an A version-2 order approving only the ordinary name conflicts and never
  overwrites the version-1 entity;
* a B attempt is disconnected before commit; its re-claim then serves the same
  approved version as an ordinary file and must land as ``B/K/field.pdf``
  without reusing the snapshot marker or A's file.

A real loopback-server twin of the narrative lives in
``test_replenish_loopback_server.py`` and skips when this sandbox forbids
binding a socket.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx2
import pytest

from pyzotero import Zotero
from pyzotero.replenish import (
    COMMITTED_STATUSES,
    STATUS_CONFLICT,
    STATUS_FAILED,
    STATUS_LANDED,
    STATUS_LANDED_BACKUP,
    STATUS_REUSED,
    BatchReceipt,
    ReceiptEntry,
    ReceiptStore,
    ReplenishConflictError,
    ReplenishOrder,
    ReplenishmentRunner,
    classify_attachment_response,
    conventional_filename,
    verify_receipt,
)

from .mock_client import MockClient

A_V1_BODY = b"GSB60060 library A item K approved version 1 PDF body\n" + b"A" * 96
A_V2_BODY = b"GSB60060 library A item K approved version 2 NEW PDF body\n" + b"V" * 96
B_SNAP_BODY = (
    b"<!doctype html><html><body>GSB60060 library B item K snapshot version 7"
    b"</body></html>" + b"S" * 96
)
B_REGULAR_BODY = b"GSB60060 library B item K version 7 ordinary file body\n" + b"R" * 96
OLD_ENTRY_BODY = b"GSB60060 ordinary file()/dump() entry body\n" + b"O" * 32


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def all_files(root: Path) -> list[str]:
    return sorted(
        str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()
    )


def assert_no_temp_files(root: Path) -> None:
    leftovers = [
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file()
        and (
            path.name.endswith(".tmp")
            or (path.name.startswith(".") and path.name != ".")
        )
    ]
    assert leftovers == [], f"temporary/partial files visible: {leftovers}"


@dataclass
class TransportScript:
    """One scripted response for the transport double."""

    content_type: str
    body: bytes
    mode: str = "full"  # "full" | "pause" | "drop"
    headers_sent: threading.Event = field(default_factory=threading.Event)
    release_body: threading.Event = field(default_factory=threading.Event)


class TransportDouble:
    """Scripted HTTP double driven through ``httpx2.MockTransport``."""

    def __init__(self) -> None:
        self.queues: dict[tuple[str, str], list[TransportScript]] = {}
        self.requests: list[dict[str, str]] = []
        self._lock = threading.Lock()
        self.transport = httpx2.MockTransport(self.handle)

    def enqueue(self, library: str, item: str, script: TransportScript) -> None:
        self.queues.setdefault((library, item), []).append(script)

    def _next_script(self, library: str, item: str) -> TransportScript | None:
        with self._lock:
            queue = self.queues.get((library, item))
            return queue.pop(0) if queue else None

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        parts = [part for part in urlparse(str(request.url)).path.split("/") if part]
        if (
            len(parts) != 5
            or parts[0] != "users"
            or parts[2] != "items"
            or parts[4] != "file"
        ):
            return httpx2.Response(404, content=b"not found")
        library, item = parts[1], parts[3]
        with self._lock:
            self.requests.append({"library": library, "item": item})
        script = self._next_script(library, item)
        if script is None:
            return httpx2.Response(404, content=b"no script queued")

        # The response headers (and therefore the type) are now identified.
        script.headers_sent.set()
        if script.mode == "pause":
            if not script.release_body.wait(15):
                raise RuntimeError("pause gate was never released")
        if script.mode == "drop":
            # The connection is lost before the body is committed.
            raise httpx2.RemoteProtocolError(
                "simulated disconnect before complete body"
            )
        return httpx2.Response(
            200,
            headers={"Content-Type": script.content_type},
            content=script.body,
        )

    def zot_client(self, library: str) -> Zotero:
        http_client = httpx2.Client(
            transport=self.transport,
            trust_env=False,
            follow_redirects=True,
            timeout=10,
        )
        zot = Zotero(library, "user", client=http_client)
        # The MockTransport ignores the host; the path layout still carries
        # the library number the batch receipt records.
        zot.endpoint = "http://double.local"
        return zot


# ---------------------------------------------------------------------------
# Library-level regression: file()/dump() must not share a type marker.
# ---------------------------------------------------------------------------


class TestDumpTypeFix:
    def test_snapshot_marker_from_file_does_not_rename_later_pdf_dump(
        self, tmp_path: Path
    ) -> None:
        mock = MockClient()
        zot = Zotero("SHARED", "user", client=mock.client)
        url = "https://api.zotero.org/users/SHARED/items/K/file"
        mock.register(
            "GET", url, body=b"<html>snapshot body</html>", content_type="text/html"
        )
        assert zot.file("K") == b"<html>snapshot body</html>"
        assert zot.snapshot is True
        assert zot.response_kind() == "snapshot"

        mock.routes.clear()
        mock.requests.clear()
        mock.register("GET", url, body=A_V1_BODY, content_type="application/pdf")
        target = tmp_path / "pdfout"
        returned = zot.dump("K", filename="field.pdf", path=str(target))

        assert returned == str(target / "field.pdf")
        assert (target / "field.pdf").read_bytes() == A_V1_BODY
        assert not (target / "field.zip").exists()
        assert not (target / "field.pdf.zip").exists()
        # The current PDF response refreshed the shared marker.
        assert zot.snapshot is False
        assert zot.response_kind() == "pdf"

    def test_snapshot_dump_uses_conventional_zip_name(self, tmp_path: Path) -> None:
        mock = MockClient()
        zot = Zotero("B", "user", client=mock.client)
        mock.register(
            "GET",
            "https://api.zotero.org/users/B/items/K/file",
            body=B_SNAP_BODY,
            content_type="text/html",
        )
        returned = zot.dump("K", filename="field.pdf", path=str(tmp_path))
        assert returned == str(tmp_path / "field.zip")
        assert (tmp_path / "field.zip").read_bytes() == B_SNAP_BODY
        assert not (tmp_path / "field.pdf").exists()
        assert not (tmp_path / "field.pdf.zip").exists()

    def test_dump_without_filename_reads_item_metadata_and_returns_path(
        self, tmp_path: Path
    ) -> None:
        mock = MockClient()
        zot = Zotero("A", "user", client=mock.client)
        mock.register(
            "GET",
            "https://api.zotero.org/users/A/items/K",
            body='{"data": {"filename": "stored-name.pdf"}}',
            content_type="application/json",
        )
        mock.register(
            "GET",
            "https://api.zotero.org/users/A/items/K/file",
            body=A_V1_BODY,
            content_type="application/pdf",
        )
        returned = zot.dump("K", path=str(tmp_path))
        assert returned == str(tmp_path / "stored-name.pdf")
        assert (tmp_path / "stored-name.pdf").read_bytes() == A_V1_BODY

    def test_ordinary_file_call_still_returns_raw_bytes(self) -> None:
        mock = MockClient()
        zot = Zotero("A", "user", client=mock.client)
        mock.register(
            "GET",
            "https://api.zotero.org/users/A/items/K/file",
            body=A_V1_BODY,
            content_type="application/pdf",
        )
        assert zot.file("K") == A_V1_BODY


class TestClassification:
    def test_classify_from_this_response_only(self) -> None:
        class Headers:
            def __init__(self, value: str) -> None:
                self._value = value

            def get(self, key: str, default: str | None = None) -> str | None:
                return self._value if key.lower() == "content-type" else default

        class Response:
            def __init__(self, content_type: str) -> None:
                self.headers = Headers(content_type)

        assert classify_attachment_response(Response("text/html; charset=utf-8")) == (
            "snapshot",
            "text/html",
        )
        assert classify_attachment_response(Response("application/pdf")) == (
            "pdf",
            "application/pdf",
        )
        assert classify_attachment_response(Response("application/octet-stream")) == (
            "file",
            "application/octet-stream",
        )
        assert conventional_filename("field.pdf", "snapshot") == "field.zip"
        assert conventional_filename("field.pdf", "pdf") == "field.pdf"
        assert conventional_filename("field.zip", "snapshot") == "field.zip"
        assert conventional_filename("bare-name", "snapshot") == "bare-name.zip"


# ---------------------------------------------------------------------------
# Batch rules in isolation.
# ---------------------------------------------------------------------------


@pytest.fixture
def double() -> TransportDouble:
    return TransportDouble()


def make_runner(
    tmp_path: Path, double: TransportDouble, batch_id: str = "unit-batch"
) -> ReplenishmentRunner:
    return ReplenishmentRunner(
        tmp_path / "batch",
        clients={"A": double.zot_client("A"), "B": double.zot_client("B")},
        batch_id=batch_id,
    )


def test_claim_lands_then_same_version_reclaim_reuses(
    tmp_path: Path, double: TransportDouble
) -> None:
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))
    runner = make_runner(tmp_path, double)
    order = ReplenishOrder("A", "K", 1, "field.pdf")

    first = runner.claim(order)
    assert first.status == STATUS_LANDED
    assert first.filename == "field.pdf"
    assert first.sha256 == sha256(A_V1_BODY)
    assert (runner.root / "A" / "K" / "field.pdf").read_bytes() == A_V1_BODY

    second = runner.claim(order)
    assert second.status == STATUS_REUSED
    assert second.reused_receipt_id == first.receipt_id
    assert len(double.requests) == 2
    assert (runner.root / "A" / "K" / "field.pdf").read_bytes() == A_V1_BODY

    checks = verify_receipt(runner.root)
    assert all(check.ok for check in checks), [c.problems for c in checks]


def test_new_version_without_backup_conflicts_and_keeps_old_entity(
    tmp_path: Path, double: TransportDouble
) -> None:
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))
    double.enqueue("A", "K", TransportScript("application/pdf", A_V2_BODY))
    runner = make_runner(tmp_path, double)
    v1 = ReplenishOrder("A", "K", 1, "field.pdf")
    v2 = ReplenishOrder("A", "K", 2, "field.pdf")

    runner.claim(v1)
    with pytest.raises(ReplenishConflictError) as raised:
        runner.claim(v2)
    assert raised.value.reason == "version_mismatch"
    assert raised.value.target == runner.root / "A" / "K" / "field.pdf"

    # The old version-1 entity is untouched.
    assert (runner.root / "A" / "K" / "field.pdf").read_bytes() == A_V1_BODY
    assert not (runner.root / "A" / "K" / "field-v2.pdf").exists()
    assert_no_temp_files(runner.root)

    journal = ReceiptStore(runner.root).journal_entries()
    conflict = [e for e in journal if e.status == STATUS_CONFLICT]
    assert len(conflict) == 1
    assert conflict[0].version == 2
    assert conflict[0].reason == "version_mismatch"


def test_new_version_uses_permitted_backup_name(
    tmp_path: Path, double: TransportDouble
) -> None:
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))
    double.enqueue("A", "K", TransportScript("application/pdf", A_V2_BODY))
    runner = make_runner(tmp_path, double)
    runner.claim(ReplenishOrder("A", "K", 1, "field.pdf"))
    v2 = ReplenishOrder("A", "K", 2, "field.pdf", backup_filename="field-v2.pdf")

    entry = runner.claim(v2)
    assert entry.status == STATUS_LANDED_BACKUP
    assert entry.filename == "field-v2.pdf"
    assert (runner.root / "A" / "K" / "field.pdf").read_bytes() == A_V1_BODY
    assert (runner.root / "A" / "K" / "field-v2.pdf").read_bytes() == A_V2_BODY
    assert verify_receipt(runner.root) and all(
        check.ok for check in verify_receipt(runner.root)
    )


def test_untracked_same_name_file_is_not_adopted_without_backup(
    tmp_path: Path, double: TransportDouble
) -> None:
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))
    runner = make_runner(tmp_path, double)
    target_dir = runner.root / "A" / "K"
    target_dir.mkdir(parents=True)
    foreign_bytes = b"some other library's ordinary file\n"
    (target_dir / "field.pdf").write_bytes(foreign_bytes)

    with pytest.raises(ReplenishConflictError) as raised:
        runner.claim(ReplenishOrder("A", "K", 1, "field.pdf"))
    assert raised.value.reason == "untracked_name"
    # The foreign same-name file is preserved, never overwritten.
    assert (target_dir / "field.pdf").read_bytes() == foreign_bytes
    assert_no_temp_files(runner.root)


def test_reclaim_can_be_disapproved(tmp_path: Path, double: TransportDouble) -> None:
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))
    runner = make_runner(tmp_path, double)
    order = ReplenishOrder("A", "K", 1, "field.pdf", reclaim_allowed=False)
    runner.claim(order)
    with pytest.raises(ReplenishConflictError) as raised:
        runner.claim(order)
    assert raised.value.reason == "reclaim_not_approved"
    # The refused re-claim must not even issue another download.
    assert len(double.requests) == 1


def test_verify_receipt_detects_tampered_body(
    tmp_path: Path, double: TransportDouble
) -> None:
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))
    runner = make_runner(tmp_path, double)
    runner.claim(ReplenishOrder("A", "K", 1, "field.pdf"))
    target = runner.root / "A" / "K" / "field.pdf"
    target.write_bytes(target.read_bytes() + b"tampered")

    checks = verify_receipt(runner.root)
    assert len(checks) == 1
    assert checks[0].ok is False
    assert any("sha256 mismatch" in problem for problem in checks[0].problems)


def test_batch_run_collects_failures_and_continues(
    tmp_path: Path, double: TransportDouble
) -> None:
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))
    double.enqueue("B", "K", TransportScript("text/html", B_SNAP_BODY, mode="drop"))
    double.enqueue("B", "K", TransportScript("application/pdf", B_REGULAR_BODY))
    runner = make_runner(tmp_path, double, batch_id="run-batch")
    receipt = runner.run(
        [
            ReplenishOrder("A", "K", 1, "field.pdf"),
            ReplenishOrder("B", "K", 7, "field.pdf"),
            ReplenishOrder("B", "K", 7, "field.pdf"),
        ]
    )
    statuses = [entry.status for entry in receipt.entries]
    assert STATUS_LANDED in statuses
    assert STATUS_FAILED in statuses
    assert STATUS_LANDED in statuses  # the B re-claim after the drop lands
    # The final B ordinary file is present and correct.
    assert (runner.root / "B" / "K" / "field.pdf").read_bytes() == B_REGULAR_BODY


# ---------------------------------------------------------------------------
# The full GSB1109-PERSONAL-60060 narrative against the transport double.
# ---------------------------------------------------------------------------


def test_gsb60060_interleaved_batch_scenario(tmp_path: Path) -> None:
    double = TransportDouble()
    zot_a = double.zot_client("A")
    zot_b = double.zot_client("B")
    root = tmp_path / "replenish"
    batch_id = "gsb1109-personal-60060"
    runner = ReplenishmentRunner(
        root, clients={"A": zot_a, "B": zot_b}, batch_id=batch_id
    )

    order_a_v1 = ReplenishOrder("A", "K", 1, "field.pdf")
    order_b_v7 = ReplenishOrder("B", "K", 7, "field.pdf")
    order_a_v2 = ReplenishOrder("A", "K", 2, "field.pdf")

    # Script order per library mirrors the narrative.
    b_pause = TransportScript("text/html", B_SNAP_BODY, mode="pause")
    double.enqueue("B", "K", b_pause)  # 1: identify snapshot, pause body
    double.enqueue(
        "B", "K", TransportScript("text/html", B_SNAP_BODY, mode="drop")
    )  # 4a
    double.enqueue("B", "K", TransportScript("application/pdf", B_REGULAR_BODY))  # 4b
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))  # A submit
    double.enqueue("A", "K", TransportScript("application/pdf", A_V1_BODY))  # A reclaim
    double.enqueue(
        "A", "K", TransportScript("application/pdf", A_V2_BODY)
    )  # A new version
    double.enqueue(
        "A", "K", TransportScript("application/pdf", OLD_ENTRY_BODY)
    )  # old entry

    # --- B starts first: response type identified, body held open. --------
    b_outcome: dict[str, object] = {}

    def claim_b_first() -> None:
        try:
            b_outcome["entry"] = runner.claim(order_b_v7)
        except BaseException as exc:  # captured for the main thread
            b_outcome["error"] = exc

    b_thread = threading.Thread(target=claim_b_first, name="B-first-claim", daemon=True)
    b_thread.start()
    assert b_pause.headers_sent.wait(10), "B response headers were never identified"
    assert b_thread.is_alive(), "B claim should still be paused on its body"

    # While B is paused only the (empty) batch receipt snapshot is visible.
    assert all_files(root) == [f"receipts/batches/{batch_id}.json"]
    assert_no_temp_files(root)
    assert not (root / "B" / "K" / "field.zip").exists()

    # --- A submits while B is paused and completes as the PDF. ------------
    a_first = runner.claim(order_a_v1)
    assert a_first.status == STATUS_LANDED
    assert a_first.kind == "pdf"
    assert a_first.filename == "field.pdf"
    a_path = root / "A" / "K" / "field.pdf"
    assert a_path.read_bytes() == A_V1_BODY
    assert a_first.sha256 == sha256(A_V1_BODY)
    assert_no_temp_files(root)

    # --- A receipt is lost by the caller: a fresh runner (new invocation,
    # same root and batch id) re-claims the same approved version. --------
    runner_new = ReplenishmentRunner(
        root, clients={"A": zot_a, "B": zot_b}, batch_id=batch_id
    )
    a_reclaim = runner_new.claim(order_a_v1)
    assert a_reclaim.status == STATUS_REUSED
    assert a_reclaim.reused_receipt_id == a_first.receipt_id
    assert a_path.read_bytes() == A_V1_BODY

    # --- A's new version approves only the ordinary name: conflict. -------
    with pytest.raises(ReplenishConflictError) as conflict_info:
        runner_new.claim(order_a_v2)
    assert conflict_info.value.reason == "version_mismatch"
    assert a_path.read_bytes() == A_V1_BODY  # old entity cannot be overwritten
    assert_no_temp_files(root)

    # --- B resumes and lands at the conventional snapshot location. -------
    b_pause.release_body.set()
    b_thread.join(15)
    assert not b_thread.is_alive(), "B pause worker did not finish"
    assert "error" not in b_outcome, f"B first claim failed: {b_outcome.get('error')!r}"
    b_first_entry: ReceiptEntry = b_outcome["entry"]  # type: ignore[assignment]
    assert b_first_entry.status == STATUS_LANDED
    assert b_first_entry.kind == "snapshot"
    assert b_first_entry.filename == "field.zip"
    b_zip_path = root / "B" / "K" / "field.zip"
    assert b_zip_path.read_bytes() == B_SNAP_BODY
    assert b_first_entry.sha256 == sha256(B_SNAP_BODY)
    assert not (root / "B" / "K" / "field.pdf").exists()

    # --- Separate B attempt: disconnect before commit. --------------------
    with pytest.raises(httpx2.RemoteProtocolError):
        runner.claim(order_b_v7)
    # The earlier complete B snapshot remains visible and intact.
    assert b_zip_path.read_bytes() == B_SNAP_BODY
    assert_no_temp_files(root)

    # --- B re-claim: same approved version now comes back as a regular
    # file. The stale snapshot marker must not rename it; A's same-named
    # ordinary file must not be mistaken for B. ---------------------------
    b_regular_entry = runner.claim(order_b_v7)
    assert b_regular_entry.status == STATUS_LANDED
    assert b_regular_entry.kind == "pdf"
    assert b_regular_entry.filename == "field.pdf"
    b_pdf_path = root / "B" / "K" / "field.pdf"
    assert b_pdf_path.read_bytes() == B_REGULAR_BODY
    assert b_pdf_path.read_bytes() != a_path.read_bytes()
    assert b_regular_entry.library == "B"
    assert b_regular_entry.item_key == "K"
    assert b_regular_entry.version == 7
    assert b_regular_entry.sha256 == sha256(B_REGULAR_BODY)

    # --- The ordinary file/dump entry points still work on the double. ----
    old_path = zot_a.dump("K", filename="old-entry.pdf", path=str(tmp_path / "olddump"))
    assert Path(old_path).read_bytes() == OLD_ENTRY_BODY
    assert Path(old_path).name == "old-entry.pdf"

    # --- Re-check every finished artifact against the receipt. ------------
    checks = verify_receipt(root)
    assert checks, "expected committed receipt entries"
    for check in checks:
        assert check.ok, f"{check.entry.relative_path}: {check.problems}"

    journal = ReceiptStore(root).journal_entries()
    expected_artifacts = {
        "A/K/field.pdf": ("A", "K", 1, "pdf", A_V1_BODY),
        "B/K/field.zip": ("B", "K", 7, "snapshot", B_SNAP_BODY),
        "B/K/field.pdf": ("B", "K", 7, "pdf", B_REGULAR_BODY),
    }
    for relative, (library, item, version, kind, body) in expected_artifacts.items():
        artifact = root / relative
        assert artifact.is_file(), relative
        assert artifact.read_bytes() == body, f"body mismatch for {relative}"
        committed = [
            entry
            for entry in journal
            if entry.relative_path == relative and entry.status in COMMITTED_STATUSES
        ]
        assert committed, f"no receipt for {relative}"
        for entry in committed:
            assert (entry.library, entry.item_key, entry.version, entry.kind) == (
                library,
                item,
                version,
                kind,
            )
            assert entry.sha256 == sha256(body)

    statuses = [entry.status for entry in journal]
    assert STATUS_REUSED in statuses
    assert STATUS_CONFLICT in statuses
    assert STATUS_FAILED in statuses

    # The batch receipt JSON on disk is a parseable, reviewable document.
    batch_receipt = ReceiptStore(root).load_batch(batch_id)
    assert isinstance(batch_receipt, BatchReceipt)
    receipt_path = root / "receipts" / "batches" / f"{batch_id}.json"
    on_disk = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert on_disk["batch_id"] == batch_id
    assert len(on_disk["entries"]) == len(journal)
    assert_no_temp_files(root)
