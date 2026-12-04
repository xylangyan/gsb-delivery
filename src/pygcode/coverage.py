"""
Offline sampling-coverage analysis for G-code paths.

Reads a G-code file as a static record with pygcode's own parser/virtual
machine, recognises each original G0/G1/G2/G3 movement in the XY plane, and
computes exactly how much of each movement lies inside one or more reviewed
rectangular windows.

Coverage is derived analytically:

* line movements are clipped with linear inequality solving,
* arc movements are clipped by solving the circle/rectangle boundary
  intersections directly in angle space,

so arc tangency and window entry/exit are never decided by linearized
sampling.  Tessellation is only used for drawing (see :meth:`ArcPath.polyline`).

Window boundaries are inclusive (closed rectangles).  A path that only touches
a window at a single point is recorded as a zero-length *contact*, never as a
covered segment.
"""

from math import acos, asin, atan2, cos, ceil, hypot, pi, sin

from .line import Line
from .machine import Machine
from .gcodes import (
    GCodeMotion,
    GCodeRapidMove,
    GCodeLinearMove,
    GCodeArcMove,
    GCodeArcMoveCW,
    GCodeArcMoveCCW,
    GCodeSelectXYPlane,
    GCodeIncrementalDistanceMode,
    GCodeAbsoluteArcDistanceMode,
    GCodeIncrementalArcDistanceMode,
)
from .exceptions import GCodeParameterError


# Numeric tolerance for root de-duplication and boundary comparisons.
# Length accounting is expected to agree with analytic values to 1e-9, so all
# internal tolerances are kept an order of magnitude tighter.
EPS = 1e-12
TWO_PI = 2.0 * pi


class CoverageError(GCodeParameterError):
    """Raised when a movement cannot be analysed by this first version."""


# ==================== 1D interval bookkeeping ====================

class Interval(object):
    """A covered span of a movement's arc-length parameter ``s``.

    ``start == end`` represents an isolated contact point (zero length).
    """
    __slots__ = ('start', 'end')

    def __init__(self, start, end):
        if end < start - EPS:
            raise ValueError("interval end before start: %r > %r" % (end, start))
        self.start = float(start)
        self.end = float(end)

    @property
    def is_contact(self):
        return abs(self.end - self.start) <= EPS

    @property
    def length(self):
        return max(0.0, self.end - self.start)

    def contains_s(self, s):
        return self.start - EPS <= s <= self.end + EPS

    def __repr__(self):
        if self.is_contact:
            return "<Contact @ s=%.12g>" % self.start
        return "<Interval s=%.12g..%.12g len=%.12g>" % (
            self.start, self.end, self.length)


def _regular_intervals(intervals):
    return [iv for iv in intervals if not iv.is_contact]


def _contact_params(intervals):
    return [iv.start for iv in intervals if iv.is_contact]


def merge_intervals(intervals):
    """Union of interval lists: overlapping/adjacent spans are merged.

    Contact points absorbed by a regular span disappear (they are no longer
    isolated contacts).
    """
    if not intervals:
        return []

    regular = sorted(_regular_intervals(intervals), key=lambda iv: iv.start)
    contacts = sorted(_contact_params(intervals))

    merged = []
    for iv in regular:
        if merged and iv.start <= merged[-1].end + EPS:
            merged[-1].end = max(merged[-1].end, iv.end)
        else:
            merged.append(Interval(iv.start, iv.end))

    result = list(merged)
    seen_contacts = set()
    for s in contacts:
        if any(iv.contains_s(s) for iv in merged):
            continue
        key = round(s / EPS)
        if key in seen_contacts:
            continue
        seen_contacts.add(key)
        result.append(Interval(s, s))
    return sorted(result, key=lambda iv: iv.start)


def _covers(intervals, s):
    return any(iv.contains_s(s) for iv in intervals)


