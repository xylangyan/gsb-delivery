"""Exact linear programming over the rationals.

A dictionary-form two-phase simplex implemented entirely with
:class:`fractions.Fraction`.  Free (signed) variables are split into
non-negative positive/negative parts, so every simplex variable is
non-negative and the textbook Bland's-rule algorithm applies without
special cases.  Bland's rule guarantees termination even on degenerate
problems.

The solver minimizes a linear objective subject to ``Ax <= b`` and
returns an exact basic optimizer, an unboundedness verdict, or an
infeasibility verdict carrying the contradicting rows.
"""

from fractions import Fraction

INFEASIBLE = "infeasible"
UNBOUNDED = "unbounded"
OPTIMAL = "optimal"


class ExactLP:
    """Minimize ``c . x`` subject to ``Ax <= b``; original vars are free."""

    def __init__(self, num_vars, objective=None, free=None):
        self.num_vars = num_vars
        self.objective = [Fraction(v) for v in (objective or [0] * num_vars)]
        self.free = set(range(num_vars)) if free is None else set(free)
        self.rows = []
        self.rhs = []
        self.tags = []

    def add_constraint(self, coefficients, rhs, tag=None):
        coeff = [Fraction(v) for v in coefficients]
        if len(coeff) != self.num_vars:
            raise ValueError("constraint width does not match variable count")
        self.rows.append(coeff)
        self.rhs.append(Fraction(rhs))
        self.tags.append(tag)

    def solve(self):
        """Return ``(status, solution, info)``."""
        if not self.rows:
            return OPTIMAL, [Fraction(0)] * self.num_vars, None
        dictionary = _Dictionary(self.rows, self.rhs, self.tags,
                                 self.num_vars, self.free, self.objective)
        status = dictionary.phase_one()
        if status == INFEASIBLE:
            return INFEASIBLE, None, dictionary.infeasible_tags()
        dictionary.prepare_phase_two()
        status = dictionary.optimize()
        if status == UNBOUNDED:
            return UNBOUNDED, None, None
        return OPTIMAL, dictionary.solution(), None


