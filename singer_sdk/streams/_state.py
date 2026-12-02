"""Stream state management."""

from __future__ import annotations

__lazy_modules__ = {
    "datetime",
    "logging",
    "singer_sdk.helpers",
    "singer_sdk.helpers._coverage",
    "singer_sdk.helpers._state",
    "singer_sdk.singerlib.catalog",
}

import functools
import logging
import typing as t

from singer_sdk.helpers._coverage import (
    PartitionCoverage,
    ResidualScanRange,
    SCAN_RANGES_MARKER,
    compare_values,
    read_partition_coverage,
)
from singer_sdk.helpers._state import (
    PROGRESS_MARKERS,
    finalize_state_progress_markers,
    get_starting_replication_value,
    get_state_partitions_list,
    get_writeable_state_dict,
    increment_state,
    write_replication_key_signpost,
    write_starting_replication_value,
)
from singer_sdk.singerlib.catalog import REPLICATION_FULL_TABLE

if t.TYPE_CHECKING:
    import datetime

    from singer_sdk.helpers import types


class StreamStateManager:
    """Manages state for a single stream including partitions and replication keys.

    This class encapsulates all state management logic for a stream, including:
    - Partition-level state handling
    - Replication key tracking
    - Progress markers
    - State finalization

    This separation allows state logic to be tested independently of streaming logic.
    """

    def __init__(
        self,
        *,
        stream_name: str,
        tap_state: types.TapState,
        is_sorted: bool = False,
        check_sorted: bool = True,
        tap_name: str | None = None,
        state_partitioning_keys: t.Sequence[str] | None = None,
    ) -> None:
        """Initialize the StreamStateManager.

        Args:
            tap_name: Name of the tap.
            stream_name: Name of the stream.
            tap_state: Shared tap-level state dictionary.
            state_partitioning_keys: Keys used for state partitioning.
            is_sorted: Whether the stream is expected to be sorted.
            check_sorted: Whether to check for sort violations.
        """
        self.tap_name = tap_name
        self.stream_name = stream_name
        self.tap_state = tap_state
        self.state_partitioning_keys = state_partitioning_keys
        self.is_flushed = True
        self._is_sorted = is_sorted
        self._check_sorted = check_sorted
        self._logger = logging.getLogger(tap_name).getChild(stream_name)
        self._coverage_plan_cache: dict[str, PartitionCoverage | None] = {}
        self._scan_ranges_cache: dict[str, tuple[ResidualScanRange, ...]] = {}

    @property
    def stream_state(self) -> dict:
        """Writable state dict for this stream.

        A blank state entry will be created if one doesn't already exist.
        """
        return get_writeable_state_dict(self.tap_state, self.stream_name)

    def get_context_state(self, context: types.Context | None) -> dict:
        """Return a writable state dict for the given context.

        Gives a partitioned context state if applicable; else returns stream state.
        A blank state will be created if none exists.

        Partition level may be overridden by state_partitioning_keys if set.

        When a partition has a coverage takeover plan and an unfinished local scan
        range, that range is carried into the state so callers can limit their read.

        Args:
            context: Stream partition or context dictionary.

        Returns:
            A partitioned context state if applicable; else returns stream state.
            A blank state will be created if none exists.
        """
        if state_partition_context := self.get_state_partition_context(context):
            state = get_writeable_state_dict(
                self.tap_state,
                self.stream_name,
                state_partition_context=state_partition_context,
            )
            self._attach_coverage_plan(state, state_partition_context)
            return state
        return self.stream_state

    def _attach_coverage_plan(
        self,
        state: dict,
        context: types.Context,
    ) -> PartitionCoverage | None:
        """Expose a partition's residual ranges to the sync loop."""
        stream_state = self.tap_state.get("bookmarks", {}).get(self.stream_name)
        if not stream_state:
            return None
        coverage = self.coverage_plan(context)
        if coverage is None:
            return None
        if coverage.residual_ranges:
            state[SCAN_RANGES_MARKER] = [
                rng.to_dict() for rng in coverage.residual_ranges
            ]
        return coverage

    @t.overload
    def get_state_partition_context(self, context: None) -> None: ...

    @t.overload
    def get_state_partition_context(self, context: types.Context) -> types.Context: ...

    def get_state_partition_context(
        self,
        context: types.Context | None,
    ) -> types.Context | None:
        """Override state handling if state_partitioning_keys is specified.

        Args:
            context: Stream partition or context dictionary.

        Returns:
            Filtered context based on state_partitioning_keys, or None.
        """
        if context is None:
            return None

        if self.state_partitioning_keys is None:
            return context

        return {k: v for k, v in context.items() if k in self.state_partitioning_keys}

    def write_starting_replication_value(
        self,
        context: types.Context | None,
        replication_method: str,
        replication_key: str | None,
        config: dict,
        compare_start_date_fn: t.Callable[[str, str], str] | None = None,
    ) -> None:
        """Write the starting replication value, if available.

        Args:
            context: Stream partition or context dictionary.
            replication_method: The replication method for the stream.
            replication_key: The replication key for the stream.
            config: Stream configuration containing start_date if applicable.
            compare_start_date_fn: Optional function to compare bookmark value
                with start_date and return the most recent.
        """
        if replication_method == REPLICATION_FULL_TABLE:
            self._logger.debug(
                "Stream '%s' is not configured for incremental replication. "
                "Not writing starting replication value.",
                self.stream_name,
            )
            return

        value = None
        rk_value = None
        state = self.get_context_state(context)

        if replication_key:
            # Don't set value if it's falsey or the replication key changed
            rk_value = state.get("replication_key_value")
            if rk_value and replication_key == state.get("replication_key"):
                value = rk_value

            # Use start_date if it is more recent than the replication_key state
            if start_date_value := config.get("start_date"):
                if not value:
                    value = start_date_value
                elif compare_start_date_fn and value:
                    value = compare_start_date_fn(value, start_date_value)

        # A residual range below the bookmark still needs a local re-read.  The
        # source has to be queried from the earliest such range; the per-record
        # filter then discards the values that were already complete.
        if scan_start := self._earliest_scan_start(context):
            if value is None or compare_values(scan_start, value) < 0:
                value = scan_start
                self._logger.info(
                    "Coverage handoff for '%s' resumes the source at %s to refill "
                    "a local range below bookmark %s",
                    self.stream_name,
                    scan_start,
                    rk_value,
                )

        if replication_key:
            if value:
                self._logger.info(
                    "Starting incremental sync of '%s' with bookmark value: %s",
                    self.stream_name,
                    value,
                )

        write_starting_replication_value(state, value)

    def _earliest_scan_start(
        self,
        context: types.Context | None,
    ) -> t.Any | None:  # noqa: ANN401
        starts = [
            rng.start
            for rng in self.scan_ranges(context)
            if rng.start is not None
        ]
        if not starts:
            return None
        return min(starts, key=functools.cmp_to_key(compare_values))

    def write_replication_key_signpost(
        self,
        value: datetime.datetime | str | float | None,
        *,
        context: types.Context | None = None,
    ) -> None:
        """Write the signpost value, if available.

        Args:
            context: Stream partition or context dictionary.
            value: The signpost value to write.
        """
        if not value:
            return

        state = self.get_context_state(context)
        write_replication_key_signpost(state, value)

    def increment_state(
        self,
        latest_record: types.Record,
        *,
        context: types.Context | None = None,
        replication_key: str,
    ) -> None:
        """Update state of stream or partition with data from the provided record.

        Raises `InvalidStreamSortException` if `is_sorted=True` and unsorted data
        is detected.

        Args:
            latest_record: The latest record to update state with.
            context: Stream partition or context dictionary.
            replication_key: The replication key field name.
        """
        # This also creates a state entry if one does not yet exist:
        state_dict = self.get_context_state(context)

        # Treat as sorted only when the stream is sorted and there is no custom
        # state partitioning configured (in which case the stream is not resumable)
        treat_as_sorted = self._is_sorted and self.state_partitioning_keys is None

        # Advance state bookmark values
        increment_state(
            state_dict,
            replication_key=replication_key,
            latest_record=latest_record,
            is_sorted=treat_as_sorted,
            check_sorted=self._check_sorted,
        )

    def finalize_state(self, state: dict | None = None) -> None:
        """Reset progress markers and mark state as needing flush.

        Args:
            state: State object to promote progress markers with.
        """
        finalize_state_progress_markers(state)  # type: ignore[arg-type]  # ty:ignore[invalid-argument-type]
        self.is_flushed = False

    def finalize_progress_markers(
        self,
        state: dict | None = None,
        partitions: list[dict] | None = None,
    ) -> None:
        """Reset progress markers and mark state for emission.

        Args:
            state: State object to promote progress markers with.
            partitions: List of partition contexts to finalize if state is None.
        """
        if state is None or state == {}:
            partition_list = partitions or [{}]
            for partition_context in partition_list:
                state = self.get_context_state(partition_context or None)
                self.finalize_state(state)
        else:
            self.finalize_state(state)

    def get_state_partitions(self) -> list[dict] | None:
        """Return a list of partitions defined in the state, or None if not defined.

        Returns:
            List of partition state dictionaries, or None.
        """
        return get_state_partitions_list(self.tap_state, self.stream_name)

    def get_starting_replication_value(
        self,
        context: types.Context | None,
        replication_method: str,
    ) -> t.Any | None:  # noqa: ANN401
        """Get starting replication key value from state.

        Will return the value of the stream's replication key when state exists.
        If no prior state exists, will return None.

        Args:
            context: Stream partition or context dictionary.
            replication_method: The replication method for the stream.

        Returns:
            Starting replication value.
        """
        if replication_method == REPLICATION_FULL_TABLE:
            return None

        state = self.get_context_state(context)
        return get_starting_replication_value(state)

    def is_state_non_resumable(self, context: types.Context | None = None) -> bool:
        """Check if state is non-resumable.

        This is determined by checking for a "progress marker" tag in the state
        artifact, or for unconsumed residual scan ranges from a coverage handoff.

        Args:
            context: Stream partition or context dictionary.

        Returns:
            True when state is non-resumable.
        """
        state = self.get_context_state(context)
        return PROGRESS_MARKERS in state or SCAN_RANGES_MARKER in state

    def scan_ranges(
        self,
        context: types.Context | None = None,
    ) -> tuple[ResidualScanRange, ...]:
        """Return the local residual ranges stored for a context, if any.

        Args:
            context: Stream partition or context dictionary.

        Returns:
            Residual ranges that still require a scan.
        """
        state = self.get_context_state(context)
        return tuple(
            ResidualScanRange.from_dict(rng)
            for rng in state.get(SCAN_RANGES_MARKER, [])
        )

    def cached_scan_ranges(
        self,
        context: types.Context | None = None,
    ) -> tuple[ResidualScanRange, ...]:
        """Return residual ranges, memoized per context for the hot read path.

        Args:
            context: Stream partition or context dictionary.

        Returns:
            Residual ranges that still require a scan.
        """
        from singer_sdk.helpers._coverage import context_key  # noqa: PLC0415

        key = context_key(self.get_state_partition_context(context) or {})
        if key not in self._scan_ranges_cache:
            self._scan_ranges_cache[key] = self.scan_ranges(context)
        return self._scan_ranges_cache[key]

    def invalidate_coverage_cache(self) -> None:
        """Clear memoized plans and ranges after state is mutated."""
        self._coverage_plan_cache.clear()
        self._scan_ranges_cache.clear()

    def clear_scan_ranges(self, context: types.Context | None = None) -> None:
        """Mark a partition's residual work as consumed.

        Args:
            context: Stream partition or context dictionary.
        """
        state = self.get_context_state(context)
        state.pop(SCAN_RANGES_MARKER, None)
        self.invalidate_coverage_cache()

        from singer_sdk.helpers._coverage import (  # noqa: PLC0415
            update_partition_coverage,
        )

        stream_state = self.tap_state.get("bookmarks", {}).get(self.stream_name)
        if not stream_state or context is None:
            return
        update_partition_coverage(
            stream_state,
            self.get_state_partition_context(context) or {},
            residual_ranges=(),
        )

    def residual_state(self, context: types.Context | None = None) -> dict | None:
        """Return writable state for a context's residual range metadata."""
        if context is None:
            return None
        return get_writeable_state_dict(
            self.tap_state,
            self.stream_name,
            state_partition_context=self.get_state_partition_context(context),
        )

    def remember_residual_key(
        self,
        context: types.Context,
        *,
        replication_key_value: t.Any,  # noqa: ANN401
        key: t.Any,  # noqa: ANN401
    ) -> None:
        """Record a proven key at a shared boundary value.

        Args:
            context: Stream partition or context dictionary.
            replication_key_value: The shared boundary value.
            key: The original primary key value that landed.
        """
        from singer_sdk.helpers._coverage import record_runtime_key  # noqa: PLC0415

        stream_state = self.tap_state.setdefault("bookmarks", {}).setdefault(
            self.stream_name,
            {},
        )
        record_runtime_key(
            stream_state,
            self.get_state_partition_context(context) or {},
            replication_key_value=replication_key_value,
            key=key,
        )
        self.invalidate_coverage_cache()

    def coverage_plan(self, context: types.Context | None) -> PartitionCoverage | None:
        """Return a partition's coverage takeover plan, if one exists."""
        if context is None:
            return None
        from singer_sdk.helpers._coverage import context_key  # noqa: PLC0415

        partition_context = self.get_state_partition_context(context) or {}
        key = context_key(partition_context)
        if key not in self._coverage_plan_cache:
            stream_state = self.tap_state.get("bookmarks", {}).get(self.stream_name)
            self._coverage_plan_cache[key] = (
                None
                if not stream_state
                else read_partition_coverage(stream_state, partition_context)
            )
        return self._coverage_plan_cache[key]

    def persist_partition_state(self) -> None:
        """Sync scanned partition bookmarks into their stored coverage plans.

        A partition that started from a takeover plan writes its ordinary bookmark
        in ``partitions`` as records arrive.  The stored plan is refreshed here so
        reports and future reads share one source of truth without storing a
        bookmark for every update inside an interval.
        """
        from singer_sdk.helpers._coverage import (  # noqa: PLC0415
            update_partition_coverage,
        )

        stream_state = self.tap_state.get("bookmarks", {}).get(self.stream_name)
        if not stream_state:
            return
        for context in self._planned_partition_contexts(stream_state):
            coverage = read_partition_coverage(stream_state, context)
            entry = get_writeable_state_dict(
                self.tap_state,
                self.stream_name,
                state_partition_context=context,
            )
            bookmark = entry.get("replication_key_value")
            if coverage is None or bookmark is None:
                continue
            update_partition_coverage(
                stream_state,
                context,
                replication_key_value=bookmark,
            )
        self.invalidate_coverage_cache()

    def _planned_partition_contexts(
        self,
        stream_state: types.TapState | dict,
    ) -> tuple[types.Context, ...]:
        """Return contexts that have a stored coverage plan."""
        from singer_sdk.helpers._coverage import (  # noqa: PLC0415
            COVERAGE_PARTITIONS_KEY,
            CONTEXT_KEY,
        )

        section = stream_state.get("coverage") or {}
        return tuple(
            dict(entry[CONTEXT_KEY])
            for entry in (section.get(COVERAGE_PARTITIONS_KEY) or {}).values()
            if isinstance(entry, dict) and CONTEXT_KEY in entry
        )

    def log_sort_error(
        self,
        *,
        ex: Exception,
        current_context: types.Context | None,
        record_count: int,
        partition_record_count: int,
    ) -> None:
        """Log a sort error with detailed context information.

        Args:
            ex: The exception that was raised.
            current_context: Stream partition or context dictionary.
            record_count: Total record count across all partitions.
            partition_record_count: Record count within the current partition.
        """
        state_partition_context = self.get_state_partition_context(current_context)

        msg = f"Sorting error detected in '{self.stream_name}' on record #{record_count}. "  # noqa: E501
        if partition_record_count != record_count:
            msg += (
                f"Record was partition record "
                f"#{partition_record_count} with"
                f" state partition context {state_partition_context}. "
            )
        if current_context:
            msg += f"Context was {current_context!s}. "
        msg += str(ex)
        self._logger.error(msg)
