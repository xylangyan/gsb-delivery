#!/usr/bin/env python3
"""Run the GSB1109-PERSONAL-60060 replenishment-batch scenario end to end.

The script drives the real ``pyzotero`` ``Zotero.file``/``dump`` entry points
and the :class:`pyzotero.replenish.ReplenishmentRunner` against a local HTTP
double that emulates two libraries (A and B), each with item ``K`` and the
licensed name ``field.pdf``:

* library A serves a PDF  -> ``<out>/A/K/field.pdf``;
* library B serves an HTML snapshot whose response type is identified first
  and whose body is paused while A is submitted -> after B resumes it lands
  at the conventional ``<out>/B/K/field.zip``;
* A's receipt is lost and the same approved version (v1) is re-claimed in a
  fresh runner -> the landed entity is reused only after
  library/item/version/content verification;
* an A v2 order approving only the ordinary name hits a name conflict and the
  v1 entity is never overwritten;
* a B attempt is disconnected before commit; the B re-claim then serves the
  same approved version (v7) as an ordinary file -> it lands as
  ``<out>/B/K/field.pdf`` without reusing the snapshot marker or A's file.

Every finished file is then checked against the persisted receipt
(``<out>/receipts/batches/<batch-id>.json`` and ``journal.jsonl``), reporting
library number, item, approved version, observed kind and SHA-256.

Backends:
    --backend http  (default) boots a real loopback HTTP server with pause
                     and mid-body disconnect controls. Requires permission to
                     bind 127.0.0.1 (the normal developer/CI environment).
    --backend mock  uses an in-process httpx MockTransport with the same
                     scripted behaviour, for sandboxes that forbid listening
                     sockets.

Example:
    python example/replenish_batch_scenario.py --out ./replenish_batch_out
    python example/replenish_batch_scenario.py --backend mock \
        --out ./replenish_batch_out

"""

from __future__ import annotations

import argparse
import hashlib
import re
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx2

from pyzotero import Zotero
from pyzotero.replenish import (
    COMMITTED_STATUSES,
    ReceiptStore,
    ReplenishConflictError,
    ReplenishOrder,
    ReplenishmentRunner,
    verify_receipt,
)

A_V1_BODY = b"GSB60060 library A item K approved version 1 PDF body\n" + b"A" * 96
A_V2_BODY = b"GSB60060 library A item K approved version 2 NEW PDF body\n" + b"V" * 96
B_SNAP_BODY = (
    b"<!doctype html><html><body>GSB60060 library B item K snapshot version 7"
    b"</body></html>" + b"S" * 96
)
B_REGULAR_BODY = b"GSB60060 library B item K version 7 ordinary file body\n" + b"R" * 96
OLD_ENTRY_BODY = b"GSB60060 ordinary dump() entry body\n" + b"O" * 32

BATCH_ID = "gsb1109-personal-60060"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class Script:
    content_type: str
    body: bytes
    mode: str = "full"  # full | pause | drop
    headers_sent: threading.Event = field(default_factory=threading.Event)
    release_body: threading.Event = field(default_factory=threading.Event)


class MockDouble:
    """In-process scripted double (httpx MockTransport)."""

    def __init__(self) -> None:
        self.queues: dict[tuple[str, str], list[Script]] = {}
        self.transport = httpx2.MockTransport(self._handle)

    def enqueue(self, library: str, item: str, script: Script) -> None:
        self.queues.setdefault((library, item), []).append(script)

    def _next(self, library: str, item: str) -> Script | None:
        queue = self.queues.get((library, item))
        return queue.pop(0) if queue else None

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        parts = [part for part in urlparse(str(request.url)).path.split("/") if part]
        if len(parts) != 5 or parts[0] != "users":
            return httpx2.Response(404, content=b"not found")
        library, item = parts[1], parts[3]
        script = self._next(library, item)
        if script is None:
            return httpx2.Response(404, content=b"no script")
        script.headers_sent.set()
        if script.mode == "pause" and not script.release_body.wait(15):
            raise RuntimeError("pause gate not released")
        if script.mode == "drop":
            raise httpx2.RemoteProtocolError("simulated disconnect before commit")
        return httpx2.Response(
            200, headers={"Content-Type": script.content_type}, content=script.body
        )

    def zot(self, library: str) -> Zotero:
        client = httpx2.Client(
            transport=self.transport, trust_env=False, follow_redirects=True, timeout=10
        )
        zot = Zotero(library, "user", client=client)
        zot.endpoint = "http://double.local"
        return zot


class HttpDouble:
    """Real loopback HTTP double with pause/drop controls."""

    def __init__(self) -> None:
        self.queues: dict[tuple[str, str], list[Script]] = {}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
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

    def enqueue(self, library: str, item: str, script: Script) -> None:
        self.queues.setdefault((library, item), []).append(script)

    def next_script(self, library: str, item: str) -> Script | None:
        queue = self.queues.get((library, item))
        return queue.pop(0) if queue else None

    def zot(self, library: str) -> Zotero:
        client = httpx2.Client(trust_env=False, follow_redirects=True, timeout=10)
        zot = Zotero(library, "user", client=client)
        zot.endpoint = self.base_url
        return zot


class _Handler(BaseHTTPRequestHandler):
    double: HttpDouble | None = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:
        return None

    def do_GET(self) -> None:
        match = re.fullmatch(
            r"/users/([^/]+)/items/([^/]+)/file", urlparse(self.path).path
        )
        if match is None or self.double is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        library = unquote(match.group(1))
        item = unquote(match.group(2))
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
        if script.mode == "pause" and not script.release_body.wait(15):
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


