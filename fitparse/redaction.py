"""
Desensitizing (redaction) support for approved FIT session messages.

Only the externally visible ``sport`` raw code of an approved data message may
be swapped for a licensed replacement value. Every other field keeps its raw
bytes, order and definition, and no unit conversion is performed on the
payload. Output files are reopened through the regular :class:`FitFile` entry
point (CRC included), so every receipt can be checked against what a receiver
actually reads -- by field number, by ``get`` name, or through
``get_values``.

The source bytes are parsed once into framed records. Candidate values are
rendered on demand from that single source instead of copying every payload
into a full candidate file up front.
"""

import io
import struct

from fitparse import FitFile
from fitparse.records import Crc
from fitparse.utils import FitParseError


FIT_DATA_TYPE = b'.FIT'
COMPRESSED_TIMESTAMP_MASK = 0x80
DEFINITION_MASK = 0x40
DEVELOPER_DATA_MASK = 0x20
LOCAL_MESG_MASK = 0x0F

# This round edits session.sport only: global message 18, field 5, one enum byte.
SESSION_MESG_NUM = 18
SPORT_FIELD_DEF_NUM = 5


class DefinitionRecord:
    """A parsed definition message located inside the source byte stream."""

    __slots__ = (
        'header_offset', 'end_offset', 'local_mesg_num', 'endian',
        'mesg_num', 'field_defs', 'dev_field_defs',
    )

    def __init__(self, header_offset, end_offset, local_mesg_num, endian,
                 mesg_num, field_defs, dev_field_defs):
        self.header_offset = header_offset
        self.end_offset = end_offset
        self.local_mesg_num = local_mesg_num
        self.endian = endian
        self.mesg_num = mesg_num
        # Tuples of (def_num, size, base_type_id)
        self.field_defs = field_defs
        self.dev_field_defs = dev_field_defs


class DataRecord:
    """A parsed data message with byte positions of every native field."""

    __slots__ = (
        'index', 'header_offset', 'payload_offset', 'end_offset',
        'local_mesg_num', 'endian', 'mesg_num', 'field_offsets',
        'dev_field_offsets',
    )

    def __init__(self, index, header_offset, payload_offset, end_offset,
                 local_mesg_num, endian, mesg_num, field_offsets,
                 dev_field_offsets):
        # Zero-based ordinal among data messages (matches FitFile.messages).
        self.index = index
        self.header_offset = header_offset
        self.payload_offset = payload_offset
        self.end_offset = end_offset
        self.local_mesg_num = local_mesg_num
        self.endian = endian
        self.mesg_num = mesg_num
        # Tuples of (def_num, size, base_type_id, offset_in_payload)
        self.field_offsets = field_offsets
        self.dev_field_offsets = dev_field_offsets

    def field_offset(self, def_num):
        for field_def_num, size, _base_type, offset in self.field_offsets:
            if field_def_num == def_num:
                return offset, size
        return None, None


class FileSpan:
    """One header + data section + trailing CRC pair, including chained files."""

    __slots__ = ('start', 'header_size', 'data_size', 'end', 'crc_offset')

    def __init__(self, start, header_size, data_size, end):
        self.start = start
        self.header_size = header_size
        self.data_size = data_size
        self.end = end
        self.crc_offset = end - 2


