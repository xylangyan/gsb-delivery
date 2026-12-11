import datetime
import decimal
import logging
import math
import re
from jsonschema import RefResolver, validate, ValidationError

import singer.metadata
from singer.logger import get_logger
from singer.utils import (strftime, strptime_to_utc)

LOGGER = get_logger()

NO_INTEGER_DATETIME_PARSING = "no-integer-datetime-parsing"
UNIX_SECONDS_INTEGER_DATETIME_PARSING = "unix-seconds-integer-datetime-parsing"
UNIX_MILLISECONDS_INTEGER_DATETIME_PARSING = "unix-milliseconds-integer-datetime-parsing"

VALID_DATETIME_FORMATS = [
    NO_INTEGER_DATETIME_PARSING,
    UNIX_SECONDS_INTEGER_DATETIME_PARSING,
    UNIX_MILLISECONDS_INTEGER_DATETIME_PARSING,
]

_MISSING_SCHEMA = object()


def string_to_datetime(value):
    try:
        return strftime(strptime_to_utc(value))
    except Exception as ex:
        LOGGER.warning("%s, (%s)", ex, value)
        return None


def unix_milliseconds_to_datetime(value):
    return strftime(datetime.datetime.fromtimestamp(float(value) / 1000.0, datetime.timezone.utc))


def unix_seconds_to_datetime(value):
    return strftime(datetime.datetime.fromtimestamp(int(value), datetime.timezone.utc))


def breadcrumb_path(breadcrumb):
    """
    Transform breadcrumb into familiar object dot-notation
    """
    name = ".".join(breadcrumb)
    name = name.replace('properties.', '')
    name = name.replace('.items', '[]')
    return name


class SchemaMismatch(Exception):
    def __init__(self, errors):
        if not errors:
            msg = "An error occured during transform that was not a schema mismatch"

        else:
            estrs = [e.tostr() for e in errors]
            msg = "Errors during transform\n\t{}".format("\n\t".join(estrs))
            msg += "\n\n\nErrors during transform: [{}]".format(", ".join(estrs))

        super().__init__(msg)

class SchemaKey:
    ref = "$ref"
    items = "items"
    properties = "properties"
    pattern_properties = "patternProperties"
    any_of = 'anyOf'
    all_of = 'allOf'

class Error:
    def __init__(self, path, data, schema=None, logging_level=logging.INFO,
                 reason=None):
        self.path = path
        self.data = data
        self.schema = schema
        self.logging_level = logging_level
        self.reason = reason

    def tostr(self):
        path = ".".join(map(str, self.path))
        if self.schema:
            if self.logging_level >= logging.INFO:
                msg = f"data does not match {self.schema}"
            else:
                msg = f"does not match {self.schema}"
        else:
            msg = "not in schema"

        if self.reason:
            msg = f"{msg} ({self.reason})"

        if self.logging_level >= logging.INFO:
            output = f"{path}: {msg}"
        else:
            output = f"{path}: {self.data} {msg}"
        return output


