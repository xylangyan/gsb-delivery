"""Authorized per-page sampling with revisioned catalogs and offline quotas.

Domain vocabulary (the instrument serves two shifts on separate pages):

- 原样本 (source sample): a physical sample such as ``A`` that carries a value.
  Reading the value is the only operation that counts against the read record.
- 原件 (original): a source sample's registration inside one catalog revision,
  carrying a timestamp, a validity flag and a source description.
- 版本/勘误 (revision/erratum): an immutable catalog. A new revision (for
  example a clock erratum) never mutates an older one, so archives taken under
  an old revision stay verifiable.
- 页 (page): the small sheet handed to one shift. A page is a Slicerator view,
  so it may list entries in reverse order or repeat the same source sample at
  several page positions. A page may only use the samples it is authorized for.
- 离线读取包 (offline package): a fresh read covering two pages, where the two
  pages together may claim at most ``quota`` distinct source samples and no
  sample from a previous package can be reused.

Ordinary Slicerator slicing is untouched; this module only builds on top of it.
"""

from dataclasses import dataclass, field
from itertools import combinations
from types import MappingProxyType

from . import Slicerator


# Status markers for a point-in-time page lookup.
EXACT = 'exact'
BRACKETED = 'bracketed'
PENDING = 'pending'

# Roles of an adopted sample relative to the target time.
ROLE_EXACT = 'exact'
ROLE_LOWER = 'lower'
ROLE_UPPER = 'upper'


class SamplingError(Exception):
    """Base class for errors raised by the sampling workflow."""


class PendingVerificationError(SamplingError):
    """Raised when a page lacks one side and the lookup is 待核."""


class PackageInfeasibleError(SamplingError):
    """Raised when no pair can be delivered within the package quota."""


@dataclass(frozen=True)
class OriginalRecord:
    """One 原件: a sample as registered in a single catalog revision."""

    sample: str
    time: float
    valid: bool
    source: str


@dataclass(frozen=True)
class CatalogRevision:
    """An immutable catalog version.

    Parameters
    ----------
    name : str
        Version label, e.g. ``'v1'`` or ``'erratum-c-5'``.
    records : dict
        Mapping of sample id to :class:`OriginalRecord`. Old revisions are
        retained verbatim, so later errata cannot alter historical lookups.
    """

    name: str
    records: MappingProxyType

    def __init__(self, name, records):
        object.__setattr__(self, 'name', name)
        object.__setattr__(self, 'records',
                           MappingProxyType(dict(records)))

    @classmethod
    def from_tuples(cls, name, entries):
        """Build a revision from ``(sample, time, valid, source)`` tuples."""
        records = {
            sample: OriginalRecord(sample, time, valid, source)
            for sample, time, valid, source in entries
        }
        return cls(name, records)

    def record(self, sample):
        """Return the registration of ``sample`` (metadata only, no read)."""
        try:
            return self.records[sample]
        except KeyError:
            raise KeyError(
                "Sample {0!r} is not registered in revision {1!r}".format(
                    sample, self.name))

    def with_erratum(self, name, *updates):
        """Return a new revision; the old revision is left untouched.

        Each update is an ``(sample, time, valid, source)`` tuple replacing
        that sample's registration.
        """
        records = dict(self.records)
        for sample, time, valid, source in updates:
            records[sample] = OriginalRecord(sample, time, valid, source)
        return CatalogRevision(name, records)


class SampleStore:
    """Holds the physical sample values.

    Values can only be obtained through a :class:`ReadLedger`, so metadata
    lookups never accidentally consume a source sample.
    """

    def __init__(self, values):
        self._values = dict(values)

    def value_of(self, sample):
        try:
            return self._values[sample]
        except KeyError:
            raise KeyError("No stored value for sample {0!r}".format(sample))


class ReadLedger:
    """Records distinct source samples whose values were actually read.

    The same sample claimed on several page positions or on both pages is read
    once only; the ledger deduplicates by sample id.
    """

    def __init__(self):
        self._reads = {}

    @property
    def read_count(self):
        """Number of distinct source samples read so far."""
        return len(self._reads)

    @property
    def samples(self):
        return frozenset(self._reads)

    def read(self, store, sample):
        """Read one value, counting each distinct sample only once."""
        if sample not in self._reads:
            self._reads[sample] = 0
        self._reads[sample] += 1
        return store.value_of(sample)


@dataclass(frozen=True)
class EndCandidate:
    """A metadata-only candidate end of a page lookup."""

    position: int
    sample: str
    time: float
    source: str
    role: str
    deviation: float


@dataclass(frozen=True)
class PagePlan:
    """Result of a metadata-only point-in-time lookup on one page."""

    page: str
    target: float
    revision: str
    status: str
    ends: tuple = ()
    missing: str = None

    @property
    def is_pending(self):
        return self.status == PENDING

    @property
    def samples(self):
        return frozenset(end.sample for end in self.ends)


