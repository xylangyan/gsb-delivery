from fractions import Fraction

import pytest

from mimesis import Generic
from mimesis.exceptions import QuotaConflictError
from mimesis.providers import Allocation
from mimesis.providers.allocation import Order


def minimal_spec():
    """The minimal two-order, two-site drill from the specification."""
    return {
        "orders": [
            {
                "id": "A",
                "supplier": "S1",
                "contract_group": "G1",
                "options": {"X": 3, "Y": 1},
            },
            {
                "id": "B",
                "supplier": "S2",
                "contract_group": "G2",
                "options": {"X": 4, "Y": 1},
            },
        ],
        "quotas": {
            "site": {"X": 1, "Y": 1},
            "supplier": {"S1": 1, "S2": 1},
            "contract_group": {"G1": 1, "G2": 1},
        },
    }


def conflicting_spec():
    """Each site target fits its candidates, yet no complete batch exists."""
    return {
        "orders": [
            {"id": "o1", "contract_group": "G1", "options": {"X": 1}},
            {"id": "o2", "contract_group": "G2", "options": {"X": 1}},
            {"id": "o3", "contract_group": "G3", "options": {"X": 2, "Y": 1, "Z": 1}},
        ],
        "quotas": {
            "site": {"X": 1, "Y": 1, "Z": 1},
            "contract_group": {"G1": 1, "G2": 1, "G3": 1},
        },
    }


@pytest.fixture
def allocation():
    return Allocation(seed=0xFFF)


