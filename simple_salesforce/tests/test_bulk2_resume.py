"""Tests for the resumable, page-verified Bulk 2.0 download.

These tests drive the new entry point with a scripted local HTTP double
that models the failure modes from the task specification:

* truncation at a UTF-8 / quoted-CRLF boundary followed by a same-version
  re-fetch with different chunking (prefix append resume);
* a re-fetch whose prefix diverges halfway through while carrying a
  plausible-looking next locator (no stitching of two prefixes);
* a complete page with an unterminated quote;
* a complete page whose real row count disagrees with the service count;
* a legitimate zero-row terminal page;
* state reopening with receipt re-verification and hiding of in-flight
  pages;
* regression coverage for the legacy ``SFBulk2Type.download`` path.
"""

import csv as csv_module
import io
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import requests

from simple_salesforce import tests as sf_tests
from simple_salesforce.api import Salesforce
from simple_salesforce.bulk2 import (
    ColumnDelimiter,
    LineEnding,
    ResumablePageDownloader,
    _Bulk2Client,
    inspect_csv_page_file,
    iter_csv_page_rows,
    parse_query_page_headers,
)
from simple_salesforce.exceptions import (
    SalesforceBulk2DownloadStateError,
    SalesforceBulk2RecordCountMismatch,
    SalesforceBulk2UnterminatedQuote,
    SalesforceBulk2PagePrefixDivergence,
    SalesforceBulkV2LoadError,
)

# pylint: disable=line-too-long,missing-docstring,too-many-lines


CRLF_PAGE_TRICKY = (
    b'"Id","Name","Note"\r\n'
    b'"001","Ada","caf\xc3\xa9 \xe4\xb8\xad\r\n'
    b'inside quoted CRLF"\r\n'
    b'"002","Bob","dup-row"\r\n'
    b'"002","Bob","dup-row"\r\n'
)
# Byte offset of the CRLF that sits inside the quoted Note field right
# after the UTF-8 character ``中`` (E4 B8 AD).
TRICKY_CUT = CRLF_PAGE_TRICKY.index(b"\r\ninside quoted")

CRLF_PAGE_TWO_ROWS = (
    b'"Id","Name"\r\n'
    b'"a01","Alice"\r\n'
    b'"a02","Bob"\r\n'
)

CRLF_PAGE_ONE_ROW = (
    b'"Id","Name"\r\n'
    b'"a03","Carol \xe4\xb8\xad"\r\n'
)

CRLF_TERMINAL_ONE_ROW = (
    b'"Id","Name"\r\n'
    b'"z99","Zed"\r\n'
)

HEADER_ONLY_CRLF = b'"Id","Name"\r\n'

LEGACY_PAGE = (
    b'"Id","Name"\n'
    b'"001","Alice"\n'
    b'"002","Bob"\n'
)


def page_headers(
        locator: str = "",
        count: int = 0,
        version: Optional[str] = None,
        version_header: str = "Sforce-Page-Version",
        ) -> Dict[str, str]:
    headers = {"Sforce-NumberOfRecords": str(count)}
    headers["Sforce-Locator"] = locator if locator else "null"
    if version is not None:
        headers[version_header] = version
    return headers


class ScriptedResponse:
    """Minimal ``requests.Response`` stand-in with scripted chunks."""

    def __init__(
            self,
            chunks: Optional[List[bytes]] = None,
            headers: Optional[Dict[str, str]] = None,
            status_code: int = 200,
            raise_after_chunks: Optional[int] = None,
            error: Optional[BaseException] = None,
            json_payload: Any = None,
            ) -> None:
        self._chunks = list(chunks or [])
        self.headers = headers or {}
        self.status_code = status_code
        self._raise_after_chunks = raise_after_chunks
        self._error = error
        self._json_payload = json_payload
        self.closed = False

    def json(self, **_kwargs: Any) -> Any:
        if self._json_payload is not None:
            return self._json_payload
        return json.loads(b"".join(self._chunks).decode("utf-8"))

    def iter_content(self, chunk_size: int = 1024):
        for index, chunk in enumerate(self._chunks, start=1):
            yield chunk
            if (
                    self._raise_after_chunks is not None and
                    index >= self._raise_after_chunks
                    ):
                raise self._error or requests.exceptions.ConnectionError(
                    "simulated network truncation"
                    )

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "ScriptedResponse":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