def intersect_intervals(a, b):
    """Intersection of two interval lists (closed spans, contacts included)."""
    a_regular = _regular_intervals(a)
    b_regular = _regular_intervals(b)

    out = []
    i = j = 0
    while i < len(a_regular) and j < len(b_regular):
        lo = max(a_regular[i].start, b_regular[j].start)
        hi = min(a_regular[i].end, b_regular[j].end)
        if hi - lo > EPS:
            out.append(Interval(lo, hi))
        elif lo <= hi + EPS:
            # spans only meet at a point: remember it, it may be isolated
            out.append(Interval(lo, lo))
        if a_regular[i].end < b_regular[j].end:
            i += 1
        else:
            j += 1

    # A contact belongs to the intersection only when both interval sets
    # cover (or touch) that same path parameter.
    for s in _contact_params(a) + _contact_params(b):
        if _covers(a, s) and _covers(b, s):
            out.append(Interval(s, s))

    return merge_intervals(out)


def interval_length(intervals):
    """Total length of a list of intervals (contacts contribute zero)."""
    return sum(iv.length for iv in _regular_intervals(intervals))


# ==================== Windows ====================

class Window(object):
    """Closed rectangle ``[xmin, xmax] x [ymin, ymax]`` (boundaries inclusive)."""

    def __init__(self, name, xmin, ymin, xmax, ymax):
        if xmax < xmin or ymax < ymin:
            raise ValueError("window %r has reversed bounds" % name)
        self.name = name
        self.xmin = float(xmin)
        self.ymin = float(ymin)
        self.xmax = float(xmax)
        self.ymax = float(ymax)

    def contains(self, x, y):
        return (self.xmin - EPS <= x <= self.xmax + EPS and
                self.ymin - EPS <= y <= self.ymax + EPS)

    @property
    def corners(self):
        return [
            (self.xmin, self.ymin), (self.xmax, self.ymin),
            (self.xmax, self.ymax), (self.xmin, self.ymax),
        ]

    def __repr__(self):
        return "<Window %s: x[%g,%g] y[%g,%g]>" % (
            self.name, self.xmin, self.xmax, self.ymin, self.ymax)


# ==================== Path geometry ====================

class PathGeometry(object):
    """A movement parameterised by arc length ``s`` with ``s=0`` at the start."""

    length = 0.0

    def point_at(self, s):
        """Exact point on the original geometry at arc length ``s``."""
        raise NotImplementedError

    def polyline(self, max_error=0.01):
        """Vertices approximating the geometry, for drawing only.

        Never used by the analytic coverage calculations.
        """
        raise NotImplementedError


class LinePath(PathGeometry):
    """Straight G0/G1 movement from ``p0`` to ``p1``."""

    def __init__(self, p0, p1):
        self.p0 = (float(p0[0]), float(p0[1]))
        self.p1 = (float(p1[0]), float(p1[1]))
        self.length = hypot(self.p1[0] - self.p0[0], self.p1[1] - self.p0[1])

    def point_at(self, s):
        if self.length <= EPS:
            return self.p0
        t = s / self.length
        return (
            self.p0[0] + (self.p1[0] - self.p0[0]) * t,
            self.p0[1] + (self.p1[1] - self.p0[1]) * t,
        )

    def polyline(self, max_error=0.01):
        return [self.p0, self.p1]


class ArcPath(PathGeometry):
    """G2/G3 circular arc in the XY plane.

    :param center: circle centre ``(cx, cy)``
    :param radius: circle radius (identical at both ends)
    :param start_angle: polar angle of the start point (radians)
    :param sweep: signed angular span; positive = CCW (G3), negative = CW (G2)
    """

    def __init__(self, center, radius, start_angle, sweep):
        self.center = (float(center[0]), float(center[1]))
        self.radius = float(radius)
        self.start_angle = float(start_angle)
        self.sweep = float(sweep)
        self.sign = 1.0 if self.sweep >= 0.0 else -1.0
        self.length = self.radius * abs(self.sweep)

    @property
    def is_ccw(self):
        return self.sign > 0.0

    def angle_at(self, s):
        return self.start_angle + self.sign * (s / self.radius)

    def point_at(self, s):
        angle = self.angle_at(s)
        return (
            self.center[0] + self.radius * cos(angle),
            self.center[1] + self.radius * sin(angle),
        )

    def theta_to_s(self, theta):
        """Arc length at which absolute angle ``theta`` is visited, or None."""
        phi = (self.sign * (theta - self.start_angle)) % TWO_PI
        s = self.radius * phi
        if s <= self.length + EPS:
            return min(max(s, 0.0), self.length)
        return None

    def polyline(self, max_error=0.01):
        # Drawing-only tessellation (chord error bounded, "inside" method).
        error = min(max_error, self.radius)
        wedge = 2.0 * acos((self.radius - error) / self.radius)
        count = max(1, int(ceil(abs(self.sweep) / wedge)))
        return [self.point_at(self.length * i / count) for i in range(count + 1)]


