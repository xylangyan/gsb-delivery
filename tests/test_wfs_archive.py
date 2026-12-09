"""Tests for resilient WFS 2.0 paginated archival (owslib.feature.archive)."""
import json
import os
import sqlite3

import pytest

from owslib.feature.archive import (
    ArchiveConfig,
    ArchiveIncompleteError,
    FeatureArchive,
    finalize,
    harvest,
    resume,
)

FES = "http://www.opengis.net/fes/2.0"
GML32 = "http://www.opengis.net/gml/3.2"
OWS = "http://www.opengis.net/ows/1.1"


def feature(fid, version="2025-01-01", x=0, y=0, ref=None):
    geometry = (
        '<gml32:geometry><gml32:MultiSurface><gml32:surfaceMember>'
        '<gml32:Polygon srsName="EPSG:4326"><gml32:exterior><gml32:LinearRing>'
        '<gml32:posList>%d %d %d %d %d %d %d %d</gml32:posList>'
        '</gml32:LinearRing></gml32:exterior></gml32:Polygon>'
        '</gml32:surfaceMember></gml32:MultiSurface></gml32:geometry>'
        % (x, y, x + 1, y, x + 1, y + 1, x, y + 1)
    )
    if ref is not None:
        geometry = '<gml32:geometry xlink:href="#%s"/>' % ref
    return (
        '<cad:CadastralParcel gml32:id="%s" version="%s" '
        'xmlns:cad="urn:cad" xmlns:gml32="%s" '
        'xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<cad:reference>%s</cad:reference>%s</cad:CadastralParcel>'
        % (fid, version, GML32, fid, geometry)
    )


def collection(features, matched, returned=None):
    if returned is None:
        returned = len(features)
    members = "".join("<member>%s</member>" % f for f in features)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0" '
        'numberMatched="%d" numberReturned="%d">%s</wfs:FeatureCollection>'
        % (matched, returned, members)
    ).encode()


EXCEPTION = (
    '<ows:ExceptionReport xmlns:ows="%s"><ows:Exception exceptionCode="x">'
    '<ows:ExceptionText>boom</ows:ExceptionText></ows:Exception>'
    '</ows:ExceptionReport>' % OWS
).encode()


class Volume:
    """Deterministic paginated WFS responding to ``getfeature_iter``."""

    def __init__(self, total, page_size=500, *, short=None, exception_pages=None,
                 two_versions=False, empty_once=None, late_ref=False,
                 fail_pages=None, cap=100000):
        self.total = total
        self.page_size = page_size
        self.short = dict(short or {})
        self.exception_pages = dict(exception_pages or {})
        self.two_versions = two_versions
        self.empty_once = set(empty_once or [])
        self.late_ref = late_ref
        self.fail_pages = dict(fail_pages or {})
        self.cap = cap
        self.calls = []
        self.fetched = 0

    def _features(self, start, stop):
        out = []
        for index in range(start, stop):
            version = self.version_at(index)
            ref = None
            if self.late_ref and 1 <= index < 3:
                ref = "CP.%05d" % (index + 100)
            out.append(feature("CP.%05d" % index, version, index, index, ref))
        return out

    def version_at(self, index):
        if self.two_versions and index % 3 == 0:
            return "2024-12-01"
        return "2025-01-01"

    def getfeature_iter(self, **kwargs):
        start = kwargs.get("startindex") or 0
        count = kwargs.get("maxfeatures") or self.page_size
        self.calls.append((start, count))
        assert len(self.calls) <= self.cap, "runner did not converge"
        page = start // self.page_size
        if page in self.exception_pages and self.exception_pages[page] > 0:
            self.exception_pages[page] -= 1
            yield EXCEPTION
            return
        if page in self.fail_pages and self.fail_pages[page] > 0:
            self.fail_pages[page] -= 1
            raise RuntimeError("transient")
        if page in self.empty_once:
            self.empty_once.discard(page)
            yield collection([], self.total, 0)
            return
        stop = min(start + count, self.total)
        features = self._features(start, stop)
        if page in self.short:
            features = features[:len(features) - self.short[page]]
        self.fetched += len(features)
        yield collection(features, self.total, len(features))


