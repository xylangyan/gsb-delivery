"""Work order definitions: approved branches, receipts and fields."""
from __future__ import annotations
import copy
import json
from pathlib import Path

from pypyr.receiving.errors import SpecError


class BranchSpec:
    """One approved branch of a work order.

    Attributes:
        name: branch identity.
        required_receipts: step identities whose live completion receipts are
            needed before a consolidated account can publish.
        fields: fields this branch approves to carry into consolidation.
        nullable_fields: approved fields where an explicit JSON null is
            allowed to count as a present, agreeing value.
    """

    __slots__ = ['name', 'required_receipts', 'fields', 'nullable_fields']

    def __init__(self, name, required_receipts=None, fields=None,
                 nullable_fields=None):
        """Initialize a branch definition."""
        self.name = name
        self.required_receipts = list(required_receipts or [])
        self.fields = list(fields or [])
        self.nullable_fields = list(nullable_fields or [])

    def to_json(self):
        """Serialize branch definition."""
        return {
            'required_receipts': list(self.required_receipts),
            'fields': list(self.fields),
            'nullable_fields': list(self.nullable_fields),
        }


class WorkOrderDef:
    """One work order definition.

    Attributes:
        work_order: stable work order identity.
        branches: mapping branch name to BranchSpec. Only these branches are
            approved.
        required_fields: fields that must be present and agreed for publish.
        withdrawal_groups: mapping group id to branch names it retires.
    """

    __slots__ = ['work_order', 'branches', 'required_fields',
                 'withdrawal_groups']

    def __init__(self, work_order, branches=None, required_fields=None,
                 withdrawal_groups=None):
        """Initialize a work order definition."""
        self.work_order = work_order
        self.branches = branches or {}
        self.required_fields = list(required_fields or [])
        self.withdrawal_groups = {
            group: list(members)
            for group, members in (withdrawal_groups or {}).items()
        }

    def to_json(self):
        """Serialize work order definition."""
        return {
            'branches': {name: branch.to_json()
                         for name, branch in self.branches.items()},
            'required_fields': list(self.required_fields),
            'withdrawal_groups': dict(self.withdrawal_groups),
        }