# ==================== Analytic window clipping ====================

def clip_line(line, window):
    """Analytic clipping of a :class:`LinePath` against a closed window."""
    (x0, y0) = line.p0
    (x1, y1) = line.p1
    if line.length <= EPS:
        return [Interval(0.0, 0.0)] if window.contains(x0, y0) else []

    lo, hi = 0.0, 1.0
    for (p, d, bmin, bmax) in (
        (x0, x1 - x0, window.xmin, window.xmax),
        (y0, y1 - y0, window.ymin, window.ymax),
    ):
        if d == 0.0:
            if not (bmin - EPS <= p <= bmax + EPS):
                return []
            continue
        t1 = (bmin - p) / d
        t2 = (bmax - p) / d
        lo = max(lo, min(t1, t2))
        hi = min(hi, max(t1, t2))
        if lo > hi + EPS:
            return []

    lo = min(max(lo, 0.0), 1.0)
    hi = min(max(hi, 0.0), 1.0)
    s_lo, s_hi = lo * line.length, hi * line.length
    if hi - lo <= EPS:
        return [Interval(s_lo, s_lo)]  # single touch point
    return [Interval(s_lo, s_hi)]


def _dedup_params(values, span):
    tol = EPS * max(1.0, abs(span))
    out = []
    for value in sorted(values):
        if out and abs(value - out[-1]) <= tol:
            continue
        out.append(value)
    return out


def clip_arc(arc, window):
    """Analytic clipping of an :class:`ArcPath` against a closed window.

    Boundary crossings are found by solving the circle equations exactly in
    angle space.  The midpoint of consecutive crossings is evaluated on the
    exact circle to label the spans between them; nothing is linearized.
    """
    cx, cy = arc.center
    radius, length = arc.radius, arc.length
    candidates = [0.0, length]

    def add_angle(theta):
        s = arc.theta_to_s(theta)
        if s is not None:
            candidates.append(s)

    def add_circle_roots(boundary, axis):
        offset = boundary - (cx if axis == 'x' else cy)
        k = offset / radius
        if k < -1.0 - EPS or k > 1.0 + EPS:
            return
        k = min(max(k, -1.0), 1.0)
        if axis == 'x':
            alpha = acos(k)
            add_angle(alpha)
            add_angle(-alpha)
        else:
            alpha = asin(k)
            add_angle(alpha)
            add_angle(pi - alpha)

    add_circle_roots(window.xmin, 'x')
    add_circle_roots(window.xmax, 'x')
    add_circle_roots(window.ymin, 'y')
    add_circle_roots(window.ymax, 'y')
    candidates = _dedup_params(candidates, length)

    intervals = []
    for (a, b) in zip(candidates, candidates[1:]):
        if b - a <= EPS:
            continue
        midpoint = arc.point_at((a + b) / 2.0)
        if window.contains(*midpoint):
            intervals.append(Interval(a, b))

    # Isolated contacts: boundary/end points inside the window that no covered
    # span already accounts for.
    for s in candidates:
        point = arc.point_at(s)
        if window.contains(*point) and not any(iv.contains_s(s) for iv in intervals):
            intervals.append(Interval(s, s))

    return merge_intervals(intervals)


def clip_geometry(geometry, window):
    if isinstance(geometry, ArcPath):
        return clip_arc(geometry, window)
    if isinstance(geometry, LinePath):
        return clip_line(geometry, window)
    raise CoverageError("unsupported geometry: %r" % geometry)