class Page:
    """One 小页: an authorized, possibly reversed or duplicated sample list.

    The page wraps a :class:`Slicerator`, so reverse ordering and repeated
    entries are first-class. Integer indexing addresses a page position; both
    positions of a repeated sample stay queryable.
    """

    def __init__(self, name, entries):
        self.name = name
        self._slicerator = Slicerator(list(entries))

    @classmethod
    def from_slicerator(cls, name, slicerator):
        page = cls(name, list(slicerator))
        page._slicerator = slicerator
        return page

    @property
    def slicerator(self):
        """The underlying Slicerator for ordinary, unaffected slicing."""
        return self._slicerator

    @property
    def entries(self):
        """Sample ids in page order, including duplicates."""
        return tuple(self._slicerator)

    def __len__(self):
        return len(self._slicerator)

    def __getitem__(self, position):
        return self._slicerator[position]

    def __iter__(self):
        return iter(self._slicerator)

    def authorized_entries(self, revision):
        """Valid entries this page is authorized for, in page order.

        Only metadata is inspected; no sample value is read.
        """
        result = []
        for position, sample in enumerate(self._slicerator):
            record = revision.records.get(sample)
            if record is not None and record.valid:
                result.append((position, sample, record))
        return result

    def plan(self, target, revision):
        """Plan a point-in-time lookup using this page's valid entries only.

        - An exact timestamp hit returns the first page entry at that time;
          when several genuine originals share the time, page order decides.
        - Otherwise the nearest valid entry on each side of ``target`` gives
          the two ends. Missing either side makes the lookup 待核.
        - Samples not listed on this page can never be borrowed from another
          page.
        """
        authorized = self.authorized_entries(revision)

        exact = [item for item in authorized if item[2].time == target]
        if exact:
            position, sample, record = exact[0]
            end = EndCandidate(position, sample, record.time, record.source,
                               ROLE_EXACT, 0.0)
            return PagePlan(self.name, target, revision.name, EXACT, (end,))

        lowers = [item for item in authorized if item[2].time <= target]
        uppers = [item for item in authorized if item[2].time >= target]
        if not lowers:
            return PagePlan(self.name, target, revision.name, PENDING, (),
                            ROLE_LOWER)
        if not uppers:
            return PagePlan(self.name, target, revision.name, PENDING, (),
                            ROLE_UPPER)

        # Nearest time wins; ties are resolved by the earliest page position.
        lower_position, _, lower_record = max(
            lowers, key=lambda item: (item[2].time, -item[0]))
        upper_position, _, upper_record = min(
            uppers, key=lambda item: (item[2].time, item[0]))

        ends = (
            EndCandidate(lower_position, lower_record.sample,
                         lower_record.time, lower_record.source, ROLE_LOWER,
                         abs(lower_record.time - target)),
            EndCandidate(upper_position, upper_record.sample,
                         upper_record.time, upper_record.source, ROLE_UPPER,
                         abs(upper_record.time - target)),
        )
        return PagePlan(self.name, target, revision.name, BRACKETED, ends)


@dataclass(frozen=True)
class Adoption:
    """One actually adopted source sample, snapshotted for later reopening."""

    page: str
    position: int
    sample: str
    time: float
    source: str
    revision: str
    role: str
    deviation: float
    value: object


@dataclass(frozen=True)
class PageQueryRecord:
    """Immutable archive of a finalized single-page point-in-time query."""

    kind: str
    page: str
    target: float
    revision: str
    status: str
    adoptions: tuple
    claimed: frozenset

    def trace(self):
        """Reopen the page's end(s): value, timestamp and source of each."""
        return self.adoptions


@dataclass(frozen=True)
class PackagePlan:
    """Metadata-only feasibility analysis of an offline package."""

    target: float
    revision: str
    quota: int
    feasible: bool
    pair: tuple = ()
    page_plans: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    total_deviation: float = None
    reason: str = None


@dataclass(frozen=True)
class PackageRecord:
    """Immutable archive of an emitted offline read package."""

    kind: str
    target: float
    revision: str
    quota: int
    pair: tuple
    total_deviation: float
    claimed: frozenset
    adoptions: tuple

    def trace(self, page=None):
        """Reopen adopted ends, with values, timestamps and sources.

        Without a page name every adoption is returned; otherwise only that
        page's two ends are returned.
        """
        if page is None:
            return self.adoptions
        return tuple(adoption for adoption in self.adoptions
                     if adoption.page == page)


class SamplingArchive:
    """Append-only archive; records are immutable snapshots."""

    def __init__(self):
        self._records = []

    @property
    def records(self):
        return tuple(self._records)

    def add(self, record):
        self._records.append(record)
        return record

    def reopen(self, index):
        return self._records[index]

    def __len__(self):
        return len(self._records)


def _adopt(candidate, page_name, revision_name, target, ledger, store):
    value = ledger.read(store, candidate.sample)
    return Adoption(page_name, candidate.position, candidate.sample,
                    candidate.time, candidate.source, revision_name,
                    candidate.role, abs(candidate.time - target), value)


