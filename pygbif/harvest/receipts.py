"""Signed coverage receipts and coverage algebra.

A *coverage receipt* is an approval from a source for a contiguous slice of a
topic's page grid.  It records the approved ``page_start``/``page_end`` range,
the ``last_confirmed_page`` actually delivered, the content digest of every
delivered page, and the identity and content fingerprint of the boundary
records at each end of the slice.

Receipts overlap by design at handovers.  Two approvals are compatible only if
every page they both approve has the same content digest, and every boundary
record they both assert at the same global row has the same occurrence identity
and content fingerprint.
"""

import copy

from .model import digest

RECEIPT_SCHEMA = "pygbif-harvest-receipt/v1"
RECEIPT_STATUSES = ("approved", "provisional")

EDGE_FIELDS = ("row", "page", "position", "occurrence_id", "content_fingerprint")

BLOCKING_CONFLICT = "edge_conflict"
BLOCKING_DIGEST = "page_digest_conflict"
BLOCKING_GAP = "coverage_gap"
BLOCKING_SEAM = "seam_disagreement"


class ReceiptError(ValueError):
    """Raised when a receipt is malformed, tampered with, or self-contradictory."""


def _edge(record):
    if record is None:
        return None
    missing = [name for name in EDGE_FIELDS if name not in record]
    if missing:
        raise ReceiptError("edge record is missing %s" % ", ".join(missing))
    return {
        "row": int(record["row"]),
        "page": int(record["page"]),
        "position": int(record["position"]),
        "occurrence_id": str(record["occurrence_id"]),
        "content_fingerprint": str(record["content_fingerprint"]),
    }


def _page_digests(values):
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise ReceiptError("page_digests must be a mapping of page to digest")
    return {str(int(page)): str(value) for page, value in values.items()}


def _sign(receipt):
    payload = {key: value for key, value in receipt.items() if key != "signature"}
    return digest(payload)


def make_receipt(
    *,
    receipt_id,
    topic_id,
    source_id,
    revision_ids,
    query_signature,
    page_start,
    page_end,
    last_confirmed_page,
    page_size,
    first_edge=None,
    last_edge=None,
    page_digests=None,
    status="approved",
    counter_signature=None,
    signer=None,
    note=None,
):
    """Build and sign a receipt for an approved page slice."""
    page_start = int(page_start)
    page_end = int(page_end)
    last = int(last_confirmed_page)
    page_size = int(page_size)
    if page_size <= 0:
        raise ReceiptError("page_size must be positive")
    if page_start < 0 or page_end < page_start:
        raise ReceiptError("page range must be non-negative and ordered")
    if last < page_start or last > page_end:
        raise ReceiptError("last confirmed page lies outside the approved range")
    if status not in RECEIPT_STATUSES:
        raise ReceiptError("unknown receipt status: %s" % status)

    receipt = {
        "schema": RECEIPT_SCHEMA,
        "receipt_id": str(receipt_id),
        "topic_id": str(topic_id),
        "source_id": str(source_id),
        "revision_ids": sorted(str(item) for item in revision_ids),
        "query_signature": str(query_signature),
        "page_start": page_start,
        "page_end": page_end,
        "last_confirmed_page": last,
        "page_size": page_size,
        "first_edge": _edge(first_edge),
        "last_edge": _edge(last_edge),
        "page_digests": _page_digests(page_digests),
        "status": status,
        "counter_signature": (
            None if counter_signature is None else str(counter_signature)
        ),
        "signer": signer,
        "note": note,
    }
    receipt["signature"] = _sign(receipt)
    return receipt