# ==================== G-code reading ====================

class PathMove(object):
    """One original G0/G1/G2/G3 movement, with its exact planar geometry."""

    def __init__(self, index, line_no, raw_text, gcode_word, start, end,
                 geometry, center=None, distance_mode=None, arc_distance_mode=None):
        self.index = index
        self.line_no = line_no
        self.raw_text = raw_text
        self.gcode_word = gcode_word
        self.start = (float(start[0]), float(start[1]))
        self.end = (float(end[0]), float(end[1]))
        self.geometry = geometry
        self.center = None if center is None else (float(center[0]), float(center[1]))
        self.distance_mode = distance_mode
        self.arc_distance_mode = arc_distance_mode

    @property
    def length(self):
        return self.geometry.length

    @property
    def direction(self):
        """+1 CCW, -1 CW, None for a straight movement."""
        if isinstance(self.geometry, ArcPath):
            return self.geometry.sign
        return None

    def __repr__(self):
        return "<PathMove #%d line %d %s %s -> %s len=%.12g>" % (
            self.index, self.line_no, self.gcode_word,
            self.start, self.end, self.length)


class CoverageReader(Machine):
    """Virtual machine that records planar movements instead of executing them.

    The first version is deliberately limited to G0/G1/G2/G3 movements on the
    G17 XY plane with a known starting position.  Arc end points and I/J
    centres may each be absolute (G90 / G90.1) or incremental (G91 / G91.1).
    """

    axes = set('XY')
    _MOTION_WORDS = {
        GCodeRapidMove: 'G0',
        GCodeLinearMove: 'G1',
        GCodeArcMoveCW: 'G2',
        GCodeArcMoveCCW: 'G3',
    }

    def __init__(self, start=(0.0, 0.0)):
        super(CoverageReader, self).__init__()
        self.set_start(*start)
        self.moves = []

    def set_start(self, x, y):
        """Define the known position before the first recorded line."""
        self.pos = self.Position(X=float(x), Y=float(y))

    def read_text(self, text):
        for (line_no, raw_text) in enumerate(text.splitlines(), 1):
            line = Line(raw_text)
            if not line.block.words:
                continue  # blank line / comment-only record
            self._read_block(line_no, raw_text.strip(), line.block)
        return self.moves

    def read_file(self, path):
        with open(path, 'r') as handle:
            return self.read_text(handle.read())

    def _read_block(self, line_no, raw_text, block):
        if not isinstance(self.mode.plane_selection, GCodeSelectXYPlane):
            raise CoverageError(
                "line %d: only G17 XY-plane movements are supported" % line_no)

        start = (self.pos.X, self.pos.Y)

        # Mode words on the same line (eg. G91, G90.1) take effect before the
        # movement is interpreted, per g-code execution ordering.
        mode_gcodes = [g for g in block.gcodes if not isinstance(g, GCodeMotion)]
        if mode_gcodes:
            self.process_gcodes(*mode_gcodes)

        gcodes = self.block_modal_gcodes(block)
        motions = [g for g in gcodes if isinstance(g, GCodeMotion)]
        if not motions:
            # mode-only block (G90, G91.1, ...): state already updated above
            return
        if len(motions) != 1:
            raise CoverageError(
                "line %d: expected a single movement, found %d" %
                (line_no, len(motions)))

        gcode = motions[0]
        motion_word = None
        for (motion_class, word) in self._MOTION_WORDS.items():
            if isinstance(gcode, motion_class):
                motion_word = word
                break
        if motion_word is None:
            raise CoverageError(
                "line %d: %s is not supported (only G0, G1, G2, G3)"
                % (line_no, type(gcode).__name__))

        params = gcode.get_param_dict(letters='XYIJK')
        if 'Z' in gcode.params or 'K' in gcode.params:
            raise CoverageError(
                "line %d: only planar X/Y movements are supported" % line_no)

        if isinstance(gcode, GCodeArcMove):
            geometry, center = self._build_arc(line_no, gcode, start, params)
        else:
            geometry, center = self._build_line(start, params), None

        # pygcode's own interpreter advances to the modal G90/G91 end point.
        distance_mode = type(self.mode.distance).__name__
        arc_distance_mode = type(self.mode.arc_ijk_distance).__name__
        self.process_gcodes(gcode)
        end = (self.pos.X, self.pos.Y)

        self.moves.append(PathMove(
            index=len(self.moves), line_no=line_no, raw_text=raw_text,
            gcode_word=motion_word, start=start, end=end, geometry=geometry,
            center=center, distance_mode=distance_mode,
            arc_distance_mode=arc_distance_mode,
        ))

    def _build_line(self, start, params):
        if isinstance(self.mode.distance, GCodeIncrementalDistanceMode):
            # omitted axes have an implicit delta of zero
            return LinePath(
                start,
                (start[0] + params.get('X', 0.0),
                 start[1] + params.get('Y', 0.0)),
            )
        end = (
            params.get('X', start[0]),
            params.get('Y', start[1]),
        )
        return LinePath(start, end)

    def _build_arc(self, line_no, gcode, start, params):
        if 'R' in gcode.params:
            raise CoverageError(
                "line %d: R-radius arcs are not supported, name the centre with I/J"
                % line_no)

        i = params.get('I', 0.0)
        j = params.get('J', 0.0)
        if isinstance(self.mode.arc_ijk_distance, GCodeAbsoluteArcDistanceMode):
            center = (i, j)
        elif isinstance(self.mode.arc_ijk_distance, GCodeIncrementalArcDistanceMode):
            # G91.1: I/J name the centre relative to the arc start
            center = (start[0] + i, start[1] + j)
        else:
            raise CoverageError(
                "line %d: unknown arc centre distance mode %r"
                % (line_no, type(self.mode.arc_ijk_distance).__name__))

        if isinstance(self.mode.distance, GCodeIncrementalDistanceMode):
            # omitted axes have an implicit delta of zero
            end = (start[0] + params.get('X', 0.0),
                   start[1] + params.get('Y', 0.0))
        else:
            end = (params.get('X', start[0]),
                   params.get('Y', start[1]))

        radius_start = hypot(start[0] - center[0], start[1] - center[1])
        radius_end = hypot(end[0] - center[0], end[1] - center[1])
        if radius_start <= EPS:
            raise CoverageError(
                "line %d: arc starts on its centre %r" % (line_no, center))
        if abs(radius_start - radius_end) > 1e-9:
            raise CoverageError(
                "line %d: inconsistent arc radii at start (%.12g) and end (%.12g)"
                % (line_no, radius_start, radius_end))
        if hypot(end[0] - start[0], end[1] - start[1]) <= EPS:
            raise CoverageError(
                "line %d: full-circle arcs (start == end) are not supported"
                % line_no)

        angle_start = atan2(start[1] - center[1], start[0] - center[0])
        angle_end = atan2(end[1] - center[1], end[0] - center[0])
        if isinstance(gcode, GCodeArcMoveCW):
            sweep = -((angle_start - angle_end) % TWO_PI)
        else:
            sweep = (angle_end - angle_start) % TWO_PI

        return ArcPath(center, radius_start, angle_start, sweep), center


