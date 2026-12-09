"""Harvest driver: page through topics, accept evidence, and resume safely.

The driver talks to a *fetcher* callable rather than the network directly, so
the same loop is used for live GBIF requests and deterministic offline
fixtures.  A fetcher receives ``page_index`` and ``kwargs`` and returns::

    {
        "records": [...],
        "offset": <int>,
        "endOfRecords": <bool>,
        "count": <int or None>,          # total topic count
        "revision": <approved revision>  # optional; defaults to the approved one
    }

``stop_after`` simulates a truncated first run; the manifest is saved after
every accepted page, so a later call resumes exactly where it left off.
"""

from .manifest import HarvestManifest, ManifestError


class HarvestInterrupted(RuntimeError):
    """Raised when a paging run is deliberately stopped."""


def harvest_topic(
    manifest,
    topic_id,
    source_id,
    fetcher,
    *,
    revision_ids=None,
    reopen=False,
    supplement_pages=None,
    conflict_pages=None,
    stop_after=None,
    on_issue=None,
):
    """Request the pages a topic still needs and accept their evidence.

    ``stop_after`` is an accepted-page count, not a page index; the run stops
    after that many pages were accepted, leaving the rest for a resume.  When
    ``reopen`` is false, already accepted pages at the current revision are
    never requested.  When ``reopen`` is true, only the pages named by
    :meth:`HarvestManifest.reopened_pages` are requested.
    """
    if not isinstance(manifest, HarvestManifest):
        raise TypeError("manifest must be a HarvestManifest")
    topic = manifest.topic(topic_id)
    revisions = (
        sorted(str(item) for item in revision_ids)
        if revision_ids is not None
        else topic["approved_revision_ids"]
    )
    if not revisions:
        raise ManifestError("topic %s has no approved revision" % topic_id)

    page_count = topic["page_count"]
    if page_count is None:
        payload = fetcher(0, topic_id=topic_id, source_id=source_id, offset=0)
        count = payload.get("count")
        if count is None:
            raise ManifestError("fetcher must supply count when page_count is unknown")
        manifest.set_page_count(topic_id, _page_count(count, topic["page_size"]))
        topic = manifest.topic(topic_id)
        page_count = topic["page_count"]

    if reopen:
        plan = manifest.reopened_pages(
            topic_id,
            source_id=source_id,
            supplement_pages=supplement_pages,
            conflict_pages=conflict_pages,
        )
        pages = plan["pages"]
    else:
        pages = manifest.resume_plan(topic_id, source_id, revisions)["request_pages"]

    accepted = 0
    for page_index in pages:
        if stop_after is not None and accepted >= stop_after:
            manifest.note_event(
                "run_stopped",
                topic_id=topic_id,
                source_id=source_id,
                accepted=accepted,
                next_page=page_index,
            )
            raise HarvestInterrupted("stopped after %d accepted pages" % accepted)
        offset = page_index * topic["page_size"]
        payload = fetcher(
            page_index, topic_id=topic_id, source_id=source_id, offset=offset
        )
        records = payload.get("records", [])
        end_of_records = payload.get("endOfRecords")
        if payload.get("revision") is not None and payload["revision"] != revisions:
            manifest.record_request(
                topic_id=topic_id,
                page_index=page_index,
                source_id=source_id,
                revision_ids=revisions,
                outcome="revision_mismatch",
                accepted=False,
                detail={"page_revision": payload["revision"]},
            )
            if on_issue is not None:
                on_issue("revision_mismatch", page_index, payload)
            continue

        try:
            entry = manifest.record_page(
                topic_id=topic_id,
                source_id=source_id,
                revision_ids=revisions,
                page_index=page_index,
                records=records,
                offset=offset,
                end_of_records=end_of_records,
                replace=reopen,
            )
        except ManifestError as error:
            manifest.record_request(
                topic_id=topic_id,
                page_index=page_index,
                source_id=source_id,
                revision_ids=revisions,
                outcome="rejected",
                accepted=False,
                detail={"error": str(error)},
            )
            if on_issue is not None:
                on_issue("rejected", page_index, payload)
            continue

        manifest.record_request(
            topic_id=topic_id,
            page_index=page_index,
            source_id=source_id,
            revision_ids=revisions,
            outcome="accepted",
            accepted=True,
            detail={"records": entry["record_count"]},
        )
        accepted += 1

    manifest.save()
    topic_entries = manifest.missing_pages(topic_id, source_id, revisions)
    return {
        "topic_id": topic_id,
        "source_id": source_id,
        "revision_ids": revisions,
        "accepted_pages": accepted,
        "pages_complete": not topic_entries,
        "coverage_complete": manifest.assess(topic_id)["complete"],
        "pending_pages": manifest.resume_plan(topic_id, source_id, revisions)[
            "request_pages"
        ],
    }


def _page_count(count, page_size):
    return (int(count) + page_size - 1) // page_size


def accept_coverage(
    manifest,
    topic_id,
    source_id,
    *,
    page_start,
    page_end,
    last_confirmed_page,
    revision_ids=None,
    **kwargs
):
    """Convenience wrapper: create a receipt from accepted pages."""
    revisions = (
        revision_ids
        if revision_ids is not None
        else manifest.topic(topic_id)["approved_revision_ids"]
    )
    return manifest.receipt_from_pages(
        topic_id=topic_id,
        source_id=source_id,
        revision_ids=revisions,
        page_start=page_start,
        page_end=page_end,
        **kwargs
    )


def next_request(manifest, topic_id, source_id=None, revision_ids=None):
    """The next page request that a resumed run would issue, or ``None``."""
    plan = manifest.resume_plan(topic_id, source_id, revision_ids)
    if plan["next_page"] is None:
        return None
    topic = manifest.topic(topic_id)
    return {
        "topic_id": topic_id,
        "source_id": plan["source_id"],
        "revision_ids": plan["revision_ids"],
        "page": plan["next_page"],
        "offset": plan["next_page"] * topic["page_size"],
        "limit": topic["page_size"],
    }
