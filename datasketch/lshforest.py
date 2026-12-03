from collections import defaultdict
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Optional

import numpy as np

from datasketch.minhash import MinHash, _check_scheme_consistency

_RELEASE_STATUS_ACTIVE = "active"
_RELEASE_STATUS_REVOKED = "revoked"


def _hash_segment(segment: np.ndarray) -> bytes:
    """Encode a slice of MinHash hash values as the bucket/prefix key bytes.

    This is the same encoding used by :meth:`MinHashLSHForest._H`: the array
    is byte-swapped to big-endian so that lexicographic comparison of the
    encoded prefixes follows the numeric order of the hash values.
    """
    return bytes(segment.byteswap().data)


def _decode_prefix_values(prefix: bytes, dtype) -> tuple[int, ...]:
    """Best-effort decode of an encoded prefix back to its integer values."""
    try:
        value_dtype = np.dtype(dtype)
    except (TypeError, ValueError):
        return ()
    itemsize = value_dtype.itemsize
    if itemsize <= 0 or len(prefix) % itemsize != 0:
        return ()
    big_endian_dtype = value_dtype.newbyteorder(">")
    return tuple(int(value) for value in np.frombuffer(prefix, dtype=big_endian_dtype))


def _lower_bound_prefix(sorted_buckets: tuple[bytes, ...], prefix: bytes) -> int:
    """Return the first index whose full bucket key has the given prefix.

    Mirrors the Go-style binary search used by
    :meth:`MinHashLSHForest._binary_search` with the prefix comparison
    ``bucket[:len(prefix)] >= prefix``.
    """
    prefix_size = len(prefix)
    left, right = 0, len(sorted_buckets)
    while left < right:
        middle = int(left + (right - left) / 2)
        if sorted_buckets[middle][:prefix_size] >= prefix:
            right = middle
        else:
            left = middle + 1
    return left


@dataclass(frozen=True)
class BandMatch:
    """One band-level hit inside a published release.

    Attributes:
        band: Index of the prefix tree (band), from ``0`` to ``l - 1``.
        prefix_length: Number of hash values used as the matched prefix
            (the Forest descent depth ``r``, from ``1`` to ``k``).
        bucket: The original full-depth bucket key of the release, i.e. the
            bytes key stored in the release's band hash table at depth ``k``.
        prefix: The matched prefix bytes at ``prefix_length``.
        prefix_values: The integer hash values of the matched prefix, when
            the query signature uses a plain one-dimensional MinHash array.

    """

    band: int
    prefix_length: int
    bucket: bytes
    prefix: bytes
    prefix_values: tuple[int, ...] = ()

    @property
    def bucket_hex(self) -> str:
        return self.bucket.hex()


@dataclass(frozen=True)
class ReleaseMatch:
    """A candidate returned by a release-ticket query.

    Every field describes the candidate as registered in the exact
    :class:`Release` the ticket was issued for; later ``add``/``index``/
    ``publish_release`` rounds never change it.

    Attributes:
        key: The business key of the candidate.
        version: The published release (edition) in which the candidate was
            matched.
        generation: The real generation of the business key on that release's
            manifest (``1`` for the first registration, incremented by every
            approved replacement or revocation).
        seq: The registration order of the business key within the approved
            release; ties at the same prefix length are ordered by it.
        prefix_length: The longest matched prefix length (hash-value count).
        band: The band of a longest-prefix hit (the lowest band index when
            several bands tie).
        bucket: The original full-depth bucket key of the decisive hit.
        prefix: The matched prefix bytes of the decisive hit.
        prefix_values: The integer values of the decisive matched prefix.
        bands: All band-level best hits for this key, one per band.

    """

    key: Hashable
    version: int
    generation: int
    seq: int
    prefix_length: int
    band: int
    bucket: bytes
    prefix: bytes
    prefix_values: tuple[int, ...] = ()
    bands: tuple[BandMatch, ...] = ()

    @property
    def bucket_hex(self) -> str:
        return self.bucket.hex()


