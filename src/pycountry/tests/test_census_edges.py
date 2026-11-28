from fractions import Fraction

import pytest

from pycountry.census import (
    Allocation,
    CensusRegistry,
    DriftEntry,
    InfeasibleError,
    Problem,
    Publication,
    PublishedCell,
    Region,
    Table,
    Total,
    Vintage,
    naive_independent_rounding,
    rounding_drift,
)
from pycountry.census.model import as_fraction
from pycountry.census import examples


def make_simple_vintage(**overrides):
    defaults = dict(
        year=2018,
        effective_on="2018-01-01",
        definitions_version="d1",
        allocations_version="a1",
        regions=(Region("R", "Region", 10),),
        allocations=(
            Allocation("R", "X", (Fraction(0), Fraction(1))),
            Allocation("R", "Y", (Fraction(0), Fraction(1))),
        ),
        tables=(),
    )
    defaults.update(overrides)
    return Vintage(**defaults)


def make_definition(code, name, valid_from, valid_to):
    from pycountry.census import GeographicDefinition

    return GeographicDefinition(
        code=code,
        name=name,
        valid_from=valid_from,
        valid_to=valid_to,
        kind="region",
        version="d1",
    )


# --------------------------------------------------------------------------
# Model validation helpers
# --------------------------------------------------------------------------


def test_as_fraction_handles_all_supported_inputs():
    assert as_fraction(Fraction(1, 3)) == Fraction(1, 3)
    assert as_fraction(2) == Fraction(2)
    assert as_fraction(0.5) == Fraction(1, 2)
    assert as_fraction("1/4") == Fraction(1, 4)


def test_region_suppressed_total_round_trips_as_range():
    region = Region("R", "Suppressed", (3, 5))
    assert region.total_range == (3, 5)
    assert Region("E", "Exact", 4).total_range == (4, 4)


def test_region_rejects_bad_totals():
    with pytest.raises(ValueError):
        Region("R", "Negative", -1)
    with pytest.raises(ValueError):
        Region("R", "Bad range", (5, 4))
    with pytest.raises(ValueError):
        Region("R", "Non-int bounds", (1.0, 2.0))
    with pytest.raises(TypeError):
        Region("R", "Wrong type", "10")


def test_total_normalization_rejects_bad_inputs():
    with pytest.raises(ValueError):
        Total.region("R", -1)
    with pytest.raises(ValueError):
        Total.region("R", (2, 1))
    with pytest.raises(ValueError):
        Total.region("R", (1.5, 2))
    with pytest.raises(TypeError):
        Total.region("R", 1.5)
    with pytest.raises(ValueError):
        Total.for_cells(set(), 1)


def test_allocation_rejects_share_above_one():
    with pytest.raises(ValueError):
        Allocation("R", "X", (Fraction(1), Fraction(2)))


def test_vintage_helpers_keep_versions_stable():
    vintage = examples.build_vintage()
    assert ("A", "X") in vintage.cells
    replacement = Table(
        table_id="only",
        totals=(Total.target("X", 6),),
    )
    updated = vintage.with_tables(replacement)
    assert updated.tables == (replacement,)
    assert updated.allocations_version == vintage.allocations_version
    reversioned = vintage.with_versions(allocations_version="a2")
    assert reversioned.allocations_version == "a2"
    assert reversioned.definitions_version == vintage.definitions_version
    # merge_groups are defensively copied as tuples.
    grouped = make_simple_vintage(merge_groups={"M": ["X"]})
    assert grouped.merge_groups == {"M": ("X",)}


# --------------------------------------------------------------------------
# Solver edge paths
# --------------------------------------------------------------------------


def test_suppressed_yearbook_region_total():
    vintage = make_simple_vintage(
        regions=(Region("R", "Suppressed", (8, 10)),),
    )
    problem = Problem(vintage)
    solution = problem.require_feasible()
    assert 8 <= sum(solution.values()) <= 10


def test_solve_extra_bounds_validation():
    problem = Problem(make_simple_vintage())
    with pytest.raises(KeyError):
        problem.solve(extra_bounds={("R", "ZZ"): (1, 2)})
    # Empty intersection with the share-derived domain is infeasible.
    assert problem.solve(extra_bounds={("R", "X"): (11, 12)}) is None
    # A narrower but satisfiable bound still yields a valid row total.
    solution = problem.solve(extra_bounds={("R", "X"): (9, 10)})
    assert solution is not None and solution[("R", "X")] in (9, 10)


def test_propagation_failure_returns_empty_domains():
    vintage = make_simple_vintage(
        tables=(
            Table(table_id="t", totals=(Total.target("X", 11),)),
        ),
    )
    problem = Problem(vintage)
    assert problem.propagated_domains() == {}
    with pytest.raises(InfeasibleError):
        problem.cell_ranges()


def test_check_solution_reports_domain_and_type_violations():
    problem = Problem(make_simple_vintage())
    violations = problem.check_solution(
        {("R", "X"): -1, ("R", "Y"): 11}
    )
    assert any("non-negative" in message for message in violations)
    assert any(
        "outside share-derived domain" in message
        for message in violations
    )


def test_unknown_parent_and_region_scopes_are_rejected():
    vintage = make_simple_vintage(
        tables=(Table(table_id="t", totals=(Total.parent("GHOST", 1),)),),
    )
    with pytest.raises(ValueError, match="unknown parent"):
        Problem(vintage)
    vintage = make_simple_vintage(
        tables=(Table(table_id="t", totals=(Total.region("GHOST", 1),)),),
    )
    with pytest.raises(ValueError, match="does not cover"):
        Problem(vintage)


