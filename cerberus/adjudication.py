"""Offline adjudication of a batch of documents with pre-approved permits.

The regular :meth:`cerberus.Validator.validate` remains untouched: a document
that violates its schema still fails.  This module adds an opt-in layer that
uses the actual errors produced by Cerberus to decide whether an invalid
document can enter the batch under one or more pre-approved permits.

A permit covers exactly one leaf violation.  A document is accepted with
permits only when every one of its leaf violations is covered.  Allocations
are made for the complete batch so that the number of accepted documents is
maximised first, permit usage is minimised second, and the remaining choices
are deterministic.
"""

from __future__ import absolute_import

from collections import Counter
from copy import copy

from cerberus import errors
from cerberus.platform import Mapping, _int_types, _str_type
from cerberus.validator import Validator


__all__ = (
    "AdjudicationError",
    "AdjudicationReceipt",
    "Approval",
    "BatchAdjudicator",
    "Permit",
    "Rejection",
    "RecordResult",
    "adjudicate",
    "adjudicate_batch",
)


class AdjudicationError(ValueError):
    """Raised for malformed batch-adjudication input."""


class _NodeBudgetExhausted(Exception):
    pass


def _stable_key(value):
    """Return a key that makes mixed identifier types sortable and stable."""
    if isinstance(value, _str_type):
        return (0, value)
    if isinstance(value, bool):
        return (1, int(value))
    if isinstance(value, _int_types):
        return (2, value)
    if isinstance(value, float):
        return (3, value)
    return (4, type(value).__name__, repr(value))


def _path_key(path):
    return tuple(_stable_key(part) for part in path)


def _pick(mapping, names, default=None):
    for name in names:
        if name in mapping:
            return mapping[name]
    return default


