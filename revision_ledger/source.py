"""Paginated source readers.

The production shape is a small protocol: a source is read by page token and
each page carries its rows plus the next token.  Tests and the canonical
scenario use :class:`ScriptedSource`, which replays a fixed page plan and can
simulate a read that stops after delivering only a correction page.
"""

from __future__ import annotations

from typing import Protocol, Sequence

from .model import Page, SourceRevision


class SourceReader(Protocol):
    scope: str

    def fetch_page(self, token: str | None, limit: int = 100) -> Page:
        """Return the page identified by ``token`` (``None`` = first page)."""
        ...


def paginate_revisions(
    rows: Sequence[SourceRevision],
    *,
    page_size: int,
    scope: str = "originals",
    start_token: str = "p0",
) -> list[Page]:
    """Split an ordered revision stream into deterministic pages."""
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    pages: list[Page] = []
    total = len(rows)
    for index, start in enumerate(range(0, total, page_size)):
        chunk = tuple(rows[start : start + page_size])
        token = f"{start_token}-{index}"
        next_index = index + 1
        has_next = start + page_size < total
        next_token = f"{start_token}-{next_index}" if has_next else None
        pages.append(
            Page(
                page_no=index + 1,
                token=token,
                rows=chunk,
                next_token=next_token,
                has_next=has_next,
                complete=True,
                position=start,
            )
        )
    if not pages:
        pages.append(
            Page(
                page_no=1,
                token=start_token,
                rows=(),
                next_token=None,
                has_next=False,
                complete=True,
                position=0,
            )
        )
    return pages


class ScriptedSource:
    """A :class:`SourceReader` backed by an explicit ordered page plan."""

    def __init__(
        self,
        pages: Sequence[Page] | Sequence[Sequence[SourceRevision]],
        *,
        scope: str = "originals",
        page_size: int | None = None,
        fail_token: str | None = None,
        fail_after_token: str | None = None,
    ) -> None:
        self.scope = scope
        self._pages = self._normalize(pages, page_size)
        self._by_token = {page.token: page for page in self._pages}
        self._order = [page.token for page in self._pages]
        self.fail_token = fail_token
        self.fail_after_token = fail_after_token
        self.fetch_log: list[str | None] = []

    @staticmethod
    def _normalize(
        pages: Sequence[Page]
        | Sequence[Sequence[SourceRevision]]
        | Sequence[SourceRevision],
        page_size: int | None,
    ) -> list[Page]:
        if pages and all(isinstance(item, Page) for item in pages):
            return list(pages)  # type: ignore[arg-type]
        if pages and all(isinstance(item, SourceRevision) for item in pages):
            return paginate_revisions(
                list(pages),  # type: ignore[arg-type]
                page_size=page_size or len(pages) or 1,
            )
        rows: list[SourceRevision] = []
        for chunk in pages:  # type: ignore[arg-type]
            rows.extend(chunk)
        return paginate_revisions(rows, page_size=page_size or len(rows) or 1)

    def first_token(self) -> str | None:
        return self._order[0] if self._order else None

    def token_after(self, token: str | None) -> str | None:
        if token is None:
            return self.first_token()
        if token not in self._by_token:
            raise KeyError(f"unknown page token: {token!r}")
        index = self._order.index(token)
        if index + 1 < len(self._order):
            return self._order[index + 1]
        return None

    def fetch_page(self, token: str | None, limit: int = 100) -> Page:
        self.fetch_log.append(token)
        if self.fail_token is not None and token == self.fail_token:
            raise ReadInterrupted(f"source read failed at page {token!r}")
        if token is None:
            token = self.first_token()
            if token is None:
                return Page(
                    page_no=1,
                    token="empty",
                    rows=(),
                    next_token=None,
                    has_next=False,
                    complete=True,
                )
        page = self._by_token[token]
        if limit and len(page.rows) > limit:
            kept = page.rows[:limit]
            return Page(
                page_no=page.page_no,
                token=page.token,
                rows=kept,
                next_token=page.next_token,
                has_next=page.has_next,
                complete=False,
                position=page.position,
            )
        return page

    def pages(self) -> list[Page]:
        return list(self._pages)


class ReadInterrupted(RuntimeError):
    """Raised when a source page read fails before a receipt is obtained."""
