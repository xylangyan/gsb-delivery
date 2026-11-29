# Copyright (C) 2026  Mutagen contributors
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

"""Roster alias migration helpers for ID3v2.3 MP3 collections.

This module provides the pieces needed to move a collection of MP3 files
from one alias dictionary edition to another while queries stay online:

* :class:`RosterMigration` performs a preflight check, exposes the next
  atomic step, executes one step at a time and can be reconstructed after
  an interruption, because all of its state lives in the manifest, the
  node dictionaries, the audio files and the pending list.
* :func:`inspect_audio` and :func:`rewrite_roster_value` provide
  byte-preserving access to the ``TXXX:ROSTER`` frame.
* :func:`read_tpe1_groups` implements the legacy ID3v2.3 ``TPE1``
  splitting rule used by the old registration tool.

See :class:`RosterMigration` for the on-disk formats.
"""

from ._id3 import RosterConflictError as RosterConflictError, \
    RosterError as RosterError, RosterFormatError as RosterFormatError, \
    ROSTER_DESC as ROSTER_DESC, RosterTagInfo as RosterTagInfo, \
    inspect_audio as inspect_audio, parse_names as parse_names, \
    read_roster_value as read_roster_value, \
    read_tpe1_groups as read_tpe1_groups, \
    resolve_roster_value as resolve_roster_value, \
    rewrite_roster_value as rewrite_roster_value, \
    serialize_names as serialize_names
from ._migration import Action as Action, Edition as Edition, \
    Feasibility as Feasibility, Item as Item, Manifest as Manifest, \
    MigrationError as MigrationError, NodeState as NodeState, \
    RosterMigration as RosterMigration, assess_feasibility as \
    assess_feasibility, execute_action as execute_action, \
    load_manifest as load_manifest, plan as plan, \
    preflight_roster_migration as preflight_roster_migration, \
    resolve_query as resolve_query, run as run, status as status
from ._store import Node as Node, NodeError as NodeError, \
    PendingList as PendingList, PendingRequest as PendingRequest, \
    TEMP_ALIAS as TEMP_ALIAS, install_dictionary as install_dictionary, \
    load_node as load_node, load_pending as load_pending, \
    register_temporary as register_temporary, save_node as save_node, \
    save_pending as save_pending, withdraw_temporary as withdraw_temporary


__all__ = [
    "RosterConflictError",
    "RosterError",
    "RosterFormatError",
    "ROSTER_DESC",
    "RosterTagInfo",
    "inspect_audio",
    "parse_names",
    "read_roster_value",
    "read_tpe1_groups",
    "resolve_roster_value",
    "rewrite_roster_value",
    "serialize_names",
    "Action",
    "Edition",
    "Feasibility",
    "Item",
    "Manifest",
    "MigrationError",
    "NodeState",
    "RosterMigration",
    "assess_feasibility",
    "execute_action",
    "load_manifest",
    "plan",
    "preflight_roster_migration",
    "resolve_query",
    "run",
    "status",
    "Node",
    "NodeError",
    "PendingList",
    "PendingRequest",
    "TEMP_ALIAS",
    "install_dictionary",
    "load_node",
    "load_pending",
    "register_temporary",
    "save_node",
    "save_pending",
    "withdraw_temporary",
]