def _frame_records(data):
    """Split raw FIT bytes into spans, definitions and framed data records."""
    spans = []
    definitions = []
    data_records = []

    position = 0
    data_index = 0
    while position < len(data):
        span_start = position
        header_size = data[position]
        if header_size < 12 or data[position + 8:position + 12] != FIT_DATA_TYPE:
            raise FitParseError(
                "Invalid FIT header at byte %d" % span_start)
        data_size = struct.unpack_from('<I', data, position + 4)[0]
        span = FileSpan(
            start=span_start,
            header_size=header_size,
            data_size=data_size,
            end=span_start + header_size + data_size + 2,
        )
        if span.end > len(data):
            raise FitParseError(
                "Truncated FIT data section at byte %d" % span_start)
        spans.append(span)

        local_defs = {}
        cursor = span_start + header_size
        data_end = span_start + header_size + data_size
        while cursor < data_end:
            record_start = cursor
            header_byte = data[cursor]
            cursor += 1

            if header_byte & COMPRESSED_TIMESTAMP_MASK:
                is_definition = False
                local_mesg_num = (header_byte >> 5) & 0x03
            else:
                is_definition = bool(header_byte & DEFINITION_MASK)
                local_mesg_num = header_byte & LOCAL_MESG_MASK

            if is_definition:
                endian = '>' if data[cursor + 1] else '<'
                mesg_num = struct.unpack_from(
                    endian + 'H', data, cursor + 2)[0]
                num_fields = data[cursor + 4]
                cursor += 5

                field_defs = []
                for _ in range(num_fields):
                    def_num, size, base_type = data[cursor:cursor + 3]
                    field_defs.append((def_num, size, base_type))
                    cursor += 3

                dev_field_defs = []
                if header_byte & DEVELOPER_DATA_MASK:
                    num_dev_fields = data[cursor]
                    cursor += 1
                    for _ in range(num_dev_fields):
                        def_num, size, dev_data_index = data[cursor:cursor + 3]
                        dev_field_defs.append((def_num, size, dev_data_index))
                        cursor += 3

                definition = DefinitionRecord(
                    header_offset=record_start,
                    end_offset=cursor,
                    local_mesg_num=local_mesg_num,
                    endian=endian,
                    mesg_num=mesg_num,
                    field_defs=tuple(field_defs),
                    dev_field_defs=tuple(dev_field_defs),
                )
                # A local message number may legitimately be redefined.
                local_defs[local_mesg_num] = definition
                definitions.append(definition)
                continue

            if local_mesg_num not in local_defs:
                raise FitParseError(
                    "Data message at byte %d uses undefined local message %d"
                    % (record_start, local_mesg_num))
            definition = local_defs[local_mesg_num]

            payload_offset = cursor
            field_offsets = []
            relative_offset = 0
            for def_num, size, base_type in definition.field_defs:
                field_offsets.append(
                    (def_num, size, base_type, relative_offset))
                relative_offset += size

            dev_field_offsets = []
            for def_num, size, dev_data_index in definition.dev_field_defs:
                dev_field_offsets.append(
                    (def_num, size, dev_data_index, relative_offset))
                relative_offset += size

            cursor += relative_offset
            data_records.append(DataRecord(
                index=data_index,
                header_offset=record_start,
                payload_offset=payload_offset,
                end_offset=cursor,
                local_mesg_num=local_mesg_num,
                endian=definition.endian,
                mesg_num=definition.mesg_num,
                field_offsets=tuple(field_offsets),
                dev_field_offsets=tuple(dev_field_offsets),
            ))
            data_index += 1

        position = span.end

    return spans, definitions, data_records


class FieldEvidence:
    """What one receiver port actually reads for a single field."""

    __slots__ = (
        'name', 'def_num', 'parent_name', 'parent_def_num', 'field_type',
        'value', 'raw_value', 'units', 'record_index', 'mesg_num',
        'local_mesg_num', 'header_offset', 'field_offset', 'field_size',
    )

    def __init__(self, field_data, record, field_offset, field_size):
        self.name = field_data.name
        self.def_num = field_data.def_num
        self.parent_name = (
            field_data.parent_field.name if field_data.parent_field else None)
        self.parent_def_num = (
            field_data.parent_field.def_num
            if field_data.parent_field else None)
        self.field_type = field_data.field_type
        self.value = field_data.value
        self.raw_value = field_data.raw_value
        self.units = field_data.units
        self.record_index = record.index
        self.mesg_num = record.mesg_num
        self.local_mesg_num = record.local_mesg_num
        self.header_offset = record.header_offset
        self.field_offset = field_offset
        self.field_size = field_size

    def as_dict(self):
        return {slot: getattr(self, slot) for slot in self.__slots__}