class ScriptedSession:
    """Local double that scripts Bulk 2.0 HTTP interactions."""

    proxies: Dict[str, str] = {}

    def __init__(
            self,
            page_scripts: Optional[List[Any]] = None,
            job_states: Optional[List[str]] = None,
            job_id: str = "Job-1",
            ) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.page_scripts = list(page_scripts or [])
        self.job_states = list(job_states or [])
        self.job_id = job_id

    def request(
            self,
            method: str,
            url: str,
            headers: Optional[Dict[str, str]] = None,
            params: Optional[Dict[str, Any]] = None,
            **_kwargs: Any,
            ) -> ScriptedResponse:
        call = {
            "method": method,
            "url": url,
            "params": dict(params or {}),
            "headers": headers,
            }
        self.calls.append(call)

        if method == "POST" and url.rstrip("/").endswith("/jobs/query"):
            return ScriptedResponse(json_payload={
                "id": self.job_id,
                "state": "UploadComplete",
                "operation": "query",
                })

        if method == "GET" and re.search(r"/jobs/query/[^/]+$", url):
            state = self.job_states.pop(0) if self.job_states else \
                "JobComplete"
            return ScriptedResponse(json_payload={
                "id": self.job_id,
                "state": state,
                })

        if url.endswith("/results"):
            if not self.page_scripts:
                raise AssertionError(
                    f"No scripted page response for {url} "
                    f"(calls so far: {self.calls!r})"
                    )
            script = self.page_scripts.pop(0)
            if callable(script):
                script = script(call)
            return script

        raise AssertionError(f"ScriptedSession got unexpected request: "
                             f"{method} {url}")

    def result_calls(self) -> List[Dict[str, Any]]:
        return [call for call in self.calls if call["url"].endswith(
            "/results")]


def make_client(session: ScriptedSession) -> _Bulk2Client:
    return _Bulk2Client(
        "Contact",
        "https://na15.salesforce.com/services/data/v52.0/jobs/",
        {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {sf_tests.SESSION_ID}",
            },
        session,  # type: ignore[arg-type]
        )


def make_downloader(
        tmp_path: Path,
        session: ScriptedSession,
        state_dir: Optional[str] = None,
        **kwargs: Any,
        ) -> ResumablePageDownloader:
    return ResumablePageDownloader(
        make_client(session),
        "Job-1",
        state_dir or str(tmp_path / "state"),
        **kwargs,
        )


def read_manifest(state_dir: Path) -> Dict[str, Any]:
    return json.loads((state_dir / "state.json").read_text(encoding="utf-8"))


def test_header_parsing_uses_version_credential_candidates():
    headers = {
        "Sforce-Locator": "LOC-7",
        "Sforce-NumberOfRecords": "12",
        "X-Custom-Page-Version": "v-xyz",
        }
    parsed = parse_query_page_headers(headers)
    assert parsed.locator == "LOC-7"
    assert parsed.number_of_records == 12
    assert parsed.version == "v-xyz"
    assert parsed.version_header == "X-Custom-Page-Version"

    null_locator = parse_query_page_headers(
        page_headers("", 0, "pv")
    )
    assert null_locator.locator == ""
    assert null_locator.version == "pv"


def test_inspector_ranges_reconstruct_each_logical_record(tmp_path):
    raw = tmp_path / "page.csv"
    raw.write_bytes(CRLF_PAGE_TRICKY)
    report = inspect_csv_page_file(raw, line_ending=LineEnding.CRLF)
    assert report.record_count == 3
    assert report.unterminated_quote_offset is None
    assert report.header_byte_range == (0, len(b'"Id","Name","Note"\r\n'))
    expected_slices = [
        CRLF_PAGE_TRICKY[start:end]
        for start, end in [report.header_byte_range]
        + list(report.record_byte_ranges)
        ]
    assert b"".join(expected_slices) == CRLF_PAGE_TRICKY
    rows = list(iter_csv_page_rows(raw, line_ending=LineEnding.CRLF))
    assert rows == [
        ["Id", "Name", "Note"],
        ["001", "Ada", "café 中\r\ninside quoted CRLF"],
        ["002", "Bob", "dup-row"],
        ["002", "Bob", "dup-row"],
        ]