class WorkOrderSpec:
    """Collection of approved work order definitions.

    Attributes:
        work_orders: mapping stable work order id to WorkOrderDef.
    """

    __slots__ = ['work_orders']

    def __init__(self, work_orders=None):
        """Initialize the spec, validating its shape."""
        self.work_orders = {}
        for name, definition in (work_orders or {}).items():
            self.add(name, definition)

    def add(self, work_order, definition):
        """Add or replace one work order definition.

        Args:
            work_order: stable work order identity.
            definition: WorkOrderDef, or a dict as accepted by
                _parse_definition.
        """
        if not isinstance(work_order, str) or not work_order:
            raise SpecError('work_order must be a non-empty string.')

        if isinstance(definition, WorkOrderDef):
            parsed = definition
        elif isinstance(definition, dict):
            parsed = self._parse_definition(work_order, definition)
        else:
            raise SpecError(
                f"work order {work_order}: definition must be a mapping.")

        if parsed.work_order != work_order:
            raise SpecError(
                f"work order {work_order}: definition names "
                f"{parsed.work_order!r}.")
        self.work_orders[work_order] = parsed
        return parsed

    def _parse_definition(self, work_order, definition):
        """Parse one work-order definition dict."""
        branches_input = definition.get('branches') or {}
        if not isinstance(branches_input, dict):
            raise SpecError(
                f"work order {work_order}: branches must be a mapping.")

        branches = {}
        for branch_name, branch_input in branches_input.items():
            if isinstance(branch_input, BranchSpec):
                branch = copy.deepcopy(branch_input)
                branch.name = branch_name
            elif isinstance(branch_input, dict):
                branch = BranchSpec(
                    name=branch_name,
                    required_receipts=branch_input.get('required_receipts'),
                    fields=branch_input.get('fields'),
                    nullable_fields=branch_input.get('nullable_fields'))
            elif isinstance(branch_input, (list, tuple)):
                branch = BranchSpec(name=branch_name,
                                    required_receipts=branch_input)
            else:
                raise SpecError(
                    f"work order {work_order} branch {branch_name}: "
                    "definition must be a mapping or a list of receipts.")
            self._validate_branch(work_order, branch)
            branches[branch_name] = branch

        required_fields = definition.get('required_fields') or []
        if not isinstance(required_fields, list) or not all(
                isinstance(field, str) and field for field in
                required_fields):
            raise SpecError(
                f"work order {work_order}: required_fields must be a list "
                "of non-empty strings.")
        duplicate_fields = [field for field in required_fields
                            if required_fields.count(field) > 1]
        if duplicate_fields:
            raise SpecError(
                f"work order {work_order}: duplicate required_fields "
                f"{sorted(set(duplicate_fields))}.")

        withdrawal_groups = definition.get('withdrawal_groups') or {}
        if not isinstance(withdrawal_groups, dict):
            raise SpecError(
                f"work order {work_order}: withdrawal_groups must be a "
                "mapping.")
        for group, members in withdrawal_groups.items():
            if not isinstance(group, str) or not group:
                raise SpecError(
                    f"work order {work_order}: withdrawal group ids must be "
                    "non-empty strings.")
            if not isinstance(members, list) or not all(
                    isinstance(member, str) for member in members):
                raise SpecError(
                    f"work order {work_order} withdrawal group {group}: "
                    "members must be a list of branch names.")
            unknown = [member for member in members
                       if member not in branches]
            if unknown:
                raise SpecError(
                    f"work order {work_order} withdrawal group {group}: "
                    f"unknown branches {unknown}.")

        overlap = {}
        for group, members in withdrawal_groups.items():
            for member in members:
                overlap.setdefault(member, []).append(group)
        shared = {branch: groups for branch, groups in overlap.items()
                  if len(groups) > 1}
        if shared:
            raise SpecError(
                f"work order {work_order}: branches {shared} belong to more "
                "than one withdrawal group.")

        return WorkOrderDef(work_order=work_order,
                            branches=branches,
                            required_fields=required_fields,
                            withdrawal_groups=withdrawal_groups)

    @staticmethod
    def _validate_branch(work_order, branch):
        """Validate one branch definition."""
        for label, value in (('required_receipts', branch.required_receipts),
                             ('fields', branch.fields),
                             ('nullable_fields', branch.nullable_fields)):
            if not isinstance(value, list) or not all(
                    isinstance(item, str) and item for item in value):
                raise SpecError(
                    f"work order {work_order} branch {branch.name}: "
                    f"{label} must be a list of non-empty strings.")
            duplicates = [item for item in value if value.count(item) > 1]
            if duplicates:
                raise SpecError(
                    f"work order {work_order} branch {branch.name}: "
                    f"duplicate {label} entries "
                    f"{sorted(set(duplicates))}.")

        unknown_nullable = [field for field in branch.nullable_fields
                            if field not in branch.fields]
        if unknown_nullable:
            raise SpecError(
                f"work order {work_order} branch {branch.name}: nullable "
                f"fields {unknown_nullable} are not approved fields.")

    def get(self, work_order):
        """Return the WorkOrderDef, raising SpecError if unknown."""
        try:
            return self.work_orders[work_order]
        except KeyError as err:
            raise SpecError(
                f"work order {work_order!r} is not in the work order "
                "spec.") from err

    def to_json(self):
        """Serialize all work order definitions."""
        return {
            'work_orders': {name: definition.to_json()
                            for name, definition in self.work_orders.items()}
        }

    @classmethod
    def from_dict(cls, payload):
        """Create a spec from a {'work_orders': {...}} or flat mapping."""
        if not isinstance(payload, dict):
            raise SpecError('work order spec must be a mapping.')
        if 'work_orders' in payload:
            work_orders = payload['work_orders']
        else:
            work_orders = payload
        if not isinstance(work_orders, dict):
            raise SpecError('work order spec "work_orders" must be a mapping.')
        return cls(work_orders)

    @classmethod
    def from_file(cls, path):
        """Load a spec from a JSON or YAML file."""
        path = Path(path)
        with path.open('r', encoding='utf-8') as file:
            if path.suffix.lower() in ('.yaml', '.yml'):
                # Imported lazily: pypyr.yaml imports pypyr.dsl, and importing
                # that at module load would create a cycle through context.
                from pypyr.yaml import get_yaml_parser_safe
                payload = get_yaml_parser_safe().load(file)
            else:
                payload = json.load(file)
        return cls.from_dict(payload)
