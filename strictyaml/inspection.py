"""
Read only inspection of a single CommaSeparated scalar field.

Unlike ordinary schema validation, inspecting a field never stops at the
first bad item: every comma separated item gets its own report with a half
open character range pointing at the item's literal inside the original,
unmodified YAML text.

Only a field of a plain (block style) mapping is inspected, and only scalars
written as double quoted strings, plain scalars or folded block scalars are
understood.  The regular load() behavior is not changed by this module.
"""

from collections import namedtuple

from strictyaml import ruamel
from strictyaml import exceptions
from strictyaml.parser import StrictYAMLLoader
from strictyaml.ruamel.nodes import MappingNode, ScalarNode
from strictyaml.ruamel.scanner import RoundTripScanner
from strictyaml.scalar import ScalarValidator
from strictyaml import utils


LINE_BREAKS = "\n\r\x85\u2028\u2029"

FoldSpace = namedtuple("FoldSpace", ["position", "start", "end"])


class ItemValidationFailure(Exception):
    def __init__(self, expecting, found):
        self.expecting = expecting
        self.found = found

    def __str__(self):
        return "{0}, found {1}".format(self.expecting, self.found)


class _LiteScalarChunk(object):
    """
    Exposes the small surface of YAMLChunk that scalar validators use,
    without any document or pointer bookkeeping.
    """

    def __init__(self, contents):
        self.contents = contents

    def found(self):
        if self.contents == "":
            return "a blank string"
        if utils.is_integer(self.contents):
            return "an arbitrary integer"
        if utils.is_decimal(self.contents):
            return "an arbitrary number"
        return "arbitrary text"

    def expecting_but_found(self, expecting, found=None):
        raise ItemValidationFailure(
            expecting, self.found() if found is None else found
        )


class CommaItemReport(object):
    """
    Report for one comma separated item.

    ``start`` and ``end`` are a half open range of character offsets in the
    original YAML text, so ``raw_text[start:end]`` is the literal actually
    written for the item.  ``text`` is the decoded item value.  When the
    decoded item contains spaces produced by line folding, their positions
    (relative to the item) and source ranges are listed in ``folded_spaces``.
    """

    def __init__(
        self,
        index,
        start,
        end,
        literal,
        text,
        valid,
        value,
        message,
        folded_spaces,
        spans,
    ):
        self.index = index
        self.start = start
        self.end = end
        self.literal = literal
        self.text = text
        self.valid = valid
        self.value = value
        self.message = message
        self.folded_spaces = folded_spaces
        self.spans = spans

    def character_span(self, position):
        """
        Half open source range of the decoded character at ``position``
        inside this item (e.g. lets an editor point at the 'n' and the 'o'
        of a folded 'n o' separately).
        """
        return self.spans[position]

    def __repr__(self):
        return "CommaItemReport({0}, {1}:{2}, {3!r}, valid={4})".format(
            self.index, self.start, self.end, self.literal, self.valid
        )


class CommaFieldInspection(object):
    """
    Result of inspecting one CommaSeparated field of one YAML document.
    """

    def __init__(self, field, items, raw_text):
        self._field = field
        self._items = items
        self._raw_text = raw_text

    @property
    def field(self):
        return self._field

    @property
    def items(self):
        return self._items

    @property
    def raw_text(self):
        return self._raw_text

    def __iter__(self):
        return iter(self._items)

    def __len__(self):
        return len(self._items)