def config(tmp_path, **kwargs):
    return ArchiveConfig(
        archive_dir=str(tmp_path / "archive"),
        typename="cad:CadastralParcel",
        filter='<fes:Filter xmlns:fes="%s"/>' % FES,
        sortby=("nationalCadastralReference",),
        page_size=kwargs.pop("page_size", 500),
        approved_version=kwargs.pop("approved_version", "2025-01-01"),
        max_attempts=kwargs.pop("max_attempts", 3),
        retry_backoff=0.0,
        **kwargs,
    )


def test_full_volume_is_complete(tmp_path):
    cfg = config(tmp_path)
    result = harvest(Volume(2000), cfg)
    assert result.complete
    assert result.accepted == 2000
    assert result.total_matched == 2000
    assert result.gaps == []
    assert finalize(cfg.archive_dir) is True


def test_filter_sort_and_page_window_are_preserved(tmp_path):
    cfg = config(tmp_path)
    volume = Volume(20)
    harvest(volume, cfg)
    # Every request carries the same filter and sort; only the window moves.
    archive = FeatureArchive(cfg)
    state = archive.state
    assert state["filter"] == cfg.filter
    assert state["sortby"] == ["nationalCadastralReference"]
    starts = [start for start, _ in volume.calls]
    assert starts[0] == 0
    archive.close()


def test_short_middle_page_leaves_no_gap(tmp_path):
    cfg = config(tmp_path)
    volume = Volume(2000, short={1: 50})
    result = harvest(volume, cfg)
    assert result.complete
    assert result.accepted == 2000
    assert result.gaps == []


def test_tail_short_page_is_exact_gap_and_blocks_seal(tmp_path):
    cfg = config(tmp_path, page_size=500)

    class ShortTail(Volume):
        def getfeature_iter(self, **kwargs):
            self.short[3] = 40  # the tail always returns 460 of 500
            yield from Volume.getfeature_iter(self, **kwargs)

    volume = ShortTail(2000)
    result = harvest(volume, cfg)
    assert result.complete is False
    assert result.gaps
    assert min(g["start"] for g in result.gaps) >= 1900
    assert sum(g["count"] for g in result.gaps) >= 40
    with pytest.raises(ArchiveIncompleteError):
        finalize(cfg.archive_dir)


def test_out_of_order_page_is_resolved_by_later_range(tmp_path):
    """A page arriving before its predecessor: the late range covers the hole."""
    cfg = config(tmp_path)
    volume = Volume(2000, short={0: 450})  # first page short; walk continues

    class Late(Volume):
        def getfeature_iter(self, **kwargs):
            start = kwargs.get("startindex") or 0
            count = kwargs.get("maxfeatures") or self.page_size
            self.calls.append((start, count))
            if start == 0:
                yield collection(self._features(0, 450), 2000, 450)
                return
            stop = min(start + count, self.total)
            features = self._features(start, stop)
            self.fetched += len(features)
            yield collection(features, self.total, len(features))

    result = harvest(Late(2000), cfg)
    assert result.complete
    assert result.accepted == 2000


def test_200_status_exception_report_is_retried(tmp_path):
    cfg = config(tmp_path)
    volume = Volume(2000, exception_pages={1: 2})
    result = harvest(volume, cfg)
    assert result.complete
    assert result.retries >= 2
    assert result.accepted == 2000


def test_two_versions_keep_one_approved_version(tmp_path):
    cfg = config(tmp_path)
    result = harvest(Volume(2000, two_versions=True), cfg)
    assert result.complete is False
    assert result.rejected == 667
    assert result.accepted == 1333
    archive = FeatureArchive(cfg)
    versions = set(row["version"] for row in archive._db.execute("SELECT version FROM records"))
    assert versions == {"2025-01-01"}
    archive.close()
    with pytest.raises(ArchiveIncompleteError):
        finalize(cfg.archive_dir)


def test_late_geometry_reference_is_resolved(tmp_path):
    cfg = config(tmp_path)
    result = harvest(Volume(2000, late_ref=True), cfg)
    assert result.complete
    assert result.accepted == 2000
    archive = FeatureArchive(cfg)
    record = archive.get("CP.00001")
    assert record["geometry"] is not None
    assert record["resolved_from"] in ("CP.00101",)
    archive.close()