def test_resume_after_truncation_same_version_different_chunking(
        tmp_path,
        ):
    prefix = CRLF_PAGE_TRICKY[:TRICKY_CUT]
    assert prefix.endswith("中".encode("utf-8"))
    assert CRLF_PAGE_TRICKY[TRICKY_CUT:TRICKY_CUT + 2] == b"\r\n"

    # The re-fetch slices the same bytes at completely different,
    # crossing boundaries (one boundary straddles the stored prefix end).
    retry_chunks = [
        CRLF_PAGE_TRICKY[:TRICKY_CUT - 4],
        CRLF_PAGE_TRICKY[TRICKY_CUT - 4:TRICKY_CUT + 25],
        CRLF_PAGE_TRICKY[TRICKY_CUT + 25:],
        ]
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[prefix],
            headers=page_headers("LOC-2", 3, "pv-1"),
            raise_after_chunks=1,
            ),
        ScriptedResponse(
            chunks=retry_chunks,
            headers=page_headers("LOC-2", 3, "pv-1"),
            ),
        ScriptedResponse(
            chunks=[CRLF_TERMINAL_ONE_ROW],
            headers=page_headers("", 1, "pv-2"),
            ),
        ])
    events: List[Dict[str, Any]] = []
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    downloader.on_event = events.append

    first = downloader.download_next_page()
    assert first is not None
    assert first.index == 0
    assert first.request_locator == ""
    assert first.locator == "LOC-2"
    assert first.number_of_records == 3
    assert first.record_count == 3
    assert first.version == "pv-1"
    assert first.version_header == "Sforce-Page-Version"
    assert first.resumed is True
    assert first.attempts == 2
    assert first.divergences == []
    assert Path(first.raw_file).read_bytes() == CRLF_PAGE_TRICKY

    rows = list(iter_csv_page_rows(
        first.raw_file, line_ending=LineEnding.CRLF
        ))
    assert rows[1] == ["001", "Ada", "café 中\r\ninside quoted CRLF"]
    # Two identical logical rows keep their original occurrence order.
    assert rows[2] == ["002", "Bob", "dup-row"]
    assert rows[3] == ["002", "Bob", "dup-row"]
    assert rows[2:] == [
        ["002", "Bob", "dup-row"],
        ["002", "Bob", "dup-row"],
        ]

    second = downloader.download_next_page()
    assert second is not None
    assert second.index == 1
    assert second.request_locator == "LOC-2"
    assert second.locator == ""
    assert second.record_count == 1
    assert downloader.finished is True

    result_calls = session.result_calls()
    assert len(result_calls) == 3
    assert result_calls[0]["params"].get("locator") is None
    assert result_calls[1]["params"].get("locator") is None
    assert result_calls[2]["params"]["locator"] == "LOC-2"

    pages_dir = tmp_path / "state" / "pages"
    leftover = [
        name for name in os.listdir(pages_dir)
        if name.endswith(".tmp") or name.endswith(".json")
        ]
    assert leftover == []
    assert sorted(os.listdir(pages_dir)) == [
        "page-0000.raw", "page-0001.raw"
        ]

    event_names = [
        event["event"] for event in events
        if event["event"] in ("page_truncated", "page_accepted")
        ]
    assert event_names == [
        "page_truncated", "page_accepted", "page_accepted"
        ]

    manifest = read_manifest(tmp_path / "state")
    assert manifest["finished"] is True
    assert manifest["current_locator"] == ""
    assert [page["index"] for page in manifest["pages"]] == [0, 1]
    assert manifest["config"]["line_ending"] == "CRLF"


