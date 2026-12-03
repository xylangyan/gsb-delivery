from pathlib import Path
import hashlib
import json
import re

import hjson

DIRECTORY = Path(__file__).resolve().parent
MAIN_INCOMING = DIRECTORY / "incoming.hjson"
MAIN_REDACTED = DIRECTORY / "redacted.hjson"
NESTED_INCOMING = DIRECTORY / "nested_incoming.hjson"
NESTED_REDACTED = DIRECTORY / "nested_redacted.hjson"

OLD_ROUTE = "old-route-gsb-59972"
NEW_ROUTE = "new-route-gsb-59972"
NOTE_VALUE = "中转说明：正文含 # 井号，# 后的后缀必须原样读回"


def read_text(path):
    return path.read_text(encoding="utf-8")


def parse_native(text):
    return hjson.loads(text, object_pairs_hook=dict)


def parse_pairs(text):
    return hjson.loads(text, object_pairs_hook=list)


def write_json(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def physical_lines(text):
    records = []
    byte_offset = 0
    for line_number, line in enumerate(text.splitlines(keepends=True), start=1):
        content = line.rstrip("\r\n")
        line_bytes = line.encode("utf-8")
        content_bytes = content.encode("utf-8")
        records.append(
            {
                "line": line_number,
                "text": content,
                "byte_start": byte_offset,
                "content_byte_end": byte_offset + len(content_bytes),
                "line_byte_end": byte_offset + len(line_bytes),
                "content_bytes": len(content_bytes),
                "line_bytes": len(line_bytes),
            }
        )
        byte_offset += len(line_bytes)
    return records


def route_occurrences(text, scope):
    occurrences = []
    for record in physical_lines(text):
        match = re.match(r"^(\s*)route\s*:\s*(.*?)\s*$", record["text"])
        if not match:
            continue
        occurrences.append(
            {
                "write_id": f"{scope}-ROUTE-W{len(occurrences) + 1:02d}",
                "scope": scope,
                "physical_line": record["line"],
                "byte_start": record["byte_start"],
                "content_byte_end": record["content_byte_end"],
                "indent_bytes": len(match.group(1).encode("utf-8")),
                "field_bytes": record["content_bytes"],
                "value": match.group(2),
            }
        )
    for index, occurrence in enumerate(occurrences, start=1):
        occurrence["same_key_ordinal"] = index
    return occurrences


def in_place_blank_change(old_text, new_text, target_line):
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    if len(old_lines) != len(new_lines):
        raise AssertionError("physical line count changed")

    changed = []
    for line_number, (old_line, new_line) in enumerate(zip(old_lines, new_lines), start=1):
        if old_line != new_line:
            changed.append(
                {
                    "line": line_number,
                    "original_line": old_line.rstrip("\r\n"),
                    "replacement_line": new_line.rstrip("\r\n"),
                    "deleted_bytes": len(old_line.encode("utf-8"))
                    - len(new_line.encode("utf-8")),
                }
            )

    if len(changed) != 1:
        raise AssertionError(f"expected one changed line, got {changed!r}")
    if changed[0]["line"] != target_line:
        raise AssertionError(f"expected target line {target_line}, got {changed[0]!r}")
    if new_lines[target_line - 1] not in ("\n", "\r\n"):
        raise AssertionError("target line was not preserved as an empty physical line")

    return {
        "mode": "blank complete field in its original physical line",
        "changed_line": target_line,
        "deleted_bytes": changed[0]["deleted_bytes"],
        "input_file_bytes": len(old_text.encode("utf-8")),
        "delivered_file_bytes": len(new_text.encode("utf-8")),
        "total_byte_delta": len(new_text.encode("utf-8")) - len(old_text.encode("utf-8")),
        "physical_line_count_preserved": True,
        "all_other_lines_unchanged": True,
        "changed_line_detail": changed[0],
    }


def block_digest(text, start_line, end_line):
    lines = text.splitlines(keepends=True)
    block = "".join(lines[start_line - 1 : end_line])
    return {
        "start_line": start_line,
        "end_line": end_line,
        "sha256_utf8": hashlib.sha256(block.encode("utf-8")).hexdigest(),
        "bytes": len(block.encode("utf-8")),
    }


def pairs_by_key(pairs, key):
    return [value for item_key, value in pairs if item_key == key]


main_incoming = read_text(MAIN_INCOMING)
main_redacted = read_text(MAIN_REDACTED)
nested_incoming = read_text(NESTED_INCOMING)
nested_redacted = read_text(NESTED_REDACTED)

main_incoming_native = parse_native(main_incoming)
main_incoming_pairs = parse_pairs(main_incoming)
main_redacted_native = parse_native(main_redacted)
main_redacted_pairs = parse_pairs(main_redacted)

nested_incoming_native = parse_native(nested_incoming)
nested_incoming_pairs = parse_pairs(nested_incoming)
nested_redacted_native = parse_native(nested_redacted)
nested_redacted_pairs = parse_pairs(nested_redacted)

main_patch = in_place_blank_change(main_incoming, main_redacted, 9)
nested_patch = in_place_blank_change(nested_incoming, nested_redacted, 3)

main_target_line_bytes = f"route: {NEW_ROUTE}\n".encode("utf-8")
assert main_redacted.encode("utf-8") == main_incoming.encode("utf-8").replace(
    main_target_line_bytes, b"\n", 1
)
nested_target_line_bytes = "  route: hub-old-alpha\n".encode("utf-8")
assert nested_redacted.encode("utf-8") == nested_incoming.encode("utf-8").replace(
    nested_target_line_bytes, b"\n", 1
)
assert block_digest(main_incoming, 4, 8)["sha256_utf8"] == block_digest(
    main_redacted, 4, 8
)["sha256_utf8"]

main_routes = route_occurrences(main_incoming, "ROOT")
nested_routes = route_occurrences(nested_incoming, "NESTED")

hide_old_text = main_incoming.replace(
    f"route: {OLD_ROUTE}\n",
    "\n",
    1,
)
hide_old_native = parse_native(hide_old_text)
hide_old_pairs = parse_pairs(hide_old_text)
hide_old_patch = in_place_blank_change(main_incoming, hide_old_text, 1)

naive_hash_cut = NOTE_VALUE.split("#", 1)[0].strip()

assert main_incoming_native["route"] == NEW_ROUTE
assert pairs_by_key(main_incoming_pairs, "route") == [OLD_ROUTE, NEW_ROUTE]
assert main_redacted_native["route"] == OLD_ROUTE
assert pairs_by_key(main_redacted_pairs, "route") == [OLD_ROUTE]
assert main_redacted_native["note"] == NOTE_VALUE
assert main_redacted_native["note"] != naive_hash_cut
assert main_redacted_native["note"].endswith("后缀必须原样读回")

assert hide_old_native["route"] == NEW_ROUTE
assert pairs_by_key(hide_old_pairs, "route") == [NEW_ROUTE]
assert hide_old_patch["deleted_bytes"] == 26

assert nested_redacted_native["inbound_hub"] == {"desk": "intake-01"}
assert nested_redacted_native["outbound_hub"]["route"] == "hub-new-beta"
assert [
    value
    for key, value in nested_redacted_pairs
    if key == "inbound_hub"
][0] == [("desk", "intake-01")]
assert [
    value
    for key, value in nested_redacted_pairs
    if key == "outbound_hub"
][0] == [
    ("route", "hub-new-beta"),
    ("desk", "dispatch-02"),
]

write_json(DIRECTORY / "main_native_dict.json", main_redacted_native)
write_json(DIRECTORY / "main_pairs.json", main_redacted_pairs)
write_json(DIRECTORY / "incoming_pairs.json", main_incoming_pairs)
write_json(
    DIRECTORY / "nested_results.json",
    {
        "incoming_native_dict": nested_incoming_native,
        "incoming_pairs": nested_incoming_pairs,
        "redacted_native_dict": nested_redacted_native,
        "redacted_pairs": nested_redacted_pairs,
        "target_approval_scope": "inbound_hub",
        "patch": nested_patch,
        "route_occurrences": nested_routes,
    },
)

audit_ledger = {
    "main_document": "incoming.hjson",
    "delivered_document": "redacted.hjson",
    "approval_decision": "operations needs original old value; hide the later/new ROOT-ROUTE-W02 at physical line 9",
    "main_route_writes": main_routes,
    "main_physical_lines": physical_lines(main_incoming),
    "signed_block_unchanged": {
        "original": block_digest(main_incoming, 4, 8),
        "redacted": block_digest(main_redacted, 4, 8),
        "values_and_positions_unchanged": True,
    },
    "main_patch": main_patch,
    "approval_branch_hide_old_route": {
        "target_write_id": "ROOT-ROUTE-W01",
        "target_physical_line": 1,
        "result_native_dict": hide_old_native,
        "result_pairs": hide_old_pairs,
        "patch": hide_old_patch,
    },
    "hash_in_unquoted_note": {
        "parsed_value": main_redacted_native["note"],
        "naive_hash_comment_cut": naive_hash_cut,
        "real_hjson_keeps_inline_hash_suffix": True,
    },
    "nested_same_key_different_subobjects": {
        "document": "nested_redacted.hjson",
        "approved_scope": "inbound_hub",
        "route_occurrences": nested_routes,
        "patch": nested_patch,
    },
    "separator_failure_condition": {
        "separator_edit_required_after_target_line_deletion": False,
        "original_unapproved_separator_character": None,
        "failing_read_port": None,
        "parser_error": None,
        "reason": "The documents use Hjson newline separation and no comma or other separator is attached to the deleted complete field; blanking the field line in place parses with the bundled Hjson decoder.",
    },
}
write_json(DIRECTORY / "audit_ledger.json", audit_ledger)

print("main native dict:")
print(json.dumps(main_redacted_native, ensure_ascii=False, indent=2))
print("main pairs:")
print(json.dumps(main_redacted_pairs, ensure_ascii=False, indent=2))
print(f"main minimal deletion bytes: {main_patch['deleted_bytes']}")
print(f"nested minimal deletion bytes: {nested_patch['deleted_bytes']}")
print("all verification assertions passed")
