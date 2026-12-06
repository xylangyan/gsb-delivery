# coding: utf-8
"""
    sickle.replay
    ~~~~~~~~~~~~~

    Offline replay of retained OAI-PMH responses.

    The module is deliberately independent from HTTP: it reads saved XML
    responses and the requests that produced them.  Nothing here calls a
    repository unless the caller explicitly asks for it.

    :copyright: Copyright 2015 Mathias Loesch
"""

import base64
import hashlib
import hmac
import json
import uuid

from lxml import etree

from sickle.iterator import VERBS_ELEMENTS
from sickle.models import Header, MetadataFormat, Record, Set

XMLParser = etree.XMLParser(
    remove_blank_text=True, recover=True, resolve_entities=False)

REPLAY_NAMESPACE = 'urn:sickle:replay'
RECEIPT_TAG = '{%s}receipt' % REPLAY_NAMESPACE

TOKEN_PARAM = 'resumptionToken'

VIEW_LIVE = 'live'
VIEW_ALL = 'all'
VIEW_DELETED = 'deleted'
VIEWS = (VIEW_LIVE, VIEW_ALL, VIEW_DELETED)

REPO_LIVE = 'live'
REPO_DELETED = 'deleted'
REPO_BOTH = 'both'
REPOSITORIES = (REPO_LIVE, REPO_DELETED, REPO_BOTH)

STATUS_CONFIRMED = 'confirmed'
STATUS_DELIVERED = 'delivered'
STATUS_FILTERED = 'filtered'
STATUS_PENDING = 'pending_review'
STATUS_NEW = 'new'

_STICKY = (STATUS_CONFIRMED, STATUS_DELIVERED, STATUS_PENDING)

DEFAULT_CLASS_MAP = {
    'GetRecord': Record,
    'ListRecords': Record,
    'ListIdentifiers': Header,
    'ListSets': Set,
    'ListMetadataFormats': MetadataFormat,
}

ITEM_ELEMENTS = dict(VERBS_ELEMENTS)


class ReplayError(Exception):
    """Base class for errors raised while replaying retained responses."""


class ReplayIdentityError(ReplayError):
    """A continuation request does not belong to the original harvest."""


class ReplayTokenError(ReplayIdentityError):
    """A resumption token was used outside its original request identity."""


class ReplayIntegrityError(ReplayError):
    """A retained response or a correction credential failed verification."""


class ReplayVersionError(ReplayError):
    """A page version cannot be selected unambiguously."""


class ReplayConflict(ReplayVersionError):
    """A page changed and no valid correspondence credential was supplied."""

    def __init__(self, message, evidence=None):
        super(ReplayConflict, self).__init__(message)
        self.evidence = evidence or {}


class ReplayCorrectionError(ReplayConflict):
    """A correction response contradicts its page or credential."""


