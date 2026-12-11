#!/usr/bin/env python3
"""End-to-end, endpoint-level verification for the duty rollover scheme.

Boots the *real* Radicale WSGI application (the same code path the installed
server uses) behind a counting WSGI middleware on an ephemeral localhost
port, seeds five calendars with the exact narrative data, and drives
``roster_plan.Planner`` through:

  R0        baseline last week W0 (cached Sunday report + cursors)
  M1        move exception B: Mon W0 -> Wed W1
  R1        advance to W1: recurring master + moved exception + adoption
  M2        move exception E: Mon -> Wed inside W0; expire its sync token
  REOPEN-E  403 valid-sync-token -> empty-token bootstrap -> narrow rescan
  R2        advance to W2: confirmed-empty C, timeout control D, others
  R2-GAP    targeted one-window reopen for the timed-out D collection
  probes    PROPFIND getctag cross-check; dead old token re-check;
            whole-year query anti-pattern measurement

Run:  .venv/bin/python duty_rollover/verify_duty_rollover.py
Exit code is 0 only when every assertion holds.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import shutil
import socket
import socketserver
import sys
import threading
import time
import wsgiref.simple_server
import wsgiref.util
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import radicale  # noqa: E402
from radicale import app as radicale_app  # noqa: E402
from radicale import config as radicale_config  # noqa: E402
from roster_plan import (  # noqa: E402
    W0, W1, W2, CallRecord, HttpClient, Ledger, Planner, Window,
    build_roster_markdown, calendar_query_xml, parse_expanded_calendar,
    parse_sync_response, request_count_bound, sync_collection_xml,
)

OUT = HERE / "out"
STATE_DIR = OUT / "radicale-state"
STORE_DIR = OUT / "evidence-store"
REPORT_PATH = OUT / "VERIFICATION_REPORT.md"

COLLECTIONS = [
    "/duty-fixed/",
    "/duty-move/",
    "/duty-empty/",
    "/duty-timeout/",
    "/duty-rescan/",
]


# ---------------------------------------------------------------------------
# Calendar fixtures (UTC; all dates chosen against the 2026-12 calendar)
# ---------------------------------------------------------------------------

def vcal(*events: str) -> str:
    return (
        "BEGIN:VCALENDAR\n"
        "VERSION:2.0\n"
        "PRODID:-//GSB1109//Duty Rollover Verify//EN\n"
        "CALSCALE:GREGORIAN\n"
        + "".join(events)
        + "END:VCALENDAR\n")


def vevent(uid: str, summary: str, dtstart: str, dtend: str,
           rrule: Optional[str] = None, recurrence_id: Optional[str] = None,
           stamp: str = "20261201T000000Z") -> str:
    lines = ["BEGIN:VEVENT", "UID:%s" % uid, "DTSTAMP:%s" % stamp]
    if recurrence_id:
        lines.append("RECURRENCE-ID:%s" % recurrence_id)
    lines.append("DTSTART:%s" % dtstart)
    lines.append("DTEND:%s" % dtend)
    if rrule:
        lines.append("RRULE:%s" % rrule)
    lines.append("SUMMARY:%s" % summary)
    lines.append("END:VEVENT\n")
    return "\n".join(lines) + "\n"


RRULE_MO_WE = "FREQ=WEEKLY;BYDAY=MO,WE"
RRULE_MO = "FREQ=WEEKLY;BYDAY=MO"
RRULE_SA = "FREQ=WEEKLY;BYDAY=SA"

# A: fixed weekly Monday 08-16 shift named 值班.  Never modified.
FIXED_A = vcal(vevent(
    "duty-fixed", "值班", "20260105T080000Z", "20260105T160000Z",
    rrule=RRULE_MO))

# B initial (R0 state): MO/WE series 09-10 plus an override of the
# Mon 2026-12-07 instance moved to 14:00 the same day.
MOVE_B_R0 = vcal(
    vevent("duty-move", "机动班", "20260105T090000Z", "20260105T100000Z",
           rrule=RRULE_MO_WE),
    vevent("duty-move", "机动班", "20261207T140000Z", "20261207T150000Z",
           recurrence_id="20261207T090000Z"))

# B after M1: the exception now overrides the Wed 2026-12-16 (W1) slot at
# 14:00.  The W0 Monday slot reverts to the plain master occurrence.
MOVE_B_W1 = vcal(
    vevent("duty-move", "机动班", "20260105T090000Z", "20260105T100000Z",
           rrule=RRULE_MO_WE),
    vevent("duty-move", "机动班", "20261216T140000Z", "20261216T150000Z",
           recurrence_id="20261216T090000Z"))

# C: one past shift inside W0 only; W1 and W2 are genuinely empty.
EMPTY_C = vcal(vevent(
    "duty-empty-old", "历史班", "20261209T090000Z", "20261209T100000Z"))

# D: stable weekly Saturday inspection shift; W2 occurrence Sat 2026-12-26.
TIMEOUT_D = vcal(vevent(
    "duty-check", "巡检班", "20260103T090000Z", "20260103T100000Z",
    rrule=RRULE_SA))

# E initial: same SUMMARY 值班 as A (different collection!), MO/WE series,
# override of the W0 Monday instance at 10:00.
RESCAN_E_R0 = vcal(
    vevent("duty-rescan", "值班", "20260105T090000Z", "20260105T100000Z",
           rrule=RRULE_MO_WE),
    vevent("duty-rescan", "值班", "20261207T100000Z", "20261207T110000Z",
           recurrence_id="20261207T090000Z"))

# E after M2: the Monday exception moved to Wednesday 2026-12-09 at 14:00,
# still inside the cached old week W0.
RESCAN_E_MOVED = vcal(
    vevent("duty-rescan", "值班", "20260105T090000Z", "20260105T100000Z",
           rrule=RRULE_MO_WE),
    vevent("duty-rescan", "值班", "20261209T140000Z", "20261209T150000Z",
           recurrence_id="20261209T090000Z"))

SEED_RESOURCES: Dict[str, Tuple[str, str]] = {
    "/duty-fixed/": ("fixed.ics", FIXED_A),
    "/duty-move/": ("move.ics", MOVE_B_R0),
    "/duty-empty/": ("old.ics", EMPTY_C),
    "/duty-timeout/": ("check.ics", TIMEOUT_D),
    "/duty-rescan/": ("rescan.ics", RESCAN_E_R0),
}


# ---------------------------------------------------------------------------
# Counting + fault-injecting WSGI middleware and quiet threaded server
# ---------------------------------------------------------------------------

class FaultGate:
    def __init__(self) -> None:
        self.armed = False

    def arm(self) -> None:
        self.armed = True

    def disarm(self) -> None:
        self.armed = False


class CountingMiddleware:
    def __init__(self, app: Any, gate: FaultGate,
                 server_calls: List[Dict[str, Any]],
                 fault_mode: str = "504") -> None:
        self.app = app
        self.gate = gate
        self.server_calls = server_calls
        # "504": real socket transport sleeps and answers 504 (client times
        # out first). "raise": in-process transport raises socket.timeout so
        # the planner exercises its timeout branch without binding a port.
        self.fault_mode = fault_mode

    def __call__(self, environ: Dict[str, Any], start_response: Any):
        entry: Dict[str, Any] = {
            "seq": len(self.server_calls) + 1,
            "method": environ.get("REQUEST_METHOD"),
            "path": environ.get("PATH_INFO"),
            "fault_header": environ.get("HTTP_X_SCENARIO_FAULT"),
            "status": None,
            "transport": environ.get("duty.transport", "wsgi"),
        }
        self.server_calls.append(entry)

        if environ.get("HTTP_X_SCENARIO_FAULT") == "read-timeout" and \
                self.gate.armed:
            if self.fault_mode == "raise":
                entry["status"] = "TIMEOUT"
                raise socket.timeout("injected endpoint read timeout")
            # Simulate an endpoint that never answers inside the client
            # timeout.  The request is still counted as having reached the
            # server (entry appended above).
            time.sleep(0.9)

            def fault_start_response(status: str, headers: Any,
                                      exc_info: Any = None) -> None:
                entry["status"] = int(status.split()[0])
                start_response(status, headers, exc_info)

            fault_start_response("504 Gateway Timeout",
                                 [("Content-Length", "0")])
            return [b""]

        def counting_start_response(status: str, headers: Any,
                                    exc_info: Any = None) -> None:
            entry["status"] = int(status.split()[0])
            start_response(status, headers, exc_info)

        return self.app(environ, counting_start_response)


class InProcessClient:
    """Same request/ledger surface as ``HttpClient`` but calls the WSGI app
    directly (the transport Radicale's own BaseTest uses)."""

    def __init__(self, app: Any):
        self.app = app
        self.calls: List[CallRecord] = []
        self._seq = 0

    def request(self, method: str, path: str, body: Optional[bytes] = None,
                headers: Optional[Dict[str, str]] = None,
                timeout: Optional[float] = None, category: str = "plan",
                run: str = ""
                ) -> Tuple[Optional[int], Dict[str, str], bytes,
                           Optional[str], CallRecord]:
        self._seq += 1
        seq = self._seq
        req_headers = {"Content-Type": "application/xml; charset=utf-8"}
        if body is not None and method == "PUT":
            req_headers["Content-Type"] = "text/calendar; charset=utf-8"
        if headers:
            req_headers.update(headers)
        environ: Dict[str, Any] = {}
        wsgiref.util.setup_testing_defaults(environ)
        environ["REQUEST_METHOD"] = method.upper()
        environ["PATH_INFO"] = path
        environ["duty.transport"] = "inprocess"
        environ["wsgi.input"] = BytesIO(body or b"")
        environ["CONTENT_LENGTH"] = str(len(body or b""))
        for key, value in req_headers.items():
            upper = key.upper()
            if upper == "CONTENT-TYPE":
                environ["CONTENT_TYPE"] = value
            else:
                environ["HTTP_" + upper.replace("-", "_")] = value
        status: Optional[int] = None
        resp_headers: Dict[str, str] = {}
        payload = b""
        error: Optional[str] = None
        started = time.monotonic()

        def start_response(status_line: str, header_list: List[Tuple[str, str]],
                           exc_info: Any = None) -> None:
            nonlocal status, resp_headers
            status = int(status_line.split()[0])
            resp_headers = {k: v for k, v in header_list}

        try:
            chunks = list(self.app(environ, start_response))
            payload = b"".join(chunk if isinstance(chunk, bytes)
                               else str(chunk).encode() for chunk in chunks)
        except (socket.timeout, TimeoutError) as exc:
            error = "timeout: %s" % exc
        except (OSError, Exception) as exc:  # noqa: BLE001 - recorded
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


class QuietHandler(wsgiref.simple_server.WSGIRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        pass


class ThreadingWSGIServer(socketserver.ThreadingMixIn,
                          wsgiref.simple_server.WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

class Checks:
    def __init__(self) -> None:
        self.items: List[Tuple[str, bool, str]] = []

    def expect(self, name: str, condition: bool, detail: str = "") -> None:
        self.items.append((name, bool(condition), detail))
        print("  [%s] %s%s" % ("PASS" if condition else "FAIL", name,
                               (" -- " + detail) if detail and not condition
                               else ""))

    @property
    def passed(self) -> bool:
        return all(ok for _n, ok, _d in self.items)


def rows_for(ledger: Ledger, collection: str, wid: str) -> List[Dict[str, Any]]:
    record = ledger.latest_window_record(collection, wid)
    return record["occurrences"] if record else []


def find_row(rows: List[Dict[str, Any]], start_prefix: str,
             summary: Optional[str] = None) -> Optional[Dict[str, Any]]:
    for row in rows:
        if row["start"].startswith(start_prefix) and (
                summary is None or row["summary"] == summary):
            return row
    return None


def calls_for(http: HttpClient, run: str, category: Optional[str] = None
              ) -> List[Any]:
    return [c for c in http.calls if c.run == run and
            (category is None or c.category == category)]


# ---------------------------------------------------------------------------
# Main verification scenario
# ---------------------------------------------------------------------------

def run() -> int:
    print("== GSB1109-PERSONAL-63314 duty rollover endpoint verification ==")
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    STORE_DIR.mkdir(parents=True)
    rights_path = OUT / "rights"
    rights_path.write_text(
        "[all]\nuser: .*\ncollection: .*\npermissions: RrWw\n",
        encoding="utf-8")

    logging.getLogger("radicale").setLevel(logging.CRITICAL)
    radicale.log.logger.setLevel(logging.CRITICAL)

    configuration = radicale_config.load()
    configuration.update({
        "storage": {
            "filesystem_folder": str(STATE_DIR),
            "filesystem_fsync": False,
        },
        "auth": {"type": "none", "delay": "0.001"},
        "rights": {"type": "from_file", "file": str(rights_path)},
    }, "verify-duty-rollover", privileged=True)
    application = radicale_app.Application(configuration)

    gate = FaultGate()
    server_calls: List[Dict[str, Any]] = []
    server: Optional[Any] = None
    transport_mode = "inprocess"
    http: Any = None
    try:
        tcp_middleware = CountingMiddleware(application, gate, server_calls,
                                           fault_mode="504")
        server = wsgiref.simple_server.make_server(
            "127.0.0.1", 0, tcp_middleware,
            server_class=ThreadingWSGIServer,
            handler_class=QuietHandler)
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever,
                                         name="radicale-verify",
                                         daemon=True)
        server_thread.start()
        transport_mode = "http-tcp"
        http = HttpClient("127.0.0.1", port, default_timeout=5.0)
        print("Radicale WSGI app over real HTTP on 127.0.0.1:%d "
              "(temp storage %s)" % (port, STATE_DIR))
    except (PermissionError, OSError) as exc:
        # Sandboxes may forbid listening sockets.  Fall back to direct WSGI
        # invocation, exactly like radicale.tests.BaseTest does; the same
        # app, routing, storage and REPORT code paths are exercised.
        server = None
        middleware = CountingMiddleware(application, gate, server_calls,
                                        fault_mode="raise")
        http = InProcessClient(middleware)
        print("TCP bind unavailable (%s); using in-process WSGI transport "
              "(temp storage %s)" % (exc, STATE_DIR))
    ledger = Ledger(str(STORE_DIR))
    planner = Planner(http, ledger)
    checks = Checks()

    try:
        # -- Phase 0: create calendars and seed the narrative state --------
        print("\n[Phase seed] MKCALENDAR + PUT fixtures")
        for collection in COLLECTIONS:
            status, _h, _b, error, _rec = http.request(
                "MKCALENDAR", collection, body=b"",
                headers={"Content-Type": "application/xml; charset=utf-8"},
                category="seed", run="SEED")
            checks.expect("MKCALENDAR %s -> 201" % collection,
                          status == 201, "status=%s error=%s" % (status, error))
        for collection, (filename, text) in SEED_RESOURCES.items():
            path = collection + filename
            status, _h, _b, error, _rec = http.request(
                "PUT", path, body=text.encode("utf-8"),
                category="seed", run="SEED")
            checks.expect("PUT %s -> 201" % path, status == 201,
                          "status=%s error=%s" % (status, error))

        # -- Phase R0: baseline cached old week W0 -------------------------
        print("\n[Phase R0] baseline week W0 (bootstrap sync + narrow query)")
        ledger.add_run("R0", "W0", "baseline cached Sunday report")
        r0_summaries: Dict[str, Any] = {}
        for collection in COLLECTIONS:
            r0_summaries[collection] = planner.advance_week(
                "R0", collection, W0)
        roster_w0, merged_w0 = build_roster_markdown(
            ledger, "R0", W0, "旧周值班表 R0（2026-12-07..13，基线/可重读）")
        w0_report_rel = ledger.write_report("roster-W0.md", roster_w0)
        w0_report_path = STORE_DIR / w0_report_rel
        w0_report_hash_before = _sha256(w0_report_path.read_bytes())

        r0_plan_calls = calls_for(http, "R0", "plan")
        checks.expect("R0 issues exactly 10 plan requests (5 coll x (sync+"
                      "query))", len(r0_plan_calls) == 10,
                      "got %d" % len(r0_plan_calls))
        checks.expect("R0 every sync is a bootstrap",
                      all(s["sync_outcome"] == "bootstrap"
                          for s in r0_summaries.values()),
                      json.dumps({c: s["sync_outcome"]
                                  for c, s in r0_summaries.items()},
                                 ensure_ascii=False))

        a_w0 = rows_for(ledger, "/duty-fixed/", "W0")
        b_w0 = rows_for(ledger, "/duty-move/", "W0")
        c_w0 = rows_for(ledger, "/duty-empty/", "W0")
        d_w0 = rows_for(ledger, "/duty-timeout/", "W0")
        e_w0 = rows_for(ledger, "/duty-rescan/", "W0")
        checks.expect("R0 A fixed recurring Mon 2026-12-07 08:00 值班",
                      find_row(a_w0, "2026-12-07T08:00", "值班") is not None)
        checks.expect("R0 B old exception Mon 2026-12-07 14:00 机动班",
                      find_row(b_w0, "2026-12-07T14:00", "机动班") is not None)
        checks.expect("R0 C past Wed 2026-12-09 09:00 历史班",
                      find_row(c_w0, "2026-12-09T09:00", "历史班") is not None)
        checks.expect("R0 D Sat 2026-12-12 09:00 巡检班",
                      find_row(d_w0, "2026-12-12T09:00", "巡检班") is not None)
        checks.expect("R0 E cached Monday exception 2026-12-07 10:00 值班",
                      find_row(e_w0, "2026-12-07T10:00", "值班") is not None)
        r0_evidence_hashes = {
            e["evidence_id"]: e["raw_body_sha256"]
            for e in ledger.data["evidence"] if e["run"] == "R0"}

        # -- M1: B exception moves W0 Monday -> W1 Wednesday --------------
        print("\n[Mutation M1] PUT duty-move/move.ics (Mon W0 -> Wed W1)")
        status, _h, _b, error, _rec = http.request(
            "PUT", "/duty-move/move.ics", body=MOVE_B_W1.encode("utf-8"),
            category="mutation", run="M1")
        checks.expect("M1 PUT move.ics accepted (200/201/204)",
                      status in (200, 201, 204),
                      "status=%s error=%s" % (status, error))

        # -- Phase R1: advance to W1 --------------------------------------
        print("\n[Phase R1] advance to W1 (one new narrow window per coll)")
        ledger.add_run("R1", "W1", "publish next week")
        r1_summaries: Dict[str, Any] = {}
        for collection in COLLECTIONS:
            r1_summaries[collection] = planner.advance_week(
                "R1", collection, W1, prior_windows=[W0])
        roster_w1, merged_w1 = build_roster_markdown(
            ledger, "R1", W1, "新周值班表 R1（2026-12-14..20，含移来例外）")
        ledger.write_report("roster-W1.md", roster_w1)

        r1_plan_calls = calls_for(http, "R1", "plan")
        checks.expect("R1 issues exactly 11 plan requests (5 sync + 6 "
                      "queries; B re-queries W0)", len(r1_plan_calls) == 11,
                      "got %d" % len(r1_plan_calls))
        checks.expect("R1 A sync unchanged and prior W0 evidence adopted",
                      r1_summaries["/duty-fixed/"]["sync_outcome"] ==
                      "unchanged" and
                      r1_summaries["/duty-fixed/"]["adopt_prior"] is True)
        checks.expect("R1 A sync returned zero changes (the empty shape that "
                      "must NOT mean no shift)",
                      r1_summaries["/duty-fixed/"]["sync_outcome"] ==
                      "unchanged")
        a_w1 = rows_for(ledger, "/duty-fixed/", "W1")
        checks.expect("R1 A shows real Mon 2026-12-14 08:00 occurrence from "
                      "unchanged master",
                      find_row(a_w1, "2026-12-14T08:00", "值班") is not None)

        b_r1 = r1_summaries["/duty-move/"]
        b_sync_r1 = [e for e in ledger.data["sync_evidence"]
                      if e["run"] == "R1"
                      and e["collection"] == "/duty-move/"]
        checks.expect("R1 B sync reports changed move.ics",
                      b_r1["sync_outcome"] == "changed" and
                      len(b_sync_r1) == 1 and
                      b_sync_r1[0]["changes"] == ["/duty-move/move.ics"],
                      "outcome=%s evidence=%s" % (
                          b_r1["sync_outcome"],
                          [e["changes"] for e in b_sync_r1]))
        checks.expect("R1 B extra gap re-query is exactly W0",
                      b_r1["extra_windows"] == ["W0"],
                      str(b_r1["extra_windows"]))
        b_w1 = rows_for(ledger, "/duty-move/", "W1")
        b_w0_after = rows_for(ledger, "/duty-move/", "W0")
        checks.expect("R1 B W1 contains moved-in Wed 2026-12-16 14:00 机动班",
                      find_row(b_w1, "2026-12-16T14:00", "机动班") is not None)
        checks.expect("R1 B W1 keeps normal Mon 2026-12-14 09:00 instance",
                      find_row(b_w1, "2026-12-14T09:00", "机动班") is not None)
        checks.expect("R1 B W0 re-query no longer contains old Mon 14:00 "
                      "exception",
                      find_row(b_w0_after, "2026-12-07T14:00") is None and
                      find_row(b_w0_after, "2026-12-07T09:00") is not None)

        c_w1_record = ledger.latest_window_record("/duty-empty/", "W1")
        checks.expect("R1 C W1 is covered-empty with HTTP 207 evidence",
                      c_w1_record is not None and
                      c_w1_record["coverage"] == "empty" and
                      c_w1_record["status"] == 207 and
                      len(c_w1_record["occurrences"]) == 0)

        e_w1 = rows_for(ledger, "/duty-rescan/", "W1")
        checks.expect("R1 E W1 normal Mon 2026-12-14 09:00 值班",
                      find_row(e_w1, "2026-12-14T09:00", "值班") is not None)

        # Same-name isolation at R1: two 值班 rows from two collections.
        same_name = [r for r in merged_w1["rows"] if r["summary"] == "值班"]
        same_name_cols = sorted({r["collection"] for r in same_name})
        checks.expect("R1 same SUMMARY 值班 exists in A and E only",
                      same_name_cols == ["/duty-fixed/", "/duty-rescan/"],
                      str(same_name_cols))
        checks.expect("R1 A row time 08:00 and E row time 09:00 stay "
                      "distinct despite identical name",
                      find_row(a_w1, "2026-12-14T08:00", "值班") is not None and
                      find_row(e_w1, "2026-12-14T09:00", "值班") is not None)

        # Cross-endpoint change-number check: PROPFIND getctag on A must
        # equal the sync cursor the planner holds for A.
        ct_status, ctag, ct_error = planner.get_ctag(
            "/duty-fixed/", category="probe", run="PROBE-CTAG")
        a_cursor = ledger.cursor("/duty-fixed/")
        checks.expect("PROPFIND CS:getctag on A is 207 and equals sync "
                      "cursor", ct_status == 207 and ctag == a_cursor,
                      "status=%s ctag=%r cursor=%r err=%s"
                      % (ct_status, ctag, a_cursor, ct_error))

        # -- M2: E exception Mon->Wed inside W0 + cursor state expiry -----
        print("\n[Mutation M2] PUT duty-rescan/rescan.ics (Mon -> Wed W0) "
              "and expire sync token state")
        status, _h, _b, error, _rec = http.request(
            "PUT", "/duty-rescan/rescan.ics",
            body=RESCAN_E_MOVED.encode("utf-8"),
            category="mutation", run="M2")
        checks.expect("M2 PUT rescan.ics accepted",
                      status in (200, 201, 204),
                      "status=%s error=%s" % (status, error))

        e_old_token = ledger.cursor("/duty-rescan/")
        e_collection = next(iter(application._storage.discover(
            "/duty-rescan/")))
        token_folder = application._storage._get_collection_cache_subfolder(
            e_collection._filesystem_path, ".Radicale.cache", "sync-token")
        old_token_file = os.path.join(
            token_folder, e_old_token.rsplit("/", 1)[-1])
        checks.expect("E old sync-token state file exists before expiry",
                      os.path.exists(old_token_file), old_token_file)
        os.remove(old_token_file)
        checks.expect("E token state removed (simulates 30d max_sync_token_age"
                      " cleanup / cache loss)",
                      not os.path.exists(old_token_file))

        # -- Reopen E: stale cursor must be rejected with valid-sync-token -
        print("\n[Phase REOPEN-E] stale token 403 -> bootstrap -> narrow "
              "rescans W0+W1")
        ledger.add_run("REOPEN-E", "W0+W1",
                       "dead change number recovery for duty-rescan")
        dead_sync = planner.sync(
            "/duty-rescan/", "REOPEN-E", token=e_old_token)
        checks.expect("REOPEN-E stale token yields dead-token outcome",
                      dead_sync["outcome"] == "dead-token",
                      str(dead_sync["outcome"]))
        dead_evidence = ledger.data["sync_evidence"][-1]
        checks.expect("REOPEN-E HTTP status is 403 with D:valid-sync-token",
                      dead_evidence["status"] == 403 and
                      dead_evidence["error_kind"] == "valid-sync-token",
                      "status=%s kind=%s"
                      % (dead_evidence["status"],
                         dead_evidence["error_kind"]))

        # Independent raw re-check that the OLD token is still rejected
        # after recovery (probe, not part of the plan request bound).
        probe_status, _ph, probe_body, probe_err, _pc = http.request(
            "REPORT", "/duty-rescan/",
            body=sync_collection_xml(e_old_token),
            headers={"Content-Type": "application/xml; charset=utf-8"},
            category="probe", run="PROBE-OLD-TOKEN")
        _tok, _ch, kind = parse_sync_response(probe_body, probe_status or 0)
        checks.expect("PROBE old E token still rejected 403 "
                      "valid-sync-token after reopen",
                      probe_status == 403 and kind == "valid-sync-token",
                      "status=%s kind=%s err=%s"
                      % (probe_status, kind, probe_err))

        reopen = planner.reopen_collection(
            "REOPEN-E", "/duty-rescan/", [W0, W1],
            reason="stored sync token state expired")
        checks.expect("REOPEN-E bootstrap sync succeeds and lists "
                      "rescan.ics",
                      reopen["bootstrap_outcome"] == "bootstrap" and
                      any(h.endswith("/duty-rescan/rescan.ics")
                          for h in reopen["bootstrap_changes"]),
                      json.dumps(reopen["bootstrap_changes"],
                                 ensure_ascii=False))
        e_w0_new = rows_for(ledger, "/duty-rescan/", "W0")
        e_w1_new = rows_for(ledger, "/duty-rescan/", "W1")
        checks.expect("REOPEN-E W0 rescan shows moved Wed 2026-12-09 14:00 "
                      "值班",
                      find_row(e_w0_new, "2026-12-09T14:00", "值班")
                      is not None)
        checks.expect("REOPEN-E W0 rescan shows restored plain Mon "
                      "2026-12-07 09:00",
                      find_row(e_w0_new, "2026-12-07T09:00", "值班")
                      is not None)
        checks.expect("REOPEN-E W0 stale Mon 10:00 exception is gone",
                      find_row(e_w0_new, "2026-12-07T10:00") is None)
        checks.expect("REOPEN-E W1 adjacent window still confirmed Mon "
                      "2026-12-14 09:00",
                      find_row(e_w1_new, "2026-12-14T09:00", "值班")
                      is not None)
        reopen_calls = calls_for(http, "REOPEN-E", "plan")
        checks.expect("REOPEN-E plan cost exactly 4 requests (dead sync + "
                      "bootstrap sync + 2 narrow week queries)",
                      len(reopen_calls) == 4,
                      "got %d: %s" % (len(reopen_calls),
                                       [(c.method, c.path, c.status,
                                         c.error) for c in reopen_calls]))
        new_e_token = ledger.cursor("/duty-rescan/")
        checks.expect("REOPEN-E cursor advanced to a new token",
                      new_e_token is not None and new_e_token != e_old_token)

        # Other collections' prior evidence must be untouched by E's
        # reopen: compare R1 W1 evidence hashes and A report hash snapshot.
        a_r1_w1_hash = next(e["raw_body_sha256"]
                            for e in ledger.data["evidence"]
                            if e["evidence_id"] == "R1/duty-fixed/W1")
        a_r1_w1_file = next(e["raw_body_file"]
                             for e in ledger.data["evidence"]
                             if e["evidence_id"] == "R1/duty-fixed/W1")
        a_r1_w1_now = _sha256((STORE_DIR / a_r1_w1_file).read_bytes())
        checks.expect("E reopen leaves A R1 W1 raw evidence byte-identical",
                      a_r1_w1_hash == a_r1_w1_now)
        checks.expect("R0 old W0 report remains re-readable and unchanged",
                      _sha256(w0_report_path.read_bytes()) ==
                      w0_report_hash_before)
        r0_raw_intact = all(
            _sha256((STORE_DIR / next(e["raw_body_file"]
                                      for e in ledger.data["evidence"]
                                      if e["evidence_id"] == eid)).read_bytes())
            == h for eid, h in r0_evidence_hashes.items())
        checks.expect("All R0 raw evidence bodies remain intact (replayable)",
                      r0_raw_intact)

        # -- Phase R2: advance to W2; D query is the timeout control ------
        print("\n[Phase R2] advance to W2 with D timeout fault armed")
        ledger.add_run("R2", "W2", "week-after-next; timeout control")
        gate.arm()
        r2_overrides = {
            ("/duty-timeout/", "W2"): {
                "headers": {"X-Scenario-Fault": "read-timeout"},
                "timeout": 0.35},
        }
        r2_summaries: Dict[str, Any] = {}
        for collection in COLLECTIONS:
            r2_summaries[collection] = planner.advance_week(
                "R2", collection, W2, prior_windows=[W1, W0],
                query_overrides=r2_overrides)
        gate.disarm()

        roster_w2_partial, merged_w2_partial = build_roster_markdown(
            ledger, "R2", W2, "下周值班表 R2（W2；D 超时对照，部分结果）")
        ledger.write_report("roster-W2-partial.md", roster_w2_partial)

        r2_calls = calls_for(http, "R2", "plan")
        checks.expect("R2 issues exactly 10 plan requests",
                      len(r2_calls) == 10, "got %d" % len(r2_calls))
        d_w2_record = ledger.latest_window_record("/duty-timeout/", "W2")
        d_call = next(c for c in http.calls
                      if c.seq == (d_w2_record["call_seq"]
                                    if d_w2_record else -1))
        checks.expect("D W2 request recorded a client-side timeout",
                      d_w2_record is not None and
                      d_w2_record["coverage"] == "timeout" and
                      d_call.error is not None and
                      d_call.error.startswith("timeout"),
                      "record=%s call_error=%s"
                      % (None if d_w2_record is None
                         else d_w2_record["coverage"], d_call.error))
        checks.expect("D timeout is NOT recorded as zero shifts",
                      d_w2_record["coverage"] != "empty" and
                      len(d_w2_record["occurrences"]) == 0 and
                      r2_summaries["/duty-timeout/"]["gap"] is True)
        partial_matrix = merged_w2_partial["matrix"]
        checks.expect("Partial W2 matrix marks D UNVERIFIED",
                      partial_matrix["/duty-timeout/"].startswith(
                          "UNVERIFIED"),
                      str(partial_matrix["/duty-timeout/"]))
        checks.expect("Partial W2 matrix confirms C as CONFIRMED-EMPTY",
                      partial_matrix["/duty-empty/"] == "CONFIRMED-EMPTY",
                      str(partial_matrix["/duty-empty/"]))
        a_w2 = rows_for(ledger, "/duty-fixed/", "W2")
        b_w2 = rows_for(ledger, "/duty-move/", "W2")
        e_w2 = rows_for(ledger, "/duty-rescan/", "W2")
        c_w2 = ledger.latest_window_record("/duty-empty/", "W2")
        checks.expect("R2 A confirmed Mon 2026-12-21 08:00 (group 1)",
                      find_row(a_w2, "2026-12-21T08:00", "值班") is not None)
        checks.expect("R2 B confirmed Mon 2026-12-21 09:00 (group 2)",
                      find_row(b_w2, "2026-12-21T09:00", "机动班") is not None)
        checks.expect("R2 E recovered and confirms Mon 2026-12-21 09:00",
                      find_row(e_w2, "2026-12-21T09:00", "值班") is not None)
        checks.expect("R2 C W2 empty evidence exists (the truly empty set)",
                      c_w2 is not None and c_w2["coverage"] == "empty" and
                      c_w2["status"] == 207)
        checks.expect("R2 partial roster still carries the two confirmed "
                      "opening groups A and B",
                      any(r["collection"] == "/duty-fixed/"
                          and r["start"].startswith("2026-12-21T08:00")
                          for r in merged_w2_partial["rows"]) and
                      any(r["collection"] == "/duty-move/"
                          and r["start"].startswith("2026-12-21T09:00")
                          for r in merged_w2_partial["rows"]))

        # Cross-collection gap isolation: remove D's rows notionally and
        # prove the merge never borrows A's same-named 值班 for D.
        d_rows_in_partial = [r for r in merged_w2_partial["rows"]
                            if r["collection"] == "/duty-timeout/"]
        checks.expect("No D rows exist in partial roster (gap, not fill)",
                       d_rows_in_partial == [])
        borrowed = [r for r in merged_w2_partial["rows"]
                    if r["collection"] == "/duty-timeout/"
                    or (r["summary"] == "巡检班" and
                        r["collection"] != "/duty-timeout/")]
        checks.expect("No other collection's coverage fills D's 巡检班 gap",
                       borrowed == [])

        # -- R2-GAP: targeted single-window reopen for D ------------------
        print("\n[Phase R2-GAP] targeted gap re-fetch for D W2")
        gap_result = planner.gap_reopen("R2-GAP", "/duty-timeout/", W2)
        checks.expect("D gap reopen returns 207 covered",
                      gap_result.status == 207 and
                      gap_result.coverage == "covered",
                      "status=%s coverage=%s error=%s"
                      % (gap_result.status, gap_result.coverage,
                         gap_result.error))
        d_w2_final = rows_for(ledger, "/duty-timeout/", "W2")
        checks.expect("D gap reopen yields Sat 2026-12-26 09:00 巡检班",
                      find_row(d_w2_final, "2026-12-26T09:00",
                               "巡检班") is not None)
        gap_calls = calls_for(http, "R2-GAP", "plan")
        checks.expect("Gap reopen costs exactly 1 request (only the missing "
                      "narrow window)", len(gap_calls) == 1,
                      "got %d" % len(gap_calls))

        roster_w2_final, merged_w2_final = build_roster_markdown(
            ledger, "R2-GAP", W2,
            "新周值班表 R2 终版（W2；D 缺口已定点重取）")
        ledger.write_report("roster-W2.md", roster_w2_final)
        checks.expect("Final W2 matrix has no UNVERIFIED collection",
                      all(not s.startswith("UNVERIFIED")
                          for s in merged_w2_final["matrix"].values()),
                      str(merged_w2_final["matrix"]))

        # -- Anti-pattern probe: one whole-year expanded query on A --------
        print("\n[Probe] whole-year query anti-pattern measurement")
        year_window = Window("Y2026",
                            dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
                            dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc),
                            "full year 2026")
        year_status, _yh, year_body, year_error, year_call = http.request(
            "REPORT", "/duty-fixed/", body=calendar_query_xml(year_window),
            headers={"Content-Type": "application/xml; charset=utf-8"},
            category="probe-antipattern", run="YEAR-PROBE")
        _yhrefs, _yetags, year_rows = parse_expanded_calendar(year_body)
        a_w1_evidence = next(e for e in ledger.data["evidence"]
                             if e["evidence_id"] == "R1/duty-fixed/W1")
        narrow_bytes = a_w1_evidence["raw_body_bytes"]
        checks.expect("Year probe succeeds and expands ~52 Monday instances",
                      year_status == 207 and len(year_rows) >= 50,
                      "status=%s rows=%d err=%s"
                      % (year_status, len(year_rows), year_error))

        # -- Global accounting and discipline checks ----------------------
        plan_calls = [c for c in http.calls if c.category == "plan"]
        plan_by_run: Dict[str, int] = {}
        for c in plan_calls:
            plan_by_run[c.run] = plan_by_run.get(c.run, 0) + 1
        checks.expect("Total plan requests == 36", len(plan_calls) == 36,
                      "measured=%d by_run=%s" % (len(plan_calls), plan_by_run))
        checks.expect("Plan run breakdown R0=10 R1=11 REOPEN-E=4 R2=10 "
                      "R2-GAP=1",
                      plan_by_run == {"R0": 10, "R1": 11, "REOPEN-E": 4,
                                      "R2": 10, "R2-GAP": 1},
                      str(plan_by_run))

        # Every plan calendar-query time-range span must be exactly 7 days
        # (sync bodies carry no time-range and are exempt).
        bad_spans: List[str] = []
        for call in plan_calls:
            if call.method != "REPORT" or not call.request_body or \
                    "calendar-query" not in call.request_body:
                continue
            import re
            ranges = re.findall(
                r'time-range start="([^"]+)" end="([^"]+)"',
                call.request_body)
            for start_s, end_s in ranges:
                start = dt.datetime.strptime(start_s, "%Y%m%dT%H%M%SZ").replace(
                    tzinfo=dt.timezone.utc)
                end = dt.datetime.strptime(end_s, "%Y%m%dT%H%M%SZ").replace(
                    tzinfo=dt.timezone.utc)
                if (end - start).days != 7:
                    bad_spans.append("%s %s %s->%s" % (
                        call.run, call.path, start_s, end_s))
        checks.expect("All plan window queries are exactly one week wide "
                      "(no annual body fetch)", not bad_spans,
                      str(bad_spans))

        checks.expect("Server middleware observed every client call",
                      len(server_calls) == len(http.calls),
                      "server=%d client=%d"
                      % (len(server_calls), len(http.calls)))
        timeout_server_entry = next(
            (e for e in server_calls if e["fault_header"] ==
             "read-timeout"), None)
        checks.expect("Timeout request reached the endpoint layer and was "
                      "counted",
                      timeout_server_entry is not None and
                      timeout_server_entry["status"] in (504, "TIMEOUT"),
                      str(timeout_server_entry))

        bound = request_count_bound(
            n_collections=5, dead_cursors=1, extra_gap_windows=1,
            timeout_attempts_extra=0)
        # Note: the R1 B extra W0 is the +1 extra gap window; the E reopen
        # rescan of W0+W1 is the dead-cursor remediation (1 bootstrap plus
        # rescan queries that replace the ordinary target query count).
        accounting = {
            "transport_mode": transport_mode,
            "client_calls_total": len(http.calls),
            "server_calls_total": len(server_calls),
            "plan_calls_total": len(plan_calls),
            "plan_by_run": plan_by_run,
            "seed_calls": len(calls_for(http, "SEED")),
            "mutation_calls": len([c for c in http.calls
                                    if c.category == "mutation"]),
            "probe_calls": len([c for c in http.calls
                                if c.category in ("probe",
                                                  "probe-antipattern")]),
            "bound_formula_scenario": bound,
            "year_probe_bytes": year_call.response_bytes,
            "year_probe_occurrences": len(year_rows),
            "narrow_w1_A_bytes": narrow_bytes,
            "artifact_evidence_records": len(ledger.data["evidence"]),
            "sync_evidence_records": len(ledger.data["sync_evidence"]),
            "reports": sorted(p.name for p in
                              Path(ledger.reports_dir).glob("*.md")),
        }
        (OUT / "request-ledger.json").write_text(
            json.dumps([c.to_json() for c in http.calls], ensure_ascii=False,
                       indent=2), encoding="utf-8")
        (OUT / "server-calls.json").write_text(
            json.dumps(server_calls, ensure_ascii=False, indent=2),
            encoding="utf-8")
        ledger.save()
        _write_report(checks, accounting, http, server_calls,
                      merged_w2_final["matrix"])
        print("\nArtifacts under %s" % STORE_DIR)
        print("  ledger: %s" % ledger.path)
        print("  report: %s" % REPORT_PATH)
        print("\nCHECKS: %d passed, %d failed" % (
            sum(1 for _n, ok, _d in checks.items if ok),
            sum(1 for _n, ok, _d in checks.items if not ok)))
        return 0 if checks.passed else 1
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


def _sha256(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _write_report(checks: Checks, accounting: Dict[str, Any],
                  http: HttpClient, server_calls: List[Dict[str, Any]],
                  final_matrix: Dict[str, str]) -> None:
    lines: List[str] = []
    lines.append("# Duty rollover endpoint verification report")
    lines.append("")
    lines.append("Generated by `duty_rollover/verify_duty_rollover.py` against "
                 "the in-repo Radicale WSGI app over real HTTP "
                 "(`127.0.0.1` ephemeral port).")
    lines.append("")
    lines.append("## Check results")
    lines.append("")
    lines.append("| # | Check | Result | Detail |")
    lines.append("|---|---|---|---|")
    for idx, (name, ok, detail) in enumerate(checks.items, 1):
        lines.append("| %d | %s | %s | %s |" % (
            idx, name.replace("|", "\\|"), "PASS" if ok else "FAIL",
            (detail or "").replace("|", "\\|")))
    lines.append("")
    lines.append("**Summary: %d/%d checks passed.**" % (
        sum(1 for _n, ok, _d in checks.items if ok), len(checks.items)))
    lines.append("")
    lines.append("## Request accounting (measured)")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(accounting, ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")
    lines.append("## Full client request ledger")
    lines.append("")
    lines.append("| seq | category | run | method | path | status | ms | "
                 "resp bytes | error |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for c in http.calls:
        lines.append("| %d | %s | %s | %s | `%s` | %s | %d | %d | %s |" % (
            c.seq, c.category, c.run, c.method, c.path,
            c.status if c.status is not None else "-", c.elapsed_ms,
            c.response_bytes, (c.error or "").replace("|", "\\|")))
    lines.append("")
    lines.append("## Final W2 coverage matrix")
    lines.append("")
    for collection, state in final_matrix.items():
        lines.append("- `%s` -> `%s`" % (collection, state))
    lines.append("")
    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(run())
