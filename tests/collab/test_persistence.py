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

"""Tests for the durable request journal and restart replay."""

from __future__ import annotations

import json
import os

import pytest

from mwparserfromhell.collab import (
    AppendRequest,
    AuthorizationError,
    CollabService,
    MoveSectionRequest,
    SetHeadingLevelRequest,
    request_from_dict,
)
from mwparserfromhell.collab.journal import JournalEntry, RequestJournal

from .conftest import DOC


def test_in_memory_journal_keeps_entries():
    service = CollabService(DOC)
    view = service.open_section("a", "Other")
    service.submit(
        AppendRequest(
            request_id="m1",
            client_id="a",
            grant=view.grant,
            base_revision=0,
            text="note\n",
        )
    )
    assert len(service.journal) == 1
    assert service.journal.path is None


def test_journal_writes_one_json_line_per_commit(tmp_path):
    path = tmp_path / "journal.jsonl"
    service = CollabService(DOC, os.fspath(path))
    view = service.open_section("a", "Other")
    service.submit(
        AppendRequest(
            request_id="d1",
            client_id="a",
            grant=view.grant,
            base_revision=0,
            text="note\n",
        )
    )
    service.close()

    lines = path.read_text(encoding="utf8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["request_id"] == "d1"
    assert entry["response"]["revision"] == 1


def test_journal_entry_round_trip():
    entry = JournalEntry(
        revision=2,
        request_id="x",
        request={"op": "append", "text": "t\n"},
        response={"revision": 2, "request_id": "x", "span": [1, 2],
                  "anchor_id": "a", "replayed": False},
    )
    assert JournalEntry.from_line(entry.to_line()).request_id == "x"


def test_restart_replay_rebuilds_document_and_revision(tmp_path):
    path = os.fspath(tmp_path / "journal.jsonl")
    service = CollabService(DOC, path)
    topic = service.open_section("a", "Topic", occurrence=0)
    service.submit(
        AppendRequest(
            request_id="j1",
            client_id="a",
            grant=topic.grant,
            base_revision=0,
            text="durable note\n",
        )
    )
    other = service.open_section("c", "Other")
    service.submit(
        MoveSectionRequest(
            request_id="j2",
            client_id="c",
            grant=other.grant,
            base_revision=1,
            target_grant=topic.grant,
            before=True,
        )
    )
    service.submit(
        SetHeadingLevelRequest(
            request_id="j3",
            client_id="c",
            grant=other.grant,
            base_revision=2,
            level=4,
        )
    )
    expected_text = service.document_text()
    expected_revision = service.revision
    service.close()

    restored = CollabService.from_journal(DOC, path)
    assert restored.revision == expected_revision
    assert restored.document_text() == expected_text


def test_retried_request_after_restart_is_verified_and_idempotent(tmp_path):
    path = os.fspath(tmp_path / "journal.jsonl")
    service = CollabService(DOC, path)
    view = service.open_section("a", "Other")
    request = AppendRequest(
        request_id="retry",
        client_id="a",
        grant=view.grant,
        base_revision=0,
        text="once\n",
    )
    service.submit(request)
    expected_text = service.document_text()
    service.close()

    restored = CollabService.from_journal(DOC, path)
    result = restored.submit(request_from_dict(request.to_dict()))
    assert result.replayed is True
    assert result.revision == 1
    assert restored.document_text() == expected_text
    assert restored.document_text().count("once\n") == 1


def test_same_id_different_payload_after_restart_rejected(tmp_path):
    path = os.fspath(tmp_path / "journal.jsonl")
    service = CollabService(DOC, path)
    view = service.open_section("a", "Other")
    service.submit(
        AppendRequest(
            request_id="collide",
            client_id="a",
            grant=view.grant,
            base_revision=0,
            text="original\n",
        )
    )
    service.close()

    restored = CollabService.from_journal(DOC, path)
    forged = AppendRequest(
        request_id="collide",
        client_id="a",
        grant=view.grant,
        base_revision=0,
        text="forged\n",
    )
    with pytest.raises(AuthorizationError):
        restored.submit(forged)
    assert "forged\n" not in restored.document_text()


def test_replayed_moves_keep_grant_readable(tmp_path):
    path = os.fspath(tmp_path / "journal.jsonl")
    service = CollabService(DOC, path)
    topic = service.open_section("a", "Topic", occurrence=0)
    other = service.open_section("c", "Other")
    service.submit(
        MoveSectionRequest(
            request_id="mv",
            client_id="a",
            grant=topic.grant,
            base_revision=0,
            target_grant=other.grant,
            before=False,
        )
    )
    expected = service.document_text()
    service.close()

    restored = CollabService.from_journal(DOC, path)
    assert restored.document_text() == expected
    # The moved section is still reachable through its original anchor.
    reopened = restored.open_by_grant("a", topic.grant)
    assert "alpha line" in reopened.section_text


def test_corrupt_journal_line_raises_value_error(tmp_path):
    path = tmp_path / "journal.jsonl"
    path.write_text('{"good": 1}\n{not json}\n', encoding="utf8")
    with pytest.raises(ValueError):
        RequestJournal.read_all(os.fspath(path))


def test_revocation_survives_restart(tmp_path):
    path = os.fspath(tmp_path / "journal.jsonl")
    service = CollabService(DOC, path)
    view = service.open_section("a", "Other")
    service.submit(
        AppendRequest(
            request_id="before-revoke",
            client_id="a",
            grant=view.grant,
            base_revision=0,
            text="kept\n",
        )
    )
    service.revoke_grant(view.grant.grant_id)
    service.close()

    restored = CollabService.from_journal(DOC, path)
    # The grant was recreated by replaying the earlier edit, and the later
    # revocation entry must still mark it invalid.
    assert restored._grants[view.grant.grant_id].revoked is True
    with pytest.raises(AuthorizationError):
        restored.submit(
            AppendRequest(
                request_id="after-restart",
                client_id="a",
                grant=view.grant,
                base_revision=1,
                text="should fail\n",
            )
        )
    assert "kept\n" in restored.document_text()
    assert "should fail\n" not in restored.document_text()