class TestAllocation:
    def test_minimal_example_probabilities(self, allocation):
        plan = allocation.plan(**minimal_spec())

        assert plan.total_weight == 7
        assert plan.outcome_count == 2
        assert plan.probability({"A": "X", "B": "Y"}) == Fraction(3, 7)
        assert plan.probability({"A": "Y", "B": "X"}) == Fraction(4, 7)

        outcomes = plan.outcomes()
        by_assignment = {
            tuple(sorted(outcome.assignment.items())): outcome for outcome in outcomes
        }
        assert by_assignment[(("A", "X"), ("B", "Y"))].probability == Fraction(3, 7)
        assert by_assignment[(("A", "Y"), ("B", "X"))].probability == Fraction(4, 7)
        assert sum(outcome.probability for outcome in outcomes) == 1

    def test_sampling_matches_product_of_weights(self):
        # A naive "pick A first with 3/4" strategy would yield 3/4, not 3/7.
        hits = 0
        trials = 4000
        for seed in range(trials):
            plan = Allocation(seed=seed).plan(**minimal_spec())
            if plan.assignment == {"A": "X", "B": "Y"}:
                hits += 1
        frequency = hits / trials
        assert abs(frequency - 3 / 7) < 0.05
        assert abs(frequency - 0.75) > 0.1

    def test_deterministic_resume(self, allocation):
        plan = allocation.plan(**minimal_spec())
        reopened = Allocation(seed=0xFFF).plan(**minimal_spec())

        assert reopened.assignment == plan.assignment
        assert reopened.rows(0, 1) == plan.rows(0, 1)
        assert reopened.rows(1, 2) == plan.rows(1, 2)

    def test_page_order_does_not_change_assignment(self, allocation):
        plan = allocation.plan(**minimal_spec())
        tail_first = plan.rows(1, 2)
        head_after = plan.rows(0, 1)

        other = Allocation(seed=0xFFF).plan(**minimal_spec())
        head_first = other.rows(0, 1)
        tail_after = other.rows(1, 2)

        assert head_after == head_first
        assert tail_first == tail_after
        assert plan.rows() == head_first + tail_after

    def test_plan_is_idempotent_for_same_provider(self, allocation):
        first = allocation.plan(**minimal_spec())
        second = allocation.plan(**minimal_spec())
        assert first.assignment == second.assignment

    def test_rows_carry_provenance(self, allocation):
        plan = allocation.plan(**minimal_spec())
        rows = plan.rows()
        assert len(plan) == 2
        assert list(iter(plan)) == rows
        for row in rows:
            assert row["order"] in {"A", "B"}
            assert row["site"] in {"X", "Y"}
            assert row["supplier"] in {"S1", "S2"}
            assert row["contract_group"] in {"G1", "G2"}
            assert isinstance(row["weight"], int) and row["weight"] > 0

        explained = plan.explain()
        assert explained.assignment == plan.assignment
        assert explained.probability == plan.probability(plan.assignment)
        assert [entry.order for entry in explained.trace] == ["A", "B"]
        product = 1
        for entry in explained.trace:
            product *= entry.weight
        assert explained.weight == product

    def test_infeasible_quotas_raise_verifiable_conflict(self, allocation):
        spec = conflicting_spec()
        with pytest.raises(QuotaConflictError) as exc_info:
            allocation.plan(**spec)

        conflicts = exc_info.value.conflicts
        assert len(conflicts) == 1
        conflict = conflicts[0]
        assert conflict.kind == "capacity"
        assert set(conflict.orders) == {"o1", "o2"}
        assert conflict.options == ("X",)
        assert conflict.required == 2
        assert conflict.available == 1
        assert conflict.verify(spec["orders"], spec["quotas"])
        assert "o1" in str(exc_info.value)

    def test_attribute_quota_mismatch(self, allocation):
        spec = minimal_spec()
        spec["quotas"]["supplier"] = {"S1": 2}
        with pytest.raises(QuotaConflictError) as exc_info:
            allocation.plan(**spec)
        conflict = exc_info.value.conflicts[0]
        assert conflict.kind == "attribute"
        assert conflict.dimension == "supplier"
        assert conflict.declared == {"S1": 2}
        assert conflict.actual == {"S1": 1, "S2": 1}
        assert conflict.verify(spec["orders"], spec["quotas"])

    def test_total_quota_mismatch(self, allocation):
        spec = minimal_spec()
        spec["quotas"]["site"] = {"X": 1, "Y": 2}
        with pytest.raises(QuotaConflictError) as exc_info:
            allocation.plan(**spec)
        conflict = exc_info.value.conflicts[0]
        assert conflict.kind == "total"
        assert conflict.required == 3
        assert conflict.available == 2
        assert conflict.verify(spec["orders"], spec["quotas"])

    def test_undeclared_option_quotas_fall_back_to_weights(self, allocation):
        plan = allocation.plan(
            orders=[{"id": "A", "options": {"X": 3, "Y": 1}}],
        )
        outcomes = plan.outcomes()
        assert len(outcomes) == 2
        probabilities = {
            outcome.assignment["A"]: outcome.probability for outcome in outcomes
        }
        assert probabilities == {"X": Fraction(3, 4), "Y": Fraction(1, 4)}

    def test_outcomes_limit(self, allocation):
        plan = allocation.plan(**minimal_spec())
        with pytest.raises(ValueError):
            plan.outcomes(limit=1)
        assert len(plan.outcomes(limit=None)) == 2

    def test_probability_of_infeasible_assignment_is_zero(self, allocation):
        plan = allocation.plan(**minimal_spec())
        assert plan.probability({"A": "X", "B": "X"}) == 0

    def test_probability_validates_assignment(self, allocation):
        plan = allocation.plan(**minimal_spec())
        with pytest.raises(ValueError):
            plan.probability({"A": "X", "C": "Y"})
        with pytest.raises(ValueError):
            plan.probability({"A": "X"})
        with pytest.raises(ValueError):
            plan.probability({"A": "Z", "B": "Y"})

    def test_order_objects(self, allocation):
        plan = allocation.plan(
            orders=[
                Order(id="A", options={"X": 3, "Y": 1}, attributes={"supplier": "S1"}),
                Order(id="B", options={"X": 4, "Y": 1}, attributes={"supplier": "S2"}),
            ],
            quotas={"site": {"X": 1, "Y": 1}, "supplier": {"S1": 1, "S2": 1}},
        )
        assert plan.outcome_count == 2
        assert plan.probability({"A": "X", "B": "Y"}) == Fraction(3, 7)

    def test_custom_option_dimension(self, allocation):
        plan = allocation.plan(
            orders=[{"id": "A", "options": {"X": 1, "Y": 2}}],
            quotas={"warehouse": {"Y": 1}},
            option_dimension="warehouse",
        )
        assert plan.assignment == {"A": "Y"}
        assert plan.rows()[0]["warehouse"] == "Y"

    @pytest.mark.parametrize(
        "orders, quotas, error",
        [
            ([{"id": "A", "options": {"X": 0}}], None, ValueError),
            ([{"id": "A", "options": {"X": True}}], None, ValueError),
            ([{"id": "A", "options": {}}], None, ValueError),
            (
                [{"id": "A", "options": {"X": 1}}, {"id": "A", "options": {"X": 1}}],
                None,
                ValueError,
            ),
            ([{"id": "A", "options": {"X": 1}}], {"site": {"X": -1}}, ValueError),
            ([{"id": "A", "options": {"Z": 1}}], {"site": {"X": 1}}, ValueError),
            ([{"options": {"X": 1}}], None, ValueError),
            ([1], None, TypeError),
            ([{"id": "A", "options": ["X"]}], None, TypeError),
        ],
    )
    def test_invalid_input(self, allocation, orders, quotas, error):
        with pytest.raises(error):
            allocation.plan(orders=orders, quotas=quotas)

    def test_unseeded_plan_is_internally_consistent(self):
        plan = Allocation().plan(**minimal_spec())
        assert plan.rows(1, 2) == plan.rows(1, 2)
        assert plan.rows() == plan.rows(0, 1) + plan.rows(1, 2)

    def test_generic_exposes_allocation(self):
        generic = Generic(seed=0xFFF)
        plan = generic.allocation.plan(**minimal_spec())
        assert plan.outcome_count == 2
        # Other fields without declared quotas keep working as usual.
        assert generic.person.username() is not None

    def test_other_providers_are_not_disturbed(self):
        reference = Generic(seed=5)
        expected = [reference.person.username() for _ in range(3)]
        generic = Generic(seed=5)
        generic.allocation.plan(**minimal_spec())
        assert [generic.person.username() for _ in range(3)] == expected

    def test_empty_batch(self, allocation):
        plan = allocation.plan(orders=[], quotas={"site": {}})
        assert plan.assignment == {}
        assert plan.rows() == []
        assert plan.outcome_count == 1
        assert len(plan.outcomes()) == 1
