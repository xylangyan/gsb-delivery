"""Document locks: coexist with several same-named thrift document sets.

The regular :func:`thriftpy2.load` entry point memoizes parsed modules by
module name / path in one process-wide cache, which assumes a single protocol
revision per process. Two vendors shipping a same-named ``shipment.thrift``
(or an archived revision next to a corrected one) cannot be loaded through
that entry without one batch silently inheriting the other's parsed defaults.

A :class:`DocumentLock` instead parses against a content-addressed cache keyed
by a *closure hash* (the document's own byte hash combined with the closure
hashes of everything it includes):

* byte-identical documents with identical include chains, even when reached
  through different document roots, resolve to the *same* module object and
  therefore the same generated classes (``isinstance`` keeps working);
* documents that merely share a name, or whose transitive dependencies differ
  (for example an enum changed two include levels down), get distinct
  modules, so defaults baked into ``default_spec`` at parse time always
  follow the bytes and dependencies of the batch being processed;
* parsed modules are never mutated or replaced, so a package built before a
  correction keeps the exact dependencies it was parsed with.

After each load the lock walks the parsed module's real include tree and
records the documents, both hashes and include edges, producing a
JSON-serializable manifest that a registration service can use to audit class
sharing and reload the exact same result later.
"""

from __future__ import annotations

import json
import os
import threading
import types
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field

from .exc import ThriftParserError
from .parser import (
    ParseContext,
    _content_key,
    _read_thrift_source,
    _thrift_content_cache,
    parse,
)

MANIFEST_VERSION = 1


@dataclass
class DocumentEntry:
    """One thrift document reached from one lock load.

    ``path`` is the path as resolved through the include chain,
    ``content_hash`` the sha256 of the file bytes and ``closure_hash`` the
    merkle identity including every transitive dependency. ``included_by``
    holds the closure hash of the parent document within this load
    (``None`` for the load root). ``reused`` means the module already existed
    in the content cache, i.e. its exact class identity is shared with
    another document set or an earlier load.
    """

    path: str
    content_hash: str
    closure_hash: str
    module_name: str
    included_by: str | None
    reused: bool
    load_id: int
    # Extra include directories approved for a root load (``None`` on
    # non-root entries). Persisted so a manifest reload resolves the same
    # external references the original load was allowed to use.
    include_dirs: list[str] | None = None


