"""Stage-volume dossier for purchasing records kept as TOML.

A dossier tracks a purchasing rule as it moves through ordered stages
(intake, binding, review, publication).  Every stage may leave three kinds
of evidence:

* a saved stage volume, an actual TOML document that can be reopened through
  the same ``toml`` read port as any other document;
* a stage receipt, stating the work orders, suppliers, fields, values and
  date types actually observed at a stage, optionally signed;
* a stage permit, stating which field changes may be approved at a stage and
  which before/after values are allowed.

Unsigned observations, signed changes without a permit, permits without
observations and permits that cannot be jointly honoured are kept as
distinct states instead of being silently merged into the record.
"""

import datetime
import io
from collections import OrderedDict

import toml
from toml.decoder import InlineTableDict

ROOT_ENTITY = ("_root",)

DATE_OFFSET = "offset"
DATE_LOCAL = "local"
DATE_ONLY = "date"
TIME_ONLY = "time"

STATUS_CARRIED = "carried"
STATUS_APPROVED = "approved"
STATUS_OBSERVED_UNSIGNED = "observed-unsigned"
STATUS_SIGNED_UNPERMITTED = "signed-unpermitted"
STATUS_PERMITTED_UNOBSERVED = "permitted-unobserved"
STATUS_VIOLATION = "violation"


def date_type_of(value):
    """Return the TOML date kind recorded for a decoded value."""
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            return DATE_OFFSET
        return DATE_LOCAL
    if isinstance(value, datetime.date):
        return DATE_ONLY
    if isinstance(value, datetime.time):
        return TIME_ONLY
    return None


class FieldValue(object):
    """A field read back from a volume, with its date kind and table style."""

    def __init__(self, value, date_type=None, style="scalar"):
        self.value = value
        self.date_type = date_type
        self.style = style

    def __eq__(self, other):
        if isinstance(other, FieldValue):
            other = other.value
        return self.value == other

    def __ne__(self, other):
        return not self == other

    def __repr__(self):
        return "FieldValue({!r}, {!r}, {!r})".format(
            self.value, self.date_type, self.style)


class FieldChange(object):
    """A before/after reading of one field at one stage."""

    def __init__(self, stage, entity, field, before, after, status,
                 sources=None):
        self.stage = stage
        self.entity = entity
        self.field = tuple(field)
        self.before = before
        self.after = after
        self.status = status
        self.sources = list(sources) if sources else []

    def __repr__(self):
        return "FieldChange({}, {}, {}, {!r}->{!r}, {})".format(
            self.stage, self.entity, self.field, self.before, self.after,
            self.status)


class ProvenanceEntry(object):
    """Where a field value came from at a stage."""

    def __init__(self, stage, value, date_type, source, certain):
        self.stage = stage
        self.value = value
        self.date_type = date_type
        self.source = source
        self.certain = certain

    def __repr__(self):
        return "ProvenanceEntry({}, {!r}, {}, {})".format(
            self.stage, self.value, self.source, self.certain)


class Conflict(object):
    """Permissions that hold separately but cannot be honoured together."""

    def __init__(self, stage, entity, field, sources, values):
        self.stage = stage
        self.entity = entity
        self.field = tuple(field)
        self.sources = list(sources)
        self.values = list(values)

    def __repr__(self):
        return "Conflict({}, {}, {}, {})".format(
            self.stage, self.entity, self.field, self.values)


class StageVolume(object):
    """A TOML document saved for a stage."""

    def __init__(self, name, stage, text=None, path=None,
                 work_orders=None, inferred=False, label=None):
        self.name = name
        self.stage = stage
        self.text = text
        self.path = path
        self.work_orders = list(work_orders) if work_orders else []
        self.inferred = inferred
        self.label = label or name
        self.uncertain_fields = []
        self._data = None

    def hold_data(self, data):
        self._data = data
        return self

    def load(self, reader=None):
        """Read the volume through the TOML read port."""
        if self._data is not None:
            return self._data
        if self.text is not None:
            self._data = toml.loads(self.text)
        elif reader is not None:
            self._data = toml.loads(reader(self.path))
        else:
            with io.open(self.path, encoding="utf-8") as handle:
                self._data = toml.loads(handle.read())
        return self._data

    def to_toml(self):
        """Render the volume through the TOML write port."""
        if self._data is None:
            self.load()
        return toml.dumps(self._data)

    def reopen(self):
        """Read the rendered volume back through the TOML read port."""
        return toml.loads(self.to_toml())


