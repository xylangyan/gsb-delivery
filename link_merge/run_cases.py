"""Drive MergePlanner on the worked example and verify through the real
frozen html2text converter (no hand-numbered output)."""

import re
import html2text

from merge_planner import (
    Constraint,
    Flush,
    Link,
    MergePlanner,
    SimulationFailure,
    Variant,
)

BASE = "https://manual.invalid/work/"
TARGET = BASE + "help"


def make_converter(links_each_paragraph):
    h = html2text.HTML2Text(baseurl=BASE, bodywidth=0)
    h.inline_links = False            # frozen reference-style links
    h.use_automatic_links = False     # automatic links off in initial sample
    h.wrap_links = False              # wrapping off in initial sample
    h.links_each_paragraph = links_each_paragraph
    return h


def build_html(events, choices):
    parts = ["<p>"]
    for event in events:
        if isinstance(event, Flush):
            parts.append("</p><p>")
            continue
        href = choices[event.link_id].href
        title = "" if event.title is None else f' title="{event.title}"'
        parts.append(f'<a href="{href}"{title}>{event.visible_text}</a>')
    parts.append("</p>")
    return "".join(parts)


FOOTNOTE_RE = re.compile(r"^\s+\[(\d+)\]: (\S+)(?: \((.*)\))?$")
REF_RE = re.compile(r"\[([^\]]+)\]\[(\d+)\]")


def parse_native(markdown):
    """Return in-text refs in order and footnote defs with emission ordinal."""
    refs, footnotes = [], {}
    ordinal = 0
    pending_text = ""
    for line in markdown.splitlines():
        m = FOOTNOTE_RE.match(line)
        if m:
            ordinal += 1
            footnotes[int(m.group(1))] = {
                "url": m.group(2),
                "title": m.group(3),
                "ordinal": ordinal,
            }
            continue
        for text, num in REF_RE.findall(line):
            refs.append((text, int(num)))
    return refs, footnotes


def verify(events, plan, links_each_paragraph):
    markdown = make_converter(links_each_paragraph).handle(
        build_html(events, plan["choices"])
    )
    refs, footnotes = parse_native(markdown)
    links = [e for e in events if isinstance(e, Link)]
    ref_map = {text: num for text, num in refs}

    failures = []
    for link in links:
        chosen = plan["choices"][link.link_id]
        planned_num = plan["numbers"][link.link_id]
        native_num = ref_map.get(link.visible_text)
        if native_num != planned_num:
            failures.append(
                f"{link.link_id}: planned #{planned_num} but native body "
                f"shows #{native_num}"
            )
            continue
        note = footnotes.get(native_num)
        if note is None:
            failures.append(f"{link.link_id}: no footnote for #{native_num}")
            continue
        if note["url"] != link.original_target:
            failures.append(
                f"{link.link_id}: footnote url {note['url']} != original "
                f"target {link.original_target}"
            )
        if note["title"] != link.title:
            failures.append(
                f"{link.link_id}: title {note['title']!r} != {link.title!r}"
            )
        record = plan["records"][planned_num]
        if note["ordinal"] != record.emit_ordinal:
            failures.append(
                f"{link.link_id}: emission ordinal native {note['ordinal']} "
                f"!= planned {record.emit_ordinal}"
            )
        print(
            f"  {link.link_id}: original={link.variants[0].href!r:45} "
            f"chosen={chosen.href!r:45} cost={chosen.cost} "
            f"number=#{planned_num} reads={note['url']} "
            f"footnote#{note['ordinal']} @ {record.emit_label}"
        )
    print(f"  total edit cost: {plan['cost']}")
    print("  --- native markdown ---")
    for line in markdown.splitlines():
        print("   | " + line)
    if failures:
        raise AssertionError("NATIVE MISMATCH:\n" + "\n".join(failures))
    print("  NATIVE CHECK PASSED\n")


