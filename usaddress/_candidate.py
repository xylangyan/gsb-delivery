"""Ranked business-field candidates for an address string.

``usaddress.parse`` and ``usaddress.tag`` are deliberately unchanged.  This
module adds an interpretation layer over the same tokenizer and the same CRF
model:

* short token sequences are enumerated exhaustively; longer sequences use an
  exact k-best Viterbi search over the model's transition and state weights;
* the existing ``Second...`` intersection role renaming is applied first, then
  the caller's ``tag_mapping``;
* candidates that would combine disjoint token runs into one business field
  are rejected unless the caller's storage rules explicitly allow the roles
  involved;
* different label sequences that yield the same stored fields, the same
  original token positions for those fields, and the same address type are
  merged by summing their probabilities;
* candidate probabilities stay absolute.  They are never renormalised over
  the accepted mass, so accepted, rejected and unenumerated probability can
  all be inspected.
"""

from __future__ import annotations

import heapq
import itertools
import math
import os
import re
import tempfile
import threading
import typing

import pycrfsuite

import usaddress


class Candidate:
    """One aggregated, storable interpretation of an address.

    The object supports attribute access (``candidate.probability``), mapping
    style access (``candidate["probability"]``), and tuple-style unpacking into
    ``fields, address_type, probability``.
    """

    __slots__ = (
        "fields",
        "positions",
        "address_type",
        "probability",
        "label_sequences",
    )

    def __init__(
        self,
        fields: dict[str, str],
        positions: dict[str, tuple[int, ...]],
        address_type: str,
        probability: float,
        label_sequences: tuple[tuple[str, ...], ...],
    ):
        self.fields = fields
        self.positions = positions
        self.address_type = address_type
        self.probability = probability
        self.label_sequences = label_sequences

    @property
    def score(self) -> float:
        return self.probability

    @property
    def components(self) -> dict[str, str]:
        return self.fields

    @property
    def tagged(self) -> dict[str, str]:
        return self.fields

    @property
    def tags(self) -> dict[str, str]:
        return self.fields

    @property
    def token_positions(self) -> dict[str, tuple[int, ...]]:
        return self.positions

    @property
    def positions_by_field(self) -> dict[str, tuple[int, ...]]:
        return self.positions

    @property
    def labels(self) -> tuple[tuple[str, ...], ...]:
        return self.label_sequences

    @property
    def roles(self) -> tuple[tuple[str, ...], ...]:
        return self.label_sequences

    @property
    def sequences(self) -> tuple[tuple[str, ...], ...]:
        return self.label_sequences

    @property
    def addressType(self) -> str:
        return self.address_type

    @property
    def valid(self) -> bool:
        return True

    def to_dict(self) -> dict[str, typing.Any]:
        return {
            "fields": dict(self.fields),
            "positions": {
                field: list(indexes)
                for field, indexes in self.positions.items()
            },
            "address_type": self.address_type,
            "probability": self.probability,
            "label_sequences": [
                list(sequence) for sequence in self.label_sequences
            ],
        }

    as_dict = to_dict

    def keys(self):
        return self.to_dict().keys()

    def values(self):
        return self.to_dict().values()

    def items(self):
        return self.to_dict().items()

    def get(self, key, default=None):
        try:
            return self[key]
        except (KeyError, IndexError):
            return default

    def __getitem__(self, key):
        if isinstance(key, str):
            if key in (
                "fields",
                "components",
                "tagged",
                "tags",
                "address",
            ):
                return self.fields
            if key in (
                "positions",
                "token_positions",
                "positions_by_field",
            ):
                return self.positions
            if key in ("address_type", "type", "addressType"):
                return self.address_type
            if key in (
                "probability",
                "score",
                "prob",
                "p",
            ):
                return self.probability
            if key in (
                "label_sequences",
                "labels",
                "roles",
                "sequences",
            ):
                return self.label_sequences
            if key in self.fields:
                return self.fields[key]
            raise KeyError(key)
        return (self.fields, self.address_type, self.probability)[key]

    def __iter__(self):
        # ``fields, address_type, probability = candidate``
        yield self.fields
        yield self.address_type
        yield self.probability

    def __len__(self) -> int:
        return 3

    def __eq__(self, other):
        if isinstance(other, Candidate):
            return (
                self.fields == other.fields
                and self.positions == other.positions
                and self.address_type == other.address_type
                and self.probability == other.probability
                and self.label_sequences == other.label_sequences
            )
        if isinstance(other, dict):
            return (
                other.get("fields", other.get("components")) == self.fields
                and other.get("address_type", other.get("type"))
                == self.address_type
                and other.get(
                    "probability", other.get("score", self.probability)
                )
                == self.probability
            )
        if isinstance(other, (tuple, list)):
            if len(other) == 2:
                return tuple(other) == (self.fields, self.address_type)
            if len(other) == 3:
                return tuple(other) == (
                    self.fields,
                    self.address_type,
                    self.probability,
                )
        return NotImplemented

    def __repr__(self) -> str:
        return (
            "Candidate(fields=%r, address_type=%r, probability=%r)"
            % (self.fields, self.address_type, self.probability)
        )


