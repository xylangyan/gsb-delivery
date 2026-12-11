"""End-to-end tests for the approved-discount inventory service."""

import hashlib
import io
import json
import threading
import urllib.error
import urllib.request

import pytest
from openpyxl import load_workbook

from discount_service.server import make_server
from discount_service.store import DiscountStore
from discount_service.workbook import create_sample_workbook

DATA_ROWS = 30000


@pytest.fixture(scope="module")
def workbook_bytes(tmp_path_factory):
    path = tmp_path_factory.mktemp("data") / "discounts.xlsx"
    create_sample_workbook(str(path), data_rows=DATA_ROWS)
    return path.read_bytes()


@pytest.fixture()
def store(workbook_bytes):
    return DiscountStore(workbook_bytes)


def approve_50(store):
    return store.approve({"corrections": {"C3:D3": 0.50}})


# --- narrow window reads -------------------------------------------------

def test_anchor_outside_window_still_readable(store):
    window = store.window("C3:D3")
    for ref in ("C3", "D3"):
        cell = window["cells"][ref]
        assert cell["kind"] == "merged"
        assert cell["anchor"] == "B2"
        assert cell["value"] == 0.25
        assert cell["display"] == "25%"
    window = store.window("C4:D4")
    for ref in ("C4", "D4"):
        assert window["cells"][ref]["display"] == "25%"
        assert window["cells"][ref]["anchor"] == "B2"


def test_true_blank_reported_separately(store):
    window = store.window("C3:E3")
    assert window["cells"]["C3"]["kind"] == "merged"
    blank = window["cells"]["E3"]
    assert blank["kind"] == "blank"
    assert blank["value"] is None
    assert blank["display"] is None
    assert blank["anchor"] is None


def test_window_read_is_bounded_on_huge_sheet(store):
    window = store.window("C4:D4")
    assert window["rows_scanned"] <= 4
    assert window["version"] == 1
    assert window["digest"]


# --- approval publication -------------------------------------------------

def test_publish_correction_splits_windows(store):
    result = approve_50(store)
    assert result["published"] is True
    assert result["version"] == 2
    corrected = store.window("C3:D3")
    for ref in ("C3", "D3"):
        cell = corrected["cells"][ref]
        assert cell["display"] == "50%"
        assert cell["value"] == 0.50
        assert cell["anchor"] == "C3"
    untouched = store.window("C4:D4")
    for ref in ("C4", "D4"):
        cell = untouched["cells"][ref]
        assert cell["display"] == "25%"
        assert cell["value"] == 0.25
        assert cell["anchor"] == "B4"


def test_original_anchor_value_and_coordinates_kept(store):
    approve_50(store)
    cell = store.window("B2:B2")["cells"]["B2"]
    assert cell["kind"] == "merged"
    assert cell["anchor"] == "B2"
    assert cell["value"] == 0.25
    assert cell["display"] == "25%"


def test_revision_copy_is_openable_and_minimal(store):
    approve_50(store)
    revision = store.revision_copy()
    wb = load_workbook(io.BytesIO(revision.data))
    ws = wb["Discounts"]
    stored = [
        (row, col)
        for row in range(2, 5)
        for col in range(2, 5)
        if ws.cell(row=row, column=col).value is not None
    ]
    # Minimal compliant layout: one anchor per merge, nothing else stored.
    assert len(stored) == 4
    merges = [
        str(m) for m in ws.merged_cells.ranges
        if m.min_row >= 2 and m.max_row <= 4 and m.min_col >= 2 and m.max_col <= 4
    ]
    # Three merges plus one standalone value cell (B3) cover the region.
    assert len(merges) == 3
    assert ws["B2"].value == 0.25
    assert ws["B2"].number_format == "0%"
    assert ws["C3"].value == 0.50
    assert ws["C3"].number_format == "0%"
    assert ws["B4"].value == 0.25
    assert ws["B4"].number_format == "0%"