class FieldObservation(object):
    """One field/value/date-kind fact stated on a receipt."""

    def __init__(self, field, value, date_type=None):
        self.field = tuple(field)
        self.value = value
        self.date_type = date_type


class StageReceipt(object):
    """A stage ticket: covered work, suppliers and observed fields."""

    def __init__(self, receipt_id, stage, work_orders, suppliers,
                 observations, signed=False):
        self.receipt_id = receipt_id
        self.stage = stage
        self.work_orders = list(work_orders)
        self.suppliers = list(suppliers)
        self.observations = list(observations)
        self.signed = signed

    def unresolved_suppliers(self):
        return [s for s in self.suppliers if not isinstance(s, tuple)]


class StagePermit(object):
    """Permission for one field change at one stage."""

    def __init__(self, permit_id, stage, supplier, field,
                 allow_from=None, allow_to=None, source=None):
        self.permit_id = permit_id
        self.stage = stage
        self.supplier = tuple(supplier)
        self.field = tuple(field)
        self.allow_from = None if allow_from is None else list(allow_from)
        self.allow_to = None if allow_to is None else list(allow_to)
        self.source = source or permit_id


def _flatten_table(table, prefix=(), inline=False):
    for key, value in table.items():
        path = prefix + (key,)
        if isinstance(value, dict):
            nested = inline or isinstance(value, InlineTableDict)
            for item in _flatten_table(value, path, nested):
                yield item
        else:
            yield path, FieldValue(value, date_type_of(value),
                                   "inline" if inline else "subtable")


def snapshot_data(data):
    """Flatten decoded TOML into entity key -> field path -> FieldValue."""
    snapshot = OrderedDict()
    root = OrderedDict()
    for key, value in data.items():
        if isinstance(value, list) and value and all(
                isinstance(item, dict) for item in value):
            for index, element in enumerate(value):
                identity = element.get("id", str(index))
                entity = (key, str(identity))
                snapshot[entity] = OrderedDict(_flatten_table(element))
        elif isinstance(value, dict):
            for field, field_value in _flatten_table(value):
                root[(key,) + field] = field_value
        else:
            root[(key,)] = FieldValue(value, date_type_of(value))
    if root:
        snapshot[ROOT_ENTITY] = root
    return snapshot


def _default_reader(path):
    with io.open(path, encoding="utf-8") as handle:
        return handle.read()


class Reconstruction(object):
    """The result of replaying evidence through the ordered stages."""

    def __init__(self, stages):
        self.stages = list(stages)
        self.volumes = OrderedDict()
        self.presumed_volumes = []
        self.snapshots = OrderedDict()
        self.changes = []
        self.changes_by_key = {}
        self.provenance = OrderedDict()
        self.uncertain = []
        self.conflicts = []
        self.interpretation_count = 1
        self.load_count = 0
        self.peak_volumes_held = 0
        self.loaded_names = []

    def get_change(self, stage, entity, field):
        return self.changes_by_key.get((stage, entity, tuple(field)))

    def field_provenance(self, entity, field):
        return self.provenance.get(entity, {}).get(tuple(field), [])

    def final_value(self, entity, field):
        field = tuple(field)
        for stage in reversed(self.stages):
            snapshot = self.snapshots.get(stage, {})
            if entity in snapshot and field in snapshot[entity]:
                return snapshot[entity][field]
        return None

    def reopen(self, volume):
        return volume.reopen()


