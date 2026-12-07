=====================
agate-excel |release|
=====================

.. include:: ../README.rst

Install
=======

To install:

.. code-block:: bash

    pip install agate-excel

For details on development or supported platforms see the `agate documentation <https://agate.readthedocs.org>`_.

Usage
=====

agate-excel uses a monkey patching pattern to add read for xls and xlsx files support to all :class:`agate.Table <agate.table.Table>` instances.

.. code-block:: python

  import agate
  import agateexcel

Importing agate-excel adds methods to :class:`agate.Table <agate.table.Table>`. Once you've imported it, you can create tables from both XLS and XLSX files.

.. code-block:: python

  table = agate.Table.from_xls('examples/test.xls')
  print(table)

  table = agate.Table.from_xlsx('examples/test.xlsx')
  print(table)

  table = agate.Table.from_xlsx('examples/test.xlsx', sheet=1)
  print(table)

  table = agate.Table.from_xlsx('examples/test.xlsx', sheet='dummy')
  print(table)

  table = agate.Table.from_xlsx('examples/test.xlsx', sheet=[1, 'dummy'])
  print(table)

Both ``Table`` methods accept a :code:`sheet` argument to specify which sheet to create the table from.

Formula credentials
-------------------

Pass ``formula_credentials=True`` to :meth:`agate.Table.from_xlsx` to collect
evidence about formulas and their cached values without evaluating any
formula. The returned agate table is built from exactly the same rows and
values as the ordinary read (same ``skip_lines``, ``header``, ``row_limit``,
column types and Excel date handling); the credential object is attached as
``table.formula_credentials`` (and ``table.credentials``).

.. code-block:: python

  table = agate.Table.from_xlsx(
      'receipt.xlsx', sheet='小卷', skip_lines=1, header=True,
      row_limit=3, formula_credentials=True,
  )
  for address, credential in table.formula_credentials.by_address.items():
      print(address, credential.formula, credential.has_cache,
            credential.cache_value)

Each :class:`agateexcel.formula_credentials.CellCredential` records the
cell's actual A1 address and physical sheet (name, index and worksheet part
path), the formula as originally written, whether a readable cache exists
(``has_cache`` -- never inferred from the truthiness of the value, so a
cached numeric ``0`` or boolean ``false`` is registered), and for shared
formulas the shared index actually written on the cell, the definition cell
on the same physical page, the definition's original formula and the
displaced effective formula. Shared indices are interpreted only within
their own physical sheet; a definition located in skipped rows is still
found. Use :func:`agateexcel.read_xlsx_with_credentials` to get the
``(table, credentials)`` pair directly, or
:func:`agateexcel.scan_sheet_evidence` for a standalone one-pass scan.

Audit sheets (审单)
------------------

:func:`agateexcel.build_audit_workbook` rearranges the named source cells of
an original workbook into a new, reopenable XLSX audit sheet according to a
work order mapping each source cell to its product cell. Same-page ordinary
A1 single-cell references in simple ``+``/``-`` formulae are followed to the
referenced cell's product position, preserving the ``$`` flag on each axis;
formula caches move with their own cell (including a missing cache and
numeric ``0``). Cells from one original shared group that land in consecutive
cells of one product column are rebuilt as one vertical shared segment when
the definition reproduces every required new formula by displacement;
otherwise the run is split into ordinary formulas. The output workbook also
contains a ``回条`` traceability sheet and the returned
:class:`agateexcel.audit_sheet.AuditResult` exposes every receipt entry, the
new segments and unresolved references.

.. code-block:: python

  from agateexcel import WorkOrder, build_audit_workbook

  order = WorkOrder([
      ('B4', 'D3'), ('B5', 'D4'),
      ('A4', 'A7'), ('A5', 'A9'), ('C1', 'F2'),
  ])
  result = build_audit_workbook(
      'source.xlsx', order, 'audit.xlsx', source_sheet='共享一页',
  )

===
API
===

.. autofunction:: agateexcel.table_xls.from_xls

.. autofunction:: agateexcel.table_xlsx.from_xlsx

.. autofunction:: agateexcel.formula_credentials.scan_sheet_evidence

.. autofunction:: agateexcel.table_xlsx.read_xlsx_with_credentials

.. autofunction:: agateexcel.audit_sheet.build_audit_workbook

.. autoclass:: agateexcel.formula_credentials.SheetCredentials
   :members:

.. autoclass:: agateexcel.formula_credentials.CellCredential
   :members:

.. autoclass:: agateexcel.audit_sheet.WorkOrder
   :members:

.. autoclass:: agateexcel.audit_sheet.AuditResult
   :members:

Authors
=======

.. include:: ../AUTHORS.rst

Changelog
=========

.. include:: ../CHANGELOG.rst

License
=======

.. include:: ../COPYING

Indices and tables
==================

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`
