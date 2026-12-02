Lab-bench reports
=================

The :mod:`zeep.labbench` module reads and reconciles two generations of the
same lab report without contacting a device.  Both generations are loaded from
locked local WSDL files, and every exporter is checked by parsing its own output
through the target WSDL again.

Generation 1 keeps a subtotal on each display group and may include detail
rows.  A detail can use ``href="#id"`` to reference one shared, already
computed subtotal.  Generation 2 keeps the measurements in a detail array and
may put the unit on each group instead of on each value.

.. code-block:: python

    from zeep.labbench import LabBenchService

    service = LabBenchService(
        "tests/labbench/wsdl/labbench_v1.wsdl",
        "tests/labbench/wsdl/labbench_v2.wsdl",
        default_unit="mg",
    )

    report = service.read("v1", open("response.xml", "rb").read())
    print(report.total, report.scope)

Reading rules
-------------

- A value keeps the unit found beside it.  A missing unit is taken from the
  current group and then, for generation 2, from the previous group in document
  order.  The rule used is recorded as ``unit_source``.
- Arithmetic is done with ``decimal.Decimal`` and converts explicitly between
  compatible units.  The original value and unit remain available beside the
  display value.
- A shared reference is one measurement no matter how many groups display it.
  Two rows that only share a sample number and a value remain two measurements.
- ``xsi:nil="true"`` is ``pending``: it is safe to forward as an explicit nil.
  A missing value with no nil marker is ``unknown`` and is not exported.
- When a report can only prove a delivered subtotal, ``scope`` is
  ``subtotal_only`` and no detail rows are invented.  A total that is only a
  lower bound has scope ``partial``.

Reconciliation and export
-------------------------

.. code-block:: python

    result = service.reconcile(legacy_xml, current_xml)
    assert result.totals_match

    legacy_out = service.export_legacy(report)
    current_out = service.export_current(report)
    assert service.read("v1", legacy_out.xml).total == report.total
    assert service.read("v2", current_out.xml).total == report.total

``export_legacy`` and ``export_current`` return an
:class:`~zeep.labbench.ExportResult` containing the rendered SOAP envelope, the
measurements that were not safe to forward, and the source report.  The
rendered XML uses the same locked WSDL contract that read the source response.
