# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.

"""A cold-archive DDSketch investigation window.

The window aggregates bucket submissions made by several sites.  All sites use
the same logarithmic DDSketch mapping and submit decimal weights for the
positive, negative and zero buckets, together with a decimal coefficient that
scales their whole submission.

The window keeps the *raw* aggregate (one exact rational mass per signed
bucket) in a persistent archive and applies the per-side "collapse the lowest
buckets" rule when it is queried.  Because the folded view is derived from the
raw aggregate, deleting a remote bucket that used to force a fold makes the
previously hidden buckets queryable again.

Site submissions are versioned: a newer version replaces the previous one
entirely, re-submitting an older version or an identical copy of the current
version is a no-op, and a different payload with the current version is
rejected.
"""
from __future__ import annotations

import hashlib
import json
import os
from fractions import Fraction

from ._persistent import PersistentBTree
from ._persistent import PersistentMap
from .archive import WindowArchive
from .archive import decode_fraction
from .archive import encode_fraction
from .archive import to_fraction
from .mapping import LogarithmicMapping


SIDE_NEGATIVE = "negative"
SIDE_ZERO = "zero"
SIDE_POSITIVE = "positive"

DEFAULT_RELATIVE_ACCURACY = 0.1
DEFAULT_OFFSET = 0.0
DEFAULT_CAPACITY = 3


class VersionConflictError(ValueError):
    """Raised when a site re-submits its current version with different data."""


