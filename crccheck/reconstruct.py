""" Analyse and reconstruct partially unknown data from CRC receipts.

    A reel is a byte string whose already known bits are final.  A number of
    bits may still be provisional.  Each seal describes a byte range of the
    original reel, a CRC class, the output bits which were actually observed,
    and the observed value.  All seals of a batch share one fixture direction.

    CRC output is affine over GF(2).  With x_j = 1 meaning "flip provisional
    bit j relativ to the draft", every observed output bit is one linear
    equation over x.  The code therefore solves whole families of reels at
    once instead of enumerating candidate reels.
"""
import argparse
import json
import sys
from dataclasses import dataclass, field

from crccheck import crc as crcmodule
from crccheck.crc import ALLCRCCLASSES_ALIASES, CrcBase

FORWARD = "forward"
REVERSE = "reverse"
DIRECTIONS = (FORWARD, REVERSE)


def _popcount(value):
    return bin(value).count("1")


def _parity(value):
    return _popcount(value) & 1


def _bit_iterator(value):
    while value:
        low = value & -value
        yield low.bit_length() - 1
        value ^= low


def bit_coord(byte, bit):
    """Return ``(byte, bit)`` after validating a physical bit coordinate."""
    byte = int(byte)
    bit = int(bit)
    if byte < 0:
        raise ValueError("byte index must not be negative")
    if not 0 <= bit <= 7:
        raise ValueError("bit index must be in range 0..7 (0 is the LSB)")
    return byte, bit


def parse_unknown_bits(spec):
    """Normalise several convenient forms to a list of ``UnknownBit``.

    Accepted forms are pairs ``[byte, bit]``, dictionaries with ``byte`` and
    ``bit`` keys, strings ``"byte:bit"``, and a single integer meaning a flat
    bit index with bit 0 being the least significant bit of byte 0.
    """
    if spec is None:
        return []
    if isinstance(spec, dict) and "bits" in spec:
        spec = spec["bits"]
    result = []
    seen = set()
    for item in spec:
        if isinstance(item, UnknownBit):
            unknown = item
        elif isinstance(item, int):
            byte, bit = divmod(item, 8)
            unknown = UnknownBit(byte, bit)
        elif isinstance(item, str):
            left, right = item.replace(",", ":").split(":")
            unknown = UnknownBit(int(left, 0), int(right, 0))
        elif isinstance(item, dict):
            unknown = UnknownBit(item["byte"], item["bit"],
                                 item.get("cost", 1))
        else:
            byte, bit = item
            unknown = UnknownBit(byte, bit)
        if unknown.coord in seen:
            raise ValueError(
                "duplicate provisional bit {0[0]}:{0[1]}".format(unknown.coord))
        seen.add(unknown.coord)
        result.append(unknown)
    return result


def _coerce_bytes(data, length=None):
    if isinstance(data, str):
        text = data.replace(" ", "").replace("_", "").replace(":", "")
        if text.lower().startswith("0x"):
            text = text[2:]
        try:
            raw = bytes.fromhex(text)
        except ValueError:
            raise ValueError("data string must contain hexadecimal bytes")
    elif isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
    else:
        raw = bytes(int(value) for value in data)
    if length is not None and len(raw) != length:
        raise ValueError("data length does not match the specified reel length")
    return raw


def _coerce_cost(cost):
    cost = int(cost)
    if cost < 0:
        raise ValueError("flip costs must not be negative")
    return cost


def resolve_crc_class(name):
    """Resolve a CRC class name, alias, or generic ``Crc(...)`` expression."""
    if isinstance(name, type) and issubclass(name, CrcBase):
        return name
    name = str(name).strip()
    if name.startswith("Crc(") and name.endswith(")"):
        from crccheck.__main__ import getcls
        return getcls(name)
    cls = getattr(crcmodule, name, None)
    if cls is not None and issubclass(cls, CrcBase):
        return cls
    for candidate in ALLCRCCLASSES_ALIASES:
        if name in candidate._names or name == candidate.__name__:
            return candidate
    raise ValueError("unknown CRC class {0!r}".format(name))


def crc_width(cls):
    return int(cls.width())


def full_output_mask(cls):
    return (1 << crc_width(cls)) - 1


def normalise_output_mask(cls, mask):
    if mask is None:
        return full_output_mask(cls)
    if isinstance(mask, str):
        if mask.lower().startswith("0x"):
            mask = int(mask, 16)
        elif mask.lower() in ("full", "all"):
            return full_output_mask(cls)
        else:
            mask = int(mask, 0)
    mask = int(mask)
    width = crc_width(cls)
    if mask < 0 or mask > full_output_mask(cls):
        raise ValueError("output mask does not fit the CRC width")
    return mask


def transform_for_fixture(segment, direction, start=0):
    """Return the bytes handed to the seal machine.

    The machine is loaded with two-byte registration pieces.  In the reverse
    fixture direction the two bytes inside every piece are swapped; a
    trailing unpaired byte is passed through unchanged.  The piece boundaries
    are relative to the fed range, so original reel coordinates are not
    renamed by the seal.
    """
    if direction == FORWARD:
        return bytes(segment)
    if direction != REVERSE:
        raise ValueError("fixture direction must be 'forward' or 'reverse'")
    out = bytearray(segment)
    for offset in range(0, len(out) - 1, 2):
        out[offset], out[offset + 1] = out[offset + 1], out[offset]
    return bytes(out)


class UnknownBit(object):
    byte: int
    bit: int
    cost: int = 1

    def __init__(self, byte, bit, cost=1):
        self.byte = int(byte)
        self.bit = int(bit)
        self.cost = _coerce_cost(cost)
        bit_coord(self.byte, self.bit)

    @property
    def coord(self):
        return self.byte, self.bit

    @property
    def flat_index(self):
        return self.byte * 8 + self.bit


