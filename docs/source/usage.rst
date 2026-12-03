Usage
=====

The basic API is available for working with conventional namelist files and
performing simple operations, such as reading or modifying values.

Users who require more control over parsing and namelist output formatting
should create objects which can be controlled using the properties described
below.


Basic API
---------

.. autofunction:: f90nml.read

.. autofunction:: f90nml.write

.. autofunction:: f90nml.patch

Classes
-------

.. autoclass:: f90nml.parser.Parser
   :members:

.. autoclass:: f90nml.namelist.Namelist(default_start_index=None, [items])
   :members:


Merging work orders
-------------------

Run plans may reuse the same group name for repeated schedules, and
several versions of such a plan may have been issued.  The merge entry
point combines work orders which were registered against any of the
issued versions.

Each version is first archived with its original text and the identity
of every group occurrence.  A work order may modify variables of one
occurrence, remove one entire occurrence, or insert a new group before
an actual occurrence.  The zero-based occurrence index of a repeated
group name follows the order in which the groups are read from the
archived version.

>>> archive = f90nml.MergeArchive()
>>> archive.register(base_text, 'v1')
>>> order = f90nml.WorkOrder('v1', ops=[f90nml.SetOp('run', 1, 'gain', 2.5)])
>>> result = f90nml.merge(archive, 'v1', [order], version='v2')

The merged namelist is returned as ``result.text`` together with its
change receipt as ``result.receipt``, and preserves the text of
untouched groups and any comments between groups.  Work orders whose
edits genuinely conflict can be merged when their approval order is
known; otherwise the conflicting work orders are left for review, the
merge fails, and the base version remains in effect.

.. autofunction:: f90nml.merge

.. autoclass:: f90nml.merge.MergeArchive
   :members:

.. autoclass:: f90nml.merge.WorkOrder(version, ops=(), oid=None, author=None, approval=None)

.. autoclass:: f90nml.merge.SetOp(group, index, variable, value)

.. autoclass:: f90nml.merge.RemoveOp(group, index)

.. autoclass:: f90nml.merge.InsertOp(group, index, text=None, nml=None, name=None)

.. autoclass:: f90nml.merge.MergeResult
   :members:
