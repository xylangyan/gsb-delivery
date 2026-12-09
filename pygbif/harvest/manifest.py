"""Persistent harvest manifests: resumable paging, reopen and spillover.

A manifest is the single source of truth for a harvest.  It stores topics
(canonical query, approved revisions, page grid, coordinate policy), accepted
page evidence keyed by topic/source/revision/page, signed coverage receipts,
every page request actually performed, and product/event history.

Resume rules follow from that keying:

* An accepted page for the current revision is never requested again.
* A page accepted under an older revision is not evidence for the new one.
* A reopen requests only pages that were never accepted or that a verified
  supplementary signature/conflict names.
* Pages of unrelated topics and unrelated pages are never touched.
"""

import json
import os
import tempfile

from .model import (
    COORDINATE_POLICY_DEFAULT,
    COORDINATE_POLICY_NO_COORDINATES,
    COORDINATE_POLICIES,
    DEFAULT_KEEP_STATES,
    digest,
    normalise_record,
    query_digest,
    record_is_accepted,
)
from .receipts import (
    ReceiptError,
    coverage_signature,
    effective_range,
    make_receipt,
    verify_receipt,
)
from .topics import assess_group, assess_receipts, assess_topic, enumerate_candidates

MANIFEST_SCHEMA = "pygbif-harvest-manifest/v1"
TOPIC_STATUSES = ("open", "complete", "issued", "superseded")


class ManifestError(RuntimeError):
    """Raised for malformed manifests or illegal state transitions."""