class Receipt:
    """A single delivery ticket checked against a real receiver read path.

    ``mode`` selects how the receiving room reads the value:

    * ``field_number`` -- ``message.get(def_num)`` on the original field number
    * ``name`` -- ``message.get(name)``, which also resolves parent aliases and
      subfield names
    * ``values_key`` -- the actual column key/value in ``message.get_values()``

    Checks left as ``None`` are not required by the ticket. A ticket may only
    demand presence/absence, a name, a unit or a value independently.
    """

    FIELD_NUMBER = 'field_number'
    NAME = 'name'
    VALUES_KEY = 'values_key'

    __slots__ = (
        'label', 'mode', 'key', 'require_present', 'value', 'raw_value',
        'units', 'name',
    )

    def __init__(self, label, mode, key, require_present=True, value=None,
                 raw_value=None, units=None, name=None):
        self.label = label
        self.mode = mode
        self.key = key
        self.require_present = require_present
        self.value = value
        self.raw_value = raw_value
        self.units = units
        self.name = name

    def as_dict(self):
        return {slot: getattr(self, slot) for slot in self.__slots__}


class ReceiptResult:
    __slots__ = ('receipt', 'passed', 'observed', 'failures')

    def __init__(self, receipt, passed, observed, failures):
        self.receipt = receipt
        self.passed = passed
        # Evidence actually observed through the receipt's read path.
        self.observed = observed
        self.failures = tuple(failures)


class License:
    """Approved replacement codes for one field on one message type."""

    __slots__ = ('label', 'mesg_num', 'field_def_num', 'allowed_codes')

    def __init__(self, label, mesg_num, field_def_num, allowed_codes):
        self.label = label
        self.mesg_num = mesg_num
        self.field_def_num = field_def_num
        # Order is significant: ties on change count break toward earlier codes.
        self.allowed_codes = tuple(allowed_codes)


class SummaryRequest:
    __slots__ = ('label', 'record_index', 'license', 'receipts')

    def __init__(self, label, record_index, license, receipts):
        self.label = label
        self.record_index = record_index
        self.license = license
        self.receipts = tuple(receipts)


class SummaryResult:
    __slots__ = (
        'request', 'original_code', 'approved_code', 'changed',
        'field_offset', 'field_size', 'receipt_results',
    )

    def __init__(self, request, original_code, approved_code, changed,
                 field_offset, field_size, receipt_results):
        self.request = request
        self.original_code = original_code
        self.approved_code = approved_code
        self.changed = changed
        self.field_offset = field_offset
        self.field_size = field_size
        self.receipt_results = tuple(receipt_results)


class RedactionPlan:
    """A reproducible assignment of approved codes to source summaries."""

    __slots__ = (
        'feasible', 'assignments', 'changed_count', 'summary_results',
        'conflict',
    )

    def __init__(self, feasible, assignments, changed_count, summary_results,
                 conflict=None):
        self.feasible = feasible
        # {record_index: approved_raw_code}
        self.assignments = dict(assignments)
        self.changed_count = changed_count
        self.summary_results = tuple(summary_results)
        # When infeasible, the mutually exclusive read paths that block it.
        self.conflict = conflict