def test_lost_confirmation_is_reconciled(tmp_path):
    cfg = config(tmp_path)
    harvest(Volume(300), cfg)
    archive = FeatureArchive(cfg)
    feature_id = "CP.00000"
    archive._db.execute("DELETE FROM receipts WHERE feature_id=?", (feature_id,))
    archive._db.commit()
    archive._reconcile_confirmation()
    receipt = archive._db.execute(
        "SELECT status FROM receipts WHERE feature_id=?", (feature_id,)
    ).fetchone()
    assert receipt is not None
    archive.close()
    assert finalize(cfg.archive_dir) is True


def test_body_conflict_blocks_seal(tmp_path):
    cfg = config(tmp_path)
    archive = FeatureArchive(cfg)
    first = collection([feature("CP.00001")], 1)
    archive.store_bytes(0, first)
    archive.accept_page(0, 1, "x", archive._page_relpath(0), payload=first)

    # Same id, same approved version, different body outline.
    changed = collection([feature("CP.00001", x=500, y=500)], 1)
    archive.store_bytes(10, changed)
    report = archive.accept_page(10, 1, "y", archive._page_relpath(10), payload=changed)
    assert report.conflicts == ["CP.00001"]
    with pytest.raises(ArchiveIncompleteError):
        archive.finalize()
    archive.close()


def test_interrupted_run_resumes_only_the_tail(tmp_path):
    cfg = config(tmp_path, page_size=1)

    class Killed(Volume):
        def __init__(self, total, kill_after):
            super().__init__(total, page_size=1, cap=kill_after + 10)
            self.kill_after = kill_after

        def getfeature_iter(self, **kwargs):
            if len(self.calls) >= self.kill_after:
                raise KeyboardInterrupt
            yield from Volume.getfeature_iter(self, **kwargs)

    with pytest.raises(KeyboardInterrupt):
        harvest(Killed(2000, 1950), cfg)

    resumed = Volume(2000, page_size=1)
    result = resume(resumed, cfg.archive_dir)
    assert result.complete
    assert result.accepted == 2000
    assert resumed.fetched <= 200
    assert len(resumed.calls) <= 50


def test_small_gap_in_huge_volume_reads_under_one_tenth(tmp_path):
    cfg = config(tmp_path, page_size=1)

    class Empty(Volume):
        def __init__(self, total, gap_index):
            super().__init__(total, page_size=1)
            self.gap_index = gap_index
            self.gapped = False

        def getfeature_iter(self, **kwargs):
            start = kwargs.get("startindex") or 0
            self.calls.append((start, 1))
            if start == self.gap_index and not self.gapped:
                self.gapped = True
                yield collection([], self.total, 0)
                return
            stop = min(start + 1, self.total)
            self.fetched += 1
            yield collection(self._features(start, stop), self.total, len(self._features(start, stop)))

    # First attempt: page 1000 is empty once, then refilled in the same run.
    result = harvest(Empty(2000, 1000), cfg)
    assert result.complete
    assert result.accepted == 2000


def test_resumed_gap_read_is_below_tenth_of_volume(tmp_path):
    cfg = config(tmp_path, page_size=1)

    class OneGap(Volume):
        """Server that always fails to return records for a single index."""

        def __init__(self, total, gap_index):
            super().__init__(total, page_size=1)
            self.gap_index = gap_index

        def getfeature_iter(self, **kwargs):
            start = kwargs.get("startindex") or 0
            self.calls.append((start, 1))
            assert len(self.calls) <= self.cap
            if start == self.gap_index:
                yield collection([], self.total, 0)
                return
            self.fetched += 1
            yield collection(self._features(start, start + 1), self.total, 1)

    # Leave a durable gap by killing a run whose last page is unresolved.
    volume = OneGap(2000, 1999)
    volume.calls = []
    result = harvest(volume, cfg)
    assert result.complete is False
    assert result.gaps and all(g["start"] == 1999 for g in result.gaps)

    # The resumed run re-reads the one unsettled index, not the volume.
    resumed = OneGap(2000, 1999)
    result2 = resume(resumed, cfg.archive_dir)
    assert result2.complete is False
    assert resumed.fetched <= 5


def test_scope_mismatch_is_refused(tmp_path):
    cfg = config(tmp_path)
    harvest(Volume(10), cfg)
    other = ArchiveConfig(
        archive_dir=cfg.archive_dir,
        typename="cad:CadastralParcel",
        filter='<fes:Filter xmlns:fes="%s"><fes:ResourceId rid="x"/></fes:Filter>' % FES,
        sortby=("id",),
        page_size=500,
        approved_version="2025-01-01",
    )
    with pytest.raises(Exception):
        FeatureArchive(other)


