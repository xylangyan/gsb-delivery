import copy
import json
from collections import deque


class ViewError(Exception):
    pass


class BlockerReport(dict):

    def __init__(self, view, needed, stuck_views, stuck_rows, buffered_rows,
                 buffered_range, capacity, stuck_row_numbers=None,
                 buffered_row_numbers=None):
        super().__init__(
            view=view,
            needed=needed,
            stuck_views=list(stuck_views),
            stuck_rows=list(stuck_rows),
            buffered_rows=list(buffered_rows),
            buffered_range=list(buffered_range),
            capacity=capacity,
            stuck_row_numbers=list(stuck_row_numbers or []),
            buffered_row_numbers=list(buffered_row_numbers or []),
        )

    @property
    def view(self):
        return self['view']

    @property
    def needed(self):
        return self['needed']

    @property
    def stuck_views(self):
        return self['stuck_views']

    @property
    def stuck_rows(self):
        return self['stuck_rows']

    @property
    def buffered_rows(self):
        return self['buffered_rows']

    @property
    def buffered_range(self):
        return self['buffered_range']

    @property
    def capacity(self):
        return self['capacity']

    @property
    def stuck_row_numbers(self):
        return self['stuck_row_numbers']

    @property
    def buffered_row_numbers(self):
        return self['buffered_row_numbers']

    def to_dict(self):
        return dict(self)


class BufferOverflowError(ViewError):

    def __init__(self, report):
        self.report = report
        self.view = report.view
        self.stuck_views = report.stuck_views
        self.stuck_rows = report.stuck_rows
        self.buffered_rows = report.buffered_rows
        self.buffered_range = report.buffered_range
        self.needed_row = report.needed
        self.capacity = report.capacity
        self.stuck_row_numbers = report.stuck_row_numbers
        self.buffered_row_numbers = report.buffered_row_numbers
        super().__init__(
            'view {!r} is stuck: it needs {} but view(s) {} still hold {}; '
            'buffer contains {} ({} rows buffered, capacity={})'.format(
                self.view, self.needed_row,
                ', '.join(repr(name) for name in self.stuck_views),
                ', '.join(self.stuck_rows) if self.stuck_rows else '<none>',
                ', '.join(self.buffered_rows) if self.buffered_rows else '<empty>',
                len(self.buffered_rows), self.capacity)
        )


class ReleasedCheckpointError(ViewError):
    pass


class UnknownColumnError(ViewError):
    pass


class _ColumnRegistration:

    def __init__(self, resource, position, title, name,
                 type=None, format=None, checked=None):
        self.resource = resource
        self.position = position
        self.title = title
        self.name = name
        self.type = type
        self.format = format
        self.checked = checked
        self.inferred = {}

    def descriptor(self):
        ret = {
            'name': self.name,
            'title': self.title,
            'position': self.position,
            'type': self.type or 'string',
            'format': self.format or 'default',
        }
        if self.checked is not None:
            ret['checked'] = self.checked
        return ret

    def __repr__(self):
        return 'ColumnRegistration({!r}, {!r}, {!r}, {!r})'.format(
            self.resource, self.position, self.name, self.type)


