# This file is part of EbookLib.
# Copyright (c) 2013 Aleksandar Erkalovic <aerkalov@gmail.com>
#
# EbookLib is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# EbookLib is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with EbookLib.  If not, see <http://www.gnu.org/licenses/>.

"""Shared, on-demand reading of one EPUB by several work orders.

``open_epub()`` opens the container and the package document, so the caller can see
the table of contents and the manifest (the resource list) without decompressing
manifest member bodies. Work orders then claim manifest IDs; only the members a work
order is approved for are delivered.

All work orders of one session share the raw bytes already read for the book.
Concurrent claims for the same archive member are coalesced into one read: the work
order that claims first starts the read, later work orders wait for it and receive
the same bytes without touching the archive again. A failed read is not cached, so
the next claim reads the member again.

Each claim returns a :class:`ClaimReceipt`. Its ``outcome`` tells the work order what
happened: :data:`NOT_APPROVED` (manifest ID outside its approvals), :data:`WAITING`
(someone else is already reading the same member), :data:`REUSED` (bytes already read
in this session) or :data:`READ` (this claim performed a new read). A cancelled claim
ends as :data:`CANCELLED` and a read that raised I/O ends as :data:`READ_FAILED`.
"""

from __future__ import annotations

import posixpath as zip_path
import re
import threading
from dataclasses import dataclass, field
from typing import Any

from ebooklib.book import EpubBook
from ebooklib.exceptions import EpubException
from ebooklib.items import EpubItem, EpubNav, EpubNcx
from ebooklib.reader import EpubReader
from ebooklib.utils import parse_html_string

# Receipt outcomes. They are plain strings so receipts stay easy to log and compare.
NOT_APPROVED = "not_approved"
WAITING = "waiting"
REUSED = "reused"
READ = "read"
READING = "reading"
CANCELLED = "cancelled"
READ_FAILED = "read_failed"

# State of one archive member read.
_IN_PROGRESS = "in_progress"
_SUCCEEDED = "succeeded"
_FAILED = "failed"


@dataclass
class ManifestEntry:
    """One manifest item of the opened EPUB.

    ``id`` is the manifest ID (what a work order is approved for), ``href`` the href
    from the package document, ``name`` the archive member path and ``media_type``
    the declared media type.
    """

    id: str
    href: str
    name: str
    media_type: str
    item: EpubItem

    @property
    def file_name(self) -> str:
        """The href from the package document."""
        return self.href

    @property
    def manifest_id(self) -> str:
        return self.id


@dataclass
class MemberRead:
    """One actual read of an archive member.

    Work orders that claim the same member while this read is in progress are listed
    in ``waiters``. ``order_id`` is the work order that started the read, also when it
    is later cancelled, and ``attempt`` numbers the reads of this member in the
    session starting at 1.
    """

    name: str
    order_id: str
    attempt: int
    status: str = _IN_PROGRESS
    content: bytes | None = None
    error: BaseException | None = None
    waiters: list[str] = field(default_factory=list)
    done: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def starter(self) -> str:
        """The work order that started this read."""
        return self.order_id

    @property
    def succeeded(self) -> bool:
        return self.status == _SUCCEEDED

    @property
    def failed(self) -> bool:
        return self.status == _FAILED

    @property
    def in_progress(self) -> bool:
        return self.status == _IN_PROGRESS