def case_basic():
    print("CASE 1  LEP=False, sheet: A,B share #1; C(Log) must be #2")
    events = [
        Link("A", "frag1", 1, "A", TARGET, [
            Variant("help", 0, 0), Variant("./help", 2, 1)],
            title="Guide", forced_number=1),
        Link("B", "frag2", 2, "B", TARGET, [
            Variant("https://manual.invalid/work/help", 0, 0),
            Variant("./help", 1, 1)],
            title="Guide", forced_number=1),
        Link("C", "frag2", 3, "C", TARGET, [
            Variant("./help", 0, 0)], title="Log", forced_number=2),
    ]
    plan = MergePlanner(BASE, events, False).solve()
    verify(events, plan, False)
    assert plan["choices"]["A"].href == "./help"
    assert plan["choices"]["B"].href == "./help"
    assert plan["numbers"] == {"A": 1, "B": 1, "C": 2}


def case_early_flush():
    print("CASE 2  LEP=True, real paragraph flush between A and B")
    events = [
        Link("A", "frag1", 1, "A", TARGET, [Variant("./help", 0, 0)],
             title="Guide", forced_number=1, forced_emit_label="F1",
             forced_footnote_ordinal=1),
        Flush("F1", 2),
        Link("B", "frag2", 3, "B", TARGET, [Variant("./help", 0, 0)],
             title="Guide"),
    ]
    plan = MergePlanner(BASE, events, True).solve()
    verify(events, plan, True)
    assert plan["numbers"]["A"] == 1
    assert plan["numbers"]["B"] == 2, "flushed footnote cannot be recalled"


def case_target_unholdable():
    print("CASE 3  no approved literal keeps the original target")
    events = [
        Link("A", "frag1", 1, "A", TARGET, [
            Variant("https://manual.invalid/work/other", 0, 0)], title="Guide"),
    ]
    try:
        MergePlanner(BASE, events, False).solve()
    except SimulationFailure as exc:
        print(f"  reported -> {exc.category}: {exc.detail}\n")
        assert exc.category == "original-target-unholdable"
        return
    raise AssertionError("expected failure")


def case_number_unholdable():
    print("CASE 4  distinct titles force distinct numbers vs signed #1")
    events = [
        Link("A", "frag1", 1, "A", TARGET, [Variant("./help", 0, 0)],
             title="Guide", forced_number=1),
        Link("B", "frag2", 2, "B", TARGET, [Variant("./help", 0, 0)],
             title="Log", forced_number=1),
    ]
    try:
        MergePlanner(BASE, events, False).solve()
    except SimulationFailure as exc:
        print(f"  reported -> {exc.category}: {exc.detail}\n")
        assert exc.category == "number-allocation"
        return
    raise AssertionError("expected failure")


def case_cap():
    print("CASE 5  footnote cap breached under early-emission config")
    events = [
        Link("A", "frag1", 1, "A", TARGET, [Variant("./help", 0, 0)],
             title="Guide"),
        Flush("F1", 2),
        Link("B", "frag2", 3, "B", TARGET, [Variant("./help", 0, 0)],
             title="Guide"),
    ]
    try:
        MergePlanner(BASE, events, True,
                     Constraint(max_footnote_count=1)).solve()
    except SimulationFailure as exc:
        print(f"  reported -> {exc.category}: {exc.detail}\n")
        assert exc.category == "footnote-cap"
        return
    raise AssertionError("expected failure")


def case_tie_approval_order():
    print("CASE 6  equal-cost sharing literals -> original approval order wins")
    events = [
        Link("A", "frag1", 1, "A", TARGET, [
            Variant("./help", 1, 0), Variant("help", 1, 1)], title="Guide"),
        Link("B", "frag2", 2, "B", TARGET, [
            Variant("./help", 1, 0), Variant("help", 1, 1)], title="Guide"),
    ]
    plan = MergePlanner(BASE, events, False).solve()
    verify(events, plan, False)
    assert plan["choices"]["A"].href == "./help"
    assert plan["choices"]["B"].href == "./help"
    print("  tie resolved by approval index 0 at earliest position\n")


if __name__ == "__main__":
    case_basic()
    case_early_flush()
    case_target_unholdable()
    case_number_unholdable()
    case_cap()
    case_tie_approval_order()
    print("ALL CASES OK")