def test_explicit_total_referencing_unknown_cell_is_rejected():
    vintage = make_simple_vintage(
        tables=(
            Table(
                table_id="t",
                totals=(Total.for_cells({("R", "ZZ")}, 1),),
            ),
        ),
    )
    with pytest.raises(ValueError, match="unknown cells"):
        Problem(vintage)


def test_ranged_total_appears_in_contradiction_text():
    vintage = make_simple_vintage(
        tables=(
            Table(
                table_id="t",
                boundary_version="b1",
                totals=(Total.target("X", (11, 12)),),
            ),
        ),
    )
    problem = Problem(vintage)
    contradiction = problem.explain_contradiction()
    rendered = contradiction.describe()
    assert "in [11, 12]" in rendered
    assert "b1" in rendered


def test_jointly_infeasible_without_any_pairwise_conflict():
    # Each pair of constraints is feasible; only all three together break.
    vintage = make_simple_vintage(
        tables=(
            Table(
                table_id="t",
                totals=(
                    Total.target("X", (0, 4)),
                    Total.target("Y", (0, 4)),
                ),
            ),
        ),
    )
    problem = Problem(vintage)
    assert problem.solve() is None
    contradiction = problem.explain_contradiction()
    assert contradiction.conflicting_pairs == ()
    assert "Directly conflicting original totals:" not in (
        contradiction.describe()
    )


def test_propagation_detects_clashing_exact_cell_totals():
    vintage = make_simple_vintage(
        tables=(
            Table(
                table_id="t",
                totals=(
                    Total.cell("R", "X", 2),
                    Total.cell("R", "X", 5),
                ),
            ),
        ),
    )
    problem = Problem(vintage)
    assert problem.solve() is None


def test_search_backtracks_when_bounds_propagation_alone_passes():
    # Pair-sum constraints a+b=1, b+c=1, a+c=1 admit no integer solution,
    # but bounds propagation leaves every domain non-empty, so the solver
    # must branch and exhaust both subtrees before declaring failure.
    vintage = Vintage(
        year=2018,
        effective_on="2018-01-01",
        definitions_version="d1",
        allocations_version="a1",
        regions=(Region("R", "R", 2),),
        allocations=(
            Allocation("R", "X", (Fraction(0), Fraction(1))),
            Allocation("R", "Y", (Fraction(0), Fraction(1))),
            Allocation("R", "Z", (Fraction(0), Fraction(1))),
        ),
        tables=(
            Table(
                table_id="t",
                totals=(
                    Total.for_cells({("R", "X"), ("R", "Y")}, 1),
                    Total.for_cells({("R", "Y"), ("R", "Z")}, 1),
                    Total.for_cells({("R", "X"), ("R", "Z")}, 1),
                ),
            ),
        ),
    )
    problem = Problem(vintage)
    assert problem.propagated_domains()  # non-empty: propagation passes
    assert problem.solve() is None
    with pytest.raises(InfeasibleError):
        problem.require_feasible()


# --------------------------------------------------------------------------
# Diagnostics edge paths
# --------------------------------------------------------------------------


def test_drift_entry_zero_delta_and_default_solution_argument():
    entry = DriftEntry(
        name="x",
        source="s",
        published_bounds=(5, 5),
        rounded_sum=5,
    )
    assert entry.delta == 0
    # Defaults to computing the naive rounded map itself.
    problem = Problem(examples.build_vintage())
    drift = rounding_drift(problem)
    assert drift and all(isinstance(item, DriftEntry) for item in drift)


def test_naive_rounding_needs_exact_region_total():
    vintage = make_simple_vintage(
        regions=(Region("R", "Suppressed", (8, 10)),),
    )
    with pytest.raises(ValueError, match="suppressed total"):
        naive_independent_rounding(vintage)


# --------------------------------------------------------------------------
# Registry edge paths
# --------------------------------------------------------------------------


def test_registry_publishes_ranged_cells_and_supports_lookups():
    registry = CensusRegistry()
    publication = registry.publish(
        make_simple_vintage(),
        publication_id="rel-loose",
        created_at="2018-12-01",
    )
    assert isinstance(publication, Publication)
    assert not publication.fixed_cells
    ranged = publication.ranged_cells
    assert len(ranged) == 2
    assert all(isinstance(cell, PublishedCell) for cell in ranged)
    assert publication.lookup("R", "X").cell == ("R", "X")
    with pytest.raises(KeyError):
        publication.lookup("R", "ZZ")
    assert registry.get_publication("rel-loose") is publication
    with pytest.raises(KeyError):
        registry.get_publication("missing")
    with pytest.raises(KeyError):
        registry.previous_publication("missing")


def test_selecting_unknown_table_is_rejected():
    registry = CensusRegistry()
    with pytest.raises(KeyError):
        registry.publish(
            make_simple_vintage(),
            publication_id="rel",
            include_tables=("nope",),
        )


def test_add_definition_accepts_distinct_codes_and_reuses_code():
    registry = CensusRegistry()
    registry.add_definition(examples.code_reuse_definitions()[0])
    registry.add_definition(
        make_definition(
            code="Q",
            name="Elsewhere",
            valid_from="2010-01-01",
            valid_to=None,
        )
    )
    assert registry.resolve_code("Q", "2015-01-01").name == "Elsewhere"
