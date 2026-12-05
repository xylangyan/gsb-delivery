.. _labelplan:

USB label collection plans (``usb.labelplan``)
==============================================

``usb.labelplan`` adds a per-connection read-name planner for collection
machines that build the day's device registration from USB string
descriptors.  It is designed around three field constraints:

* product names depend on the LANGID, so each read sheet walks an approved
  language order and keeps the first language that really reads;
* a serial (or product) value belongs to one real connection.  A bus/port
  with a reused USB address is a different connection after re-enumeration,
  so values are keyed by the collection connection id and are never copied
  from a same-model, same-address sibling;
* every field window has a hard cap on control requests and a set of tags
  that must be delivered.

The planner and its replay evaluator run entirely against a simulated
descriptor backend, so request sequences can be reviewed without field
hardware.  The same plan runs against real pyusb ``Device`` objects through
:class:`~usb.labelplan.PyUSBDescriptorBackend`.

Core workflow
-------------

1. Describe the inputs with :class:`~usb.labelplan.ConnectionRef`
   (bus, port path, connection number; address is informational),
   :class:`~usb.labelplan.LabelSpec` (tag name and original descriptor index),
   :class:`~usb.labelplan.ReadSheet` (connection plus approved LANGID order)
   and :class:`~usb.labelplan.CollectionWindow` (sheets, request budget,
   :class:`~usb.labelplan.DescriptorAllowlist`).
2. Build the reviewable plan with :func:`~usb.labelplan.build_plan`.  Its
   ``outline`` lists every candidate ``GET_DESCRIPTOR(STRING)`` transfer with
   the exact ``bmRequestType``/``bRequest``/``wValue``/``wIndex`` setup and
   the adaptive branch taken on each receipt.
3. Supply the finite prediction sets as
   :class:`~usb.labelplan.Scenario` objects.  Each scenario is one complete,
   internally paired descriptor world (rejection scripts, language tables
   and string contents belong to the same set); scenarios are replayed
   independently with fresh backend cursors.
4. Execute with :func:`~usb.labelplan.run_plan` against a
   :class:`~usb.labelplan.SimulatedDescriptorBackend` (or the pyusb
   adapter).  The policy chooses the next request from the actual readback,
   retries a rejected language-table fetch within the same generation up to
   :class:`~usb.labelplan.PolicyConfig`, walks the language chain after a
   string rejection, shares a successful read only for the same
   connection/language/index, and never exceeds the budget.
5. Replay all prediction sets with
   :func:`~usb.labelplan.evaluate_prediction` (or
   :func:`~usb.labelplan.choose_recommended_plan` for the robust retry
   policy) and read ``worst_settled_required``: the number of required tags
   still definitively confirmable under the least favourable paired receipt
   set.

Outcome taxonomy
----------------

Every ledger row keeps the real connection id and the LANGID actually used
and distinguishes:

* ``unnamed`` -- descriptor index ``0``; pyusb's ``get_string`` returns
  ``None`` and emits no request (zero cost);
* ``read`` / ``empty_string`` -- a successful string read, including a real
  empty string (``""``);
* ``rejected`` -- the control transfer was refused (STALL/pipe/error); the
  approved list may be re-queried in the same generation;
* ``no_language`` -- the language-table request succeeded but the device
  offers no LANGID; this is a definitive device answer, distinct from a
  rejection;
* ``missing_evidence`` -- the fresh attempts did not prove the tag for this
  connection and only an old :class:`~usb.labelplan.VoucherRecord` from a
  prior same-bus/port (and same-model) connection is shown for handoff.
  The old value is displayed but never adopted;
* ``budget_stopped`` / ``not_allowed`` -- the cap was exhausted or the
  descriptor is outside the query allowlist.

Old vouchers can be re-checked against the still-present source connection
with :meth:`~usb.labelplan.VoucherRegistry.verify_against_source`; the check
never transfers a value to another connection.

Worked example
--------------

The module ships the task's bus/port-twice claim as a runnable demo and
pytest coverage:

.. code-block:: console

    $ python -m usb.labelplan

The first claim (``C1``) uses language order ``0x0409`` then ``0x0411``;
its product index ``2`` reads ``A`` at ``0x0409`` (and ``B`` at
``0x0411`` in the world), while serial index ``0`` is unnamed.  The second
claim (``C2``) reuses bus ``1``, port ``2`` and address ``5`` with the same
model and index, but its sheet orders ``0x0411`` first; its first
language-table fetch is rejected once, the authorised retry confirms
``[0x0411, 0x0409]``, and product index ``2`` reads ``B2`` at ``0x0411``.
The trace uses five requests inside an eight-request window.  Across the
four paired prediction sets (retry-recovery, smooth, persistent rejection,
empty language table) the worst case confirms three of four required tags;
in the persistent-rejection set the ``C2`` product row is
``missing_evidence`` and shows the ``C1`` voucher only as a handoff.

The offline tests live in ``tests/test_labelplan.py`` and include a
decoder-parity check against ``usb.util.get_langids`` /
``usb.util.get_string`` with a fake ``Device``.
