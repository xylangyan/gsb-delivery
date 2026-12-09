"""Deterministic scenario generator for the GSB1109-62357 archive task.

Builds a complete case directory containing:

* two Define-XML contracts (Contract A = Define-XML 2.0, Contract B =
  Define-XML 2.1) with the same-named ``ControlFlag`` collision across two
  tables, an explicitly blank control item, approved conversion methods
  with document/page clauses and range checks;
* ``summaries.jsonl`` with the narrative measurement pairs (confirmed,
  multiple-candidates, no-common-explanation) plus a configurable number of
  scale rows (default 120,000) partitioned into signed batches;
* ``signatures.jsonl`` ledger where the three story batches carry
  deliberately invalid first sign-offs and every scale batch has a valid
  digest-bound signature;
* ``signature_corrections.jsonl`` with the three valid late replacement
  signatures;
* ``case.json`` manifest with the expected verdict counts and candidate
  grid.

The generator doubles as executable documentation of the canonical case
layout consumed by :mod:`odmlib.archive.runner`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from .signatures import build_signature_record
from .sources import digest_rows

QUESTION_ID = "GSB1109-PERSONAL-62357"
CONTRACT_A = "contract_a"
CONTRACT_B = "contract_b"

BATCH_CONFIRM = "BATCH-STORY-CONFIRM"
BATCH_AMBIG = "BATCH-STORY-AMBIG"
BATCH_CONTRA = "BATCH-STORY-CONTRA"
STORY_BATCHES = [BATCH_CONFIRM, BATCH_AMBIG, BATCH_CONTRA]
CORRECTED_SIGNATURE_IDS = [
    "SIG-STORY-CONFIRM-R2",
    "SIG-STORY-AMBIG-R2",
    "SIG-STORY-CONTRA-R2",
]

CONTRACT_A_XML = '''<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3"
     xmlns:xlink="http://www.w3.org/1999/xlink"
     xmlns:def="http://www.cdisc.org/ns/def/v2.0"
     FileType="Snapshot" ODMVersion="1.3.2"
     FileOID="ARC.CA.DEFINE20" CreationDateTime="2026-12-01T09:00:00+08:00"
     Originator="GSB Archive Desk">
  <Study OID="STDY.GSB62357">
    <GlobalVariables>
      <StudyName>GSB1109-62357 Archive Reconciliation Study</StudyName>
      <StudyDescription>Contract A: Define-XML 2.0 contract for the shared measurement batch.</StudyDescription>
      <ProtocolName>GSB-62357</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.ARC.CA" Name="Contract A Define-XML 2.0" def:DefineVersion="2.0.0" def:StandardName="SDTM" def:StandardVersion="3.1.2">
      <def:leaf ID="LF.CONV.GLU" xlink:href="approved-conversions.pdf">
        <def:title>Approved conversion table CV-MGDL-MMOL</def:title>
      </def:leaf>
      <def:leaf ID="LF.CONV.TEMP" xlink:href="approved-conversions.pdf">
        <def:title>Approved conversion table CV-F-C temperature</def:title>
      </def:leaf>
      <def:leaf ID="LF.CRF.LB" xlink:href="crf-lb.pdf">
        <def:title>Laboratory CRF pages</def:title>
      </def:leaf>
      <ItemGroupDef OID="IG.LB" Name="Laboratory Results" Repeating="Yes" def:Structure="One Record Per Subject Per Visit Per Parameter" def:Class="FINDINGS" def:ArchiveLocationID="LF.LB">
        <Description><TranslatedText xml:lang="en">Laboratory measurements under Contract A (Define-XML 2.0).</TranslatedText></Description>
        <ItemRef ItemOID="IT.LB.STUDYID" OrderNumber="1" Mandatory="Yes"/>
        <ItemRef ItemOID="IT.LB.GLU" OrderNumber="2" Mandatory="Yes" MethodOID="MT.CONV.GLU"/>
        <ItemRef ItemOID="IT.LB.RVAL" OrderNumber="3" Mandatory="Yes"/>
        <ItemRef ItemOID="IT.LB.CTRLFL" OrderNumber="4" Mandatory="No"/>
        <ItemRef ItemOID="IT.LB.BLANKCTRL" OrderNumber="5" Mandatory="No"/>
        <def:leaf ID="LF.LB" xlink:href="lb-contract-a.xpt">
          <def:title>Laboratory dataset Contract A</def:title>
        </def:leaf>
      </ItemGroupDef>
      <ItemGroupDef OID="IG.VS" Name="Vital Signs" Repeating="Yes" def:Structure="One Record Per Subject Per Visit Per Parameter" def:Class="FINDINGS" def:ArchiveLocationID="LF.VS">
        <Description><TranslatedText xml:lang="en">Vital signs table holding a same-named ControlFlag item distinct from the laboratory one.</TranslatedText></Description>
        <ItemRef ItemOID="IT.VS.TEMP" OrderNumber="1" Mandatory="Yes" MethodOID="MT.CONV.TEMP"/>
        <ItemRef ItemOID="IT.VS.CTRLFL" OrderNumber="2" Mandatory="No"/>
        <def:leaf ID="LF.VS" xlink:href="vs-contract-a.xpt">
          <def:title>Vital signs dataset Contract A</def:title>
        </def:leaf>
      </ItemGroupDef>
      <ItemDef OID="IT.LB.STUDYID" Name="STUDYID" DataType="text" Length="12" SASFieldName="STUDYID">
        <Description><TranslatedText xml:lang="en">Study identifier.</TranslatedText></Description>
      </ItemDef>
      <ItemDef OID="IT.LB.GLU" Name="GLU" DataType="integer" Length="6" SASFieldName="LBGLU">
        <Description><TranslatedText xml:lang="en">Glucose recorded in mg/dL under Contract A. Approved relation CV-MGDL-MMOL converts to mmol/L (factor 1/18).</TranslatedText></Description>
        <def:Origin Type="Collected">
          <def:DocumentRef leafID="LF.CRF.LB">
            <def:PDFPageRef Type="PhysicalRef" PageRefs="42"/>
          </def:DocumentRef>
        </def:Origin>
      </ItemDef>
      <ItemDef OID="IT.LB.RVAL" Name="RVAL" DataType="integer" Length="6" SASFieldName="LBRVAL">
        <Description><TranslatedText xml:lang="en">Generic numeric result used by the scale rows; integer canonical value.</TranslatedText></Description>
        <def:Origin Type="Collected"/>
      </ItemDef>
      <ItemDef OID="IT.LB.CTRLFL" Name="ControlFlag" DataType="integer" Length="1" SASFieldName="LBCTRLFL">
        <Description><TranslatedText xml:lang="en">Laboratory QC control flag with allowed values 0 (pass) and 1 (flag). Same display name as IT.VS.CTRLFL but a different ItemRef and range.</TranslatedText></Description>
        <def:Origin Type="Assigned"/>
      </ItemDef>
      <ItemDef OID="IT.LB.BLANKCTRL" Name="BlankControl" DataType="text" Length="200" SASFieldName="LBBLANK">
        <Description><TranslatedText xml:lang="en">Explicitly blank control note. An empty field is a recorded blank state and must not be treated as a missing receipt or borrowed from another table.</TranslatedText></Description>
        <def:Origin Type="Collected"/>
      </ItemDef>
      <ItemDef OID="IT.VS.TEMP" Name="TEMP" DataType="integer" Length="3" SASFieldName="VSTEMPF">
        <Description><TranslatedText xml:lang="en">Body temperature recorded in degrees Fahrenheit under Contract A. Approved relation CV-F-C converts to degrees Celsius: (F-32)*5/9.</TranslatedText></Description>
        <def:Origin Type="Collected">
          <def:DocumentRef leafID="LF.CRF.LB">
            <def:PDFPageRef Type="PhysicalRef" PageRefs="57"/>
          </def:DocumentRef>
        </def:Origin>
      </ItemDef>
      <ItemDef OID="IT.VS.CTRLFL" Name="ControlFlag" DataType="integer" Length="3" SASFieldName="VSCTRLFL">
        <Description><TranslatedText xml:lang="en">Vital-signs control code in the possible range 10-20. Same display name as IT.LB.CTRLFL; resolution must use ItemRef IT.VS.CTRLFL in table IG.VS.</TranslatedText></Description>
        <def:Origin Type="Assigned"/>
      </ItemDef>
      <MethodDef OID="MT.CONV.GLU" Name="Approved glucose conversion mg/dL to mmol/L" Type="Computation">
        <Description><TranslatedText xml:lang="en">Approved conversion relation CV-MGDL-MMOL version 1.</TranslatedText></Description>
        <FormalExpression Context="ApprovedConversionRegistry">canonical_mmol_per_L = raw_mg_per_dL * (1/18)</FormalExpression>
        <def:DocumentRef leafID="LF.CONV.GLU">
          <def:PDFPageRef Type="NamedDestination" PageRefs="ConversionTable.Glucose"/>
        </def:DocumentRef>
      </MethodDef>
      <MethodDef OID="MT.CONV.TEMP" Name="Approved temperature conversion Fahrenheit to Celsius" Type="Computation">
        <Description><TranslatedText xml:lang="en">Approved conversion relation CV-F-C version 1.</TranslatedText></Description>
        <FormalExpression Context="ApprovedConversionRegistry">canonical_degC = raw_degF * (5/9) + (-160/9)</FormalExpression>
        <def:DocumentRef leafID="LF.CONV.TEMP">
          <def:PDFPageRef Type="NamedDestination" PageRefs="ConversionTable.Temperature"/>
        </def:DocumentRef>
      </MethodDef>
      <def:WhereClauseDef OID="WC.LB.GLU.RANGE">
        <RangeCheck Comparator="GE" SoftHard="Soft" def:ItemOID="IT.LB.GLU"><CheckValue>0</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE" SoftHard="Soft" def:ItemOID="IT.LB.GLU"><CheckValue>1000</CheckValue></RangeCheck>
      </def:WhereClauseDef>
      <def:WhereClauseDef OID="WC.LB.CTRLFL.RANGE">
        <RangeCheck Comparator="IN" SoftHard="Soft" def:ItemOID="IT.LB.CTRLFL"><CheckValue>0</CheckValue><CheckValue>1</CheckValue></RangeCheck>
      </def:WhereClauseDef>
      <def:WhereClauseDef OID="WC.VS.TEMP.RANGE">
        <RangeCheck Comparator="GE" SoftHard="Soft" def:ItemOID="IT.VS.TEMP"><CheckValue>95</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE" SoftHard="Soft" def:ItemOID="IT.VS.TEMP"><CheckValue>107</CheckValue></RangeCheck>
      </def:WhereClauseDef>
      <def:WhereClauseDef OID="WC.VS.CTRLFL.RANGE">
        <RangeCheck Comparator="GE" SoftHard="Soft" def:ItemOID="IT.VS.CTRLFL"><CheckValue>10</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE" SoftHard="Soft" def:ItemOID="IT.VS.CTRLFL"><CheckValue>20</CheckValue></RangeCheck>
      </def:WhereClauseDef>
    </MetaDataVersion>
  </Study>
</ODM>
'''

CONTRACT_B_XML = '''<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3"
     xmlns:xlink="http://www.w3.org/1999/xlink"
     xmlns:def="http://www.cdisc.org/ns/def/v2.1"
     FileType="Snapshot" ODMVersion="1.3.2" def:Context="Other"
     FileOID="ARC.CB.DEFINE21" CreationDateTime="2026-12-02T10:30:00+08:00"
     Originator="GSB Archive Desk">
  <Study OID="STDY.GSB62357">
    <GlobalVariables>
      <StudyName>GSB1109-62357 Archive Reconciliation Study</StudyName>
      <StudyDescription>Contract B: Define-XML 2.1 contract for the same shared measurement batch.</StudyDescription>
      <ProtocolName>GSB-62357</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.ARC.CB" Name="Contract B Define-XML 2.1" def:DefineVersion="2.1.0">
      <def:Standards>
        <def:Standard OID="STD.SDTM" Name="SDTMIG" Type="IG" Version="3.3" Status="Final"/>
      </def:Standards>
      <ItemGroupDef OID="IG.LB" Name="Laboratory Results SI" Repeating="Yes" def:Structure="One Record Per Subject Per Visit Per Parameter" def:ArchiveLocationID="LF.LB.B">
        <def:Class Name="FINDINGS"/>
        <Description><TranslatedText xml:lang="en">Laboratory measurements under Contract B (Define-XML 2.1), SI units.</TranslatedText></Description>
        <ItemRef ItemOID="IT.LB.GLU.MMOL" OrderNumber="2" Mandatory="Yes" MethodOID="MT.CONV.GLU.B"/>
        <ItemRef ItemOID="IT.LB.RVAL2" OrderNumber="3" Mandatory="Yes"/>
        <def:leaf ID="LF.LB.B" xlink:href="lb-contract-b.xpt">
          <def:title>Laboratory dataset Contract B (SI units)</def:title>
        </def:leaf>
      </ItemGroupDef>
      <ItemGroupDef OID="IG.VS" Name="Vital Signs SI" Repeating="Yes" def:Structure="One Record Per Subject Per Visit Per Parameter" def:ArchiveLocationID="LF.VS.B">
        <def:Class Name="FINDINGS"/>
        <Description><TranslatedText xml:lang="en">Vital signs under Contract B in degrees Celsius.</TranslatedText></Description>
        <ItemRef ItemOID="IT.VS.TEMP.C" OrderNumber="1" Mandatory="Yes"/>
        <def:leaf ID="LF.VS.B" xlink:href="vs-contract-b.xpt">
          <def:title>Vital signs dataset Contract B (Celsius)</def:title>
        </def:leaf>
      </ItemGroupDef>
      <ItemDef OID="IT.LB.GLU.MMOL" Name="GLUC" DataType="float" Length="6" SignificantDigits="2" def:DisplayFormat="6.2" SASFieldName="LBGLU">
        <Description><TranslatedText xml:lang="en">Glucose in mmol/L under Contract B; identity relation CV-MMOL-IDENT keeps the approved canonical SI value.</TranslatedText></Description>
        <def:Origin Type="Collected" Source="Investigator">
          <def:DocumentRef leafID="LF.CRF.LB.B">
            <def:PDFPageRef Type="PhysicalRef" PageRefs="44"/>
          </def:DocumentRef>
        </def:Origin>
      </ItemDef>
      <ItemDef OID="IT.LB.RVAL2" Name="ResultValue" DataType="float" Length="10" SignificantDigits="2" def:DisplayFormat="10.2" SASFieldName="LBRVAL">
        <Description><TranslatedText xml:lang="en">Generic numeric result in Contract B with two decimal places.</TranslatedText></Description>
        <def:Origin Type="Collected" Source="Vendor"/>
      </ItemDef>
      <ItemDef OID="IT.VS.TEMP.C" Name="TEMPC" DataType="integer" Length="2" SignificantDigits="0" SASFieldName="VSTEMPC">
        <Description><TranslatedText xml:lang="en">Body temperature in degrees Celsius under Contract B, recorded as whole degrees.</TranslatedText></Description>
        <def:Origin Type="Collected" Source="Investigator">
          <def:DocumentRef leafID="LF.CRF.VS.B">
            <def:PDFPageRef Type="PhysicalRef" PageRefs="61"/>
          </def:DocumentRef>
        </def:Origin>
      </ItemDef>
      <MethodDef OID="MT.CONV.GLU.B" Name="Approved glucose identity relation mmol/L" Type="Computation">
        <Description><TranslatedText xml:lang="en">Contract B already reports the canonical SI unit; conversion is identity CV-MMOL-IDENT.</TranslatedText></Description>
        <FormalExpression Context="ApprovedConversionRegistry">canonical_mmol_per_L = raw_mmol_per_L</FormalExpression>
      </MethodDef>
      <def:WhereClauseDef OID="WC.LB.GLU.MMOL.RANGE">
        <RangeCheck Comparator="GE" SoftHard="Soft" def:ItemOID="IT.LB.GLU.MMOL"><CheckValue>0</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE" SoftHard="Soft" def:ItemOID="IT.LB.GLU.MMOL"><CheckValue>55.6</CheckValue></RangeCheck>
      </def:WhereClauseDef>
      <def:WhereClauseDef OID="WC.VS.TEMP.C.RANGE">
        <RangeCheck Comparator="GE" SoftHard="Soft" def:ItemOID="IT.VS.TEMP.C"><CheckValue>35</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE" SoftHard="Soft" def:ItemOID="IT.VS.TEMP.C"><CheckValue>42</CheckValue></RangeCheck>
      </def:WhereClauseDef>
      <def:leaf ID="LF.CRF.LB.B" xlink:href="crf-lb-b.pdf"><def:title>Laboratory CRF pages Contract B</def:title></def:leaf>
      <def:leaf ID="LF.CRF.VS.B" xlink:href="crf-vs-b.pdf"><def:title>Vital signs CRF pages Contract B</def:title></def:leaf>
    </MetaDataVersion>
  </Study>
</ODM>
'''


def _conversion(conversion_id: str, factor: str = "1", offset: str = "0", method_oid: str = "") -> dict[str, Any]:
    data = {
        "conversion_id": conversion_id,
        "kind": "linear",
        "factor": factor,
        "offset": offset,
        "approved": True,
    }
    if method_oid:
        data["method_oid"] = method_oid
    return data


def _story_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def add(**kwargs: Any) -> None:
        kwargs.setdefault("seq", len(rows) + 1)
        kwargs.setdefault("row_id", kwargs.get("summary_id", f"S-STORY-{len(rows) + 1}"))
        rows.append(kwargs)

    add(
        summary_id="S-STORY-GLU-A", row_id="S-STORY-GLU-A", batch_id=BATCH_CONFIRM,
        measurement_id="M-STORY-GLU", contract_id=CONTRACT_A, define_version="2.0",
        table_oid="IG.LB", item_ref="IT.LB.GLU", item_name="GLU", item_kind="measurement",
        subject_id="S-62357-01", visit="V1", parameter="GLU",
        raw_value="180", raw_range=["0", "1000"],
        conversion=_conversion("CV-MGDL-MMOL", "1/18", "0", "MT.CONV.GLU"),
    )
    add(
        summary_id="S-STORY-GLU-B", row_id="S-STORY-GLU-B", batch_id=BATCH_CONFIRM,
        measurement_id="M-STORY-GLU", contract_id=CONTRACT_B, define_version="2.1",
        table_oid="IG.LB", item_ref="IT.LB.GLU.MMOL", item_name="GLUC", item_kind="measurement",
        subject_id="S-62357-01", visit="V1", parameter="GLU",
        raw_value="10.0", raw_range=["0", "55.6"],
        conversion=_conversion("CV-MMOL-IDENT", "1", "0", "MT.CONV.GLU.B"),
    )
    add(
        summary_id="S-STORY-BLANK-1", row_id="S-STORY-BLANK-1", batch_id=BATCH_CONFIRM,
        measurement_id=None, contract_id=CONTRACT_A, define_version="2.0",
        table_oid="IG.LB", item_ref="IT.LB.BLANKCTRL", item_name="BlankControl",
        item_kind="control", subject_id="S-62357-01", visit="V1", parameter="BLANKCTRL",
        raw_value="",
    )
    add(
        summary_id="S-STORY-BLANK-2", row_id="S-STORY-BLANK-2", batch_id=BATCH_CONFIRM,
        measurement_id=None, contract_id=CONTRACT_A, define_version="2.0",
        table_oid="IG.LB", item_ref="IT.LB.BLANKCTRL", item_name="BlankControl",
        item_kind="control", subject_id="S-62357-02", visit="V1", parameter="BLANKCTRL",
        raw_value="",
    )
    add(
        summary_id="S-STORY-CTRL-LB", row_id="S-STORY-CTRL-LB", batch_id=BATCH_CONFIRM,
        measurement_id=None, contract_id=CONTRACT_A, define_version="2.0",
        table_oid="IG.LB", item_ref="IT.LB.CTRLFL", item_name="ControlFlag",
        item_kind="control", subject_id="S-62357-01", visit="V1", parameter="CTRLFL",
        raw_value="0", raw_range=["0", "1"], conversion=_conversion("CV-IDENT-CTRL-LB"),
    )
    add(
        summary_id="S-STORY-CTRL-VS", row_id="S-STORY-CTRL-VS", batch_id=BATCH_CONFIRM,
        measurement_id=None, contract_id=CONTRACT_A, define_version="2.0",
        table_oid="IG.VS", item_ref="IT.VS.CTRLFL", item_name="ControlFlag",
        item_kind="control", subject_id="S-62357-01", visit="V1", parameter="CTRLFL",
        raw_value="17", raw_range=["10", "20"], conversion=_conversion("CV-IDENT-CTRL-VS"),
    )

    add(
        summary_id="S-STORY-TEMP-F", row_id="S-STORY-TEMP-F", batch_id=BATCH_AMBIG,
        measurement_id="M-STORY-TEMP-AMBIG", contract_id=CONTRACT_A, define_version="2.0",
        table_oid="IG.VS", item_ref="IT.VS.TEMP", item_name="TEMP", item_kind="measurement",
        subject_id="S-62357-03", visit="V1", parameter="TEMP",
        raw_value="99", raw_range=["95", "107"], candidate_step="0.5",
        conversion=_conversion("CV-F-C", "5/9", "-160/9", "MT.CONV.TEMP"),
    )
    add(
        summary_id="S-STORY-TEMP-C", row_id="S-STORY-TEMP-C", batch_id=BATCH_AMBIG,
        measurement_id="M-STORY-TEMP-AMBIG", contract_id=CONTRACT_B, define_version="2.1",
        table_oid="IG.VS", item_ref="IT.VS.TEMP.C", item_name="TEMPC", item_kind="measurement",
        subject_id="S-62357-03", visit="V1", parameter="TEMP",
        raw_value="37", raw_range=["35", "42"], candidate_step="0.5",
        conversion=_conversion("CV-C-IDENT"),
    )

    add(
        summary_id="S-STORY-GLU-BAD-A", row_id="S-STORY-GLU-BAD-A", batch_id=BATCH_CONTRA,
        measurement_id="M-STORY-GLU-CONTRA", contract_id=CONTRACT_A, define_version="2.0",
        table_oid="IG.LB", item_ref="IT.LB.GLU", item_name="GLU", item_kind="measurement",
        subject_id="S-62357-04", visit="V1", parameter="GLU",
        raw_value="180", raw_range=["0", "1000"],
        conversion=_conversion("CV-MGDL-MMOL", "1/18", "0", "MT.CONV.GLU"),
    )
    add(
        summary_id="S-STORY-GLU-BAD-B", row_id="S-STORY-GLU-BAD-B", batch_id=BATCH_CONTRA,
        measurement_id="M-STORY-GLU-CONTRA", contract_id=CONTRACT_B, define_version="2.1",
        table_oid="IG.LB", item_ref="IT.LB.GLU.MMOL", item_name="GLUC", item_kind="measurement",
        subject_id="S-62357-04", visit="V1", parameter="GLU",
        raw_value="25.0", raw_range=["0", "20"],
        conversion=_conversion("CV-MMOL-IDENT", "1", "0", "MT.CONV.GLU.B"),
    )
    return rows


def _scale_rows(total_rows: int, story_count: int, batch_size: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Generate paired scale rows and one valid signature dict per batch."""
    target = total_rows - story_count
    if target < 0 or target % 2 != 0:
        target = target + (target % 2)
    pairs = target // 2
    rows: list[dict[str, Any]] = []
    batch_rows: dict[str, list[dict[str, Any]]] = {}
    for pair_index in range(pairs):
        value = 1000 + (pair_index % 5000)
        measurement_id = f"M-N-{pair_index:06d}"
        batch_index = pair_index // (batch_size // 2)
        batch_id = f"BATCH-N-{batch_index:04d}"
        seq_base = story_count + pair_index * 2
        row_a = {
            "summary_id": f"S-N-{pair_index * 2:07d}",
            "row_id": f"S-N-{pair_index * 2:07d}",
            "batch_id": batch_id,
            "measurement_id": measurement_id,
            "contract_id": CONTRACT_A,
            "define_version": "2.0",
            "table_oid": "IG.LB",
            "item_ref": "IT.LB.RVAL",
            "item_name": "RVAL",
            "item_kind": "measurement",
            "subject_id": f"S-N-{pair_index % 4000:05d}",
            "visit": "V1",
            "parameter": "RVAL",
            "raw_value": str(value),
            "raw_range": ["0", "100000"],
            "conversion": _conversion("CV-IDENT-SCALE-A"),
            "seq": seq_base + 1,
        }
        row_b = {
            "summary_id": f"S-N-{pair_index * 2 + 1:07d}",
            "row_id": f"S-N-{pair_index * 2 + 1:07d}",
            "batch_id": batch_id,
            "measurement_id": measurement_id,
            "contract_id": CONTRACT_B,
            "define_version": "2.1",
            "table_oid": "IG.LB",
            "item_ref": "IT.LB.RVAL2",
            "item_name": "ResultValue",
            "item_kind": "measurement",
            "subject_id": f"S-N-{pair_index % 4000:05d}",
            "visit": "V1",
            "parameter": "RVAL",
            "raw_value": f"{value}.00",
            "raw_range": ["0", "100000"],
            "conversion": _conversion("CV-IDENT-SCALE-B"),
            "seq": seq_base + 2,
        }
        rows.extend((row_a, row_b))
        batch_rows.setdefault(batch_id, []).extend((row_a, row_b))

    signatures: list[dict[str, Any]] = []
    for batch_index, batch_id in enumerate(sorted(batch_rows)):
        batch_data = batch_rows[batch_id]
        sig = build_signature_record(
            signature_id=f"SIG-N-{batch_index:04d}",
            batch_id=batch_id,
            signer="batch-signer",
            batch_rows=batch_data,
            signed_at=f"2026-12-09T08:{batch_index % 60:02d}:00+08:00",
            signed_seq=1000 + batch_index,
            note="valid scale batch signature",
        )
        signatures.append(sig.to_dict())
    return rows, signatures


