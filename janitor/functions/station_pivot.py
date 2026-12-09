"""Batch-aware long/wide reshaping for station measurement records.

The generic :func:`janitor.functions.pivot.pivot_longer` and
:func:`janitor.functions.pivot.pivot_wider` functions identify cells by column
labels. Station spreadsheets routinely violate that assumption:

- the same header is reused by different physical columns,
- row indexes are duplicated across submission batches,
- the same specimen is measured several times (different measurement numbers),
- early supplementary tests arrive in later batches, and
- an empty cell, an indicator that is absent from a batch entirely and a
  genuine zero must remain distinguishable.

The functions in this module identify every value by *physical evidence*:
the batch and column position it came from, the stable station/indicator
numbers, the measurement number (derived from the actual specimen, device and
signing tag), the field type and the approval tag/version. Widening back to
wide form uses the same dictionary and stops with a descriptive error when
real duplicate keys cannot resolve to a single cell.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np
import pandas as pd
import pandas_flavor as pf

from janitor.utils import check

# Canonical provenance column names. They are part of the public contract
# because every long-form output carries them.
SOURCE_BATCH = "source_batch"
"""Column holding the batch identifier a value originated from."""
SOURCE_POSITION = "source_position"
"""Column holding the zero-based physical column position in the source."""
SOURCE_COLUMN = "source_column"
"""Column holding the original (possibly duplicated) header label."""
SOURCE_DTYPE = "source_dtype"
"""Column holding the pandas dtype of the source column."""
FIELD_TYPE = "field_type"
"""Column holding the declared field type from the batch dictionary."""
STATION_ID = "station_id"
"""Column holding the stable station identifier."""
INDICATOR_ID = "indicator_id"
"""Column holding the stable indicator identifier."""
MEASUREMENT_NO = "measurement_no"
"""Column holding the measurement number derived from specimen/device/tag."""
APPROVAL_TAG = "approval_tag"
"""Column holding the signing tag that authorized the value."""
APPROVAL_ORDER = "approval_order"
"""Column holding the ordering used to decide which approval is newer."""
VALUE_STATUS = "value_status"
"""Column holding the three-way value classification."""
VALUE = "value"
"""Column holding the measured value."""

STATUS_MEASURED = "measured"
"""A real value was recorded, including a genuine zero."""
STATUS_BLANK = "blank"
"""The source column exists, but the individual cell is empty."""
STATUS_MISSING = "missing"
"""The whole indicator/measurement column does not exist in the batch."""
STATUS_SUPERSEDED = "superseded"
"""An older approval for the same entity, retained for evidence."""
STATUS_PENDING = "pending_review"
"""Equal-rank approvals carry conflicting true values."""

_CANONICAL_COLUMNS = [
    SOURCE_BATCH,
    SOURCE_POSITION,
    SOURCE_COLUMN,
    STATION_ID,
    INDICATOR_ID,
    FIELD_TYPE,
    "specimen_id",
    "device_id",
    "tag_id",
]

_PROVENANCE_COLUMNS = [
    SOURCE_BATCH,
    SOURCE_POSITION,
    SOURCE_COLUMN,
    SOURCE_DTYPE,
    FIELD_TYPE,
    MEASUREMENT_NO,
    APPROVAL_TAG,
    APPROVAL_ORDER,
    VALUE_STATUS,
]

_RESERVED_LONG_COLUMNS = {
    STATION_ID,
    INDICATOR_ID,
    MEASUREMENT_NO,
    VALUE,
    VALUE_STATUS,
    SOURCE_BATCH,
    SOURCE_POSITION,
    SOURCE_COLUMN,
    SOURCE_DTYPE,
    FIELD_TYPE,
    "specimen_id",
    "device_id",
    "tag_id",
    APPROVAL_TAG,
    APPROVAL_ORDER,
}


def build_station_dictionary(
    column_dicts: Mapping[Any, Any],
    *,
    position: str = "position",
    station: str = STATION_ID,
    indicator: str = INDICATOR_ID,
    field_type: str = FIELD_TYPE,
    specimen: str = "specimen_id",
    device: str = "device_id",
    tag: str = "tag_id",
    source_column: str = SOURCE_COLUMN,
    approval_tag: str | None = None,
    approval_order: str | None = APPROVAL_ORDER,
) -> pd.DataFrame:
    """Combine per-batch column dictionaries into one canonical dictionary.

    Each entry in `column_dicts` maps a batch identifier to the dictionary
    that describes the physical column layout of that batch. A batch
    dictionary is a DataFrame (or any mapping accepted by
    [`pandas.DataFrame`][pandas.DataFrame]) whose rows describe individual
    source columns in physical order.

    The combined dictionary keeps one row per physical column per batch and
    adds the stable measurement number derived from the actual specimen,
    device and signing tag. The same specimen/device/tag triple in different
    batches receives the same measurement number.

    Examples:
        >>> import pandas as pd
        >>> from janitor.functions.station_pivot import build_station_dictionary
        >>> batch_a = pd.DataFrame(
        ...     {
        ...         "position": [0, 1],
        ...         "source_column": ["ph", "temp"],
        ...         "station_id": ["ST1", "ST1"],
        ...         "indicator_id": ["PH", "TEMP"],
        ...         "field_type": ["float", "float"],
        ...         "specimen_id": ["SP1", "SP1"],
        ...         "device_id": ["DV1", "DV1"],
        ...         "tag_id": ["TG1", "TG2"],
        ...     }
        ... )
        >>> dictionary = build_station_dictionary({"batch_a": batch_a})
        >>> dictionary[["source_batch", "station_id", "measurement_no"]]
          source_batch station_id  measurement_no
        0      batch_a        ST1               1
        1      batch_a        ST1               2

    Args:
        column_dicts: Mapping of batch identifier to batch dictionary.
        position: Name of the physical column-position field.
        station: Name of the stable station identifier field.
        indicator: Name of the stable indicator identifier field.
        field_type: Name of the declared field-type field.
        specimen: Name of the specimen identifier field.
        device: Name of the device identifier field.
        tag: Name of the signing tag field.
        source_column: Name of the original header-label field.
        approval_tag: Name of an explicit approval-tag/version field. When
            `None`, or the field is absent from a batch, the signing tag is
            reused as the approval tag.
        approval_order: Name of the approval-ordering field, or `None` if
            approvals are not ranked.

    Raises:
        TypeError: If `column_dicts` is not a mapping or a batch entry cannot
            be converted to a DataFrame.
        KeyError: If a required field is missing from a batch dictionary.
        ValueError: If positions are duplicated inside a batch or a required
            stable identifier is null.

    Returns:
        A canonical dictionary DataFrame with one row per physical column.
    """
    check("column_dicts", column_dicts, [Mapping])
    required = [position, station, indicator, field_type, specimen, device, tag]
    frames = []
    for batch, batch_dict in column_dicts.items():
        frame = _as_dataframe(batch_dict, batch)
        missing = [name for name in required if name not in frame.columns]
        if missing:
            raise KeyError(
                f"Batch {batch!r} dictionary is missing required column(s) "
                f"{(*missing,)}."
            )
        if approval_order is not None and approval_order not in frame.columns:
            frame = frame.assign(**{APPROVAL_ORDER: pd.NA})
        if SOURCE_COLUMN not in frame.columns:
            frame = frame.assign(**{SOURCE_COLUMN: pd.NA})
        frame = frame.rename(
            columns={
                position: SOURCE_POSITION,
                station: STATION_ID,
                indicator: INDICATOR_ID,
                field_type: FIELD_TYPE,
                specimen: "specimen_id",
                device: "device_id",
                tag: "tag_id",
                source_column: SOURCE_COLUMN,
            }
        )
        if approval_order is not None and approval_order in frame:
            frame = frame.rename(columns={approval_order: APPROVAL_ORDER})
        if approval_tag is not None:
            if approval_tag in frame.columns:
                frame = frame.rename(columns={approval_tag: APPROVAL_TAG})
            else:
                frame = frame.assign(**{APPROVAL_TAG: frame["tag_id"]})
        frame = frame.assign(**{SOURCE_BATCH: batch})
        frames.append(frame)
    dictionary = pd.concat(frames, ignore_index=True)
    positioned = dictionary.loc[dictionary[SOURCE_POSITION].notna()]
    if positioned.duplicated([SOURCE_BATCH, SOURCE_POSITION]).any():
        duplicates = positioned.loc[
            positioned.duplicated([SOURCE_BATCH, SOURCE_POSITION], keep=False),
            [SOURCE_BATCH, SOURCE_POSITION],
        ]
        duplicate_pairs = duplicates.drop_duplicates().to_dict("records")
        raise ValueError(
            "Physical positions must be unique within a batch. Duplicated "
            f"(batch, position) pairs: {duplicate_pairs}."
        )
    for label in (STATION_ID, INDICATOR_ID, "specimen_id", "device_id", "tag_id"):
        if dictionary[label].isna().any():
            raise ValueError(
                f"The {label!r} field must be populated for every dictionary row."
            )
    dictionary = _assign_measurement_numbers(dictionary)
    ordered = [
        SOURCE_BATCH,
        SOURCE_POSITION,
        SOURCE_COLUMN,
        STATION_ID,
        INDICATOR_ID,
        FIELD_TYPE,
        "specimen_id",
        "device_id",
        "tag_id",
        MEASUREMENT_NO,
        APPROVAL_TAG,
        APPROVAL_ORDER,
    ]
    available = [name for name in ordered if name in dictionary.columns]
    remainder = [name for name in dictionary.columns if name not in available]
    return dictionary.loc[:, available + remainder].reset_index(drop=True)


def _as_dataframe(batch_dict: Any, batch: Any) -> pd.DataFrame:
    """Convert a batch dictionary entry to a DataFrame with validation."""
    if isinstance(batch_dict, pd.DataFrame):
        return batch_dict.copy(deep=False)
    if isinstance(batch_dict, Mapping):
        try:
            return pd.DataFrame(batch_dict)
        except Exception as error:  # pragma: no cover - defensive
            raise TypeError(
                f"Batch {batch!r} dictionary could not be converted to a DataFrame."
            ) from error
    raise TypeError(
        f"Batch {batch!r} dictionary should be a DataFrame or a mapping, "
        f"got {type(batch_dict).__name__}."
    )


def _assign_measurement_numbers(dictionary: pd.DataFrame) -> pd.DataFrame:
    """Derive stable measurement numbers from specimen/device/tag triples."""
    triples = dictionary[["specimen_id", "device_id", "tag_id"]]
    codes, _ = pd.MultiIndex.from_frame(triples).factorize()
    dictionary = dictionary.assign(**{MEASUREMENT_NO: codes + 1})
    if APPROVAL_TAG not in dictionary.columns:
        dictionary[APPROVAL_TAG] = dictionary["tag_id"]
    return dictionary


def _validate_dictionary(dictionary: pd.DataFrame) -> pd.DataFrame:
    """Validate a canonical dictionary and return a private working copy."""
    check("dictionary", dictionary, [pd.DataFrame])
    missing = [name for name in _CANONICAL_COLUMNS if name not in dictionary.columns]
    if missing:
        raise KeyError(
            "The station dictionary is missing required column(s) "
            f"{(*missing,)}. Build it with build_station_dictionary()."
        )
    dictionary = dictionary.copy(deep=False)
    if MEASUREMENT_NO not in dictionary.columns:
        dictionary = _assign_measurement_numbers(dictionary)
    if APPROVAL_TAG not in dictionary.columns:
        dictionary[APPROVAL_TAG] = dictionary["tag_id"]
    if APPROVAL_ORDER not in dictionary.columns:
        dictionary[APPROVAL_ORDER] = pd.NA
    return dictionary


@pf.register_dataframe_method
def station_pivot_longer(
    df: pd.DataFrame,
    dictionary: pd.DataFrame,
    *,
    index: Any,
    keep_rows: Any = None,
    batch_column: str | None = None,
    blank_whitespace: bool = True,
    sort_by_appearance: bool = True,
    ignore_index: bool = True,
) -> pd.DataFrame:
    """Pivot station measurement columns into evidence-backed long form.

    Source columns are resolved by physical position from `dictionary`, so
    duplicated header names and repeated row indexes in the input are never
    used to identify a cell. Every output row records the batch, original
    column, position, measurement number, valid approval tag, field type and
    dtype that produced it.

    Empty cells, missing indicators and genuine zeros are distinguished via
    the `value_status` column:

    - `measured`: a real value, including `0`,
    - `blank`: the column exists but that cell is empty,
    - `missing`: the entire indicator/measurement column is absent from the
      batch (dictionary rows with a null position),
    - `superseded`: an older approval for the same entity, kept for evidence,
    - `pending_review`: equal-rank approvals carry conflicting true values.

    Examples:
        >>> import pandas as pd
        >>> from janitor.functions.station_pivot import (
        ...     build_station_dictionary,
        ...     station_pivot_longer,
        ... )
        >>> df = pd.DataFrame(
        ...     {
        ...         "date": ["2026-12-01", "2026-12-02"],
        ...         "ph": [0.0, None],
        ...         "temp": [12.5, 13.1],
        ...     }
        ... )
        >>> layout = pd.DataFrame(
        ...     {
        ...         "position": [1, 2],
        ...         "source_column": ["ph", "temp"],
        ...         "station_id": ["ST1", "ST1"],
        ...         "indicator_id": ["PH", "TEMP"],
        ...         "field_type": ["float", "float"],
        ...         "specimen_id": ["SP1", "SP1"],
        ...         "device_id": ["DV1", "DV1"],
        ...         "tag_id": ["TG1", "TG2"],
        ...     }
        ... )
        >>> dictionary = build_station_dictionary({"b1": layout})
        >>> result = station_pivot_longer(
        ...     df, dictionary, index="date"
        ... )  # doctest: +NORMALIZE_WHITESPACE
        >>> result[["date", "indicator_id", "value", "value_status"]]
                 date indicator_id  value value_status
        0  2026-12-01           PH    0.0      measured
        1  2026-12-02           PH    NaN         blank
        2  2026-12-01         TEMP   12.5      measured
        3  2026-12-02         TEMP   13.1      measured

    Args:
        df: The wide station DataFrame. It is not mutated.
        dictionary: A canonical dictionary produced by
            [`build_station_dictionary`][janitor.functions.station_pivot.build_station_dictionary].
        index: Column label(s) to keep as row identifier columns.
        keep_rows: Optional boolean array-like aligned to `df` rows, or a
            callable taking `df` and returning such a mask. Only the selected
            rows are extracted, so a fixed date/station query does not pay
            for the rest of the frame.
        batch_column: Optional name of a column whose values match the
            dictionary's batch identifiers. When given, a batch's layout is
            applied only to the rows carrying that batch value; otherwise
            every batch layout is applied to all selected rows.
        blank_whitespace: Whether whitespace-only strings count as blanks.
        sort_by_appearance: Whether long rows follow the physical
            batch/column/row appearance order.
        ignore_index: Whether to reset the output index; when `False`, the
            original index labels are repeated (duplicates retained).

    Raises:
        KeyError: If the dictionary or the identifier columns are invalid.
        ValueError: If a referenced physical position does not exist in `df`.

    Returns:
        A long DataFrame with value, status and full provenance columns.
    """  # noqa: E501
    check("df", df, [pd.DataFrame])
    check("blank_whitespace", blank_whitespace, [bool])
    check("sort_by_appearance", sort_by_appearance, [bool])
    check("ignore_index", ignore_index, [bool])
    dictionary = _validate_dictionary(dictionary)
    index_labels = _normalize_index(index)
    if batch_column is not None and batch_column not in df.columns:
        raise KeyError(f"batch_column {batch_column!r} not found in df.")
    missing = [name for name in index_labels if name not in df.columns]
    if missing:
        raise KeyError(f"Identifier column(s) {(*missing,)} not found in df.")

    row_mask = _normalize_row_mask(keep_rows, df)

    long_frame = _extract_long(
        df=df,
        dictionary=dictionary,
        index_labels=index_labels,
        row_mask=row_mask,
        batch_column=batch_column,
        blank_whitespace=blank_whitespace,
        sort_by_appearance=sort_by_appearance,
        ignore_index=ignore_index,
    )
    long_frame = _resolve_approvals(long_frame, entity_columns=[*index_labels])
    column_order = _dedupe_preserve_order(
        [
            *index_labels,
            STATION_ID,
            INDICATOR_ID,
            MEASUREMENT_NO,
            VALUE,
            VALUE_STATUS,
            *_PROVENANCE_COLUMNS,
        ]
    )
    remainder = [name for name in long_frame.columns if name not in column_order]
    return long_frame.loc[:, [*column_order, *remainder]]


def _dedupe_preserve_order(labels: list) -> list:
    """Return unique labels while preserving first appearance order."""
    seen = set()
    unique = []
    for label in labels:
        if label not in seen:
            seen.add(label)
            unique.append(label)
    return unique


def _normalize_index(index: Any) -> list:
    """Return identifier columns as a list of labels."""
    if index is None:
        raise ValueError("station_pivot_longer() requires the 'index' argument.")
    if isinstance(index, (list, tuple)):
        return list(index)
    return [index]


def _normalize_row_mask(keep_rows: Any, df: pd.DataFrame) -> np.ndarray:
    """Validate a row mask and return a boolean NumPy array."""
    if keep_rows is None:
        return np.ones(len(df), dtype=bool)
    if callable(keep_rows):
        keep_rows = keep_rows(df)
    mask = np.asarray(keep_rows, dtype=bool)
    if mask.shape != (len(df),):
        raise ValueError(
            "keep_rows must be a one-dimensional boolean mask aligned to df rows."
        )
    return mask


def _extract_long(
    *,
    df: pd.DataFrame,
    dictionary: pd.DataFrame,
    index_labels: list,
    row_mask: np.ndarray,
    batch_column: str | None,
    blank_whitespace: bool,
    sort_by_appearance: bool,
    ignore_index: bool,
) -> pd.DataFrame:
    """Build the long frame positionally, touching only referenced columns."""
    n_columns = df.columns.size
    record_chunks = []
    index_chunks = []
    for batch, part in dictionary.groupby(
        SOURCE_BATCH, sort=True, observed=True, dropna=False
    ):
        batch_mask = row_mask.copy()
        if batch_column is not None:
            batch_mask = batch_mask & (df[batch_column].to_numpy() == batch)
        local_positions = np.flatnonzero(batch_mask)
        n_rows = local_positions.size
        if n_rows == 0:
            continue
        # Select rows and identifier columns straight from the source frame:
        # boolean selection keeps full-frame alignment and pulls only the
        # identifier columns, so unrelated columns are never materialized.
        local_index_frame = df.loc[batch_mask, index_labels]
        index_cache = {
            name: series._values for name, series in local_index_frame.items()
        }
        present = part[SOURCE_POSITION].notna()
        positioned = part.loc[present].sort_values(
            SOURCE_POSITION, kind="stable" if sort_by_appearance else "quicksort"
        )
        positions = positioned[SOURCE_POSITION].to_numpy(dtype=np.intp)
        if positions.size and (positions.min() < 0 or positions.max() >= n_columns):
            raise ValueError(
                f"Batch {batch!r} references a physical column position outside "
                f"df (df has {n_columns} columns)."
            )
        if positions.size:
            # A single positional take avoids a full-width row intermediate.
            sub_frame = df.iloc[local_positions, positions]
            value_blocks = [series._values for _, series in sub_frame.items()]
            dtypes = [str(series.dtype) for _, series in sub_frame.items()]
            labels = sub_frame.columns.to_numpy()
        else:
            value_blocks = []
            dtypes = []
            labels = np.empty(0, dtype=object)
        missing_part = part.loc[~present]
        chunk = _build_batch_records(
            positioned=positioned.reset_index(drop=True),
            missing_part=missing_part.reset_index(drop=True),
            value_blocks=value_blocks,
            dtypes=dtypes,
            labels=labels,
            index_cache=index_cache,
            n_rows=n_rows,
            blank_whitespace=blank_whitespace,
        )
        units = len(positioned) + len(missing_part)
        if not sort_by_appearance and units:
            indexer = np.arange(n_rows * units).reshape(units, n_rows).ravel(order="F")
            chunk = {key: values[indexer] for key, values in chunk.items()}
        record_chunks.append(chunk)
        index_chunks.append((local_positions, units))
    if not record_chunks:
        empty_columns = _dedupe_preserve_order(
            [
                *index_labels,
                STATION_ID,
                INDICATOR_ID,
                MEASUREMENT_NO,
                VALUE,
                VALUE_STATUS,
                *_PROVENANCE_COLUMNS,
                *dictionary.columns.tolist(),
            ]
        )
        records = {name: np.empty(0, dtype=object) for name in empty_columns}
        return pd.DataFrame(records, copy=False)
    records = {
        key: np.concatenate([chunk[key] for chunk in record_chunks])
        for key in record_chunks[0]
    }
    df_index = None
    if not ignore_index:
        index_parts = []
        for local_positions, units in index_chunks:
            selected_index = df.index.to_numpy()[local_positions]
            if sort_by_appearance:
                index_parts.append(np.tile(selected_index, units))
            else:
                index_parts.append(np.repeat(selected_index, units))
        df_index = np.concatenate(index_parts)
    frame = pd.DataFrame(records, index=df_index, copy=False)
    return frame


def _build_batch_records(
    *,
    positioned: pd.DataFrame,
    missing_part: pd.DataFrame,
    value_blocks: list,
    dtypes: list,
    labels: np.ndarray,
    index_cache: dict,
    n_rows: int,
    blank_whitespace: bool,
) -> dict:
    """Assemble aligned arrays for one batch, including missing indicators.

    Unit-level metadata is repeated natively per extracted row instead of
    building per-row object arrays.
    """
    units = pd.concat([positioned, missing_part], ignore_index=True)
    unit_count = len(units)
    value_chunks = []
    status_chunks = []
    for column_index in range(len(positioned)):
        values = np.asarray(value_blocks[column_index])
        value_chunks.append(values)
        status_chunks.append(
            _classify_values(values, blank_whitespace=blank_whitespace)
        )
    for _ in range(len(missing_part)):
        value_chunks.append(np.full(n_rows, fill_value=np.nan, dtype=object))
        status_chunks.append(np.full(n_rows, fill_value=STATUS_MISSING, dtype=object))
    records = {
        VALUE: np.concatenate(value_chunks) if value_chunks else np.empty(0),
        VALUE_STATUS: np.concatenate(status_chunks) if status_chunks else np.empty(0),
    }
    scalar_sources = {
        STATION_ID: units[STATION_ID].to_numpy(),
        INDICATOR_ID: units[INDICATOR_ID].to_numpy(),
        MEASUREMENT_NO: units[MEASUREMENT_NO].to_numpy(),
        FIELD_TYPE: units[FIELD_TYPE].to_numpy(),
        SOURCE_BATCH: units[SOURCE_BATCH].to_numpy(),
        "specimen_id": units["specimen_id"].to_numpy(),
        "device_id": units["device_id"].to_numpy(),
        "tag_id": units["tag_id"].to_numpy(),
        APPROVAL_TAG: units[APPROVAL_TAG].to_numpy(),
        APPROVAL_ORDER: units[APPROVAL_ORDER].to_numpy(),
    }
    source_positions = units[SOURCE_POSITION].to_numpy(dtype=float)
    source_labels = units[SOURCE_COLUMN].to_numpy(dtype=object)
    source_dtypes = np.array(
        [
            dtypes[column_index] if column_index < len(positioned) else pd.NA
            for column_index in range(unit_count)
        ],
        dtype=object,
    )
    for column_index, label in enumerate(source_labels):
        if column_index < len(positioned):
            source_labels[column_index] = labels[column_index]
    scalar_sources[SOURCE_POSITION] = source_positions
    scalar_sources[SOURCE_COLUMN] = source_labels
    scalar_sources[SOURCE_DTYPE] = source_dtypes
    for key, unit_values in scalar_sources.items():
        records[key] = np.repeat(np.asarray(unit_values), n_rows)
    for name, values in index_cache.items():
        records[name] = np.tile(np.asarray(values), unit_count)
    return records


def _classify_values(values: np.ndarray, *, blank_whitespace: bool) -> np.ndarray:
    """Return the measured/blank status for every cell value."""
    null_mask = pd.isna(values)
    if blank_whitespace and values.dtype == object:
        whitespace = np.array(
            [(not pd.isna(value)) and str(value).strip() == "" for value in values],
            dtype=bool,
        )
        null_mask = null_mask | whitespace
    return np.where(null_mask, STATUS_BLANK, STATUS_MEASURED)


def _resolve_approvals(
    long_frame: pd.DataFrame, *, entity_columns: list
) -> pd.DataFrame:
    """Apply approval replacement and conflict rules within entity groups."""
    key_columns = [*entity_columns, STATION_ID, INDICATOR_ID, MEASUREMENT_NO]
    codes, _ = pd.MultiIndex.from_frame(long_frame[key_columns]).factorize()
    statuses = long_frame[VALUE_STATUS].to_numpy(dtype=object)
    ranks = pd.to_numeric(long_frame[APPROVAL_ORDER], errors="coerce").to_numpy(
        dtype=float
    )
    values = long_frame[VALUE].to_numpy(dtype=object)
    order = np.argsort(codes, kind="stable")
    sorted_codes = codes[order]
    boundaries = np.flatnonzero(np.diff(sorted_codes)) + 1
    for group_positions in np.split(order, boundaries):
        _resolve_one_group(group_positions, statuses, ranks, values)
    long_frame[VALUE_STATUS] = statuses
    return long_frame


def _resolve_one_group(
    positions: np.ndarray,
    statuses: np.ndarray,
    ranks: np.ndarray,
    values: np.ndarray,
) -> None:
    """Resolve replacement/conflict status for one entity group."""
    measured = positions[statuses[positions] == STATUS_MEASURED]
    if measured.size <= 1:
        return
    group_ranks = ranks[measured]
    ranked = measured[~np.isnan(group_ranks)]
    if ranked.size and ranked.size != measured.size:
        # Ranked and unranked approvals cannot be ordered against each other.
        distinct = _distinct_true_values(values[measured])
        if len(distinct) > 1:
            statuses[measured] = STATUS_PENDING
        return
    if ranked.size:
        highest = ranks[ranked].max()
        winners = ranked[ranks[ranked] == highest]
        losers = ranked[ranks[ranked] != highest]
        statuses[losers] = STATUS_SUPERSEDED
    else:
        winners = measured
    distinct = _distinct_true_values(values[winners])
    if len(distinct) > 1:
        statuses[winners] = STATUS_PENDING


def _distinct_true_values(values: np.ndarray) -> list:
    """Collect distinct non-null scalars using hash-based deduplication.

    Equality is exact: two measurements are treated as the same true value
    only when their recorded scalars compare equal, so a tolerance-based
    comparison cannot hide a genuine conflict.
    """
    series = pd.Series(np.asarray(values, dtype=object))
    series = series.loc[series.notna()]
    return series.drop_duplicates().tolist()


@pf.register_dataframe_method
def station_pivot_wider(
    df: pd.DataFrame,
    dictionary: pd.DataFrame,
    *,
    index: Any = None,
    status_suffix: str | None = "_status",
    reset_index: bool = True,
) -> pd.DataFrame:
    """Pivot the evidence-backed long frame back to wide form.

    The same canonical dictionary drives the reconstruction, so the long and
    wide interpretations of a value cannot drift. Output columns cover the
    full indicator/measurement universe known to the dictionary; indicators
    absent from the long data reappear as explicit `missing` columns.

    If real duplicate long rows resolve to the same cell with different true
    values (including `pending_review` rows), the function stops with a
    [`ValueError`][ValueError] listing the offending keys and source columns.
    Equal values collapse deterministically; blanks never override measured
    values. Other measurement numbers or indicators keep their own values,
    and identical display labels are never merged because stable identifiers
    are the join keys.

    Examples:
        >>> import pandas as pd
        >>> from janitor.functions.station_pivot import (
        ...     build_station_dictionary,
        ...     station_pivot_longer,
        ...     station_pivot_wider,
        ... )
        >>> df = pd.DataFrame({"date": ["2026-12-01"], "ph": [0.0], "temp": [12.5]})
        >>> layout = pd.DataFrame(
        ...     {
        ...         "position": [1, 2],
        ...         "source_column": ["ph", "temp"],
        ...         "station_id": ["ST1", "ST1"],
        ...         "indicator_id": ["PH", "TEMP"],
        ...         "field_type": ["float", "float"],
        ...         "specimen_id": ["SP1", "SP1"],
        ...         "device_id": ["DV1", "DV1"],
        ...         "tag_id": ["TG1", "TG2"],
        ...     }
        ... )
        >>> dictionary = build_station_dictionary({"b1": layout})
        >>> long = station_pivot_longer(df, dictionary, index="date")
        >>> station_pivot_wider(long, dictionary, index="date")
        ... # doctest: +NORMALIZE_WHITESPACE
                 date   ph ph_status  temp temp_status
        0  2026-12-01  0.0  measured  12.5    measured

    Args:
        df: A long DataFrame produced by
            [`station_pivot_longer`][janitor.functions.station_pivot.station_pivot_longer].
        dictionary: The same canonical dictionary used for the long pivot.
        index: Row identifier column label(s); defaults to every identifier
            column recorded in the long frame.
        status_suffix: Suffix for the companion status columns. Pass `None`
            to return value columns only.
        reset_index: Whether identifier columns remain regular columns.

    Raises:
        KeyError: If required long/dictionary columns are absent.
        ValueError: If a target cell receives conflicting true values.

    Returns:
        A wide DataFrame with value columns (and optional status columns).
    """  # noqa: E501
    check("df", df, [pd.DataFrame])
    check("reset_index", reset_index, [bool])
    dictionary = _validate_dictionary(dictionary)
    required = {
        STATION_ID,
        INDICATOR_ID,
        MEASUREMENT_NO,
        VALUE,
        VALUE_STATUS,
        SOURCE_BATCH,
        SOURCE_COLUMN,
        SOURCE_POSITION,
    }
    missing = required.difference(df.columns)
    if missing:
        raise KeyError(
            "The long frame is missing required column(s) "
            f"{(*sorted(missing),)}. Use station_pivot_longer() to build it."
        )
    if index is None:
        index_labels = [
            name for name in df.columns if name not in _RESERVED_LONG_COLUMNS
        ]
    else:
        index_labels = _normalize_index(index)
    if not index_labels:
        raise ValueError(
            "station_pivot_wider() needs at least one identifier column; "
            "pass it explicitly with the 'index' argument."
        )
    effective = df.loc[df[VALUE_STATUS] != STATUS_SUPERSEDED].copy()
    effective["_column_key"] = effective[[INDICATOR_ID, MEASUREMENT_NO]].apply(
        tuple, axis=1
    )
    _assert_unique_cells(effective, index_labels=index_labels)
    value_frame = _pivot_values(
        effective,
        dictionary=dictionary,
        index_labels=index_labels,
    )
    if status_suffix is None:
        wide = value_frame
    else:
        status_frame = _pivot_statuses(
            effective,
            dictionary=dictionary,
            index_labels=index_labels,
            status_suffix=status_suffix,
        )
        wide = value_frame.merge(status_frame, on=index_labels, how="left")
        value_columns = [
            column for column in value_frame.columns if column not in index_labels
        ]
        ordered = [
            column
            for name in value_columns
            for column in (name, f"{name}{status_suffix}")
        ]
        wide = wide.loc[:, [*index_labels, *ordered]]
    if not reset_index:
        wide = wide.set_index(index_labels)
    return wide


def _assert_unique_cells(effective: pd.DataFrame, *, index_labels: list) -> None:
    """Stop with bounded evidence when a cell cannot resolve to one value.

    Distinct-value counting is delegated to hash-based groupby so the check
    stays linear; the raised message is capped to keep large conflicts
    readable while still reporting the total number of offending cells.
    """
    cell_columns = [*index_labels, "_column_key"]
    group_kwargs = {"observed": True, "dropna": False}
    measured = effective.loc[effective[VALUE_STATUS] == STATUS_MEASURED]
    distinct_counts = measured.groupby(cell_columns, sort=False, **group_kwargs)[
        VALUE
    ].nunique()
    conflicting_keys = distinct_counts.index[distinct_counts > 1]
    pending_frame = effective.loc[
        effective[VALUE_STATUS] == STATUS_PENDING, cell_columns
    ].drop_duplicates()
    if len(pending_frame):
        pending_keys = pd.MultiIndex.from_frame(pending_frame)
        all_keys = conflicting_keys.union(pending_keys)
    else:
        all_keys = conflicting_keys
    if len(all_keys) == 0:
        return
    report_limit = 10
    reported = _conflict_report(
        effective, cell_columns=cell_columns, keys=all_keys[:report_limit]
    )
    suffix = (
        ""
        if len(all_keys) <= report_limit
        else f" (and {len(all_keys) - report_limit} more)"
    )
    raise ValueError(
        "station_pivot_wider() cannot assign a unique cell for "
        f"{len(all_keys)} duplicate key(s): {reported}{suffix}. "
        "Resolve the conflicting approvals first."
    )


def _conflict_report(effective: pd.DataFrame, *, cell_columns: list, keys) -> list:
    """Build compact, capped provenance for the first conflicting cells."""
    index_labels = cell_columns[:-1]
    report = []
    for key in keys:
        key_values = key if isinstance(key, tuple) else (key,)
        mask = np.ones(len(effective), dtype=bool)
        for column, value in zip(index_labels, key_values[:-1], strict=True):
            mask = mask & (effective[column].to_numpy() == value)
        indicator, measurement = key_values[-1]
        mask = mask & (effective[INDICATOR_ID].to_numpy() == indicator)
        mask = mask & (effective[MEASUREMENT_NO].to_numpy() == measurement)
        rows = effective.loc[mask]
        report.append(
            {
                "key": dict(zip(cell_columns, key_values, strict=True)),
                "source_columns": rows[SOURCE_COLUMN].unique().tolist()[:5],
                "source_batches": rows[SOURCE_BATCH].unique().tolist()[:5],
            }
        )
    return report


def _output_column_names(dictionary: pd.DataFrame) -> dict[tuple, str]:
    """Map indicator/measurement pairs to unique output column names.

    Identical display labels belonging to different stable identifiers are
    disambiguated with the measurement number rather than merged.
    """
    candidates: dict[tuple, list] = {}
    for indicator, measurement, label in dictionary[
        [INDICATOR_ID, MEASUREMENT_NO, SOURCE_COLUMN]
    ].itertuples(index=False, name=None):
        key = (indicator, measurement)
        candidates.setdefault(key, [])
        if pd.notna(label) and label not in candidates[key]:
            candidates[key].append(label)
    used: set[str] = set()
    names: dict[tuple, str] = {}
    for key, labels in candidates.items():
        base = str(labels[0]) if labels else f"{key[0]}_m{key[1]}"
        name = base
        if name in used:
            name = f"{key[0]}_m{key[1]}"
        suffix = 2
        while name in used:
            name = f"{key[0]}_m{key[1]}_{suffix}"
            suffix += 1
        names[key] = name
        used.add(name)
    return names


def _pivot_values(
    effective: pd.DataFrame,
    *,
    dictionary: pd.DataFrame,
    index_labels: list,
) -> pd.DataFrame:
    """Build the wide value frame, filling the full dictionary universe."""
    ranked = _rank_cells(effective, index_labels=index_labels)
    names = _output_column_names(dictionary)
    ranked = ranked.assign(_column_name=ranked["_column_key"].map(names))
    wide = ranked.pivot(index=index_labels, columns="_column_name", values=VALUE)
    wide = wide.reindex(columns=list(names.values()))
    wide = wide.reset_index()
    # The long value column is a generic object container; each wide column
    # holds one indicator, so restore native dtypes without touching strings.
    value_columns = [name for name in wide.columns if name not in index_labels]
    wide[value_columns] = wide[value_columns].infer_objects()
    wide.columns.names = [None]
    return wide


def _pivot_statuses(
    effective: pd.DataFrame,
    *,
    dictionary: pd.DataFrame,
    index_labels: list,
    status_suffix: str,
) -> pd.DataFrame:
    """Build companion wide status columns with explicit missing markers."""
    ranked = _rank_cells(effective, index_labels=index_labels)
    names = _output_column_names(dictionary)
    ranked = ranked.assign(_column_name=ranked["_column_key"].map(names))
    wide = ranked.pivot(index=index_labels, columns="_column_name", values=VALUE_STATUS)
    wide = wide.reindex(columns=list(names.values()), fill_value=STATUS_MISSING)
    wide = wide.reset_index()
    wide.columns = [
        name if name in index_labels else f"{name}{status_suffix}"
        for name in wide.columns
    ]
    wide.columns.names = [None]
    return wide


_STATUS_PRECEDENCE = {
    STATUS_MEASURED: 3,
    STATUS_BLANK: 2,
    STATUS_MISSING: 1,
    STATUS_PENDING: 0,
}


def _rank_cells(effective: pd.DataFrame, *, index_labels: list) -> pd.DataFrame:
    """Keep the highest-priority row for each target cell."""
    ordered = effective.assign(
        _precedence=effective[VALUE_STATUS].map(_STATUS_PRECEDENCE)
    ).sort_values("_precedence", ascending=False, kind="stable")
    return ordered.drop_duplicates([*index_labels, "_column_key"], keep="first")


def station_evidence(df: pd.DataFrame) -> pd.DataFrame:
    """Return the provenance columns attached to each long-form value.

    The returned frame answers, for every produced value unit, which original
    column and batch it came from, its measurement number, its valid approval
    tag, its field type and its source dtype.

    Args:
        df: A long DataFrame produced by
            [`station_pivot_longer`][janitor.functions.station_pivot.station_pivot_longer].

    Raises:
        KeyError: If the frame does not carry provenance columns.

    Returns:
        A deduplicated provenance DataFrame.
    """
    available = [name for name in _PROVENANCE_COLUMNS if name in df.columns]
    if not available:
        raise KeyError(
            "No provenance columns found. Build the frame with station_pivot_longer()."
        )
    return df.loc[:, available].drop_duplicates().reset_index(drop=True)


__all__ = [
    "build_station_dictionary",
    "station_pivot_longer",
    "station_pivot_wider",
    "station_evidence",
    "SOURCE_BATCH",
    "SOURCE_POSITION",
    "SOURCE_COLUMN",
    "SOURCE_DTYPE",
    "FIELD_TYPE",
    "STATION_ID",
    "INDICATOR_ID",
    "MEASUREMENT_NO",
    "APPROVAL_TAG",
    "APPROVAL_ORDER",
    "VALUE_STATUS",
    "VALUE",
    "STATUS_MEASURED",
    "STATUS_BLANK",
    "STATUS_MISSING",
    "STATUS_SUPERSEDED",
    "STATUS_PENDING",
]