class CandidateReport(typing.NamedTuple):
    """Ranked candidates with explicit probability bookkeeping.

    ``accepted_probability`` and ``rejected_probability`` are absolute masses
    of the enumerated label sequences.  ``unlisted_probability_bound`` bounds
    the mass of sequences that were not enumerated at all.  Candidate
    probabilities therefore do not sum to one over the accepted mass, which is
    intentional: the rejected remainder stays visible.
    """

    candidates: tuple[Candidate, ...]
    address_type: typing.Optional[str]
    accepted_probability: float
    rejected_probability: float
    considered_probability: float
    unlisted_probability_bound: float
    maximum_probability: float
    considered_sequences: int
    unlisted_sequences: int
    complete: bool

    @property
    def valid_probability(self) -> float:
        return self.accepted_probability

    @property
    def invalid_probability(self) -> float:
        return self.rejected_probability

    @property
    def accepted(self) -> float:
        return self.accepted_probability

    @property
    def rejected(self) -> float:
        return self.rejected_probability

    @property
    def unlisted_bound(self) -> float:
        return self.unlisted_probability_bound

    @property
    def remaining_probability_bound(self) -> float:
        return self.unlisted_probability_bound

    @property
    def tail_probability_bound(self) -> float:
        return self.unlisted_probability_bound

    @property
    def listed_probability(self) -> float:
        return sum(candidate.probability for candidate in self.candidates)

    @property
    def omitted_probability(self) -> float:
        """Accepted mass hidden by the ``top_k`` cut (known exactly)."""
        return max(0.0, self.accepted_probability - self.listed_probability)

    @property
    def remaining_probability_bound(self) -> float:
        """Bound on every probability not represented by the listed candidates.

        Includes accepted mass omitted by the ``top_k`` cut plus any
        enumerated-missing mass, so a top-3 report does not imply that the
        omitted explanations are impossible.
        """
        return max(
            0.0,
            self.unlisted_probability_bound + self.omitted_probability,
        )

    @property
    def tail_probability_bound(self) -> float:
        return self.remaining_probability_bound

    @property
    def maximum(self) -> typing.Optional["Candidate"]:
        return self.candidates[0] if self.candidates else None

    def best(self) -> typing.Optional["Candidate"]:
        return self.candidates[0] if self.candidates else None

    def __iter__(self):
        return iter(self.candidates)

    def __len__(self) -> int:
        return len(self.candidates)

    def __getitem__(self, index):
        if isinstance(index, str):
            if hasattr(self, index):
                return getattr(self, index)
            return self.to_dict()[index]
        return self.candidates[index]

    def to_dict(self) -> dict[str, typing.Any]:
        return {
            "candidates": [
                candidate.to_dict() for candidate in self.candidates
            ],
            "address_type": self.address_type,
            "accepted_probability": self.accepted_probability,
            "rejected_probability": self.rejected_probability,
            "considered_probability": self.considered_probability,
            "unlisted_probability_bound": self.unlisted_probability_bound,
            "remaining_probability_bound": self.remaining_probability_bound,
            "maximum_probability": self.maximum_probability,
            "considered_sequences": self.considered_sequences,
            "unlisted_sequences": self.unlisted_sequences,
            "complete": self.complete,
        }

    as_dict = to_dict

    def __repr__(self) -> str:
        return (
            "CandidateReport(candidates=%r, address_type=%r, "
            "accepted_probability=%r, rejected_probability=%r, "
            "unlisted_probability_bound=%r)"
            % (
                list(self.candidates),
                self.address_type,
                self.accepted_probability,
                self.rejected_probability,
                self.unlisted_probability_bound,
            )
        )


class _Model(typing.NamedTuple):
    labels: tuple[str, ...]
    transitions: dict[tuple[str, str], float]
    state_features: dict[tuple[str, str], float]


class _Draft(typing.NamedTuple):
    fields: dict[str, str]
    positions: dict[str, tuple[int, ...]]
    address_type: str
    roles: tuple[str, ...]
    label_sequence: tuple[str, ...]
    tokens: tuple[str, ...]

    @property
    def components(self) -> dict[str, str]:
        return self.fields

    @property
    def tagged(self) -> dict[str, str]:
        return self.fields


_model_cache: dict[int, _Model] = {}
_model_lock = threading.Lock()

_DUMP_LINE = re.compile(r"\(\d+\) (.+) --> (.+): ([+-]?\d+\.\d+)$")
_SECTION = re.compile(
    r"(FILEHEADER|LABELS|ATTRIBUTES|TRANSITIONS|STATE_FEATURES) = \{"
)


# ---------------------------------------------------------------------------
# CRF weights
# ---------------------------------------------------------------------------