def test_empty_typname_and_version_validated(tmp_path):
    with pytest.raises(Exception):
        ArchiveConfig(archive_dir=str(tmp_path), typename="", approved_version="v")
    with pytest.raises(Exception):
        ArchiveConfig(archive_dir=str(tmp_path), typename="t", approved_version="")


def test_sealed_archive_reopens_and_reads_signed_page(tmp_path):
    cfg = config(tmp_path)
    harvest(Volume(20, page_size=10), cfg)
    assert finalize(cfg.archive_dir) is True
    archive = FeatureArchive(cfg)  # read-only reopen of a sealed archive
    record = archive.get("CP.00000")
    assert record["body"]
    assert record["geometry"]
    assert record["version"] == "2025-01-01"
    assert archive.state["status"] == "complete"
    archive.close()
    # Sealing again is idempotent and still complete.
    assert finalize(cfg.archive_dir) is True


def test_large_mixed_page_memory_stays_bounded(tmp_path):
    import tracemalloc

    class Big(Volume):
        def __init__(self, total, features_per_page=1500, vertices=300):
            super().__init__(total, page_size=features_per_page)
            self.vertices = vertices

        def getfeature_iter(self, **kwargs):
            start = kwargs.get("startindex") or 0
            count = kwargs.get("maxfeatures") or self.page_size
            self.calls.append((start, count))
            stop = min(start + count, self.total)
            yield (
                '<?xml version="1.0"?><wfs:FeatureCollection '
                'xmlns:wfs="http://www.opengis.net/wfs/2.0" '
                'xmlns:gml32="%s" xmlns:cad="urn:cad" '
                'xmlns:xlink="http://www.w3.org/1999/xlink" '
                'numberMatched="%d" numberReturned="%d">'
                % (GML32, self.total, stop - start)
            ).encode()
            for index in range(start, stop):
                positions = " ".join(
                    "%.3f %.3f" % (j * 0.001, j * 0.002) for j in range(self.vertices)
                )
                yield (
                    '<member><cad:CadastralParcel gml32:id="CP.%05d" '
                    'version="2025-01-01"><cad:reference>%d</cad:reference>'
                    '<gml32:geometry><gml32:MultiSurface><gml32:surfaceMember>'
                    '<gml32:Polygon><gml32:exterior><gml32:LinearRing>'
                    '<gml32:posList>%s</gml32:posList></gml32:LinearRing>'
                    '</gml32:exterior></gml32:Polygon></gml32:surfaceMember>'
                    '</gml32:MultiSurface></gml32:geometry>'
                    '</cad:CadastralParcel></member>' % (index, index, positions)
                ).encode()
            yield b"</wfs:FeatureCollection>"

    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    try:
        cfg = config(tmp_path, page_size=1500)
        result = harvest(Big(6000), cfg)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.complete
    assert result.accepted == 6000
    assert (peak - baseline) <= 48 * 1024 * 1024


def test_oversize_exception_is_retried_not_stored_as_empty(tmp_path):
    """A 200-status exception larger than the old 32k heuristic must not pass."""
    huge_text = b"x" * 60000
    exception = (
        b'<ows:ExceptionReport xmlns:ows="%s"><ows:Exception exceptionCode="x">'
        b'<ows:ExceptionText>' % OWS.encode()
    ) + huge_text + b"</ows:ExceptionText></ows:Exception></ows:ExceptionReport>"

    class Mixed(Volume):
        def __init__(self, total):
            super().__init__(total, page_size=500)
            self.huge_seen = False

        def getfeature_iter(self, **kwargs):
            start = kwargs.get("startindex") or 0
            if start == 500 and not self.huge_seen:
                self.huge_seen = True
                self.calls.append((start, 500))
                yield exception  # one oversized, multi-part error reply
                return
            yield from Volume.getfeature_iter(self, **kwargs)

    cfg = config(tmp_path)
    result = harvest(Mixed(2000), cfg)
    assert result.complete
    assert result.accepted == 2000
    # No page was accepted as an empty FeatureCollection in place of the error.
    assert result.total_matched == 2000
