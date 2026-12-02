..
  SPDX-FileCopyrightText: SPDX-FileCopyrightText: 2015 Eric Larson

  SPDX-License-Identifier: Apache-2.0

==============
 CacheControl
==============

.. image:: https://img.shields.io/pypi/v/cachecontrol.svg
    :target: https://pypi.python.org/pypi/cachecontrol
    :alt: Latest Version

.. image:: https://github.com/psf/cachecontrol/actions/workflows/tests.yml/badge.svg
  :target: https://github.com/psf/cachecontrol/actions/workflows/tests.yml

CacheControl is a port of the caching algorithms in httplib2_ for use with
requests_ session object.

It was written because httplib2's better support for caching is often
mitigated by its lack of thread safety. The same is true of requests in
terms of caching.


Quickstart
==========

.. code-block:: python

  import requests

  from cachecontrol import CacheControl


  sess = requests.session()
  cached_sess = CacheControl(sess)

  response = cached_sess.get('https://google.com')

If the URL contains any caching based headers, it will cache the
result in a simple dictionary.

For more info, check out the docs_

Offline forensic replay
=======================

The ``cachecontrol.forensics`` module replays migrated cache-check streams
under uncertain integer clock offsets (clock-sync intervals) to verify old
hit receipts against preserved write/clear/revalidation traces.  It uses the
same Date / freshness / request-directive rules as ``CacheController``,
partitions large offset ranges by arithmetic thresholds (no second-by-second
scan), and cross-checks short ranges against the real controller with a
clock double.

.. code-block:: bash

  python -m cachecontrol.forensics sample --variant all
  python examples/forensic_replay.py
  python -m cachecontrol.forensics analyze examples/forensic_sample_bare.json C2

See ``docs/forensics.rst`` for the evidence JSON schema and the
determined / ambiguous / conflict verdict semantics.

.. _docs: http://cachecontrol.readthedocs.org/en/latest/
.. _httplib2: https://github.com/httplib2/httplib2
.. _requests: http://docs.python-requests.org/
