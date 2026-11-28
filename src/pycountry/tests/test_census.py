import itertools
from fractions import Fraction

import pytest

import pycountry
from pycountry.census import (
    Allocation,
    CensusRegistry,
    ConflictingTotals,
    GeographicDefinition,
    InfeasibleError,
    Problem,
    Region,
    Table,
    Total,
    Vintage,
    naive_independent_rounding,
    rounding_drift,
)
from pycountry.census import examples


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------


def brute_force_solutions(problem):
    """Enumerate every assignment satisfying the problem's constraints."""
    domains = problem._base_domains
    cells = list(domains)
    choices = [range(domains[cell][0], domains[cell][1] + 1) for cell in cells]
    solutions = []
    for assignment in itertools.product(*choices):
        candidate = dict(zip(cells, assignment))
        if not problem.check_solution(candidate):
            solutions.append(candidate)
    return solutions


def brute_force_ranges(problem):
    solutions = brute_force_solutions(problem)
    assert solutions, "test setup needs at least one legal solution"
    ranges = {}
    for cell in problem._base_domains:
        values = [solution[cell] for solution in solutions]
        ranges[cell] = (min(values), max(values))
    return ranges, solutions


@pytest.fixture
def vintage():
    return examples.build_vintage()


@pytest.fixture
def problem(vintage):
    return Problem(vintage)


# --------------------------------------------------------------------------
# Solver correctness on the worked A/B example
# --------------------------------------------------------------------------


def test_example_has_unique_legal_solution(problem):
    solution = problem.solve()
    assert solution == examples.EXPECTED_SOLUTION
    assert len(brute_force_solutions(problem)) == 1


def test_all_published_totals_are_matched(problem):
    solution = problem.require_feasible()
    assert problem.check_solution(solution) == []
    # Region yearbook totals.
    assert solution[("A", "X")] + solution[("A", "Y")] == 11
    assert solution[("B", "X")] + solution[("B", "Y")] == 7
    # New base map column totals.
    assert solution[("A", "X")] + solution[("B", "X")] == 6
    assert solution[("A", "Y")] + solution[("B", "Y")] == 12
    # Upper-level parent aggregate covering both old regions.
    assert sum(solution.values()) == 18


def test_suppressed_cell_stays_within_allowed_range(problem):
    solution = problem.require_feasible()
    assert 1 <= solution[("B", "X")] <= 3


def test_every_cell_is_fixed_when_solution_is_unique(problem):
    fixed = problem.fixed_cells()
    assert fixed == examples.EXPECTED_SOLUTION
    ranges = problem.cell_ranges()
    assert all(lower == upper for lower, upper in ranges.values())


def test_cell_ranges_match_brute_force_on_loose_problem():
    vintage = Vintage(
        year=2019,
        effective_on="2019-01-01",
        definitions_version="d1",
        allocations_version="a1",
        regions=(Region("R", "Loose Region", 10),),
        allocations=(
            Allocation("R", "X", (Fraction(0), Fraction(1))),
            Allocation("R", "Y", (Fraction(0), Fraction(1))),
        ),
        tables=(),
    )
    problem = Problem(vintage)
    expected_ranges, expected_solutions = brute_force_ranges(problem)
    assert problem.cell_ranges() == expected_ranges
    assert len(expected_solutions) == 11
    assert problem.fixed_cells() == {}


