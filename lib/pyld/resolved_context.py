"""
Representation for a resolved Context.

.. module:: resolved_context
  :synopsis: Creates a ContextResolver

.. moduleauthor:: Dave Longley
.. moduleauthor:: Gregg Kellogg <gregg@greggkellogg.net>
"""

from cachetools import LRUCache

MAX_ACTIVE_CONTEXTS = 10


class ResolvedContext:
    """
    A cached contex document, with a cache indexed by referencing active context.
    """

    def __init__(self, document, base=None):
        """
        Creates a ResolvedContext with caching for processed contexts
        relative to some other Active Context.

        :param document: the raw context document.
        :param base: the effective base IRI used to resolve document-relative
          values in this context. A remote context uses the URL it was fetched
          from; an inline context uses the base of the document that supplied
          it.
        """
        # processor-specific RDF parsers
        self.document = document
        self.base = base
        self.cache = LRUCache(maxsize=MAX_ACTIVE_CONTEXTS)

    @staticmethod
    def _cache_key(active_ctx, base):
        return (active_ctx['_uuid'], base or '')

    def get_processed(self, active_ctx, base=None):
        """
        Returns any processed context for this resolved context relative to an active context.
        """
        return self.cache.get(self._cache_key(active_ctx, base))

    def set_processed(self, active_ctx, processed_ctx, base=None):
        """
        Sets any processed context for this resolved context relative to an active context.
        """
        self.cache[self._cache_key(active_ctx, base)] = processed_ctx
