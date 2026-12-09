"""Record normalisation and topic policies for occurrence harvesting.

The unit of acceptance is an interpreted GBIF occurrence.  Only the facts that
matter for coverage are retained: occurrence identity, a content fingerprint,
coordinate state and quality state.  Two topics can see the same occurrence at
the same page position; because evidence is scoped by topic, that coincidence
never makes one topic's receipt usable for the other.
"""

import hashlib
import json
import math

COORDINATE_NOT_SUPPLIED = "coordinate_not_supplied"
QUALITY_FAILED = "quality_failed"
COORDINATE_PRESENT = "coordinate_present"
COORDINATE_INVALID = "coordinate_invalid"
QUALITY_OK = "quality_ok"

DEFAULT_KEEP_STATES = (COORDINATE_NOT_SUPPLIED, QUALITY_FAILED)
NO_COORDINATE_KEEP_STATES = (COORDINATE_NOT_SUPPLIED,)

COORDINATE_POLICY_DEFAULT = "default"
COORDINATE_POLICY_NO_COORDINATES = "no_coordinates"
COORDINATE_POLICIES = (COORDINATE_POLICY_DEFAULT, COORDINATE_POLICY_NO_COORDINATES)

# Rewritten by the GBIF interpreter on every crawl; not record content.
VOLATILE_RECORD_FIELDS = frozenset(
    {
        "crawlId",
        "lastCrawled",
        "lastInterpreted",
        "lastParsed",
        "interpreted",
        "fragment",
    }
)

COORDINATE_ISSUE_CODES = frozenset(
    {
        "COORDINATE_INVALID",
        "COORDINATE_OUT_OF_RANGE",
        "COORDINATE_REPROJECTED",
        "COORDINATE_REPROJECTION_FAILED",
        "COORDINATE_REPROJECTION_SUSPICIOUS",
        "COORDINATE_ROUNDED",
        "COUNTRY_COORDINATE_MISMATCH",
        "GEODETIC_DATUM_ASSUMED_WGS84",
        "GEODETIC_DATUM_INVALID",
        "PRESUMED_NEGATED_LATITUDE",
        "PRESUMED_NEGATED_LONGITUDE",
        "PRESUMED_SWAPPED_COORDINATE",
        "ZERO_COORDINATE",
    }
)

QUALITY_FAILURE_ISSUES = frozenset(
    {
        "BASIS_OF_RECORD_INVALID",
        "COORDINATE_INVALID",
        "COORDINATE_OUT_OF_RANGE",
        "COORDINATE_REPROJECTION_FAILED",
        "COORDINATE_REPROJECTION_SUSPICIOUS",
        "COUNTRY_COORDINATE_MISMATCH",
        "COUNTRY_MISMATCH",
        "DEPTH_MIN_MAX_SWAPPED",
        "DEPTH_NON_NUMERIC",
        "DEPTH_NOT_METRIC",
        "DEPTH_UNLIKELY",
        "ELEVATION_MIN_MAX_SWAPPED",
        "ELEVATION_NON_NUMERIC",
        "ELEVATION_NOT_METRIC",
        "ELEVATION_UNLIKELY",
        "GEODETIC_DATUM_INVALID",
        "IDENTIFIED_DATE_INVALID",
        "IDENTIFIED_DATE_UNLIKELY",
        "MODIFIED_DATE_INVALID",
        "MODIFIED_DATE_UNLIKELY",
        "PRESUMED_NEGATED_LATITUDE",
        "PRESUMED_NEGATED_LONGITUDE",
        "PRESUMED_SWAPPED_COORDINATE",
        "RECORDED_DATE_INVALID",
        "RECORDED_DATE_MISMATCH",
        "RECORDED_DATE_UNLIKELY",
        "TYPE_STATUS_INVALID",
        "ZERO_COORDINATE",
    }
)


def stable_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest(value):
    return sha256_text(stable_json(value))


