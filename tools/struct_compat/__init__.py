"""Compatibility checker for array-like tagged Struct unions."""

from .baseline import compare_record, iter_records, record, write_records
from .budget import DEFAULT_LIMIT_MIB, RssBudget, rss_budget
from .candidates import candidates_across_generations, member_candidates
from .checker import (
    check_site,
    leftover_baseline,
    prepare,
    render,
    render_many,
    run,
    verify_site,
)
from .introspect import generation, signature, spec_of
from .model import (
    MISSING,
    Candidate,
    Failure,
    FieldInfo,
    Generation,
    Member,
    Readback,
    Site,
    SiteResult,
    StructSpec,
)
from .naming import define
from .probe import PROTOCOLS, decoder, encode, probe, union_at
from .values import canonical, describe, first_difference
from .witness import shortest, shortest_per_member

__all__ = (
    "Candidate",
    "DEFAULT_LIMIT_MIB",
    "Failure",
    "FieldInfo",
    "Generation",
    "MISSING",
    "Member",
    "PROTOCOLS",
    "Readback",
    "RssBudget",
    "Site",
    "SiteResult",
    "StructSpec",
    "canonical",
    "candidates_across_generations",
    "check_site",
    "compare_record",
    "decoder",
    "define",
    "describe",
    "encode",
    "first_difference",
    "generation",
    "iter_records",
    "leftover_baseline",
    "member_candidates",
    "prepare",
    "probe",
    "record",
    "render",
    "render_many",
    "rss_budget",
    "run",
    "signature",
    "shortest",
    "shortest_per_member",
    "spec_of",
    "union_at",
    "verify_site",
    "write_records",
)
