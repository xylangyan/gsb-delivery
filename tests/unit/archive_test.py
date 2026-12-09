"""Tests for the offline archive catalog."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import tracemalloc
from datetime import datetime, timedelta
from unittest import TestCase

from minio.archive import LocalArchive, generate_keypair
from minio.archive.clock import ClockModel, Interval, parse_time
from minio.archive.packet import Body, parse_packet
from minio.archive.store import EvidenceStore


def local(value: str, offset: float) -> str:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    moment = moment + timedelta(seconds=offset)
    return moment.isoformat().replace("+00:00", "Z")


def packet(
        packet_id: str,
        machine: str,
        offset: float,
        sent: str,
        received: str,
        *,
        method: str = "GET",
        url: str = "http://s3.example/bkt/obj?versions",
        body: str | None = None,
        headers: dict[str, str] | None = None,
        status: int = 200,
        bucket: str = "bkt",
        key: str = "obj",
) -> dict:
    return {
        "packet_id": packet_id,
        "machine": machine,
        "request": {
            "method": method,
            "url": url,
            "bucket": bucket,
            "object": key,
            "sent": local(sent, offset),
        },
        "response": {
            "status": status,
            "headers": headers or {},
            "body": body,
            "received": local(received, offset),
        },
    }


def versions_body(entries: list[dict]) -> str:
    chunks = []
    for entry in entries:
        extra = ""
        if entry.get("tags") is not None:
            extra = "<UserTags>" + "&".join(
                f"{name}={value}" for name, value in entry["tags"].items()
            ) + "</UserTags>"
        chunks.append(
            "<Version>"
            f"<Key>{entry.get('key', 'obj')}</Key>"
            f"<VersionId>{entry['version']}</VersionId>"
            f"<IsLatest>{str(entry.get('latest', False)).lower()}</IsLatest>"
            f"<LastModified>{entry['modified']}</LastModified>"
            f"<ETag>&quot;{entry['etag']}&quot;</ETag>"
            f"<Size>{entry.get('size', 10)}</Size>"
            f"{extra}"
            "</Version>"
        )
    if not chunks:
        chunks.append("")
    return (
        '<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        + "".join(chunks)
        + "</ListVersionsResult>"
    )


class ClockTest(TestCase):
    def test_offset_interval_is_not_the_local_reading(self):
        model = ClockModel.symmetric(30, 2)
        interval = model.to_real(100.0, 101.0)
        self.assertEqual(interval, Interval(68.0, 73.0))

    def test_drift_widens_with_distance(self):
        model = ClockModel(
            offset_low=-1, offset_high=1, drift=0.5, reference=0)
        interval = model.to_real(100.0, 100.0)
        self.assertEqual(interval.low, 49.0)
        self.assertEqual(interval.high, 151.0)

    def test_zero_uncertainty_is_not_guessed(self):
        model = ClockModel()
        self.assertEqual(model.to_real(5.0, 5.0), Interval(5.0, 5.0))

    def test_parse_rejects_inverted_range(self):
        with self.assertRaises(ValueError):
            Interval(10, 5)


class PacketTest(TestCase):
    def test_version_and_tag_split(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a", offset=30, uncertainty=1)
        body = versions_body([{
            "version": "v1",
            "modified": "2026-01-01T00:00:00.000Z",
            "etag": "e1",
            "tags": {"Project": "x"},
        }])
        rows = archive.add_packet(packet(
            "p1", "node-a", 30,
            "2026-01-01T01:00:00Z", "2026-01-01T01:00:01Z", body=body))
        self.assertEqual([row.kind for row in rows], ["version", "tag"])
        self.assertEqual(rows[0].body, Body("e1", 10,
                                            "2026-01-01T00:00:00.000Z"))
        self.assertEqual(rows[1].tags, {"Project": "x"})

    def test_digest_mismatch_is_rejected(self):
        archive = LocalArchive.memory()
        with self.assertRaises(ValueError):
            archive.add_packet({
                "packet_id": "bad",
                "sha256": "0" * 64,
                "machine": "node-a",
                "request": {"method": "GET"},
                "response": {"status": 200},
            })

    def test_event_cannot_postdate_its_response(self):
        archive = LocalArchive.memory()
        body = versions_body([{
            "version": "v1",
            "modified": "2026-01-01T02:00:00.000Z",
            "etag": "e1",
        }])
        with self.assertRaises(ValueError):
            archive.add_packet(packet(
                "p1", "node-a", 0,
                "2026-01-01T01:00:00Z", "2026-01-01T01:00:01Z", body=body))

    def test_delete_marker_is_not_a_body(self):
        archive = LocalArchive.memory()
        rows = archive.add_packet(packet(
            "pm", "node-a", 0,
            "2026-01-01T01:00:00Z", "2026-01-01T01:00:01Z",
            method="DELETE",
            headers={"x-amz-delete-marker": "true",
                     "x-amz-version-id": "m1"}))
        self.assertEqual(rows[0].kind, "delete_marker")
        self.assertTrue(rows[0].delete_marker)
        self.assertIsNone(rows[0].body.etag)

    def test_tag_change_does_not_change_body(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        base = {
            "version": "v1",
            "modified": "2026-01-01T00:00:00.000Z",
            "etag": "e1",
        }
        archive.add_packet(packet(
            "p1", "node-a", 0, "2026-01-01T00:10:00Z",
            "2026-01-01T00:10:01Z", body=versions_body([base,
            ] if False else [{**base, "tags": {"Project": "x"}}])))
        archive.add_packet(packet(
            "p2", "node-a", 0, "2026-01-01T00:20:00Z",
            "2026-01-01T00:20:01Z", body=versions_body(
                [{**base, "tags": {"Project": "y"}}])))
        early = archive.catalog("2026-01-01T00:15:00Z",
                                objects=[("bkt", "obj")])
        self.assertEqual(early.entries[0]["tags"], {"Project": "x"})
        self.assertEqual(early.entries[0]["body"]["etag"], "e1")


class CatalogTest(TestCase):
    def test_clock_disagreement_yields_both_conclusions(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a", offset=30, uncertainty=2)
        archive.put_clock("node-b", offset=-10, uncertainty=1)
        old = versions_body([{
            "version": "v1",
            "modified": "2026-01-01T00:00:00.000Z",
            "etag": "e1",
            "latest": True,
        }])
        new = versions_body([
            {
                "version": "v1",
                "modified": "2026-01-01T00:00:00.000Z",
                "etag": "e1",
                "tags": {"Project": "x"},
            },
            {
                "version": "v2",
                "modified": "2026-01-01T01:00:00.000Z",
                "etag": "e2",
                "latest": True,
            },
        ])
        archive.add_packet(packet(
            "p1", "node-a", 30, "2026-01-01T01:10:00Z",
            "2026-01-01T01:10:05Z", body=old))
        archive.add_packet(packet(
            "p2", "node-b", -10, "2026-01-01T01:40:00Z",
            "2026-01-01T01:40:03Z", body=new))
        catalog = archive.catalog(
            "2026-01-01T01:30:00Z", objects=[("bkt", "obj")])
        states = catalog.objects[0]["states"]
        # v2 certainly exists by the point.  The competing listing is captured
        # with a different machine clock, so v1 may still be the current body
        # too; both real combinations survive.
        self.assertEqual(
            {state.get("current_version_id") for state in states},
            {"v1", "v2"},
        )
        self.assertEqual(
            {state["certainty"] for state in states}, {"definite", "possible"})
        v2 = [entry for entry in catalog.entries
              if entry["version_id"] == "v2"][0]
        self.assertEqual(v2["body"]["etag"], "e2")
        self.assertEqual(v2["current_certainty"], "possible")
        v1 = [entry for entry in catalog.entries
              if entry["version_id"] == "v1"][0]
        self.assertIsNone(v1["tags"])
        self.assertEqual(v1["tags_certainty"], "possible")
        later = archive.catalog(
            "2026-01-01T01:45:00Z", objects=[("bkt", "obj")])
        v1_later = [entry for entry in later.entries
                    if entry["version_id"] == "v1"][0]
        self.assertEqual(v1_later["tags"], {"Project": "x"})
        self.assertEqual(v1_later["tags_certainty"], "definite")

    def test_straddling_delete_keeps_visible_and_deleted(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a", offset=0, uncertainty=60)
        archive.add_packet(packet(
            "pm", "node-a", 0, "2026-01-01T01:30:00Z",
            "2026-01-01T01:30:02Z", method="DELETE",
            headers={"x-amz-delete-marker": "true",
                     "x-amz-version-id": "m1"}))
        body = versions_body([{
            "version": "v1",
            "modified": "2026-01-01T00:00:00.000Z",
            "etag": "e1",
            "latest": True,
        }])
        archive.add_packet(packet(
            "p1", "node-a", 0, "2026-01-01T00:09:00Z",
            "2026-01-01T00:09:01Z", body=body))
        catalog = archive.catalog(
            "2026-01-01T01:30:00Z", objects=[("bkt", "obj")])
        states = catalog.objects[0]["states"]
        self.assertEqual(
            {state["state"] for state in states}, {"visible", "deleted"})
        deleted = [state for state in states if state["state"] == "deleted"][0]
        self.assertEqual(deleted["certainty"], "possible")

    def test_exact_delete_hides_body(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        archive.add_packet(packet(
            "pm", "node-a", 0, "2026-01-01T01:30:00Z",
            "2026-01-01T01:30:02Z", method="DELETE",
            headers={"x-amz-delete-marker": "true",
                     "x-amz-version-id": "m1"}))
        body = versions_body([{
            "version": "v1",
            "modified": "2026-01-01T00:00:00.000Z",
            "etag": "e1",
            "latest": True,
        }])
        archive.add_packet(packet(
            "p1", "node-a", 0, "2026-01-01T00:09:00Z",
            "2026-01-01T00:09:01Z", body=body))
        catalog = archive.catalog(
            "2026-01-01T02:00:00Z", objects=[("bkt", "obj")])
        self.assertEqual(catalog.objects[0]["states"][0]["state"], "deleted")

    def test_listing_with_body_and_delete_marker(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        listing = (
            '<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/'
            '2006-03-01/">'
            "<Version><Key>obj</Key><VersionId>v1</VersionId>"
            "<IsLatest>false</IsLatest>"
            "<LastModified>2026-01-01T00:00:00.000Z</LastModified>"
            "<ETag>&quot;e1&quot;</ETag><Size>1</Size></Version>"
            "<DeleteMarker><Key>obj</Key><VersionId>m1</VersionId>"
            "<IsLatest>true</IsLatest>"
            "<LastModified>2026-01-01T01:00:00.000Z</LastModified>"
            "</DeleteMarker>"
            "</ListVersionsResult>"
        )
        archive.add_packet(packet(
            "p1", "node-a", 0, "2026-01-01T01:10:00Z",
            "2026-01-01T01:10:01Z", body=listing))
        before = archive.catalog(
            "2026-01-01T00:30:00Z", objects=[("bkt", "obj")])
        self.assertEqual(before.objects[0]["states"][0]["state"], "visible")
        self.assertFalse([
            entry for entry in before.entries
            if entry["kind"] == "delete-marker"
        ])
        after = archive.catalog(
            "2026-01-01T02:00:00Z", objects=[("bkt", "obj")])
        self.assertEqual(after.objects[0]["states"][0]["state"], "deleted")
        marker_entry = [
            entry for entry in after.entries
            if entry["kind"] == "delete-marker"
        ][0]
        self.assertEqual(marker_entry["presence"], "definite")
        self.assertTrue(marker_entry["current"])

    def test_delete_marker_version_not_in_older_listings(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        archive.add_packet(packet(
            "pm", "node-a", 0, "2026-01-01T01:30:00Z",
            "2026-01-01T01:30:02Z", method="DELETE",
            headers={"x-amz-delete-marker": "true",
                     "x-amz-version-id": "m1"}))
        catalog = archive.catalog(
            "2025-12-31T00:00:00Z", objects=[("bkt", "obj")])
        self.assertEqual(catalog.objects[0]["states"][0]["state"], "absent")

    def test_version_scoped_tag_packet_does_not_change_body(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        body = versions_body([{
            "version": "v1", "etag": "e1", "latest": True,
            "modified": "2026-01-01T00:00:00.000Z",
        }])
        archive.add_packet(packet(
            "pv", "node-a", 0, "2026-01-01T00:10:00Z",
            "2026-01-01T00:10:01Z", body=body))
        tagging = (
            "<Tagging><TagSet><Tag><Key>Project</Key>"
            "<Value>new</Value></Tag></TagSet></Tagging>"
        )
        archive.add_packet(packet(
            "pt", "node-a", 0, "2026-01-01T01:10:00Z",
            "2026-01-01T01:10:01Z", body=tagging,
            url="http://s3.example/bkt/obj?tagging&versionId=v1"))
        early = archive.catalog(
            "2026-01-01T00:30:00Z", objects=[("bkt", "obj")])
        self.assertEqual(early.entries[0]["body"]["etag"], "e1")
        self.assertIsNone(early.entries[0]["tags"])
        late = archive.catalog(
            "2026-01-01T01:30:00Z", objects=[("bkt", "obj")])
        self.assertEqual(late.entries[0]["body"]["etag"], "e1")
        self.assertEqual(late.entries[0]["tags"], {"Project": "new"})
        self.assertEqual(late.entries[0]["tags_certainty"], "definite")

    def test_unversioned_tag_binds_to_sole_version(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        body = versions_body([{
            "version": "v1", "etag": "e1", "latest": True,
            "modified": "2026-01-01T00:00:00.000Z",
        }])
        archive.add_packet(packet(
            "pv", "node-a", 0, "2026-01-01T00:10:00Z",
            "2026-01-01T00:10:01Z", body=body))
        tagging = (
            "<Tagging><TagSet><Tag><Key>Project</Key>"
            "<Value>solo</Value></Tag></TagSet></Tagging>"
        )
        archive.add_packet(packet(
            "pt", "node-a", 0, "2026-01-01T01:10:00Z",
            "2026-01-01T01:10:01Z", body=tagging,
            url="http://s3.example/bkt/obj?tagging"))
        catalog = archive.catalog(
            "2026-01-01T01:30:00Z", objects=[("bkt", "obj")])
        self.assertEqual(
            sorted(entry["version_id"] for entry in catalog.entries), ["v1"])
        self.assertEqual(catalog.entries[0]["tags"], {"Project": "solo"})

    def test_tag_revision_and_later_delete_marker(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        listing = (
            '<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/'
            '2006-03-01/">'
            "<Version><Key>obj</Key><VersionId>v1</VersionId>"
            "<IsLatest>false</IsLatest>"
            "<LastModified>2026-01-01T00:00:00.000Z</LastModified>"
            "<ETag>&quot;e1&quot;</ETag><Size>1</Size>"
            "<UserTags>Project=x</UserTags></Version>"
            "<DeleteMarker><Key>obj</Key><VersionId>m1</VersionId>"
            "<IsLatest>true</IsLatest>"
            "<LastModified>2026-01-01T02:00:00.000Z</LastModified>"
            "</DeleteMarker></ListVersionsResult>"
        )
        archive.add_packet(packet(
            "p1", "node-a", 0, "2026-01-01T02:10:00Z",
            "2026-01-01T02:10:01Z", body=listing))
        tagging = (
            "<Tagging><TagSet><Tag><Key>Project</Key>"
            "<Value>y</Value></Tag></TagSet></Tagging>"
        )
        archive.add_packet(packet(
            "p2", "node-a", 0, "2026-01-01T01:10:00Z",
            "2026-01-01T01:10:01Z", body=tagging,
            url="http://s3.example/bkt/obj?tagging&versionId=v1"))
        mid = archive.catalog(
            "2026-01-01T01:30:00Z", objects=[("bkt", "obj")])
        self.assertEqual(mid.objects[0]["states"][0]["state"], "visible")
        self.assertEqual(
            [entry["tags"] for entry in mid.entries], [{"Project": "y"}])
        late = archive.catalog(
            "2026-01-01T03:00:00Z", objects=[("bkt", "obj")])
        self.assertEqual(late.objects[0]["states"][0]["state"], "deleted")
        tag_states = {
            json.dumps(entry["tags"], sort_keys=True)
            for entry in late.entries if entry["kind"] == "body"
        }
        self.assertEqual(
            tag_states,
            {'{"Project": "x"}', '{"Project": "y"}'},
        )

    def test_catalog_verifies_without_live_archive(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        archive.add_packet(packet(
            "p1", "node-a", 0, "2026-01-01T00:10:00Z",
            "2026-01-01T00:10:01Z", body=versions_body([{
                "version": "v1", "etag": "e1", "latest": True,
                "modified": "2026-01-01T00:00:00.000Z",
            }])))
        catalog = archive.catalog(
            "2026-01-01T00:20:00Z", objects=[("bkt", "obj")])
        document = json.loads(catalog.to_json())
        self.assertTrue(archive.verify(document)["ok"])
        document["objects"][0]["states"][0]["state"] = "deleted"
        self.assertFalse(archive.verify(dict(document))["ok"])

    def test_signed_catalog_and_tamper(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        archive.add_packet(packet(
            "p1", "node-a", 0, "2026-01-01T00:10:00Z",
            "2026-01-01T00:10:01Z", body=versions_body([{
                "version": "v1", "etag": "e1", "latest": True,
                "modified": "2026-01-01T00:00:00.000Z",
            }])))
        private, public = generate_keypair()
        catalog = archive.catalog(
            "2026-01-01T00:20:00Z", objects=[("bkt", "obj")])
        archive.sign(catalog, private)
        self.assertTrue(archive.verify(catalog, public_keys=[public])["ok"])
        tampered = json.loads(catalog.to_json())
        tampered["entries"][0]["body"]["etag"] = "evil"
        self.assertFalse(
            archive.verify(tampered, public_keys=[public])["ok"])

    def test_repacketed_clock_is_constrained_by_signed_metadata(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a", offset=30, uncertainty=2)
        archive.add_packet(packet(
            "p1", "node-a", 30, "2026-01-01T01:10:00Z",
            "2026-01-01T01:10:05Z", body=versions_body([{
                "version": "v1", "etag": "e1", "latest": True,
                "modified": "2026-01-01T00:00:00.000Z",
            }])))
        private, public = generate_keypair()
        catalog = archive.catalog(
            "2026-01-01T01:30:00Z", objects=[("bkt", "obj")])
        archive.sign(catalog, private)
        forged = json.loads(catalog.to_json())
        packet_hash = forged["entries"][0]["witnesses"][0]["packet_hash"]
        forged["packets"][packet_hash]["clock"] = {
            "offset": 0, "uncertainty": 0,
        }
        # The signed metadata still declares node-a's real clock bounds, so
        # the re-derived observation range must not silently widen.
        row = archive.verify(forged, public_keys=[public])
        self.assertFalse(row["signature_check"]["ok"])
        self.assertFalse(row["ok"])
        self.assertTrue(any(
            "does not match its digest" in problem
            or "does not cover" in problem
            for problem in row["problems"]
        ))
        witness = forged["entries"][0]["witnesses"][0]
        self.assertEqual(
            witness["observed_range"]["low"],
            "2026-01-01T01:09:58.000000Z",
        )

    def test_reopen_keeps_real_combinations(self):
        archive = LocalArchive.memory()
        archive.put_clock("node-a")
        base = {
            "version": "v1", "etag": "e1", "latest": True,
            "modified": "2026-01-01T00:00:00.000Z",
        }
        archive.add_packet(packet(
            "p1", "node-a", 0, "2026-01-01T00:10:00Z",
            "2026-01-01T00:10:01Z", body=versions_body(
                [{**base, "tags": {"Project": "x"}}])))
        private, public = generate_keypair()
        first = archive.catalog(
            "2026-01-01T00:20:00Z", objects=[("bkt", "obj")])
        archive.sign(first, private)
        archive.add_packet(packet(
            "p2", "node-a", 0, "2026-01-01T00:19:00Z",
            "2026-01-01T00:19:01Z", body=versions_body(
                [{**base, "tags": {"Project": "y"}}])))
        reopened = archive.reopen(first, private_key=private)
        self.assertNotEqual(reopened.digest(), first.digest())
        tag_states = {
            json.dumps(entry["tags"], sort_keys=True)
            for entry in reopened.entries
        }
        self.assertEqual(tag_states, {'{"Project": "x"}',
                                      '{"Project": "y"}'})
        self.assertTrue(archive.verify(reopened, public_keys=[public])["ok"])
        self.assertTrue(archive.verify(first, public_keys=[public])["ok"])


class ScaleTest(TestCase):
    """Targeted queries must not scan the archive; memory stays bounded."""

    def test_targeted_query_on_million_rows(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "scale.sqlite3")
        store = EvidenceStore(path)
        rows = []
        for index in range(1_000_000):
            rows.append((
                f"e{index}", "p", "h", "node", "b0",
                f"o{index % 1000}", "version", "v", None, 0, None,
                1.0, 2.0, 1.0, 2.0, None, 0, None, 0, "{}", "{}", "{}",
                None, 0,
            ))
        store.connection.executemany(
            "INSERT OR IGNORE INTO evidence (" + ", ".join(
                "evidence_id packet_id packet_hash machine bucket key kind "
                "version_id etag size last_modified created_low created_high "
                "observed_low observed_high is_latest delete_marker tags "
                "tags_clear request_json response_json clock_json status "
                "ordinal".split()
            ) + ") VALUES (" + ", ".join("?" for _ in range(24)) + ")",
            rows,
        )
        store.connection.executemany(
            "INSERT OR IGNORE INTO subjects VALUES (?, ?)",
            {("b0", f"o{index}") for index in range(1000)},
        )
        store.connection.commit()

        tracemalloc.start()
        started = time.perf_counter()
        found = store.evidence_for("b0", "o999", version_id="v")
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        store.close()

        self.assertEqual(len(found), 1000)
        self.assertLess(elapsed, 0.5)
        self.assertLess(peak, 64 * 1024 * 1024)

    def test_query_plan_uses_object_index(self):
        store = EvidenceStore(":memory:")
        plan = store.connection.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM evidence "
            "WHERE bucket = ? AND key = ?",
            ("b", "o"),
        ).fetchall()
        text = " ".join(str(row[-1]) for row in plan)
        self.assertIn("evidence_by_", text)
        self.assertIn("(bucket=? AND key=?)", text)