@dataclass(frozen=True)
class ManifestEntry:
    """One business-key row on a :class:`Release` manifest (发布单)."""

    key: Hashable
    generation: int
    seq: int
    status: str
    segments: Optional[tuple[bytes, ...]]

    @property
    def active(self) -> bool:
        return self.status == _RELEASE_STATUS_ACTIVE


class Release:
    """An immutable published catalog version.

    A release is cut by :meth:`MinHashLSHForest.publish_release` from the
    draft ledger at that moment. It owns its own band prefix indexes, built
    exactly once from the manifest snapshot, so tickets handed out for an
    older release keep querying the exact band prefixes and registered keys
    of that edition no matter how many later catalog rounds happen.
    """

    def __init__(
        self,
        version: int,
        scheme: Optional[str],
        l: int,
        k: int,
        hashranges: tuple[tuple[int, int], ...],
        entries: tuple[ManifestEntry, ...],
    ) -> None:
        self.version = version
        self.scheme = scheme
        self.l = l
        self.k = k
        self.hashranges = tuple(hashranges)
        # The manifest in approved registration order.
        self.entries = tuple(entries)
        self.manifest = self.entries
        self.band_buckets: tuple[dict[bytes, tuple[ManifestEntry, ...]], ...] = ()
        self.band_sorted: tuple[tuple[bytes, ...], ...] = ()
        self._build_indexes()

    def _build_indexes(self) -> None:
        buckets_per_band = []
        sorted_per_band = []
        for band in range(self.l):
            buckets = defaultdict(list)
            # Entries are iterated in manifest registration order, so the
            # member tuple of every bucket preserves that order for ties.
            for entry in self.entries:
                if entry.status == _RELEASE_STATUS_ACTIVE and entry.segments is not None:
                    buckets[entry.segments[band]].append(entry)
            frozen_buckets = {
                bucket_key: tuple(members) for bucket_key, members in buckets.items()
            }
            buckets_per_band.append(frozen_buckets)
            sorted_per_band.append(tuple(sorted(frozen_buckets)))
        self.band_buckets = tuple(buckets_per_band)
        self.band_sorted = tuple(sorted_per_band)

    def __repr__(self) -> str:
        return "Release(version=%d, keys=%d)" % (self.version, len(self.entries))


