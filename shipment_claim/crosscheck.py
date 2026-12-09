"""Reconcile the claim engine against real pycountry field queries.

Every offline archive is loaded through pycountry's own
:class:`pycountry.db.Database` machinery (the same loader and index logic the
library uses).  We then assert that the registry's answers agree with the
objects pycountry returns for the same snapshot: counts, exact code lookups,
stored names/types/parents and accent-folded name matching.  This is a true
two-archive "对拍" rather than the engine comparing against itself.
"""

from __future__ import annotations

import gettext
import os

import pycountry.db

from .catalog import Catalog, fold

ROOT_KEY = {
    "iso3166-1": "3166-1",
    "iso3166-2": "3166-2",
    "iso3166-3": "3166-3",
}


class _RawDatabase(pycountry.db.Database):
    # Generic, un-opinionated loader so we can point pycountry at an archive.
    data_class = pycountry.db.Data

    def __init__(self, path: str, root_key: str):
        self.root_key = root_key
        super().__init__(path)


def pycountry_databases(version_dir: str) -> dict[str, _RawDatabase]:
    return {
        standard: _RawDatabase(
            os.path.join(version_dir, f"{standard}.json"), root_key
        )
        for standard, root_key in ROOT_KEY.items()
    }


def reconcile(registry, document_id: str, local_name: str) -> dict:
    """Cross-check one resolution using pycountry-loaded archive objects."""
    document = registry.get_document(document_id)
    version = document["signed_version"]
    language = document["language"]
    catalog: Catalog = registry.catalog(version)

    dbs = pycountry_databases(os.path.join(registry.archive_root, version))
    sub_db = dbs["iso3166-2"]
    country_db = dbs["iso3166-1"]

    resolution = registry.resolve(document_id, local_name)
    checks: list[dict] = []

    # 1. Row counts must match between pycountry and the engine.
    checks.append(
        {
            "check": "subdivision_count",
            "pycountry": len(sub_db),
            "engine": len(catalog.regions),
            "ok": len(sub_db) == len(catalog.regions),
        }
    )
    checks.append(
        {
            "check": "country_count",
            "pycountry": len(country_db),
            "engine": len(catalog.countries),
            "ok": len(country_db) == len(catalog.countries),
        }
    )

    # 2. Every candidate must be the identical object pycountry returns.
    translator = None
    if language not in (None, "en"):
        translator = gettext.translation(
            "iso3166-2", registry.locales_dir, languages=[language]
        )

    for candidate in resolution.candidates:
        raw = sub_db.get(code=candidate.region_code)
        raw_country = country_db.get(alpha_2=candidate.country_code)
        expected_label = (
            translator.gettext(raw.name) if translator else raw.name
        )
        raw_parent = raw._fields.get("parent")
        expected_parent = None
        if raw_parent is not None:
            prefix = candidate.country_code
            expected_parent = (
                raw_parent
                if raw_parent.startswith(f"{prefix}-")
                else f"{prefix}-{raw_parent}"
            )
        checks.append(
            {
                "check": f"candidate {candidate.region_code}",
                "name_ok": raw.name == candidate.canonical_label,
                "type_ok": raw._fields["type"] == candidate.region_type,
                "parent_ok": expected_parent
                == (candidate.ancestor_chain[0]
                    if candidate.ancestor_chain else None),
                "label_ok": expected_label == candidate.actual_label,
                "country_ok": raw_country is not None
                and raw_country.name == candidate.country_name,
                "ok": (
                    raw.name == candidate.canonical_label
                    and raw._fields["type"] == candidate.region_type
                    and expected_parent
                    == (candidate.ancestor_chain[0]
                        if candidate.ancestor_chain else None)
                    and expected_label == candidate.actual_label
                    and raw_country is not None
                    and raw_country.name == candidate.country_name
                ),
            }
        )

    # 3. The pycountry exact-match candidate set (name-folded) must be a
    #    superset of what the engine found before ancestor filtering.
    wanted = fold(local_name)
    pycountry_name_hits = sorted(
        obj.code
        for obj in sub_db
        if any(fold(part) == wanted
               for part in obj._fields["name"].split(";"))
        or (translator and fold(translator.gettext(obj._fields["name"]))
            == wanted)
    )
    engine_name_hits = sorted(
        region.code for region in catalog.find_regions(local_name, language)
    )
    checks.append(
        {
            "check": "exact_name_match_set",
            "pycountry": pycountry_name_hits,
            "engine": engine_name_hits,
            "ok": pycountry_name_hits == engine_name_hits,
        }
    )

    return {
        "document_id": document_id,
        "version": version,
        "status": resolution.status,
        "all_ok": all(item["ok"] for item in checks),
        "checks": checks,
    }