# ==================== Coverage events ====================

class CoverageEvent(object):
    """A window entry, exit or isolated contact, ordered along the path."""

    ENTER = 'enter'
    EXIT = 'exit'
    CONTACT = 'contact'

    def __init__(self, kind, s, point):
        self.kind = kind
        self.s = float(s)
        self.point = (float(point[0]), float(point[1]))

    def __repr__(self):
        return "<CoverageEvent %s s=%.12g at (%.12g, %.12g)>" % (
            self.kind, self.s, self.point[0], self.point[1])


def events_for(intervals, geometry, total_length):
    """Translate clipped intervals into ordered entry/exit/contact events."""
    events = []
    for iv in merge_intervals(intervals):
        if iv.is_contact:
            events.append(CoverageEvent(
                CoverageEvent.CONTACT, iv.start, geometry.point_at(iv.start)))
            continue
        events.append(CoverageEvent(
            CoverageEvent.ENTER, iv.start, geometry.point_at(iv.start)))
        if iv.end < total_length - EPS:
            events.append(
                CoverageEvent(CoverageEvent.EXIT, iv.end, geometry.point_at(iv.end)))
    events.sort(key=lambda event: event.s)
    return events


# ==================== Report ====================

class WindowAccount(object):
    """Coverage bookkeeping for one window across every recorded movement."""

    def __init__(self, window):
        self.window = window
        self.per_move = {}

    def add(self, move_index, intervals):
        self.per_move[move_index] = merge_intervals(intervals)

    @property
    def intervals(self):
        out = []
        for intervals in self.per_move.values():
            out.extend(intervals)
        return out

    @property
    def length(self):
        return sum(interval_length(iv) for iv in self.per_move.values())

    @property
    def contacts(self):
        return sum(
            1 for intervals in self.per_move.values()
            for iv in intervals if iv.is_contact)


