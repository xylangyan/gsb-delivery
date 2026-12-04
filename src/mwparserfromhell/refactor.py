"""Approval-driven refactoring of deprecated hand-written wiki template params.

The refactor is governed entirely by an *approval table*.  Two kinds of
approvals exist per template name:

* ``delete``: a specific parameter *occurrence* (zero-based parameter index in
  the original template) may be removed entirely.
* ``explicitize``: a specific *keyless* (implicit) occurrence may be given an
  explicit numeric key.

Nothing else is ever touched: unapproved occurrences keep their exact text,
and a keyless parameter is never made explicit without an approval, even when
removing an earlier parameter would silently renumber it.

MediaWiki (and :mod:`mwparserfromhell`) resolve a key to the *last* parameter
carrying that name.  Deleting an implicit parameter renumbers the keyless
parameters that follow it, so whether a still-required field keeps being
supplied by the same original occurrence can only be decided by re-parsing the
edited wikitext.  Every delivered field is therefore verified with a real
``mwparserfromhell`` parse rather than compared by value, since a different
occurrence may happen to hold an identical value.

A required field whose original provider is itself approved for deletion can
never be preserved without swapping to another occurrence, which the rules
forbid; such a field is reported as an affected field and the template is left
untouched.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

import mwparserfromhell
from mwparserfromhell.nodes import Template
from mwparserfromhell.nodes.extras import Parameter

__all__ = [
    "Approval",
    "ApprovalTable",
    "FieldStatus",
    "RefactorEngine",
    "RefactorReport",
    "RequiredField",
    "TemplateReport",
]


class FieldStatus(Enum):
    """Outcome of refactoring a single template."""

    OK = "ok"
    INFEASIBLE = "infeasible"
    VERIFICATION_FAILED = "verification_failed"


@dataclass(frozen=True)
class Approval:
    """One approved action for a parameter occurrence of a template.

    ``kind`` is either ``"delete"`` or ``"explicitize"``.  ``occurrence`` is
    the zero-based parameter index within the *original* template, counting
    every parameter (keyed and keyless) in source order.  ``explicit_key`` is
    required for an ``explicitize`` approval and gives the numeric key that the
    originally keyless occurrence is allowed to receive.
    """

    template: str
    kind: str
    occurrence: int
    explicit_key: Optional[str] = None

    def __post_init__(self) -> None:
        if self.kind not in ("delete", "explicitize"):
            raise ValueError(f"unknown approval kind: {self.kind!r}")
        if self.kind == "explicitize" and self.explicit_key is None:
            raise ValueError("explicitize approval requires an explicit_key")
        if self.kind == "delete" and self.explicit_key is not None:
            raise ValueError("delete approval must not carry an explicit_key")
        if self.occurrence < 0:
            raise ValueError("occurrence must be non-negative")


@dataclass(frozen=True)
class RequiredField:
    """A field that must remain defined after refactoring.

    ``key`` is the parameter name requested via ``Template.get`` (a numeric
    key as a string for implicit parameters).
    """

    template: str
    key: str


@dataclass(frozen=True)
class _Plan:
    explicitize: tuple[tuple[int, str], ...]


@dataclass
class TemplateReport:
    """Result for one governed template occurrence on a page.

    ``page_index`` is the template's position among every template on the page
    (including non-governed and nested templates); it is distinct from the
    in-template parameter ``occurrence`` used by :class:`Approval`.
    """

    name: str
    page_index: int
    status: FieldStatus
    original_wikitext: str
    final_wikitext: Optional[str]
    required: list[tuple[str, str, int]] = field(default_factory=list)
    affected_fields: list[str] = field(default_factory=list)
    deleted_occurrences: tuple[int, ...] = ()
    explicitized: tuple[tuple[int, str], ...] = ()
    reason: Optional[str] = None


@dataclass
class RefactorReport:
    """Aggregate result of refactoring a page."""

    page: str
    templates: list[TemplateReport]

    @property
    def ok(self) -> bool:
        return all(t.status is FieldStatus.OK for t in self.templates)

    @property
    def failed(self) -> list[TemplateReport]:
        return [t for t in self.templates if t.status is not FieldStatus.OK]


class ApprovalTable:
    """Immutable lookup of approvals plus the fields that must stay defined."""

    def __init__(
        self,
        approvals: list[Approval],
        required: Optional[list[RequiredField]] = None,
    ) -> None:
        self._delete: dict[str, dict[int, int]] = {}
        self._explicit: dict[str, dict[int, tuple[str, int]]] = {}
        for order, approval in enumerate(approvals):
            name = approval.template.strip()
            if approval.kind == "delete":
                bucket = self._delete.setdefault(name, {})
                if approval.occurrence in bucket:
                    raise ValueError(
                        f"duplicate delete approval for {name} occurrence "
                        f"{approval.occurrence}"
                    )
                bucket[approval.occurrence] = order
            else:
                bucket = self._explicit.setdefault(name, {})
                if approval.occurrence in bucket:
                    raise ValueError(
                        f"duplicate explicitize approval for {name} occurrence "
                        f"{approval.occurrence}"
                    )
                bucket[approval.occurrence] = (
                    approval.explicit_key.strip(),
                    order,
                )
        for name in self._delete:
            overlap = set(self._delete.get(name, {})) & set(
                self._explicit.get(name, {})
            )
            if overlap:
                raise ValueError(
                    f"occurrence(s) {sorted(overlap)} of {name} cannot be both "
                    "deleted and explicitized"
                )
        self._required: dict[str, list[str]] = {}
        for item in required or []:
            self._required.setdefault(item.template.strip(), []).append(
                item.key.strip()
            )

    def deletion_occurrences(self, template: str) -> dict[int, int]:
        return dict(self._delete.get(template, {}))

    def explicitize_occurrences(self, template: str) -> dict[int, tuple[str, int]]:
        return dict(self._explicit.get(template, {}))

    def required_keys(self, template: str) -> list[str]:
        return list(self._required.get(template, []))


class RefactorEngine:
    """Compute and apply the minimal compliant refactor for each template."""

    def __init__(self, table: ApprovalTable) -> None:
        self._table = table

    @staticmethod
    def _index_by_identity(seq: list[Parameter], target: Parameter) -> int:
        """Return *target*'s position using object identity.

        :class:`.Parameter` inherits value-based equality from
        :class:`.StringMixIn`, so ``list.index`` can return a different
        parameter that merely renders identically; occurrence tracking must
        rely on identity to avoid swapping in a same-valued occurrence.
        """
        for position, item in enumerate(seq):
            if item is target:
                return position
        raise ValueError("parameter is not part of the template")

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def refactor_page(self, wikitext: str) -> RefactorReport:
        """Refactor every governed template occurrence in *wikitext*.

        Templates without any approvals are left untouched, so ordinary viewing
        and the existing input rules keep working.  After editing, the page is
        re-parsed from scratch with :mod:`mwparserfromhell` so every delivered
        required field is read back from real wikitext.
        """
        code = mwparserfromhell.parse(wikitext)
        templates = code.filter_templates(recursive=True)
        reports: list[TemplateReport] = []
        for page_index, template in enumerate(templates):
            name = str(template.name).strip()
            if not self._is_governed(name):
                continue
            reports.append(self._refactor_template(name, page_index, template))

        edited_page = str(code)
        # Re-parsing the whole page proves it still round-trips through the
        # real parser; per-template fields are then verified independently so
        # deletions of nested templates cannot shift the alignment.
        mwparserfromhell.parse(edited_page)
        self._verify(reports)
        return RefactorReport(page=edited_page, templates=reports)

    # ------------------------------------------------------------------ #
    # Core planning
    # ------------------------------------------------------------------ #
    def _refactor_template(
        self, name: str, page_index: int, template: Template
    ) -> TemplateReport:
        original = str(template)
        params = list(template.params)
        deletions = self._table.deletion_occurrences(name)
        explicit = self._table.explicitize_occurrences(name)
        required = self._table.required_keys(name)

        for index in tuple(deletions) + tuple(explicit):
            if index >= len(params):
                return self._infeasible(
                    name, page_index, original, required,
                    f"approval references occurrence {index}, but {name} only "
                    f"has {len(params)} parameter(s)",
                )
        for index in explicit:
            if params[index].showkey:
                return self._infeasible(
                    name, page_index, original, required,
                    f"occurrence {index} of {name} already carries an explicit "
                    "key; explicitize approval cannot apply",
                )

        baseline = self._baseline_origins(template, required)
        unprovidable = [
            key for key in required if baseline.get(key) is None
        ]
        deleted_providers = [
            key for key in required
            if baseline.get(key) is not None and baseline[key] in deletions
        ]
        if unprovidable or deleted_providers:
            affected = sorted(set(unprovidable + deleted_providers))
            return self._infeasible(
                name, page_index, original, affected,
                "required field(s) cannot stay on their original occurrence "
                "after the approved deletions",
            )

        plan = self._choose_plan(params, set(deletions), explicit, baseline, required)
        if plan is None:
            return self._infeasible(
                name, page_index, original, list(required),
                "no set of approved explicit keys keeps every required field on "
                "its original occurrence",
            )

        self._apply_plan(template, params, set(deletions), plan)
        return TemplateReport(
            name=name,
            page_index=page_index,
            status=FieldStatus.OK,
            original_wikitext=original,
            final_wikitext=str(template),
            deleted_occurrences=tuple(sorted(deletions)),
            explicitized=plan.explicitize,
        )

    def _baseline_origins(
        self, template: Template, required: list[str]
    ) -> dict[str, Optional[int]]:
        """Original occurrence currently hit by each required key.

        Uses the live template so MediaWiki's last-wins rule decides the hit,
        not a value comparison.
        """
        origins: dict[str, Optional[int]] = {}
        for key in required:
            if not template.has(key):
                origins[key] = None
                continue
            hit = template.get(key)
            origins[key] = self._index_by_identity(template.params, hit)
        return origins

    def _choose_plan(
        self,
        params: list[Parameter],
        deletions: set[int],
        explicit: dict[int, tuple[str, int]],
        baseline: dict[str, Optional[int]],
        required: list[str],
    ) -> Optional[_Plan]:
        """Pick the fewest approved explicit keys that preserve every field.

        Every approved deletion is applied.  Enumerating subsets of the
        explicitize approvals is cheap for hand-written templates, and lets us
        minimize added explicit keys and break ties by approval table order.
        """
        candidates = sorted(explicit.items())
        best: Optional[_Plan] = None
        best_score = None
        for mask in range(1 << len(candidates)):
            chosen: dict[int, str] = {}
            order: list[int] = []
            for bit, (index, (key, order_index)) in enumerate(candidates):
                if (mask >> bit) & 1:
                    chosen[index] = key
                    order.append(order_index)

            origins = self._simulate(params, deletions, chosen)
            if any(origins.get(key) != baseline[key] for key in required):
                continue

            score = (len(chosen), tuple(sorted(order)))
            if best_score is None or score < best_score:
                best_score = score
                best = _Plan(
                    explicitize=tuple(sorted(chosen.items())),
                )
        return best

    def _simulate(
        self,
        params: list[Parameter],
        deletions: set[int],
        explicit: dict[int, str],
    ) -> dict[str, Optional[int]]:
        """Map each effective key to the original occurrence supplying it.

        Mirrors a fresh ``mwparserfromhell`` parse of the edited template:
        surviving keyless parameters are renumbered from one, explicit
        parameters keep their declared key, and a key resolves to the *last*
        parameter carrying it.
        """
        effective: list[tuple[str, int]] = []
        implicit_counter = 0
        for index, param in enumerate(params):
            if index in deletions:
                continue
            if index in explicit:
                effective.append((explicit[index].strip(), index))
            elif param.showkey:
                effective.append((str(param.name).strip(), index))
            else:
                implicit_counter += 1
                effective.append((str(implicit_counter), index))

        last_origin: dict[str, int] = {}
        for key, origin in effective:
            last_origin[key] = origin
        return dict(last_origin)

    # ------------------------------------------------------------------ #
    # Editing
    # ------------------------------------------------------------------ #
    def _apply_plan(
        self,
        template: Template,
        params: list[Parameter],
        deletions: set[int],
        plan: _Plan,
    ) -> None:
        # Toggle explicit keys on the original parameter objects first, then
        # physically pop deleted objects.  Popping the list directly (instead of
        # Template.remove) avoids auto-explicitizing later keyless parameters,
        # which the approval table does not permit.
        for index, key in plan.explicitize:
            params[index].name = key
            params[index].showkey = True
        for index in sorted(deletions, reverse=True):
            # Pop by position: list.remove would use value-based equality and
            # could remove a different, identically-rendered parameter.
            template.params.pop(index)

    # ------------------------------------------------------------------ #
    # Re-parse verification
    # ------------------------------------------------------------------ #
    def _verify(self, reports: list[TemplateReport]) -> None:
        for report in reports:
            name = report.name
            required = self._table.required_keys(name)
            if report.status is not FieldStatus.OK:
                report.affected_fields = report.affected_fields or list(required)
                continue

            original = mwparserfromhell.parse(
                report.original_wikitext
            ).filter_templates()[0]
            original_params = list(original.params)
            baseline = self._baseline_origins(original, required)
            surviving = [
                original_index
                for original_index in range(len(original_params))
                if original_index not in set(report.deleted_occurrences)
            ]

            # Re-parse this template's own final wikitext from scratch.
            edited = mwparserfromhell.parse(
                report.final_wikitext
            ).filter_templates()[0]
            if len(surviving) != len(edited.params):
                self._fail(report, edited, required,
                           "edited template could not be aligned with its "
                           "original parameters")
                continue

            delivered: list[tuple[str, str, int]] = []
            failed: list[str] = []
            for key in required:
                expected_origin = baseline.get(key)
                if expected_origin is None or not edited.has(key):
                    failed.append(key)
                    continue
                hit = edited.get(key)
                hit_position = self._index_by_identity(edited.params, hit)
                actual_origin = surviving[hit_position]
                if actual_origin != expected_origin:
                    failed.append(key)
                    continue
                delivered.append((key, str(hit.value), actual_origin))
            report.required = delivered
            report.final_wikitext = str(edited)
            if failed:
                report.status = FieldStatus.VERIFICATION_FAILED
                report.affected_fields = failed
                report.reason = (
                    "re-parse did not resolve required field(s) to the approved "
                    "original occurrence"
                )

    def _fail(
        self,
        report: TemplateReport,
        template: Template,
        required: list[str],
        reason: str,
    ) -> None:
        report.status = FieldStatus.VERIFICATION_FAILED
        report.affected_fields = list(required)
        report.final_wikitext = str(template)
        report.reason = reason

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    def _is_governed(self, name: str) -> bool:
        return bool(
            self._table.deletion_occurrences(name)
            or self._table.explicitize_occurrences(name)
        )

    def _infeasible(
        self,
        name: str,
        page_index: int,
        original: str,
        affected: list[str],
        reason: str,
    ) -> TemplateReport:
        return TemplateReport(
            name=name,
            page_index=page_index,
            status=FieldStatus.INFEASIBLE,
            original_wikitext=original,
            final_wikitext=None,
            affected_fields=affected,
            reason=reason,
        )