class ColumnRegistry:
    """Identity map for physical columns.

    A column is identified by ``(resource, position)`` and never by its title.
    Two resources may use the same title without sharing a registration; two
    columns inside one resource may carry the same title and still stay
    distinct because their positions differ.
    """

    def __init__(self, case_sensitive=False, deduplicate_format=' ({})'):
        self.case_sensitive = case_sensitive
        self.deduplicate_format = deduplicate_format
        self.by_resource = {}

    def register(self, resource, position, title, name=None,
                 type=None, format=None, checked=None):
        key = (resource, position)
        registration = self.by_resource.get(key)
        if registration is None:
            if name is None:
                name = self._unique_name(
                    resource, title, position, title if self.case_sensitive else title.lower()
                )
            registration = _ColumnRegistration(
                resource, position, title, name, type, format, checked)
            self.by_resource[key] = registration
        else:
            if title is not None:
                registration.title = title
            if name is not None:
                registration.name = name
        if type is not None:
            registration.type = type
        if format is not None:
            registration.format = format
        if checked is not None:
            registration.checked = checked
        return registration

    def _unique_name(self, resource, title, position, key):
        existing = [
            registration for (resource_, _), registration
            in self.by_resource.items()
            if resource_ == resource and _ < position
        ]
        keys = [
            registration.name if self.case_sensitive else registration.name.lower()
            for registration in existing
        ]
        if key not in keys:
            return title
        index = 1
        while True:
            candidate = title + self.deduplicate_format.format(index)
            candidate_key = candidate if self.case_sensitive else candidate.lower()
            if candidate_key not in keys:
                return candidate
            index += 1

    def register_headers(self, resource, headers, types=None, checked=None):
        ret = []
        seen = []
        counts = {}
        for position, title in enumerate(headers, start=1):
            key = title if self.case_sensitive else title.lower()
            counts[key] = counts.get(key, 0) + 1
            seen.append((position, title, key))
            type_ = format_ = None
            if types is not None:
                type_, format_ = types[position - 1]
            ret.append(self.register(resource, position, title,
                                     type=type_, format=format_, checked=checked))
        # Title collisions inside one resource get positional names. Both
        # sides of a collision are renamed, matching dataflows' existing
        # duplicate-header convention.
        for key, count in counts.items():
            if count > 1:
                index = 1
                for position, title, column_key in seen:
                    if column_key == key:
                        registration = self.by_resource[(resource, position)]
                        registration.name = title + self.deduplicate_format.format(index)
                        index += 1
        return ret

    def get(self, resource, position):
        return self.by_resource.get((resource, position))

    def by_name(self, resource, name):
        for (resource_, _), registration in self.by_resource.items():
            if resource_ == resource and registration.name == name:
                return registration
        return None

    def for_resource(self, resource):
        return [
            registration for (resource_, position), registration
            in sorted(self.by_resource.items(), key=lambda item: item[0][1])
            if resource_ == resource
        ]

    def schema(self, resource, positions=None):
        registrations = self.for_resource(resource)
        if positions is not None:
            registrations = [
                registration for registration in registrations
                if registration.position in positions
            ]
        return {
            'fields': [
                {
                    'name': registration.name,
                    'title': registration.title,
                    'position': registration.position,
                    'type': registration.type or 'string',
                    'format': registration.format or 'default',
                }
                for registration in registrations
            ],
            'missingValues': [''],
        }


class SourceContract:
    """Revisioned source contract.

    ``inference`` says which physical columns may be typed from the header
    sample.  It can be a bool (all resources), a mapping of resource to bool,
    a sequence of positions per resource, or a mapping of position to bool.
    ``sample_size`` bounds how many physical records may be inspected for
    inference.  ``fields`` pins field properties by ``(resource, position)``.
    """

    def __init__(self, revision=0, inference=None, fields=None, metadata=None,
                 sample_size=None):
        self.revision = revision
        self.inference = copy.deepcopy(inference)
        self.fields = copy.deepcopy(fields or {})
        self.metadata = copy.deepcopy(metadata or {})
        self.sample_size = sample_size

    def allows_inference(self, resource, position):
        policy = self.inference
        if policy is None:
            return False
        if isinstance(policy, bool):
            return policy
        if isinstance(policy, (list, tuple, set)):
            return position in policy
        if isinstance(policy, dict):
            if resource not in policy:
                return False
            resource_policy = policy[resource]
            if isinstance(resource_policy, bool):
                return resource_policy
            if resource_policy is None:
                return False
            if isinstance(resource_policy, (list, tuple, set)):
                return position in resource_policy
            if isinstance(resource_policy, dict):
                return bool(resource_policy.get(position,
                                                 resource_policy.get(str(position), False)))
        return False

    def field(self, resource, position):
        fields = self.fields
        resource_fields = fields.get(resource, {})
        if isinstance(resource_fields, dict):
            return copy.deepcopy(
                resource_fields.get(position, resource_fields.get(str(position), {})) or {}
            )
        return {}

    def revise(self, revision=None, **changes):
        data = self.to_dict()
        data.update(copy.deepcopy(changes))
        if revision is None:
            revision = int(data.get('revision', 0)) + 1
        data['revision'] = revision
        return SourceContract.from_dict(data)

    def to_dict(self):
        return {
            'revision': self.revision,
            'inference': copy.deepcopy(self.inference),
            'fields': copy.deepcopy(self.fields),
            'metadata': copy.deepcopy(self.metadata),
            'sample_size': self.sample_size,
        }

    @classmethod
    def from_dict(cls, descriptor):
        return cls(
            revision=descriptor.get('revision', 0),
            inference=descriptor.get('inference'),
            fields=descriptor.get('fields'),
            metadata=descriptor.get('metadata'),
            sample_size=descriptor.get('sample_size'),
        )


