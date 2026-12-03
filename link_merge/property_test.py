"""Property test: planner vs exhaustive enumeration on the real converter."""

import itertools
import random

import html2text

from merge_planner import Flush, Link, MergePlanner, Variant

BASE = "https://manual.invalid/work/"
LITERALS = [
    "help",
    "./help",
    "https://manual.invalid/work/help",
    "guide",
    "./guide",
    "https://manual.invalid/work/guide",
]
TITLES = [None, "Guide", "Log"]


def resolved(href):
    import urllib.parse as urlparse
    return urlparse.urljoin(BASE, href)


TARGETS = sorted({resolved(h) for h in LITERALS})


def make_h(lep):
    h = html2text.HTML2Text(baseurl=BASE, bodywidth=0)
    h.inline_links = False
    h.use_automatic_links = False
    h.wrap_links = False
    h.links_each_paragraph = lep
    return h


def build_and_run(events, picked, lep):
    parts = ["<p>"]
    for ev in events:
        if isinstance(ev, Flush):
            parts.append("</p><p>")
            continue
        href = picked[ev.link_id].href
        title = "" if ev.title is None else f' title="{ev.title}"'
        parts.append(f'<a href="{href}"{title}>{ev.visible_text}</a>')
    parts.append("</p>")
    return make_h(lep).handle("".join(parts))


def parse(md):
    refs, notes, order = [], {}, []
    ordinal = 0
    for line in md.splitlines():
        s = line.strip()
        if s.startswith("[") and "]:" in s:
            ordinal += 1
            head, rest = s.split("]:", 1)
            num = int(head.strip("[]"))
            rest = rest.strip()
            if " (" in rest:
                url, title = rest.rsplit(" (", 1)
                title = title[:-1]
            else:
                url, title = rest, None
            notes[num] = (url, title, ordinal)
            order.append(num)
        else:
            import re
            for _t, n in re.findall(r"\[([^\]]+)\]\[(\d+)\]", line):
                refs.append(int(n))
    return refs, notes, order


def random_instance(rng, lep):
    n_links = rng.randint(2, 5)
    events, pos = [], 0
    for i in range(n_links):
        pos += 1
        target = rng.choice(TARGETS)
        good = [h for h in LITERALS if resolved(h) == target]
        chosen_lits = rng.sample(good, rng.randint(1, len(good)))
        variants = [
            Variant(h, rng.randint(0, 3), ai)
            for ai, h in enumerate(chosen_lits)
        ]
        events.append(Link(
            f"L{i}", "frag", pos, f"Text{i}", target, variants,
            title=rng.choice(TITLES),
        ))
        if i < n_links - 1 and lep and rng.random() < 0.5:
            pos += 1
            events.append(Flush(f"F{i}", pos))
    return events


def brute_force(events, lep):
    links = [e for e in events if isinstance(e, Link)]
    feasible = []
    for combo in itertools.product(*[e.variants for e in links]):
        picked = {e.link_id: combo[i] for i, e in enumerate(links)}
        cost = sum(v.cost for v in combo)
        md = build_and_run(events, picked, lep)
        refs, notes, order = parse(md)
        # integrity: every footnote must read the link's original target/title
        ok = True
        for ev, num in zip(links, refs):
            url, title, _ = notes[num]
            if url != ev.original_target or title != ev.title:
                ok = False
        if not ok:
            continue
        feasible.append((cost, tuple(refs), tuple(order)))
    if not feasible:
        return None
    min_cost = min(item[0] for item in feasible)
    optimal = {(r, o) for c, r, o in feasible if c == min_cost}
    return min_cost, optimal


def planner_result(events, lep):
    plan = MergePlanner(BASE, events, lep).solve()
    md = build_and_run(events, plan["choices"], lep)
    refs, notes, order = parse(md)
    # internal consistency: simulated numbers must equal the native body
    sim_refs = tuple(plan["numbers"][e.link_id]
                     for e in events if isinstance(e, Link))
    assert tuple(refs) == sim_refs, (tuple(refs), sim_refs)
    return plan["cost"], (tuple(refs), tuple(order)), plan


def main():
    rng = random.Random(20261204)
    for trial in range(300):
        lep = rng.random() < 0.5
        events = random_instance(rng, lep)
        bf = brute_force(events, lep)
        pcost, psig, plan = planner_result(events, lep)
        assert bf is not None, "brute force found nothing feasible"
        min_cost, optimal = bf
        if pcost != min_cost:
            raise AssertionError(
                f"trial {trial} lep={lep}: planner cost {pcost} != optimum "
                f"{min_cost}\nevents={events}"
            )
        if (psig[0], psig[1]) not in optimal:
            raise AssertionError(
                f"trial {trial}: numbering/emission not among optimal\n"
                f"planner={psig}\noptimal set={optimal}"
            )
    print("300 randomized trials: planner matches exhaustive optimum on the "
          "real converter (cost, reference numbers, emission order).")


if __name__ == "__main__":
    main()
