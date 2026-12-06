========
Tutorial
========

This section gives a brief overview on how to use Sickle for querying OAI
interfaces.


Initialize an OAI Interface
===========================

To make a connection to an OAI interface, you need to import the Sickle object::

    >>> from sickle import Sickle

Next, you can initialize the connection by passing it the basic URL. In our
example, we use the OAI interface of the ELIS repository::

    >>> sickle = Sickle('http://elis.da.ulcc.ac.uk/cgi/oai2')


Issuing Requests
================

Sickle provides methods for each of the six OAI verbs (ListRecords, GetRecord,
Idenitfy, ListSets, ListMetadataFormats, ListIdentifiers). Start with a
ListRecords request::

    >>> records = sickle.ListRecords(metadataPrefix='oai_dc')

Note that all keyword arguments you provide to this function are passed to the OAI interface
as HTTP parameters. Therefore the example request would send the parameters
``verb=ListRecords&metadataPrefix=oai_dc``.
We can add additional parameters, like, for example, an OAI ``set``::

    >>> records = sickle.ListRecords(metadataPrefix='oai_dc', set='driver')

Consecutive Harvesting
======================

Since most OAI verbs yield more than one element, their respective Sickle methods
return iterator objects which can be used to iterate over the records of a
repository::

    >>> records = sickle.ListRecords(metadataPrefix='oai_dc')
    >>> records.next()
    <Record oai:eprints.rclis.org:4088>

Note that this works with all verbs that return more than one element.
These are: :meth:`~sickle.app.Sickle.ListRecords`, :meth:`~sickle.app.Sickle.ListIdentifiers`,
:meth:`~sickle.app.Sickle.ListSets`, and :meth:`~sickle.app.Sickle.ListMetadataFormats`.

The following example shows how to iterate over the headers returned by ``ListIdentifiers``::

    >>> headers = sickle.ListIdentifiers(metadataPrefix='oai_dc')
    >>> headers.next()
    <Header oai:eprints.rclis.org:4088>

Iterating over the the sets returned by ``ListSets`` works similarly::

    >>> sets = sickle.ListSets()
    >>> sets.next()
    <Set Status = In Press>


Using the ``from`` Parameter
============================

If you need to perform selective harvesting by date using the ``from`` parameter, you
may face the problem that ``from`` is a reserved word in Python::

    >>> records = sickle.ListRecords(metadataPrefix='oai_dc', from="2012-12-12")
      File "<stdin>", line 1
        records = sickle.ListRecords(metadataPrefix='oai_dc', from="2012-12-12")
                                                                  ^
    SyntaxError: invalid syntax

Fortunately, you can circumvent this problem by using a dictionary together with
the ``**`` operator::

    >>> records = sickle.ListRecords(
    ...             **{'metadataPrefix': 'oai_dc',
    ...             'from': '2012-12-12'
    ...            })


Getting a Single Record
=======================

OAI-PMH allows you to get a single record by using the ``GetRecord`` verb::

    >>> sickle.GetRecord(identifier='oai:eprints.rclis.org:4088',
    ...                  metadataPrefix='oai_dc')
    <Record oai:eprints.rclis.org:4088>


Harvesting OAI Items vs. OAI Responses
======================================

Sickle supports two harvesting modes that differ in the type of the returned
objects. The default mode returns OAI-specific *items* (records, headers etc.)
encoded as Python objects as seen earlier. If you want to save the whole XML
response returned by the server, you have to pass the
:class:`sickle.iterator.OAIResponseIterator` during the instantiation of the
:class:`~sickle.app.Sickle` object::

    >>> sickle = Sickle('http://elis.da.ulcc.ac.uk/cgi/oai2', iterator=OAIResponseIterator)
    >>> responses = Sickle.ListRecords(metadataPrefix='oai_dc')
    >>> responses.next()
    <OAIResponse ListRecords>

You could then save the returned responses to disk::

    >>> with open('response.xml', 'w') as fp:
    ...     fp.write(responses.next().raw.encode('utf8'))



Ignoring Deleted Records
========================

The :meth:`~sickle.app.Sickle.ListRecords` and :meth:`~sickle.app.Sickle.ListIdentifiers`
methods accept an optional parameter :attr:`ignore_deleted`. If set to :obj:`True`,
the returned :class:`~sickle.iterator.OAIItemIterator` will skip deleted records/headers::

    >>> records = sickle.ListRecords(metadataPrefix='oai_dc', ignore_deleted=True)

.. note::

    This works only using the :class:`sickle.iterator.OAIItemIterator`. If you
    use the :class:`sickle.iterator.OAIResponseIterator`, the resulting OAI
    responses will still contain the deleted records.


Replaying Retained Responses Offline
====================================

When a harvest has to be handed to another repository, Sickle can replay the
responses that were already received without contacting the server again::

    >>> from sickle.replay import pages_from_xml, ticket_from_pages
    >>> pages = pages_from_xml([first_response_xml, second_response_xml])
    >>> ticket = ticket_from_pages(
    ...     pages, confirmed=['A'], delivered=['B'], filtered=['X'])
    >>> run = sickle.replay(pages, ticket=ticket)
    >>> [item.identifier for item in run]
    ['C']

Each retained page keeps its original item order, including deleted items.
``cursor`` and ``completeListSize`` are only reported as response material.
Continuation follows the resumption token that was actually present in the
response, together with the original verb and harvesting scope; tokens are
never borrowed across verbs or sets.  A token with an empty body ends the
replay and repeated attempts do not start again from the original parameters.

Tickets record three states per original position: ``confirmed`` (the target
repository acknowledged it), ``delivered`` (it was handed out but not
acknowledged), and ``filtered`` (it was omitted by a view such as
``ignore_deleted``).  Pass ``repository='live'`` or ``repository='deleted'``
to select the applicable view; ``repository='both'`` emits both in original
page order.

If a page changed after it was cached, Sickle refuses to carry old positions
implicitly.  A signed :class:`sickle.replay.CorrectionReceipt` must map the
old positions to the new ones and explicitly mark which items are retained::

    >>> from sickle.replay import correction_receipt
    >>> receipt = correction_receipt(previous, current, [
    ...     {'old_position': 0, 'new_position': 0, 'retained': True},
    ...     {'old_position': None, 'new_position': 1, 'retained': False},
    ... ])
    >>> run = sickle.replay(
    ...     pages, ticket=ticket, receipt=receipt,
    ...     correction_secret='shared-secret', strict=True)

A new item without an old counterpart, and any old item without a valid
correspondence, is reported as pending review with its old page, position and
evidence instead of being silently skipped or shifted.

Older tickets that only recorded the then-current resumption token are still
replayed by starting at that retained page::

    >>> from sickle.replay import ReplayTicket
    >>> legacy = ReplayTicket(token='t2', verb='ListRecords')
    >>> [item.identifier for item in sickle.replay(pages, ticket=legacy)]

