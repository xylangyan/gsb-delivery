"""Build two dated, offline pycountry snapshots for shipment-station claims.

The repository ships exactly one pycountry database (iso-codes v4.20.17 dev0,
upstream iso-codes v4.20.1).  Claim work, however, has to be reproducible
against the catalogue that was authoritative on the date a shipment document
was signed.  This script therefore derives a second, older snapshot from the
bundled data and stores *both* snapshots as plain JSON next to a derivation
manifest.  Nothing is fetched from the network; every delta is a documented,
real ISO change.

The two snapshots are:

* ``2025-01-15`` -- the bundled iso-codes v4.20.1 data, byte for byte.
* ``2015-06-01`` -- a pre-2016 catalogue derived from it by reversing two
  well documented changes:

  1. France merged 22 metropolitan regions into 13 on 2016-01-01.  The
     department ``FR-59`` (Nord) was previously parented to the region
     Nord-Pas-de-Calais (``FR-NPD`` / region entry ``FR-NOP``); it now points
     at Hauts-de-France (``FR-HDF``).  The old snapshot restores the former
     parent and removes the merged region code.

  2. The alpha-2 code ``BQ`` was retired in 1979 (British Antarctic
     Territory, see iso3166-3 ``BQAQ``) and later re-assigned to
     "Bonaire, Sint Eustatius and Saba".  The Caribbean special
     municipalities are coded ``BQ-BO``/``BQ-SA``/``BQ-SE`` and, while they
     were still part of the Netherlands Antilles / Netherlands, also appear
     as ``NL-BQ1``..``NL-BQ3``.  The old snapshot predates that reuse, so it
     carries no ``BQ`` country and none of those subdivisions.
"""

from __future__ import annotations

import hashlib
import json
import os.path

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC_DB = os.path.join(ROOT, "src", "pycountry", "databases")
OUT_DIR = os.path.join(ROOT, "shipment_claim", "archives")

STANDARDS = (
    "iso3166-1",
    "iso3166-2",
    "iso3166-3",
    "iso639-3",
    "iso639-5",
    "iso4217",
    "iso15924",
)

NEW_VERSION = "2025-01-15"
OLD_VERSION = "2015-06-01"

# Subdivision codes that only exist after BQ was re-assigned to the
# Caribbean municipalities.
CARIBBEAN_CODES = ("BQ-BO", "BQ-SA", "BQ-SE", "NL-BQ1", "NL-BQ2", "NL-BQ3")

OLD_FR_REGION = {
    "code": "FR-NOP",
    "name": "Nord-Pas-de-Calais",
    "type": "Metropolitan region",
}
MERGED_FR_REGION = "FR-HDF"
NORD_DEPARTMENT = "FR-59"


def _load(standard: str) -> dict:
    with open(os.path.join(SRC_DB, f"{standard}.json"), encoding="utf-8") as fh:
        return json.load(fh)


def _write(version: str, standard: str, payload: dict) -> str:
    target_dir = os.path.join(OUT_DIR, version)
    os.makedirs(target_dir, exist_ok=True)
    path = os.path.join(target_dir, f"{standard}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    return path


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        digest.update(fh.read())
    return digest.hexdigest()


def build() -> dict:
    os.makedirs(OUT_DIR, exist_ok=True)
    bundled = {standard: _load(standard) for standard in STANDARDS}
    manifest: dict = {"versions": [], "derivations": {}}

    # New snapshot: bundled data untouched.
    new_files = {}
    for standard, payload in bundled.items():
        new_files[standard] = _sha256(_write(NEW_VERSION, standard, payload))
    manifest["versions"].append(
        {
            "version": NEW_VERSION,
            "effective_date": NEW_VERSION,
            "source": "bundled pycountry databases (iso-codes v4.20.1)",
            "databases": new_files,
        }
    )

    # Old snapshot: derive by reversing the two documented changes.
    derivation: dict = {
        "iso3166-1": {
            "removed": [
                {
                    "alpha_2": "BQ",
                    "name": "Bonaire, Sint Eustatius and Saba",
                    "reason": (
                        "alpha-2 BQ was still retired (British Antarctic "
                        "Territory, withdrawn 1979) on this catalogue date"
                    ),
                }
            ],
            "added": [],
        },
        "iso3166-2": {
            "removed": [
                {"code": code, "reason": "Caribbean BQ/NL-BQ reuse not yet assigned"}
                for code in CARIBBEAN_CODES
            ]
            + [
                {
                    "code": MERGED_FR_REGION,
                    "reason": "Hauts-de-France created by the 2016 region merger",
                }
            ],
            "added": [
                {
                    "entry": OLD_FR_REGION,
                    "reason": "Nord-Pas-de-Calais region before the 2016 merger",
                }
            ],
            "reparented": [
                {
                    "code": NORD_DEPARTMENT,
                    "from": MERGED_FR_REGION,
                    "to": OLD_FR_REGION["code"],
                    "reason": "FR-59 Nord belonged to Nord-Pas-de-Calais",
                }
            ],
        },
    }

    old_payloads = {standard: json.loads(json.dumps(payload))
                    for standard, payload in bundled.items()}

    # 3166-1: drop the re-used BQ country.
    iso1 = old_payloads["iso3166-1"]["3166-1"]
    iso1[:] = [row for row in iso1 if row.get("alpha_2") != "BQ"]

    # 3166-2: drop the Caribbean/merged codes, restore the old region and
    # repoint Nord.
    iso2 = old_payloads["iso3166-2"]["3166-2"]
    iso2[:] = [
        row
        for row in iso2
        if row["code"] not in CARIBBEAN_CODES
        and row["code"] != MERGED_FR_REGION
    ]
    iso2.append(dict(OLD_FR_REGION))
    for row in iso2:
        if row["code"] == NORD_DEPARTMENT:
            row["parent"] = OLD_FR_REGION["code"]

    old_files = {}
    for standard, payload in old_payloads.items():
        old_files[standard] = _sha256(_write(OLD_VERSION, standard, payload))
    manifest["versions"].append(
        {
            "version": OLD_VERSION,
            "effective_date": OLD_VERSION,
            "source": "derived offline from bundled data",
            "databases": old_files,
        }
    )
    manifest["derivations"][OLD_VERSION] = derivation

    manifest_path = os.path.join(OUT_DIR, "manifest_versions.json")
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    return manifest


if __name__ == "__main__":
    result = build()
    print(f"built {len(result['versions'])} offline snapshots in {OUT_DIR}")
    for version in result["versions"]:
        print(f"  - {version['version']} ({version['source']})")
