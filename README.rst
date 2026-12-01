pyxlsb2
=======

``pyxlsb2`` (a variant of pyxlsb - https://github.com/wwwiiilll/pyxlsb) is an Excel 2007+ Binary Workbook (xlsb) parser written in Python.

``pyxslb2`` offers the following improvements/changes in comparison to pyxlsb:

1. By default, keeps all data in memory instead of creating temporary files. This is mainly to speed up the processing and also not changing the local filesystem during the processing.
2. relies on both "xl\\workbook.bin" and "xl\\_rels\\workbook.bin.rels" to load locate boundsheets. As a result, it can load all worksheets as well as all macrosheets.
3. extracts macro formulas:

 * accurately shows the formulas
 * supports A1 addressing
 * supports external addressing (partially implemented))

4. extracts defined names such as auto_open



Install
-------

1. Installing the whl file

 Download \.whl file from the release section

     pip install -U [path to whl file]

2. Installing the latest development
 
 Using pip
 
     pip install -U https://github.com/DissectMalware/pyxlsb2/archive/master.zip

 Or download the latest version

     wget https://github.com/DissectMalware/pyxlsb2/archive/master.zip

 Extract the zip file and go to the extracted directory

     python setup.py install --user


Usage
-----

The module exposes an ``open_workbook(name)`` method (similar to Xlrd and
OpenPyXl) for opening XLSB files. The Workbook object representing the file is
returned.

.. code:: python

   from pyxlsb2 import open_workbook
   with open_workbook('Book1.xlsb') as wb:
       # Do stuff with wb

The Workbook object exposes a ``get_sheet_by_index(idx)`` and
``get_sheet_by_name(name)`` method to retrieve Worksheet instances.

.. code:: python

   # Using the sheet index (0-based, unlike VBA)
   with wb.get_sheet_by_index(0) as sheet:
       # Do stuff with sheet

   # Using the sheet name
   with wb.get_sheet_by_name('Sheet1') as sheet:
       # Do stuff with sheet

A ``sheets`` property containing the sheet names is available on the Workbook
instance.

The ``rows()`` method will hand out an iterator to read the worksheet rows. The
Worksheet object is also directly iterable and is equivalent to calling
``rows()``.

.. code:: python

   # You can use .rows(sparse=False) to include empty rows
   for row in sheet.rows():
       print(row)
   # [Cell(r=0, c=0, v='TEXT'), Cell(r=0, c=1, v=42.1337)]

*NOTE*: Iterating the same Worksheet instance multiple times in parallel (nested
``for`` for instance) will yield unexpected results, retrieve more instances
instead.

Note that dates will appear as floats. You must use the ``convert_date(date)``
method from the corresponding Workbook instance to turn them into ``datetime``.

.. code:: python

   print(wb.convert_date(41235.45578))
   # datetime.datetime(2012, 11, 22, 10, 56, 19)


Amount review
-------------

Cells written as RK or plain binary64 literals retain the exact stored value
alongside the usual floating-point ``value``.  This is useful when an amount
must be proven to be whole cents rather than merely rounding to a familiar
number:

.. code:: python

   with open_workbook('Book1.xlsb') as wb:
       with wb.get_sheet_by_index(0) as sheet:
           review = sheet.review_amounts(columns=[0])
           print(review.verified_subtotal)
           for cell in review.pending:
               print(cell.reference, cell.evidence.raw_hex)

A ``Cell`` exposes ``stored_form``, ``exact_value`` and ``cents``.  The full
``evidence`` object records the RK packed word, its divide-by-100 flag, and
the raw bits.  ``review_sheet`` (and ``Worksheet.review_amounts``) accepts an
amount only when its stored bits prove an exact whole-cent value; plain
binary64 literals such as ``0.29`` therefore stay pending.  ``format_report``
renders the per-cell evidence and the signed verified subtotal as text, while
``AmountReview.to_json`` provides the same data for machine consumption.

Malformed numeric records (for example a short RK payload) are reported against
their original cell as pending instead of being silently dropped.  The
``pyxlsb2-amounts`` command prints the same report for an XLSB file and
selected zero-based column::

   python -m pyxlsb2.amounts Book1.xlsb --columns 0


Example
-------

Converting a workbook to CSV:

.. code:: python

   import csv
   from pyxlsb2 import open_workbook

   with open_workbook('Book1.xlsb') as wb:
       for name in wb.sheets:
           with wb.get_sheet_by_name(name) as sheet:
               with open(name + '.csv', 'w') as f:
                   writer = csv.writer(f)
                   for row in sheet.rows():
                       writer.writerow([c.v for c in row])

Limitations
-----------

Non exhaustive list of things that are currently not supported:

-  Style and formatting *WIP*
-  Rich text cells (formatting is lost, but getting the text works)
-  Encrypted (password protected) workbooks
-  Comments and other annotations
-  Writing (out of scope)


