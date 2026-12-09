"""A single, immutable catalogue snapshot.

Each :class:`Catalog` reads one dated archive directory and is fully isolated
from every other snapshot and from pycountry's process-global databases, so
two versions can be queried side by side.  Matching deliberately copies
pycountry's rules (accent folding, case insensitivity and ``;``-separated
alternative names) so that every answer here is reproducible with a plain
``pycountry.subdivisions.match(...)`` call against the same snapshot.
"""

from __future__ import annotations

import gettext
import json
import os
import unicodedata
from dataclasses import dataclass, field


def fold(value: str) -> str:
    """pycountry-compatible accent folding for exact matching."""
    if value is None:
        return ""
    if not value.isascii():
        value = "".join(
            ch
            for ch in unicodedata.normalize("NFKD", value)
            if not unicodedata.combining(ch)
        )
    return value.strip().lower()


@dataclass(frozen=True)
class Region:
    code: str
    name: str
    type: str
    country_code: str
    parent_code: str | None
    version: str

    @property
    def labels(self) -> tuple[str, ...]:
        """All exact-match labels, honouring pycountry's ``;`` splits."""
        return tuple(part.strip() for part in self.name.split(";"))


@dataclass(frozen=True)
class Country:
    alpha_2: str
    alpha_3: str
    name: str
    numeric: str | None
    version: str
    historic: bool = False
    alpha_4: str | None = None
    withdrawal_date: str | None = None
    fields: dict = field(default_factory=dict)


class MissingRelation(LookupError):
    """Raised when a country/region/ancestor relation does not exist.

    The :attr:`kind` distinguishes a genuinely absent object ("absent") from a
    present object whose parent relation is invalid ("not_ancestor"), which is
    exactly the "this combination no longer exists" answer.
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class Catalog:
    def __init__(self, version: str, archive_dir: str, locales_dir: str):
        self.version = version
        self.archive_dir = archive_dir
        self.locales_dir = locales_dir
        self._translations: dict[str, gettext.NullTranslations] = {}

        self.countries: dict[str, Country] = {}
        self.historic: dict[str, Country] = {}
        self.regions: dict[str, Region] = {}

        self._load_countries()
        self._load_historic()
        self._load_regions()

    # ------------------------------------------------------------------ load
    def _read(self, standard: str) -> list[dict]:
        path = os.path.join(self.archive_dir, f"{standard}.json")
        with open(path, encoding="utf-8") as fh:
            # File names carry the "iso" prefix; pycountry's JSON root key
            # drops it (iso3166-1.json -> root "3166-1").
            root_key = standard.removeprefix("iso")
            return json.load(fh)[root_key]

    def _load_countries(self) -> None:
        for row in self._read("iso3166-1"):
            country = Country(
                alpha_2=row["alpha_2"],
                alpha_3=row["alpha_3"],
                name=row["name"],
                numeric=row.get("numeric"),
                version=self.version,
                fields=row,
            )
            self.countries[country.alpha_2] = country

    def _load_historic(self) -> None:
        for row in self._read("iso3166-3"):
            country = Country(
                alpha_2=row["alpha_2"],
                alpha_3=row["alpha_3"],
                name=row["name"],
                numeric=row.get("numeric"),
                version=self.version,
                historic=True,
                alpha_4=row.get("alpha_4"),
                withdrawal_date=row.get("withdrawal_date"),
                fields=row,
            )
            # Index by the stable alpha_4; alpha_2 may be reused (e.g. BQ).
            self.historic[country.alpha_4] = country

    def _load_regions(self) -> None:
        for row in self._read("iso3166-2"):
            code = row["code"]
            country_code = code.split("-")[0]
            raw_parent = row.get("parent")
            parent_code = None
            if raw_parent is not None:
                # Mirror SubdivisionHierarchy: prefix the country code when the
                # stored parent omits it.
                parts = raw_parent.split("-")
                parent_code = (
                    raw_parent
                    if parts[0] == country_code
                    else f"{country_code}-{raw_parent}"
                )
            self.regions[code] = Region(
                code=code,
                name=row["name"],
                type=row["type"],
                country_code=country_code,
                parent_code=parent_code,
                version=self.version,
            )

    # ------------------------------------------------------------- translation
    def _translator(self, language: str):
        if language not in self._translations:
            try:
                self._translations[language] = gettext.translation(
                    "iso3166-2", self.locales_dir, languages=[language]
                )
            except FileNotFoundError:
                self._translations[language] = gettext.NullTranslations()
        return self._translations[language]

    def translated_label(self, canonical_name: str, language: str) -> str:
        if language in (None, "en"):
            return canonical_name
        return self._translator(language).gettext(canonical_name)

    # -------------------------------------------------------------- exact find
    def find_regions(self, label: str, language: str) -> list[Region]:
        """Exact local/canonical label match, pycountry ``match`` semantics."""
        wanted = fold(label)
        matches = []
        for region in self.regions.values():
            candidates = list(region.labels)
            if language not in (None, "en"):
                candidates.append(
                    self.translated_label(region.name, language)
                )
            if any(fold(candidate) == wanted for candidate in candidates):
                matches.append(region)
        return sorted(matches, key=lambda region: region.code)

    def get_region(self, code: str) -> Region | None:
        return self.regions.get(code)

    def get_country(self, alpha_2: str) -> Country | None:
        return self.countries.get(alpha_2)

    def get_historic(self, alpha_4: str) -> Country | None:
        return self.historic.get(alpha_4)

    # ------------------------------------------------------------- hierarchy
    def ancestor_chain(self, region: Region) -> list[Region]:
        chain: list[Region] = []
        seen: set[str] = set()
        current = region
        while current.parent_code is not None:
            parent = self.regions.get(current.parent_code)
            if parent is None or parent.code in seen:
                raise MissingRelation(
                    "absent",
                    f"{region.code} references missing parent "
                    f"{current.parent_code} in {self.version}",
                )
            seen.add(parent.code)
            chain.append(parent)
            current = parent
        return chain

    def inherits(self, region: Region, ancestor_code: str) -> bool:
        ancestor_code = ancestor_code.upper()
        return any(ancestor.code == ancestor_code
                   for ancestor in self.ancestor_chain(region))

    def country_of_region(self, region: Region) -> Country:
        country = self.countries.get(region.country_code)
        if country is None:
            raise MissingRelation(
                "absent",
                f"country {region.country_code} for {region.code} is not a "
                f"current country in {self.version}",
            )
        return country
