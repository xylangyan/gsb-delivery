pyxlsb
======

|PyPI|

``pyxlsb`` is an Excel 2007-2010 Binary Workbook (xlsb) parser for
Python. The library is currently extremely limited, but functional
enough for basic data extraction.

Install
-------

.. code:: sh

   pip install pyxlsb

Usage
-----

The module exposes an ``open_workbook(name)`` method (similar to Xlrd
and OpenPyXl) for opening XLSB files. The Workbook object representing
the file is returned.

.. code:: python

   from pyxlsb import open_workbook
   with open_workbook('Book1.xlsb') as wb:
       # Do stuff with wb

The Workbook object exposes a ``get_sheet(idx)`` method for retrieving a
Worksheet instance.

.. code:: python

   # Using the sheet index (1-based)
   with wb.get_sheet(1) as sheet:
       # Do stuff with sheet

   # Using the sheet name
   with wb.get_sheet('Sheet1') as sheet:
       # Do stuff with sheet

Tip: A ``sheets`` property containing the sheet names is available on
the Workbook instance.

The ``rows()`` method will hand out an iterator to read the worksheet
rows.

.. code:: python

   # You can use .rows(sparse=True) to skip empty rows
   for row in sheet.rows():
       print(row)
   # [Cell(r=0, c=0, v='TEXT'), Cell(r=0, c=1, v=42.1337)]

Do note that dates will appear as floats. You must use the
``convert_date(date)`` method from the ``pyxlsb`` module to turn them
into ``datetime`` instances.

.. code:: python

   from pyxlsb import convert_date
   print(convert_date(41235.45578))
   # datetime.datetime(2012, 11, 22, 10, 56, 19)

Cell types, blanks and missing positions
----------------------------------------

A stored cell keeps its record type instead of collapsing every displayed
``1`` into one Python value.  Unpacking a cell still yields the historical
``(row, column, value)`` triple::

   boolean = sheet.cell(1, 0)      # Cell(v=True, kind='bool')
   number = sheet.cell(1, 1)       # Cell(v=1.0, kind='number')
   text = sheet.cell(1, 2)         # Cell(v='1', kind='string')

An explicitly stored blank is ``pyxlsb.BLANK`` (falsy, so ``if cell.v:``
filters still work).  A position with no cell record is simply absent::

   from pyxlsb import BLANK
   sheet.cell(2, 0).v is BLANK     # stored blank record
   sheet.has_cell(2, 0)            # True
   sheet.cell(2, 1)                # None: no record at all
   sheet.has_cell(2, 1)            # False

``cell()``, ``has_cell()`` and ``cells()`` only read stored records.  ``rows()``
keeps its old shape; synthesized positions are marked ``cell.synthetic``.
A bad shared-string reference resolves to ``None`` without stopping later
rows.

Stable identity and header versions
-----------------------------------

Each sheet carries a stable identity independent of its display name::

   identity = wb.sheet_identity('Old')
   identity.source      # the workbook path or object given to open_workbook
   identity.sheet_id    # the workbook's stable sheet id
   identity.part        # xl/worksheets/sheet1.bin
   identity.digest      # SHA-256 of the worksheet part

A layout maps physical columns to business columns and declares the header
version.  A version that does not match the approved one is rejected rather
than silently read through the wrong columns::

   from pyxlsb import Layout, open_workbook

   layout = Layout(name='New', version=2,
                   labels=['A', 'B', 'C', 'D', 'E', 'F'])
   with open_workbook('book.xlsb', layouts={'New': layout}) as wb:
       with wb.get_sheet('New') as sheet:
           report = sheet.region(1, 1, 1, 1, approved_version=2)
           report.header.approved          # True
           report.rows[0][0].address       # B2 in the physical sheet

Sparse region queries and receipts
----------------------------------

``region()`` / ``query_region()`` decode only cells inside the requested
rectangle; an empty rectangular span does not materialize the whole sheet.
``RegionQuery`` pages the result and keeps confirmed and unconfirmed rows
distinct::

   from pyxlsb.query import RegionQuery

   query = RegionQuery(sheet, (10, 2, 13, 5), page_size=2)
   page = query.read_page()
   page.confirm(page[0])      # only the first row is acknowledged
   receipt = query.receipt    # JSON-serializable
   resumed = RegionQuery.resume(sheet, receipt)
   resumed.confirmed          # == 1; the unconfirmed suffix is re-claimable

A receipt is pinned to the sheet identity and rectangle; resuming against a
different sheet or region raises ``DataChangedError`` or
``CursorQueryMismatchError``.

Origin evidence and approvals
-----------------------------

Every cell exposes ``kind`` (``bool``, ``number``, ``string``, ``blank``,
``error``, ``formula_number``, ``formula_error``...), ``formula``,
``source``, ``revision`` and ``approved_version``.  ``ApprovalLedger`` records
approved header versions and audits requested cells::

   from pyxlsb.approval import ApprovalLedger, make_approval

   ledger = ApprovalLedger([make_approval(source, 1, 1, ['A', 'B'])])
   records = ledger.audit(sheet, 0, 0, 0, 1, approved_version=1)
   records[0].kind       # 'constant', 'stored-blank', 'formula-cache', ...
   records[0].status     # 'verified', 'stale' or 'unapproved'

.. |PyPI| image:: https://img.shields.io/pypi/v/pyxlsb.svg
   :target: https://pypi.python.org/pypi/pyxlsb
