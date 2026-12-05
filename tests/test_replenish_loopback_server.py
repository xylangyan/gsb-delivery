"""Real loopback HTTP double for the GSB1109-PERSONAL-60060 scenario.

Unlike ``test_replenish_batch.py`` (which uses an in-process MockTransport),
this module boots a genuine ``http.server.ThreadingHTTPServer`` on
``127.0.0.1`` so that response-header identification, body pausing and
mid-body connection drops are real socket behaviour.

Where the execution sandbox forbids binding a listening socket (as in the
agent workspace), the whole module skips; the MockTransport scenario in
``test_replenish_batch.py`` exercises the same orchestration and rules.
"""

from __future__ import annotations

import hashlib
import re
import socket
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx2
import pytest

from pyzotero import Zotero
from pyzotero.replenish import (
    COMMITTED_STATUSES,
    STATUS_CONFLICT,
    STATUS_FAILED,
    STATUS_LANDED,
    STATUS_REUSED,
    ReceiptStore,
    ReplenishConflictError,
    ReplenishOrder,
    ReplenishmentRunner,
    verify_receipt,
)

A_V1_BODY = b"GSB60060 loopback A K v1 PDF\n" + b"A" * 64
A_V2_BODY = b"GSB60060 loopback A K v2 NEW PDF\n" + b"V" * 64
B_SNAP_BODY = b"<html>GSB60060 loopback B K v7 snapshot</html>" + b"S" * 64
B_REGULAR_BODY = b"GSB60060 loopback B K v7 regular file\n" + b"R" * 64


def _loopback_bind_available() -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return True
    except OSError:
        return False
    finally:
        probe.close()


pytestmark = pytest.mark.skipif(
    not _loopback_bind_available(),
    reason="binding a loopback HTTP server is blocked in this environment",
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class WireScript:
    content_type: str
    body: bytes
    mode: str = "full"  # full | pause | drop
    headers_sent: threading.Event = field(default_factory=threading.Event)
    release_body: threading.Event = field(default_factory=threading.Event)


class LoopbackDouble:
    """Scripted localhost HTTP server emulating libraries A and B."""

    def __init__(self) -> None:
        self.queues: dict[tuple[str, str], list[WireScript]] = {}
        self.requests: list[tuple[str, str]] = []
        self._requests_lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, name="loopback-double", daemon=True
        )
        _Handler.double = self

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def enqueue(self, library: str, item: str, script: WireScript) -> None:
        self.queues.setdefault((library, item), []).append(script)

    def next_script(self, library: str, item: str) -> WireScript | None:
        queue = self.queues.get((library, item))
        return queue.pop(0) if queue else None

    def record_request(self, library: str, item: str) -> None:
        with self._requests_lock:
            self.requests.append((library, item))


