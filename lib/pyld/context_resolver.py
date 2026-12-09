"""
Context Resolver for managing remote contexts.

.. module:: context_resolver
  :synopsis: Creates a ContextResolver

.. moduleauthor:: Dave Longley
.. moduleauthor:: Gregg Kellogg <gregg@greggkellogg.net>
"""

import copy
import hashlib
import itertools

from frozendict import frozendict

from c14n.Canonicalize import canonicalize
from pyld import iri_resolver, jsonld

from .resolved_context import ResolvedContext

# Restraints
MAX_CONTEXT_URLS = 10

# Loader identities are process-local. Keeping the loader alive ensures that a
# recycled object id cannot make a later loader inherit an earlier registration.
# The map is bounded: an evicted loader that reappears simply receives a fresh
# identity, leaving earlier registrations orphaned rather than misattributed.
_LOADER_IDENTITIES = {}
_MAX_LOADER_IDENTITIES = 1024
_LOADER_KEYS = itertools.count(1)


class ContextResolver:
    """
    Resolves and caches remote contexts.
    """

    def __init__(
        self, shared_cache, document_loader, max_context_urls: int = MAX_CONTEXT_URLS
    ):
        """
        Creates a ContextResolver.

        :param shared_cache: the shared document cache.
        :param document_loader: the document loader.
        :param max_context_urls: the maximum number of times to recusively fetch contexts.
          (default MAX_CONTEXT_URLS).
        """
        self.per_op_cache = {}
        self.shared_cache = shared_cache
        self.document_loader = document_loader
        self.max_context_urls: int = max_context_urls

    def begin_operation(self):
        """
        Starts a new JSON-LD operation, dropping transient resolution state.

        The shared cache holds registrations by hall, cited address, and
        effective version. The transient map holds only the address-selected
        version for the operation in progress, so a later operation consults
        the loader again and can pick up a newly signed version that applies
        to documents referencing that address.
        """
        self.per_op_cache.clear()

    def _loader_key(self):
        """
        Returns the institution identity for the loader serving this resolver.

        Shared registrations are scoped by loader so two archives that cite the
        same literal context address cannot read each other's registrations.
        """
        loader = self.document_loader
        key = id(loader)
        entry = _LOADER_IDENTITIES.get(key)
        if entry is None or entry[1] is not loader:
            if len(_LOADER_IDENTITIES) >= _MAX_LOADER_IDENTITIES:
                _LOADER_IDENTITIES.pop(next(iter(_LOADER_IDENTITIES)))
            entry = (next(_LOADER_KEYS), loader)
            _LOADER_IDENTITIES[key] = entry
        return entry[0]

    def _remote_key(self, url):
        return ('remote', self._loader_key(), url)

    def _local_key(self, context, base):
        return (
            'local',
            self._loader_key(),
            base or '',
            canonicalize(dict(context)).decode('UTF-8'),
        )

    @staticmethod
    def _version_key(context, document_url, tag):
        """
        Returns the effective-version key for a fetched context.

        A loader-supplied ``tag`` is the version identifier and is combined
        with the resolved source URL and the context content, so a local
        override at the same address cannot reuse another version's
        registration. An untagged loader yields a single content-derived key,
        so a sealed archive is fetched once per operation.
        """
        material = {'documentUrl': document_url, 'context': context}
        try:
            digest = hashlib.sha256(canonicalize(material)).hexdigest()
        except (TypeError, ValueError):
            digest = repr((document_url, context))
        if tag is None:
            return ('untagged', digest)
        return ('tagged', str(tag), digest)

    def resolve(self, active_ctx, context, base, cycles=None):
        """
        Resolve a context.

        :param active_ctx: the current active context.
        :param context: the context to resolve.
        :param base: the absolute URL to use for making url absolute.
        :param cycles: the set to store fetched contexts and detect cycles. (default None).
        """
        if cycles is None:
            cycles = set()

        # process `@context`
        if isinstance(context, (dict, frozendict)) and '@context' in context:
            context = context['@context']

        # context is one or more contexts
        if not isinstance(context, list):
            context = [context]

        # resolve each context in the array
        all_resolved = []
        for ctx in context:
            if isinstance(ctx, str):
                resolved = self._resolve_remote_context(
                    active_ctx, ctx, base, cycles
                )

                # add to output and continue
                if isinstance(resolved, list):
                    all_resolved.extend(resolved)
                else:
                    all_resolved.append(resolved)
            elif ctx is None or ctx is False:
                all_resolved.append(ResolvedContext(False, base))
            elif not isinstance(ctx, dict) and not isinstance(ctx, frozendict):
                raise jsonld.JsonLdError(
                    'Invalid JSON-LD syntax; @context must be an object.',
                    'jsonld.SyntaxError',
                    {'context': ctx},
                    code='invalid local context',
                )
            else:
                # Inline contexts are scoped by the base of the document that
                # supplied them. The same literal context object can produce
                # different absolute IRIs under different document bases.
                key = self._local_key(ctx, base)
                resolved = self._get(key, 'static')
                if not resolved:
                    # create a new static `ResolvedContext` and cache it
                    resolved = ResolvedContext(ctx, base)
                    self._cache_resolved_context(key, resolved, 'static')
                all_resolved.append(resolved)

        return all_resolved

    def _get(self, key, version):
        resolved = self.per_op_cache.get((key, version))
        if resolved is not None:
            return resolved
        tag_map = self.shared_cache.get(key)
        if tag_map:
            resolved = tag_map.get(version)
        return resolved

    def _cache_resolved_context(self, key, resolved, version):
        self.per_op_cache[(key, version)] = resolved
        tag_map = self.shared_cache.get(key)
        if not tag_map:
            tag_map = {}
            self.shared_cache[key] = tag_map
        tag_map[version] = resolved
        return resolved

    def _resolve_remote_context(self, active_ctx, url, base, cycles):
        # resolve relative URL and fetch context
        url = iri_resolver.resolve(url, base)
        key = self._remote_key(url)

        # A context already fetched during this operation is reused. Across
        # operations the loader is consulted again for cited addresses only,
        # so a later signed version can be selected for the documents that
        # actually cite the address, without re-expanding other contexts.
        resolved = self.per_op_cache.get((key, 'current'))
        if resolved is not None:
            return resolved

        context, remote_doc = self._fetch_context(active_ctx, url, cycles)

        # update base according to remote document and resolve any relative URLs
        document_url = remote_doc.get('documentUrl', url)
        self._resolve_context_urls(context, document_url)

        # register by hall, cited address, and effective version
        version = self._version_key(
            context, document_url, remote_doc.get('tag')
        )
        resolved = self._get(key, version)
        if resolved is None:
            # resolve, cache, and return context
            resolved = self.resolve(active_ctx, context, document_url, cycles)
            self._cache_resolved_context(key, resolved, version)

        # remember the version selected for this address in this operation
        self.per_op_cache[(key, 'current')] = resolved
        return resolved

    def _fetch_context(self, active_ctx, url, cycles):
        # check for max context URLs fetched during a resolve operation
        if len(cycles) > self.max_context_urls:
            raise jsonld.JsonLdError(
                'Maximum number of @context URLs exceeded.',
                'jsonld.ContextUrlError',
                {'max': self.max_context_urls},
                code=(
                    'loading remote context failed'
                    if active_ctx.get('processingMode') == 'json-ld-1.0'
                    else 'context overflow'
                ),
            )

        # check for context URL cycle
        # shortcut to avoid extra work that would eventually hit the max above
        if url in cycles:
            raise jsonld.JsonLdError(
                'Cyclical @context URLs detected.',
                'jsonld.ContextUrlError',
                {'url': url},
                code=(
                    'recursive context inclusion'
                    if active_ctx.get('processingMode') == 'json-ld-1.0'
                    else 'context overflow'
                ),
            )

        # track cycles
        cycles.add(url)

        try:
            remote_doc = jsonld.load_document(
                url,
                {'documentLoader': self.document_loader},
                request_profile='http://www.w3.org/ns/json-ld#context',
            )
            context = remote_doc.get('document', url)
        except Exception as cause:
            # Preserve the refusal's details (including the permitted address
            # scope) so the missing base or local context is inspectable.
            details = getattr(cause, 'details', None)
            details = dict(details) if isinstance(details, dict) else {'url': url}
            details.setdefault('url', url)
            raise jsonld.JsonLdError(
                'Dereferencing a URL did not result in a valid JSON-LD object. '
                + 'Possible causes are an inaccessible URL perhaps due to '
                + 'a same-origin policy (ensure the server uses CORS if you are '
                + 'using client-side JavaScript), too many redirects, a '
                + 'non-JSON response, or more than one HTTP Link Header was '
                + 'provided for a remote context.',
                'jsonld.InvalidUrl',
                details,
                code='loading remote context failed',
            ) from cause

        # ensure ctx is an object
        if not isinstance(context, dict) and not isinstance(context, frozendict):
            raise jsonld.JsonLdError(
                'Dereferencing a URL did not result in a JSON object. The '
                + 'response was valid JSON, but it was not a JSON object.',
                'jsonld.InvalidUrl',
                {'url': url},
                code='invalid remote context',
            )

        # use empty context if no @context key is present
        if '@context' not in context:
            context = {'@context': {}}
        else:
            # Copy the sealed context document: relative URL rewriting and
            # @import processing mutate the context they are given, and must
            # not alter the loader's stored source document.
            context = {'@context': copy.deepcopy(context['@context'])}

        # append @context URL to context if given
        if remote_doc['contextUrl']:
            if not isinstance(context['@context'], list):
                context['@context'] = [context['@context']]
            context['@context'].append(remote_doc['contextUrl'])

        return (context, remote_doc)

    def _resolve_context_urls(self, context, base):
        """
        Resolve all relative `@context` URLs in the given context by inline
        replacing them with absolute URLs.

        :param context: the context.
        :param base: the base IRI to use to resolve relative IRIs.
        """
        if not isinstance(context, dict) and not isinstance(context, frozendict):
            return

        ctx = context.get('@context')

        if isinstance(ctx, str):
            context['@context'] = iri_resolver.resolve(ctx, base)
            return

        if isinstance(ctx, list):
            for num, element in enumerate(ctx):
                if isinstance(element, str):
                    ctx[num] = iri_resolver.resolve(element, base)
                elif isinstance(element, (dict, frozendict)):
                    self._resolve_context_urls({'@context': element}, base)
            return

        if not isinstance(ctx, dict) and not isinstance(ctx, frozendict):
            # no @context URLs can be found in non-object
            return

        # ctx is an object, resolve any context URLs in terms
        # (Iterate using keys() as items() returns a copy we can't modify)
        for _, definition in ctx.items():
            self._resolve_context_urls(definition, base)