def _normalise_path(value):
    """Convert a permit's field path to a tuple without splitting string keys.

    A string always denotes one literal key.  This is deliberate: a document
    key such as ``"a.b"`` is not the same location as a nested ``("a", "b")``.
    Lists and tuples are treated as structural paths.  A leading slash is
    interpreted as a JSON pointer as a convenience for textual permit files.
    """
    if value is None:
        return ()
    if isinstance(value, (tuple, list)):
        return tuple(value)
    if isinstance(value, _str_type) and value.startswith("/"):
        if value == "/":
            return ()
        parts = []
        for part in value[1:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if part.isdigit():
                parts.append(int(part))
            else:
                parts.append(part)
        return tuple(parts)
    return (value,)


def _normalise_warehouses(value):
    if value is None:
        return None
    if isinstance(value, _str_type):
        if value in ("*", "any"):
            return None
        return frozenset((value,))
    if isinstance(value, (list, tuple, set, frozenset)):
        values = frozenset(value)
        if "*" in values or "any" in values:
            return None
        return values
    return frozenset((value,))


class Permit(object):
    """A pre-approved permission to cover leaf violations.

    :param permit_id: Stable identifier of the permit.
    :param warehouse: One warehouse or an iterable of warehouses.  ``None``
                      makes the permit usable by every warehouse.
    :param path: The exact document path of the covered field.  Use a tuple or
                 list for a structural path.  A string is a single literal key.
    :param rule: The Cerberus rule that must have failed.  ``None`` or ``"*"``
                 matches every rule.
    :param max_uses: Maximum number of leaf violations this permit may cover.
    :param schema_path: Optional exact schema path constraint.
    :param code: Optional Cerberus error code constraint.
    :param uses: Alias of ``max_uses``.

    The constructor also accepts the common input aliases ``id``,
    ``warehouses``, ``field_path``, ``document_path``, ``validation_rule``,
    ``limit`` and ``quota`` so permits can be loaded directly from JSON-like
    mappings.
    """

    def __init__(
        self,
        permit_id=None,
        warehouse=None,
        path=None,
        rule=None,
        max_uses=None,
        uses=None,
        **kwargs
    ):
        if isinstance(permit_id, Mapping):
            values = dict(permit_id)
            values.update(kwargs)
            for key, value in (
                ("warehouse", warehouse),
                ("path", path),
                ("rule", rule),
                ("max_uses", max_uses),
                ("uses", uses),
            ):
                if value is not None:
                    values.setdefault(key, value)
            permit_id = _pick(values, ("id", "permit_id", "number", "code_id"))
            warehouse = _pick(
                values,
                ("warehouse", "warehouses", "allowed_warehouses", "site"),
            )
            path = _pick(
                values,
                ("path", "field_path", "document_path", "field", "location"),
            )
            rule = _pick(values, ("rule", "validation_rule"))
            max_uses = _pick(
                values, ("max_uses", "limit", "quota", "uses", "max", "count")
            )
            kwargs = values

        if permit_id is None:
            permit_id = _pick(kwargs, ("id", "permit_id", "number", "code_id"))
        if path is None:
            path = _pick(
                kwargs,
                ("path", "field_path", "document_path", "field", "location"),
            )
        if rule is None:
            rule = _pick(kwargs, ("rule", "validation_rule"))
        if warehouse is None:
            warehouse = _pick(
                kwargs,
                ("warehouse", "warehouses", "allowed_warehouses", "site"),
            )
        if max_uses is None:
            max_uses = uses
        if max_uses is None:
            max_uses = _pick(
                kwargs,
                ("max_uses", "limit", "quota", "uses", "max", "count"),
                1,
            )

        if permit_id is None:
            raise AdjudicationError("a permit requires a stable permit id")

        self.permit_id = permit_id
        self.warehouses = _normalise_warehouses(warehouse)
        self.path = _normalise_path(path)
        self.rule = rule
        self.max_uses = max_uses
        self.schema_path = (
            None
            if _pick(kwargs, ("schema_path",)) is None
            else _normalise_path(_pick(kwargs, ("schema_path",)))
        )
        self.code = _pick(kwargs, ("error_code", "code_value"))
        self.extra = {
            key: value
            for key, value in kwargs.items()
            if key
            not in {
                "id",
                "permit_id",
                "number",
                "code_id",
                "path",
                "field_path",
                "document_path",
                "field",
                "location",
                "rule",
                "validation_rule",
                "warehouse",
                "warehouses",
                "allowed_warehouses",
                "site",
                "max_uses",
                "limit",
                "quota",
                "uses",
                "max",
                "count",
                "schema_path",
                "error_code",
                "code_value",
            }
        }

        if not isinstance(self.max_uses, _int_types) or isinstance(
            self.max_uses, bool
        ):
            raise AdjudicationError(
                "max_uses for permit %r must be a non-negative integer"
                % (self.permit_id,)
            )
        if self.max_uses < 0:
            raise AdjudicationError(
                "max_uses for permit %r must not be negative" % (self.permit_id,)
            )
        if self.code is None and isinstance(self.rule, _int_types):
            self.code = self.rule
            self.rule = None

    @classmethod
    def from_mapping(cls, value):
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise AdjudicationError("permits must be mappings or Permit instances")
        return cls(**dict(value))

    @property
    def id(self):
        return self.permit_id

    def covers(self, warehouse, violation):
        """Return whether this permit covers ``violation`` for ``warehouse``."""
        if self.warehouses is not None:
            if warehouse not in self.warehouses:
                return False
        if self.path != tuple(violation.error.document_path):
            return False
        if self.schema_path is not None:
            if self.schema_path != tuple(violation.error.schema_path):
                return False
        if self.code is not None and self.code != violation.error.code:
            return False
        if self.rule not in (None, "*"):
            if isinstance(self.rule, (list, tuple, set, frozenset)):
                if violation.error.rule not in self.rule:
                    return False
            elif self.rule != violation.error.rule:
                return False
        return True

    def __repr__(self):
        return (
            "Permit(permit_id={0.permit_id!r}, warehouses={0.warehouses!r}, "
            "path={0.path!r}, rule={0.rule!r}, max_uses={0.max_uses!r})"
        ).format(self)


class _Violation(object):
    __slots__ = ("error", "context", "index")

    def __init__(self, error, context, index):
        self.error = error
        self.context = tuple(context)
        self.index = index

    @property
    def path(self):
        return tuple(self.error.document_path)

    @property
    def schema_path(self):
        return tuple(self.error.schema_path)

    @property
    def rule(self):
        return self.error.rule

    @property
    def key(self):
        return (
            _path_key(self.path),
            _stable_key(self.rule),
            self.error.code,
            self.index,
        )

    def summary(self):
        result = {
            "document_path": self.path,
            "schema_path": self.schema_path,
            "rule": self.rule,
            "code": self.error.code,
            "constraint": self.error.constraint,
            "value": self.error.value,
        }
        if self.context:
            result["context"] = [_error_summary(error) for error in self.context]
        return result

    def __repr__(self):
        return "_Violation(path={0.path!r}, rule={0.rule!r})".format(self)


def _error_summary(error):
    """Return a plain, recursively useful representation of a native error."""
    summary = {
        "document_path": tuple(error.document_path),
        "schema_path": tuple(error.schema_path),
        "rule": error.rule,
        "code": error.code,
        "constraint": error.constraint,
        "value": error.value,
        "is_group_error": error.is_group_error,
    }
    template = errors.BasicErrorHandler.messages.get(error.code)
    if template is not None:
        try:
            summary["message"] = template.format(
                *error.info,
                constraint=error.constraint,
                field=error.field,
                value=error.value
            )
        except (IndexError, KeyError, ValueError):
            pass
    if error.child_errors:
        summary["child_errors"] = [
            _error_summary(child) for child in error.child_errors
        ]
    return summary


def _collect_violations(error_list):
    """Collect leaf violations, retaining group errors only as context."""
    violations = []
    seen = set()

    def walk(current_errors, context):
        for error in current_errors:
            marker = id(error)
            if marker in seen:
                continue
            seen.add(marker)
            if error.is_group_error:
                children = error.child_errors
                if children:
                    walk(children, context + [error])
                else:
                    # A wrapper without children is still the only evidence
                    # available, so it has to be adjudicated as a leaf.
                    violations.append(_Violation(error, context, len(violations)))
            else:
                violations.append(_Violation(error, context, len(violations)))

    walk(error_list, [])
    return violations


class Approval(dict):
    """One actual permit use, bound to a record and a concrete violation."""

    _aliases = {
        "id": "record_id",
        "record": "record_id",
        "permit": "permit_id",
        "path": "document_path",
        "field_path": "document_path",
        "parent_errors": "context",
        "parents": "context",
        "error_message": "message",
    }

    def __getitem__(self, key):
        return super(Approval, self).__getitem__(self._aliases.get(key, key))

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)




class Rejection(dict):
    """A record that could not be admitted, with its native Cerberus errors."""

    _aliases = {
        "id": "record_id",
        "record": "record_id",
        "error": "errors",
        "uncovered_violations": "uncovered",
    }

    def __getitem__(self, key):
        return super(Rejection, self).__getitem__(self._aliases.get(key, key))

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)