class ReleaseTicket:
    """A frozen query handle bound to one :class:`Release` (旧版票).

    Create tickets with :meth:`MinHashLSHForest.release_ticket` or keep the
    ticket returned by :meth:`MinHashLSHForest.publish_release`. Querying a
    ticket only ever reads the release it was issued for.
    """

    def __init__(self, release: Release) -> None:
        self._release = release

    @property
    def version(self) -> int:
        return self._release.version

    @property
    def release(self) -> Release:
        return self._release

    @property
    def manifest(self) -> tuple[ManifestEntry, ...]:
        return self._release.manifest

    def _iter_depth(self, minhash: MinHash, depth: int):
        """Yield ``(ManifestEntry, band, BandMatch)`` for all hits at r."""
        release = self._release
        prefixes = [
            _hash_segment(minhash.hashvalues[start:start + depth])
            for start, _end in release.hashranges
        ]
        decode_dtype = minhash.hashvalues.dtype
        for band, prefix in enumerate(prefixes):
            sorted_buckets = release.band_sorted[band]
            bucket_map = release.band_buckets[band]
            index = _lower_bound_prefix(sorted_buckets, prefix)
            prefix_size = len(prefix)
            prefix_values = _decode_prefix_values(prefix, decode_dtype)
            while (
                index < len(sorted_buckets)
                and sorted_buckets[index][:prefix_size] == prefix
            ):
                full_bucket = sorted_buckets[index]
                band_match = BandMatch(
                    band=band,
                    prefix_length=depth,
                    bucket=full_bucket,
                    prefix=prefix,
                    prefix_values=prefix_values,
                )
                for entry in bucket_map[full_bucket]:
                    yield entry, band, band_match
                index += 1

    def reachable_keys(self, minhash: MinHash, prefix_length: int) -> set[Hashable]:
        """Return the set of business keys reachable at one prefix depth."""
        return {
            entry.key
            for entry, _band, _match in self._iter_depth(minhash, prefix_length)
        }

    def query(self, minhash: MinHash, k: int = 10) -> list[ReleaseMatch]:
        """Query the ticket's frozen release with the LSH Forest descent.

        The prefix length descends from the maximum depth ``k`` (the
        forest's per-band depth) to ``1``, exactly like
        :meth:`MinHashLSHForest.query`, but every candidate is reported with
        its release version, the manifest generation, the longest matched
        prefix length and the original bucket that was hit. Candidates are
        ranked by longest matched prefix first and by the approved release's
        registration order for ties.

        Args:
            minhash: The query MinHash; its permutation scheme must match the
                scheme of the release (otherwise ``ValueError`` is raised).
            k: Maximum number of candidates to return (must be positive).

        Returns:
            list[ReleaseMatch]: At most ``k`` candidates, deterministically
            ordered as described above.

        """
        release = self._release
        if k <= 0:
            raise ValueError("k must be positive")
        if len(minhash) < release.k * release.l:
            raise ValueError("The num_perm of MinHash out of range")
        _check_scheme_consistency(release.scheme, minhash)

        candidates: dict[Hashable, "_CandidateAccumulator"] = {}
        depth = release.k
        while depth > 0:
            for entry, band, band_match in self._iter_depth(minhash, depth):
                accumulator = candidates.get(entry.key)
                if accumulator is None:
                    candidates[entry.key] = _CandidateAccumulator(entry, {band: band_match})
                else:
                    previous = accumulator.band_matches.get(band)
                    if previous is None or depth > previous.prefix_length:
                        accumulator.band_matches[band] = band_match
            # Deeper tiers have already been collected; once we hold k distinct
            # keys, no shallower match can enter the top-k by the ranking
            # rule below.
            if len(candidates) >= k:
                break
            depth -= 1

        matches = []
        for accumulator in candidates.values():
            band_matches = tuple(
                sorted(accumulator.band_matches.values(), key=lambda match: match.band)
            )
            best_length = max(match.prefix_length for match in band_matches)
            decisive = min(
                (match for match in band_matches if match.prefix_length == best_length),
                key=lambda match: match.band,
            )
            entry = accumulator.entry
            matches.append(
                ReleaseMatch(
                    key=entry.key,
                    version=release.version,
                    generation=entry.generation,
                    seq=entry.seq,
                    prefix_length=best_length,
                    band=decisive.band,
                    bucket=decisive.bucket,
                    prefix=decisive.prefix,
                    prefix_values=decisive.prefix_values,
                    bands=band_matches,
                )
            )
        matches.sort(key=lambda match: (-match.prefix_length, match.seq))
        return matches[:k]

    def query_keys(self, minhash: MinHash, k: int = 10) -> list[Hashable]:
        """Like :meth:`query` but returns only the ordered business keys."""
        return [match.key for match in self.query(minhash, k)]

    def __call__(self, minhash: MinHash, k: int = 10) -> list[ReleaseMatch]:
        return self.query(minhash, k)

    def __repr__(self) -> str:
        return "ReleaseTicket(version=%d)" % self._release.version


@dataclass
class _CandidateAccumulator:
    entry: ManifestEntry
    band_matches: dict[int, BandMatch]


@dataclass
class _LedgerEntry:
    key: Hashable
    generation: int
    seq: int
    status: str
    segments: Optional[tuple[bytes, ...]]