class Dossier(object):
    """Holds stage evidence and reconstructs what each stage really saw."""

    def __init__(self, stages=None, reader=None, streaming=True):
        self.stages = list(stages) if stages else []
        self._volumes = []
        self._receipts = []
        self._permits = []
        self._reader = reader or _default_reader
        self.streaming = streaming
        self.load_count = 0
        self.held_names = []
        self.peak_held = 0

    def add_volume(self, volume):
        self._volumes.append(volume)
        return volume

    def add_receipt(self, receipt):
        self._receipts.append(receipt)
        return receipt

    def add_permit(self, permit):
        self._permits.append(permit)
        return permit

    def review(self, work_order):
        """Return a dossier scoped to one work order.

        Evidence not bound to the work order is dropped before any file is
        opened, so unrelated same-name suppliers never enter the read set.
        """
        scoped = Dossier(self.stages, self._reader, self.streaming)
        scoped._volumes = [
            volume for volume in self._volumes
            if not volume.work_orders or work_order in volume.work_orders]
        scoped._receipts = [
            receipt for receipt in self._receipts
            if work_order in receipt.work_orders]
        scoped._permits = [
            permit for permit in self._permits
            if self._permit_bound(permit, work_order)]
        return scoped

    def _permit_bound(self, permit, work_order):
        for receipt in self._receipts:
            if receipt.receipt_id == permit.source:
                return work_order in receipt.work_orders
        return True

    def _ordered_stages(self):
        stages = list(self.stages)
        for evidence in self._volumes + self._receipts + self._permits:
            if evidence.stage not in stages:
                stages.append(evidence.stage)
        return stages

    def _anchor_map(self):
        anchors = OrderedDict()
        for volume in self._volumes:
            if not volume.inferred and volume.stage not in anchors:
                anchors[volume.stage] = volume
        return anchors

    def _permit_index(self):
        index = {}
        for permit in self._permits:
            index.setdefault(
                (permit.stage, permit.supplier, permit.field),
                []).append(permit)
        return index

    def _receipt_index(self):
        index = {}
        for receipt in self._receipts:
            for supplier in receipt.suppliers:
                for observation in receipt.observations:
                    index.setdefault(
                        (receipt.stage, supplier, observation.field),
                        []).append((receipt, observation))
        return index

    def _open(self, volume):
        """Read one real volume through the TOML read port once."""
        if volume._data is not None:
            return volume._data
        self.load_count += 1
        if volume.text is not None:
            data = toml.loads(volume.text)
        else:
            data = toml.loads(self._reader(volume.path))
        if self.streaming:
            self.peak_held = max(self.peak_held, 1)
            return data
        volume.hold_data(data)
        if volume.name not in self.held_names:
            self.held_names.append(volume.name)
        self.peak_held = max(self.peak_held, len(self.held_names))
        return data

    def reconstruct(self):
        stages = self._ordered_stages()
        anchors = self._anchor_map()
        anchor_snapshots = self._anchor_snapshots(anchors)
        resolutions = self._resolutions(anchor_snapshots)
        reports = [
            self._walk(stages, anchors, anchor_snapshots, resolution, index)
            for index, resolution in enumerate(resolutions)]
        primary = reports[0]
        primary.interpretation_count = len(reports)
        for report in reports[1:]:
            primary.presumed_volumes.extend(report.presumed_volumes)
            primary.uncertain.extend(report.uncertain)
        primary.conflicts = self._find_conflicts(anchors,
                                                  primary.snapshots)
        primary.load_count = self.load_count
        primary.peak_volumes_held = self.peak_held
        primary.loaded_names = list(self.held_names)
        return primary

    def _anchor_snapshots(self, anchors):
        snapshots = OrderedDict()
        for stage, volume in anchors.items():
            snapshots[stage] = snapshot_data(self._open(volume))
            if self.streaming:
                volume._data = None
        return snapshots

    def _resolutions(self, anchor_snapshots):
        known = []
        names = {}
        for snapshot in anchor_snapshots.values():
            for entity, fields in snapshot.items():
                if entity not in known:
                    known.append(entity)
                name_field = fields.get(("name",))
                if name_field is not None:
                    names[entity] = name_field.value
        ambiguous = OrderedDict()
        for receipt in self._receipts:
            for supplier in receipt.unresolved_suppliers():
                candidates = [entity for entity in known
                              if names.get(entity) == supplier]
                if candidates:
                    ambiguous[(receipt.receipt_id, supplier)] = candidates
        if not ambiguous:
            return [{}]
        keys = list(ambiguous.keys())
        choices = [ambiguous[key] for key in keys]
        resolutions = []
        self._enumerate(choices, 0, {}, keys, resolutions)
        return resolutions

    def _enumerate(self, choices, index, picked, keys, resolutions):
        if index == len(choices):
            resolutions.append(dict(picked))
            return
        for candidate in choices[index]:
            picked[keys[index]] = candidate
            self._enumerate(choices, index + 1, picked, keys, resolutions)
        picked.pop(keys[index], None)

    def _walk(self, stages, anchors, anchor_snapshots, resolution,
              interpretation):
        report = Reconstruction(stages)
        permits = self._permit_index()
        receipts = self._receipt_index()
        ambiguous_receipts = {key[0] for key in resolution}
        previous = {}
        for stage in stages:
            snapshot = OrderedDict(
                (entity, OrderedDict(fields))
                for entity, fields in previous.items())
            sources = {}
            for entity, fields in snapshot.items():
                for field in fields:
                    sources[(entity, field)] = "carried"
            observed = anchor_snapshots.get(stage)
            observed_keys = set()
            if observed is not None:
                self._overlay(snapshot, observed, sources,
                              anchors[stage].name)
                for entity, fields in observed.items():
                    for field in fields:
                        observed_keys.add((entity, field))
                report.volumes[stage] = anchors[stage]
            self._apply_receipts(stage, snapshot, sources, resolution,
                                 observed_keys)
            if observed is None:
                self._presumed_volume(stage, snapshot, sources,
                                      ambiguous_receipts, interpretation,
                                      report)
            self._record_changes(stage, previous, snapshot, receipts,
                                 permits, sources, observed_keys, report)
            self._record_permit_only_changes(stage, previous, snapshot,
                                             permits, report)
            ambiguous_receipts = {key[0] for key in resolution}
            self._record_provenance(stage, snapshot, sources,
                                    ambiguous_receipts, report)
            report.snapshots[stage] = snapshot
            previous = snapshot
        return report

    def _overlay(self, snapshot, observed, sources, source_name):
        for entity, fields in observed.items():
            target = snapshot.setdefault(entity, OrderedDict())
            for field, field_value in fields.items():
                target[field] = field_value
                sources[(entity, field)] = source_name

    def _apply_receipts(self, stage, snapshot, sources, resolution,
                        observed_keys):
        for receipt in self._receipts:
            if receipt.stage != stage:
                continue
            for supplier in receipt.suppliers:
                entity = resolution.get(
                    (receipt.receipt_id, supplier), supplier)
                if not isinstance(entity, tuple):
                    continue
                target = snapshot.setdefault(entity, OrderedDict())
                for observation in receipt.observations:
                    target[observation.field] = FieldValue(
                        observation.value, observation.date_type)
                    sources[(entity, observation.field)] = \
                        receipt.receipt_id
                    observed_keys.add((entity, observation.field))

    def _presumed_volume(self, stage, snapshot, sources,
                         ambiguous_receipts, interpretation, report):
        data = self._snapshot_to_data(snapshot)
        label = "presumed {} #{}".format(stage, interpretation + 1)
        volume = StageVolume(
            "presumed-{}-{}".format(stage, interpretation + 1),
            stage, inferred=True, label=label)
        volume.hold_data(data)
        volume.uncertain_fields = [
            (entity, field) for entity, fields in snapshot.items()
            for field in fields
            if sources.get((entity, field)) in ambiguous_receipts]
        report.presumed_volumes.append(volume)
        report.uncertain.append((stage, volume.label,
                                 list(volume.uncertain_fields)))
        return volume

    def _snapshot_to_data(self, snapshot):
        data = OrderedDict()
        for entity, fields in snapshot.items():
            if entity == ROOT_ENTITY:
                for field, value in fields.items():
                    self._assign_path(data, field, value.value)
                continue
            table_name, identity = entity
            bucket = data.setdefault(table_name, [])
            element = OrderedDict()
            element["id"] = identity
            for field, value in fields.items():
                self._assign_path(element, field, value.value)
            bucket.append(element)
        return data

    def _assign_path(self, target, path, value):
        for part in path[:-1]:
            target = target.setdefault(part, OrderedDict())
        target[path[-1]] = value

    def _record_changes(self, stage, previous, snapshot, receipts, permits,
                        sources, observed_keys, report):
        for entity, fields in snapshot.items():
            prior = previous.get(entity, {})
            for field, current in fields.items():
                old = prior.get(field)
                if old is not None and old == current:
                    status = STATUS_CARRIED
                else:
                    status = self._classify(
                        stage, entity, field, old, current, receipts,
                        permits, (entity, field) in observed_keys)
                change = FieldChange(
                    stage, entity, field,
                    None if old is None else old.value,
                    current.value, status,
                    [sources.get((entity, field), stage)])
                report.changes.append(change)
                report.changes_by_key[(stage, entity, field)] = change

    def _record_permit_only_changes(self, stage, previous, snapshot,
                                    permits, report):
        for (permit_stage, entity, field), permit_list in permits.items():
            if permit_stage != stage:
                continue
            if (stage, entity, field) in report.changes_by_key:
                continue
            prior = previous.get(entity, {})
            old = prior.get(field)
            change = FieldChange(
                stage, entity, field,
                None if old is None else old.value, None,
                STATUS_PERMITTED_UNOBSERVED,
                [permit.permit_id for permit in permit_list])
            report.changes.append(change)
            report.changes_by_key[(stage, entity, field)] = change

    def _classify(self, stage, entity, field, old, current, receipts,
                  permits, actually_observed):
        matched = receipts.get((stage, entity, field), [])
        relevant_permits = permits.get((stage, entity, field), [])
        if not actually_observed and relevant_permits:
            return STATUS_PERMITTED_UNOBSERVED
        signed = any(receipt.signed for receipt, _ in matched)
        permitted = self._permit_allows(relevant_permits, old, current)
        if signed and permitted:
            return STATUS_APPROVED
        if signed and relevant_permits:
            return STATUS_VIOLATION
        if signed:
            return STATUS_SIGNED_UNPERMITTED
        return STATUS_OBSERVED_UNSIGNED

    def _permit_allows(self, relevant_permits, old, current):
        if not relevant_permits:
            return False
        for permit in relevant_permits:
            from_ok = permit.allow_from is None or (
                old is not None and old.value in permit.allow_from)
            to_ok = permit.allow_to is None or \
                current.value in permit.allow_to
            if from_ok and to_ok:
                return True
        return False

    def _record_provenance(self, stage, snapshot, sources,
                           ambiguous_receipts, report):
        for entity, fields in snapshot.items():
            entity_chain = report.provenance.setdefault(
                entity, OrderedDict())
            for field, value in fields.items():
                source = sources.get((entity, field), stage)
                certain = source not in ambiguous_receipts
                entity_chain.setdefault(field, []).append(
                    ProvenanceEntry(stage, value.value, value.date_type,
                                    source, certain))

    def _find_conflicts(self, anchors, snapshots):
        grouped = OrderedDict()
        for permit in self._permits:
            grouped.setdefault(
                (permit.stage, permit.supplier, permit.field),
                []).append(permit)
        conflicts = []
        for (stage, entity, field), permit_list in grouped.items():
            targets = set()
            for permit in permit_list:
                if permit.allow_to:
                    targets.update(permit.allow_to)
            if len(targets) <= 1:
                continue
            sources = [permit.source for permit in permit_list]
            values = list(targets)
            actual = snapshots.get(stage, {}).get(entity, {}).get(field)
            if actual is not None and stage in anchors:
                sources.append(anchors[stage].name)
                if actual.value not in values:
                    values.append(actual.value)
            conflicts.append(Conflict(stage, entity, field, sources,
                                      values))
        return conflicts


def _render_value(value):
    if isinstance(value, (datetime.datetime, datetime.date,
                          datetime.time)):
        rendered = value.isoformat()
        if isinstance(value, datetime.datetime) and value.tzinfo and \
                rendered.endswith("+00:00"):
            rendered = rendered[:-6] + "Z"
        return rendered
    return repr(value)


def _render_volume(path):
    volume = StageVolume(path, path, path=path)
    data = volume.load()
    lines = [path]
    for entity, fields in snapshot_data(data).items():
        lines.append("  " + ".".join(part for part in entity if part))
        for field, value in fields.items():
            kind = value.date_type or value.style
            lines.append("    {} = {} [{}]".format(
                ".".join(field), _render_value(value.value), kind))
    return "\n".join(lines)


def main(argv=None):
    import sys
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        sys.stderr.write(
            "usage: python -m toml.dossier VOLUME [VOLUME ...]\n")
        return 2
    for path in argv:
        sys.stdout.write(_render_volume(path) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
