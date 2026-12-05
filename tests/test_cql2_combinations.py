import json

import pytest
from requests_mock import Mocker

from pystac_client import Client
from pystac_client.item_search import ItemSearch

from .cql2_combos import (
    DATA_DIR,
    IllegalFilter,
    build_item_searches,
    build_pipeline,
    check_feasibility,
    load_model,
    load_work_order,
)
from .cql2_combos import cql

QUERYABLES_DIR = DATA_DIR / "queryables"
SEARCH_URL = "https://stac.example.org/search"
ROOT_URL = "https://stac.example.org/"


def _queryables(cid: str) -> dict:
    return json.loads((QUERYABLES_DIR / f"{cid}.json").read_text())


@pytest.fixture(scope="module")
def pipeline() -> dict:
    return build_pipeline(load_work_order())


class TestSchemaDeclarations:
    def test_enums_required_and_openness(self) -> None:
        a = load_model("provider-a")
        b = load_model("provider-b")
        c = load_model("provider-c")

        assert a.fields["resolution"].enum == (10, 30)
        assert a.fields["asset"].enum == ("ortho", "preview")
        assert a.additional_properties is False
        assert b.additional_properties is True
        assert c.additional_properties is False

        assert a.fields["resolution"].required
        assert c.fields["eo:cloud_cover"].required is False
        assert b.fields["eo:cloud_cover"].nullable is True
        assert c.fields["eo:cloud_cover"].nullable is False

        assert len(a.branches) == 2
        assert len(b.branches) == 1
        assert len(c.branches) == 3

    def test_local_ref_resolves_to_enum(self) -> None:
        # The resolution property is a local $ref into $defs, not an inline enum.
        raw = _queryables("provider-a")
        assert raw["properties"]["resolution"]["$ref"] == "#/$defs/resolution_values"
        a = load_model("provider-a")
        assert a.fields["resolution"].enum == (10, 30)

    def test_range_bounds(self) -> None:
        c = load_model("provider-c")
        field = c.fields["band_count"]
        assert (field.minimum, field.maximum) == (1, 13)


class TestBranchLegality:
    @pytest.mark.parametrize(
        "cid,record,expected",
        [
            ("provider-a", {"resolution": 10, "asset": "ortho"}, True),
            ("provider-a", {"resolution": 30, "asset": "preview"}, True),
            ("provider-a", {"resolution": 10, "asset": "preview"}, False),
            ("provider-a", {"resolution": 30, "asset": "ortho"}, False),
            ("provider-b", {"resolution": 30, "asset": "preview"}, True),
            ("provider-b", {"resolution": 10, "asset": "ortho"}, True),
            ("provider-b", {"resolution": 30, "asset": "ortho"}, False),
            ("provider-c", {"platform": "sentinel-2", "processing_level": "L2A"}, True),
            ("provider-c", {"platform": "landsat-8", "processing_level": "L1C"}, True),
            ("provider-c", {"platform": "landsat-9", "processing_level": "L2A"}, True),
            ("provider-c", {"platform": "sentinel-2", "processing_level": "L1C"}, False),
            ("provider-c", {"platform": "landsat-8", "processing_level": "L2A"}, False),
            ("provider-c", {"platform": "landsat-9", "processing_level": "L1C"}, False),
        ],
    )
    def test_pairing_legality(self, cid: str, record: dict, expected: bool) -> None:
        assert cql.record_is_legal(load_model(cid), record) is expected

    def test_open_vs_closed_extra_fields(self) -> None:
        a = load_model("provider-a")
        b = load_model("provider-b")
        record = {"resolution": 10, "asset": "ortho", "undeclared": "x"}
        assert cql.record_is_legal(a, record) is False
        assert cql.record_is_legal(b, record) is True

    def test_null_and_missing_are_distinct_but_not_collapsed(self) -> None:
        b = load_model("provider-b")
        base = {"resolution": 30, "asset": "preview"}

        # Missing property and explicit null are both schema-legal here...
        assert cql.record_is_legal(b, {**base}) is True
        assert cql.record_is_legal(b, {**base, "eo:cloud_cover": None}) is True
        # ...while an out-of-range value is not.
        assert cql.record_is_legal(b, {**base, "eo:cloud_cover": 150}) is False

        lte = cql.lte("eo:cloud_cover", 20)
        # Neither absence nor null satisfies the numeric predicate, but the two
        # states remain semantically distinct in the schema (one is absent, one
        # is an explicit null) and are never merged into one CQL2 condition.
        assert cql.evaluate(lte, base) is False
        assert cql.evaluate(lte, {**base, "eo:cloud_cover": None}) is False
        assert cql.evaluate(lte, {**base, "eo:cloud_cover": 10}) is True

    def test_explicit_null_matches_but_missing_does_not(self) -> None:
        b = load_model("provider-b")
        base = {"resolution": 30, "asset": "preview"}
        is_null = cql.eq("eo:cloud_cover", None)

        # The nullable field permits an explicit null equality predicate...
        cql._assert_predicate_legal(b, is_null, {"eo:cloud_cover"})
        # ...which matches an explicit null but not an absent property.
        assert cql.evaluate(is_null, {**base, "eo:cloud_cover": None}) is True
        assert cql.evaluate(is_null, base) is False

        # A non-nullable field rejects a null predicate outright.
        c = load_model("provider-c")
        with pytest.raises(IllegalFilter):
            cql._assert_predicate_legal(
                c, cql.eq("band_count", None), {"band_count"}
            )