class ReleaseCatalog:
    """Draft ledger plus the immutable release history of one forest."""

    def __init__(self, l: int, k: int, hashranges: tuple[tuple[int, int], ...]) -> None:
        self.l = l
        self.k = k
        self.hashranges = tuple(hashranges)
        # Current unpublished draft, keyed by business key. Dict insertion
        # order is the business-key registration order; replacing or
        # revoking an existing key keeps its position.
        self._draft: dict[Hashable, _LedgerEntry] = {}
        self._registration_seq = 0
        self._releases: list[Release] = []
        self._tickets: dict[int, ReleaseTicket] = {}

    def has_key(self, key: Hashable) -> bool:
        return key in self._draft

    def stage_add(self, key: Hashable, segments) -> None:
        if key in self._draft:
            raise ValueError(
                "The given key has already been registered; use replace_key or revoke_key"
            )
        self._registration_seq += 1
        self._draft[key] = _LedgerEntry(
            key=key,
            generation=1,
            seq=self._registration_seq,
            status=_RELEASE_STATUS_ACTIVE,
            segments=tuple(segments),
        )

    def stage_replace(self, key: Hashable, segments) -> _LedgerEntry:
        try:
            current = self._draft[key]
        except KeyError:
            raise KeyError(
                f"The provided key does not exist in the release catalog: {key!r}"
            ) from None
        updated = _LedgerEntry(
            key=key,
            generation=current.generation + 1,
            seq=current.seq,
            status=_RELEASE_STATUS_ACTIVE,
            segments=tuple(segments),
        )
        self._draft[key] = updated
        return updated

    def stage_revoke(self, key: Hashable) -> _LedgerEntry:
        try:
            current = self._draft[key]
        except KeyError:
            raise KeyError(
                f"The provided key does not exist in the release catalog: {key!r}"
            ) from None
        updated = _LedgerEntry(
            key=key,
            generation=current.generation + 1,
            seq=current.seq,
            status=_RELEASE_STATUS_REVOKED,
            segments=None,
        )
        self._draft[key] = updated
        return updated

    def publish(self, scheme: Optional[str]) -> ReleaseTicket:
        version = len(self._releases) + 1
        entries = tuple(
            ManifestEntry(
                key=ledger.key,
                generation=ledger.generation,
                seq=ledger.seq,
                status=ledger.status,
                segments=ledger.segments,
            )
            for ledger in self._draft.values()
        )
        release = Release(
            version=version,
            scheme=scheme,
            l=self.l,
            k=self.k,
            hashranges=self.hashranges,
            entries=entries,
        )
        self._releases.append(release)
        ticket = ReleaseTicket(release)
        # Keep the ticket so repeated ticket(version) calls reuse the exact
        # same frozen handle and its index instead of rebuilding anything.
        self._tickets[version] = ticket
        return ticket

    def ticket(self, version: Optional[int] = None) -> ReleaseTicket:
        if version is None:
            if not self._releases:
                raise RuntimeError(
                    "No release has been published yet; call publish_release() first"
                )
            return self._tickets[self._releases[-1].version]
        try:
            return self._tickets[version]
        except KeyError:
            available = [release.version for release in self._releases]
            raise KeyError(
                f"No release ticket for version {version!r}; published versions: {available}"
            ) from None

    def manifest(self, version: Optional[int] = None) -> tuple[ManifestEntry, ...]:
        return self.ticket(version).manifest

    @property
    def versions(self) -> list[int]:
        return [release.version for release in self._releases]


