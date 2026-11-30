Streaming & Iteration
=====================

.. versionadded:: 19.10.0

.. automodule:: glom.streaming

.. contents:: Contents
   :local:

.. autoclass:: glom.Iter

   .. automethod:: map
   .. automethod:: filter
   .. automethod:: chunked
   .. automethod:: split
   .. automethod:: flatten
   .. automethod:: unique
   .. automethod:: limit
   .. automethod:: slice
   .. automethod:: takewhile
   .. automethod:: dropwhile
   .. automethod:: all
   .. automethod:: first

One-shot sources and prefix-bounded trials
------------------------------------------

Some inputs can only be read forward, one item at a time.  Use
:class:`~glom.CountedSource` in tests to model such a source and to
assert on how many items were actually read, and
:class:`~glom.Coalesce` with the *peek* argument to select among
layouts without rewinding the source.  See
:ref:`the Coalesce docs <prefix-bounded-trials>` for details.

.. autoclass:: glom.CountedSource