def test_ranged_and_fixed_cells_coexist():
    vintage = Vintage(
        year=2019,
        effective_on="2019-01-01",
        definitions_version="d1",
        allocations_version="a1",
        regions=(
            Region("R", "Loose Region", 10),
            Region("S", "Tight Region", 4),
        ),
        allocations=(
            Allocation("R", "X", (Fraction(0), Fraction(1))),
            Allocation("R", "Y", (Fraction(0), Fraction(1))),
            Allocation("S", "X", (Fraction(1, 4), Fraction(1, 4))),
            Allocation("S", "Y", (Fraction(3, 4), Fraction(3, 4))),
        ),
        tables=(
            Table(
                table_id="t1",
                totals=(Total.target("X", (3, 5)),),
            ),
        ),
    )
    problem = Problem(vintage)
    expected_ranges, _ = brute_force_ranges(problem)
    assert problem.cell_ranges() == expected_ranges
    # S has exact quarter shares: 1 and 3 are forced.
    assert problem.fixed_cells() == {("S", "X"): 1, ("S", "Y"): 3}
    # R's cells retain genuine ranges.
    assert problem.cell_ranges()[("R", "X")] == (2, 4)


def test_solver_runtime_independent_of_population_magnitude():
    big_total = 1_000_002
    vintage = Vintage(
        year=2020,
        effective_on="2020-01-01",
        definitions_version="d1",
        allocations_version="a1",
        regions=(Region("R", "Big Region", big_total),),
        allocations=(
            Allocation("R", "X", (Fraction(1, 3), Fraction(1, 3))),
            Allocation("R", "Y", (Fraction(2, 3), Fraction(2, 3))),
        ),
        tables=(),
    )
    problem = Problem(vintage)
    solution = problem.require_feasible()
    assert solution[("R", "X")] + solution[("R", "Y")] == big_total
    assert problem.cell_ranges()[("R", "X")] == (
        big_total // 3,
        big_total // 3,
    )


# --------------------------------------------------------------------------
# Independent rounding drift
# --------------------------------------------------------------------------


def test_independent_rounding_is_tidy_but_overcounts_by_one(vintage, problem):
    rounded = naive_independent_rounding(vintage)
    # Every old region still sums exactly to its yearbook total.
    assert rounded[("A", "X")] + rounded[("A", "Y")] == 11
    assert rounded[("B", "X")] + rounded[("B", "Y")] == 7
    drift = rounding_drift(problem, rounded)
    by_name = {entry.name: entry for entry in drift}
    # The same rounding error appears as +1 on X and -1 on Y; region rows
    # and the parent total themselves still look perfectly tidy.
    assert by_name["target total X"].rounded_sum == 7
    assert by_name["target total X"].delta == 1
    assert by_name["target total Y"].rounded_sum == 11
    assert by_name["target total Y"].delta == -1
    assert "parent total G" not in by_name
    assert {entry.name for entry in drift}.isdisjoint(
        {"yearbook region total A", "yearbook region total B"}
    )


def test_constraint_solver_has_no_rounding_drift(problem):
    assert rounding_drift(problem, problem.require_feasible()) == []


# --------------------------------------------------------------------------
# Contradictory tables
# --------------------------------------------------------------------------


def test_conflicting_tables_raise_with_reviewable_evidence():
    broken = examples.build_vintage_with_conflicting_table()
    problem = Problem(broken)
    assert problem.solve() is None
    with pytest.raises(InfeasibleError) as exc_info:
        problem.require_feasible()
    contradiction = exc_info.value.contradiction
    table_ids = set(contradiction.table_ids)
    assert "upper-2018" in table_ids
    assert "upper-2018-addendum" in table_ids
    assert set(contradiction.boundary_versions) == {
        examples.BOUNDARY_V2,
        examples.BOUNDARY_V3,
    }
    pair = next(
        pair
        for pair in contradiction.conflicting_pairs
        if {pair.first.lo, pair.second.lo} == {6, 9}
    )
    assert isinstance(pair, ConflictingTotals)
    assert pair.first.boundary_version != pair.second.boundary_version
    message = str(exc_info.value)
    assert "6" in message and "9" in message
    # The infeasible set is irreducible: removing any member becomes feasible.
    for constraint in contradiction.constraints:
        trial = [
            c for c in problem.constraints if c is not constraint
        ]
        assert problem.feasible(constraints=trial)