class Transformer:
    def __init__(self, integer_datetime_fmt=NO_INTEGER_DATETIME_PARSING, pre_hook=None,
                 strict=False):
        self.integer_datetime_fmt = integer_datetime_fmt
        self.pre_hook = pre_hook
        self.strict = strict
        self.removed = set()
        self.filtered = set()
        self.errors = []
        self.failures = []

    def log_warning(self):
        if self.filtered:
            LOGGER.debug("Filtered %s paths during transforms "
                         "as they were unsupported or not selected:\n\t%s",
                         len(self.filtered),
                         "\n\t".join(sorted(self.filtered)))
            # Output list format to parse for reporting
            LOGGER.debug("Filtered paths list: %s",
                         sorted(self.filtered))

        if self.removed:
            LOGGER.debug("Removed %s paths during transforms:\n\t%s",
                         len(self.removed),
                         "\n\t".join(sorted(self.removed)))
            # Output list format to parse for reporting
            LOGGER.debug("Removed paths list: %s", sorted(self.removed))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.log_warning()

    def filter_data_by_metadata(self, data, metadata, parent=(), drop=False):
        if isinstance(data, dict) and metadata:
            result = dict(data) if drop else data
            for field_name in list(result.keys()):
                breadcrumb = parent + ('properties', field_name)
                selected = singer.metadata.get(metadata, breadcrumb, 'selected')
                inclusion = singer.metadata.get(metadata, breadcrumb, 'inclusion')
                if inclusion == 'automatic':
                    continue

                if (selected is False) or (inclusion == 'unsupported'):
                    result.pop(field_name, None)
                    # Track that a field was filtered because the customer
                    # didn't select it or the tap declared it as unsupported.
                    self.filtered.add(breadcrumb_path(breadcrumb))
                else:
                    result[field_name] = self.filter_data_by_metadata(
                        result[field_name], metadata, breadcrumb, drop=drop)
            return result

        if isinstance(data, list) and metadata:
            breadcrumb = parent + ('items',)
            return [self.filter_data_by_metadata(d, metadata, breadcrumb, drop=drop)
                    for d in data]

        return data

    def transform(self, data, schema, metadata=None):
        data = self.filter_data_by_metadata(data, metadata, drop=self.strict)

        success, transformed_data = self.transform_recur(data, schema, [])
        if not success:
            raise SchemaMismatch(self.errors)

        return transformed_data

    def transform_recur(self, data, schema, path):
        if self.strict:
            return self._transform_strict(data, schema, path)

        if "anyOf" in schema:
            return self._transform_anyof(data, schema, path)

        if "type" not in schema:
            # indicates no typing information so don't bother transforming it
            return True, data

        types = schema["type"]
        if not isinstance(types, list):
            types = [types]

        if "null" in types:
            types.remove("null")
            types.append("null")

        for typ in types:
            success, transformed_data = self._transform(data, typ, schema, path)
            if success:
                return success, transformed_data
        else: # pylint: disable=useless-else-on-loop
            # exhaused all types and didn't return, so we failed :-(
            self.errors.append(Error(path, data, schema, logging_level=LOGGER.level))
            return False, None

    def _transform_anyof(self, data, schema, path):
        subschemas = schema['anyOf']
        for subschema in subschemas:
            success, transformed_data = self.transform_recur(data, subschema, path)
            if success:
                return success, transformed_data
            else:
                self.errors.pop()
        else: # pylint: disable=useless-else-on-loop
            # exhaused all schemas and didn't return, so we failed :-(
            self.errors.append(Error(path, data, schema, logging_level=LOGGER.level))
            return False, None

    def _strict_error(self, path, data, schema, reason):
        error = Error(path, data, schema, logging_level=LOGGER.level, reason=reason)
        self.errors.append(error)
        self.failures.append(error)
        return False, None

    def _strict_type_options(self, schema):
        """Return the types a schema can produce, or None for unconstrained."""
        if not isinstance(schema, dict) or SchemaKey.ref in schema:
            return None
        if 'allOf' in schema:
            options = None
            for subschema in schema['allOf']:
                sub = self._strict_type_options(subschema)
                if sub is not None:
                    options = sub if options is None else options & sub
            if options is None:
                return None
            if 'type' in schema:
                options = options & self._normalize_types(schema['type'])
            return options
        if 'anyOf' in schema:
            options = set()
            for subschema in schema['anyOf']:
                sub = self._strict_type_options(subschema)
                if sub is None:
                    return None
                options |= sub
            return options
        if 'type' in schema:
            return self._normalize_types(schema['type'])
        if 'properties' in schema or 'patternProperties' in schema:
            return {'object'}
        if 'items' in schema:
            return {'array'}
        return None

    @staticmethod
    def _normalize_types(types):
        if not isinstance(types, list):
            types = [types]
        normalized = set()
        for typ in types:
            if typ == 'number':
                normalized.update(('number', 'integer'))
            else:
                normalized.add(typ)
        return normalized

    @staticmethod
    def _ordered_types(types):
        ordered = [typ for typ in types if typ != 'null']
        if 'null' in types:
            ordered.append('null')
        return ordered

    @staticmethod
    def _is_bool(value):
        return isinstance(value, bool)

    @staticmethod
    def _validates(value, schema):
        if not isinstance(schema, dict) or SchemaKey.ref in schema:
            return True
        try:
            validate(value, schema)
            return True
        except ValidationError:
            return False

    def _strict_candidates(self, value, types):
        candidates = []
        for typ in self._ordered_types(types):
            if typ == 'null':
                if value is None or value == '':
                    candidates.append(('null', None))
                continue
            if typ == 'string':
                if value is None or self._is_bool(value):
                    continue
                if isinstance(value, (list, dict)):
                    continue
                candidates.append(('string', str(value)))
            elif typ == 'integer':
                if self._is_bool(value):
                    continue
                if isinstance(value, int):
                    candidates.append(('integer', value))
                elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
                    candidates.append(('integer', int(value)))
                elif isinstance(value, str):
                    try:
                        candidates.append(('integer', int(value.replace(',', ''))))
                    except (TypeError, ValueError):
                        pass
            elif typ == 'number':
                if self._is_bool(value):
                    continue
                if isinstance(value, (int, float)):
                    number = float(value)
                elif isinstance(value, str):
                    try:
                        number = float(value.replace(',', ''))
                    except (TypeError, ValueError):
                        continue
                else:
                    continue
                if math.isfinite(number):
                    candidates.append(('number', number))
            elif typ == 'boolean':
                if isinstance(value, bool):
                    candidates.append(('boolean', value))
                elif isinstance(value, str) and value.lower() in ('true', 'false'):
                    candidates.append(('boolean', value.lower() == 'true'))
            elif typ == 'object':
                if isinstance(value, dict):
                    candidates.append(('object', value))
            elif typ == 'array':
                if isinstance(value, list):
                    candidates.append(('array', value))
        return candidates

    @staticmethod
    def _strict_constraint_reason(value, typ, schema):
        if value is None:
            return None
        if typ in ('integer', 'number'):
            if 'minimum' in schema and value < schema['minimum']:
                return 'below minimum'
            if 'maximum' in schema and value > schema['maximum']:
                return 'above maximum'
            if 'multipleOf' in schema:
                multiple = schema['multipleOf']
                if multiple and value % multiple != 0:
                    return 'not a multipleOf'
        if typ == 'string' and isinstance(value, str):
            if 'minLength' in schema and len(value) < schema['minLength']:
                return 'shorter than minLength'
            if 'maxLength' in schema and len(value) > schema['maxLength']:
                return 'longer than maxLength'
            if 'pattern' in schema and re.search(schema['pattern'], value) is None:
                return 'pattern did not match'
        return None

    def _declared_schemas(self, schema, name):
        schemas = []
        explicit = (schema.get('properties') or {}).get(name, _MISSING_SCHEMA)
        if explicit is not _MISSING_SCHEMA:
            schemas.append(explicit)
        schemas.extend(subschema for pattern, subschema
                       in (schema.get('patternProperties') or {}).items()
                       if re.search(pattern, name))
        return schemas

    def _strict_probe(self, value, typ, schema, path):
        """Return ``(ok, failure_path, reason)`` for one candidate."""
        reason = self._strict_constraint_reason(value, typ, schema)
        if reason:
            return False, list(path), reason
        if not isinstance(schema, dict) or SchemaKey.ref in schema:
            return True, None, None
        if 'allOf' in schema:
            for subschema in schema['allOf']:
                ok, fail_path, reason = self._strict_probe(value, typ, subschema, path)
                if not ok:
                    return ok, fail_path, reason
            return True, None, None
        if 'anyOf' in schema:
            for subschema in schema['anyOf']:
                ok, fail_path, reason = self._strict_probe(value, typ, subschema, path)
                if ok:
                    return True, None, None
            return False, list(path), 'no anyOf branch accepted'
        options = self._strict_type_options(schema)
        if options is not None and typ not in options:
            return False, list(path), f'type {typ} not permitted'
        if typ == 'object':
            return self._object_probe(value, schema, path)
        if typ == 'array':
            return self._array_probe(value, schema, path)
        if not self._validates(value, schema):
            return False, list(path), 'constraints were not met'
        return True, None, None

    def _object_probe(self, value, schema, path):
        if not isinstance(value, dict):
            return False, list(path), 'expected an object'
        for key, item in value.items():
            schemas = self._declared_schemas(schema, key)
            if schemas:
                ok, fail_path, reason = self._field_probe(
                    item, schemas, list(path) + [key])
                if not ok:
                    return ok, fail_path, reason
        return True, None, None

    def _array_probe(self, value, schema, path):
        if not isinstance(value, list):
            return False, list(path), 'expected an array'
        if 'items' not in schema:
            return True, None, None
        for index, item in enumerate(value):
            ok, fail_path, reason = self._field_probe(
                item, [schema['items']], list(path) + [index])
            if not ok:
                return ok, fail_path, reason
        return True, None, None

    def _field_candidate_options(self, schemas):
        options = None
        for schema in schemas:
            sub = self._strict_type_options(schema)
            if sub is None:
                continue
            options = sub if options is None else options & sub
        return options

    def _field_probe(self, value, schemas, path):
        options = self._field_candidate_options(schemas)
        if options is None:
            return True, None, None
        best_failure = None
        for typ, candidate in self._strict_candidates(value, options):
            candidate_ok = True
            for schema in schemas:
                ok, fail_path, reason = self._strict_probe(
                    candidate, typ, schema, path)
                if not ok:
                    candidate_ok = False
                    if best_failure is None or len(fail_path) > len(best_failure[0]):
                        best_failure = (fail_path, reason)
                    break
            if candidate_ok:
                return True, None, None
        if best_failure is None:
            return False, list(path), 'no permitted value'
        return False, best_failure[0], best_failure[1]

    def _strict_accepts(self, value, typ, schema):
        return self._strict_probe(value, typ, schema, [])[0]

    def _strict_transform_field(self, value, schemas, path):
        options = self._field_candidate_options(schemas)
        if options is None:
            return value

        accepted = []
        best_failure = None
        for typ, candidate in self._strict_candidates(value, options):
            candidate_ok = True
            for schema in schemas:
                ok, fail_path, reason = self._strict_probe(
                    candidate, typ, schema, path)
                if not ok:
                    candidate_ok = False
                    if best_failure is None or len(fail_path) > len(best_failure[0]):
                        best_failure = (fail_path, reason, schema)
                    break
            if candidate_ok:
                accepted.append((typ, candidate))

        if not accepted:
            if best_failure is None:
                fail_path, reason, fail_schema = path, 'no permitted value', schemas[0]
            else:
                fail_path, reason, fail_schema = best_failure
            self._strict_error(fail_path, value, fail_schema, reason)
            return None

        def preference(item):
            typ, _ = item
            if typ == 'integer':
                return 0
            if typ == 'number':
                return 1
            if typ in ('string',):
                return 2
            if typ == 'boolean':
                return 3
            if typ == 'object':
                return 4
            if typ == 'array':
                return 5
            return 6

        accepted.sort(key=preference)
        typ, candidate = accepted[0]
        return self._strict_finalize(candidate, typ, schemas, path)

    def _strict_finalize(self, value, typ, schemas, path):
        if typ == 'object':
            result = {}
            for key, item in value.items():
                field_schemas = []
                for schema in schemas:
                    field_schemas.extend(self._declared_schemas(schema, key))
                if not field_schemas:
                    result[key] = item
                    self.removed.add(".".join(map(str, path + [key])))
                    continue
                result[key] = self._strict_transform_field(
                    item, field_schemas, path + [key])
            return result
        if typ == 'array':
            items = []
            for index, item in enumerate(value):
                item_schemas = [schema['items'] for schema in schemas
                                if isinstance(schema, dict) and 'items' in schema]
                if not item_schemas:
                    items.append(item)
                    continue
                items.append(self._strict_transform_field(
                    item, item_schemas, path + [index]))
            return items
        return value

    def _strict_conjuncts(self, schema):
        if not isinstance(schema, dict):
            return [schema]
        if 'allOf' in schema:
            result = []
            for subschema in schema['allOf']:
                result.extend(self._strict_conjuncts(subschema))
            return result
        return [schema]

    def _transform_strict(self, data, schema, path):
        if not isinstance(schema, dict) or SchemaKey.ref in schema:
            return True, data

        if 'anyOf' in schema and 'allOf' not in schema:
            for subschema in schema['anyOf']:
                errors_before = len(self.errors)
                failures_before = len(self.failures)
                success, transformed = self._transform_strict(data, subschema, path)
                if success:
                    del self.errors[errors_before:]
                    del self.failures[failures_before:]
                    return True, transformed
                del self.errors[errors_before:]
                del self.failures[failures_before:]
            return self._strict_error(path, data, schema, 'no anyOf branch accepted')

        options = self._strict_type_options(schema)
        if options is None:
            return True, data

        if 'object' in options and (
                schema.get('type') == 'object'
                or 'properties' in schema
                or 'patternProperties' in schema):
            if data is None:
                return True, None
            if not isinstance(data, dict):
                return self._strict_error(path, data, schema, 'expected an object')
            result = {}
            for key, item in data.items():
                field_schemas = self._declared_schemas(schema, key)
                if not field_schemas:
                    result[key] = item
                    self.removed.add(".".join(map(str, path + [key])))
                    continue
                result[key] = self._strict_transform_field(
                    item, field_schemas, path + [key])
                if self.failures:
                    return False, None
            return True, result

        if 'array' in options and schema.get('type') == 'array':
            if data is None:
                return True, None
            if not isinstance(data, list):
                return self._strict_error(path, data, schema, 'expected an array')
            if 'items' not in schema:
                return True, data
            result = []
            for index, item in enumerate(data):
                result.append(self._strict_transform_field(
                    item, [schema['items']], path + [index]))
                if self.failures:
                    return False, None
            return True, result

        conjunctions = self._strict_conjuncts(schema)
        accepted = []
        for typ, candidate in self._strict_candidates(data, options):
            if all(self._strict_accepts(candidate, typ, subschema)
                   for subschema in conjunctions):
                accepted.append((typ, candidate))

        if not accepted:
            return self._strict_error(
                path, data, schema, 'value is not permitted by every applicable rule')

        accepted.sort(key=lambda item: 0 if item[0] in ('integer', 'number')
                      else 1 if item[0] == 'string' else 2)
        typ, candidate = accepted[0]
        return True, self._strict_finalize(candidate, typ, conjunctions, path)

    def _transform_object(self, data, schema, path, pattern_properties):
        # We do not necessarily have a dict to transform here. The schema's
        # type could contain multiple possible values. Eg:
        #     ["null", "object", "string"]
        if not isinstance(data, dict):
            return False, data

        # Don't touch an empty schema
        if schema == {} and not pattern_properties:
            return True, data

        result = {}
        successes = []
        for key, value in data.items():
            # patternProperties are a map of {"pattern": { schema...}}
            pattern_schemas = [schema for pattern, schema
                               in (pattern_properties or {}).items()
                               if re.match(pattern, key)]
            if key in schema or pattern_schemas:
                sub_schema = schema.get(key, {'anyOf': pattern_schemas})
                success, subdata = self.transform_recur(value, sub_schema, path + [key])
                successes.append(success)
                result[key] = subdata
            else:
                # track that field has been removed because it wasn't
                # found in the schema. This likely indicates some problem
                # with discovery but rather than failing the run because
                # new data was added we'd rather continue the sync and
                # allow customers to indicate that they want the new data.
                self.removed.add(".".join(map(str, path + [key])))

        return all(successes), result

    def _transform_array(self, data, schema, path):
        # We do not necessarily have a list to transform here. The schema's
        # type could contain multiple possible values. Eg:
        #     ["null", "array", "integer"]
        if not isinstance(data, list):
            return False, data
        result = []
        successes = []
        for i, row in enumerate(data):
            success, subdata = self.transform_recur(row, schema, path + [i])
            successes.append(success)
            result.append(subdata)

        return all(successes), result

    def _transform_datetime(self, value):
        if value is None or value == "":
            return None # Short circuit in the case of null or empty string

        if self.integer_datetime_fmt not in VALID_DATETIME_FORMATS:
            raise Exception("Invalid integer datetime parsing option")

        if self.integer_datetime_fmt == NO_INTEGER_DATETIME_PARSING:
            return string_to_datetime(value)
        else:
            try:
                if self.integer_datetime_fmt == UNIX_SECONDS_INTEGER_DATETIME_PARSING:
                    return unix_seconds_to_datetime(value)
                else:
                    return unix_milliseconds_to_datetime(value)
            except:
                return string_to_datetime(value)

    def _transform(self, data, typ, schema, path):
        if self.pre_hook:
            data = self.pre_hook(data, typ, schema)

        if typ == "null":
            if data is None or data == "":
                return True, None
            else:
                return False, None

        elif typ == "string" and schema.get("format") == "date-time":
            data = self._transform_datetime(data)
            if data is None:
                return False, None

            return True, data
        elif typ == "string" and schema.get("format") == "singer.decimal":
            if data is None:
                return False, None

            if isinstance(data, (str, float, int)):
                try:
                    return True, str(decimal.Decimal(str(data)))
                except:
                    return False, None
            elif isinstance(data, decimal.Decimal):
                try:
                    if data.is_snan():
                        return True, 'NaN'
                    else:
                        return True, str(data)
                except:
                    return False, None

            return False, None
        elif typ == "object":
            # Objects do not necessarily specify properties
            return self._transform_object(data,
                                          schema.get("properties", {}),
                                          path,
                                          schema.get(SchemaKey.pattern_properties))

        elif typ == "array":
            return self._transform_array(data, schema["items"], path)

        elif typ == "string":
            if data is not None:
                try:
                    return True, str(data)
                except:
                    return False, None
            else:
                return False, None

        elif typ == "integer":
            if isinstance(data, str):
                data = data.replace(",", "")

            try:
                return True, int(data)
            except:
                return False, None

        elif typ == "number":
            if isinstance(data, str):
                data = data.replace(",", "")

            try:
                return True, float(data)
            except:
                return False, None

        elif typ == "boolean":
            if isinstance(data, str) and data.lower() == "false":
                return True, False

            try:
                return True, bool(data)
            except:
                return False, None

        else:
            return False, None