def inspect_comma_field(yaml_string, field, item_validator, label="<unicode string>"):
    """
    Inspect the ``CommaSeparated(item_validator)`` field named ``field``.

    The document is parsed first; if it cannot be parsed at all, the native
    ruamel YAMLError is raised rather than any seemingly valid numbers.

    Splitting and per item validation follow the decoded commas and the
    existing item validator rules.  Every item, valid or not, is reported in
    original order.
    """
    if not utils.is_string(yaml_string):
        raise TypeError("StrictYAML can only read a string of valid YAML.")
    assert isinstance(item_validator, ScalarValidator), (
        "item_validator must be a ScalarValidator"
    )

    document_node = _parse_document_node(yaml_string, label)

    if not isinstance(document_node, MappingNode):
        raise ruamel.YAMLError(
            "expected a plain mapping at the top of the document"
        )

    field_node = _find_field_node(document_node, field, label)
    if field_node is None:
        raise ruamel.YAMLError(
            "field '{0}' was not found in the mapping".format(field)
        )
    if not isinstance(field_node, ScalarNode):
        raise ruamel.YAMLError("field '{0}' is not a scalar".format(field))

    decoded, spans, fold_spaces = _decode_with_source_map(field_node, yaml_string)

    reports = []
    if decoded != "":
        for item_index, (item_start, item_end) in enumerate(
            utils.comma_separated_positions(decoded)
        ):
            reports.append(
                _build_item_report(
                    item_index,
                    item_start,
                    item_end,
                    decoded,
                    spans,
                    fold_spaces,
                    yaml_string,
                    item_validator,
                )
            )

    return CommaFieldInspection(field, reports, yaml_string)


def _parse_document_node(yaml_string, label):
    loader_class = type(
        "DynamicStrictYAMLLoader",
        (StrictYAMLLoader,),
        {"label": label, "allow_flow_style": False},
    )
    loader = loader_class(yaml_string)
    try:
        return loader.get_single_node()
    except ruamel.YAMLError as parse_error:
        if getattr(parse_error, "context_mark", None) is not None:
            parse_error.context_mark.name = label
        if getattr(parse_error, "problem_mark", None) is not None:
            parse_error.problem_mark.name = label
        raise
    finally:
        loader.dispose()


def _find_field_node(mapping_node, field, label):
    seen = set()
    field_node = None
    for key_node, value_node in mapping_node.value:
        if not isinstance(key_node, ScalarNode):
            continue
        if key_node.value in seen:
            # Match the native loader, which refuses duplicate mapping keys.
            key_node.start_mark.name = label
            key_node.end_mark.name = label
            raise exceptions.DuplicateKeysDisallowed(
                "While parsing",
                key_node.start_mark,
                "Duplicate key '{0}' found".format(key_node.value),
                key_node.end_mark,
            )
        seen.add(key_node.value)
        if key_node.value == field:
            field_node = value_node
    return field_node


def _decode_with_source_map(node, raw_text):
    """
    Return (decoded value, per decoded character source spans, fold spaces).

    spans[i] is the half open range in raw_text of the source fragment that
    decoded character i came from.  Escape sequences map each decoded
    character back to the whole original escape, and folded spaces map back
    to the source line break which produced them.
    """
    if node.style == '"':
        return _double_quoted_map(node, raw_text)
    if node.style == ">":
        return _folded_map(node, raw_text)
    if node.style is None:
        start = node.start_mark.index
        spans = [
            (start + offset, start + offset + 1)
            for offset in range(len(node.value))
        ]
        return node.value, spans, []
    raise ruamel.YAMLError(
        "field must be a double quoted, plain or folded scalar"
    )