@dataclass
class ClaimReceipt:
    """Receipt for one work order claiming one manifest ID.

    ``outcome`` is one of :data:`NOT_APPROVED`, :data:`WAITING`, :data:`READING`,
    :data:`REUSED`, :data:`READ`, :data:`CANCELLED` or :data:`READ_FAILED`.

    On a successful claim ``content`` holds the member bytes and ``dependencies`` the
    receipts of local resources the content refers to (the stylesheets of an XHTML
    document, the fonts of a stylesheet), delivered under the same work order's
    approvals. ``order_id`` is the work order that started the actual read (also for
    work orders that reused the bytes), ``attempt`` numbers the reads of the member
    within the session and ``leader`` is the starter of that read. ``error`` holds the
    I/O error when the read failed.

    :meth:`wait` turns an in-progress receipt into its final outcome.
    """

    order_id: str
    manifest_id: str
    member: str
    outcome: str
    content: bytes | None = None
    attempt: int | None = None
    leader: str | None = None
    error: BaseException | None = None
    dependencies: list[ClaimReceipt] = field(default_factory=list)
    top_level: bool = True
    _claim: Any = field(default=None, repr=False)
    _session: Any = field(default=None, repr=False)

    @property
    def approved(self) -> bool:
        """Whether the claim was approved (false only for :data:`NOT_APPROVED`)."""
        return self.outcome != NOT_APPROVED

    @property
    def pending(self) -> bool:
        """Whether the claim is still waiting for its read to finish."""
        return self.outcome in {READING, WAITING}

    @property
    def ok(self) -> bool:
        """Whether this claim delivered content."""
        return self.content is not None and self.outcome in {READ, REUSED}

    def wait(self, timeout: float | None = None) -> ClaimReceipt:
        """Wait for this claim to finish and return the same receipt, now final.

        For a ``WAITING`` receipt the result is :data:`REUSED`, :data:`READ_FAILED` or
        :data:`CANCELLED`; for a ``READING`` receipt it is :data:`READ`,
        :data:`READ_FAILED` or :data:`CANCELLED`. Other outcomes return unchanged. The
        local dependencies of a successful delivery are delivered before this returns.
        """
        claim = self._claim
        if claim is None:
            return self
        read = claim.read
        if read is not None:
            read.done.wait(timeout)
        claim.finished.wait(timeout)
        session = self._session
        if session is not None and self.outcome in {READ, REUSED}:
            session._deliver_dependencies_once(claim)
            claim.deps_done.wait(timeout)
        return self

    def content_of(self, manifest_id: str) -> bytes | None:
        """Return delivered content for this receipt or one of its dependencies."""
        if self.manifest_id == manifest_id and self.content is not None:
            return self.content
        for receipt in self.dependencies:
            found = receipt.content_of(manifest_id)
            if found is not None:
                return found
        return None

    def denied(self) -> list[ClaimReceipt]:
        """Return this receipt and its dependencies whose claims were not approved."""
        result = [self] if self.outcome == NOT_APPROVED else []
        for receipt in self.dependencies:
            result.extend(receipt.denied())
        return result


class _Claim:
    """Internal state of one claim, shared by the receipt and the waiting work order."""

    def __init__(self, order_id: str, entry: ManifestEntry, role: str) -> None:
        self.order_id = order_id
        self.entry = entry
        self.role = role
        self.receipt = ClaimReceipt(order_id, entry.id, entry.name, READING)
        self.receipt._claim = self
        self.finished = threading.Event()
        self.deps_done = threading.Event()
        self.deps_lock = threading.Lock()
        self.deps_pending = True
        self.delivering = False
        self.lock = threading.Lock()
        self.cancelled = False
        self.finalized = False
        self.read: MemberRead | None = None

    def finish(self, outcome: str, **values: Any) -> None:
        with self.lock:
            if self.finalized:
                return
            self.finalized = True
            self.receipt.outcome = outcome
            for key, value in values.items():
                setattr(self.receipt, key, value)
            self.finished.set()


