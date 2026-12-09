"""The signing table (签发表): label categories and their metadata."""

from __future__ import annotations

import csv
from typing import Any, Dict, Iterable, List, Optional

from .model import LabelCategory, read_json


class SigningTable:
    """ Collection of :class:`LabelCategory` rows.

    The table is the authoritative registry of label categories, the languages
    each category applies to, the approval effective date and the optional
    whole-ticket alias.
    """

    def __init__(self, categories: Optional[Iterable[LabelCategory]] = None):
        self._categories: Dict[str, LabelCategory] = {}
        for category in categories or []:
            self.add(category)

    def add(self, category: LabelCategory) -> None:
        if category.category_id in self._categories:
            raise ValueError("Duplicate category id: %s" % category.category_id)
        self._categories[category.category_id] = category

    def get(self, category_id: str) -> LabelCategory:
        return self._categories[category_id]

    def __contains__(self, category_id: str) -> bool:
        return category_id in self._categories

    def __iter__(self):
        return iter(self._categories.values())

    def __len__(self) -> int:
        return len(self._categories)

    @property
    def categories(self) -> List[LabelCategory]:
        return list(self._categories.values())

    def active_categories(self, iso_date: str) -> List[LabelCategory]:
        """ Categories whose approval is effective on ``iso_date``. """
        return [category for category in self._categories.values()
                if category.active_on(iso_date)]

    def categories_for_symbol(self, symbol: Any) -> List[LabelCategory]:
        """ All categories that explicitly contain the exact symbol. """
        key = symbol.value if hasattr(symbol, "value") else symbol
        return [category for category in self._categories.values()
                if key in category.symbol_set()]

    def overlapping_symbols(self,
                            category_ids: Optional[Iterable[str]] = None
                            ) -> Dict[str, List[str]]:
        """ Map each symbol to the categories sharing it.

        Only symbols belonging to two or more categories are returned; these
        are the cases where the approved reading must be consistent.
        """
        scope = set(category_ids) if category_ids is not None \
            else set(self._categories)
        owners: Dict[str, List[str]] = {}
        for category_id in scope:
            category = self._categories[category_id]
            for symbol in category.symbols:
                owners.setdefault(symbol, []).append(category_id)
        return {symbol: ids for symbol, ids in owners.items()
                if len(set(ids)) > 1}

    def alias_for_category(self, category_id: str) -> Optional[str]:
        return self._categories[category_id].ticket_alias

    def to_dict(self) -> Dict[str, Any]:
        return {"format": "gsb1109-signing-table-1",
                "categories": [
                    {
                        "category_id": c.category_id,
                        "name": c.name,
                        "languages": list(c.languages),
                        "effective_date": c.effective_date,
                        "symbols": list(c.symbols),
                        "ticket_alias": c.ticket_alias,
                        "scope_graphs": list(c.scope_graphs),
                        "evidence_class": c.evidence_class,
                        "note": c.note,
                    } for c in self._categories.values()]}

    def write_json(self, path: str) -> None:
        from .model import write_json
        write_json(path, self.to_dict())

    def write_csv(self, path: str) -> None:
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["category_id", "name", "languages",
                             "effective_date", "symbols", "ticket_alias",
                             "scope_graphs", "evidence_class", "note"])
            for category in self._categories.values():
                writer.writerow([
                    category.category_id, category.name,
                    "|".join(category.languages),
                    category.effective_date,
                    "|".join(category.symbols),
                    category.ticket_alias or "",
                    "|".join(category.scope_graphs),
                    category.evidence_class, category.note])

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SigningTable":
        categories = []
        for row in data.get("categories", []):
            categories.append(LabelCategory(
                category_id=row["category_id"],
                name=row.get("name", row["category_id"]),
                languages=list(row.get("languages", [])),
                effective_date=row["effective_date"],
                symbols=list(row.get("symbols", [])),
                ticket_alias=row.get("ticket_alias"),
                scope_graphs=list(row.get("scope_graphs", [])),
                evidence_class=row.get("evidence_class", "declared"),
                note=row.get("note", "")))
        return cls(categories)

    @classmethod
    def from_json(cls, path: str) -> "SigningTable":
        return cls.from_dict(read_json(path))