def _read_model_dump(tagger) -> _Model:
    """Read state and transition weights from a dumped CRFsuite model.

    pycrfsuite has no public n-best API, but its plain-text dump exposes the
    same weights used by ``Tagger.probability``.  Feature names may contain
    spaces; in this model some even end in ``:`` and the dump splits them
    before `` --> ``.  Continuation lines are therefore stitched back
    together before matching.
    """

    fd, path = tempfile.mkstemp(suffix=".crfsuite-dump")
    os.close(fd)
    try:
        tagger.dump(path)
        with open(path, encoding="utf8") as handle:
            lines = handle.read().splitlines()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    labels: list[tuple[int, str]] = []
    transitions: dict[tuple[str, str], float] = {}
    state_features: dict[tuple[str, str], float] = {}
    section: typing.Optional[str] = None
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            index += 1
            continue
        header = _SECTION.match(stripped)
        if header:
            section = header.group(1)
            index += 1
            continue
        if stripped == "}":
            section = None
            index += 1
            continue
        if section == "LABELS":
            match = re.match(r"(\d+): (.*)", stripped)
            if match:
                labels.append((int(match.group(1)), match.group(2)))
        elif section in ("TRANSITIONS", "STATE_FEATURES"):
            buffer = stripped
            while not _DUMP_LINE.match(buffer):
                index += 1
                if index >= len(lines):
                    raise ValueError("Unexpected end of CRF model dump")
                # The dump only breaks inside a feature name at whitespace;
                # preserve one space between the two halves.  (In this model
                # the name really ends in ":", so the split is meaningful.)
                buffer += " " + lines[index].strip()
            match = _DUMP_LINE.match(buffer)
            if match:
                key = (match.group(1), match.group(2))
                weight = float(match.group(3))
                if section == "TRANSITIONS":
                    transitions[key] = weight
                else:
                    state_features[key] = weight
        index += 1

    if not labels:
        raise ValueError("No labels found in CRF model dump")
    return _Model(
        tuple(label for _, label in sorted(labels)),
        transitions,
        state_features,
    )


def _model(tagger=None) -> _Model:
    if tagger is None:
        tagger = usaddress.TAGGER
    key = id(tagger)
    with _model_lock:
        model = _model_cache.get(key)
        if model is None:
            model = _read_model_dump(tagger)
            _model_cache[key] = model
    return model


def _logsumexp(values: typing.Iterable[float]) -> float:
    values = list(values)
    if not values:
        return -math.inf
    maximum = max(values)
    if maximum == -math.inf:
        return maximum
    return maximum + math.log(sum(math.exp(value - maximum) for value in values))


def _state_scores(
    tokens: typing.Sequence[str], model: _Model
) -> list[dict[str, float]]:
    features = usaddress.tokens2features(list(tokens))
    items = pycrfsuite.ItemSequence(features).items()
    scores = []
    for item in items:
        active = [(name, weight) for name, weight in item.items() if weight]
        scores.append(
            {
                label: sum(
                    model.state_features.get((name, label), 0.0) * weight
                    for name, weight in active
                )
                for label in model.labels
            }
        )
    return scores


def _sequence_score(
    sequence: typing.Sequence[str],
    scores: typing.Sequence[dict[str, float]],
    model: _Model,
) -> float:
    if not sequence:
        return 0.0
    total = scores[0][sequence[0]]
    for index in range(1, len(sequence)):
        total += model.transitions.get(
            (sequence[index - 1], sequence[index]), 0.0
        )
        total += scores[index][sequence[index]]
    return total


def _log_normalizer(
    scores: typing.Sequence[dict[str, float]], model: _Model
) -> float:
    if not scores:
        return 0.0
    alpha = {label: scores[0][label] for label in model.labels}
    for position in range(1, len(scores)):
        alpha = {
            label: scores[position][label]
            + _logsumexp(
                alpha[previous]
                + model.transitions.get((previous, label), 0.0)
                for previous in model.labels
            )
            for label in model.labels
        }
    return _logsumexp(alpha.values())


def _kbest(
    scores: typing.Sequence[dict[str, float]],
    model: _Model,
    limit: int,
) -> list[tuple[float, tuple[str, ...]]]:
    """Exact k-best Viterbi scores, highest first."""

    length = len(scores)
    if length == 0 or limit <= 0:
        return []

    paths: dict[str, list[tuple[float, tuple[str, ...]]]] = {
        label: [(scores[0][label], (label,))] for label in model.labels
    }
    for position in range(1, length):
        next_paths: dict[str, list[tuple[float, tuple[str, ...]]]] = {}
        for current in model.labels:
            base = scores[position][current]
            heap = []
            for previous, entries in paths.items():
                if entries:
                    heap.append(
                        (
                            -(
                                entries[0][0]
                                + model.transitions.get((previous, current), 0.0)
                            ),
                            previous,
                            0,
                        )
                    )
            heapq.heapify(heap)
            kept: list[tuple[float, tuple[str, ...]]] = []
            while heap and len(kept) < limit:
                _, previous, rank = heapq.heappop(heap)
                path_score, path = paths[previous][rank]
                penalty = model.transitions.get((previous, current), 0.0)
                kept.append((path_score + penalty + base, path + (current,)))
                if rank + 1 < len(paths[previous]):
                    following = paths[previous][rank + 1][0]
                    heapq.heappush(
                        heap,
                        (-(following + penalty), previous, rank + 1),
                    )
            next_paths[current] = kept
        paths = next_paths

    heap = []
    for label, entries in paths.items():
        if entries:
            heap.append((-entries[0][0], label, 0))
    heapq.heapify(heap)
    best: list[tuple[float, tuple[str, ...]]] = []
    while heap and len(best) < limit:
        _, label, rank = heapq.heappop(heap)
        best.append(paths[label][rank])
        if rank + 1 < len(paths[label]):
            heapq.heappush(
                heap, (-paths[label][rank + 1][0], label, rank + 1)
            )
    return best