class RedactionEngine:
    """Frames a source FIT file and renders minimal one-byte redaction patches."""

    def __init__(self, fileish):
        if hasattr(fileish, 'read'):
            fileish.seek(0)
            self._source = fileish.read()
        elif isinstance(fileish, (bytes, bytearray)):
            self._source = bytes(fileish)
        else:
            with open(fileish, 'rb') as handle:
                self._source = handle.read()

        self.spans, self._definitions, self.records = _frame_records(
            self._source)
        self._fitfile = self._parse(self._source)
        self._pair_messages()

        # Memoized reopened variants keyed by (record_index, raw_code).
        self._variants = {}

    @property
    def source_bytes(self):
        return self._source

    @property
    def messages(self):
        return self._fitfile.messages

    @staticmethod
    def _parse(buffer):
        fitfile = FitFile(io.BytesIO(bytes(buffer)))
        # Force a full decode so CRC and structural validation run up front.
        fitfile.parse()
        return fitfile

    def _pair_messages(self):
        messages = self._fitfile.messages
        if len(messages) != len(self.records):
            raise FitParseError(
                "Framed %d data records but parser yielded %d messages"
                % (len(self.records), len(messages)))
        for record, message in zip(self.records, messages):
            if record.mesg_num != message.mesg_num:
                raise FitParseError(
                    "Data record %d message number mismatch" % record.index)

    def record(self, record_index):
        return self.records[record_index]

    def message(self, record_index):
        return self._fitfile.messages[record_index]

    def original_field_raw_value(self, record_index, field_def_num):
        record = self.records[record_index]
        offset, size = record.field_offset(field_def_num)
        if offset is None:
            raise FitParseError(
                "Message %d has no field %d" % (record_index, field_def_num))
        if size != 1:
            raise FitParseError(
                "Field %d of message %d is %d bytes; only a one-byte enum may "
                "be redacted" % (field_def_num, record_index, size))
        return self._source[record.payload_offset + offset]

    def evidence(self, record_index):
        """Field evidence as read from the untouched source message."""
        return self._evidence_for(self._fitfile, self.records[record_index])

    @staticmethod
    def _evidence_for(fitfile, record):
        message = fitfile.messages[record.index]
        evidence = []
        for field_data in message.fields:
            offset, size = (None, None)
            if field_data.field_def is not None:
                offset, size = record.field_offset(field_data.def_num)
            evidence.append(FieldEvidence(field_data, record, offset, size))
        return evidence

    def variant(self, record_index, raw_code):
        """Reopen the file with one field replaced, validated via FitFile."""
        key = (record_index, raw_code)
        if key not in self._variants:
            patched = self.render({record_index: raw_code})
            self._variants[key] = self._parse(patched)
        return self._variants[key]

    def variant_evidence(self, record_index, raw_code):
        fitfile = self.variant(record_index, raw_code)
        return self._evidence_for(fitfile, self.records[record_index])

    def render(self, assignments):
        """Return reopenable FIT bytes for ``{record_index: raw_code}``."""
        buffer = bytearray(self._source)
        touched_spans = set()

        for record_index, raw_code in assignments.items():
            record = self.records[record_index]
            if not 0 <= raw_code <= 0xFF:
                raise FitParseError(
                    "Redaction code %d does not fit in one enum byte"
                    % raw_code)
            # The request layer resolves the field number; the sport field is
            # the only field this engine is asked to patch.
            field_def_num = SPORT_FIELD_DEF_NUM
            offset, size = record.field_offset(field_def_num)
            if offset is None or size != 1:
                raise FitParseError(
                    "Message %d has no one-byte field %d"
                    % (record_index, field_def_num))
            byte_offset = record.payload_offset + offset
            buffer[byte_offset] = raw_code
            for span_index, span in enumerate(self.spans):
                if span.start <= byte_offset < span.crc_offset:
                    touched_spans.add(span_index)
                    break

        for span_index in touched_spans:
            span = self.spans[span_index]
            crc = Crc.calculate(
                bytes(buffer[span.start:span.crc_offset]))
            struct.pack_into('<H', buffer, span.crc_offset, crc)

        return bytes(buffer)

    def evaluate_receipt(self, record_index, raw_code, receipt):
        fitfile = self.variant(record_index, raw_code)
        message = fitfile.messages[record_index]
        failures = []
        observed = None

        if receipt.mode == Receipt.VALUES_KEY:
            values = message.get_values()
            present = receipt.key in values
            observed = {
                'mode': receipt.mode,
                'key': receipt.key,
                'present': present,
                'value': values.get(receipt.key),
                'keys': tuple(values.keys()),
            }
            # Trace the actual batch column back to its source field position.
            column = message.get(receipt.key) if present else None
            if column is not None:
                record = self.records[record_index]
                offset, size = (None, None)
                if column.field_def is not None:
                    offset, size = record.field_offset(column.def_num)
                observed['column'] = FieldEvidence(
                    column, record, offset, size).as_dict()
            if present != receipt.require_present:
                failures.append(
                    "get_values key %r presence is %s, expected %s"
                    % (receipt.key, present, receipt.require_present))
            if present and receipt.value is not None \
                    and values[receipt.key] != receipt.value:
                failures.append(
                    "get_values[%r] is %r, expected %r"
                    % (receipt.key, values[receipt.key], receipt.value))
        else:
            field_data = message.get(receipt.key)
            if field_data is None:
                observed = {
                    'mode': receipt.mode,
                    'key': receipt.key,
                    'present': False,
                }
                if receipt.require_present:
                    failures.append(
                        "get(%r) found no field" % (receipt.key,))
            else:
                record = self.records[record_index]
                offset, size = (None, None)
                if field_data.field_def is not None:
                    offset, size = record.field_offset(field_data.def_num)
                evidence = FieldEvidence(field_data, record, offset, size)
                observed = evidence.as_dict()
                observed['mode'] = receipt.mode
                observed['present'] = True
                if not receipt.require_present:
                    failures.append(
                        "get(%r) unexpectedly present" % (receipt.key,))
                if receipt.name is not None and evidence.name != receipt.name:
                    failures.append(
                        "resolved name is %r, expected %r"
                        % (evidence.name, receipt.name))
                if receipt.units is not None \
                        and evidence.units != receipt.units:
                    failures.append(
                        "units are %r, expected %r"
                        % (evidence.units, receipt.units))
                if receipt.value is not None \
                        and evidence.value != receipt.value:
                    failures.append(
                        "value is %r, expected %r"
                        % (evidence.value, receipt.value))
                if receipt.raw_value is not None \
                        and evidence.raw_value != receipt.raw_value:
                    failures.append(
                        "raw value is %r, expected %r"
                        % (evidence.raw_value, receipt.raw_value))

        return ReceiptResult(receipt, not failures, observed, failures)