def test_resume_works_when_truncation_splits_utf8_bytes(tmp_path):
    # Cut in the middle of the 3-byte UTF-8 sequence for ``中``.
    char_offset = CRLF_PAGE_TRICKY.index("中".encode("utf-8"))
    split_prefix = CRLF_PAGE_TRICKY[:char_offset + 1]
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[split_prefix],
            headers=page_headers("", 3, "pv-utf8"),
            raise_after_chunks=1,
            ),
        ScriptedResponse(
            chunks=[
                CRLF_PAGE_TRICKY[:char_offset + 12],
                CRLF_PAGE_TRICKY[char_offset + 12:],
                ],
            headers=page_headers("", 3, "pv-utf8"),
            ),
        ])
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    receipt = downloader.download_next_page()
    assert receipt is not None
    assert receipt.resumed is True
    assert Path(receipt.raw_file).read_bytes() == CRLF_PAGE_TRICKY
    rows = list(iter_csv_page_rows(
        receipt.raw_file, line_ending=LineEnding.CRLF
        ))
    assert rows[1][2].startswith("café 中\r\n")
    assert downloader.finished is True


def test_divergent_refetch_halfway_is_reported_and_page_refetched(tmp_path):
    # Page 0 is already accepted and must be unaffected by the later
    # divergence on the LOC-1 position.
    page0 = CRLF_PAGE_TWO_ROWS
    page1 = CRLF_PAGE_ONE_ROW
    divergence_offset = 18
    prefix_a = page1[:42]
    divergent_page1 = (
        page1[:divergence_offset]
        + b"X"
        + page1[divergence_offset + 1:]
    )
    assert divergent_page1[:divergence_offset] == \
        prefix_a[:divergence_offset]
    assert page1[divergence_offset] != divergent_page1[divergence_offset]

    session = ScriptedSession(page_scripts=[
        # Page 0: clean accepted page pointing at LOC-1.
        ScriptedResponse(
            chunks=[page0],
            headers=page_headers("LOC-1", 2, "v0"),
            ),
        # Page 1 attempt 1: truncated prefix A at LOC-1.
        ScriptedResponse(
            chunks=[prefix_a],
            headers=page_headers("LOC-REAL", 1, "v1"),
            raise_after_chunks=1,
            ),
        # Page 1 attempt 2: prefix matches until offset 18 then differs;
        # the response still carries a normal-looking next locator.
        ScriptedResponse(
            chunks=[
                divergent_page1[:12],
                divergent_page1[12:34],
                divergent_page1[34:],
                ],
            headers=page_headers("LOC-DECOY", 1, "v1"),
            ),
        # Page 1 attempt 3: fresh correct page from the same locator.
        ScriptedResponse(
            chunks=[page1],
            headers=page_headers("LOC-REAL", 1, "v1"),
            ),
        # Terminal page after LOC-REAL.
        ScriptedResponse(
            chunks=[HEADER_ONLY_CRLF],
            headers=page_headers("", 0, "v1-terminal"),
            ),
        ])
    events: List[Dict[str, Any]] = []
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    downloader.on_event = events.append

    accepted = list(downloader.run())
    assert len(accepted) == 3
    page0_receipt, page1_receipt, terminal_receipt = accepted

    # Verified previous page is untouched.
    assert page0_receipt.index == 0
    assert page0_receipt.request_locator == ""
    assert page0_receipt.locator == "LOC-1"
    assert Path(page0_receipt.raw_file).read_bytes() == page0

    # The divergent prefix was never stitched into the accepted page.
    assert page1_receipt.index == 1
    assert page1_receipt.request_locator == "LOC-1"
    assert page1_receipt.locator == "LOC-REAL"
    assert page1_receipt.record_count == 1
    assert page1_receipt.attempts == 3
    assert page1_receipt.resumed is False
    assert Path(page1_receipt.raw_file).read_bytes() == page1
    rows = list(iter_csv_page_rows(
        page1_receipt.raw_file, line_ending=LineEnding.CRLF
        ))
    assert rows == [["Id", "Name"], ["a03", "Carol 中"]]

    assert len(page1_receipt.divergences) == 1
    report = page1_receipt.divergences[0]
    assert report["kind"] == "page_prefix_divergence"
    assert report["reason"] == "bytes"
    assert report["offset"] == divergence_offset
    assert report["expected"] == [page1[divergence_offset]]
    assert report["actual"] == [ord("X")]
    assert report["request_locator"] == "LOC-1"
    assert report["reported_next_locator"] == "LOC-DECOY"
    assert report["reported_version"] == "v1"

    divergence_events = [
        event for event in events
        if event["event"] == "page_prefix_divergence"
        ]
    assert len(divergence_events) == 1
    assert divergence_events[0]["offset"] == divergence_offset

    # The decoy locator must not have become the continuation position;
    # it is only preserved as evidence inside the divergence report.
    manifest = read_manifest(tmp_path / "state")
    assert manifest["current_locator"] == ""
    page_locators = [page["locator"] for page in manifest["pages"]]
    assert page_locators == ["LOC-1", "LOC-REAL", ""]
    assert "LOC-DECOY" not in page_locators
    committed_divergence = manifest["pages"][1]["divergences"][0]
    assert committed_divergence["reported_next_locator"] == "LOC-DECOY"

    result_calls = session.result_calls()
    assert [call["params"].get("locator", "") for call in result_calls] == [
        "", "LOC-1", "LOC-1", "LOC-1", "LOC-REAL"
        ]


def test_receive_once_reports_first_divergence_offset(tmp_path):
    from simple_salesforce.bulk2 import _PrefixInfo

    good = CRLF_PAGE_ONE_ROW
    divergence_offset = 18
    prefix_bytes = good[:42]
    divergent = (
        good[:divergence_offset]
        + b"X"
        + good[divergence_offset + 1:]
    )
    tmp_raw = tmp_path / "page-direct.raw.tmp"
    tmp_raw.write_bytes(prefix_bytes)

    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[divergent[:12], divergent[12:34], divergent[34:]],
            headers=page_headers("LOC-DECOY", 1, "v1"),
            ),
        ])
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    prefix_info = _PrefixInfo(
        locator="LOC-1",
        bytes=len(prefix_bytes),
        version="v1",
        version_header="Sforce-Page-Version",
        )
    with pytest.raises(SalesforceBulk2PagePrefixDivergence) as exc_info:
        downloader._receive_once("LOC-1", str(tmp_raw), prefix_info)
    divergence = exc_info.value
    assert divergence.reason == "bytes"
    assert divergence.offset == divergence_offset
    assert divergence.expected == good[divergence_offset:divergence_offset + 1]
    assert divergence.actual == b"X"
    assert divergence.headers.locator == "LOC-DECOY"
    # The stale prefix file is left for the orchestrator to invalidate.
    assert tmp_raw.read_bytes() == prefix_bytes


def test_version_change_invalidates_prefix(tmp_path):
    good = CRLF_PAGE_ONE_ROW
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[good[:20]],
            headers=page_headers("LOC-NEXT", 1, "version-a"),
            raise_after_chunks=1,
            ),
        # Version credential changed: the stored prefix is voided before
        # any byte of this response is appended.
        ScriptedResponse(
            chunks=[good],
            headers=page_headers("LOC-NEXT", 1, "version-b"),
            ),
        # Fresh re-receive of the same locator after invalidation.
        ScriptedResponse(
            chunks=[good],
            headers=page_headers("LOC-NEXT", 1, "version-b"),
            ),
        ScriptedResponse(
            chunks=[HEADER_ONLY_CRLF],
            headers=page_headers("", 0, "version-b"),
            ),
        ])
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    receipts = list(downloader.run())
    tricky = receipts[0]
    assert tricky.locator == "LOC-NEXT"
    assert tricky.attempts == 3
    assert tricky.divergences[0]["reason"] == "version"
    assert tricky.divergences[0]["expected"] == "version-a"
    assert tricky.divergences[0]["actual"] == "version-b"
    assert Path(tricky.raw_file).read_bytes() == good
    assert receipts[1].record_count == 0
    assert downloader.finished is True


