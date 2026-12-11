"""Plan and export signed collector segments as old-client KML archives.

A container is a :class:`simplekml.GxMultiTrack`.  KML gives a container one
``gx:interpolate`` switch that applies to every adjacent track join: 1 connects
all joins, 0 disconnects all.  Tracks are always connected internally and
separate containers are never connected.

Build :class:`Segment` objects from the raw collector pieces, describe the
signed joins with :class:`Join` and any signed actual-height checks with
:class:`HeightCheck`, then call :func:`archive` to get reopenable KML and a
receipt.  The module does not depend on the collector file format.

The signed work order owns the container grouping.  Pass ``containers`` to
describe it; by default every segment is locked into one container.  A group
that cannot be played back legally is refused rather than silently split, and
the returned receipt records why.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import json
import math
import xml.etree.ElementTree as ElementTree

from simplekml.constants import AltitudeMode
from simplekml.featgeom import GxMultiTrack, GxTrack
from simplekml.kml import Kml

CONTINUOUS = 'continuous'
STOPPED = 'stopped'

ABSOLUTE = AltitudeMode.absolute
RELATIVE = AltitudeMode.relativetoground

_EPSILON = 1e-9
_KML = '{http://www.opengis.net/kml/2.2}'
_GX = '{http://www.google.com/kml/ext/2.2}'


class ArchiveError(ValueError):
    """Raised when signed input cannot be delivered under the old-client rules."""


def normalize_mode(mode):
    if mode is None:
        return None
    if mode in (ABSOLUTE, 'absolute'):
        return ABSOLUTE
    if mode in (RELATIVE, 'relative', 'relativeToGround'):
        return RELATIVE
    raise ArchiveError("unknown altitude mode {0!r}".format(mode))


def _close(left, right):
    if left is None or right is None:
        return left is right
    return math.isclose(float(left), float(right), rel_tol=0.0, abs_tol=_EPSILON)


@dataclass
class Sample:
    """One real collector sample.

    ``time`` is the signed acquisition time in seconds.  ``ground`` is the real
    ground elevation at the sample point and ``altitude`` is the signed actual
    elevation.  A missing temperature is ``None`` and remains empty in KML.
    """

    time: float
    longitude: float
    latitude: float
    altitude: float
    ground: float = 0.0
    temperature: float | None = None
    mode: str = ABSOLUTE

    def __post_init__(self):
        self.mode = normalize_mode(self.mode)

    def stored_altitude(self):
        if self.mode == RELATIVE:
            return self.altitude - self.ground
        return self.altitude


@dataclass
class HeightCheck:
    """A signed actual-height check at one cross-segment join.

    ``ground`` is the real ground elevation at the check and ``actual`` is the
    signed actual height required there.
    """

    after: str
    before: str
    ground: float
    actual: float
    altitude: float | None = None

    def __post_init__(self):
        if self.altitude is None:
            self.altitude = self.actual


@dataclass
class Join:
    """A signed cross-segment rule."""

    before: str
    after: str
    status: str = CONTINUOUS
    checks: list[HeightCheck] = field(default_factory=list)

    def __post_init__(self):
        if self.status not in (CONTINUOUS, STOPPED):
            raise ArchiveError("join status must be 'continuous' or 'stopped'")
        for check in self.checks:
            if check.after != self.after or check.before != self.before:
                raise ArchiveError("height check does not belong to this join")


@dataclass
class Segment:
    """One raw collector segment, i.e. one original piece boundary.

    Set ``mode`` to lock the segment to one altitude mode.  Leave it as
    ``None`` when the segment may be switched between the two modes.
    """

    name: str
    samples: list[Sample]
    mode: str | None = None
    entry: bool = True

    def __post_init__(self):
        if not self.samples:
            raise ArchiveError("segment {0!r} has no samples".format(self.name))
        times = [sample.time for sample in self.samples]
        if times != sorted(times) or len(set(times)) != len(times):
            raise ArchiveError("segment {0!r} sample times must be unique and ordered".format(self.name))
        if self.mode is not None:
            self.mode = normalize_mode(self.mode)


@dataclass
class SourceRef:
    segment: str
    index: int


@dataclass
class TrackPlan:
    sources: list[SourceRef]
    samples: list[Sample]

    @property
    def altitude_mode(self):
        modes = {sample.mode for sample in self.samples}
        return modes.pop() if len(modes) == 1 else None


@dataclass
class ContainerPlan:
    tracks: list[TrackPlan]
    interpolate: int

    @property
    def source_names(self):
        return [source.segment for track in self.tracks for source in track.sources]


@dataclass
class ArchivePlan:
    containers: list[ContainerPlan]
    mode: str | None = None

    @property
    def container_count(self):
        return len(self.containers)

    @property
    def preserved_boundaries(self):
        return sum(len(container.tracks) - 1 for container in self.containers)


@dataclass
class Receipt:
    ok: bool
    reason: str | None
    segments: list[dict]
    joins: list[dict]
    containers: list[dict]
    plan: ArchivePlan | None = None

    def as_dict(self):
        return {
            'ok': self.ok,
            'reason': self.reason,
            'segments': self.segments,
            'joins': self.joins,
            'containers': self.containers,
        }

    def to_json(self, path=None):
        text = json.dumps(self.as_dict(), ensure_ascii=False, indent=2, sort_keys=True)
        if path is not None:
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(text)
                handle.write('\n')
        return text


def _uniform_mode(samples):
    modes = {sample.mode for sample in samples}
    return modes.pop() if len(modes) == 1 else None


def _segment_mode(segment):
    return segment.mode if segment.mode is not None else _uniform_mode(segment.samples)


def replace_mode(sample, mode):
    return Sample(
        time=sample.time,
        longitude=sample.longitude,
        latitude=sample.latitude,
        altitude=sample.altitude,
        ground=sample.ground,
        temperature=sample.temperature,
        mode=mode,
    )


def _display_height(stored, mode, ground):
    if mode == RELATIVE:
        return stored + ground
    return stored


class _Builder:
    def __init__(self, segments, joins, containers=None):
        self.segments = list(segments)
        self.joins = list(joins)
        self.by_name = {}
        self._index = {}
        self._validate()
        self.groups = self._groups(containers)

    def _validate(self):
        for index, segment in enumerate(self.segments):
            if segment.name in self.by_name:
                raise ArchiveError("duplicate segment name {0!r}".format(segment.name))
            self.by_name[segment.name] = segment
            self._index[segment.name] = index
        pairs = set()
        for join in self.joins:
            if join.before not in self.by_name or join.after not in self.by_name:
                raise ArchiveError("join references an unknown segment")
            if (join.before, join.after) in pairs:
                raise ArchiveError("duplicate join rule")
            if self._index[join.after] != self._index[join.before] + 1:
                raise ArchiveError("joins must connect consecutive segments")
            pairs.add((join.before, join.after))
        for left, right in zip(self.segments, self.segments[1:]):
            if (left.name, right.name) not in pairs:
                raise ArchiveError("missing signed join between {0!r} and {1!r}".format(
                    left.name, right.name))
        times = [sample.time for segment in self.segments for sample in segment.samples]
        if times != sorted(times) or len(set(times)) != len(times):
            raise ArchiveError("segment times overlap")

    def _groups(self, containers):
        if containers is None:
            return [self.segments]
        groups = []
        seen = set()
        for group in containers:
            names = [getattr(item, 'name', item) for item in group]
            if not names:
                raise ArchiveError("a container group cannot be empty")
            for name in names:
                if name not in self.by_name:
                    raise ArchiveError("container references an unknown segment {0!r}".format(name))
                if name in seen:
                    raise ArchiveError("segment {0!r} appears in more than one container".format(name))
                seen.add(name)
            ordered = sorted(names, key=self._index.__getitem__)
            if ordered != names:
                raise ArchiveError("container segments are not in time order")
            for left, right in zip(ordered, ordered[1:]):
                if self._index[right] != self._index[left] + 1:
                    raise ArchiveError("container contains a gap between {0!r} and {1!r}".format(left, right))
            groups.append([self.by_name[name] for name in names])
        if len(seen) != len(self.segments):
            missing = [segment.name for segment in self.segments if segment.name not in seen]
            raise ArchiveError("segments are not assigned to a container: {0}".format(missing))
        return groups

    def join(self, before, after):
        for join in self.joins:
            if join.before == before and join.after == after:
                return join
        raise ArchiveError("missing signed join between {0!r} and {1!r}".format(before, after))

    def _allowed_modes(self, segment):
        modes = {sample.mode for sample in segment.samples}
        if segment.mode is not None:
            return [segment.mode]
        if len(modes) == 1:
            return list(modes)
        return [ABSOLUTE, RELATIVE]

    def _run_choices(self, run):
        """Yield possible track representations for a run of continuous joins."""
        allowed = [self._allowed_modes(segment) for segment in run]
        seen = set()
        for combination in itertools.product(*allowed):
            track = self._merged_track(run, combination)
            if track is not None:
                key = tuple((source.segment, source.index) for source in track.sources)
                if key not in seen:
                    seen.add(key)
                    yield [track]
        for combination in itertools.product(*allowed):
            tracks = self._separate_tracks(run, combination)
            key = tuple((track.sources[0].segment, len(track.samples)) for track in tracks)
            if key not in seen:
                seen.add(key)
                yield tracks

    def _merged_track(self, run, modes):
        samples = []
        sources = []
        for segment, mode in zip(run, modes):
            for position, sample in enumerate(segment.samples):
                samples.append(replace_mode(sample, mode))
                sources.append(SourceRef(segment.name, position))
        mode = _uniform_mode(samples)
        if mode is None:
            return None
        track = TrackPlan(sources, samples)
        if not self._internal_checks_ok(run, track):
            return None
        return track

    def _separate_tracks(self, run, modes):
        tracks = []
        for segment, mode in zip(run, modes):
            samples = [replace_mode(sample, mode) for sample in segment.samples]
            tracks.append(TrackPlan(
                [SourceRef(segment.name, i) for i in range(len(segment.samples))],
                samples,
            ))
        return tracks

    def _internal_checks_ok(self, run, track):
        for left, right in zip(run, run[1:]):
            join = self.join(left.name, right.name)
            if not join.checks:
                continue
            stored = self._stored_at_join(track, join)
            if stored is None:
                return False
            for check in join.checks:
                if not _close(_display_height(stored, track.altitude_mode, check.ground), check.actual):
                    return False
        return True

    def _stored_at_join(self, track, join):
        before = after = None
        for sample, source in zip(track.samples, track.sources):
            if source.segment == join.before:
                before = sample
            if source.segment == join.after and after is None:
                after = sample
        if before is None or after is None:
            return None
        if _close(before.stored_altitude(), after.stored_altitude()):
            return before.stored_altitude()
        return (before.stored_altitude() + after.stored_altitude()) / 2.0

    def _cross_track_checks_ok(self, left, right, join):
        left_end = left.samples[-1]
        left_height = _display_height(left_end.stored_altitude(), left.altitude_mode, left_end.ground)
        if join.checks:
            for check in join.checks:
                if not _close(left_height, check.actual):
                    return False
        return True

    def _build_group(self, group):
        stopped = [
            index for index in range(len(group) - 1)
            if self.join(group[index].name, group[index + 1].name).status == STOPPED
        ]
        runs = []
        start = 0
        for position in stopped:
            runs.append(group[start:position + 1])
            start = position + 1
        runs.append(group[start:])

        best = None
        for choices in itertools.product(*[list(self._run_choices(run)) for run in runs]):
            tracks = [track for choice in choices for track in choice]
            if stopped:
                if any(len(choice) > 1 for choice in choices):
                    continue
                interpolate = 0
            else:
                interpolate = 1 if len(tracks) > 1 else 0
            container = ContainerPlan(tracks, interpolate)
            if not self._cross_track_checks_all(container):
                continue
            candidate = [container]
            if best is None or self._prefer(candidate, best):
                best = candidate
        return best

    def _cross_track_checks_all(self, container):
        tracks = container.tracks
        for left, right in zip(tracks, tracks[1:]):
            join = self.join(left.sources[-1].segment, right.sources[0].segment)
            if not self._cross_track_checks_ok(left, right, join):
                return False
        return True

    def _prefer(self, candidate, current):
        candidate_key = (len(candidate), -sum(len(c.tracks) - 1 for c in candidate),
                         0 if candidate[0].interpolate == 1 else 1)
        current_key = (len(current), -sum(len(c.tracks) - 1 for c in current),
                       0 if current[0].interpolate == 1 else 1)
        return candidate_key < current_key

    def plan(self):
        containers = []
        for group in self.groups:
            built = self._build_group(group)
            if built is None:
                raise ArchiveError("signed checks cannot be delivered for {0}".format(
                    ', '.join(segment.name for segment in group)))
            containers.extend(built)
        return ArchivePlan(containers)

    def receipt(self, plan, reason=None):
        segments = [{
            'name': segment.name,
            'samples': len(segment.samples),
            'mode': _segment_mode(segment),
            'entry': segment.entry,
            'source': segment.name,
        } for segment in self.segments]
        joins = [{
            'before': join.before,
            'after': join.after,
            'status': join.status,
            'checks': [{'ground': check.ground, 'actual': check.actual} for check in join.checks],
        } for join in self.joins]
        containers = []
        if plan is not None:
            containers = [{
                'interpolate': container.interpolate,
                'tracks': [{
                    'sources': [{'segment': source.segment, 'index': source.index}
                                for source in track.sources],
                    'samples': len(track.samples),
                    'mode': track.altitude_mode,
                } for track in container.tracks],
            } for container in plan.containers]
        return Receipt(plan is not None, reason, segments, joins, containers, plan)


def plan(segments, joins, containers=None):
    """Return the :class:`ArchivePlan` for the signed work order."""
    return _Builder(segments, joins, containers).plan()


def format_time(value):
    if isinstance(value, str):
        return value
    text = "{0:.9f}".format(float(value)).rstrip('0').rstrip('.')
    return text or '0'


def _track_from_plan(track):
    element = GxTrack()
    element.altitudemode = track.altitude_mode
    element.newwhen([format_time(sample.time) for sample in track.samples])
    element.newgxcoord([
        (sample.longitude, sample.latitude, sample.stored_altitude())
        for sample in track.samples
    ])
    temperatures = [sample.temperature for sample in track.samples]
    if any(value is not None for value in temperatures):
        element.extendeddata.schemadata.newgxsimplearraydata('temperature', temperatures)
    return element


def build_kml(archive_plan, name='Archive'):
    """Build a :class:`simplekml.Kml` from an :class:`ArchivePlan`."""
    kml = Kml(name=name)
    for index, container in enumerate(archive_plan.containers):
        multitrack = kml.newgxmultitrack(name='Container {0}'.format(index + 1))
        multitrack.gxinterpolate = container.interpolate
        for track in container.tracks:
            multitrack.tracks.append(_track_from_plan(track))
    return kml


def reopen_containers(path):
    """Reopen ``path`` and return ``(interpolate, track_count)`` per container."""
    try:
        tree = ElementTree.parse(path)
    except ElementTree.ParseError as error:
        raise ArchiveError("archive XML is not well formed: {0}".format(error))
    result = []
    for element in tree.getroot().iter(_GX + 'MultiTrack'):
        interpolate = element.find(_GX + 'interpolate')
        value = None if interpolate is None else int(interpolate.text or 0)
        result.append((value, len(element.findall(_GX + 'Track'))))
    return result


def playback(source):
    """Simulate old-client playback for a path or :class:`simplekml.Kml`.

    Returns one dict per container with the tracks' samples and the heights
    displayed at cross-track joins.  Separate containers are never joined.
    """
    if isinstance(source, Kml):
        text = source.kml()
        root = ElementTree.fromstring(text.encode('utf-8'))
    elif isinstance(source, ElementTree.Element):
        root = source
    else:
        root = ElementTree.parse(source).getroot()
    containers = []
    for element in root.iter(_GX + 'MultiTrack'):
        interpolate_element = element.find(_GX + 'interpolate')
        interpolate = int(interpolate_element.text or 0) if interpolate_element is not None else 0
        tracks = []
        for track_element in element.findall(_GX + 'Track'):
            mode_element = track_element.find(_KML + 'altitudeMode')
            mode = mode_element.text if mode_element is not None else ABSOLUTE
            whens = [child.text for child in track_element.findall(_KML + 'when')]
            coordinates = []
            for child in track_element.findall(_GX + 'coord'):
                parts = child.text.split()
                coordinates.append((float(parts[0]), float(parts[1]), float(parts[2])))
            temperatures = []
            for data in track_element.iter(_GX + 'SimpleArrayData'):
                if data.get('name') == 'temperature':
                    temperatures = [child.text for child in data.findall(_GX + 'value')]
            tracks.append({
                'mode': mode,
                'whens': whens,
                'coordinates': coordinates,
                'temperatures': temperatures,
            })
        joins = []
        for left, right in zip(tracks, tracks[1:]):
            displayed = left['coordinates'][-1][2]
            joins.append({
                'interpolate': interpolate,
                'connected': bool(interpolate),
                'height': displayed if interpolate else None,
            })
        containers.append({'interpolate': interpolate, 'tracks': tracks, 'joins': joins})
    return containers


def _planned_altitude(archive_plan, segment_name, sample):
    for container in archive_plan.containers:
        for track in container.tracks:
            for planned, source in zip(track.samples, track.sources):
                if source.segment == segment_name and _close(planned.time, sample.time):
                    return planned.stored_altitude()
    raise ArchiveError("archive source {0!r} is missing".format(segment_name))


def verify_archive(source, segments, archive_plan=None):
    """Check a generated archive against the original collector samples.

    Confirms the real sample times, intervals, coordinates, missing
    temperatures and original segment sources, and that no extra measurement
    was inserted at a cross-track join.
    """
    containers = playback(source)
    expected = []
    for segment in segments:
        for sample in segment.samples:
            expected.append((segment.name, sample))
    found = []
    for container in containers:
        for track in container['tracks']:
            count = max(len(track['whens']), len(track['coordinates']))
            for index in range(count):
                when = track['whens'][index] if index < len(track['whens']) else None
                coordinate = track['coordinates'][index] if index < len(track['coordinates']) else None
                temperature = track['temperatures'][index] if index < len(track['temperatures']) else None
                if when is None or coordinate is None:
                    raise ArchiveError("archive has an incomplete sample")
                found.append((float(when), coordinate, temperature))
    if len(found) != len(expected):
        raise ArchiveError("archive sample count does not match the original pieces")
    for (when, coordinate, temperature), (name, sample) in zip(found, expected):
        if not _close(when, sample.time):
            raise ArchiveError("archive sample time does not match {0!r}".format(name))
        if not (_close(coordinate[0], sample.longitude)
                and _close(coordinate[1], sample.latitude)):
            raise ArchiveError("archive sample position does not match {0!r}".format(name))
        expected_altitude = sample.stored_altitude()
        if archive_plan is not None:
            expected_altitude = _planned_altitude(archive_plan, name, sample)
        if not _close(coordinate[2], expected_altitude):
            raise ArchiveError("archive sample height does not match {0!r}".format(name))
        if sample.temperature is None:
            if temperature not in (None, ''):
                raise ArchiveError("missing temperature was replaced")
        elif not _close(float(temperature), sample.temperature):
            raise ArchiveError("archive temperature does not match {0!r}".format(name))
    for before, after in zip(found, found[1:]):
        if after[0] < before[0]:
            raise ArchiveError("archive samples are out of order")
    if archive_plan is not None:
        sources = [source.segment for container in archive_plan.containers
                   for track in container.tracks for source in track.sources]
        if sources != [name for name, _sample in expected]:
            raise ArchiveError("archive source order does not match the original pieces")
    return True


def archive(segments, joins, containers=None, name='Archive',
            kml_path=None, receipt_path=None):
    """Create a reopenable KML exchange archive and its signed receipt.

    Returns ``(kml, receipt)``.  When no legal delivery exists ``kml`` is
    ``None`` and the receipt explains why.  When ``kml_path`` is supplied the
    written file is reopened and checked before returning.
    """
    builder = _Builder(segments, joins, containers)
    try:
        chosen = builder.plan()
    except ArchiveError as error:
        return None, builder.receipt(None, str(error))
    kml = build_kml(chosen, name=name)
    if kml_path is not None:
        kml.save(kml_path)
        reopen_containers(kml_path)
        verify_archive(kml_path, segments, chosen)
    receipt = builder.receipt(chosen)
    if receipt_path is not None:
        receipt.to_json(receipt_path)
    return kml, receipt
