"""Issue and re-open handover catalogs.

A catalog is an immutable snapshot.  Receipts retain the original editions and
definitions; permission revisions are appended separately.  Re-opening an old
catalog therefore never substitutes a newer definition for the one that was
actually issued.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .aliases import resolve_links
from .merge import merge_items
from .model import (
    AliasGrant,
    CatalogSegment,
    CheckItem,
    HandoverError,
    ItemRecord,
    PermissionRevision,
    PermissionSnapshot,
    SourceDocument,
)
from .receipt import parse_receipt, read_source
from .verify import ManuscriptReadback, verify_manuscript


@dataclass(frozen=True)
class HandoverCatalog:
    """One issued handover and all provenance needed to reread it."""

    manuscript: str
    items: Tuple[ItemRecord, ...]
    segments: Tuple[CatalogSegment, ...]
    references: Tuple[str, ...]
    permissions: Tuple[PermissionSnapshot, ...]
    receipts: Tuple[SourceDocument, ...]
    readback: Tuple[ManuscriptReadback, ...]
    edition_order: Tuple[Tuple[str, str], ...]

    def directory(self) -> str:
        return render_directory(self)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "manuscript": self.manuscript,
            "editions": [{"manual": manual, "edition": edition} for manual, edition in self.edition_order],
            "permissions": [snapshot.as_dict() for snapshot in self.permissions],
            "items": [record.as_dict() for record in self.items],
            "references": list(self.references),
        }


@dataclass
class ReceiptArchive:
    """The archive desk's receipts plus every permission revision received."""

    receipts: Dict[Tuple[str, str], Tuple[SourceDocument, Tuple[CheckItem, ...]]] = field(default_factory=dict)
    permissions: Dict[Tuple[str, str], List[PermissionRevision]] = field(default_factory=dict)
    issued: List[HandoverCatalog] = field(default_factory=list)

    def receive(self, source: SourceDocument) -> Tuple[CheckItem, ...]:
        key = (source.manual, source.edition)
        text = read_source(source)
        frozen = replace(source, text=text)
        items = parse_receipt(frozen)
        previous = self.receipts.get(key)
        if previous is not None and previous[0].text != text:
            raise HandoverError(
                "edition {} {} was already received with different content".format(source.manual, source.edition)
            )
        self.receipts[key] = (frozen, items)
        return items

    def receive_permissions(self, revision: PermissionRevision) -> None:
        key = (revision.manual, revision.edition)
        existing = self.permissions.setdefault(key, [])
        if any(entry.revision == revision.revision for entry in existing):
            raise HandoverError(
                "permission revision {!r} was already received for {} edition {}".format(
                    revision.revision, revision.manual, revision.edition
                )
            )
        existing.append(revision)

    def current_permissions(self, manual: str, edition: str) -> Optional[PermissionRevision]:
        revisions = self.permissions.get((manual, edition), [])
        if not revisions:
            return None
        return revisions[-1]

    def current_links(self, manual: str, edition: str) -> Tuple[Tuple[str, str, str, str], ...]:
        """Read the selected labels and actual targets from the current source.

        This is a fresh read of the edition with its latest permission revision.
        It does not mutate any catalog already issued.
        """
        receipt = self.receipts.get((manual, edition))
        if receipt is None:
            raise HandoverError("no receipt for {} edition {}".format(manual, edition))
        current = self.current_permissions(manual, edition)
        grants = current.grants if current is not None else ()
        resolved = resolve_links(receipt[1], grants)
        return tuple(
            (link.item.manual, link.occurrence.display, link.selected_label, link.target_url) for link in resolved
        )
        revisions = self.permissions.get((manual, edition), [])
        if not revisions:
            return None
        return revisions[-1]

    def issue(
        self,
        manuals: Optional[Sequence[str]] = None,
        *,
        editions: Optional[Dict[str, str]] = None,
        prefer_contiguous: bool = True,
    ) -> HandoverCatalog:
        if manuals is None:
            manuals = _unique_manuals(self.receipts)
        selected: List[Tuple[SourceDocument, Tuple[CheckItem, ...]]] = []
        for manual in manuals:
            candidates = [
                (source, items)
                for (candidate_manual, _edition), (source, items) in self.receipts.items()
                if candidate_manual == manual
            ]
            if not candidates:
                raise HandoverError("no receipt for manual {!r}".format(manual))
            if editions and manual in editions:
                match = [entry for entry in candidates if entry[0].edition == editions[manual]]
                if not match:
                    raise HandoverError("no edition {!r} for manual {!r}".format(editions[manual], manual))
                selected.append(match[0])
            elif len(candidates) > 1:
                raise HandoverError(
                    "manual {!r} has several received editions ({}); name one in editions".format(
                        manual, ", ".join(entry[0].edition for entry in candidates)
                    )
                )
            else:
                selected.append(candidates[0])

        all_items: List[CheckItem] = []
        slices: Dict[int, str] = {}
        sources: List[SourceDocument] = []
        permissions: List[PermissionSnapshot] = []
        offset = 0
        for source, items in selected:
            text = read_source(source)
            lines = text.splitlines(keepends=True)
            current = self.current_permissions(source.manual, source.edition)
            grants = current.grants if current is not None else ()
            permissions.append(
                PermissionSnapshot(
                    manual=source.manual,
                    edition=source.edition,
                    revision=current.revision if current is not None else source.source_revision,
                    grants=tuple(grants),
                )
            )
            for local, item in enumerate(items):
                all_items.append(item)
                slices[offset + local] = "".join(lines[item.start_line - 1 : item.end_line])
            offset += len(items)
            sources.append(source)

        grants = tuple(grant for snapshot in permissions for grant in snapshot.grants)
        resolved = resolve_links(all_items, grants)
        merged = merge_items(all_items, resolved, source_texts=slices, prefer_contiguous=prefer_contiguous)
        readback = verify_manuscript(all_items, merged.items, merged.markdown)
        catalog = HandoverCatalog(
            manuscript=merged.markdown,
            items=merged.items,
            segments=merged.segments,
            references=merged.references,
            permissions=tuple(permissions),
            receipts=tuple(sources),
            readback=readback,
            edition_order=tuple((source.manual, source.edition) for source in sources),
        )
        self.issued.append(catalog)
        return catalog

    def reissue(self, created: int) -> HandoverCatalog:
        return self.issued[created]