@dataclass
class ScenarioSpec:
    case_dir: str
    total_rows: int
    batch_size: int
    row_count: int
    batch_count: int
    corrected_batches: list[str] = field(default_factory=lambda: list(STORY_BATCHES))
    expected_status_counts: dict[str, int] = field(default_factory=dict)
    paths: dict[str, str] = field(default_factory=dict)


def _write_jsonl(path: str, records: list[dict[str, Any]]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def build_scenario(
    case_dir: str,
    *,
    total_rows: int = 120_000,
    batch_size: int = 200,
    narrative_only: bool = False,
) -> ScenarioSpec:
    """Write a complete scenario case and return its spec/expectations."""
    os.makedirs(os.path.join(case_dir, "contracts"), exist_ok=True)
    contract_a_path = os.path.join(case_dir, "contracts", f"{CONTRACT_A}.xml")
    contract_b_path = os.path.join(case_dir, "contracts", f"{CONTRACT_B}.xml")
    with open(contract_a_path, "w", encoding="utf-8") as handle:
        handle.write(CONTRACT_A_XML)
    with open(contract_b_path, "w", encoding="utf-8") as handle:
        handle.write(CONTRACT_B_XML)

    story_rows = _story_rows()
    if narrative_only:
        all_rows = list(story_rows)
        scale_signatures: list[dict[str, Any]] = []
    else:
        scale_rows, scale_signatures = _scale_rows(total_rows, len(story_rows), batch_size)
        all_rows = [*story_rows, *scale_rows]

    rows_path = os.path.join(case_dir, "summaries.jsonl")
    _write_jsonl(rows_path, all_rows)

    story_by_batch: dict[str, list[dict[str, Any]]] = {}
    for row in story_rows:
        story_by_batch.setdefault(row["batch_id"], []).append(row)

    initial_signatures: list[dict[str, Any]] = []
    bad_meta = {
        BATCH_CONFIRM: ("SIG-STORY-CONFIRM-V1", 1, "2026-12-08T17:10:00+08:00"),
        BATCH_AMBIG: ("SIG-STORY-AMBIG-V1", 2, "2026-12-08T17:15:00+08:00"),
        BATCH_CONTRA: ("SIG-STORY-CONTRA-V1", 3, "2026-12-08T17:20:00+08:00"),
    }
    for batch_id in STORY_BATCHES:
        sig_id, seq, signed_at = bad_meta[batch_id]
        initial_signatures.append({
            "signature_id": sig_id,
            "batch_id": batch_id,
            "signer": "desk-clerk-zhang",
            "signed_at": signed_at,
            "signed_seq": seq,
            "scope": {"all": True},
            "digest": "0" * 64,
            "digest_alg": "sha256",
            "state": "active",
            "note": "first sign-off later found to bind a stale row version (digest mismatch)",
        })

    signatures_path = os.path.join(case_dir, "signatures.jsonl")
    _write_jsonl(signatures_path, [*initial_signatures, *scale_signatures])

    corrections: list[dict[str, Any]] = []
    correction_meta = {
        BATCH_CONFIRM: ("SIG-STORY-CONFIRM-R2", "SIG-STORY-CONFIRM-V1", 9001, "2026-12-09T10:30:00+08:00"),
        BATCH_AMBIG: ("SIG-STORY-AMBIG-R2", "SIG-STORY-AMBIG-V1", 9002, "2026-12-09T10:35:00+08:00"),
        BATCH_CONTRA: ("SIG-STORY-CONTRA-R2", "SIG-STORY-CONTRA-V1", 9003, "2026-12-09T10:40:00+08:00"),
    }
    for batch_id in STORY_BATCHES:
        sig_id, replaces, seq, signed_at = correction_meta[batch_id]
        corrected = build_signature_record(
            signature_id=sig_id,
            batch_id=batch_id,
            signer="batch-reviewer-li",
            batch_rows=story_by_batch[batch_id],
            signed_at=signed_at,
            signed_seq=seq,
            scope={"all": True},
            state="active",
            replaces=replaces,
            note="corrected late batch signature with verified content digest",
        )
        corrections.append(corrected.to_dict())
    corrections_path = os.path.join(case_dir, "signature_corrections.jsonl")
    _write_jsonl(corrections_path, corrections)

    normal_pairs = 0 if narrative_only else max(0, (len(all_rows) - len(story_rows)) // 2)
    expected_counts = {
        "confirmed": normal_pairs + 1,
        "multiple_candidates": 1,
        "no_common_explanation": 1,
    }
    manifest = {
        "question_id": QUESTION_ID,
        "prompt_topic": "Define-XML two-contract measurement batch archive reconciliation",
        "total_rows": len(all_rows),
        "requested_total_rows": total_rows,
        "batch_size": batch_size,
        "story_batches": STORY_BATCHES,
        "corrected_batches": STORY_BATCHES,
        "corrected_signature_ids": CORRECTED_SIGNATURE_IDS,
        "expected_status_counts_after_correction": expected_counts,
        "candidate_steps": {"M-STORY-TEMP-AMBIG": "0.5"},
        "expected_story": {
            "M-STORY-GLU": {"status": "confirmed", "common_value_exact": "10"},
            "M-STORY-TEMP-AMBIG": {
                "status": "multiple_candidates",
                "candidate_values_exact": ["37", "37.5"],
            },
            "M-STORY-GLU-CONTRA": {"status": "no_common_explanation"},
            "blank_control_summaries": ["S-STORY-BLANK-1", "S-STORY-BLANK-2"],
            "same_name_collision_rows": ["S-STORY-CTRL-LB", "S-STORY-CTRL-VS"],
        },
    }
    manifest_path = os.path.join(case_dir, "case.json")
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)

    batch_count = len(STORY_BATCHES) + len({sig["batch_id"] for sig in scale_signatures})
    return ScenarioSpec(
        case_dir=os.path.abspath(case_dir),
        total_rows=len(all_rows),
        batch_size=batch_size,
        row_count=len(all_rows),
        batch_count=batch_count,
        expected_status_counts=expected_counts,
        paths={
            "contract_a": contract_a_path,
            "contract_b": contract_b_path,
            "rows": rows_path,
            "signatures": signatures_path,
            "corrections": corrections_path,
            "manifest": manifest_path,
        },
    )


def signature_digest_for_rows(rows: list[dict[str, Any]]) -> str:
    return digest_rows(rows)
