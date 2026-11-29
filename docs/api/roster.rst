Roster Migration
================

.. automodule:: mutagen.roster

Preflight and execution
-----------------------

.. autoclass:: mutagen.roster.RosterMigration
    :members:

.. autoclass:: mutagen.roster.Feasibility
    :members:

.. autoclass:: mutagen.roster.Action
    :members:

.. autofunction:: mutagen.roster.assess_feasibility

.. autofunction:: mutagen.roster.plan

Manifest and editions
---------------------

.. autoclass:: mutagen.roster.Manifest
    :members:

.. autoclass:: mutagen.roster.Item
    :members:

.. autoclass:: mutagen.roster.Edition
    :members:

.. autofunction:: mutagen.roster.load_manifest

Audio files
-----------

.. autofunction:: mutagen.roster.inspect_audio

.. autofunction:: mutagen.roster.rewrite_roster_value

.. autofunction:: mutagen.roster.read_roster_value

.. autofunction:: mutagen.roster.read_tpe1_groups

.. autofunction:: mutagen.roster.serialize_names

.. autofunction:: mutagen.roster.parse_names

.. autoclass:: mutagen.roster.RosterTagInfo
    :members:

Nodes and pending requests
--------------------------

.. autoclass:: mutagen.roster.Node
    :members:

.. autoclass:: mutagen.roster.PendingList
    :members:

.. autoclass:: mutagen.roster.PendingRequest
    :members:

.. autofunction:: mutagen.roster.load_node

.. autofunction:: mutagen.roster.save_node

.. autofunction:: mutagen.roster.load_pending

.. autofunction:: mutagen.roster.resolve_query

Errors
------

.. autoclass:: mutagen.roster.RosterError
    :members:

.. autoclass:: mutagen.roster.RosterFormatError
    :members:

.. autoclass:: mutagen.roster.RosterConflictError
    :members:

.. autoclass:: mutagen.roster.MigrationError
    :members:

.. autoclass:: mutagen.roster.NodeError
    :members:
