"""Part 3 -- multi-page batch with joint tickets and a non-cartesian solver.

Pages (payload/maintenance read both ends, fleet reads strict only) and
three tickets.  Every occurrence of a ticket, on whatever page, must take
the same approval option ('apply' or 'keep').

The solver never builds the global cartesian product of ticket options.
It treats each registered read as a constraint and each page as a local
sub-problem: a read only involves the tickets that land on its page, so
option support is checked with the real parsers on that page alone
(2^k local combinations for k local tickets, not 2^N globally), and
domains are propagated to a fixpoint (arc consistency).  An emptied
domain yields a conflict witness: the reads, locations and both-end
values that cannot hold together.
"""

from itertools import product

from inilib import (
    apply_line_edits,
    format_readback,
    numbered,
    read_all,
    unified_diff,
    HERE,
)

OUT = HERE / "multipage"

PAGES = {
    "payload": """[registry]
site = north-7

[payload]
load = top
  first

# equipment
  second = on
""",
    "maintenance": """[maintenance]
mode = auto
  password = <redacted>
  line1
  line2
note =
""",
    "fleet": """[fleet]
site = north-7
stride = 1
""",
}

# ticket id -> option -> list of (page, 1-based line, new content)
TICKETS = {
    3: {
        "apply": [("fleet", 3, "stride = 2")],
        "keep": [],
    },
    5: {
        "apply": [("payload", 2, "site = north-9"),
                  ("fleet", 2, "site = north-9")],
        "keep": [],
    },
    7: {
        # payload page: may change second's VALUE; maintenance page: may
        # only dedent the password placeholder line or keep its indent
        "apply": [("payload", 9, "  second = off"),
                  ("maintenance", 3, "password = <redacted>")],
        "keep": [],
    },
}

# registered reads: (id, page, end, section, key, predicate, description)
READS = [
    ("PP1", "payload", "strict", "payload", "second",
     lambda v: v == "off",
     "strict payload.second == 'off' (new gear value)"),
    ("PP2", "payload", "loose", "payload", "load",
     lambda v: v is not None and "second = off" in v,
     "loose payload.load contains 'second = off'"),
    ("PR1", "payload", "strict", "registry", "site",
     lambda v: v == "north-9",
     "strict registry.site == 'north-9'"),
    ("MP1", "maintenance", "loose", "maintenance", "mode",
     lambda v: v is not None and "line1" in v and "line2" in v,
     "loose maintenance.mode still contains the two following lines"),
    ("MP2", "maintenance", "strict", "maintenance", "note",
     lambda v: v == "",
     "strict maintenance.note == ''"),
    ("FS1", "fleet", "strict", "fleet", "stride",
     lambda v: v == "2",
     "strict fleet.stride == '2'"),
    ("FS2", "fleet", "strict", "fleet", "site",
     lambda v: v == "north-9",
     "strict fleet.site == 'north-9'"),
]

read_counter = 0


def apply_assignment(pages: dict[str, str], assignment: dict[int, str]):
    """Apply one option per ticket; return new pages and changed-line count."""
    global read_counter
    new_pages = dict(pages)
    total = 0
    for ticket, option in assignment.items():
        for page, lineno, content in TICKETS[ticket][option]:
            new_pages[page] = apply_line_edits(
                new_pages[page], {lineno: content}, f"{page}#T{ticket}"
            )
            total += 1
    return new_pages, total


def check_read(pages: dict[str, str], read) -> bool:
    global read_counter
    read_counter += 1
    _, page, end, section, key, pred, _ = read
    data = read_all(end, pages[page])
    return pred(data.get(section, {}).get(key))


def solve(pages: dict[str, str], log: list[str]):
    """Arc-consistency over ticket domains; page-local real reads only."""
    domains = {t: set(opts) for t, opts in TICKETS.items()}
    tickets_on_page = {
        page: [t for t, opts in TICKETS.items()
               if any(p == page for o in opts.values() for p, *_ in o)]
        for page in pages
    }
    iteration = 0
    while True:
        iteration += 1
        changed = False
        for read in READS:
            rid, page, *_ = read
            local = tickets_on_page[page]
            if any(not domains[t] for t in local):
                continue  # page already belongs to a conflicted ticket
            # local combinations only: 2^k for k tickets on this page
            supported = {t: set() for t in local}
            for combo in product(*(sorted(domains[t]) for t in local)):
                assignment = dict(zip(local, combo))
                candidate, _ = apply_assignment(pages, assignment)
                if check_read(candidate, read):
                    for t, opt in assignment.items():
                        supported[t].add(opt)
            for t in local:
                narrowed = domains[t] & supported[t]
                if narrowed != domains[t]:
                    log.append(f"  propagate: read {rid} on page '{page}' "
                               f"narrows ticket {t} "
                               f"{sorted(domains[t])} -> {sorted(narrowed)}")
                    domains[t] = narrowed
                    changed = True
        if not changed:
            break
    log.append(f"  fixpoint after {iteration} sweep(s); "
               f"real parser reads so far: {read_counter}")
    return domains