def _unique_manuals(receipts: Dict[Tuple[str, str], Tuple[SourceDocument, Tuple[CheckItem, ...]]]) -> List[str]:
    manuals: List[str] = []
    for manual, _edition in receipts:
        if manual not in manuals:
            manuals.append(manual)
    return manuals


def render_directory(catalog: HandoverCatalog) -> str:
    """Render the per-item provenance directory as Markdown."""
    lines: List[str] = ["# 检查项出处目录", ""]
    lines.append("## 合稿")
    lines.append("")
    lines.append("按收件顺序可重读：")
    lines.append("")
    lines.append(catalog.manuscript.rstrip("\n"))
    lines.append("")
    lines.append("## 逐项出处")
    for record in catalog.items:
        ref = record.ref
        lines.append("")
        lines.append("### {} 第 {} 项".format(ref.manual, record.number))
        lines.append("")
        lines.append("- 手册号：`{}`".format(ref.manual))
        lines.append("- 原版次：`{}`".format(ref.edition))
        lines.append("- 原件来源：`{}`（接收版本 `{}`）".format(record.item.source_path or "<inline>", record.item.source_revision))
        lines.append(
            "- 原位置：`{}:{}`，行 {}–{}，字符偏移 `{}`".format(
                ref.manual,
                ref.line,
                record.item.start_line,
                record.item.end_line,
                ref.offset,
            )
        )
        lines.append(
            "- 结构：{}，原始编号 `{}`，包含 `{}` 个段落容器；重读后仍为{}".format(
                "紧列表" if record.item.tight else "松列表",
                record.number,
                _paragraph_count(record.item.tokens),
                "紧列表" if record.selected_tight else "松列表",
            )
        )
        if record.links:
            for link in record.links:
                resolved = link.link
                lines.append(
                    "- 链接 `{}`：显示 `{}`；实际 URL `{}`；引用名 `{}` {}".format(
                        resolved.occurrence.index + 1,
                        resolved.occurrence.display,
                        resolved.target_url,
                        resolved.selected_label,
                        "（保持签过的名字）" if not resolved.changed else "（许可改名）",
                    )
                )
                definition = resolved.definition
                lines.append(
                    "  - 原位置：第 `{}` 行，字符列 `{}`；原定义 `[{}]: {}`，`{}:{}`".format(
                        resolved.occurrence.line,
                        resolved.occurrence.column,
                        definition.label,
                        definition.url,
                        definition.path or "<inline>",
                        definition.line,
                    )
                )
        else:
            lines.append("- 链接：无")
        for snapshot in catalog.permissions:
            if snapshot.manual == ref.manual and snapshot.edition == ref.edition:
                lines.append(
                    "- 许可版本：`{}`，授予项 {}".format(
                        snapshot.revision,
                        len([grant for grant in snapshot.grants if _grant_for(grant, record)]),
                    )
                )
    return "\n".join(lines) + "\n"


def _grant_for(grant: AliasGrant, record: ItemRecord) -> bool:
    locator = grant.item
    if locator.manual != record.ref.manual or locator.edition != record.ref.edition:
        return False
    if locator.offset is not None:
        return locator.offset == record.ref.offset
    if locator.line is not None:
        return locator.line == record.item.start_line
    if locator.number is not None:
        return locator.number == record.number
    return False


def _paragraph_count(tokens: Any) -> int:
    return max(1, sum(1 for token in tokens if token.get("type") in ("paragraph", "block_text")))


def dumps(catalog: HandoverCatalog) -> str:
    return json.dumps(catalog.as_dict(), ensure_ascii=False, indent=2)