class RedactionPlanner:
    """Picks the fewest real sport-byte changes under licenses and receipts."""

    def __init__(self, engine):
        self.engine = engine

    def _validate_request(self, request):
        record = self.engine.record(request.record_index)
        license = request.license
        if record.mesg_num != license.mesg_num:
            raise FitParseError(
                "Summary %r targets message %d but license %r covers %d"
                % (request.label, record.mesg_num, license.label,
                   license.mesg_num))
        offset, size = record.field_offset(license.field_def_num)
        if offset is None or size != 1:
            raise FitParseError(
                "Summary %r has no one-byte field %d"
                % (request.label, license.field_def_num))

    def _codes_passing(self, request):
        """Map each licensed code to its receipt results."""
        self._validate_request(request)
        passing = {}
        for code in request.license.allowed_codes:
            results = [
                self.engine.evaluate_receipt(
                    request.record_index, code, receipt)
                for receipt in request.receipts
            ]
            if all(result.passed for result in results):
                passing[code] = results
        return passing

    def plan_summary(self, request):
        """Minimum-change plan for one summary; ties follow license order."""
        original = self.engine.original_field_raw_value(
            request.record_index, request.license.field_def_num)
        passing = self._codes_passing(request)
        if not passing:
            return RedactionPlan(
                feasible=False,
                assignments={},
                changed_count=None,
                summary_results=[],
                conflict=self._conflict([request]),
            )

        approved_code = self._choose(
            passing, request.license.allowed_codes, original)
        record = self.engine.record(request.record_index)
        offset, size = record.field_offset(
            request.license.field_def_num)
        result = SummaryResult(
            request=request,
            original_code=original,
            approved_code=approved_code,
            changed=(approved_code != original),
            field_offset=record.payload_offset + offset,
            field_size=size,
            receipt_results=passing[approved_code],
        )
        return RedactionPlan(
            feasible=True,
            assignments={request.record_index: approved_code},
            changed_count=int(approved_code != original),
            summary_results=[result],
        )

    def plan_separate(self, requests):
        """Issue each summary independently under its own license."""
        return [self.plan_summary(request) for request in requests]

    def plan_group(self, requests):
        """Force one shared external code across a license group."""
        for request in requests:
            self._validate_request(request)

        # The same license group means equal coverage and the same ordered
        # code list, even if separate License instances describe it.
        license_keys = {
            (request.license.mesg_num, request.license.field_def_num,
             request.license.allowed_codes)
            for request in requests
        }
        if len(license_keys) != 1:
            raise FitParseError(
                "A shared group plan requires one common license")
        license = requests[0].license

        originals = {
            request.record_index: self.engine.original_field_raw_value(
                request.record_index, license.field_def_num)
            for request in requests
        }

        feasible_codes = []
        all_results = {}
        for code in license.allowed_codes:
            per_request = {}
            ok = True
            for request in requests:
                results = [
                    self.engine.evaluate_receipt(
                        request.record_index, code, receipt)
                    for receipt in request.receipts
                ]
                per_request[request.record_index] = results
                if not all(result.passed for result in results):
                    ok = False
            if ok:
                feasible_codes.append(code)
                all_results[code] = per_request

        if not feasible_codes:
            return RedactionPlan(
                feasible=False,
                assignments={},
                changed_count=None,
                summary_results=[],
                conflict=self._conflict(requests),
            )

        def change_count(code):
            return sum(
                1 for record_index, original in originals.items()
                if originals[record_index] != code)

        approved_code = min(
            feasible_codes,
            key=lambda code: (change_count(code),
                              license.allowed_codes.index(code)))

        summary_results = []
        for request in requests:
            record = self.engine.record(request.record_index)
            offset, size = record.field_offset(license.field_def_num)
            summary_results.append(SummaryResult(
                request=request,
                original_code=originals[request.record_index],
                approved_code=approved_code,
                changed=(originals[request.record_index] != approved_code),
                field_offset=record.payload_offset + offset,
                field_size=size,
                receipt_results=all_results[approved_code][request.record_index],
            ))

        return RedactionPlan(
            feasible=True,
            assignments={
                request.record_index: approved_code
                for request in requests
            },
            changed_count=change_count(approved_code),
            summary_results=summary_results,
        )

    @staticmethod
    def _choose(passing, allowed_codes, original_code):
        # Fewest actual byte changes, then earliest licensed code.
        return min(
            passing,
            key=lambda code: (
                int(code != original_code),
                allowed_codes.index(code)),
        )

    def _conflict(self, requests):
        """Build the mutual-exclusion evidence blocking a shared/any plan."""
        report = []
        for request in requests:
            original = self.engine.original_field_raw_value(
                request.record_index, request.license.field_def_num)
            per_receipt = []
            for receipt in request.receipts:
                satisfied = []
                for code in request.license.allowed_codes:
                    result = self.engine.evaluate_receipt(
                        request.record_index, code, receipt)
                    if result.passed:
                        satisfied.append(code)
                per_receipt.append({
                    'receipt': receipt.as_dict(),
                    'satisfying_codes': tuple(satisfied),
                })
            report.append({
                'label': request.label,
                'record_index': request.record_index,
                'original_code': original,
                'allowed_codes': request.license.allowed_codes,
                'receipts': per_receipt,
            })
        return report