@dataclass(frozen=True)
class Seal(object):
    start: int
    end: int
    crc: str
    value: int
    output_mask: int = None
    fixture: bool = False
    name: str = ""

    def __post_init__(self):
        start = int(self.start)
        end = int(self.end)
        if start < 0 or end <= start:
            raise ValueError("seal range must be a non-empty [start, end) range")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        cls = resolve_crc_class(self.crc)
        mask = normalise_output_mask(cls, self.output_mask)
        object.__setattr__(self, "output_mask", mask)
        object.__setattr__(self, "value", int(self.value) & mask)
        object.__setattr__(self, "fixture", bool(self.fixture))
        object.__setattr__(self, "name", str(self.name) if self.name else "seal@{0}-{1}".format(start, end))
        object.__setattr__(self, "crc", cls)

    @property
    def crccls(self):
        return self.crc

    @property
    def crcname(self):
        return self.crccls.__name__

    @property
    def length(self):
        return self.end - self.start

    @property
    def is_full_output(self):
        return self.output_mask == full_output_mask(self.crccls)

    @property
    def output_bits(self):
        return list(_bit_iterator(self.output_mask))

    def as_dict(self):
        return {
            "name": self.name,
            "start": self.start,
            "end": self.end,
            "crc": self.crcname,
            "value": self.value,
            "output_mask": self.output_mask,
            "output_bits": self.output_bits,
            "full_output": self.is_full_output,
            "fixture": self.fixture,
        }


def parse_seal(item, index=0):
    if isinstance(item, Seal):
        return item
    if not isinstance(item, dict):
        raise ValueError("each seal must be an object")
    start = item.get("start", item.get("offset"))
    if start is None:
        raise ValueError("seal {0} has no start".format(index))
    end = item.get("end", item.get("stop"))
    if end is None and "length" in item:
        end = int(start) + int(item["length"])
    if end is None:
        raise ValueError("seal {0} has no end or length".format(index))
    mask = item.get("output_mask", item.get("mask"))
    if mask is None and "output_bits" in item:
        bits = item["output_bits"]
        mask = 0
        for bit in bits:
            mask |= 1 << int(bit)
    return Seal(
        start=start,
        end=end,
        crc=item.get("crc", item.get("class")),
        value=item.get("value", item.get("observed", item.get("result"))),
        output_mask=mask,
        fixture=item.get("fixture", False),
        name=item.get("name", ""),
    )


def crc_receipt(segment, cls, direction=FORWARD, start=0):
    """Calculate the full CRC output of one acceptance-machine read."""
    return cls.calc(transform_for_fixture(segment, direction, start))


def check_receipt(reel, seal, direction=FORWARD):
    """Check one seal against a reel, honouring the observed-output mask.

    A seal without the fixture flag always uses the bytes as observed; the
    batch direction only affects seals which are marked as fixture feeds.
    """
    reel = _coerce_bytes(reel)
    if seal.end > len(reel):
        raise ValueError("seal range lies outside the reel")
    if not seal.fixture:
        direction = FORWARD
    full = crc_receipt(reel[seal.start:seal.end], seal.crccls, direction,
                       seal.start)
    observed = full & seal.output_mask
    return SealCheck(
        seal=seal,
        direction=direction,
        full_result=full,
        observed=observed,
        expected=seal.value,
        ok=observed == seal.value,
    )


@dataclass
class SealCheck(object):
    seal: Seal
    direction: str
    full_result: int
    observed: int
    expected: int
    ok: bool

    def as_dict(self):
        result = self.seal.as_dict()
        result.update({
            "direction": self.direction,
            "full_result": self.full_result,
            "observed": self.observed,
            "expected": self.expected,
            "ok": self.ok,
            "full_output_checked": self.seal.is_full_output,
        })
        return result


class SolveError(Exception):
    """Raised when a constraint request cannot be represented."""


MAX_EXHAUSTIVE_FREE = 24


def _rref(rows, nvars):
    rows = [[int(coeff), int(rhs) & 1] for coeff, rhs in rows]
    pivots = []
    rank = 0
    for col in range(nvars):
        pivot = None
        for index in range(rank, len(rows)):
            if (rows[index][0] >> col) & 1:
                pivot = index
                break
        if pivot is None:
            continue
        rows[rank], rows[pivot] = rows[pivot], rows[rank]
        coeff, rhs = rows[rank]
        for index in range(len(rows)):
            if index == rank:
                continue
            if (rows[index][0] >> col) & 1:
                rows[index][0] ^= coeff
                rows[index][1] ^= rhs
        pivots.append((col, rank))
        rank += 1
    for index in range(rank, len(rows)):
        if rows[index][0] == 0 and rows[index][1]:
            return None, rows, pivots, rank
    return rows, rows, pivots, rank


def _weighted_cost(vector, costs):
    total = 0
    for index in _bit_iterator(vector):
        total += costs[index]
    return total


def _particular_and_basis(nvars, rows, pivots, rank):
    pivot_cols = [col for col, _ in pivots]
    pivot_row_for = {col: index for col, index in pivots}
    pivot_mask = 0
    for col in pivot_cols:
        pivot_mask |= 1 << col
    free_cols = [col for col in range(nvars) if not (pivot_mask >> col) & 1]

    particular = 0
    for col, row_index in pivots:
        if rows[row_index][1]:
            particular |= 1 << col

    basis = []
    for free_col in free_cols:
        vector = 1 << free_col
        for col, row_index in pivots:
            if (rows[row_index][0] >> free_col) & 1:
                vector |= 1 << col
        basis.append(vector)

    return particular, basis, free_cols, pivot_mask


def _check_vector(vector, rows):
    for coeff, rhs in rows:
        if _parity(vector & coeff) != rhs:
            return False
    return True