def test_outside_region_fully_preserved(store):
    approve_50(store)
    revision = store.revision_copy()
    wb = load_workbook(io.BytesIO(revision.data))
    ws = wb["Discounts"]
    assert "F2:G3" in [str(m) for m in ws.merged_cells.ranges]
    assert ws["F2"].value == 0.75
    assert ws["F2"].number_format == "0%"
    assert ws["H2"].value == 0.1
    assert ws["H2"].number_format == "0.00%"
    last = 10 + DATA_ROWS - 1
    assert ws.cell(row=last, column=1).value == DATA_ROWS
    assert ws.cell(row=last, column=3).value == 1000 + DATA_ROWS - 1


# --- rejection ------------------------------------------------------------

def test_conflicting_keep_merged_is_not_published(store):
    approve_50(store)
    before = store.revision_copy()
    result = store.approve({
        "corrections": {"C3": 0.90},
        "keep_merged": [["C3", "C4"]],
    })
    assert result["published"] is False
    assert "different discounts" in result["reason"]
    assert store.current_version() == 2
    assert store.window("C3:D3")["cells"]["C3"]["display"] == "50%"
    assert store.window("C4:D4")["cells"]["C4"]["display"] == "25%"
    assert store.revision_copy().digest == before.digest


# --- version consistency under interleaving -------------------------------

def test_interleaved_publish_keeps_pinned_version_consistent(store):
    pinned = store.window("C3:D3")
    assert pinned["version"] == 1
    approve_50(store)
    assert store.current_version() == 2
    again = store.window("C3:D3", version=1)
    assert again["digest"] == pinned["digest"]
    assert again["cells"]["C3"]["display"] == "25%"
    copy_v1 = store.revision_copy(version=1)
    assert copy_v1.digest == pinned["digest"]
    copy_v2 = store.revision_copy(version=2)
    assert copy_v2.digest != pinned["digest"]
    latest = store.window("C3:D3")
    assert latest["version"] == 2
    assert latest["cells"]["C3"]["display"] == "50%"


# --- HTTP surface ----------------------------------------------------------

@pytest.fixture()
def http_server(store):
    try:
        server = make_server(store, "127.0.0.1", 0)
    except PermissionError:
        pytest.skip("sandbox forbids binding a local port")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield "http://%s:%d" % server.server_address[:2]
    server.shutdown()
    server.server_close()


def _get(url):
    with urllib.request.urlopen(url) as resp:
        return resp.status, dict(resp.headers), resp.read()


def _get_json(url):
    status, _headers, body = _get(url)
    return status, json.loads(body)


def _post_json(url, payload):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_http_end_to_end(http_server):
    status, version = _get_json(http_server + "/api/version")
    assert status == 200
    assert version["version"] == 1

    status, window = _get_json(http_server + "/api/window?range=C3:D3")
    assert status == 200
    assert window["cells"]["C3"]["display"] == "25%"
    assert window["cells"]["C3"]["anchor"] == "B2"

    status, published = _post_json(
        http_server + "/api/approve", {"corrections": {"C3:D3": 0.5}}
    )
    assert status == 200
    assert published["published"] is True
    assert published["version"] == 2

    status, window = _get_json(http_server + "/api/window?range=C3:D3")
    assert window["version"] == 2
    assert window["cells"]["D3"]["display"] == "50%"
    assert window["cells"]["D3"]["value"] == 0.5

    status, window = _get_json(http_server + "/api/window?range=C3:D3&version=1")
    assert window["cells"]["D3"]["display"] == "25%"

    status, headers, body = _get(http_server + "/api/revision?version=2")
    assert status == 200
    assert headers["X-Discount-Version"] == "2"
    assert hashlib.sha256(body).hexdigest() == headers["ETag"].strip('"')
    wb = load_workbook(io.BytesIO(body))
    assert wb["Discounts"]["C3"].value == 0.5

    status, rejected = _post_json(
        http_server + "/api/approve",
        {"corrections": {"C3": 0.9}, "keep_merged": [["C3", "C4"]]},
    )
    assert status == 409
    assert rejected["published"] is False
    status, version = _get_json(http_server + "/api/version")
    assert version["version"] == 2