class _Handler(BaseHTTPRequestHandler):
    double: LoopbackDouble | None = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:  # silence test server logs
        return None

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        match = re.fullmatch(r"/users/([^/]+)/items/([^/]+)/file", parsed.path)
        if match is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        library = unquote(match.group(1))
        item = unquote(match.group(2))
        assert self.double is not None
        self.double.record_request(library, item)
        script = self.double.next_script(library, item)
        if script is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", script.content_type)
        self.send_header("Content-Length", str(len(script.body)))
        self.end_headers()
        self.wfile.flush()
        script.headers_sent.set()

        if script.mode == "pause":
            if not script.release_body.wait(15):
                raise RuntimeError("pause gate not released")
        if script.mode == "drop":
            try:
                self.wfile.write(script.body[: max(1, len(script.body) // 2)])
                self.wfile.flush()
            except OSError:
                pass
            self.close_connection = True
            return

        self.wfile.write(script.body)
        self.wfile.flush()


def make_zot(double: LoopbackDouble, library: str) -> Zotero:
    http_client = httpx2.Client(trust_env=False, follow_redirects=True, timeout=10)
    zot = Zotero(library, "user", client=http_client)
    zot.endpoint = double.base_url
    return zot


def test_loopback_gsb60060_scenario(tmp_path: Path) -> None:
    double = LoopbackDouble()
    double.start()
    try:
        zot_a = make_zot(double, "A")
        zot_b = make_zot(double, "B")
        root = tmp_path / "loopback-batch"
        batch_id = "loopback-60060"
        runner = ReplenishmentRunner(
            root, clients={"A": zot_a, "B": zot_b}, batch_id=batch_id
        )

        order_a1 = ReplenishOrder("A", "K", 1, "field.pdf")
        order_b7 = ReplenishOrder("B", "K", 7, "field.pdf")
        order_a2 = ReplenishOrder("A", "K", 2, "field.pdf")

        b_pause = WireScript("text/html", B_SNAP_BODY, mode="pause")
        double.enqueue("B", "K", b_pause)
        double.enqueue("B", "K", WireScript("text/html", B_SNAP_BODY, mode="drop"))
        double.enqueue("B", "K", WireScript("application/pdf", B_REGULAR_BODY))
        double.enqueue("A", "K", WireScript("application/pdf", A_V1_BODY))
        double.enqueue("A", "K", WireScript("application/pdf", A_V1_BODY))
        double.enqueue("A", "K", WireScript("application/pdf", A_V2_BODY))

        b_holder: dict[str, object] = {}

        def claim_b() -> None:
            try:
                b_holder["entry"] = runner.claim(order_b7)
            except BaseException as exc:
                b_holder["error"] = exc

        b_thread = threading.Thread(target=claim_b, daemon=True)
        b_thread.start()
        assert b_pause.headers_sent.wait(10)
        assert b_thread.is_alive()

        a_first = runner.claim(order_a1)
        assert a_first.status == STATUS_LANDED
        assert (root / "A" / "K" / "field.pdf").read_bytes() == A_V1_BODY

        # Lost receipt -> fresh runner instance re-claims same version.
        runner2 = ReplenishmentRunner(
            root, clients={"A": zot_a, "B": zot_b}, batch_id=batch_id
        )
        a_reclaim = runner2.claim(order_a1)
        assert a_reclaim.status == STATUS_REUSED
        assert a_reclaim.reused_receipt_id == a_first.receipt_id

        # New A version, ordinary name only -> conflict, old entity survives.
        with pytest.raises(ReplenishConflictError) as info:
            runner2.claim(order_a2)
        assert info.value.reason == "version_mismatch"
        assert (root / "A" / "K" / "field.pdf").read_bytes() == A_V1_BODY

        # B resumes into the conventional snapshot location.
        b_pause.release_body.set()
        b_thread.join(15)
        assert not b_thread.is_alive()
        assert "error" not in b_holder, b_holder.get("error")
        b_first = b_holder["entry"]
        assert b_first.status == STATUS_LANDED  # type: ignore[attr-defined]
        assert b_first.kind == "snapshot"  # type: ignore[attr-defined]
        assert b_first.filename == "field.zip"  # type: ignore[attr-defined]
        assert (root / "B" / "K" / "field.zip").read_bytes() == B_SNAP_BODY

        # B disconnect before commit, then re-claim as an ordinary file.
        with pytest.raises(Exception):  # socket/protocol failure from the drop
            runner.claim(order_b7)
        assert (root / "B" / "K" / "field.zip").read_bytes() == B_SNAP_BODY
        b_regular = runner.claim(order_b7)
        assert b_regular.status == STATUS_LANDED
        assert b_regular.kind == "pdf"
        assert b_regular.filename == "field.pdf"
        b_pdf = root / "B" / "K" / "field.pdf"
        assert b_pdf.read_bytes() == B_REGULAR_BODY
        assert b_pdf.read_bytes() != (root / "A" / "K" / "field.pdf").read_bytes()

        checks = verify_receipt(root)
        assert checks, "receipt entries expected"
        assert all(check.ok for check in checks), [
            (check.entry.relative_path, check.problems) for check in checks
        ]

        journal = ReceiptStore(root).journal_entries()
        for relative, body, identity in (
            ("A/K/field.pdf", A_V1_BODY, ("A", "K", 1)),
            ("B/K/field.zip", B_SNAP_BODY, ("B", "K", 7)),
            ("B/K/field.pdf", B_REGULAR_BODY, ("B", "K", 7)),
        ):
            assert (root / relative).read_bytes() == body
            entries = [
                e
                for e in journal
                if e.relative_path == relative and e.status in COMMITTED_STATUSES
            ]
            assert entries
            for entry in entries:
                assert (entry.library, entry.item_key, entry.version) == identity
                assert entry.sha256 == sha256(body)

        assert any(e.status == STATUS_CONFLICT and e.version == 2 for e in journal)
        assert any(e.status == STATUS_FAILED and e.library == "B" for e in journal)
    finally:
        double.stop()