class SiteSubmission(object):
    """One version of a site's bucket submission.

    Args:
        site: identifier of the submitting site.
        version: version number. ``None`` means "the next version".
        positive: mapping of positive-side bucket key to decimal weight.
        negative: mapping of negative-side bucket key to decimal weight.  Keys
            are DDSketch keys for the magnitude, exactly like the negative
            store of a :class:`~ddsketch.ddsketch.DDSketch`.
        zero: decimal weight of the zero bucket.
        coefficient: positive decimal coefficient applied to the whole
            submission.
    """

    def __init__(
        self,
        site=None,
        version=None,
        positive=None,
        negative=None,
        zero=0,
        coefficient=1,
    ):
        self.site = site
        self.version = version
        self.positive = self._normalize(positive)
        self.negative = self._normalize(negative)
        self.zero = to_fraction(zero)
        self.coefficient = to_fraction(coefficient)
        if self.coefficient <= 0:
            raise ValueError("a site coefficient must be positive")
        if self.zero < 0:
            raise ValueError("a bucket weight must be non-negative")

    @staticmethod
    def _normalize(buckets):
        result = {}
        if not buckets:
            return result
        items = buckets.items() if hasattr(buckets, "items") else buckets
        for key, weight in items:
            fraction = to_fraction(weight)
            if fraction < 0:
                raise ValueError("a bucket weight must be non-negative")
            if fraction == 0:
                continue
            key = int(key)
            result[key] = result.get(key, Fraction(0)) + fraction
        return result

    def digest(self):
        """Return a canonical digest of the exact submission content."""
        payload = json.dumps(
            {
                "coefficient": encode_fraction(self.coefficient),
                "positive": self._encoded(self.positive),
                "negative": self._encoded(self.negative),
                "zero": encode_fraction(self.zero),
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _encoded(buckets):
        return [
            [key, encode_fraction(value)] for key, value in sorted(buckets.items())
        ]

    def weighted(self):
        """Return the coefficient-scaled contribution per signed bucket."""
        positive = {
            key: value * self.coefficient for key, value in self.positive.items()
        }
        negative = {
            key: value * self.coefficient for key, value in self.negative.items()
        }
        zero = self.zero * self.coefficient
        return positive, negative, zero

    def to_dict(self):
        positive, negative, zero = self.weighted()
        return {
            "version": self.version,
            "digest": self.digest(),
            "coefficient": encode_fraction(self.coefficient),
            "positive": self._encoded(positive),
            "negative": self._encoded(negative),
            "zero": encode_fraction(zero),
        }


class Selection(list):
    """The result of a share query.

    Behaves like a three element sequence ``(side, bucket, value)`` while also
    exposing named attributes.  ``bucket`` is the DDSketch bucket key; on the
    negative side it is the key of the magnitude, as it is submitted.
    """

    def __init__(self, side, key, value, mass):
        super(Selection, self).__init__((side, key, value))
        self.side = side
        self.key = key
        self.value = value
        self.mass = mass

    @property
    def bucket(self):
        return self.key

    @property
    def representative(self):
        return self.value

    @property
    def signed_key(self):
        if self.side == SIDE_NEGATIVE:
            return -self.key
        return self.key

    def __repr__(self):
        return "Selection(side=%r, bucket=%r, value=%r, mass=%r)" % (
            self.side,
            self.key,
            self.value,
            self.mass,
        )


class UpdateResult(object):
    """Outcome of :meth:`InvestigationWindow.submit`."""

    def __init__(self, changed, reason):
        self.changed = changed
        self.reason = reason

    def __bool__(self):
        return self.changed

    __nonzero__ = __bool__

    def __repr__(self):
        return "UpdateResult(changed=%r, reason=%r)" % (self.changed, self.reason)


class InvestigationWindow(object):
    """A versioned, cold-archive backed DDSketch investigation window."""

    def __init__(
        self,
        archive=None,
        relative_accuracy=DEFAULT_RELATIVE_ACCURACY,
        offset=DEFAULT_OFFSET,
        capacity=DEFAULT_CAPACITY,
    ):
        if not isinstance(archive, WindowArchive):
            if archive is None:
                path = self._default_path()
                window = self.create(path, relative_accuracy, offset, capacity)
            else:
                path = os.fspath(archive)
                if os.path.exists(path) and os.path.getsize(path) > 0:
                    window = self.open(path)
                else:
                    window = self.create(
                        path, relative_accuracy, offset, capacity
                    )
            self.__dict__.update(window.__dict__)
            return
        self._archive = archive
        self._tree = PersistentBTree(archive)
        self._directory = PersistentMap(archive)
        self._relative_accuracy = relative_accuracy
        self._offset = offset
        self._capacity = capacity
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self._mapping = LogarithmicMapping(relative_accuracy, offset=offset)
        self._sites = {}
        self._positive_root = 0
        self._negative_root = 0
        self._zero = Fraction(0)
        self._directory_root = 0

    # -- construction ----------------------------------------------------
    @classmethod
    def _default_path(cls):
        import tempfile

        handle, path = tempfile.mkstemp(prefix="ddsketch-window-", suffix=".bin")
        os.close(handle)
        return path

    def __new__(cls, archive=None, *args, **kwargs):
        return super(InvestigationWindow, cls).__new__(cls)

    @classmethod
    def open_from(cls, archive, create=False):
        """Build a window over an already opened :class:`WindowArchive`."""
        if create:
            window = cls(archive)
            window._save()
            return window
        metadata = archive.load_metadata()
        window = cls(archive)
        window._relative_accuracy = metadata["relative_accuracy"]
        window._offset = metadata["offset"]
        window._capacity = metadata["capacity"]
        window._mapping = LogarithmicMapping(
            metadata["relative_accuracy"], offset=metadata["offset"]
        )
        window._load(metadata)
        return window

    @classmethod
    def create(
        cls,
        path,
        relative_accuracy=DEFAULT_RELATIVE_ACCURACY,
        offset=DEFAULT_OFFSET,
        capacity=DEFAULT_CAPACITY,
        block_size=None,
    ):
        """Create (or truncate) an archive and return a window on it."""
        kwargs = {} if block_size is None else {"block_size": block_size}
        archive = WindowArchive(path, create=True, **kwargs)
        window = cls(archive, relative_accuracy, offset, capacity)
        window._save()
        return window

    @classmethod
    def open(cls, path):
        """Open an existing archive and load its constant-size metadata."""
        return cls.open_from(WindowArchive(path))

    @classmethod
    def connect(cls, path, create=False, **kwargs):
        """Convenience constructor: open when possible, otherwise create."""
        try:
            return cls.open(path)
        except (IOError, OSError, ValueError):
            if not create:
                raise
            return cls.create(path, **kwargs)

    @property
    def capacity(self):
        return self._capacity

    @property
    def relative_accuracy(self):
        return self._relative_accuracy

    @property
    def offset(self):
        return self._offset

    @property
    def mapping(self):
        return self._mapping

    @property
    def archive(self):
        return self._archive

    def close(self):
        self._archive.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # -- persistence -----------------------------------------------------
    #
    # The metadata record stays small: roots, the zero count and the root of a
    # site directory.  The directory maps a site name to its latest record in a
    # persistent AVL map, so a correction rewrites only one root-to-leaf path
    # and a cold open only needs to read the published metadata record.
    def _metadata(self):
        return {
            "format": 2,
            "block_size": self._archive.block_size,
            "relative_accuracy": self._relative_accuracy,
            "offset": self._offset,
            "capacity": self._capacity,
            "directory": self._directory_root,
            "root_positive": self._positive_root,
            "root_negative": self._negative_root,
            "zero": encode_fraction(self._zero),
        }

    def _save(self):
        self._archive.save_metadata(self._metadata())

    def _save_site(self, site, payload):
        """Persist one site payload and point the directory at the new record."""
        record = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
        ref = self._archive.write_record(record)
        self._directory_root = self._directory.set(self._directory_root, site, ref)
        info = dict(payload)
        info["ref"] = ref
        self._sites[site] = info

    def _load(self, metadata):
        if metadata.get("format") != 2:
            raise ValueError("unsupported window archive format")
        self._positive_root = int(metadata.get("root_positive", 0))
        self._negative_root = int(metadata.get("root_negative", 0))
        self._zero = decode_fraction(metadata.get("zero", 0))
        self._directory_root = int(metadata.get("directory", 0) or 0)
        self._sites = {}

    def _has_site(self, site):
        return self._directory.get(self._directory_root, site) is not None

    def _site_info(self, site):
        """Return the payload of a site, reading only that site's own record."""
        cached = self._sites.get(site)
        if cached is not None:
            return cached
        ref = self._directory.get(self._directory_root, site)
        if ref is None:
            raise KeyError(site)
        payload = json.loads(self._archive.read_record(ref).decode("utf-8"))
        payload["ref"] = ref
        self._sites[site] = payload
        return payload

    def site_versions(self):
        """Return a mapping of site identifier to its current version."""
        versions = {}
        for site, ref in self._directory.items(self._directory_root):
            cached = self._sites.get(site)
            if cached is not None:
                versions[site] = cached["version"]
            else:
                payload = json.loads(self._archive.read_record(ref).decode("utf-8"))
                versions[site] = payload["version"]
        return versions

    # -- submissions -----------------------------------------------------
    def submit(self, submission=None, site=None, **kwargs):
        """Apply a site submission.

        The submission may be a :class:`SiteSubmission` or be given through
        keyword arguments (``site``, ``version``, ``positive``, ``negative``,
        ``zero``, ``coefficient``).
        """
        if isinstance(submission, SiteSubmission):
            if site is not None:
                submission.site = site
            payload = submission
        else:
            if submission is not None:
                site = submission if site is None else site
            payload = SiteSubmission(site=site, **kwargs)

        if payload.site is None:
            raise ValueError("a site identifier is required")

        old = self._site_info(payload.site) if self._has_site(payload.site) else None
        if old is not None:
            old_version = old["version"]
            if payload.version is None:
                payload.version = old_version + 1
            if payload.version < old_version:
                return UpdateResult(False, "stale-version")
            if payload.version == old_version:
                if payload.digest() == old["digest"]:
                    return UpdateResult(False, "duplicate")
                raise VersionConflictError(
                    "site %r already submitted version %r with different content"
                    % (payload.site, old_version)
                )
        elif payload.version is None:
            payload.version = 1

        positive, negative, zero = payload.weighted()
        if old is None:
            positive_delta = positive
            negative_delta = negative
            zero_delta = zero
        else:
            old_positive, old_negative, old_zero = self._site_contribution(old)
            positive_delta = self._difference(positive, old_positive)
            negative_delta = self._difference(negative, old_negative)
            zero_delta = zero - old_zero

        for key in sorted(positive_delta):
            self._positive_root = self._tree.add(
                self._positive_root, key, positive_delta[key]
            )
        for key in sorted(negative_delta):
            self._negative_root = self._tree.add(
                self._negative_root, key, negative_delta[key]
            )
        self._zero += zero_delta

        self._save_site(payload.site, payload.to_dict())
        self._save()
        return UpdateResult(True, "inserted" if old is None else "replaced")

    # Friendly aliases.
    receive = submit
    apply = submit

    @staticmethod
    def _difference(new, old):
        keys = set(new) | set(old)
        return {
            key: new.get(key, Fraction(0)) - old.get(key, Fraction(0))
            for key in keys
            if new.get(key, Fraction(0)) != old.get(key, Fraction(0))
        }

    def _site_contribution(self, info):
        positive = {
            int(key): decode_fraction(value) for key, value in info["positive"]
        }
        negative = {
            int(key): decode_fraction(value) for key, value in info["negative"]
        }
        return positive, negative, decode_fraction(info["zero"])

    def remove(self, site):
        """Remove a site's contribution entirely."""
        if not self._has_site(site):
            return UpdateResult(False, "missing")
        payload = self._site_info(site)
        positive, negative, zero = self._site_contribution(payload)
        for key in sorted(positive):
            self._positive_root = self._tree.add(
                self._positive_root, key, -positive[key]
            )
        for key in sorted(negative):
            self._negative_root = self._tree.add(
                self._negative_root, key, -negative[key]
            )
        self._zero -= zero
        self._sites.pop(site, None)
        self._directory_root = self._directory.remove(self._directory_root, site)
        self._save()
        return UpdateResult(True, "removed")

    # -- aggregate views -------------------------------------------------
    def _side_view(self, root):
        """Return ``(folding, bound, folded_mass, total)`` for one side."""
        total = self._tree.total(root)
        if root == 0 or total == 0:
            return False, None, Fraction(0), Fraction(0)
        min_key = self._tree.min_key(root)
        max_key = self._tree.max_key(root)
        if max_key - min_key + 1 > self._capacity:
            bound = max_key - self._capacity + 1
            return True, bound, self._tree.prefix_mass(root, bound), total
        return False, None, Fraction(0), total

    def total_mass(self):
        """Return the exact total mass held by the window."""
        return (
            self._tree.total(self._negative_root)
            + self._zero
            + self._tree.total(self._positive_root)
        )

    def buckets(self, side):
        """Return the folded bucket view ``{key: mass}`` for one side."""
        if side == SIDE_ZERO:
            return {0: self._zero} if self._zero else {}
        if side not in (SIDE_NEGATIVE, SIDE_POSITIVE):
            raise ValueError("unknown side %r" % (side,))
        root = (
            self._positive_root if side == SIDE_POSITIVE else self._negative_root
        )
        folding, bound, folded_mass, _total = self._side_view(root)
        if not folding:
            return {key: value for key, value in self._tree.items(root)}
        result = {bound: folded_mass}
        for key, value in self._tree.items(root):
            if key > bound:
                result[key] = value
        return result

    def mass(self, side, key):
        """Return the folded mass of one bucket."""
        if side == SIDE_ZERO:
            return self._zero if key == 0 else Fraction(0)
        if side not in (SIDE_NEGATIVE, SIDE_POSITIVE):
            raise ValueError("unknown side %r" % (side,))
        root = self._positive_root if side == SIDE_POSITIVE else self._negative_root
        folding, bound, folded_mass, _total = self._side_view(root)
        if folding and key == bound:
            return folded_mass
        if folding and key < bound:
            return Fraction(0)
        value = self._tree.get(root, key)
        return Fraction(0) if value is None else value

    # -- quantiles -------------------------------------------------------
    def _representative(self, side, key):
        if side == SIDE_ZERO:
            return 0
        try:
            value = self._mapping.value(key)
        except OverflowError:
            if key > 0:
                value = float("inf")
            else:
                value = 0.0
        if side == SIDE_NEGATIVE:
            return -value
        return value

    def _first(self, neg_view, pos_view):
        folding, bound, _folded, total = neg_view
        if total:
            return SIDE_NEGATIVE, self._tree.max_key(self._negative_root)
        if self._zero:
            return SIDE_ZERO, 0
        folding, bound, _folded, total = pos_view
        if total:
            return SIDE_POSITIVE, (
                bound if folding else self._tree.min_key(self._positive_root)
            )
        return None

    def _last(self, neg_view, pos_view):
        folding, bound, _folded, total = pos_view
        if total:
            return SIDE_POSITIVE, self._tree.max_key(self._positive_root)
        if self._zero:
            return SIDE_ZERO, 0
        folding, bound, _folded, total = neg_view
        if total:
            return SIDE_NEGATIVE, (
                bound if folding else self._tree.min_key(self._negative_root)
            )
        return None

    def _select(self, target):
        neg_view = self._side_view(self._negative_root)
        pos_view = self._side_view(self._positive_root)
        neg_total = neg_view[3]
        pos_total = pos_view[3]
        total = neg_total + self._zero + pos_total
        if total == 0:
            return None
        if target <= 0:
            return self._first(neg_view, pos_view)
        if target >= total:
            return self._last(neg_view, pos_view)

        if target <= neg_total:
            folding, bound, folded_mass, _total = neg_view
            if folding and target > neg_total - folded_mass:
                return SIDE_NEGATIVE, bound
            return SIDE_NEGATIVE, self._tree.select_descending(
                self._negative_root, target
            )

        if target <= neg_total + self._zero:
            return SIDE_ZERO, 0

        target -= neg_total + self._zero
        folding, bound, folded_mass, _total = pos_view
        if folding and target <= folded_mass:
            return SIDE_POSITIVE, bound
        return SIDE_POSITIVE, self._tree.select_ascending(
            self._positive_root, target
        )

    def _selection(self, side, key):
        if side == SIDE_NEGATIVE:
            mass = self.mass(SIDE_NEGATIVE, key)
        elif side == SIDE_POSITIVE:
            mass = self.mass(SIDE_POSITIVE, key)
        else:
            mass = self._zero
        return Selection(side, key, self._representative(side, key), mass)

    @staticmethod
    def _as_rational(value):
        if isinstance(value, Fraction):
            return value
        return Fraction(int(value))

    def query(self, numerator, denominator):
        """Return the bucket at the given exact share ``numerator/denominator``.

        Shares are given as integers (or exact fractions).  The result is the
        first occupied bucket whose cumulative mass, in negative-zero-positive
        order, reaches the share.  A share of 0 selects the first occupied
        bucket and a share of 1 selects the last one.
        """
        numerator = self._as_rational(numerator)
        denominator = self._as_rational(denominator)
        if denominator <= 0:
            raise ValueError("the share denominator must be positive")
        share = numerator / denominator
        if share < 0 or share > 1:
            raise ValueError("the share must be between 0 and 1")
        total = self.total_mass()
        if total == 0:
            return None
        target = total * share
        selected = self._select(target)
        return self._selection(*selected)

    # Aliases used by callers with different vocabularies.
    def share(self, numerator, denominator):
        return self.query(numerator, denominator)

    def select(self, numerator, denominator):
        return self.query(numerator, denominator)

    def quantile(self, numerator, denominator=None):
        """Return the bucket at an exact share.

        ``quantile(Fraction(1, 2))`` and ``quantile(1, 2)`` are both accepted.
        """
        if denominator is None:
            if isinstance(numerator, Fraction):
                return self.query(numerator.numerator, numerator.denominator)
            if isinstance(numerator, float):
                fraction = to_fraction(numerator)
                return self.query(fraction.numerator, fraction.denominator)
            return self.query(numerator, 1)
        return self.query(numerator, denominator)

    def quantile_value(self, numerator, denominator=None):
        """Return only the representative value of the selected bucket."""
        result = self.quantile(numerator, denominator)
        return None if result is None else result.value


# Common aliases so the feature can be discovered under either name.
Window = InvestigationWindow
DDSketchWindow = InvestigationWindow
InvestigationArchive = WindowArchive


def open_window(path):
    """Open an existing investigation window archive."""
    return InvestigationWindow.open(path)


def create_window(path, **kwargs):
    """Create a new investigation window archive."""
    return InvestigationWindow.create(path, **kwargs)
