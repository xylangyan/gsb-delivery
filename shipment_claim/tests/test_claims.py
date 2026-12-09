import os

import pytest

from shipment_claim.catalog import fold
from shipment_claim.crosscheck import reconcile
from shipment_claim.registry import (
    CODE_ONLY,
    EXACT,
    MULTIPLE,
    NONE,
    NOT_ANCESTOR,
)

NEW = "2025-01-15"
OLD = "2015-06-01"


# ------------------------------------------------------------- archive shape
def test_two_dated_archives_exist(registry):
    assert registry.versions == [OLD, NEW]
    for version in registry.versions:
        catalog = registry.catalog(version)
        assert catalog.version == version
        assert len(catalog.regions) > 0


def test_old_archive_reverses_documented_changes(registry):
    old = registry.catalog(OLD)
    new = registry.catalog(NEW)

    # Reused country code: BQ is retired/absent in the old catalogue.
    assert old.get_country("BQ") is None
    assert new.get_country("BQ").alpha_3 == "BES"
    assert old.get_region("BQ-BO") is None
    assert old.get_region("NL-BQ1") is None
    assert new.get_region("BQ-BO") is not None

    # Reparented department and restored/removed regions.
    assert old.get_region("FR-59").parent_code == "FR-NOP"
    assert new.get_region("FR-59").parent_code == "FR-HDF"
    assert old.get_region("FR-NOP").name == "Nord-Pas-de-Calais"
    assert old.get_region("FR-HDF") is None
    assert new.get_region("FR-NOP") is None

    # The historic, withdrawn BQ object is still tracked in both catalogues.
    assert old.get_historic("BQAQ").name == "British Antarctic Territory"
    assert new.get_historic("BQAQ").name == "British Antarctic Territory"


# ------------------------------------------------------------- exact / multi
def test_exact_match_uses_signed_catalog_and_local_label(registry):
    resolution = registry.resolve("DOC-FR-2015", "Noord")
    assert resolution.status == EXACT
    assert resolution.version == OLD
    candidate = resolution.candidates[0]
    assert candidate.region_code == "FR-59"
    assert candidate.country_code == "FR"
    assert candidate.actual_label == "Noord"
    assert candidate.canonical_label == "Nord"
    assert candidate.ancestor_chain == ("FR-NOP",)
    assert {"ATT-LABEL-01", "ATT-ANCESTOR-02", "ATT-ENTITY-03"} <= set(
        candidate.supported_by
    )


def test_same_station_new_catalog_has_new_ancestor(registry):
    resolution = registry.resolve("DOC-FR-2025", "Noord")
    assert resolution.status == EXACT
    candidate = resolution.candidates[0]
    assert candidate.region_code == "FR-59"
    assert candidate.ancestor_chain == ("FR-HDF",)


def test_multiple_provable_candidates_must_coexist(registry):
    resolution = registry.resolve("DOC-BQ-2025", "Bonaire")
    assert resolution.status == MULTIPLE
    pairs = {(c.region_code, c.country_code) for c in resolution.candidates}
    assert pairs == {("BQ-BO", "BQ"), ("NL-BQ1", "NL")}
    catalog = registry.catalog(NEW)
    for candidate in resolution.candidates:
        region = catalog.get_region(candidate.region_code)
        country = catalog.get_country(candidate.country_code)
        # The country and region genuinely coexist under this version.
        assert region is not None and country is not None
        assert region.country_code == candidate.country_code


def test_localized_alternate_name_resolves_multiple(registry):
    resolution = registry.resolve("DOC-EUSTACHE-2025", "Saint Eustache")
    assert resolution.status == MULTIPLE
    assert {c.region_code for c in resolution.candidates} == {
        "BQ-SE",
        "NL-BQ3",
    }
    assert all(c.actual_label == "Saint Eustache" for c in resolution.candidates)


def test_accent_and_case_folding_matches_pycountry(registry):
    catalog = registry.catalog(NEW)
    assert {r.code for r in catalog.find_regions("nord", "en")} >= {"FR-59"}
    assert fold("  SAINT-EUSTACHE ") == "saint-eustache"


# ------------------------------------------------------------- none / invalid
def test_ancestor_combination_no_longer_exists(registry):
    resolution = registry.resolve("DOC-FR-2025-OLD-ANCESTOR", "Nord")
    assert resolution.status == NONE
    fr59 = next(r for r in resolution.rejected if r.region_code == "FR-59")
    assert fr59.reason == NOT_ANCESTOR
    assert fr59.country_code == "FR"
    assert "FR-HDF" in fr59.detail


def test_relation_absent_in_old_catalog_points_to_real_location(registry):
    resolution = registry.resolve("DOC-BQ-2015", "Bonaire")
    assert resolution.status == NONE
    assert resolution.candidates == []
    location_note = " ".join(resolution.notes)
    assert "BQ-BO" in location_note and "NL-BQ1" in location_note
    assert NEW in location_note


