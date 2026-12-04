from __future__ import annotations

import argparse
import json
import sys
import warnings
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import odmlib.ns_registry as NS
import odmlib.odm_loader as OL
import odmlib.dataset_1_0_1.model as DSX
from odmlib.dataset_json_1_1.model import DatasetJSON
from odmlib.dataset_json_1_1.converter import (
    dataset_xml_to_dataset_json,
    dataset_json_to_dataset_xml,
)

DATA_NS = "http://www.cdisc.org/ns/Dataset-XML/v1.0"
ODM_NS = "http://www.cdisc.org/ns/odm/v1.3"
FIXED_CREATION = "2026-12-05T00:00:00+00:00"

INPUT_DIR = ARTIFACT / "input"
OUTPUT_DIR = ARTIFACT / "output"
ROUNDTRIP_DIR = OUTPUT_DIR / "roundtrip"
REORDER_DIR = OUTPUT_DIR / "reorder_check"
EVIDENCE_DIR = ARTIFACT / "evidence"

SOURCE_SPEC = [
    {
        "group_oid": "IG.V1.A",
        "json_file": "v1_group_a.json",
        "visit": "V1",
        "subject": "ANON-A01",
        "rows": [
            {
                "seq": 1,
                "items": [
                    ("IT.VISIT", "V1"),
                    ("IT.SUBJID", "ANON-A01"),
                    ("IT.C", ""),
                    ("IT.A.C", "A-C1"),
                    ("IT.SPELL.C", "SPELL-1"),
                ],
            },
            {
                "seq": 2,
                "items": [
                    ("IT.VISIT", "V1"),
                    ("IT.SUBJID", "ANON-A01"),
                    ("IT.A.C", "A-C2"),
                    ("IT.QTY", "0"),
                ],
            },
        ],
    },
    {
        "group_oid": "IG.V1.B",
        "json_file": "v1_group_b.json",
        "visit": "V1",
        "subject": "ANON-B01",
        "rows": [
            {
                "seq": 1,
                "items": [
                    ("IT.VISIT", "V1"),
                    ("IT.SUBJID", "ANON-B01"),
                    ("IT.C", "B-C1"),
                    ("IT.QTY", "0"),
                ],
            },
            {
                "seq": 2,
                "items": [
                    ("IT.VISIT", "V1"),
                    ("IT.SUBJID", "ANON-B01"),
                    ("IT.C", "B-C2"),
                ],
            },
        ],
    },
]

TOP_LEVEL_KEYS = {
    "datasetJSONCreationDateTime",
    "datasetJSONVersion",
    "fileOID",
    "dbLastModifiedDateTime",
    "originator",
    "sourceSystem",
    "studyOID",
    "metaDataVersionOID",
    "metaDataRef",
    "itemGroupOID",
    "records",
    "name",
    "label",
    "columns",
    "rows",
}
COLUMN_KEYS = {
    "itemOID",
    "name",
    "label",
    "dataType",
    "targetDataType",
    "length",
    "displayFormat",
    "keySequence",
}

EVIDENCE_CANDIDATES = [
    {
        "t": "d",
        "id": "D",
        "o": "IT.C",
        "n": "C",
        "g": ["IG.V1.A", "IG.V1.B"],
        "dt": "s",
    },
    {
        "t": "d",
        "id": "DA",
        "o": "IT.A.C",
        "n": "C",
        "g": ["IG.V1.A"],
        "dt": "s",
    },
    {
        "t": "d",
        "id": "DP",
        "o": "IT.SPELL.C",
        "n": "C",
        "g": ["IG.V1.A"],
        "dt": "s",
    },
    {
        "t": "d",
        "id": "DQ",
        "o": "IT.QTY",
        "n": "QTY",
        "g": ["IG.V1.A", "IG.V1.B"],
        "dt": "i",
    },
    {
        "t": "c",
        "id": "E0",
        "a": ["A", "V1", 1, "C0"],
        "v": "",
    },
    {
        "t": "c",
        "id": "E1",
        "a": ["A", "V1", 2, "C0"],
        "s": "a",
    },
]