def main() -> None:
    log = []
    log.append("=" * 72)
    log.append("PART 3 -- multi-page batch, joint tickets, local propagation")
    log.append("=" * 72)
    for name, text in PAGES.items():
        ends = "strict only" if name == "fleet" else "loose + strict"
        log.append(f"\n--- page '{name}' (read ends: {ends}) ---\n"
                   + numbered(text))
    log.append("\n--- tickets (all occurrences share one approval option) ---")
    for ticket, opts in sorted(TICKETS.items()):
        for opt, edits in opts.items():
            locs = ", ".join(f"{p}:L{n} -> {c!r}" for p, n, c in edits) or "(no-op)"
            log.append(f"  ticket {ticket} option {opt}: {locs}")
    log.append("\n--- registered reads (signed per page) ---")
    for rid, page, end, section, key, _, desc in READS:
        log.append(f"  {rid}: page={page} end={end} -> {desc}")

    log.append("\n--- solving (arc consistency, page-local real reads) ---")
    domains = solve(PAGES, log)
    global_product = 1
    for opts in TICKETS.values():
        global_product *= len(opts)
    log.append(f"  domains at fixpoint: "
               f"{ {t: sorted(d) for t, d in domains.items()} }")
    log.append(f"  (global cartesian would be {global_product} assignments x "
               f"{len(PAGES)} pages; solver used {read_counter} local page "
               "reads instead)")

    conflicts = [t for t, d in domains.items() if not d]
    shippable = {t: next(iter(d)) for t, d in domains.items() if len(d) == 1}

    if conflicts:
        log.append(f"\n--- CONFLICT: ticket(s) {conflicts} have no jointly "
                   "satisfiable option ---")
        for ticket in conflicts:
            log.append(f"witness for ticket {ticket}:")
            for opt in TICKETS[ticket]:
                candidate, _ = apply_assignment(PAGES, {ticket: opt})
                log.append(f"  option {opt}:")
                for page in {p for o in TICKETS[ticket].values() for p, *_ in o}:
                    for end in ("loose", "strict"):
                        data = read_all(end, candidate[page])
                        flat = {f"{s}.{k}": v for s, kv in data.items()
                                for k, v in kv.items()}
                        log.append(f"    {page}/{end}: {flat}")
            log.append("  requirements in play:")
            for rid, page, end, section, key, _, desc in READS:
                local_pages = {p for o in TICKETS[ticket].values()
                               for p, *_ in o}
                if page in local_pages:
                    log.append(f"    {rid} (page {page}, end {end}): {desc}")
        log.append("  ticket 7: PP1 forces option 'apply' (payload strict "
                   "needs the new\n  second value), MP1 forces option 'keep' "
                   "(dedenting the password line makes\n  `line1`/`line2` "
                   "attach to the new `password` key, so the loose end reads "
                   "them\n  under the wrong key).  One ticket, one option, "
                   "two contradictory physical\n  outcomes -> held, no "
                   "shipment for ticket 7.")

    log.append(f"\n--- shippable tickets (singleton domains): {shippable} ---")
    shipped, changed_lines = apply_assignment(PAGES, shippable)
    for name in PAGES:
        if shipped[name] != PAGES[name]:
            log.append(unified_diff(PAGES[name], shipped[name],
                                    f"{name}_page.ini"))
    log.append(f"total changed physical lines: {changed_lines}")
    log.append("\n--- verification of shipped pages against every "
               "registered read ---")
    for rid, page, end, section, key, pred, desc in READS:
        ok = check_read(shipped, (rid, page, end, section, key, pred, desc))
        log.append(f"  [{'PASS' if ok else 'HELD'}] {rid}: {desc}")
    for name, text in shipped.items():
        (OUT / f"{name}_page.ini").write_text(text)
        log.append(f"\n--- shipped page '{name}', read-back both ends ---")
        for end in ("loose", "strict"):
            log.append(format_readback(end, text))

    (OUT / "readback.txt").write_text("\n".join(log) + "\n")
    print("\n".join(log))


if __name__ == "__main__":
    main()