class RecordResult(dict):
    """Per-record view of the adjudication outcome."""

    _aliases = {
        "id": "record_id",
        "record": "record_id",
        "error": "errors",
        "leaf_errors": "violations",
        "approval_details": "approvals",
    }

    def __getitem__(self, key):
        return super(RecordResult, self).__getitem__(self._aliases.get(key, key))

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


class AdjudicationReceipt(dict):
    """Receipt returned by :func:`adjudicate_batch`.

    The canonical keys are ``accepted`` (record ids), ``rejected`` (a list of
    :class:`Rejection`), ``approvals`` (a list of :class:`Approval`) and
    ``permit_usage`` (a permit-id to use-count mapping).  ``records`` provides
    a record-id keyed view with the native error objects.
    """

    _aliases = {
        "accepted_ids": "accepted",
        "rejected_records": "rejected",
        "usage": "permit_usage",
        "uses": "permit_usage",
        "usages": "permit_usage",
        "permit_uses": "permit_usage",
        "approval_details": "approvals",
    }

    def __getitem__(self, key):
        return super(AdjudicationReceipt, self).__getitem__(self._aliases.get(key, key))

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)

    def __setattr__(self, name, value):
        if name == "accepted_count" or name == "rejected_count":
            raise AttributeError("%s is read-only" % name)
        super(AdjudicationReceipt, self).__setattr__(name, value)

    @property
    def accepted_count(self):
        return len(self.get("accepted", ()))

    @property
    def rejected_count(self):
        return len(self.get("rejected", ()))

    @property
    def accepted_records(self):
        records = self.get("records", {})
        return [records[record_id] for record_id in self.get("accepted", ())]

    @property
    def accepted_documents(self):
        return [record.get("document") for record in self.accepted_records]


class _Record(object):
    __slots__ = (
        "record_id",
        "warehouse",
        "source",
        "document",
        "validator",
        "native_errors",
        "violations",
        "accepted",
        "reason",
        "message",
        "approvals",
    )

    def __init__(self, record_id, warehouse, source, document):
        self.record_id = record_id
        self.warehouse = warehouse
        self.source = source
        self.document = document
        self.validator = None
        self.native_errors = errors.ErrorList()
        self.violations = []
        self.accepted = False
        self.reason = None
        self.message = None
        self.approvals = []

    @property
    def key(self):
        return _stable_key(self.record_id)


class _Allocation(object):
    __slots__ = ("uses", "by_violation", "key")

    def __init__(self, uses, by_violation, key):
        self.uses = uses
        self.by_violation = by_violation
        self.key = key


class _Plan(object):
    __slots__ = ("count", "uses", "selection", "approval_key", "choices")

    def __init__(self, count, uses, selection, approval_key, choices):
        self.count = count
        self.uses = uses
        self.selection = selection
        self.approval_key = approval_key
        self.choices = choices


class _PermitPools(object):
    __slots__ = (
        "signatures",
        "membership",
        "representatives",
        "ordered_members",
    )

    def __init__(self, signatures, membership, representatives, ordered_members):
        self.signatures = signatures
        self.membership = membership
        self.representatives = representatives
        self.ordered_members = ordered_members


def _plan_is_better(candidate, current):
    if current is None:
        return True
    if candidate.count != current.count:
        return candidate.count > current.count
    if candidate.uses != current.uses:
        return candidate.uses < current.uses
    if candidate.selection != current.selection:
        return candidate.selection > current.selection
    return candidate.approval_key < current.approval_key


