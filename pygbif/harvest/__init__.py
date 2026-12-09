"""Resumable occurrence harvesting for pygbif.

This module turns the stateless ``occurrences.search`` paging API into a
manifest-backed receiver.  Each topic keeps a canonical query and an increasing
approved source revision; pages are accepted per topic, source and revision, so
an occurrence that appears at the same page position in two topics never leaks
evidence from one into the other.

Typical use::

    from pygbif import harvest

    manifest = harvest.HarvestManifest.create("harvest.json")
    manifest.register_topic(
        {
            "topic_id": "T1",
            "query": {"taxonKey": "5TYZ9", "hasCoordinate": "false"},
            "page_size": 300,
            "page_count": 120,
            "approved_revision_ids": ["r1"],
        }
    )

    report = harvest.harvest_topic(
        manifest, "T1", "source-a", harvest.occurrence_fetcher()
    )

The package is intentionally network-free in its acceptance logic: the live
fetcher is a thin adapter over :func:`pygbif.occurrences.search`.
"""

from .driver import (
    HarvestInterrupted,
    accept_coverage,
    harvest_topic,
    next_request,
)
from .manifest import HarvestManifest, ManifestError, build_page_entry
from .model import (
    COORDINATE_INVALID,
    COORDINATE_NOT_SUPPLIED,
    COORDINATE_POLICY_DEFAULT,
    COORDINATE_POLICY_NO_COORDINATES,
    COORDINATE_PRESENT,
    COORDINATE_POLICIES,
    DEFAULT_KEEP_STATES,
    QUALITY_FAILED,
    QUALITY_OK,
    canonical_query,
    content_fingerprint,
    coordinate_proof,
    coordinate_state,
    filter_records,
    issue_codes,
    query_digest,
    record_is_accepted,
)
from .receipts import (
    ReceiptError,
    verify_receipt,
    validate_receipt_against_pages,
    edge_conflicts,
    coverage_gaps,
    coverage_signature,
)
from .topics import (
    CompletenessError,
    assess_group,
    assess_receipts,
    assess_topic,
    assert_complete,
    assert_group_ready,
)


def occurrence_fetcher(search=None, **search_kwargs):
    """Build a fetcher that pages through ``occurrences.search``.

    The returned callable keeps the canonical query but substitutes the paging
    parameters on every call.  A caller can pass an already-bound ``search``
    function (for example a caching wrapper) for testing or offline replay.
    """
    if search is None:
        from pygbif.occurrences import search as search

    def fetch(page_index, *, topic_id=None, source_id=None, offset):
        params = dict(search_kwargs)
        params.update({"limit": params.pop("limit", None) or 300, "offset": offset})
        payload = search(**params)
        return {
            "records": payload.get("results", []),
            "count": payload.get("count"),
            "offset": payload.get("offset"),
            "endOfRecords": payload.get("endOfRecords"),
        }

    return fetch