def _normalise_scalar(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _normalise_value(value):
    if isinstance(value, dict):
        return {
            key: _normalise_value(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, (list, tuple)):
        values = [_normalise_value(item) for item in value]
        if all(not isinstance(item, (dict, list)) for item in values):
            try:
                return sorted(values)
            except TypeError:
                return values
        return values
    return _normalise_scalar(value)


def canonical_query(query=None, **kwargs):
    """Canonical topic query: drop paging, drop ``None``, normalise booleans."""
    if query is None:
        query = {}
    if not isinstance(query, dict):
        raise TypeError("query must be a mapping of GBIF search parameters")
    merged = dict(query)
    merged.update(kwargs)
    merged.pop("offset", None)
    merged.pop("limit", None)
    return _normalise_value(merged)


def query_digest(query=None, **kwargs):
    return digest(canonical_query(query, **kwargs))


def page_count(count, page_size):
    if count is None:
        return None
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    return int(math.ceil(float(count) / float(page_size)))


def last_page_index(count, page_size):
    pages = page_count(count, page_size)
    return None if pages is None else pages - 1


def _as_number(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def issue_codes(record):
    issues = record.get("issues") or []
    if isinstance(issues, str):
        issues = [issues]
    return sorted(str(issue).strip().upper() for issue in issues if issue)


def coordinate_state(record):
    """Classify coordinate presence.

    ``coordinate_not_supplied`` requires both decimal axes to be absent and
    no coordinate issue to contradict their absence.  A single missing axis, a
    0/0 placeholder, or an out-of-range pair is invalid.
    """
    lat = _as_number(record.get("decimalLatitude"))
    lon = _as_number(record.get("decimalLongitude"))
    issues = set(issue_codes(record))

    if lat is None and lon is None:
        if record.get("hasCoordinate") is True:
            return COORDINATE_INVALID
        if issues & COORDINATE_ISSUE_CODES:
            return COORDINATE_INVALID
        return COORDINATE_NOT_SUPPLIED
    if lat is None or lon is None:
        return COORDINATE_INVALID
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        return COORDINATE_INVALID
    if lat == 0.0 and lon == 0.0:
        return COORDINATE_INVALID
    return COORDINATE_PRESENT


def coordinate_proof(record):
    """Whether the absence of coordinates is explicit, not merely unknown."""
    if record.get("hasCoordinate") is False:
        return True
    return (
        "decimalLatitude" in record
        and "decimalLongitude" in record
        and record.get("decimalLatitude") is None
        and record.get("decimalLongitude") is None
    )


def quality_state(record):
    if set(issue_codes(record)) & QUALITY_FAILURE_ISSUES:
        return QUALITY_FAILED
    return QUALITY_OK


def occurrence_id(record):
    value = record.get("occurrenceID")
    if value is None:
        value = record.get("occurrenceId")
    if value is None:
        value = record.get("key")
    if value is None:
        raise ValueError("record has no occurrenceID or key")
    return str(value)


def content_fingerprint(record):
    payload = {
        key: value
        for key, value in record.items()
        if key not in VOLATILE_RECORD_FIELDS
    }
    return digest(payload)


def normalise_record(record):
    return {
        "occurrence_id": occurrence_id(record),
        "content_fingerprint": content_fingerprint(record),
        "coordinate_state": coordinate_state(record),
        "coordinate_proof": coordinate_proof(record),
        "quality_state": quality_state(record),
        "issues": issue_codes(record),
    }


def record_is_accepted(normalised, coordinate_policy, keep_states=None):
    """Apply a topic's record-state policy.

    Default topics keep records whose coordinates were not supplied and
    records that failed a quality check.  A no-coordinate topic keeps only
    records that prove coordinates were not supplied; quality state never
    relaxes that proof requirement.
    """
    if coordinate_policy == COORDINATE_POLICY_NO_COORDINATES:
        return (
            normalised["coordinate_state"] == COORDINATE_NOT_SUPPLIED
            and normalised["coordinate_proof"]
        )
    states = tuple(keep_states or DEFAULT_KEEP_STATES)
    return (
        normalised["coordinate_state"] in states
        or normalised["quality_state"] in states
    )


def filter_records(normalised_records, coordinate_policy, keep_states=None):
    kept = []
    dropped = []
    for record in normalised_records:
        target = kept if record_is_accepted(record, coordinate_policy, keep_states) else dropped
        target.append(record)
    return kept, dropped