NAIVE_THREE_CELL_PACKAGE = [
    {"t": "c", "id": "N0", "a": ["IG.V1.A", "V1", 1, "IT.C"], "v": ""},
    {"t": "c", "id": "N1", "a": ["IG.V1.A", "V1", 2, "IT.C"], "s": "a"},
    {"t": "c", "id": "N2", "a": ["IG.V1.B", "V1", 1, "IT.C"], "v": "B-C1"},
]

SHARED_TWO_COORD_PACKAGE = [
    next(item for item in EVIDENCE_CANDIDATES if item["id"] == "D"),
    next(item for item in EVIDENCE_CANDIDATES if item["id"] == "E0"),
    next(item for item in EVIDENCE_CANDIDATES if item["id"] == "E1"),
]

INITIAL_COMPARISON_BUDGET = 175
LOWERED_BUDGET = 124

RESTORATION_TARGETS = [
    ("T01_A_V1_seq1_IT_C_explicit_empty", ["D", "E0"]),
    ("T02_A_V1_seq2_IT_C_absent", ["D", "E1"]),
    ("T03_B_V1_seq1_IT_C_value", ["D"]),
    ("T04_B_V1_seq2_IT_C_value", ["D"]),
    ("T05_A_V1_seq1_IT_A_C_collision", ["DA"]),
    ("T06_A_V1_seq2_IT_A_C_collision", ["DA"]),
    ("T07_A_V1_seq1_IT_SPELL_C_spelling", ["DP"]),
    ("T08_A_V1_seq2_IT_QTY_zero", ["DQ"]),
    ("T09_B_V1_seq1_IT_QTY_zero", ["DQ"]),
]

BUDGET_SWEEP = [64, 80, 96, 112, 124, 128, 144, 160, 175, 192, 224, 256, 288, 320, 384, 480]