class TestGroupFilters:
    def test_resolution_asset_group_excludes_crosses(self, pipeline: dict) -> None:
        group = pipeline["groups"]["resolution-asset"]
        assert set(group["collections"]) == {"provider-a", "provider-b"}

        # The naive flat in-merge is rejected because it admits cross combos.
        assert "flat in-merge" in group["merges_rejected"]
        for per in group["per_collection"].values():
            assert per["signed_reachable"] is True
            assert per["isolated_excluded"] is True
            assert per["matches_only_schema_legal"] is True

    def test_flat_merge_demonstrably_adds_rejected_crosses(self) -> None:
        a = load_model("provider-a")
        flat = cql.and_(
            cql.in_list("resolution", [10, 30]),
            cql.in_list("asset", ["ortho", "preview"]),
        )
        matched = cql.matched_records(a, flat, ("resolution", "asset"))
        cross_preview_10 = (("asset", "preview"), ("resolution", 10))
        cross_ortho_30 = (("asset", "ortho"), ("resolution", 30))
        # All four cartesian pairings match, including the two illegal crosses.
        assert cross_preview_10 in matched
        assert cross_ortho_30 in matched
        assert len(matched) == 4

    def test_platform_level_group_uses_safe_clustered_merge(
        self, pipeline: dict
    ) -> None:
        group = pipeline["groups"]["platform-level"]
        assert group["merges_applied"] == ["cluster-by-processing_level"]
        assert "flat in-merge" in group["merges_rejected"]
        per = group["per_collection"]["provider-c"]
        assert per["signed_reachable"] is True
        assert per["isolated_excluded"] is True

        flt = group["branch_filter"]
        # All three signed segments are reachable, all three crosses excluded.
        for signed in [
            {"platform": "sentinel-2", "processing_level": "L2A"},
            {"platform": "landsat-8", "processing_level": "L1C"},
            {"platform": "landsat-9", "processing_level": "L2A"},
        ]:
            assert cql.evaluate(flt, signed) is True
        for cross in [
            {"platform": "sentinel-2", "processing_level": "L1C"},
            {"platform": "landsat-8", "processing_level": "L2A"},
            {"platform": "landsat-9", "processing_level": "L1C"},
        ]:
            assert cql.evaluate(flt, cross) is False

    def test_independent_narrowing_is_present_and_satisfiable(
        self, pipeline: dict
    ) -> None:
        flt = pipeline["groups"]["platform-level"]["filter"]
        leaves = [n for n in _walk(flt) if n["op"] == "between"]
        assert any(
            n["args"][0]["property"] == "band_count" and n["args"][1:] == [4, 13]
            for n in leaves
        )
        c = load_model("provider-c")
        assert cql.predicate_is_satisfiable(c, cql.between("band_count", 4, 13))
        assert cql.predicate_is_satisfiable(c, cql.lte("eo:cloud_cover", 20))
        assert cql.predicate_is_satisfiable(c, cql.eq("mosaicked", False))
        # An interval above the declared maximum is unsatisfiable.
        assert cql.predicate_is_satisfiable(c, cql.between("band_count", 50, 60)) is False


