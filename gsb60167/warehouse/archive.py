"""打包输出的压缩正文（tar.gz）。

归档内每个批准版本都有两份原样字节：
- ``bodies/<approval_id>.body``    源 TKey 解压后的完整对象序列化正文（fObjlen 字节）
- ``bodies/<approval_id>.payload`` 源 TKey 数据段在源文件中的原样存储字节
  （与合库 ROOT 内搬迁键的载荷逐字节相同）

另有 ``bodies/<approval_id>.meta.json`` 来源与指纹、``SHA256SUMS``、
重建布局 ``layout.json``、核对清单、清单 JSON 以及合库 ROOT 副本。
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Sequence

from .model import Placement, SourceBody


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _add_bytes(member_name: str, data: bytes, tar: tarfile.TarFile) -> None:
    info = tarfile.TarInfo(name=member_name)
    info.size = len(data)
    info.mtime = 0
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def create_body_archive(
    archive_path: Path,
    *,
    bodies: Sequence[SourceBody],
    placements: Sequence[Placement],
    checklist_path: Path,
    manifest_path: Path,
    library_path: Path,
) -> dict:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    if archive_path.exists():
        archive_path.unlink()

    sums_lines: list[str] = []
    member_records: list[dict] = []
    body_by_approval = {b.approval_id: b for b in bodies}

    layout = {
        "merged_library": library_path.name,
        "placements": [p.to_dict() for p in placements],
    }

    with tarfile.open(str(archive_path), "w:gz", compresslevel=9) as tar:
        for body in sorted(bodies, key=lambda b: b.approval_id):
            base = f"bodies/{body.approval_id}"
            _add_bytes(f"{base}.body", body.uncompressed_body, tar)
            _add_bytes(f"{base}.payload", body.stored_payload, tar)
            meta = {
                **body.provenance_dict(),
                "body_archive_member": f"{base}.body",
                "payload_archive_member": f"{base}.payload",
                "placement": next(
                    (p.to_dict() for p in placements if p.approval_id == body.approval_id),
                    None,
                ),
            }
            meta_bytes = json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            _add_bytes(f"{base}.meta.json", meta_bytes, tar)

            sums_lines.append(f"{body.body_sha256}  {body.approval_id}.body")
            sums_lines.append(f"{body.payload_sha256}  {body.approval_id}.payload")
            member_records.append(
                {
                    "approval_id": body.approval_id,
                    "body_member": f"{base}.body",
                    "payload_member": f"{base}.payload",
                    "body_sha256": body.body_sha256,
                    "payload_sha256": body.payload_sha256,
                    "body_bytes": body.body_bytes,
                    "payload_bytes": body.payload_bytes,
                }
            )

        _add_bytes(
            "layout.json",
            json.dumps(layout, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
            tar,
        )
        _add_bytes("SHA256SUMS", ("\n".join(sums_lines) + "\n").encode("utf-8"), tar)

        for member_name, disk_path in (
            ("checklist.csv", checklist_path),
            ("manifest.json", manifest_path),
            (f"library/{library_path.name}", library_path),
        ):
            tar.add(str(disk_path), arcname=member_name, recursive=False)

    digest = _sha256(archive_path.read_bytes())
    return {
        "archive_path": str(archive_path),
        "archive_name": archive_path.name,
        "archive_bytes": archive_path.stat().st_size,
        "archive_sha256": digest,
        "body_members": member_records,
    }


def read_archive_member(archive_path: Path, member: str) -> bytes:
    with tarfile.open(str(archive_path), "r:gz") as tar:
        extracted = tar.extractfile(member)
        if extracted is None:
            raise KeyError(f"归档 {archive_path} 中无成员 {member}")
        return extracted.read()