def _enumerate_sequences(
    scores: typing.Sequence[dict[str, float]],
    model: _Model,
    log_normalizer: float,
) -> list[tuple[float, tuple[str, ...]]]:
    sequences = []
    for sequence in itertools.product(model.labels, repeat=len(scores)):
        score = _sequence_score(sequence, scores, model)
        sequences.append((math.exp(score - log_normalizer), sequence))
    sequences.sort(key=lambda entry: entry[0], reverse=True)
    return sequences


# ---------------------------------------------------------------------------
# Roles, mapping, address type
# ---------------------------------------------------------------------------


def _role_sequence(label_sequence: typing.Sequence[str]) -> tuple[str, ...]:
    """Apply ``tag``'s intersection handling to one CRF sequence."""

    roles = []
    is_intersection = False
    for label in label_sequence:
        if label == "IntersectionSeparator":
            is_intersection = True
        if "StreetName" in label and is_intersection:
            label = "Second" + label
        roles.append(label)
    return tuple(roles)


def _address_type(
    roles: typing.Sequence[str], label_sequence: typing.Sequence[str]
) -> str:
    # Mirrors the decision order in usaddress.tag.
    is_intersection = "IntersectionSeparator" in label_sequence
    if "AddressNumber" in roles and not is_intersection:
        return "Street Address"
    if is_intersection and "AddressNumber" not in roles:
        return "Intersection"
    if "USPSBoxID" in roles:
        return "PO Box"
    return "Ambiguous"


_MISSING = object()


def _mapped_field(role: str, label: str, tag_mapping) -> typing.Optional[str]:
    if tag_mapping is None:
        return role
    if callable(tag_mapping):
        try:
            value = tag_mapping(role, label)
        except TypeError:
            value = tag_mapping(role)
    else:
        value = tag_mapping.get(role, _MISSING)
        if value is _MISSING:
            value = role
    if value is None or value is False or value == "":
        return None
    if value is True:
        return role
    return str(value)


def _runs(indexes: typing.Sequence[int]) -> tuple[tuple[int, int], ...]:
    if not indexes:
        return ()
    runs = []
    start = previous = indexes[0]
    for index in indexes[1:]:
        if index == previous + 1:
            previous = index
            continue
        runs.append((start, previous))
        start = previous = index
    runs.append((start, previous))
    return tuple(runs)


def _build_draft(
    tokens: typing.Sequence[str],
    label_sequence: typing.Sequence[str],
    tag_mapping,
) -> _Draft:
    roles = _role_sequence(label_sequence)
    field_tokens: dict[str, list[str]] = {}
    field_indexes: dict[str, list[int]] = {}
    for index, (token, role, label) in enumerate(
        zip(tokens, roles, label_sequence)
    ):
        field = _mapped_field(role, label, tag_mapping)
        if field is None:
            continue
        field_tokens.setdefault(field, []).append(token)
        field_indexes.setdefault(field, []).append(index)

    fields = {}
    positions = {}
    for field, values in field_tokens.items():
        fields[field] = " ".join(values).strip(" ,;")
        positions[field] = tuple(field_indexes[field])
    return _Draft(
        fields,
        positions,
        _address_type(roles, label_sequence),
        roles,
        tuple(label_sequence),
        tuple(tokens),
    )


# ---------------------------------------------------------------------------
# Caller supplied storage rules
# ---------------------------------------------------------------------------


def _normalise_key(key) -> str:
    return re.sub(r"[-\s]+", "_", str(key)).lower()


def _as_role_set(value) -> typing.Optional[frozenset]:
    """Normalise a role selector.  ``None`` means "any role"."""
    if value is True:
        return None
    if value is False or value is None:
        return frozenset()
    if isinstance(value, str):
        return frozenset({value})
    if isinstance(value, dict):
        return frozenset(
            str(role) for role, enabled in value.items() if enabled
        )
    try:
        return frozenset(str(role) for role in value)
    except TypeError:
        return frozenset()


class _RuleSpec(typing.NamedTuple):
    required_fields: typing.Optional[frozenset]
    allowed_fields: typing.Optional[frozenset]
    forbidden_fields: frozenset
    allowed_roles: typing.Optional[typing.Union[frozenset, dict]]
    required_roles: frozenset
    forbidden_roles: frozenset
    accepted_address_types: typing.Optional[frozenset]
    noncontiguous: typing.Optional[typing.Union[bool, frozenset, dict]]
    require_all_tokens: bool
    predicate: typing.Optional[typing.Callable]


