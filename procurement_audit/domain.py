"""允许业务域：数据组认可的、现实中可能出现的条件取值组合。

迁移是否安全只取决于“会命中哪些采购单”，而域内不可能出现的取值组合
与采购单集合无关，应当排除。两类约束：

* ``allowed_assignments``：显式列出允许的真值组合（业务域）；
* ``fixed``：某条件在域内恒真/恒假（例如限制到 C 恒真的子集）。

若某条件在域内取值无法确定（既不在 fixed 中，组合又没有覆盖），
求值路径会把它保留为 UNKNOWN，对应片段标记“待核”。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product


@dataclass
class Domain:
    variables: tuple[str, ...]
    allowed_assignments: tuple[dict[str, bool], ...] = ()
    fixed: dict[str, bool] = field(default_factory=dict)

    @classmethod
    def unrestricted(cls, variables: tuple[str, ...]) -> "Domain":
        """不做任何限制：所有真值组合都在域内。"""
        combos = tuple(
            dict(zip(variables, values))
            for values in product((False, True), repeat=len(variables))
        )
        return cls(variables=tuple(variables), allowed_assignments=combos)

    @classmethod
    def from_allowed(cls, variables: tuple[str, ...], rows) -> "Domain":
        return cls(variables=tuple(variables), allowed_assignments=tuple(rows))

    def restricted(self, **fixed_values: bool) -> "Domain":
        """在当前域上再叠加恒真/恒假限制（例如 C 恒真）。"""
        merged_fixed = {**self.fixed, **fixed_values}
        rows = tuple(
            row
            for row in self.allowed_assignments
            if all(row.get(name) == value for name, value in fixed_values.items())
        )
        return Domain(self.variables, rows, merged_fixed)

    def assignments(self) -> tuple[dict[str, bool], ...]:
        if self.allowed_assignments:
            return self.allowed_assignments
        return Domain.unrestricted(self.variables).allowed_assignments

    def is_constant_true(self, name: str) -> bool:
        return self.fixed.get(name) is True or all(
            row.get(name) for row in self.assignments()
        )

    def is_constant_false(self, name: str) -> bool:
        return self.fixed.get(name) is False or (
            bool(self.assignments())
            and all(not row.get(name) for row in self.assignments())
        )