def _min_cost_solutions(nvars, costs, particular, basis, free_cols, rows):
    """Return ``(cost, first, varying)``.

    The first `first` is a minimum-cost vector.  `varying` marks every bit
    whose value is not shared by all minimum-cost vectors.  The free
    dimensions are explored symbolically; no candidate reel is materialised
    or re-read here.
    """
    if not free_cols:
        return _weighted_cost(particular, costs), particular, 0

    if len(free_cols) > MAX_EXHAUSTIVE_FREE:
        return _min_cost_solutions_branched(
            nvars, costs, particular, basis, free_cols, rows)

    dimension = len(free_cols)
    best_cost = None
    best_vector = None
    varying = 0
    cost = _weighted_cost(particular, costs)
    current = particular
    previous_gray = 0
    for step in range(1 << dimension):
        gray = step ^ (step >> 1)
        for index in _bit_iterator(gray ^ previous_gray):
            basis_vector = basis[index]
            cost += _weighted_cost_from_toggle(current, basis_vector, costs)
            current ^= basis_vector
        previous_gray = gray
        if not _check_vector(current, rows):
            continue
        if best_cost is None or cost < best_cost:
            best_cost = cost
            best_vector = current
            varying = 0
        elif cost == best_cost:
            varying |= current ^ best_vector
    if best_vector is None:
        raise SolveError("no feasible solution found")
    return best_cost, best_vector, varying


def _weighted_cost_from_toggle(current, basis_vector, costs):
    delta = 0
    for index in _bit_iterator(basis_vector):
        if (current >> index) & 1:
            delta -= costs[index]
        else:
            delta += costs[index]
    return delta


def _min_cost_solutions_branched(nvars, costs, particular, basis, free_cols, rows):
    """Exact fallback for very wide free structure.

    It branches on the symbolic free coordinates rather than on complete
    reels.  A best-first incumbent keeps the search bounded for the intended
    spreadsheet-sized reels.
    """
    dimension = len(free_cols)
    best = [None, None, 0]

    def consider(vector, cost):
        if not _check_vector(vector, rows):
            return
        if best[0] is None or cost < best[0]:
            best[0] = cost
            best[1] = vector
            best[2] = 0
        elif cost == best[0]:
            best[2] |= vector ^ best[1]

    # A few greedy starts provide an incumbent for pruning.
    candidates = [particular]
    for index in range(min(dimension, 64)):
        candidates.append(particular ^ basis[index])
    for vector in candidates:
        consider(vector, _weighted_cost(vector, costs))

    nodes = [0]

    def visit(depth, vector, cost):
        nodes[0] += 1
        if best[0] is not None and cost > best[0]:
            return
        if depth == dimension:
            consider(vector, cost)
            return
        # Order the two branches by their immediate effect.
        branch0 = vector
        branch1 = vector ^ basis[depth]
        cost1 = cost + _weighted_cost_from_toggle(vector, basis[depth], costs)
        if cost1 < cost:
            visit(depth + 1, branch1, cost1)
            visit(depth + 1, branch0, cost)
        else:
            visit(depth + 1, branch0, cost)
            visit(depth + 1, branch1, cost1)

    visit(0, particular, _weighted_cost(particular, costs))
    if best[1] is None:
        raise SolveError("no feasible solution found")
    return best[0], best[1], best[2]


@dataclass
class _AffineSolution(object):
    feasible: bool
    nvars: int
    costs: list
    particular: int
    basis: list
    free_cols: list
    fixed_mask: int
    fixed_value: int
    min_cost: int = None
    min_fixed_mask: int = 0
    min_fixed_value: int = 0
    min_witnesses: list = field(default_factory=list)

    @property
    def free_dimension(self):
        return len(self.free_cols)


def _partner_minimum(nvars, costs, particular, basis, free_cols, rows,
                     first, varying, min_cost):
    """Return another minimum-cost vector which differs on a varying bit.

    More than one witness reel is needed whenever a reported "undetermined"
    bit really has two values.  This search is over the symbolic free
    coordinates and only materialises a handful of vectors.
    """
    dimension = len(free_cols)
    if dimension <= MAX_EXHAUSTIVE_FREE:
        previous_gray = 0
        current = particular
        cost = _weighted_cost(particular, costs)
        for step in range(1 << dimension):
            gray = step ^ (step >> 1)
            for index in _bit_iterator(gray ^ previous_gray):
                basis_vector = basis[index]
                cost += _weighted_cost_from_toggle(current, basis_vector,
                                                   costs)
                current ^= basis_vector
            previous_gray = gray
            if cost != min_cost:
                continue
            if _check_vector(current, rows) and current != first and \
                    (current ^ first) & varying:
                return current
        return None

    # Wide systems: walk a few symbolic directions, then small combinations.
    candidates = []
    for index in range(dimension):
        candidates.append(first ^ basis[index])
    for left in range(min(dimension, 16)):
        for right in range(left + 1, min(dimension, 16)):
            candidates.append(first ^ basis[left] ^ basis[right])
    for candidate in candidates:
        if (candidate ^ first) & varying and \
                _weighted_cost(candidate, costs) == min_cost and \
                _check_vector(candidate, rows):
            return candidate
    return None


def _infeasible_solution(nvars, costs):
    return _AffineSolution(False, nvars, costs, 0, [], [], 0, 0)


def solve_affine(nvars, costs, rows):
    """Solve a system of affine equations over GF(2) with bit-flip costs."""
    nvars = int(nvars)
    costs = [_coerce_cost(cost) for cost in costs]
    rows = [(int(coeff), int(rhs) & 1) for coeff, rhs in rows]

    reduced, _, pivots, rank = _rref(rows, nvars)
    if reduced is None:
        return _infeasible_solution(nvars, costs)

    particular, basis, free_cols, pivot_mask = _particular_and_basis(
        nvars, reduced, pivots, rank)

    # A pivot bit is fixed only when its row does not reference a free bit.
    free_mask = 0
    for col in free_cols:
        free_mask |= 1 << col
    fixed_mask = 0
    fixed_value = 0
    for col, row_index in pivots:
        if reduced[row_index][0] & free_mask == 0:
            fixed_mask |= 1 << col
            if reduced[row_index][1]:
                fixed_value |= 1 << col

    min_cost, first, varying = _min_cost_solutions(
        nvars, costs, particular, basis, free_cols, reduced)
    min_fixed_mask = ((1 << nvars) - 1) & ~varying
    min_fixed_value = first & min_fixed_mask

    witnesses = [first]
    if varying:
        partner = _partner_minimum(
            nvars, costs, particular, basis, free_cols, reduced,
            first, varying, min_cost)
        if partner is not None:
            witnesses.append(partner)

    result = _AffineSolution(
        True, nvars, costs, particular, basis, free_cols,
        fixed_mask, fixed_value,
        min_cost=min_cost,
        min_fixed_mask=min_fixed_mask,
        min_fixed_value=min_fixed_value,
        min_witnesses=witnesses,
    )
    return result


