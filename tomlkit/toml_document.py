from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence

from tomlkit.container import Container


class TOMLDocument(Container):
    """
    A TOML document.
    """

    def extract(
        self,
        select: Mapping[str, Iterable[object]],
        *,
        references: Mapping[object, Iterable[str | Sequence[str]]] | None = None,
        permit: Iterable[str] | Mapping[object, Iterable[str]] = (),
        identifier: str = "id",
    ) -> TOMLDocument:
        """Return a self-contained subset of this document.

        See :func:`tomlkit.extract` for the full description.
        """
        from tomlkit.extract import extract

        return extract(
            self,
            select,
            references=references,
            permit=permit,
            identifier=identifier,
        )
