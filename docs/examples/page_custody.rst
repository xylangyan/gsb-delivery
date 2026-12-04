Page Custody for Reused Receive Pages
======================================

Offline collectors commonly parse inbound JSON out of a fixed-size
``bytearray`` page that is rotated between receives.  A plain
``msgspec.json.decode(page, ...)`` populates ``msgspec.Raw`` fields as *live
views* into that page; once the page is overwritten, those raw objects read the
new bytes instead of the message they were issued for.

This example adds an optional custody layer (pure Python, on top of the public
``msgspec`` API) that lets downstream requests keep reopenable raw tickets
across page rotations while copying as few bytes as possible.  When no
custodian is used, a normal one-shot ``msgspec.json.decode`` is unchanged.

The source is available
`here <https://github.com/msgspec/msgspec/tree/main/examples/page_custody>`__.

.. literalinclude:: ../../examples/page_custody/page_custody.py
    :language: python

Concepts
--------

- ``Span``: a half-open ``[start, end)`` byte range on an original page.
- A *generation* identifies each assignment of a physical page.  A request is
  registered with ``issue``, finished with ``confirm`` and the page rollover is
  recorded with ``reuse``; all three actions stay attributable to the original
  generation.
- ``borrow`` hands out a live ``Raw`` view for the current processing pass.  It
  must be returned with ``return_borrow`` before the page moves on and copies
  nothing.
- ``handover`` copies only the merged union of still-open request spans into
  immutable storage, then allows the page to be reused.  ``reopen`` later
  serves any ticket from those original bytes at the original offsets.
- Confirmations are generation-scoped: an early ack only releases its own
  request, and a late ack for a ticket number that was reused on a newer
  generation cannot close the new request.

Worked example
--------------

Given a page containing the JSON fragment ``[1,22]`` at offsets ``[0, 6)``,
the inner value ``22`` occupies ``[3, 5)`` and a disjoint field elsewhere on
the page happens to hold the same value ``22``:

.. code-block:: python

    from examples.page_custody.page_custody import PageCustodian, Span

    page = bytearray(16)
    page[0:6] = b"[1,22]"
    page[10:12] = b"22"

    outer_span, inner_span, other_span = Span(0, 6), Span(3, 5), Span(10, 12)

    custodian = PageCustodian(page, generation=0, copy_budget=6)
    custodian.issue(1, outer_span)  # whole subtree
    custodian.issue(2, inner_span)  # nested value

    plan = custodian.custody_plan()
    plan.copy_bytes  # 6: the nested span is covered by the subtree

    handover = custodian.handover()
    list(handover.anchors)  # [Span(0, 6)] -- one six-byte copy, no extra
                            # two bytes for the inner value

The disjoint sibling is a different span even though its value is also ``22``;
equal values are never merged.  If all three tickets are still open at
handover the required union is eight bytes, so with a six-byte budget the
custodian refuses the rollover and reports the blocking requests:

.. code-block:: python

    from examples.page_custody.page_custody import PageReuseBlocked

    custodian = PageCustodian(page, generation=0, copy_budget=6)
    for number, span in ((1, outer_span), (2, inner_span), (3, other_span)):
        custodian.issue(number, span)
        custodian.borrow(number)       # short-lived bare borrow ...
        custodian.return_borrow(number)  # ... returned within this pass

    try:
        custodian.handover()
    except PageReuseBlocked as exc:
        exc.plan.copy_bytes  # 8
        exc.plan.blocked     # the three open tickets with their spans

After the outer ticket is confirmed, only the two inner bytes still need
saving.  Rewriting ``22`` to ``77`` in the live page then leaves new borrows
reading ``77`` while an old pending ticket still reads the original ``22``:

.. code-block:: python

    custodian = PageCustodian(page, generation=0, copy_budget=6)
    custodian.issue(1, outer_span)
    custodian.issue(2, inner_span)
    custodian.confirm(1, 0)
    custodian.handover().plan.copy_bytes  # 2

    page[3:5] = b"77"
    next_generation = custodian.reuse(page, 1)

    import msgspec

    msgspec.json.decode(next_generation.reopen(2, generation=0))  # 22

A ticket number may be reused on the new generation; a stale confirmation for
the old generation then returns without touching the new request.