def _double_quoted_map(node, raw_text):
    content_start = node.start_mark.index + 1
    content_end = node.end_mark.index - 1

    decoded = []
    spans = []
    index = content_start

    while index < content_end:
        char = raw_text[index]

        if char in " \t":
            run_end = index
            while run_end < content_end and raw_text[run_end] in " \t":
                run_end += 1
            if run_end < content_end and raw_text[run_end] in LINE_BREAKS:
                # Trailing whitespace before a line break is folded away.
                index = _consume_quoted_break_run(
                    raw_text, run_end, content_end, decoded, spans
                )
            else:
                for position in range(index, run_end):
                    decoded.append(raw_text[position])
                    spans.append((position, position + 1))
                index = run_end
            continue

        if char in LINE_BREAKS:
            index = _consume_quoted_break_run(
                raw_text, index, content_end, decoded, spans
            )
            continue

        if char != "\\":
            decoded.append(char)
            spans.append((index, index + 1))
            index += 1
            continue

        escape_char = raw_text[index + 1]

        if escape_char in RoundTripScanner.ESCAPE_REPLACEMENTS:
            value = RoundTripScanner.ESCAPE_REPLACEMENTS[escape_char]
            escape_end = index + 2
        elif escape_char in RoundTripScanner.ESCAPE_CODES:
            digit_count = RoundTripScanner.ESCAPE_CODES[escape_char]
            digits = raw_text[index + 2 : index + 2 + digit_count]
            value = chr(int(digits, 16))
            escape_end = index + 2 + digit_count
        elif escape_char in LINE_BREAKS:
            # Escaped line break: the break and following indentation vanish.
            index = _consume_line_break(raw_text, index + 1)
            while index < content_end and raw_text[index] in " \t":
                index += 1
            continue
        else:
            raise ruamel.YAMLError(
                "found unknown escape character {0!r}".format(escape_char)
            )

        for decoded_char in value:
            decoded.append(decoded_char)
            spans.append((index, escape_end))
        index = escape_end

    return "".join(decoded), spans, []


def _consume_quoted_break_run(raw_text, index, content_end, decoded, spans):
    """
    Apply YAML's double quoted line folding to a run starting at a break.

    A single line break folds to one space (its evidence is the source
    break); blank lines make the extra breaks survive.  Indentation of the
    final line is consumed and never appears in the decoded value.
    """
    first_start = index
    first_end = _consume_line_break(raw_text, index)
    first_break = _normalized_break(raw_text, first_start, first_end)

    further_breaks = []
    probe = first_end
    while True:
        while probe < content_end and raw_text[probe] in " \t":
            probe += 1
        if probe < content_end and raw_text[probe] in LINE_BREAKS:
            break_start = probe
            break_end = _consume_line_break(raw_text, probe)
            further_breaks.append(
                (break_start, break_end, _normalized_break(raw_text, break_start, break_end))
            )
            probe = break_end
        else:
            break

    if first_break != "\n":
        decoded.append(first_break)
        spans.append((first_start, first_end))
        for break_start, break_end, break_value in further_breaks:
            decoded.append(break_value)
            spans.append((break_start, break_end))
    elif further_breaks:
        for break_start, break_end, break_value in further_breaks:
            decoded.append(break_value)
            spans.append((break_start, break_end))
    else:
        decoded.append(" ")
        spans.append((first_start, first_end))

    while probe < content_end and raw_text[probe] in " \t":
        probe += 1
    return probe


def _folded_map(node, raw_text):
    marked = node.value
    region_start = _folded_content_start(node, raw_text)
    region_end = node.end_mark.index
    lines = _folded_source_lines(raw_text, region_start, region_end)

    decoded = []
    spans = []
    fold_spaces = []
    line_index = 0
    marked_index = 0

    while marked_index < len(marked):
        if marked[marked_index] == "\a":
            # A bell stands for one source line break.  Its decoded form is the
            # following character: a space when folded, a retained newline when
            # the fold was suppressed (blank or more indented following line).
            marked_index += 1
            separator = marked[marked_index]
            newline_span = lines[line_index].break_span
            decoded.append(separator)
            spans.append(newline_span)
            if separator == " ":
                fold_spaces.append(
                    FoldSpace(len(decoded) - 1, newline_span[0], newline_span[1])
                )
            marked_index += 1
            line_index += 1
            continue

        if marked[marked_index] == "\n":
            # A line break without a bell: chomping trailing break or a break
            # left over from a run of blank lines.
            newline_span = lines[line_index].break_span
            decoded.append("\n")
            spans.append(newline_span)
            marked_index += 1
            line_index += 1
            continue

        next_separator = _next_separator(marked, marked_index)
        content_run = marked[marked_index:next_separator]
        line_index = _next_content_line(lines, line_index)
        source_line = lines[line_index]
        mapped = raw_text[source_line.content_start : source_line.content_end]
        if mapped != content_run:
            raise ruamel.YAMLError(
                "could not map folded scalar content back to its source"
            )
        for offset in range(len(content_run)):
            decoded.append(content_run[offset])
            spans.append(
                (
                    source_line.content_start + offset,
                    source_line.content_start + offset + 1,
                )
            )
        marked_index = next_separator

    return "".join(decoded), spans, fold_spaces