def _normalise_costs(unknown, costs):
    if costs is None:
        return [bit.cost for bit in unknown]
    if isinstance(costs, dict):
        result = []
        for bit in unknown:
            keys = ("{0}:{1}".format(bit.byte, bit.bit), str(bit.flat_index))
            for key in keys:
                if key in costs:
                    result.append(_coerce_cost(costs[key]))
                    break
            else:
                result.append(bit.cost)
        return result
    values = [_coerce_cost(cost) for cost in costs]
    if len(values) == len(unknown):
        return values
    if len(values) * 8 == len(unknown):
        return [values[bit.byte] for bit in unknown]
    raise ValueError("flip costs must cover every provisional bit")


def _influence_vector(cls, segment, coord, direction, start, output_mask):
    local_byte = coord[0] - start
    if not 0 <= local_byte < len(segment):
        return 0
    flipped = bytearray(segment)
    flipped[local_byte] ^= 1 << coord[1]
    base = crc_receipt(segment, cls, direction, start)
    changed = crc_receipt(bytes(flipped), cls, direction, start)
    return (base ^ changed) & output_mask


def _seal_equations(seal, unknown, draft, direction):
    segment = draft[seal.start:seal.end]
    base = crc_receipt(segment, seal.crccls, direction, seal.start)
    relevant = [index for index, bit in enumerate(unknown)
                if seal.start <= bit.byte < seal.end]

    influences = {}
    for index in relevant:
        bit = unknown[index]
        influences[index] = _influence_vector(
            seal.crccls, segment, bit.coord, direction,
            seal.start, seal.output_mask)

    rows = []
    for output_bit in seal.output_bits:
        coeff = 0
        for index in relevant:
            if (influences[index] >> output_bit) & 1:
                coeff |= 1 << index
        rhs = ((seal.value >> output_bit) & 1) ^ ((base >> output_bit) & 1)
        rows.append((coeff, rhs))
    return rows


def _seal_direction(seal, direction):
    return direction if seal.fixture else FORWARD


@dataclass
class Batch(object):
    draft: bytes
    unknown: list
    seals: list
    costs: list = None

    def __post_init__(self):
        self.draft = _coerce_bytes(self.draft)
        self.unknown = parse_unknown_bits(self.unknown)
        self.unknown.sort(key=lambda bit: bit.flat_index)
        self.seals = [parse_seal(seal, index)
                      for index, seal in enumerate(self.seals or [])]
        for seal in self.seals:
            if seal.end > len(self.draft):
                raise ValueError("{0}: seal range outside the reel".format(
                    seal.name))
        self.costs = _normalise_costs(self.unknown, self.costs)

    @property
    def length(self):
        return len(self.draft)

    @property
    def fixture_seals(self):
        return [seal for seal in self.seals if seal.fixture]

    def bit_value(self, coord):
        byte, bit = coord
        return (self.draft[byte] >> bit) & 1

    def build_reel(self, vector):
        data = bytearray(self.draft)
        for index, bit in enumerate(self.unknown):
            if (vector >> index) & 1:
                data[bit.byte] ^= 1 << bit.bit
        return bytes(data)

    def vector_of(self, reel):
        reel = _coerce_bytes(reel, self.length)
        vector = 0
        for index, bit in enumerate(self.unknown):
            if ((reel[bit.byte] >> bit.bit) & 1) ^ self.bit_value(bit.coord):
                vector |= 1 << index
        return vector

    def rows(self, direction):
        result = []
        for seal in self.seals:
            result.extend(_seal_equations(
                seal, self.unknown, self.draft,
                _seal_direction(seal, direction)))
        return result

    def solve_direction(self, direction):
        return solve_affine(len(self.unknown), self.costs,
                            self.rows(direction))

    def verify(self, reel, direction):
        reel = _coerce_bytes(reel, self.length)
        return [check_receipt(reel, seal, _seal_direction(seal, direction))
                for seal in self.seals]

    def solve(self):
        return Report(self)


def _minimal_solutions(batch, direction, seals):
    rows = []
    for seal in seals:
        rows.extend(_seal_equations(seal, batch.unknown, batch.draft,
                                    _seal_direction(seal, direction)))
    return solve_affine(len(batch.unknown), batch.costs, rows)


def _seal_allowed_directions(batch, seal):
    if not seal.fixture:
        return list(DIRECTIONS)
    allowed = []
    for direction in DIRECTIONS:
        rows = _seal_equations(seal, batch.unknown, batch.draft,
                               direction)
        solution = solve_affine(len(batch.unknown), batch.costs, rows)
        if solution.feasible:
            allowed.append(direction)
    return allowed


def _seal_conflicts(batch, seal_a, seal_b):
    """Describe why two individually feasible seals cannot share a batch."""
    allowed_a = list(DIRECTIONS) if not seal_a.fixture else \
        _seal_allowed_directions(batch, seal_a)
    allowed_b = list(DIRECTIONS) if not seal_b.fixture else \
        _seal_allowed_directions(batch, seal_b)
    common = [direction for direction in DIRECTIONS
              if direction in allowed_a and direction in allowed_b]
    info = {
        "allowed_directions": {
            seal_a.name: allowed_a,
            seal_b.name: allowed_b,
        },
        "common_directions": common,
        "direction_conflict": not common,
        "conflict_coordinates": [],
    }
    if not common:
        return info
    solutions = {}
    for seal in (seal_a, seal_b):
        for direction in common:
            solution = solve_affine(
                len(batch.unknown), batch.costs,
                _seal_equations(seal, batch.unknown, batch.draft,
                                _seal_direction(seal, direction)))
            if solution.feasible:
                solutions[seal.name] = solution
                break
    if len(solutions) != 2:
        return info
    sol_a = solutions[seal_a.name]
    sol_b = solutions[seal_b.name]
    for index, bit in enumerate(batch.unknown):
        if (sol_a.fixed_mask >> index) & 1 and \
                (sol_b.fixed_mask >> index) & 1:
            value_a = ((sol_a.fixed_value >> index) & 1) ^ \
                batch.bit_value(bit.coord)
            value_b = ((sol_b.fixed_value >> index) & 1) ^ \
                batch.bit_value(bit.coord)
            if value_a != value_b:
                info["conflict_coordinates"].append({
                    "byte": bit.byte,
                    "bit": bit.bit,
                    "values": {seal_a.name: value_a, seal_b.name: value_b},
                })
    if not info["conflict_coordinates"]:
        info["joint_constraints_incompatible"] = True
    return info


