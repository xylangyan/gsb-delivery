# Copyright (C) 2012-2025 Ben Kurtovic <ben.kurtovic@gmail.com>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Shared fixtures for the collaborative-editing service tests."""

from __future__ import annotations

import pytest

from mwparserfromhell.collab import CollabService

# A document with two same-titled sections (the core ambiguity hazard), a
# distinct section, and a lead paragraph.
DOC = (
    "lead paragraph\n"
    "== Topic ==\nalpha line\n"
    "== Topic ==\nbeta line\n"
    "== Other ==\ngamma line\n"
    "=== Nested ===\ndeep line\n"
)


@pytest.fixture
def doc() -> str:
    return DOC


@pytest.fixture
def service(doc: str) -> CollabService:
    return CollabService(doc)


def build_manual(section_count: int) -> str:
    """Build a large manual with *section_count* unique level-2 sections."""
    return "".join(
        f"== Section {index} ==\n"
        f"body text {index} with several words of content here\n"
        for index in range(section_count)
    )