def test_fully_received_unterminated_quote_is_rejected(tmp_path):
    bad_page = b'"Id","Name"\r\n"1","abc\r\n'
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[bad_page],
            headers=page_headers("LOC-X", 1, "pv"),
            ),
        ])
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    with pytest.raises(SalesforceBulk2UnterminatedQuote) as exc_info:
        downloader.download_next_page()
    assert exc_info.value.offset == bad_page.index(b'"abc')
    assert downloader.receipts == []
    assert downloader.finished is False
    manifest = read_manifest(tmp_path / "state")
    assert manifest["pages"] == []
    pages_dir = tmp_path / "state" / "pages"
    assert (pages_dir / "page-0000.raw.tmp").exists()
    assert not (pages_dir / "page-0000.raw").exists()


def test_record_count_mismatch_is_rejected(tmp_path):
    page = CRLF_PAGE_TWO_ROWS  # exactly 2 data rows
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[page],
            headers=page_headers("LOC-X", 3, "pv"),
            ),
        ])
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    with pytest.raises(SalesforceBulk2RecordCountMismatch) as exc_info:
        downloader.download_next_page()
    error = exc_info.value
    assert error.service_count == 3
    assert error.actual_count == 2
    assert downloader.receipts == []
    assert read_manifest(tmp_path / "state")["pages"] == []


def test_legitimate_zero_row_terminal_page_is_accepted(tmp_path):
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[HEADER_ONLY_CRLF],
            headers=page_headers("", 0, "pv-zero"),
            ),
        ])
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    receipts = list(downloader.run())
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt.record_count == 0
    assert receipt.number_of_records == 0
    assert receipt.record_byte_ranges == []
    assert receipt.header_byte_range == [0, len(HEADER_ONLY_CRLF)]
    assert receipt.locator == ""
    assert receipt.version == "pv-zero"
    assert downloader.finished is True
    verification = downloader.verify_receipts()
    assert verification[0]["ok"] is True
    assert verification[0]["record_count"] == 0


def test_completely_empty_zero_row_page_is_accepted(tmp_path):
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[b""],
            headers=page_headers("null", 0, "pv-empty"),
            ),
        ])
    downloader = make_downloader(
        tmp_path, session, line_ending=LineEnding.CRLF
        )
    receipt = downloader.download_next_page()
    assert receipt is not None
    assert receipt.record_count == 0
    assert receipt.header_byte_range is None
    assert receipt.byte_length == 0
    assert receipt.locator == ""
    assert downloader.finished is True