def _walk(node: dict):
    yield node
    if node["op"] in ("and", "or"):
        for child in node["args"]:
            yield from _walk(child)


class TestPredicateLegality:
    def test_undeclared_field_rejected_on_closed_schema(self) -> None:
        a = load_model("provider-a")
        with pytest.raises(IllegalFilter):
            cql._assert_predicate_legal(
                a, cql.eq("not_a_field", "x"), {"resolution", "asset"}
            )

    def test_open_schema_still_requires_declared_queryable(self) -> None:
        b = load_model("provider-b")
        with pytest.raises(IllegalFilter):
            cql._assert_predicate_legal(
                b, cql.eq("undeclared", "x"), {"resolution", "asset"}
            )

    def test_unapproved_field_rejected(self) -> None:
        b = load_model("provider-b")
        with pytest.raises(IllegalFilter):
            cql._assert_predicate_legal(
                b, cql.eq("eo:cloud_cover", 10), {"resolution", "asset"}
            )

    def test_enum_and_null_domain_enforced(self) -> None:
        a = load_model("provider-a")
        with pytest.raises(IllegalFilter):
            cql._assert_predicate_legal(a, cql.eq("resolution", 99), {"resolution"})
        b = load_model("provider-b")
        with pytest.raises(IllegalFilter):
            cql._assert_predicate_legal(
                b, cql.eq("resolution", None), {"resolution"}
            )

    def test_isolated_that_is_actually_legal_is_refused(self) -> None:
        a = load_model("provider-a")
        # ortho/10 is schema-legal, so claiming it must be "isolated" is invalid.
        with pytest.raises(IllegalFilter):
            cql.build_group_filter(
                group_id="g",
                models={"provider-a": a},
                signed_by={"provider-a": [{"resolution": 30, "asset": "preview"}]},
                isolated_by={"provider-a": [{"resolution": 10, "asset": "ortho"}]},
                approved_by={"provider-a": ["resolution", "asset"]},
                branch_fields=("resolution", "asset"),
            )


class TestFeasibilityQuarantine:
    def test_infeasible_request_is_quarantined_with_branch(self) -> None:
        report = check_feasibility(
            load_model("provider-a"), {"resolution": 10, "asset": "preview"}
        )
        assert report.feasible is False
        assert report.violated_branches == ("if resolution=10 then asset='ortho'",)
        assert report.collection_id == "provider-a"

    def test_feasible_request_passes(self) -> None:
        report = check_feasibility(
            load_model("provider-a"), {"resolution": 10, "asset": "ortho"}
        )
        assert report.feasible is True

    def test_other_candidates_remain_publishable(self, pipeline: dict) -> None:
        # The single quarantined request does not block either delivered group.
        assert pipeline["quarantine"][0]["feasible"] is False
        assert len(pipeline["groups"]) == 2
        for group in pipeline["groups"].values():
            for per in group["per_collection"].values():
                assert per["signed_reachable"] is True


