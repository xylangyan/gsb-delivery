"""Build the synthetic notebooks used by the provenance example and tests.

Run from the repository root:

    python examples/provenance/make_examples.py

The notebooks are deliberately small and contain no executable dependencies.
"""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).parent
NOTEBOOKS = HERE / "notebooks"

SAME_CODE = [
    "rows = load_current_source()\n",
    "summary = summarize(rows)\n",
    "summary",
]

INTRO_OLD = [
    "# September 2026 summary\n",
    "\n",
    "Prepared from the monthly source tables.\n",
]
INTRO_NEW = "# September 2026 summary\n\nPrepared from the monthly source tables.\n"

NOTES_OLD = [
    "Notes: values are provisional.\n",
    "Re-run after the source refresh.\n",
]
NOTES_NEW = "Notes: values are provisional. Re-run after the source refresh.\n"


def _output(value: str, count: int) -> dict:
    return {
        "output_type": "execute_result",
        "execution_count": count,
        "data": {"text/plain": [value]},
        "metadata": {},
    }


def _code_cell(cell_id: str, provenance: dict | None, outputs: list, count: int) -> dict:
    metadata = {} if provenance is None else {"provenance": provenance}
    return {
        "cell_type": "code",
        "execution_count": count,
        "id": cell_id,
        "metadata": metadata,
        "outputs": outputs,
        "source": SAME_CODE,
    }


def _markdown_cell(cell_id: str, source: str | list[str]) -> dict:
    return {
        "cell_type": "markdown",
        "id": cell_id,
        "metadata": {},
        "source": source,
    }


def _notebook(cells: list[dict], *, minor: int, language_version: str) -> dict:
    return {
        "cells": cells,
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3",
                "language": "python",
                "name": "python3",
            },
            "language_info": {"name": "python", "version": language_version},
        },
        "nbformat": 4,
        "nbformat_minor": minor,
    }


def old_month() -> dict:
    # Both code cells share the same id and the same source.  Provenance is
    # the only evidence that distinguishes the X and Y runs.
    return _notebook(
        [
            _markdown_cell("intro", INTRO_OLD),
            _code_cell(
                "dup-source",
                {"source_id": "X", "revision": "2026-09", "checksum": "x-09"},
                [
                    {
                        "output_type": "stream",
                        "name": "stdout",
                        "text": ["loaded source X\n"],
                    },
                    _output("128", 7),
                ],
                7,
            ),
            _code_cell(
                "dup-source",
                {"source_id": "Y", "revision": "2026-09", "checksum": "y-09"},
                [_output("257", 8)],
                8,
            ),
            _markdown_cell("notes", NOTES_OLD),
        ],
        minor=5,
        language_version="3.12.13",
    )


def new_month() -> dict:
    # Y moved first and kept its provenance.  X kept its identity but its
    # source revision changed, so both X-derived outputs are stale.
    return _notebook(
        [
            _markdown_cell("notes", NOTES_NEW),
            _code_cell(
                "cell-y",
                {"source_id": "Y", "revision": "2026-09", "checksum": "y-09"},
                [],
                None,
            ),
            _code_cell(
                "cell-x",
                {"source_id": "X", "revision": "2026-10", "checksum": "x-10"},
                [],
                None,
            ),
            _markdown_cell("intro", INTRO_NEW),
        ],
        minor=5,
        language_version="3.13.1",
    )


def ambiguous_old() -> dict:
    # The same source text appears twice, with the same non-unique id and no
    # provenance.  The stored results differ, so neither can be claimed.
    return _notebook(
        [
            _code_cell("copied", None, [_output("111", 1)], 1),
            _code_cell("copied", None, [_output("222", 2)], 2),
        ],
        minor=5,
        language_version="3.12.13",
    )


def ambiguous_new() -> dict:
    return _notebook(
        [
            _code_cell("new-a", None, [], None),
            _code_cell("new-b", None, [], None),
        ],
        minor=5,
        language_version="3.12.13",
    )


def main() -> None:
    NOTEBOOKS.mkdir(parents=True, exist_ok=True)
    examples = {
        "old_month.ipynb": old_month(),
        "new_month.ipynb": new_month(),
        "ambiguous_old.ipynb": ambiguous_old(),
        "ambiguous_new.ipynb": ambiguous_new(),
    }
    for name, notebook in examples.items():
        path = NOTEBOOKS / name
        path.write_text(json.dumps(notebook, indent=1) + "\n", encoding="utf-8")
        print(path)


if __name__ == "__main__":
    main()