def _first_conflicting_seal(batch):
    """Which seal first makes the already-accepted batch incompatible."""
    accepted = []
    for seal in batch.seals:
        combined = accepted + [seal]
        feasible = [direction for direction in DIRECTIONS
                    if _minimal_solutions(batch, direction, combined).feasible]
        if not feasible:
            return seal, accepted, combined
        accepted = combined
    return None, accepted, []


def _minimal_unsat_pair(batch):
    seals = batch.seals
    for i in range(len(seals)):
        for j in range(i + 1, len(seals)):
            pair = [seals[i], seals[j]]
            if not any(_minimal_solutions(batch, direction, pair).feasible
                       for direction in DIRECTIONS):
                return pair
    return None


def _prefix_is_feasible(batch, seals):
    if not seals:
        return True
    return any(_minimal_solutions(batch, direction, seals).feasible
               for direction in DIRECTIONS)


def _component_groups(batch):
    """Group provisional bits which are linked through a seal."""
    nvars = len(batch.unknown)
    parent = list(range(nvars))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left, right = find(left), find(right)
        if left != right:
            parent[right] = left

    for seal in batch.seals:
        relevant = [index for index, bit in enumerate(batch.unknown)
                    if seal.start <= bit.byte < seal.end]
        # Any seal covering a byte which also contains provisional bits
        # takes part in the component, even if the specific bit lies outside
        # the exact output equations.
        relevant = [index for index, bit in enumerate(batch.unknown)
                    if seal.start <= bit.byte < seal.end]
        for index in relevant[1:]:
            union(relevant[0], index)

    groups = {}
    for index, bit in enumerate(batch.unknown):
        groups.setdefault(find(index), []).append(index)

    components = []
    for root, indices in sorted(groups.items(), key=lambda item: min(item[1])):
        indices.sort()
        names = []
        own_seals = []
        for seal in batch.seals:
            relevant = [index for index in indices
                        if seal.start <= batch.unknown[index].byte < seal.end]
            if relevant:
                names.append(seal.name)
                own_seals.append(seal)
        components.append({
            "indices": indices,
            "unknown": [batch.unknown[index] for index in indices],
            "seals": names,
            "own_seals": own_seals,
            "start": min(batch.unknown[index].byte for index in indices),
            "end": max(batch.unknown[index].byte for index in indices) + 1,
        })

    independent = []
    for seal in batch.seals:
        relevant = [index for index, bit in enumerate(batch.unknown)
                    if seal.start <= bit.byte < seal.end]
        if not relevant:
            independent.append(seal.name)
    return components, independent


def _report_bit(batch, index, value, reason):
    return {
        "byte": batch.unknown[index].byte,
        "bit": batch.unknown[index].bit,
        "value": value,
        "reason": reason,
    }


