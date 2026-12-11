"""Cell reference and range helpers (A1 notation)."""

import re

CELL_RE = re.compile(r"^([A-Za-z]+)([0-9]+)$")


def col_to_index(letters):
    index = 0
    for char in letters.upper():
        if not "A" <= char <= "Z":
            raise ValueError("invalid column: %r" % letters)
        index = index * 26 + (ord(char) - 64)
    return index


def index_to_col(index):
    if index < 1:
        raise ValueError("column index must be >= 1")
    letters = ""
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def parse_cell(ref):
    match = CELL_RE.match(ref.strip())
    if not match:
        raise ValueError("invalid cell reference: %r" % ref)
    return int(match.group(2)), col_to_index(match.group(1))


def cell_ref(row, col):
    return "%s%d" % (index_to_col(col), row)


def parse_range(ref):
    ref = ref.strip()
    if ":" in ref:
        first, last = ref.split(":", 1)
    else:
        first = last = ref
    row1, col1 = parse_cell(first)
    row2, col2 = parse_cell(last)
    return min(row1, row2), min(col1, col2), max(row1, row2), max(col1, col2)


def range_ref(row1, col1, row2, col2):
    if (row1, col1) == (row2, col2):
        return cell_ref(row1, col1)
    return "%s:%s" % (cell_ref(row1, col1), cell_ref(row2, col2))


def cells_in_range(row1, col1, row2, col2):
    return [(row, col) for row in range(row1, row2 + 1) for col in range(col1, col2 + 1)]


def ranges_intersect(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def range_contains(outer, row, col):
    return outer[0] <= row <= outer[2] and outer[1] <= col <= outer[3]


def bounding_box(ranges):
    ranges = list(ranges)
    return (
        min(r[0] for r in ranges),
        min(r[1] for r in ranges),
        max(r[2] for r in ranges),
        max(r[3] for r in ranges),
    )