class TestRealItemSearch:
    def test_post_cql2_json_request_body(self, pipeline: dict, requests_mock: Mocker) -> None:
        requests_mock.post(
            SEARCH_URL,
            status_code=200,
            json={"features": [{"id": "item-1", "type": "Feature"}], "links": []},
        )
        searches = build_item_searches(pipeline)
        for group_id, search in searches.items():
            assert isinstance(search, ItemSearch)
            items = list(search.items_as_dicts())
            assert items and items[0]["id"] == "item-1"

            sent = requests_mock.last_request.json()
            group = pipeline["groups"][group_id]
            assert sent["filter-lang"] == "cql2-json"
            assert sent["filter"] == group["filter"]
            assert sent["collections"] == group["collections"]

    def test_parameters_use_post_and_keep_filter_dict(self, pipeline: dict) -> None:
        for search in build_item_searches(pipeline).values():
            params = search.get_parameters()
            assert params["filter-lang"] == "cql2-json"
            assert isinstance(params["filter"], dict)

    def test_request_snapshot_stays_in_sync(self, pipeline: dict) -> None:
        snapshot = json.loads((DATA_DIR / "itemsearch-requests.json").read_text())
        searches = build_item_searches(pipeline)
        for group_id, search in searches.items():
            # JSON round-trip normalizes ItemSearch's collections tuple to a list.
            normalized = json.loads(json.dumps(search.get_parameters()))
            assert snapshot["groups"][group_id]["json"] == normalized
            assert snapshot["groups"][group_id]["method"] == search.method
            assert snapshot["groups"][group_id]["url"] == search.url
        assert list(snapshot["groups"]) == list(pipeline["groups"])
        assert snapshot["quarantine"] == json.loads(
            json.dumps(pipeline["quarantine"])
        )

    def test_single_collection_keeps_original_interface(
        self, requests_mock: Mocker
    ) -> None:
        root = {
            "type": "Catalog",
            "id": "stac",
            "stac_version": "1.1.0",
            "description": "offline test api",
            "conformsTo": [
                "https://api.stacspec.org/v1.0.0/core",
                "https://api.stacspec.org/v1.0.0/ogcapi-features",
                "https://api.stacspec.org/v1.0.0/item-search",
                "https://api.stacspec.org/v1.0.0/item-search#filter",
                "https://api.stacspec.org/v1.0.0/collections",
            ],
            "links": [
                {"rel": "self", "href": ROOT_URL, "type": "application/json"},
                {
                    "rel": "search",
                    "href": SEARCH_URL,
                    "type": "application/geo+json",
                    "method": "GET",
                },
                {
                    "rel": "search",
                    "href": SEARCH_URL,
                    "type": "application/geo+json",
                    "method": "POST",
                },
                {
                    "rel": "data",
                    "href": f"{ROOT_URL}collections",
                    "type": "application/json",
                },
            ],
        }
        collection = {
            "type": "Collection",
            "id": "provider-a",
            "stac_version": "1.1.0",
            "license": "other",
            "description": "provider-a",
            "extent": {
                "spatial": {"bbox": [[-180, -90, 180, 90]]},
                "temporal": {"interval": [["2020-01-01T00:00:00Z", None]]},
            },
            "links": [
                {
                    "rel": "items",
                    "href": f"{ROOT_URL}collections/provider-a/items",
                    "type": "application/geo+json",
                },
                {
                    "rel": "http://www.opengis.net/def/rel/ogc/1.0/queryables",
                    "href": f"{ROOT_URL}collections/provider-a/queryables",
                    "type": "application/schema+json",
                },
            ],
        }

        requests_mock.get(ROOT_URL, status_code=200, json=root)
        requests_mock.get(
            f"{ROOT_URL}collections/provider-a", status_code=200, json=collection
        )
        requests_mock.get(
            f"{ROOT_URL}collections/provider-a/queryables",
            status_code=200,
            json=_queryables("provider-a"),
        )
        requests_mock.get(
            f"{ROOT_URL}collections/provider-a/items",
            status_code=200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "id": "a-1",
                        "type": "Feature",
                        "stac_version": "1.1.0",
                        "collection": "provider-a",
                        "properties": {"datetime": "2020-01-01T00:00:00Z"},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]
                            ],
                        },
                        "bbox": [0, 0, 1, 1],
                        "links": [],
                        "assets": {},
                    }
                ],
                "links": [],
            },
        )

        api = Client.open(ROOT_URL)
        cc = api.get_collection("provider-a")
        assert cc is not None

        # Archived Queryables are served through the standard endpoint.
        queryables = cc.get_queryables()
        assert set(queryables["properties"]) >= {"resolution", "asset"}

        # Ordinary single-collection reads still use GET .../items (no CQL2 body).
        items = list(cc.get_items())
        assert [item.id for item in items] == ["a-1"]
        last = requests_mock.last_request
        assert last.method == "GET"
        assert "/collections/provider-a/items" in last.url
        assert "filter" not in last.qs
