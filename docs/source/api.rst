API
===

.. currentmodule:: fastparquet

.. autosummary::
    ParquetFile
    ParquetFile.to_pandas
    ParquetFile.iter_row_groups
    ParquetFile.info
    ParquetFile.head
    ParquetFile.count
    ParquetFile.reconcile
    ParquetFile.__getitem__
    write

.. autoclass:: ParquetFile
    :members:

.. automethod:: ParquetFile.to_pandas

.. automethod:: ParquetFile.iter_row_groups

.. automethod:: ParquetFile.reconcile

.. autofunction:: fastparquet.reconcile.reconcile

.. autoclass:: fastparquet.reconcile.Criterion

.. autoclass:: fastparquet.reconcile.Reconciler
    :members: run, authorize

.. autofunction:: write

.. autofunction:: update_file_custom_metadata


.. raw:: html

    <script data-goatcounter="https://fastparquet.goatcounter.com/count"
        async src="//gc.zgo.at/count.js"></script>