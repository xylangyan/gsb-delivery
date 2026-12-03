"""The two immutable source volumes and the issuance rounds built on them.

Volume 1 (``volume_v1.h5``)
    A single physical dataset object *A* at ``/raw/t`` with a hard-link name
    ``/audit/a`` and a soft link ``/meter/current -> /raw/t``. It also carries
    a dangling link and a self-referential loop to prove that only outputs
    truly depending on a broken chain are blocked.

Volume 2 (``volume_v2.h5``)
    An independent, separately readable volume. ``/raw/t`` is deleted and the
    name is reused for a brand-new object *B* holding the same values as *A*.
    The hard link ``/audit/a`` still points at *A*. The soft link
    ``/meter/current`` now traverses to *B*.

Rounds
    R1 full approval on volume 1 (all three product names issued).
    R2 volume 2 with *B*'s path withheld, so the soft link is blocked while
       ``/audit/a`` still serves *A*.
    R3 the same volume 2 after the path correction approves ``/raw/t``; the
       same soft-link path now issues against *B*.
    R4 an incremental withdrawal on the still-immutable volume 1: ``/raw/t``
       loses approval, so the soft link through it is blocked even though *A*
       remains reachable under the still-authorized ``/audit/a``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, List

import h5py
import numpy as np

from .issuer import AuthorizedCatalogIssuer
from .policy import AuthorizationPolicy

VALUES = np.arange(8, dtype=np.int32) * 10
CHUNKS = (4,)

RAW_T = "/raw/t"
AUDIT_A = "/audit/a"
METER_CURRENT = "/meter/current"
METER_BROKEN = "/meter/broken"
METER_LOOP = "/meter/loop"
SECRET = "/secret/hidden"

ALL_LINK_AUDIT_PATHS = [METER_CURRENT, METER_BROKEN, METER_LOOP]


def build_volume_v1(path: str) -> None:
    with h5py.File(path, "w") as f:
        dset = f.create_dataset(
            RAW_T, data=VALUES, chunks=CHUNKS, compression="gzip"
        )
        dset.attrs["origin"] = "A"
        dset.attrs["units"] = "count"
        f[AUDIT_A] = f[RAW_T]
        f.create_group("meter")
        f[METER_CURRENT] = h5py.SoftLink(RAW_T)
        f[METER_BROKEN] = h5py.SoftLink("/raw/ghost")
        f[METER_LOOP] = h5py.SoftLink(METER_LOOP)
        f.create_group("secret")
        hidden = f.create_dataset(SECRET, data=np.arange(3, dtype=np.int32))
        hidden.attrs["origin"] = "SECRET"


def build_volume_v2(path: str) -> None:
    with h5py.File(path, "w") as f:
        object_a = f.create_dataset(
            AUDIT_A, data=VALUES, chunks=CHUNKS, compression="gzip"
        )
        object_a.attrs["origin"] = "A"
        object_a.attrs["units"] = "count"
        f.create_group("raw")
        object_b = f.create_dataset(
            RAW_T, data=VALUES.copy(), chunks=CHUNKS, compression="gzip"
        )
        object_b.attrs["origin"] = "B"
        object_b.attrs["units"] = "count"
        f.create_group("meter")
        f[METER_CURRENT] = h5py.SoftLink(RAW_T)
        f[METER_BROKEN] = h5py.SoftLink("/raw/ghost")
        f[METER_LOOP] = h5py.SoftLink(METER_LOOP)
        f.create_group("secret")
        hidden = f.create_dataset(SECRET, data=np.arange(3, dtype=np.int32))
        hidden.attrs["origin"] = "SECRET"


@dataclass(frozen=True)
class RoundSpec:
    label: str
    volume: str
    approved: List[str]
    requested: List[str]
    expected_issued: List[str]
    expected_reasons: Dict[str, str]


def round_specs(volume_v1: str, volume_v2: str) -> List[RoundSpec]:
    base_requested = [
        RAW_T,
        AUDIT_A,
        METER_CURRENT,
        METER_BROKEN,
        METER_LOOP,
        SECRET,
    ]
    return [
        RoundSpec(
            label="round1_v1_full_approval",
            volume=volume_v1,
            approved=[
                RAW_T,
                AUDIT_A,
                METER_CURRENT,
                METER_BROKEN,
                METER_LOOP,
            ],
            requested=list(base_requested),
            expected_issued=[RAW_T, AUDIT_A, METER_CURRENT],
            expected_reasons={
                RAW_T: AuthorizationPolicy.ISSUED_HARD,
                AUDIT_A: AuthorizationPolicy.ISSUED_HARD,
                METER_CURRENT: AuthorizationPolicy.ISSUED_SOFT,
                METER_BROKEN: AuthorizationPolicy.DENIED_DANGLING,
                METER_LOOP: AuthorizationPolicy.DENIED_LOOP,
                SECRET: AuthorizationPolicy.DENIED_NOT_APPROVED,
            },
        ),
        RoundSpec(
            label="round2_v2_b_path_withheld",
            volume=volume_v2,
            approved=[AUDIT_A, METER_CURRENT, METER_BROKEN, METER_LOOP],
            requested=list(base_requested),
            expected_issued=[AUDIT_A],
            expected_reasons={
                RAW_T: AuthorizationPolicy.DENIED_NOT_APPROVED,
                AUDIT_A: AuthorizationPolicy.ISSUED_HARD,
                METER_CURRENT: AuthorizationPolicy.DENIED_UNAUTHORIZED_HOP,
                METER_BROKEN: AuthorizationPolicy.DENIED_DANGLING,
                METER_LOOP: AuthorizationPolicy.DENIED_LOOP,
                SECRET: AuthorizationPolicy.DENIED_NOT_APPROVED,
            },
        ),
        RoundSpec(
            label="round3_v2_path_cleared",
            volume=volume_v2,
            approved=[
                RAW_T,
                AUDIT_A,
                METER_CURRENT,
                METER_BROKEN,
                METER_LOOP,
            ],
            requested=list(base_requested),
            expected_issued=[RAW_T, AUDIT_A, METER_CURRENT],
            expected_reasons={
                RAW_T: AuthorizationPolicy.ISSUED_HARD,
                AUDIT_A: AuthorizationPolicy.ISSUED_HARD,
                METER_CURRENT: AuthorizationPolicy.ISSUED_SOFT,
                METER_BROKEN: AuthorizationPolicy.DENIED_DANGLING,
                METER_LOOP: AuthorizationPolicy.DENIED_LOOP,
                SECRET: AuthorizationPolicy.DENIED_NOT_APPROVED,
            },
        ),
        RoundSpec(
            label="round4_v1_raw_path_withdrawn",
            volume=volume_v1,
            approved=[AUDIT_A, METER_CURRENT, METER_BROKEN, METER_LOOP],
            requested=list(base_requested),
            expected_issued=[AUDIT_A],
            expected_reasons={
                RAW_T: AuthorizationPolicy.DENIED_NOT_APPROVED,
                AUDIT_A: AuthorizationPolicy.ISSUED_HARD,
                METER_CURRENT: AuthorizationPolicy.DENIED_UNAUTHORIZED_HOP,
                METER_BROKEN: AuthorizationPolicy.DENIED_DANGLING,
                METER_LOOP: AuthorizationPolicy.DENIED_LOOP,
                SECRET: AuthorizationPolicy.DENIED_NOT_APPROVED,
            },
        ),
    ]


def build_all(output_dir: str):
    volumes_dir = os.path.join(output_dir, "volumes")
    catalogs_dir = os.path.join(output_dir, "catalogs")
    os.makedirs(volumes_dir, exist_ok=True)
    os.makedirs(catalogs_dir, exist_ok=True)

    volume_v1 = os.path.join(volumes_dir, "volume_v1.h5")
    volume_v2 = os.path.join(volumes_dir, "volume_v2.h5")
    build_volume_v1(volume_v1)
    build_volume_v2(volume_v2)

    results = []
    for spec in round_specs(volume_v1, volume_v2):
        policy = AuthorizationPolicy(spec.approved, label=spec.label)
        issuer = AuthorizedCatalogIssuer(spec.volume, policy)
        catalog = issuer.issue(spec.requested)
        catalog_path = os.path.join(catalogs_dir, f"{spec.label}.json")
        audit_path = os.path.join(catalogs_dir, f"{spec.label}.audit.json")
        catalog.write(catalog_path, audit_path)
        results.append((spec, catalog, catalog_path, audit_path))
    return volume_v1, volume_v2, results
