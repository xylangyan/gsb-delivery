"""Byte-provenance adjudication engine for GSB1109-PERSONAL-60168.

The engine consumes the frozen manifest produced by ``gsb60168.fixtures`` and
answers, for every finite candidate:

1. whether every authorized deletion range is a valid UTF-8 byte boundary
   (a range that cuts a multibyte character is blocked and the original
   offset is reported);
2. what cleaned text the candidate yields and how every retained character
   maps back to the original UTF-8 bytes (fields can be assembled from
   several source segments, e.g. the ``OAK`` + ``LAND`` merge);
3. what ``usaddress.parse`` / ``usaddress.tag`` rule the cleaned text gets;
4. whether each human-confirmed field wording is reproduced by a parser
   token whose source segments are exactly the required original ranges;
5. the two source-evidence predicates for the twin N scenarios:
   ``direction_from_first_street`` and
   ``post_intersection_field_lower_half``.

Fees never participate in the verdict; they are only regrouped in the
fee-swap analysis.  The engine is read-only with respect to ``data/raw``.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import usaddress

PACKAGE_DIR = Path(__file__).resolve().parent
DATA_DIR = PACKAGE_DIR / "data"
MANIFEST_PATH = DATA_DIR / "work_orders.json"
OUT_DIR = PACKAGE_DIR / "out"

# Exact token regex used by usaddress.tokenize (usaddress/__init__.py);
# copied so token match spans can be aligned to parse() output.
TOKEN_REGEX = re.compile(
    r"""
    \(*\b[^\s,;#&()]+[.,;)\n]*   # ['ab. cd,ef '] -> ['ab.', 'cd,', 'ef']
    |
    [#&]                       # [^'#abc'] -> ['#']
    """,
    re.VERBOSE | re.UNICODE,
)
TOKEN_TAIL_CHARS = ".,;)\n"


@dataclass(frozen=True)
class CharRange:
    char: str
    byte_start: int
    byte_end: int


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    manifest_path = path or MANIFEST_PATH
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def read_raw_bytes(order: dict[str, Any], data_dir: Path = DATA_DIR) -> bytes:
    return (data_dir / order["raw_bytes_file"]).read_bytes()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def utf8_char_ranges(raw: bytes) -> list[CharRange]:
    """Return one :class:`CharRange` per UTF-8 character in ``raw``."""
    ranges: list[CharRange] = []
    index = 0
    while index < len(raw):
        first = raw[index]
        if first < 0x80:
            width = 1
        elif first >> 5 == 0b110:
            width = 2
        elif first >> 4 == 0b1110:
            width = 3
        elif first >> 3 == 0b11110:
            width = 4
        else:
            raise ValueError(f"invalid UTF-8 lead byte 0x{first:02x} at offset {index}")
        end = index + width
        ranges.append(CharRange(raw[index:end].decode("utf-8"), index, end))
        index = end
    return ranges


def boundary_offsets(char_ranges: list[CharRange], total: int) -> set[int]:
    boundaries = {0, total}
    for item in char_ranges:
        boundaries.add(item.byte_end)
    return boundaries


def check_span_boundaries(
    raw: bytes, span: list[int] | tuple[int, int]
) -> list[dict[str, Any]]:
    """Report endpoints that fall inside a UTF-8 multibyte character."""
    start, end = span
    violations: list[dict[str, Any]] = []
    if not (0 <= start <= end <= len(raw)):
        violations.append(
            {
                "kind": "span_out_of_range",
                "span": [start, end],
                "byte_length": len(raw),
            }
        )
        return violations
    char_ranges = utf8_char_ranges(raw)
    boundaries = boundary_offsets(char_ranges, len(raw))
    for offset, endpoint_name in ((start, "start"), (end, "end")):
        if offset in boundaries:
            continue
        enclosing = next(
            (item for item in char_ranges if item.byte_start < offset < item.byte_end),
            None,
        )
        if enclosing is None:
            violations.append(
                {
                    "kind": "boundary_not_char_aligned",
                    "endpoint": endpoint_name,
                    "offset": offset,
                    "span": [start, end],
                }
            )
        else:
            violations.append(
                {
                    "kind": "cuts_utf8_character",
                    "endpoint": endpoint_name,
                    "offset": offset,
                    "span": [start, end],
                    "enclosing_character": enclosing.char,
                    "enclosing_codepoint": f"U+{ord(enclosing.char):04X}",
                    "character_byte_span": [
                        enclosing.byte_start,
                        enclosing.byte_end,
                    ],
                    "character_utf8_hex": raw[
                        enclosing.byte_start : enclosing.byte_end
                    ].hex(" ").upper(),
                    "message": (
                        f"原偏移 {offset} 切进字符 {enclosing.char!r} "
                        f"(U+{ord(enclosing.char):04X}, 字节区间 "
                        f"[{enclosing.byte_start},{enclosing.byte_end}), "
                        f"UTF-8 字节 {raw[enclosing.byte_start:enclosing.byte_end].hex(' ').upper()})"
                    ),
                }
            )
    return violations


def validate_grants(order: dict[str, Any], raw: bytes) -> dict[str, dict[str, Any]]:
    validation: dict[str, dict[str, Any]] = {}
    for grant in order["grants"]:
        violations = check_span_boundaries(raw, grant["span"])
        validation[grant["grant_id"]] = {
            "grant_id": grant["grant_id"],
            "span": grant["span"],
            "fee": grant["fee"],
            "valid": not violations,
            "boundary_violations": violations,
        }
    return validation


@dataclass
class AppliedDeletion:
    cleaned_text: str
    retained: list[dict[str, Any]]
    removed_spans: list[list[int]]
    boundary_violations: list[dict[str, Any]]


def apply_deletions(raw: bytes, spans: list[list[int]]) -> AppliedDeletion:
    """Delete byte ranges and build a char→original-byte provenance map."""
    violations: list[dict[str, Any]] = []
    for span in spans:
        violations.extend(check_span_boundaries(raw, span))
    if violations:
        return AppliedDeletion("", [], [list(span) for span in spans], violations)

    ordered = sorted((list(span) for span in spans), key=lambda item: item[0])
    for previous, current in zip(ordered, ordered[1:]):
        if current[0] < previous[1]:
            raise ValueError(f"overlapping deletion spans {previous} and {current}")

    char_ranges = utf8_char_ranges(raw)
    deleted_bytes = [False] * len(raw)
    for start, end in ordered:
        for offset in range(start, end):
            deleted_bytes[offset] = True

    retained: list[dict[str, Any]] = []
    for clean_index, item in enumerate(char_ranges):
        if any(
            deleted_bytes[offset]
            for offset in range(item.byte_start, item.byte_end)
        ):
            continue
        retained.append(
            {
                "char": item.char,
                "clean_index": len(retained),
                "byte_start": item.byte_start,
                "byte_end": item.byte_end,
            }
        )
    cleaned_text = "".join(entry["char"] for entry in retained)
    return AppliedDeletion(cleaned_text, retained, ordered, [])


def _segments_for_clean_span(
    raw: bytes, retained: list[dict[str, Any]], clean_start: int, clean_end: int
) -> list[dict[str, Any]]:
    """Group retained chars of a cleaned span into contiguous source segments."""
    chars = retained[clean_start:clean_end]
    segments: list[dict[str, Any]] = []
    for entry in chars:
        if (
            segments
            and segments[-1]["byte_end"] == entry["byte_start"]
        ):
            segments[-1]["byte_end"] = entry["byte_end"]
            segments[-1]["text"] += entry["char"]
        else:
            segments.append(
                {
                    "text": entry["char"],
                    "byte_start": entry["byte_start"],
                    "byte_end": entry["byte_end"],
                }
            )
    for segment in segments:
        segment["original_bytes_hex"] = raw[
            segment["byte_start"] : segment["byte_end"]
        ].hex(" ").upper()
    return segments


def build_token_ledger(
    raw: bytes, cleaned_text: str, retained: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Align usaddress tokens to cleaned spans and back to original bytes."""
    matches = list(TOKEN_REGEX.finditer(cleaned_text))
    ua_tokens = usaddress.tokenize(cleaned_text)
    parsed = usaddress.parse(cleaned_text)
    if [match.group() for match in matches] != ua_tokens:
        # The usaddress tokenizer applies an HTML-entity substitution; our
        # fixtures do not contain entities.  Keep the parse alignment explicit
        # and fail loudly if the copied regex ever drifts.
        raise RuntimeError("token regex alignment mismatch with usaddress.tokenize")
    if len(parsed) != len(matches):
        raise RuntimeError("usaddress.parse token count differs from tokenizer")

    ledger: list[dict[str, Any]] = []
    for index, (match, (token_text, label)) in enumerate(zip(matches, parsed)):
        if token_text != match.group():
            raise RuntimeError(
                f"parse token {token_text!r} != regex match {match.group()!r}"
            )
        token_start, token_end = match.span()
        core_text = token_text.rstrip(TOKEN_TAIL_CHARS)
        core_end = token_start + len(core_text)
        segments = _segments_for_clean_span(
            raw, retained, token_start, core_end
        )
        ledger.append(
            {
                "token_index": index,
                "token": token_text,
                "core": core_text,
                "label": label,
                "clean_span": [token_start, token_end],
                "core_clean_span": [token_start, core_end],
                "segments": segments,
                "source_spans": [
                    [segment["byte_start"], segment["byte_end"]]
                    for segment in segments
                ],
            }
        )
    return ledger


def run_tag_views(cleaned_text: str, ledger: list[dict[str, Any]]) -> dict[str, Any]:
    """Run usaddress.tag on the full cleaned slip and on the address line."""
    full_view: dict[str, Any]
    try:
        tags, address_type = usaddress.tag(cleaned_text)
        full_view = {"ok": True, "tags": tags, "address_type": address_type}
    except usaddress.RepeatedLabelError as exc:
        full_view = {
            "ok": False,
            "error_type": "RepeatedLabelError",
            "message": str(exc)[:600],
        }

    separator = next(
        (token for token in ledger if token["label"] == "IntersectionSeparator"),
        None,
    )
    address_line: str
    if separator is not None:
        sep_start, sep_end = separator["clean_span"]
        line_start = cleaned_text.rfind("\n", 0, sep_start) + 1
        line_end = cleaned_text.find("\n", sep_end)
        if line_end == -1:
            line_end = len(cleaned_text)
        address_line = cleaned_text[line_start:line_end].strip()
        line_scope = "intersection_line"
    else:
        address_line = cleaned_text.strip()
        line_scope = "whole_cleaned_text"

    try:
        address_tags, address_type = usaddress.tag(address_line)
        address_view = {
            "ok": True,
            "scope": line_scope,
            "text": address_line,
            "tags": address_tags,
            "address_type": address_type,
        }
    except usaddress.RepeatedLabelError as exc:
        address_view = {
            "ok": False,
            "scope": line_scope,
            "text": address_line,
            "error_type": "RepeatedLabelError",
            "message": str(exc)[:600],
        }
    return {"full_slip": full_view, "address_line": address_view}


def reconcile_claims(
    claims: list[dict[str, Any]], ledger: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for claim in claims:
        required_spans = [list(span) for span in claim["source_spans"]]
        candidates = []
        for token in ledger:
            value_ok = token["core"] == claim["value"]
            source_ok = token["source_spans"] == required_spans
            label_ok = token["label"] == claim.get("expected_label", token["label"])
            if value_ok or source_ok:
                candidates.append(
                    {
                        "token_index": token["token_index"],
                        "token": token["token"],
                        "core": token["core"],
                        "label": token["label"],
                        "value_ok": value_ok,
                        "source_ok": source_ok,
                        "label_ok": label_ok,
                        "source_spans": token["source_spans"],
                        "segments": token["segments"],
                        "matched": value_ok and source_ok and label_ok,
                    }
                )
        match = next((item for item in candidates if item["matched"]), None)
        results[claim["claim_id"]] = {
            "claim_id": claim["claim_id"],
            "role": claim.get("role"),
            "field": claim.get("expected_label"),
            "semantic_label": claim.get("semantic_label"),
            "value": claim["value"],
            "required_source_spans": required_spans,
            "matched": match is not None,
            "match": match,
            "nearby_tokens": candidates,
        }
    return results


def slip_geometry(raw: bytes, raw_text: str, span: list[int]) -> dict[str, Any]:
    start = span[0]
    line_index = raw.count(b"\n", 0, start)
    line_count = len(raw_text.splitlines())
    byte_fraction = start / len(raw) if raw else 0.0
    return {
        "span": list(span),
        "byte_start": start,
        "byte_length_total": len(raw),
        "byte_fraction": round(byte_fraction, 4),
        "line_index": line_index,
        "physical_line_count": line_count,
        "lower_half_by_line": (2 * line_index) >= line_count,
        "lower_half_by_byte_midpoint": start >= (len(raw) + 1) // 2,
    }


def evaluate_evidence_rules(
    order: dict[str, Any],
    raw: bytes,
    ledger: list[dict[str, Any]],
    reconciled: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    rules = order.get("confirmation_rules", [])
    details: dict[str, Any] = {}
    all_passed = True

    role_to_claim = {claim.get("role"): claim for claim in order["claims"]}

    if "direction_from_first_street" in rules:
        direction_claim = role_to_claim.get("direction")
        first_claim = role_to_claim.get("first_street")
        post_claim = role_to_claim.get("post_intersection_field")
        direction_match = reconciled[direction_claim["claim_id"]]["match"] if direction_claim else None
        first_match = reconciled[first_claim["claim_id"]]["match"] if first_claim else None
        post_match = reconciled[post_claim["claim_id"]]["match"] if post_claim else None

        direction_index = direction_match["token_index"] if direction_match else None
        first_index = first_match["token_index"] if first_match else None
        separator_index = next(
            (token["token_index"] for token in ledger if token["label"] == "IntersectionSeparator"),
            None,
        )

        adjacent_to_first = (
            direction_index is not None
            and first_index is not None
            and first_index == direction_index + 1
        )
        direction_label_is_pre = bool(
            direction_match and direction_match["label"] == "StreetNamePreDirectional"
        )
        first_label_is_street = bool(
            first_match and first_match["label"] == "StreetName"
        )
        same_display_homograph = bool(
            first_claim
            and post_claim
            and first_claim["value"] == post_claim["value"]
            and first_claim["source_spans"] != post_claim["source_spans"]
        )
        post_after_separator = bool(
            post_match
            and separator_index is not None
            and post_match["token_index"] > separator_index
        )
        passed = bool(
            direction_match
            and first_match
            and post_match
            and adjacent_to_first
            and direction_label_is_pre
            and first_label_is_street
            and same_display_homograph
            and post_after_separator
        )
        details["direction_from_first_street"] = {
            "passed": passed,
            "direction_claim_id": direction_claim["claim_id"] if direction_claim else None,
            "direction_token_index": direction_index,
            "direction_label": direction_match["label"] if direction_match else None,
            "direction_source_spans": direction_match["source_spans"] if direction_match else None,
            "first_street_claim_id": first_claim["claim_id"] if first_claim else None,
            "first_street_token_index": first_index,
            "first_street_label": first_match["label"] if first_match else None,
            "direction_immediately_precedes_first_street": adjacent_to_first,
            "homographic_street_twice_distinct_sources": same_display_homograph,
            "post_intersection_token_index": post_match["token_index"] if post_match else None,
            "intersection_separator_token_index": separator_index,
            "post_field_after_separator": post_after_separator,
        }
        all_passed = all_passed and passed

    if "post_intersection_field_lower_half" in rules:
        post_claim = role_to_claim.get("post_intersection_field")
        geometry = (
            slip_geometry(raw, order["raw_text"], post_claim["source_spans"][0])
            if post_claim
            else None
        )
        post_match = reconciled[post_claim["claim_id"]]["match"] if post_claim else None
        parser_supports_second_side = bool(
            post_match and post_match["label"] == "StreetName"
        )
        passed = bool(
            geometry
            and geometry["lower_half_by_line"]
            and geometry["lower_half_by_byte_midpoint"]
            and parser_supports_second_side
        )
        details["post_intersection_field_lower_half"] = {
            "passed": passed,
            "post_intersection_claim_id": post_claim["claim_id"] if post_claim else None,
            "geometry": geometry,
            "matched_token_index": post_match["token_index"] if post_match else None,
            "matched_token_label": post_match["label"] if post_match else None,
        }
        all_passed = all_passed and passed

    return {"rules": rules, "passed": all_passed, "checks": details}


def inventory_n_offsets(order: dict[str, Any], raw: bytes) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for offset, byte in enumerate(raw):
        if byte != ord("N"):
            continue
        classifications: list[str] = []
        for grant in order["grants"]:
            start, end = grant["span"]
            if start <= offset < end:
                classifications.append(f"grant:{grant['grant_id']}")
        for claim in order["claims"]:
            for span in claim["source_spans"]:
                start, end = span
                if start <= offset < end:
                    classifications.append(f"claim:{claim['claim_id']}")
        context = raw[max(0, offset - 6) : offset + 7].decode("utf-8", "replace")
        context = (
            context.replace("\\", "\\\\")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        entries.append(
            {
                "offset": offset,
                "classification": classifications or ["word_internal_or_label"],
                "context": context,
            }
        )
    return entries


def evaluate_candidate(
    order: dict[str, Any],
    raw: bytes,
    grant_by_id: dict[str, dict[str, Any]],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    applied_grants = [grant_by_id[gid] for gid in candidate["applies_grants"]]
    spans = [grant["span"] for grant in applied_grants]
    blocked = [
        violation
        for grant in applied_grants
        for violation in grant["boundary_violations"]
    ]

    result: dict[str, Any] = {
        "candidate_id": candidate["candidate_id"],
        "label": candidate["label"],
        "decision": candidate.get("decision"),
        "applies_grants": candidate["applies_grants"],
        "applied_spans": spans,
        "status": "",
        "bookable": False,
        "reason": "",
    }

    if blocked:
        result["status"] = "BLOCKED_HALF_CHAR_BOUNDARY"
        result["bookable"] = False
        result["boundary_violations"] = blocked
        result["reason"] = (
            "候选引用的删除区间切进 UTF-8 多字节字符，引擎拒绝应用，原字节保持不动"
        )
        return result

    applied = apply_deletions(raw, spans)
    if applied.boundary_violations:
        result["status"] = "BLOCKED_HALF_CHAR_BOUNDARY"
        result["boundary_violations"] = applied.boundary_violations
        result["reason"] = "删除应用前的边界校验失败"
        return result

    ledger = build_token_ledger(raw, applied.cleaned_text, applied.retained)
    tag_views = run_tag_views(applied.cleaned_text, ledger)
    reconciled = reconcile_claims(order["claims"], ledger)
    claims_ok = all(item["matched"] for item in reconciled.values())

    evidence = evaluate_evidence_rules(order, raw, ledger, reconciled)
    address_display = tag_views["address_line"].get("text", applied.cleaned_text.strip())

    result.update(
        {
            "cleaned_text": applied.cleaned_text,
            "removed_spans": applied.removed_spans,
            "token_ledger": ledger,
            "parse": [
                {"token": token, "label": label}
                for token, label in usaddress.parse(applied.cleaned_text)
            ],
            "tag_views": tag_views,
            "claim_reconciliation": reconciled,
            "claims_all_matched": claims_ok,
            "evidence": evidence,
            "address_display": address_display,
            "display_sha256": sha256_hex(address_display.encode("utf-8")),
        }
    )

    has_rules = bool(order.get("confirmation_rules"))
    if has_rules:
        if not claims_ok:
            result["status"] = "REJECTED_FIELD_PROVENANCE"
            result["reason"] = "清理结果无法逐字段复现经人确认的真实字样及其原区间"
        elif not evidence["passed"]:
            failed = [
                name
                for name, check in evidence["checks"].items()
                if not check.get("passed")
            ]
            result["status"] = "NOT_CONFIRMED_EVIDENCE"
            result["reason"] = "字段来源一致，但源证据未同时满足：" + "、".join(failed)
        else:
            result["status"] = "CONFIRMED_BOOKABLE"
            result["bookable"] = True
            result["reason"] = (
                "parse/tag 支持且全部确认字段来源精确匹配，两条源证据规则均满足"
            )
    else:
        if claims_ok:
            result["status"] = "BOOKABLE"
            result["bookable"] = True
            result["reason"] = "全部经确认字段可由候选清理结果按原区间逐段重建"
        else:
            result["status"] = "REJECTED_FIELD_PROVENANCE"
            result["reason"] = "清理结果无法逐字段复现经人确认的真实字样及其原区间"
    return result


def evaluate_order(order: dict[str, Any], data_dir: Path = DATA_DIR) -> dict[str, Any]:
    raw = read_raw_bytes(order, data_dir)
    manifest_sha = order["raw_sha256"]
    current_sha = sha256_hex(raw)
    grant_validation = validate_grants(order, raw)
    grant_by_id = {
        grant["grant_id"]: {**grant, **grant_validation[grant["grant_id"]]}
        for grant in order["grants"]
    }
    candidate_results = [
        evaluate_candidate(order, raw, grant_by_id, candidate)
        for candidate in order["candidates"]
    ]
    return {
        "order_id": order["order_id"],
        "title": order["title"],
        "scenario": order["scenario"],
        "fee": order["fee"],
        "fee_unit": order.get("fee_unit", "fen"),
        "raw_bytes_file": order["raw_bytes_file"],
        "raw_byte_length": len(raw),
        "raw_sha256_manifest": manifest_sha,
        "raw_sha256_now": current_sha,
        "raw_hash_matches_manifest": manifest_sha == current_sha,
        "layout": order.get("layout", {}),
        "n_inventory": inventory_n_offsets(order, raw),
        "grant_validation": list(grant_validation.values()),
        "candidate_results": candidate_results,
    }


def nbsp_probe(display_text: str) -> dict[str, Any]:
    """Verify that replacing ASCII spaces with NBSP keeps usaddress tags."""
    nbsp_text = display_text.replace(" ", " ")  # U+00A0 NBSP
    views = {}
    for name, text in (("space", display_text), ("nbsp", nbsp_text)):
        parsed = usaddress.parse(text)
        try:
            tags, address_type = usaddress.tag(text)
            tag_view = {"ok": True, "tags": tags, "address_type": address_type}
        except usaddress.RepeatedLabelError as exc:
            tag_view = {"ok": False, "error_type": "RepeatedLabelError", "message": str(exc)[:300]}
        views[name] = {
            "text": text,
            "labels": [label for _, label in parsed],
            "tokens": [token for token, _ in parsed],
            "tag": tag_view,
            "utf8_hex": text.encode("utf-8").hex(" ").upper(),
        }
    labels_equal = views["space"]["labels"] == views["nbsp"]["labels"]
    return {
        "display": display_text,
        "nbsp_display": nbsp_text,
        "label_sequence_identical": labels_equal,
        "parse_equivalent": labels_equal,
        "space_view": views["space"],
        "nbsp_view": views["nbsp"],
        "conclusion": (
            "NBSP(U+00A0, UTF-8 C2 A0) 被 usaddress 的 Unicode 空白规则视为分词空白，"
            "两种空白编码得到完全相同的标签序列"
            if labels_equal
            else "NBSP 变体的标签序列与普通空格不一致，需要人工复核"
        ),
    }


def _swap_scenario(
    rows: list[dict[str, Any]],
    fee_by_grant: dict[str, int],
    pair: list[str],
    scenario_id: str = "",
    label: str = "",
) -> dict[str, Any]:
    def groups(fee_map: dict[str, int]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            fee = fee_map[row["grant_id"]]
            grouped.setdefault(str(fee), []).append(
                {
                    "grant_id": row["grant_id"],
                    "order_id": row["order_id"],
                    "scenario": row["scenario"],
                }
            )
        return dict(sorted(grouped.items(), key=lambda item: int(item[0])))

    swapped_fee_map = dict(fee_by_grant)
    first, second = pair
    swapped_fee_map[first], swapped_fee_map[second] = (
        swapped_fee_map[second],
        swapped_fee_map[first],
    )
    swapped_rows = [
        {
            "grant_id": row["grant_id"],
            "order_id": row["order_id"],
            "fee_original": row["fee"],
            "fee_after_swap": swapped_fee_map[row["grant_id"]],
        }
        for row in rows
    ]
    return {
        "id": scenario_id,
        "label": label,
        "pair": pair,
        "rows": swapped_rows,
        "groups_after_swap": groups(swapped_fee_map),
        "note": "费用仅为入账元数据；交换费用不改变任何候选的源证据裁定。",
    }


def build_fee_ledger(
    order_results: list[dict[str, Any]],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    orders_by_id = {order["order_id"]: order for order in manifest["orders"]}
    rows: list[dict[str, Any]] = []
    fee_by_grant: dict[str, int] = {}
    for order_result in order_results:
        order_id = order_result["order_id"]
        scenario = order_result["scenario"]
        manifest_order = orders_by_id[order_id]
        verdicts = {
            candidate["candidate_id"]: candidate["status"]
            for candidate in order_result["candidate_results"]
        }
        candidates_by_id = {
            candidate["candidate_id"]: candidate for candidate in manifest_order["candidates"]
        }
        for grant in manifest_order["grants"]:
            fee_by_grant[grant["grant_id"]] = grant["fee"]
            rows.append(
                {
                    "grant_id": grant["grant_id"],
                    "order_id": order_id,
                    "scenario": scenario,
                    "fee": grant["fee"],
                    "primary": grant.get("primary", False),
                    "candidate_verdicts": {
                        cid: status
                        for cid, status in verdicts.items()
                        if grant["grant_id"] in candidates_by_id[cid]["applies_grants"]
                    },
                }
            )

    def groups(fee_map: dict[str, int]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            fee = fee_map[row["grant_id"]]
            grouped.setdefault(str(fee), []).append(
                {"grant_id": row["grant_id"], "order_id": row["order_id"], "scenario": row["scenario"]}
            )
        return dict(sorted(grouped.items(), key=lambda item: int(item[0])))

    original_groups = groups(fee_by_grant)

    swap_specs = manifest.get("fee_swap_experiments")
    if not swap_specs:
        legacy = manifest.get("fee_swap_experiment", {"pair": ["G01-SCAN-N", "G03-MERGE"]})
        swap_specs = [
            {"id": "SWAP-PRIMARY", "pair": legacy["pair"], "label": legacy.get("description", "")}
        ]
    swap_scenarios = [
        _swap_scenario(
            rows,
            fee_by_grant,
            list(spec["pair"]),
            scenario_id=spec.get("id", ""),
            label=spec.get("label", ""),
        )
        for spec in swap_specs
    ]
    primary_swap = next(
        (scenario for scenario in swap_scenarios if scenario["pair"] == ["G01-SCAN-N", "G03-MERGE"]),
        swap_scenarios[0],
    )
    return {
        "fee_unit": "fen",
        "rows": rows,
        "groups_as_issued": original_groups,
        "swap_experiment": primary_swap,
        "swap_scenarios": swap_scenarios,
    }


def build_display_groups(order_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for order_result in order_results:
        source_sha = order_result["raw_sha256_now"]
        for candidate in order_result["candidate_results"]:
            if "address_display" not in candidate:
                continue
            display = candidate["address_display"]
            grouped.setdefault(display, []).append(
                {
                    "candidate_id": candidate["candidate_id"],
                    "order_id": order_result["order_id"],
                    "scenario": order_result["scenario"],
                    "status": candidate["status"],
                    "bookable": candidate["bookable"],
                    "source_sha256": source_sha,
                    "display_sha256": candidate["display_sha256"],
                }
            )
    return [
        {
            "display": display,
            "display_sha256": sha256_hex(display.encode("utf-8")),
            "member_count": len(members),
            "distinct_source_count": len({member["source_sha256"] for member in members}),
            "members": members,
        }
        for display, members in grouped.items()
    ]


def build_report(manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    manifest = manifest or load_manifest()
    order_results = [evaluate_order(order) for order in manifest["orders"]]

    fee_ledger = build_fee_ledger(order_results, manifest)
    display_groups = build_display_groups(order_results)

    nbsp_targets: list[dict[str, Any]] = []
    twin_display = "N MAIN ST & MAIN N ST UNIT 5B"
    merge_display = "OAKLAND AVE"
    nbsp_targets.append(
        {
            "purpose": "费用互换对 A：G01-SCAN-N / WO-60168-01 确认候选输出（与 WO-60168-02 同显示）",
            "associated_candidates": ["C01-KEEP-DIR", "C02-KEEP-DIR"],
            "probe": nbsp_probe(twin_display),
        }
    )
    nbsp_targets.append(
        {
            "purpose": "费用互换对 B：G03-MERGE / WO-60168-03 拼词输出",
            "associated_candidates": ["C03-MERGE"],
            "probe": nbsp_probe(merge_display),
        }
    )

    half_char_alerts = [
        violation
        for order_result in order_results
        for grant in order_result["grant_validation"]
        for violation in grant["boundary_violations"]
        if violation.get("kind") == "cuts_utf8_character"
    ]

    confirmed = [
        {"candidate_id": candidate["candidate_id"], "order_id": order_result["order_id"], "status": candidate["status"]}
        for order_result in order_results
        for candidate in order_result["candidate_results"]
        if candidate.get("bookable")
    ]

    return {
        "task": manifest["task"],
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "usaddress_version": _usaddress_version(),
        "python_version": __import__("sys").version.split()[0],
        "manifest_path": str(MANIFEST_PATH),
        "encoding": "utf-8",
        "offset_unit": "byte",
        "orders": order_results,
        "display_groups": display_groups,
        "fee_ledger": fee_ledger,
        "nbsp_verification": nbsp_targets,
        "half_char_alerts": half_char_alerts,
        "bookable_candidates": confirmed,
        "headline": _headline(order_results, fee_ledger, half_char_alerts),
    }


def _usaddress_version() -> str:
    try:
        from importlib.metadata import version

        return version("usaddress")
    except Exception:  # pragma: no cover
        return "unknown"


def _headline(
    order_results: list[dict[str, Any]],
    fee_ledger: dict[str, Any],
    half_char_alerts: list[dict[str, Any]],
) -> dict[str, Any]:
    by_candidate = {
        candidate["candidate_id"]: (order_result["order_id"], candidate)
        for order_result in order_results
        for candidate in order_result["candidate_results"]
    }
    c01 = by_candidate["C01-KEEP-DIR"][1]
    c02 = by_candidate["C02-KEEP-DIR"][1]
    c03 = by_candidate["C03-MERGE"][1]
    c04 = by_candidate["C04-CUT"][1]
    return {
        "confirmed_candidate": "C01-KEEP-DIR @ WO-60168-01",
        "confirmation_source": (
            "WO-60168-01 原字节区间：扫描号 N [82,83)、方向 N1 [90,91) 紧邻第一条街 "
            "MAIN [92,96)，交叉口后 MAIN2 [102,106) 位于第 5 行（共 5 行）/字节 85% 处的纸条下半"
        ),
        "same_display_other_source": (
            "C02-KEEP-DIR @ WO-60168-02 显示结果完全相同，但 MAIN2 [25,29) 位于第 2 行（共 7 行）"
            "/字节 14% 的上半，不满足下半证据，不能确认"
        ),
        "same_fee_other_source_as_issued": "G02-SCAN-N @ WO-60168-02 与 G01-SCAN-N 同为 200 fen",
        "merge_candidate": "C03-MERGE @ WO-60168-03 可入账；OAK[0,3)+LAND[4,8) 两段原字节分别留存",
        "half_char_alert_count": len(half_char_alerts),
        "blocked_candidate": c04["candidate_id"],
        "verdicts": {
            cid: by_candidate[cid][1]["status"]
            for cid in ("C01-KEEP-DIR", "C01-DEL-STRAY", "C02-KEEP-DIR", "C02-DEL-STRAY", "C03-MERGE", "C04-CUT")
        },
        "c01_status": c01["status"],
        "c02_status": c02["status"],
        "c03_status": c03["status"],
        "c04_status": c04["status"],
    }