_REQUIRED_FIELD_KEYS = {
    "required_fields",
    "required",
    "must_have",
    "must_have_fields",
    "required_components",
    "required_business_fields",
}
_ALLOWED_FIELD_KEYS = {
    "allowed_fields",
    "storable_fields",
    "permitted_fields",
    "allowed_components",
    "allowed_business_fields",
}
_FORBIDDEN_FIELD_KEYS = {
    "forbidden_fields",
    "disallowed_fields",
    "rejected_fields",
    "forbidden_components",
}
_ALLOWED_ROLE_KEYS = {
    "allowed_roles",
    "permitted_roles",
    "allowed_labels",
    "permitted_labels",
    "field_roles",
    "role_map",
    "field_role_map",
}
_REQUIRED_ROLE_KEYS = {
    "required_roles",
    "required_labels",
    "must_have_roles",
}
_FORBIDDEN_ROLE_KEYS = {
    "forbidden_roles",
    "disallowed_roles",
    "rejected_roles",
    "forbidden_labels",
}
_ADDRESS_TYPE_KEYS = {
    "accepted_address_types",
    "allowed_address_types",
    "address_types",
    "types",
}
_NONCONTIGUOUS_KEYS = {
    "allow_noncontiguous",
    "allowed_noncontiguous",
    "allow_non_contiguous",
    "allowed_non_contiguous",
    "noncontiguous",
    "noncontiguous_roles",
    "allow_noncontiguous_roles",
    "allow_split",
    "allow_gaps",
}
_CALLABLE_KEYS = {
    "can_store",
    "is_storable",
    "accept",
    "predicate",
    "store_if",
    "rule",
}
_REQUIRE_ALL_TOKENS_KEYS = {
    "require_all_tokens",
    "require_all_words",
    "keep_all_tokens",
    "no_dropped_tokens",
}
# Keys that are meaningful rule switches, never business field names.
_RESERVED_KEYS = (
    _REQUIRED_FIELD_KEYS
    | _ALLOWED_FIELD_KEYS
    | _FORBIDDEN_FIELD_KEYS
    | _ALLOWED_ROLE_KEYS
    | _REQUIRED_ROLE_KEYS
    | _FORBIDDEN_ROLE_KEYS
    | _ADDRESS_TYPE_KEYS
    | _NONCONTIGUOUS_KEYS
    | _CALLABLE_KEYS
    | _REQUIRE_ALL_TOKENS_KEYS
)


def _rule_spec(storage_rules) -> _RuleSpec:
    empty = _RuleSpec(
        None, None, frozenset(), None, frozenset(), frozenset(), None, None,
        False, None,
    )
    if storage_rules is None:
        return empty
    if isinstance(storage_rules, _RuleSpec):
        return storage_rules
    if callable(storage_rules):
        return empty._replace(predicate=storage_rules)
    if isinstance(storage_rules, (list, tuple, set, frozenset)):
        fields = frozenset(str(field) for field in storage_rules)
        return empty._replace(
            required_fields=fields, allowed_fields=fields
        )
    if not isinstance(storage_rules, dict):
        raise TypeError(
            "storage_rules must be a mapping, callable, or field sequence"
        )

    required_fields = None
    allowed_fields = None
    forbidden_fields: frozenset = frozenset()
    allowed_roles = None
    required_roles: frozenset = frozenset()
    forbidden_roles: frozenset = frozenset()
    accepted_types = None
    noncontiguous = None
    require_all_tokens = False
    predicate = None
    per_field_roles: dict[str, typing.Any] = {}

    for raw_key, value in storage_rules.items():
        key = _normalise_key(raw_key)
        if key in _REQUIRED_FIELD_KEYS:
            required_fields = frozenset(str(field) for field in value)
        elif key in _ALLOWED_FIELD_KEYS:
            allowed_fields = frozenset(str(field) for field in value)
        elif key in _FORBIDDEN_FIELD_KEYS:
            forbidden_fields = frozenset(str(field) for field in value)
        elif key in _ALLOWED_ROLE_KEYS:
            allowed_roles = value
        elif key in _REQUIRED_ROLE_KEYS:
            required_roles = _as_role_set(value) or frozenset()
        elif key in _FORBIDDEN_ROLE_KEYS:
            forbidden_roles = _as_role_set(value) or frozenset()
        elif key in _ADDRESS_TYPE_KEYS:
            if isinstance(value, str):
                accepted_types = frozenset({value})
            else:
                accepted_types = frozenset(str(item) for item in value)
        elif key in _NONCONTIGUOUS_KEYS:
            noncontiguous = value
        elif key in _CALLABLE_KEYS:
            predicate = value
        elif key in _REQUIRE_ALL_TOKENS_KEYS:
            require_all_tokens = bool(value)
        elif key not in _RESERVED_KEYS:
            # Shorthand: {business_field: allowed roles}.
            per_field_roles[str(raw_key)] = value

    if per_field_roles:
        if allowed_roles is None:
            allowed_roles = per_field_roles
        elif isinstance(allowed_roles, dict):
            allowed_roles = {**per_field_roles, **allowed_roles}
        if allowed_fields is None:
            allowed_fields = frozenset(per_field_roles)

    return _RuleSpec(
        required_fields,
        allowed_fields,
        forbidden_fields,
        allowed_roles,
        required_roles,
        forbidden_roles,
        accepted_types,
        noncontiguous,
        require_all_tokens,
        predicate,
    )


