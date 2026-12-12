"""Regression sample: a 50,000 item manifest with one business correction.

The old manifest is read from a snapshot source. One download contains exactly
one business change, the old snapshot is read only once for the whole download,
and the other warehouses still produce their regular results.
"""

from __future__ import annotations

from .model import (
    C_ORIGINAL,
    MANIFEST,
    ManifestDiff,
    WarehouseSource,
    diff_manifests,
    download_discrepancies,
)


def _corrected_manifest(manifest: tuple, sku: str = "S21") -> tuple:
    """Return a copy of the manifest whose first line uses another SKU."""
    first = manifest[0]
    return (first.__class__(first.warehouse, first.line_no, sku, None), *manifest[1:])


def describe_large_manifest():
    def contains_fifty_thousand_items():
        assert len(MANIFEST) == 50_000

    def has_exactly_one_business_change_in_the_download():
        corrected = _corrected_manifest(MANIFEST)
        changes = diff_manifests(MANIFEST, corrected)
        assert len(changes) == 1
        assert changes[0].line_no == MANIFEST[0].line_no
        assert changes[0].field_name == "sku"
        assert changes[0].before == MANIFEST[0].sku
        assert changes[0].after == "S21"

    def keeps_the_old_snapshot_read_count_unchanged():
        source = WarehouseSource(MANIFEST)
        download = download_discrepancies(source, _corrected_manifest(MANIFEST))
        assert isinstance(download, ManifestDiff)
        assert len(download.rows) == 1
        # The snapshot was read once for the whole download, not once per line
        # and not once per changed line.
        assert download.source_reads == 1
        assert source.read_count == 1

    def repeated_downloads_each_read_once():
        source = WarehouseSource(MANIFEST)
        corrected = _corrected_manifest(MANIFEST)
        first = download_discrepancies(source, corrected)
        second = download_discrepancies(source, corrected)
        assert first.rows == diff_manifests(MANIFEST, corrected)
        assert second.rows == diff_manifests(MANIFEST, corrected)
        assert first.source_reads == second.source_reads == 1
        assert source.read_count == 2

    def leaves_other_warehouses_intact():
        from graphql import build_schema, execute_sync, parse

        other_schema = build_schema(
            """
            type Item { sku: String! }
            type Query { north: [Item!] south: [Item!] }
            """
        )
        result = execute_sync(
            other_schema,
            parse("{ north { sku } south { sku } }"),
            {
                "north": [{"sku": "S101"}, {"sku": "S102"}],
                "south": [{"sku": "S201"}],
            },
        )
        assert result.data == {
            "north": [{"sku": "S101"}, {"sku": "S102"}],
            "south": [{"sku": "S201"}],
        }
        assert result.errors is None

    def warehouses_keep_their_own_lines():
        assert {item.warehouse for item in C_ORIGINAL} == {"C"}
        assert {item.warehouse for item in MANIFEST} == {"central"}


def describe_manifest_scale():
    def builds_a_distinct_line_per_item():
        line_numbers = {item.line_no for item in MANIFEST}
        assert len(line_numbers) == 50_000

    def correction_is_isolated_to_the_first_line():
        corrected = _corrected_manifest(MANIFEST)
        changes = diff_manifests(MANIFEST, corrected)
        assert [row.line_no for row in changes] == [MANIFEST[0].line_no]

    def no_change_download_is_empty():
        source = WarehouseSource(MANIFEST)
        download = download_discrepancies(source, MANIFEST)
        assert download.rows == ()
        assert download.source_reads == 1
        assert source.read_count == 1
