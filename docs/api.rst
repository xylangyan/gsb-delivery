Python API for working with notebook files
==========================================

.. module:: nbformat

Reading and writing
-------------------

.. autofunction:: read

.. autofunction:: reads

The reading functions require you to pass the *as_version* parameter. Your
code should specify the notebook format that it knows how to work with: for
instance, if your code handles version 4 notebooks::

    nb = nbformat.read('path/to/notebook.ipynb', as_version=4)

This will automatically upgrade or downgrade notebooks in other versions of
the notebook format to the structure your code knows about.

.. autofunction:: write

.. autofunction:: writes

.. data:: NO_CONVERT

   This special value can be passed to the reading and writing functions, to
   indicate that the notebook should be loaded/saved in the format it's supplied.

.. data:: current_nbformat
          current_nbformat_minor

   These integers represent the current notebook format version that the
   nbformat module knows about.

NotebookNode objects
--------------------

The functions in this module work with :class:`NotebookNode` objects, which are
like dictionaries, but allow attribute access (``nb.cells``). The structure of
these objects matches the notebook format described in :doc:`format_description`.

.. autoclass:: NotebookNode

.. autofunction:: from_dict

Other functions
---------------

.. autofunction:: convert

.. autofunction:: validate

.. autoclass:: ValidationError

Cell provenance and output reuse
--------------------------------

.. module:: nbformat.provenance

Monthly or otherwise repeated notebooks are often copied and then edited.
This module keeps the cell identity evidence needed to decide which stored
outputs may be carried forward, without executing any code.

A cell records where its input came from in ``metadata.provenance``.  The
record contains a stable identity (for example ``source_id`` or
``dataset_id``) plus whatever revision fields the workflow needs.  Identity
fields win over display labels when cells are matched:

.. code-block:: json

    {
        "cell_type": "code",
        "id": "cell-x",
        "metadata": {
            "provenance": {
                "source_id": "X",
                "revision": "2026-10",
                "checksum": "x-10"
            }
        },
        "source": "rows = load_current_source()",
        "outputs": []
    }

``normalize_with_lineage`` wraps :func:`nbformat.validator.normalize` and
preserves the original id of every cell, including duplicate and missing ids,
in ``metadata.nbformat_lineage``.  ``analyze_reuse`` compares an old and a new
notebook and returns a :class:`ReuseReport`.  Each cell is marked
``retained``, ``recompute``, ``no_outputs``, ``unmatched``, or ``rejected``,
and each stored output receives an explicit ``retain``, ``recompute``, or
``reject`` decision with reasons.

The rules are intentionally conservative:

* A cell is matched only by a unique provenance identity or by a cell id that
  is unique in both notebooks.  Identical source text is reported as a
  candidate, but never used by itself to claim a stored output.
* Duplicate or missing old ids are not accepted as identity evidence.
* When the code and provenance are unchanged, stored outputs are retained.
  A changed provenance record, a changed source, or newly added provenance
  makes the cell's outputs recompute.
* Markdown and raw cells have no stored outputs, so text reflow does not
  invalidate unrelated results.  Notebook-level metadata such as the
  ``nbformat`` minor version or language version is not part of cell identity.

.. autofunction:: normalize_with_lineage

.. autofunction:: analyze_reuse

.. autofunction:: apply_reuse

.. autoclass:: ReuseReport

.. autoclass:: CellMapping

.. autoclass:: OutputDecision

.. autofunction:: provenance_record

.. autofunction:: provenance_identity

.. autofunction:: read_notebook

.. autofunction:: write_notebook

Command line usage
******************

The module can be run directly to produce JSON and Markdown reports::

    python -m nbformat.provenance old.ipynb new.ipynb \
        --json report.json --markdown report.md

Add ``--write-reused reused.ipynb`` to write a copy of the new notebook with
retained outputs carried over.  Nothing is executed.

Constructing notebooks programmatically
---------------------------------------

.. module:: nbformat.v4

These functions return :class:`~.NotebookNode` objects with the necessary fields.

.. autofunction:: new_notebook

.. autofunction:: new_code_cell

.. autofunction:: new_markdown_cell

.. autofunction:: new_raw_cell

.. autofunction:: new_output

.. autofunction:: output_from_msg


Notebook signatures
-------------------

.. module:: nbformat.sign

This machinery is used by the notebook web application to record which notebooks
are *trusted*, and may show dynamic output as soon as they're loaded. See
:ref:`jupyter-server:server_security` for more information.

.. autoclass:: NotebookNotary

   .. automethod:: sign

   .. automethod:: unsign

   .. automethod:: check_signature

   .. automethod:: mark_cells

   .. automethod:: check_cells

.. _pluggable_signature_store:

Signature storage
*****************

Signatures are stored using a pluggable :class:`SignatureStore` subclass. To
implement your own, override the methods below and configure
``NotebookNotary.store_factory``.

.. autoclass:: SignatureStore

   .. automethod:: store_signature

   .. automethod:: remove_signature

   .. automethod:: check_signature

   .. automethod:: close

By default, :class:`NotebookNotary` will use an SQLite based store if SQLite
bindings are available, and an in-memory store otherwise.

.. autoclass:: SQLiteSignatureStore

.. autoclass:: MemorySignatureStore
