# Copyright (C) 2012-2025 Ben Kurtovic <ben.kurtovic@gmail.com>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Multi-client interleaving and concurrency tests."""

from __future__ import annotations

import threading

import pytest

from mwparserfromhell.collab import (
    AppendRequest,
    CollabService,
    StaleRevisionError,
)

from .conftest import build_manual


def test_interleaved_clients_each_keep_their_own_section():
    service = CollabService(build_manual(500))
    client_count = 8
    barrier = threading.Barrier(client_count)
    errors: list[Exception] = []

    def worker(client_id: int) -> None:
        section_index = client_id * 50 + 10
        view = service.open_section(
            f"client-{client_id}", f"Section {section_index}"
        )
        marker = f"marker-{client_id}\n"
        barrier.wait()
        # Retry on stale revision, re-opening each time.
        for _ in range(20):
            try:
                service.submit(
                    AppendRequest(
                        request_id=f"req-{client_id}",
                        client_id=f"client-{client_id}",
                        grant=view.grant,
                        base_revision=service.revision,
                        text=marker,
                    )
                )
                return
            except StaleRevisionError:
                view = service.open_by_grant(
                    f"client-{client_id}", view.grant
                )
        errors.append(RuntimeError(f"client {client_id} never committed"))

    threads = [
        threading.Thread(target=worker, args=(client_id,))
        for client_id in range(client_count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert service.revision == client_count
    text = service.document_text()
    for client_id in range(client_count):
        assert text.count(f"marker-{client_id}\n") == 1


def test_concurrent_requests_never_duplicate_or_lose_revisions():
    service = CollabService(build_manual(300))
    total = 24
    start = threading.Event()

    def worker(seq: int) -> None:
        view = service.open_section(f"c{seq}", f"Section {seq}")
        start.wait()
        for attempt in range(30):
            try:
                service.submit(
                    AppendRequest(
                        request_id=f"rid-{seq}",
                        client_id=f"c{seq}",
                        grant=view.grant,
                        base_revision=service.revision,
                        text=f"n{seq}\n",
                    )
                )
                return
            except StaleRevisionError:
                view = service.open_by_grant(f"c{seq}", view.grant)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(total)]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join()

    assert service.revision == total
    assert len(service.journal) == total


def test_grant_scope_is_section_local_under_concurrency():
    service = CollabService(build_manual(200))
    views = [
        service.open_section(f"c{i}", f"Section {i}") for i in range(10)
    ]
    committed = threading.Event()

    def writer() -> None:
        service.submit(
            AppendRequest(
                request_id="writer",
                client_id="c0",
                grant=views[0].grant,
                base_revision=0,
                text="scoped\n",
            )
        )
        committed.set()

    thread = threading.Thread(target=writer)
    thread.start()
    thread.join()
    assert committed.is_set()
    # Only section 0 changed; the other nine snapshots remain byte-identical.
    for i in range(1, 10):
        reopened = service.open_by_grant(f"c{i}", views[i].grant)
        assert reopened.section_text == views[i].section_text
    assert "scoped\n" in service.open_by_grant("c0", views[0].grant).section_text