def verify_receipt(receipt, *, source_id=None, revision_ids=None, query_signature=None):
    """Return a list of problems; an empty list means the receipt is valid."""
    problems = []
    if not isinstance(receipt, dict):
        return ["receipt is not a mapping"]
    if receipt.get("schema") != RECEIPT_SCHEMA:
        problems.append("unexpected receipt schema")
    if receipt.get("signature") != _sign(receipt):
        problems.append("receipt signature does not match its contents")
    if receipt.get("status") not in RECEIPT_STATUSES:
        problems.append("receipt has an unknown status")
    if source_id is not None and receipt.get("source_id") != source_id:
        problems.append("receipt source does not match the requested source")
    if revision_ids is not None:
        expected = sorted(str(item) for item in revision_ids)
        if receipt.get("revision_ids") != expected:
            problems.append("receipt revision does not match the approved revision")
    if query_signature is not None and receipt.get("query_signature") != query_signature:
        problems.append("receipt query does not match the topic query")
    start = receipt.get("page_start")
    end = receipt.get("page_end")
    last = receipt.get("last_confirmed_page")
    size = receipt.get("page_size")
    if not all(isinstance(item, int) for item in (start, end, last, size)):
        problems.append("receipt page geometry is not integral")
        return problems
    if end < start:
        problems.append("receipt page range is reversed")
    if last < start or last > end:
        problems.append("receipt last confirmed page lies outside its range")
    if size <= 0:
        problems.append("receipt page size is not positive")
    for name in ("first_edge", "last_edge"):
        edge = receipt.get(name)
        if edge is None:
            continue
        missing = [field for field in EDGE_FIELDS if field not in edge]
        if missing:
            problems.append("%s is missing %s" % (name, ", ".join(missing)))
    digests = receipt.get("page_digests")
    if digests is not None:
        if not isinstance(digests, dict):
            problems.append("page_digests is not a mapping")
        else:
            for page in digests:
                try:
                    page_number = int(page)
                except (TypeError, ValueError):
                    problems.append("page_digests has a non-numeric page")
                    break
                if page_number < start or page_number > last:
                    problems.append("page_digests names a page outside the slice")
                    break
    return problems


def effective_range(receipt):
    """The slice actually delivered: approved range clipped to last confirmed."""
    return receipt["page_start"], min(receipt["page_end"], receipt["last_confirmed_page"])


def receipt_edges(receipt):
    return [
        edge
        for edge in (receipt.get("first_edge"), receipt.get("last_edge"))
        if edge is not None
    ]


def validate_receipt_against_pages(receipt, page_entries):
    """Check a receipt's page digests and boundary records against evidence."""
    problems = []
    start, end = effective_range(receipt)
    for page in range(start, end + 1):
        entry = page_entries.get(page)
        if entry is None:
            problems.append("receipt covers page %d with no accepted evidence" % page)
            continue
        claimed = receipt.get("page_digests", {}).get(str(page))
        if claimed is not None and claimed != entry["content_digest"]:
            problems.append("page %d digest does not match accepted evidence" % page)
    for name in ("first_edge", "last_edge"):
        claimed = receipt.get(name)
        if claimed is None:
            continue
        entry = page_entries.get(claimed["page"])
        if entry is None:
            problems.append("%s page has no accepted evidence" % name)
            continue
        actual = entry.get(name)
        if actual is None:
            problems.append("%s page has no boundary record" % name)
        elif (
            actual["row"] != claimed["row"]
            or actual["position"] != claimed["position"]
            or actual["occurrence_id"] != claimed["occurrence_id"]
            or actual["content_fingerprint"] != claimed["content_fingerprint"]
            or actual["page"] != claimed["page"]
        ):
            problems.append("%s does not match the accepted page" % name)
    return problems


def coverage_gaps(ranges, page_count):
    """Inclusive page intervals within ``[0, page_count-1]`` not covered."""
    if page_count <= 0:
        return []
    intervals = sorted(
        (max(0, start), min(page_count - 1, end))
        for start, end in ranges
        if start <= page_count - 1 and end >= 0
    )
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    gaps = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            gaps.append((cursor, start - 1))
        cursor = max(cursor, end + 1)
    if cursor <= page_count - 1:
        gaps.append((cursor, page_count - 1))
    return gaps