class PhysicalRecord:

    __slots__ = ('resource', 'physical_row', 'data_row', 'values', 'error')

    def __init__(self, resource, physical_row, data_row, values=None, error=None):
        self.resource = resource
        self.physical_row = physical_row
        self.data_row = data_row
        self.values = values
        self.error = error

    @property
    def label(self):
        return '{}{}'.format(self.resource, self.data_row)

    @property
    def physical_label(self):
        if self.physical_row != self.data_row:
            return '{}{} (physical {})'.format(
                self.resource, self.data_row, self.physical_row)
        return self.label

    def __repr__(self):
        return 'PhysicalRecord({!r}, physical={}, data={}, values={!r})'.format(
            self.resource, self.physical_row, self.data_row, self.values)


class ViewRow(dict):
    """A keyed row which still knows its source position."""

    def __init__(self, mapping, record, view):
        super().__init__(mapping)
        self.record = record
        self.view = view
        self.physical_row = record.physical_row
        self.data_row = record.data_row
        self.resource = record.resource

    @property
    def label(self):
        return self.record.label

    @property
    def physical_label(self):
        return self.record.physical_label


class Checkpoint:

    def __init__(self, view, resource, next_index, released_index, schema,
                 revision, contract, skip):
        self.view = view
        self.resource = resource
        self.next_index = next_index
        self.released_index = released_index
        self.schema = copy.deepcopy(schema)
        self.revision = revision
        self.contract = contract.to_dict()
        self.skip = list(skip)

    @property
    def released(self):
        return self.next_index <= self.released_index

    def to_dict(self):
        return {
            'view': self.view,
            'resource': self.resource,
            'next_index': self.next_index,
            'released_index': self.released_index,
            'schema': copy.deepcopy(self.schema),
            'revision': self.revision,
            'contract': copy.deepcopy(self.contract),
            'skip': list(self.skip),
        }

    def save(self, file):
        with open(file, 'w') as f:
            json.dump(self.to_dict(), f, sort_keys=True)

    @classmethod
    def load(cls, file):
        with open(file) as f:
            return cls.from_dict(json.load(f))

    @classmethod
    def from_dict(cls, descriptor):
        contract = SourceContract.from_dict(descriptor.get('contract', {}))
        ret = cls(
            descriptor['view'], descriptor['resource'],
            descriptor['next_index'], descriptor.get('released_index', 0),
            descriptor.get('schema', {}), descriptor.get('revision', 0),
            contract, descriptor.get('skip', [])
        )
        return ret

    def __repr__(self):
        return 'Checkpoint({!r}, next={}, released={}, revision={})'.format(
            self.view, self.next_index, self.released_index, self.revision)


