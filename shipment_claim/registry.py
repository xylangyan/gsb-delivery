"""Claim resolution and identity continuity across catalogue versions.

Inputs are plain, versioned JSON manifests (documents, signed attestations,
change permits and established claims).  The engine never joins two snapshots
on a code alone: cross-version continuation requires a real change permit plus
the matching same-entity attestations.  Standalone queries always run against
the document's own signed catalogue, even when a permit is present.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

from .catalog import Catalog, MissingRelation

EXACT = "exact"
MULTIPLE = "multiple"
NONE = "none"

ABSENT = "absent"
NOT_ANCESTOR = "not_ancestor"
CODE_ONLY = "code_only_match"


@dataclass(frozen=True)
class Candidate:
    region_code: str
    country_code: str
    country_name: str
    region_type: str
    canonical_label: str
    actual_label: str
    language: str
    version: str
    ancestor_chain: tuple[str, ...]
    exact_match: bool
    supported_by: tuple[str, ...] = ()


@dataclass(frozen=True)
class RejectedCombination:
    region_code: str
    country_code: str | None
    version: str
    reason: str
    detail: str


@dataclass(frozen=True)
class Claim:
    claim_id: str
    station_id: str
    region_code: str
    country_code: str
    region_type: str
    label: str
    established_on_version: str
    status: str
    backed_by: tuple[str, ...] = ()


@dataclass
class Resolution:
    document_id: str
    version: str
    language: str
    query: str
    status: str
    candidates: list[Candidate] = field(default_factory=list)
    rejected: list[RejectedCombination] = field(default_factory=list)
    continuity: dict | None = None
    notes: list[str] = field(default_factory=list)


class VersionedRegistry:
    def __init__(self, archive_root: str, locales_dir: str, manifest_dir: str):
        self.archive_root = archive_root
        self.locales_dir = locales_dir
        self.manifest_dir = manifest_dir
        self.catalogs: dict[str, Catalog] = {}
        self.versions = sorted(
            name
            for name in os.listdir(archive_root)
            if os.path.isdir(os.path.join(archive_root, name))
        )
        self.documents = self._load("documents.json")
        self.attestations = self._load("attestations.json")
        self.permits = self._load("permits.json")
        self._claims_raw = self._load("claims.json")

    def _load(self, filename: str) -> list[dict]:
        with open(os.path.join(self.manifest_dir, filename),
                  encoding="utf-8") as fh:
            return json.load(fh)

    def catalog(self, version: str) -> Catalog:
        if version not in self.catalogs:
            self.catalogs[version] = Catalog(
                version,
                os.path.join(self.archive_root, version),
                self.locales_dir,
            )
        return self.catalogs[version]

    def get_document(self, document_id: str) -> dict:
        for document in self.documents:
            if document["document_id"] == document_id:
                return document
        raise KeyError(f"unknown document {document_id!r}")

    def established_claims(self) -> list[Claim]:
        return [
            Claim(
                claim_id=row["claim_id"],
                station_id=row["station_id"],
                region_code=row["region_code"],
                country_code=row["country_code"],
                region_type=row["type"],
                label=row["label"],
                established_on_version=row["established_on_version"],
                status=row["status"],
                backed_by=tuple(row.get("backed_by", ())),
            )
            for row in self._claims_raw
        ]

    def _attestations_for(self, station_id: str, region_code: str) -> list[dict]:
        return [
            att
            for att in self.attestations
            if att.get("subject") in (region_code, station_id)
            or att.get("station") == station_id
        ]

    # ------------------------------------------------------------- validation
    def _evaluate_region(
        self,
        catalog: Catalog,
        region,
        language: str,
        allowed_ancestors: list[str],
    ) -> tuple[Candidate | None, RejectedCombination | None]:
        actual_label = catalog.translated_label(region.name, language)

        # The country must really exist in this catalogue version.
        try:
            country = catalog.country_of_region(region)
        except MissingRelation as exc:
            return None, RejectedCombination(
                region.code,
                region.country_code,
                catalog.version,
                ABSENT,
                str(exc),
            )

        # The country and the permitted ancestor must hold at the same time.
        if allowed_ancestors:
            try:
                chain = catalog.ancestor_chain(region)
            except MissingRelation as exc:
                return None, RejectedCombination(
                    region.code, region.country_code, catalog.version,
                    ABSENT, str(exc),
                )
            chain_codes = tuple(ancestor.code for ancestor in chain)
            if not any(catalog.inherits(region, ancestor)
                       for ancestor in allowed_ancestors):
                allowed = ", ".join(allowed_ancestors)
                return None, RejectedCombination(
                    region.code,
                    region.country_code,
                    catalog.version,
                    NOT_ANCESTOR,
                    f"{region.code} exists under {region.country_code} but "
                    f"none of [{allowed}] is its ancestor in "
                    f"{catalog.version}; actual chain: "
                    f"{', '.join(chain_codes) or '(top-level)'}",
                )
        else:
            chain = catalog.ancestor_chain(region)
            chain_codes = tuple(ancestor.code for ancestor in chain)

        supporting = tuple(
            att["attestation_id"]
            for att in self._attestations_for("", region.code)
        )
        candidate = Candidate(
            region_code=region.code,
            country_code=country.alpha_2,
            country_name=country.name,
            region_type=region.type,
            canonical_label=region.name,
            actual_label=actual_label,
            language=language,
            version=catalog.version,
            ancestor_chain=chain_codes,
            exact_match=True,
            supported_by=supporting,
        )
        return candidate, None

    # ---------------------------------------------------------------- resolve
    def resolve(self, document_id: str, local_name: str) -> Resolution:
        document = self.get_document(document_id)
        version = document["signed_version"]
        language = document["language"]
        allowed = list(document.get("allowed_ancestors", ()))
        catalog = self.catalog(version)

        resolution = Resolution(
            document_id=document_id,
            version=version,
            language=language,
            query=local_name,
            status=NONE,
            notes=list(document.get("notes", ())),
        )

        matches = catalog.find_regions(local_name, language)
        for region in matches:
            candidate, rejected = self._evaluate_region(
                catalog, region, language, allowed
            )
            if candidate is not None:
                resolution.candidates.append(candidate)
            else:
                resolution.rejected.append(rejected)

        if len(resolution.candidates) == 1:
            resolution.status = EXACT
        elif len(resolution.candidates) > 1:
            resolution.status = MULTIPLE
        else:
            resolution.status = NONE
            self._explain_absence(resolution, local_name)
        return resolution

    def _explain_absence(self, resolution: Resolution, local_name: str) -> None:
        """For a 'no relation here' answer, record where it really exists."""
        catalog = self.catalog(resolution.version)
        here = catalog.find_regions(local_name, resolution.language)
        if here:
            # The name exists locally but every pairing failed the ancestor
            # or country rule; the rejected entries already carry the detail.
            resolution.notes.append(
                f"'{local_name}' exists in {resolution.version} as "
                f"{', '.join(region.code for region in here)} but no "
                "country/ancestor pairing is valid; see rejected entries."
            )
            return

        elsewhere: list[str] = []
        for other_version in self.versions:
            if other_version == resolution.version:
                continue
            other = self.catalog(other_version)
            for region in other.find_regions(local_name, resolution.language):
                country = other.get_country(region.country_code)
                elsewhere.append(
                    f"{region.code} under "
                    f"{region.country_code}"
                    f" ({country.name if country else 'historic'}) "
                    f"in {other_version}"
                )
        if elsewhere:
            resolution.notes.append(
                f"'{local_name}' has no object in {resolution.version}; it is "
                "present at: " + "; ".join(elsewhere)
            )
        else:
            resolution.notes.append(
                f"'{local_name}' is not present in any offline catalogue."
            )

    # --------------------------------------------------------- continuity
    def _permit_for(self, station_id: str, from_version: str,
                    to_version: str) -> dict | None:
        for permit in self.permits:
            for link in permit.get("station_continuity", ()):
                if (
                    link["station"] == station_id
                    and link["from_version"] == from_version
                    and link["to_version"] == to_version
                ):
                    return permit
        return None

    def trace_station(self, station_id: str, target_version: str) -> dict:
        """Continue an established claim into another catalogue version.

        Code equality alone never links two objects; a change permit and the
        same-entity attestation are both required.  Returns a structured
        outcome describing either the bridged identity or the precise reason
        the relation cannot be continued.
        """
        claim = next(
            (item for item in self.established_claims()
             if item.station_id == station_id),
            None,
        )
        if claim is None:
            return {"outcome": "no_claim", "station_id": station_id}

        source = self.catalog(claim.established_on_version)
        target = self.catalog(target_version)
        same_entity = next(
            (
                att
                for att in self.attestations
                if att.get("statement") == "same_entity"
                and att.get("station") == station_id
            ),
            None,
        )

        # Historic objects sharing only a code (e.g. reused alpha_2 BQ) are
        # explicitly never merged.
        target_region = target.get_region(claim.region_code)
        if claim.established_on_version == target_version:
            return {
                "outcome": "same_catalog",
                "station_id": station_id,
                "claim": claim.__dict__,
            }

        permit = self._permit_for(
            station_id, claim.established_on_version, target_version
        )
        if permit is None or same_entity is None:
            reason = CODE_ONLY if target_region is not None else ABSENT
            return {
                "outcome": "rejected",
                "station_id": station_id,
                "reason": reason,
                "detail": (
                    f"{claim.region_code} has no authorised continuation from "
                    f"{claim.established_on_version} to {target_version}; "
                    "matching code alone is not identity"
                ),
            }

        if target_region is None:
            return {
                "outcome": "rejected",
                "station_id": station_id,
                "reason": ABSENT,
                "detail": (
                    f"{claim.region_code} is absent in {target_version}"
                ),
            }

        target_label = target.translated_label(
            target_region.name, "en"
        )
        return {
            "outcome": "continued",
            "station_id": station_id,
            "permit_id": permit["permit_id"],
            "attestation_id": same_entity["attestation_id"],
            "from_version": claim.established_on_version,
            "to_version": target_version,
            "source_claim": claim.__dict__,
            "target_region": {
                "code": target_region.code,
                "type": target_region.type,
                "actual_label": target_label,
                "parent_code": target_region.parent_code,
                "ancestor_chain": [
                    ancestor.code
                    for ancestor in target.ancestor_chain(target_region)
                ],
            },
        }

    # ------------------------------------------------------------- read-back
    def readback(self, station_id: str, language: str = "en") -> dict:
        """Recover, from a warehoused claim, its original type code and the
        actual label that applied on the claim's catalogue date."""
        claim = next(
            (item for item in self.established_claims()
             if item.station_id == station_id),
            None,
        )
        if claim is None:
            return {"outcome": "no_claim", "station_id": station_id}

        catalog = self.catalog(claim.established_on_version)
        result = {
            "outcome": "readback",
            "station_id": station_id,
            "claim_id": claim.claim_id,
            "status": claim.status,
            "version": claim.established_on_version,
            "stored_label": claim.label,
            "stored_type": claim.region_type,
            "backed_by": list(claim.backed_by),
        }
        if claim.region_code is None:
            result["resolved"] = False
            result["detail"] = (
                "Claim is held as multiple candidates; no single type code "
                "has been committed yet."
            )
            return result

        region = catalog.get_region(claim.region_code)
        if region is None:
            result["resolved"] = False
            result["detail"] = (
                f"{claim.region_code} is absent in {claim.established_on_version}"
            )
            return result

        country = catalog.get_country(region.country_code)
        chain = catalog.ancestor_chain(region)
        result.update(
            {
                "resolved": True,
                "region_code": region.code,
                "region_type": region.type,
                "canonical_label": region.name,
                "actual_label": catalog.translated_label(region.name, language),
                "language": language,
                "country_code": region.country_code,
                "country_name": country.name if country else None,
                "parent_code": region.parent_code,
                "ancestor_chain": [
                    {
                        "code": ancestor.code,
                        "label": catalog.translated_label(
                            ancestor.name, language
                        ),
                    }
                    for ancestor in chain
                ],
            }
        )
        return result

    # ------------------------------------------------------------- historic
    def historic_code_collision(self, alpha_2: str) -> dict:
        """Show that equal codes across 3166-1 and 3166-3 are distinct objects."""
        result = {"alpha_2": alpha_2, "current": None, "historic": []}
        seen: dict[str, dict] = {}
        for version, catalog in self.catalogs.items():
            country = catalog.get_country(alpha_2)
            if country is not None:
                result["current"] = {
                    "version": version,
                    "alpha_2": country.alpha_2,
                    "alpha_3": country.alpha_3,
                    "name": country.name,
                }
            for historic in catalog.historic.values():
                if historic.alpha_2 != alpha_2:
                    continue
                entry = seen.setdefault(
                    historic.alpha_4,
                    {
                        "alpha_4": historic.alpha_4,
                        "alpha_3": historic.alpha_3,
                        "name": historic.name,
                        "withdrawal_date": historic.withdrawal_date,
                        "versions": [],
                    },
                )
                entry["versions"].append(version)
        result["historic"] = list(seen.values())
        return result