def test_reopen_verifies_receipts_and_hides_in_flight_page(tmp_path):
    state_dir = str(tmp_path / "state")
    page1_prefix = CRLF_PAGE_ONE_ROW[:42]

    session_a = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[CRLF_PAGE_TWO_ROWS],
            headers=page_headers("LOC-2", 2, "v0"),
            ),
        ScriptedResponse(
            chunks=[page1_prefix],
            headers=page_headers("LOC-3", 1, "v1"),
            raise_after_chunks=1,
            ),
        ])
    downloader_a = ResumablePageDownloader(
        make_client(session_a),
        "Job-1",
        state_dir,
        line_ending=LineEnding.CRLF,
        chunk_size=1234,
        max_page_attempts=1,
        )
    first = downloader_a.download_next_page()
    assert first is not None and first.locator == "LOC-2"
    with pytest.raises(SalesforceBulkV2LoadError):
        downloader_a.download_next_page()

    assert [receipt.index for receipt in downloader_a.receipts] == [0]
    manifest = read_manifest(Path(state_dir))
    assert [page["index"] for page in manifest["pages"]] == [0]
    assert manifest["current_locator"] == "LOC-2"

    pages_dir = Path(state_dir) / "pages"
    assert (pages_dir / "page-0001.raw.tmp").exists()
    assert (pages_dir / "page-0001.partial.json").exists()
    assert not (pages_dir / "page-0001.raw").exists()

    # Reopened state exposes only accepted pages and can verify them.
    reopen_c = ResumablePageDownloader.load(
        state_dir, client=make_client(ScriptedSession())
        )
    assert [r.index for r in reopen_c.receipts] == [0]
    assert reopen_c.locator == "LOC-2"
    assert reopen_c.finished is False
    checks = reopen_c.verify_receipts()
    assert len(checks) == 1 and checks[0]["ok"] is True
    assert checks[0]["record_count"] == 2

    # A new process/session resumes the persisted prefix with the same
    # version and different chunking, then accepts the second page.
    session_b = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[
                CRLF_PAGE_ONE_ROW[:19],
                CRLF_PAGE_ONE_ROW[19:],
                ],
            headers=page_headers("", 1, "v1"),
            ),
        ])
    reopen_b = ResumablePageDownloader.load(
        state_dir, client=make_client(session_b)
        )
    assert reopen_b.locator == "LOC-2"
    # Batch/runtime configuration is frozen in the state and restored.
    assert reopen_b.chunk_size == 1234
    assert reopen_b.max_page_attempts == 1
    second = reopen_b.download_next_page()
    assert second is not None
    assert second.index == 1
    assert second.request_locator == "LOC-2"
    assert second.resumed is True
    assert second.version == "v1"
    assert Path(second.raw_file).read_bytes() == CRLF_PAGE_ONE_ROW
    assert reopen_b.finished is True

    checks = reopen_b.verify_receipts()
    assert [item["record_count"] for item in checks] == [2, 1]
    assert all(item["ok"] for item in checks)

    # Reopening again needs no network: run() is empty and receipts verify.
    reopen_d = ResumablePageDownloader.load(state_dir)
    assert reopen_d.client is None
    assert reopen_d.finished is True
    assert list(reopen_d.run()) == []
    assert all(item["ok"] for item in reopen_d.verify_receipts())


def test_load_missing_state_raises(tmp_path):
    with pytest.raises(SalesforceBulk2DownloadStateError):
        ResumablePageDownloader.load(str(tmp_path / "nope"))


def test_state_rejects_job_id_mismatch(tmp_path):
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[CRLF_PAGE_TWO_ROWS],
            headers=page_headers("", 2, "v0"),
            ),
        ])
    downloader = make_downloader(tmp_path, session)
    downloader.download_next_page()
    with pytest.raises(SalesforceBulk2DownloadStateError):
        ResumablePageDownloader(
            make_client(ScriptedSession()),
            "Job-Different",
            str(tmp_path / "state"),
            )


def test_receipt_supports_mapping_and_attribute_aliases(tmp_path):
    session = ScriptedSession(page_scripts=[
        ScriptedResponse(
            chunks=[CRLF_PAGE_TWO_ROWS],
            headers=page_headers("LOC-NEXT", 2, "pv"),
            ),
        ])
    downloader = make_downloader(tmp_path, session)
    receipt = downloader.download_next_page()
    assert receipt is not None
    assert receipt.job == "Job-1"
    assert receipt.next_locator == "LOC-NEXT"
    assert receipt.page_version == "pv"
    assert receipt.byte_ranges == receipt.record_byte_ranges
    assert receipt["job"] == "Job-1"
    assert receipt["next_locator"] == "LOC-NEXT"
    assert receipt["page_version"] == "pv"
    assert receipt["number_of_records"] == 2
    assert receipt["record_count"] == 2
    assert receipt.get("does-not-exist", "default") == "default"
    assert receipt.to_dict()["record_byte_ranges"] == \
        receipt.record_byte_ranges


def test_clientless_download_requires_client(tmp_path):
    downloader = ResumablePageDownloader(
        None, "Job-1", str(tmp_path / "state")
        )
    with pytest.raises(SalesforceBulk2DownloadStateError):
        downloader.download_next_page()