class _ResourceStream:

    def __init__(self, resource, source, headers=None, physical_start=2,
                 capacity=None):
        self.resource = resource
        self.headers = list(headers) if headers is not None else None
        self.physical_start = physical_start
        self.capacity = capacity
        self.records = deque()
        self.buffer_start = 1
        self.buffer_end = 0
        self.data_count = 0
        self.exhausted = False
        self._source = iter(source)
        self._next_physical = physical_start
        self.sample_records = []
        self.sample_limit = 0
        self._sample_frozen = False

    def ensure_sample(self, limit):
        """Retain a stable prefix for inference.

        The prefix is captured before any view consumes the resource and is
        frozen after the first request, so interleaving cannot change inferred
        types.  It never exceeds the resource's buffer capacity.
        """
        if self._sample_frozen:
            return
        self._sample_frozen = True
        if self.capacity is not None:
            limit = min(limit, self.capacity)
        self.sample_limit = max(self.sample_limit, limit)
        while not self.exhausted and len(self.sample_records) < self.sample_limit:
            record = self.pull()
            if record is None:
                break
            self.sample_records.append(record)

    def pull(self):
        if self.exhausted:
            return None
        try:
            item = next(self._source)
        except StopIteration:
            self.exhausted = True
            return None
        except Exception as error:
            self.data_count += 1
            record = PhysicalRecord(self.resource, self._next_physical,
                                    self.data_count, error=error)
            self._next_physical += 1
            self._append(record)
            return record
        if isinstance(item, PhysicalRecord):
            record = item
            record.resource = self.resource
            self.data_count = max(self.data_count, record.data_row)
            if self.headers is None and record.values is None and \
                    isinstance(record.error, str):
                self.headers = list(record.error)
                record.error = None
                record.values = []
            self._append(record)
            return record
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], int):
            physical, values = item
            self.data_count += 1
            record = PhysicalRecord(self.resource, physical, self.data_count,
                                    values=self._normalize_values(values))
        else:
            self.data_count += 1
            record = PhysicalRecord(self.resource, self._next_physical,
                                    self.data_count, values=self._normalize_values(item))
            self._next_physical += 1
        self._append(record)
        return record

    def _normalize_values(self, item):
        if isinstance(item, dict):
            if self.headers is None:
                self.headers = list(item.keys())
            return [item.get(header) for header in self.headers]
        if item is None:
            return []
        if isinstance(item, (list, tuple)):
            return list(item)
        return [item]

    def _append(self, record):
        if record.data_row is None:
            record.data_row = self.data_count
        if not self.records:
            self.buffer_start = record.data_row
        self.buffer_end = record.data_row
        self.records.append(record)

    def record_at(self, index):
        while not self.exhausted and index > self.buffer_end:
            self.pull()
        offset = index - self.buffer_start
        if 0 <= offset < len(self.records):
            record = self.records[offset]
            if record.data_row == index:
                return record
            for candidate in self.records:
                if candidate.data_row == index:
                    return candidate
        return None

    def has_data(self, index):
        return index <= self.buffer_end or self.exhausted

    def buffered_records(self):
        return list(self.records)

    def trim(self, released_index):
        while self.records and self.records[0].data_row <= released_index:
            self.records.popleft()
        if self.records:
            self.buffer_start = self.records[0].data_row
        else:
            self.buffer_start = released_index + 1

    def range_labels(self):
        records = self.buffered_records()
        if not records:
            return []
        if len(records) == 1:
            return [records[0].label]
        return [records[0].label, records[-1].label]