class EpubReadingSession:
    """One opened EPUB shared by several work orders.

    Open it with :func:`open_epub`. The package is parsed once, without reading any
    manifest member body; each work order is approved for a set of manifest IDs and
    claims those IDs with :meth:`claim` (or :meth:`request`).
    """

    def __init__(self, epub_file_name: Any, options: dict[str, Any] | None = None) -> None:
        self.reader = epub_file_name if isinstance(epub_file_name, EpubReader) else EpubReader(epub_file_name, options)
        self.book: EpubBook | None = None
        self._manifest: dict[str, ManifestEntry] = {}
        self._by_name: dict[str, list[ManifestEntry]] = {}
        self._content: dict[str, bytes] = {}
        self._inflight: dict[str, MemberRead] = {}
        self._attempts: dict[str, int] = {}
        self._history: list[MemberRead] = []
        self._approvals: dict[str, set[str]] = {}
        self._pending: dict[tuple[str, str], list[_Claim]] = {}
        self._receipts: list[ClaimReceipt] = []
        self._delivered_dependencies: dict[tuple[str, str], list[ClaimReceipt]] = {}
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()

    # -- opening and closing ---------------------------------------------

    def open(self) -> EpubBook:
        """Open the EPUB and return the book with its TOC and manifest but no member body.

        The navigation document (or NCX) is read because the table of contents is part
        of what opening the book shows. No other manifest member is decompressed.
        """
        reader = self.reader
        if reader.zf is None:
            try:
                reader._open_source()
            except (TypeError, AttributeError):
                # A pre-configured source object (for example a directory scanner)
                # is used as-is; only real files are opened by the reader.
                reader.zf = reader.file_name
        try:
            reader._load_container()
            reader._load_opf_file(read_content=False)
            self._read_navigation()
        finally:
            self.book = reader.book
            self._index_manifest()
        return self.book

    def close(self) -> None:
        """Close the underlying archive or directory source."""
        self.reader._close_source()

    def __enter__(self) -> EpubReadingSession:
        self.open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _read_navigation(self) -> None:
        """Read the navigation file so the table of contents is available after opening."""
        reader = self.reader
        nav_item = next((item for item in reader.book.items if isinstance(item, EpubNav)), None)
        ncx_item = next((item for item in reader.book.items if isinstance(item, EpubNcx)), None)

        if nav_item is not None:
            nav_item.content = self._structural_read(reader.member_name(nav_item))
            reader._load_navigation()
            return

        if ncx_item is not None:
            try:
                ncx_item.content = self._structural_read(reader.member_name(ncx_item))
            except KeyError:
                # An NCX listed in the manifest but missing from the archive has no
                # entries; read_epub() raises for it later, but opening must still work.
                reader.book.toc = []
                return
            try:
                reader._parse_ncx(ncx_item.content)
            except Exception:
                reader.book.toc = []

    def _structural_read(self, name: str) -> bytes:
        with self._io_lock:
            content = self.reader.read_file(name)
        with self._lock:
            self._content[name] = content
        return content

    def _index_manifest(self) -> None:
        for item in self.reader.book.get_items():
            name = self.reader.member_name(item)
            entry = ManifestEntry(
                id=item.get_id() or "",
                href=item.get_name(),
                name=name,
                media_type=item.media_type,
                item=item,
            )
            self._manifest[entry.id] = entry
            self._by_name.setdefault(name, []).append(entry)

    # -- the resource list ----------------------------------------------

    def manifest(self) -> list[ManifestEntry]:
        """Return the resource list in manifest order."""
        return list(self._manifest.values())

    def resources(self) -> list[ManifestEntry]:
        """Alias of :meth:`manifest`."""
        return self.manifest()

    def toc(self) -> Any:
        """Return the table of contents of the opened book."""
        assert self.book is not None
        return self.book.toc

    # -- work orders -----------------------------------------------------

    def order(self, order_id: str) -> WorkOrder:
        """Return a handle for one work order on this session."""
        return WorkOrder(self, order_id)

    def approve(self, order_id: str, manifest_ids: Any) -> None:
        """Approve a work order for the given manifest IDs.

        Approvals are cumulative and only control delivery: approving an ID never
        reads anything.
        """
        if isinstance(manifest_ids, str):
            manifest_ids = [manifest_ids]
        with self._lock:
            self._approvals.setdefault(order_id, set()).update(manifest_ids)

    def approvals(self, order_id: str) -> set[str]:
        """Return the manifest IDs approved for one work order."""
        with self._lock:
            return set(self._approvals.get(order_id, set()))

    def is_approved(self, order_id: str, manifest_id: str) -> bool:
        """Whether one work order is approved for one manifest ID."""
        with self._lock:
            return manifest_id in self._approvals.get(order_id, set())

    def receipts(self) -> list[ClaimReceipt]:
        """Return every top-level receipt of the session, in claim order."""
        with self._lock:
            return [receipt for receipt in self._receipts if receipt.top_level]

    def receipt_of(self, order_id: str) -> list[ClaimReceipt]:
        """Return the top-level receipts of one work order, in claim order."""
        with self._lock:
            return [receipt for receipt in self._receipts if receipt.top_level and receipt.order_id == order_id]

    def all_receipts(self) -> list[ClaimReceipt]:
        """Return every receipt, including dependency deliveries, in claim order."""
        with self._lock:
            return list(self._receipts)

    def denied_receipts(self, order_id: str | None = None) -> list[ClaimReceipt]:
        """Return the recorded :data:`NOT_APPROVED` receipts, optionally for one work order."""
        with self._lock:
            return [
                receipt
                for receipt in self._receipts
                if receipt.outcome == NOT_APPROVED and (order_id is None or receipt.order_id == order_id)
            ]

    def reads(self, member: str | None = None) -> list[MemberRead]:
        """Return the actual reads performed in this session, oldest first."""
        with self._lock:
            return [read for read in self._history if member is None or read.name == member]

    def attempts(self, member: str) -> int:
        """Return how many times an archive member was actually read in this session."""
        with self._lock:
            return self._attempts.get(member, 0)

    def read_order(self, member: str) -> str | None:
        """Return the work order that started the last actual read of a member."""
        with self._lock:
            reads = [read for read in self._history if read.name == member]
            return reads[-1].order_id if reads else None

    # -- claiming --------------------------------------------------------

    def claim(self, order_id: str, manifest_id: str, timeout: float | None = None) -> ClaimReceipt:
        """Claim one manifest ID for a work order and wait for the result.

        Returns a final receipt. When another work order is already reading the same
        archive member, this work order waits for that read and its receipt has the
        outcome :data:`REUSED` (or :data:`READ_FAILED` when the shared read failed).
        Local dependencies have been delivered when this returns.
        """
        receipt = self.request(order_id, manifest_id)
        receipt.wait(timeout)
        claim = receipt._claim
        if claim is not None and receipt.outcome in {READ, REUSED}:
            self._deliver_dependencies_once(claim)
            claim.deps_done.wait(timeout)
        return receipt

    def request(self, order_id: str, manifest_id: str) -> ClaimReceipt:
        """Start claiming one manifest ID without waiting for the read to finish.

        The returned receipt can be :data:`NOT_APPROVED` or :data:`REUSED` right away,
        or :data:`WAITING` (another work order is reading the member) or
        :data:`READING` (this claim started the read). Call :meth:`ClaimReceipt.wait`
        for the final outcome.

        Raises :class:`ebooklib.exceptions.EpubException` when the manifest ID is not
        part of the opened book; approvals never raise.
        """
        with self._lock:
            entry = self._manifest.get(manifest_id)
            if entry is None:
                raise EpubException(-1, f"Manifest ID {manifest_id!r} not found")

            if manifest_id not in self._approvals.get(order_id, set()):
                receipt = ClaimReceipt(order_id, manifest_id, entry.name, NOT_APPROVED)
                self._receipts.append(receipt)
                return receipt

            cached = self._content.get(entry.name)
            if cached is not None:
                read = self._last_read(entry.name)
                claim = _Claim(order_id, entry, "cache")
                receipt = claim.receipt
                receipt.outcome = REUSED
                receipt.content = cached
                receipt.attempt = read.attempt if read is not None else None
                receipt.leader = read.order_id if read is not None else None
                claim.finalized = True
                claim.finished.set()
                self._receipts.append(receipt)
                self._pending.setdefault((order_id, manifest_id), []).append(claim)
                return receipt

            inflight = self._inflight.get(entry.name)
            if inflight is not None:
                claim = _Claim(order_id, entry, "follower")
                claim.read = inflight
                inflight.waiters.append(order_id)
                claim.receipt.outcome = WAITING
                claim.receipt.attempt = inflight.attempt
                claim.receipt.leader = inflight.order_id
                self._receipts.append(claim.receipt)
                self._pending.setdefault((order_id, manifest_id), []).append(claim)
                threading.Thread(
                    target=self._wait_then_finalize, args=(claim,), daemon=True, name=f"epub-wait:{entry.name}"
                ).start()
                return claim.receipt

            claim = self._start_read(order_id, entry)
            return claim.receipt

    def _start_read(self, order_id: str, entry: ManifestEntry) -> _Claim:
        attempt = self._attempts.get(entry.name, 0) + 1
        self._attempts[entry.name] = attempt
        read = MemberRead(name=entry.name, order_id=order_id, attempt=attempt)
        self._inflight[entry.name] = read
        self._history.append(read)

        claim = _Claim(order_id, entry, "leader")
        claim.read = read
        claim.receipt.outcome = READING
        claim.receipt.attempt = attempt
        claim.receipt.leader = order_id
        self._receipts.append(claim.receipt)
        self._pending.setdefault((order_id, entry.id), []).append(claim)

        threading.Thread(target=self._run_read, args=(claim,), daemon=True, name=f"epub-read:{entry.name}").start()
        threading.Thread(
            target=self._wait_then_finalize, args=(claim,), daemon=True, name=f"epub-lead:{entry.name}"
        ).start()
        return claim

    def _run_read(self, claim: _Claim) -> None:
        read = claim.read
        assert read is not None
        try:
            with self._io_lock:
                content = self.reader.read_file(read.name)
        except BaseException as error:  # noqa: BLE001 - reported through the receipt, never cached
            read.status = _FAILED
            read.error = error
            with self._lock:
                if self._inflight.get(read.name) is read:
                    del self._inflight[read.name]
            if not claim.finalized:
                claim.finish(READ_FAILED, attempt=read.attempt, leader=read.order_id, error=read.error)
            read.done.set()
            return

        read.status = _SUCCEEDED
        read.content = content
        with self._lock:
            self._content[read.name] = content
            if self._inflight.get(read.name) is read:
                del self._inflight[read.name]
        if not claim.finalized:
            claim.finish(READ, content=content, attempt=read.attempt, leader=read.order_id)
        read.done.set()
        self._deliver_dependencies_once(claim)

    def _wait_then_finalize(self, claim: _Claim) -> None:
        read = claim.read
        assert read is not None
        read.done.wait()
        if not claim.finalized:
            if read.status == _FAILED:
                claim.finish(READ_FAILED, attempt=read.attempt, leader=read.order_id, error=read.error)
            else:
                claim.finish(REUSED, content=read.content, attempt=read.attempt, leader=read.order_id)
        self._deliver_dependencies_once(claim)

    def cancel(self, order_id: str, manifest_id: str) -> bool:
        """Cancel pending claims of one work order for one manifest ID.

        The cancelled claim returns :data:`CANCELLED` to that work order. A read that
        other work orders wait for keeps running and stays attributed to the work order
        that started it.
        """
        cancelled = False
        with self._lock:
            pending = list(self._pending.get((order_id, manifest_id), []))
        for claim in pending:
            with claim.lock:
                if claim.finalized or claim.cancelled:
                    continue
                claim.cancelled = True
                claim.finalized = True
                claim.receipt.outcome = CANCELLED
                claim.finished.set()
                claim.deps_pending = False
                claim.deps_done.set()
                cancelled = True
        return cancelled

    # -- dependency delivery --------------------------------------------

    def _deliver_dependencies_once(self, claim: _Claim) -> None:
        """Deliver a claim's dependencies once, then release every waiting reader."""
        with claim.deps_lock:
            if not claim.deps_pending:
                return
            claim.deps_pending = False
        try:
            if claim.receipt.outcome in {READ, REUSED}:
                self._deliver_dependencies(claim)
        finally:
            claim.deps_done.set()

    def _deliver_dependencies(self, claim: _Claim) -> None:
        receipt = claim.receipt
        if receipt.content is None:
            return
        marker = (claim.order_id, receipt.member)
        with self._lock:
            delivered = self._delivered_dependencies.get(marker)
            if delivered is not None and not claim.delivering:
                receipt.dependencies = list(delivered)
                return
            claim.delivering = True
        dependencies: list[ClaimReceipt] = []
        try:
            for name in self._dependencies(receipt.member, receipt.content):
                entry = self._entry_for_dependency(claim.order_id, name)
                if entry is None:
                    continue
                dependency = self.claim(claim.order_id, entry.id)
                dependency.top_level = False
                known = {item.manifest_id for item in dependencies}
                for item in [dependency, *dependency.dependencies]:
                    if item.manifest_id not in known:
                        dependencies.append(item)
                        known.add(item.manifest_id)
        finally:
            with self._lock:
                claim.delivering = False
                self._delivered_dependencies[marker] = list(dependencies)
                receipt.dependencies = list(dependencies)

    def _entry_for_dependency(self, order_id: str, name: str) -> ManifestEntry | None:
        entries = self._by_name.get(name)
        if not entries:
            return None
        for entry in entries:
            if entry.id in self._approvals.get(order_id, set()):
                return entry
        return entries[0]

    def _dependencies(self, member: str, content: bytes) -> list[str]:
        """Return archive member paths referenced by ``content``, in document order."""
        lower = member.lower()
        if lower.endswith((".xhtml", ".html", ".htm")):
            return self._html_dependencies(member, content)
        if lower.endswith(".css"):
            return self._css_dependencies(member, content)
        return []

    def _resolve(self, base_member: str, href: str) -> str:
        from urllib.parse import unquote

        href = unquote(href.split("#", 1)[0].split("?", 1)[0])
        if not href or "://" in href or href.startswith("data:"):
            return ""
        return zip_path.normpath(zip_path.join(zip_path.dirname(base_member), href))

    def _html_dependencies(self, member: str, content: bytes) -> list[str]:
        try:
            tree = parse_html_string(content)
        except Exception:
            return []
        result = []
        for node in tree.iter("link"):
            rel = (node.get("rel") or "").lower().split()
            if "stylesheet" not in rel:
                continue
            resolved = self._resolve(member, node.get("href") or "")
            if resolved:
                result.append(resolved)
        return result

    _CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE)
    _CSS_FONT_FACE = re.compile(r"@font-face\s*\{[^}]*\}", re.IGNORECASE)

    def _css_dependencies(self, member: str, content: bytes) -> list[str]:
        text = content.decode("utf-8", "replace")
        result = []
        for block in self._CSS_FONT_FACE.findall(text):
            for _quote, url in self._CSS_URL.findall(block):
                resolved = self._resolve(member, url)
                if resolved:
                    result.append(resolved)
        return result

    def _last_read(self, name: str) -> MemberRead | None:
        for read in reversed(self._history):
            if read.name == name and read.status == _SUCCEEDED:
                return read
        return None