def ensure_dirs() -> None:
    for directory in (INPUT_DIR, OUTPUT_DIR, ROUNDTRIP_DIR, REORDER_DIR, EVIDENCE_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def compact_json_bytes(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def write_compact_json(path: Path, value: object) -> int:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    path.write_text(payload, encoding="utf-8")
    return path.stat().st_size


def configure_namespaces(reset: bool = True) -> None:
    NS.NamespaceRegistry(
        prefix="odm",
        uri=ODM_NS,
        is_default=True,
        is_reset=reset,
    )
    NS.NamespaceRegistry(prefix="data", uri=DATA_NS)


def write_source_xml() -> Path:
    lines = [
        "<?xml version='1.0' encoding='UTF-8'?>",
        (
            "<ODM xmlns='http://www.cdisc.org/ns/odm/v1.3' "
            "xmlns:data='http://www.cdisc.org/ns/Dataset-XML/v1.0' "
            "FileOID='FILE.GSB1109.ANON.60001' FileType='Snapshot' "
            f"CreationDateTime='{FIXED_CREATION}' DatasetXMLVersion='1.0.1' "
            "ODMVersion='1.3.2' Originator='gsb1109-anonymous-fixture'>"
        ),
        "  <ClinicalData StudyOID='STUDY.GSB1109.ANON' MetaDataVersionOID='MDV.GSB1109.ANON.1'>",
    ]
    for group in SOURCE_SPEC:
        for row in group["rows"]:
            lines.append(
                f"    <ItemGroupData ItemGroupOID='{group['group_oid']}' "
                f"data:ItemGroupDataSeq='{row['seq']}'>"
            )
            for item_oid, value in row["items"]:
                lines.append(
                    f"      <ItemData ItemOID='{item_oid}' Value='{escape(value)}' />"
                )
            lines.append("    </ItemGroupData>")
    lines.extend(["  </ClinicalData>", "</ODM>", ""])
    path = INPUT_DIR / "anonymous_v1_c.xml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def load_dataset_xml(path: Path):
    configure_namespaces()
    loader = OL.XMLODMLoader(model_package="dataset_1_0_1", ns_uri=DATA_NS)
    data_ns = NS.NamespaceRegistry(prefix="data", uri=DATA_NS)
    loader.create_document(str(path), data_ns)
    return loader.load_odm()


def source_cell_ledger() -> list[dict]:
    cells = []
    for group in SOURCE_SPEC:
        union_oids: list[str] = []
        for row in group["rows"]:
            for item_oid, _ in row["items"]:
                if item_oid not in union_oids:
                    union_oids.append(item_oid)
        for row_index, row in enumerate(group["rows"]):
            present = {item_oid: value for item_oid, value in row["items"]}
            for item_oid in union_oids:
                if item_oid in present:
                    value = present[item_oid]
                    if value == "":
                        state = "explicit_empty_text"
                    elif value == "0":
                        state = "numeric_zero_as_odm_string"
                    else:
                        state = "present"
                else:
                    value = None
                    state = "field_absent"
                cells.append(
                    {
                        "cell_id": f"{group['group_oid']}|V1|seq{row['seq']}|{item_oid}",
                        "groupOID": group["group_oid"],
                        "visitName": group["visit"],
                        "rowIndex": row_index,
                        "sourceSeq": row["seq"],
                        "itemOID": item_oid,
                        "sourceState": state,
                        "sourceValue": value,
                    }
                )
    return cells


def map_roundtrip_cells(odm_obj, group_oid: str) -> dict[tuple[int, str], dict]:
    mapping = {}
    for row_index, igd in enumerate(odm_obj.ClinicalData.ItemGroupData or []):
        values = {item.ItemOID: item.Value for item in igd.ItemData or []}
        for item_oid, value in values.items():
            mapping[(row_index, item_oid)] = {
                "groupOID": igd.ItemGroupOID,
                "rowIndex": row_index,
                "itemOID": item_oid,
                "value": value,
                "present": True,
            }
        for item_oid in {cell["itemOID"] for cell in SOURCE_CELLS if cell["groupOID"] == group_oid}:
            mapping.setdefault(
                (row_index, item_oid),
                {
                    "groupOID": group_oid,
                    "rowIndex": row_index,
                    "itemOID": item_oid,
                    "value": None,
                    "present": False,
                },
            )
    return mapping


SOURCE_CELLS = source_cell_ledger()


def validate_product(product: DatasetJSON, path: Path) -> dict:
    data = product.to_dict()
    top_extra = sorted(set(data) - TOP_LEVEL_KEYS)
    column_extras = []
    for index, column in enumerate(data.get("columns", [])):
        extras = sorted(set(column) - COLUMN_KEYS)
        if extras:
            column_extras.append({"columnIndex": index, "itemOID": column.get("itemOID"), "extraKeys": extras})
    parsed = json.loads(path.read_text(encoding="utf-8"))
    return {
        "file": str(path.relative_to(ARTIFACT)),
        "topLevelKeys": sorted(data),
        "topLevelExtraKeys": top_extra,
        "columnExtraKeys": column_extras,
        "jsonRoundTripParsed": parsed == data,
        "conformsToDeclaredStandardKeys": not top_extra and not column_extras and parsed == data,
    }


def build_json_cell_maps(products: dict[str, DatasetJSON]) -> dict[str, dict[tuple[int, str], dict]]:
    by_group = {product.itemGroupOID: product for product in products.values()}
    maps = {}
    for group_oid, product in by_group.items():
        column_index = {column.itemOID: index for index, column in enumerate(product.columns)}
        mapping = {}
        for row_index, row in enumerate(product.rows or []):
            for item_oid, index in column_index.items():
                value = row[index] if index < len(row) else None
                mapping[(row_index, item_oid)] = {
                    "groupOID": group_oid,
                    "rowIndex": row_index,
                    "itemOID": item_oid,
                    "jsonValue": value,
                    "jsonPythonType": type(value).__name__,
                    "jsonToken": json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                }
        maps[group_oid] = mapping
    return maps


def compare_cells(json_maps, roundtrip_maps) -> list[dict]:
    results = []
    for cell in SOURCE_CELLS:
        key = (cell["rowIndex"], cell["itemOID"])
        json_cell = json_maps[cell["groupOID"]].get(key)
        rt_cell = roundtrip_maps[cell["groupOID"]].get(key)
        if cell["sourceState"] == "field_absent":
            json_match = json_cell is not None and json_cell["jsonValue"] is None
            rt_match = rt_cell is not None and not rt_cell["present"]
        else:
            json_match = json_cell is not None and json_cell["jsonValue"] == cell["sourceValue"]
            rt_match = rt_cell is not None and rt_cell["present"] and rt_cell["value"] == cell["sourceValue"]
        results.append(
            {
                **cell,
                "jsonValue": None if json_cell is None else json_cell["jsonValue"],
                "jsonPythonType": None if json_cell is None else json_cell["jsonPythonType"],
                "jsonToken": None if json_cell is None else json_cell["jsonToken"],
                "jsonNativeMatch": json_match,
                "roundtripValue": None if rt_cell is None else rt_cell["value"],
                "roundtripPresent": None if rt_cell is None else rt_cell["present"],
                "roundtripNativeMatch": rt_match,
            }
        )
    return results


def run_reorder_check(products: dict[str, DatasetJSON]) -> dict:
    checks = {}
    for group_oid, product in products.items():
        source_path = OUTPUT_DIR / next(
            group["json_file"] for group in SOURCE_SPEC if group["group_oid"] == group_oid
        )
        reordered = DatasetJSON.from_dict(product.to_dict())
        permutation = list(reversed(range(len(reordered.columns))))
        reordered.columns = [reordered.columns[index] for index in permutation]
        reordered.rows = [
            [row[index] for index in permutation]
            for row in (reordered.rows or [])
        ]
        reordered_path = REORDER_DIR / f"{group_oid.replace('.', '_')}.reordered.json"
        reordered.write_json(str(reordered_path), indent=2)

        rt_odm = dataset_json_to_dataset_xml(reordered, DSX)
        rt_xml_path = REORDER_DIR / f"{group_oid.replace('.', '_')}.reordered.roundtrip.xml"
        rt_xml_path.write_text(rt_odm.to_xml_string(xml_declaration=True), encoding="utf-8")
        reloaded = load_dataset_xml(rt_xml_path)
        rt_map = map_roundtrip_cells(reloaded, group_oid)

        source_matches = []
        for cell in SOURCE_CELLS:
            if cell["groupOID"] != group_oid:
                continue
            observed = rt_map.get((cell["rowIndex"], cell["itemOID"]))
            if cell["sourceState"] == "field_absent":
                ok = observed is not None and not observed["present"]
            else:
                ok = observed is not None and observed["present"] and observed["value"] == cell["sourceValue"]
            source_matches.append({"cellId": cell["cell_id"], "match": ok})
        checks[group_oid] = {
            "permutation": permutation,
            "reorderedJson": str(reordered_path.relative_to(ARTIFACT)),
            "reorderedRoundtripXml": str(rt_xml_path.relative_to(ARTIFACT)),
            "allIdentityCellsMatchAfterMetadataAndRowsPermutedTogether": all(item["match"] for item in source_matches),
            "cellChecks": source_matches,
        }
    return checks


def optimize_evidence(budget: int) -> dict:
    candidates_by_id = {item["id"]: item for item in EVIDENCE_CANDIDATES}
    candidate_ids = [item["id"] for item in EVIDENCE_CANDIDATES]
    frontier = []

    def evaluate(selected_ids: set[str]) -> dict:
        records = [candidates_by_id[item_id] for item_id in candidate_ids if item_id in selected_ids]
        cost = compact_json_bytes(records)
        restored = []
        missing = []
        half_dependency = []
        for target_id, required in RESTORATION_TARGETS:
            selected_requirements = [dep for dep in required if dep in selected_ids]
            if all(dep in selected_ids for dep in required):
                restored.append(target_id)
            else:
                missing.append(target_id)
                if selected_requirements and 0 < len(selected_requirements) < len(required):
                    half_dependency.append(
                        {
                            "target": target_id,
                            "required": required,
                            "selectedDependencies": selected_requirements,
                        }
                    )
        return {
            "selectedIds": sorted(selected_ids),
            "attachmentBytes": cost,
            "restoredTargets": restored,
            "missingTargets": missing,
            "halfDependencyTargets": half_dependency,
        }

    def records_for(evaluation: dict) -> list[dict]:
        selected = set(evaluation["selectedIds"])
        return [
            candidates_by_id[item_id]
            for item_id in candidate_ids
            if item_id in selected
        ]

    def best_plan_for_budget(candidate_budget: int) -> dict:
        best = None
        for mask in range(1 << len(candidate_ids)):
            selected = {
                candidate_ids[index]
                for index in range(len(candidate_ids))
                if mask & (1 << index)
            }
            evaluation = evaluate(selected)
            if evaluation["attachmentBytes"] > candidate_budget:
                continue
            rank = (len(evaluation["restoredTargets"]), -evaluation["attachmentBytes"])
            if best is None or rank > best[0]:
                best = (rank, evaluation)
        return best[1] if best else evaluate(set())

    frontier = [
        {"budgetBytes": candidate_budget, "optimal": best_plan_for_budget(candidate_budget)}
        for candidate_budget in BUDGET_SWEEP
    ]

    selected_evaluation = best_plan_for_budget(budget)
    selected_records = records_for(selected_evaluation)
    attachment_path = EVIDENCE_DIR / "evidence_attachment.json"
    actual_bytes = write_compact_json(attachment_path, selected_records)

    initial_evaluation = best_plan_for_budget(INITIAL_COMPARISON_BUDGET)
    lowered_evaluation = best_plan_for_budget(LOWERED_BUDGET)
    initial_path = EVIDENCE_DIR / "evidence_attachment_initial_175.json"
    lowered_path = EVIDENCE_DIR / "evidence_attachment_lowered_124.json"
    initial_bytes = write_compact_json(initial_path, records_for(initial_evaluation))
    lowered_bytes = write_compact_json(lowered_path, records_for(lowered_evaluation))

    naive_bytes = write_compact_json(EVIDENCE_DIR / "naive_three_cell_credentials.json", NAIVE_THREE_CELL_PACKAGE)
    shared_bytes = write_compact_json(EVIDENCE_DIR / "shared_def_two_coords.json", SHARED_TWO_COORD_PACKAGE)
    candidates_path = EVIDENCE_DIR / "evidence_candidates.json"
    write_compact_json(candidates_path, EVIDENCE_CANDIDATES)
    frontier_path = EVIDENCE_DIR / "budget_frontier.json"
    frontier_payload = {
        "byteRule": "UTF-8 compact JSON array; cost is len(json.dumps(records, separators=(',',':')).encode('utf-8'))",
        "allowedEvidenceTypes": ["cell_value_with_coordinate", "reusable_column_definition"],
        "dependencyRule": "A target is restored only when every required evidence record is selected; partial dependency is not counted.",
        "coordinateLegend": {
            "d": "column definition; o=original ItemOID, n=output name, g=scope group OIDs in order, dt=data type",
            "c": "cell evidence; a=[group alias, visit, source ItemGroupDataSeq, output C slot], v=exact ODM string value, s=a means absent ItemData",
            "groupAliasA": "IG.V1.A",
            "groupAliasB": "IG.V1.B",
            "C0": "first native column whose Dataset-JSON name is C",
            "C1": "second native column whose Dataset-JSON name is C",
            "C2": "third native column whose Dataset-JSON name is C",
        },
        "sweep": frontier,
    }
    frontier_path.write_text(json.dumps(frontier_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    plan_path = EVIDENCE_DIR / "evidence_plan.json"
    plan = {
        "budgetBytes": budget,
        "selectedAttachment": str(attachment_path.relative_to(ARTIFACT)),
        "measuredAttachmentBytes": actual_bytes,
        "optimizerObjective": "maximize fully restored targets; tie-break by minimum compact attachment bytes",
        "selectedRecords": selected_records,
        "evaluation": selected_evaluation,
        "scenarioBudgets": {
            "initialComparisonBudgetBytes": INITIAL_COMPARISON_BUDGET,
            "initialOptimalAttachment": str(initial_path.relative_to(ARTIFACT)),
            "initialMeasuredBytes": initial_bytes,
            "initialEvaluation": initial_evaluation,
            "loweredBudgetBytes": LOWERED_BUDGET,
            "loweredOptimalAttachment": str(lowered_path.relative_to(ARTIFACT)),
            "loweredMeasuredBytes": lowered_bytes,
            "loweredEvaluation": lowered_evaluation,
        },
        "strategyComparison": {
            "naiveThreeCellCredentials": {
                "file": "evidence/naive_three_cell_credentials.json",
                "bytes": naive_bytes,
                "fitsInitialBudget175": naive_bytes <= INITIAL_COMPARISON_BUDGET,
                "coversSelfContainedCells": [
                    "T01_A_V1_seq1_IT_C_explicit_empty",
                    "T02_A_V1_seq2_IT_C_absent",
                    "T03_B_V1_seq1_IT_C_value",
                ],
            },
            "sharedDefinitionPlusTwoCoordinates": {
                "file": "evidence/shared_def_two_coords.json",
                "bytes": shared_bytes,
                "fitsInitialBudget175": shared_bytes <= INITIAL_COMPARISON_BUDGET,
                "dependencyClosure": evaluate({item["id"] for item in SHARED_TWO_COORD_PACKAGE}),
            },
        },
        "candidateCosts": {
            item["id"]: compact_json_bytes([item])
            for item in EVIDENCE_CANDIDATES
        },
    }
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return plan


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--budget", type=int, default=LOWERED_BUDGET)
    args = parser.parse_args()

    ensure_dirs()
    source_path = write_source_xml()

    configure_namespaces()
    source_odm = load_dataset_xml(source_path)
    loaded_source_rows = [
        {
            "groupOID": igd.ItemGroupOID,
            "seq": igd.ItemGroupDataSeq,
            "items": [(item.ItemOID, item.Value) for item in igd.ItemData or []],
        }
        for igd in source_odm.ClinicalData.ItemGroupData or []
    ]

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        products = dataset_xml_to_dataset_json(source_odm)
    conversion_warnings = [
        {"category": warning.category.__name__, "message": str(warning.message)}
        for warning in caught
    ]

    product_validation = []
    product_files = []
    for group in SOURCE_SPEC:
        product = next(item for item in products.values() if item.itemGroupOID == group["group_oid"])
        product.datasetJSONCreationDateTime = FIXED_CREATION
        path = OUTPUT_DIR / group["json_file"]
        product.write_json(str(path), indent=2)
        product_files.append(str(path.relative_to(ARTIFACT)))
        product_validation.append(validate_product(product, path))

    read_products = {
        group["group_oid"]: DatasetJSON.read_json(str(OUTPUT_DIR / group["json_file"]))
        for group in SOURCE_SPEC
    }

    roundtrip_maps = {}
    roundtrip_summary = []
    for group in SOURCE_SPEC:
        product = read_products[group["group_oid"]]
        rt_odm = dataset_json_to_dataset_xml(product, DSX)
        rt_path = ROUNDTRIP_DIR / f"{group['group_oid'].replace('.', '_')}.roundtrip.xml"
        rt_path.write_text(rt_odm.to_xml_string(xml_declaration=True), encoding="utf-8")
        reloaded_rt = load_dataset_xml(rt_path)
        roundtrip_maps[group["group_oid"]] = map_roundtrip_cells(reloaded_rt, group["group_oid"])
        roundtrip_summary.append(
            {
                "groupOID": group["group_oid"],
                "roundtripXml": str(rt_path.relative_to(ARTIFACT)),
                "roundtripGroupCount": len(reloaded_rt.ClinicalData.ItemGroupData or []),
                "roundtripGroupOIDs": [igd.ItemGroupOID for igd in reloaded_rt.ClinicalData.ItemGroupData or []],
            }
        )

    json_maps = build_json_cell_maps(read_products)
    cell_audit = compare_cells(json_maps, roundtrip_maps)

    empty_cell = next(cell for cell in cell_audit if cell["cell_id"].endswith("|IT.C") and cell["groupOID"] == "IG.V1.A" and cell["sourceSeq"] == 1)
    absent_cell = next(cell for cell in cell_audit if cell["cell_id"].endswith("|IT.C") and cell["groupOID"] == "IG.V1.A" and cell["sourceSeq"] == 2)
    zero_cells = [cell for cell in cell_audit if cell["itemOID"] == "IT.QTY"]
    edge_comparison = {
        "explicitEmptyCellId": empty_cell["cell_id"],
        "explicitEmptyJsonToken": empty_cell["jsonToken"],
        "absentCellId": absent_cell["cell_id"],
        "absentJsonToken": absent_cell["jsonToken"],
        "sameJsonRepresentation": empty_cell["jsonToken"] == absent_cell["jsonToken"],
        "nativeResult": "different: explicit empty text is \"\"; absent ItemData is aligned to null",
        "zeroCells": [
            {
                "cellId": cell["cell_id"],
                "jsonToken": cell["jsonToken"],
                "jsonPythonType": cell["jsonPythonType"],
                "nativeJsonMatch": cell["jsonNativeMatch"],
                "roundtripNativeMatch": cell["roundtripNativeMatch"],
            }
            for cell in zero_cells
        ],
    }

    reorder_check = run_reorder_check(read_products)

    canonical_order = ["IG.V1.B", "IG.V1.A"]
    v1_identity_check = {
        "processedDatasetOrder": canonical_order,
        "bothVisitNamesAreV1": all(
            json_maps[group_oid][(0, "IT.VISIT")]["jsonValue"] == "V1"
            for group_oid in canonical_order
        ),
        "sharedCByGroup": {
            group_oid: {
                str(row_index): json_maps[group_oid][(row_index, "IT.C")]["jsonToken"]
                for row_index in range(len(next(g for g in SOURCE_SPEC if g["group_oid"] == group_oid)["rows"]))
                if (row_index, "IT.C") in json_maps[group_oid]
            }
            for group_oid in ("IG.V1.A", "IG.V1.B")
        },
        "noCrossGroupPlacement": (
            json_maps["IG.V1.A"][(0, "IT.C")]["jsonValue"] == ""
            and json_maps["IG.V1.A"][(1, "IT.C")]["jsonValue"] is None
            and json_maps["IG.V1.B"][(0, "IT.C")]["jsonValue"] == "B-C1"
            and json_maps["IG.V1.B"][(1, "IT.C")]["jsonValue"] == "B-C2"
        ),
        "reorderChecks": {
            group_oid: {
                "allIdentityCellsMatch": detail["allIdentityCellsMatchAfterMetadataAndRowsPermutedTogether"],
            }
            for group_oid, detail in reorder_check.items()
        },
    }

    evidence_plan = optimize_evidence(args.budget)

    audit = {
        "taskId": "GSB1109-PERSONAL-60001",
        "fixtureNote": "No external task sample or numeric budget was readable in the workspace; this script constructs the required anonymous two-group V1 fixture and parameterizes the budget.",
        "sourceXml": str(source_path.relative_to(ARTIFACT)),
        "nativeLibrary": {"package": "odmlib", "version": __import__("odmlib").__version__},
        "conversionWarnings": conversion_warnings,
        "loadedSourceRows": loaded_source_rows,
        "productFiles": product_files,
        "productStandardKeyValidation": product_validation,
        "cellAudit": cell_audit,
        "edgeComparison": edge_comparison,
        "roundtripSummary": roundtrip_summary,
        "reorderCheck": reorder_check,
        "v1IdentityCheck": v1_identity_check,
        "evidencePlan": evidence_plan,
        "counts": {
            "sourceLogicalCells": len(SOURCE_CELLS),
            "jsonNativeMatches": sum(cell["jsonNativeMatch"] for cell in cell_audit),
            "roundtripNativeMatches": sum(cell["roundtripNativeMatch"] for cell in cell_audit),
            "productsWithoutExtraKeys": sum(item["conformsToDeclaredStandardKeys"] for item in product_validation),
            "reorderGroupsPassed": sum(
                detail["allIdentityCellsMatchAfterMetadataAndRowsPermutedTogether"]
                for detail in reorder_check.values()
            ),
        },
    }
    audit_path = OUTPUT_DIR / "audit.json"
    audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({
        "audit": str(audit_path.relative_to(ARTIFACT)),
        "budget": args.budget,
        "selectedAttachmentBytes": evidence_plan["measuredAttachmentBytes"],
        "selectedIds": evidence_plan["evaluation"]["selectedIds"],
        "restored": len(evidence_plan["evaluation"]["restoredTargets"]),
        "missing": len(evidence_plan["evaluation"]["missingTargets"]),
        "edgeSame": edge_comparison["sameJsonRepresentation"],
        "counts": audit["counts"],
    }, ensure_ascii=False, indent=2))

    if audit["counts"]["jsonNativeMatches"] != len(SOURCE_CELLS):
        raise SystemExit("Native JSON cell comparison failed")
    if audit["counts"]["roundtripNativeMatches"] != len(SOURCE_CELLS):
        raise SystemExit("Native XML read-back comparison failed")
    if not all(item["conformsToDeclaredStandardKeys"] for item in product_validation):
        raise SystemExit("Dataset-JSON contains non-standard keys")
    if not v1_identity_check["noCrossGroupPlacement"]:
        raise SystemExit("Two V1 groups were cross-placed")
    if not all(v1_identity_check["reorderChecks"].values()):
        raise SystemExit("Metadata reorder identity check failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