class View:

    def __init__(self, views, name, resource, positions, schema, revision,
                 contract, skip=None, on_error='raise', strict_types=False):
        self.views = views
        self.name = name
        self.resource = resource
        self.positions = list(positions)
        self.schema = copy.deepcopy(schema)
        self.revision = revision
        self.contract = contract
        self.skip = set(skip or [])
        self.on_error = on_error
        self.strict_types = strict_types
        self.next_index = 1
        self.delivered_index = 0
        self.released_index = 0

    @property
    def stream(self):
        return self.views._streams[self.resource]

    @property
    def fields(self):
        return self.schema['fields']

    @property
    def names(self):
        return [field['name'] for field in self.fields]

    @property
    def field_names(self):
        return self.names

    def __iter__(self):
        return self

    def __next__(self):
        return self.read_one()

    next = __next__

    def read_one(self):
        stream = self.stream
        if self.delivered_index > self.released_index:
            # Advancing means every row already handed out is behind us.
            self.release(self.delivered_index)
        while True:
            if self.next_index in self.skip:
                self._advance_skipped(self.next_index)
                continue
            if not stream.has_data(self.next_index):
                self._check_capacity(self.next_index)
            record = stream.record_at(self.next_index)
            if record is None:
                raise StopIteration
            if record.error is not None:
                if self.on_error == 'skip':
                    self._advance_skipped(self.next_index)
                    continue
                raise record.error
            if not record.values:
                if self.on_error == 'skip':
                    self._advance_skipped(self.next_index)
                    continue
            row = self._make_row(record)
            if self.strict_types and row is None:
                if self.on_error == 'skip':
                    self._advance_skipped(self.next_index)
                    continue
                raise ViewError('view {!r} cannot cast {} at physical row {}'.format(
                    self.name, record.label, record.physical_row))
            self.next_index += 1
            self.delivered_index = record.data_row
            return row

    def read(self, n=None):
        ret = []
        while n is None or len(ret) < n:
            try:
                ret.append(self.read_one())
            except StopIteration:
                break
        return ret

    read_all = read

    def _make_row(self, record):
        mapping = {}
        values = record.values or []
        for field in self.fields:
            position = field['position'] - 1
            value = values[position] if position < len(values) else None
            if self.strict_types:
                try:
                    value = self._cast(value, field)
                except (ValueError, TypeError):
                    # A header-sample guess is never authoritative enough to
                    # rewrite a real source value; keep the original string.
                    value = values[position] if position < len(values) else None
            mapping[field['name']] = value
        return ViewRow(mapping, record, self)

    def _cast(self, value, field):
        if value is None or value == '':
            return None
        if field['type'] == 'integer':
            if isinstance(value, int):
                return value
            return int(value)
        if field['type'] == 'number':
            if isinstance(value, (int, float)):
                return value
            return float(value)
        if field['type'] == 'boolean':
            if isinstance(value, bool):
                return value
            lowered = str(value).lower()
            if lowered in ('true', '1', 'yes'):
                return True
            if lowered in ('false', '0', 'no'):
                return False
            raise ValueError(value)
        if field['type'] in ('string', 'any'):
            return value
        return value

    def _advance_skipped(self, index):
        record = self.stream.record_at(index)
        if record is None:
            raise StopIteration
        self.released_index = max(self.released_index, record.data_row)
        self.next_index += 1

    def _check_capacity(self, index):
        capacity = self.stream.capacity
        if capacity is None:
            return
        self.views._trim(self.resource)
        if self.views._buffer_size(self.resource) >= capacity:
            stream = self.stream
            pending = stream.buffer_end + 1
            if pending > index:
                return
            other_need = any(
                other is not self and other.delivered_index >= other.released_index and
                other.released_index < index and
                (other.next_index <= index or other.delivered_index >= index)
                for other in self.views._views_for(self.resource)
            )
            if not other_need:
                return
            report = self.views.blockers(self, index, pull=False)
            raise BufferOverflowError(report)

    def release(self, row=None):
        """Allow source rows delivered by this view to be discarded.

        ``row`` may be a ViewRow, a physical row number, or a data row index.
        Without an argument the view releases everything it has delivered.
        """
        if row is None:
            target = self.delivered_index
        elif isinstance(row, ViewRow):
            target = row.record.data_row
        elif isinstance(row, int):
            target = row
        else:
            raise TypeError('release() expects a row, physical row number, or data row index')
        if target > self.delivered_index:
            raise ViewError(
                'view {!r} cannot release row {} before delivering it'.format(
                    self.name, target))
        self.released_index = max(self.released_index, target)
        self.views._trim(self.resource)

    def release_all(self):
        self.release(self.delivered_index)

    def checkpoint(self, name=None, file=None):
        if self.next_index <= self.released_index:
            raise ReleasedCheckpointError(
                'view {!r} checkpoint at {} is already released'.format(
                    self.name, self.next_index))
        cp = Checkpoint(
            name or self.name, self.resource, self.next_index,
            self.released_index, self.schema, self.revision, self.contract,
            self.skip
        )
        if file is not None:
            cp.save(file)
        return cp

    def resume(self, checkpoint):
        return self.views.resume(checkpoint, name=self.name)

    def blockers(self, row=None):
        target = self.next_index if row is None else row
        return self.views.blockers(self, target)

    def __repr__(self):
        return 'View({!r}, resource={!r}, next={}, delivered={}, released={})'.format(
            self.name, self.resource, self.next_index, self.delivered_index,
            self.released_index)


