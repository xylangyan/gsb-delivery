# -*- coding: utf-8 -*-
"""Build independent lookup indexes for collections and reader modes."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .model import Conflict
from .normalize import normalize_lookup_key

MODE_LANGUAGES = {
    "simplified": ("zh",),
    "traditional": ("zh-hant", "zh"),
}
MODE_READER = {
    "simplified": "simplified",
    "traditional": "traditional",
}


def is_simplified_language(language):
    return language in MODE_LANGUAGES["simplified"]


def is_traditional_language(language):
    return language in MODE_LANGUAGES["traditional"]


def language_modes(language):
    modes = []
    if is_simplified_language(language):
        modes.append("simplified")
    if is_traditional_language(language):
        modes.append("traditional")
    return modes


def preferred_language_order(mode):
    if mode == "traditional":
        return ("zh-hant", "zh")
    return ("zh",)


@dataclass
class ModeIndex:
    mode: str
    entries: Dict[str, List[dict]] = field(default_factory=dict)
    display: Dict[str, dict] = field(default_factory=dict)
    lookup_base: Optional[str] = None

    def add(self, key, concept, kind, language=None, value=None, redirect=None):
        key = normalize_lookup_key(key)
        entries = self.entries.setdefault(key, [])
        for entry in entries:
            if entry["concept"] == concept:
                if kind not in entry["kinds"]:
                    entry["kinds"].append(kind)
                if value is not None:
                    label = {"language": language, "value": value, "property": kind}
                    if label not in entry["labels"]:
                        entry["labels"].append(label)
                if redirect is not None and redirect not in entry["redirects"]:
                    entry["redirects"].append(redirect)
                return entry
        entry = {
            "concept": concept,
            "kinds": [kind],
            "labels": [],
            "redirects": [],
        }
        if value is not None:
            entry["labels"].append(
                {"language": language, "value": value, "property": kind}
            )
        if redirect is not None:
            entry["redirects"].append(redirect)
        entries.append(entry)
        return entry

    def concepts_for(self, key):
        key = normalize_lookup_key(key)
        return sorted({entry["concept"] for entry in self.entries.get(key, [])})

    def to_dict(self):
        return {
            "mode": self.mode,
            "lookupBase": self.lookup_base,
            "entries": {
                key: sorted(entries, key=lambda item: item["concept"])
                for key, entries in sorted(self.entries.items())
            },
            "display": {
                concept: values for concept, values in sorted(self.display.items())
            },
        }

    @classmethod
    def from_dict(cls, data):
        index = cls(mode=data["mode"], lookup_base=data.get("lookupBase"))
        index.entries = {
            key: list(entries) for key, entries in data.get("entries", {}).items()
        }
        index.display = dict(data.get("display", {}))
        return index


@dataclass
class CollectionIndex:
    collection: str
    lookup_base: Optional[str] = None
    members: List[str] = field(default_factory=list)
    modes: Dict[str, ModeIndex] = field(default_factory=dict)
    relations: Dict[str, Dict[str, List[str]]] = field(default_factory=dict)
    redirects: List[dict] = field(default_factory=list)
    stats: Dict[str, int] = field(default_factory=dict)

    def mode(self, name):
        if name not in self.modes:
            self.modes[name] = ModeIndex(mode=name, lookup_base=self.lookup_base)
        return self.modes[name]

    def to_dict(self):
        return {
            "collection": self.collection,
            "lookupBase": self.lookup_base,
            "members": self.members,
            "modes": {name: index.to_dict() for name, index in sorted(self.modes.items())},
            "relations": {
                concept: {
                    "broader": sorted(values.get("broader", [])),
                    "narrower": sorted(values.get("narrower", [])),
                }
                for concept, values in sorted(self.relations.items())
            },
            "redirects": self.redirects,
            "stats": self.stats,
        }

    @classmethod
    def from_dict(cls, data):
        index = cls(
            collection=data["collection"],
            lookup_base=data.get("lookupBase"),
            members=list(data.get("members", [])),
            relations={
                concept: {
                    "broader": list(values.get("broader", [])),
                    "narrower": list(values.get("narrower", [])),
                }
                for concept, values in data.get("relations", {}).items()
            },
            redirects=list(data.get("redirects", [])),
            stats=dict(data.get("stats", {})),
        )
        for name, mode_data in data.get("modes", {}).items():
            index.modes[name] = ModeIndex.from_dict(mode_data)
        return index


def _visible_label_languages(vocab, concept, mode):
    """Return languages that a reader mode can see for a concept.

    If the concept has no Chinese label at all, all its languages are visible
    so non-Chinese vocabularies remain searchable.
    """
    languages = set()
    info = vocab.concepts.get(concept)
    if info is not None:
        for prop in ("pref", "alt", "hidden"):
            languages.update(getattr(info, prop).keys())
    languages.update(
        record.language
        for record in vocab.collection_labels.values()
        if record.concept == concept
    )
    languages.update(
        record.language
        for record in vocab.locked_names.values()
        if record.concept == concept
    )
    if not any(lang.startswith("zh") for lang in languages):
        return languages
    return {lang for lang in languages if lang in MODE_LANGUAGES[mode]}


def _select_pref(vocab, collection, concept, mode):
    for language in preferred_language_order(mode):
        locked = vocab.locked_names.get((collection, concept, language))
        if locked is not None:
            return locked.value, language, "locked"
        direct = vocab.collection_labels.get((collection, concept, language))
        if direct is not None and direct.prop == "pref":
            return direct.value, language, "collection"
        info = vocab.concepts.get(concept)
        if info is not None:
            values = info.pref.get(language, [])
            if values:
                return sorted(values)[0], language, "global"
    # No Chinese label: deterministic fallback to any pref label.
    info = vocab.concepts.get(concept)
    if info is not None:
        for language in sorted(info.pref):
            if info.pref[language]:
                value = sorted(info.pref[language])[0]
                if language in MODE_LANGUAGES[mode] or not language.startswith("zh"):
                    return value, language, "fallback"
    return None, None, None


def _add_label_entries(vocab, concept, collection, index, mode, conflicts):
    info = vocab.concepts.get(concept)
    visible = _visible_label_languages(vocab, concept, mode)

    selected = {}
    value, language, source = _select_pref(vocab, collection, concept, mode)
    if value is not None:
        selected[(language, value)] = "pref"
        index.add(value, concept, "pref", language, value)

    if info is not None:
        # Global prefLabels stay searchable as previous/alias names even when a
        # collection-specific prefLabel overrides the displayed name.
        for label_language in sorted(info.pref):
            if visible and label_language not in visible:
                continue
            for label_value in sorted(info.pref[label_language]):
                if (label_language, label_value) in selected:
                    continue
                index.add(label_value, concept, "alias", label_language, label_value)
                selected[(label_language, label_value)] = "alias"
        for prop, kind in (("alt", "alt"), ("hidden", "hidden")):
            for label_language in sorted(info.labels(prop)):
                if visible and label_language not in visible:
                    continue
                for label_value in sorted(info.labels(prop)[label_language]):
                    if (label_language, label_value) in selected:
                        continue
                    index.add(label_value, concept, kind, label_language, label_value)

    for record in sorted(
        vocab.collection_labels.values(),
        key=lambda item: (item.collection, item.concept, item.language),
    ):
        if record.collection != collection or record.concept != concept:
            continue
        if record.prop == "pref":
            continue
        if visible and record.language not in visible:
            continue
        index.add(record.value, concept, record.prop, record.language, record.value)

    for record in sorted(
        vocab.locked_names.values(),
        key=lambda item: (item.collection, item.concept, item.language),
    ):
        if record.collection != collection or record.concept != concept:
            continue
        if visible and record.language not in visible:
            continue
        if (record.language, record.value) in selected:
            continue
        index.add(record.value, concept, "pref", record.language, record.value)


def build_collection_index(vocab, collection, mode_names=None):
    """Build one collection index.

    Returns ``(CollectionIndex, conflicts)``.  Every lookup key is scoped to a
    single collection and reader mode.
    """
    modes = list(mode_names or vocab.modes())
    info = vocab.collections.get(collection)
    members = sorted(info.members) if info else []
    index = CollectionIndex(
        collection=collection,
        lookup_base=info.lookup_base if info else None,
        members=members,
    )
    conflicts = []

    for mode_name in modes:
        index.mode(mode_name)

    for concept in members:
        for mode_name in modes:
            mode_index = index.mode(mode_name)
            _add_label_entries(vocab, concept, collection, mode_index, mode_name, conflicts)

            # Members remain addressable even without usable labels.
            mode_index.add(concept, concept, "concept", None, None)
            entry = mode_index.display.get(concept)
            if entry is None:
                value, language, source = _select_pref(
                    vocab, collection, concept, mode_name
                )
                if value is None:
                    value = concept.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
                    language = None
                    source = "uri"
                entry = {
                    "value": value,
                    "language": language,
                    "source": source,
                    "key": normalize_lookup_key(value),
                }
                mode_index.display[concept] = entry

        concept_info = vocab.concepts.get(concept)
        index.relations[concept] = {
            "broader": sorted(concept_info.broader) if concept_info else [],
            "narrower": sorted(concept_info.narrower) if concept_info else [],
        }

    # Signed redirects are collection- and reader-specific aliases.  A signed
    # redirect owns its slot: resolving it must reach exactly the authorized
    # concept, even when another concept carries a conflicting display label.
    for redirect in vocab.redirects:
        if redirect.collection != collection:
            continue
        for mode_name in modes:
            if mode_name not in redirect.modes:
                continue
            mode_index = index.mode(mode_name)
            key = normalize_lookup_key(redirect.query)
            entries = [
                entry for entry in mode_index.entries.get(key, [])
                if entry["concept"] != redirect.concept
            ]
            if entries:
                conflicts.append(
                    Conflict(
                        code="redirect_slot_conflict",
                        collection=collection,
                        reader=mode_name,
                        concept=entries[0]["concept"],
                        key=key,
                        message=(
                            "a signed redirect slot is claimed by another concept"
                        ),
                        details={
                            "redirect": redirect.uri,
                            "authorizedConcept": redirect.concept,
                            "concepts": sorted(
                                [redirect.concept]
                                + [entry["concept"] for entry in entries]
                            ),
                        },
                    )
                )
            mode_index.entries[key] = [
                {
                    "concept": redirect.concept,
                    "kinds": ["redirect"],
                    "labels": [],
                    "redirects": [
                        {
                            "uri": redirect.uri,
                            "query": redirect.query,
                            "signed": redirect.signed,
                        }
                    ],
                }
            ]
            if redirect.signed:
                index.redirects.append(
                    {
                        "uri": redirect.uri,
                        "query": redirect.query,
                        "key": normalize_lookup_key(redirect.query),
                        "concept": redirect.concept,
                        "mode": mode_name,
                        "signed": True,
                    }
                )

    # A single normalized key may only name one actual concept per
    # collection+reader mode.
    for mode_name in modes:
        mode_index = index.mode(mode_name)
        for key, entries in sorted(mode_index.entries.items()):
            concepts = sorted({entry["concept"] for entry in entries})
            if len(concepts) > 1:
                conflicts.append(
                    Conflict(
                        code="lookup_collision",
                        collection=collection,
                        reader=mode_name,
                        concept=concepts[0],
                        key=key,
                        message=(
                            "normalized lookup slot is claimed by multiple concepts"
                        ),
                        details={"concepts": concepts},
                    )
                )

    # Two reader terminals must each see unique concept names.
    for mode_name in modes:
        seen = {}
        for concept, entry in sorted(index.mode(mode_name).display.items()):
            key = entry["key"]
            other = seen.get(key)
            if other is not None and other != concept:
                conflicts.append(
                    Conflict(
                        code="display_collision",
                        collection=collection,
                        reader=mode_name,
                        concept=other,
                        key=key,
                        message="two members display the same concept name",
                        details={
                            "concepts": sorted([other, concept]),
                            "display": entry["value"],
                        },
                    )
                )
            else:
                seen[key] = concept

    index.stats = {
        "concepts": len(members),
        "lookupSlots": sum(len(index.mode(name).entries) for name in modes),
        "redirects": len(index.redirects),
    }
    return index, conflicts


def validate_redirects(vocab, index):
    """Check that every signed redirect still reaches its authorized URI."""
    conflicts = []
    for redirect in vocab.redirects:
        if not redirect.signed:
            continue
        if redirect.collection not in vocab.collections:
            conflicts.append(
                Conflict(
                    code="redirect_collection_missing",
                    collection=redirect.collection,
                    reader=redirect.modes[0] if redirect.modes else None,
                    concept=redirect.concept,
                    key=normalize_lookup_key(redirect.query),
                    message="signed redirect names an unknown collection",
                )
            )
            continue
        if redirect.concept not in vocab.collections[redirect.collection].members:
            conflicts.append(
                Conflict(
                    code="redirect_target_not_member",
                    collection=redirect.collection,
                    reader=redirect.modes[0] if redirect.modes else None,
                    concept=redirect.concept,
                    key=normalize_lookup_key(redirect.query),
                    message="signed redirect target is not a collection member",
                )
            )
        for mode_name in redirect.modes:
            concepts = index.mode(mode_name).concepts_for(redirect.query)
            if concepts != [redirect.concept]:
                conflicts.append(
                    Conflict(
                        code="redirect_broken",
                        collection=redirect.collection,
                        reader=mode_name,
                        concept=redirect.concept,
                        key=normalize_lookup_key(redirect.query),
                        message=(
                            "signed redirect no longer reaches its authorized concept"
                        ),
                        details={"resolved": concepts, "query": redirect.query},
                    )
                )
    return conflicts
