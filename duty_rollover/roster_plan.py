#!/usr/bin/env python3
"""Reference rolling-window duty planner for Radicale (GSB1109-PERSONAL-63314).

This module is a *client-side* reference implementation of the trade-off
scheme described in ``SCHEME.md``.  It talks to Radicale only through the
existing CalDAV endpoints:

* ``REPORT {DAV:}sync-collection`` for the per-collection change cursor
  (Radicale token form ``http://radicale.org/ns/sync/<sha256>``);
* ``REPORT {urn:ietf:params:xml:ns:caldav}calendar-query`` with a narrow
  ``C:time-range`` and ``C:expand`` for window-scoped, server-expanded
  occurrences;
* ``PROPFIND`` with ``CS:getctag`` as an independent cross-check of the
  change number.

Nothing here reads Radicale's storage files.  Every verdict is backed by a
real HTTP response whose raw body and request descriptor are persisted in
the evidence ledger, so a decision can be replayed from the artifacts.

The module uses only the Python standard library for HTTP/XML/JSON plus
``vobject`` (already a Radicale dependency) for reading the expanded
calendar payloads.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import http.client
import json
import os
import socket
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Sequence, Tuple

import vobject

DAV = "DAV:"
CALDAV = "urn:ietf:params:xml:ns:caldav"
CALENDAR_SERVER = "http://calendarserver.org/ns/"

C_DAV_RESPONSE = "{%s}response" % DAV
C_DAV_HREF = "{%s}href" % DAV
C_DAV_PROPSTAT = "{%s}propstat" % DAV
C_DAV_STATUS = "{%s}status" % DAV
C_DAV_PROP = "{%s}prop" % DAV
C_DAV_GETETAG = "{%s}getetag" % DAV
C_DAV_SYNC_TOKEN = "{%s}sync-token" % DAV
C_DAV_ERROR = "{%s}error" % DAV
C_DAV_VALID_SYNC_TOKEN = "{%s}valid-sync-token" % DAV
C_CALENDAR_DATA = "{%s}calendar-data" % CALDAV
C_CS_GETCTAG = "{%s}getctag" % CALENDAR_SERVER

UTC = dt.timezone.utc


# ---------------------------------------------------------------------------
# Time windows
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Window:
    """Half-open UTC week window ``[start, end)`` (Monday 00:00 -> next Monday)."""

    wid: str
    start: dt.datetime
    end: dt.datetime
    label: str

    @classmethod
    def week(cls, monday: dt.date, wid: Optional[str] = None,
             label: Optional[str] = None) -> "Window":
        start = dt.datetime.combine(monday, dt.time.min, tzinfo=UTC)
        end = start + dt.timedelta(days=7)
        if wid is None:
            wid = monday.strftime("%Y-W%V")
        if label is None:
            sunday = monday + dt.timedelta(days=6)
            label = "%s..%s" % (monday.isoformat(), sunday.isoformat())
        return cls(wid, start, end, label)

    def ical(self, value: dt.datetime) -> str:
        return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")

    def span_days(self) -> float:
        return (self.end - self.start).total_seconds() / 86400.0


# The three weeks used by the scenario.  2026-12-07 is a Monday.
W0 = Window.week(dt.date(2026, 12, 7), wid="W0",
                  label="old week 2026-12-07..2026-12-13 (cached Sunday report)")
W1 = Window.week(dt.date(2026, 12, 14), wid="W1",
                  label="new week 2026-12-14..2026-12-20 (publish target)")
W2 = Window.week(dt.date(2026, 12, 21), wid="W2",
                  label="week-after-next 2026-12-21..2026-12-27 (empty set)")


# ---------------------------------------------------------------------------
# XML request builders (literal prefixes keep the wire shape explicit)
# ---------------------------------------------------------------------------

def sync_collection_xml(token: Optional[str] = None) -> bytes:
    # A <D:prop> is required for Radicale to emit per-change D:response
    # elements: with no prop at all the sync report returns only the current
    # sync-token (the server skips xml_item_response when found_props and
    # not_found_props are both empty).  D:getetag is the usual cheap prop.
    prop_xml = "    <D:prop>\r\n      <D:getetag/>\r\n    </D:prop>\r\n"
    if token:
        body = (
            '<?xml version="1.0" encoding="utf-8"?>\r\n'
            '<D:sync-collection xmlns:D="DAV:">\r\n'
            + prop_xml +
            "  <D:sync-token>%s</D:sync-token>\r\n"
            "</D:sync-collection>\r\n" % token)
    else:
        # Bootstrap cursor: no sync-token element at all.  Radicale then
        # returns the current token plus every present href as changes.
        body = (
            '<?xml version="1.0" encoding="utf-8"?>\r\n'
            '<D:sync-collection xmlns:D="DAV:">\r\n'
            + prop_xml +
            "</D:sync-collection>\r\n")
    return body.encode("utf-8")


def calendar_query_xml(window: Window, expand: bool = True) -> bytes:
    expand_xml = ""
    if expand:
        expand_xml = (
            '      <C:calendar-data>\r\n'
            '        <C:expand start="%s" end="%s"/>\r\n'
            "      </C:calendar-data>\r\n"
            % (window.ical(window.start), window.ical(window.end)))
    else:
        expand_xml = "      <C:calendar-data/>\r\n"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\r\n'
        '<C:calendar-query xmlns:D="DAV:" '
        'xmlns:C="urn:ietf:params:xml:ns:caldav">\r\n'
        '  <D:prop>\r\n'
        "    <D:getetag/>\r\n"
        + expand_xml +
        "  </D:prop>\r\n"
        '  <C:filter>\r\n'
        '    <C:comp-filter name="VCALENDAR">\r\n'
        '      <C:comp-filter name="VEVENT">\r\n'
        '        <C:time-range start="%s" end="%s"/>\r\n'
        '      </C:comp-filter>\r\n'
        '    </C:comp-filter>\r\n'
        '  </C:filter>\r\n'
        "</C:calendar-query>\r\n"
        % (window.ical(window.start), window.ical(window.end))
    ).encode("utf-8")


def propfind_ctag_xml() -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\r\n'
        '<D:propfind xmlns:D="DAV:" '
        'xmlns:CS="http://calendarserver.org/ns/">\r\n'
        "  <D:prop>\r\n"
        "    <CS:getctag/>\r\n"
        "    <D:sync-token/>\r\n"
        "  </D:prop>\r\n"
        "</D:propfind>\r\n").encode("utf-8")


# ---------------------------------------------------------------------------
# HTTP client with an explicit request ledger
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class CallRecord:
    seq: int
    category: str
    run: str
    method: str
    path: str
    status: Optional[int]
    elapsed_ms: int
    request_sha256: str
    response_sha256: Optional[str]
    response_bytes: int
    error: Optional[str]
    request_body: Optional[str] = None
    request_headers: Dict[str, str] = dataclasses.field(default_factory=dict)

    def to_json(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


class HttpClient:
    """Tiny http.client wrapper that records every issued request."""

    def __init__(self, host: str, port: int, default_timeout: float = 5.0):
        self.host = host
        self.port = port
        self.default_timeout = default_timeout
        self.calls: List[CallRecord] = []
        self._seq = 0

    def request(self, method: str, path: str, body: Optional[bytes] = None,
                headers: Optional[Dict[str, str]] = None,
                timeout: Optional[float] = None, category: str = "plan",
                run: str = "") -> Tuple[Optional[int], Dict[str, str], bytes,
                                       Optional[str], CallRecord]:
        self._seq += 1
        seq = self._seq
        req_headers = {"Content-Type": "application/xml; charset=utf-8"}
        if body is not None and method == "PUT":
            req_headers["Content-Type"] = "text/calendar; charset=utf-8"
        if headers:
            req_headers.update(headers)
        started = time.monotonic()
        status: Optional[int] = None
        resp_headers: Dict[str, str] = {}
        payload = b""
        error: Optional[str] = None
        try:
            conn = http.client.HTTPConnection(
                self.host, self.port,
                timeout=self.default_timeout if timeout is None else timeout)
            try:
                conn.request(method, path, body=body, headers=req_headers)
                response = conn.getresponse()
                status = response.status
                resp_headers = {k: v for k, v in response.getheaders()}
                payload = response.read()
            finally:
                conn.close()
        except (socket.timeout, TimeoutError) as exc:
            error = "timeout: %s" % exc
        except (OSError, http.client.HTTPException) as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        record = CallRecord(
            seq=seq, category=category, run=run, method=method, path=path,
            status=status, elapsed_ms=elapsed_ms,
            request_sha256=hashlib.sha256(body or b"").hexdigest(),
            response_sha256=hashlib.sha256(payload).hexdigest() if payload
            else None,
            response_bytes=len(payload), error=error,
            request_body=body.decode("utf-8", "replace") if body else None,
            request_headers=dict(req_headers))
        self.calls.append(record)
        return status, resp_headers, payload, error, record


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class Occurrence:
    start: str
    end: str
    summary: str
    uid: str
    recurrence_id: Optional[str]
    href: str = ""

    def key(self) -> Tuple[str, str, Optional[str]]:
        return (self.uid, self.start, self.recurrence_id)


@dataclasses.dataclass
class WindowResult:
    collection: str
    window: Window
    status: Optional[int]
    coverage: str  # covered | empty | timeout | error | http-error
    error: Optional[str]
    hrefs: List[str]
    etags: Dict[str, str]
    occurrences: List[Occurrence]
    raw_body: bytes
    call_seq: int
    evidence_id: str = ""


def _ics_datetime(value: Any) -> Optional[dt.datetime]:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min, tzinfo=UTC)
    return None


def parse_expanded_calendar(body: bytes) -> Tuple[List[str], Dict[str, str],
                                                 List[Occurrence]]:
    """Parse a 207 calendar-query response with expanded calendar-data."""
    root = ET.fromstring(body)
    hrefs: List[str] = []
    etags: Dict[str, str] = {}
    occurrences: List[Occurrence] = []
    for response in root.findall(C_DAV_RESPONSE):
        href_el = response.find(C_DAV_HREF)
        href = href_el.text if href_el is not None and href_el.text else ""
        if href:
            hrefs.append(href)
        etag = None
        calendar_text = None
        for propstat in response.findall(C_DAV_PROPSTAT):
            status_el = propstat.find(C_DAV_STATUS)
            status_code = 0
            if status_el is not None and status_el.text:
                try:
                    status_code = int(status_el.text.split()[1])
                except (IndexError, ValueError):
                    status_code = 0
            prop_el = propstat.find(C_DAV_PROP)
            if prop_el is None or status_code != 200:
                continue
            etag_el = prop_el.find(C_DAV_GETETAG)
            if etag_el is not None and etag_el.text:
                etag = etag_el.text.strip()
            data_el = prop_el.find(C_CALENDAR_DATA)
            if data_el is not None and data_el.text:
                calendar_text = data_el.text
        if etag and href:
            etags[href] = etag
        if not calendar_text:
            continue
        try:
            calendar = vobject.readOne(calendar_text)
        except Exception as exc:  # noqa: BLE001 - evidence must survive parse
            raise ValueError("cannot parse expanded calendar for %s: %s"
                             % (href, exc)) from exc
        for vevent in getattr(calendar, "vevent_list", []):
            uid = ""
            if hasattr(vevent, "uid") and vevent.uid.value:
                uid = str(vevent.uid.value)
            summary = ""
            if hasattr(vevent, "summary") and vevent.summary.value:
                summary = str(vevent.summary.value)
            start = _ics_datetime(getattr(vevent, "dtstart").value) \
                if hasattr(vevent, "dtstart") else None
            end = None
            if hasattr(vevent, "dtend"):
                end = _ics_datetime(vevent.dtend.value)
            if end is None and start is not None and hasattr(vevent, "duration"):
                end = start + vevent.duration.value
            if start is None:
                continue
            recurrence_id = None
            if hasattr(vevent, "recurrence_id") and \
                    vevent.recurrence_id.value is not None:
                rid = _ics_datetime(vevent.recurrence_id.value)
                recurrence_id = rid.strftime("%Y%m%dT%H%M%SZ") if rid \
                    else str(vevent.recurrence_id.value)
            if end is None:
                end = start + dt.timedelta(hours=1)
            occurrences.append(Occurrence(
                start=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                summary=summary, uid=uid, recurrence_id=recurrence_id,
                href=href))
    return hrefs, etags, occurrences


def parse_sync_response(body: bytes, status: int
                        ) -> Tuple[Optional[str], List[str], Optional[str]]:
    """Return ``(token, changed_hrefs, error_kind)`` for a sync REPORT."""
    if status == 403:
        kind = "other-403"
        try:
            root = ET.fromstring(body)
            if root.find(".//" + C_DAV_VALID_SYNC_TOKEN) is not None or \
                    C_DAV_VALID_SYNC_TOKEN in {c.tag for c in root.iter()}:
                kind = "valid-sync-token"
        except ET.ParseError:
            if b"valid-sync-token" in body:
                kind = "valid-sync-token"
        return None, [], kind
    if status != 207:
        return None, [], "http-%s" % status
    root = ET.fromstring(body)
    token_el = root.find(C_DAV_SYNC_TOKEN)
    token = token_el.text.strip() if token_el is not None and token_el.text \
        else None
    changes: List[str] = []
    for response in root.findall(C_DAV_RESPONSE):
        href_el = response.find(C_DAV_HREF)
        if href_el is not None and href_el.text:
            changes.append(href_el.text)
    return token, changes, None


def parse_ctag(body: bytes) -> Optional[str]:
    root = ET.fromstring(body)
    for el in root.iter(C_CS_GETCTAG):
        if el.text and el.text.strip():
            return el.text.strip()
    return None


# ---------------------------------------------------------------------------
# Evidence ledger (persisted, replayable)
# ---------------------------------------------------------------------------

class Ledger:
    def __init__(self, store_dir: str):
        self.store_dir = os.path.abspath(store_dir)
        self.evidence_dir = os.path.join(self.store_dir, "raw")
        self.reports_dir = os.path.join(self.store_dir, "reports")
        os.makedirs(self.evidence_dir, exist_ok=True)
        os.makedirs(self.reports_dir, exist_ok=True)
        self.path = os.path.join(self.store_dir, "ledger.json")
        self.data: Dict[str, Any] = {
            "schema": "duty-rollover-evidence/1",
            "created_at": dt.datetime.now(UTC).isoformat(),
            "cursors": {},
            "evidence": [],
            "sync_evidence": [],
            "runs": [],
        }
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                self.data = json.load(f)

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2,
                      sort_keys=True)
        os.replace(tmp, self.path)

    def cursor(self, collection: str) -> Optional[str]:
        return self.data["cursors"].get(collection, {}).get("token")

    def set_cursor(self, collection: str, token: str, run: str,
                   verdict: str) -> None:
        self.data["cursors"][collection] = {
            "token": token, "updated_run": run, "verdict": verdict,
            "updated_at": dt.datetime.now(UTC).isoformat()}

    def add_run(self, run_id: str, target_window: str, note: str = "") -> None:
        if not any(r["run_id"] == run_id for r in self.data["runs"]):
            self.data["runs"].append({
                "run_id": run_id, "target_window": target_window,
                "note": note,
                "started_at": dt.datetime.now(UTC).isoformat()})
            self.save()

    def save_raw(self, evidence_id: str, body: bytes) -> str:
        filename = evidence_id.replace("/", "__").strip("_") + ".xml"
        path = os.path.join(self.evidence_dir, filename)
        with open(path, "wb") as f:
            f.write(body)
        return os.path.relpath(path, self.store_dir)

    def add_window_evidence(self, result: WindowResult, run: str,
                            decision: str, supersedes: Optional[str] = None
                            ) -> Dict[str, Any]:
        evidence_id = "%s/%s/%s" % (run, result.collection.strip("/"),
                                    result.window.wid)
        raw_rel = self.save_raw(evidence_id, result.raw_body)
        record = {
            "evidence_id": evidence_id,
            "run": run,
            "collection": result.collection,
            "window_id": result.window.wid,
            "window_start": result.window.start.isoformat(),
            "window_end": result.window.end.isoformat(),
            "window_span_days": result.window.span_days(),
            "decision": decision,
            "status": result.status,
            "coverage": result.coverage,
            "error": result.error,
            "call_seq": result.call_seq,
            "raw_body_file": raw_rel,
            "raw_body_sha256": hashlib.sha256(result.raw_body).hexdigest(),
            "raw_body_bytes": len(result.raw_body),
            "hrefs": result.hrefs,
            "etags": result.etags,
            "occurrences": [dataclasses.asdict(o) for o in result.occurrences],
            "supersedes": supersedes,
            "recorded_at": dt.datetime.now(UTC).isoformat(),
        }
        self.data["evidence"].append(record)
        self.save()
        return record

    def add_sync_evidence(self, run: str, collection: str, attempt: int,
                          sent_token: Optional[str], status: Optional[int],
                          token: Optional[str], changes: Sequence[str],
                          error_kind: Optional[str], raw_body: bytes,
                          call_seq: int) -> Dict[str, Any]:
        evidence_id = "%s/%s/sync-%d" % (run, collection.strip("/"), attempt)
        raw_rel = self.save_raw(evidence_id, raw_body)
        record = {
            "evidence_id": evidence_id,
            "run": run,
            "collection": collection,
            "attempt": attempt,
            "sent_token_sha256": hashlib.sha256(
                (sent_token or "").encode()).hexdigest() or None,
            "status": status,
            "response_token": token,
            "changes": list(changes),
            "error_kind": error_kind,
            "call_seq": call_seq,
            "raw_body_file": raw_rel,
            "raw_body_sha256": hashlib.sha256(raw_body).hexdigest(),
            "recorded_at": dt.datetime.now(UTC).isoformat(),
        }
        self.data["sync_evidence"].append(record)
        self.save()
        return record

    def write_report(self, filename: str, text: str) -> str:
        path = os.path.join(self.reports_dir, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return os.path.relpath(path, self.store_dir)

    def window_records(self, collection: str,
                       window_id: str) -> List[Dict[str, Any]]:
        return [e for e in self.data["evidence"]
                if e["collection"] == collection and e["window_id"] == window_id]

    def latest_window_record(self, collection: str,
                              window_id: str) -> Optional[Dict[str, Any]]:
        records = self.window_records(collection, window_id)
        return records[-1] if records else None


# ---------------------------------------------------------------------------
# Planner state machine
# ---------------------------------------------------------------------------

class Planner:
    """Per-collection, scope-isolated rolling reconciliation."""

    def __init__(self, client: HttpClient, ledger: Ledger):
        self.client = client
        self.ledger = ledger

    # -- low level endpoint calls -----------------------------------------

    def sync(self, collection: str, run: str,
             token: Optional[str] = None) -> Dict[str, Any]:
        """One sync-collection call.

        Returns a dict with ``outcome`` in
        ``bootstrap | unchanged | changed | dead-token | timeout | error``.
        """
        attempt = len([e for e in self.ledger.data["sync_evidence"]
                       if e["collection"] == collection]) + 1
        body = sync_collection_xml(token)
        status, _headers, payload, error, call = self.client.request(
            "REPORT", collection, body=body,
            headers={"Content-Type": "application/xml; charset=utf-8"},
            category="plan", run=run)
        if error is not None or status is None:
            result = {"outcome": "timeout" if error and
                      error.startswith("timeout") else "error",
                      "status": status, "token": token, "changes": [],
                      "error": error, "call": call}
            self.ledger.add_sync_evidence(
                run, collection, attempt, token, status, None, [],
                result["outcome"], payload, call.seq)
            return result
        token_out, changes, error_kind = parse_sync_response(payload, status)
        if error_kind == "valid-sync-token":
            outcome = "dead-token"
        elif error_kind:
            outcome = "error"
        elif not token_out:
            outcome = "error"
        elif token is None:
            # No cursor was sent: this is a bootstrap/re-bootstrap call and
            # the server answers with the current token and full membership.
            outcome = "bootstrap"
        elif token_out == token and not changes:
            # The token is a content-addressed hash of all history etags;
            # equality with the sent cursor plus an empty delta is the
            # server's proof that resource state is unchanged.
            outcome = "unchanged"
        else:
            outcome = "changed"
        self.ledger.add_sync_evidence(
            run, collection, attempt, token, status, token_out, changes,
            error_kind, payload, call.seq)
        if token_out and outcome in ("bootstrap", "unchanged", "changed"):
            self.ledger.set_cursor(collection, token_out, run, outcome)
        return {"outcome": outcome, "status": status, "token": token_out,
                "changes": changes, "error": error_kind, "call": call}

    def query_window(self, collection: str, window: Window, run: str,
                     decision: str, headers: Optional[Dict[str, str]] = None,
                     timeout: Optional[float] = None
                     ) -> WindowResult:
        body = calendar_query_xml(window)
        status, _headers, payload, error, call = self.client.request(
            "REPORT", collection, body=body,
            headers={"Content-Type": "application/xml; charset=utf-8",
                     **(headers or {})},
            timeout=timeout, category="plan", run=run)
        if error is not None or status is None:
            coverage = "timeout" if error and error.startswith("timeout") \
                else "error"
            result = WindowResult(collection, window, status, coverage, error,
                                  [], {}, [], payload, call.seq)
            result.evidence_id = "%s/%s/%s" % (
                run, collection.strip("/"), window.wid)
            self.ledger.add_window_evidence(result, run, decision)
            return result
        if status != 207:
            result = WindowResult(collection, window, status, "http-error",
                                   "HTTP %s" % status, [], {}, [], payload,
                                   call.seq)
            result.evidence_id = "%s/%s/%s" % (
                run, collection.strip("/"), window.wid)
            self.ledger.add_window_evidence(result, run, decision)
            return result
        hrefs, etags, occurrences = parse_expanded_calendar(payload)
        coverage = "empty" if not occurrences else "covered"
        result = WindowResult(collection, window, status, coverage, None,
                               hrefs, etags, occurrences, payload, call.seq)
        result.evidence_id = "%s/%s/%s" % (
            run, collection.strip("/"), window.wid)
        self.ledger.add_window_evidence(result, run, decision)
        return result

    def get_ctag(self, collection: str, category: str = "probe",
                 run: str = "") -> Tuple[Optional[int], Optional[str],
                                         Optional[str]]:
        status, _h, payload, error, _call = self.client.request(
            "PROPFIND", collection, body=propfind_ctag_xml(),
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": "0"},
            category=category, run=run)
        if status != 207:
            return status, None, error
        return status, parse_ctag(payload), None

    # -- the weekly rolling advance ---------------------------------------

    def advance_week(self, run: str, collection: str, target: Window,
                     prior_windows: Sequence[Window] = (),
                     query_overrides: Optional[Dict[Tuple[str, str], Dict[
                         str, Any]]] = None) -> Dict[str, Any]:
        """Run one normal weekly advance for one collection.

        Protocol (see SCHEME.md):
          1. sync-collection with the saved cursor (one request);
          2. issue exactly one narrow query for ``target``;
          3. if the delta names resources with evidence in earlier covered
             windows, re-query precisely those windows (gap re-fetch);
          4. a dead cursor is escalated to :meth:`reopen_collection`;
          5. transport/timeout failures leave an UNVERIFIED gap.
        """
        query_overrides = query_overrides or {}
        key_base = (collection, target.wid)
        saved_token = self.ledger.cursor(collection)
        sync_result = self.sync(collection, run, token=saved_token)
        outcome = sync_result["outcome"]
        summary: Dict[str, Any] = {
            "collection": collection, "run": run,
            "sync_outcome": outcome, "queries": [], "extra_windows": [],
            "gap": False, "adopt_prior": False}

        if outcome in ("timeout", "error"):
            summary["gap"] = True
            summary["reason"] = "cursor request failed: %s" % sync_result[
                "error"]
            return summary
        if outcome == "dead-token":
            reopen = self.reopen_collection(
                run, collection, windows=list(prior_windows) + [target],
                reason="sync token rejected (valid-sync-token)")
            summary["reopen"] = reopen
            summary["gap"] = any(q.coverage in ("timeout", "error",
                                                "http-error")
                                 for q in reopen["results"])
            return summary

        # The cursor response itself proves whether stored resource state
        # moved.  When unchanged, every earlier window evidence is adoptable
        # *as historical coverage*; only the new window must be queried,
        # because recurrence expansion depends on the window.
        if outcome == "unchanged":
            summary["adopt_prior"] = True

        windows_to_query: List[Window] = [target]
        if outcome == "changed":
            changed_set = set(sync_result["changes"])
            extra: List[Window] = []
            for window in prior_windows:
                record = self.ledger.latest_window_record(
                    collection, window.wid)
                if not record:
                    continue
                refs = set(record.get("hrefs", []))
                if refs & changed_set:
                    extra.append(window)
            windows_to_query = extra + [target]
            summary["extra_windows"] = [w.wid for w in extra]

        for window in windows_to_query:
            override = query_overrides.get((collection, window.wid), {})
            result = self.query_window(
                collection, window, run,
                decision="new-window" if window is target else
                "delta-gap-requery",
                headers=override.get("headers"),
                timeout=override.get("timeout"))
            summary["queries"].append(self._query_summary(result))
            if result.coverage in ("timeout", "error", "http-error"):
                summary["gap"] = True
                summary["reason"] = result.error
        return summary

    def reopen_collection(self, run: str, collection: str,
                          windows: Sequence[Window],
                          reason: str) -> Dict[str, Any]:
        """Recover a collection whose change number is dead.

        One bootstrap ``sync-collection`` without a token re-establishes the
        cursor and the full href membership (bodies are NOT downloaded).
        Then every relied-on narrow window referencing the collection is
        re-queried.  Other collections are never touched by this call.
        """
        bootstrap = self.sync(collection, run, token=None)
        results: List[WindowResult] = []
        for window in windows:
            result = self.query_window(
                collection, window, run,
                decision="dead-token-rescan:%s" % reason)
            results.append(result)
        return {
            "collection": collection, "reason": reason,
            "bootstrap_outcome": bootstrap["outcome"],
            "bootstrap_token": bootstrap["token"],
            "bootstrap_changes": bootstrap["changes"],
            "results": [self._query_summary(r) for r in results],
            "raw_results": results}

    def gap_reopen(self, run: str, collection: str,
                   window: Window) -> WindowResult:
        """Re-fetch exactly one previously failed narrow window."""
        return self.query_window(collection, window, run,
                                 decision="targeted-gap-reopen")

    @staticmethod
    def _query_summary(result: WindowResult) -> Dict[str, Any]:
        return {
            "window": result.window.wid, "status": result.status,
            "coverage": result.coverage, "error": result.error,
            "n_occurrences": len(result.occurrences),
            "evidence_id": result.evidence_id}


# ---------------------------------------------------------------------------
# Roster rendering with strict collection scope
# ---------------------------------------------------------------------------

COLLECTION_TITLES = {
    "/duty-fixed/": "A 固定重复班集合 duty-fixed（原件不变，滚动出真实发生）",
    "/duty-move/": "B 移例外集合 duty-move（单次例外跨周移动）",
    "/duty-empty/": "C 确认为空集合 duty-empty（W2 已查覆盖）",
    "/duty-timeout/": "D 超时对照集合 duty-timeout（未查明=缺口，不计零）",
    "/duty-rescan/": "E 失效变更编号集合 duty-rescan（周一→周三 + 重开）",
}


def build_roster_markdown(ledger: Ledger, run_id: str, window: Window,
                         title: str) -> Tuple[str, Dict[str, Any]]:
    """Render the roster for one window from the *latest* evidence per coll.

    The merge key always starts with ``collection``; rows from one collection
    can never fill a gap in another, even when SUMMARY strings are identical.
    """
    lines: List[str] = []
    lines.append("# %s" % title)
    lines.append("")
    lines.append("- 窗口（半开 UTC）：`%s` → `%s`（%s）" % (
        window.start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        window.end.strftime("%Y-%m-%dT%H:%M:%SZ"), window.label))
    lines.append("- 证据运行：`%s`；账本：`%s`" % (
        run_id, os.path.relpath(ledger.path, ledger.store_dir)))
    lines.append("- 身份键：`(collection, href/UID, occurrence start, "
                 "RECURRENCE-ID)`，跨集合同名绝不互相填补。")
    lines.append("")
    matrix: Dict[str, str] = {}
    all_rows: List[Dict[str, Any]] = []
    for collection, title_text in COLLECTION_TITLES.items():
        record = ledger.latest_window_record(collection, window.wid)
        lines.append("## %s" % title_text)
        lines.append("")
        if record is None:
            matrix[collection] = "NOT-QUERIED"
            lines.append("- 状态：`NOT-QUERIED`（本运行没有该窗口的证据）")
            lines.append("")
            continue
        coverage = record["coverage"]
        evidence_ref = record["evidence_id"]
        if coverage in ("timeout", "error", "http-error"):
            matrix[collection] = "UNVERIFIED(%s)" % coverage
            lines.append("- 状态：`UNVERIFIED`（%s；HTTP=%s，错误=%s）" % (
                coverage, record["status"], record["error"]))
            lines.append("- 处置：该集合本窗**不得记为零班**；保留缺口，"
                         "仅对该窄窗发起 `gap_reopen`。")
            lines.append("- 证据：`%s`（请求序号 %s，原始响应已存档）" % (
                evidence_ref, record["call_seq"]))
            lines.append("")
            continue
        if coverage == "empty":
            matrix[collection] = "CONFIRMED-EMPTY"
            lines.append("- 状态：`CONFIRMED-EMPTY`（HTTP 207，服务端已对"
                         "该精确窗口求值，0 个展开实例）")
            lines.append("- 覆盖依据：证据 `%s`，原始响应 `%s`，"
                         "sha256=`%s`。" % (
                             evidence_ref, record["raw_body_file"],
                             record["raw_body_sha256"][:16]))
            lines.append("")
            continue
        matrix[collection] = "CONFIRMED-SHIFTS(%d)" % len(record["occurrences"])
        lines.append("- 状态：`CONFIRMED-SHIFTS`（HTTP 207，%d 个展开实例；"
                     "证据 `%s`）" % (
                         len(record["occurrences"]), evidence_ref))
        lines.append("")
        lines.append("| 集合 | 时间(UTC) | 班名 SUMMARY | UID | "
                     "RECURRENCE-ID | 资源 ETag | 资源文件 |")
        lines.append("|---|---|---|---|---|---|---|")
        for occ in record["occurrences"]:
            etag = record["etags"].get(occ.get("href", ""), "") or "-"
            resource = occ.get("href", "").rsplit("/", 1)[-1] or "-"
            lines.append("| `%s` | %s → %s | %s | `%s` | %s | %s | %s |" % (
                collection, occ["start"][5:16].replace("T", " "),
                occ["end"][11:16],
                occ["summary"], occ["uid"],
                occ["recurrence_id"] or "-", etag, resource))
            all_rows.append({"collection": collection, **occ})
        lines.append("")
    lines.append("## 覆盖矩阵")
    lines.append("")
    lines.append("| 集合 | 窗口 %s 判定 |" % window.wid)
    lines.append("|---|---|")
    for collection, state in matrix.items():
        lines.append("| `%s` | `%s` |" % (collection, state))
    lines.append("")
    confirmed = [c for c, s in matrix.items() if s.startswith("CONFIRMED")]
    unknown = [c for c, s in matrix.items() if s.startswith("UNVERIFIED")]
    lines.append("- 已证实范围：%d 个集合；未查明缺口：%d 个集合。" % (
        len(confirmed), len(unknown)))
    lines.append("- 出表原则：只有 `CONFIRMED-SHIFTS` 行进入值班表；"
                 "`CONFIRMED-EMPTY` 是有依据的零班；`UNVERIFIED` 不是零。")
    lines.append("")
    return "\n".join(lines), {"matrix": matrix, "rows": all_rows}


def request_count_bound(n_collections: int, dead_cursors: int = 0,
                        extra_gap_windows: int = 0,
                        timeout_attempts_extra: int = 0) -> Dict[str, int]:
    """Upper-bound accounting for one weekly advance.

    Normal path per collection: 1 sync-collection + 1 narrow window query
    = 2 requests.  Remediation add-ons (each is a *narrow* request):
      * dead cursor: 1 rejected sync already spent + 1 bootstrap sync;
        the rejected call is part of the per-collection sync slot, so the
        add-on is 1 bootstrap plus ``m`` rescan queries replacing the single
        target query (net extra ``m`` over the base query when the target is
        among them);
      * each delta-triggered extra prior-window re-query;
      * each extra timeout retry attempt.
    The returned numbers are conservative maxima for the protocol shape.
    """
    base = 2 * n_collections
    total = (base + dead_cursors + extra_gap_windows +
             timeout_attempts_extra)
    return {"base_normal": base, "dead_cursor_bootstraps": dead_cursors,
            "extra_narrow_window_queries": extra_gap_windows,
            "extra_retry_attempts": timeout_attempts_extra,
            "upper_bound": total}