class Views:
    """A single-pass source split into independent, releasable views."""

    def __init__(self, capacity=None, contract=None):
        self.capacity = capacity
        self.contract = contract or SourceContract()
        self.registry = ColumnRegistry()
        self._streams = {}
        self._views = {}

    def add_resource(self, resource, source, headers=None, physical_start=2,
                     capacity=None):
        if resource in self._streams:
            raise ViewError('resource {!r} already registered'.format(resource))
        stream = _ResourceStream(
            resource, source, headers=headers, physical_start=physical_start,
            capacity=self.capacity if capacity is None else capacity
        )
        self._streams[resource] = stream
        return stream

    register_resource = add_resource

    def register_headers(self, resource, headers=None, types=None, checked=True):
        stream = self._streams[resource]
        if headers is not None:
            stream.headers = list(headers)
        return self.registry.register_headers(
            resource, stream.headers, types=types, checked=checked)

    def register_column(self, resource, position, title=None, name=None,
                        type=None, format=None, checked=True):
        registration = self.registry.get(resource, position)
        if registration is not None:
            if title is None:
                title = registration.title
            if name is None:
                name = registration.name
        elif title is None and self._streams.get(resource) is not None and \
                self._streams[resource].headers is not None:
            title = self._streams[resource].headers[position - 1]
        if title is None:
            raise UnknownColumnError(
                'no title registered for resource {!r} position {}'.format(
                    resource, position))
        return self.registry.register(resource, position, title, name,
                                      type=type, format=format,
                                      checked=checked)

    def view(self, name, resource=None, fields=None, positions=None,
             revision=None, contract=None, skip=None, on_error='raise',
             strict_types=False, from_checkpoint=None):
        if resource is None:
            if len(self._streams) == 1:
                resource = next(iter(self._streams))
            else:
                raise ViewError('resource must be specified when there are several resources')
        if resource not in self._streams:
            raise ViewError('unknown resource {!r}'.format(resource))
        self._ensure_headers(resource)
        if from_checkpoint is not None:
            return self.resume(from_checkpoint, name=name, on_error=on_error,
                               strict_types=strict_types)
        if revision is not None:
            if contract is None:
                raise ViewError('revision requires its contract')
            view_contract = contract
            if view_contract.revision != revision:
                raise ViewError('contract revision mismatch')
        else:
            view_contract = contract or self.contract
            revision = view_contract.revision
        chosen = self._resolve_positions(resource, fields=fields, positions=positions)
        schema = self.registry.schema(resource, positions=chosen)
        field_by_position = {field['position']: field for field in schema['fields']}
        for position in chosen:
            field_contract = view_contract.field(resource, position)
            if field_contract:
                field_by_position[position].update({
                    key: value for key, value in field_contract.items()
                    if key in ('name', 'title', 'type', 'format')
                })
            if 'type' in field_contract:
                continue
            registration = self.registry.get(resource, position)
            if view_contract.allows_inference(resource, position):
                inferred_type, inferred_format = self._infer_column(
                    resource, position, view_contract.revision,
                    view_contract.sample_size or 3)
            else:
                cached = registration.inferred.get(view_contract.revision)
                if cached is None:
                    continue
                inferred_type, inferred_format = cached
            field_by_position[position]['type'] = inferred_type
            field_by_position[position]['format'] = inferred_format
        view_obj = View(
            self, name, resource, chosen, schema, revision, view_contract,
            skip=skip, on_error=on_error, strict_types=strict_types
        )
        self._views[name] = view_obj
        return view_obj

    def _ensure_headers(self, resource):
        stream = self._streams[resource]
        if stream.headers is None:
            # Pulling a record discovers headers when the source yields dicts.
            stream.record_at(1)
            if stream.headers is None:
                raise ViewError('resource {!r} has no headers'.format(resource))
        if not self.registry.for_resource(resource):
            self.register_headers(resource, checked=True)

    def _resolve_positions(self, resource, fields=None, positions=None):
        if positions is not None and fields is not None:
            raise ViewError('use either fields or positions, not both')
        if positions is not None:
            chosen = []
            for position in positions:
                if self.registry.get(resource, position) is None:
                    raise UnknownColumnError(
                        'resource {!r} has no column at position {}'.format(
                            resource, position))
                chosen.append(position)
            return chosen
        if fields is not None:
            chosen = []
            for field in fields:
                registration = self.registry.by_name(resource, field)
                if registration is None:
                    # A title is not a cross-resource identity; it must resolve
                    # inside this resource only.
                    matches = [
                        registration for registration in self.registry.for_resource(resource)
                        if registration.title == field
                    ]
                    if len(matches) == 1:
                        registration = matches[0]
                if registration is None:
                    raise UnknownColumnError(
                        'resource {!r} has no unique column {!r}; use a position'.format(
                            resource, field))
                chosen.append(registration.position)
            return chosen
        return [registration.position for registration in self.registry.for_resource(resource)]

    def _infer_column(self, resource, position, revision, sample_size):
        stream = self._streams[resource]
        stream.ensure_sample(sample_size)
        values = []
        for record in stream.sample_records[:sample_size]:
            if record.error is not None:
                continue
            row = record.values or []
            if position <= len(row):
                value = row[position - 1]
                if value not in (None, ''):
                    values.append(value)
        type_, format_ = _guess_type(values)
        registration = self.registry.get(resource, position)
        registration.inferred[revision] = (type_, format_)
        if registration.checked is None or registration.checked is True:
            registration.checked = 'header-sample:{}'.format(len(values))
        return type_, format_

    def resume(self, checkpoint, name=None, on_error=None, strict_types=None):
        if isinstance(checkpoint, dict):
            checkpoint = Checkpoint.from_dict(checkpoint)
        resource = checkpoint.resource
        if resource not in self._streams:
            raise ViewError('checkpoint resource {!r} is not registered'.format(resource))
        view_obj = View(
            self, name or checkpoint.view, resource,
            [field['position'] for field in checkpoint.schema['fields']],
            checkpoint.schema, checkpoint.revision,
            SourceContract.from_dict(checkpoint.contract),
            skip=checkpoint.skip,
            on_error=on_error or 'raise',
            strict_types=bool(strict_types)
        )
        if checkpoint.next_index <= checkpoint.released_index:
            raise ReleasedCheckpointError(
                'checkpoint for {!r} at {} is already released'.format(
                    checkpoint.view, checkpoint.next_index))
        stream = self._streams[resource]
        if stream.buffer_start is not None and checkpoint.next_index < stream.buffer_start:
            raise ReleasedCheckpointError(
                'checkpoint for {!r} at {} precedes released row {}'.format(
                    checkpoint.view, checkpoint.next_index, stream.buffer_start))
        view_obj.next_index = checkpoint.next_index
        view_obj.delivered_index = checkpoint.next_index - 1
        view_obj.released_index = checkpoint.released_index
        self._views[view_obj.name] = view_obj
        return view_obj

    def get(self, name):
        return self._views[name]

    __getitem__ = get

    def __iter__(self):
        return iter(self._views.values())

    def revise(self, contract=None, revision=None, **changes):
        if contract is None:
            contract = self.contract.revise(revision=revision, **changes)
        elif isinstance(contract, dict):
            data = contract
            contract = SourceContract.from_dict(data)
        self.contract = contract
        return contract

    def _views_for(self, resource):
        return [view for view in self._views.values() if view.resource == resource]

    def _released_floor(self, resource):
        views = self._views_for(resource)
        if not views:
            return 0
        return min(view.released_index for view in views)

    def _trim(self, resource):
        # Rows may only be dropped once every view on this resource has
        # released them.
        stream = self._streams[resource]
        floor = self._released_floor(resource)
        if floor:
            stream.trim(floor)

    def _buffer_size(self, resource):
        return len(self._streams[resource].records)

    def blockers(self, view, target_index, pull=True):
        stream = self._streams[view.resource]
        if pull:
            while not stream.exhausted:
                if stream.capacity is not None and \
                        self._buffer_size(view.resource) >= stream.capacity:
                    break
                if stream.record_at(stream.buffer_end + 1) is None:
                    break
        buffered = stream.buffered_records()
        target_record = stream.record_at(target_index) if not buffered else None
        if target_record is None:
            for record in buffered:
                if record.data_row == target_index:
                    target_record = record
                    break
        stuck_views = []
        stuck_rows = []
        stuck_numbers = []
        for other in self._views_for(view.resource):
            if other is view:
                continue
            if other.released_index >= target_index:
                continue
            if other.delivered_index >= other.released_index + 1:
                stuck_views.append(other.name)
                for number in range(other.released_index + 1,
                                     other.delivered_index + 1):
                    record = self._record_for(stream, number)
                    if record is not None:
                        stuck_rows.append(record.physical_label)
                        stuck_numbers.append(number)
            elif other.next_index <= target_index:
                stuck_views.append(other.name)
        needed = target_record.physical_label if target_record is not None else \
            '{} data row {}'.format(view.resource, target_index)
        return BlockerReport(
            view.name, needed, stuck_views, stuck_rows,
            [record.physical_label for record in buffered], stream.range_labels(),
            stream.capacity, stuck_numbers,
            [record.data_row for record in buffered],
        )

    @staticmethod
    def _record_for(stream, number):
        for record in stream.records:
            if record.data_row == number:
                return record
        return None

    def result(self, name, n=None):
        return self._views[name].read(n)

    def results(self):
        return {name: view.read() for name, view in self._views.items()}


