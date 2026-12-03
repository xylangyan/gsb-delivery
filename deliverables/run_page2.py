"""Part 2 -- linked ticket across [payload] and [maintenance] on one page.

Ticket L (linked): unify the `second` gear to 'off' in both sections.  The
two same-named gears are registered at different read ends:

* payload.gear     -> strict end key `payload.second` (and loose `load`
                      continuation must carry the gear line)
* maintenance.gear -> loose end, inside `maintenance.mode`'s continuation

Approved edit locations: line 11 (payload gear), line 18 (maintenance
gear), line 19 (maintenance no-value `token`, indent only).  The gear
value chosen at lines 11 and 18 must be identical (linked, atomic).

Naive per-section minimization (lines 11+18 only) passes each section in
its own read end, but the combined page's loose read swallows the
no-value `token` into `mode`'s continuation.  The minimal whole page that
passes every registered read changes 3 lines.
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

OUT = HERE / "page2"

ORIGINAL = """[registry]
site = north-7
token
empty =

[payload]
load = top
  first

# equipment
  second = on

[maintenance]
mode = auto
  diag

# equipment
  second = on
  token
note =
"""

PAYLOAD_GEAR = 11      # `  second = on`
MAINTENANCE_GEAR = 18  # `  second = on`
MAINTENANCE_TOKEN = 19  # `  token` (indented no-value item)


def registered_checks(text: str) -> list[tuple[str, bool]]:
    loose = read_all("loose", text)
    strict = read_all("strict", text)
    return [
        ("R1 strict payload.second == 'off'",
         strict["payload"].get("second") == "off"),
        ("R2 loose  payload.load contains 'second = off'",
         "second = off" in loose["payload"]["load"]),
        ("R3 loose  maintenance.mode contains 'second = off'",
         "second = off" in loose["maintenance"]["mode"]),
        ("R4 loose  maintenance.token is None (no-value key, not swallowed)",
         loose["maintenance"].get("token", "MISSING") is None),
        ("R5 strict maintenance.second == 'off'",
         strict["maintenance"].get("second") == "off"),
        ("R6 strict maintenance.note == '' (explicit empty string)",
         strict["maintenance"].get("note") == ""),
        ("R7 frozen [registry] intact: token None, empty '', site north-7",
         loose["registry"]["token"] is None
         and loose["registry"]["empty"] == ""
         and strict["registry"]["site"] == "north-7"),
    ]


def report(log: list[str], label: str, text: str) -> None:
    log.append(f"\n--- {label} ---")
    for end in ENDS:
        log.append(format_readback(end, text))
    for desc, ok in registered_checks(text):
        log.append(f"  [{'PASS' if ok else 'FAIL'}] {desc}")


def main() -> None:
    log = []
    log.append("=" * 72)
    log.append("PART 2 -- linked ticket, [payload] + [maintenance] on one page")
    log.append("=" * 72)
    log.append("\n--- original page (numbered) ---\n" + numbered(ORIGINAL))
    report(log, "read-back of ORIGINAL, both real entry points", ORIGINAL)

    naive = apply_line_edits(
        ORIGINAL,
        {PAYLOAD_GEAR: "  second = off", MAINTENANCE_GEAR: "  second = off"},
        "page2-naive",
    )
    log.append("\n--- NAIVE per-section minimum: gear lines 11+18 only "
               "(2 lines) ---")
    log.append(unified_diff(ORIGINAL, naive, "page2.ini"))
    log.append("Each section passes in its own read end (R1/R2 strict+loose "
               "for payload,\nR3 loose for maintenance), but the combined "
               "page fails R4: the loose end\nswallows the indented "
               "no-value `token` into `mode`'s continuation -- in loose\n"
               "mode an empty line does NOT end a multiline value, so "
               "every indented\nline after `mode = auto` belongs to `mode`.")
    report(log, "read-back of NAIVE page, both real entry points", naive)

    shipped = apply_line_edits(
        ORIGINAL,
        {
            PAYLOAD_GEAR: "  second = off",
            MAINTENANCE_GEAR: "  second = off",
            MAINTENANCE_TOKEN: "token",
        },
        "page2-shipped",
    )
    (OUT / "original.ini").write_text(ORIGINAL)
    (OUT / "naive.ini").write_text(naive)
    (OUT / "shipped.ini").write_text(shipped)
    log.append("\n--- SHIPPED whole page: gear lines 11+18 plus dedent of "
               "line 19 (3 lines) ---")
    log.append(unified_diff(ORIGINAL, shipped, "page2.ini"))
    report(log, "read-back of SHIPPED page, both real entry points", shipped)

    log.append(
        "\nMinimality: R3 forces line 18 to stay an indented continuation "
        "carrying\n'second = off' (dedenting it would drop the gear line "
        "from `mode`); R1/R5 force\nthe gear value 'off' on lines 11 and "
        "18.  With line 19 indented, the loose end\nalways reads it as part "
        "of `mode` (empty lines do not reset a loose value), so\nR4 can only "
        "be met by dedenting line 19 to column 0.  Hence 3 changed lines "
        "is\nthe minimum, and the three changes must ship together: "
        "11+18 alone break R4,\n19 alone leaves the gears at 'on' (R1/R3/R5 "
        "fail).  Line count and the frozen\n[registry] section are "
        "byte-identical to the original."
    )

    (OUT / "readback.txt").write_text("\n".join(log) + "\n")
    print("\n".join(log))


if __name__ == "__main__":
    main()
