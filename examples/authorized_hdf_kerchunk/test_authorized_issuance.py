"""Tests for authorization-aware HDF5 -> Kerchunk issuance.

Run from the repository root with::

    pytest examples/authorized_hdf_kerchunk/test_authorized_issuance.py
"""

import json

import h5py
import numpy as np
import pytest

from examples.authorized_hdf_kerchunk.issuer import AuthorizedCatalogIssuer
from examples.authorized_hdf_kerchunk.policy import (
    AuthorizationPolicy,
    DanglingLink,
    ExternalLinkUnsupported,
    LinkLoop,
    ObjectIdentity,
    normalize,
    normalize_link_target,
    resolve_soft_chain,
)
from examples.authorized_hdf_kerchunk.scenario import (
    AUDIT_A,
    METER_CURRENT,
    RAW_T,
    SECRET,
    build_all,
    round_specs,
)
from examples.authorized_hdf_kerchunk.verify import (
    _chunk_refs,
    open_catalog,
    verify_all,
)


def _dset_values():
    return np.arange(6, dtype=np.int32)


def test_hard_link_identity_is_path_independent(tmp_path):
    fn = tmp_path / "store.h5"
    with h5py.File(fn, "w") as f:
        f.create_dataset(RAW_T, data=_dset_values())
        f[AUDIT_A] = f[RAW_T]
        f.create_dataset("other", data=_dset_values())

    with h5py.File(fn, "r") as f:
        token_raw = ObjectIdentity.of(f[RAW_T]).token
        token_audit = ObjectIdentity.of(f[AUDIT_A]).token
        token_other = ObjectIdentity.of(f["other"]).token
        assert token_raw == token_audit
        assert token_other != token_raw
        assert np.array_equal(f[RAW_T][:], f["other"][:])


def test_normalize_link_target_relative_and_absolute():
    assert normalize_link_target("/raw/t", "/meter/current") == "/raw/t"
    assert normalize_link_target("t", "/meter/current") == "/meter/t"
    assert normalize_link_target("./t", "/meter/current") == "/meter/t"
    assert normalize_link_target("../raw/t", "/meter/current") == "/raw/t"
    assert normalize("/audit//a/") == "/audit/a"


def test_soft_chain_walks_every_hop(tmp_path):
    fn = tmp_path / "chain.h5"
    with h5py.File(fn, "w") as f:
        f.create_dataset("z", data=_dset_values())
        f["y"] = h5py.SoftLink("/z")
        f["x"] = h5py.SoftLink("/y")

    with h5py.File(fn, "r") as f:
        final, hops = resolve_soft_chain(f, "/x")
        assert final == "/z"
        assert [(h.path, h.kind, h.target) for h in hops] == [
            ("/x", "soft", "/y"),
            ("/y", "soft", "/z"),
            ("/z", "hard", None),
        ]


def test_dangling_and_loop_errors(tmp_path):
    fn = tmp_path / "broken.h5"
    with h5py.File(fn, "w") as f:
        f["dangling"] = h5py.SoftLink("/ghost")
        f["loop"] = h5py.SoftLink("/loop")

    with h5py.File(fn, "r") as f:
        with pytest.raises(DanglingLink):
            resolve_soft_chain(f, "/dangling")
        with pytest.raises(LinkLoop):
            resolve_soft_chain(f, "/loop")


def test_external_link_is_refused(tmp_path):
    target = tmp_path / "target.h5"
    source = tmp_path / "source.h5"
    with h5py.File(target, "w") as f:
        f.create_dataset("payload", data=_dset_values())
    with h5py.File(source, "w") as f:
        f["ext"] = h5py.ExternalLink(str(target), "/payload")

    with h5py.File(source, "r") as f:
        with pytest.raises(ExternalLinkUnsupported):
            resolve_soft_chain(f, "/ext")
        policy = AuthorizationPolicy(["/ext"], "ext-round")
        decision = policy.evaluate(f, "/ext")
        assert not decision.issued
        assert decision.reason == AuthorizationPolicy.DENIED_EXTERNAL


def test_hop_authorization_blocks_only_dependent_output(tmp_path):
    fn = tmp_path / "hops.h5"
    with h5py.File(fn, "w") as f:
        f.create_dataset(RAW_T, data=_dset_values())
        f[AUDIT_A] = f[RAW_T]
        f["x"] = h5py.SoftLink(RAW_T)
        f[METER_CURRENT] = h5py.SoftLink("/x")

    with h5py.File(fn, "r") as f:
        policy = AuthorizationPolicy(
            [AUDIT_A, "/x", METER_CURRENT], "withdraw-raw"
        )
        assert policy.evaluate(f, AUDIT_A).issued
        blocked = policy.evaluate(f, METER_CURRENT)
        assert not blocked.issued
        assert blocked.reason.startswith(
            AuthorizationPolicy.DENIED_UNAUTHORIZED_HOP
        )
        assert blocked.target_path == RAW_T
        assert [h.path for h in blocked.hops] == [
            METER_CURRENT,
            "/x",
            RAW_T,
        ]

        policy_ok = AuthorizationPolicy(
            [AUDIT_A, "/x", METER_CURRENT, RAW_T], "all-clear"
        )
        issued = policy_ok.evaluate(f, METER_CURRENT)
        assert issued.issued
        assert all(hop.authorized for hop in issued.hops)
        assert issued.identity.token == ObjectIdentity.of(f[RAW_T]).token