def test_explain_contradiction_on_feasible_problem(problem):
    with pytest.raises(ValueError):
        problem.explain_contradiction()


# --------------------------------------------------------------------------
# Merge groups and explicit cell scopes
# --------------------------------------------------------------------------


def test_merge_group_aggregate_covers_real_subdivisions_merged_together():
    vintage = Vintage(
        year=2017,
        effective_on="2017-01-01",
        definitions_version="d1",
        allocations_version="a1",
        regions=(Region("R", "Region", 10),),
        allocations=(
            Allocation("R", "X", (Fraction(0), Fraction(1))),
            Allocation("R", "Y", (Fraction(0), Fraction(1))),
            Allocation("R", "Z", (Fraction(0), Fraction(1))),
        ),
        tables=(
            Table(
                table_id="t1",
                boundary_version="base-v1",
                totals=(
                    Total.group("M", 8, note="X and Y merged into area M"),
                ),
            ),
        ),
        merge_groups={"M": ("X", "Y")},
    )
    problem = Problem(vintage)
    expected_ranges, _ = brute_force_ranges(problem)
    assert problem.cell_ranges() == expected_ranges
    solution = problem.require_feasible()
    assert solution[("R", "X")] + solution[("R", "Y")] == 8


def test_explicit_cell_total_and_parent_region_total(vintage):
    extra = Vintage(
        year=vintage.year,
        effective_on=vintage.effective_on,
        definitions_version=vintage.definitions_version,
        allocations_version=vintage.allocations_version,
        regions=vintage.regions,
        allocations=vintage.allocations,
        tables=(
            Table(
                table_id="t",
                totals=(
                    Total.for_cells(
                        {("A", "X"), ("B", "Y")},
                        9,
                    ),
                ),
            ),
        ),
    )
    problem = Problem(extra)
    solution = problem.require_feasible()
    assert solution[("A", "X")] + solution[("B", "Y")] == 9


# --------------------------------------------------------------------------
# Versioned publications and code reuse
# --------------------------------------------------------------------------


def make_registry():
    registry = CensusRegistry()
    for definition in examples.code_reuse_definitions():
        registry.add_definition(definition)
    return registry


def test_publication_fixes_values_and_keeps_provenance():
    registry = make_registry()
    vintage = examples.build_vintage()
    publication = registry.publish(
        vintage,
        publication_id="rel-2018-01",
        created_at="2018-12-01",
    )
    assert len(publication.fixed_cells) == 4
    assert not publication.ranged_cells
    assert publication.lookup("A", "X").value == 4
    assert publication.included_tables == (
        "county-2018",
        "upper-2018",
    )
    provenance = publication.provenance()
    assert provenance["definitions_version"] == examples.DEFS_V1
    assert provenance["allocations_version"] == examples.ALLOCS_V1
    assert provenance["included_tables"] == (
        "county-2018",
        "upper-2018",
    )
    # Every visible total reconciles exactly.
    assert publication.reconciliation["target total X"] == 6
    assert publication.reconciliation["target total Y"] == 12
    assert publication.reconciliation["parent total G"] == 18


def test_contradictory_addendum_cannot_be_published():
    registry = make_registry()
    broken = examples.build_vintage_with_conflicting_table()
    with pytest.raises(InfeasibleError):
        registry.publish(broken, publication_id="rel-broken")
    assert len(registry) == 0


def test_two_releases_keep_their_own_definitions_and_allocation_versions():
    registry = make_registry()
    first_vintage = examples.build_vintage()
    first = registry.publish(
        first_vintage,
        publication_id="rel-2018-01",
        created_at="2018-12-01",
        include_tables=("county-2018", "upper-2018"),
    )
    # A later round carries new allocation and definition versions plus a
    # new table; the earlier release must remain auditable as originally
    # published.
    second_vintage = Vintage(
        year=2019,
        effective_on="2019-06-01",
        definitions_version="defs-2019-v1",
        allocations_version="allocs-2019-v1",
        regions=first_vintage.regions,
        allocations=first_vintage.allocations,
        tables=first_vintage.tables,
    )
    second = registry.publish(
        second_vintage,
        publication_id="rel-2019-01",
        created_at="2019-12-01",
        supersedes="rel-2018-01",
    )
    assert registry.previous_publication("rel-2019-01") is first
    assert registry.previous_publication("rel-2018-01") is None
    assert [p.publication_id for p in registry] == [
        "rel-2018-01",
        "rel-2019-01",
    ]
    assert registry.publications_for_year(2018) == (first,)
    assert first.vintage.allocations_version == "allocs-2018-v1"
    assert second.vintage.allocations_version == "allocs-2019-v1"
    assert first.vintage.definitions_version == "defs-2018-v1"
    assert second.vintage.definitions_version == "defs-2019-v1"
    assert second.supersedes == "rel-2018-01"


def test_reused_code_resolves_to_the_geography_in_force_on_date():
    registry = make_registry()
    historical = registry.resolve_code("X", "2018-06-01")
    current = registry.resolve_code("X", "2021-03-01")
    assert historical.name == "Oldshire Hundred (historical extent)"
    assert current.name == "Newshire District (reorganised extent)"
    # Boundary date semantics: 2020-01-01 already belongs to the new extent.
    assert registry.name_for_code("X", "2020-01-01") == current.name
    with pytest.raises(LookupError):
        registry.resolve_code("X", "2009-12-31")


def test_overlapping_validity_intervals_are_rejected():
    registry = CensusRegistry()
    registry.add_definition(
        GeographicDefinition(
            code="Z", name="First", valid_from="2010-01-01",
            valid_to="2020-01-01", kind="x", version="v1",
        )
    )
    with pytest.raises(ValueError):
        registry.add_definition(
            GeographicDefinition(
                code="Z", name="Second", valid_from="2019-01-01",
                valid_to=None, kind="x", version="v2",
            )
        )


def test_current_code_name_lookup_uses_pycountry_unchanged():
    registry = make_registry()
    # Existing business path: current codes resolve through pycountry.
    assert registry.name_for_code("DE-ST") == "Sachsen-Anhalt"
    assert registry.name_for_code("DE") == "Germany"
    with pytest.raises(LookupError):
        registry.name_for_code("ZZ-ZZZ")
    # pycountry itself remains the unchanged default API.
    assert pycountry.countries.get(alpha_2="DE").name == "Germany"


# --------------------------------------------------------------------------
# Model validation
# --------------------------------------------------------------------------


def test_invalid_share_and_total_inputs_are_rejected():
    with pytest.raises(ValueError):
        Allocation("R", "X", (Fraction(1, 2), Fraction(1, 4)))
    with pytest.raises(ValueError):
        Allocation("R", "X", (Fraction(-1), Fraction(1)))
    with pytest.raises(ValueError):
        Region("R", "Bad", (5, 3))
    with pytest.raises((TypeError, ValueError)):
        Total.region("R", 1.5)  # type: ignore[arg-type]


def test_unknown_cells_and_groups_are_rejected(vintage):
    bad_total = Table(
        table_id="t", totals=(Total.target("NOWHERE", 1),)
    )
    with pytest.raises(ValueError):
        Problem(vintage, tables=(bad_total,))
    orphan = Vintage(
        year=2000,
        effective_on="2000-01-01",
        definitions_version="d",
        allocations_version="a",
        regions=(Region("R", "Orphan", 3),),
        allocations=(),
        tables=(),
    )
    with pytest.raises(ValueError):
        Problem(orphan)


def test_duplicate_publication_id_is_rejected(vintage):
    registry = make_registry()
    registry.publish(vintage, publication_id="rel-1")
    with pytest.raises(ValueError):
        registry.publish(vintage, publication_id="rel-1")