def coverage_union(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def coverage_signature(receipts):
    canonical = sorted(
        (
            {
                "receipt_id": receipt["receipt_id"],
                "source_id": receipt["source_id"],
                "revision_ids": receipt["revision_ids"],
                "page_start": receipt["page_start"],
                "page_end": receipt["page_end"],
                "last_confirmed_page": receipt["last_confirmed_page"],
                "first_edge": receipt.get("first_edge"),
                "last_edge": receipt.get("last_edge"),
                "page_digests": receipt.get("page_digests"),
                "counter_signature": receipt.get("counter_signature"),
                "status": receipt.get("status"),
            }
            for receipt in receipts
        ),
        key=lambda item: (item["page_start"], item["source_id"], item["receipt_id"]),
    )
    return digest(canonical)


def edge_conflicts(receipts):
    """Find boundary records or overlapping pages that contradict.

    Two receipts contradict when they assert a different identity/content
    fingerprint for the same global row, or a different content digest for the
    same approved page.  Receipts are only compared within one topic/revision
    set, so instances in different topics never interfere.
    """
    conflicts = []
    by_row = {}
    by_page = {}
    for receipt in receipts:
        for edge in receipt_edges(receipt):
            for other_receipt, other_edge in by_row.get(edge["row"], []):
                if (
                    other_edge["occurrence_id"] != edge["occurrence_id"]
                    or other_edge["content_fingerprint"] != edge["content_fingerprint"]
                ):
                    conflicts.append(
                        {
                            "kind": BLOCKING_CONFLICT,
                            "row": edge["row"],
                            "left_receipt": other_receipt["receipt_id"],
                            "right_receipt": receipt["receipt_id"],
                            "left": copy.deepcopy(other_edge),
                            "right": copy.deepcopy(edge),
                        }
                    )
            by_row.setdefault(edge["row"], []).append((receipt, edge))
        for page, value in receipt.get("page_digests", {}).items():
            page_number = int(page)
            for other_receipt, other_value in by_page.get(page_number, []):
                if other_value != value:
                    conflicts.append(
                        {
                            "kind": BLOCKING_DIGEST,
                            "page": page_number,
                            "left_receipt": other_receipt["receipt_id"],
                            "right_receipt": receipt["receipt_id"],
                            "left": other_value,
                            "right": value,
                        }
                    )
            by_page.setdefault(page_number, []).append((receipt, value))
    return conflicts


def seam_conflicts(left, right):
    """Check two slices that may adjoin or overlap at a handover."""
    problems = []
    if left["revision_ids"] != right["revision_ids"]:
        problems.append(
            {
                "kind": BLOCKING_SEAM,
                "reason": "slices use different revisions",
                "left_receipt": left["receipt_id"],
                "right_receipt": right["receipt_id"],
            }
        )
        return problems
    left_start, left_end = effective_range(left)
    right_start, right_end = effective_range(right)
    if right_start > left_end + 1:
        problems.append(
            {
                "kind": BLOCKING_GAP,
                "reason": "ranges are not contiguous",
                "left_receipt": left["receipt_id"],
                "right_receipt": right["receipt_id"],
            }
        )
    shared = set(left.get("page_digests", {})) & set(right.get("page_digests", {}))
    for page in sorted(int(item) for item in shared):
        if left["page_digests"][str(page)] != right["page_digests"][str(page)]:
            problems.append(
                {
                    "kind": BLOCKING_DIGEST,
                    "page": page,
                    "left_receipt": left["receipt_id"],
                    "right_receipt": right["receipt_id"],
                }
            )
    left_last = left.get("last_edge")
    right_first = right.get("first_edge")
    if left_last is not None and right_first is not None:
        if left_last["row"] < right_first["row"] - 1:
            problems.append(
                {
                    "kind": BLOCKING_GAP,
                    "reason": "boundary rows are not contiguous",
                    "left_receipt": left["receipt_id"],
                    "right_receipt": right["receipt_id"],
                    "left_row": left_last["row"],
                    "right_row": right_first["row"],
                }
            )
        elif left_last["row"] == right_first["row"] and (
            left_last["occurrence_id"] != right_first["occurrence_id"]
            or left_last["content_fingerprint"] != right_first["content_fingerprint"]
        ):
            problems.append(
                {
                    "kind": BLOCKING_CONFLICT,
                    "reason": "overlapping boundary record disagrees",
                    "left_receipt": left["receipt_id"],
                    "right_receipt": right["receipt_id"],
                    "left": copy.deepcopy(left_last),
                    "right": copy.deepcopy(right_first),
                }
            )
    return problems


def covers_pages(receipts, page_count, require_confirmed=True):
    ranges = (
        [effective_range(receipt) for receipt in receipts]
        if require_confirmed
        else [(receipt["page_start"], receipt["page_end"]) for receipt in receipts]
    )
    return not coverage_gaps(ranges, page_count)


def clone(value):
    return copy.deepcopy(value)
