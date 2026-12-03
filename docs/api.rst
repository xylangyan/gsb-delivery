.. _api:

API
===

.. module:: clickhouse_driver

This part of the documentation covers basic classes of the driver: Client, Connection and others.


.. _api-client:

Client
------

.. autoclass:: Client
   :members:
   :inherited-members:


Connection
----------

.. autoclass:: clickhouse_driver.connection.Connection
   :members:
   :inherited-members:


.. _query-result:

QueryResult
-----------

.. autoclass:: clickhouse_driver.result.QueryResult
   :members:
   :inherited-members:


.. _progress-query-result:

ProgressQueryResult
-------------------

.. autoclass:: clickhouse_driver.result.ProgressQueryResult
   :members:
   :inherited-members:


.. _iter-query-result:

IterQueryResult
---------------

.. autoclass:: clickhouse_driver.result.IterQueryResult
   :members:
   :inherited-members:


.. _datetime-provenance:

DateTime provenance and clock-archive attestation
--------------------------------------------------

.. autoclass:: clickhouse_driver.columns.datetime_provenance.DateTimeTickProvenance
   :members:

.. autoclass:: clickhouse_driver.clockarchive.ClockArchiveAttestor
   :members:

.. autoclass:: clickhouse_driver.clockarchive.ClockReading
   :members:

.. autoclass:: clickhouse_driver.clockarchive.ColumnDefinitionErratum
   :members:

.. autoclass:: clickhouse_driver.clockarchive.PairVerdict
   :members:
