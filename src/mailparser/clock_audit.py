"""Clock generation auditing of Received relay chains (RFC 5321/5322).

Each physical device keeps one integer clock correction (seconds) per clock
generation; generations change at a single sequence-number boundary. The
audit reconstructs the constraints the wire evidence places on those
boundaries and corrections without ever picking a favourable generation per
message: a shared clock-change record binds every relevant message on the
same host to one boundary.

Evidence stays on the original bytes. Hop clocks come from the physical
``by`` appearance in each raw Received field (located with the same
context-aware lexical scanner used for parsing) and the stamp after the
``;`` separator. Headers without a usable stamp are listed separately and
never contribute a fabricated direct edge.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from itertools import product

from mailparser.dates import parse_mail_date
from mailparser.exceptions import (
    MailParserAuditError,
    MailParserReceivedParsingError,
)
from mailparser.received import split_received


@dataclass(frozen=True)
class ClockGeneration:
    """One candidate clock generation for a host.

    Args:
        name: generation identifier unique within the host.
        correction_range: inclusive ``(min, max)`` integer seconds.
        allowed_corrections: optional explicit set of permitted
            corrections; when empty the whole range is permitted.
    """

    name: str
    correction_range: tuple[int, int]
    allowed_corrections: frozenset[int] = frozenset()

    def corrections(self):
        """Return the sorted integer corrections this generation may take."""
        if self.allowed_corrections:
            return sorted(self.allowed_corrections)
        low, high = self.correction_range
        return list(range(low, high + 1))


@dataclass(frozen=True)
class BoundaryOption:
    """One candidate clock-change boundary supplied by the data team."""

    sequence: int
    new_generation: str


@dataclass(frozen=True)
class ClockVisa:
    """A reference record constraining one host's generation difference.

    A visa bounds ``correction(new_generation) - correction(old_generation)``
    in seconds. Use ``difference`` for an exact value or the min/max pair
    for a range. The sequence records where the observation was made and is
    kept in the audit trail; the difference itself binds the two
    generation variables whenever both participate.
    """

    host: str
    sequence: int
    old_generation: str
    new_generation: str
    difference: int | None = None
    difference_min: int | None = None
    difference_max: int | None = None

    def bounds(self):
        """Return the inclusive ``(low, high)`` difference bounds."""
        if self.difference is not None:
            return self.difference, self.difference
        return self.difference_min, self.difference_max


@dataclass(frozen=True)
class HopClock:
    """One receiving clock extracted from a raw Received field.

    Args:
        host: receiver named by the physical ``by`` clause.
        stamp: parsed UTC stamp, or None when no usable date-time follows
            the ``;`` separator.
        raw: original field body with original folding.
        by_span: physical ``(start, end)`` offsets of the ``by`` keyword.
        stamp_span: physical offsets of the stamp text, when present.
        occurrence: zero-based Received occurrence within the message.
        reason: recovery reason when no stamp could be used.
    """

    host: str
    stamp: datetime.datetime | None
    raw: str
    by_span: tuple[int, int] | None
    stamp_span: tuple[int, int] | None
    occurrence: int
    reason: str | None = None


@dataclass(frozen=True)
class RelayEdge:
    """A directed relay constraint between two receiving clocks.

    The edge exists only when both hops carry usable stamps. Edges only
    join adjacent hops inside one message; two distinct messages never
    share a direct edge even when a bare hostname repeats, so an undatable
    header cannot be skipped over to fabricate a link.
    """

    mail_id: str
    sequence: int
    sender: str
    receiver: str
    transit_seconds: int
    sender_occurrence: int
    receiver_occurrence: int


@dataclass
class AuditEvidence:
    """Per-message extracted evidence and any undatable original headers."""

    mail_id: str
    sequence: int
    hops: list[HopClock] = field(default_factory=list)
    edges: list[RelayEdge] = field(default_factory=list)
    undatable: list[HopClock] = field(default_factory=list)
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Assignment:
    """One selected correction for one clock generation."""

    host: str
    generation: str
    correction: int


@dataclass(frozen=True)
class AuditResult:
    """Outcome of a clock audit.

    Args:
        feasible: whether one consistent boundary/correction choice covers
            every message.
        boundaries: selected boundary sequence per host with a change.
        assignments: selected generation corrections.
        evidence: per-message extracted evidence.
        ambiguity: alternative feasible boundaries and corrections.
        conflicts: smallest independently conflicting edge groups.
        visas: visas applied during the audit.
    """

    feasible: bool
    boundaries: dict
    assignments: tuple
    evidence: list
    ambiguity: dict
    conflicts: tuple
    visas: tuple


def _decode_wire(value):
    """Recover surrogate-escaped text without altering valid UTF-8."""
    try:
        return value.encode("utf-8", "surrogateescape").decode(
            "utf-8", "surrogateescape"
        )
    except UnicodeEncodeError:
        return value


def extract_hop_clocks(raw_received, *, occurrence=0):
    """Extract one receiving clock from a raw Received field body.

    Args:
        raw_received: the field body exactly as it appeared on the wire,
            preserving folding and original octets via surrogates.
        occurrence: zero-based Received occurrence in the message.

    Returns:
        HopClock: evidence record. A field with no parseable ``by`` clause
        or no usable stamp is returned with ``stamp=None`` and a reason; it
        never becomes a direct relay edge.

    The ``by`` keyword and the stamp separator are located with the same
    context-aware scanner that parses trace clauses, so a ``by`` inside a
    comment, quoted string, domain literal or hostname such as ``derby``
    cannot be mistaken for the physical receiving host.
    """
    value = _decode_wire(raw_received)
    spans = []
    try:
        clauses, date_text = split_received(value, spans=spans)
    except MailParserReceivedParsingError as error:
        return HopClock(
            host="",
            stamp=None,
            raw=value,
            by_span=None,
            stamp_span=None,
            occurrence=occurrence,
            reason=str(error),
        )
    by_span = next(
        (span for keyword, *span in spans if keyword == "by"),
        None,
    )
    host = next((text for keyword, text in clauses if keyword == "by"), "")
    stamp_span = None
    stamp = None
    reason = None
    if date_text is not None:
        separator = value.find(";")
        if separator >= 0:
            stamp_span = (separator + 1, len(value))
        result = parse_mail_date(date_text)
        if result.value is None:
            reason = result.reasons[0] if result.reasons else "invalid-date"
        else:
            stamp = result.value
    else:
        reason = "missing-stamp"
    if not host:
        # A stamp without the physical receiver cannot be attributed to a
        # clock, so it must not anchor an edge any more than a missing stamp.
        reason = "missing-by-clause"
        stamp = None
    return HopClock(
        host=host.strip(),
        stamp=stamp,
        raw=value,
        by_span=tuple(by_span) if by_span else None,
        stamp_span=tuple(stamp_span) if stamp_span else None,
        occurrence=occurrence,
        reason=reason,
    )


def build_evidence(mail_id, sequence, raw_received_list):
    """Extract clocks and dated relay edges from one message.

    Args:
        mail_id: stable identifier for the report.
        sequence: trusted, globally ordered sequence number.
        raw_received_list: raw Received field bodies in wire (first hop
            first) order.

    Returns:
        AuditEvidence: hops in first-hop order, adjacent edges only where
        both stamps exist, and undatable headers listed separately.
    """
    hops = [
        extract_hop_clocks(raw, occurrence=index)
        for index, raw in enumerate(raw_received_list)
    ]
    undatable = [hop for hop in hops if hop.stamp is None]
    edges = []
    for earlier, later in zip(hops, hops[1:]):
        if earlier.stamp is None or later.stamp is None:
            continue
        transit = int((later.stamp - earlier.stamp).total_seconds())
        edges.append(
            RelayEdge(
                mail_id=mail_id,
                sequence=sequence,
                sender=earlier.host,
                receiver=later.host,
                transit_seconds=transit,
                sender_occurrence=earlier.occurrence,
                receiver_occurrence=later.occurrence,
            )
        )
    warnings = tuple(
        f"received[{hop.occurrence}]: {hop.reason}; edge omitted"
        for hop in undatable
    )
    return AuditEvidence(
        mail_id=mail_id,
        sequence=sequence,
        hops=hops,
        edges=edges,
        undatable=undatable,
        warnings=warnings,
    )


def _generation_by_name(generations, host, generation):
    """Look up one generation object, failing closed on unknown names."""
    return next(item for item in generations[host] if item.name == generation)


def _validate_reference(generations, boundaries_by_host, visas, edges,
                        correction_bounds):
    """Fail closed on reference data that cannot identify a generation."""
    host_generations = {}
    low_correction, high_correction = correction_bounds
    for host, options in generations.items():
        names = [option.name for option in options]
        if len(names) != len(set(names)):
            raise MailParserAuditError(
                f"duplicate generation names for {host}"
            )
        for option in options:
            low, high = option.correction_range
            if low > high:
                raise MailParserAuditError(
                    f"empty correction range for {host}/{option.name}"
                )
            if low < low_correction or high > high_correction:
                raise MailParserAuditError(
                    f"correction range for {host}/{option.name} exceeds "
                    f"{correction_bounds}"
                )
        host_generations[host] = set(names)
    for host, records in boundaries_by_host.items():
        if host not in host_generations:
            raise MailParserAuditError(f"boundary for unknown host {host}")
        sequences = [record.sequence for record in records]
        if len(sequences) != len(set(sequences)):
            raise MailParserAuditError(
                f"duplicate boundary sequence for {host}"
            )
        for record in records:
            if record.new_generation not in host_generations[host]:
                raise MailParserAuditError(
                    f"boundary for {host} names unknown generation "
                    f"{record.new_generation}"
                )
    known_hosts = set(host_generations)
    for edge in edges:
        for host in (edge.sender, edge.receiver):
            if host and host not in known_hosts:
                raise MailParserAuditError(
                    f"edge {edge.mail_id} names host without clock "
                    f"reference: {host}"
                )
    for visa in visas:
        if visa.host not in host_generations:
            raise MailParserAuditError(f"visa for unknown host {visa.host}")
        for name in (visa.old_generation, visa.new_generation):
            if name not in host_generations[visa.host]:
                raise MailParserAuditError(
                    f"visa for {visa.host} names unknown generation {name}"
                )
        low, high = visa.bounds()
        if low is None or high is None or low > high:
            raise MailParserAuditError(
                f"invalid visa difference for {visa.host}"
            )


def _old_generation(generations, host, records):
    """Identify the generation in force before every recorded change."""
    new_names = {record.new_generation for record in records}
    older = [
        option.name
        for option in generations[host]
        if option.name not in new_names
    ]
    if len(older) != 1:
        raise MailParserAuditError(
            f"cannot identify single old generation for {host}"
        )
    return older[0]


def _boundary_options(generations, host, records, used_sequences):
    """Return ``(boundary, sequence_to_generation)`` choices for one host.

    Each boundary record is a candidate position for the single shared
    clock change, so an option's map is built from that record alone.
    Applying every candidate at once would let an earlier candidate leak
    into the evaluation of a later one and defeat the shared-record rule.
    """
    ordered = sorted(records, key=lambda item: item.sequence)
    old_name = _old_generation(generations, host, records)
    choices = [(None, {sequence: old_name for sequence in used_sequences})]
    for boundary in ordered:
        generation_at = {
            sequence: (
                boundary.new_generation
                if sequence >= boundary.sequence
                else old_name
            )
            for sequence in used_sequences
        }
        choices.append((boundary.sequence, generation_at))
    return choices


def _static_generation_map(generations, host, used_sequences):
    """Map every sequence to the sole generation of a record-less host."""
    options = generations[host]
    if len(options) != 1:
        raise MailParserAuditError(
            f"host {host} has multiple generations but no boundary record"
        )
    return {sequence: options[0].name for sequence in used_sequences}


def _edge_allowed_pairs(edge, generations, generation_at_host,
                        delay_bounds, jump_bounds):
    """Enumerate feasible ``(sender, receiver)`` correction pairs."""
    low_delay, high_delay = delay_bounds
    low_jump, high_jump = jump_bounds
    sender_generation = generation_at_host[edge.sender][edge.sequence]
    receiver_generation = generation_at_host[edge.receiver][edge.sequence]
    sender_options = _generation_by_name(
        generations, edge.sender, sender_generation
    ).corrections()
    receiver_options = _generation_by_name(
        generations, edge.receiver, receiver_generation
    ).corrections()
    pairs = []
    for sender_correction in sender_options:
        for receiver_correction in receiver_options:
            # True transit = observed transit + sender correction
            # - receiver correction; the jump is their signed difference.
            jump = receiver_correction - sender_correction
            corrected = edge.transit_seconds - jump
            if (
                low_delay <= corrected <= high_delay
                and low_jump <= jump <= high_jump
            ):
                pairs.append((sender_correction, receiver_correction))
    return (
        sender_generation,
        receiver_generation,
        pairs,
    )


def _visa_allowed_pairs(visa, generations):
    """Enumerate ``(old, new)`` correction pairs satisfying one visa."""
    low, high = visa.bounds()
    old_options = _generation_by_name(
        generations, visa.host, visa.old_generation
    ).corrections()
    new_options = _generation_by_name(
        generations, visa.host, visa.new_generation
    ).corrections()
    return [
        (old_correction, new_correction)
        for old_correction in old_options
        for new_correction in new_options
        if low <= new_correction - old_correction <= high
    ]


def _build_constraints(edges, visas, generations, generation_at_host,
                       delay_bounds, jump_bounds):
    """Build finite domains and allowed-pair constraints for a boundary."""
    domains = {}
    constraints = []
    for visa in visas:
        for generation in (visa.old_generation, visa.new_generation):
            variable = (visa.host, generation)
            domains.setdefault(
                variable,
                set(
                    _generation_by_name(
                        generations, visa.host, generation
                    ).corrections()
                ),
            )
    for edge in edges:
        sender_generation, receiver_generation, pairs = _edge_allowed_pairs(
            edge,
            generations,
            generation_at_host,
            delay_bounds,
            jump_bounds,
        )
        if not pairs:
            return None
        sender_variable = (edge.sender, sender_generation)
        receiver_variable = (edge.receiver, receiver_generation)
        for host, generation in (
            (edge.sender, sender_generation),
            (edge.receiver, receiver_generation),
        ):
            domains.setdefault(
                (host, generation),
                set(
                    _generation_by_name(
                        generations, host, generation
                    ).corrections()
                ),
            )
        constraints.append((sender_variable, receiver_variable, pairs))
    for visa in visas:
        old_variable = (visa.host, visa.old_generation)
        new_variable = (visa.host, visa.new_generation)
        pairs = _visa_allowed_pairs(visa, generations)
        if not pairs:
            return None
        constraints.append((old_variable, new_variable, pairs))
    return domains, constraints


def _visas_anchor_generation(visas, generation_at_host):
    """Check every visa anchors its new generation at its own sequence.

    A visa is direct evidence that the host had already changed to the new
    generation when its sequence was observed. A boundary combination that
    still shows the old generation there is rejected, so the change cannot
    be silently placed later merely because no edge touched the new clock.
    """
    for visa in visas:
        host_map = generation_at_host.get(visa.host)
        if host_map is None:
            continue
        if host_map.get(visa.sequence) != visa.new_generation:
            return False
    return True


def solve_corrections(variables, domains, constraints):
    """Solve finite-domain variables under allowed-pair constraints.

    A constraint names two variables and the explicit set of value pairs
    that satisfy it. Backtracking assigns the most constrained variable
    first and revises neighbour domains (AC-3 style), so work stays
    proportional to the small correction domains of hosts actually named
    in the evidence; unrelated devices are never expanded.
    """
    assignment = {}
    neighbours = {name: [] for name in variables}
    for left, right, pairs in constraints:
        neighbours[left].append((right, pairs, False))
        neighbours[right].append((left, pairs, True))

    def revise(active_domains, queue):
        """Propagate pair support; return False when a domain empties."""
        pending = list(queue)
        while pending:
            current = pending.pop()
            for neighbour, pairs, reversed_pair in neighbours[current]:
                supported = set()
                for left_value, right_value in pairs:
                    own, other = (
                        (right_value, left_value)
                        if reversed_pair
                        else (left_value, right_value)
                    )
                    if own in active_domains[current]:
                        supported.add(other)
                before = len(active_domains[neighbour])
                active_domains[neighbour] &= supported
                if not active_domains[neighbour]:
                    return False
                if len(active_domains[neighbour]) != before:
                    pending.append(neighbour)
        return True

    def backtrack(active_domains):
        if len(assignment) == len(variables):
            return dict(assignment)
        unassigned = [
            name for name in variables if name not in assignment
        ]
        name = min(unassigned, key=lambda item: len(active_domains[item]))
        for value in sorted(active_domains[name]):
            revised = {
                key: set(values) for key, values in active_domains.items()
            }
            revised[name] = {value}
            if not revise(revised, [name]):
                continue
            assignment[name] = value
            result = backtrack(revised)
            if result is not None:
                return result
            del assignment[name]
        return None

    initial = {name: set(domains[name]) for name in variables}
    return backtrack(initial)


def _enumerate_solutions(variables, domains, constraints, *, limit=64):
    """Collect up to ``limit`` full correction solutions for ambiguity."""
    solutions = []
    neighbours = {name: [] for name in variables}
    for left, right, pairs in constraints:
        neighbours[left].append((right, pairs, False))
        neighbours[right].append((left, pairs, True))

    def supported_for(
        current, neighbour, active_domains, pairs, reversed_pair
    ):
        supported = set()
        for left_value, right_value in pairs:
            own, other = (
                (right_value, left_value)
                if reversed_pair
                else (left_value, right_value)
            )
            if own in active_domains[current]:
                supported.add(other)
        return supported

    def backtrack(active_domains):
        if len(solutions) >= limit:
            return
        multi = [name for name in variables if len(active_domains[name]) > 1]
        if not multi:
            solutions.append(
                {name: next(iter(values)) for name, values in
                 active_domains.items()}
            )
            return
        name = min(multi, key=lambda item: len(active_domains[item]))
        for value in sorted(active_domains[name]):
            revised = {
                key: set(values) for key, values in active_domains.items()
            }
            revised[name] = {value}
            queue = [name]
            valid = True
            while queue and valid:
                current = queue.pop()
                for neighbour, pairs, reversed_pair in neighbours[current]:
                    supported = supported_for(
                        current,
                        neighbour,
                        revised,
                        pairs,
                        reversed_pair,
                    )
                    before = len(revised[neighbour])
                    revised[neighbour] &= supported
                    if not revised[neighbour]:
                        valid = False
                        break
                    if len(revised[neighbour]) != before:
                        queue.append(neighbour)
            if valid:
                backtrack(revised)
            if len(solutions) >= limit:
                return

    backtrack({name: set(values) for name, values in domains.items()})
    return solutions


def _active_maps(edge_hosts, used_sequences, generations,
                 boundaries_by_host, ordered_boundary_hosts, combination):
    """Assemble the sequence-to-generation map for every edge host."""
    generation_at_host = {}
    selected = {}
    for host in edge_hosts:
        records = boundaries_by_host.get(host)
        if records is None:
            generation_at_host[host] = _static_generation_map(
                generations, host, used_sequences
            )
    for host, (boundary, generation_at) in zip(
        ordered_boundary_hosts, combination
    ):
        if host in edge_hosts:
            generation_at_host[host] = generation_at
            selected[host] = boundary
    return generation_at_host, selected


def audit_clocks(
    evidence,
    generations,
    boundaries_by_host,
    visas,
    *,
    correction_bounds=(-2, 2),
    delay_bounds=(0, 1),
    jump_bounds=(-2, 2),
):
    """Find boundary/correction assignments consistent with all evidence.

    Args:
        evidence: ``AuditEvidence`` records in trusted sequence order.
        generations: host name to list of ``ClockGeneration``. Hosts absent
            from the evidence are never expanded.
        boundaries_by_host: host name to list of shared ``BoundaryOption``
            records. One chosen boundary binds every relevant message on
            that host; per-message boundary switching is never attempted.
        visas: ``ClockVisa`` reference records. Adding a visa re-runs only
            this solver over the already extracted evidence.
        correction_bounds: global inclusive correction limits.
        delay_bounds: acceptable corrected relay delay in seconds.
        jump_bounds: acceptable adjacent-hop correction difference.

    Returns:
        AuditResult: a feasible assignment with its ambiguity, or the
        smallest independently conflicting edge groups. The undatable
        headers stay visible on the evidence records.

    Raises:
        MailParserAuditError: reference data cannot identify a generation.
    """
    edges = [edge for item in evidence for edge in item.edges]
    used_sequences = sorted(
        {item.sequence for item in evidence}
        | {visa.sequence for visa in visas}
    )
    _validate_reference(
        generations,
        boundaries_by_host,
        visas,
        edges,
        correction_bounds,
    )
    edge_hosts = sorted(
        {host for edge in edges for host in (edge.sender, edge.receiver)}
        | {visa.host for visa in visas}
    )
    relevant_boundary_hosts = [
        host for host in sorted(boundaries_by_host) if host in edge_hosts
    ]
    choices = {
        host: _boundary_options(
            generations,
            host,
            boundaries_by_host[host],
            used_sequences,
        )
        for host in relevant_boundary_hosts
    }
    feasible_outcomes = []
    for combination in product(
        *[choices[host] for host in relevant_boundary_hosts]
    ):
        generation_at_host, selected = _active_maps(
            edge_hosts,
            used_sequences,
            generations,
            boundaries_by_host,
            relevant_boundary_hosts,
            combination,
        )
        if not _visas_anchor_generation(visas, generation_at_host):
            continue
        built = _build_constraints(
            edges,
            visas,
            generations,
            generation_at_host,
            delay_bounds,
            jump_bounds,
        )
        if built is None:
            continue
        domains, constraints = built
        solution = solve_corrections(
            sorted(domains), domains, constraints
        )
        if solution is None:
            continue
        feasible_outcomes.append(
            (selected, domains, constraints, solution)
        )

    if feasible_outcomes:
        return _feasible_result(
            feasible_outcomes, evidence, visas
        )
    conflicts = _minimal_conflicts(
        edges,
        used_sequences,
        generations,
        boundaries_by_host,
        relevant_boundary_hosts,
        choices,
        visas,
        delay_bounds,
        jump_bounds,
    )
    return AuditResult(
        feasible=False,
        boundaries={},
        assignments=(),
        evidence=list(evidence),
        ambiguity={},
        conflicts=tuple(conflicts),
        visas=tuple(visas),
    )


def _feasible_result(feasible_outcomes, evidence, visas):
    """Select the first feasible outcome and describe the alternatives."""
    selected, domains, constraints, solution = feasible_outcomes[0]
    alternatives = _enumerate_solutions(
        sorted(domains), domains, constraints
    )
    correction_values = {
        variable: sorted({item[variable] for item in alternatives})
        for variable in domains
    }
    ambiguous_corrections = {
        f"{host}/{generation}": values
        for (host, generation), values in sorted(correction_values.items())
        if len(values) > 1
    }
    alternative_boundaries = [
        {host: boundary for host, boundary in outcome[0].items()
         if boundary is not None}
        for outcome in feasible_outcomes[1:]
    ]
    ambiguity = {
        "feasible_boundary_count": len(feasible_outcomes),
        "alternative_boundaries": alternative_boundaries,
        "correction_solutions_sampled": len(alternatives),
        "ambiguous_corrections": ambiguous_corrections,
    }
    assignments = tuple(
        Assignment(
            host=host,
            generation=generation,
            correction=correction,
        )
        for (host, generation), correction in sorted(solution.items())
    )
    return AuditResult(
        feasible=True,
        boundaries={
            host: boundary
            for host, boundary in selected.items()
            if boundary is not None
        },
        assignments=assignments,
        evidence=list(evidence),
        ambiguity=ambiguity,
        conflicts=(),
        visas=tuple(visas),
    )


def _subset_feasible(
    subset,
    edge_hosts,
    used_sequences,
    generations,
    boundaries_by_host,
    relevant_boundary_hosts,
    choices,
    visas,
    delay_bounds,
    jump_bounds,
):
    """Return True when an edge subset is satisfiable under some boundary."""
    for combination in product(
        *[choices[host] for host in relevant_boundary_hosts]
    ):
        generation_at_host, _ = _active_maps(
            edge_hosts,
            used_sequences,
            generations,
            boundaries_by_host,
            relevant_boundary_hosts,
            combination,
        )
        if not _visas_anchor_generation(visas, generation_at_host):
            continue
        built = _build_constraints(
            subset,
            visas,
            generations,
            generation_at_host,
            delay_bounds,
            jump_bounds,
        )
        if built is None:
            continue
        domains, constraints = built
        solution = solve_corrections(sorted(domains), domains, constraints)
        if solution is not None:
            return True
    return False


def _host_components(edges, visas):
    """Group edge hosts into connected components by shared constraints."""
    parent = {}

    def find(host):
        parent.setdefault(host, host)
        while parent[host] != host:
            parent[host] = parent[parent[host]]
            host = parent[host]
        return host

    def union(left, right):
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for edge in edges:
        find(edge.sender)
        find(edge.receiver)
        union(edge.sender, edge.receiver)
    for visa in visas:
        find(visa.host)
    groups = {}
    for host in parent:
        groups.setdefault(find(host), set()).add(host)
    return list(groups.values())


def _quick_xplain(background, candidates, feasible):
    """Return an inclusion-minimal unsat subset via divide-and-conquer.

    The full candidate set is assumed unsatisfiable. Each recursion adds at
    most one needed constraint, so the number of feasibility checks is
    O(k log n) for a minimal subset of size k within n candidates instead
    of the O(n) full re-solves of plain deletion shrinking.
    """
    if not candidates:
        return []
    if not feasible(background):
        return []
    if len(candidates) == 1:
        return list(candidates)
    middle = len(candidates) // 2
    left, right = candidates[:middle], candidates[middle:]
    mus_right = _quick_xplain(background + left, right, feasible)
    mus_left = _quick_xplain(background + mus_right, left, feasible)
    return mus_left + mus_right


def _minimal_conflicts(
    edges,
    used_sequences,
    generations,
    boundaries_by_host,
    relevant_boundary_hosts,
    choices,
    visas,
    delay_bounds,
    jump_bounds,
):
    """Return the inclusion-minimal conflict group of each unsat component.

    Connected components are split first, so unrelated devices are removed
    without any solving. QuickXplain then shrinks each unsatisfiable
    component against the shared-boundary feasibility oracle, which already
    searches every boundary combination.
    """
    components = _host_components(edges, visas)
    conflicts = []
    for hosts in components:
        component_edges = [
            edge
            for edge in edges
            if edge.sender in hosts and edge.receiver in hosts
        ]
        component_visas = [visa for visa in visas if visa.host in hosts]
        component_hosts = sorted(hosts)
        component_boundary_hosts = [
            host
            for host in relevant_boundary_hosts
            if host in component_hosts
        ]
        component_choices = {
            host: choices[host] for host in component_boundary_hosts
        }
        arguments = (
            component_hosts,
            used_sequences,
            generations,
            boundaries_by_host,
            component_boundary_hosts,
            component_choices,
            component_visas,
            delay_bounds,
            jump_bounds,
        )

        def feasible(subset, arguments=arguments):
            return _subset_feasible(list(subset), *arguments)

        if feasible(component_edges):
            continue
        minimal = _quick_xplain([], list(component_edges), feasible)
        conflicts.append(
            {
                "edges": [
                    {
                        "mail_id": edge.mail_id,
                        "sequence": edge.sequence,
                        "sender": edge.sender,
                        "receiver": edge.receiver,
                        "transit_seconds": edge.transit_seconds,
                    }
                    for edge in sorted(
                        minimal,
                        key=lambda item: (
                            item.sequence,
                            item.mail_id,
                            item.sender,
                        ),
                    )
                ],
                "visas": [
                    {
                        "host": visa.host,
                        "sequence": visa.sequence,
                        "difference": visa.bounds(),
                    }
                    for visa in component_visas
                ],
            }
        )
    return conflicts
