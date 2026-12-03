"""Part 1 -- single-page example: [payload] gear line under two read ends.

Ticket 1 (ship): unify the `second` gear to `off`; permit allows changing
only the last line's value or indentation.  Both real read ends must see
the signed target value.

Ticket B (hold): loose end must keep `second = on` inside `load`, strict
end must read `second` as `off`.  Same one-line permit -> prove conflict.
"""

from inilib import (
    ENDS,
    apply_line_edits,
    format_readback,
    numbered,
    read_all,
    unified_diff,
    HERE,
)

OUT = HERE / "page1"

ORIGINAL = """[registry]
site = north-7
token
empty =

[payload]
load = top
  first

# equipment
  second = on
"""

GEAR_LINE = 11  # `  second = on` -- the only line the permit covers


def check_shipped(text: str) -> list[str]:
    lines = []
    loose = read_all("loose", text)
    strict = read_all("strict", text)
    checks = [
        ("loose  payload.load contains 'second = off'",
         "second = off" in loose["payload"]["load"]),
        ("strict payload.second == 'off'",
         strict["payload"]["second"] == "off"),
        ("loose  registry.token is None (no-value item)",
         loose["registry"]["token"] is None),
        ("strict registry.token is None (no-value item)",
         strict["registry"]["token"] is None),
        ("loose  registry.empty == '' (explicit empty string)",
         loose["registry"]["empty"] == ""),
        ("strict registry.empty == '' (explicit empty string)",
         strict["registry"]["empty"] == ""),
        ("loose  registry.empty is not registry.token ('' vs None distinct)",
         loose["registry"]["empty"] != loose["registry"]["token"]),
    ]
    for desc, ok in checks:
        lines.append(f"  [{'PASS' if ok else 'FAIL'}] {desc}")
    return lines


def main() -> None:
    log = []
    log.append("=" * 72)
    log.append("PART 1 -- single page, [payload] gear line, two real read ends")
    log.append("=" * 72)
    log.append("\n--- original page (numbered) ---\n" + numbered(ORIGINAL))
    log.append("\n--- read-back of ORIGINAL, both real entry points ---")
    for end in ENDS:
        log.append(format_readback(end, ORIGINAL))
    log.append(
        "\nNote: loose `load` continuation contains `second = on`; the "
        "column-0\n`# equipment` comment appears in no parsed value; strict "
        "exposes\n`second` as its own key.  registry.token (no-value) and "
        "registry.empty\n(explicit `=`) read as None vs '' on both ends."
    )

    # ---- Ticket 1: unify gear to `off`, permit = last line only ----
    shipped = apply_line_edits(ORIGINAL, {GEAR_LINE: "  second = off"}, "page1")
    (OUT / "original.ini").write_text(ORIGINAL)
    (OUT / "shipped.ini").write_text(shipped)
    log.append("\n--- TICKET 1: unify `second` gear to 'off' (permit: line "
               f"{GEAR_LINE} only) ---")
    log.append("diff (exactly one approved line changes):\n"
               + unified_diff(ORIGINAL, shipped, "page1.ini"))
    log.append("--- read-back of SHIPPED page, both real entry points ---")
    for end in ENDS:
        log.append(format_readback(end, shipped))
    log.append("signed-target checks:")
    log.extend(check_shipped(shipped))

    # ---- Ticket B: conflicting pair of requirements on the same line ----
    log.append("\n--- TICKET B: loose `load` must keep 'second = on' AND "
               "strict `second` must read 'off' ---")
    log.append("Permit covers only line "
               f"{GEAR_LINE} (value or indent).  Full option space:")
    candidates = {
        "keep  '  second = on'  (indent 2, value on)": ORIGINAL,
        "value '  second = off' (indent 2, value off)": shipped,
        "dedent 'second = on'   (indent 0, value on)":
            apply_line_edits(ORIGINAL, {GEAR_LINE: "second = on"}, "cand"),
        "both   'second = off'  (indent 0, value off)":
            apply_line_edits(ORIGINAL, {GEAR_LINE: "second = off"}, "cand"),
    }
    for desc, text in candidates.items():
        loose = read_all("loose", text)
        strict = read_all("strict", text)
        keep_on = "second = on" in loose["payload"]["load"]
        strict_off = strict["payload"].get("second") == "off"
        log.append(f"  option {desc}")
        log.append(f"    loose  payload.load = {loose['payload']['load']!r}")
        log.append(f"    strict payload.second = "
                   f"{strict['payload'].get('second')!r}")
        log.append(f"    keeps 'second = on' in loose load: {keep_on}; "
                   f"strict reads 'off': {strict_off}  -> "
                   f"{'OK' if keep_on and strict_off else 'cannot satisfy both'}")
    log.append(
        "CONFLICT: the loose requirement forces line "
        f"{GEAR_LINE} to stay an indented\n`second = on` continuation "
        "(dedenting drops it from `load` entirely, so the loose\nend would "
        "miss a registered item), while the strict requirement forces the "
        "same\nphysical line to carry `off`.  One physical line cannot hold "
        "both literals;\nticket B is held, no shipment."
    )

    (OUT / "readback.txt").write_text("\n".join(log) + "\n")
    print("\n".join(log))


if __name__ == "__main__":
    main()