class _Dictionary:
    """Simplex dictionary with all variables non-negative.

    Original free variable ``j`` is represented by two non-negative
    variables ``2j`` (positive part) and ``2j + 1`` (negative part).
    Slack and artificial variables follow.
    """

    def __init__(self, rows, rhs, tags, num_vars, free, objective):
        self.num_vars = num_vars
        self.free = set(free)
        self.expanded_width = self._expanded_width()
        self.next_var = self.expanded_width
        self.objective = list(objective)

        self.basic = {}       # row -> basic variable
        self.const = {}       # row -> Fraction
        self.coeffs = {}      # row -> dict nonbasic var -> Fraction
        self.row_tag = {}
        self.nonbasic = set(range(self.expanded_width))
        self.artificial = set()
        self.artificial_rows = []

        for row_index, (coeff, rhs_value) in enumerate(zip(rows, rhs)):
            self.row_tag[row_index] = tags[row_index]
            expanded = self._expand(coeff)
            slack = self._new_var()
            if rhs_value >= 0:
                self.basic[row_index] = slack
                self.const[row_index] = rhs_value
                self.coeffs[row_index] = {
                    var: -value for var, value in expanded.items()
                }
            else:
                artificial = self._new_var()
                self.artificial.add(artificial)
                self.artificial_rows.append(row_index)
                self.nonbasic.add(slack)
                self.basic[row_index] = artificial
                self.const[row_index] = -rhs_value
                row_coeffs = dict(expanded)
                row_coeffs[slack] = Fraction(1)
                self.coeffs[row_index] = row_coeffs

        self.obj_const = Fraction(0)
        self.obj_coeffs = {}

    def _expanded_width(self):
        width = 0
        for j in range(self.num_vars):
            width += 2 if j in self.free else 1
        return width

    def _expanded_index(self, j):
        if j in self.free:
            return 2 * j, 2 * j + 1
        return 2 * j, None

    def _expand(self, coeff):
        expanded = {}
        for j, value in enumerate(coeff):
            if value == 0:
                continue
            positive, negative = self._expanded_index(j)
            expanded[positive] = value
            if negative is not None:
                expanded[negative] = -value
            else:
                expanded[positive] = value
        return expanded

    def _new_var(self):
        var = self.next_var
        self.next_var += 1
        return var

    # -- pivoting -------------------------------------------------------

    def pivot(self, entering, leaving):
        row_coeffs = self.coeffs[leaving]
        pivot_coeff = row_coeffs[entering]
        scale = Fraction(1) / pivot_coeff
        old_basic = self.basic[leaving]
        # entering = -const/pivot + (1/pivot)*old_basic
        #            - sum(other coeff / pivot) * v
        new_const = -self.const[leaving] * scale
        new_coeffs = {
            var: -coeff * scale
            for var, coeff in row_coeffs.items()
            if var != entering
        }
        new_coeffs[old_basic] = scale
        self._update_objective(entering, old_basic, new_const, new_coeffs, scale)
        for row_index in list(self.basic):
            if row_index == leaving:
                continue
            coeff = self.coeffs[row_index].pop(entering, Fraction(0))
            if coeff == 0:
                continue
            self.const[row_index] += coeff * new_const
            target = self.coeffs[row_index]
            for var, value in new_coeffs.items():
                target[var] = target.get(var, Fraction(0)) + coeff * value
                if target[var] == 0:
                    del target[var]
        self.coeffs[leaving] = new_coeffs
        self.const[leaving] = new_const
        self.basic[leaving] = entering
        self.nonbasic.discard(entering)
        self.nonbasic.add(old_basic)

    def _update_objective(self, entering, old_basic, new_const, new_coeffs, scale):
        coeff = self.obj_coeffs.pop(entering, Fraction(0))
        if coeff == 0:
            return
        self.obj_const += coeff * new_const
        for var, value in new_coeffs.items():
            self.obj_coeffs[var] = self.obj_coeffs.get(var, Fraction(0)) + coeff * value
            if self.obj_coeffs[var] == 0:
                del self.obj_coeffs[var]

    def _entering(self):
        for var in sorted(self.nonbasic):
            if self.obj_coeffs.get(var, Fraction(0)) < 0:
                return var
        return None

    def _leaving(self, entering):
        best_ratio = None
        best_row = None
        best_basic = None
        for row_index, basic in self.basic.items():
            coeff = self.coeffs[row_index].get(entering, Fraction(0))
            if coeff >= 0:
                continue
            ratio = self.const[row_index] / (-coeff)
            if best_ratio is None or ratio < best_ratio or (
                ratio == best_ratio and basic < best_basic
            ):
                best_ratio = ratio
                best_row = row_index
                best_basic = basic
        return best_row

    def _pivot_once(self):
        entering = self._entering()
        if entering is None:
            return OPTIMAL
        leaving = self._leaving(entering)
        if leaving is None:
            return UNBOUNDED
        self.pivot(entering, leaving)
        return None

    # -- phase one ------------------------------------------------------

    def phase_one(self):
        if not self.artificial_rows:
            return OPTIMAL
        self.obj_const = Fraction(0)
        self.obj_coeffs = {}
        for row_index in self.artificial_rows:
            self.obj_const += self.const[row_index]
            for var, coeff in self.coeffs[row_index].items():
                self.obj_coeffs[var] = self.obj_coeffs.get(var, Fraction(0)) + coeff
                if self.obj_coeffs[var] == 0:
                    del self.obj_coeffs[var]
        while True:
            result = self._pivot_once()
            if result is not None:
                break
        if self.obj_const != 0:
            return INFEASIBLE
        return OPTIMAL

    def prepare_phase_two(self):
        for row_index in list(self.artificial_rows):
            if self.basic.get(row_index) not in self.artificial:
                continue
            replacement = None
            for var in sorted(self.coeffs[row_index]):
                if var in self.artificial:
                    continue
                if self.coeffs[row_index][var] != 0:
                    replacement = var
                    break
            if replacement is None:
                self._drop_row(row_index)
            else:
                self.pivot(replacement, row_index)
        for var in self.artificial:
            self.nonbasic.discard(var)
        for row_index in list(self.basic):
            self.coeffs[row_index] = {
                var: coeff for var, coeff in self.coeffs[row_index].items()
                if var not in self.artificial
            }
        self.artificial.clear()
        self.artificial_rows = []

    def _drop_row(self, row_index):
        basic = self.basic.pop(row_index)
        self.nonbasic.discard(basic)
        del self.const[row_index]
        del self.coeffs[row_index]
        del self.row_tag[row_index]

    # -- phase two ------------------------------------------------------

    def optimize(self):
        self.obj_const = Fraction(0)
        self.obj_coeffs = {}
        for j, coeff in enumerate(self.objective):
            if coeff == 0:
                continue
            positive, negative = self._expanded_index(j)
            self.obj_coeffs[positive] = coeff
            if negative is not None:
                self.obj_coeffs[negative] = -coeff
        for row_index, basic in list(self.basic.items()):
            original = self._original_var(basic)
            if original is None:
                continue
            coeff = self.obj_coeffs.pop(basic, Fraction(0))
            if coeff == 0:
                continue
            self.obj_const += coeff * self.const[row_index]
            for var, value in self.coeffs[row_index].items():
                self.obj_coeffs[var] = self.obj_coeffs.get(var, Fraction(0)) + coeff * value
                if self.obj_coeffs[var] == 0:
                    del self.obj_coeffs[var]
        while True:
            result = self._pivot_once()
            if result is not None:
                return result

    def _original_var(self, var):
        if var >= self.expanded_width:
            return None
        if var in self.free or var // 2 in self.free:
            return var // 2
        return var

    # -- results --------------------------------------------------------

    def solution(self):
        expanded = [Fraction(0)] * self.expanded_width
        for row_index, basic in self.basic.items():
            if basic < self.expanded_width:
                expanded[basic] = self.const[row_index]
        values = []
        for j in range(self.num_vars):
            positive, negative = self._expanded_index(j)
            if negative is None:
                values.append(expanded[positive])
            else:
                values.append(expanded[positive] - expanded[negative])
        return values

    def infeasible_tags(self):
        return [
            self.row_tag[row_index]
            for row_index in self.artificial_rows
            if self.const[row_index] != 0
        ]