class Report(object):
    def __init__(self, batch):
        self.batch = batch
        self.direction_solutions = {
            direction: batch.solve_direction(direction)
            for direction in DIRECTIONS
        }
        self.feasible_directions = [
            direction for direction in DIRECTIONS
            if self.direction_solutions[direction].feasible
        ]

    @property
    def feasible(self):
        return bool(self.feasible_directions)

    def _seal_evidence(self, direction, reel):
        checks = self.batch.verify(reel, direction)
        return {
            "reel": reel.hex(),
            "direction": direction,
            "seals": [check.as_dict() for check in checks],
            "all_ok": all(check.ok for check in checks),
        }

    def _draft_evidence(self, *vectors):
        """Describe a candidate by its draft and only the provisional flips."""
        result = []
        for vector in vectors:
            result.append({
                "reel": self.batch.build_reel(vector).hex(),
                "flipped_bits": [
                    {"byte": bit.byte, "bit": bit.bit,
                     "from": self.batch.bit_value(bit.coord),
                     "to": self.batch.bit_value(bit.coord) ^ 1}
                    for index, bit in enumerate(self.batch.unknown)
                    if (vector >> index) & 1],
            })
        return result

    def direction_report(self, direction):
        solution = self.direction_solutions[direction]
        data = {
            "direction": direction,
            "feasible": solution.feasible,
            "free_dimension": solution.free_dimension if solution.feasible else None,
            "fixed_bits": [],
            "free_bits": [],
            "min_cost": None,
            "min_determined_bits": [],
            "witnesses": [],
            "feasible_witness": None,
        }
        if not solution.feasible:
            return data
        for index, bit in enumerate(self.batch.unknown):
            if (solution.fixed_mask >> index) & 1:
                data["fixed_bits"].append(_report_bit(
                    self.batch, index,
                    ((solution.fixed_value >> index) & 1)
                    ^ self.batch.bit_value(bit.coord),
                    "fixed by the seals in this direction"))
            else:
                data["free_bits"].append({"byte": bit.byte, "bit": bit.bit})
        data["min_cost"] = solution.min_cost
        for index, bit in enumerate(self.batch.unknown):
            if (solution.min_fixed_mask >> index) & 1:
                data["min_determined_bits"].append(_report_bit(
                    self.batch, index,
                    ((solution.min_fixed_value >> index) & 1)
                    ^ self.batch.bit_value(bit.coord),
                    "same in every minimum-cost solution"))
        for vector in solution.min_witnesses:
            data["witnesses"].append(self._seal_evidence(
                direction, self.batch.build_reel(vector)))
        data["feasible_witness"] = self._seal_evidence(
            direction, self.batch.build_reel(solution.particular))
        return data

    def _direction_status(self):
        fixtures = self.batch.fixture_seals
        if not fixtures:
            return "not_applicable"
        if not self.feasible_directions:
            return "no_feasible_solution"
        if len(self.feasible_directions) == 1:
            return "determined_" + self.feasible_directions[0]
        return "undetermined"

    def _confirmed_bits(self):
        if not self.feasible_directions:
            return []
        confirmed = []
        for index, bit in enumerate(self.batch.unknown):
            candidates = self._possible_values(index)
            if candidates is None or len(candidates) != 1:
                continue
            confirmed.append(_report_bit(
                self.batch, index, candidates.pop(),
                "fixed in every feasible solution"))
        return confirmed

    def _possible_values(self, index):
        """Return the possible original values of one provisional bit."""
        values = set()
        bit = self.batch.unknown[index]
        for direction in self.feasible_directions:
            solution = self.direction_solutions[direction]
            seen = {(solution.fixed_value >> index) & 1} \
                if (solution.fixed_mask >> index) & 1 else {0, 1}
            for flip in seen:
                values.add(flip ^ self.batch.bit_value(bit.coord))
        return values

    def _unresolved(self):
        confirmed = {(item["byte"], item["bit"])
                     for item in self._confirmed_bits()}
        return [{"byte": bit.byte, "bit": bit.bit}
                for bit in self.batch.unknown if bit.coord not in confirmed]

    def _unresolved_ranges(self):
        coords = {(item["byte"], item["bit"]) for item in self._unresolved()}
        ranges = []
        for byte in sorted({coord[0] for coord in coords}):
            bits = sorted(bit for (item_byte, bit) in coords
                          if item_byte == byte)
            if len(bits) == 8:
                ranges.append({"start": byte, "end": byte + 1, "bits": "all"})
            else:
                ranges.append({"byte": byte, "bits": bits})
        return ranges

    def _unresolved_evidence(self):
        """Two feasible reels which differ at every still-open bit."""
        unresolved = {(item["byte"], item["bit"])
                      for item in self._unresolved()}
        if not unresolved:
            return []
        result = []
        for coord in sorted(unresolved):
            index = [bit.coord for bit in self.batch.unknown].index(coord)
            pair = None
            for direction in self.feasible_directions:
                solution = self.direction_solutions[direction]
                first = solution.particular
                partner = None
                if not ((solution.fixed_mask >> index) & 1):
                    for basis_vector in solution.basis:
                        candidate = first ^ basis_vector
                        if ((candidate ^ first) >> index) & 1:
                            partner = candidate
                            break
                if partner is not None:
                    pair = (direction, first, partner)
                    break
            if pair is None and len(self.feasible_directions) == 2:
                # The two feasible fixture directions may be the only two
                # explicit reels available; use them when both verify.
                directions = self.feasible_directions
                reels = [self.direction_solutions[item].particular
                         for item in directions]
                if ((reels[0] ^ reels[1]) >> index) & 1:
                    result.append({
                        "byte": coord[0],
                        "bit": coord[1],
                        "direction": "either",
                        "candidates": self._draft_evidence(*reels),
                        "reels": [
                            self._seal_evidence(direction, self.batch.build_reel(
                                self.direction_solutions[direction].particular))
                            for direction in directions],
                    })
                continue
            if pair is None:
                continue
            direction, first, partner = pair
            result.append({
                "byte": coord[0],
                "bit": coord[1],
                "direction": direction,
                "candidates": self._draft_evidence(first, partner),
                "reels": [
                    self._seal_evidence(
                        direction, self.batch.build_reel(vector))
                    for vector in (first, partner)],
            })
        return result

    def _direction_evidence(self):
        result = {}
        for direction in self.feasible_directions:
            solution = self.direction_solutions[direction]
            result[direction] = self._seal_evidence(
                direction, self.batch.build_reel(solution.particular))
        return result

    def _min_cost_summary(self):
        if not self.feasible_directions:
            summary = {
                "cost": None,
                "direction": None,
                "directions": [],
                "determined_bits": [],
                "open_bits": [
                    {"byte": bit.byte, "bit": bit.bit}
                    for bit in self.batch.unknown],
                "differing_bytes": [],
                "witnesses": [],
            }
            components, _ = self._components()
            independent = [
                component for component in components
                if self._component_feasible(component)]
            if independent:
                # Penalty accounting only applies to a single executable
                # batch; component-local results remain diagnostic.
                summary["independent_component_costs"] = [
                    {"start": component["start"], "end": component["end"],
                     "min_cost": component["directions"][FORWARD]["min_cost"]
                     if FORWARD in component["directions"] and
                     component["directions"][FORWARD].get("feasible")
                     else None}
                    for component in independent]
            return summary
        best_cost = min(self.direction_solutions[direction].min_cost
                        for direction in self.feasible_directions)
        best_directions = [
            direction for direction in self.feasible_directions
            if self.direction_solutions[direction].min_cost == best_cost]
        # The minimum recopy plan carries its own fixture interpretation.
        # If both directions produce a minimum, one chosen direction keeps
        # the plan executable as one batch rather than mixing two.
        best_direction = best_directions[0]
        solution = self.direction_solutions[best_direction]
        mask = solution.min_fixed_mask
        values = {best_direction: solution.min_fixed_value}
        witnesses = []
        for vector in solution.min_witnesses:
            reel = self.batch.build_reel(vector)
            entry = self._seal_evidence(best_direction, reel)
            if entry["reel"] not in [item["reel"] for item in witnesses]:
                witnesses.append(entry)
        determined = []
        open_bits = []
        for index, bit in enumerate(self.batch.unknown):
            if (solution.min_fixed_mask >> index) & 1:
                determined.append(_report_bit(
                    self.batch, index,
                    ((solution.min_fixed_value >> index) & 1)
                    ^ self.batch.bit_value(bit.coord),
                    "same in every minimum-cost solution"))
            else:
                open_bits.append({"byte": bit.byte, "bit": bit.bit})
        differing = []
        for entry in witnesses[1:]:
            other = bytes.fromhex(entry["reel"])
            first = bytes.fromhex(witnesses[0]["reel"])
            for byte in range(self.batch.length):
                if first[byte] != other[byte]:
                    differing.append({"byte": byte,
                                      "first": first[byte],
                                      "other": other[byte]})
        return {
            "cost": best_cost,
            "direction": best_direction,
            "directions": list(best_directions),
            "determined_bits": determined,
            "open_bits": open_bits,
            "differing_bytes": differing,
            "witnesses": witnesses[:2],
        }

    @staticmethod
    def _component_feasible(component):
        return any(data.get("feasible")
                   for data in component["directions"].values())

    def _components(self):
        components, independent = _component_groups(self.batch)
        result = []
        for component in components:
            subset_unknown = component["unknown"]
            entry = {
                "start": component["start"],
                "end": component["end"],
                "seals": component["seals"],
                "unknown": [{"byte": bit.byte, "bit": bit.bit}
                            for bit in subset_unknown],
                "directions": {},
            }
            for direction in (self.feasible_directions or DIRECTIONS):
                rows = []
                for seal in component["own_seals"]:
                    rows.extend(_seal_equations(
                        seal, subset_unknown, self.batch.draft,
                        _seal_direction(seal, direction)))
                costs = [self.batch.costs[self.batch.unknown.index(bit)]
                         for bit in subset_unknown]
                solution = solve_affine(len(subset_unknown), costs, rows)
                if not solution.feasible:
                    entry["directions"][direction] = {"feasible": False}
                    continue
                fixed = []
                for index, bit in enumerate(subset_unknown):
                    if (solution.fixed_mask >> index) & 1:
                        fixed.append({
                            "byte": bit.byte,
                            "bit": bit.bit,
                            "value": ((solution.fixed_value >> index) & 1)
                            ^ self.batch.bit_value(bit.coord),
                        })
                entry["directions"][direction] = {
                    "feasible": True,
                    "min_cost": solution.min_cost,
                    "fixed_bits": fixed,
                    "free_dimension": solution.free_dimension,
                }
            result.append(entry)
        return result, independent

    def _conflict(self):
        if self.feasible:
            return None
        first, accepted, _ = _first_conflicting_seal(self.batch)
        info = {
            "first_incompatible_seal": first.name if first else None,
            "first_incompatible_seal_index":
                self.batch.seals.index(first) if first else None,
            "accepted_prefix_alone": _prefix_is_feasible(
                self.batch, accepted),
            "prefix": [seal.name for seal in accepted],
        }
        pair = _minimal_unsat_pair(self.batch)
        if pair:
            info["pair"] = [pair[0].as_dict(), pair[1].as_dict()]
            info["overlap_ranges"] = [
                [max(pair[0].start, pair[1].start),
                 min(pair[0].end, pair[1].end)]]
            info.update(_seal_conflicts(self.batch, pair[0], pair[1]))
        else:
            # No physical overlap is needed for a fixture-direction clash;
            # compare the fixture seals which do not share a direction.
            fixtures = self.batch.fixture_seals
            for i in range(len(fixtures)):
                for j in range(i + 1, len(fixtures)):
                    allowed_i = _seal_allowed_directions(
                        self.batch, fixtures[i])
                    allowed_j = _seal_allowed_directions(
                        self.batch, fixtures[j])
                    if not [direction for direction in DIRECTIONS
                            if direction in allowed_i and direction in allowed_j]:
                        info["direction_pair"] = [
                            fixtures[i].as_dict(), fixtures[j].as_dict()]
                        info.update(_seal_conflicts(
                            self.batch, fixtures[i], fixtures[j]))
                        break
                if "direction_pair" in info:
                    break
        return info

    def as_dict(self):
        provisional = {bit.coord for bit in self.batch.unknown}
        known = []
        for byte in range(self.batch.length):
            for bit in range(8):
                if (byte, bit) not in provisional:
                    known.append({"byte": byte, "bit": bit,
                                  "value": self.batch.bit_value((byte, bit))})
        result = {
            "length": self.batch.length,
            "draft": self.batch.draft.hex(),
            "known_bits": known,
            "provisional_bits": [
                {"byte": bit.byte, "bit": bit.bit, "cost": cost}
                for bit, cost in zip(self.batch.unknown, self.batch.costs)],
            "seals": [seal.as_dict() for seal in self.batch.seals],
            "compatible": self.feasible,
            "direction_status": self._direction_status(),
            "direction_reports": {
                direction: self.direction_report(direction)
                for direction in DIRECTIONS},
            "direction_evidence": self._direction_evidence(),
            "confirmed_bits": self._confirmed_bits(),
            "unresolved_bits": self._unresolved(),
            "unresolved_evidence": self._unresolved_evidence(),
            "unresolved_ranges": self._unresolved_ranges(),
            "min_cost": self._min_cost_summary(),
            "components": self._components()[0],
            "independent_seals": self._components()[1],
            "report_distinguishes": {
                "crc_algorithm": "fixed by each seal",
                "original_byte_values": "known bits fixed; "
                                        "provisional bits solved jointly",
                "fixture_direction": "determined only when exactly one "
                                     "direction is feasible",
            },
            "status": {
                "algorithm": "given and fixed",
                "known_bytes": "fixed",
                "fixture_direction": self._direction_status(),
            },
        }
        conflict = self._conflict()
        if conflict is not None:
            result["conflict"] = conflict
        return result

    def render_text(self):
        batch = self.batch
        lines = []
        lines.append("reel: {0} byte(s), draft {1}".format(
            batch.length, batch.draft.hex() or "-"))
        lines.append("seals: {0}".format(", ".join(
            "{0} [{1},{2}) {3} mask={4:#x} value={5:#x}".format(
                seal.name, seal.start, seal.end, seal.crcname,
                seal.output_mask, seal.value) for seal in batch.seals)))
        lines.append("fixture seals: {0}".format(
            ", ".join(seal.name for seal in batch.fixture_seals) or "none"))
        lines.append("fixture direction: {0}".format(self._direction_status()))
        lines.append("compatible: {0}".format("yes" if self.feasible else "no"))
        if self.feasible:
            for item in self._confirmed_bits():
                lines.append("confirmed byte {byte} bit {bit} = {value}".format(
                    **item))
            for item in self._unresolved():
                lines.append("unresolved byte {0} bit {1}".format(
                    item["byte"], item["bit"]))
            summary = self._min_cost_summary()
            lines.append("minimum recopy cost: {0} ({1})".format(
                summary["cost"], summary.get("direction")))
            if summary["determined_bits"]:
                for item in summary["determined_bits"]:
                    lines.append(
                        "minimum-cost fixed byte {byte} bit {bit} = {value}".format(
                            **item))
            for entry in summary["witnesses"]:
                lines.append("witness ({0}): {1} all_ok={2}".format(
                    entry["direction"], entry["reel"], entry["all_ok"]))
            for component in self._components()[0]:
                lines.append("component [{0},{1}) seals {2}: {3}".format(
                    component["start"], component["end"],
                    ", ".join(component["seals"]),
                    "; ".join("{0} cost={1}".format(
                        direction, info.get("min_cost"))
                        for direction, info in component["directions"].items()
                        if info.get("feasible"))))
            if self._components()[1]:
                lines.append("independent seals: {0}".format(
                    ", ".join(self._components()[1])))
        else:
            conflict = self._conflict()
            lines.append("first incompatible seal: {0}".format(
                conflict.get("first_incompatible_seal")))
            if conflict.get("pair"):
                lines.append("incompatible pair: {0} and {1}".format(
                    conflict["pair"][0]["name"], conflict["pair"][1]["name"]))
            for coord in conflict.get("conflict_coordinates", []):
                lines.append("conflict at byte {0} bit {1}: {2}".format(
                    coord["byte"], coord["bit"], coord["values"]))
        return "\n".join(lines)