class BatchAdjudicator(object):
    """Adjudicate a complete batch of documents against a Cerberus schema.

    :param schema: An existing Cerberus validation schema.
    :param permits: An iterable or mapping of permits.  May also be supplied to
                    :meth:`adjudicate`.
    :param id_field: Field carrying a record's stable id when records are
                     supplied as a sequence.  A mapping is keyed by record id.
    :param warehouse_field: Field carrying a record's warehouse.
    :param allow_unknown: Forwarded to the Cerberus validator.
    :param normalize: Whether Cerberus should normalise documents before
                      validating them.
    :param validator: Optionally reuse a configured validator instance.
    :param record_warehouses: Optional mapping from record id to warehouse.
    :param strip_envelope: Remove the id and warehouse fields from the
                           validated document when the schema does not define
                           them.
    """

    def __init__(
        self,
        schema,
        permits=None,
        id_field="id",
        warehouse_field="warehouse",
        allow_unknown=False,
        normalize=True,
        validator=None,
        record_warehouses=None,
        strip_envelope=True,
        **kwargs
    ):
        if schema is None:
            raise AdjudicationError("an existing schema is required")
        if permits is None:
            permits = _pick(kwargs, ("special_permits", "approvals", "permit_list"))
        if kwargs:
            self._reject_unknown_kwargs(kwargs)

        self.schema = schema
        self.permits = permits
        self.id_field = id_field
        self.warehouse_field = warehouse_field
        self.allow_unknown = allow_unknown
        self.normalize = normalize
        self.validator = validator
        self.record_warehouses = record_warehouses or {}
        self.strip_envelope = strip_envelope

    @staticmethod
    def _reject_unknown_kwargs(kwargs):
        unknown = ", ".join(sorted(kwargs))
        raise TypeError("unexpected adjudication argument(s): %s" % unknown)

    def adjudicate(self, records, permits=None, **kwargs):
        """Adjudicate ``records`` and return an :class:`AdjudicationReceipt`.

        Keyword arguments override the instance configuration for this call.
        """
        options = {"id_field": self.id_field}
        aliases = {
            "record_id_field": "id_field",
            "location_field": "warehouse_field",
            "site_field": "warehouse_field",
        }
        canonical_keys = (
            "warehouse_field",
            "allow_unknown",
            "normalize",
            "validator",
            "record_warehouses",
            "strip_envelope",
        )
        for key, canonical in aliases.items():
            if key in kwargs:
                options[canonical] = kwargs.pop(key)
        for key in canonical_keys:
            if key in kwargs:
                options[key] = kwargs.pop(key)
        if kwargs:
            unknown = ", ".join(sorted(kwargs))
            raise TypeError("unexpected adjudication argument(s): %s" % unknown)

        id_field = options.get("id_field", self.id_field)
        warehouse_field = options.get("warehouse_field", self.warehouse_field)
        allow_unknown = options.get("allow_unknown", self.allow_unknown)
        normalize = options.get("normalize", self.normalize)
        validator = options.get("validator", self.validator)
        record_warehouses = options.get(
            "record_warehouses", self.record_warehouses
        )
        strip_envelope = options.get("strip_envelope", self.strip_envelope)

        permit_input = permits if permits is not None else self.permits
        permits = self._prepare_permits(permit_input)
        source_records = self._prepare_records(
            records,
            id_field=id_field,
            warehouse_field=warehouse_field,
            record_warehouses=record_warehouses,
            strip_envelope=strip_envelope,
            permit_warehouses=self._permit_warehouses(permits),
        )

        for record in source_records:
            self._validate_record(record, allow_unknown, normalize, validator)

        return self._adjudicate(records=source_records, permits=permits)

    __call__ = adjudicate

    # Input preparation

    @staticmethod
    def _prepare_permits(permits):
        if permits is None:
            raw_permits = []
        elif isinstance(permits, Mapping):
            raw_permits = []
            for permit_id, specification in permits.items():
                if isinstance(specification, Permit):
                    permit = specification
                elif isinstance(specification, Mapping):
                    specification = dict(specification)
                    specification.setdefault("id", permit_id)
                    permit = Permit.from_mapping(specification)
                else:
                    raise AdjudicationError(
                        "permit %r must be a mapping or Permit instance" % permit_id
                    )
                raw_permits.append(permit)
        else:
            raw_permits = list(permits)

        result = []
        seen = set()
        for index, raw in enumerate(raw_permits):
            try:
                permit = Permit.from_mapping(raw)
            except TypeError as exc:
                raise AdjudicationError(
                    "invalid permit at index %s: %s" % (index, exc)
                )
            if permit.permit_id in seen:
                raise AdjudicationError(
                    "duplicate permit id %r" % (permit.permit_id,)
                )
            seen.add(permit.permit_id)
            result.append(permit)
        result.sort(key=lambda item: _stable_key(item.permit_id))
        return result

    @staticmethod
    def _permit_warehouses(permits):
        warehouses = set()
        for permit in permits:
            if permit.warehouses:
                warehouses.update(permit.warehouses)
        return warehouses

    def _schema_has(self, field):
        schema = self.schema
        if schema is None:
            return False
        try:
            return field in schema
        except TypeError:
            return False

    def _prepare_records(
        self,
        records,
        id_field,
        warehouse_field,
        record_warehouses,
        strip_envelope,
        permit_warehouses,
    ):
        if records is None:
            raise AdjudicationError("records must be supplied")
        if isinstance(records, Mapping):
            records = self._records_from_mapping(records, id_field)
        else:
            records = list(records)

        result = []
        seen = set()
        for item in records:
            record = self._make_record(
                item,
                id_field=id_field,
                warehouse_field=warehouse_field,
                record_warehouses=record_warehouses,
                strip_envelope=strip_envelope,
                permit_warehouses=permit_warehouses,
            )
            if record.record_id in seen:
                raise AdjudicationError(
                    "duplicate record id %r" % (record.record_id,)
                )
            seen.add(record.record_id)
            result.append(record)

        result.sort(key=lambda record: record.key)
        return result

    @staticmethod
    def _records_from_mapping(records, id_field):
        wrapper_keys = ("document", "data", "payload", "record")
        if any(key in records for key in wrapper_keys):
            return [records]

        # Also accept {warehouse: {record_id: record}} when the inner level
        # looks like the actual batch.  This is detected by the caller's
        # warehouse field in _make_record; flatten it here when every value
        # has the same one-level mapping shape.
        if records and all(
            isinstance(value, Mapping)
            and value
            and all(isinstance(inner, Mapping) for inner in value.values())
            and not any(key in value for key in wrapper_keys)
            for value in records.values()
        ):
            flattened = []
            for warehouse, inner_records in records.items():
                for record_id, value in inner_records.items():
                    value = dict(value)
                    value.setdefault("__warehouse__", warehouse)
                    flattened.append((record_id, value))
            return flattened

        return list(records.items())

    def _extract_document(self, source, strip_envelope, metadata_fields):
        wrapper_key = None
        for key in ("document", "data", "payload", "record"):
            if key in source and not self._schema_has(key):
                wrapper_key = key
                break

        if wrapper_key is not None:
            document = source[wrapper_key]
            if not isinstance(document, Mapping):
                raise AdjudicationError(
                    "record %r has a non-mapping %r document"
                    % (source.get(self.id_field, source.get("record_id")), wrapper_key)
                )
            document = copy(document)
        else:
            document = copy(source)

        if strip_envelope:
            for field in metadata_fields:
                if field in document and not self._schema_has(field):
                    del document[field]
        return document

    def _record_warehouse(self, source, warehouse_field):
        for field in (
            warehouse_field,
            "warehouse",
            "warehouse_id",
            "site",
            "__warehouse__",
        ):
            if field in source:
                return source[field]
        return None

    def _make_record(
        self,
        item,
        id_field,
        warehouse_field,
        record_warehouses,
        strip_envelope,
        permit_warehouses,
    ):
        source = None
        record_id = None
        warehouse = None

        if isinstance(item, Mapping):
            source = item
            record_id = _pick(
                source, (id_field, "record_id", "id", "number", "key")
            )
        elif isinstance(item, (tuple, list)):
            if len(item) == 2:
                record_id, source = item
            elif len(item) == 3:
                first, second, third = item
                if first in permit_warehouses:
                    warehouse, record_id, source = first, second, third
                else:
                    record_id, warehouse, source = first, second, third
            else:
                raise AdjudicationError(
                    "record tuples must have two or three items"
                )
        elif hasattr(item, "record_id"):
            record_id = item.record_id
            warehouse = getattr(item, "warehouse", None)
            source = item.document
        else:
            raise AdjudicationError("unsupported record representation %r" % (item,))

        if source is not None and not isinstance(source, Mapping):
            raise AdjudicationError(
                "record %r is not a mapping" % (record_id,)
            )
        if record_id is None:
            raise AdjudicationError("every record requires a stable record id")

        if record_id in record_warehouses:
            warehouse = record_warehouses[record_id]
        elif warehouse is None and source is not None:
            warehouse = self._record_warehouse(source, warehouse_field)

        metadata_fields = {
            id_field,
            warehouse_field,
            "record_id",
            "id",
            "warehouse",
            "warehouse_id",
            "site",
            "__warehouse__",
        }
        document = self._extract_document(
            source or {}, strip_envelope, metadata_fields
        )
        return _Record(record_id, warehouse, source, document)

    def _validate_record(self, record, allow_unknown, normalize, validator):
        if validator is None:
            current_validator = Validator(
                self.schema, allow_unknown=allow_unknown
            )
            current_validator.validate(record.document, normalize=normalize)
        else:
            current_validator = validator
            current_validator.validate(
                record.document, schema=self.schema, normalize=normalize
            )
        record.validator = current_validator
        record.native_errors = errors.ErrorList(current_validator._errors)
        record.document = copy(current_validator.document)
        record.violations = _collect_violations(record.native_errors)

    # Batch optimisation

    def _adjudicate(self, records, permits):
        permit_capacity = {}
        for permit in permits:
            if permit.max_uses is None:
                permit_capacity[permit.permit_id] = sum(
                    len(record.violations) for record in records
                )
            else:
                permit_capacity[permit.permit_id] = permit.max_uses

        capacity = tuple(
            permit_capacity[permit.permit_id] for permit in permits
        )
        permit_index = {
            permit.permit_id: index for index, permit in enumerate(permits)
        }
        eligibility = {}
        for record in records:
            record_eligibility = []
            for violation in record.violations:
                eligible = [
                    index
                    for index, permit in enumerate(permits)
                    if permit.covers(record.warehouse, violation)
                ]
                record_eligibility.append(tuple(eligible))
            eligibility[record.record_id] = record_eligibility

        always_accepted = []
        impossible = []
        variable = []
        for record in records:
            if not record.violations:
                record.accepted = True
                always_accepted.append(record)
            elif any(
                not eligibility[record.record_id][violation.index]
                for violation in record.violations
            ):
                record.reason = "no_covering_permit"
                record.message = (
                    "one or more leaf violations are not covered by any permit"
                )
                impossible.append(record)
            else:
                variable.append(record)

        if variable:
            plans = self._solve_batch(variable, permits, capacity, eligibility)
        else:
            plans = {}

        accepted_ids = set(record.record_id for record in always_accepted)
        for record in variable:
            allocation = plans.get(record.record_id)
            if allocation is None:
                record.reason = "insufficient_permit_capacity"
                record.message = (
                    "all leaf violations are individually coverable, but the "
                    "batch cannot allocate enough permit uses while maximising "
                    "the number of accepted records"
                )
            else:
                record.accepted = True
                record.approvals = self._build_approvals(
                    record, allocation, permits, permit_index
                )
                accepted_ids.add(record.record_id)

        for record in records:
            if not record.accepted and record.reason is None:
                record.reason = "no_covering_permit"
                record.message = (
                    "one or more leaf violations are not covered by any permit"
                )

        permit_usage = Counter()
        for record in records:
            for approval in record.approvals:
                permit_usage[approval["permit_id"]] += 1

        return self._build_receipt(records, permits, permit_usage, eligibility)

    def _solve_batch(self, records, permits, capacity, eligibility):
        """Solve independent components, then merge their allocations.

        Permits that are interchangeable for every record are pooled first.
        Records that share no pooled permit can be solved independently; their
        objectives combine exactly because both the accepted count and the
        permit use total are additive.
        """
        if not records:
            return {}
        pools, record_pools = self._pool_permits(records, permits, eligibility)
        pool_capacity = [0] * len(pools.signatures)
        for permit_index, pool_index in enumerate(pools.membership):
            pool_capacity[pool_index] += capacity[permit_index]

        components = self._record_components(records, record_pools, len(pools.signatures))
        plans = {}
        permit_used = {}
        for component in components:
            component_pools = set()
            for record in component:
                for eligible in record_pools[record.record_id]:
                    component_pools.update(eligible)
            component_pool_list = sorted(
                component_pools, key=lambda index: pools.signatures[index]
            )
            local_index = {
                pool_index: position
                for position, pool_index in enumerate(component_pool_list)
            }
            local_capacity = tuple(
                pool_capacity[pool_index] for pool_index in component_pool_list
            )
            local_permits = [
                pools.representatives[index] for index in component_pool_list
            ]
            local_eligibility = {}
            for record in component:
                local_eligibility[record.record_id] = [
                    tuple(
                        local_index[pool_index]
                        for pool_index in record_pools[record.record_id][
                            violation.index
                        ]
                    )
                    for violation in record.violations
                ]
            local_plans = self._solve_variable_records(
                component, local_permits, local_capacity, local_eligibility
            )
            cursors = {}
            for record in sorted(component, key=lambda item: item.key):
                allocation = local_plans.get(record.record_id)
                if allocation is None:
                    continue
                plans[record.record_id] = self._expand_allocation(
                    record,
                    allocation,
                    component_pool_list,
                    pools,
                    capacity,
                    permit_used,
                )
        return plans

    @staticmethod
    def _expand_allocation(
        record, allocation, component_pool_list, pools, capacity, permit_used
    ):
        """Map pooled permit usage back to concrete permit ids.

        Within a pool, quotas are consumed in permit-id order.  This is
        deterministic and ignores the caller's permit ordering.
        """
        by_violation = []
        for local_permit_index in allocation.by_violation:
            pool_index = component_pool_list[local_permit_index]
            permit_index = None
            for candidate in pools.ordered_members[pool_index]:
                if permit_used.get(candidate, 0) < capacity[candidate]:
                    permit_index = candidate
                    break
            if permit_index is None:
                raise AdjudicationError(
                    "internal error: pooled permit capacity exhausted"
                )
            permit_used[permit_index] = permit_used.get(permit_index, 0) + 1
            by_violation.append(permit_index)
        uses = [0] * len(capacity)
        for permit_index in by_violation:
            uses[permit_index] += 1
        return _Allocation(tuple(uses), tuple(by_violation), allocation.key)

    def _pool_permits(self, records, permits, eligibility):
        signatures = []
        membership = []
        representatives = []
        ordered_members = []
        by_signature = {}
        for permit_index, permit in enumerate(permits):
            covering = set()
            for record in records:
                for violation_index, eligible in enumerate(
                    eligibility[record.record_id]
                ):
                    if permit_index in eligible:
                        covering.add((record.record_id, violation_index))
            signature = (
                tuple(sorted(permit.path, key=_stable_key)),
                _stable_key(permit.rule),
                _stable_key(permit.code),
                None
                if permit.schema_path is None
                else _path_key(permit.schema_path),
                tuple(sorted(covering)),
            )
            if signature in by_signature:
                pool_index = by_signature[signature]
                membership.append(pool_index)
                ordered_members[pool_index].append(permit_index)
            else:
                pool_index = len(signatures)
                by_signature[signature] = pool_index
                signatures.append(signature)
                representatives.append(permit)
                membership.append(pool_index)
                ordered_members.append([permit_index])
        record_pools = {}
        for record in records:
            record_pools[record.record_id] = [
                tuple(
                    membership[permit_index]
                    for permit_index in eligibility[record.record_id][
                        violation.index
                    ]
                )
                for violation in record.violations
            ]
        return (
            _PermitPools(
                signatures,
                membership,
                representatives,
                [sorted(members) for members in ordered_members],
            ),
            record_pools,
        )

    @staticmethod
    def _record_components(records, record_pools, pool_count):
        parent = list(range(len(records)))

        def find(index):
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        def union(left, right):
            left_root = find(left)
            right_root = find(right)
            if left_root != right_root:
                parent[max(left_root, right_root)] = min(left_root, right_root)

        owner = {}
        for record_index, record in enumerate(records):
            for eligible in record_pools[record.record_id]:
                for pool_index in eligible:
                    if pool_index in owner:
                        union(record_index, owner[pool_index])
                    else:
                        owner[pool_index] = record_index
        groups = {}
        for record_index, record in enumerate(records):
            groups.setdefault(find(record_index), []).append(record)
        return [groups[key] for key in sorted(groups)]

    def _solve_variable_records(self, records, permits, capacity, eligibility):
        """Find a globally optimal allocation.

        Records are fixed in stable-id order.  The dynamic programme state is
        the tuple of remaining permit capacities, which makes the result
        independent of the caller's input order.
        """
        if len(records) > 20 or len(permits) > 12:
            return self._solve_variable_records_branch_and_bound(
                records, permits, capacity, eligibility
            )
        ordered = sorted(records, key=lambda record: record.key)
        allocation_cache = {}

        def allocations(record, remaining):
            cache_key = (record.record_id, remaining)
            if cache_key in allocation_cache:
                return allocation_cache[cache_key]

            violations = list(record.violations)
            violation_order = sorted(
                range(len(violations)),
                key=lambda index: (
                    len(eligibility[record.record_id][index]),
                    violations[index].key,
                ),
            )
            result = {}
            used = [0] * len(permits)
            assignment = [None] * len(violations)

            def assign(position):
                if position == len(violation_order):
                    uses = tuple(used)
                    key = self._allocation_key(
                        record, violations, assignment, permits
                    )
                    previous = result.get(uses)
                    if previous is None or key < previous.key:
                        result[uses] = _Allocation(
                            uses, tuple(assignment), key
                        )
                    return
                violation_index = violation_order[position]
                for permit_index in eligibility[record.record_id][violation_index]:
                    if remaining[permit_index] - used[permit_index] <= 0:
                        continue
                    used[permit_index] += 1
                    assignment[violation_index] = permit_index
                    assign(position + 1)
                    used[permit_index] -= 1
                    assignment[violation_index] = None

            assign(0)
            retained = {}
            for allocation in result.values():
                dominated = False
                for other in result.values():
                    if other is allocation:
                        continue
                    if all(
                        a <= b
                        for a, b in zip(other.uses, allocation.uses)
                    ) and (
                        other.uses != allocation.uses
                        or other.key <= allocation.key
                    ):
                        dominated = True
                        break
                if not dominated:
                    retained[allocation.uses] = allocation
            allocations = sorted(retained.values(), key=lambda item: item.key)
            allocation_cache[cache_key] = allocations
            return allocations

        # Forward dynamic programming: states maps the remaining capacities
        # after the records seen so far to the best plan for that state.
        states = {capacity: _Plan(0, 0, (), (), ())}
        for record in ordered:
            next_states = {}
            for remaining, suffix in states.items():
                reject = _Plan(
                    suffix.count,
                    suffix.uses,
                    suffix.selection + (0,),
                    suffix.approval_key,
                    suffix.choices,
                )
                current = next_states.get(remaining)
                if current is None or _plan_is_better(reject, current):
                    next_states[remaining] = reject

                for allocation in allocations(record, remaining):
                    new_remaining = list(remaining)
                    for permit_index, count in enumerate(allocation.uses):
                        new_remaining[permit_index] -= count
                    new_remaining = tuple(new_remaining)
                    candidate = _Plan(
                        suffix.count + 1,
                        suffix.uses + len(record.violations),
                        suffix.selection + (1,),
                        suffix.approval_key + allocation.key,
                        suffix.choices + ((record, allocation),),
                    )
                    current = next_states.get(new_remaining)
                    if current is None or _plan_is_better(candidate, current):
                        next_states[new_remaining] = candidate
            states = self._prune_states(next_states)

        best = None
        for plan in states.values():
            if _plan_is_better(plan, best):
                best = plan
        return {record.record_id: allocation for record, allocation in best.choices}

    @staticmethod
    def _prune_states(states):
        """Drop states that cannot lead to a better result.

        A state dominates another one when it has at least as many accepted
        records, has spent no more permit uses, and has at least as much
        remaining capacity for every permit.  A strictly larger capacity with
        an equal count and use total is not enough, because a smaller past use
        total may still win the secondary objective.
        """
        if len(states) < 2:
            return states
        ordered = sorted(
            states.items(),
            key=lambda item: (
                -item[1].count,
                item[1].uses,
                tuple(-value for value in item[0]),
                _path_key(item[0]),
            ),
        )
        kept = []
        for remaining, plan in ordered:
            dominated = False
            for other_remaining, other_plan in kept:
                if other_plan.count < plan.count:
                    continue
                if other_plan.uses > plan.uses:
                    continue
                if not all(a >= b for a, b in zip(other_remaining, remaining)):
                    continue
                dominated = True
                break
            if not dominated:
                kept.append((remaining, plan))
        return dict(kept)

    def _solve_variable_records_branch_and_bound(
        self, records, permits, capacity, eligibility, node_budget=200000
    ):
        """Exact search for larger, sparse components.

        The search optimises the same objective as the dynamic programme and
        explores records and permit choices in their stable order, so equal
        optima resolve identically.  A deterministic node budget keeps
        pathological batches responsive; when it is exhausted, the best
        incumbent found so far is returned.
        """
        ordered = sorted(records, key=lambda record: record.key)
        remaining_capacity = tuple(capacity)
        best = {"plan": None}
        nodes = [0]

        def search(index, capacity_left, count, uses, selection, approval_key, choices):
            nodes[0] += 1
            if nodes[0] > node_budget:
                raise _NodeBudgetExhausted
            if best["plan"] is not None:
                upper = count + len(ordered) - index
                if upper < best["plan"].count:
                    return
                if upper == best["plan"].count and uses > best["plan"].uses:
                    return
            if index == len(ordered):
                candidate = _Plan(count, uses, selection, approval_key, choices)
                if _plan_is_better(candidate, best["plan"]):
                    best["plan"] = candidate
                return

            record = ordered[index]
            # Try acceptance first: it is the primary objective.
            for allocation in self._record_allocations(
                record, permits, capacity_left, eligibility
            ):
                new_capacity = tuple(
                    left - used
                    for left, used in zip(capacity_left, allocation.uses)
                )
                search(
                    index + 1,
                    new_capacity,
                    count + 1,
                    uses + len(record.violations),
                    selection + (1,),
                    approval_key + allocation.key,
                    choices + ((record, allocation),),
                )
            search(
                index + 1,
                capacity_left,
                count,
                uses,
                selection + (0,),
                approval_key,
                choices,
            )

        try:
            search(0, remaining_capacity, 0, 0, (), (), ())
        except _NodeBudgetExhausted:
            pass
        if best["plan"] is None:
            return {}
        return {
            record.record_id: allocation
            for record, allocation in best["plan"].choices
        }

    @staticmethod
    def _record_allocations(record, permits, capacity, eligibility):
        result = {}
        used = [0] * len(permits)
        assignment = [None] * len(record.violations)
        order = sorted(
            range(len(record.violations)),
            key=lambda index: (
                len(eligibility[record.record_id][index]),
                record.violations[index].key,
            ),
        )

        def assign(position):
            if position == len(order):
                key = BatchAdjudicator._allocation_key(
                    record, record.violations, assignment, permits
                )
                uses = tuple(used)
                previous = result.get(uses)
                if previous is None or key < previous.key:
                    result[uses] = _Allocation(uses, tuple(assignment), key)
                return
            violation_index = order[position]
            for permit_index in eligibility[record.record_id][violation_index]:
                if capacity[permit_index] - used[permit_index] <= 0:
                    continue
                used[permit_index] += 1
                assignment[violation_index] = permit_index
                assign(position + 1)
                used[permit_index] -= 1
                assignment[violation_index] = None

        assign(0)
        return sorted(result.values(), key=lambda item: item.key)

    @staticmethod
    def _allocation_key(record, violations, assignment, permits):
        key = []
        for violation_index in sorted(
            range(len(violations)),
            key=lambda index: violations[index].key,
        ):
            permit_index = assignment[violation_index]
            key.append(
                (
                    violations[violation_index].key,
                    _stable_key(permits[permit_index].permit_id),
                )
            )
        return tuple(key)

    @staticmethod
    def _build_approvals(record, allocation, permits, permit_index):
        result = []
        for violation in record.violations:
            permit = permits[allocation.by_violation[violation.index]]
            message = None
            template = errors.BasicErrorHandler.messages.get(violation.error.code)
            if template is not None:
                try:
                    message = template.format(
                        *violation.error.info,
                        constraint=violation.error.constraint,
                        field=violation.error.field,
                        value=violation.error.value,
                    )
                except (IndexError, KeyError, ValueError):
                    pass
            result.append(
                Approval(
                    {
                        "record_id": record.record_id,
                        "warehouse": record.warehouse,
                        "permit_id": permit.permit_id,
                        "document_path": violation.path,
                        "schema_path": violation.schema_path,
                        "rule": violation.rule,
                        "code": violation.error.code,
                        "constraint": violation.error.constraint,
                        "value": violation.error.value,
                        "message": message,
                        "context": [
                            _error_summary(error) for error in violation.context
                        ],
                        "error": violation.error,
                        "permit": permit,
                    }
                )
            )
        result.sort(
            key=lambda item: (
                _path_key(item["document_path"]),
                _stable_key(item["rule"]),
                item["code"],
                _stable_key(item["permit_id"]),
            )
        )
        return result

    def _build_receipt(self, records, permits, permit_usage, eligibility):
        receipt = AdjudicationReceipt()
        receipt["accepted"] = [
            record.record_id for record in records if record.accepted
        ]
        receipt["rejected"] = [
            self._rejection(record, eligibility)
            for record in records
            if not record.accepted
        ]
        approvals = []
        for record in records:
            approvals.extend(record.approvals)
        approvals.sort(
            key=lambda item: (
                _stable_key(item["record_id"]),
                _path_key(item["document_path"]),
                _stable_key(item["rule"]),
                item["code"],
                _stable_key(item["permit_id"]),
            )
        )
        receipt["approvals"] = approvals
        receipt["permit_usage"] = {
            permit.permit_id: permit_usage.get(permit.permit_id, 0)
            for permit in permits
        }
        receipt["records"] = {
            record.record_id: self._record_result(record) for record in records
        }
        return receipt

    def _record_result(self, record):
        result = RecordResult(
            {
                "record_id": record.record_id,
                "warehouse": record.warehouse,
                "accepted": record.accepted,
                "violations": [
                    violation.summary() for violation in record.violations
                ],
                "approvals": list(record.approvals),
                "errors": record.native_errors,
                "error_details": [
                    _error_summary(error) for error in record.native_errors
                ],
                "reason": record.reason,
                "message": record.message,
                "document": record.document,
            }
        )
        return result

    def _rejection(self, record, eligibility):
        uncovered = []
        for violation in record.violations:
            if not eligibility[record.record_id][violation.index]:
                uncovered.append(violation.summary())
        result = Rejection(
            {
                "record_id": record.record_id,
                "warehouse": record.warehouse,
                "reason": record.reason,
                "message": record.message,
                "uncovered": uncovered,
                "violations": [
                    violation.summary() for violation in record.violations
                ],
                "errors": record.native_errors,
                "error_details": [
                    _error_summary(error) for error in record.native_errors
                ],
            }
        )
        return result