def _role_allowed(field: str, role: str, label: str, allowed_roles) -> bool:
    if allowed_roles is None:
        return True
    if isinstance(allowed_roles, dict):
        if field not in allowed_roles:
            return False
        allowed = _as_role_set(allowed_roles[field])
    else:
        allowed = _as_role_set(allowed_roles)
    if allowed is None:
        return True
    return role in allowed or label in allowed


def _noncontiguous_allowed(
    field: str,
    roles: typing.Sequence[str],
    labels: typing.Sequence[str],
    noncontiguous,
) -> bool:
    if noncontiguous is None or noncontiguous is False:
        return False
    if noncontiguous is True:
        return True

    value = noncontiguous
    if isinstance(value, dict):
        if field in value:
            value = value[field]
        elif "fields" in value and isinstance(value["fields"], dict):
            value = value["fields"].get(field, False)
        elif "roles" in value:
            value = value["roles"]
        elif "default" in value:
            value = value["default"]
    allowed = _as_role_set(value)
    if allowed is None:
        return True
    return all(
        role in allowed or label in allowed
        for role, label in zip(roles, labels)
    )


def _draft_is_storable(draft: _Draft, spec: _RuleSpec) -> bool:
    if not draft.fields:
        return False

    fields = set(draft.fields)
    if spec.required_fields and not spec.required_fields.issubset(fields):
        return False
    if spec.allowed_fields is not None and not fields.issubset(
        spec.allowed_fields
    ):
        return False
    if spec.forbidden_fields & fields:
        return False

    if spec.require_all_tokens:
        used = set()
        for indexes in draft.positions.values():
            used.update(indexes)
        if len(used) != len(draft.tokens):
            return False

    if (
        spec.accepted_address_types is not None
        and draft.address_type not in spec.accepted_address_types
    ):
        return False

    all_roles = set(draft.roles) | set(draft.label_sequence)
    if spec.required_roles and not spec.required_roles.issubset(all_roles):
        return False
    if spec.forbidden_roles & all_roles:
        return False

    for field, indexes in draft.positions.items():
        field_roles = [draft.roles[index] for index in indexes]
        field_labels = [draft.label_sequence[index] for index in indexes]

        for role, label in zip(field_roles, field_labels):
            if not _role_allowed(field, role, label, spec.allowed_roles):
                return False

        if len(_runs(indexes)) > 1:
            explicitly_allowed_roles = (
                isinstance(spec.allowed_roles, dict)
                and field in spec.allowed_roles
                and all(
                    _role_allowed(field, role, label, spec.allowed_roles)
                    for role, label in zip(field_roles, field_labels)
                )
            )
            if not explicitly_allowed_roles and not _noncontiguous_allowed(
                field, field_roles, field_labels, spec.noncontiguous
            ):
                return False

    if spec.predicate is not None:
        try:
            accepted = spec.predicate(draft)
        except TypeError:
            accepted = spec.predicate(
                draft.fields, draft.positions, draft.address_type
            )
        if not accepted:
            return False
    return True


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def _aggregate(
    entries: typing.Iterable[
        tuple[float, typing.Sequence[str], typing.Optional[str]]
    ],
    tokens: typing.Sequence[str],
    tag_mapping,
    spec: _RuleSpec,
    top_k: typing.Optional[int],
    total_probability: float,
    complete: bool,
    total_sequences: typing.Optional[int] = None,
) -> CandidateReport:
    # group key -> (fields, positions, type, {sequence: probability})
    aggregated: dict[
        tuple,
        tuple[
            dict[str, str],
            dict[str, tuple[int, ...]],
            str,
            dict[tuple[str, ...], float],
        ],
    ] = {}
    accepted_probability = 0.0
    rejected_probability = 0.0
    considered_probability = 0.0
    considered_sequences = 0

    for probability, label_sequence, address_type in entries:
        probability = float(probability)
        if probability < 0:
            continue
        label_sequence = tuple(label_sequence)
        if label_sequence and len(label_sequence) != len(tokens):
            raise ValueError(
                "Label sequence length does not match token count"
            )

        considered_sequences += 1
        considered_probability += probability

        if not label_sequence:
            rejected_probability += probability
            continue

        draft = _build_draft(tokens, label_sequence, tag_mapping)
        if address_type is not None:
            draft = draft._replace(address_type=str(address_type))

        if not _draft_is_storable(draft, spec):
            rejected_probability += probability
            continue

        accepted_probability += probability
        key = (
            tuple(sorted(draft.fields.items())),
            tuple(sorted(draft.positions.items())),
            draft.address_type,
        )
        if key not in aggregated:
            aggregated[key] = (
                draft.fields,
                draft.positions,
                draft.address_type,
                {},
            )
        sequences = aggregated[key][3]
        sequences[label_sequence] = (
            sequences.get(label_sequence, 0.0) + probability
        )

    candidates = [
        Candidate(
            fields,
            positions,
            address_type,
            sum(sequences.values()),
            tuple(sequences),
        )
        for fields, positions, address_type, sequences in aggregated.values()
    ]
    candidates.sort(
        key=lambda candidate: (
            -candidate.probability,
            tuple(sorted(candidate.fields.items())),
            tuple(sorted(candidate.positions.items())),
            candidate.address_type,
        )
    )
    if top_k is not None:
        candidates = candidates[: max(0, int(top_k))]

    if complete:
        unlisted_bound = 0.0
        unlisted_sequences = 0
    else:
        unlisted_bound = max(
            0.0, float(total_probability) - considered_probability
        )
        if total_sequences is None:
            unlisted_sequences = 0
        else:
            unlisted_sequences = max(0, total_sequences - considered_sequences)

    return CandidateReport(
        tuple(candidates),
        candidates[0].address_type if candidates else None,
        accepted_probability,
        rejected_probability,
        considered_probability,
        unlisted_bound,
        candidates[0].probability if candidates else 0.0,
        considered_sequences,
        unlisted_sequences,
        complete,
    )