def reconstruct(draft, unknown, seals, costs=None, length=None):
    """Convenience entry point returning the report dictionary."""
    draft = _coerce_bytes(draft, length)
    batch = Batch(draft, parse_unknown_bits(unknown), seals, costs)
    report = batch.solve()
    return report.as_dict()


def verify_reel(reel, seals, direction=FORWARD):
    """Verify all seals against one complete reel."""
    parsed = [parse_seal(seal, index) for index, seal in enumerate(seals)]
    reel = _coerce_bytes(reel)
    for seal in parsed:
        if seal.end > len(reel):
            raise ValueError("seal range lies outside the reel")
    checks = [check_receipt(reel, seal, _seal_direction(seal, direction))
              for seal in parsed]
    return {
        "reel": reel.hex(),
        "direction": direction,
        "all_ok": all(check.ok for check in checks),
        "seals": [check.as_dict() for check in checks],
    }


def render_verified(result):
    lines = ["reel: {0}".format(result["reel"]),
             "direction: {0}".format(result["direction"]),
             "all seals: {0}".format("ok" if result["all_ok"] else "FAILED")]
    for check in result["seals"]:
        lines.append(
            "{name}: {crc} full={full:#x} observed={observed:#x} "
            "expected={expected:#x} {status}".format(
                name=check["name"], crc=check["crc"],
                full=check["full_result"], observed=check["observed"],
                expected=check["expected"],
                status="ok" if check["ok"] else "FAILED"))
    return "\n".join(lines)