class MinHashLSHForest:
    """The LSH Forest for MinHash. It supports top-k query in Jaccard
    similarity.
    Instead of using prefix trees as described in the original LSH Forest
    paper by Bawa et al. (WWW 2005),
    I use a sorted array to store the hash values in every
    hash table.

    Args:
        num_perm (int): The number of permutation functions used
            by the MinHash to be indexed. For weighted MinHash, this
            is the sample size (`sample_size`).
        l (int): The number of prefix trees as described in the
            paper.

    Note:
        The MinHash LSH Forest also works with weighted Jaccard similarity
        and weighted MinHash without modification.

    """

    def __init__(self, num_perm: int = 128, l: int = 8) -> None:
        if l <= 0 or num_perm <= 0:
            raise ValueError("num_perm and l must be positive")
        if l > num_perm:
            raise ValueError("l cannot be greater than num_perm")
        # Number of prefix trees
        self.l = l
        # Maximum depth of the prefix tree
        self.k = int(num_perm / l)
        self.hashtables = [defaultdict(list) for _ in range(self.l)]
        self.hashranges = [(i * self.k, (i + 1) * self.k)
                           for i in range(self.l)]
        self.keys = dict()
        # This is the sorted array implementation for the prefix trees
        self.sorted_hashtables = [[] for _ in range(self.l)]
        # The permutation scheme of the indexed MinHash, learned on first add.
        self._minhash_scheme = None
        # Release-point catalog: draft ledger plus immutable published
        # releases and the tickets handed out for them. The legacy
        # add/index/query path above stays unchanged and remains the live
        # (draft-inclusive) entry; the release-ticket entries below read
        # only frozen published snapshots.
        self._release_catalog = ReleaseCatalog(
            l=self.l, k=self.k, hashranges=self.hashranges
        )

    def add(self, key: Hashable, minhash: MinHash) -> None:
        """Add a unique key, together
        with a MinHash (or weighted MinHash) of the set referenced by the key.

        Note:
            The key won't be searchbale until the
            :meth:`index` method is called.

        Args:
            key (Hashable): The unique identifier of the set.
            minhash (MinHash): The MinHash of the set.

        """
        catalog = getattr(self, "_release_catalog", None)
        if catalog is not None and catalog.has_key(key):
            raise ValueError(
                "The given key has already been registered; use replace_key to "
                "submit an approved new generation or revoke_key to withdraw it"
            )
        if len(minhash) < self.k * self.l:
            raise ValueError("The num_perm of MinHash out of range")
        self._minhash_scheme = _check_scheme_consistency(
            getattr(self, "_minhash_scheme", None), minhash)
        if key in self.keys:
            raise ValueError("The given key has already been added")
        self.keys[key] = [self._H(minhash.hashvalues[start:end])
                          for start, end in self.hashranges]
        for H, hashtable in zip(self.keys[key], self.hashtables):
            hashtable[H].append(key)
        # Stage the same registration into the release draft ledger so a
        # later publish_release() cuts a manifest with this key.
        self._release_catalog.stage_add(key, self.keys[key])

    def index(self) -> None:
        """Index all the keys added so far and make them searchable."""
        for i, hashtable in enumerate(self.hashtables):
            self.sorted_hashtables[i] = [H for H in hashtable]
            self.sorted_hashtables[i].sort()

    def _query(self, minhash, r, b):
        if r > self.k or r <= 0 or b > self.l or b <= 0:
            raise ValueError("parameter outside range")
        # Generate prefixes of concatenated hash values
        hps = [self._H(minhash.hashvalues[start: start + r])
               for start, _ in self.hashranges]
        # Set the prefix length for look-ups in the sorted hash values list
        prefix_size = len(hps[0])
        for ht, hp, hashtable in zip(self.sorted_hashtables, hps, self.hashtables):
            i = self._binary_search(
                len(ht), lambda x, ht=ht, hp=hp: ht[x][:prefix_size] >= hp)
            if i < len(ht) and ht[i][:prefix_size] == hp:
                j = i
                while j < len(ht) and ht[j][:prefix_size] == hp:
                    for key in hashtable[ht[j]]:
                        yield key
                    j += 1

    def query(self, minhash: MinHash, k: int) -> list[Hashable]:
        """Return the approximate top-k keys that have the
        (approximately) highest Jaccard similarities to the query set.

        Args:
            minhash (MinHash): The MinHash of the query set.
            k (int): The maximum number of keys to return.

        Returns:
            list[Hashable]: list of at most k keys.

        Note:
            Tip for improving accuracy:
            you can use a multiple of `k` (e.g., `2*k`) in the argument,
            compute the exact (or approximate using MinHash) Jaccard
            similarities of the sets referenced by the returned keys,
            from which you then take the final top-k. This is often called
            "post-processing". Because the total number of similarity
            computations is still bounded by a constant multiple of `k`, the
            performance won't degrade too much -- however you do have to keep
            the original sets (or MinHashes) around some where so that you
            can make references to them.

        """
        if k <= 0:
            raise ValueError("k must be positive")
        if len(minhash) < self.k * self.l:
            raise ValueError("The num_perm of MinHash out of range")
        _check_scheme_consistency(getattr(self, "_minhash_scheme", None), minhash)
        results = set()
        r = self.k
        while r > 0:
            for key in self._query(minhash, r, self.l):
                results.add(key)
                if len(results) >= k:
                    return list(results)
            r -= 1
        return list(results)

    # ------------------------------------------------------------------
    # Release-point queries (published editions and frozen tickets)
    # ------------------------------------------------------------------

    def publish_release(self) -> ReleaseTicket:
        """Publish the current draft as a new immutable release.

        The release records the actual band prefixes and the real keys
        registered at this point on a numbered manifest, together with each
        business key's generation and its registration order. The returned
        :class:`ReleaseTicket` is bound to this edition: later ``add``,
        ``index``, ``replace_key`` or ``revoke_key`` calls and later
        :meth:`publish_release` rounds never change what the ticket queries.

        Returns:
            ReleaseTicket: A ticket for the newly published version.

        """
        return self._release_catalog.publish(self._minhash_scheme)

    publish = publish_release

    def release_ticket(self, version: Optional[int] = None) -> ReleaseTicket:
        """Return a frozen ticket for a published release.

        Args:
            version (Optional[int]): The release version to ticket. If
                ``None`` (the default), the latest published release is used,
                so new queries default to the newest published edition.

        Returns:
            ReleaseTicket: The cached ticket for the requested version; the
            same ticket object is reused on every call.

        Raises:
            RuntimeError: If no release has been published yet.
            KeyError: If no release exists for the requested version.

        """
        return self._release_catalog.ticket(version)

    ticket = release_ticket

    def query_release(
        self,
        minhash: MinHash,
        k: int = 10,
        version: Optional[int] = None,
    ) -> list[ReleaseMatch]:
        """Query a published release through a release-point-preserving entry.

        This is the new query entry: it queries the frozen band prefixes and
        registered keys of one published edition instead of the live bucket
        lists, so draft keys added after the release can never leak into the
        result. Defaults to the latest published release.

        Args:
            minhash (MinHash): The query MinHash; its scheme must match the
                scheme of the release.
            k (int): Maximum number of candidates to return.
            version (Optional[int]): Published version to query; ``None`` uses
                the latest release.

        Returns:
            list[ReleaseMatch]: Candidates with their actual release version,
            manifest generation, longest matched prefix length and the
            original bucket hit. Ordered by longest prefix then registration
            order within the approved release.

        """
        return self.release_ticket(version).query(minhash, k)

    def query_release_keys(
        self,
        minhash: MinHash,
        k: int = 10,
        version: Optional[int] = None,
    ) -> list[Hashable]:
        """Like :meth:`query_release` but returns only the ordered keys."""
        return self.release_ticket(version).query_keys(minhash, k)

    def release_manifest(
        self, version: Optional[int] = None
    ) -> tuple[ManifestEntry, ...]:
        """Return the release manifest (发布单) of a published version.

        The manifest rows carry the real generation and status of every
        business key as of that edition, including revoked tombstones and
        replaced values. Defaults to the latest release.
        """
        return self._release_catalog.manifest(version)

    @property
    def release_versions(self) -> list[int]:
        """The monotonic version numbers of all published releases."""
        return self._release_catalog.versions

    def replace_key(
        self,
        key: Hashable,
        minhash: MinHash,
        approved: bool = False,
    ) -> "MinHashLSHForest":
        """Stage an approved new signature generation for an existing key.

        The ordinary :meth:`add` entry keeps rejecting duplicate keys; value
        changes of the same business key go through this approved replacement
        path. The new generation lands in the draft ledger and becomes
        visible to release tickets only after the next
        :meth:`publish_release`. Old tickets keep querying the previous
        generation.

        Args:
            key (Hashable): The business key whose signature is replaced.
            minhash (MinHash): The new MinHash signature.
            approved (bool): Must be ``True`` to acknowledge the approved
                replacement; otherwise ``ValueError`` is raised.

        Returns:
            MinHashLSHForest: The forest, for call chaining.

        """
        if not approved:
            raise ValueError(
                "Replacing the signature of an already registered key is an "
                "approved catalog change; call replace_key(key, minhash, "
                "approved=True) once the replacement has been approved"
            )
        if len(minhash) < self.k * self.l:
            raise ValueError("The num_perm of MinHash out of range")
        self._minhash_scheme = _check_scheme_consistency(
            getattr(self, "_minhash_scheme", None), minhash
        )
        new_segments = tuple(
            self._H(minhash.hashvalues[start:end])
            for start, end in self.hashranges
        )
        self._remove_key_from_buckets(key)
        self.keys[key] = list(new_segments)
        for segment, hashtable in zip(new_segments, self.hashtables):
            hashtable[segment].append(key)
        self._release_catalog.stage_replace(key, new_segments)
        return self

    def revoke_key(
        self,
        key: Hashable,
        approved: bool = False,
    ) -> "MinHashLSHForest":
        """Stage an approved revocation of a registered business key.

        The key is removed from the live bucket tables and recorded as a
        revoked generation on the next release manifest. Tickets for earlier
        releases still return the key exactly as it was published.

        Args:
            key (Hashable): The business key to revoke.
            approved (bool): Must be ``True`` to acknowledge the approved
                revocation; otherwise ``ValueError`` is raised.

        Returns:
            MinHashLSHForest: The forest, for call chaining.

        """
        if not approved:
            raise ValueError(
                "Revoking a registered key is an approved catalog change; "
                "call revoke_key(key, approved=True) once the revocation has "
                "been approved"
            )
        self._remove_key_from_buckets(key)
        self.keys.pop(key, None)
        self._release_catalog.stage_revoke(key)
        return self

    def _remove_key_from_buckets(self, key: Hashable) -> None:
        old_segments = self.keys.get(key)
        if old_segments is None:
            return
        for segment, hashtable in zip(old_segments, self.hashtables):
            members = hashtable.get(segment)
            if members is not None and key in members:
                members.remove(key)
                if not members:
                    del hashtable[segment]

    def get_minhash_hashvalues(self, key: Hashable) -> np.ndarray:
        """Returns the hashvalues from the MinHash object that corresponds to the given key in the LSHForest,
        if it exists. This is useful for when we want to reconstruct the original MinHash
        object to manually check the Jaccard Similarity for the top-k results from a query.

        Args:
            key (Hashable): The key whose MinHash hashvalues we want to retrieve.

        Returns:
            hashvalues: The hashvalues for the MinHash object corresponding to the given key.

        """
        byteslist = self.keys.get(key, None)
        if byteslist is None:
            raise KeyError(
                f"The provided key does not exist in the LSHForest: {key}")
        # Each stored segment packs self.k hash values; derive the value byte
        # width from the segment size (4 for the "affine32" MinHash scheme,
        # 8 for "affine64" and "legacy"). Validate before trusting it, so
        # corrupted or truncated storage raises instead of being silently
        # reinterpreted with the wrong width.
        segment_size = len(byteslist[0])
        bytes_per_value, remainder = divmod(segment_size, self.k)
        if remainder != 0 or bytes_per_value not in (4, 8):
            raise ValueError(
                "Stored hash segment of %d bytes is not %d values of a "
                "supported width (4 or 8 bytes)" % (segment_size, self.k)
            )
        if any(len(item) != segment_size for item in byteslist):
            raise ValueError("Stored hash segments have inconsistent sizes")
        dtype = np.uint32 if bytes_per_value == 4 else np.uint64
        values_per_segment = segment_size // np.dtype(dtype).itemsize
        hashvalues = np.empty(
            len(byteslist) * values_per_segment, dtype=dtype)
        for index, item in enumerate(byteslist):
            # unswap the bytes, as their representation is flipped during storage
            hv_segment = np.frombuffer(item, dtype=dtype).byteswap()
            curr_index = index * values_per_segment
            hashvalues[curr_index: curr_index +
                       values_per_segment] = hv_segment
        return hashvalues

    def _binary_search(self, n, func):
        """https://golang.org/src/sort/search.go?s=2247:2287#L49."""
        i, j = 0, n
        while i < j:
            h = int(i + (j - i) / 2)
            if not func(h):
                i = h + 1
            else:
                j = h
        return i

    def is_empty(self) -> bool:
        """Check whether there is any searchable keys in the index.
        Note that keys won't be searchable until `index` is called.

        Returns:
            bool: True if there is no searchable key in the index.

        """
        return any(len(t) == 0 for t in self.sorted_hashtables)

    def _H(self, hs):
        return bytes(hs.byteswap().data)

    def __contains__(self, key: Hashable) -> bool:
        """Returns:
        bool: True only if the key has been added to the index.

        """
        return key in self.keys