def adjudicate_batch(records, schema, permits=None, **kwargs):
    """Adjudicate a batch using ``schema`` and pre-approved ``permits``.

    This is a thin convenience wrapper around :class:`BatchAdjudicator`.
    ``permits`` may also be passed as ``special_permits`` or ``approvals`` in
    ``kwargs``.
    """
    if permits is None:
        permits = kwargs.pop("special_permits", None)
    if permits is None:
        permits = kwargs.pop("approvals", None)
    if permits is None:
        permits = kwargs.pop("approval_list", None)
    adj_kwargs = {}
    aliases = {
        "record_id_field": "id_field",
        "location_field": "warehouse_field",
        "site_field": "warehouse_field",
    }
    canonical_keys = (
        "id_field",
        "warehouse_field",
        "allow_unknown",
        "normalize",
        "validator",
        "record_warehouses",
        "strip_envelope",
    )
    for alias, canonical in aliases.items():
        if alias in kwargs:
            adj_kwargs[canonical] = kwargs.pop(alias)
    for canonical in canonical_keys:
        if canonical in kwargs:
            adj_kwargs[canonical] = kwargs.pop(canonical)
    if kwargs:
        unknown = ", ".join(sorted(kwargs))
        raise TypeError("unexpected adjudication argument(s): %s" % unknown)

    adjudicator = BatchAdjudicator(schema, permits=permits, **adj_kwargs)
    return adjudicator.adjudicate(records)


adjudicate = adjudicate_batch

# Descriptive aliases for callers that use domain-specific terminology.
SpecialPermit = Permit
Waiver = Permit
OfflineBatchAdjudicator = BatchAdjudicator
OfflineBatchAdjudication = adjudicate_batch