@dataclass
class DocumentLock:
    """An isolated, content-addressed loading scope for one or more roots.

    A single lock can load several vendor roots; shared attachment libraries
    are deduplicated automatically. Locks never touch ``sys.modules``, so the
    regular import-hook / :func:`thriftpy2.load` workflow is unaffected.
    """

    name: str | None = None
    _entries: list[DocumentEntry] = field(default_factory=list)
    _modules: dict[str, types.ModuleType] = field(default_factory=dict)
    _next_load_id: int = 0
    _root_include_dirs: dict[int, list[str]] = field(default_factory=dict)

    def __post_init__(self):
        # Serializes loads on one lock so concurrent batches cannot
        # interleave load ids or manifest bookkeeping. Parsing itself is
        # additionally serialized by the parser's global lock.
        self._instance_lock = threading.Lock()

    def load(
        self,
        path: str | os.PathLike,
        include_dirs: Sequence[str | os.PathLike] | None = None,
        include_dir: str | os.PathLike | None = None,
        module_name: str | None = None,
        encoding: str = 'utf-8',
    ) -> types.ModuleType:
        """Load a root thrift document under this lock.

        Includes are resolved relative to the including file first, then
        through ``include_dirs``. After parsing, the whole include tree is
        walked through the parsed modules themselves and recorded in this
        lock's manifest. Modules already present in the content cache are
        marked ``reused``.
        """
        path = os.fspath(path)
        with self._instance_lock:
            context = ParseContext(document_lock=self)
            if include_dirs is not None:
                context.include_dirs = [os.fspath(d) for d in include_dirs]
            if include_dir is not None:
                context.include_dirs.append(os.fspath(include_dir))

            load_id = self._next_load_id
            self._next_load_id += 1
            prior_modules = set(_thrift_content_cache)
            effective_include_dirs = list(context.include_dirs)
            self._root_include_dirs[load_id] = effective_include_dirs

            root = parse(path, module_name=module_name,
                         include_dirs=effective_include_dirs,
                         encoding=encoding, _context=context)

            # Paths requested by *this* load. On a content-cache hit the
            # returned module's own __thrift_file__ points at the document
            # root that first built it, which can be a different vendor or
            # archive; the manifest must instead record the file actually
            # read for this load so later hash verification touches the
            # right bytes.
            requested_paths = {}
            for resolved_path, module in context.resolved:
                requested_paths.setdefault(
                    module.__thrift_closure_hash__, resolved_path)

            self._record_tree(root, load_id, None, set(), prior_modules,
                              requested_paths)
            return root

    def _record_tree(self, module, load_id, included_by, seen, prior_modules,
                     requested_paths):
        closure_hash = module.__thrift_closure_hash__
        key = (load_id, closure_hash)
        if key in seen:
            return
        seen.add(key)

        self._entries.append(DocumentEntry(
            path=requested_paths.get(closure_hash,
                                     module.__thrift_file__),
            content_hash=module.__thrift_content_hash__,
            closure_hash=closure_hash,
            module_name=module.__name__,
            included_by=included_by,
            reused=closure_hash in prior_modules,
            load_id=load_id,
            include_dirs=(list(self._root_include_dirs.get(load_id, []))
                          if included_by is None else None),
        ))
        self._modules[closure_hash] = module

        for child in module.__thrift_meta__.get('includes', []):
            self._record_tree(child, load_id, closure_hash, seen,
                              prior_modules, requested_paths)

    @property
    def entries(self) -> list[DocumentEntry]:
        """All documents reached so far, in tree-walk order per load."""
        return list(self._entries)

    @property
    def roots(self) -> list[DocumentEntry]:
        """The entry documents passed to :meth:`load`."""
        return [entry for entry in self._entries
                if entry.included_by is None]

    @property
    def modules(self) -> dict[str, types.ModuleType]:
        """Mapping of closure hash to the parsed, immutable module object."""
        return dict(self._modules)

    def module_for(self, closure_hash: str) -> types.ModuleType:
        """Return the module with the given closure identity."""
        return self._modules[closure_hash]

    def root_module(self, index: int = 0) -> types.ModuleType:
        """Return the module produced by the ``index``-th :meth:`load`."""
        root = next(entry for entry in self._entries
                    if entry.load_id == index and entry.included_by is None)
        return self._modules[root.closure_hash]

    def include_edges(self) -> list[dict]:
        """Include edges derived from the parsed modules themselves.

        Each edge is ``{'parent': closure_hash, 'child': closure_hash}``,
        read from the modules' ``__thrift_meta__['includes']`` rather than
        from path strings, so the audit reflects the actual include chain
        that was parsed.
        """
        edges = []
        for module in self._modules.values():
            parent_hash = module.__thrift_closure_hash__
            for child in module.__thrift_meta__.get('includes', []):
                edges.append({
                    'parent': parent_hash,
                    'child': child.__thrift_closure_hash__,
                })
        return edges

    def shared_with(self, other: 'DocumentLock') -> list[str]:
        """Closure hashes resolved to the exact same class by both locks."""
        shared = set(self._modules) & set(other._modules)
        return sorted(shared)

    def manifest(self) -> dict:
        """JSON-serializable locked document list.

        The manifest captures the resolved paths, both hashes per document,
        the include parent within each load and the real include edges, so a
        registration service can audit which inputs share classes and which
        same-looking declarations must stay distinct, then reload the same
        result.
        """
        return {
            'version': MANIFEST_VERSION,
            'name': self.name,
            'documents': [asdict(entry) for entry in self._entries],
            'include_edges': self.include_edges(),
        }

    def write_manifest(self, path: str | os.PathLike) -> None:
        with open(os.fspath(path), 'w', encoding='utf-8') as fh:
            json.dump(self.manifest(), fh, indent=2, sort_keys=True)

    @classmethod
    def from_manifest(
        cls,
        manifest: dict | str | os.PathLike,
        path_resolver: Callable[[str], str | os.PathLike] | None = None,
        name: str | None = None,
        encoding: str = 'utf-8',
    ) -> 'DocumentLock':
        """Reload the documents described by a locked manifest.

        ``manifest`` may be a manifest mapping or a path to a JSON manifest.
        ``path_resolver`` maps a recorded document path to the file that
        should be read now -- typically an archived copy of the document
        root; it defaults to the recorded path itself.

        Every document is hashed again before anything is parsed, and its
        byte hash and rebuilt include chain must match the manifest,
        otherwise :class:`~thriftpy2.parser.exc.ThriftParserError` is raised.
        A corrected file can therefore never silently impersonate an
        archived revision. Each root is then reloaded through its real
        include chain; identical closure identities resolve to the same
        module objects the content cache already holds.
        """
        if not isinstance(manifest, dict):
            with open(os.fspath(manifest), encoding='utf-8') as fh:
                manifest = json.load(fh)

        if manifest.get('version') != MANIFEST_VERSION:
            raise ThriftParserError(
                "Unsupported document lock manifest version: "
                f"{manifest.get('version')!r}")

        documents = manifest['documents']

        def resolve(recorded_path):
            if path_resolver is None:
                return recorded_path
            return os.fspath(path_resolver(recorded_path))

        # Verify all locked bytes first, before creating any modules, so a
        # mismatch fails the whole reload atomically.
        for document in documents:
            actual_path = resolve(document['path'])
            data = _read_thrift_source(actual_path, encoding)
            actual_hash = _content_key(data)
            if actual_hash != document['content_hash']:
                raise ThriftParserError(
                    f"Content of {actual_path!r} no longer matches locked "
                    f"manifest entry {document['path']!r}: expected "
                    f"{document['content_hash']}, got {actual_hash}")

        lock = cls(name=name if name is not None else manifest.get('name'))
        for document in documents:
            if document['included_by'] is not None:
                continue
            lock.load(resolve(document['path']),
                      include_dirs=document.get('include_dirs'),
                      module_name=document['module_name'],
                      encoding=encoding)

        rebuilt = {(entry.load_id, entry.closure_hash): entry
                   for entry in lock.entries}
        for document in documents:
            key = (document['load_id'], document['closure_hash'])
            entry = rebuilt.get(key)
            if entry is None:
                raise ThriftParserError(
                    "Reloaded include chain does not match locked manifest: "
                    f"missing closure identity {document['closure_hash']} "
                    f"for {document['path']!r}")
            if entry.included_by != document['included_by']:
                raise ThriftParserError(
                    "Reloaded include chain does not match locked manifest "
                    f"for {document['path']!r}: included_by was "
                    f"{document['included_by']!r}, now "
                    f"{entry.included_by!r}")

        rebuilt_edges = {(edge['parent'], edge['child'])
                         for edge in lock.include_edges()}
        manifest_edges = {(edge['parent'], edge['child'])
                          for edge in manifest['include_edges']}
        if rebuilt_edges != manifest_edges:
            missing = manifest_edges - rebuilt_edges
            unexpected = rebuilt_edges - manifest_edges
            raise ThriftParserError(
                "Reloaded include edges do not match locked manifest: "
                f"missing={sorted(missing)}, unexpected={sorted(unexpected)}")
        return lock