def test_salesforce_entry_point_end_to_end(tmp_path):
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    session = ScriptedSession(
        page_scripts=[
            ScriptedResponse(
                chunks=[CRLF_PAGE_TRICKY],
                headers=page_headers("", 3, "pv-e2e"),
                ),
            ],
        job_states=["InProgress", "JobComplete"],
        )
    client = Salesforce(
        session_id=sf_tests.SESSION_ID,
        instance_url=sf_tests.INSTANCE_URL,
        session=session,  # type: ignore[arg-type]
        version="52.0",
        )
    receipts = client.bulk2.Contact.download_resumable(
        "SELECT Id, Name, Note FROM Contact",
        str(out_dir),
        state_dir=str(tmp_path / "e2e-state"),
        line_ending=LineEnding.CRLF,
        wait=0,
        )
    assert len(receipts) == 1
    assert receipts[0].record_count == 3
    assert receipts[0].locator == ""
    assert Path(receipts[0].raw_file).read_bytes() == CRLF_PAGE_TRICKY
    assert any(
        call["method"] == "POST" and call["url"].endswith("/jobs/query")
        for call in session.calls
        )
    assert any(
        call["method"] == "GET" and "/jobs/query/Job-1" in call["url"]
        for call in session.calls
        )
    assert len(session.result_calls()) == 1

    # resume_download reopens the state through the live client.
    reopened = client.bulk2.Contact.resume_download(
        str(tmp_path / "e2e-state")
        )
    assert reopened.finished is True
    assert len(reopened.receipts) == 1
    assert all(item["ok"] for item in reopened.verify_receipts())


def test_legacy_download_still_works(tmp_path):
    out_dir = tmp_path / "legacy"
    out_dir.mkdir()
    session = ScriptedSession(
        page_scripts=[
            ScriptedResponse(
                chunks=[LEGACY_PAGE],
                headers={
                    "Sforce-NumberOfRecords": "2",
                    "Sforce-Locator": "null",
                    },
                ),
            ],
            job_states=["JobComplete"],
        )
    client = Salesforce(
        session_id=sf_tests.SESSION_ID,
        instance_url=sf_tests.INSTANCE_URL,
        session=session,  # type: ignore[arg-type]
        version="52.0",
        )
    results = client.bulk2.Contact.download(
        "SELECT Id, Name FROM Contact",
        str(out_dir),
        wait=0,
        )
    assert len(results) == 1
    assert results[0]["number_of_records"] == 2
    assert results[0]["locator"] == ""
    assert os.path.isfile(results[0]["file"])
    assert Path(results[0]["file"]).read_bytes() == LEGACY_PAGE


@pytest.mark.parametrize("delimiter", [
    ColumnDelimiter.COMMA, ColumnDelimiter.PIPE, ColumnDelimiter.TAB,
    ColumnDelimiter.SEMICOLON,
    ])
@pytest.mark.parametrize("line_ending", [LineEnding.LF, LineEnding.CRLF])
def test_inspector_matches_logical_rows_for_configs(
        tmp_path, delimiter, line_ending):
    from simple_salesforce.bulk2 import _delimiter_char, _count_csv

    dl = _delimiter_char[delimiter]
    le = "\r\n" if line_ending is LineEnding.CRLF else "\n"
    rows = [
        {"id": "1", "text": "plain"},
        {"id": "2", "text": 'has "quotes" and' + dl + "delimiter"},
        {"id": "3", "text": "line1" + le + "line2"},
        {"id": "4", "text": "utf-8 中文 é"},
        ]
    buffer = io.StringIO()
    writer = csv_module.DictWriter(
        buffer,
        fieldnames=["id", "text"],
        delimiter=dl,
        lineterminator=le,
        quoting=csv_module.QUOTE_MINIMAL,
        )
    writer.writeheader()
    writer.writerows(rows)
    data = buffer.getvalue()
    raw = data.encode("utf-8")
    path = tmp_path / "config-page.csv"
    path.write_bytes(raw)

    report = inspect_csv_page_file(
        path,
        column_delimiter=delimiter,
        line_ending=line_ending,
        )
    assert report.record_count == len(rows)
    assert report.unterminated_quote_offset is None
    assert _count_csv(
        data=data,
        skip_header=True,
        line_ending=line_ending,
        column_delimiter=delimiter,
        ) == len(rows)
    parsed = list(iter_csv_page_rows(
        path,
        column_delimiter=delimiter,
        line_ending=line_ending,
        ))
    assert [row[1] for row in parsed[1:]] == [row["text"] for row in rows]