class PageConflict(SchemaMismatch):
    """Raised when two rows of one page collide on the primary key."""

    def __init__(self, errors, key, conflicts):
        self.key = key
        self.conflicts = conflicts
        super().__init__(errors)


class RecordError(SchemaMismatch):
    """Raised when an independently publishable RECORD cannot be released."""

    def __init__(self, errors, key=None):
        self.key = key
        super().__init__(errors)


def _selected_columns(schema, metadata, parent=()):
    properties = (schema.get('properties') or {})
    selected = {}
    for name in properties:
        breadcrumb = parent + ('properties', name)
        explicit = (singer.metadata.get(metadata, breadcrumb, 'selected')
                    if metadata else None)
        inclusion = (singer.metadata.get(metadata, breadcrumb, 'inclusion')
                     if metadata else None)
        selected[name] = not (explicit is False or inclusion == 'unsupported')
    return selected


def _detail_pages(record, array_field):
    details = (record or {}).get(array_field)
    if not isinstance(details, list):
        return None
    return details


def transform_page(record, schema, array_field, key_properties, metadata=None,
                   integer_datetime_fmt=NO_INTEGER_DATETIME_PARSING,
                   pre_hook=None):
    """Transform and validate one independently publishable page.

    ``record`` is a RECORD's payload; ``array_field`` names the detail array
    whose field combination defines the page key.  Keys are computed from the
    transformed rows and from the columns actually selected for the page, so
    two source values that collapse to the same released key are rejected.
    """
    transformer = Transformer(integer_datetime_fmt, pre_hook, strict=True)
    transformed = transformer.transform(record, schema, metadata=metadata)

    details = _detail_pages(transformed, array_field)
    if details is None:
        raise RecordError(transformer.errors)
    _ = details

    schema_for_array = ((schema.get('properties') or {}).get(array_field)
                        or (schema.get('items') or {}))
    item_schema = schema_for_array.get('items') or {}
    selected = _selected_columns(item_schema, metadata,
                                 parent=('properties', array_field, 'items'))

    for key_name in key_properties:
        if not selected.get(key_name, False):
            transformer.errors.append(Error(
                [array_field, key_name], None, item_schema.get('properties', {}).get(key_name),
                logging_level=LOGGER.level,
                reason='key column was not selected for the published page'))
            raise RecordError(transformer.errors, key_name)

    seen = {}
    conflicts = []
    for index, row in enumerate(details):
        key = []
        for key_name in key_properties:
            if key_name not in row:
                transformer.errors.append(Error(
                    [array_field, index, key_name], None,
                    item_schema.get('properties', {}).get(key_name),
                    logging_level=LOGGER.level,
                    reason='key column is missing from the published row'))
                raise RecordError(transformer.errors, key_name)
            key.append((type(row[key_name]).__name__, row[key_name]))
        key = tuple(key)
        if key in seen:
            conflicts.append((seen[key], index))
        else:
            seen[key] = index

    if conflicts:
        for first, second in conflicts:
            transformer.errors.append(Error(
                [array_field, first], None,
                item_schema.get('properties', {}).get(key_properties[0]) if key_properties else None,
                logging_level=LOGGER.level,
                reason=(f'duplicate key resolved from array item {second}; '
                        f'both items conflict on {list(key_properties)}')))
            transformer.errors.append(Error(
                [array_field, second], None,
                item_schema.get('properties', {}).get(key_properties[0]) if key_properties else None,
                logging_level=LOGGER.level,
                reason=(f'duplicate key resolved from array item {first}; '
                        f'both items conflict on {list(key_properties)}')))
        first, second = conflicts[0]
        raise PageConflict(transformer.errors, key, (first, second))

    return transformed