class WorkOrder:
    """Convenience handle for one work order's approvals and claims on a session."""

    def __init__(self, session: EpubReadingSession, order_id: str) -> None:
        self.session = session
        self.id = order_id

    def approve(self, manifest_ids: Any) -> None:
        self.session.approve(self.id, manifest_ids)

    def claim(self, manifest_id: str, timeout: float | None = None) -> ClaimReceipt:
        return self.session.claim(self.id, manifest_id, timeout)

    def request(self, manifest_id: str) -> ClaimReceipt:
        return self.session.request(self.id, manifest_id)

    def cancel(self, manifest_id: str) -> bool:
        return self.session.cancel(self.id, manifest_id)

    def receipts(self) -> list[ClaimReceipt]:
        return self.session.receipt_of(self.id)

    @property
    def approvals(self) -> set[str]:
        return self.session.approvals(self.id)


def open_epub(name: Any, options: dict[str, Any] | None = None) -> EpubReadingSession:
    """Open a local EPUB for shared, on-demand reading by several work orders.

    >>> session = open_epub("book.epub")
    >>> session.manifest()  # resource list, nothing decompressed yet
    >>> order = session.order("order-1")
    >>> order.approve(["chapter-1"])
    >>> order.claim("chapter-1").content

    Unlike :func:`ebooklib.epub.read_epub`, this does not read manifest member bodies;
    it only reads the navigation file needed for the table of contents. Call
    :meth:`EpubReadingSession.close` (or use the session as a context manager) when
    done.
    """
    session = EpubReadingSession(name, options)
    session.open()
    return session