def _text(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode('utf-8')
    return value


def _bytes(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    if hasattr(value, 'content') and value.content is not None:
        content = value.content
        return content if isinstance(content, bytes) \
            else content.encode('utf-8')
    if hasattr(value, 'raw') and value.raw is not None:
        return _text(value.raw).encode('utf-8')
    if hasattr(value, 'text') and value.text is not None:
        return _text(value.text).encode('utf-8')
    if hasattr(value, 'read'):
        return _bytes(value.read())
    return str(value).encode('utf-8')


def _sha256(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, default=list)


def _freeze_scope(scope):
    if scope is None:
        return ()
    if isinstance(scope, tuple):
        return scope
    if isinstance(scope, list):
        scope = dict(scope)
    items = []
    for key, value in scope.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            value = tuple(value)
        items.append((key, value))
    return tuple(sorted(items))


def _scope_dict(scope):
    return dict(scope or ())


def _local_name(element):
    if element is None:
        return ''
    tag = element.tag
    if not isinstance(tag, str):
        return ''
    return tag.rsplit('}', 1)[-1]


def _to_xml_element(value):
    if hasattr(value, 'xml'):
        value = value.xml
    if isinstance(value, bytes):
        return etree.XML(value, parser=XMLParser)
    if isinstance(value, str):
        return etree.XML(value.encode('utf-8'), parser=XMLParser)
    return value


def _serialize(element):
    return etree.tostring(element, method='c14n')


def _element_hash(element):
    try:
        return hashlib.sha256(
            etree.tostring(element, method='c14n', exclusive=True)
        ).hexdigest()
    except (TypeError, ValueError):
        return hashlib.sha256(_serialize(element)).hexdigest()


def _response_namespace(root):
    tag = root.tag
    if isinstance(tag, str) and tag.startswith('{'):
        return tag[1:].split('}', 1)[0]
    return 'http://www.openarchives.org/OAI/2.0/'


def _find_child(parent, namespace, name):
    if parent is None:
        return None
    return parent.find('.//{%s}%s' % (namespace, name))


class PageRequest(object):
    """The identity of one retained request.

    ``scope`` is the original harvesting scope (``metadataPrefix``, ``set``,
    ``from``, ``until`` and other non-resumption arguments).  A continuation
    keeps the scope of the first request even though the wire only carries a
    resumption token.  ``token`` is the token that was used to request this
    page (``None`` for the first page).
    """

    def __init__(self, verb, params=None, scope=None, token=None,
                 scope_explicit=None):
        self.verb = verb
        self.params = dict(params or {})
        if token is None:
            token = self.params.get(TOKEN_PARAM)
        self.token = token
        self.scope_explicit = bool(scope is not None if
                                   scope_explicit is None
                                   else scope_explicit)
        if scope is None:
            scope = dict((key, value) for key, value in self.params.items()
                         if key not in ('verb', TOKEN_PARAM, 'cursor',
                                        'completeListSize'))
        self.scope = _freeze_scope(scope)
        self.params.setdefault('verb', verb)

    @classmethod
    def from_request(cls, request, verb=None, scope=None):
        if isinstance(request, cls):
            if scope is None:
                return request
            return cls(request.verb, request.params, scope=scope,
                       token=request.token,
                       scope_explicit=request.scope_explicit)
        if request is None:
            request = {}
        if isinstance(request.get('params'), dict):
            params = dict(request['params'])
            verb = verb or request.get('verb') or params.get('verb')
            token = request.get(TOKEN_PARAM, params.get(TOKEN_PARAM))
            recorded_scope = request.get('scope')
            explicit = recorded_scope is not None and bool(recorded_scope)
            if scope is None and recorded_scope is not None:
                scope = recorded_scope
            return cls(verb, params, scope=scope, token=token,
                       scope_explicit=explicit)
        params = dict(request)
        verb = verb or params.get('verb')
        if verb is None:
            raise ReplayIdentityError('A recorded request needs a verb.')
        token = params.get(TOKEN_PARAM)
        return cls(verb, params, scope=scope, token=token)

    def key(self):
        return (self.verb, self.scope, self.token)

    def as_dict(self):
        return {
            'verb': self.verb,
            'params': dict(self.params),
            'scope': _scope_dict(self.scope),
            'resumptionToken': self.token,
        }

    def __repr__(self):
        return '<PageRequest %s %r token=%r>' % (
            self.verb, _scope_dict(self.scope), self.token)


class ReplayToken(object):
    """A resumption token exactly as it appeared in a response."""

    def __init__(self, text=None, cursor=None, complete_list_size=None,
                 expiration_date=None, present=False):
        self.text = text
        self.cursor = cursor
        self.complete_list_size = complete_list_size
        self.expiration_date = expiration_date
        self.present = present

    @property
    def empty(self):
        return self.present and not (self.text or '').strip()

    @property
    def terminal(self):
        return not self.present or self.empty

    @property
    def token(self):
        return self.text if self.text is not None else ''

    def as_dict(self):
        return {
            'text': self.text,
            'present': self.present,
            'empty': self.empty,
            'cursor': self.cursor,
            'completeListSize': self.complete_list_size,
            'expirationDate': self.expiration_date,
        }

    def __repr__(self):
        return '<ReplayToken %r present=%r>' % (self.text, self.present)


class PageItem(object):
    """An item in its original page position, deleted items included."""

    def __init__(self, position, element, mapped=None):
        self.position = position
        self.element = element
        self.xml = element
        self.mapped = mapped
        self.item_hash = _element_hash(element)
        self.identifier = self._get('identifier')
        self.datestamp = self._get('datestamp')
        self.deleted = self._deleted()

    def _get(self, name):
        if self.mapped is not None:
            header = getattr(self.mapped, 'header', None)
            if header is not None:
                return getattr(header, name, None)
            return getattr(self.mapped, name, None)
        for element in self.element.iter():
            if _local_name(element) == name:
                return element.text
        return None

    def _deleted(self):
        if self.mapped is not None:
            return bool(getattr(self.mapped, 'deleted', False))
        for element in self.element.iter():
            if _local_name(element) == 'header':
                return element.attrib.get('status') == 'deleted'
        return False

    def as_dict(self):
        return {
            'position': self.position,
            'identifier': self.identifier,
            'datestamp': self.datestamp,
            'deleted': self.deleted,
            'item_hash': self.item_hash,
        }

    def __repr__(self):
        suffix = ' [deleted]' if self.deleted else ''
        return '<PageItem #%d %s%s>' % (
            self.position, self.identifier, suffix)


class CorrectionReceipt(object):
    """A signed map between a replaced page and its correction.

    Every mapping is a dictionary with ``old_position`` and
    ``new_position``.  ``retained=True`` is the only value that permits a
    previously confirmed entry to continue along the new page.  A new item
    with ``old_position=None`` or an old item with ``new_position=None`` is
    explicitly left for review.
    """

    VERSION = 1

    def __init__(self, previous_page_sha256, page_sha256, mappings,
                 request=None, signature=None, algorithm='hmac-sha256',
                 issued_at=None):
        self.previous_page_sha256 = previous_page_sha256
        self.page_sha256 = page_sha256
        self.mappings = [dict(mapping) for mapping in mappings]
        self.request = dict(request or {}) if isinstance(request, dict) \
            else request
        self.signature = signature
        self.algorithm = algorithm
        self.issued_at = issued_at

    def payload(self):
        request = self.request
        if request is not None and not isinstance(request, dict):
            request = request.as_dict()
        return {
            'version': self.VERSION,
            'previous_page_sha256': self.previous_page_sha256,
            'page_sha256': self.page_sha256,
            'request': request or {},
            'mappings': self.mappings,
            'issued_at': self.issued_at,
        }

    def as_dict(self):
        result = self.payload()
        result['signature'] = self.signature
        result['algorithm'] = self.algorithm
        return result

    def _signature(self, secret):
        if not isinstance(secret, bytes):
            secret = str(secret).encode('utf-8')
        return base64.b64encode(hmac.new(
            secret, _canonical(self.payload()).encode('utf-8'),
            hashlib.sha256).digest()).decode('ascii')

    def sign(self, secret):
        self.signature = self._signature(secret)
        return self

    def verify(self, secret):
        if self.signature is None:
            raise ReplayIntegrityError('The correction receipt is unsigned.')
        if not hmac.compare_digest(self._signature(secret), self.signature):
            raise ReplayIntegrityError(
                'The correction receipt signature does not match.')
        return True

    def to_xml(self, parent=None):
        element = etree.Element(RECEIPT_TAG)
        element.set('kind', 'correction')
        element.set('version', str(self.VERSION))
        element.set('algorithm', self.algorithm)
        if self.signature:
            element.set('signature', self.signature)
        element.text = _canonical(self.payload())
        if parent is not None:
            parent.append(element)
        return element

    @classmethod
    def from_xml(cls, element):
        if element is None:
            return None
        if element.text is None:
            raise ReplayIntegrityError('The receipt element has no payload.')
        data = json.loads(element.text)
        data['signature'] = element.get('signature', data.get('signature'))
        data['algorithm'] = element.get('algorithm',
                                        data.get('algorithm',
                                                 'hmac-sha256'))
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data):
        return cls(
            previous_page_sha256=data.get('previous_page_sha256'),
            page_sha256=data.get('page_sha256'),
            mappings=data.get('mappings') or [],
            request=data.get('request') or {},
            signature=data.get('signature'),
            algorithm=data.get('algorithm', 'hmac-sha256'),
            issued_at=data.get('issued_at'),
        )

    def __repr__(self):
        return '<CorrectionReceipt %r -> %r>' % (
            self.previous_page_sha256, self.page_sha256)


Receipt = CorrectionReceipt


class ReplayPage(object):
    """A retained OAI-PMH response and the request that produced it."""

    def __init__(self, request, response, raw=None, scope=None,
                 class_mapping=None, namespace=None):
        self.request = PageRequest.from_request(request, scope=scope)
        self.raw = _bytes(raw if raw is not None else response)
        self.raw_sha256 = _sha256(self.raw)
        self.xml = _to_xml_element(response)
        self.namespace = namespace or (
            _response_namespace(self.xml) if self.xml is not None
            else 'http://www.openarchives.org/OAI/2.0/')
        self.class_mapping = dict(class_mapping or DEFAULT_CLASS_MAP)
        self.error = None
        self.token = ReplayToken()
        self.receipt = None
        self.items = []
        self.count = 0
        self._parse()

    def _parse(self):
        if self.xml is None:
            self.error = 'broken_xml'
            return
        root = self.xml
        self.error_element = _find_child(root, self.namespace, 'error')
        if self.error_element is not None:
            self.error = self.error_element.attrib.get('code', 'UNKNOWN')
        self.request_element = _find_child(root, self.namespace, 'request')
        container = None
        direct = root.find('{%s}%s' % (self.namespace, self.request.verb))
        if direct is not None:
            container = direct
        self.response = container if container is not None else root

        token_element = _find_child(root, self.namespace, 'resumptionToken')
        if token_element is not None:
            text = token_element.text
            text = text.strip() if text is not None else text
            self.token = ReplayToken(
                text=text,
                cursor=token_element.attrib.get('cursor'),
                complete_list_size=token_element.attrib.get(
                    'completeListSize'),
                expiration_date=token_element.attrib.get('expirationDate'),
                present=True)

        for element in root.iter():
            if element.tag == RECEIPT_TAG:
                self.receipt = CorrectionReceipt.from_xml(element)
                break

        element_name = ITEM_ELEMENTS.get(self.request.verb)
        if element_name is None or self.error:
            return
        mapper = self.class_mapping.get(self.request.verb)
        positions = 0
        for element in self.response.iter():
            if _local_name(element) != element_name:
                continue
            positions += 1
            mapped = None
            if mapper is not None:
                try:
                    mapped = mapper(element)
                except Exception:
                    # A malformed item still occupies its original position.
                    mapped = None
            self.items.append(PageItem(positions - 1, element, mapped))
        self.count = positions

    @property
    def content_sha256(self):
        if self.xml is None:
            return self.raw_sha256
        root = self.xml
        for element in list(root.iter()):
            if element.tag == RECEIPT_TAG:
                parent = element.getparent()
                if parent is not None:
                    parent.remove(element)
        return _sha256(_serialize(root))

    def request_scope(self):
        """The effective harvesting scope of this page's request."""
        return _scope_dict(self.request.scope)

    def view(self, window=VIEW_LIVE):
        if window == VIEW_ALL:
            return list(self.items)
        if window == VIEW_DELETED:
            return [item for item in self.items if item.deleted]
        if window == VIEW_LIVE:
            return [item for item in self.items if not item.deleted]
        raise ValueError('Unknown view: %r' % (window,))

    def as_dict(self):
        return {
            'request': self.request.as_dict(),
            'raw_sha256': self.raw_sha256,
            'content_sha256': self.content_sha256,
            'token': self.token.as_dict(),
            'count': self.count,
            'items': [item.as_dict() for item in self.items],
            'error': self.error,
            'receipt': self.receipt.as_dict() if self.receipt else None,
        }

    def __repr__(self):
        return '<ReplayPage %s token=%r items=%d>' % (
            self.request.verb, self.token.text, len(self.items))


Page = ReplayPage


def page_from_dict(entry, class_mapping=None):
    if isinstance(entry, ReplayPage):
        return entry
    request = entry.get('request') or entry.get('params') or {}
    if isinstance(request, str):
        raise ReplayIdentityError(
            'A recorded request must be a dictionary.')
    response = entry.get('response', entry.get('xml'))
    if response is None:
        response = entry.get('raw')
    scope = entry.get('scope')
    return ReplayPage(request, response, raw=entry.get('raw'),
                      scope=scope, class_mapping=class_mapping)


def _request_from_response(response):
    element = _to_xml_element(response)
    if element is None:
        raise ReplayIdentityError('A retained response has no XML.')
    namespace = _response_namespace(element)
    request_element = _find_child(element, namespace, 'request')
    if request_element is None:
        raise ReplayIdentityError(
            'A retained response has no request element.')
    return dict(request_element.attrib)


def pages_from_xml(responses):
    """Build retained pages from XML strings, bytes or response objects.

    A plain XML value takes its request from the response's ``request``
    element.  A dictionary can carry an explicit ``request`` and
    ``response``/``xml``/``raw``.  This helper performs no HTTP requests.
    """
    pages = []
    for entry in responses or []:
        if isinstance(entry, ReplayPage):
            pages.append(entry)
            continue
        if isinstance(entry, dict):
            page = page_from_dict(entry)
        else:
            page = ReplayPage(_request_from_response(entry), entry)
        if page.request.verb is None:
            raise ReplayIdentityError('A retained request needs a verb.')
        pages.append(page)
    return pages


def _scope_equal(left, right):
    return _freeze_scope(left) == _freeze_scope(right)


class ResponseStore(object):
    """An in-memory collection of retained responses."""

    def __init__(self, class_mapping=None):
        self.class_mapping = dict(class_mapping or DEFAULT_CLASS_MAP)
        self.pages = []

    def add(self, request, response, raw=None, scope=None):
        page = ReplayPage(request, response, raw=raw, scope=scope,
                          class_mapping=self.class_mapping)
        self.pages.append(page)
        return page

    def add_page(self, page):
        self.pages.append(page)
        return page

    def __len__(self):
        return len(self.pages)

    def __iter__(self):
        return iter(self.pages)

    def versions_for(self, request):
        request = PageRequest.from_request(request)
        return [page for page in self.pages
                if page.request.key() == request.key()]

    def pages_with_token(self, token, verb=None, scope=None):
        matches = []
        for page in self.pages:
            if page.request.token != token:
                continue
            if verb is not None and page.request.verb != verb:
                continue
            if scope is not None and page.request.scope and \
                    not _scope_equal(page.request.scope, scope):
                continue
            matches.append(page)
        return matches

    def known_tokens(self, verb=None):
        """Every non-terminal response token recorded for a verb."""
        return [page.token.text for page in self.pages
                if not page.token.terminal and
                (verb is None or page.request.verb == verb)]

    def latest_page(self, verb=None, scope=None):
        candidates = [page for page in self.pages
                      if verb is None or page.request.verb == verb]
        if scope is not None:
            candidates = [page for page in candidates
                          if page.request.scope and
                          _scope_equal(page.request.scope, scope)]
        if not candidates:
            raise ReplayTokenError('No retained page matches the request.')
        return candidates[-1]

    def require_token(self, token, verb, scope=None, version=None):
        matches = self.pages_with_token(token, verb=verb, scope=scope)
        if not matches:
            raise ReplayTokenError(
                'Token %r is not recorded for verb %r in this scope.' %
                (token, verb))
        if version is not None:
            matches = [page for page in matches
                       if page.raw_sha256 == version]
            if not matches:
                raise ReplayVersionError(
                    'Version %r is not retained for token %r.' %
                    (version, token))
        return matches[-1]


Store = ResponseStore
MemoryStore = ResponseStore
RetainedHarvest = ResponseStore


def compare_pages(previous, current, receipt=None, secret=None,
                  require_receipt=False):
    """Compare a previous page with its correction.

    Byte-identical pages are the same version.  A changed page only lets old
    confirmations continue where a valid receipt explicitly maps an old
    position to a new one with ``retained=True``.  Every other old or new
    item becomes a pending-review entry with evidence.
    """
    previous = page_from_dict(previous) if isinstance(previous, dict) \
        else previous
    mapping = previous.class_mapping if previous is not None else None
    current = page_from_dict(current, class_mapping=mapping) \
        if isinstance(current, dict) else current
    if previous.request.verb != current.request.verb:
        raise ReplayCorrectionError(
            'The correction response has a different verb.',
            {'previous': previous.request.as_dict(),
             'current': current.request.as_dict()})
    if previous.request.token != current.request.token:
        if previous.token.text == current.token.text:
            current.request = PageRequest(
                current.request.verb, current.request.params,
                scope=previous.request.scope,
                token=previous.request.token, scope_explicit=True)
        else:
            raise ReplayCorrectionError(
                'The correction response is for a different page position.',
                {'previous': previous.request.as_dict(),
                 'current': current.request.as_dict()})
    if not current.request.scope and current.request.token is not None:
        current.request = PageRequest(
            current.request.verb, current.request.params,
            scope=previous.request.scope, token=current.request.token,
            scope_explicit=False)

    if previous.raw_sha256 == current.raw_sha256:
        retained = [{
            'old_position': item.position,
            'new_position': item.position,
            'old_identifier': item.identifier,
            'new_identifier': item.identifier,
            'identifier': item.identifier,
            'retained': True,
            'same_version': True,
        } for item in previous.items]
        return PageCorrection(previous, current, same_version=True,
                              retained=retained)

    receipt = receipt if receipt is not None else current.receipt
    if receipt is None:
        conflict = PageConflict(
            current.request, previous.raw_sha256, current.raw_sha256,
            'page_changed_without_receipt',
            {'previous_items': [item.as_dict() for item in previous.items],
             'current_items': [item.as_dict() for item in current.items]})
        if require_receipt:
            raise ReplayConflict(str(conflict), conflict.evidence)
        return PageCorrection(previous, current, conflicts=[conflict])

    if receipt.signature is None:
        raise ReplayIntegrityError(
            'The correction receipt is unsigned.')
    if secret is not None:
        receipt.verify(secret)
    previous_hashes = (previous.raw_sha256, previous.content_sha256)
    current_hashes = (current.raw_sha256, current.content_sha256)
    if receipt.previous_page_sha256 not in previous_hashes:
        raise ReplayCorrectionError(
            'The receipt does not bind the replaced page bytes.',
            {'expected': list(previous_hashes),
             'receipt': receipt.previous_page_sha256})
    if receipt.page_sha256 not in current_hashes:
        raise ReplayCorrectionError(
            'The receipt does not bind the replacement page bytes.',
            {'expected': list(current_hashes),
             'receipt': receipt.page_sha256})
    if receipt.request:
        expected = previous.request
        bound = receipt.request if isinstance(receipt.request, PageRequest) \
            else PageRequest.from_request(receipt.request)
        if bound.verb != expected.verb or bound.token != expected.token or \
                (bound.scope and not _scope_equal(bound.scope,
                                                  expected.scope)):
            raise ReplayCorrectionError(
                'The receipt does not bind the original request.',
                {'expected': expected.as_dict(),
                 'receipt': receipt.request
                 if isinstance(receipt.request, dict)
                 else receipt.request.as_dict()})

    old_by_position = dict((item.position, item) for item in previous.items)
    new_by_position = dict((item.position, item) for item in current.items)
    seen = set()
    retained = []
    pending = []
    for mapping in receipt.mappings:
        old_position = mapping.get('old_position')
        new_position = mapping.get('new_position')
        old_item = old_by_position.get(old_position) \
            if old_position is not None else None
        new_item = new_by_position.get(new_position) \
            if new_position is not None else None
        if old_position is None:
            if new_position is None:
                continue
            if new_item is not None:
                seen.add(new_position)
            pending.append(PendingEntry(
                current, new_item, old_position=None,
                new_position=new_position,
                reason='new_without_old_counterpart',
                evidence={'mapping': dict(mapping),
                          'new_item': new_item.as_dict() if new_item
                          else None}))
            continue
        if new_position is None or new_item is None:
            pending.append(PendingEntry(
                current, None, old_position=old_position,
                new_position=new_position, old_item=old_item,
                reason='old_item_removed' if new_item is None and
                new_position is None else 'mapped_position_missing',
                evidence={'mapping': dict(mapping),
                          'old_item': old_item.as_dict() if old_item
                          else None}))
            continue
        if old_item is None:
            pending.append(PendingEntry(
                current, new_item, old_position=old_position,
                new_position=new_position,
                reason='old_position_missing',
                evidence={'mapping': dict(mapping),
                          'new_item': new_item.as_dict()}))
            continue
        seen.add(new_position)
        if new_item.identifier != old_item.identifier:
            pending.append(PendingEntry(
                current, new_item, old_position=old_position,
                new_position=new_position, old_item=old_item,
                reason='identity_changed',
                evidence={'mapping': dict(mapping),
                          'old_item': old_item.as_dict(),
                          'new_item': new_item.as_dict()}))
            continue
        if mapping.get('retained') is not True:
            pending.append(PendingEntry(
                current, new_item, old_position=old_position,
                new_position=new_position, old_item=old_item,
                reason='not_explicitly_retained',
                evidence={'mapping': dict(mapping),
                          'old_item': old_item.as_dict(),
                          'new_item': new_item.as_dict()}))
            continue
        retained.append({
            'old_position': old_position,
            'new_position': new_position,
            'old_identifier': old_item.identifier,
            'new_identifier': new_item.identifier,
            'identifier': new_item.identifier,
            'retained': True,
            'mapping': dict(mapping),
        })
    for position, item in new_by_position.items():
        if position in seen:
            continue
        pending.append(PendingEntry(
            current, item, old_position=None, new_position=position,
            reason='new_without_old_counterpart',
            evidence={'new_item': item.as_dict()}))
    mapped_old = set(record['old_position'] for record in retained)
    mapped_old.update(entry.old_position for entry in pending
                      if entry.old_position is not None)
    for position in old_by_position:
        if position in mapped_old:
            continue
        pending.append(PendingEntry(
            current, None, old_position=position, new_position=None,
            old_item=old_by_position[position],
            reason='old_item_without_correspondence',
            evidence={'old_item': old_by_position[position].as_dict(),
                      'old_position': position,
                      'previous_page_sha256': previous.raw_sha256}))
    return PageCorrection(previous, current, receipt=receipt,
                          retained=retained, pending=pending)


class PageCorrection(object):
    """The checked correspondence between a page and its revision."""

    def __init__(self, previous, current, receipt=None, same_version=False,
                 retained=None, pending=None, conflicts=None):
        self.previous = previous
        self.current = current
        self.receipt = receipt
        self.same_version = same_version
        self.retained = list(retained or [])
        self.pending = list(pending or [])
        self.conflicts = list(conflicts or [])

    def retained_for(self, old_position):
        for record in self.retained:
            if record['old_position'] == old_position:
                return record
        return None

    def as_dict(self):
        return {
            'same_version': self.same_version,
            'previous_page_sha256': self.previous.raw_sha256,
            'page_sha256': self.current.raw_sha256,
            'receipt': self.receipt.as_dict() if self.receipt else None,
            'retained': self.retained,
            'pending': [entry.as_dict() for entry in self.pending],
            'conflicts': [entry.as_dict() for entry in self.conflicts],
        }

    def __repr__(self):
        return '<PageCorrection same=%r retained=%d pending=%d>' % (
            self.same_version, len(self.retained), len(self.pending))


def correction_receipt(previous, current, mappings, request=None,
                       secret=None, issued_at=None):
    """Create a receipt binding two pages by their receipt-free content."""
    previous = page_from_dict(previous) if isinstance(previous, dict) \
        else previous
    mapping = previous.class_mapping if previous is not None else None
    current = page_from_dict(current, class_mapping=mapping) \
        if isinstance(current, dict) else current
    if request is None:
        request = previous.request.as_dict()
    receipt = CorrectionReceipt(
        previous_page_sha256=previous.content_sha256,
        page_sha256=current.content_sha256,
        mappings=mappings, request=request, issued_at=issued_at)
    if secret is not None:
        receipt.sign(secret)
    return receipt


def _state_key(repository, view):
    return '%s|%s' % (repository, view)


_GLOBAL_KEY = '*'


class ReplayTicket(object):
    """A signed checkpoint of what an import has already done.

    ``items`` records original positions.  The sticky states are
    ``confirmed`` (acknowledged by the target repository), ``delivered``
    (handed out but not acknowledged) and ``pending_review``.  Deleted items
    filtered out of a live window are ``filtered`` for that repository and
    view only.

    A state is stored under ``repository|view``.  Sticky states are also kept
    repository-wide so changing from the live view to the all view does not
    re-send previously acknowledged live items.
    """

    VERSION = 1

    def __init__(self, repository=REPO_LIVE, view=VIEW_LIVE, pages=None,
                 items=None, cursor=None, complete_list_size=None,
                 verb=None, scope=None, token=None, next_token=None,
                 request=None, state=None, ticket_id=None, secret=None,
                 signature=None, issuer='sickle.replay', finished=False,
                 pending=None, corrections=None, conflicts=None,
                 last_page_sha256=None):
        self.ticket_id = ticket_id or uuid.uuid4().hex
        self.issuer = issuer
        self.repository = repository
        self.view = view
        self.verb = verb
        self.scope = _freeze_scope(scope)
        self.token = token
        self.next_token = next_token
        self.request = dict(request or {})
        self.cursor = cursor
        self.complete_list_size = complete_list_size
        self.pages = [dict(page) for page in (pages or [])]
        self.items = [self._normalize_item(dict(item))
                      for item in (items or [])]
        self.pending = [dict(entry) for entry in (pending or [])]
        self.corrections = [dict(entry) for entry in (corrections or [])]
        self.conflicts = [dict(entry) for entry in (conflicts or [])]
        self.state = dict(state or {})
        self.finished = finished
        self.last_page_sha256 = last_page_sha256
        self.secret = secret
        self.signature = signature
        self._index = {}
        self._rebuild_index()
        if signature is None and secret is not None:
            self.sign()

    def _normalize_item(self, item):
        item.setdefault('states', {})
        states = item['states']
        repository = item.get('repository') or self.repository
        view = item.get('view') or self.view
        state = item.get('state')
        if state in _STICKY:
            if states.get(repository) != STATUS_CONFIRMED:
                states[repository] = state
            states[_state_key(repository, view)] = state
        elif state:
            states[_state_key(repository, view)] = state
        if state:
            item.setdefault('repository', repository)
            item.setdefault('view', view)
        item['state'] = self.state_for(item, repository, view)
        return item

    @staticmethod
    def _item_key(page_index, position):
        return (int(page_index), int(position))

    def _rebuild_index(self):
        self._index = {}
        for item in self.items:
            self._index[self._item_key(item.get('page'),
                                       item.get('position'))] = item

    def state_for(self, item, repository=None, view=None):
        if item is None:
            return STATUS_NEW
        repository = repository or self.repository
        view = view or self.view
        states = item.get('states') or {}
        if states.get(_GLOBAL_KEY) == STATUS_PENDING:
            return STATUS_PENDING
        key = _state_key(repository, view)
        if key in states:
            return states[key]
        repo_state = states.get(repository)
        if repo_state == STATUS_DELIVERED:
            delivery = item.get('delivery') or {}
            if delivery.get('repository') == repository and \
                    delivery.get('view') == view:
                return STATUS_DELIVERED
            return STATUS_NEW
        if repo_state in _STICKY:
            return repo_state
        return STATUS_NEW

    def find(self, page_index, position):
        return self._index.get(self._item_key(page_index, position))

    def add_page(self, page, page_index, window=VIEW_LIVE):
        record = {
            'request': page.request.as_dict(),
            'raw_sha256': page.raw_sha256,
            'content_sha256': page.content_sha256,
            'raw': _text(page.raw),
            'token': page.token.text,
            'token_present': page.token.present,
            'token_empty': page.token.empty,
            'cursor': page.token.cursor,
            'completeListSize': page.token.complete_list_size,
            'count': page.count,
            'window': window,
            'page_index': page_index,
        }
        existing = None
        for index, candidate in enumerate(self.pages):
            if candidate.get('page_index') == page_index:
                existing = index
                break
        if existing is not None:
            self.pages[existing] = record
        else:
            self.pages.append(record)
        if self.verb is None:
            self.verb = page.request.verb
        if not self.scope:
            self.scope = page.request.scope
        self.token = page.request.token
        self.next_token = '' if page.token.empty else page.token.text
        self.cursor = page.token.cursor
        self.complete_list_size = page.token.complete_list_size
        self.last_page_sha256 = page.raw_sha256
        if self.secret is not None:
            self.sign()
        return record

    def add_item(self, page, page_index, item, state, repository=None,
                 view=None, evidence=None, **extra):
        repository = repository or self.repository
        view = view or self.view
        key = self._item_key(page_index, item.position)
        existing = self._index.get(key)
        if existing is None:
            existing = {
                'page': page_index,
                'position': item.position,
                'identifier': item.identifier,
                'datestamp': item.datestamp,
                'deleted': item.deleted,
                'state': state,
                'repository': repository,
                'view': view,
                'states': {},
                'page_sha256': page.raw_sha256,
                'request': page.request.as_dict(),
                'response_token': page.token.text,
                'item_hash': item.item_hash,
                'evidence': dict(evidence or {}),
            }
            existing.update(extra)
            self.items.append(existing)
            self._index[key] = existing
        states = existing.setdefault('states', {})
        composite = _state_key(repository, view)
        current = states.get(composite)
        if current == STATUS_CONFIRMED and state != STATUS_CONFIRMED:
            pass
        else:
            states[composite] = state
        if state in _STICKY:
            repo_state = states.get(repository)
            if repo_state != STATUS_CONFIRMED:
                states[repository] = state
        if state == STATUS_DELIVERED:
            existing['delivery'] = {
                'repository': repository,
                'view': view,
                'page': page_index,
                'position': item.position,
            }
        effective = self.state_for(existing, repository, view)
        if effective == STATUS_CONFIRMED or state == STATUS_CONFIRMED:
            existing['state'] = STATUS_CONFIRMED
        else:
            existing['state'] = effective
        existing.setdefault('repository', repository)
        existing.setdefault('view', view)
        if evidence:
            existing.setdefault('evidence', {}).update(evidence)
        if self.secret is not None:
            self.sign()
        return existing

    def confirm(self, delivery):
        entry = self.add_item(delivery.page, delivery.page_index, delivery.item,
                              STATUS_CONFIRMED,
                              repository=delivery.repository, view=delivery.view)
        states = entry['states']
        states[delivery.repository] = STATUS_CONFIRMED
        states[_state_key(delivery.repository, delivery.view)] = \
            STATUS_CONFIRMED
        entry['state'] = STATUS_CONFIRMED
        return entry

    def apply_correction(self, page_index, page, correction):
        """Replace a ticket page with its correction and remap positions."""
        old_page = None
        for record in self.pages:
            if record.get('page_index') == page_index:
                old_page = record
                break
        by_old = dict((record['old_position'], record) for record
                      in correction.retained)
        pending_old = set(entry.old_position for entry in correction.pending
                          if entry.old_position is not None)
        kept = []
        for item in self.items:
            if item.get('page') != page_index:
                kept.append(item)
                continue
            position = item.get('position')
            if position in by_old:
                record = by_old[position]
                delivery = item.get('delivery')
                if delivery:
                    delivery['position'] = record['new_position']
                item['position'] = record['new_position']
                item['identifier'] = record['new_identifier']
                item['page_sha256'] = page.raw_sha256
                item['request'] = page.request.as_dict()
                item['response_token'] = page.token.text
                item['evidence'] = dict(
                    (item.get('evidence') or {}),
                    correction=record)
                kept.append(item)
            elif position in pending_old:
                item['state'] = STATUS_PENDING
                item['states'] = {_GLOBAL_KEY: STATUS_PENDING}
                kept.append(item)
            else:
                item['state'] = STATUS_PENDING
                item['states'] = {_GLOBAL_KEY: STATUS_PENDING}
                item['evidence'] = {
                    'reason': 'old_item_without_correspondence',
                    'old_position': position,
                    'new_position': None,
                    'page_sha256': old_page.get('raw_sha256')
                    if old_page else None,
                    'request': old_page.get('request') if old_page else None,
                }
                kept.append(item)
        self.items = kept
        self._rebuild_index()
        for entry in correction.pending:
            if entry.new_position is None:
                continue
            position = entry.new_position
            if self._index.get(self._item_key(page_index, position)):
                continue
            item = {
                'page': page_index,
                'position': position,
                'identifier': entry.identifier,
                'datestamp': None,
                'deleted': False,
                'state': STATUS_PENDING,
                'repository': self.repository,
                'view': correction_view(self, page_index),
                'states': {_GLOBAL_KEY: STATUS_PENDING},
                'page_sha256': page.raw_sha256,
                'request': page.request.as_dict(),
                'response_token': page.token.text,
                'item_hash': None,
                'evidence': entry.as_dict(),
            }
            self.items.append(item)
            self._index[self._item_key(page_index, position)] = item
        old_window = old_page.get('window', self.view) if old_page else \
            self.view
        self.add_page(page, page_index, window=old_window)
        self.corrections.append(correction.as_dict())
        existing_pending = set(
            _canonical(entry) for entry in self.pending)
        for entry in correction.pending:
            data = entry.as_dict()
            if _canonical(data) not in existing_pending:
                self.pending.append(data)
                existing_pending.add(_canonical(data))
        if self.secret is not None:
            self.sign()

    def payload(self):
        return {
            'version': self.VERSION,
            'ticket_id': self.ticket_id,
            'issuer': self.issuer,
            'repository': self.repository,
            'view': self.view,
            'verb': self.verb,
            'scope': _scope_dict(self.scope),
            'token': self.token,
            'next_token': self.next_token,
            'request': self.request,
            'cursor': self.cursor,
            'completeListSize': self.complete_list_size,
            'pages': self.pages,
            'items': self.items,
            'pending': self.pending,
            'corrections': self.corrections,
            'conflicts': self.conflicts,
            'state': self.state,
            'finished': self.finished,
            'last_page_sha256': self.last_page_sha256,
        }

    def as_dict(self):
        result = self.payload()
        result['signature'] = self.signature
        return result

    def _signature_value(self, secret):
        if not isinstance(secret, bytes):
            secret = str(secret).encode('utf-8')
        return base64.b64encode(hmac.new(
            secret, _canonical(self.payload()).encode('utf-8'),
            hashlib.sha256).digest()).decode('ascii')

    def sign(self, secret=None):
        secret = secret if secret is not None else self.secret
        if secret is None:
            raise ReplayIntegrityError(
                'A secret is required to sign a replay ticket.')
        self.secret = secret
        self.signature = self._signature_value(secret)
        return self

    def verify(self, secret=None):
        secret = secret if secret is not None else self.secret
        if secret is None:
            raise ReplayIntegrityError(
                'A secret is required to verify a replay ticket.')
        if self.signature is None:
            raise ReplayIntegrityError('The replay ticket is unsigned.')
        if not hmac.compare_digest(self._signature_value(secret),
                                   self.signature):
            raise ReplayIntegrityError(
                'The replay ticket signature does not match.')
        return True

    def to_xml(self, parent=None):
        element = etree.Element(RECEIPT_TAG)
        element.set('kind', 'ticket')
        if self.signature:
            element.set('signature', self.signature)
        element.text = _canonical(self.payload())
        if parent is not None:
            parent.append(element)
        return element

    @classmethod
    def from_xml(cls, element, secret=None):
        if element is None:
            return None
        data = json.loads(element.text)
        data.setdefault('signature', element.get('signature'))
        return cls.from_dict(data, secret=secret)

    @classmethod
    def from_dict(cls, data, secret=None):
        ticket = cls(
            repository=data.get('repository', REPO_LIVE),
            view=data.get('view', VIEW_LIVE),
            pages=data.get('pages') or [],
            items=data.get('items') or [],
            pending=data.get('pending') or [],
            corrections=data.get('corrections') or [],
            conflicts=data.get('conflicts') or [],
            cursor=data.get('cursor'),
            complete_list_size=data.get('completeListSize'),
            verb=data.get('verb'),
            scope=data.get('scope'),
            token=data.get('token'),
            next_token=data.get('next_token'),
            request=data.get('request') or {},
            state=data.get('state') or {},
            ticket_id=data.get('ticket_id'),
            secret=secret,
            signature=data.get('signature'),
            issuer=data.get('issuer', 'sickle.replay'),
            finished=data.get('finished', False),
            last_page_sha256=data.get('last_page_sha256'),
        )
        return ticket

    def copy(self, **changes):
        data = self.payload()
        data['signature'] = self.signature
        ticket = ReplayTicket.from_dict(data, secret=self.secret)
        for key, value in changes.items():
            if key == 'scope':
                ticket.scope = _freeze_scope(value)
            else:
                setattr(ticket, key, value)
        ticket._rebuild_index()
        if self.secret is not None:
            ticket.sign()
        return ticket

    def counts(self, repository=None, view=None):
        repository = repository or self.repository
        view = view or self.view
        counts = dict((state, 0) for state in (
            STATUS_CONFIRMED, STATUS_DELIVERED, STATUS_FILTERED,
            STATUS_PENDING, STATUS_NEW))
        for item in self.items:
            state = self.state_for(item, repository, view)
            counts[state] = counts.get(state, 0) + 1
        counts['total'] = len(self.items)
        counts['visible'] = counts[STATUS_CONFIRMED] + counts[STATUS_DELIVERED]
        return counts

    def registered_counts(self):
        """Per-view states for every item the ticket knows."""
        result = {}
        for item in self.items:
            for key, state in (item.get('states') or {}).items():
                bucket = result.setdefault(key, {})
                bucket[state] = bucket.get(state, 0) + 1
        return result

    def confirmed_positions(self, repository=None):
        repository = repository or self.repository
        return [dict(item) for item in self.items
                if self.state_for(item, repository) == STATUS_CONFIRMED]

    def __repr__(self):
        state = self.counts()
        return '<ReplayTicket %s %s confirmed=%d total=%d>' % (
            self.ticket_id, self.repository, state[STATUS_CONFIRMED],
            state['total'])


Ticket = ReplayTicket


def correction_view(ticket, page_index):
    for record in ticket.pages:
        if record.get('page_index') == page_index:
            return record.get('window', ticket.view)
    return ticket.view


def _select_positions(selection, pages):
    selected = {}
    if not selection:
        return selected
    for value in selection:
        if isinstance(value, dict):
            page_index = value.get('page')
            position = value.get('position', value.get('item'))
        elif isinstance(value, (list, tuple)) and len(value) == 2 and \
                isinstance(value[0], int):
            page_index, position = value
        elif isinstance(value, int):
            page_index, position = None, value
        else:
            page_index, position = None, value
        if page_index is None:
            for index, page in enumerate(pages):
                for item in page.items:
                    if item.identifier == position or \
                            item.position == position:
                        selected.setdefault(index, set()).add(item.position)
        else:
            selected.setdefault(page_index, set()).add(position)
    return selected


def ticket_from_pages(pages, repository=REPO_LIVE, view=VIEW_LIVE,
                      secret=None, acknowledge=None, include_deleted=None,
                      confirmed=None, delivered=None, filtered=None,
                      pending=None):
    """Build a ticket from retained pages without delivering anything.

    ``confirmed``, ``delivered``, ``filtered`` and ``pending`` identify
    original positions by identifier or ``(page_index, position)``.
    ``acknowledge`` is a page-level shortcut: live items on those pages are
    confirmed.  Unmentioned live items are new and a later run emits them.
    """
    pages = normalize_pages(pages)
    if include_deleted is not None and view == VIEW_LIVE:
        view = VIEW_ALL if include_deleted else VIEW_LIVE
    if acknowledge is None:
        acknowledged_pages = set()
    elif isinstance(acknowledge, dict):
        acknowledged_pages = set(acknowledge)
    else:
        acknowledged_pages = set(acknowledge)
    confirmed_positions = _select_positions(confirmed, pages)
    delivered_positions = _select_positions(delivered, pages)
    filtered_positions = _select_positions(filtered, pages)
    pending_positions = _select_positions(pending, pages)
    ticket = ReplayTicket(repository=repository, view=view, secret=secret)
    for index, page in enumerate(pages):
        window = view
        if isinstance(acknowledge, dict) and index in acknowledge:
            window = acknowledge[index]
        ticket.add_page(page, index, window=window)
        for item in page.items:
            if item.position in pending_positions.get(index, ()):
                state = STATUS_PENDING
            elif item.position in confirmed_positions.get(index, ()):
                state = STATUS_CONFIRMED
            elif item.position in delivered_positions.get(index, ()):
                state = STATUS_DELIVERED
            elif item.position in filtered_positions.get(index, ()):
                state = STATUS_FILTERED
            elif item.deleted:
                state = STATUS_FILTERED
            elif index in acknowledged_pages:
                state = STATUS_CONFIRMED
            else:
                state = STATUS_NEW
            ticket.add_item(page, index, item, state, repository=repository,
                            view=window)
    if secret is not None:
        ticket.sign()
    return ticket


def normalize_pages(pages):
    """Convert inputs to pages and keep the latest version per request."""
    converted = []
    for entry in pages or []:
        if isinstance(entry, ReplayPage):
            converted.append(entry)
        elif isinstance(entry, dict):
            converted.append(page_from_dict(entry))
        else:
            page = ReplayPage(_request_from_response(entry), entry)
            converted.append(page)
    result = []
    positions = {}
    previous = None
    for page in converted:
        same_scope = True
        if previous is not None:
            same_scope = (not page.request.scope_explicit) or \
                _scope_equal(page.request.scope, previous.request.scope)
        if page.request.token is None and previous is not None and \
                not previous.token.terminal and \
                previous.request.verb == page.request.verb and \
                len(converted) > 1 and same_scope:
            page.request = PageRequest(
                page.request.verb, page.request.params,
                scope=previous.request.scope,
                token=previous.token.text, scope_explicit=False)
        key = page.request.key()
        if key in positions:
            result[positions[key]] = page
            previous = page
            continue
        positions[key] = len(result)
        result.append(page)
        previous = page
    return result


class ItemPosition(object):
    """The stable coordinate of one original item."""

    def __init__(self, page, item, page_index=None):
        self.page = page
        self.item = item
        self.page_index = page_index
        self.page_key = page.request.key()
        self.page_sha256 = page.raw_sha256
        self.item_index = item.position
        self.identifier = item.identifier

    @property
    def key(self):
        return (self.page_key, self.item_index)

    def as_dict(self):
        return {
            'page': self.page_index,
            'position': self.item_index,
            'identifier': self.identifier,
            'page_sha256': self.page_sha256,
            'request': self.page.request.as_dict(),
            'response_token': self.page.token.text,
        }

    def __repr__(self):
        return '<ItemPosition page=%r item=%r %s>' % (
            self.page_index, self.item_index, self.identifier)

    def __eq__(self, other):
        if isinstance(other, ItemPosition):
            return self.key == other.key
        return NotImplemented

    def __hash__(self):
        return hash(self.key)


class PendingEntry(object):
    """An item or old position which needs review."""

    def __init__(self, page, item=None, old_position=None, new_position=None,
                 reason=None, evidence=None, old_item=None):
        self.page = page
        self.item = item
        self.old_position = old_position
        self.new_position = new_position
        self.reason = reason
        self.old_item = old_item
        self.evidence = dict(evidence or {})

    @property
    def identifier(self):
        if self.item is not None:
            return self.item.identifier
        if self.old_item is not None:
            return self.old_item.identifier
        return self.evidence.get('identifier')

    def as_dict(self):
        return {
            'reason': self.reason,
            'identifier': self.identifier,
            'old_position': self.old_position,
            'new_position': self.new_position,
            'page_sha256': self.page.raw_sha256 if self.page else None,
            'request': (self.page.request.as_dict()
                        if self.page is not None else None),
            'evidence': self.evidence,
        }

    def __repr__(self):
        return '<PendingEntry %s %s>' % (self.reason, self.identifier)


class PageConflict(object):
    def __init__(self, request, previous_sha256, page_sha256, reason,
                 evidence=None):
        self.request = request
        self.previous_sha256 = previous_sha256
        self.page_sha256 = page_sha256
        self.reason = reason
        self.evidence = dict(evidence or {})

    def as_dict(self):
        return {
            'reason': self.reason,
            'previous_page_sha256': self.previous_sha256,
            'page_sha256': self.page_sha256,
            'request': self.request.as_dict() if self.request else None,
            'evidence': self.evidence,
        }

    def __repr__(self):
        return '<PageConflict %s %r>' % (self.reason, self.request)


class Delivery(object):
    """One item handed to a target repository during replay."""

    def __init__(self, owner, page, item, page_index, repository=None,
                 view=None, status=STATUS_NEW):
        self.owner = owner
        self.page = page
        self.item = item
        self.ticket_entry = None
        self.correction = None
        self.evidence = {}
        self.page_index = page_index
        self.repository = repository or getattr(owner, 'repository', None) or \
            REPO_LIVE
        self.view = view or getattr(owner, 'view', VIEW_LIVE)
        self.status = status
        self.position = ItemPosition(page, item, page_index)
        self.identifier = item.identifier
        self.datestamp = item.datestamp
        self.deleted = item.deleted
        self.mapped = item.mapped
        self.record = item.mapped
        self.xml = item.element
        self.item_hash = item.item_hash

    @property
    def header(self):
        return getattr(self.mapped, 'header', self.mapped)

    @property
    def metadata(self):
        return getattr(self.mapped, 'metadata', None)

    @property
    def token(self):
        return self.page.token.text

    def confirm(self):
        confirm = getattr(self.owner, 'confirm', None)
        if confirm is not None:
            confirm(self)
        return self

    def as_dict(self):
        return {
            'repository': self.repository,
            'view': self.view,
            'page': self.page_index,
            'position': self.item.position,
            'identifier': self.identifier,
            'datestamp': self.datestamp,
            'deleted': self.deleted,
            'status': self.status,
            'page_sha256': self.page.raw_sha256,
            'request': self.page.request.as_dict(),
            'response_token': self.page.token.text,
        }

    def __repr__(self):
        return '<Delivery %s page=%r item=%r %s>' % (
            self.repository, self.page_index, self.item.position,
            self.identifier)


class PageBoundary(object):
    """The real request identity and token of one replayed page."""

    def __init__(self, page, page_index, view):
        self.page = page
        self.page_index = page_index
        self.view = view
        self.request = page.request
        self.token = page.token

    def as_dict(self):
        return {
            'page': self.page_index,
            'request': self.request.as_dict(),
            'response_token': self.token.as_dict(),
            'raw_sha256': self.page.raw_sha256,
            'view': self.view,
        }


class ReplayWindow(object):
    """Follow a retained chain using the real resumption tokens."""

    def __init__(self, pages, view=VIEW_LIVE, strict=True,
                 class_mapping=None, scope=None, start_token=None,
                 start_page=None):
        self.store = ResponseStore(class_mapping=class_mapping)
        self.input_pages = normalize_pages(pages)
        for page in self.input_pages:
            self.store.add_page(page)
        if not self.input_pages:
            raise ReplayTokenError('No retained responses were supplied.')
        self.view = view
        self.strict = strict
        self.boundaries = []
        self.conflicts = []
        self._items = []
        self._missing = []
        self.start_token = start_token
        self.start_page = start_page
        self._scope = scope
        self._resolve()

    def _resolve(self):
        start = self._start_index()
        page_index = start if start is not None else 0
        page = self.input_pages[page_index]
        if page.error == 'broken_xml':
            raise ReplayError('The retained response is broken XML.')
        if page.error is not None:
            raise ReplayError(
                'The retained response contains an OAI error: %s' %
                (page.error,))
        if self._scope is not None and page.request.token is not None:
            page = self._with_scope(page, self._scope)
            self.input_pages[page_index] = page
            self.store.pages[page_index] = page
        self.initial_page = page
        while True:
            self._emit(page_index, page)
            boundary = PageBoundary(page, page_index, self.view)
            self.boundaries.append(boundary)
            if page.token.terminal:
                self.last_page = page
                self.final_token = page.token
                break
            token = page.token.text
            try:
                next_page = self._next_page(page_index, page, token)
            except StopIteration:
                break
            page_index = next_page[0]
            page = next_page[1]
            if len(self.boundaries) > len(self.input_pages):
                raise ReplayError('The retained response chain loops.')

    def _start_index(self):
        if self.start_page is not None:
            return self.start_page
        if self.start_token is None:
            return None
        for index, page in enumerate(self.input_pages):
            if page.request.token == self.start_token:
                if self._scope is not None and page.request.scope and \
                        not _scope_equal(page.request.scope, self._scope):
                    continue
                return index
        raise ReplayTokenError(
            'The start token %r was not retained.' % (self.start_token,))

    def _with_scope(self, page, scope):
        if page.request.scope:
            if not _scope_equal(page.request.scope, scope):
                raise ReplayTokenError(
                    'The retained page was recorded under another scope.')
            return page
        request = PageRequest(page.request.verb, page.request.params,
                              scope=scope, token=page.request.token,
                              scope_explicit=True)
        return ReplayPage(request, page.xml, raw=page.raw,
                          class_mapping=self.store.class_mapping)

    def _next_page(self, page_index, page, token):
        same_verb = [candidate for candidate in self.store.pages
                     if candidate.request.token == token and
                     candidate.request.verb == page.request.verb]
        foreign = [candidate for candidate in same_verb
                   if candidate.request.scope and
                   not _scope_equal(candidate.request.scope,
                                    page.request.scope)]
        if foreign:
            raise ReplayTokenError(
                'Token %r exists only under a different harvesting scope.' %
                (token,))
        followed = [candidate for index, candidate
                    in enumerate(self.store.pages)
                    if candidate.request.token == token and
                    candidate.request.verb == page.request.verb and
                    index > page_index and
                    (not candidate.request.scope or
                     _scope_equal(candidate.request.scope,
                                  page.request.scope))]
        if followed:
            return self._indexed(followed[0])
        if self.strict:
            raise ReplayTokenError(
                'Token %r is not recorded for verb %r in this scope.' %
                (token, page.request.verb))
        self._missing.append({
            'page': page_index, 'token': token,
            'reason': 'resumption_token_not_retained'})
        self.conflicts.append(PageConflict(
            page.request, page.raw_sha256, None,
            'unresolved_resumption_token', {'token': token}))
        self.last_page = page
        self.final_token = page.token
        raise StopIteration

    def _scope_free(self, page):
        return not page.request.scope

    def _indexed(self, page):
        for index, candidate in enumerate(self.store.pages):
            if candidate is page:
                return (index, page)
        raise ReplayError('The retained page chain is not ordered.')

    def _emit(self, page_index, page):
        for item in page.view(self.view):
            self._items.append((page_index, page, item))

    def __iter__(self):
        return self

    def __next__(self):
        if not self._items:
            raise StopIteration
        page_index, page, item = self._items.pop(0)
        return Delivery(self, page, item, page_index,
                        repository=getattr(self, 'repository', REPO_LIVE))

    def next(self):
        return self.__next__()

    def request_path(self):
        return [boundary.as_dict() for boundary in self.boundaries]

    @property
    def repository(self):
        return getattr(self, '_repository', REPO_LIVE)

    @repository.setter
    def repository(self, value):
        self._repository = value

    @property
    def verb(self):
        return self.initial_page.request.verb

    @property
    def request_identity(self):
        return self.initial_page.request

    @property
    def final_token_value(self):
        return self.final_token.text

    def __repr__(self):
        return '<ReplayWindow %s pages=%d>' % (
            self.verb, len(self.boundaries))


Window = ReplayWindow


class ReplayRun(object):
    """A checked replay for one target repository.

    ``ticket`` is the account of what was already confirmed or delivered.
    ``pages`` is the retained response log.  Iteration yields deliveries in
    original page order; nothing already acknowledged is re-sent.
    """

    def __init__(self, ticket, pages, view=None, repository=None,
                 correction_secret=None, receipts=None, strict=True,
                 allow_unacknowledged_deliveries=False,
                 class_mapping=None, ticket_secret=None,
                 start_page=None, start_token=None, scope=None,
                 receipt=None):
        if isinstance(ticket, dict):
            ticket = ReplayTicket.from_dict(ticket, secret=ticket_secret)
        if ticket_secret is not None and ticket.secret is None:
            ticket.secret = ticket_secret
        self.ticket = ticket
        self.repository = repository or ticket.repository or REPO_LIVE
        if self.repository not in REPOSITORIES:
            raise ValueError('Unknown repository: %r' % (self.repository,))
        self.view = view or default_view_for_repository(self.repository)
        if self.view not in VIEWS:
            raise ValueError('Unknown replay view: %r' % (self.view,))
        self.correction_secret = correction_secret
        if receipts is None:
            receipts = receipt
        if receipts is None:
            self.receipts = []
        elif isinstance(receipts, (list, tuple)):
            self.receipts = list(receipts)
        else:
            self.receipts = [receipts]
        self.strict = strict
        self.allow_unacknowledged_deliveries = (
            allow_unacknowledged_deliveries)
        self.class_mapping = class_mapping or DEFAULT_CLASS_MAP
        self.conflicts = []
        self.pending = []
        self.corrections = []
        self.delivered = []
        self.outbox = []
        self._queue = []
        self.start_page = start_page
        self.start_token = start_token
        self.scope = scope
        self.legacy = False
        self._explicit_start = start_page is not None or \
            start_token is not None or scope is not None
        self.normalized = normalize_pages(pages)
        self._prepare()

    def _prepare(self):
        if not self.normalized:
            raise ReplayTokenError('No retained responses were supplied.')
        self.confirmed_before = self.ticket.confirmed_positions(
            self.repository)
        self.confirmed_after = list(self.confirmed_before)
        pages = self.normalized
        same_context = self.ticket.repository == self.repository and \
            self.ticket.view == self.view
        if self.ticket.finished and not self._explicit_start and \
                same_context:
            self.window = None
            self.boundaries = []
            self.confirmed_after = self.confirmed_before
            return
        legacy_token = self.ticket.request.get(TOKEN_PARAM)
        if not legacy_token and not self.ticket.pages and \
                self.ticket.token and same_context:
            legacy_token = self.ticket.token
        legacy = bool(legacy_token and not self._explicit_start)
        if self.start_page is None and self.start_token is None and \
                not legacy and (same_context or not self.ticket.finished):
            start = self._ticket_start(pages)
            self.start_page = start if start is not None else 0
        if self.start_page is None and self.start_token is not None:
            self.start_page = self._token_start(pages)
        if self.start_page is None and legacy:
            self.start_token = legacy_token
            scope = self.ticket.request.get('scope')
            if scope and not self.scope:
                self.scope = scope
            self.start_page = self._token_start(pages)
            self.legacy = True
        window_pages = pages[self.start_page:] if self.start_page else pages
        scope = self.scope
        if scope is None and self.start_page and self.start_page < len(pages):
            recorded = pages[self.start_page].request.scope
            scope = recorded if recorded else self.ticket.scope
        self.window = ReplayWindow(
            window_pages, view=self.view, strict=self.strict,
            class_mapping=self.class_mapping, scope=scope,
            start_page=None, start_token=None)
        self.window.repository = self.repository
        offset = self.start_page or 0
        self.boundaries = []
        for boundary in self.window.boundaries:
            boundary = PageBoundary(boundary.page,
                                    boundary.page_index + offset,
                                    self.view)
            self.boundaries.append(boundary)
        self.conflicts.extend(self.window.conflicts)
        self._check_corrections()
        self._build_queue()
        if not self.conflicts:
            for entry in self.ticket.conflicts:
                conflict = PageConflict(
                    PageRequest.from_request(entry.get('request') or {}),
                    entry.get('previous_page_sha256'),
                    entry.get('page_sha256'),
                    entry.get('reason'), entry.get('evidence') or {})
                self.conflicts.append(conflict)

    def _ticket_start(self, pages):
        if not self.ticket.pages:
            return None
        first = self.ticket.pages[0]
        sha = first.get('raw_sha256')
        if sha is None:
            return None
        for index, page in enumerate(pages):
            if page.raw_sha256 == sha:
                return index
        return None

    def _token_start(self, pages):
        for index, page in enumerate(pages):
            if page.request.token == self.start_token:
                if self.ticket.verb and page.request.verb != self.ticket.verb:
                    continue
                return index
        raise ReplayTokenError(
            'The ticket token %r was not retained.' % (self.start_token,))

    def _ticket_page(self, page_index, page):
        for record in self.ticket.pages:
            if record.get('page_index') == page_index:
                if record.get('raw'):
                    return ReplayPage(record.get('request') or {},
                                      record.get('raw'),
                                      raw=record.get('raw'),
                                      class_mapping=self.class_mapping)
                if record.get('raw_sha256') == page.raw_sha256:
                    return page
            elif record.get('page_index') is None and \
                    record.get('raw_sha256') == page.raw_sha256 and \
                    record.get('raw'):
                return ReplayPage(record.get('request') or {},
                                  record.get('raw'), raw=record.get('raw'),
                                  class_mapping=self.class_mapping)
        for record in self.ticket.pages:
            if record.get('raw_sha256') == page.raw_sha256 and \
                    record.get('raw'):
                return ReplayPage(record.get('request') or {},
                                  record.get('raw'),
                                  raw=record.get('raw'),
                                  class_mapping=self.class_mapping)
        for record in self.ticket.pages:
            if record.get('request') and record.get('raw'):
                recorded = PageRequest.from_request(record['request'])
                if recorded.token == page.request.token and \
                        recorded.verb == page.request.verb:
                    return ReplayPage(record.get('request'),
                                      record.get('raw'),
                                      raw=record.get('raw'),
                                      class_mapping=self.class_mapping)
        return None

    def _receipt_for(self, page):
        for receipt in self.receipts:
            if receipt.page_sha256 in (page.raw_sha256,
                                        page.content_sha256):
                return receipt
        return page.receipt

    def _check_corrections(self):
        self._correction_map = {}
        for boundary in self.boundaries:
            page_index = boundary.page_index
            page = boundary.page
            ticket_page = self._ticket_page(page_index, page)
            if ticket_page is None:
                continue
            receipt = self._receipt_for(page)
            correction = compare_pages(
                ticket_page, page, receipt=receipt,
                secret=self.correction_secret, require_receipt=False)
            self.corrections.append(correction)
            self.conflicts.extend(correction.conflicts)
            if correction.conflicts and self.strict:
                raise ReplayConflict(
                    'Page %d changed without a valid correspondence '
                    'receipt.' % (page_index,),
                    {'correction': correction.as_dict()})
            if correction.conflicts and receipt is None:
                for item in page.items:
                    entry = PendingEntry(
                        page, item, old_position=None,
                        new_position=item.position,
                        reason='page_changed_without_receipt',
                        evidence={'item': item.as_dict(),
                                  'previous_page_sha256':
                                  ticket_page.raw_sha256,
                                  'page_sha256': page.raw_sha256})
                    self._correction_map[(page_index,
                                          item.position)] = entry
                    self.pending.append(entry)
                if self.ticket.secret is not None:
                    self.ticket.sign()
                continue
            for record in correction.retained:
                self._correction_map[(page_index,
                                      record['new_position'])] = record
            for entry in correction.pending:
                if entry.new_position is not None:
                    self._correction_map[(page_index,
                                          entry.new_position)] = entry
                self.pending.append(entry)
            if receipt is not None and not correction.same_version:
                self.ticket.apply_correction(page_index, page, correction)
            elif correction.same_version and receipt is None:
                pass

    def _build_queue(self):
        for boundary in self.boundaries:
            page_index = boundary.page_index
            page = boundary.page
            for item in page.view(self.view):
                if self.repository == REPO_LIVE and item.deleted:
                    continue
                if self.repository == REPO_DELETED and not item.deleted:
                    continue
                delivery = Delivery(self, page, item, page_index,
                                    repository=self.repository,
                                    view=self.view)
                self._status_for(delivery)
                if delivery.status in (STATUS_CONFIRMED,):
                    continue
                if delivery.status == STATUS_DELIVERED and \
                        not self.allow_unacknowledged_deliveries:
                    continue
                if delivery.status == STATUS_PENDING:
                    continue
                self._queue.append(delivery)
        # original order across all pages
        self._queue.sort(key=lambda d: (d.page_index, d.item.position))

    def _status_for(self, delivery):
        key = (delivery.page_index, delivery.item.position)
        correction = self._correction_map.get(key)
        record = self.ticket.find(delivery.page_index,
                                  delivery.item.position)
        delivery.correction = correction
        if correction is not None and not isinstance(correction, dict):
            delivery.status = STATUS_PENDING
            delivery.evidence = correction.as_dict()
            return
        if record is None:
            delivery.status = STATUS_NEW
            return
        state = self.ticket.state_for(record, self.repository, self.view)
        delivery.status = state
        delivery.evidence = record.get('evidence') or {}
        if isinstance(correction, dict) and state == STATUS_CONFIRMED:
            delivery.evidence = dict(correction)

    def __iter__(self):
        return self

    def __next__(self):
        while self._queue:
            delivery = self._queue.pop(0)
            if delivery.status in (STATUS_CONFIRMED, STATUS_PENDING):
                continue
            if delivery.status == STATUS_DELIVERED and not \
                    self.allow_unacknowledged_deliveries:
                continue
            entry = self.ticket.add_item(
                delivery.page, delivery.page_index, delivery.item,
                STATUS_DELIVERED, repository=self.repository,
                view=self.view)
            delivery.ticket_entry = entry
            delivery.status = STATUS_DELIVERED
            self.delivered.append(delivery)
            self.outbox.append(delivery)
            return delivery
        raise StopIteration

    def next(self):
        return self.__next__()

    def __len__(self):
        return sum(1 for delivery in self._queue
                   if delivery.status not in
                   (STATUS_CONFIRMED, STATUS_PENDING))

    def drive(self, confirm=False):
        for delivery in self:
            if confirm:
                delivery.confirm()
        if self.ticket.secret is not None:
            self.ticket.sign()
        return list(self.delivered)

    def confirm(self, delivery):
        self.ticket.confirm(delivery)
        delivery.status = STATUS_CONFIRMED
        return delivery

    def ordered_outbox(self, repository=None):
        repository = repository or self.repository
        return [delivery.as_dict() for delivery in self.outbox
                if delivery.repository == repository]

    def request_log(self):
        return [boundary.as_dict() for boundary in self.boundaries]

    def missing(self):
        if self.window is None:
            return []
        return list(self.window._missing)

    def original_positions(self):
        return [{
            'page': delivery.page_index,
            'position': delivery.item.position,
            'identifier': delivery.identifier,
            'view': self.view,
            'status': delivery.status,
        } for delivery in self.delivered]

    def pending_entries(self):
        entries = [entry.as_dict() for entry in self.pending]
        for entry in self.ticket.pending:
            if entry not in entries:
                entries.append(dict(entry))
        return entries

    def confirmation_account(self):
        self.confirmed_after = self.ticket.confirmed_positions(
            self.repository)
        return {
            'before': self.confirmed_before,
            'after': self.confirmed_after,
        }

    def change_log(self):
        return {
            'confirmation_account': self.confirmation_account(),
            'repository': self.repository,
            'view': self.view,
            'request': (self.window.request_identity.as_dict()
                        if self.window is not None else None),
            'final_token': (self.window.final_token.as_dict()
                            if self.window is not None else None),
            'pages': [boundary.as_dict() for boundary in self.boundaries],
            'conflicts': [entry.as_dict() for entry in self.conflicts],
            'pending': self.pending_entries(),
            'delivered': [entry.as_dict() for entry in self.delivered],
            'confirmed': self.ticket.confirmed_positions(self.repository),
        }

    def finish(self):
        existing = set(_canonical(entry) for entry in self.ticket.pending)
        for entry in self.pending:
            data = entry.as_dict()
            if _canonical(data) not in existing:
                self.ticket.pending.append(data)
                existing.add(_canonical(data))
        existing_conflicts = set(_canonical(entry)
                                 for entry in self.ticket.conflicts)
        for conflict in self.conflicts:
            data = conflict.as_dict()
            if _canonical(data) not in existing_conflicts:
                self.ticket.conflicts.append(data)
                existing_conflicts.add(_canonical(data))
        if self.window is not None and getattr(self.window, 'final_token',
                                               None):
            self.ticket.finished = (self.window.final_token.empty and
                                    not self.conflicts)
            self.ticket.next_token = self.window.final_token.text
            self.ticket.last_page_sha256 = self.window.last_page.raw_sha256
            self.ticket.verb = self.window.verb
            self.ticket.scope = (
                self.window.request_identity.scope or self.ticket.scope)
            self.ticket.token = self.window.initial_page.request.token
        self.ticket.view = self.view
        if self.ticket.secret is not None:
            self.ticket.sign()
        return self.ticket

    def fingerprint(self):
        return {
            'repository': self.repository,
            'view': self.view,
            'start_page': self.start_page,
            'legacy': self.legacy,
            'finished': bool(self.ticket.finished),
            'next_token': self.ticket.next_token,
            'requests': self.request_log(),
        }

    def __repr__(self):
        return '<ReplayRun %s %s pages=%d>' % (
            self.repository, self.view, len(self.boundaries))


Run = ReplayRun


def default_view_for_repository(repository):
    if repository == REPO_DELETED:
        return VIEW_DELETED
    if repository == REPO_BOTH:
        return VIEW_ALL
    return VIEW_LIVE


def repository_for_item(item):
    return REPO_DELETED if getattr(item, 'deleted', False) else REPO_LIVE


def replay(pages, ticket=None, view=None, repository=None,
           ignore_deleted=None, correction_secret=None, receipt=None,
           receipts=None, strict=True,
           allow_unacknowledged_deliveries=False, ticket_secret=None,
           start_page=None, start_token=None, scope=None):
    """Convenience wrapper around :class:`ReplayRun`."""
    pages = normalize_pages(pages)
    if view is None:
        if ignore_deleted is not None:
            view = VIEW_LIVE if ignore_deleted else VIEW_ALL
        else:
            view = default_view_for_repository(repository or REPO_LIVE)
    if ticket is None:
        ticket = ticket_from_pages(
            pages, repository=repository or REPO_LIVE, view=view,
            secret=ticket_secret)
    return ReplayRun(
        ticket, pages, view=view, repository=repository,
        correction_secret=correction_secret,
        receipts=receipts if receipts is not None else receipt,
        strict=strict,
        allow_unacknowledged_deliveries=allow_unacknowledged_deliveries,
        ticket_secret=ticket_secret, start_page=start_page,
        start_token=start_token, scope=scope)


def replay_from_xml(responses, ticket=None, **kwargs):
    return replay(pages_from_xml(responses), ticket=ticket, **kwargs)


def replay_repositories(pages, ticket=None, correction_secret=None,
                        receipts=None, strict=True, secret=None,
                        views=None):
    """Replay the same retained pages for both target repositories.

    Returns ``{'live': run, 'deleted': run}``.  Both runs share one ticket,
    so confirmations and deliveries recorded for the live repository remain
    separate from the deleted-record repository while the original positions
    stay identical.
    """
    pages = normalize_pages(pages)
    if ticket is None:
        ticket = ticket_from_pages(
            pages, repository=REPO_LIVE, view=VIEW_LIVE, secret=secret)
    views = dict(views or {})
    runs = {}
    for repository in (REPO_LIVE, REPO_DELETED):
        runs[repository] = ReplayRun(
            ticket, pages, repository=repository,
            view=views.get(repository),
            correction_secret=correction_secret,
            receipts=receipts, strict=strict)
    return runs