def finalize_page_query(archive, store, ledger, page, target, revision):
    """Read the values of a page lookup and archive an immutable snapshot.

    Pending lookups raise :class:`PendingVerificationError` without reading
    anything. Metadata planning itself never touches a sample value.
    """
    plan = page.plan(target, revision)
    if plan.is_pending:
        raise PendingVerificationError(
            "Page {0!r} is missing its {1} side at t={2}".format(
                page.name, plan.missing, target))
    adoptions = tuple(
        _adopt(end, page.name, revision.name, target, ledger, store)
        for end in plan.ends)
    record = PageQueryRecord('page_query', page.name, target, revision.name,
                             plan.status, adoptions,
                             frozenset(adoption.sample
                                       for adoption in adoptions))
    return archive.add(record)


class Instrument:
    """One instrument handing different pages to different shifts."""

    def __init__(self, name, pages):
        self.name = name
        if len(pages) != 2:
            raise ValueError("An instrument serves exactly two pages.")
        self.pages = MappingProxyType({page.name: page for page in pages})

    def __len__(self):
        return len(self.pages)

    def __getitem__(self, shift):
        return self.pages[shift]


class OfflinePackage:
    """A fresh offline read over two pages with a shared distinct-sample quota.

    Planning consults metadata only, so an infeasible package leaves the read
    record at zero. Values are read solely when a feasible package is emitted,
    each distinct source sample at most once and never more than ``quota``
    distinct samples in total.
    """

    def __init__(self, name, pages, revision, target, store, archive,
                 quota=2):
        if len(pages) != 2:
            raise ValueError("An offline package covers exactly two pages.")
        self.name = name
        self.pages = tuple(pages)
        self.revision = revision
        self.target = target
        self.store = store
        self.archive = archive
        self.quota = quota
        # A brand-new package carries its own empty ledger: nothing sampled by
        # a previous package can be reused here.
        self.ledger = ReadLedger()

    def _authorized_sets(self):
        authorized = {}
        for page in self.pages:
            authorized[page.name] = {
                sample for _, sample, _ in page.authorized_entries(self.revision)
            }
        return authorized

    def plan(self):
        """Find the shared pair with the smallest total time deviation.

        The two pages must each be able to bracket the target with the same
        pair drawn from the intersection of their authorized valid samples.
        Total deviation sums both pages' two adopted ends, i.e. four sample
        instances. Ties are broken deterministically on sample ids.
        """
        page_plans = {
            page.name: page.plan(self.target, self.revision)
            for page in self.pages
        }
        for page in self.pages:
            if page_plans[page.name].is_pending:
                return PackagePlan(
                    self.target, self.revision.name, self.quota, False,
                    MappingProxyType(page_plans),
                    reason="page {0!r} is missing its {1} side".format(
                        page.name, page_plans[page.name].missing))

        authorized = self._authorized_sets()
        shared = set.intersection(*authorized.values())
        if len(shared) < self.quota:
            return PackagePlan(
                self.target, self.revision.name, self.quota, False,
                MappingProxyType(page_plans),
                reason="only {0} shared authorized sample(s), need {1}".format(
                    len(shared), self.quota))

        best = None
        for left_id, right_id in combinations(sorted(shared), 2):
            left = self.revision.record(left_id)
            right = self.revision.record(right_id)
            low, high = sorted(((left_id, left), (right_id, right)),
                               key=lambda item: item[1].time)
            low_id, low_record = low
            high_id, high_record = high
            if not (low_record.time <= self.target <= high_record.time):
                continue
            pair_deviation = (abs(low_record.time - self.target) +
                              abs(high_record.time - self.target))
            total_deviation = pair_deviation * len(self.pages)
            key = (total_deviation, low_id, high_id)
            if best is None or key < best[0]:
                best = (key, (low_id, high_id), total_deviation)

        if best is None:
            return PackagePlan(
                self.target, self.revision.name, self.quota, False,
                MappingProxyType(page_plans),
                reason="no authorized pair brackets t={0}".format(self.target))

        _, pair, total_deviation = best
        return PackagePlan(self.target, self.revision.name, self.quota, True,
                           pair, MappingProxyType(page_plans),
                           total_deviation)

    def emit(self):
        """Emit the package, reading each chosen source sample exactly once.

        Raises :class:`PackageInfeasibleError` without reading any value when
        no pair fits the quota and authorization rules.
        """
        plan = self.plan()
        if not plan.feasible:
            raise PackageInfeasibleError(plan.reason)

        adoptions = []
        for page in self.pages:
            first_positions = {}
            for position, sample, _ in page.authorized_entries(self.revision):
                first_positions.setdefault(sample, position)
            for role, sample in zip((ROLE_LOWER, ROLE_UPPER), plan.pair):
                record = self.revision.record(sample)
                candidate = EndCandidate(first_positions[sample], sample,
                                         record.time, record.source, role,
                                         abs(record.time - self.target))
                adoptions.append(_adopt(candidate, page.name,
                                        self.revision.name, self.target,
                                        self.ledger, self.store))

        if self.ledger.read_count > self.quota:
            raise SamplingError("Quota exceeded: {0} > {1}".format(
                self.ledger.read_count, self.quota))

        record = PackageRecord(
            'offline_package', self.target, self.revision.name, self.quota,
            plan.pair, plan.total_deviation,
            frozenset(adoption.sample for adoption in adoptions),
            tuple(adoptions))
        return self.archive.add(record)