def _guess_type(values):
    if not values:
        return 'string', 'default'
    all_integer = True
    all_number = True
    for value in values:
        if isinstance(value, bool):
            return 'string', 'default'
        if isinstance(value, int):
            continue
        if isinstance(value, float):
            all_integer = False
            continue
        text = str(value).strip()
        try:
            int(text)
            continue
        except ValueError:
            all_integer = False
        try:
            float(text)
        except ValueError:
            all_number = False
    if all_integer:
        return 'integer', 'default'
    if all_number:
        return 'number', 'default'
    return 'string', 'default'


def views(capacity=None, contract=None):
    """Create a :class:`Views` scheduler."""
    return Views(capacity=capacity, contract=contract)


def from_package(package, resources=None, capacity=None, contract=None,
                 physical_start=2):
    """Build a single-read :class:`Views` scheduler from a Data Package.

    Every resource is opened exactly once.  Header titles are kept verbatim
    (including duplicates) and physical row numbers come from the source
    itself.  Fields are registered by resource and physical position, never
    by title alone.
    """
    from datapackage import Package
    from tabulator import Stream
    from .helpers.resource_matcher import ResourceMatcher

    if isinstance(package, str):
        package = Package(package)
    scheduler = Views(capacity=capacity, contract=contract)
    matcher = ResourceMatcher(resources, package)
    for resource in package.resources:
        if not matcher.match(resource.name):
            continue
        if resource.inline:
            raw = resource.data
            rows = iter(raw) if isinstance(raw, list) else iter([raw])
            headers = None
        else:
            # The only open of this source.  A one-row sample discovers the
            # physical header row without consuming any data rows.
            stream = Stream(resource.source, headers=1, sample_size=1,
                            ignore_blank_headers=False,
                            force_parse=True).open()
            headers = list(stream.headers or [])
            stream.reset()

            def row_source(stream=stream):
                try:
                    for physical, _, values in stream.iter(extended=True):
                        yield physical, values
                finally:
                    stream.close()

            rows = row_source()
        scheduler.add_resource(resource.name, rows, headers=headers,
                               physical_start=physical_start,
                               capacity=capacity)
        if headers:
            scheduler.register_headers(resource.name, headers, checked=True)
    return scheduler