def load_batch(path_or_obj):
    """Load a batch description from a file or mapping.

    The same normalisation is used by the Python entry point and the CLI so
    both always solve exactly the description given by the caller.
    """
    if isinstance(path_or_obj, dict):
        data = path_or_obj
    else:
        with open(path_or_obj, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    draft = data.get("draft", data.get("data"))
    if draft is None:
        raise ValueError("batch description has no draft/data")
    unknown = data.get("unknown", data.get("unknown_bits", []))
    bits = parse_unknown_bits(unknown)
    costs = data.get("costs")
    if costs is None:
        per_bit = []
        for item in unknown:
            if isinstance(item, dict) and "cost" in item:
                per_bit.append(item["cost"])
        if per_bit:
            costs = per_bit
    seals = data.get("seals", data.get("receipts", []))
    return {
        "draft": _coerce_bytes(draft, data.get("length")),
        "unknown": bits,
        "costs": costs,
        "seals": seals,
        "length": data.get("length"),
    }


def build_parser(subparsers=None):
    parser = argparse.ArgumentParser(
        prog="crccheck reconstruct",
        description="Reconstruct provisional reel bits from CRC receipts.")
    parser.add_argument("batch", help="JSON batch description or - for stdin")
    parser.add_argument("-o", "--output", help="write JSON report to this file")
    parser.add_argument("-t", "--text", action="store_true",
                        help="human-readable report instead of JSON")
    parser.add_argument("--verify", metavar="REEL",
                        help="only verify this complete reel against the seals")
    parser.add_argument("--direction", choices=DIRECTIONS, default=FORWARD,
                        help="fixture direction used by --verify")
    return parser


def _read_batch_argument(path):
    if path == "-":
        return load_batch(json.load(sys.stdin))
    return load_batch(path)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    data = _read_batch_argument(args.batch)
    if not isinstance(data, dict):
        raise ValueError("batch description must be a JSON object")
    seals = data.get("seals", data.get("receipts", []))
    if args.verify:
        reel = _coerce_bytes(args.verify)
        result = verify_reel(reel, seals, args.direction)
        text = render_verified(result)
        if args.output:
            with open(args.output, "w", encoding="utf-8") as handle:
                json.dump(result, handle, indent=2, sort_keys=True)
                handle.write("\n")
        else:
            print(text)
        return 0 if result["all_ok"] else 1

    batch = Batch(data["draft"], data["unknown"], seals, data["costs"])
    report = batch.solve()
    result = report.as_dict()
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(result, handle, indent=2, sort_keys=True)
            handle.write("\n")
    if args.text:
        print(report.render_text())
    elif not args.output:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["compatible"] else 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())