def test_unapproved_name_never_enters_catalog(tmp_path):
    fn = tmp_path / "store.h5"
    with h5py.File(fn, "w") as f:
        f.create_dataset(RAW_T, data=_dset_values())
        f[AUDIT_A] = f[RAW_T]
        f[METER_CURRENT] = h5py.SoftLink(RAW_T)
        f.create_dataset(SECRET, data=_dset_values())

    policy = AuthorizationPolicy([AUDIT_A, METER_CURRENT, RAW_T], "filtered")
    catalog = AuthorizedCatalogIssuer(str(fn), policy).issue(
        [RAW_T, AUDIT_A, METER_CURRENT, SECRET]
    )
    serialized = json.dumps(catalog.refs)
    assert SECRET not in serialized
    assert "secret" not in serialized
    assert sorted(catalog.issued_names) == sorted(
        [RAW_T, AUDIT_A, METER_CURRENT]
    )


def test_catalog_reads_through_standard_entry_point(tmp_path):
    fn = tmp_path / "store.h5"
    values = _dset_values()
    with h5py.File(fn, "w") as f:
        f.create_dataset(RAW_T, data=values)
        f[AUDIT_A] = f[RAW_T]
        f[METER_CURRENT] = h5py.SoftLink(RAW_T)

    policy = AuthorizationPolicy(
        [RAW_T, AUDIT_A, METER_CURRENT], "readable"
    )
    catalog = AuthorizedCatalogIssuer(str(fn), policy).issue(
        [RAW_T, AUDIT_A, METER_CURRENT]
    )
    root = open_catalog(catalog.refs)
    for name in (RAW_T, AUDIT_A, METER_CURRENT):
        np.testing.assert_array_equal(root[name.lstrip("/")][:], values)

    raw = _chunk_refs(catalog.refs, RAW_T)
    assert raw == _chunk_refs(catalog.refs, AUDIT_A)
    assert raw == _chunk_refs(catalog.refs, METER_CURRENT)
    assert all(isinstance(ref, list) for ref in raw.values())


def test_full_two_volume_scenario(tmp_path):
    output_dir = tmp_path / "output"
    volume_v1, volume_v2, results = build_all(str(output_dir))
    volume_by_label = {spec.label: spec.volume for spec, *_ in results}
    reports = verify_all(results, volume_by_label)
    assert all(report.ok for report in reports), [
        failure for report in reports for failure in report.failures
    ]

    by_label = {spec.label: catalog for spec, catalog, *_ in results}
    round1 = by_label["round1_v1_full_approval"]
    round2 = by_label["round2_v2_b_path_withheld"]
    round3 = by_label["round3_v2_path_cleared"]
    round4 = by_label["round4_v1_raw_path_withdrawn"]

    assert round1.issued_names == [RAW_T, AUDIT_A, METER_CURRENT]
    assert round2.issued_names == [AUDIT_A]
    assert round3.issued_names == [RAW_T, AUDIT_A, METER_CURRENT]
    assert round4.issued_names == [AUDIT_A]

    r3_meter = round3.audit[-1] if round3.audit[-1].name == METER_CURRENT else next(
        d for d in round3.audit if d.name == METER_CURRENT
    )
    assert r3_meter.target_path == RAW_T

    root_r1 = open_catalog(
        json.load(
            open(output_dir / "catalogs" / "round1_v1_full_approval.json")
        )
    )
    root_r4 = open_catalog(
        json.load(
            open(output_dir / "catalogs" / "round4_v1_raw_path_withdrawn.json")
        )
    )
    np.testing.assert_array_equal(
        root_r1["audit/a"][:], root_r4["audit/a"][:]
    )
    with pytest.raises(KeyError):
        root_r4["meter/current"]

    specs = {spec.label: spec for spec in round_specs(volume_v1, volume_v2)}
    assert specs["round2_v2_b_path_withheld"].expected_issued == [AUDIT_A]


def test_reissued_catalog_breaks_then_reconnects_same_path(tmp_path):
    output_dir = tmp_path / "output"
    _, _, results = build_all(str(output_dir))
    by_label = {spec.label: catalog for spec, catalog, *_ in results}

    blocked = next(
        d
        for d in by_label["round2_v2_b_path_withheld"].audit
        if d.name == METER_CURRENT
    )
    reconnected = next(
        d
        for d in by_label["round3_v2_path_cleared"].audit
        if d.name == METER_CURRENT
    )
    assert not blocked.issued
    assert blocked.reason.startswith(
        AuthorizationPolicy.DENIED_UNAUTHORIZED_HOP
    )
    assert reconnected.issued
    assert reconnected.link_kind == "soft"
    assert reconnected.target_path == RAW_T

    r2_serialized = json.dumps(
        by_label["round2_v2_b_path_withheld"].refs
    )
    assert RAW_T not in r2_serialized
    r3 = by_label["round3_v2_path_cleared"].refs
    assert _chunk_refs(r3, METER_CURRENT) == _chunk_refs(r3, RAW_T)