# ---------------------------------------------------------------------------
# Explicit and CRF-backed sequence sources
# ---------------------------------------------------------------------------


def _coerce_sequences(sequences) -> list[typing.Any]:
    if isinstance(sequences, dict):
        return list(sequences.items())
    return list(sequences)


def _entries_from_explicit(
    sequences,
    probabilities=None,
    address_types=None,
) -> list[tuple[float, tuple[str, ...], typing.Optional[str]]]:
    if sequences is None:
        return []
    items = _coerce_sequences(sequences)
    probabilities = (
        list(probabilities) if probabilities is not None else None
    )
    address_types = (
        list(address_types) if address_types is not None else None
    )

    entries = []
    for index, item in enumerate(items):
        labels = item
        probability = None
        address_type = None

        if isinstance(item, dict):
            labels = (
                item.get("labels")
                or item.get("label_sequence")
                or item.get("sequence")
                or item.get("roles")
                or item.get("tags")
            )
            probability = item.get("probability")
            if probability is None:
                probability = item.get("score")
            address_type = item.get("address_type", item.get("type"))
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            first, second = item
            if isinstance(first, (int, float)) and not isinstance(first, bool):
                probability, labels = first, second
            elif isinstance(second, (int, float)) and not isinstance(
                second, bool
            ):
                labels, probability = first, second

        if labels is None:
            labels = item
        if isinstance(labels, str):
            labels = tuple(labels.split())
        else:
            labels = tuple(labels)
        if probability is None and probabilities is not None:
            probability = probabilities[index]
        if probability is None:
            raise ValueError("Each explicit sequence needs a probability")
        if address_type is None and address_types is not None:
            address_type = address_types[index]
        entries.append((float(probability), labels, address_type))
    return entries


