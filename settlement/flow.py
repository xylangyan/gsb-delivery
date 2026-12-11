"""High-level recovery helpers for interrupted publications and reads."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .batch import Batch, LegacyView
from .store import CredentialInfo, Page, SettlementStore


@dataclass
class Publisher:
    """Publish a signed batch in resumable steps.

    A crash may happen after some pages were delivered by the old interface
    and after the new interface received its header.  Recovery reuses the same
    credential, so every page and the total stay on the same version and an
    authorization group is never converted twice.
    """

    store: SettlementStore
    batch: Batch
    credential_id: Optional[str] = None
    _publication: Optional[object] = field(default=None, init=False)

    def __post_init__(self):
        if self.credential_id is None:
            self.credential_id = f"dl_{self.batch.batch_id}"

    def publish(self):
        """Publish (or resume publishing) and issue/reopen the credential."""

        self._publication = self.store.publish(self.batch)
        info = self.store.issue_download(
            self.batch.batch_id,
            version=self._publication.version,
            credential_id=self.credential_id,
        )
        return info

    def recover(self):
        """Resume after an interrupted publication.

        If the batch was already snapshotted at the pinned version, we reuse
        it.  Otherwise, the batch is published as the next version and a new
        credential is pinned to that version.  Existing credentials are never
        moved.
        """

        try:
            info = self.store.credential_info(self.credential_id)
            if info.batch_id == self.batch.batch_id:
                # The credential already exists; keep its version even if a
                # newer publication has happened since.
                return info
        except KeyError:
            pass

        # A credential id may have been reserved before a crash without a
        # usable credential row.  Publish a fresh snapshot and pin it.
        publication = self.store.publish(self.batch)
        return self.store.issue_download(
            self.batch.batch_id,
            version=publication.version,
            credential_id=self.credential_id,
        )

    def pages(self, *, page_size: int = 100, start_page: int = 1):
        info = self.store.reopen_download(self.credential_id)
        return self.store.iter_pages(
            info.credential_id, page_size=page_size, start_page=start_page
        )

    def legacy(
        self,
        *,
        authorizations=(),
        page_size: int = 100,
    ) -> LegacyView:
        return self.store.legacy_view(
            self.credential_id,
            authorizations=authorizations,
            page_size=page_size,
        )


@dataclass(frozen=True)
class Download:
    """A coherent, version-pinned download of one batch."""

    store: SettlementStore
    info: CredentialInfo

    @property
    def version(self) -> int:
        return self.info.version

    @property
    def total(self):
        return self.info.total

    def pages(self, *, page_size: int = 100):
        return self.store.iter_pages(self.info.credential_id, page_size=page_size)

    def lines(self, *, page_size: int = 100):
        return self.store.read_all(self.info.credential_id, page_size=page_size)

    def page(self, page_no: int = 1, *, page_size: int = 100) -> Page:
        return self.store.page(self.info.credential_id, page_no, page_size=page_size)

    def legacy(self, *, authorizations=(), page_size: int = 100) -> LegacyView:
        return self.store.legacy_view(
            self.info.credential_id,
            authorizations=authorizations,
            page_size=page_size,
        )


def open_download(store: SettlementStore, credential_id: str) -> Download:
    return Download(store, store.reopen_download(credential_id))


def publish_and_download(
    store: SettlementStore,
    batch: Batch,
    *,
    credential_id: Optional[str] = None,
) -> Download:
    publisher = Publisher(store, batch, credential_id)
    info = publisher.publish()
    return Download(store, info)