class CoverageReport(object):
    """Per-window, overlap and union coverage of a list of :class:`PathMove`."""

    def __init__(self, moves, windows):
        self.moves = list(moves)
        self.windows = list(windows)
        self._accounts = {}
        for window in self.windows:
            account = WindowAccount(window)
            for move in self.moves:
                account.add(move.index, clip_geometry(move.geometry, window))
            self._accounts[window.name] = account

    @property
    def total_length(self):
        return sum(move.length for move in self.moves)

    def account(self, window_name):
        return self._accounts[window_name]

    def move_intervals(self, move_index, window_name):
        return self._accounts[window_name].per_move[move_index]

    def window_length(self, window_name):
        return self._accounts[window_name].length

    def window_contacts(self, window_name):
        return self._accounts[window_name].contacts

    def overlap(self, name_a, name_b):
        """Per-move intersection of two windows: (length, contact count)."""
        length = 0.0
        contacts = 0
        for move in self.moves:
            shared = intersect_intervals(
                self.move_intervals(move.index, name_a),
                self.move_intervals(move.index, name_b),
            )
            length += interval_length(shared)
            contacts += sum(1 for iv in shared if iv.is_contact)
        return length, contacts

    def union_length(self, *window_names):
        """Length covered by at least one of the given windows."""
        total = 0.0
        for move in self.moves:
            combined = []
            for name in window_names:
                combined.extend(self.move_intervals(move.index, name))
            total += interval_length(merge_intervals(combined))
        return total

    def events(self, move_index, window_name):
        move = self.moves[move_index]
        return events_for(
            self.move_intervals(move_index, window_name),
            move.geometry, move.length,
        )

    # ----- text rendering -----

    def format_text(self):
        lines = []
        lines.append("path length: %.12g" % self.total_length)
        for move in self.moves:
            lines.append(
                "  line %d %s: %s -> %s length %.12g%s" % (
                    move.line_no, move.gcode_word, move.start, move.end,
                    move.length,
                    (" centre %s" % (move.center,) if move.center is not None else ""),
                )
            )
        for window in self.windows:
            account = self._accounts[window.name]
            lines.append(
                "window %s: covered %.12g, contacts %d" % (
                    window.name, account.length, account.contacts))
        for (i, window_a) in enumerate(self.windows):
            for window_b in self.windows[i + 1:]:
                length, contacts = self.overlap(window_a.name, window_b.name)
                lines.append("overlap %s & %s: %.12g, contacts %d" % (
                    window_a.name, window_b.name, length, contacts))
        if self.windows:
            lines.append("union %s: %.12g" % (
                ', '.join(w.name for w in self.windows),
                self.union_length(*[w.name for w in self.windows]),
            ))
        return '\n'.join(lines)

    # ----- SVG rendering (stdlib only) -----

    def save_svg(self, path, max_error=0.01):
        write_svg(self, path, max_error=max_error)


# ==================== Dependency-free SVG drawing ====================

def _xml_escape(text):
    return (
        str(text).replace('&', '&amp;').replace('<', '&lt;')
        .replace('>', '&gt;').replace('"', '&quot;'))


