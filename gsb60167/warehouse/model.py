"""数据结构：批准表行、旧票、逐字正文、成品落点与规划方案。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def parse_object_query(query: str) -> tuple[str, int | None]:
    """解析 Uproot 风格查询串 ``a/b/h;3`` -> ``("a/b/h", 3)``。

    没有 ``;周期`` 后缀时周期为 None（表示“不带周期，取最高版”）。
    """
    text = query.strip()
    if ";" in text:
        head, suffix = text.rsplit(";", 1)
        try:
            cycle = int(suffix)
        except ValueError:
            return text, None
        if cycle <= 0:
            raise ValueError(f"周期必须是正整数，收到 {suffix!r}（查询 {query!r}）")
        return head, cycle
    return text, None


def cycle_query(object_path: str, cycle: int) -> str:
    return f"{object_path};{cycle}"


@dataclass(frozen=True)
class ApprovalRow:
    approval_id: str
    decision: str  # "approved" | "denied"
    source_directory: str
    source_file: str  # 相对任务根目录的路径
    object_path: str  # 不含周期，如 station/h
    cycle: int  # 正整数周期
    content_marker: int  # 题面约定的正文标记值 11/22/33/44
    hist_class: str = "TH1D"
    note: str = ""

    @property
    def source_query(self) -> str:
        return cycle_query(self.object_path, self.cycle)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "decision": self.decision,
            "source_directory": self.source_directory,
            "source_file": self.source_file,
            "object_path": self.object_path,
            "cycle": self.cycle,
            "source_query": self.source_query,
            "content_marker": self.content_marker,
            "hist_class": self.hist_class,
            "note": self.note,
        }


@dataclass(frozen=True)
class AllowedDestination:
    target_path: str
    target_cycle: int
    approval_ref: str
    priority: int
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_path": self.target_path,
            "target_cycle": self.target_cycle,
            "query_cycle": cycle_query(self.target_path, self.target_cycle),
            "approval_ref": self.approval_ref,
            "priority": self.priority,
            "note": self.note,
        }


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    approval_id: str
    source_directory: str
    source_file: str
    original_query: str
    object_path: str
    policy: str  # locked_exact_string | bare_highest_attested | reassignable_signed
    content_marker: int
    cycle_on_ticket: int | None = None
    attested_source_cycle: int | None = None
    lock_note: str = ""
    signature_ref: str | None = None
    signed_by: str | None = None
    signed_at: str | None = None
    consent_statement: str | None = None
    allowed_destinations: tuple[AllowedDestination, ...] = field(default_factory=tuple)

    @property
    def is_reassignable(self) -> bool:
        return self.policy == "reassignable_signed" and bool(self.allowed_destinations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "approval_id": self.approval_id,
            "source_directory": self.source_directory,
            "source_file": self.source_file,
            "original_query": self.original_query,
            "object_path": self.object_path,
            "cycle_on_ticket": self.cycle_on_ticket,
            "attested_source_cycle": self.attested_source_cycle,
            "content_marker": self.content_marker,
            "policy": self.policy,
            "lock_note": self.lock_note,
            "attestation": (
                {
                    "signed_by": self.signed_by,
                    "signed_at": self.signed_at,
                    "signature_ref": self.signature_ref,
                    "statement": self.consent_statement,
                }
                if self.policy == "bare_highest_attested"
                else None
            ),
            "reassignment": (
                {
                    "consent": "signed",
                    "signed_by": self.signed_by,
                    "signed_at": self.signed_at,
                    "signature_ref": self.signature_ref,
                    "statement": self.consent_statement,
                    "allowed_destinations": [d.to_dict() for d in self.allowed_destinations],
                }
                if self.policy == "reassignable_signed"
                else None
            ),
        }


@dataclass(frozen=True)
class SourceBody:
    """从源 ROOT 某个真实周期键抽取的原样正文与指纹。"""

    approval_id: str
    ticket_id: str
    source_file: str
    source_directory: str
    object_path: str
    cycle: int
    classname: str
    title: str
    key_seek: int
    stored_payload: bytes  # TKey 数据段在源文件中的原样字节（ROOT 存储形态，可能压缩）
    uncompressed_body: bytes  # 解压后的完整对象序列化字节（长度 == fObjlen）
    payload_sha256: str
    body_sha256: str

    @property
    def payload_bytes(self) -> int:
        return len(self.stored_payload)

    @property
    def body_bytes(self) -> int:
        return len(self.uncompressed_body)

    def provenance_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "ticket_id": self.ticket_id,
            "source_directory": self.source_directory,
            "source_file": self.source_file,
            "object_path": self.object_path,
            "cycle": self.cycle,
            "source_query": cycle_query(self.object_path, self.cycle),
            "classname": self.classname,
            "title": self.title,
            "key_seek": self.key_seek,
            "stored_payload_bytes": self.payload_bytes,
            "uncompressed_body_bytes": self.body_bytes,
            "payload_sha256": self.payload_sha256,
            "body_sha256": self.body_sha256,
        }


@dataclass(frozen=True)
class Placement:
    """一张票在合库中的一个候选落点。"""

    ticket_id: str
    approval_id: str
    content_marker: int
    target_file: str
    target_path: str
    target_cycle: int
    reassigned: bool
    choice_label: str  # original-string 或 allowed:<ref>
    choice_priority: int = 0

    @property
    def coordinate(self) -> tuple[str, str, int]:
        return (self.target_file, self.target_path, self.target_cycle)

    @property
    def query_cycle(self) -> str:
        return cycle_query(self.target_path, self.target_cycle)

    @property
    def query_bare(self) -> str:
        return self.target_path

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "approval_id": self.approval_id,
            "content_marker": self.content_marker,
            "target_file": self.target_file,
            "target_path": self.target_path,
            "target_cycle": self.target_cycle,
            "query_cycle": self.query_cycle,
            "query_bare": self.query_bare,
            "reassigned": self.reassigned,
            "choice_label": self.choice_label,
            "choice_priority": self.choice_priority,
        }


@dataclass(frozen=True)
class PlanOption:
    option_id: str
    description: str
    placements: tuple[Placement, ...]
    reassign_count: int
    feasible: bool
    selected: bool = False
    infeasible_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "option_id": self.option_id,
            "description": self.description,
            "reassign_count": self.reassign_count,
            "feasible": self.feasible,
            "selected": self.selected,
            "infeasible_reasons": list(self.infeasible_reasons),
            "placements": [p.to_dict() for p in self.placements],
        }


class PathCycleConflict(Exception):
    """同一个成品 (文件, 路径, 周期) 坐标被两个不同获批正文同时要求。"""

    def __init__(self, coordinate: tuple[str, str, int], claimants: list[dict[str, Any]]):
        self.coordinate = coordinate
        self.claimants = claimants
        coord_text = cycle_query(coordinate[1], coordinate[2])
        lines = [
            f"路径与周期冲突（PathCycleConflict）：成品坐标 {coordinate[0]}::{coord_text} "
            f"被 {len(claimants)} 张票以不同获批正文占用。",
        ]
        for claim in claimants:
            size_note = ""
            if claim.get("body_bytes") is not None:
                size_note = (
                    f"，正文 {claim['body_bytes']} 字节 / 存储段 {claim.get('payload_bytes')} 字节"
                )
            sha_prefix = (claim.get("body_sha256") or "?")[:16]
            lines.append(
                f"  - 票 {claim['ticket_id']}（批准 {claim['approval_id']}，标记 {claim['content_marker']}）"
                f" 来源 {claim['source_file']}::{claim['source_query']} "
                f"sha256(body)={sha_prefix}…{size_note}；"
                f"票策略 {claim['policy']}，选择 {claim['choice_label']}"
            )
        lines.append(
            "ROOT 的同一目录下 路径;周期 是唯一 TKey 坐标，不能承载两个不同对象；"
            "正文大小相同也不能消除该冲突。拒绝改派时必须先报冲突，不得复制旧库后隐藏索引。"
        )
        self.message = "\n".join(lines)
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": "PathCycleConflict",
            "coordinate": {
                "target_file": self.coordinate[0],
                "target_path": self.coordinate[1],
                "target_cycle": self.coordinate[2],
                "query": cycle_query(self.coordinate[1], self.coordinate[2]),
            },
            "claimants": self.claimants,
            "message": self.message,
        }
