.. meta::
   :description: pydoit read-only preflight of up-to-date checks and handover to a later run
   :keywords: python, doit, preflight, read-only, up-to-date, checks, handover

.. title:: Read-only preflight and handover - pydoit guide


===============================
Read-only preflight and handover
===============================
A *preflight* evaluates local up-to-date checks without running any task
action.  The result is a manifest that can be handed over to a later
``doit run``.  This is useful when the machine allowed to *run* tasks is not
the machine allowed to *inspect* them, or when checks that call an external
service must be deferred.

A check takes part in a preflight only when it declares the evidence it uses.
Three kinds of evidence are supported out of the box:

- configuration, with ``config_changed``;
- files, with ``check_timestamp_unchanged`` and ``file_md5_unchanged``;
- saved task values, with ``saved_value_unchanged``, ``run_once`` and
  ``timeout``.

Any other check (for example a callable that reconciles with a remote
service), or a shell command, is reported as **pending**.  A task with a
pending check is never reported as skippable.

.. code-block:: console

    $ doit preflight take summary
    RUN      take
    PENDING  summary
             pending: dodo:reconcile_remote

    preflight manifest: .doit-preflight.json

The manifest records, for every evaluated check, a stable identifier, the
evidence and the result.  Preflight is read-only: it does not create the
dependency database when it does not exist, and it never modifies or clears
successful run history.

Handover
========

Pass the manifest to ``run`` with ``--preflight``.  When a check's declared
evidence is still the same, its preflight result is used directly and the
check is not executed again.  Checks that changed, and checks that were
pending, are evaluated normally.  A check that does not declare its evidence
is always evaluated at night.

.. code-block:: console

    $ doit run --preflight .doit-preflight.json --preflight-stats
    .  take
    .  summary

    preflight checks: 1 reused, 2 rechecked
      reused: summary (config_changed:...)
      rechecked: summary (dodo:reconcile_remote)

Use ``--preflight-stats`` to count which checks were reused and which were
really re-evaluated.  Without the option the counters are not printed; they
are still collected on the dependency manager
(``Globals.dep_manager.get_preflight_stats()``).

Writing your own local check
============================

A check opts in by providing ``preflight_id`` and ``preflight_evidence``:

.. code-block:: python

    class my_local_check:
        def preflight_id(self):
            return 'my_check:%s' % self.name

        def preflight_evidence(self, values=None):
            return {'kind': 'config', 'value': read_local_config()}

        def __call__(self, task, values):
            return read_local_config() == values.get('my_config')

The identifier must be stable between processes (do not use ``id()``).  The
evidence is compared as JSON; an unchanged evidence reuses the recorded
result.  A check may also define ``preflight_restore(evidence)`` to re-apply
side effects needed when the task later saves its values.

.. autoclass:: doit.tools.saved_value_unchanged
   :members:
