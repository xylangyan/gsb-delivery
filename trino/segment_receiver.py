# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
from __future__ import annotations

import atexit
import hashlib
import json
import os
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field
from enum import Enum
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple


__all__ = [
    "SegmentIdentity",
    "SegmentReceipt",
    "SegmentReceiver",
    "SegmentReceiverError",
    "SegmentNotRegisteredError",
    "SegmentContentMismatchError",
    "SegmentIdentityConflictError",
    "ReceiptState",
    "ReceiptStage",
]

AckSender = Callable[[], Any]


class SegmentReceiverError(Exception):
    """Base error raised by the segmented receiver."""


class SegmentNotRegisteredError(SegmentReceiverError):
    """The identity has no durable registration, so it must not be acknowledged."""


class SegmentContentMismatchError(SegmentReceiverError):
    """The locally registered content is missing or does not match its registration."""


class SegmentIdentityConflictError(SegmentReceiverError):
    """The same (query id, segment ordinal) was presented with different content."""


class ReceiptState(str, Enum):
    """Durable state of one received segment.

    ``RECEIVED`` means the content is on disk and registered but no acknowledgment
    has been attempted yet. ``ACK_UNKNOWN`` means the acknowledgment request was
    started but no definite result was observed. Both are retryable.
    """

    RECEIVED = "received"
    ACK_UNKNOWN = "ack_unknown"
    ACK_CONFIRMED = "ack_confirmed"
    ACK_FAILED = "ack_failed"


class ReceiptStage(str, Enum):
    """Stages recorded in the receiver event log."""

    READ = "read"
    DECODE = "decode"
    WRITE = "write"
    REGISTER = "register"
    VERIFY = "verify"
    ACK = "ack"
    ACK_CONFIRMED = "ack_confirmed"
    ACK_UNKNOWN = "ack_unknown"
    ACK_FAILED = "ack_failed"


@dataclass(frozen=True, order=True)
class SegmentIdentity:
    """Identity of a segment guaranteed by the source.

    The query id is stable for the whole query and the ordinal is the actual
    position of the segment within that query. Identity never depends on the
    segment body, so two segments with identical content but different
    ordinals remain distinct.
    """

    query_id: str
    ordinal: int

    def __post_init__(self) -> None:
        if not isinstance(self.query_id, str) or not self.query_id:
            raise ValueError("query_id must be a non-empty string")
        if not isinstance(self.ordinal, int) or isinstance(self.ordinal, bool) or self.ordinal < 0:
            raise ValueError("ordinal must be a non-negative integer")

    def __str__(self) -> str:
        return f"{self.query_id}/{self.ordinal}"


@dataclass
class SegmentReceipt:
    """Durable registration of one segment.

    The registration is written only after the content itself has been written
    and synced. It records the original acknowledgment endpoint of the segment
    so that recovery can retry that exact acknowledgment without downloading or
    writing the segment again.
    """

    identity: SegmentIdentity
    ack_uri: str
    size: int
    sha256: str
    state: ReceiptState = ReceiptState.RECEIVED
    encoding: Optional[str] = None
    ack_headers: Dict[str, str] = field(default_factory=dict)
    ack_attempts: int = 0
    ack_status: Optional[int] = None
    last_error: Optional[str] = None
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "queryId": self.identity.query_id,
            "ordinal": self.identity.ordinal,
            "ackUri": self.ack_uri,
            "size": self.size,
            "sha256": self.sha256,
            "state": self.state.value,
            "encoding": self.encoding,
            "ackHeaders": self.ack_headers,
            "ackAttempts": self.ack_attempts,
            "ackStatus": self.ack_status,
            "lastError": self.last_error,
            "updatedAt": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SegmentReceipt":
        return cls(
            identity=SegmentIdentity(data["queryId"], int(data["ordinal"])),
            ack_uri=data["ackUri"],
            size=int(data["size"]),
            sha256=data["sha256"],
            state=ReceiptState(data.get("state", ReceiptState.RECEIVED.value)),
            encoding=data.get("encoding"),
            ack_headers=dict(data.get("ackHeaders") or {}),
            ack_attempts=int(data.get("ackAttempts") or 0),
            ack_status=data.get("ackStatus"),
            last_error=data.get("lastError"),
            updated_at=float(data.get("updatedAt") or 0.0),
        )


@dataclass(frozen=True)
class SegmentEvent:
    stage: str
    identity: SegmentIdentity
    timestamp: float


_default_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="trino-segment-receiver")


def _close_default_executor() -> None:
    _default_executor.shutdown(wait=True)


atexit.register(_close_default_executor)


class SegmentReceiver:
    """Optional segmented receiver for spooled results.

    The receiver writes the exact bytes of each spooled segment to a local
    directory, atomically registers the content under its
    :class:`SegmentIdentity`, and only then talks to the original ``ackUri``
    returned by Trino for that segment.

    The durable order is::

        read -> decode -> write (fsync) -> register -> acknowledge

    If writing is interrupted, no registration exists and therefore no
    acknowledgment is sent. If an acknowledgment gets no definite result, the
    registration remains in ``ACK_UNKNOWN`` and :meth:`reconcile` verifies the
    local content and retries only that acknowledgment.

    ``receive_segment`` drives a segment end to end. Existing
    :class:`~trino.client.SegmentIterator` usage without a receiver keeps its
    previous automatic acknowledgment behavior.
    """

    def __init__(
        self,
        directory: str,
        *,
        request: Any = None,
        ack_timeout: float = 2.0,
        fsync: bool = True,
        executor: Optional[ThreadPoolExecutor] = None,
    ) -> None:
        self._directory = Path(directory)
        self._directory.mkdir(parents=True, exist_ok=True)
        self._request = request
        self._ack_timeout = ack_timeout
        self._fsync = fsync
        self._executor = executor or _default_executor
        self._lock = threading.RLock()
        self._events: List[SegmentEvent] = []

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def events(self) -> List[SegmentEvent]:
        with self._lock:
            return list(self._events)

    def content_path(self, identity: SegmentIdentity) -> Path:
        return self._query_directory(identity.query_id) / f"{identity.ordinal}.seg"

    def receipt_path(self, identity: SegmentIdentity) -> Path:
        return self._query_directory(identity.query_id) / f"{identity.ordinal}.json"

    def receive(
        self,
        identity: SegmentIdentity,
        content: bytes,
        *,
        ack_uri: str,
        ack_headers: Optional[Dict[str, Any]] = None,
        encoding: Optional[str] = None,
        acknowledge: bool = True,
        ack_sender: Optional[AckSender] = None,
    ) -> SegmentReceipt:
        """Write and register content, then acknowledge the original endpoint.

        ``ack_uri`` is the original acknowledgment endpoint of this segment.
        The receiver never derives an acknowledgment endpoint from the ordinal
        or from segment content.
        """
        if not isinstance(content, (bytes, bytearray)):
            raise TypeError("content must be bytes")
        content = bytes(content)
        digest = _digest(content)

        with self._lock:
            receipt = self._load_receipt(identity)
            if receipt is not None:
                if receipt.size != len(content) or receipt.sha256 != digest:
                    raise SegmentIdentityConflictError(
                        f"{identity} is already registered with different content"
                    )
                # The original registration and its original acknowledgment endpoint win.
                self._verify_content(receipt)
                if receipt.state == ReceiptState.ACK_CONFIRMED:
                    return receipt
            else:
                self._write_content(identity, content)
                self._record_event(ReceiptStage.WRITE, identity)
                receipt = SegmentReceipt(
                    identity=identity,
                    ack_uri=ack_uri,
                    size=len(content),
                    sha256=digest,
                    encoding=encoding,
                    ack_headers=_flatten_headers(ack_headers),
                    state=ReceiptState.RECEIVED,
                    updated_at=time.time(),
                )
                self._save_receipt(receipt)
                self._record_event(ReceiptStage.REGISTER, identity)

        if acknowledge:
            if ack_sender is not None or self._request is not None:
                return self._register_ack_request(identity, ack_sender, wait=True)
            # No acknowledgment transport is available here. The registration
            # stays RECEIVED and the caller can confirm it later through the
            # recorded original endpoint.
            return self._load_receipt(identity) or receipt
        return self._load_receipt(identity) or receipt

    def receive_segment(
        self,
        identity: SegmentIdentity,
        segment: Any,
        decoder: Any = None,
        *,
        encoding: Optional[str] = None,
        acknowledge: bool = True,
        ack_sender: Optional[AckSender] = None,
    ) -> Tuple[SegmentReceipt, Optional[List[List[Any]]]]:
        """Download, decode, write, register, and acknowledge one segment.

        The data is downloaded exactly once and the same bytes are decoded and
        persisted. ``decoder`` needs a ``decode_data(data, metadata)`` method,
        such as :class:`~trino.client.SegmentDecoder`.
        """
        self._record_event(ReceiptStage.READ, identity)
        content = segment.data
        rows = None
        if decoder is not None:
            rows = decoder.decode_data(content, segment.metadata)
            self._record_event(ReceiptStage.DECODE, identity)

        sender = ack_sender
        if sender is None:
            sender = getattr(segment, "send_acknowledgment", None)

        receipt = self.receive(
            identity,
            content,
            ack_uri=segment.ack_uri,
            ack_headers=getattr(segment, "headers", None),
            encoding=encoding or getattr(segment, "encoding", None),
            acknowledge=acknowledge,
            ack_sender=sender,
        )
        return receipt, rows

    def confirm(
        self,
        identity: SegmentIdentity,
        ack_sender: Optional[AckSender] = None,
        *,
        wait: bool = True,
    ) -> Any:
        """Acknowledge a registered segment after verifying its local content.

        With ``wait=False`` a :class:`~concurrent.futures.Future` is returned.
        """
        return self._register_ack_request(identity, ack_sender, wait=wait)

    def confirm_async(
        self,
        identity: SegmentIdentity,
        ack_sender: Optional[AckSender] = None,
    ) -> Future:
        return self._register_ack_request(identity, ack_sender, wait=False)

    def _register_ack_request(
        self,
        identity: SegmentIdentity,
        ack_sender: Optional[AckSender],
        *,
        wait: bool,
        verify: bool = True,
    ) -> Any:
        with self._lock:
            receipt = self._load_receipt(identity)
            if receipt is None:
                raise SegmentNotRegisteredError(f"{identity} has no local registration")
            if verify:
                self._verify_content(receipt)
                self._record_event(ReceiptStage.VERIFY, identity)
            if receipt.state == ReceiptState.ACK_CONFIRMED:
                return receipt
            if ack_sender is None:
                ack_sender = self._default_ack_sender(receipt.ack_uri, receipt.ack_headers)
            if ack_sender is None:
                raise SegmentReceiverError(
                    f"no acknowledgment sender available for {identity}; the original segment "
                    "endpoint must be supplied"
                )
            # Record the attempt before the request can run. An acknowledgment
            # that gets no definite result stays ACK_UNKNOWN and is retryable.
            receipt.state = ReceiptState.ACK_UNKNOWN
            receipt.ack_attempts += 1
            attempt = receipt.ack_attempts
            receipt.ack_status = None
            receipt.last_error = None
            self._save_receipt(receipt)
            self._record_event(ReceiptStage.ACK, identity)

        if wait:
            return self._run_ack(identity, attempt, ack_sender)
        return self._executor.submit(self._run_ack, identity, attempt, ack_sender)

    def _run_ack(
        self,
        identity: SegmentIdentity,
        attempt: int,
        ack_sender: AckSender,
    ) -> SegmentReceipt:
        try:
            response = ack_sender()
        except Exception as error:
            return self._finish_ack(identity, attempt, ReceiptState.ACK_UNKNOWN, error=str(error))

        status = getattr(response, "status_code", None)
        ok = getattr(response, "ok", None)
        if ok is None:
            ok = isinstance(status, int) and 200 <= status < 300
        if ok:
            return self._finish_ack(identity, attempt, ReceiptState.ACK_CONFIRMED, status=status)
        return self._finish_ack(
            identity,
            attempt,
            ReceiptState.ACK_FAILED,
            status=status,
            error=f"acknowledgment returned status {status}",
        )

    def reconcile(
        self,
        identity: SegmentIdentity,
        ack_sender: Optional[AckSender] = None,
        *,
        retry_failed: bool = False,
    ) -> SegmentReceipt:
        """Recover one identity without downloading or writing it again.

        The local registration is loaded first and the content is verified
        against its size and digest. Only after that check passes is the exact
        acknowledgment recorded in the original registration retried.
        """
        with self._lock:
            receipt = self._load_receipt(identity)
            if receipt is None:
                raise SegmentNotRegisteredError(f"{identity} has no local registration and must not be acknowledged")
            self._verify_content(receipt)
            self._record_event(ReceiptStage.VERIFY, identity)
            if receipt.state == ReceiptState.ACK_CONFIRMED:
                return receipt
            if receipt.state == ReceiptState.ACK_FAILED and not retry_failed:
                return receipt
        return self._register_ack_request(identity, ack_sender, wait=True, verify=False)

    def recover(
        self,
        identity: SegmentIdentity,
        ack_sender: Optional[AckSender] = None,
        *,
        retry_failed: bool = False,
    ) -> SegmentReceipt:
        return self.reconcile(identity, ack_sender, retry_failed=retry_failed)

    def get_receipt(self, identity: SegmentIdentity) -> Optional[SegmentReceipt]:
        with self._lock:
            return self._load_receipt(identity)

    def list_receipts(self, query_id: str) -> List[SegmentReceipt]:
        """List registrations for a query in actual segment order."""
        directory = self._query_directory(query_id)
        if not directory.exists():
            return []
        receipts = []
        for path in directory.glob("*.json"):
            if not path.stem.isdigit():
                continue
            try:
                data = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            receipts.append(SegmentReceipt.from_dict(data))
        return sorted(receipts, key=lambda receipt: receipt.identity.ordinal)

    def next_ordinal(self, query_id: str) -> int:
        receipts = self.list_receipts(query_id)
        return receipts[-1].identity.ordinal + 1 if receipts else 0

    def note_read(self, identity: SegmentIdentity) -> None:
        self._record_event(ReceiptStage.READ, identity)

    def note_decode(self, identity: SegmentIdentity) -> None:
        self._record_event(ReceiptStage.DECODE, identity)

    def _query_directory(self, query_id: str) -> Path:
        return self._directory / urllib.parse.quote(query_id, safe="")

    def _write_content(self, identity: SegmentIdentity, content: bytes) -> None:
        self._atomic_write(self.content_path(identity), content)

    def _atomic_write(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
        try:
            with open(temporary, "xb") as file:
                file.write(data)
                file.flush()
                if self._fsync:
                    os.fsync(file.fileno())
            os.replace(temporary, path)
            if self._fsync:
                self._fsync_directory(path.parent)
        except BaseException:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _load_receipt(self, identity: SegmentIdentity) -> Optional[SegmentReceipt]:
        path = self.receipt_path(identity)
        if not path.exists():
            return None
        return SegmentReceipt.from_dict(json.loads(path.read_text("utf-8")))

    def _save_receipt(self, receipt: SegmentReceipt) -> None:
        receipt.updated_at = time.time()
        self._atomic_write(self.receipt_path(receipt.identity), json.dumps(receipt.to_dict()).encode("utf-8"))

    def _verify_content(self, receipt: SegmentReceipt) -> None:
        path = self.content_path(receipt.identity)
        if not path.exists():
            raise SegmentContentMismatchError(f"registered content for {receipt.identity} is missing")
        digest = _digest_file(path)
        if path.stat().st_size != receipt.size or digest != receipt.sha256:
            raise SegmentContentMismatchError(f"registered content for {receipt.identity} does not match")

    def _default_ack_sender(
        self,
        ack_uri: str,
        ack_headers: Dict[str, str],
    ) -> Optional[AckSender]:
        if self._request is None:
            return None
        return lambda: self._request._get(
            ack_uri,
            headers=ack_headers,
            timeout=self._ack_timeout,
        )

    def _finish_ack(
        self,
        identity: SegmentIdentity,
        attempt: int,
        state: ReceiptState,
        *,
        status: Optional[int] = None,
        error: Optional[str] = None,
    ) -> SegmentReceipt:
        with self._lock:
            receipt = self._load_receipt(identity)
            if receipt is None:
                raise SegmentNotRegisteredError(f"{identity} has no local registration")
            if receipt.ack_attempts != attempt:
                # A callback from an older attempt or an older batch arrived
                # late. It must not overwrite the current registration.
                return receipt
            receipt.state = state
            receipt.ack_status = status
            receipt.last_error = error
            self._save_receipt(receipt)
            self._record_event(ReceiptStage(state.value), identity)
            return receipt

    def _record_event(self, stage: Any, identity: SegmentIdentity) -> None:
        name = stage.value if isinstance(stage, Enum) else str(stage)
        with self._lock:
            self._events.append(SegmentEvent(name, identity, time.monotonic()))


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _flatten_headers(headers: Optional[Dict[str, Any]]) -> Dict[str, str]:
    if not headers:
        return {}
    flattened: Dict[str, str] = {}
    for key, value in headers.items():
        if isinstance(value, (list, tuple)):
            if len(value) != 1:
                raise ValueError(f"Header '{key}' contains multiple values: {value}")
            flattened[key] = value[0]
        else:
            flattened[key] = value
    return flattened