def _atomic_write(path, payload):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    handle, temp_path = tempfile.mkstemp(
        dir=directory, prefix=".harvest-", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _revision_key(revision_ids):
    return ",".join(sorted(str(item) for item in revision_ids))


def _edge(normalised, page, position, page_size):
    return {
        "row": page * page_size + position + 1,
        "page": page,
        "position": position,
        "occurrence_id": normalised["occurrence_id"],
        "content_fingerprint": normalised["content_fingerprint"],
    }


def build_page_entry(
    *,
    topic,
    source_id,
    revision_ids,
    page_index,
    records,
    page_size,
    offset,
    end_of_records,
    revision_label=None,
):
    """Normalise one page and attach absolute boundary addresses.

    Every page delivered by an approved source is page evidence, regardless of
    whether individual records pass the topic's record filter.  The filter is
    recorded as ``kept``/``dropped`` counts so coverage and record selection
    stay independent.
    """
    revisions = sorted(str(item) for item in revision_ids)
    if not isinstance(records, list):
        raise ManifestError("page records must be a list")
    if page_index < 0:
        raise ManifestError("page index must be non-negative")
    count = topic.get("page_count")
    if count is not None and page_index >= count:
        raise ManifestError("page index exceeds the topic page count")
    normalised = []
    for record in records:
        try:
            normalised.append(normalise_record(record))
        except ValueError as error:
            raise ManifestError(str(error))
    if count is not None and page_index < count - 1 and len(normalised) != page_size:
        raise ManifestError(
            "non-terminal page %d returned %d records, expected %d"
            % (page_index, len(normalised), page_size)
        )
    policy = topic.get("coordinate_policy", COORDINATE_POLICY_DEFAULT)
    keep_states = topic.get("keep_states")
    kept_count = sum(
        1 for record in normalised if record_is_accepted(record, policy, keep_states)
    )
    first_edge = (
        _edge(normalised[0], page_index, 0, page_size) if normalised else None
    )
    last_edge = (
        _edge(normalised[-1], page_index, len(normalised) - 1, page_size)
        if normalised
        else None
    )
    return {
        "topic_id": topic["topic_id"],
        "source_id": str(source_id),
        "revision_ids": revisions,
        "revision_label": revision_label,
        "page_index": int(page_index),
        "offset": int(offset),
        "page_size": int(page_size),
        "record_count": len(normalised),
        "kept_count": kept_count,
        "dropped_count": len(normalised) - kept_count,
        "end_of_records": bool(end_of_records),
        "first_edge": first_edge,
        "last_edge": last_edge,
        "records": normalised,
        "content_digest": digest(normalised),
    }


class HarvestManifest:
    """A resumable manifest for independently tracked topics."""

    def __init__(self, path, data):
        self.path = path
        self.data = data

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    @classmethod
    def open(cls, path, create=False):
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
            if data.get("schema") != MANIFEST_SCHEMA:
                raise ManifestError("unexpected manifest schema at %s" % path)
            return cls(path, data)
        if not create:
            raise ManifestError("manifest does not exist: %s" % path)
        return cls(
            path,
            {
                "schema": MANIFEST_SCHEMA,
                "created_seq": 0,
                "updated_seq": 0,
                "topics": {},
                "pages": {},
                "requests": [],
                "receipts": [],
                "supplementary_signatures": [],
                "conflicts": [],
                "products": [],
                "events": [],
            },
        ).save()

    @classmethod
    def create(cls, path, topics=None):
        manifest = cls.open(path, create=True)
        for topic in topics or []:
            manifest.register_topic(topic)
        return manifest

    def save(self):
        self.data["updated_seq"] = int(self.data.get("updated_seq", 0)) + 1
        _atomic_write(self.path, self.data)
        return self

    def snapshot(self):
        return json.loads(json.dumps(self.data))

    def export(self, path):
        _atomic_write(path, self.data)
        return path

    # ------------------------------------------------------------------
    # topics
    # ------------------------------------------------------------------
    def register_topic(
        self,
        topic,
        *,
        page_size=None,
        page_count=None,
        approved_revision_ids=None,
        coordinate_policy=None,
        keep_states=None,
        topic_group_id=None,
        requires_common_revision=None,
    ):
        if isinstance(topic, str):
            topic = {"topic_id": topic}
        topic_id = str(topic.get("topic_id") or "")
        if not topic_id:
            raise ManifestError("topic requires a topic_id")
        if topic_id in self.data["topics"]:
            raise ManifestError("topic already registered: %s" % topic_id)

        size = int(page_size if page_size is not None else topic.get("page_size") or 0)
        if size <= 0:
            raise ManifestError("topic %s requires a positive page_size" % topic_id)
        count = page_count if page_count is not None else topic.get("page_count")
        if count is not None:
            count = int(count)
            if count < 0:
                raise ManifestError("topic page_count cannot be negative")
        revisions = sorted(
            str(item)
            for item in (
                approved_revision_ids or topic.get("approved_revision_ids") or []
            )
        )
        policy = (
            coordinate_policy
            or topic.get("coordinate_policy")
            or COORDINATE_POLICY_DEFAULT
        )
        if policy not in COORDINATE_POLICIES:
            raise ManifestError("unknown coordinate policy: %s" % policy)
        states = list(keep_states or topic.get("keep_states") or DEFAULT_KEEP_STATES)
        if policy == COORDINATE_POLICY_NO_COORDINATES:
            states = ["coordinate_not_supplied"]

        record = {
            "topic_id": topic_id,
            "label": topic.get("label"),
            "query": topic.get("query"),
            "query_signature": query_digest(topic.get("query")),
            "page_size": size,
            "page_count": count,
            "approved_revision_ids": revisions,
            "revision_history": [revisions] if revisions else [],
            "coordinate_policy": policy,
            "keep_states": states,
            "topic_group_id": topic_group_id or topic.get("topic_group_id"),
            "requires_common_revision": (
                requires_common_revision
                if requires_common_revision is not None
                else topic.get("requires_common_revision")
            ),
            "status": "open",
            "complete_sources": [],
        }
        self.data["topics"][topic_id] = record
        self._event("topic_registered", topic_id=topic_id)
        self.save()
        return record

    def topic(self, topic_id):
        try:
            return self.data["topics"][topic_id]
        except KeyError:
            raise ManifestError("unknown topic: %s" % topic_id)

    def topic_ids(self):
        return sorted(self.data["topics"])

    def set_page_count(self, topic_id, count):
        count = int(count)
        if count < 0:
            raise ManifestError("page count cannot be negative")
        self.topic(topic_id)["page_count"] = count
        self._refresh_topic_status(topic_id)
        self.save()
        return count

    def accept_revision(self, topic_id, revision_ids, *, note=None):
        revisions = sorted(str(item) for item in revision_ids)
        if not revisions:
            raise ManifestError("at least one approved revision is required")
        topic = self.topic(topic_id)
        if topic["approved_revision_ids"] and revisions != topic["approved_revision_ids"]:
            topic["revision_history"].append(topic["approved_revision_ids"])
            topic["status"] = "open"
        topic["approved_revision_ids"] = revisions
        self._event("revision_accepted", topic_id=topic_id, revision_ids=revisions, note=note)
        self._refresh_topic_status(topic_id)
        self.save()
        return topic

    def set_query(self, topic_id, query):
        topic = self.topic(topic_id)
        topic["query"] = query
        topic["query_signature"] = query_digest(query)
        self._event("topic_query_changed", topic_id=topic_id)
        self.save()
        return topic

    def set_coordinate_policy(self, topic_id, coordinate_policy):
        if coordinate_policy not in COORDINATE_POLICIES:
            raise ManifestError("unknown coordinate policy: %s" % coordinate_policy)
        topic = self.topic(topic_id)
        topic["coordinate_policy"] = coordinate_policy
        if coordinate_policy == COORDINATE_POLICY_NO_COORDINATES:
            topic["keep_states"] = ["coordinate_not_supplied"]
        self.save()
        return topic

    # ------------------------------------------------------------------
    # accepted pages
    # ------------------------------------------------------------------
    def _page_key(self, topic_id, source_id, revision_ids, page_index):
        return "%s|%s|%s|%d" % (
            topic_id,
            source_id,
            _revision_key(revision_ids),
            int(page_index),
        )

    def accepted_page(self, topic_id, source_id, revision_ids, page_index):
        return self.data["pages"].get(
            self._page_key(topic_id, source_id, revision_ids, page_index)
        )

    def record_page(
        self,
        *,
        topic_id,
        source_id,
        revision_ids,
        page_index,
        records,
        page_size=None,
        offset=None,
        end_of_records=None,
        revision_label=None,
        replace=False,
    ):
        """Store accepted page evidence and return the entry.

        Re-recording the same content is idempotent.  Re-recording different
        content is an error unless ``replace`` is set, which a verified reopen
        uses to supersede disputed evidence while keeping the prior digest in
        the event log.
        """
        topic = self.topic(topic_id)
        revisions = sorted(str(item) for item in revision_ids)
        if revisions != topic["approved_revision_ids"]:
            raise ManifestError(
                "page revision %s is not the topic revision %s"
                % (revisions, topic["approved_revision_ids"])
            )
        size = int(page_size or topic["page_size"])
        if page_size is not None and size != topic["page_size"]:
            raise ManifestError("page size does not match the topic page grid")
        offset = page_index * size if offset is None else int(offset)
        if offset != page_index * size:
            raise ManifestError("offset does not match the topic page grid")
        entry = build_page_entry(
            topic=topic,
            source_id=source_id,
            revision_ids=revisions,
            page_index=page_index,
            records=records,
            page_size=size,
            offset=offset,
            end_of_records=end_of_records,
            revision_label=revision_label,
        )
        key = self._page_key(topic_id, source_id, revisions, page_index)
        previous = self.data["pages"].get(key)
        if previous is not None:
            if previous["content_digest"] == entry["content_digest"] and not replace:
                return previous
            if not replace:
                raise ManifestError(
                    "page %d for %s/%s is already accepted with different content"
                    % (page_index, topic_id, source_id)
                )
            self._event(
                "page_superseded",
                topic_id=topic_id,
                source_id=source_id,
                revision_ids=revisions,
                page_index=page_index,
                previous_digest=previous["content_digest"],
                new_digest=entry["content_digest"],
            )
        entry["accepted_seq"] = int(self.data["updated_seq"]) + 1
        self.data["pages"][key] = entry
        self._event(
            "page_accepted",
            topic_id=topic_id,
            source_id=source_id,
            revision_ids=revisions,
            page_index=page_index,
        )
        self._refresh_topic_status(topic_id)
        self.save()
        return entry

    def pages(self, topic_id, source_id, revision_ids):
        revisions = sorted(str(item) for item in revision_ids)
        entries = [
            entry
            for entry in self.data["pages"].values()
            if entry["topic_id"] == topic_id
            and entry["source_id"] == source_id
            and entry["revision_ids"] == revisions
        ]
        return sorted(entries, key=lambda entry: entry["page_index"])

    def page_entries(self, topic_id, source_id, revision_ids):
        return {
            entry["page_index"]: entry
            for entry in self.pages(topic_id, source_id, revision_ids)
        }

    def sources(self, topic_id, revision_ids=None):
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else self.topic(topic_id)["approved_revision_ids"]
        )
        return sorted(
            {
                entry["source_id"]
                for entry in self.data["pages"].values()
                if entry["topic_id"] == topic_id and entry["revision_ids"] == revisions
            }
        )

    def missing_pages(self, topic_id, source_id, revision_ids=None):
        topic = self.topic(topic_id)
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else topic["approved_revision_ids"]
        )
        entries = self.page_entries(topic_id, source_id, revisions)
        return [
            page for page in range(topic["page_count"] or 0) if page not in entries
        ]

    # ------------------------------------------------------------------
    # requests / resume
    # ------------------------------------------------------------------
    def record_request(
        self,
        *,
        topic_id,
        page_index,
        source_id,
        revision_ids,
        outcome,
        accepted,
        detail=None,
        request_url=None,
    ):
        revisions = sorted(str(item) for item in revision_ids)
        self.data["requests"].append(
            {
                "seq": len(self.data["requests"]) + 1,
                "topic_id": topic_id,
                "page_index": int(page_index),
                "source_id": source_id,
                "revision_ids": revisions,
                "outcome": outcome,
                "accepted": bool(accepted),
                "detail": detail,
                "request_url": request_url,
            }
        )

    def request_log(self, topic_id=None, source_id=None, revision_ids=None):
        entries = self.data["requests"]
        if topic_id is not None:
            entries = [item for item in entries if item["topic_id"] == topic_id]
        if source_id is not None:
            entries = [item for item in entries if item["source_id"] == source_id]
        if revision_ids is not None:
            wanted = sorted(str(item) for item in revision_ids)
            entries = [item for item in entries if item["revision_ids"] == wanted]
        return entries

    def resume_plan(self, topic_id, source_id=None, revision_ids=None, *, reopen=False):
        """Describe exactly which pages a continued run must request.

        Unlike a naive "resume from the last offset" plan, this enumerates the
        real holes in the page grid.  Accepted pages at the current revision
        are excluded; pages accepted under an older revision are not reused.
        """
        topic = self.topic(topic_id)
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else topic["approved_revision_ids"]
        )
        if source_id is None:
            known = self.sources(topic_id, revisions)
            source_id = known[0] if known else None
        if source_id is None:
            pages = list(range(topic["page_count"] or 0))
        else:
            pages = self.missing_pages(topic_id, source_id, revisions)
        return {
            "topic_id": topic_id,
            "source_id": source_id,
            "revision_ids": revisions,
            "reopen": reopen,
            "request_pages": pages,
            "request_count": len(pages),
            "next_page": pages[0] if pages else None,
            "already_accepted_pages": sorted(
                page
                for page in range(topic["page_count"] or 0)
                if page not in pages
            ),
            "requested_before": sorted(
                {
                    item["page_index"]
                    for item in self.request_log(topic_id, source_id, revisions)
                }
            ),
            "unrelated_topics": [
                other for other in self.topic_ids() if other != topic_id
            ],
        }

    # ------------------------------------------------------------------
    # receipts
    # ------------------------------------------------------------------
    def record_receipt(self, receipt):
        problems = verify_receipt(receipt)
        if problems:
            raise ReceiptError("; ".join(problems))
        topic = self.topic(receipt["topic_id"])
        if receipt["query_signature"] != topic["query_signature"]:
            raise ReceiptError("receipt query does not match the topic query")
        if receipt["revision_ids"] != sorted(topic["approved_revision_ids"]):
            raise ReceiptError("receipt revision does not match the topic revision")
        page_count = topic["page_count"]
        if page_count is not None and receipt["page_end"] >= page_count:
            raise ReceiptError("receipt range exceeds the topic page grid")
        self.data["receipts"].append(receipt)
        self._event(
            "receipt_recorded",
            topic_id=receipt["topic_id"],
            source_id=receipt["source_id"],
            receipt_id=receipt["receipt_id"],
        )
        self._refresh_topic_status(receipt["topic_id"])
        self.save()
        return receipt

    def make_page_receipt(
        self,
        *,
        topic_id,
        source_id,
        revision_ids,
        page_start,
        page_end,
        last_confirmed_page,
        first_edge=None,
        last_edge=None,
        page_digests=None,
        receipt_id=None,
        counter_signature=None,
        status="approved",
        signer=None,
        note=None,
    ):
        topic = self.topic(topic_id)
        revisions = sorted(str(item) for item in revision_ids)
        receipt = make_receipt(
            receipt_id=receipt_id
            or "COV-%s-%s-%d-%d" % (topic_id, source_id, page_start, page_end),
            topic_id=topic_id,
            source_id=source_id,
            revision_ids=revisions,
            query_signature=topic["query_signature"],
            page_start=page_start,
            page_end=page_end,
            last_confirmed_page=last_confirmed_page,
            page_size=topic["page_size"],
            first_edge=first_edge,
            last_edge=last_edge,
            page_digests=page_digests,
            status=status,
            counter_signature=counter_signature,
            signer=signer,
            note=note,
        )
        return self.record_receipt(receipt)

    def receipt_from_pages(
        self,
        *,
        topic_id,
        source_id,
        revision_ids,
        page_start,
        page_end,
        receipt_id=None,
        counter_signature=None,
        status="approved",
        **kwargs
    ):
        """Build a receipt from accepted page evidence, with optional status."""
        entries = self.page_entries(topic_id, source_id, revision_ids)
        delivered = [
            page
            for page in range(page_start, page_end + 1)
            if page in entries
        ]
        if not delivered:
            raise ManifestError("no accepted pages exist in the requested range")
        first_page = delivered[0]
        last_page = delivered[-1]
        digests = {
            str(page): entries[page]["content_digest"] for page in delivered
        }
        return self.make_page_receipt(
            topic_id=topic_id,
            source_id=source_id,
            revision_ids=revision_ids,
            page_start=page_start,
            page_end=page_end,
            last_confirmed_page=last_page,
            first_edge=entries[first_page]["first_edge"],
            last_edge=entries[last_page]["last_edge"],
            page_digests=digests,
            receipt_id=receipt_id,
            counter_signature=counter_signature,
            status=status,
            **kwargs
        )

    def receipts(self, topic_id=None, source_id=None, revision_ids=None):
        entries = self.data["receipts"]
        if topic_id is not None:
            entries = [item for item in entries if item["topic_id"] == topic_id]
        if source_id is not None:
            entries = [item for item in entries if item["source_id"] == source_id]
        if revision_ids is not None:
            wanted = sorted(str(item) for item in revision_ids)
            entries = [item for item in entries if item["revision_ids"] == wanted]
        return entries

    def _effective_receipts(self, topic_id, source_id, revisions):
        """Receipts plus page-level evidence for a source.

        Accepted pages are themselves signed evidence: a complete, gap-free
        page grid is equivalent to one per-page receipt set.  Explicit receipts
        are overlaid on top so handover slices and their edge rows are still
        checked.
        """
        receipts = [
            receipt
            for receipt in self.receipts(topic_id, source_id, revisions)
            if receipt.get("status") == "approved"
        ]
        for entry in self.pages(topic_id, source_id, revisions):
            receipts.append(
                make_receipt(
                    receipt_id="PAGE-%s-%s-%d"
                    % (topic_id, source_id, entry["page_index"]),
                    topic_id=topic_id,
                    source_id=source_id,
                    revision_ids=entry["revision_ids"],
                    query_signature=self.topic(topic_id)["query_signature"],
                    page_start=entry["page_index"],
                    page_end=entry["page_index"],
                    last_confirmed_page=entry["page_index"],
                    page_size=entry["page_size"],
                    first_edge=entry["first_edge"],
                    last_edge=entry["last_edge"],
                    page_digests={str(entry["page_index"]): entry["content_digest"]},
                )
            )
        return receipts

    def export_product(self, topic_id, source_id, path):
        """Materialise the accepted records of one full source, policy applied."""
        topic = self.topic(topic_id)
        revisions = topic["approved_revision_ids"]
        candidates = [
            candidate
            for candidate in self.topic_candidates(topic_id, revisions)
            if candidate["kind"] == "single_source"
            and candidate["source_id"] == source_id
        ]
        if not candidates:
            raise ManifestError(
                "source %s is not a complete agreeing source for %s"
                % (source_id, topic_id)
            )
        entries = self.pages(topic_id, source_id, revisions)
        records = []
        for entry in entries:
            for record in entry["records"]:
                if record_is_accepted(
                    record, topic["coordinate_policy"], topic.get("keep_states")
                ):
                    records.append(dict(record))
        _atomic_write(
            path,
            {
                "schema": "pygbif-harvest-product/v1",
                "topic_id": topic_id,
                "source_id": source_id,
                "revision_ids": revisions,
                "query_signature": topic["query_signature"],
                "coverage_signature": candidates[0]["coverage_signature"],
                "records": records,
                "record_count": len(records),
                "pages": len(entries),
                "certified": True,
            },
        )
        return path

    def source_coverage(self, topic_id, revision_ids=None):
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else self.topic(topic_id)["approved_revision_ids"]
        )
        sources = sorted(
            {receipt["source_id"] for receipt in self.receipts(topic_id, revision_ids=revisions)}
        )
        results = {}
        for source in sources:
            if source not in self.sources(topic_id, revisions) and not self.receipts(
                topic_id, source, revisions
            ):
                continue
            receipts = self._effective_receipts(topic_id, source, revisions)
            assessment = assess_receipts(receipts, self.topic(topic_id)["page_count"] or 0)
            results[source] = {
                "source_id": source,
                "receipt_count": len(receipts),
                "coverage_signature": assessment["coverage_signature"],
                "gaps": assessment["gaps"],
                "problems": assessment["problems"],
                "complete": assessment["complete"],
            }
        return results

    def topic_candidates(self, topic_id, revision_ids=None):
        topic = self.topic(topic_id)
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else topic["approved_revision_ids"]
        )
        sources = sorted(
            set(self.sources(topic_id, revisions))
            | {
                receipt["source_id"]
                for receipt in self.receipts(topic_id, revision_ids=revisions)
            }
        )
        sources_by_receipts = {
            source: self._effective_receipts(topic_id, source, revisions)
            for source in sources
        }
        return enumerate_candidates(
            revisions, sources_by_receipts, topic["page_count"] or 0
        )

    # ------------------------------------------------------------------
    # reopening
    # ------------------------------------------------------------------
    def reopen(self, topic_id, reason, *, source_id=None):
        topic = self.topic(topic_id)
        topic["status"] = "open"
        self._event("topic_reopened", topic_id=topic_id, reason=reason, source_id=source_id)
        self.save()
        return topic

    def reopened_pages(
        self,
        topic_id,
        *,
        source_id=None,
        supplement_pages=None,
        conflict_pages=None,
        revision_ids=None,
    ):
        """Pages a reopen must revisit for one source.

        The union is pages never accepted at this revision, pages named by a
        verified supplementary signature, and pages named by a verified
        conflict.  Pages accepted at this revision are not revisited unless
        they are explicitly named.
        """
        topic = self.topic(topic_id)
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else topic["approved_revision_ids"]
        )
        count = topic["page_count"]
        if count is None:
            raise ManifestError("topic %s has no page count" % topic_id)
        if source_id is None:
            known = self.sources(topic_id, revisions)
            source_id = known[0] if known else None
        pages = set(
            self.missing_pages(topic_id, source_id, revisions)
            if source_id is not None
            else range(count)
        )
        supplements = list(supplement_pages or [])
        supplements.extend(self.supplementary_pages(topic_id, source_id))
        conflicts = list(conflict_pages or [])
        conflicts.extend(self.conflict_pages(topic_id, source_id))
        for page in supplements:
            self._page_in_topic(topic_id, page, count)
            pages.add(int(page))
        for page in conflicts:
            self._page_in_topic(topic_id, page, count)
            pages.add(int(page))
        accepted = (
            sorted(
                entry["page_index"]
                for entry in self.pages(topic_id, source_id, revisions)
            )
            if source_id is not None
            else []
        )
        return {
            "topic_id": topic_id,
            "source_id": source_id,
            "revision_ids": revisions,
            "pages": sorted(pages),
            "request_count": len(pages),
            "accepted_pages": accepted,
            "revisit_accepted_pages": sorted(set(accepted) & pages),
        }

    def record_supplementary_signature(
        self,
        *,
        topic_id,
        source_id,
        pages,
        signature_id,
        revision_ids=None,
        signer=None,
        reason=None,
    ):
        topic = self.topic(topic_id)
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else topic["approved_revision_ids"]
        )
        pages = sorted(int(page) for page in pages)
        for page in pages:
            self._page_in_topic(topic_id, page, topic["page_count"])
        payload = {
            "signature_id": str(signature_id),
            "topic_id": topic_id,
            "source_id": source_id,
            "revision_ids": revisions,
            "pages": pages,
            "signer": signer,
            "reason": reason,
        }
        record = dict(payload, signature=digest(payload))
        self.data["supplementary_signatures"].append(record)
        self._event(
            "supplementary_signature",
            topic_id=topic_id,
            signature_id=signature_id,
            pages=pages,
        )
        self.save()
        return record

    def supplementary_pages(self, topic_id, source_id=None):
        pages = set()
        for record in self.data["supplementary_signatures"]:
            if record["topic_id"] != topic_id:
                continue
            if source_id is not None and record["source_id"] != source_id:
                continue
            if record["signature"] != digest(
                {
                    key: record[key]
                    for key in (
                        "signature_id",
                        "topic_id",
                        "source_id",
                        "revision_ids",
                        "pages",
                        "signer",
                        "reason",
                    )
                }
            ):
                raise ManifestError(
                    "supplementary signature %s is not intact"
                    % record["signature_id"]
                )
            pages.update(record["pages"])
        return sorted(pages)

    def record_conflict(
        self,
        *,
        topic_id,
        page,
        reason,
        expected=None,
        actual=None,
        source_id=None,
    ):
        topic = self.topic(topic_id)
        self._page_in_topic(topic_id, page, topic["page_count"])
        record = {
            "topic_id": topic_id,
            "source_id": source_id,
            "page": int(page),
            "reason": reason,
            "expected": expected,
            "actual": actual,
            "seq": len(self.data["conflicts"]) + 1,
        }
        self.data["conflicts"].append(record)
        self._event("conflict_recorded", topic_id=topic_id, page=page, reason=reason)
        self.save()
        return record

    def conflicts(self, topic_id=None, source_id=None):
        entries = self.data["conflicts"]
        if topic_id is not None:
            entries = [item for item in entries if item["topic_id"] == topic_id]
        if source_id is not None:
            entries = [item for item in entries if item["source_id"] == source_id]
        return entries

    def conflict_pages(self, topic_id, source_id=None):
        return sorted(
            {
                record["page"]
                for record in self.conflicts(topic_id, source_id)
            }
        )

    def _page_in_topic(self, topic_id, page, count):
        if not isinstance(page, int) or isinstance(page, bool) or page < 0:
            raise ManifestError("page must be a non-negative integer")
        if count is not None and page >= count:
            raise ManifestError(
                "page %d lies outside topic %s (page count %d)"
                % (page, topic_id, count)
            )

    # ------------------------------------------------------------------
    # products
    # ------------------------------------------------------------------
    def issue_product(self, topic_id, *, source_id, product_id, status="issued"):
        topic = self.topic(topic_id)
        candidates = self.topic_candidates(topic_id)
        matching = [
            candidate
            for candidate in candidates
            if candidate["kind"] == "single_source"
            and candidate["source_id"] == source_id
        ]
        if not matching:
            raise ManifestError(
                "source %s does not have complete agreeing coverage for %s"
                % (source_id, topic_id)
            )
        revisions = topic["approved_revision_ids"]
        record = {
            "product_id": str(product_id),
            "topic_id": topic_id,
            "source_id": source_id,
            "revision_ids": revisions,
            "coverage_signature": matching[0]["coverage_signature"],
            "status": status,
            "seq": len(self.data["products"]) + 1,
        }
        self.data["products"].append(record)
        topic["status"] = "issued"
        self._event("product_issued", topic_id=topic_id, product_id=product_id)
        self.save()
        return record

    def products_for(self, topic_id=None):
        entries = self.data["products"]
        if topic_id is not None:
            entries = [item for item in entries if item["topic_id"] == topic_id]
        return entries

    def register_group(
        self,
        topic_group_id,
        *,
        approved_revision_ids=None,
        requires_common_revision=True,
        members=None,
        label=None,
    ):
        """Register a topic group that must co-publish at one common revision."""
        topic_group_id = str(topic_group_id)
        groups = self.data.setdefault("topic_groups", {})
        if topic_group_id in groups:
            raise ManifestError("topic group already registered: %s" % topic_group_id)
        revisions = sorted(str(item) for item in (approved_revision_ids or []))
        record = {
            "topic_group_id": topic_group_id,
            "label": label,
            "approved_revision_ids": revisions,
            "requires_common_revision": bool(requires_common_revision),
            "members": sorted(str(item) for item in (members or [])),
        }
        groups[topic_group_id] = record
        for topic_id in record["members"]:
            if topic_id in self.data["topics"]:
                topic = self.data["topics"][topic_id]
                topic["topic_group_id"] = topic_group_id
                if revisions and not topic["approved_revision_ids"]:
                    topic["approved_revision_ids"] = list(revisions)
        self._event(
            "topic_group_registered",
            topic_group_id=topic_group_id,
            members=record["members"],
        )
        self.save()
        return record

    def group(self, topic_group_id):
        groups = self.data.get("topic_groups", {})
        if topic_group_id in groups:
            return groups[topic_group_id]
        return {"topic_group_id": topic_group_id, "approved_revision_ids": [],
                "requires_common_revision": True, "members": []}

    def group_status(self, topic_group_id):
        group = self.group(topic_group_id)
        topics = [
            topic
            for topic in self.data["topics"].values()
            if topic["topic_group_id"] == topic_group_id
        ]
        if not topics:
            raise ManifestError("unknown topic group: %s" % topic_group_id)
        revisions = sorted(
            {
                tuple(topic["approved_revision_ids"])
                for topic in topics
            }
        )
        group_record = {
            "topic_group_id": topic_group_id,
            "approved_revision_ids": group.get("approved_revision_ids")
            or (list(revisions[0]) if len(revisions) == 1 else []),
            "requires_common_revision": group.get(
                "requires_common_revision",
                any(topic.get("requires_common_revision") for topic in topics),
            ),
        }
        assessments = {}
        for topic in topics:
            topic_id = topic["topic_id"]
            candidates = self.topic_candidates(topic_id)
            assessments[topic_id] = {
                "complete": bool(candidates),
                "candidate": candidates[0] if candidates else None,
                "alternates": candidates[1:],
            }
        result = assess_group(group_record, assessments)
        if len(revisions) > 1:
            result["failures"].append(
                {
                    "reason": "members are approved at incompatible revisions",
                    "revisions": [",".join(item) for item in revisions],
                }
            )
            result["ready"] = False
        return result

    def issue_group(self, topic_group_id, *, product_id, source_choices=None):
        status = self.group_status(topic_group_id)
        if status["requires_common_revision"] and not status["ready"]:
            raise ManifestError(
                "topic group %s cannot be issued: %s"
                % (
                    topic_group_id,
                    "; ".join(
                        failure.get("reason", "unknown")
                        for failure in status["failures"]
                    ),
                )
            )
        source_choices = source_choices or {}
        issued = []
        for member in status["members"]:
            topic_id = member["topic_id"]
            candidates = self.topic_candidates(topic_id)
            single = [
                candidate
                for candidate in candidates
                if candidate["kind"] == "single_source"
            ]
            wanted = source_choices.get(topic_id)
            if wanted is not None:
                if wanted not in [candidate["source_id"] for candidate in single]:
                    raise ManifestError(
                        "requested source %s is not an agreeing full source for %s"
                        % (wanted, topic_id)
                    )
                source_id = wanted
            elif single:
                source_id = single[0]["source_id"]
            elif candidates:
                raise ManifestError(
                    "topic %s needs an explicit source choice among a composite cover"
                    % topic_id
                )
            else:
                raise ManifestError("topic %s has no agreeing full source" % topic_id)
            record = self.issue_product(
                topic_id,
                source_id=source_id,
                product_id="%s-%s" % (product_id, topic_id),
            )
            issued.append(record)
        return {
            "topic_group_id": topic_group_id,
            "product_id": product_id,
            "products": issued,
        }

    # ------------------------------------------------------------------
    # events and status
    # ------------------------------------------------------------------
    def _refresh_topic_status(self, topic_id):
        topic = self.topic(topic_id)
        revisions = topic["approved_revision_ids"]
        if not revisions or topic["page_count"] is None:
            topic["complete_sources"] = []
            if topic["status"] != "issued":
                topic["status"] = "open"
            return
        candidates = self.topic_candidates(topic_id, revisions)
        topic["complete_sources"] = sorted(
            candidate["source_id"]
            for candidate in candidates
            if candidate["kind"] == "single_source"
        )
        if topic["status"] != "issued":
            topic["status"] = "complete" if candidates else "open"

    def note_event(self, event_type, **payload):
        """Append an event to the manifest and save it."""
        self._event(event_type, **payload)
        self.save()
        return self.data["events"][-1]

    def _event(self, event_type, **payload):
        self.data["events"].append(
            {"seq": len(self.data["events"]) + 1, "event": event_type, **payload}
        )

    def to_dict(self):
        return self.data

    # ------------------------------------------------------------------
    # provenance, versions and conflict inspection
    # ------------------------------------------------------------------
    def traceability(self, topic_id, source_id=None, revision_ids=None):
        """Report the true origin of every accepted page.

        For each page this returns the source and revision that produced it,
        the content digest, both boundary records, and the receipt(s) that
        assert that page.  This is how a caller checks "where did this page
        really come from" when more than one deliverable source exists.
        """
        topic = self.topic(topic_id)
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else topic["approved_revision_ids"]
        )
        sources = [source_id] if source_id else self.sources(topic_id, revisions)
        result = {}
        for name in sources:
            pages = {}
            for entry in self.pages(topic_id, name, revisions):
                receipts = [
                    receipt
                    for receipt in self.receipts(topic_id, name, revisions)
                    if receipt["page_start"] <= entry["page_index"]
                    <= max(effective_range(receipt))
                ]
                pages[str(entry["page_index"])] = {
                    "source_id": name,
                    "revision_ids": entry["revision_ids"],
                    "revision_label": entry.get("revision_label"),
                    "page_index": entry["page_index"],
                    "offset": entry["offset"],
                    "page_size": entry["page_size"],
                    "record_count": entry["record_count"],
                    "kept_count": entry.get("kept_count"),
                    "dropped_count": entry.get("dropped_count"),
                    "content_digest": entry["content_digest"],
                    "first_edge": entry["first_edge"],
                    "last_edge": entry["last_edge"],
                    "receipts": [
                        {
                            "receipt_id": receipt["receipt_id"],
                            "page_start": receipt["page_start"],
                            "page_end": receipt["page_end"],
                            "last_confirmed_page": receipt["last_confirmed_page"],
                            "counter_signature": receipt.get("counter_signature"),
                            "status": receipt.get("status"),
                        }
                        for receipt in receipts
                    ],
                }
            result[name] = {
                "source_id": name,
                "revision_ids": revisions,
                "pages": pages,
            }
        return result

    def versions(self, topic_id):
        """Show which revisions are complete and retained for a topic.

        Advancing the approved revision does not discard old evidence: a
        previously complete version stays in place and is reported as
        retained, while the current revision starts a fresh coverage check.
        """
        topic = self.topic(topic_id)
        histories = topic.get("revision_history") or []
        current = topic["approved_revision_ids"]
        revisions = [list(item) for item in histories] or []
        if current and not any(item == current for item in revisions):
            revisions.append(current)
        candidates = {
            _revision_key(item): self.topic_candidates(topic_id, item)
            for item in revisions
        }
        current_key = _revision_key(current)
        versions = []
        for key in sorted(candidates):
            revision = [item for item in revisions if _revision_key(item) == key][0]
            complete = bool(candidates[key])
            versions.append(
                {
                    "revision_ids": revision,
                    "current": key == current_key,
                    "complete": complete,
                    "complete_sources": sorted(
                        candidate["source_id"]
                        for candidate in candidates[key]
                        if candidate["kind"] == "single_source"
                    ),
                    "retained": key != current_key,
                    "accepted_pages": {
                        source: len(self.pages(topic_id, source, revision))
                        for source in self.sources(topic_id, revision)
                    },
                }
            )
        return {
            "topic_id": topic_id,
            "current_revision_ids": current,
            "status": topic["status"],
            "versions": versions,
        }

    def provisional_corrections(self, topic_id, source_id=None):
        return [
            receipt
            for receipt in self.receipts(topic_id, source_id)
            if receipt.get("status") == "provisional"
        ]

    def inspect_page(self, topic_id, source_id, page, revision_ids=None):
        """Return accepted evidence and receipt claims for one page."""
        topic = self.topic(topic_id)
        revisions = (
            sorted(str(item) for item in revision_ids)
            if revision_ids is not None
            else topic["approved_revision_ids"]
        )
        entry = self.accepted_page(topic_id, source_id, revisions, page)
        receipts = [
            receipt
            for receipt in self.receipts(topic_id, source_id, revisions)
            if receipt["page_start"] <= page <= max(effective_range(receipt))
        ]
        return {
            "topic_id": topic_id,
            "source_id": source_id,
            "revision_ids": revisions,
            "page": page,
            "evidence": entry,
            "receipt_claims": receipts,
            "conflicts": [
                conflict
                for conflict in self.conflicts(topic_id, source_id)
                if conflict["page"] == page
            ],
        }

    def inspect_seam(self, topic_id, source_id, left_page, right_page, revision_ids=None):
        """Verify the boundary between two adjacent pages of one source."""
        left = self.inspect_page(topic_id, source_id, left_page, revision_ids)
        right = self.inspect_page(topic_id, source_id, right_page, revision_ids)
        problems = []
        if left["evidence"] is None:
            problems.append("left page has no accepted evidence")
        if right["evidence"] is None:
            problems.append("right page has no accepted evidence")
        if left["evidence"] is not None and right["evidence"] is not None:
            last = left["evidence"]["last_edge"]
            first = right["evidence"]["first_edge"]
            if last is None or first is None:
                problems.append("a boundary page has no edge record")
            elif first["row"] != last["row"] + 1:
                problems.append(
                    "boundary rows are not contiguous: %d then %d"
                    % (last["row"], first["row"])
                )
        return {
            "topic_id": topic_id,
            "source_id": source_id,
            "left_page": left_page,
            "right_page": right_page,
            "left": left["evidence"],
            "right": right["evidence"],
            "problems": problems,
            "valid": not problems,
        }

    def assess(self, topic_id):
        topic = self.topic(topic_id)
        revisions = topic["approved_revision_ids"]
        sources = sorted(
            set(self.sources(topic_id, revisions))
            | {
                receipt["source_id"]
                for receipt in self.receipts(topic_id, revision_ids=revisions)
            }
        )
        sources_by_receipts = {
            source: self._effective_receipts(topic_id, source, revisions)
            for source in sources
        }
        return assess_topic(
            topic_id, revisions, sources_by_receipts, topic["page_count"] or 0
        )