_FoldedLine = namedtuple(
    "_FoldedLine", ["blank", "content_start", "content_end", "break_span"]
)


def _folded_source_lines(raw_text, region_start, region_end):
    lines = []
    index = region_start
    block_indent = None

    while index < region_end:
        line_start = index
        while index < region_end and raw_text[index] == " ":
            index += 1
        after_indent = index
        while index < region_end and raw_text[index] not in LINE_BREAKS:
            index += 1
        content_end = index
        blank = content_end == after_indent
        if not blank and block_indent is None:
            block_indent = after_indent - line_start
        break_end = _consume_line_break(raw_text, index)
        if index < region_end:
            index = break_end

        if blank:
            content_start = content_end = after_indent
        else:
            content_start = line_start + (block_indent or 0)
        lines.append(
            _FoldedLine(
                blank=blank,
                content_start=content_start,
                content_end=content_end,
                break_span=(content_end, break_end),
            )
        )

    return lines


def _next_content_line(lines, line_index):
    while lines[line_index].blank:
        line_index += 1
    return line_index


def _next_separator(marked, index):
    next_bell = marked.find("\a", index)
    next_newline = marked.find("\n", index)
    candidates = [position for position in (next_bell, next_newline) if position >= 0]
    return min(candidates) if candidates else len(marked)


def _folded_content_start(node, raw_text):
    index = node.start_mark.index
    while index < len(raw_text) and raw_text[index] not in LINE_BREAKS:
        index += 1
    return _consume_line_break(raw_text, index)


def _consume_line_break(raw_text, index):
    if index >= len(raw_text):
        return index
    if raw_text[index : index + 2] == "\r\n":
        return index + 2
    if raw_text[index : index + 3] in ("\u2028", "\u2029"):
        return index + 3
    if raw_text[index] in LINE_BREAKS:
        return index + 1
    return index


def _normalized_break(raw_text, start, end):
    # The YAML scanner turns CR, CRLF and NEL into LF but keeps U+2028/2029.
    break_text = raw_text[start:end]
    if break_text in ("\r", "\r\n", "\x85"):
        return "\n"
    return break_text


def _build_item_report(
    item_index,
    item_start,
    item_end,
    decoded,
    spans,
    fold_spaces,
    raw_text,
    item_validator,
):
    item_text = decoded[item_start:item_end]
    item_spans = spans[item_start:item_end]

    if item_end > item_start:
        source_start = spans[item_start][0]
        source_end = spans[item_end - 1][1]
    else:
        source_start = source_end = spans[item_start][0]

    literal = raw_text[source_start:source_end]

    item_fold_spaces = [
        FoldSpace(fold.position - item_start, fold.start, fold.end)
        for fold in fold_spaces
        if item_start <= fold.position < item_end
    ]

    valid = True
    value = None
    message = None
    try:
        value = item_validator.validate_scalar(_LiteScalarChunk(item_text))
    except ItemValidationFailure as failure:
        valid = False
        message = str(failure)

    return CommaItemReport(
        index=item_index,
        start=source_start,
        end=source_end,
        literal=literal,
        text=item_text,
        valid=valid,
        value=value,
        message=message,
        folded_spaces=item_fold_spaces,
        spans=item_spans,
    )