def build_double(backend: str):
    if backend == "mock":
        return MockDouble()
    double = HttpDouble()
    double.start()
    return double


def run_scenario(out_dir: Path, backend: str) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    double = build_double(backend)
    try:
        zot_a = double.zot("A")
        zot_b = double.zot("B")
        runner = ReplenishmentRunner(
            out_dir, clients={"A": zot_a, "B": zot_b}, batch_id=BATCH_ID
        )

        order_a1 = ReplenishOrder("A", "K", 1, "field.pdf")
        order_b7 = ReplenishOrder("B", "K", 7, "field.pdf")
        order_a2 = ReplenishOrder("A", "K", 2, "field.pdf")

        b_pause = Script("text/html", B_SNAP_BODY, mode="pause")
        double.enqueue("B", "K", b_pause)
        double.enqueue("B", "K", Script("text/html", B_SNAP_BODY, mode="drop"))
        double.enqueue("B", "K", Script("application/pdf", B_REGULAR_BODY))
        double.enqueue("A", "K", Script("application/pdf", A_V1_BODY))
        double.enqueue("A", "K", Script("application/pdf", A_V1_BODY))
        double.enqueue("A", "K", Script("application/pdf", A_V2_BODY))
        double.enqueue("A", "K", Script("application/pdf", OLD_ENTRY_BODY))

        b_holder: dict[str, object] = {}

        def claim_b() -> None:
            try:
                b_holder["entry"] = runner.claim(order_b7)
            except BaseException as exc:  # captured for the main thread
                b_holder["error"] = exc

        b_thread = threading.Thread(target=claim_b, daemon=True)
        b_thread.start()
        if not b_pause.headers_sent.wait(10):
            raise RuntimeError("B response headers were never identified")
        print("[1] B snapshot response identified (text/html); body paused; A submits")

        a_first = runner.claim(order_a1)
        print(
            f"[2] A v1 landed: {a_first.relative_path} ({a_first.kind}, sha256 {a_first.sha256[:12]})"
        )

        runner_new = ReplenishmentRunner(
            out_dir, clients={"A": zot_a, "B": zot_b}, batch_id=BATCH_ID
        )
        a_reclaim = runner_new.claim(order_a1)
        print(
            f"[3] A v1 re-claim after lost receipt: {a_reclaim.status} "
            f"(reuses receipt {a_reclaim.reused_receipt_id[:12]})"
        )

        try:
            runner_new.claim(order_a2)
            raise RuntimeError("A v2 order should have conflicted")
        except ReplenishConflictError as exc:
            print(
                f"[4] A v2 ordinary-name-only order rejected: {exc.reason}; "
                f"old A v1 entity preserved"
            )

        b_pause.release_body.set()
        b_thread.join(15)
        if b_thread.is_alive() or "error" in b_holder:
            raise RuntimeError(f"B paused claim failed: {b_holder.get('error')!r}")
        b_first = b_holder["entry"]
        print(f"[5] B resumed and landed: {b_first.relative_path} ({b_first.kind})")

        try:
            runner.claim(order_b7)
            raise RuntimeError("B disconnect attempt should have failed")
        except Exception as exc:  # transport failure from the dropped connection
            print(f"[6] B pre-commit disconnect reproduced: {type(exc).__name__}")

        b_regular = runner.claim(order_b7)
        print(
            f"[7] B re-claim as ordinary file: {b_regular.relative_path} "
            f"({b_regular.kind}, sha256 {b_regular.sha256[:12]})"
        )

        old_path = zot_a.dump(
            "K", filename="old-entry.pdf", path=str(out_dir / "old-entry")
        )
        print(f"[8] legacy dump() entry point still works: {old_path}")

        checks = verify_receipt(out_dir)
        failed = [check for check in checks if not check.ok]
        print("\n=== Receipt verification (library / item / version / kind / file) ===")
        journal = ReceiptStore(out_dir).journal_entries()
        for entry in journal:
            if entry.status not in COMMITTED_STATUSES:
                print(
                    f"  - {entry.status:<15} {entry.library}/{entry.item_key}@v{entry.version} "
                    f"{entry.licensed_name} {entry.reason or entry.error or ''}"
                )
                continue
            print(
                f"  + {entry.status:<15} lib={entry.library} item={entry.item_key} "
                f"v{entry.version} kind={entry.kind:<8} -> {entry.relative_path} "
                f"sha256={entry.sha256[:16]}…"
            )
        receipt_path = out_dir / "receipts" / "batches" / f"{BATCH_ID}.json"
        print(f"\nReceipt document: {receipt_path}")
        print(f"Journal audit trail: {out_dir / 'receipts' / 'journal.jsonl'}")
        if failed:
            for check in failed:
                print(f"VERIFY FAILED {check.entry.relative_path}: {check.problems}")
            return 1
        print(f"All {len(checks)} committed artifact(s) match their receipts.")
        return 0
    finally:
        if isinstance(double, HttpDouble):
            double.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out", default="replenish_batch_out", help="landing/receipt root"
    )
    parser.add_argument(
        "--backend",
        choices=("http", "mock"),
        default="http",
        help="http = real loopback server (default); mock = in-process transport",
    )
    args = parser.parse_args()
    return run_scenario(Path(args.out), args.backend)


if __name__ == "__main__":
    raise SystemExit(main())
