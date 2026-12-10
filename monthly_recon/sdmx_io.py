"""SDMX-CSV ingress/egress adapter.

The monthly pipeline consumes SDMX observations. The case bundle keeps the
canonical normalized occurrence ledger in ``occurrences.jsonl``; this module
reads the raw SDMX-CSV feed (``raw/monthly_observations.sdmx.csv``) into the
same occurrence shape and exports the reconciled table as SDMX-CSV with
traceability attributes (occurrence id, effective source, approval).

The core parser is stdlib-only; :func:`sdmx_library_roundtrip` optionally uses
the installed ``sdmx`` package to confirm the exported CSV is readable by the
reference library.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from .render import write_csv

INDICATOR_TO_SERIES = {"PRICE_IDX": "P", "VOLUME_IDX": "Q", "P": "P", "Q": "Q"}
SERIES_TO_INDICATOR = {"P": "PRICE_IDX", "Q": "VOLUME_IDX"}
REGION_TO_CODE = {"BJ": "BJ", "SH": "SH", "GZ": "GZ", "CD": "CD"}
DATAFLOW_TO_DATASET = {
    "GSB:MONTHLY_REGION_A": "DF-A",
    "GSB:MONTHLY_REGION_B": "DF-B",
}

SDMX_OUTPUT_FIELDS = [
    "DATAFLOW",
    "REF_AREA",
    "TIME_PERIOD",
    "INDICATOR",
    "OBS_VALUE",
    "OCCURRENCE_ID",
    "SOURCE_KIND",
    "EFFECTIVE_SOURCE_REF",
    "APPROVAL_ID",
    "ORIGINAL_DOC_ID",
    "VALUE_KIND",
]


def read_sdmx_csv_observations(path: str | Path) -> list[dict[str, Any]]:
    path = Path(path)
    observations: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            row = {
                (key or "").strip(): (
                    value.strip() if isinstance(value, str) else value
                )
                for key, value in row.items()
            }
            indicator = row.get("INDICATOR", "")
            series = INDICATOR_TO_SERIES.get(indicator, indicator)
            value_text = row.get("OBS_VALUE", "")
            observations.append(
                {
                    "occ_id": row.get("OCCURRENCE_ID", ""),
                    "dataset_id": DATAFLOW_TO_DATASET.get(
                        row.get("DATAFLOW", ""), row.get("DATAFLOW", "")
                    ),
                    "period": row.get("TIME_PERIOD", ""),
                    "region": row.get("REF_AREA", ""),
                    "series": series,
                    "value": None if value_text in {"", "NA"} else float(value_text),
                    "null_reason": row.get("NULL_REASON") or None,
                    "doc_id": row.get("DOC_ID", ""),
                    "source_kind": row.get("SOURCE_KIND", "OBSERVATION"),
                    "sdmx_dataflow": row.get("DATAFLOW", ""),
                }
            )
    return observations


def write_sdmx_csv(table_rows: list[dict[str, Any]], path: str | Path) -> Path:
    records = []
    for row in table_rows:
        if row.get("section") == "HISTORICAL_CONFLICT" and not row.get("region_id"):
            continue
        if row.get("value_kind") == "CONFLICT":
            continue
        dataset_id = row["dataset_id"]
        dataflow = (
            "GSB:MONTHLY_REGION_A" if dataset_id == "DF-A" else "GSB:MONTHLY_REGION_B"
        )
        records.append(
            {
                "DATAFLOW": dataflow,
                "REF_AREA": REGION_TO_CODE.get(row["region_id"], row["region_id"]),
                "TIME_PERIOD": row["period"],
                "INDICATOR": SERIES_TO_INDICATOR.get(
                    row["series_id"], row["series_id"]
                ),
                "OBS_VALUE": row["displayed_value"]
                if row["value_kind"] == "VALUE"
                else "",
                "OCCURRENCE_ID": row["occurrence_ids"]
                or row["candidate_occurrence_ids"],
                "SOURCE_KIND": row["effective_source_kind"],
                "EFFECTIVE_SOURCE_REF": row["effective_source_ref"],
                "APPROVAL_ID": row["approved_source_id"],
                "ORIGINAL_DOC_ID": row["original_doc_ids"],
                "VALUE_KIND": row["value_kind"],
            }
        )
    return write_csv(Path(path), records, SDMX_OUTPUT_FIELDS)


def sdmx_library_roundtrip(path: str | Path) -> dict[str, Any]:
    """Best-effort validation of the rich traceability CSV with ``sdmx``.

    The rich dialect carries extra traceability columns and is parsed by
    :func:`read_sdmx_csv_observations`; the reference library only reads
    SDMX-CSV 2.x with a known structure, so this probe is informational.
    """
    try:
        import sdmx

        message = sdmx.read_sdmx(Path(path))
        return {
            "sdmx_import": True,
            "message_type": type(message).__name__,
            "action": getattr(message, "action", None),
        }
    except Exception as exc:  # noqa: BLE001 - adapter is optional
        return {"sdmx_import": False, "error": f"{type(exc).__name__}: {exc}"}


def write_native_sdmx_csv(
    bundle: Any, table_rows: list[dict[str, Any]], out_path: str | Path
) -> dict[str, Any]:
    """Write reconciled VALUE/NULL cells as library-native SDMX-CSV 2.0.

    Uses the installed ``sdmx`` model/writer so the artifact is readable by the
    reference library. One SDMX-CSV file is written per source dataset because
    the reference writer serializes a single ``DataSet`` at a time. Traceability
    columns stay in the rich ``current_monthly.sdmx.csv``; these native files
    carry the standard dimensions and primary measure only.
    """
    import sdmx
    from sdmx.model import v21 as model

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    stem = target.stem.removesuffix("-native")

    dsd = model.DataStructureDefinition(
        id="DSD_GSB_MONTHLY_RECON", maintainer=model.Agency(id="GSB")
    )
    dsd.dimensions.extend(
        [
            model.Dimension(id="REF_AREA"),
            model.Dimension(id="TIME_PERIOD"),
            model.Dimension(id="INDICATOR"),
        ]
    )
    dsd.measures.append(model.PrimaryMeasure(id="OBS_VALUE"))

    dataflow_ids = {"DF-A": "MONTHLY_REGION_A", "DF-B": "MONTHLY_REGION_B"}
    observations_by_dataset: dict[str, list[model.Observation]] = {
        "DF-A": [],
        "DF-B": [],
    }
    explicit_null_rows = 0
    for row in table_rows:
        if not row.get("region_id") or row.get("value_kind") == "CONFLICT":
            continue
        dataset_id = row["dataset_id"]
        if dataset_id not in observations_by_dataset:
            continue
        indicator = SERIES_TO_INDICATOR.get(row["series_id"], row["series_id"])
        area = REGION_TO_CODE.get(row["region_id"], row["region_id"])
        is_null = row["value_kind"] == "EXPLICIT_NULL"
        if is_null:
            explicit_null_rows += 1
        value = None if is_null else row["displayed_value"]
        observations_by_dataset[dataset_id].append(
            model.Observation(
                dimension=model.Key(
                    REF_AREA=area, TIME_PERIOD=row["period"], INDICATOR=indicator
                ),
                value=value if value not in (None, "") else None,
            )
        )

    files: list[dict[str, Any]] = []
    total_written = 0
    total_readback = 0
    all_ok = True
    for dataset_id, observations in observations_by_dataset.items():
        if not observations:
            continue
        dataflow = model.DataflowDefinition(
            id=dataflow_ids[dataset_id],
            maintainer=model.Agency(id="GSB"),
            structure=dsd,
        )
        dataset = model.DataSet(described_by=dataflow, structured_by=dsd)
        dataset.add_obs(observations)
        file_path = target.parent / f"{stem}_{dataset_id}.csv"
        sdmx.to_csv(dataset, path=file_path)
        readback = sdmx.read_sdmx(file_path, structure=dsd)
        readback_obs = sum(len(item.obs) for item in readback.data)
        ok = readback_obs == len(observations)
        all_ok = all_ok and ok
        total_written += len(observations)
        total_readback += readback_obs
        files.append(
            {
                "dataset_id": dataset_id,
                "file": str(file_path.name),
                "rows_written": len(observations),
                "readback_observations": readback_obs,
                "roundtrip_ok": ok,
            }
        )

    return {
        "native_csv_files": files,
        "rows_written": total_written,
        "explicit_null_rows": explicit_null_rows,
        "library_readback_observations": total_readback,
        "library_roundtrip_ok": all_ok,
    }