def _entries_from_crf(
    tokens: typing.Sequence[str],
    *,
    sequence_limit: typing.Optional[int],
    exact_limit: int,
) -> tuple[
    list[tuple[float, tuple[str, ...], typing.Optional[str]]],
    float,
    bool,
    int,
]:
    model = _model()
    if not tokens:
        return [], 1.0, True, 0

    scores = _state_scores(tokens, model)
    log_normalizer = _log_normalizer(scores, model)
    total_sequences = len(model.labels) ** len(tokens)

    if total_sequences <= exact_limit:
        selected = _enumerate_sequences(scores, model, log_normalizer)
        exhaustive = True
    else:
        limit = sequence_limit or 1024
        best = _kbest(scores, model, limit)
        selected = [
            (math.exp(score - log_normalizer), sequence)
            for score, sequence in best
        ]
        exhaustive = False

    # The dump only carries six decimal places, so use the tagger's own
    # probability for the sequences that end up in the report.  Sequence
    # selection still comes from the exact n-best search.
    tagger = usaddress.TAGGER
    tagger.set(usaddress.tokens2features(list(tokens)))
    entries = []
    for _, sequence in selected:
        probability = tagger.probability(list(sequence))
        if probability <= 0.0:
            continue
        entries.append((probability, sequence, None))
    return entries, 1.0, exhaustive, total_sequences


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def candidates(
    address_string: typing.Optional[str] = None,
    tag_mapping=None,
    storage_rules=None,
    *,
    top_k: typing.Optional[int] = 3,
    sequence_limit: typing.Optional[int] = None,
    exact_limit: int = 250_000,
    sequences=None,
    probabilities=None,
    address_types=None,
    tokens=None,
    total_probability: float = 1.0,
    complete: typing.Optional[bool] = None,
    **options,
):
    """Return ranked business-field candidates for an address.

    Parameters
    ----------
    address_string:
        Address text.  Tokenization always uses :func:`usaddress.tokenize`.
    tag_mapping:
        Mapping from CRF labels/roles to business fields.  It is applied
        *after* intersection roles are renamed to ``SecondStreetName`` (and
        related ``Second...`` names).  A value of ``None``, ``False`` or ``""``
        drops that token from the stored fields.
    storage_rules:
        Rules describing what may actually be stored.  A mapping may contain:

        ``required_fields`` / ``allowed_fields`` / ``forbidden_fields``
            Business fields that must / may / must not be present.
        ``allowed_roles``
            Either a role set or ``{field: roles}``.  When given, every token
            contributing to a field must carry one of those roles.
        ``allow_noncontiguous``
            Explicit permission for disjoint token runs in the same field.
            ``True`` allows globally; a role set or ``{field: roles}`` allows
            only the named roles.  Without this, a field built from disjoint
            runs makes the candidate unstorable.
        ``accepted_address_types``
            Allowed ``Street Address`` / ``Intersection`` / ``PO Box`` /
            ``Ambiguous`` values.
        ``require_all_tokens``
            If true, every token must be assigned to a stored field.
        ``can_store`` / ``accept`` / ``predicate``
            Callable receiving the draft interpretation.

        A callable may be supplied directly, and a sequence of field names
        means those fields are both required and allowed.
    top_k:
        Number of candidates to report.  ``None`` reports all.
    sequence_limit:
        Exact k-best count for long addresses.
    exact_limit:
        Sequences below this count are enumerated exhaustively.
    sequences, probabilities, address_types, tokens:
        Explicit label sequences and absolute probabilities.  Useful when the
        caller already has sequence probabilities and for testing the
        aggregation semantics without the CRF.
    total_probability:
        Total probability represented by the sequence source (normally 1).
    complete:
        Whether the supplied sequences are exhaustive.  When false, the
        report includes a verifiable bound on the omitted mass.
    **options:
        Aliases accepted for convenience: ``top_n``/``n``/``limit``,
        ``rules``/``storage``/``store_rules``, ``mapping``, and
        ``labels``/``label_sequences``.
    """

    for alias in ("top_n", "top", "n", "k", "limit", "max_candidates"):
        if alias in options:
            value = options.pop(alias)
            if top_k is None or value is not None:
                top_k = value
            break

    for alias in ("rules", "store_rules", "storage", "storage_rule"):
        if alias in options:
            value = options.pop(alias)
            if storage_rules is None:
                storage_rules = value

    for alias in ("mapping", "field_mapping", "business_mapping"):
        if alias in options:
            value = options.pop(alias)
            if tag_mapping is None:
                tag_mapping = value

    for alias in ("labels", "label_sequences", "sequence"):
        if alias in options:
            value = options.pop(alias)
            if sequences is None:
                sequences = value

    if probabilities is None:
        probabilities = options.pop("probs", None)
    if tokens is None:
        tokens = options.pop("words", None)

    if tokens is None:
        if address_string is None:
            raise TypeError("address_string or tokens is required")
        tokens = usaddress.tokenize(address_string)
    else:
        tokens = list(tokens)

    spec = _rule_spec(storage_rules)

    if sequences is not None:
        entries = _entries_from_explicit(
            sequences, probabilities, address_types
        )
        if complete is None:
            complete = True
        if total_probability is None:
            total_probability = sum(entry[0] for entry in entries)
        return _aggregate(
            entries,
            tokens,
            tag_mapping,
            spec,
            top_k,
            float(total_probability),
            bool(complete),
        )

    entries, total, exhaustive, total_sequences = _entries_from_crf(
        tokens,
        sequence_limit=sequence_limit,
        exact_limit=exact_limit,
    )
    if complete is None:
        complete = exhaustive
    return _aggregate(
        entries,
        tokens,
        tag_mapping,
        spec,
        top_k,
        float(total),
        bool(complete),
        total_sequences,
    )


def tag_candidates(
    address_string: typing.Optional[str] = None,
    tag_mapping=None,
    storage_rules=None,
    **options,
):
    """Alias for :func:`candidates`."""

    return candidates(address_string, tag_mapping, storage_rules, **options)


def parse_candidates(
    address_string: typing.Optional[str] = None,
    tag_mapping=None,
    storage_rules=None,
    **options,
):
    """Alias for :func:`candidates`."""

    return candidates(address_string, tag_mapping, storage_rules, **options)


def candidate_parses(
    address_string: typing.Optional[str] = None,
    tag_mapping=None,
    storage_rules=None,
    **options,
):
    """Alias for :func:`candidates`."""

    return candidates(address_string, tag_mapping, storage_rules, **options)


def nbest(
    address_string: typing.Optional[str] = None,
    tag_mapping=None,
    storage_rules=None,
    **options,
):
    """Alias for :func:`candidates`."""

    return candidates(address_string, tag_mapping, storage_rules, **options)


n_best = nbest
n_best_tags = nbest
tag_nbest = nbest
tag_n_best = nbest
tagged_candidates = tag_candidates


class UnstorableAddressError(ValueError):
    """Raised when no candidate satisfies the caller's storage rules."""


def require_storable(report_or_address, *args, **kwargs) -> Candidate:
    """Return the highest ranked storable candidate or raise."""

    report = (
        report_or_address
        if isinstance(report_or_address, CandidateReport)
        else candidates(report_or_address, *args, **kwargs)
    )
    best = report.best()
    if best is None:
        raise UnstorableAddressError(
            "No candidate satisfies the storage rules"
        )
    return best