def write_svg(report, path, max_error=0.01):
    """Draw an offline coverage map as SVG (no third-party dependencies)."""
    points = []
    for window in report.windows:
        points.extend(window.corners)
    for move in report.moves:
        points.extend(move.geometry.polyline(max_error))
    if not points:
        raise CoverageError("nothing to draw: no geometry and no windows")

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 1e-9)
    span_y = max(max_y - min_y, 1e-9)

    width, height, margin = 900.0, 650.0, 60.0
    scale = min((width - 2 * margin) / span_x, (height - 2 * margin) / span_y)

    def sx(x):
        return margin + (x - min_x) * scale

    def sy(y):
        return height - margin - (y - min_y) * scale

    def pts_str(vertices):
        return ' '.join('%.4f,%.4f' % (sx(x), sy(y)) for (x, y) in vertices)

    window_colors = ['#1f77b4', '#2ca02c', '#d62728', '#9467bd', '#ff7f0e']
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'width="%.0f" height="%.0f" viewBox="0 0 %.0f %.0f">' % (
            width, height, width, height),
        '<rect x="0" y="0" width="%.0f" height="%.0f" fill="white"/>'
        % (width, height),
    ]

    # Reviewed windows (rectangles).
    for (i, window) in enumerate(report.windows):
        color = window_colors[i % len(window_colors)]
        x = sx(window.xmin)
        y = sy(window.ymax)
        w = (window.xmax - window.xmin) * scale
        h = (window.ymax - window.ymin) * scale
        parts.append(
            '<rect x="%.4f" y="%.4f" width="%.4f" height="%.4f" '
            'fill="%s" fill-opacity="0.12" stroke="%s" stroke-width="2"/>'
            % (x, y, w, h, color, color))
        parts.append(
            '<text x="%.4f" y="%.4f" font-family="sans-serif" font-size="16" '
            'fill="%s">%s</text>'
            % (x + 4, y - 4, color, _xml_escape(window.name)))

    # Full original path (drawing-only tessellation), grey underneath.
    for move in report.moves:
        parts.append(
            '<polyline points="%s" fill="none" stroke="#999999" '
            'stroke-width="3" stroke-linecap="round"/>'
            % pts_str(move.geometry.polyline(max_error)))

    # Covered spans, one colour per window.
    for (i, window) in enumerate(report.windows):
        color = window_colors[i % len(window_colors)]
        for move in report.moves:
            for iv in report.move_intervals(move.index, window.name):
                if iv.is_contact:
                    x, y = move.geometry.point_at(iv.start)
                    parts.append(
                        '<circle cx="%.4f" cy="%.4f" r="4" fill="%s"/>'
                        % (sx(x), sy(y), color))
                    continue
                if isinstance(move.geometry, ArcPath):
                    radius = move.geometry.radius
                    error = min(max_error, radius)
                    wedge = 2.0 * acos((radius - error) / radius)
                    angle_span = (iv.end - iv.start) / radius
                    count = max(2, int(ceil(abs(angle_span) / wedge)))
                else:
                    count = 2
                vertices = [
                    move.geometry.point_at(iv.start + (iv.end - iv.start) * k / count)
                    for k in range(count + 1)
                ]
                parts.append(
                    '<polyline points="%s" fill="none" stroke="%s" '
                    'stroke-width="5" fill-opacity="0" stroke-opacity="0.85"/>'
                    % (pts_str(vertices), color))

    # Legend with the analytic accounts.
    parts.append(
        '<text x="%.4f" y="24" font-family="sans-serif" font-size="16" '
        'fill="#222222">total path length: %.12g</text>'
        % (margin, report.total_length))
    legend_y = 48
    for (i, window) in enumerate(report.windows):
        color = window_colors[i % len(window_colors)]
        account = report.account(window.name)
        parts.append(
            '<text x="%.4f" y="%d" font-family="sans-serif" font-size="14" '
            'fill="%s">%s: covered %.12g, contacts %d</text>'
            % (margin, legend_y + i * 20, color, _xml_escape(window.name),
               account.length, account.contacts))

    parts.append('</svg>')
    with open(path, 'w') as handle:
        handle.write('\n'.join(parts))