def transform(data, schema, integer_datetime_fmt=NO_INTEGER_DATETIME_PARSING,
              pre_hook=None, metadata=None, strict=False):
    """
    Applies schema (and integer_datetime_fmt, if supplied) to data, transforming
    each field in data to the type specified in schema. If no type matches a
    data field, this throws an Exception.

    This applies types in order with the exception of 'null', which is always
    applied last.

    The valid types are: integer, number, boolean, array, object, null, string,
    and string with date-time format.

    If an integer_datetime_fmt is supplied, integer values in fields with date-
    time formats are appropriately parsed as unix seconds or unix milliseconds.

    The pre_hook should be a callable that takes data, type, and schema and
    returns the transformed data to be fed into the _transform function.
    """
    transformer = Transformer(integer_datetime_fmt, pre_hook, strict=strict)
    return transformer.transform(data, schema, metadata=metadata)

def _transform_datetime(value, integer_datetime_fmt=NO_INTEGER_DATETIME_PARSING):
    transformer = Transformer(integer_datetime_fmt)
    return transformer._transform_datetime(value)

def resolve_schema_references(schema, refs=None):
    '''Resolves and replaces json-schema $refs with the appropriate dict.

    Recursively walks the given schema dict, converting every instance
    of $ref in a 'properties' structure with a resolved dict.

    This modifies the input schema and also returns it.

    Arguments:
        schema:
            the schema dict
        refs:
            a dict of <string, dict> which forms a store of referenced schemata

    Returns:
        schema
    '''
    refs = refs or {}
    return _resolve_schema_references(schema, RefResolver("", schema, store=refs))

def _resolve_schema_references(schema, resolver):
    if SchemaKey.ref in schema:
        reference_path = schema.pop(SchemaKey.ref, None)
        resolved = resolver.resolve(reference_path)[1]
        schema.update(resolved)
        return _resolve_schema_references(schema, resolver)

    if SchemaKey.properties in schema:
        for k, val in schema[SchemaKey.properties].items():
            schema[SchemaKey.properties][k] = _resolve_schema_references(val, resolver)

    if SchemaKey.pattern_properties in schema:
        for k, val in schema[SchemaKey.pattern_properties].items():
            schema[SchemaKey.pattern_properties][k] = _resolve_schema_references(val, resolver)

    if SchemaKey.items in schema:
        schema[SchemaKey.items] = _resolve_schema_references(schema[SchemaKey.items], resolver)

    if SchemaKey.any_of in schema:
        for i, element in enumerate(schema[SchemaKey.any_of]):
            schema[SchemaKey.any_of][i] = _resolve_schema_references(element, resolver)

    return schema