def test_joint_fields_fail_though_each_alone_is_queryable(registry):
    new = registry.catalog(NEW)
    # Each signed fact is individually findable...
    assert new.get_region("FR-59") is not None
    assert new.get_region("FR-HDF") is not None
    # ...but the old ancestor pairing cannot be reconstructed in the new data.
    resolution = registry.resolve("DOC-FR-2025-OLD-ANCESTOR", "Nord")
    assert all(r.reason == NOT_ANCESTOR for r in resolution.rejected)


# ------------------------------------------------------------- continuity
def test_permit_authorises_cross_version_identity(registry):
    outcome = registry.trace_station("STN-FR59", NEW)
    assert outcome["outcome"] == "continued"
    assert outcome["permit_id"] == "PERMIT-2016-FR-REGIONS"
    assert outcome["attestation_id"] == "ATT-ENTITY-03"
    assert outcome["target_region"]["code"] == "FR-59"
    assert outcome["target_region"]["parent_code"] == "FR-HDF"
    assert outcome["target_region"]["ancestor_chain"] == ["FR-HDF"]


def test_code_equality_alone_is_rejected(registry):
    outcome = registry.trace_station("STN-UNAUTHORIZED", NEW)
    assert outcome["outcome"] == "rejected"
    assert outcome["reason"] == CODE_ONLY
    # The code genuinely exists in the target, yet no identity is granted.
    assert registry.catalog(NEW).get_region("FR-59") is not None


def test_historic_reused_codes_are_distinct_objects(registry):
    collision = registry.historic_code_collision("BQ")
    assert collision["current"]["alpha_3"] == "BES"
    historic = {(h["alpha_4"], h["alpha_3"]) for h in collision["historic"]}
    assert ("BQAQ", "ATB") in historic
    assert "BES" not in {h["alpha_3"] for h in collision["historic"]}


# ------------------------------------------------------------- read-back
def test_readback_recovers_original_type_code_and_label(registry):
    record = registry.readback("STN-FR59", language="nl")
    assert record["resolved"] is True
    assert record["version"] == OLD
    assert record["region_code"] == "FR-59"
    assert record["region_type"] == "Metropolitan department"
    assert record["actual_label"] == "Noord"
    assert record["parent_code"] == "FR-NOP"
    assert record["ancestor_chain"][0]["code"] == "FR-NOP"


def test_readback_multiple_candidate_claim_is_uncommitted(registry):
    record = registry.readback("STN-BONAIRE")
    assert record["resolved"] is False
    assert record["status"] == "pending_multiple_candidates"
    assert "type code" in record["detail"]


def test_old_query_reopens_on_its_own_catalog_despite_permit(registry):
    # The permit exists, yet a standalone old document must be answered with
    # the old catalogue's own ancestor, never the new one.
    resolution = registry.resolve("DOC-FR-2015", "Noord")
    assert resolution.candidates[0].ancestor_chain == ("FR-NOP",)


# ------------------------------------------------------------- real pycountry
@pytest.mark.parametrize(
    "document_id",
    [
        "DOC-FR-2015",
        "DOC-FR-2025",
        "DOC-FR-2025-OLD-ANCESTOR",
        "DOC-BQ-2025",
        "DOC-BQ-2015",
        "DOC-EUSTACHE-2025",
    ],
)
def test_reconcile_each_document_with_real_pycountry(registry, document_id):
    local_name = registry.get_document(document_id)["local_name"]
    report = reconcile(registry, document_id, local_name)
    assert report["all_ok"] is True, report["checks"]


def test_reconcile_name_match_sets_match_both_archives(registry):
    report_bonaire = reconcile(registry, "DOC-BQ-2025", "Bonaire")
    name_check = next(
        c for c in report_bonaire["checks"] if c["check"] == "exact_name_match_set"
    )
    assert name_check["pycountry"] == name_check["engine"]
    assert name_check["pycountry"] == ["BQ-BO", "NL-BQ1"]

    report_nord = reconcile(registry, "DOC-FR-2015", "Noord")
    nord_check = next(
        c for c in report_nord["checks"] if c["check"] == "exact_name_match_set"
    )
    assert "FR-59" in nord_check["pycountry"]
    assert nord_check["ok"] is True


def test_archives_load_through_pycountry_loader(registry):
    from shipment_claim.crosscheck import pycountry_databases

    for version in registry.versions:
        version_dir = os.path.join(registry.archive_root, version)
        dbs = pycountry_databases(version_dir)
        assert len(dbs["iso3166-2"]) == len(registry.catalog(version).regions)
        assert len(dbs["iso3166-1"]) == len(registry.catalog(version).countries)
